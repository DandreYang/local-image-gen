"""Explicit local asset registration and deterministic exports; never calls a model.

Ingest validates bounded headers without third-party dependencies. Export additionally
decodes using Pillow's PNG/JPEG/WebP parsers. Receipts describe that distinction.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import functools
import hashlib
import io
import json
import math
import os
import re
import stat
import struct
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Optional

MAX_BYTES = 40 * 1024 * 1024
MAX_PIXELS = 40_000_000
MAX_SIDE = 16_384
_LOCKS = [threading.Lock() for _ in range(64)]
_EXPORT_SLOTS = threading.BoundedSemaphore(2)


class ArtifactError(ValueError):
    def __init__(self, message: str, *, code: str = "ARTIFACT_INVALID") -> None:
        super().__init__(message)
        self.code = code


def _pillow():
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise ArtifactError(
            "Exact export needs Pillow. With Python 3.10+, install: "
            "python3 -m pip install -r requirements-artifacts.txt",
            code="OPTIONAL_DEPENDENCY_MISSING",
        ) from exc
    return Image, ImageOps


def _dimensions(width: int, height: int) -> None:
    if (type(width) is not int or type(height) is not int or
            not 0 < width <= MAX_SIDE or not 0 < height <= MAX_SIDE or
            width * height > MAX_PIXELS):
        raise ArtifactError(f"Image size must be 1..{MAX_SIDE} per side, at most {MAX_PIXELS} pixels")


def _read(source: Path) -> bytes:
    try:
        # Read a single bounded snapshot; reject devices, FIFOs, and directories.
        fd = os.open(str(source), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ArtifactError("Source must be an explicit local image file")
            data = handle.read(MAX_BYTES + 1)
    except OSError as exc:
        raise ArtifactError(f"Cannot read image: {exc}") from exc
    if not data or len(data) > MAX_BYTES:
        raise ArtifactError(f"Image file must be at most {MAX_BYTES // 1024 // 1024} MiB")
    return data


def _inspect(data: bytes) -> Dict[str, Any]:
    width = height = 0
    if len(data) >= 33 and data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
        width, height = struct.unpack(">II", data[16:24])
        suffix, mime = ".png", "image/png"
        # APNG needs frame budgets and explicit selection, which this operation lacks.
        offset = 8
        while offset + 12 <= len(data):
            length = int.from_bytes(data[offset:offset + 4], "big")
            if data[offset + 4:offset + 8] == b"acTL":
                raise ArtifactError("Animated images require an explicit still frame")
            offset += length + 12
    elif len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        suffix, mime = ".webp", "image/webp"
        if data[12:16] == b"VP8X" and len(data) >= 30:
            if data[20] & 2:
                raise ArtifactError("Animated images require an explicit still frame")
            width = 1 + int.from_bytes(data[24:27], "little")
            height = 1 + int.from_bytes(data[27:30], "little")
        elif data[12:16] == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            width, height = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        elif data[12:16] == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            width = int.from_bytes(data[26:28], "little") & 0x3FFF
            height = int.from_bytes(data[28:30], "little") & 0x3FFF
    elif data.startswith(b"\xff\xd8"):
        suffix, mime = ".jpg", "image/jpeg"
        index = 2
        while index + 1 < len(data):
            if data[index] != 0xFF:
                break
            while index < len(data) and data[index] == 0xFF:
                index += 1
            if index >= len(data):
                break
            marker = data[index]
            index += 1
            if marker in (0xD9, 0xDA):
                break
            if marker in (0x01, *range(0xD0, 0xD8)):
                continue
            if index + 2 > len(data):
                break
            length = int.from_bytes(data[index:index + 2], "big")
            if length < 2 or index + length > len(data):
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF) and length >= 8:
                height, width = struct.unpack(">HH", data[index + 3:index + 7])
                break
            index += length
    else:
        raise ArtifactError("Supported local image formats: PNG, JPEG, WebP")
    _dimensions(width, height)
    return {"suffix": suffix, "actual_width": width, "actual_height": height,
            "actual_mime": mime, "sha256": hashlib.sha256(data).hexdigest()}


@contextlib.contextmanager
def _directory_lock(directory: Path):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    thread_lock = _LOCKS[hash(str(directory.resolve())) % len(_LOCKS)]
    with thread_lock:
        lock_path = directory / ".artifact-ops.lock"
        if lock_path.is_symlink():
            raise ArtifactError("Refusing symlink lock file")
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(lock_path), flags, 0o600)
        try:
            if os.name == "nt":
                import msvcrt
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def _temporary(directory: Path, data: bytes) -> Path:
    fd, name = tempfile.mkstemp(prefix=".artifact-", suffix=".tmp", dir=str(directory))
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def _commit(image: Path, data: bytes, receipt: Dict[str, Any]) -> Path:
    """Commit under directory lock, restoring both old files on ordinary I/O failure.

    Each replace is atomic. A sudden process/power loss between replacements can
    leave a recoverable image without its receipt; this is not a database journal.
    """
    sidecar = image.with_suffix(".json")
    if image.is_symlink() or sidecar.is_symlink():
        raise ArtifactError("Refusing to overwrite symlink image or receipt")
    backups = {}
    temps = []
    committed = []
    try:
        encoded = (json.dumps(receipt, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
        for target in (image, sidecar):
            if target.exists():
                if not target.is_file():
                    raise ArtifactError("Output or receipt is not a regular file")
                backups[target] = _temporary(target.parent, _read_backup(target))
        for target, payload in ((image, data), (sidecar, encoded)):
            temp = _temporary(target.parent, payload)
            temps.append(temp)
            os.replace(temp, target)
            committed.append(target)
    except (OSError, ValueError) as exc:
        for target in reversed(committed):
            backup = backups.pop(target, None)
            if backup:
                try:
                    os.replace(backup, target)
                except OSError:
                    # Keep the backup for manual recovery if the filesystem failed.
                    raise ArtifactError(f"Commit failed; recovery copy: {backup}", code="ARTIFACT_COMMIT_FAILED") from exc
            else:
                target.unlink(missing_ok=True)
        raise ArtifactError(f"Artifact commit failed: {exc}", code="ARTIFACT_COMMIT_FAILED") from exc
    finally:
        for path in temps + list(backups.values()):
            path.unlink(missing_ok=True)
    return sidecar


def _read_backup(path: Path) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ArtifactError("Existing output or receipt exceeds resource limit")
    return data


def _receipt(kind: str, facts: Dict[str, Any], **fields: Any) -> Dict[str, Any]:
    return {"schema": 1, "ok": True, "artifact_kind": kind, "model_calls": 0,
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "model_reported": None, "model_evidence": "unknown",
            **{key: value for key, value in facts.items() if key != "suffix"}, **fields}


def _result(image: Path, receipt: Path, details: Dict[str, Any], **fields: Any) -> Dict[str, Any]:
    return {**details, **fields, "success": True, "image": str(image),
            "images": [str(image)], "receipt": str(receipt)}


def ingest_artifact(source: Path, store_root: Path, *, source_tool: str = "external",
                    requested_model: str = "", prompt: str = "", parent: str = "") -> Dict[str, Any]:
    source = Path(source).expanduser()
    data = _read(source)
    facts = _inspect(data)
    directory = Path(store_root).expanduser().resolve() / "images"
    image = directory / ("ingest-" + facts["sha256"] + facts["suffix"])
    details = _receipt("ingest", facts, source_tool=str(source_tool)[:256],
                       source_name=source.name, model_requested=str(requested_model)[:512],
                       prompt={"original": str(prompt), "used": str(prompt)},
                       parent=str(parent), validation_level="header", image=image.name)
    with _directory_lock(directory):
        sidecar = image.with_suffix(".json")
        if image.exists() and sidecar.is_file() and not image.is_symlink() and not sidecar.is_symlink():
            try:
                old = json.loads(sidecar.read_text(encoding="utf-8"))
                if old.get("sha256") == facts["sha256"] and hashlib.sha256(_read(image)).hexdigest() == facts["sha256"]:
                    return _result(image, sidecar, old, deduplicated=True)
            except (OSError, ValueError, AttributeError):
                pass
            raise ArtifactError("Existing ingest asset is inconsistent; preserve it for inspection")
        if image.exists() or sidecar.exists() or image.is_symlink() or sidecar.is_symlink():
            raise ArtifactError("Incomplete ingest already exists; preserve it for inspection")
        sidecar = _commit(image, data, details)
    return _result(image, sidecar, details, deduplicated=False)


def _bounded_export(function):
    @functools.wraps(function)
    def run(*args, **kwargs):
        # Hold the slot for input snapshots, all decoded buffers, and commit.
        with _EXPORT_SLOTS:
            return function(*args, **kwargs)
    return run


@_bounded_export
def export_artifact(source: Path, output: Path, *, width: int, height: int,
                    format: str = "png", fit: str = "contain", background: str = "transparent",
                    quality: int = 92, focus_x: float = .5, focus_y: float = .5,
                    overwrite: bool = False, metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    _dimensions(width, height)
    fmt = str(format).lower()
    fmt = "jpeg" if fmt == "jpg" else fmt
    if fmt not in ("png", "jpeg", "webp") or fit not in ("contain", "cover"):
        raise ArtifactError("Export supports PNG/JPEG/WebP and contain/cover")
    if type(quality) is not int or not 1 <= quality <= 100:
        raise ArtifactError("Quality must be an integer from 1 to 100")
    for focus in (focus_x, focus_y):
        if isinstance(focus, bool) or not isinstance(focus, (int, float)) or not math.isfinite(focus) or not 0 <= focus <= 1:
            raise ArtifactError("Focus must be a finite number from 0 to 1")
    if not isinstance(background, str) or not (background == "transparent" or re.fullmatch(r"#[0-9a-fA-F]{6}", background)):
        raise ArtifactError("Background must be transparent or #RRGGBB")
    source = Path(source).expanduser().resolve()
    requested = Path(output).expanduser().absolute()
    suffixes = {"png": (".png",), "jpeg": (".jpg", ".jpeg"), "webp": (".webp",)}
    if requested.suffix.lower() not in suffixes[fmt]:
        raise ArtifactError("Output extension must match requested format")
    if source in (requested.resolve(), requested.with_suffix(".json").resolve()):
        raise ArtifactError("Export must preserve the original source")
    data = _read(source)
    _inspect(data)
    Image, ImageOps = _pillow()
    bg = (255, 255, 255, 255) if background == "transparent" and fmt == "jpeg" else (
        (0, 0, 0, 0) if background == "transparent" else
        tuple(int(background[i:i + 2], 16) for i in (1, 3, 5)) + (255,))
    try:
        with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as original:
            _dimensions(*original.size)
            if getattr(original, "n_frames", 1) != 1:
                raise ArtifactError("Animated images require an explicit still frame")
            frame = ImageOps.exif_transpose(original).convert("RGBA")
        if fit == "cover":
            fitted = ImageOps.fit(frame, (width, height), method=Image.Resampling.LANCZOS,
                                  centering=(focus_x, focus_y))
        else:
            fitted = ImageOps.contain(frame, (width, height), method=Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (width, height), bg)
        x = round((width - fitted.width) * focus_x)
        y = round((height - fitted.height) * focus_y)
        canvas.alpha_composite(fitted, (x, y))
        if fmt == "jpeg":
            canvas = canvas.convert("RGB")
        # Copy pixels to discard EXIF/GPS/ICC/text metadata from the original.
        clean = Image.new(canvas.mode, canvas.size)
        clean.paste(canvas)
        buffer = io.BytesIO()
        clean.save(buffer, format=fmt.upper(), **({"quality": quality} if fmt != "png" else {}))
        encoded = buffer.getvalue()
    except ArtifactError:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ArtifactError(f"Cannot decode/export image: {exc}") from exc
    if len(encoded) > MAX_BYTES:
        raise ArtifactError("Export exceeds file resource limit")
    facts = _inspect(encoded)
    safe_metadata = metadata if isinstance(metadata, dict) else {}
    derived_from = str(safe_metadata.get("source_id") or source.name)
    # Only the library identifier is accepted, never arbitrary receipt metadata.
    if Path(derived_from).is_absolute() or ".." in Path(derived_from).parts:
        derived_from = source.name
    recipe = {"width": width, "height": height, "format": fmt, "fit": fit,
              "background": background, "quality": quality, "focus_x": focus_x, "focus_y": focus_y}
    with _directory_lock(requested.parent):
        image = requested
        version = 2
        if image.is_symlink() or image.with_suffix(".json").is_symlink():
            raise ArtifactError("Refusing symlink output")
        while not overwrite and (image.exists() or image.with_suffix(".json").exists()):
            image = requested.with_name(f"{requested.stem}-v{version}{requested.suffix}")
            version += 1
        if source in (image.resolve(), image.with_suffix(".json").resolve()):
            raise ArtifactError("Export must preserve the original source")
        details = _receipt("export", facts, image=image.name, derived_from=derived_from,
                           source_sha256=hashlib.sha256(data).hexdigest(), processing=recipe,
                           validation_level="decoded", model_requested="")
        receipt = _commit(image, encoded, details)
    return _result(image, receipt, details)
