from __future__ import annotations

import base64
import datetime as dt
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SKILL_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = SKILL_ROOT / "scripts" / "local_image_gen.py"
SPEC = importlib.util.spec_from_file_location("local_image_gen_under_test", MODULE_PATH)
assert SPEC and SPEC.loader
image_gen = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = image_gen
SPEC.loader.exec_module(image_gen)


def make_jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256"}).encode()).decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{header}.{body}.signature"


class CatalogTests(unittest.TestCase):
    def test_aliases_resolve(self) -> None:
        self.assertEqual(image_gen.canonical_model("imagine-2"), "grok-imagine-image-2.0")
        self.assertEqual(image_gen.canonical_model("nano-banana"), "gemini-3.1-flash-image")
        self.assertEqual(image_gen.canonical_model("gpt-image-2"), "gpt-image-2")

    def test_catalog_provider(self) -> None:
        self.assertEqual(image_gen.catalog_provider("grok-imagine"), "grok")
        self.assertEqual(image_gen.catalog_provider("nano-banana-pro"), "antigravity")
        self.assertEqual(image_gen.catalog_provider("gpt-image-2"), "codex")

    def test_gemini_legacy_and_lite_models_do_not_advertise_fake_2k_or_4k(self) -> None:
        self.assertEqual(image_gen.MODEL_CATALOG["gemini-2.5-flash-image"]["resolutions"], ("1k",))
        self.assertEqual(image_gen.MODEL_CATALOG["gemini-3.1-flash-lite-image"]["resolutions"], ("1k",))

    def test_gemini_ga_id_and_pinned_openai_snapshot_are_preserved(self) -> None:
        self.assertEqual(image_gen.canonical_model("gemini-2.5-flash-image-preview"), "gemini-2.5-flash-image")
        self.assertEqual(image_gen.canonical_model("gpt-image-2.5-sunburst-2026-09-08"), "gpt-image-2.5-sunburst-2026-09-08")
        self.assertEqual(image_gen.canonical_model("nano-banana-2.1"), "gemini-nano-banana-2.1")

    def test_unavailable_catalog_models_fail_before_credentials_or_output(self) -> None:
        for model, status in (("gpt-image-1", "retired"), ("imagine-pro", "retired"), ("grok-imagine-image-pro", "retired")):
            with self.subTest(model=model):
                args = image_gen.parse_args(["sample", "--model", model, "--dry-run"])
                with patch.object(image_gen, "env_search_files", side_effect=AssertionError("no credential search")), \
                     patch.object(image_gen, "prepare_output", side_effect=AssertionError("no output write")), \
                     patch.object(image_gen, "compile_job_prompt", side_effect=AssertionError("no text inference")):
                    with self.assertRaisesRegex(image_gen.ImageGenError, status):
                        image_gen.run_job(args)

    def test_known_model_cannot_be_sent_to_an_unverified_transport(self) -> None:
        args = image_gen.parse_args(["sample", "--provider", "codex", "--model", "gpt-image-2.6-flare", "--dry-run"])
        with patch.object(image_gen, "env_search_files", side_effect=AssertionError("no credential search")):
            with self.assertRaisesRegex(image_gen.ImageGenError, "not supported with codex"):
                image_gen.run_job(args)

    def test_official_models_dry_run_preserves_request_id_without_identity_claim(self) -> None:
        models = [name for name, row in image_gen.MODEL_CATALOG.items()
                  if row["provider"] == "openai" and row["lifecycle"]["status"] == "active"]
        self.assertIn("gpt-image-2.6-sunburst", models)
        self.assertIn("gpt-image-2.6-flare", models)
        for model in models:
            with self.subTest(model=model):
                args = image_gen.parse_args(["sample", "--provider", "openai", "--model", model, "--raw", "--dry-run"])
                with patch.object(image_gen, "env_search_files", return_value=[]), \
                     patch.object(image_gen, "first_env", return_value=None), \
                     patch.object(image_gen, "prepare_output", return_value=(Path("/unused.png"), None)), \
                     patch.object(image_gen, "http_request", side_effect=AssertionError("no image inference")):
                    result = image_gen.run_job(args)
                self.assertEqual(result["request"]["model"], model)
                self.assertEqual(result["model_requested"], model)
                self.assertIsNone(result["model_reported"])
                self.assertEqual(result["model_evidence"], "unknown")
                self.assertNotIn("response_format", result["request"])

    def test_runtime_rejects_a_resolution_the_selected_model_does_not_support(self) -> None:
        legacy = image_gen.parse_args(
            ["test", "--provider", "gemini", "--model", "gemini-2.5-flash-image-preview", "--resolution", "2k", "--dry-run"]
        )
        with self.assertRaisesRegex(image_gen.ImageGenError, "does not support resolution"):
            image_gen.run_job(legacy)

        codex = image_gen.parse_args(
            ["test", "--provider", "codex", "--model", "gpt-image-2", "--resolution", "4k", "--dry-run"]
        )
        with self.assertRaisesRegex(image_gen.ImageGenError, "does not support resolution"):
            image_gen.run_job(codex)

    def test_gemini_rejects_model_specific_unsupported_aspect_before_output(self) -> None:
        for model in ("gemini-2.5-flash-image", "gemini-3.1-flash-lite-image"):
            with self.subTest(model=model):
                args = image_gen.parse_args(["sample", "--provider", "gemini", "--model", model, "--aspect", "2:1", "--resolution", "1k", "--dry-run"])
                with patch.object(image_gen, "env_search_files", return_value=[]), \
                     patch.object(image_gen, "prepare_output", side_effect=AssertionError("no output write")), \
                     patch.object(image_gen, "http_request", side_effect=AssertionError("no image inference")):
                    with self.assertRaisesRegex(image_gen.ImageGenError, "does not support aspect ratio 2:1"):
                        image_gen.run_job(args)

    def test_gemini_high_quality_mapping_respects_one_k_only_models(self) -> None:
        for model in ("gemini-2.5-flash-image", "gemini-3.1-flash-lite-image"):
            for resolution in ([], ["--resolution", "1k"]):
                with self.subTest(model=model, resolution=resolution):
                    args = image_gen.parse_args(["sample", "--provider", "gemini", "--model", model, "--quality", "high", "--raw", "--dry-run", *resolution])
                    with patch.object(image_gen, "env_search_files", return_value=[]), \
                         patch.object(image_gen, "first_env", return_value=None), \
                         patch.object(image_gen, "prepare_output", return_value=(Path("/unused.png"), None)), \
                         patch.object(image_gen, "http_request", side_effect=AssertionError("no image inference")):
                        result = image_gen.run_job(args)
                    self.assertEqual(result["request"]["generationConfig"]["imageConfig"]["imageSize"], "1K")
                    if not resolution:
                        self.assertTrue(any("requested 1K" in note for note in result["notes"]))

    def test_explicit_gemini_resolution_wins_over_quality_mapping(self) -> None:
        self.assertEqual(image_gen.map_gemini_image_size("high", "1k"), "1K")
        self.assertEqual(image_gen.map_gemini_image_size("low", "4k"), "4K")


class AspectAndQualityTests(unittest.TestCase):
    def test_aspect_aliases(self) -> None:
        self.assertEqual(image_gen.normalize_aspect("square"), "1:1")
        self.assertEqual(image_gen.normalize_aspect("16:9"), "16:9")
        self.assertEqual(image_gen.normalize_aspect("landscape"), "16:9")

    def test_codex_size_mapping(self) -> None:
        self.assertEqual(image_gen.nearest_codex_size("16:9", None), "1536x1024")
        self.assertEqual(image_gen.nearest_codex_size("9:16", None), "1024x1536")
        self.assertEqual(image_gen.nearest_codex_size(None, "1920x1080"), "1536x1024")

    def test_grok_high_quality_upgrades_resolution(self) -> None:
        quality, resolution, notes = image_gen.map_grok_quality("high", None)
        self.assertEqual(quality, "medium")
        self.assertEqual(resolution, "2k")
        self.assertTrue(notes)

    def test_grok_rejects_4k(self) -> None:
        with self.assertRaises(image_gen.ImageGenError):
            image_gen.map_grok_quality("auto", "4k")

    def test_gemini_image_size(self) -> None:
        self.assertEqual(image_gen.map_gemini_image_size("high", None), "2K")
        self.assertEqual(image_gen.map_gemini_image_size("auto", "4k"), "4K")
        self.assertEqual(image_gen.map_gemini_image_size("low", None), "1K")


class RequestShapeTests(unittest.TestCase):
    def test_codex_text_request(self) -> None:
        body = image_gen.build_codex_request("cover", "gpt-image-2", "1024x1024", "high", [])
        self.assertEqual(body["tools"][0]["size"], "1024x1024")
        self.assertEqual(body["tools"][0]["quality"], "high")
        self.assertEqual(body["tool_choice"]["mode"], "required")

    def test_grok_edit_payload_uses_data_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "draft.png"
            path.write_bytes(b"\x89PNG\r\n\x1a\n")
            payload = image_gen.grok_image_payload(
                "sketch",
                "grok-imagine-image-2.0",
                "16:9",
                "medium",
                "2k",
                1,
                [str(path)],
            )
            self.assertEqual(payload["aspect_ratio"], "16:9")
            self.assertNotIn("size", payload)
            self.assertEqual(payload["resolution"], "2k")
            self.assertTrue(payload["image"]["url"].startswith("data:image/"))
            self.assertNotIn("images", payload)

    def test_grok_two_refs_use_images_field_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            one = Path(tmp) / "a.png"
            two = Path(tmp) / "b.png"
            one.write_bytes(b"\x89PNG\r\n\x1a\n")
            two.write_bytes(b"\x89PNG\r\n\x1a\n")
            payload = image_gen.grok_image_payload(
                "lock face",
                "grok-imagine-image-2.0",
                "3:4",
                "high",
                "2k",
                1,
                [str(one), str(two)],
            )
            self.assertNotIn("image", payload)
            self.assertEqual(len(payload["images"]), 2)
            self.assertTrue(payload["images"][0]["url"].startswith("data:image/"))

    def test_portrait_payload_keeps_aspect_without_pixel_size(self) -> None:
        payload = image_gen.grok_image_payload(
            "wardrobe",
            "grok-imagine-image-2.0",
            "9:16",
            "medium",
            "2k",
            1,
            [],
        )
        self.assertEqual(payload["aspect_ratio"], "9:16")
        self.assertNotIn("size", payload)

    def test_custom_base_payload_pins_pixel_size(self) -> None:
        payload = image_gen.grok_image_payload(
            "wardrobe",
            "grok-imagine-image-2.0",
            "9:16",
            "medium",
            "2k",
            1,
            [],
            base_url="https://proxy.example/v1",
        )
        self.assertEqual(payload["size"], "1152x2048")


class DimensionTests(unittest.TestCase):
    def test_pixel_size_for_aspect(self) -> None:
        self.assertEqual(image_gen.pixel_size_for_aspect("9:16", "2k"), "1152x2048")
        self.assertEqual(image_gen.pixel_size_for_aspect("16:9", "2k"), "2048x1152")
        self.assertEqual(image_gen.pixel_size_for_aspect("1:1", "1k"), "1024x1024")

    def test_assert_saved_aspect_rejects_landscape_for_portrait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wide.png"
            path.write_bytes(_minimal_png(2048, 1152))
            with self.assertRaises(image_gen.ImageGenError) as ctx:
                image_gen.assert_saved_aspect([path], "9:16")
            self.assertIn("16:9", str(ctx.exception))

    def test_assert_saved_aspect_accepts_requested_or_mapped_ratio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "banner.png"
            path.write_bytes(_minimal_png(1672, 941))
            image_gen.assert_saved_aspect([path], "16:9", "3:2")

    def test_assert_saved_aspect_accepts_matching_ratio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tall.png"
            path.write_bytes(_minimal_png(1152, 2048))
            image_gen.assert_saved_aspect([path], "9:16")

    def test_assert_saved_aspect_writes_fail_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "square.png"
            path.write_bytes(_minimal_png(1024, 1024))
            with self.assertRaises(image_gen.ImageGenError):
                image_gen.assert_saved_aspect([path], "3:4")
            sidecar = path.with_suffix(".json")
            self.assertTrue(sidecar.is_file())
            payload = json.loads(sidecar.read_text(encoding="utf-8"))
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["actual_aspect"], "1:1")

    def test_aspect_fail_receipt_keeps_seeded_provider_and_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "portrait.png"
            path.write_bytes(_minimal_png(1024, 1024))
            image_gen.write_job_receipt(
                {
                    "success": True,
                    "provider": "codex",
                    "auth": "subscription",
                    "model": "gpt-image-2",
                    "image": str(path),
                    "images": [str(path)],
                    "quality": "high",
                    "prompt": {"original": "cover", "used": "Use case: ads-marketing"},
                }
            )
            with self.assertRaises(image_gen.ImageGenError):
                image_gen.assert_saved_aspect([path], "3:4")
            payload = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["provider"], "codex")
            self.assertEqual(payload["model"], "gpt-image-2")
            self.assertEqual(payload["prompt"]["used"], "Use case: ads-marketing")
            self.assertEqual(payload["actual_aspect"], "1:1")


