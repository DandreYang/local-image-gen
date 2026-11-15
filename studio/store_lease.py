"""Fail-closed, process-lifetime writer lease for a canonical Studio store."""
from __future__ import annotations

import errno
import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Optional

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None
try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None


LOCK_FILENAME = ".studio-writer.lock"


class StoreLeaseError(RuntimeError):
    """A store cannot safely be opened for writing."""


def _validate_lock_file(fd: int, path: Path) -> None:
    opened = os.fstat(fd)
    current = path.lstat()
    if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
            or not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
            or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
        raise OSError("writer lock must be a regular, unshared file at its original path")


@contextmanager
def studio_store_lease(outputs: Path, *, safe_to_release: Optional[Callable[[], bool]] = None):
    """Hold an exclusive nonblocking lock; keep its inode after releasing it.

    Never unlink the lock file: an existing contender could otherwise acquire
    its old inode while a new process locks a newly created file at the path.
    Owner metadata is diagnostic only; the OS lock determines ownership.
    A lifetime owner may require proof of drained writers. Without that proof,
    leave the raw descriptor open until process exit, including on BaseException.
    """
    if _fcntl is None and _msvcrt is None:
        raise StoreLeaseError("STORE_LOCK_FAILED: this platform has no supported writer-lock backend")
    fd = None
    locked = False
    try:
        try:
            root = Path(outputs).expanduser().resolve()
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            root.chmod(0o700)
            path = root / LOCK_FILENAME
            try:
                existing = path.lstat()
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1:
                    raise OSError("writer lock must not be a symlink, special file, or hardlink")
            flags = os.O_RDWR | os.O_CREAT
            for name in ("O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK", "O_BINARY"):
                flags |= getattr(os, name, 0)
            fd = os.open(path, flags, 0o600)
            _validate_lock_file(fd, path)
            try:
                if _fcntl is not None:
                    _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                else:  # pragma: no cover - exercised on Windows
                    os.lseek(fd, 0, os.SEEK_SET)
                    _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
                    raise StoreLeaseError(
                        f"STORE_IN_USE: another Studio owns outputs store {root}. "
                        "Stop that Studio before retrying."
                    ) from exc
                raise
            locked = True
            _validate_lock_file(fd, path)
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            else:  # pragma: no cover - Windows
                os.chmod(path, 0o600)
            metadata = (json.dumps({"pid": os.getpid(), "outputs": str(root)}) + "\n").encode("utf-8")
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            remaining = memoryview(metadata)
            while remaining:
                written = os.write(fd, remaining)
                if written <= 0:
                    raise OSError("writer lock metadata could not be written")
                remaining = remaining[written:]
        except (OSError, RuntimeError) as exc:
            if isinstance(exc, StoreLeaseError):
                raise
            raise StoreLeaseError(f"STORE_LOCK_FAILED: cannot protect outputs store {outputs}: {exc}") from exc
        yield root
    finally:
        if fd is not None and (not locked or safe_to_release is None or safe_to_release()):
            try:
                if locked:
                    if _fcntl is not None:
                        _fcntl.flock(fd, _fcntl.LOCK_UN)
                    else:  # pragma: no cover - Windows
                        os.lseek(fd, 0, os.SEEK_SET)
                        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
            finally:
                os.close(fd)
