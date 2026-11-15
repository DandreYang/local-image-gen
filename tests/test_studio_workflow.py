"""Contract §2/§4 workflow behaviour — must fail before implementation lands."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import types
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "studio"))

import server  # noqa: E402

OUT_ROOT = Path(tempfile.gettempdir()) / "local-image-gen-workflow-tests"
REQUEST_A = "req-aaaa-1111"
REQUEST_B = "req-bbbb-2222"
RETRY_REQ = "retry-cccc-3333"


class ImmediateThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        if self._target:
            self._target(*self._args, **self._kwargs)


def _png() -> bytes:
    return server.fixture_png_bytes()


def _job(prompt: str = "封面", **extra):
    row = {
        "id": "1",
        "prompt": prompt,
        "draft": prompt,
        "provider": "grok",
        "model": "grok-imagine-image-2.0",
        "aspect": "1:1",
        "quality": "high",
        "resolution": "2k",
    }
    row.update(extra)
    return row


class WorkflowStoreMixin:
    def _enter_store(self):
        OUT_ROOT.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=str(OUT_ROOT))
        self.root = Path(self._tmp.name)
        self.images = self.root / "images"
        self.images.mkdir(parents=True)
        self.batches = self.root / ".batches"
        self.batches.mkdir(parents=True)
        self._patches = [
            patch.object(server, "OUTPUTS", self.root),
            patch.object(server, "IMAGE_DIR", self.images),
            patch.object(server, "BATCH_DIR", self.batches),
            patch.object(server, "JOB_DIR", self.root / ".jobs"),
            patch.object(server, "INDEX_PATH", self.root / ".index.json"),
            patch.object(server, "_BATCHES", {}),
            patch.object(server, "_BATCHES_LOADED", False),
            patch.object(server, "_REQUEST_INDEX", {}),
            patch.object(server, "_artifact_ops_module", None),
            patch.object(server, "STUDIO_TOKEN", None),
            patch.object(server, "BIND_HOST", "127.0.0.1"),
            patch.dict(
                os.environ,
                {
                    "LOCAL_IMAGE_GEN_STUDIO_FIXTURE": "1",
                    "LOCAL_IMAGE_GEN_STUDIO_OUTPUTS": str(self.root),
                    "LOCAL_IMAGE_GEN_SKIP_UPDATE_CHECK": "1",
                },
            ),
        ]
        for item in self._patches:
            item.start()
        server._BATCHES.clear()
        server._BATCHES_LOADED = False
        if hasattr(server, "_REQUEST_INDEX"):
            server._REQUEST_INDEX.clear()

    def _exit_store(self):
        for item in reversed(self._patches):
            item.stop()
        self._tmp.cleanup()

    def setUp(self):
        self._enter_store()

    def tearDown(self):
        self._exit_store()


class TestRequestIdIdempotency(WorkflowStoreMixin, unittest.TestCase):
    def test_replay_still_returns_existing_when_active_limit_is_full(self):
        class HeldThread(ImmediateThread):
            def start(self):
                pass
        with patch.object(server, "threading", types.SimpleNamespace(**{**vars(threading), "Thread": HeldThread})):
            first = server.start_confirm_generate({"request_id": REQUEST_A, "jobs": [_job()]})
            server.start_confirm_generate({"request_id": REQUEST_B, "jobs": [_job()]})
            again = server.start_confirm_generate({"request_id": REQUEST_A, "jobs": [_job()]})
        self.assertEqual(again["batch_id"], first["batch_id"])

    def test_same_key_different_parent_is_a_conflict(self):
        with patch.object(server, "threading", types.SimpleNamespace(**{**vars(threading), "Thread": ImmediateThread})):
            server.start_confirm_generate({"request_id": REQUEST_A, "parent": "images/a.png", "jobs": [_job()]})
            with self.assertRaises(server.StudioConflictError):
                server.start_confirm_generate({"request_id": REQUEST_A, "parent": "images/b.png", "jobs": [_job()]})

    def test_same_request_id_same_jobs_returns_original_batch(self):
        with patch.object(server, "threading", types.SimpleNamespace(**{**vars(threading), "Thread": ImmediateThread})):
            first = server.start_confirm_generate(
                {"request_id": REQUEST_A, "jobs": [_job("同一任务")]}
            )
            second = server.start_confirm_generate(
                {"request_id": REQUEST_A, "jobs": [_job("同一任务")]}
            )
        self.assertEqual(first["batch_id"], second["batch_id"])
        self.assertEqual(first.get("request_id"), REQUEST_A)
        self.assertEqual(second.get("request_id"), REQUEST_A)

    def test_same_request_id_different_jobs_is_409(self):
        with patch.object(server, "threading", types.SimpleNamespace(**{**vars(threading), "Thread": ImmediateThread})):
            server.start_confirm_generate({"request_id": REQUEST_A, "jobs": [_job("任务甲")]})
            with self.assertRaises(Exception) as caught:
                server.start_confirm_generate({"request_id": REQUEST_A, "jobs": [_job("任务乙")]})
        exc = caught.exception
        status = getattr(exc, "status", None) or getattr(exc, "http_status", None)
        self.assertEqual(status, 409)

    def test_concurrent_same_request_id_starts_one_worker(self):
        starts = []
        lock = threading.Lock()

        class CountingThread(ImmediateThread):
            def start(self):
                with lock:
                    starts.append(1)
                super().start()

        barrier = threading.Barrier(2)
        results = [None, None]
        errors = [None, None]

        def worker(index: int):
            try:
                barrier.wait(timeout=5)
                results[index] = server.start_confirm_generate(
                    {"request_id": REQUEST_B, "jobs": [_job("并发")]}
                )
            except Exception as exc:  # noqa: BLE001
                errors[index] = exc

        with patch.object(server, "threading", types.SimpleNamespace(**{**vars(threading), "Thread": CountingThread})):
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
            for item in threads:
                item.start()
            for item in threads:
                item.join(timeout=10)
        self.assertTrue(all(err is None for err in errors), errors)
        self.assertEqual(results[0]["batch_id"], results[1]["batch_id"])
        self.assertEqual(len(starts), 1)

    def test_get_batch_by_request_id_after_restart(self):
        with patch.object(server, "threading", types.SimpleNamespace(**{**vars(threading), "Thread": ImmediateThread})):
            created = server.start_confirm_generate(
                {"request_id": REQUEST_A, "jobs": [_job("可找回")]}
            )
        server._BATCHES.clear()
        server._BATCHES_LOADED = False
        if hasattr(server, "_REQUEST_INDEX"):
            server._REQUEST_INDEX.clear()
        found = server.get_batch_by_request_id(REQUEST_A)
        self.assertIsNotNone(found)
        self.assertEqual(found["batch_id"], created["batch_id"])
        self.assertEqual(found.get("request_id"), REQUEST_A)

    def test_legacy_confirm_without_request_id_still_works(self):
        with patch.object(server, "threading", types.SimpleNamespace(**{**vars(threading), "Thread": ImmediateThread})):
            payload = server.start_confirm_generate({"jobs": [_job("旧客户端")]})
        self.assertTrue(payload["success"])
        self.assertTrue(server.valid_batch_id(payload["batch_id"]))


class TestPartialAndRetry(WorkflowStoreMixin, unittest.TestCase):
    def test_parallel_mixed_outcomes_are_partial_and_keep_success_images(self):
        jobs = [
            {**_job("ok"), "id": "a"},
            {**_job("bad"), "id": "b"},
        ]

        def fake_run(job):
            if job.get("id") == "a":
                path = self.images / "ok.png"
                path.write_bytes(_png())
                return {"success": True, "image": str(path), "saved_image": str(path)}
            return {"success": False, "error": "boom"}

        with patch.object(server, "_run_one_job", side_effect=fake_run), patch.object(
            server, "threading", types.SimpleNamespace(**{**vars(threading), "Thread": ImmediateThread})
        ):
            snap = server.start_confirm_generate(
                {"request_id": "partial-1111", "mode": "parallel", "jobs": jobs}
            )
        self.assertEqual(snap["status"], "partial")
        self.assertEqual(snap["total"], 2)
        self.assertEqual(snap["done"], 1)
        self.assertTrue(snap.get("retryable"))
        self.assertEqual(len(snap["results"]), 1)
        self.assertTrue(any(row.get("status") == "failed" for row in snap["jobs"]))

    def test_retry_only_unfinished_preserves_session_parent_and_success(self):
        path = self.images / "kept.png"
        path.write_bytes(_png())
        batch_id = "abc123abc123"
        rec = {
            "id": batch_id,
            "mode": "parallel",
            "status": "partial",
            "started": server.time.time(),
            "session_id": "sess-keep",
            "parent": "images/parent.png",
            "request_id": "orig-req-0001",
            "jobs": [
                {
                    "id": "a",
                    "status": "done",
                    "draft": "ok",
                    "prompt": "ok",
                    "provider": "grok",
                    "result": {"success": True, "image": str(path)},
                    "retry_safe": True,
                    "attempts": 1,
                },
                {
                    "id": "b",
                    "status": "failed",
                    "draft": "retry me",
                    "prompt": "retry me",
                    "provider": "grok",
                    "model": "grok-imagine-image-2.0",
                    "aspect": "1:1",
                    "result": {"success": False, "error": "fail"},
                    "retry_safe": True,
                    "attempts": 1,
                },
            ],
        }
        server._BATCHES[batch_id] = rec
        server.persist_batch(rec)
        if hasattr(server, "index_request_id"):
            server.index_request_id("orig-req-0001", batch_id, "fingerprint")

        ran = []

        def fake_run(job):
            ran.append(job.get("id") or job.get("draft"))
            out = self.images / "retried.png"
            out.write_bytes(_png())
            return {"success": True, "image": str(out)}

        with patch.object(server, "_run_one_job", side_effect=fake_run), patch.object(
            server, "threading", types.SimpleNamespace(**{**vars(threading), "Thread": ImmediateThread})
        ), patch.object(server, "normalize_studio_jobs", side_effect=lambda jobs: jobs):
            payload = server.start_retry_batch(
                {"batch_id": batch_id, "request_id": RETRY_REQ, "allow_uncertain": False}
            )
        self.assertEqual(payload.get("retry_of"), batch_id)
        self.assertEqual(payload.get("session_id"), "sess-keep")
        self.assertEqual(len(ran), 1)
        self.assertGreaterEqual(len(payload["results"]), 1)
        carried = [item for item in payload["results"] if str(item.get("image") or "").endswith("kept.png")]
        self.assertTrue(carried)

    def test_interrupted_unknown_rejects_retry_without_allow_uncertain(self):
        batch_id = "def456def456"
        rec = {
            "id": batch_id,
            "mode": "single",
            "status": "interrupted",
            "started": server.time.time(),
            "session_id": "s1",
            "uncertain": True,
            "jobs": [
                {
                    "id": "1",
                    "status": "interrupted",
                    "draft": "maybe billed",
                    "prompt": "maybe billed",
                    "provider": "grok",
                    "retry_safe": False,
                    "attempts": 1,
                    "result": None,
                }
            ],
        }
        server._BATCHES[batch_id] = rec
        server.persist_batch(rec)
        with self.assertRaises(Exception) as caught:
            server.start_retry_batch(
                {"batch_id": batch_id, "request_id": RETRY_REQ, "allow_uncertain": False}
            )
        exc = caught.exception
        self.assertEqual(getattr(exc, "status", None) or getattr(exc, "http_status", None), 409)
        self.assertEqual(getattr(exc, "code", None), "UNKNOWN_ATTEMPT")

    def test_restart_marks_running_jobs_interrupted_not_failed(self):
        batch_id = "aaa111bbb222"
        path = self.batches / f"{batch_id}.json"
        path.write_text(
            json.dumps(
                {
                    "id": batch_id,
                    "status": "running",
                    "mode": "single",
                    "started": 1,
                    "jobs": [{"id": "1", "status": "running", "result": None}],
                }
            ),
            encoding="utf-8",
        )
        server._BATCHES_LOADED = False
        server.ensure_batches_loaded()
        rec = server._BATCHES[batch_id]
        self.assertEqual(rec["status"], "interrupted")
        self.assertEqual(rec["jobs"][0]["status"], "interrupted")
        self.assertFalse(rec["jobs"][0].get("retry_safe", True))
        self.assertTrue(rec.get("uncertain"))


class TestExportRoute(WorkflowStoreMixin, unittest.TestCase):
    def test_export_uses_library_id_only_and_lazy_artifact_ops(self):
        src = self.images / "src.png"
        src.write_bytes(_png())
        out = self.images / "exported.png"
        out.write_bytes(_png())

        class ArtifactError(Exception):
            def __init__(self, message, code=None):
                super().__init__(message)
                self.code = code

        fake_ops = MagicMock()
        fake_ops.ArtifactError = ArtifactError
        fake_ops.export_artifact.return_value = {
            "success": True,
            "image": str(out),
            "images": [str(out)],
            "actual_width": 64,
            "actual_height": 64,
            "actual_mime": "image/png",
            "model_calls": 0,
            "sha256": "abc",
        }

        with patch.dict(sys.modules, {"artifact_ops": fake_ops}):
            # Force re-import path inside handler helper
            if hasattr(server, "_artifact_ops_module"):
                server._artifact_ops_module = None
            payload = server.run_export(
                {
                    "image": "images/src.png",
                    "width": 128,
                    "height": 128,
                    "format": "png",
                    "fit": "contain",
                }
            )
        self.assertTrue(payload["success"])
        self.assertEqual(payload["model_calls"], 0)
        self.assertIn("item", payload)
        called_kwargs = fake_ops.export_artifact.call_args.kwargs
        self.assertEqual(called_kwargs.get("width"), 128)
        source_arg = fake_ops.export_artifact.call_args.args[0]
        self.assertEqual(Path(source_arg).resolve(), src.resolve())

    def test_export_rejects_arbitrary_filesystem_path(self):
        with self.assertRaises(ValueError):
            server.run_export(
                {
                    "image": "/etc/passwd",
                    "width": 10,
                    "height": 10,
                }
            )

    def test_export_missing_optional_dependency_is_503(self):
        src = self.images / "src.png"
        src.write_bytes(_png())

        class ArtifactError(Exception):
            def __init__(self, message, code=None):
                super().__init__(message)
                self.code = code

        fake_ops = MagicMock()
        fake_ops.ArtifactError = ArtifactError
        fake_ops.export_artifact.side_effect = ArtifactError(
            "pip install pillow", code="OPTIONAL_DEPENDENCY_MISSING"
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(sys.modules, {"artifact_ops": fake_ops}):
                if hasattr(server, "_artifact_ops_module"):
                    server._artifact_ops_module = None
                req = Request(
                    f"http://127.0.0.1:{port}/api/export",
                    data=json.dumps(
                        {"image": "images/src.png", "width": 32, "height": 32}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as caught:
                    urlopen(req, timeout=5)
            self.assertEqual(caught.exception.code, 503)
            body = json.loads(caught.exception.read().decode("utf-8"))
            self.assertEqual(body.get("code"), "OPTIONAL_DEPENDENCY_MISSING")
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestAssistCallsAndModelEvidence(WorkflowStoreMixin, unittest.TestCase):
    def test_look_default_disallows_cross_provider_fallback(self):
        import director

        backends = [
            {"provider": "grok", "token": "t", "base_url": "https://api.x.ai/v1"},
            {"provider": "openai", "token": "o", "base_url": "https://api.openai.com/v1"},
        ]
        calls = []

        def fake_call(backend, system, user, image_url=None):
            calls.append(backend["provider"])
            raise director.cli.ImageGenError("fail")

        img = self.images / "look.png"
        img.write_bytes(_png())
        with patch.object(director, "list_look_backends", return_value=backends), patch.object(
            director, "_call_director", side_effect=fake_call
        ), patch.object(director, "data_url_for_look", return_value="data:image/png;base64,aa"):
            payload = director.look_at_image(img, draft="d", brief="b", allow_fallback=False)
        self.assertFalse(payload.get("success"))
        self.assertEqual(calls, ["grok"])
        self.assertEqual(payload.get("calls"), 0)  # Mock failed before issuing HTTP.
        self.assertEqual(payload.get("attempts"), 1)
        self.assertEqual(payload.get("attempted_backends"), ["grok"])

    def test_optimize_reports_real_call_count_and_default_no_fallback(self):
        with patch.object(
            server,
            "optimize_draft",
            return_value={
                "success": True,
                "prompt": {
                    "used": "rewritten",
                    "optimize": {"family": "imagine", "text_provider": "grok", "text_model": "m", "calls": 1, "attempts": 1, "attempted_backends": ["grok"]},
                },
            },
        ) as opt, patch.object(server, "studio_fixture_enabled", return_value=False):
            payload = server.run_optimize_draft({"prompt": "短句", "provider": "grok"})
        opt.assert_called_once()
        self.assertEqual(payload["calls"], 1)
        self.assertIn("attempted_backends", payload)
        self.assertFalse(payload.get("allow_fallback", True) is True and payload.get("calls", 0) > 1)

    def test_media_item_does_not_invent_model_reported(self):
        path = self.images / "facts.png"
        path.write_bytes(_png())
        server.write_media_receipt(
            path,
            {
                "success": True,
                "provider": "grok",
                "model": "grok-imagine-image-2.0",
                "model_requested": "grok-imagine-image-2.0",
            },
        )
        item = server.media_item(path)
        self.assertEqual(item.get("model_requested"), "grok-imagine-image-2.0")
        self.assertIsNone(item.get("model_reported"))
        self.assertIn(item.get("model_evidence"), (None, "unknown"))


class TestBriefPassthrough(WorkflowStoreMixin, unittest.TestCase):
    def test_brief_route_forwards_candidate_count_and_reference_roles(self):
        captured = {}

        def fake_brief(prompt, **kwargs):
            captured.update(kwargs)
            captured["prompt"] = prompt
            return {"success": True, "jobs": [], "preflight": "local", "warnings": []}

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(server, "build_brief", side_effect=fake_brief), patch.object(
                server, "current_studio_providers", return_value=[]
            ):
                body = {
                    "prompt": "三张候选封面",
                    "candidate_count": 3,
                    "reference_roles": ["layout", "style"],
                    "images": ["images/a.png", "images/b.png"],
                }
                req = Request(
                    f"http://127.0.0.1:{port}/api/brief",
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req, timeout=5) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertTrue(payload["success"])
        self.assertEqual(captured.get("candidate_count"), 3)
        self.assertEqual(captured.get("reference_roles"), ["layout", "style"])


class TestHttpWorkflowRoutes(WorkflowStoreMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def test_get_batch_request_id_query(self):
        with patch.object(server, "threading", types.SimpleNamespace(**{**vars(threading), "Thread": ImmediateThread})):
            created = server.start_confirm_generate(
                {"request_id": "http-req-9999", "jobs": [_job("http")]}
            )
        with urlopen(
            f"http://127.0.0.1:{self.port}/api/batch?request_id=http-req-9999", timeout=5
        ) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(payload["batch_id"], created["batch_id"])

    def test_retry_batch_route_exists(self):
        req = Request(
            f"http://127.0.0.1:{self.port}/api/retry-batch",
            data=json.dumps({"batch_id": "missing00001", "request_id": RETRY_REQ}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as caught:
            urlopen(req, timeout=5)
        self.assertIn(caught.exception.code, {400, 404, 409})


if __name__ == "__main__":
    unittest.main()