def _minimal_png(width: int, height: int) -> bytes:
    import struct
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + (b"\x00" * (width * 3)) for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


class TokenTests(unittest.TestCase):
    def test_jwt_expiry(self) -> None:
        expired = dt.datetime.now(dt.timezone.utc).timestamp() - 1000
        valid = dt.datetime.now(dt.timezone.utc).timestamp() + 3600
        self.assertTrue(image_gen.jwt_expired(make_jwt({"exp": expired})))
        self.assertFalse(image_gen.jwt_expired(make_jwt({"exp": valid})))

    def test_iso_expiry(self) -> None:
        past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        future = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        self.assertTrue(image_gen.iso_expired(past))
        self.assertFalse(image_gen.iso_expired(future))


class AuthFileTests(unittest.TestCase):
    def test_atomic_write_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "auth.json"
            image_gen.atomic_write_json(path, {"ok": True})
            self.assertEqual(json.loads(path.read_text()), {"ok": True})
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_grok_entry_nested(self) -> None:
        data = {"https://auth.x.ai::abc": {"key": "token", "refresh_token": "r"}}
        with tempfile.TemporaryDirectory() as tmp:
            original = image_gen.GROK_AUTH_PATH
            try:
                image_gen.GROK_AUTH_PATH = Path(tmp) / "auth.json"
                image_gen.GROK_AUTH_PATH.write_text(json.dumps(data), encoding="utf-8")
                root, key, entry = image_gen.load_grok_entry()
                self.assertEqual(key, "https://auth.x.ai::abc")
                self.assertEqual(entry["key"], "token")
                self.assertEqual(root, data)
            finally:
                image_gen.GROK_AUTH_PATH = original


class GeminiParseTests(unittest.TestCase):
    def test_extracts_inline_image(self) -> None:
        payload = {
            "response": {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "here"},
                                {"inlineData": {"mimeType": "image/png", "data": "A" * 120}},
                            ]
                        }
                    }
                ]
            }
        }
        found = image_gen.extract_gemini_images(payload)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0][1], "image/png")


class SseTests(unittest.TestCase):
    def test_final_image_wins(self) -> None:
        payload = {
            "nested": [{"partial_image_b64": "cGFydGlhbA=="}],
            "response": {"output": [{"type": "image_generation_call", "result": "ZmluYWw="}]},
        }
        finals, partials = image_gen.extract_image_candidates(payload)
        self.assertEqual(finals, ["ZmluYWw="])
        self.assertEqual(partials, ["cGFydGlhbA=="])


class RoutingTests(unittest.TestCase):
    def test_auto_prefers_codex_across_harnesses_but_explicit_choices_win(self) -> None:
        status = [
            {"provider": "grok", "subscription": True, "api_key": False},
            {"provider": "codex", "subscription": True, "api_key": False},
            {"provider": "gemini", "subscription": False, "api_key": True},
        ]
        with patch.object(image_gen, "list_provider_status", return_value=status):
            for harness in (None, "grok", "cursor", "antigravity", "gemini"):
                with self.subTest(harness=harness), patch.object(image_gen, "detect_harness", return_value=harness):
                    self.assertEqual(image_gen.choose_auto_provider(None, []), "codex")
            self.assertEqual(image_gen.resolve_provider("grok", None, []), "grok")
            self.assertEqual(image_gen.resolve_provider("auto", "grok-imagine-image-2.0", []), "grok")
            self.assertEqual(image_gen.resolve_provider("auto", "nano-banana", []), "gemini")

    def test_new_and_future_gpt_image_ids_auto_require_the_official_route(self) -> None:
        status = [
            {"provider": "codex", "subscription": True, "api_key": False},
            {"provider": "openai", "subscription": False, "api_key": True},
        ]
        for model in ("gpt-image-2.6-sunburst", "gpt-image-future-unknown", "chatgpt-image-latest"):
            with self.subTest(model=model), patch.object(image_gen, "list_provider_status", return_value=status):
                self.assertEqual(image_gen.choose_auto_provider(model, []), "openai")
            with patch.object(image_gen, "list_provider_status", return_value=status[:1]):
                with self.assertRaisesRegex(image_gen.ImageGenError, "official OpenAI Images API"):
                    image_gen.choose_auto_provider(model, [])

    def test_auto_uses_model_family(self) -> None:
        original = image_gen.list_provider_status
        original_harness = image_gen.detect_harness
        try:
            image_gen.detect_harness = lambda: None  # type: ignore[method-assign]
            image_gen.list_provider_status = lambda _files: [  # type: ignore[method-assign]
                {"provider": "grok", "subscription": False, "api_key": False},
                {"provider": "codex", "subscription": True, "api_key": False},
                {"provider": "antigravity", "subscription": False, "api_key": False},
                {"provider": "cursor", "subscription": False, "api_key": False},
                {"provider": "gemini", "subscription": False, "api_key": False},
                {"provider": "openai", "subscription": False, "api_key": False},
                {"provider": "xai", "subscription": False, "api_key": False},
            ]
            self.assertEqual(image_gen.choose_auto_provider("gpt-image-2", []), "codex")
            with self.assertRaises(image_gen.ImageGenError):
                image_gen.choose_auto_provider("imagine-2", [])
        finally:
            image_gen.list_provider_status = original  # type: ignore[method-assign]
            image_gen.detect_harness = original_harness  # type: ignore[method-assign]

    def test_auto_prefers_named_family(self) -> None:
        original = image_gen.list_provider_status
        original_harness = image_gen.detect_harness
        try:
            image_gen.detect_harness = lambda: "grok"  # type: ignore[method-assign]
            image_gen.list_provider_status = lambda _files: [  # type: ignore[method-assign]
                {"provider": "grok", "subscription": True, "api_key": False},
                {"provider": "codex", "subscription": True, "api_key": False},
                {"provider": "antigravity", "subscription": True, "api_key": False},
                {"provider": "cursor", "subscription": True, "api_key": False},
                {"provider": "gemini", "subscription": False, "api_key": True},
                {"provider": "openai", "subscription": False, "api_key": False},
                {"provider": "xai", "subscription": False, "api_key": False},
            ]
            self.assertEqual(image_gen.choose_auto_provider("gpt-image-2", []), "codex")
            self.assertEqual(image_gen.choose_auto_provider(None, []), "codex")
            self.assertEqual(image_gen.choose_auto_provider("nano-banana", []), "gemini")
        finally:
            image_gen.list_provider_status = original  # type: ignore[method-assign]
            image_gen.detect_harness = original_harness  # type: ignore[method-assign]

    def test_nano_banana_auto_excludes_cursor(self) -> None:
        original = image_gen.list_provider_status
        original_harness = image_gen.detect_harness
        try:
            image_gen.detect_harness = lambda: None  # type: ignore[method-assign]
            image_gen.list_provider_status = lambda _files: [  # type: ignore[method-assign]
                {"provider": "grok", "subscription": False, "api_key": False},
                {"provider": "codex", "subscription": False, "api_key": False},
                {"provider": "antigravity", "subscription": False, "api_key": False},
                {"provider": "cursor", "subscription": True, "api_key": False},
                {"provider": "gemini", "subscription": False, "api_key": False},
                {"provider": "openai", "subscription": False, "api_key": False},
                {"provider": "xai", "subscription": False, "api_key": False},
            ]
            with self.assertRaises(image_gen.ImageGenError):
                image_gen.choose_auto_provider("nano-banana-pro", [])
        finally:
            image_gen.list_provider_status = original  # type: ignore[method-assign]
            image_gen.detect_harness = original_harness  # type: ignore[method-assign]

    def test_auto_order_excludes_agents(self) -> None:
        original = image_gen.list_provider_status
        original_harness = image_gen.detect_harness
        all_up = [
            {"provider": "grok", "subscription": True, "api_key": False},
            {"provider": "codex", "subscription": True, "api_key": False},
            {"provider": "antigravity", "subscription": True, "api_key": False},
            {"provider": "cursor", "subscription": True, "api_key": False},
            {"provider": "gemini", "subscription": False, "api_key": False},
            {"provider": "openai", "subscription": False, "api_key": False},
            {"provider": "xai", "subscription": False, "api_key": False},
        ]
        try:
            image_gen.detect_harness = lambda: None  # type: ignore[method-assign]
            image_gen.list_provider_status = lambda _files: all_up  # type: ignore[method-assign]
            self.assertEqual(image_gen.choose_auto_provider(None, []), "codex")
            image_gen.list_provider_status = lambda _files: [  # type: ignore[method-assign]
                {**row, "subscription": row["provider"] != "codex"} for row in all_up
            ]
            self.assertEqual(image_gen.choose_auto_provider(None, []), "grok")
            image_gen.list_provider_status = lambda _files: [  # type: ignore[method-assign]
                {
                    **row,
                    "subscription": row["provider"] in {"antigravity", "cursor"},
                }
                for row in all_up
            ]
            with self.assertRaises(image_gen.ImageGenError):
                image_gen.choose_auto_provider(None, [])
            image_gen.list_provider_status = lambda _files: [  # type: ignore[method-assign]
                {**row, "subscription": row["provider"] == "cursor"} for row in all_up
            ]
            with self.assertRaises(image_gen.ImageGenError):
                image_gen.choose_auto_provider(None, [])
        finally:
            image_gen.list_provider_status = original  # type: ignore[method-assign]
            image_gen.detect_harness = original_harness  # type: ignore[method-assign]


class DryRunTests(unittest.TestCase):
    def test_codex_dry_run(self) -> None:
        args = image_gen.parse_args(
            ["cover art", "--provider", "codex", "--aspect-ratio", "16:9", "--quality", "high", "--dry-run"]
        )
        result = image_gen.run_job(args)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["provider"], "codex")
        self.assertTrue(result["experimental"])
        self.assertEqual(result["request"]["size"], "1536x1024")
        self.assertEqual(result["request"]["model"], "gpt-image-2")
        self.assertEqual(result["model_requested"], "codex-native-default")
        self.assertEqual(result["model_selection"], "provider_default")
        self.assertTrue(result["endpoint"].endswith("/images/generations"))
        self.assertNotIn("response_model", result["request"])

    def test_grok_dry_run_maps_high(self) -> None:
        args = image_gen.parse_args(
            ["night city", "--provider", "grok", "--aspect-ratio", "16:9", "--quality", "high", "--dry-run"]
        )
        result = image_gen.run_job(args)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["provider"], "grok")
        self.assertEqual(result["request"]["resolution"], "2k")
        self.assertEqual(result["request"]["quality"], "medium")
        self.assertEqual(result["request"]["aspect_ratio"], "16:9")
        self.assertNotIn("size", result["request"])

    def test_grok_dry_run_keeps_portrait_aspect(self) -> None:
        args = image_gen.parse_args(
            ["wardrobe", "--provider", "grok", "--aspect-ratio", "9:16", "--quality", "high", "--resolution", "2k", "--dry-run"]
        )
        result = image_gen.run_job(args)
        self.assertEqual(result["request"]["aspect_ratio"], "9:16")
        self.assertNotIn("size", result["request"])

    def test_antigravity_dry_run(self) -> None:
        args = image_gen.parse_args(
            ["fox in snow", "--provider", "antigravity", "--aspect-ratio", "3:4", "--resolution", "2k", "--dry-run", "--experimental-agent"]
        )
        result = image_gen.run_job(args)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["provider"], "antigravity")

    def test_agy_is_antigravity_alias(self) -> None:
        args = image_gen.parse_args(
            ["fox in snow", "--provider", "agy", "--aspect-ratio", "3:4", "--resolution", "2k", "--dry-run", "--experimental-agent"]
        )
        result = image_gen.run_job(args)
        self.assertEqual(result["provider"], "antigravity")
        self.assertEqual(result["request"]["model_name"], "gemini-3.1-flash-image")
        self.assertEqual(result["request"]["model_name"], "gemini-3.1-flash-image")
        self.assertEqual(result["request"]["aspect_ratio"], "3:4")
        self.assertEqual(result["request"]["image_size"], "2K")

    def test_cursor_dry_run(self) -> None:
        args = image_gen.parse_args(
            ["poster", "--provider", "cursor", "--aspect-ratio", "16:9", "--quality", "high", "--dry-run", "--experimental-agent"]
        )
        result = image_gen.run_job(args)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["provider"], "cursor")
        self.assertEqual(result["model"], "gemini-3-pro-image")
        self.assertEqual(result["request"]["aspect_ratio"], "16:9")
        self.assertEqual(result["command"][-1], "<prompt>")
        self.assertEqual(result["command"].count("<prompt>"), 1)
        self.assertNotIn("GenerateImage.aspect_ratio:", " ".join(result["command"]))

    def test_official_gemini_pro_dry_run_sends_uppercase_2k(self) -> None:
        args = image_gen.parse_args(
            [
                "studio product square",
                "--provider",
                "gemini",
                "--model",
                "gemini-3-pro-image",
                "--aspect-ratio",
                "1:1",
                "--resolution",
                "2k",
                "--dry-run",
            ]
        )
        result = image_gen.run_job(args)
        config = result["request"]["generationConfig"]
        self.assertEqual(result["provider"], "gemini")
        self.assertEqual(result["model"], "gemini-3-pro-image")
        self.assertEqual(config["imageConfig"]["aspectRatio"], "1:1")
        self.assertEqual(config["imageConfig"]["imageSize"], "2K")
        self.assertTrue(result["endpoint"].endswith("/models/gemini-3-pro-image:generateContent"))
        self.assertIn("generativelanguage.googleapis.com", result["endpoint"])

    def test_explicit_official_providers_fail_closed_without_keys(self) -> None:
        cases = (
            (["poster", "--provider", "gemini", "--model", "gemini-3-pro-image"], "GEMINI_API_KEY"),
            (["poster", "--provider", "openai", "--model", "gpt-image-2"], "OPENAI_API_KEY"),
            (["poster", "--provider", "xai", "--model", "grok-imagine-image-2.0"], "XAI_API_KEY"),
        )
        for argv, marker in cases:
            with self.subTest(provider=argv[2]):
                with patch.dict(os.environ, _env_without_credentials(), clear=True), patch.object(
                    image_gen, "env_search_files", return_value=[]
                ), patch.object(image_gen, "antigravity_auth_available", return_value=True), patch.object(
                    image_gen, "run_antigravity"
                ) as agy, patch.object(image_gen, "run_cursor") as cursor:
                    with self.assertRaises(image_gen.ImageGenError) as ctx:
                        image_gen.run_job(image_gen.parse_args(argv))
                agy.assert_not_called()
                cursor.assert_not_called()
                self.assertIn(marker, str(ctx.exception))


