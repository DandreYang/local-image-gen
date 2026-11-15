"""Second review: retry lineage, worker launch, and canonical output identity."""
from __future__ import annotations

import threading
import types
import unittest
import contextlib
import json
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from test_studio_workflow import WorkflowStoreMixin, _job, _png, server


class HeldThread:
    starts = 0

    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        type(self).starts += 1


def workers(thread_class=HeldThread):
    return patch.object(server, "threading", types.SimpleNamespace(**{**vars(threading), "Thread": thread_class}))


class SecondReviewTests(WorkflowStoreMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        server._BATCHES_LOADED = True
        HeldThread.starts = 0

    @contextlib.contextmanager
    def api(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_address[1]}"
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(5)

    def seed_failed(self):
        batch_id = "abc123abc123"
        record = {"id": batch_id, "status": "failed", "mode": "parallel", "session_id": "same-session",
                  "jobs": [{**_job(), "status": "failed", "attempts": 1, "retry_safe": True,
                            "result": {"success": False, "error": "mock failure"}}]}
        server._BATCHES[batch_id] = record
        server.persist_batch(record)
        return batch_id

    def test_different_retry_keys_cannot_fork_one_failed_batch(self):
        original = self.seed_failed()
        with workers():
            first = server.start_retry_batch({"batch_id": original, "request_id": "second-retry-one"})
            with self.assertRaises(server.StudioConflictError) as caught:
                server.start_retry_batch({"batch_id": original, "request_id": "second-retry-two"})
            same = server.start_retry_batch({"batch_id": original, "request_id": "second-retry-one"})
        self.assertEqual(caught.exception.code, "RETRY_SUPERSEDED")
        self.assertEqual(caught.exception.existing_batch["batch_id"], first["batch_id"])
        self.assertEqual(same["batch_id"], first["batch_id"])
        self.assertEqual(HeldThread.starts, 1)

    def test_concurrent_retry_keys_start_only_one_worker(self):
        original = self.seed_failed()
        barrier = threading.Barrier(2)
        values, errors = [], []

        def retry(index):
            try:
                barrier.wait(5)
                values.append(server.start_retry_batch({"batch_id": original, "request_id": f"concurrent-retry-{index}"}))
            except Exception as exc:
                errors.append(exc)

        with workers():
            threads = [threading.Thread(target=retry, args=(index,)) for index in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)
        self.assertEqual(len(values), 1, errors)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].code, "RETRY_SUPERSEDED")
        self.assertEqual(errors[0].existing_batch["batch_id"], values[0]["batch_id"])
        self.assertEqual(HeldThread.starts, 1)

    def test_stale_parent_finds_latest_retry_even_after_restart(self):
        original = self.seed_failed()
        with workers():
            first = server.start_retry_batch({"batch_id": original, "request_id": "chain-retry-first"})
            server._set_job(first["batch_id"], 0, status="failed", result={"success": False, "error": "mock again"})
            server._finish_batch(first["batch_id"])
            latest = server.start_retry_batch({"batch_id": first["batch_id"], "request_id": "chain-retry-latest"})
        server._BATCHES.clear()
        server._REQUEST_INDEX.clear()
        server._BATCHES_LOADED = False
        with workers(), self.assertRaises(server.StudioConflictError) as caught:
            server.start_retry_batch({"batch_id": original, "request_id": "chain-from-stale"})
        self.assertEqual(caught.exception.existing_batch["batch_id"], latest["batch_id"])
        self.assertEqual(HeldThread.starts, 2)

    def test_completed_retry_does_not_reexecute_stale_parent(self):
        original = self.seed_failed()
        image = self.images / "completed.png"
        image.write_bytes(_png())
        with workers():
            child = server.start_retry_batch({"batch_id": original, "request_id": "completed-retry-first"})
            server._set_job(child["batch_id"], 0, status="done", result={"success": True, "image": str(image)})
            server._finish_batch(child["batch_id"])
            with self.assertRaises(server.StudioConflictError) as caught:
                server.start_retry_batch({"batch_id": original, "request_id": "completed-stale-retry"})
        self.assertEqual(caught.exception.existing_batch["status"], "done")
        self.assertEqual(HeldThread.starts, 1)

    def test_worker_start_failure_is_durable_and_safe_to_retry(self):
        class BrokenThread(HeldThread):
            def start(self):
                raise RuntimeError("cannot start new thread")
        body = {"request_id": "worker-failure-confirm", "jobs": [_job()]}
        with workers(BrokenThread):
            snapshot = server.start_confirm_generate(body)
        self.assertEqual(snapshot["status"], "failed")
        self.assertTrue(snapshot["retryable"])
        self.assertFalse(snapshot["uncertain"])
        self.assertEqual(snapshot["jobs"][0]["status"], "queued")
        self.assertEqual(snapshot["jobs"][0]["attempts"], 0)
        self.assertTrue(snapshot["jobs"][0]["retry_safe"])
        server._BATCHES.clear()
        server._REQUEST_INDEX.clear()
        server._BATCHES_LOADED = False
        found = server.get_batch_by_request_id(body["request_id"])
        self.assertEqual(found["status"], "failed")
        with workers():
            retry = server.start_retry_batch({"batch_id": found["batch_id"], "request_id": "worker-failure-retry"})
        self.assertEqual(retry["retry_of"], found["batch_id"])
        self.assertEqual(HeldThread.starts, 1)

    def test_retry_worker_start_failure_has_no_unrecoverable_active_batch(self):
        original = self.seed_failed()
        class BrokenThread(HeldThread):
            def start(self):
                raise OSError("thread unavailable")
        with workers(BrokenThread):
            failed = server.start_retry_batch({"batch_id": original, "request_id": "retry-launch-failure"})
        self.assertEqual(failed["status"], "failed")
        self.assertTrue(failed["retryable"])
        self.assertFalse(failed["uncertain"])

    def test_public_results_identify_exact_library_file(self):
        target = self.images / "real" / "result.png"
        other = self.images / "unrelated" / "result.png"
        for path in (target, other):
            path.parent.mkdir()
            path.write_bytes(_png())
        record = {"id": "abc123abc123", "status": "done", "jobs": [{"id": "1", "status": "done",
                  "result": {"success": True, "image": str(target)}}]}
        result = server.batch_public(record)["results"][0]
        self.assertEqual(result["image_id"], "images/real/result.png")
        self.assertNotIn("image_id", record["jobs"][0]["result"])

    def test_public_result_outside_library_is_explicitly_unresolvable(self):
        record = {"id": "abc123abc123", "status": "done", "jobs": [{"id": "1", "status": "done",
                  "result": {"success": True, "image": "/outside/result.png", "image_id": "images/forged.png"}}]}
        result = server.batch_public(record)["results"][0]
        self.assertIn("image_id", result)
        self.assertIsNone(result["image_id"])

    def test_retry_conflict_http_returns_existing_snapshot_without_second_worker(self):
        original = self.seed_failed()
        with self.api() as base, workers():
            first = server.start_retry_batch({"batch_id": original, "request_id": "http-retry-first"})
            request = Request(base + "/studio-api/api/retry-batch", data=json.dumps({
                "batch_id": original, "request_id": "http-retry-other"}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with self.assertRaises(HTTPError) as caught:
                urlopen(request, timeout=5)
            with caught.exception as response:
                body = json.load(response)
                self.assertEqual(response.code, 409)
        self.assertEqual(body["code"], "RETRY_SUPERSEDED")
        self.assertTrue(body["existing_batch"]["success"])
        self.assertEqual(body["existing_batch"]["batch_id"], first["batch_id"])
        self.assertEqual(HeldThread.starts, 1)

    def test_http_worker_start_failure_is_a_recoverable_snapshot(self):
        class BrokenThread(HeldThread):
            def start(self):
                raise RuntimeError("cannot start new thread")
        with self.api() as base, workers(BrokenThread):
            request = Request(base + "/api/confirm-generate", data=json.dumps({
                "request_id": "http-launch-failure", "jobs": [_job()]}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(request, timeout=5) as response:
                self.assertEqual(response.status, 200)
                body = json.load(response)
        self.assertTrue(body["success"])
        self.assertEqual(body["status"], "failed")
        self.assertTrue(body["retryable"])
        self.assertFalse(body["uncertain"])


if __name__ == "__main__":
    unittest.main()
