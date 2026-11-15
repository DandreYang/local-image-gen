#!/usr/bin/env python3
"""Build and verify a fixed, local-only candidate; never installs or executes it."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import struct
import subprocess
import sys
import tempfile
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ARCHIVE_ROOT = "local-image-gen/"
MANIFEST_NAME = ARCHIVE_ROOT + "candidate-manifest.json"
SCHEMA = "local-image-gen-candidate/1"
MAX_ENTRIES = 64
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_MANIFEST_BYTES = 256 * 1024
MAX_ARCHIVE_BYTES = MAX_TOTAL_BYTES + 512 * 1024
FIXED_TIME = (1980, 1, 1, 0, 0, 0)
STATIC_FILES = (
    ".env.example",  # Explicit, tracked example template; no other env files.
    "CHANGELOG.md", "LICENSE", "README.md", "README.zh-CN.md", "SKILL.md", "install.sh",
    "requirements-artifacts.txt", "references/prompts.md", "references/providers.md",
    "docs/local-artifacts.md", "docs/local-candidate.md",
    "scripts/local_image_gen.py", "scripts/prompt_compile.py", "scripts/studio_report.py",
    "scripts/image_contract.py", "scripts/artifact_ops.py", "scripts/build_local_candidate.py",
    "scripts/gemini_interactions.py",
    "scripts/codex_images.py",
    "studio/server.py", "studio/director.py", "studio/job.py", "studio/templates.py",
    "studio/snippets.py", "studio/store_lease.py", "contracts/image-capabilities.v1.json",
    "contracts/studio-workflow.v1.schema.json", "studio/client/index.html",
    "studio/client/assets/deep-space-grid.png",
)
EXECUTABLE_FILES = {"install.sh", "scripts/local_image_gen.py", "scripts/build_local_candidate.py"}
ASSET_PATTERN = re.compile(r"^/assets/(index-[A-Za-z0-9_-]+\.(js|css))$")
HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class CandidateError(ValueError):
    def __init__(self, message: str, *, code: str = "CANDIDATE_INVALID") -> None:
        super().__init__(message)
        self.code = code


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _mode(relative: str) -> int:
    return 0o755 if relative in EXECUTABLE_FILES else 0o644


def _fingerprint(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _path_fd_identity(info: os.stat_result) -> tuple:
    # CPython Windows lstat reports creation time as ctime, while fstat can
    # report ChangeTime (cpython#157671). Keep full same-API ctime snapshots.
    if sys.platform == "win32":
        return _fingerprint(info)[:-1] + (getattr(info, "st_birthtime_ns", info.st_ctime_ns),)
    return _fingerprint(info)


def _regular_stat(path: Path) -> os.stat_result:
    """Reject links anywhere in the source path before opening its content."""
    for parent in reversed(path.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise CandidateError("Candidate source parent must be a real directory")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise CandidateError("Candidate source must be a regular file with exactly one link")
    return info


def _read_source(root: Path, relative: str) -> Tuple[bytes, Tuple[tuple, tuple]]:
    path = root / relative
    try:
        before = _regular_stat(path)
        if before.st_size > MAX_FILE_BYTES:
            raise CandidateError("Required candidate source exceeds the file budget")
        descriptor = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                             getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(descriptor, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if _path_fd_identity(opened) != _path_fd_identity(before):
                raise CandidateError("Candidate source changed before reading", code="SOURCE_CHANGED")
            data = handle.read(MAX_FILE_BYTES + 1)
            after = os.fstat(handle.fileno())
        if (len(data) != before.st_size or _fingerprint(after) != _fingerprint(opened) or
                _fingerprint(_regular_stat(path)) != _fingerprint(before)):
            raise CandidateError("Candidate source changed while reading", code="SOURCE_CHANGED")
        return data, (_fingerprint(before), _fingerprint(opened))
    except OSError as exc:
        raise CandidateError("Cannot read required candidate source: " + relative) from exc


class _AssetLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: List[Tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        names = [name for name, _ in attrs]
        if tag in {"script", "link"} and len(names) != len(set(names)):
            raise CandidateError("Client index contains duplicate resource attributes")
        values = dict(attrs)
        if tag == "script" and values.get("src"):
            self.links.append((values["src"], "js"))
        if tag == "link" and "stylesheet" in str(values.get("rel") or "").split():
            self.links.append((values.get("href") or "", "css"))


def _asset_paths(index: bytes) -> List[str]:
    parser = _AssetLinks()
    try:
        parser.feed(index.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise CandidateError("Client index is not valid UTF-8 HTML") from exc
    selected = []
    kinds = []
    for link, kind in parser.links:
        match = ASSET_PATTERN.fullmatch(link)
        if not match or match.group(2) != kind:
            raise CandidateError("Client index contains an unsupported script or stylesheet reference")
        selected.append("studio/client/assets/" + match.group(1))
        kinds.append(kind)
    if sorted(kinds) != ["css", "js"]:
        raise CandidateError("Client index must reference exactly one index JavaScript and one stylesheet")
    return sorted(selected)


def _git(root: Path, *args: str) -> Optional[str]:
    try:
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                                text=True, timeout=3, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _source_identity(root: Path, payload: Dict[str, bytes], assets: List[str]) -> dict:
    # A package living inside another checkout must not inherit that ancestor's HEAD.
    top = _git(root, "rev-parse", "--show-toplevel") if (root / ".git").exists() else None
    exact_repo = bool(top and Path(top).resolve() == root.resolve())
    head = _git(root, "rev-parse", "HEAD") if exact_repo else None
    branch = _git(root, "symbolic-ref", "--short", "HEAD") if head else None
    status = _git(root, "status", "--porcelain", "--untracked-files=normal") if head else None
    return {"head": head, "channel": branch or "packaged",
            "dirty": bool(status) if status is not None else None,
            "clienthash": _source_identity_clienthash(payload, assets)}


def _zip_info(name: str, mode: int) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=FIXED_TIME)
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | mode) << 16
    info.compress_type = zipfile.ZIP_STORED
    return info


def _candidate_id(manifest: dict) -> str:
    return hashlib.sha256(_canonical({key: value for key, value in manifest.items() if key != "candidate_id"})).hexdigest()


def build_candidate(package_root: Path, output: Path) -> dict:
    root = Path(os.path.abspath(str(package_root)))
    destination = Path(os.path.abspath(str(output)))
    if destination.exists() or destination.is_symlink():
        raise CandidateError("Destination already exists; it was preserved", code="DESTINATION_EXISTS")
    if not destination.parent.is_dir():
        raise CandidateError("Destination parent directory does not exist")
    payload: Dict[str, bytes] = {}
    snapshots = {}
    index = "studio/client/index.html"
    payload[index], snapshots[index] = _read_source(root, index)
    assets = _asset_paths(payload[index])
    for relative in sorted(set(STATIC_FILES) | set(assets)):
        if relative != index:
            payload[relative], snapshots[relative] = _read_source(root, relative)
            if sum(map(len, payload.values())) > MAX_TOTAL_BYTES:
                raise CandidateError("Candidate payload exceeds the archive budget")
    if len(payload) + 1 > MAX_ENTRIES or sum(map(len, payload.values())) > MAX_TOTAL_BYTES:
        raise CandidateError("Candidate payload exceeds the archive budget")
    manifest = {
        "schema": SCHEMA,
        "source_build_identity": _source_identity(root, payload, assets),
        "packaged_runtime_identity": {"revision": None, "channel": "packaged"},
        "verification": "integrity_only_not_a_signature",
        "files": {name: {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data), "mode": _mode(name)}
                  for name, data in sorted(payload.items())},
    }
    manifest["candidate_id"] = _candidate_id(manifest)
    descriptor = -1
    temporary: Optional[Path] = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=".local-image-gen-candidate-", suffix=".zip", dir=str(destination.parent))
        temporary = Path(temporary_name)
        with os.fdopen(descriptor, "w+b") as handle:
            descriptor = -1
            with zipfile.ZipFile(handle, "w", allowZip64=False) as archive:
                members = {ARCHIVE_ROOT + name: data for name, data in payload.items()}
                members[MANIFEST_NAME] = _canonical(manifest) + b"\n"
                for name, data in sorted(members.items()):
                    relative = name[len(ARCHIVE_ROOT):]
                    archive.writestr(_zip_info(name, _mode(relative)), data)
            handle.flush()
            os.fsync(handle.fileno())
        verified = verify_candidate(temporary)
        for relative, snapshot in snapshots.items():
            try:
                # Reopen through the same guarded reader: Windows path ctime
                # alone cannot detect changes with a restored modification time.
                data, current = _read_source(root, relative)
                unchanged = current == snapshot and data == payload[relative]
            except (OSError, CandidateError):
                unchanged = False
            if not unchanged:
                raise CandidateError("Candidate source changed after reading", code="SOURCE_CHANGED")
        try:
            os.link(str(temporary), str(destination))
        except FileExistsError as exc:
            raise CandidateError("Destination already exists; it was preserved", code="DESTINATION_EXISTS") from exc
        except OSError as exc:
            raise CandidateError("Cannot publish candidate atomically; no destination was replaced") from exc
        return {**verified, "command": "build", "archive": str(destination)}
    finally:
        if descriptor != -1:
            os.close(descriptor)
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _json_object(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise CandidateError("Candidate manifest contains duplicate JSON keys")
        result[key] = value
    return result


def _preflight(handle: Any) -> Tuple[int, int]:
    handle.seek(0, os.SEEK_END)
    length = handle.tell()
    if length < 22 or length > MAX_ARCHIVE_BYTES:
        raise CandidateError("Candidate archive size is outside the budget")
    handle.seek(-22, os.SEEK_END)
    signature, disk, directory_disk, disk_count, count, directory_bytes, offset, comment = struct.unpack("<4s4H2LH", handle.read(22))
    if (signature != b"PK\x05\x06" or disk or directory_disk or disk_count != count or comment or
            count > MAX_ENTRIES or count == 0 or directory_bytes > 128 * 1024 or
            offset + directory_bytes != length - 22):
        raise CandidateError("Unsupported or oversized candidate ZIP directory")
    handle.seek(0)
    return offset, count


def _verify_local_headers(handle: Any, infos: list, directory_offset: int) -> None:
    expected_offset = 0
    for info in infos:
        if info.header_offset != expected_offset:
            raise CandidateError("Candidate ZIP contains unindexed or reordered data")
        handle.seek(info.header_offset)
        header = handle.read(30)
        if len(header) != 30:
            raise CandidateError("Candidate ZIP local header is incomplete")
        signature, version, flags, compression, time, date, crc, compressed, size, name_bytes, extra = struct.unpack("<4s5H3L2H", header)
        encoded = info.filename.encode("ascii")
        if (signature != b"PK\x03\x04" or version != 20 or flags != info.flag_bits or compression or
                time != 0 or date != 33 or crc != info.CRC or compressed != info.file_size or
                size != info.file_size or name_bytes != len(encoded) or extra or handle.read(name_bytes) != encoded):
            raise CandidateError("Candidate ZIP local and central metadata disagree")
        expected_offset += 30 + name_bytes + info.file_size
    if expected_offset != directory_offset:
        raise CandidateError("Candidate ZIP contains unindexed extra data")


def _allowed_name(name: str) -> bool:
    if "\\" in name or not name.startswith(ARCHIVE_ROOT):
        return False
    relative = name[len(ARCHIVE_ROOT):]
    if relative in STATIC_FILES or name == MANIFEST_NAME:
        return True
    return bool(re.fullmatch(r"studio/client/assets/index-[A-Za-z0-9_-]+\.(js|css)", relative))


def _validate_manifest(manifest: Any, members: Dict[str, zipfile.ZipInfo]) -> dict:
    keys = {"schema", "candidate_id", "source_build_identity", "packaged_runtime_identity", "verification", "files"}
    if not isinstance(manifest, dict) or set(manifest) != keys or manifest["schema"] != SCHEMA:
        raise CandidateError("Unsupported candidate manifest schema")
    identity = manifest["source_build_identity"]
    if not isinstance(identity, dict) or set(identity) != {"head", "channel", "dirty", "clienthash"}:
        raise CandidateError("Invalid candidate source identity")
    head = identity["head"]
    if (head is not None and (not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head)) or
            not isinstance(identity["channel"], str) or not 0 < len(identity["channel"]) <= 256 or
            any(ord(char) < 32 for char in identity["channel"]) or
            identity["dirty"] is not None and type(identity["dirty"]) is not bool or
            not isinstance(identity["clienthash"], str) or not HASH_PATTERN.fullmatch(identity["clienthash"])):
        raise CandidateError("Invalid candidate source identity values")
    if (manifest["packaged_runtime_identity"] != {"revision": None, "channel": "packaged"} or
            manifest["verification"] != "integrity_only_not_a_signature"):
        raise CandidateError("Candidate provenance statement is invalid")
    identifier = manifest["candidate_id"]
    if not isinstance(identifier, str) or not HASH_PATTERN.fullmatch(identifier) or identifier != _candidate_id(manifest):
        raise CandidateError("Candidate manifest identifier does not match its content")
    files = manifest["files"]
    if not isinstance(files, dict) or not files or len(files) >= MAX_ENTRIES:
        raise CandidateError("Candidate file manifest is invalid")
    if set(members) != {ARCHIVE_ROOT + name for name in files} | {MANIFEST_NAME}:
        raise CandidateError("Candidate ZIP and file manifest do not contain the same members")
    for name, row in files.items():
        if not isinstance(row, dict) or set(row) != {"sha256", "bytes", "mode"}:
            raise CandidateError("Candidate file metadata is invalid")
        if (not isinstance(row["sha256"], str) or not HASH_PATTERN.fullmatch(row["sha256"]) or
                type(row["bytes"]) is not int or not 0 <= row["bytes"] <= MAX_FILE_BYTES or
                type(row["mode"]) is not int or row["mode"] != _mode(name) or
                row["bytes"] != members[ARCHIVE_ROOT + name].file_size):
            raise CandidateError("Candidate file size, hash or mode metadata is invalid")
    return files


def verify_candidate(path: Path) -> dict:
    archive_path = Path(os.path.abspath(str(path)))
    try:
        before = _regular_stat(archive_path)
        descriptor = os.open(str(archive_path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                             getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(descriptor, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if _path_fd_identity(opened) != _path_fd_identity(before):
                raise CandidateError("Candidate ZIP changed before reading")
            directory_offset, declared_count = _preflight(handle)
            with zipfile.ZipFile(handle) as archive:
                infos = archive.infolist()
                names = [info.filename for info in infos]
                if len(infos) != declared_count or len(infos) > MAX_ENTRIES or len(names) != len(set(names)) or names != sorted(names):
                    raise CandidateError("Candidate ZIP has duplicate, unordered or excessive members")
                members = {info.filename: info for info in infos}
                if MANIFEST_NAME not in members or sum(info.file_size for info in infos) > MAX_TOTAL_BYTES:
                    raise CandidateError("Candidate ZIP is missing its manifest or exceeds the unpacked budget")
                if archive.comment or min(info.header_offset for info in infos) != 0:
                    raise CandidateError("Candidate ZIP contains unsupported extra data")
                for info in infos:
                    limit = MAX_MANIFEST_BYTES if info.filename == MANIFEST_NAME else MAX_FILE_BYTES
                    relative = info.filename[len(ARCHIVE_ROOT):]
                    if (not _allowed_name(info.filename) or info.is_dir() or not 0 <= info.file_size <= limit or
                            info.compress_type != zipfile.ZIP_STORED or info.compress_size != info.file_size or
                            info.create_system != 3 or info.external_attr >> 16 != stat.S_IFREG | _mode(relative) or
                            info.flag_bits & ~0x800 or info.extra or info.comment or info.date_time != FIXED_TIME):
                        raise CandidateError("Candidate ZIP contains an unsupported path, type, size or mode")
                _verify_local_headers(handle, infos, directory_offset)
                raw_manifest = archive.read(MANIFEST_NAME)
                manifest = json.loads(raw_manifest.decode("utf-8"), object_pairs_hook=_json_object)
                files = _validate_manifest(manifest, members)
                index = archive.read(ARCHIVE_ROOT + "studio/client/index.html")
                assets = _asset_paths(index)
                if set(files) != set(STATIC_FILES) | set(assets):
                    raise CandidateError("Candidate files differ from the explicit runtime and skill allowlist")
                payload = {}
                for name, row in files.items():
                    data = archive.read(ARCHIVE_ROOT + name)
                    if len(data) != row["bytes"] or hashlib.sha256(data).hexdigest() != row["sha256"]:
                        raise CandidateError("Candidate file content does not match its manifest")
                    if name in assets:
                        payload[name] = data
                if _source_identity_clienthash(payload, assets) != manifest["source_build_identity"]["clienthash"]:
                    raise CandidateError("Candidate client hash does not match the selected assets")
            handle.seek(0)
            digest = hashlib.sha256()
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
            if (_fingerprint(os.fstat(handle.fileno())) != _fingerprint(opened) or
                    _fingerprint(_regular_stat(archive_path)) != _fingerprint(before)):
                raise CandidateError("Candidate ZIP changed while reading")
        return {"success": True, "command": "verify", "archive": str(archive_path), "sha256": digest.hexdigest(),
                "candidate_id": manifest["candidate_id"], "file_count": len(files),
                "total_bytes": sum(row["bytes"] for row in files.values()), "archive_bytes": before.st_size,
                "model_calls": 0, "verification": "integrity_only_not_a_signature"}
    except CandidateError:
        raise
    except (OSError, ValueError, KeyError, RuntimeError, zipfile.BadZipFile, EOFError, struct.error) as exc:
        raise CandidateError("Cannot verify candidate archive; input is missing, malformed or inconsistent") from exc


def _source_identity_clienthash(payload: Dict[str, bytes], assets: List[str]) -> str:
    rows = [{"name": Path(name).name, "sha256": hashlib.sha256(payload[name]).hexdigest()} for name in assets]
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CandidateError("Invalid candidate command arguments")


def main(argv: Optional[List[str]] = None) -> int:
    try:
        parser = _ArgumentParser(description=__doc__)
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument("--output", type=Path, help="Build a new local ZIP; existing paths are preserved.")
        action.add_argument("--verify", type=Path, help="Verify an archive without executing or extracting it.")
        args = parser.parse_args(argv)
        result = verify_candidate(args.verify) if args.verify else build_candidate(Path(__file__).resolve().parents[1], args.output)
    except CandidateError as exc:
        print(json.dumps({"success": False, "code": exc.code, "error": str(exc), "model_calls": 0}, ensure_ascii=False))
        return 1
    except OSError:
        print(json.dumps({"success": False, "code": "CANDIDATE_IO_ERROR", "error": "Candidate I/O failed; no existing destination was replaced", "model_calls": 0}))
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
