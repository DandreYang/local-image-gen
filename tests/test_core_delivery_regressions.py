"""Regressions found by independent integration review, without model calls."""
from __future__ import annotations

import json
import time
import types
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from test_studio_workflow import WorkflowStoreMixin, ImmediateThread, _job, _png, server

try:
    from PIL import Image
except ImportError:
    Image = None


def immediate_workers():
    return patch.object(server, "threading", types.SimpleNamespace(**{**vars(threading), "Thread": ImmediateThread}))


class DeliveryRegressions(WorkflowStoreMixin, unittest.TestCase):
    def test_generation_receipt_records_explicitly_empty_reference_state(self):
        result = server._run_one_job(_job(images=[], reference_roles=[], profile="product"))
        self.assertTrue(result["success"])
        receipt = server.read_sidecar(Path(result["image"]))
        for key in ("reference_images", "reference_roles", "user_reference_images", "user_reference_roles"):
            self.assertIn(key, receipt)
            self.assertEqual(receipt[key], [])
            self.assertEqual(server.media_item(Path(result["image"]))["receipt"][key], [])
        self.assertIn("edit_base", receipt)
        self.assertIsNone(receipt["edit_base"])

    def test_reference_clearing_survives_receipt_reload_and_revision(self):
        source, style = self.images / "work.png", self.images / "style.png"
        source.write_bytes(_png())
        style.write_bytes(_png())
        server.write_media_receipt(source, {
            "reference_images": ["images/style.png"], "reference_roles": ["style"],
            "user_reference_images": ["images/style.png"], "user_reference_roles": ["style"],
            "edit_base": "images/style.png",
        })
        empty = {key: [] for key in ("reference_images", "reference_roles", "user_reference_images", "user_reference_roles")}
        server.write_media_receipt(source, {**empty, "edit_base": None})
        receipt = json.loads(source.with_suffix(".json").read_text(encoding="utf-8"))
        for key, value in {**empty, "edit_base": None}.items():
            self.assertIn(key, receipt)
            self.assertEqual(receipt[key], value)
        revised = server.run_revise({"image": "images/work.png", "draft": "无人产品图", "message": "背景更暖"})
        self.assertEqual(revised["images"], ["images/work.png"])
        self.assertEqual(revised["reference_roles"], ["auto"])

    def test_partial_legacy_receipt_update_preserves_unsupplied_reference_and_model_fields(self):
        source = self.images / "work.png"
        source.write_bytes(_png())
        previous = {"reference_images": ["images/style.png"], "reference_roles": ["style"],
                    "user_reference_images": ["images/style.png"], "user_reference_roles": ["style"],
                    "edit_base": "images/base.png", "model_reported": "provider-observed-model"}
        server.write_media_receipt(source, previous)
        server.write_media_receipt(source, {"prompt": {"used": "new draft"}})
        receipt = server.read_sidecar(source)
        for key, value in previous.items():
            self.assertEqual(receipt[key], value)

    def test_explicit_unknown_model_clears_stale_provider_identity(self):
        source = self.images / "work.png"
        source.write_bytes(_png())
        server.write_media_receipt(source, {"model_reported": "old-model", "model_evidence": "provider_response"})
        server.write_media_receipt(source, {"model_reported": None, "model_evidence": "unknown"})
        receipt = server.read_sidecar(source)
        self.assertIn("model_reported", receipt)
        self.assertIsNone(receipt["model_reported"])
        self.assertEqual(receipt["model_evidence"], "unknown")

    def test_crop_receipt_clear_state_overrides_parent_but_missing_fields_inherit(self):
        parent, crop = self.images / "source.png", self.images / "source-1x1.png"
        parent.write_bytes(_png())
        crop.write_bytes(_png())
        previous = {"reference_images": ["images/style.png"], "reference_roles": ["style"],
                    "user_reference_images": ["images/style.png"], "user_reference_roles": ["style"],
                    "edit_base": "images/base.png", "model_reported": "old-model", "provider": "grok"}
        server.write_media_receipt(parent, previous)
        clear = {key: [] for key in ("reference_images", "reference_roles", "user_reference_images", "user_reference_roles")}
        clear.update(edit_base=None, model_reported=None, model_evidence="unknown")
        server.write_media_receipt(crop, clear)
        loaded = server.load_receipt(crop)
        for key, value in clear.items():
            self.assertIn(key, loaded)
            self.assertEqual(loaded[key], value)
        self.assertEqual(loaded["provider"], "grok")
        self.assertEqual(server.media_item(crop)["receipt"], loaded)

    def test_request_waits_until_restart_index_is_complete(self):
        body = {"request_id": "restart-race-111", "jobs": [_job()]}
        with immediate_workers():
            original = server.start_confirm_generate(body)
        server._BATCHES.clear()
        server._REQUEST_INDEX.clear()
        server._BATCHES_LOADED = False
        path = server.BATCH_DIR / (original["batch_id"] + ".json")
        old_read = Path.read_text
        reading, release, requesting = threading.Event(), threading.Event(), threading.Event()
        results, errors = [], []

        def paused_read(current, *args, **kwargs):
            if current == path:
                reading.set()
                if not release.wait(5):
                    raise RuntimeError("test loader timed out")
            return old_read(current, *args, **kwargs)

        def request():
            requesting.set()
            try:
                results.append(server.start_confirm_generate(body))
            except Exception as exc:
                errors.append(exc)

        with patch.object(Path, "read_text", paused_read), patch.object(server, "_worker") as worker:
            loader = threading.Thread(target=server.ensure_batches_loaded)
            requester = threading.Thread(target=request)
            loader.start()
            try:
                self.assertTrue(reading.wait(3))
                requester.start()
                self.assertTrue(requesting.wait(3))
                self.assertFalse(server._BATCHES_LOADED, "do not publish an incomplete request index")
            finally:
                release.set()
                loader.join(5)
                if requester.ident:
                    requester.join(5)
            worker.assert_not_called()
        self.assertFalse(errors, errors)
        self.assertEqual(results[0]["batch_id"], original["batch_id"])

    def test_request_id_survives_old_batch_cleanup(self):
        body = {"request_id": "old-request-111", "jobs": [_job()]}
        with immediate_workers():
            first = server.start_confirm_generate(body)
            rec = server._BATCHES[first["batch_id"]]
            rec["started"] = time.time() - 90_000
            server.persist_batch(rec)
            server.start_confirm_generate({"request_id": "new-request-222", "jobs": [_job()]})
            replay = server.start_confirm_generate(body)
        self.assertEqual(replay["batch_id"], first["batch_id"])

    def test_reload_preserves_complete_retry_settings(self):
        with immediate_workers():
            original = server.start_confirm_generate({"request_id": "settings-111", "jobs": [_job(aspect="16:9", profile="cover")]})
        server._BATCHES.clear()
        server._REQUEST_INDEX.clear()
        server._BATCHES_LOADED = False
        server.ensure_batches_loaded()
        job = server._BATCHES[original["batch_id"]]["jobs"][0]
        self.assertEqual(job["aspect"], "16:9")
        self.assertEqual(job["profile"], "cover")

    def test_unknown_failed_job_requires_explicit_consent(self):
        batch_id = "abcdef111111"
        server._BATCHES[batch_id] = {"id": batch_id, "status": "failed", "uncertain": True,
            "jobs": [{**_job(), "status": "failed", "retry_safe": False, "attempts": 1}]}
        with self.assertRaises(server.StudioConflictError) as error:
            server.start_retry_batch({"batch_id": batch_id, "request_id": "unknown-retry-1"})
        self.assertEqual(error.exception.code, "UNKNOWN_ATTEMPT")
        with self.assertRaises(ValueError):
            server.start_retry_batch({"batch_id": batch_id, "request_id": "unknown-retry-2", "allow_uncertain": "false"})

    def test_worker_exception_exposes_unknown_and_retry(self):
        batch_id = "abcdef222222"
        server._BATCHES[batch_id] = {"id": batch_id, "status": "running", "jobs": [
            {**_job(), "status": "running", "retry_safe": False, "attempts": 1}]}
        with patch.object(server, "execute_parallel", side_effect=OSError("receipt I/O failure")):
            server._worker(batch_id, "parallel", [_job()])
        payload = server.get_batch(batch_id)
        self.assertTrue(payload["uncertain"])
        self.assertTrue(payload["retryable"])
        self.assertEqual(payload["jobs"][0]["status"], "interrupted")

    def test_series_retry_uses_only_previous_retained_image(self):
        a, b, c = [self.images / name for name in ("a.png", "b.png", "c.png")]
        for path in (a, b, c):
            path.write_bytes(_png())
        jobs = [
            {**_job(), "id": "a", "status": "done", "result": {"success": True, "image": str(a)}},
            {**_job(), "id": "b", "status": "failed", "chain_prev": True},
            {**_job(), "id": "c", "status": "done", "result": {"success": True, "image": str(c)}},
        ]
        batch_id = "abcdef333333"
        server._BATCHES[batch_id] = {"id": batch_id, "status": "running", "jobs": jobs}
        with patch.object(server, "_run_one_job", return_value={"success": True, "image": str(b)}) as run:
            server.execute_series(batch_id, jobs, only_indexes=[1])
        self.assertEqual(run.call_args.args[0]["images"], [str(a)])
        self.assertEqual(run.call_args.args[0]["reference_roles"], ["auto"])

    def test_revision_and_receipt_preserve_reference_roles(self):
        source, style = self.images / "work.png", self.images / "style.png"
        source.write_bytes(_png())
        style.write_bytes(_png())
        server.write_media_receipt(source, {"reference_images": ["images/style.png"], "reference_roles": ["style"]})
        revised = server.run_revise({"image": "images/work.png", "draft": "海报 参考图 1：只参考视觉风格、色彩和质感，不要求参考人物入画。 保留红色箭头。", "message": "色调更暖"})
        self.assertEqual(revised["images"], ["images/work.png", "images/style.png"])
        self.assertEqual(revised["reference_roles"], ["auto", "style"])
        self.assertIn("参考图 2：只参考视觉风格", revised["draft"])
        self.assertNotIn("参考图 1：只参考视觉风格", revised["draft"])
        self.assertIn("保留红色箭头。", revised["draft"])
        restarted = server.run_revise({"image": "images/work.png", "draft": "海报", "message": "从头重做"})
        self.assertEqual(restarted["images"], ["images/style.png"])
        self.assertEqual(restarted["reference_roles"], ["style"])
        self.assertEqual(server.media_item(source)["reference_roles"], ["style"])

    def test_series_reference_numbering_in_confirm_matches_actual_input_order(self):
        from job import build_job_prompt
        draft = build_job_prompt("无人物城市封面", "cover", "主风格", [], images=["images/style.png"],
            reference_roles=["style"], series_index=2, series_total=3)
        self.assertIn("参考图 1：按画面描述使用参考", draft)
        self.assertIn("参考图 2：只参考视觉风格", draft)

    def test_later_revision_keeps_previous_no_people_requirement(self):
        source, identity = self.images / "work.png", self.images / "identity.png"
        source.write_bytes(_png())
        identity.write_bytes(_png())
        server.write_media_receipt(source, {"reference_images": ["images/identity.png"], "reference_roles": ["identity"]})
        first = server.run_revise({"image": "images/work.png", "draft": "商务肖像", "message": "不要人物"})
        second = server.run_revise({"image": "images/work.png", "draft": first["draft"], "message": "色调更暖"})
        self.assertIn("不要人物", second["draft"])
        self.assertNotIn("保持参考人物同一张脸", second["draft"])
        self.assertNotIn("只参考人物身份，保持同一张脸", second["draft"])
        self.assertIn("无人物要求优先", second["draft"])

    def test_five_revisions_keep_only_current_base_and_original_user_refs(self):
        style = self.images / "style.png"
        style.write_bytes(_png())
        current = self.images / "v0.png"
        current.write_bytes(_png())
        server.write_media_receipt(current, {"reference_images": ["images/style.png"], "reference_roles": ["style"]})
        for version in range(1, 6):
            current_id = "images/" + current.name
            revised = server.run_revise({"image": current_id, "draft": "无人物封面", "message": "色调更暖"})
            self.assertEqual(revised["images"], [current_id, "images/style.png"])
            self.assertEqual(revised["reference_roles"], ["auto", "style"])
            target = self.images / f"v{version}.png"
            target.write_bytes(_png())
            result = server.stamp_job_meta({"success": True, "image": str(target), "parent": current_id},
                {"images": revised["images"], "reference_roles": revised["reference_roles"], "profile": "edit", "parent": current_id}, revised["draft"])
            server.write_media_receipt(target, result)
            current = target
        restarted = server.run_revise({"image": "images/" + current.name, "draft": "无人物封面", "message": "从头重做"})
        self.assertEqual(restarted["images"], ["images/style.png"])
        self.assertEqual(restarted["reference_roles"], ["style"])

    def test_unknown_auxiliary_call_count_is_not_invented(self):
        with patch.object(server, "studio_fixture_enabled", return_value=False), patch.object(
                server, "optimize_draft", return_value={"success": False, "error": "preflight failed"}):
            result = server.run_optimize_draft({"prompt": "封面"})
        self.assertIsNone(result["calls"])
        self.assertIsNone(result["attempts"])

    def test_export_rejects_image_directory_symlink_before_any_write(self):
        source = self.root / "source.png"
        source.write_bytes(_png())
        outside = self.root.parent / (self.root.name + "-outside")
        outside.mkdir()
        self.addCleanup(outside.rmdir)
        self.images.rmdir()
        try:
            self.images.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable on this host")
        with self.assertRaises(ValueError):
            server.run_export({"image": "source.png", "width": 64, "height": 64})
        self.assertEqual(list(outside.iterdir()), [])

    @unittest.skipIf(Image is None, "optional Pillow dependency")
    def test_real_export_api_preserves_derived_receipt_and_library(self):
        source = self.images / "source.png"
        source.write_bytes(_png())
        original = source.read_bytes()
        payload = server.run_export({"image": "images/source.png", "width": 256, "height": 256, "format": "jpeg"})
        item = payload["item"]
        with Image.open(self.root / item["id"]) as image:
            self.assertEqual(image.size, (256, 256))
            self.assertEqual(image.format, "JPEG")
        self.assertEqual(item["derived_from"], "images/source.png")
        self.assertEqual(item["artifact_kind"], "export")
        self.assertEqual(item["model_calls"], 0)
        self.assertEqual(source.read_bytes(), original)
        self.assertIn(item["id"], [row["id"] for row in server.list_library_cached()])


if __name__ == "__main__":
    unittest.main()