class AgyParseTests(unittest.TestCase):
    def test_copy_to_output_uses_magic_bytes_for_the_final_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "native-output.jpg"
            source.write_bytes(b"\xff\xd8\xff\xe0synthetic-jpeg")

            saved = image_gen.copy_to_output(source, root / "requested.png", overwrite=True)

            self.assertEqual(saved.suffix, ".jpg")
            self.assertEqual(saved.read_bytes(), source.read_bytes())
            self.assertFalse((root / "requested.png").exists())

    def test_copy_to_output_removes_a_native_file_with_the_wrong_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            native = root / "requested.png"
            native.write_bytes(b"\xff\xd8\xff\xe0synthetic-jpeg")

            saved = image_gen.copy_to_output(native, native, overwrite=True)

            self.assertEqual(saved, root / "requested.jpg")
            self.assertTrue(saved.is_file())
            self.assertFalse(native.exists())

    def test_extracts_image_path_from_json(self) -> None:
        payload = {"success": True, "image": "/tmp/cover.png", "nested": {"file_path": "/tmp/other.jpg"}}
        paths = image_gen.extract_image_paths(payload)
        self.assertIn(Path("/tmp/cover.png"), paths)
        self.assertIn(Path("/tmp/other.jpg"), paths)

    def test_worker_prompt_includes_model_and_output(self) -> None:
        output = Path("/tmp/out.png")
        text = image_gen.build_agy_worker_prompt(
            "minimal cover",
            "gemini-3.1-flash-image-preview",
            "16:9",
            "2K",
            [],
            output,
        )
        self.assertIn("generate_image.model_name: gemini-3.1-flash-image", text)
        self.assertIn("generate_image.aspect_ratio: 16:9", text)
        self.assertIn(str(output.resolve()), text)


BASE_ENV_KEYS = (
    "XAI_BASE_URL",
    "XAI_API_BASE",
    "OPENAI_BASE_URL",
    "OPENAI_API_BASE",
    "GEMINI_BASE_URL",
    "GEMINI_API_BASE",
)
API_ENV_KEYS = (
    "XAI_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "NANOBANANA_API_KEY",
    "NANOBANANA_GEMINI_API_KEY",
    "LOCAL_IMAGE_GEN_OPTIMIZE_MODEL",
    "LOCAL_IMAGE_GEN_OPTIMIZE_MODEL_GROK",
    "LOCAL_IMAGE_GEN_OPTIMIZE_MODEL_OPENAI",
    "LOCAL_IMAGE_GEN_OPTIMIZE_MODEL_GEMINI",
)


def _env_without_bases(**extra: str) -> dict:
    cleaned = {key: value for key, value in os.environ.items() if key not in BASE_ENV_KEYS}
    cleaned.update(extra)
    return cleaned


def _env_without_credentials(**extra: str) -> dict:
    blocked = set(BASE_ENV_KEYS) | set(API_ENV_KEYS)
    cleaned = {key: value for key, value in os.environ.items() if key not in blocked}
    cleaned.update(extra)
    return cleaned


