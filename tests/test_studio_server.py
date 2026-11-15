from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "studio"))

import server as studio_server  # noqa: E402


NATIVE_SELECTION_CONTEXT = {
    "model_display_name": "GPT Image 2.6（Codex 原生默认）",
    "model_selection": "provider_default",
    "model_wire": "gpt-image-2",
    "image_family": "gpt-image-2.6",
    "image_family_evidence": "official_announcement",
    "model_transport": "codex_images",
}


class StudioServerLaunchTests(unittest.TestCase):
    def test_http_bind_does_not_depend_on_reverse_dns(self) -> None:
        with patch("socket.getfqdn", side_effect=AssertionError("reverse DNS unavailable")) as reverse_dns:
            http = studio_server.ThreadingHTTPServer(("127.0.0.1", 0), studio_server.Handler)
            try:
                self.assertEqual(http.server_name, "127.0.0.1")
                self.assertGreater(http.server_port, 0)
                self.assertEqual(http.server_address, (http.server_name, http.server_port))
            finally:
                http.server_close()
        reverse_dns.assert_not_called()

    def test_explicit_studio_output_root_bypasses_workspace_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"LOCAL_IMAGE_GEN_STUDIO_OUTPUTS": tmp}
        ), patch.object(studio_server.cli, "find_dyro_workspace") as discover:
            resolved = studio_server.resolve_outputs_root()

        self.assertEqual(resolved, Path(tmp).resolve())
        discover.assert_not_called()

    def test_revision_draft_is_local_until_the_image_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "images" / "base.png"
            image.parent.mkdir(parents=True)
            image.write_bytes(studio_server.fixture_png_bytes())
            with patch.object(studio_server, "OUTPUTS", root), patch.object(
                studio_server, "run_cli"
            ) as remote_cli:
                payload = studio_server.run_revise(
                    {
                        "image": "images/base.png",
                        "message": "字再大一点",
                        "draft": "原终稿",
                    }
                )

        remote_cli.assert_not_called()
        self.assertTrue(payload["success"])
        self.assertEqual(payload["mode"], "edit")
        self.assertEqual(payload["draft"], "原终稿 参考图 1：按画面描述使用参考，不自动将参考人物带入画面。\n修改要求：\n1. 字再大一点")
        self.assertEqual(payload["requirements"], ["字再大一点"])
        self.assertEqual(payload["preflight"], "local")

    def test_storage_root_is_private_even_when_existing_files_keep_their_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "store"
            images = root / "images"
            images.mkdir(parents=True, mode=0o755)
            root.chmod(0o755)
            studio_server.ensure_private_storage_root(root, images)
            self.assertTrue(root.is_dir())
            self.assertTrue(images.is_dir())
            if os.name != "nt":
                self.assertEqual(root.stat().st_mode & 0o777, 0o700)
                self.assertEqual(images.stat().st_mode & 0o777, 0o700)

    def test_job_receipt_keeps_the_human_prompt_separate_from_the_compiled_draft(self) -> None:
        result = studio_server.stamp_job_meta(
            {"success": True, "prompt": {"used": "compiled provider prompt"}, "resolution": "2k"},
            {"user_prompt": "用户的一句话", "provider": "grok", "resolution": "2k"},
            "compiled provider prompt",
        )
        self.assertEqual(result["prompt"]["original"], "用户的一句话")
        self.assertEqual(result["prompt"]["used"], "compiled provider prompt")
        self.assertEqual(result["resolution_requested"], "2k")
        self.assertNotIn("resolution", result)

    def test_live_provider_result_is_committed_from_a_job_private_directory(self) -> None:
        original_outputs = studio_server.OUTPUTS
        original_images = studio_server.IMAGE_DIR
        original_jobs = getattr(studio_server, "JOB_DIR", None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                jobs = root / ".jobs"
                source = jobs / "job-1" / "native.png"
                source.parent.mkdir(parents=True)
                source.write_bytes(studio_server.fixture_png_bytes())
                studio_server.OUTPUTS = root
                studio_server.IMAGE_DIR = root / "images"
                studio_server.JOB_DIR = jobs

                committed = studio_server.commit_generated_artifact(
                    {"success": True, "image": str(source), "images": [str(source)]},
                    source.parent,
                )

            saved = Path(committed["image"])
            self.assertTrue(saved.is_relative_to(root / "images"))
            self.assertFalse(source.exists())
            self.assertEqual(committed["actual_width"], 64)
            self.assertEqual(committed["actual_height"], 64)
        finally:
            studio_server.OUTPUTS = original_outputs
            studio_server.IMAGE_DIR = original_images
            if original_jobs is not None:
                studio_server.JOB_DIR = original_jobs

    def test_oversized_provider_artifact_is_rejected_before_reading_it_into_memory(self) -> None:
        original_outputs = studio_server.OUTPUTS
        original_images = studio_server.IMAGE_DIR
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = root / ".jobs" / "job-1" / "native.png"
                source.parent.mkdir(parents=True)
                source.write_bytes(studio_server.fixture_png_bytes())
                studio_server.OUTPUTS = root
                studio_server.IMAGE_DIR = root / "images"

                with patch.object(studio_server, "COMPOSITE_MAX_BYTES", 1), patch.object(
                    Path, "read_bytes", side_effect=AssertionError("oversized artifact was read")
                ):
                    with self.assertRaisesRegex(ValueError, "too large"):
                        studio_server.commit_generated_artifact(
                            {"success": True, "image": str(source)}, source.parent
                        )
        finally:
            studio_server.OUTPUTS = original_outputs
            studio_server.IMAGE_DIR = original_images

    def test_media_item_separates_requested_and_actual_image_facts(self) -> None:
        original_outputs = studio_server.OUTPUTS
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                image = root / "images" / "fixture.png"
                image.parent.mkdir(parents=True)
                image.write_bytes(studio_server.fixture_png_bytes())
                studio_server.OUTPUTS = root
                studio_server.write_media_receipt(
                    image,
                    {
                        "success": True,
                        "provider": "grok",
                        "model_requested": "grok-imagine-image-2.0",
                        "resolution_requested": "2k",
                    },
                )

                item = studio_server.media_item(image)

            self.assertEqual(item["model_requested"], "grok-imagine-image-2.0")
            self.assertEqual(item["resolution_requested"], "2k")
            self.assertEqual(item["actual_width"], 64)
            self.assertEqual(item["actual_height"], 64)
            self.assertEqual(item["actual_mime"], "image/png")
            self.assertEqual(item["size"], "64x64")
        finally:
            studio_server.OUTPUTS = original_outputs

    def test_public_url_rewrites_wildcard(self) -> None:
        self.assertEqual(studio_server.public_studio_url("127.0.0.1", 8765), "http://127.0.0.1:8765")
        self.assertEqual(studio_server.public_studio_url("0.0.0.0", 9000), "http://127.0.0.1:9000")
        self.assertEqual(studio_server.public_studio_url("::", 8765), "http://127.0.0.1:8765")

    def test_parser_accepts_no_open(self) -> None:
        with patch.object(studio_server, "ThreadingHTTPServer") as fake_http, patch.object(
            studio_server, "webbrowser"
        ) as fake_browser, patch.object(studio_server, "IMAGE_DIR") as fake_dir:
            fake_dir.mkdir = lambda **kwargs: None
            fake_http.return_value.serve_forever.side_effect = KeyboardInterrupt
            self.assertEqual(studio_server.main(["--no-open", "--port", "8765"]), 0)
        fake_browser.open.assert_not_called()

    def test_default_opens_browser_after_bind(self) -> None:
        opened: list = []

        class FakeServer:
            def __init__(self, addr, handler):
                self.addr = addr

            def serve_forever(self):
                return None

            def server_close(self):
                pass

        def fake_open(url):
            opened.append(url)

        with patch.object(studio_server, "ThreadingHTTPServer", FakeServer), patch.object(
            studio_server.webbrowser, "open", fake_open
        ), patch.object(studio_server, "IMAGE_DIR") as fake_dir:
            fake_dir.mkdir = lambda **kwargs: None
            self.assertEqual(studio_server.main(["--port", "9000"]), 0)
        self.assertEqual(opened, ["http://127.0.0.1:9000"])

    def test_lan_opens_loopback_not_wildcard(self) -> None:
        opened: list = []
        with patch.object(studio_server, "ThreadingHTTPServer") as fake_http, patch.object(
            studio_server.webbrowser, "open", opened.append
        ), patch.object(studio_server, "IMAGE_DIR") as fake_dir:
            fake_dir.mkdir = lambda **kwargs: None
            fake_http.return_value.serve_forever.return_value = None
            self.assertEqual(studio_server.main(["--lan", "--port", "8765"]), 0)
        self.assertEqual(opened, ["http://127.0.0.1:8765"])

    def test_lan_banner_prints_detected_ipv4(self) -> None:
        lines: list[str] = []
        with patch.object(studio_server.cli, "lan_ipv4_addresses", return_value=["192.168.1.12"]), patch.object(
            studio_server, "print"
        ) as fake_print:
            fake_print.side_effect = lambda *args, **kwargs: lines.append(" ".join(str(a) for a in args))
            studio_server.print_studio_banner("0.0.0.0", 8765)
        self.assertIn("LAN          http://192.168.1.12:8765", lines)
        self.assertNotIn("LAN          http://<this-machine-ip>:8765", lines)

    def test_outputs_follow_dyro_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "dyro.toml").write_text('[workspace]\nname = "demo"\n', encoding="utf-8")
            nested = root / "repositories" / "local-image-gen"
            nested.mkdir(parents=True)
            with patch.object(studio_server.Path, "cwd", return_value=nested), patch.dict(
                os.environ, {"LOCAL_IMAGE_GEN_OUTPUTS": str(root / "blobs"), "LOCAL_IMAGE_GEN_STUDIO_OUTPUTS": "", "LOCAL_IMAGE_GEN_STUDIO_FIXTURE": ""}
            ):
                resolved = studio_server.resolve_outputs_root()
                self.assertEqual(resolved.resolve(), (root / "blobs").resolve())
                # Explicit store override: a pure sink, the workspace link is never created.
                self.assertFalse((root / "outputs").exists())
            with patch.object(studio_server.Path, "cwd", return_value=nested), patch.dict(
                os.environ, {"LOCAL_IMAGE_GEN_OUTPUTS": "", "LOCAL_IMAGE_GEN_STUDIO_OUTPUTS": "", "LOCAL_IMAGE_GEN_STUDIO_FIXTURE": "", "LOCAL_IMAGE_GEN_HOME": str(root / "share")}
            ), patch.object(studio_server.cli, "default_outputs_home", return_value=root / "home-store"):
                linked = studio_server.resolve_outputs_root()
                self.assertEqual(linked, root.resolve() / "outputs")
                self.assertTrue((root / "outputs").is_symlink())
                self.assertEqual((root / "outputs").resolve(), (root / "home-store").resolve())

    def test_outputs_fallback_to_package_without_dyro(self) -> None:
        with patch.object(studio_server.cli, "find_dyro_workspace", return_value=None), patch.dict(
            os.environ, {"LOCAL_IMAGE_GEN_STUDIO_FIXTURE": "", "LOCAL_IMAGE_GEN_STUDIO_OUTPUTS": ""}
        ):
            self.assertEqual(studio_server.resolve_outputs_root(), studio_server.WORKSPACE / "outputs")

    def test_fixture_generate_writes_png_without_cli(self) -> None:
        original_outputs = studio_server.OUTPUTS
        original_images = studio_server.IMAGE_DIR
        try:
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"LOCAL_IMAGE_GEN_STUDIO_FIXTURE": "1"}):
                studio_server.OUTPUTS = Path(tmp)
                studio_server.IMAGE_DIR = Path(tmp) / "images"
                result = studio_server.generate_compiled({"aspect": "1:1"}, "一句封面")
                self.assertTrue(result["success"])
                self.assertTrue(result["fixture"])
                self.assertTrue(Path(result["image"]).is_file())
                self.assertGreater(Path(result["image"]).stat().st_size, 32)
        finally:
            studio_server.OUTPUTS = original_outputs
            studio_server.IMAGE_DIR = original_images

    def test_fixture_optimize_skips_cli(self) -> None:
        with patch.dict(os.environ, {"LOCAL_IMAGE_GEN_STUDIO_FIXTURE": "1"}), patch.object(
            studio_server, "run_cli"
        ) as fake_cli:
            payload = studio_server.optimize_draft({"prompt": "小红书封面"})
        fake_cli.assert_not_called()
        self.assertTrue(payload["fixture"])
        self.assertEqual(payload["prompt"]["used"], "小红书封面")

    def test_doctor_payload_reports_authoritative_fixture_mode(self) -> None:
        with patch.dict(os.environ, {"LOCAL_IMAGE_GEN_STUDIO_FIXTURE": "1"}), patch.object(
            studio_server, "run_cli", side_effect=AssertionError("fixture must not probe accounts")
        ), patch.object(studio_server.cli, "env_search_files", side_effect=AssertionError("no dotenv")), patch.object(studio_server, "BIND_HOST", "0.0.0.0"):
            payload = studio_server.studio_doctor_payload()
            self.assertEqual(studio_server.current_studio_providers(), [])
        self.assertEqual(payload["providers"], [])
        self.assertTrue(payload["fixture"])
        self.assertTrue(payload["studio_runtime"]["fixture"])
        self.assertEqual(payload["studio_runtime"]["bind_host"], "0.0.0.0")

    def test_doctor_payload_reports_live_mode(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch.object(
            studio_server, "run_cli", return_value={"success": True, "providers": []}
        ):
            payload = studio_server.studio_doctor_payload()
        self.assertFalse(payload["studio_runtime"]["fixture"])

    def test_defaults_match_cli_and_model_menu(self) -> None:
        providers = [
            {"provider": "grok", "subscription": True},
            {"provider": "codex", "subscription": True},
        ]
        rows = studio_server.annotate_studio_providers(providers)
        self.assertEqual(rows[0]["provider"], "codex")
        self.assertEqual(studio_server.resolve_studio_provider("auto", providers), "codex")
        self.assertEqual(studio_server.resolve_studio_provider("grok", providers), "grok")
        models = studio_server.studio_models_payload()["models"]
        self.assertEqual((models[0]["provider"], models[0]["model"]), ("codex", "codex-native-default"))
        self.assertEqual(models[0]["display_name"], NATIVE_SELECTION_CONTEXT["model_display_name"])
        self.assertFalse(models[0]["can_pin_model"])
        self.assertTrue(any(row["provider"] == "codex" and row["model"] == "gpt-image-2" for row in models))
        self.assertFalse(any(row["model"] in {"gpt-image-1", "grok-imagine-image-quality"} for row in models))
        self.assertEqual({row["provider"] for row in models if row["model"] == "gemini-nano-banana-2.1"}, {"gemini"})

    def test_brief_jobs_include_native_selection_context_without_model_evidence(self) -> None:
        providers = [{"provider": "codex", "subscription": True, "default_model": "codex-native-default"}]
        handler = studio_server.Handler.__new__(studio_server.Handler)
        handler.path = "/api/brief"
        handler.headers = {"Host": "localhost"}
        with patch.dict(os.environ, {"LOCAL_IMAGE_GEN_STUDIO_FIXTURE": ""}), patch.object(
            studio_server, "current_studio_providers", return_value=providers
        ), patch.object(studio_server, "load_project", return_value=None), patch.object(
            handler, "_guard", return_value=True
        ), patch.object(handler, "_read_json", return_value={"prompt": "synthetic", "provider": "auto"}), patch.object(
            handler, "_send"
        ) as send:
            handler.do_POST()
        self.assertEqual(send.call_args.args[0], 200)
        payload = json.loads(send.call_args.args[1])
        self.assertTrue(payload["success"])
        self.assertTrue(payload["jobs"])
        for job in payload["jobs"]:
            self.assertEqual(job["provider"], "codex")
            self.assertEqual(job["model"], "codex-native-default")
            self.assertEqual({key: job[key] for key in NATIVE_SELECTION_CONTEXT}, NATIVE_SELECTION_CONTEXT)
            self.assertIsNone(job.get("model_reported"))

    def test_confirmation_recomputes_selection_context_for_the_current_route(self) -> None:
        providers = [
            {"provider": "codex", "subscription": True, "default_model": "codex-native-default"},
            {"provider": "openai", "api_key": True, "default_model": "gpt-image-2"},
        ]
        native_job = {"provider": "auto", "model": "codex-native-default", "aspect": "1:1", "prompt": "synthetic"}
        with patch.dict(os.environ, {"LOCAL_IMAGE_GEN_STUDIO_FIXTURE": ""}), patch.object(
            studio_server, "current_studio_providers", return_value=providers
        ):
            native = studio_server.normalize_studio_jobs([{**native_job, "image_family": "stale"}])[0]
            self.assertEqual(native["provider"], "codex")
            self.assertEqual({key: native[key] for key in NATIVE_SELECTION_CONTEXT}, NATIVE_SELECTION_CONTEXT)
            for provider in ("codex", "openai"):
                with self.subTest(provider=provider):
                    legacy = studio_server.normalize_studio_jobs([{
                        **native, "provider": provider, "model": "gpt-image-2"
                    }])[0]
                    self.assertEqual(legacy["provider"], provider)
                    self.assertEqual(legacy["model"], "gpt-image-2")
                    self.assertTrue(all(legacy[key] is None for key in NATIVE_SELECTION_CONTEXT))

    def test_batch_selection_context_survives_disk_reload_and_public_response(self) -> None:
        batch_id = "abcdef012345"
        result = {"success": True, "model_reported": None, "model_evidence": "unknown"}
        record = {
            "id": batch_id,
            "mode": "single",
            "status": "done",
            "jobs": [{
                "id": "native-job", "status": "done", "provider": "codex",
                "model": "codex-native-default", "result": result,
                **NATIVE_SELECTION_CONTEXT,
            }],
        }
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            studio_server, "BATCH_DIR", Path(tmp) / ".batches"
        ), patch.object(studio_server, "_BATCHES", {}), patch.object(
            studio_server, "_REQUEST_INDEX", {}
        ), patch.object(studio_server, "_BATCHES_LOADED", False):
            studio_server.persist_batch(record)
            saved = json.loads((studio_server.BATCH_DIR / f"{batch_id}.json").read_text(encoding="utf-8"))
            self.assertEqual({key: saved["jobs"][0][key] for key in NATIVE_SELECTION_CONTEXT}, NATIVE_SELECTION_CONTEXT)
            self.assertEqual(studio_server._BATCHES, {})
            public = studio_server.get_batch(batch_id)
            self.assertEqual({key: studio_server._BATCHES[batch_id]["jobs"][0][key] for key in NATIVE_SELECTION_CONTEXT}, NATIVE_SELECTION_CONTEXT)
            self.assertEqual({key: public["jobs"][0][key] for key in NATIVE_SELECTION_CONTEXT}, NATIVE_SELECTION_CONTEXT)
            self.assertIsNone(public["results"][0]["model_reported"])
            self.assertEqual(public["results"][0]["model_evidence"], "unknown")

    def test_native_confirmation_keeps_studio_four_reference_boundary(self) -> None:
        providers = [{"provider": "codex", "subscription": True, "default_model": "codex-native-default"}]
        job = {"provider": "codex", "model": "codex-native-default", "aspect": "1:1", "prompt": "synthetic", "images": ["synthetic.png"] * 4}
        with patch.dict(os.environ, {"LOCAL_IMAGE_GEN_STUDIO_FIXTURE": ""}), patch.object(
            studio_server, "current_studio_providers", return_value=providers
        ), patch.object(studio_server, "reference_image_path"):
            rows = studio_server.normalize_studio_jobs([job])
            self.assertEqual(len(rows[0]["images"]), 4)
            self.assertEqual(studio_server._load_image_contract().provider_capability("codex", "codex-native-default")["max_reference_images"], 5)
            with self.assertRaisesRegex(ValueError, "最多可带 4"):
                studio_server.normalize_studio_jobs([{**job, "images": job["images"] + ["synthetic.png"]}])
            with self.assertRaisesRegex(ValueError, "含系列前一张"):
                studio_server.normalize_studio_jobs([job, {**job, "chain_prev": True}], mode="series")

    def test_native_selection_context_round_trips_through_cropped_and_original_receipts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = root / "images" / "native.png"
            cropped = original.with_name("native-16x9.png")
            original.parent.mkdir(parents=True)
            for path in (original, cropped):
                path.write_bytes(studio_server.fixture_png_bytes())
            with patch.object(studio_server, "OUTPUTS", root):
                result = studio_server.stamp_job_meta(
                    {"success": True, "provider": "codex", "model": "codex-native-default", "model_reported": None, "model_evidence": "unknown", "image": str(cropped), "cropped_from": str(original)},
                    {"provider": "codex", "model": "codex-native-default"},
                    "synthetic",
                )
                studio_server.persist_result_receipts(result)
                for path in (original, cropped):
                    with self.subTest(path=path.name):
                        receipt = studio_server.load_receipt(path)
                        self.assertEqual({key: receipt[key] for key in NATIVE_SELECTION_CONTEXT}, NATIVE_SELECTION_CONTEXT)
                        item = studio_server.media_item(path)
                        self.assertEqual({key: item[key] for key in NATIVE_SELECTION_CONTEXT}, NATIVE_SELECTION_CONTEXT)
                        self.assertEqual(item["model_requested"], "codex-native-default")
                        self.assertIsNone(item["model_reported"])
                        self.assertEqual(item["model_evidence"], "unknown")

    def test_legacy_result_and_explicit_null_receipt_clear_native_selection_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = root / "images" / "native.png"
            cropped = original.with_name("native-16x9.png")
            original.parent.mkdir(parents=True)
            for path in (original, cropped):
                path.write_bytes(studio_server.fixture_png_bytes())
            with patch.object(studio_server, "OUTPUTS", root):
                native = {"provider": "codex", "model_requested": "codex-native-default", **NATIVE_SELECTION_CONTEXT}
                for path in (original, cropped):
                    studio_server.write_media_receipt(path, native)
                legacy = studio_server.stamp_job_meta(
                    {**native, "success": True, "provider": "openai", "model": "gpt-image-2", "model_reported": None, "model_evidence": "unknown"},
                    {"provider": "openai", "model": "gpt-image-2", **NATIVE_SELECTION_CONTEXT},
                    "synthetic",
                )
                self.assertTrue(all(legacy[key] is None for key in NATIVE_SELECTION_CONTEXT))
                studio_server.write_media_receipt(cropped, legacy)
                # The cropped receipt must override its native parent's context.
                item = studio_server.media_item(cropped)
                self.assertEqual(item["model_requested"], "gpt-image-2")
                self.assertEqual(item["provider"], "openai")
                self.assertTrue(all(item[key] is None for key in NATIVE_SELECTION_CONTEXT))
                studio_server.write_media_receipt(original, {key: None for key in NATIVE_SELECTION_CONTEXT})
                receipt = studio_server.read_sidecar(original)
                self.assertTrue(all(receipt[key] is None for key in NATIVE_SELECTION_CONTEXT))

    def test_missing_catalog_cannot_recreate_unsafe_compatibility_rows(self) -> None:
        with patch.object(studio_server, "_load_image_contract", return_value=None):
            payload = studio_server.studio_models_payload()
        self.assertFalse(payload["success"])
        self.assertEqual(payload["models"], [])
        self.assertIn("目录不可用", payload["error"])

    def test_nb21_confirmation_uses_its_route_and_reference_limit(self) -> None:
        providers = [
            {"provider": "codex", "subscription": True, "default_model": "gpt-image-2"},
            {"provider": "gemini", "api_key": True, "default_model": "gemini-3.1-flash-image"},
        ]
        job = {"provider": "auto", "model": "gemini-nano-banana-2.1", "aspect": "3:2", "resolution": "4k", "prompt": "synthetic", "images": ["synthetic.png"] * 4}
        with patch.dict(os.environ, {"LOCAL_IMAGE_GEN_STUDIO_FIXTURE": ""}), patch.object(
            studio_server, "current_studio_providers", return_value=providers
        ), patch.object(studio_server, "reference_image_path"):
            rows = studio_server.normalize_studio_jobs([job])
            self.assertEqual(rows[0]["provider"], "gemini")
            self.assertEqual(rows[0]["resolution"], "4k")
            self.assertEqual(len(rows[0]["images"]), 4)
            with self.assertRaisesRegex(ValueError, "最多可带 4"):
                studio_server.normalize_studio_jobs([{**job, "images": job["images"] + ["synthetic.png"]}])
            with self.assertRaisesRegex(ValueError, "含系列前一张"):
                studio_server.normalize_studio_jobs([job, {**job, "chain_prev": True}], mode="series")

    def test_confirm_honors_explicit_model_route_and_model_canvas_limits(self) -> None:
        providers = [
            {"provider": "codex", "subscription": True, "default_model": "gpt-image-2"},
            {"provider": "openai", "api_key": True, "default_model": "gpt-image-2"},
            {"provider": "gemini", "api_key": True, "default_model": "gemini-3.1-flash-image"},
        ]
        with patch.dict(os.environ, {"LOCAL_IMAGE_GEN_STUDIO_FIXTURE": ""}), patch.object(
            studio_server, "current_studio_providers", return_value=providers
        ):
            rows = studio_server.normalize_studio_jobs([{
                "provider": "auto", "model": "gpt-image-2.6-flare", "aspect": "3:2", "prompt": "synthetic"
            }])
            self.assertEqual(rows[0]["provider"], "openai")
            with self.assertRaisesRegex(ValueError, "不支持 2:1"):
                studio_server.normalize_studio_jobs([{
                    "provider": "gemini", "model": "gemini-3.1-flash-lite-image", "aspect": "2:1", "prompt": "synthetic"
                }])

    def test_version_doctor_payload_preserves_live_update_check(self) -> None:
        with patch.object(
            studio_server, "run_cli", return_value={"success": True, "providers": []}
        ) as fake_cli:
            studio_server.studio_doctor_payload(skip_update_check=False)
        fake_cli.assert_called_once_with(["doctor"], timeout=25, skip_update_check=False)

    def test_open_failure_does_not_abort(self) -> None:
        with patch.object(studio_server, "ThreadingHTTPServer") as fake_http, patch.object(
            studio_server.webbrowser, "open", side_effect=RuntimeError("no display")
        ), patch.object(studio_server, "IMAGE_DIR") as fake_dir:
            fake_dir.mkdir = lambda **kwargs: None
            fake_http.return_value.serve_forever.return_value = None
            self.assertEqual(studio_server.main([]), 0)


if __name__ == "__main__":
    unittest.main()
