"""Single-writer leases use fixture stores and never contact providers."""
from __future__ import annotations

import errno
import importlib
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "studio"))
SANDBOX = Path(os.environ.get(
    "LOCAL_IMAGE_GEN_STUDIO_OUTPUTS", str(Path(tempfile.gettempdir()) / "local-image-gen-store-lease-tests")
))


class StudioStoreProcessTests(unittest.TestCase):
    def setUp(self):
        SANDBOX.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.temp = tempfile.TemporaryDirectory(prefix="lease-", dir=SANDBOX)
        self.base = Path(self.temp.name)
        self.children = []

    def tearDown(self):
        for proc in self.children:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)
        self.temp.cleanup()

    def launch(self, store, name):
        ready = self.base / (name + ".ready")
        env = dict(os.environ, LOCAL_IMAGE_GEN_STUDIO_OUTPUTS=str(store),
                   LOCAL_IMAGE_GEN_STUDIO_FIXTURE="1", PYTHONDONTWRITEBYTECODE="1",
                   LOCAL_IMAGE_GEN_SKIP_UPDATE_CHECK="1")
        proc = subprocess.Popen(
            [sys.executable, "-c", "import faulthandler,os,runpy,sys;faulthandler.dump_traceback_later(8);path=sys.argv.pop(1);sys.path.insert(0,os.path.dirname(path));runpy.run_path(path,run_name='__main__')",
             str(ROOT / "studio" / "server.py"), "--fixture", "--no-open",
             "--port", "0", "--ready-file", str(ready)],
            cwd=self.base, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.children.append(proc)
        return proc, ready

    def wait_ready(self, proc, ready):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if ready.exists():
                self.assertEqual(ready.read_text().strip(), str(proc.pid))
                return
            if proc.poll() is not None:
                self.fail("Studio exited before readiness: " + repr(proc.communicate()))
            time.sleep(0.025)
        proc.kill()
        stdout, stderr = proc.communicate(timeout=5)
        self.fail("Studio did not publish its readiness file: " + repr((stdout, stderr)))

    def assert_conflict(self, store):
        proc, ready = self.launch(store, "contender")
        try:
            stdout, stderr = proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            self.fail("Second Studio must reject the occupied store without waiting")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("STORE_IN_USE", stdout + stderr)
        self.assertFalse(ready.exists(), "rejected process must never signal readiness")

    def test_same_store_conflicts_across_distinct_ephemeral_ports(self):
        store = self.base / "store"
        owner, ready = self.launch(store, "owner")
        self.wait_ready(owner, ready)
        self.assert_conflict(store)

    def test_different_stores_can_run_concurrently(self):
        first, ready_first = self.launch(self.base / "one", "one")
        self.wait_ready(first, ready_first)
        second, ready_second = self.launch(self.base / "two", "two")
        self.wait_ready(second, ready_second)
        self.assertIsNone(first.poll())
        self.assertIsNone(second.poll())

    @unittest.skipIf(os.name == "nt", "symlink setup needs Windows privileges")
    def test_symlink_alias_conflicts_with_canonical_store(self):
        store = self.base / "store"
        owner, ready = self.launch(store, "owner")
        self.wait_ready(owner, ready)
        alias = self.base / "alias"
        alias.symlink_to(store, target_is_directory=True)
        self.assert_conflict(alias)

    @unittest.skipIf(os.name == "nt", "SIGINT process delivery differs on Windows")
    def test_normal_shutdown_releases_lease_and_removes_readiness(self):
        store = self.base / "store"
        owner, ready = self.launch(store, "owner")
        self.wait_ready(owner, ready)
        owner.send_signal(signal.SIGINT)
        owner.communicate(timeout=5)
        self.assertEqual(owner.returncode, 0)
        self.assertFalse(ready.exists())
        replacement, replacement_ready = self.launch(store, "replacement")
        self.wait_ready(replacement, replacement_ready)

    def test_crash_releases_lease_for_restart(self):
        store = self.base / "store"
        owner, ready = self.launch(store, "owner")
        self.wait_ready(owner, ready)
        owner.kill()
        owner.communicate(timeout=5)
        replacement, replacement_ready = self.launch(store, "replacement")
        self.wait_ready(replacement, replacement_ready)

    @unittest.skipIf(os.name == "nt", "SIGINT process delivery differs on Windows")
    def test_repeated_sigint_during_shutdown_keeps_lease_until_job_finishes(self):
        store = self.base / "store"
        ready = self.base / "owner.ready"
        started, closing, release = (self.base / name for name in ("started", "closing", "release"))
        code = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import server
started, closing, release = map(Path, sys.argv[2:5])
def fixture_job(job):
    started.write_text('started')
    while not release.exists():
        time.sleep(0.01)
    return {'success': True}
class FixtureHTTP(server.ThreadingHTTPServer):
    def serve_forever(self):
        server.launch_batch_worker('sigint-probe', 'parallel', [{}])
        super().serve_forever(poll_interval=0.01)
    def server_close(self):
        closing.write_text('closing')
        super().server_close()
server._run_one_job = fixture_job
server._set_job = lambda *args, **kwargs: None
server._finish_batch = lambda *args, **kwargs: None
server.ThreadingHTTPServer = FixtureHTTP
raise SystemExit(server.main(['--fixture', '--no-open', '--port', '0', '--ready-file', sys.argv[5]]))
"""
        env = dict(os.environ, LOCAL_IMAGE_GEN_STUDIO_OUTPUTS=str(store),
                   LOCAL_IMAGE_GEN_STUDIO_FIXTURE="1", PYTHONDONTWRITEBYTECODE="1",
                   LOCAL_IMAGE_GEN_SKIP_UPDATE_CHECK="1")
        owner = subprocess.Popen(
            [sys.executable, "-c", code, str(ROOT / "studio"), str(started), str(closing), str(release), str(ready)],
            cwd=self.base, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.children.append(owner)
        self.wait_ready(owner, ready)
        self.wait_path(owner, started)
        owner.send_signal(signal.SIGINT)
        self.wait_path(owner, closing)
        owner.send_signal(signal.SIGINT)
        time.sleep(0.05)
        owner.send_signal(signal.SIGINT)
        self.assert_conflict(store)
        self.assertIsNone(owner.poll(), "repeated Ctrl-C must not release an active writer lease")
        release.write_text("finish")
        stdout, stderr = owner.communicate(timeout=5)
        self.assertEqual(owner.returncode, 0, stdout + stderr)
        self.assertFalse(ready.exists())

    def wait_path(self, proc, path):
        deadline = time.monotonic() + 5
        while not path.exists() and time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.01)
        self.assertTrue(path.exists(), "fixture process did not reach " + path.name)

    @unittest.skipIf(os.name == "nt", "SIGINT process delivery differs on Windows")
    def test_sigint_at_shutdown_boundaries_retains_lease_until_process_exit(self):
        code = """
import inspect, os, signal, sys, threading
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import server
from store_lease import StoreLeaseError, studio_store_lease
root = Path(os.environ['LOCAL_IMAGE_GEN_STUDIO_OUTPUTS'])
started, release, wrote = (threading.Event() for _ in range(3))
def fixture_job(job):
    started.set()
    release.wait()
    (root / 'old-writer.txt').write_text('completed')
    wrote.set()
    return {'success': True}
class FixtureHTTP:
    def __init__(self, *args): pass
    def serve_forever(self):
        server.launch_batch_worker('trace-probe', 'parallel', [{}])
        assert started.wait(5)
        raise KeyboardInterrupt
    def server_close(self): pass
server._run_one_job = fixture_job
server._set_job = lambda *args, **kwargs: None
server._finish_batch = lambda *args, **kwargs: None
server.ThreadingHTTPServer = FixtureHTTP
function = server.main if sys.argv[2] == 'main_call' else server.shutdown_studio_server
needle = {'main_call': 'shutdown_studio_server(server', 'helper_init': 'closer = threading.Thread'}[sys.argv[2]]
lines, first = inspect.getsourcelines(function)
target = next(first + index for index, line in enumerate(lines) if needle in line)
hit = []
def trace(frame, event, arg):
    if event == 'line' and frame.f_code is function.__code__ and frame.f_lineno == target:
        hit.append(True)
        sys.settrace(None)
        os.kill(os.getpid(), signal.SIGINT)
    return trace
try:
    sys.settrace(trace)
    try:
        server.main(['--fixture', '--no-open'])
    except KeyboardInterrupt:
        pass
    finally:
        sys.settrace(None)
    assert hit, 'trace never injected SIGINT'
    assert not wrote.is_set(), 'old fixture job should still be blocked'
    try:
        with studio_store_lease(root):
            raise AssertionError('shutdown SIGINT admitted another writer while old job could still write')
    except StoreLeaseError as exc:
        assert 'STORE_IN_USE' in str(exc)
finally:
    release.set()
assert wrote.wait(5)
"""
        for boundary in ("helper_init", "main_call"):
            with self.subTest(boundary=boundary):
                store = self.base / boundary
                env = dict(os.environ, LOCAL_IMAGE_GEN_STUDIO_OUTPUTS=str(store),
                           LOCAL_IMAGE_GEN_STUDIO_FIXTURE="1", PYTHONDONTWRITEBYTECODE="1",
                           LOCAL_IMAGE_GEN_SKIP_UPDATE_CHECK="1")
                proc = subprocess.Popen(
                    [sys.executable, "-c", code, str(ROOT / "studio"), boundary],
                    cwd=self.base, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                self.children.append(proc)
                stdout, stderr = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 0, stdout + stderr)
                self.assertEqual((store / "old-writer.txt").read_text(), "completed")
                replacement, ready = self.launch(store, "replacement-" + boundary)
                self.wait_ready(replacement, ready)


class StoreLeaseTests(unittest.TestCase):
    def setUp(self):
        self.lease = importlib.import_module("store_lease")
        SANDBOX.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.temp = tempfile.TemporaryDirectory(prefix="lease-unit-", dir=SANDBOX)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "store"
        self.root.mkdir()
        self.lock = self.root / self.lease.LOCK_FILENAME

    def test_release_preserves_inode_and_owner_metadata_and_allows_restart(self):
        with self.lease.studio_store_lease(self.root):
            inode = self.lock.stat().st_ino
        metadata = json.loads(self.lock.read_text(encoding="utf-8"))
        self.assertEqual(metadata["pid"], os.getpid())
        self.assertEqual(metadata["outputs"], str(self.root.resolve()))
        self.assertEqual(self.lock.stat().st_ino, inode)
        with self.lease.studio_store_lease(self.root):
            self.assertEqual(self.lock.stat().st_ino, inode)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.lock.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)

    def test_contender_does_not_truncate_owner_metadata(self):
        before = (json.dumps({"pid": os.getpid(), "outputs": str(self.root.resolve())}) + "\n").encode("utf-8")
        with self.lease.studio_store_lease(self.root):
            self.assertEqual(self.lock.stat().st_size, len(before))
            with self.assertRaisesRegex(self.lease.StoreLeaseError, "STORE_IN_USE"):
                with self.lease.studio_store_lease(self.root):
                    self.fail("occupied lease was granted")
            self.assertEqual(self.lock.stat().st_size, len(before))
        self.assertEqual(self.lock.read_bytes(), before)

    def test_exception_releases_lease(self):
        with self.assertRaisesRegex(RuntimeError, "inside lease"):
            with self.lease.studio_store_lease(self.root):
                raise RuntimeError("inside lease")
        with self.lease.studio_store_lease(self.root):
            pass

    def test_unsupported_lock_backend_fails_closed(self):
        with patch.object(self.lease, "_fcntl", None), patch.object(self.lease, "_msvcrt", None):
            with self.assertRaisesRegex(self.lease.StoreLeaseError, "STORE_LOCK_FAILED"):
                with self.lease.studio_store_lease(self.root):
                    self.fail("unsupported platform silently allowed writing")

    def test_open_permission_error_fails_closed(self):
        with patch.object(self.lease.os, "open", side_effect=PermissionError(errno.EACCES, "denied")):
            with self.assertRaisesRegex(self.lease.StoreLeaseError, "STORE_LOCK_FAILED"):
                with self.lease.studio_store_lease(self.root):
                    self.fail("denied lease silently allowed writing")

    def test_failed_backend_operation_fails_closed(self):
        def unsupported(*args):
            raise OSError(errno.ENOSYS, "unsupported")

        backend = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=unsupported)
        with patch.object(self.lease, "_fcntl", backend):
            with self.assertRaisesRegex(self.lease.StoreLeaseError, "STORE_LOCK_FAILED"):
                with self.lease.studio_store_lease(self.root):
                    self.fail("failed backend silently allowed writing")

    def test_keyboard_interrupt_during_metadata_write_releases_descriptor(self):
        with patch.object(self.lease.os, "write", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                with self.lease.studio_store_lease(self.root):
                    self.fail("interrupted startup proceeded")
        with self.lease.studio_store_lease(self.root):
            pass

    def test_lock_path_replacement_during_open_is_rejected(self):
        self.lock.write_text("keep")
        original_open = os.open

        def replace_before_open(path, flags, mode):
            fd = original_open(path, flags, mode)
            try:
                self.lock.unlink()
                self.lock.write_text("replacement")
            except OSError:
                os.close(fd)
                raise
            return fd

        with patch.object(self.lease.os, "open", replace_before_open):
            with self.assertRaises(self.lease.StoreLeaseError):
                with self.lease.studio_store_lease(self.root):
                    self.fail("replaced lock path was accepted")
        # Windows refuses replacing an open file; POSIX replaces its directory entry.
        self.assertEqual(self.lock.read_text(), "keep" if os.name == "nt" else "replacement")

    def test_windows_backend_locks_byte_zero_nonblocking_before_writing(self):
        self.lock.write_text("existing owner")
        operations = []

        def locking(fd, operation, length):
            self.assertEqual(os.lseek(fd, 0, os.SEEK_CUR), 0)
            self.assertEqual(length, 1)
            operations.append(operation)
            if operation == 10:
                self.assertEqual(self.lock.read_text(), "existing owner")

        backend = SimpleNamespace(LK_NBLCK=10, LK_UNLCK=20, locking=locking)
        with patch.object(self.lease, "_fcntl", None), patch.object(self.lease, "_msvcrt", backend):
            with self.lease.studio_store_lease(self.root):
                self.assertEqual(operations, [10])
        self.assertEqual(operations, [10, 20])

    def test_windows_conflict_preserves_existing_owner(self):
        self.lock.write_text("existing owner")

        def conflict(*args):
            raise OSError(errno.EACCES, "locked")

        backend = SimpleNamespace(LK_NBLCK=10, LK_UNLCK=20, locking=conflict)
        with patch.object(self.lease, "_fcntl", None), patch.object(self.lease, "_msvcrt", backend):
            with self.assertRaisesRegex(self.lease.StoreLeaseError, "STORE_IN_USE"):
                with self.lease.studio_store_lease(self.root):
                    self.fail("Windows conflict silently allowed writing")
        self.assertEqual(self.lock.read_text(), "existing owner")

    @unittest.skipIf(os.name == "nt", "symlink setup needs Windows privileges")
    def test_symlink_lock_path_is_rejected_without_modifying_target(self):
        target = self.root / "target"
        target.write_text("keep")
        self.lock.symlink_to(target)
        with self.assertRaises(self.lease.StoreLeaseError):
            with self.lease.studio_store_lease(self.root):
                self.fail("symlink lease was granted")
        self.assertEqual(target.read_text(), "keep")

    def test_directory_lock_path_is_rejected(self):
        self.lock.mkdir()
        with self.assertRaises(self.lease.StoreLeaseError):
            with self.lease.studio_store_lease(self.root):
                self.fail("directory lease was granted")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO is POSIX only")
    def test_fifo_lock_path_is_rejected_without_blocking(self):
        os.mkfifo(self.lock)
        with self.assertRaises(self.lease.StoreLeaseError):
            with self.lease.studio_store_lease(self.root):
                self.fail("FIFO lease was granted")

    def test_multiply_linked_lock_path_is_rejected(self):
        target = self.root / "target"
        target.write_text("keep")
        os.link(target, self.lock)
        with self.assertRaises(self.lease.StoreLeaseError):
            with self.lease.studio_store_lease(self.root):
                self.fail("hardlinked lease was granted")
        self.assertEqual(target.read_text(), "keep")


class StudioLeaseLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.lease = importlib.import_module("store_lease")
        self.server = importlib.import_module("server")
        SANDBOX.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.temp = tempfile.TemporaryDirectory(prefix="lease-main-", dir=SANDBOX)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.addCleanup(patch.stopall)
        patch.object(self.server, "OUTPUTS", self.root).start()
        patch.object(self.server, "IMAGE_DIR", self.root / "images").start()

    def test_conflict_happens_before_bind_browser_or_ready_file(self):
        ready = self.root / "ready"
        with self.lease.studio_store_lease(self.root), patch.object(
            self.server, "ThreadingHTTPServer"
        ) as http, patch.object(self.server, "maybe_open_browser") as browser:
            self.assertNotEqual(self.server.main(["--ready-file", str(ready)]), 0)
        http.assert_not_called()
        browser.assert_not_called()
        self.assertFalse(ready.exists())

    def test_server_is_closed_while_lease_is_held_on_serve_error(self):
        with patch.object(self.server, "ThreadingHTTPServer") as http, patch.object(
            self.server, "maybe_open_browser"
        ):
            http.return_value.serve_forever.side_effect = RuntimeError("serve failed")

            def assert_still_locked():
                with self.assertRaisesRegex(self.lease.StoreLeaseError, "STORE_IN_USE"):
                    with self.lease.studio_store_lease(self.root):
                        self.fail("lease released before server close")

            http.return_value.server_close.side_effect = assert_still_locked
            with self.assertRaisesRegex(RuntimeError, "serve failed"):
                self.server.main(["--no-open"])
            http.return_value.server_close.assert_called_once()
        with self.lease.studio_store_lease(self.root):
            pass

    def test_bind_failure_releases_lease(self):
        with patch.object(self.server, "ThreadingHTTPServer", side_effect=OSError("bind failed")):
            with self.assertRaisesRegex(OSError, "bind failed"):
                self.server.main(["--no-open"])
        with self.lease.studio_store_lease(self.root):
            pass

    def test_ready_file_failure_closes_server_and_releases_lease(self):
        ready = self.root / "ready"
        with patch.object(self.server, "ThreadingHTTPServer") as http, patch.object(
            Path, "write_text", side_effect=OSError("ready failed")
        ):
            with self.assertRaisesRegex(OSError, "ready failed"):
                self.server.main(["--no-open", "--ready-file", str(ready)])
            http.return_value.server_close.assert_called_once()
            http.return_value.serve_forever.assert_not_called()
        with self.lease.studio_store_lease(self.root):
            pass

    def test_shutdown_holds_lease_until_parallel_pipeline_finishes(self):
        self.assert_pipeline_shutdown()

    def test_close_error_still_drains_parallel_pipeline_before_releasing_lease(self):
        self.assert_pipeline_shutdown(close_error=RuntimeError("close failed"))

    def assert_pipeline_shutdown(self, close_error=None):
        job_started, release_job, server_closed, main_done = (threading.Event() for _ in range(4))
        errors = []
        results = []
        server = self.server

        def delayed_job(job):
            job_started.set()
            release_job.wait()
            (self.root / "old-writer.txt").write_text("completed")
            return {"success": True}

        class FakeHTTP:
            def __init__(self, *args):
                pass

            def serve_forever(self):
                server.launch_batch_worker("shutdown-probe", "parallel", [{}])
                if not job_started.wait(5):
                    raise RuntimeError("fixture worker did not start")
                raise KeyboardInterrupt

            def server_close(self):
                server_closed.set()
                if close_error is not None:
                    raise close_error

        def run_main():
            try:
                results.append(server.main(["--no-open"]))
            except BaseException as exc:
                errors.append(exc)
            finally:
                main_done.set()

        with patch.object(server, "ThreadingHTTPServer", FakeHTTP), patch.object(
            server, "_run_one_job", delayed_job
        ), patch.object(server, "_set_job"), patch.object(server, "_finish_batch"), patch.object(
            server, "print_studio_banner"
        ), patch.object(server, "maybe_open_browser"):
            runner = threading.Thread(target=run_main, daemon=True)
            runner.start()
            try:
                self.assertTrue(server_closed.wait(5))
                self.assertFalse(main_done.wait(0.1), "shutdown released the lease while a pipeline can still write")
                with self.assertRaisesRegex(self.lease.StoreLeaseError, "STORE_IN_USE"):
                    with self.lease.studio_store_lease(self.root):
                        self.fail("second writer entered during an old pipeline")
            finally:
                release_job.set()
                runner.join(5)
        self.assertFalse(runner.is_alive())
        self.assertEqual(errors, [close_error] if close_error is not None else [])
        self.assertEqual(results, [] if close_error is not None else [0])
        self.assertTrue((self.root / "old-writer.txt").exists())
        with self.lease.studio_store_lease(self.root):
            pass

    def test_shutdown_waits_for_accepted_handler_to_launch_its_batch(self):
        handler_started, release_handler, job_started, release_job, closing, main_done = (
            threading.Event() for _ in range(6)
        )
        errors = []
        clients = []
        server = self.server

        def delayed_job(job):
            job_started.set()
            release_job.wait()
            (self.root / "late-writer.txt").write_text("completed")
            return {"success": True}

        class LateHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                handler_started.set()
                release_handler.wait()
                server.launch_batch_worker("late-handler", "parallel", [{}])
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        class ShutdownHTTP(ThreadingHTTPServer):
            def serve_forever(self):
                def request():
                    try:
                        connection = HTTPConnection("127.0.0.1", self.server_address[1], timeout=5)
                        connection.request("POST", "/")
                        connection.getresponse().read()
                        connection.close()
                    except BaseException as exc:
                        errors.append(exc)

                client = threading.Thread(target=request, daemon=True)
                clients.append(client)
                client.start()
                self.handle_request()
                if not handler_started.wait(5):
                    raise RuntimeError("fixture handler did not start")
                raise KeyboardInterrupt

            def server_close(self):
                closing.set()
                super().server_close()

        def run_main():
            try:
                server.main(["--no-open", "--port", "0"])
            except BaseException as exc:
                errors.append(exc)
            finally:
                main_done.set()

        with patch.object(server, "ThreadingHTTPServer", ShutdownHTTP), patch.object(
            server, "Handler", LateHandler
        ), patch.object(server, "_run_one_job", delayed_job), patch.object(server, "_set_job"), patch.object(
            server, "_finish_batch"
        ), patch.object(server, "print_studio_banner"), patch.object(server, "maybe_open_browser"):
            runner = threading.Thread(target=run_main, daemon=True)
            runner.start()
            try:
                self.assertTrue(closing.wait(5))
                self.assertFalse(main_done.wait(0.1), "shutdown escaped an accepted HTTP writer")
                release_handler.set()
                self.assertTrue(job_started.wait(5))
                self.assertFalse(main_done.wait(0.1), "late batch escaped the shutdown worker snapshot")
                with self.assertRaisesRegex(self.lease.StoreLeaseError, "STORE_IN_USE"):
                    with self.lease.studio_store_lease(self.root):
                        self.fail("second writer entered during a late handler batch")
            finally:
                release_handler.set()
                release_job.set()
                runner.join(5)
                for client in clients:
                    client.join(5)
        self.assertFalse(runner.is_alive())
        self.assertFalse(errors, errors)
        self.assertTrue((self.root / "late-writer.txt").exists())
        with self.lease.studio_store_lease(self.root):
            pass


if __name__ == "__main__":
    unittest.main()