class ApiBaseTests(unittest.TestCase):
    def test_official_defaults(self) -> None:
        with patch.dict(os.environ, _env_without_bases(), clear=True):
            openai_base, openai_source = image_gen.resolve_api_base("openai", [])
            xai_base, xai_source = image_gen.resolve_api_base("xai", [])
            gemini_base, gemini_source = image_gen.resolve_api_base("gemini", [])
        self.assertEqual(openai_base, "https://api.openai.com/v1")
        self.assertEqual(openai_source, "official")
        self.assertEqual(xai_base, "https://api.x.ai/v1")
        self.assertEqual(xai_source, "official")
        self.assertEqual(gemini_base, "https://generativelanguage.googleapis.com/v1beta")
        self.assertEqual(gemini_source, "official")

    def test_no_unofficial_default_bases(self) -> None:
        self.assertNotIn("yai", image_gen.PROVIDERS)
        self.assertNotIn("yai", image_gen.ENV_KEY_NAMES)
        self.assertNotIn("yai", image_gen.DEFAULT_MODEL_FOR_PROVIDER)
        self.assertNotIn("yairouter.com", image_gen.GROK_API_BASE)
        self.assertNotIn("yairouter.com", image_gen.OPENAI_API_BASE)
        self.assertNotIn("yairouter.com", image_gen.GEMINI_API_BASE)
        with self.assertRaises(image_gen.ImageGenError):
            image_gen.resolve_api_base("yai", [])

    def test_custom_env_and_flag(self) -> None:
        with patch.dict(os.environ, _env_without_bases(XAI_BASE_URL="https://proxy.example/v1/"), clear=True):
            base, source = image_gen.resolve_api_base("xai", [])
            flagged, flag_source = image_gen.resolve_api_base(
                "xai", [], override="https://other.example/openai"
            )
        self.assertEqual(base, "https://proxy.example/v1")
        self.assertEqual(source, "XAI_BASE_URL")
        self.assertEqual(flagged, "https://other.example/openai")
        self.assertEqual(flag_source, "flag")

    def test_openai_dry_run_uses_official_base(self) -> None:
        with patch.object(image_gen, "env_search_files", return_value=[]), patch.dict(
            os.environ, _env_without_bases(), clear=True
        ):
            result = image_gen.run_job(
                image_gen.parse_args(["cover", "--provider", "openai", "--dry-run"])
            )
        self.assertTrue(result["endpoint"].startswith("https://api.openai.com/v1/"))

    def test_xai_dry_run_honors_base_url_flag(self) -> None:
        with patch.object(image_gen, "env_search_files", return_value=[]), patch.dict(
            os.environ, _env_without_bases(), clear=True
        ):
            result = image_gen.run_job(
                image_gen.parse_args(
                    [
                        "cover",
                        "--provider",
                        "xai",
                        "--dry-run",
                        "--base-url",
                        "https://proxy.example/v1",
                    ]
                )
            )
        self.assertTrue(result["endpoint"].startswith("https://proxy.example/v1/"))
        self.assertEqual(result["auth"], "api_key")

    def test_grok_subscription_ignores_custom_base(self) -> None:
        original = image_gen.grok_auth_available
        try:
            image_gen.grok_auth_available = lambda: True  # type: ignore[method-assign]
            with patch.object(image_gen, "env_search_files", return_value=[]), patch.dict(
                os.environ, _env_without_bases(XAI_BASE_URL="https://proxy.example/v1"), clear=True
            ):
                result = image_gen.run_job(
                    image_gen.parse_args(
                        [
                            "cover",
                            "--provider",
                            "grok",
                            "--dry-run",
                            "--base-url",
                            "https://proxy.example/v1",
                        ]
                    )
                )
        finally:
            image_gen.grok_auth_available = original  # type: ignore[method-assign]
        self.assertEqual(result["auth"], "subscription")
        self.assertTrue(result["endpoint"].startswith("https://api.x.ai/v1/"))

    def test_grok_api_key_uses_custom_base(self) -> None:
        original = image_gen.grok_auth_available
        try:
            image_gen.grok_auth_available = lambda: False  # type: ignore[method-assign]
            with patch.object(image_gen, "env_search_files", return_value=[]), patch.dict(
                os.environ, _env_without_bases(), clear=True
            ):
                result = image_gen.run_job(
                    image_gen.parse_args(
                        [
                            "cover",
                            "--provider",
                            "grok",
                            "--dry-run",
                            "--base-url",
                            "https://proxy.example/v1",
                        ]
                    )
                )
        finally:
            image_gen.grok_auth_available = original  # type: ignore[method-assign]
        self.assertEqual(result["auth"], "api_key")
        self.assertTrue(result["endpoint"].startswith("https://proxy.example/v1/"))

    def test_dotenv_custom_base(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "keys.env"
            path.write_text("OPENAI_BASE_URL=https://custom.proxy/v1\n", encoding="utf-8")
            with patch.dict(os.environ, _env_without_bases(), clear=True):
                base, source = image_gen.resolve_api_base("openai", [path])
        self.assertEqual(base, "https://custom.proxy/v1")
        self.assertEqual(source, "OPENAI_BASE_URL")


class CliContractTests(unittest.TestCase):
    def test_json_stdout_preserves_unicode_with_a_legacy_windows_codec(self) -> None:
        output = io.BytesIO()
        stream = io.TextIOWrapper(output, encoding="cp1252")
        payload = {"model_display_name": "GPT Image 2.6（Codex 原生默认）", "prompt": "中文😀"}
        image_gen.print_json(payload, stream=stream)
        self.assertEqual(json.loads(output.getvalue().decode("ascii")), payload)

    def test_help(self) -> None:
        result = subprocess.run(
            [sys.executable, str(MODULE_PATH), "--help"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for token in (
            "--provider",
            "--model",
            "--aspect-ratio",
            "--quality",
            "--resolution",
            "--list-providers",
            "--base-url",
            "--version",
            "--doctor",
            "--optimize",
            "--prompt-profile",
            "--raw",
            "--mask",
            "doctor",
            "update",
        ):
            self.assertIn(token, result.stdout)
        self.assertNotIn("--update", result.stdout)

    def test_install_script_includes_dsh(self) -> None:
        text = (SKILL_ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("DSH_HOME", text)
        self.assertIn(".dsh}/skills", text)
        self.assertIn("${NAME} doctor", text)
        self.assertIn("${NAME} update", text)

    def test_version(self) -> None:
        result = subprocess.run(
            [sys.executable, str(MODULE_PATH), "--version"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(image_gen.__version__, result.stdout)

    def test_list_models_json(self) -> None:
        result = subprocess.run(
            [sys.executable, str(MODULE_PATH), "--list-models"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        models = {item["model"] for item in payload["models"]}
        self.assertIn("grok-imagine-image-2.0", models)
        self.assertIn("gpt-image-2", models)
        self.assertIn("gemini-3.1-flash-image", models)

    def test_list_providers_json(self) -> None:
        # Exercise the real list command without inspecting the developer's logins.
        output = io.StringIO()
        print_json = image_gen.print_json
        with patch.object(image_gen, "grok_auth_available", return_value=False), \
             patch.object(image_gen, "codex_auth_available", return_value=False), \
             patch.object(image_gen, "antigravity_auth_available", return_value=False), \
             patch.object(image_gen, "cursor_auth_available", return_value=False), \
             patch.object(image_gen, "env_search_files", return_value=[]), \
             patch.object(image_gen, "first_env", return_value=None), \
             patch.object(image_gen, "print_json", side_effect=lambda value: print_json(value, stream=output)):
            self.assertEqual(image_gen.main(["--list-providers"]), 0)
        payload = json.loads(output.getvalue())
        names = {item["provider"] for item in payload["providers"]}
        self.assertEqual(names, {"grok", "codex", "antigravity", "cursor", "gemini", "openai", "xai"})

    def test_list_providers_official_api_bases(self) -> None:
        with patch.dict(os.environ, _env_without_bases(), clear=True), \
             patch.object(image_gen, "grok_auth_available", return_value=False), \
             patch.object(image_gen, "codex_auth_available", return_value=False), \
             patch.object(image_gen, "antigravity_auth_available", return_value=False), \
             patch.object(image_gen, "cursor_auth_available", return_value=False), \
             patch.object(image_gen, "first_env", return_value=None):
            rows = {item["provider"]: item for item in image_gen.list_provider_status([])}
        self.assertEqual(rows["openai"]["api_base"], "https://api.openai.com/v1")
        self.assertEqual(rows["openai"]["api_base_source"], "official")
        self.assertEqual(rows["xai"]["api_base"], "https://api.x.ai/v1")
        self.assertEqual(rows["xai"]["api_base_source"], "official")
        self.assertEqual(rows["gemini"]["api_base"], "https://generativelanguage.googleapis.com/v1beta")
        self.assertTrue(rows["codex"]["experimental"])
        self.assertNotIn("yai", rows)


class PromptCompileCliTests(unittest.TestCase):
    def test_profile_wraps_without_text_model(self) -> None:
        result = image_gen.run_job(
            image_gen.parse_args(
                [
                    "蓝白极简课程封面",
                    "--provider",
                    "grok",
                    "--prompt-profile",
                    "cover",
                    "--aspect-ratio",
                    "16:9",
                    "--dry-run",
                ]
            )
        )
        self.assertIn("蓝白极简课程封面", result["prompt_used"])
        self.assertIn("editorial cover", result["prompt_used"])
        self.assertIn("wide landscape", result["prompt_used"])
        self.assertNotIn("16:9", result["prompt_used"])
        self.assertEqual(result["prompt"]["profile"], "cover")
        self.assertFalse(result["prompt"]["optimize"]["applied"])
        self.assertEqual(result["request"]["prompt"], result["prompt_used"])

    def test_raw_beats_profile(self) -> None:
        result = image_gen.run_job(
            image_gen.parse_args(
                [
                    "原文封面",
                    "--provider",
                    "openai",
                    "--prompt-profile",
                    "cover",
                    "--raw",
                    "--dry-run",
                ]
            )
        )
        self.assertEqual(result["prompt_used"], "原文封面")
        self.assertIsNone(result["prompt"]["profile"])
        self.assertEqual(result["prompt"]["optimize"]["skipped_reason"], "raw")

    def test_optimize_auto_skips_without_text_backend(self) -> None:
        original = image_gen.grok_auth_available
        try:
            image_gen.grok_auth_available = lambda: False  # type: ignore[method-assign]
            with patch.object(image_gen, "env_search_files", return_value=[]), patch.dict(
                os.environ, _env_without_credentials(), clear=True
            ):
                result = image_gen.run_job(
                    image_gen.parse_args(
                        [
                            "封面",
                            "--provider",
                            "grok",
                            "--optimize",
                            "auto",
                            "--dry-run",
                        ]
                    )
                )
        finally:
            image_gen.grok_auth_available = original  # type: ignore[method-assign]
        self.assertEqual(result["prompt_used"], "封面")
        self.assertFalse(result["prompt"]["optimize"]["applied"])
        self.assertEqual(result["prompt"]["optimize"]["skipped_reason"], "no_text_backend")

    def test_optimize_on_without_backend_fails(self) -> None:
        original = image_gen.grok_auth_available
        try:
            image_gen.grok_auth_available = lambda: False  # type: ignore[method-assign]
            with patch.object(image_gen, "env_search_files", return_value=[]), patch.dict(
                os.environ, _env_without_credentials(), clear=True
            ):
                with self.assertRaises(image_gen.ImageGenError) as ctx:
                    image_gen.run_job(
                        image_gen.parse_args(
                            ["封面", "--provider", "grok", "--optimize", "on", "--dry-run"]
                        )
                    )
        finally:
            image_gen.grok_auth_available = original  # type: ignore[method-assign]
        self.assertIn("text backend", str(ctx.exception))

    def test_optimize_auto_uses_mocked_compiler(self) -> None:
        compiled = "A calm editorial cover in powder-blue negative space. No text, letters, logos, or watermarks."
        original = image_gen.grok_auth_available
        try:
            image_gen.grok_auth_available = lambda: True  # type: ignore[method-assign]
            with patch.object(
                image_gen,
                "invoke_optimize_model",
                return_value=(compiled, "grok-4.6"),
            ), patch.object(
                image_gen,
                "list_optimize_backends",
                return_value=[
                    {
                        "provider": "grok",
                        "auth": "subscription",
                        "token": "t",
                        "base_url": "https://api.x.ai/v1",
                    }
                ],
            ):
                result = image_gen.run_job(
                    image_gen.parse_args(
                        [
                            "封面",
                            "--provider",
                            "grok",
                            "--optimize",
                            "auto",
                            "--aspect-ratio",
                            "16:9",
                            "--dry-run",
                        ]
                    )
                )
        finally:
            image_gen.grok_auth_available = original  # type: ignore[method-assign]
        self.assertTrue(result["prompt"]["optimize"]["applied"])
        self.assertEqual(result["prompt_original"], "封面")
        self.assertEqual(result["prompt_used"], compiled)
        self.assertEqual(result["request"]["prompt"], compiled)
        self.assertEqual(result["prompt"]["optimize"]["text_model"], "grok-4.6")

    def test_optimize_auto_fails_over_after_first_backend_error(self) -> None:
        compiled = "A quiet product still on matte stone. No text, letters, logos, or watermarks."

        def invoke(backend, family, system, user, model_override=None):
            if backend["provider"] == "grok":
                raise image_gen.ImageGenError("Request timed out.")
            return compiled, "gpt-5.6-terra"

        with patch.object(image_gen, "invoke_optimize_model", side_effect=invoke), patch.object(
            image_gen,
            "list_optimize_backends",
            return_value=[
                {"provider": "grok", "auth": "subscription", "token": "t", "base_url": "https://api.x.ai/v1"},
                {"provider": "openai", "auth": "api_key", "token": "k", "base_url": "https://api.openai.com/v1"},
            ],
        ):
            result = image_gen.run_job(
                image_gen.parse_args(
                    ["产品静物", "--provider", "grok", "--optimize", "auto", "--allow-fallback", "--dry-run"]
                )
            )
        self.assertTrue(result["prompt"]["optimize"]["applied"])
        self.assertEqual(result["prompt"]["optimize"]["text_provider"], "openai")
        self.assertEqual(result["prompt_used"], compiled)
        self.assertTrue(any("timed out" in item for item in result.get("notes") or []))

    def test_http_timeout_becomes_image_error(self) -> None:
        with patch.object(image_gen.urllib.request, "urlopen", side_effect=TimeoutError("slow")):
            with self.assertRaises(image_gen.ImageGenError) as ctx:
                image_gen.http_request("https://api.x.ai/v1/chat/completions", body=b"{}")
        self.assertIn("timed out", str(ctx.exception))

    def test_codex_optimize_on_compiles(self) -> None:
        compiled = (
            "Use case: ads-marketing\n"
            "Asset type: cover\n"
            "Primary request: a course cover\n"
            "Constraints: no logos\n"
        )
        with patch.object(
            image_gen,
            "list_optimize_backends",
            return_value=[
                {
                    "provider": "openai",
                    "auth": "api_key",
                    "token": "k",
                    "base_url": "https://api.openai.com/v1",
                }
            ],
        ), patch.object(
            image_gen,
            "invoke_optimize_model",
            return_value=(compiled, "gpt-5.6-terra"),
        ):
            result = image_gen.run_job(
                image_gen.parse_args(
                    ["封面", "--provider", "codex", "--optimize", "on", "--dry-run"]
                )
            )
        self.assertTrue(result["prompt"]["optimize"]["applied"])
        self.assertIn("Use case:", result["prompt_used"])
        self.assertEqual(result["prompt"]["optimize"]["family"], "gpt_image")

    def test_openai_edit_dry_run_is_multipart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "draft.png"
            path.write_bytes(b"\x89PNG\r\n\x1a\n")
            result = image_gen.run_job(
                image_gen.parse_args(
                    [
                        "保留主体",
                        "--provider",
                        "openai",
                        "-i",
                        str(path),
                        "--dry-run",
                    ]
                )
            )
        self.assertTrue(result["endpoint"].endswith("/images/edits"))
        self.assertEqual(result["request"]["transport"], "multipart")
        self.assertEqual(result["request"]["image_count"], 1)

    def test_mask_rejected_off_openai(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "draft.png"
            mask = Path(tmp) / "mask.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n")
            mask.write_bytes(b"\x89PNG\r\n\x1a\n")
            with self.assertRaises(image_gen.ImageGenError) as ctx:
                image_gen.run_job(
                    image_gen.parse_args(
                        [
                            "inpaint",
                            "--provider",
                            "grok",
                            "-i",
                            str(image),
                            "--mask",
                            str(mask),
                            "--dry-run",
                        ]
                    )
                )
        self.assertIn("--mask", str(ctx.exception))

    def test_grok_rejects_four_references(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for index in range(4):
                path = Path(tmp) / f"ref-{index}.png"
                path.write_bytes(b"\x89PNG\r\n\x1a\n")
                paths.extend(["-i", str(path)])
            with self.assertRaises(image_gen.ImageGenError) as ctx:
                image_gen.run_job(
                    image_gen.parse_args(
                        ["edit", "--provider", "grok", "--dry-run", *paths]
                    )
                )
        self.assertIn("at most 3", str(ctx.exception))

    def test_stale_grok_login_falls_through_to_openai(self) -> None:
        compiled = "A quiet ceramic cup on stone. No text, letters, logos, or watermarks."

        def fake_http(url: str, **kwargs):
            self.assertIn("api.openai.com", url)
            self.assertEqual(json.loads(kwargs["body"])["model"], "gpt-5.6-terra")
            return (
                200,
                {"choices": [{"message": {"content": compiled}}]},
                {},
            )

        original = image_gen.grok_auth_available
        try:
            image_gen.grok_auth_available = lambda: True  # type: ignore[method-assign]
            with patch.object(
                image_gen, "refresh_grok_auth", side_effect=image_gen.ImageGenError("expired")
            ), patch.object(image_gen, "http_request", side_effect=fake_http), patch.object(
                image_gen, "env_search_files", return_value=[]
            ), patch.dict(os.environ, _env_without_credentials(OPENAI_API_KEY="sk-test"), clear=True):
                result = image_gen.run_job(
                    image_gen.parse_args(
                        ["封面", "--provider", "grok", "--optimize", "auto", "--allow-fallback", "--dry-run"]
                    )
                )
        finally:
            image_gen.grok_auth_available = original  # type: ignore[method-assign]
        self.assertTrue(result["prompt"]["optimize"]["applied"])
        self.assertEqual(result["prompt"]["optimize"]["text_provider"], "openai")
        self.assertEqual(result["prompt"]["optimize"]["text_model"], "gpt-5.6-terra")
        self.assertEqual(result["prompt_used"], compiled)
        self.assertTrue(any("expired" in item for item in result.get("notes") or []))

    def test_prompt_file_auto_keeps_verbatim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prompt.txt"
            path.write_text("封面", encoding="utf-8")
            result = image_gen.run_job(
                image_gen.parse_args(
                    [
                        "--prompt-file",
                        str(path),
                        "--provider",
                        "openai",
                        "--optimize",
                        "auto",
                        "--dry-run",
                    ]
                )
            )
        self.assertEqual(result["prompt_used"], "封面")
        self.assertEqual(result["prompt"]["optimize"]["skipped_reason"], "prompt_file")

    def test_prompt_file_auto_remaps_labeled_spec_to_imagine(self) -> None:
        compiled = "一枚白蓝火箭斜向穿云，左上留白，没有商标。"
        labeled = (
            "Use case: ads-marketing\n"
            "Asset type: campaign poster\n"
            "Primary request: reusable rocket\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prompt.txt"
            path.write_text(labeled, encoding="utf-8")
            with patch.object(
                image_gen, "invoke_optimize_model", return_value=(compiled, "grok-4.6")
            ), patch.object(
                image_gen,
                "list_optimize_backends",
                return_value=[
                    {
                        "provider": "grok",
                        "auth": "login",
                        "token": "t",
                        "base_url": "https://api.x.ai/v1",
                    }
                ],
            ):
                result = image_gen.run_job(
                    image_gen.parse_args(
                        [
                            "--prompt-file",
                            str(path),
                            "--provider",
                            "grok",
                            "--optimize",
                            "auto",
                            "--dry-run",
                        ]
                    )
                )
        self.assertTrue(result["prompt"]["optimize"]["applied"])
        self.assertEqual(result["prompt"]["optimize"]["adapt_reason"], "family_mismatch")
        self.assertEqual(result["prompt"]["optimize"]["source_format"], "gpt_image")
        self.assertEqual(result["prompt"]["optimize"]["family"], "imagine")
        self.assertEqual(result["prompt_used"], compiled)
        self.assertTrue(
            any("Re-adapting a gpt_image prompt for imagine" in item for item in result.get("notes") or [])
        )

    def test_auto_unusable_output_falls_back(self) -> None:
        with patch.object(
            image_gen, "invoke_optimize_model", return_value=("short", "grok-4.6")
        ), patch.object(
            image_gen,
            "list_optimize_backends",
            return_value=[
                {
                    "provider": "grok",
                    "auth": "api_key",
                    "token": "t",
                    "base_url": "https://api.x.ai/v1",
                }
            ],
        ):
            result = image_gen.run_job(
                image_gen.parse_args(
                    ["封面", "--provider", "grok", "--optimize", "auto", "--dry-run"]
                )
            )
        self.assertFalse(result["prompt"]["optimize"]["applied"])
        self.assertEqual(result["prompt"]["optimize"]["skipped_reason"], "optimize_failed")
        self.assertEqual(result["prompt_used"], "封面")

    def test_invoke_openai_fallback_uses_openai_model(self) -> None:
        captured: dict = {}

        def fake_http(url: str, **kwargs):
            captured["url"] = url
            captured["body"] = json.loads(kwargs["body"])
            return (
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "content": "A quiet ceramic cup on stone. No text, letters, logos, or watermarks."
                            }
                        }
                    ]
                },
                {},
            )

        with patch.object(image_gen, "http_request", side_effect=fake_http):
            _text, model = image_gen.invoke_optimize_model(
                {
                    "provider": "openai",
                    "auth": "api_key",
                    "token": "sk",
                    "base_url": "https://api.openai.com/v1",
                },
                "imagine",
                "sys",
                "user",
            )
        self.assertEqual(model, "gpt-5.6-terra")
        self.assertEqual(captured["body"]["model"], "gpt-5.6-terra")
        self.assertEqual(captured["body"]["reasoning_effort"], "low")

    def test_invoke_grok_uses_low_reasoning(self) -> None:
        captured: dict = {}

        def fake_http(url: str, **kwargs):
            captured["body"] = json.loads(kwargs["body"])
            return (
                200,
                {
                    "choices": [
                        {"message": {"content": "A quiet ceramic cup on stone. No text, letters, logos, or watermarks."}}
                    ]
                },
                {},
            )

        with patch.object(image_gen, "http_request", side_effect=fake_http):
            _text, model = image_gen.invoke_optimize_model(
                {
                    "provider": "grok",
                    "auth": "api_key",
                    "token": "xai",
                    "base_url": "https://api.x.ai/v1",
                },
                "imagine",
                "sys",
                "user",
            )
        self.assertEqual(model, "grok-4.6")
        self.assertEqual(captured["body"]["model"], "grok-4.6")
        self.assertEqual(captured["body"]["reasoning_effort"], "low")

    def test_invoke_gemini_sends_header_not_query_key(self) -> None:
        captured: dict = {}

        def fake_http(url: str, headers=None, **kwargs):
            captured["url"] = url
            captured["headers"] = headers
            return (
                200,
                {
                    "candidates": [
                        {"content": {"parts": [{"text": "雪林里一只狐狸。没有文字、字母、标志或水印。"}]}}
                    ]
                },
                {},
            )

        with patch.object(image_gen, "http_request", side_effect=fake_http):
            image_gen.invoke_optimize_model(
                {
                    "provider": "gemini",
                    "auth": "api_key",
                    "token": "SECRETKEY",
                    "base_url": "https://generativelanguage.googleapis.com/v1beta",
                },
                "nano_banana",
                "sys",
                "user",
            )
        self.assertNotIn("key=", captured["url"])
        self.assertNotIn("SECRETKEY", captured["url"])
        self.assertEqual(captured["headers"]["x-goog-api-key"], "SECRETKEY")

    def test_non_json_error_redacts_gemini_key(self) -> None:
        class FakeHeaders(dict):
            def get_content_charset(self) -> str:
                return "utf-8"

        class FakeResp:
            headers = FakeHeaders()
            status = 200

            def read(self) -> bytes:
                return b"<html>nope</html>"

            def __enter__(self) -> "FakeResp":
                return self

            def __exit__(self, *args: object) -> bool:
                return False

        url = "https://generativelanguage.googleapis.com/v1beta/models/x:generateContent?key=SECRETKEY"
        with patch.object(image_gen.urllib.request, "urlopen", return_value=FakeResp()):
            with self.assertRaises(image_gen.ImageGenError) as ctx:
                image_gen.http_request(url, body=b"{}")
        self.assertNotIn("SECRETKEY", str(ctx.exception))
        self.assertNotIn("key=", str(ctx.exception))
        self.assertIn("generativelanguage.googleapis.com", str(ctx.exception))
        self.assertIn("Non-JSON response", str(ctx.exception))

    def test_http_error_redacts_key_in_body(self) -> None:
        url = "https://generativelanguage.googleapis.com/v1beta/models/x:generateContent"
        body = b'{"error":{"message":"invalid key=SECRETKEY AIzaSyCfakeGoogleKeyValue0123456789"}}'
        err = image_gen.urllib.error.HTTPError(url, 400, "Bad Request", hdrs={}, fp=io.BytesIO(body))

        def fake_urlopen(_request, timeout=0):
            raise err

        with patch.object(image_gen.urllib.request, "urlopen", side_effect=fake_urlopen):
            with self.assertRaises(image_gen.ImageGenError) as ctx:
                image_gen.http_request(url, body=b"{}")
        text = str(ctx.exception)
        self.assertNotIn("SECRETKEY", text)
        self.assertNotIn("AIzaSyCfakeGoogleKeyValue0123456789", text)
        self.assertIn("HTTP 400", text)

    def test_fail_and_error_type_redact_keys(self) -> None:
        leaked = "Non-JSON response from https://x.example/v1?key=SECRETKEY"
        with patch.object(image_gen, "print_json") as printed:
            with self.assertRaises(SystemExit):
                image_gen.fail(leaked, details="Bearer SECRETTOKEN")
        payload = printed.call_args[0][0]
        self.assertNotIn("SECRETKEY", payload["error"])
        self.assertNotIn("SECRETTOKEN", payload["details"])
        self.assertIn("key=***", payload["error"])
        self.assertNotIn("SECRETKEY", str(image_gen.ImageGenError(leaked)))

    def test_extract_gemini_text_skips_thoughts(self) -> None:
        text = image_gen.extract_gemini_text(
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"thought": True, "text": "I should write a fox"},
                                {"text": "雪林狐狸。没有文字、字母、标志或水印。"},
                            ]
                        }
                    }
                ]
            }
        )
        self.assertEqual(text, "雪林狐狸。没有文字、字母、标志或水印。")
        with self.assertRaises(image_gen.ImageGenError):
            image_gen.extract_gemini_text({"candidates": []})

    def test_encode_multipart_includes_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "draft.png"
            path.write_bytes(b"png-bytes")
            boundary, payload = image_gen.encode_multipart({"prompt": "keep subject"}, [("image", path)])
        self.assertIn(boundary.encode(), payload)
        self.assertIn(b'name="prompt"', payload)
        self.assertIn(b'filename="draft.png"', payload)
        self.assertIn(b"png-bytes", payload)


class DyroOptionalTests(unittest.TestCase):
    def test_finds_workspace_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nested = root / "repositories" / "app"
            nested.mkdir(parents=True)
            (root / "dyro.toml").write_text('[workspace]\nname = "demo"\n', encoding="utf-8")
            found = image_gen.find_dyro_workspace(nested)
            self.assertEqual(found, root.resolve())
            self.assertEqual(image_gen.dyro_workspace_name(root), "demo")
            with patch.dict(os.environ, {"LOCAL_IMAGE_GEN_OUTPUTS": str(root / "blobs")}):
                out_dir, workspace = image_gen.default_image_dir(None, nested)
            self.assertEqual(workspace, root.resolve())
            # An explicit store override is a pure sink: no workspace link is created.
            self.assertEqual(out_dir, (root / "blobs").resolve() / "images")
            self.assertFalse((root / "outputs").exists())

    def test_dyro_outputs_symlink_into_share_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "share"
            root = Path(tmp) / "ws"
            nested = root / "repositories" / "app"
            nested.mkdir(parents=True)
            (root / "dyro.toml").write_text('[workspace]\nname = "demo"\n', encoding="utf-8")
            existing = root / "outputs" / "images"
            existing.mkdir(parents=True)
            kept = existing / "kept.png"
            kept.write_bytes(b"\x89PNG\r\n\x1a\n")
            with patch.dict(os.environ, {"LOCAL_IMAGE_GEN_OUTPUTS": "", "LOCAL_IMAGE_GEN_HOME": str(home / "share")}), patch.object(
                image_gen, "default_outputs_home", return_value=home
            ):
                out_dir, workspace = image_gen.default_image_dir(None, nested)
            link = root / "outputs"
            store = home
            self.assertEqual(workspace, root.resolve())
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), store.resolve())
            self.assertEqual(out_dir.resolve(), (store / "images").resolve())
            self.assertTrue((store / "images" / "kept.png").is_file())
            with patch.dict(os.environ, {"LOCAL_IMAGE_GEN_OUTPUTS": "", "LOCAL_IMAGE_GEN_HOME": str(home / "share")}), patch.object(
                image_gen, "default_outputs_home", return_value=home
            ):
                again, _ = image_gen.default_image_dir(None, nested)
            self.assertTrue(link.is_symlink())
            self.assertEqual(again.resolve(), (store / "images").resolve())

    def test_dyro_outputs_symlink_clears_leftover_ds_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "share"
            root = Path(tmp) / "ws"
            nested = root / "repositories" / "app"
            nested.mkdir(parents=True)
            (root / "dyro.toml").write_text('[workspace]\nname = "demo"\n', encoding="utf-8")
            existing = root / "outputs"
            existing.mkdir()
            (existing / ".DS_Store").write_bytes(b"junk")
            (existing / "images").mkdir()
            with patch.dict(os.environ, {"LOCAL_IMAGE_GEN_OUTPUTS": "", "LOCAL_IMAGE_GEN_HOME": str(home / "share")}), patch.object(
                image_gen, "default_outputs_home", return_value=home
            ):
                image_gen.default_image_dir(None, nested)
            link = root / "outputs"
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), home.resolve())

    def test_migrates_legacy_share_generated_images(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            share = Path(tmp) / "share"
            blobs = Path(tmp) / "blobs"
            root = Path(tmp) / "ws"
            nested = root / "repositories" / "app"
            nested.mkdir(parents=True)
            (root / "dyro.toml").write_text('[workspace]\nname = "demo"\n', encoding="utf-8")
            legacy = share / "generated_images" / "demo" / "images"
            legacy.mkdir(parents=True)
            kept = legacy / "old.png"
            kept.write_bytes(b"\x89PNG\r\n\x1a\n")
            with patch.dict(
                os.environ,
                {"LOCAL_IMAGE_GEN_HOME": str(share), "LOCAL_IMAGE_GEN_OUTPUTS": ""},
            ), patch.object(image_gen, "default_outputs_home", return_value=blobs):
                out_dir, workspace = image_gen.default_image_dir(None, nested)
            store = blobs
            self.assertEqual(workspace, root.resolve())
            self.assertTrue((root / "outputs").is_symlink())
            self.assertEqual((root / "outputs").resolve(), store.resolve())
            self.assertEqual(out_dir.resolve(), (store / "images").resolve())
            self.assertTrue((store / "images" / "old.png").is_file())
            self.assertFalse((share / "generated_images" / "demo").exists())
            self.assertFalse((blobs / "demo").exists())

    def test_flattens_nested_workspace_bucket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "blobs"
            root = Path(tmp) / "ws"
            nested = root / "repositories" / "app"
            nested.mkdir(parents=True)
            (root / "dyro.toml").write_text('[workspace]\nname = "demo"\n', encoding="utf-8")
            bucket = home / "demo" / "images"
            bucket.mkdir(parents=True)
            (bucket / "old.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            with patch.dict(os.environ, {"LOCAL_IMAGE_GEN_OUTPUTS": str(home)}):
                out_dir, _ = image_gen.default_image_dir(None, nested)
            self.assertTrue((home / "images" / "old.png").is_file())
            self.assertFalse((home / "demo").exists())
            # The override is a sink: its own nested bucket is flattened, the workspace is untouched.
            self.assertFalse((root / "outputs").exists())
            self.assertEqual(out_dir.resolve(), (home / "images").resolve())

    def test_env_override_never_creates_or_migrates_a_workspace_link(self) -> None:
        """Spec 2026-08-30 N3: an explicit store override must not touch <workspace>/outputs."""
        with tempfile.TemporaryDirectory() as tmp:
            share = Path(tmp) / "share"
            override = Path(tmp) / "override"
            root = Path(tmp) / "ws"
            nested = root / "repositories" / "app"
            nested.mkdir(parents=True)
            (root / "dyro.toml").write_text('[workspace]\nname = "demo"\n', encoding="utf-8")
            plain = root / "outputs" / "images"
            plain.mkdir(parents=True)
            (plain / "real.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            legacy = share / "generated_images" / "demo" / "images"
            legacy.mkdir(parents=True)
            (legacy / "old.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            with patch.dict(
                os.environ, {"LOCAL_IMAGE_GEN_HOME": str(share), "LOCAL_IMAGE_GEN_OUTPUTS": str(override)}
            ):
                out_dir, workspace = image_gen.default_image_dir(None, nested)
            self.assertEqual(workspace, root.resolve())
            self.assertEqual(out_dir.resolve(), (override / "images").resolve())
            self.assertFalse((root / "outputs").is_symlink())
            self.assertTrue((plain / "real.png").is_file(), "workspace images must stay where they are")
            self.assertTrue((legacy / "old.png").is_file(), "legacy share images must not be moved into an override")
            self.assertFalse((override / "images" / "real.png").exists())
            self.assertFalse((override / "images" / "old.png").exists())

    def test_migration_keeps_both_copies_on_name_conflict(self) -> None:
        """Board 2026-08-23 P0-B: a legacy/target name clash must never delete the source."""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "blobs"
            root = Path(tmp) / "ws"
            nested = root / "repositories" / "app"
            nested.mkdir(parents=True)
            (root / "dyro.toml").write_text('[workspace]\nname = "demo"\n', encoding="utf-8")
            bucket = home / "demo" / "images"
            bucket.mkdir(parents=True)
            legacy_bytes = b"\x89PNG\r\n\x1a\nlegacy-version"
            target_bytes = b"\x89PNG\r\n\x1a\ntarget-version"
            (bucket / "same.png").write_bytes(legacy_bytes)
            (home / "images").mkdir(parents=True)
            (home / "images" / "same.png").write_bytes(target_bytes)
            with patch.dict(os.environ, {"LOCAL_IMAGE_GEN_OUTPUTS": str(home)}):
                image_gen.default_image_dir(None, nested)
            kept = home / "images" / "same.png"
            moved = home / "images" / "same.from-legacy.png"
            self.assertTrue(kept.is_file())
            self.assertEqual(kept.read_bytes(), target_bytes)
            self.assertTrue(moved.is_file())
            self.assertEqual(moved.read_bytes(), legacy_bytes)
            self.assertFalse((home / "demo").exists())

    def test_migration_dedupes_identical_conflicting_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "blobs"
            root = Path(tmp) / "ws"
            nested = root / "repositories" / "app"
            nested.mkdir(parents=True)
            (root / "dyro.toml").write_text('[workspace]\nname = "demo"\n', encoding="utf-8")
            bucket = home / "demo" / "images"
            bucket.mkdir(parents=True)
            same_bytes = b"\x89PNG\r\n\x1a\nidentical"
            (bucket / "same.png").write_bytes(same_bytes)
            (home / "images").mkdir(parents=True)
            (home / "images" / "same.png").write_bytes(same_bytes)
            with patch.dict(os.environ, {"LOCAL_IMAGE_GEN_OUTPUTS": str(home)}):
                image_gen.default_image_dir(None, nested)
            self.assertEqual((home / "images" / "same.png").read_bytes(), same_bytes)
            self.assertFalse((home / "images" / "same.from-legacy.png").exists())
            self.assertFalse((home / "demo").exists())

    def test_no_workspace_keeps_cwd_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            start = Path(tmp)
            self.assertIsNone(image_gen.find_dyro_workspace(start))
            out_dir, workspace = image_gen.default_image_dir(None, start)
            self.assertIsNone(workspace)
            self.assertEqual(out_dir, start)

    def test_explicit_out_dir_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "dyro.toml").write_text("[workspace]\nname = \"demo\"\n", encoding="utf-8")
            custom = root / "custom-out"
            out_dir, workspace = image_gen.default_image_dir(custom, root)
            self.assertEqual(out_dir, custom)
            self.assertEqual(workspace, root.resolve())

    def test_write_job_receipt_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "shot.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n")
            result = {
                "success": True,
                "provider": "grok",
                "auth": "subscription",
                "model": "grok-imagine-image-2.0",
                "aspect_ratio": "16:9",
                "image": str(image),
                "images": [str(image)],
                "prompt": {"original": "a lake", "used": "a still lake at dusk"},
            }
            sidecar = image_gen.write_job_receipt(result)
            self.assertIsNotNone(sidecar)
            assert sidecar is not None
            payload = json.loads(sidecar.read_text(encoding="utf-8"))
            self.assertEqual(payload["image"], "shot.png")
            self.assertEqual(payload["provider"], "grok")
            self.assertEqual(payload["prompt"]["used"], "a still lake at dusk")
            self.assertEqual(result["receipt"], str(sidecar))

    def test_write_job_receipt_skips_dry_run(self) -> None:
        self.assertIsNone(image_gen.write_job_receipt({"success": True, "dry_run": True, "image": "x.png"}))

    def test_doctor_json(self) -> None:
        env = os.environ.copy()
        env["LOCAL_IMAGE_GEN_SKIP_UPDATE_CHECK"] = "1"
        result = subprocess.run(
            [sys.executable, str(MODULE_PATH), "--doctor"],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["command"], "doctor")
        self.assertTrue(payload["dyro"]["optional"])
        self.assertIn("output_dir", payload["dyro"])
        self.assertIn("output_store", payload["dyro"])
        self.assertEqual(payload["version"], image_gen.__version__)
        self.assertEqual(payload["cli"], "local-image-gen")
        self.assertEqual(payload["install"]["version"], image_gen.__version__)
        self.assertEqual(payload["install"]["check_error"], "skipped")
        self.assertIsNone(payload["install"]["latest"])
        self.assertIsNone(payload["install"]["update_available"])
        names = {item["provider"] for item in payload["providers"]}
        self.assertIn("grok", names)
        self.assertNotIn("yai", names)

    def test_doctor_subcommand_json(self) -> None:
        env = os.environ.copy()
        env["LOCAL_IMAGE_GEN_SKIP_UPDATE_CHECK"] = "1"
        result = subprocess.run(
            [sys.executable, str(MODULE_PATH), "doctor"],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["command"], "doctor")
        self.assertIn("install", payload)
        self.assertEqual(payload["install"]["check_error"], "skipped")
        self.assertIsNone(payload["install"]["latest"])
        self.assertIsNone(payload["install"]["update_available"])


class LanAddressTests(unittest.TestCase):
    def test_rejects_loopback_and_link_local(self) -> None:
        self.assertFalse(image_gen.is_usable_lan_ipv4("127.0.0.1"))
        self.assertFalse(image_gen.is_usable_lan_ipv4("169.254.1.1"))
        self.assertFalse(image_gen.is_usable_lan_ipv4("0.0.0.0"))
        self.assertFalse(image_gen.is_usable_lan_ipv4("198.18.0.1"))
        self.assertTrue(image_gen.is_usable_lan_ipv4("192.168.1.12"))
        self.assertTrue(image_gen.is_usable_lan_ipv4("10.0.0.4"))

    def test_lan_studio_urls_use_detected_ip(self) -> None:
        with patch.object(image_gen, "lan_ipv4_addresses", return_value=["192.168.1.12"]):
            self.assertEqual(image_gen.lan_studio_urls(8765), ["http://192.168.1.12:8765"])

    def test_lan_studio_urls_placeholder_when_empty(self) -> None:
        with patch.object(image_gen, "lan_ipv4_addresses", return_value=[]):
            self.assertEqual(image_gen.lan_studio_urls(9000), ["http://<this-machine-ip>:9000"])

    def test_cli_lan_banner_prints_ipv4(self) -> None:
        buf = io.StringIO()
        with patch.object(image_gen, "lan_ipv4_addresses", return_value=["10.0.0.8"]), patch(
            "sys.stdout", buf
        ):
            image_gen.print_studio_banner("0.0.0.0", 8765)
        text = buf.getvalue()
        self.assertIn("http://10.0.0.8:8765", text)
        self.assertNotIn("<this-machine-ip>", text)


def _official_git_fake(status_out: str = "", on_pull=None):
    def fake_git(_path, *args, timeout=60):
        if args[:2] == ("status", "--porcelain"):
            return subprocess.CompletedProcess(["git"], 0, status_out, "")
        if args[:3] == ("remote", "get-url", "origin"):
            return subprocess.CompletedProcess(
                ["git"], 0, "https://github.com/DandreYang/local-image-gen.git\n", ""
            )
        if args[:2] == ("rev-parse", "--abbrev-ref"):
            return subprocess.CompletedProcess(["git"], 0, "main\n", "")
        if args[0] == "pull":
            if on_pull is not None:
                on_pull(args)
            return subprocess.CompletedProcess(["git"], 0, "Already up to date.\n", "")
        return subprocess.CompletedProcess(["git"], 1, "", "unexpected")

    return fake_git


class SelfUpdateTests(unittest.TestCase):
    def test_parse_doctor_and_update_commands(self) -> None:
        doctor = image_gen.parse_args(["doctor"])
        self.assertEqual(doctor.command, "doctor")
        self.assertTrue(doctor.doctor)
        flag = image_gen.parse_args(["--doctor"])
        self.assertEqual(flag.command, "doctor")
        update = image_gen.parse_args(["update", "--dry-run"])
        self.assertEqual(update.command, "update")
        self.assertTrue(update.dry_run)
        update_live = image_gen.parse_args(["update"])
        self.assertEqual(update_live.command, "update")
        self.assertFalse(update_live.dry_run)
        job = image_gen.parse_args(["update the poster", "--dry-run"])
        self.assertEqual(job.command, "generate")
        self.assertEqual(job.prompt, "update the poster")
        quoted_doctor = image_gen.parse_args(["doctor a red cross poster", "--dry-run"])
        self.assertEqual(quoted_doctor.command, "generate")
        self.assertEqual(quoted_doctor.prompt, "doctor a red cross poster")

    def test_update_rejects_generate_flags(self) -> None:
        with self.assertRaises(SystemExit):
            image_gen.parse_args(["update", "--provider", "grok"])
        with self.assertRaises(SystemExit):
            image_gen.parse_args(["update", "the", "poster"])
        with self.assertRaises(SystemExit):
            image_gen.parse_args(["--update"])

    def test_published_version_compare(self) -> None:
        self.assertEqual(
            image_gen.parse_published_version('__version__ = "0.1.4"\n'),
            "0.1.4",
        )
        self.assertTrue(image_gen.version_is_newer("0.1.4", "0.1.3"))
        self.assertFalse(image_gen.version_is_newer("0.1.3", "0.1.4"))
        self.assertFalse(image_gen.version_is_newer("0.1.4", "0.1.4"))

    def test_fetch_latest_uses_official_raw(self) -> None:
        captured: dict = {}

        def fake_http(url: str, **kwargs):
            captured["url"] = url
            captured["method"] = kwargs.get("method")
            captured["timeout"] = kwargs.get("timeout")
            captured["expect_json"] = kwargs.get("expect_json")
            return 200, b'__version__ = "9.9.9"\n', {}

        with patch.object(image_gen, "http_request", side_effect=fake_http):
            self.assertEqual(image_gen.fetch_latest_version(), "9.9.9")
        self.assertEqual(captured["method"], "GET")
        self.assertEqual(captured["timeout"], image_gen.UPDATE_CHECK_TIMEOUT)
        self.assertIs(captured["expect_json"], False)
        self.assertEqual(
            captured["url"],
            "https://raw.githubusercontent.com/DandreYang/local-image-gen/main/scripts/local_image_gen.py",
        )

    def test_doctor_payload_records_latest(self) -> None:
        with patch.object(image_gen, "fetch_latest_version", return_value="9.9.9"), patch.object(
            image_gen, "update_check_enabled", return_value=True
        ), patch.object(image_gen, "list_provider_status", return_value=[]):
            payload = image_gen.doctor_payload([])
        self.assertTrue(payload["install"]["update_available"])
        self.assertEqual(payload["install"]["latest"], "9.9.9")
        self.assertIsNone(payload["install"]["check_error"])
        self.assertIn(payload["install"]["source"], {"share", "checkout"})

    def test_update_refuses_nongit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "install.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            with patch.object(image_gen, "package_root", return_value=root):
                with self.assertRaises(image_gen.ImageGenError) as ctx:
                    image_gen.run_update(dry_run=True)
        self.assertIn("Not a git checkout", str(ctx.exception))

    def test_update_refuses_dirty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            (root / "install.sh").write_text("#!/bin/bash\n", encoding="utf-8")

            def fake_git(_path, *args, timeout=60):
                if args[:2] == ("status", "--porcelain"):
                    return subprocess.CompletedProcess(["git"], 0, " M install.sh\n", "")
                return subprocess.CompletedProcess(["git"], 1, "", "unexpected")

            with patch.object(image_gen, "package_root", return_value=root), patch.object(
                image_gen, "git_run", side_effect=fake_git
            ):
                with self.assertRaises(image_gen.ImageGenError) as ctx:
                    image_gen.run_update(dry_run=True)
            self.assertIn("dirty", str(ctx.exception).lower())

    def test_update_dry_run_does_not_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            (root / "install.sh").write_text("#!/bin/bash\necho hi\n", encoding="utf-8")
            installer_cmds = []
            pull_args = []

            def on_pull(args):
                pull_args.append(args)

            def fake_run(cmd, **kwargs):
                installer_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, "would   write wrapper\n", "")

            with patch.object(image_gen, "package_root", return_value=root), patch.object(
                image_gen, "git_run", side_effect=_official_git_fake(on_pull=on_pull)
            ), patch.object(image_gen.subprocess, "run", side_effect=fake_run), patch.object(
                image_gen, "update_check_enabled", return_value=False
            ):
                payload = image_gen.run_update(dry_run=True)
            self.assertTrue(payload["success"])
            self.assertTrue(payload["dry_run"])
            self.assertEqual(payload["command"], "update")
            self.assertEqual(pull_args, [("pull", "--ff-only", "origin", "main", "--dry-run")])
            self.assertEqual(installer_cmds[0][:2], ["bash", str(root / "install.sh")])
            self.assertIn("--dry-run", installer_cmds[0])
            self.assertEqual(payload["steps"][0]["step"], "git pull --ff-only")

    def test_update_refuses_unknown_dirty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            (root / "install.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            calls = []

            def fake_git(_path, *args, timeout=60):
                calls.append(args)
                if args[:2] == ("status", "--porcelain"):
                    return subprocess.CompletedProcess(["git"], 1, "", "index locked")
                return subprocess.CompletedProcess(["git"], 0, "", "")

            with patch.object(image_gen, "package_root", return_value=root), patch.object(
                image_gen, "git_run", side_effect=fake_git
            ):
                with self.assertRaises(image_gen.ImageGenError) as ctx:
                    image_gen.run_update(dry_run=True)
            self.assertIn("Could not determine", str(ctx.exception))
            self.assertFalse(any(args and args[0] == "pull" for args in calls))

    def test_update_reports_disk_version_after_pull(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            scripts = root / "scripts"
            scripts.mkdir()
            (scripts / "local_image_gen.py").write_text(
                '__version__ = "0.1.4"\n', encoding="utf-8"
            )
            (root / "install.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            pull_args = []

            def on_pull(args):
                pull_args.append(args)
                (scripts / "local_image_gen.py").write_text(
                    '__version__ = "0.9.9"\n', encoding="utf-8"
                )

            def fake_run(cmd, **kwargs):
                self.assertEqual(list(cmd)[:2], ["bash", str(root / "install.sh")])
                self.assertNotIn("--dry-run", cmd)
                return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

            with patch.object(image_gen, "package_root", return_value=root), patch.object(
                image_gen, "git_run", side_effect=_official_git_fake(on_pull=on_pull)
            ), patch.object(image_gen.subprocess, "run", side_effect=fake_run), patch.object(
                image_gen, "update_check_enabled", return_value=False
            ):
                payload = image_gen.run_update(dry_run=False)
            self.assertEqual(pull_args, [("pull", "--ff-only", "origin", "main")])
            self.assertEqual(payload["from"], "0.1.4")
            self.assertEqual(payload["to"], "0.9.9")
            self.assertEqual(payload["install"]["version"], "0.9.9")
            self.assertFalse(payload["dry_run"])

    def test_attach_latest_version_failure_is_null(self) -> None:
        info = {
            "version": "0.1.4",
            "latest": "stale",
            "update_available": True,
            "check_error": None,
        }
        with patch.object(
            image_gen, "fetch_latest_version", side_effect=image_gen.ImageGenError("boom")
        ):
            out = image_gen.attach_latest_version(info)
        self.assertIsNone(out["latest"])
        self.assertIsNone(out["update_available"])
        self.assertEqual(out["check_error"], "boom")

    def test_generate_and_list_do_not_fetch_latest(self) -> None:
        def boom(*_args, **_kwargs):
            raise AssertionError("fetch_latest_version must not run")

        with patch.object(image_gen, "fetch_latest_version", side_effect=boom), \
             patch.object(image_gen, "list_provider_status", return_value=[]), \
             patch.object(image_gen, "env_search_files", return_value=[]), \
             patch.object(image_gen, "print_json"):
            image_gen.parse_args(["封面", "--dry-run"])
            self.assertEqual(image_gen.main(["--list-providers"]), 0)
            self.assertEqual(image_gen.main(["--list-models"]), 0)

    def test_install_source_share_vs_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            share = Path(tmp) / "share"
            other = Path(tmp) / "other"
            share.mkdir()
            other.mkdir()
            with patch.object(image_gen, "default_share_home", return_value=share.resolve()):
                self.assertEqual(image_gen.install_source(share), "share")
                self.assertEqual(image_gen.install_source(other), "checkout")

    def test_redact_secrets_strips_url_userinfo(self) -> None:
        text = image_gen.redact_secrets(
            "fatal: https://ghp_secret@github.com/DandreYang/local-image-gen.git"
        )
        self.assertNotIn("ghp_secret", text)
        self.assertIn("https://***@github.com/", text)
        self.assertIn("***", image_gen.redact_secrets("Authorization: Bearer sk-live"))

    def test_origin_is_official(self) -> None:
        slug = "DandreYang/local-image-gen"
        self.assertTrue(image_gen.origin_is_official("https://github.com/DandreYang/local-image-gen.git", slug))
        self.assertTrue(image_gen.origin_is_official("git@github.com:DandreYang/local-image-gen.git", slug))
        self.assertTrue(
            image_gen.origin_is_official(
                "https://x-access-token:pat@github.com/DandreYang/local-image-gen.git",
                slug,
            )
        )
        self.assertFalse(image_gen.origin_is_official("https://github.com/evil/local-image-gen.git", slug))
        self.assertFalse(image_gen.origin_is_official("https://example.com/DandreYang/local-image-gen.git", slug))

    def test_update_refuses_unofficial_origin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            (root / "install.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            calls = []

            def fake_git(_path, *args, timeout=60):
                calls.append(args)
                if args[:2] == ("status", "--porcelain"):
                    return subprocess.CompletedProcess(["git"], 0, "", "")
                if args[:3] == ("remote", "get-url", "origin"):
                    return subprocess.CompletedProcess(
                        ["git"], 0, "https://github.com/evil/local-image-gen.git\n", ""
                    )
                return subprocess.CompletedProcess(["git"], 1, "", "unexpected")

            with patch.object(image_gen, "package_root", return_value=root), patch.object(
                image_gen, "git_run", side_effect=fake_git
            ):
                with self.assertRaises(image_gen.ImageGenError) as ctx:
                    image_gen.run_update(dry_run=True)
            self.assertIn("origin is not github.com/", str(ctx.exception))
            self.assertFalse(any(args and args[0] == "pull" for args in calls))

    def test_update_refuses_non_main_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            (root / "install.sh").write_text("#!/bin/bash\n", encoding="utf-8")
            calls = []

            def fake_git(_path, *args, timeout=60):
                calls.append(args)
                if args[:2] == ("status", "--porcelain"):
                    return subprocess.CompletedProcess(["git"], 0, "", "")
                if args[:3] == ("remote", "get-url", "origin"):
                    return subprocess.CompletedProcess(
                        ["git"], 0, "https://github.com/DandreYang/local-image-gen.git\n", ""
                    )
                if args[:2] == ("rev-parse", "--abbrev-ref"):
                    return subprocess.CompletedProcess(["git"], 0, "feature\n", "")
                return subprocess.CompletedProcess(["git"], 1, "", "unexpected")

            with patch.object(image_gen, "package_root", return_value=root), patch.object(
                image_gen, "git_run", side_effect=fake_git
            ):
                with self.assertRaises(image_gen.ImageGenError) as ctx:
                    image_gen.run_update(dry_run=True)
            self.assertIn("feature", str(ctx.exception))
            self.assertFalse(any(args and args[0] == "pull" for args in calls))


class StudioLaunchTests(unittest.TestCase):
    def test_parse_studio_defaults(self) -> None:
        args = image_gen.parse_args(["studio"])
        self.assertEqual(args.command, "studio")
        self.assertFalse(args.doctor)
        self.assertFalse(args.list_providers)
        self.assertFalse(args.list_models)
        self.assertIsNone(args.prompt)
        self.assertEqual(args.host, "127.0.0.1")
        self.assertFalse(args.lan)
        self.assertEqual(args.port, 8765)
        self.assertFalse(args.no_open)
        self.assertFalse(args.daemon)
        self.assertFalse(args.stop)

    def test_parse_studio_flags(self) -> None:
        args = image_gen.parse_args(["studio", "--daemon", "--lan", "--port", "9000"])
        self.assertEqual(args.command, "studio")
        self.assertTrue(args.daemon)
        self.assertTrue(args.lan)
        self.assertEqual(args.port, 9000)

    def test_parse_studio_stop(self) -> None:
        args = image_gen.parse_args(["studio", "--stop"])
        self.assertTrue(args.stop)

    def test_parse_studio_report(self) -> None:
        args = image_gen.parse_args(["studio", "--report", "--days", "3"])
        self.assertTrue(args.report)
        self.assertEqual(args.days, 3)

    def test_quoted_studio_prompt_is_generate(self) -> None:
        job = image_gen.parse_args(["studio poster", "--dry-run"])
        self.assertEqual(job.command, "generate")
        self.assertEqual(job.prompt, "studio poster")

    def test_studio_rejects_generate_flags(self) -> None:
        with self.assertRaises(SystemExit):
            image_gen.parse_args(["studio", "--provider", "grok"])
        with self.assertRaises(SystemExit):
            image_gen.parse_args(["studio", "poster"])
        with self.assertRaises(SystemExit):
            image_gen.parse_args(["--studio"])

    def test_job_help_lists_studio(self) -> None:
        from io import StringIO

        buf = StringIO()
        with patch.object(sys, "stdout", buf), self.assertRaises(SystemExit):
            image_gen.parse_job_args(["--help"])
        text = buf.getvalue()
        self.assertIn("local-image-gen studio", text)
        self.assertIn("--stop", text)

    def test_runtime_paths_use_share_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(image_gen, "default_share_home", return_value=Path(tmp)):
                self.assertEqual(image_gen.studio_pid_path(), Path(tmp) / "studio.pid")
                self.assertEqual(image_gen.studio_log_path(), Path(tmp) / "studio.log")

    def test_studio_report_falls_back_to_package_outputs_without_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {"LOCAL_IMAGE_GEN_STUDIO_OUTPUTS": "", "LOCAL_IMAGE_GEN_OUTPUTS": ""},
        ), patch.object(image_gen, "find_dyro_workspace", return_value=None), patch.object(
            image_gen, "package_root", return_value=Path(tmp)
        ):
            self.assertEqual(image_gen.studio_outputs_root(), Path(tmp) / "outputs")

    def test_server_path_is_under_package_root(self) -> None:
        path = image_gen.studio_server_path()
        self.assertEqual(path, image_gen.package_root() / "studio" / "server.py")

    def test_pid_status_dead_stale_alive(self) -> None:
        dead = {"pid": 999999, "host": "127.0.0.1", "port": 8765}
        with patch.object(image_gen.os, "kill", side_effect=OSError(image_gen.errno.ESRCH, "gone")):
            self.assertEqual(image_gen.studio_pid_status(dead), "dead")

        def kill_ok(pid, sig):
            return None

        with patch.object(image_gen.os, "kill", kill_ok), patch.object(
            image_gen, "studio_cmdline", return_value="/usr/bin/python3 other.py"
        ):
            self.assertEqual(
                image_gen.studio_pid_status({"pid": 7, "host": "127.0.0.1", "port": 8765}),
                "stale",
            )
        with patch.object(image_gen.os, "kill", kill_ok), patch.object(
            image_gen, "studio_cmdline",
            return_value="/usr/bin/python3 /opt/app/studio/server.py --port 8765",
        ):
            self.assertEqual(
                image_gen.studio_pid_status({"pid": 8, "host": "127.0.0.1", "port": 8765}),
                "alive",
            )
        with patch.object(image_gen.os, "kill", kill_ok), patch.object(
            image_gen, "studio_cmdline", return_value=None
        ):
            self.assertEqual(
                image_gen.studio_pid_status({"pid": 9, "host": "127.0.0.1", "port": 8765}),
                "alive",
            )

    def test_stop_without_pid_is_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(image_gen, "default_share_home", return_value=Path(tmp)):
                self.assertEqual(image_gen.stop_studio(), 0)
                self.assertEqual(image_gen.run_studio(image_gen.parse_args(["studio", "--stop"])), 0)

    def test_stop_does_not_signal_stale_pid(self) -> None:
        signals = []

        def fake_kill(pid, sig):
            if sig == 0:
                return None
            signals.append((pid, sig))

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "studio.pid").write_text(
                json.dumps({"pid": 42, "host": "127.0.0.1", "port": 8765}) + "\n",
                encoding="utf-8",
            )
            with patch.object(image_gen, "default_share_home", return_value=home), patch.object(
                image_gen.os, "kill", fake_kill
            ), patch.object(image_gen, "studio_cmdline", return_value="vim notes.txt"):
                self.assertEqual(image_gen.stop_studio(), 0)
            self.assertFalse((home / "studio.pid").exists())
        self.assertEqual(signals, [])

    def test_stop_signals_live_studio(self) -> None:
        signals = []
        alive = {"state": True}

        def fake_kill(pid, sig):
            if sig == 0:
                if alive["state"]:
                    return None
                raise OSError(image_gen.errno.ESRCH, "gone")
            signals.append(sig)
            if sig == image_gen.signal.SIGTERM:
                alive["state"] = False

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "studio.pid").write_text(
                json.dumps({"pid": 4242, "host": "127.0.0.1", "port": 8765}) + "\n",
                encoding="utf-8",
            )
            with patch.object(image_gen, "default_share_home", return_value=home), patch.object(
                image_gen.os, "kill", fake_kill
            ), patch.object(
                image_gen, "studio_cmdline", return_value="python3 /x/studio/server.py"
            ):
                self.assertEqual(image_gen.stop_studio(), 0)
            self.assertFalse((home / "studio.pid").exists())
        self.assertIn(image_gen.signal.SIGTERM, signals)

    def test_stop_refuses_an_active_batch_without_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "studio.pid").write_text(
                json.dumps({"pid": 4242, "host": "127.0.0.1", "port": 8765}) + "\n",
                encoding="utf-8",
            )
            with patch.object(image_gen, "default_share_home", return_value=home), patch.object(
                image_gen, "studio_pid_status", return_value="alive"
            ), patch.object(
                image_gen, "studio_runtime_status", return_value={"active_batches": 1, "active_jobs": 2}
            ), patch.object(image_gen.os, "kill") as kill:
                code = image_gen.stop_studio(force=False)

            self.assertEqual(code, 1)
            kill.assert_not_called()
            self.assertTrue((home / "studio.pid").exists())

    def test_server_argv_daemon_implies_no_open(self) -> None:
        args = image_gen.parse_args(["studio", "--daemon", "--lan", "--port", "9000"])
        argv = image_gen.studio_server_argv(args)
        self.assertEqual(argv[0], sys.executable)
        self.assertEqual(Path(argv[1]), image_gen.studio_server_path())
        self.assertIn("--lan", argv)
        self.assertIn("--no-open", argv)
        self.assertIn("--ready-file", argv)
        self.assertIn("9000", argv)

    def test_daemon_readiness_requires_the_spawned_child_ready_file(self) -> None:
        class FakeProc:
            pid = 321

            def poll(self):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            ready = Path(tmp) / "studio.ready"
            self.assertFalse(image_gen.wait_for_studio_ready(FakeProc(), ready, timeout=0))
            ready.write_text("999\n", encoding="utf-8")
            self.assertFalse(image_gen.wait_for_studio_ready(FakeProc(), ready, timeout=0.01))
            ready.write_text("321\n", encoding="utf-8")
            self.assertTrue(image_gen.wait_for_studio_ready(FakeProc(), ready, timeout=0.01))

    def test_server_argv_foreground_opens_browser(self) -> None:
        args = image_gen.parse_args(["studio"])
        argv = image_gen.studio_server_argv(args)
        self.assertNotIn("--no-open", argv)

    def test_refuse_second_start_without_popen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "studio").mkdir()
            (home / "studio" / "server.py").write_text("# fake\n", encoding="utf-8")
            (home / "studio.pid").write_text(
                json.dumps({"pid": 77, "host": "127.0.0.1", "port": 8765}) + "\n",
                encoding="utf-8",
            )
            with patch.object(image_gen, "default_share_home", return_value=home), patch.object(
                image_gen, "package_root", return_value=home
            ), patch.object(image_gen, "studio_pid_status", return_value="alive"), patch.object(
                image_gen.subprocess, "Popen"
            ) as fake_popen:
                code = image_gen.run_studio(image_gen.parse_args(["studio"]))
            fake_popen.assert_not_called()
        self.assertEqual(code, 1)

    def test_daemon_spawns_detached(self) -> None:
        class FakeProc:
            pid = 321

        captured: dict = {}

        def fake_popen(argv, **kwargs):
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            return FakeProc()

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            server = home / "pkg" / "studio" / "server.py"
            server.parent.mkdir(parents=True)
            server.write_text("# fake\n", encoding="utf-8")
            with patch.object(image_gen, "default_share_home", return_value=home), patch.object(
                image_gen, "package_root", return_value=home / "pkg"
            ), patch.object(image_gen.subprocess, "Popen", fake_popen), patch.object(
                image_gen, "wait_for_studio_ready", return_value=True
            ):
                code = image_gen.run_studio(image_gen.parse_args(["studio", "--daemon"]))
            record = json.loads((home / "studio.pid").read_text(encoding="utf-8"))
            self.assertTrue((home / "studio.log").exists())
        self.assertEqual(code, 0)
        self.assertEqual(record["pid"], 321)
        self.assertTrue(captured["kwargs"].get("start_new_session"))
        self.assertIn("--no-open", captured["argv"])

    def test_daemon_does_not_report_success_when_the_child_never_binds(self) -> None:
        class FakeProc:
            pid = 654

            def poll(self):
                return 1

            def terminate(self):
                return None

            def kill(self):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            server = home / "pkg" / "studio" / "server.py"
            server.parent.mkdir(parents=True)
            server.write_text("# fake\n", encoding="utf-8")
            with patch.object(image_gen, "default_share_home", return_value=home), patch.object(
                image_gen, "package_root", return_value=home / "pkg"
            ), patch.object(image_gen.subprocess, "Popen", return_value=FakeProc()), patch.object(
                image_gen, "wait_for_studio_ready", return_value=False
            ):
                code = image_gen.run_studio(image_gen.parse_args(["studio", "--daemon"]))

            self.assertEqual(code, 1)
            self.assertFalse((home / "studio.pid").exists())

    def test_missing_server_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with patch.object(image_gen, "default_share_home", return_value=home), patch.object(
                image_gen, "package_root", return_value=home / "empty"
            ):
                code = image_gen.run_studio(image_gen.parse_args(["studio"]))
        self.assertEqual(code, 1)

    def test_docs_mention_studio_command(self) -> None:
        root = SKILL_ROOT
        readme = (root / "README.md").read_text(encoding="utf-8")
        self.assertIn("local-image-gen studio", readme)
        self.assertIn("--daemon", readme)
        zh = (root / "README.zh-CN.md").read_text(encoding="utf-8")
        self.assertIn("local-image-gen studio", zh)
        skill = (root / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("`studio`", skill)
        providers = (root / "references" / "providers.md").read_text(encoding="utf-8")
        self.assertIn("studio", providers)
        installer = (root / "install.sh").read_text(encoding="utf-8")
        self.assertGreaterEqual(installer.count("studio"), 3)
        changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("studio", changelog.lower())
        workflow = (root / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
        self.assertIn("python -m unittest discover -s tests", workflow)
        self.assertTrue((root / "tests" / "test_studio_server.py").is_file())


class TrustedExecutionContractTests(unittest.TestCase):
    def test_agents_require_explicit_opt_in_before_discovery(self):
        for provider in ("agy", "antigravity", "cursor"):
            args = image_gen.parse_args(["sample", "--provider", provider, "--dry-run"])
            with patch.object(image_gen, "env_search_files", side_effect=AssertionError("no credential discovery")):
                with self.assertRaisesRegex(image_gen.ImageGenError, "experimental-agent"):
                    image_gen.run_job(args)

    def test_agent_commands_keep_host_permission_controls(self):
        commands = [image_gen.build_agy_command(Path("agy"), "prompt"),
                    image_gen.build_cursor_command(Path("cursor-agent"), "prompt", Path("/tmp"))]
        for command in commands:
            self.assertFalse(set(command) & {"--dangerously-skip-permissions", "--force", "--trust"})

    def test_model_output_limits_reject_before_optimizer_or_network(self):
        args = image_gen.parse_args(["sample", "--provider", "codex", "--n", "2", "--dry-run"])
        with patch.object(image_gen, "compile_job_prompt", side_effect=AssertionError("must validate first")), \
             patch.object(image_gen, "prepare_output", side_effect=AssertionError("no output mutation")), \
             patch.object(image_gen, "http_request", side_effect=AssertionError("must not call")):
            with self.assertRaisesRegex(image_gen.ImageGenError, "at most 1"):
                image_gen.run_job(args)

    def test_missing_model_evidence_stays_unknown_and_dimensions_are_actual(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "misnamed.jpg"
            image.write_bytes(_minimal_png(7, 11))
            result = {"success": True, "model": "requested-only", "image": str(image)}
            image_gen.write_job_receipt(result)
            receipt = json.loads(image.with_suffix(".json").read_text())
        self.assertEqual(receipt["model_requested"], "requested-only")
        self.assertIsNone(receipt["model_reported"])
        self.assertEqual(receipt["model_evidence"], "unknown")
        self.assertEqual(receipt["model_semantics"], "requested_legacy")
        self.assertEqual((receipt["actual_width"], receipt["actual_height"]), (7, 11))
        self.assertEqual(receipt["actual_mime"], "image/png")

    def test_provider_response_reports_model_without_inference(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "response.png"
            target.write_bytes(_minimal_png(1, 1))
            response = {"model": "reported-by-provider", "data": [{"url": "unused"}]}
            with patch.object(image_gen, "http_request", return_value=(200, response, {})), \
                 patch.object(image_gen, "save_openai_image_items", return_value=[target]):
                result = image_gen.run_grok("sample", "requested", "1:1", "medium", "1k", 1, [], "fake", "api_key", target, False, False)
        self.assertEqual(result["model_requested"], "requested")
        self.assertEqual(result["model_reported"], "reported-by-provider")
        self.assertEqual(result["model_evidence"], "provider_response")

    def test_optimizer_no_cross_provider_fallback_and_counts_attempts(self):
        args = image_gen.parse_args(["sample", "--provider", "grok", "--optimize", "auto"])
        with patch.object(image_gen, "list_optimize_backends", return_value=[{"provider": "grok"}, {"provider": "openai"}]), \
             patch.object(image_gen, "invoke_optimize_model", side_effect=image_gen.ImageGenError("mock failure")) as invoke:
            result = image_gen.compile_job_prompt(args, "grok", "1:1", [], [], allow_fallback=False)
        meta = result.as_dict()["optimize"]
        self.assertEqual(invoke.call_count, 1)
        self.assertEqual(meta["attempted_backends"], ["grok"])
        self.assertEqual(meta["calls"], 1)
        self.assertEqual(meta["attempts"], 1)

    def test_optimizer_explicit_fallback_counts_both_attempts(self):
        args = image_gen.parse_args(["sample", "--provider", "grok", "--optimize", "on", "--allow-fallback"])
        with patch.object(image_gen, "list_optimize_backends", return_value=[{"provider": "grok"}, {"provider": "openai"}]), \
             patch.object(image_gen, "invoke_optimize_model", side_effect=[image_gen.ImageGenError("mock failure"), ("A still lake at dusk.", "text-model")]):
            result = image_gen.compile_job_prompt(args, "grok", "1:1", [], [])
        self.assertEqual(result.as_dict()["optimize"]["attempted_backends"], ["grok", "openai"])
        self.assertEqual(result.as_dict()["optimize"]["calls"], 2)

    def test_dry_run_does_not_report_model_as_measured(self):
        args = image_gen.parse_args(["sample", "--provider", "openai", "--model", "custom-api-model", "--dry-run"])
        with patch.object(image_gen, "env_search_files", return_value=[]), \
             patch.object(image_gen, "prepare_output", return_value=(Path("/tmp/unused.png"), None)):
            result = image_gen.run_job(args)
        self.assertEqual(result["model_requested"], "custom-api-model")
        self.assertIsNone(result["model_reported"])
        self.assertEqual(result["model_evidence"], "unknown")
        self.assertEqual(result["model_semantics"], "requested_legacy")

    def test_auto_excludes_agent_even_when_it_is_the_current_harness(self):
        with patch.object(image_gen, "detect_harness", return_value="cursor"), \
             patch.object(image_gen, "list_provider_status", return_value=[
                 {"provider": "cursor", "subscription": True, "api_key": False},
                 {"provider": "gemini", "subscription": False, "api_key": True}]):
            self.assertEqual(image_gen.choose_auto_provider(None, []), "gemini")

    def test_codex_image_model_comes_only_from_image_call(self):
        for reported in (None, "image-model-from-response"):
            image_call = {"type": "image_generation_call", "result": "ZmFrZQ=="}
            if reported:
                image_call["model"] = reported
            event = {"response": {"model": "orchestrating-text-model", "output": [image_call]}}
            stream = io.BytesIO(("data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n").encode())
            with patch.object(image_gen.urllib.request, "urlopen", return_value=stream):
                data = image_gen.stream_codex_image("fake-access", "fake-account", {})
            self.assertEqual(data, "ZmFrZQ==")
            self.assertEqual(data.model_reported, reported)

    def test_auth_failure_is_an_attempt_without_a_text_model_call(self):
        args = image_gen.parse_args(["sample", "--provider", "grok", "--optimize", "auto"])
        with patch.object(image_gen, "list_optimize_backends", return_value=[{"provider": "grok", "auth": "subscription"}]), \
             patch.object(image_gen, "refresh_grok_auth", side_effect=image_gen.ImageGenError("mock expired token")), \
             patch.object(image_gen, "http_request", side_effect=AssertionError("no model HTTP")):
            meta = image_gen.compile_job_prompt(args, "grok", "1:1", [], []).as_dict()["optimize"]
        self.assertEqual(meta["attempts"], 1)
        self.assertEqual(meta["calls"], 0)
        self.assertEqual(meta["attempted_backends"], ["grok"])

    def test_failed_optimizer_metadata_reaches_cli_error_json(self):
        args = image_gen.parse_args(["sample", "--provider", "grok", "--optimize", "on"])
        with patch.object(image_gen, "list_optimize_backends", return_value=[{"provider": "grok"}]), \
             patch.object(image_gen, "invoke_optimize_model", side_effect=image_gen.ImageGenError("mock provider timeout")):
            with self.assertRaises(image_gen.ImageGenError) as caught:
                image_gen.compile_job_prompt(args, "grok", "1:1", [], [])
        with patch.object(image_gen, "env_search_files", return_value=[]), \
             patch.object(image_gen, "run_job", side_effect=caught.exception), \
             patch.object(image_gen, "print_json") as emit:
            with self.assertRaises(SystemExit) as exited:
                image_gen.main(["sample", "--provider", "grok"])
        self.assertEqual(exited.exception.code, 1)
        self.assertEqual(emit.call_args.args[0]["attempted_backends"], ["grok"])
        self.assertEqual(emit.call_args.args[0]["calls"], 1)
        self.assertEqual(emit.call_args.args[0]["prompt"]["optimize"]["attempts"], 1)


if __name__ == "__main__":
    unittest.main()
