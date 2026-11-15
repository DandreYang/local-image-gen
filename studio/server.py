#!/usr/bin/env python3
"""Local studio for local-image-gen. Stdlib only. Default bind is loopback."""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import mimetypes
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
import weakref
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as BaseThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

import hashlib
import inspect

from director import look_at_image
from job import brief as build_brief, merge_revision_draft, provider_allowed_aspects, reference_notes, strip_reference_notes, split_revision_draft, REVISION_HEADER
from snippets import add_snippet, color_sentence, delete_snippet, list_snippets as load_snippets
from store_lease import StoreLeaseError, studio_store_lease
import local_image_gen as cli


class ThreadingHTTPServer(BaseThreadingHTTPServer):
    """Bind Studio without making startup wait for a reverse DNS lookup."""

    def server_bind(self) -> None:
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


WORKSPACE = Path(__file__).resolve().parents[1]
CLI = WORKSPACE / "scripts" / "local_image_gen.py"
CLIENT = Path(__file__).resolve().parent / "client"
STUDIO_API_PREFIX = "/studio-api"


def studio_fixture_enabled() -> bool:
    return os.environ.get("LOCAL_IMAGE_GEN_STUDIO_FIXTURE", "").strip().lower() in {"1", "true", "yes"}


def fixture_outputs_root() -> Path:
    """Fixture runs get their own store so canned images never touch the real library."""
    return (cli.default_share_home() / "fixture-outputs").resolve()


def _fixture_requested_before_import() -> bool:
    if studio_fixture_enabled():
        return True
    return Path(sys.argv[0]).name == "server.py" and "--fixture" in sys.argv[1:]


def resolve_outputs_root() -> Path:
    """Studio storage follows the CLI: workspace/outputs → ~/.local-image-gen store.

    Priority: explicit Studio override > fixture store > CLI store override >
    Dyro workspace store > package-local ``outputs``. Overrides are used as-is
    and never re-point a workspace ``outputs`` link.
    """
    override = os.environ.get("LOCAL_IMAGE_GEN_STUDIO_OUTPUTS", "").strip()
    if override:
        return Path(os.path.expanduser(override)).resolve()
    if _fixture_requested_before_import():
        return fixture_outputs_root()
    for start in (Path.cwd(), WORKSPACE):
        found = cli.find_dyro_workspace(start)
        if found is not None:
            name = cli.dyro_workspace_name(found) or found.name
            store = cli.generated_images_root(name)
            if cli.outputs_store_overridden():
                # Explicit store override: a pure sink, never touches the workspace link.
                return store
            return cli.workspace_outputs_dir(found, store)
    return WORKSPACE / "outputs"


OUTPUTS = resolve_outputs_root()
IMAGE_DIR = OUTPUTS / "images"
JOB_DIR = OUTPUTS / ".jobs"


def ensure_private_storage_root(root: Path, images: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    images.mkdir(parents=True, exist_ok=True)
    for path in (root, images):
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def fixture_png_bytes() -> bytes:
    width, height = 64, 64
    raw = b"".join(b"\x00" + (b"\x70\x88\xa0" * width) for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
INBOX = IMAGE_DIR / "inbox"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
OVERLAY_MAX_BYTES = 20 * 1024 * 1024
COMPOSITE_MAX_BYTES = 40 * 1024 * 1024
OVERLAY_DIR = OUTPUTS / "overlays"
MASK_DIR = OUTPUTS / ".masks"
PROJECTS_DIR = OUTPUTS / "projects"
THUMB_DIR = OUTPUTS / ".thumbs"
TRASH_DIR = OUTPUTS / ".trash"
INDEX_PATH = OUTPUTS / ".index.json"
PROJECT_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
STATIC_MIME = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
}
HOST = "127.0.0.1"
DEFAULT_PORT = 8765
LAN_WARNING = "warning: LAN bind shares this machine's image backends with the network."
MAX_PARALLEL = 2
MAX_JSON_BYTES = 10 * 1024 * 1024
MAX_BATCH_JOBS = 24
MAX_ACTIVE_BATCHES = 2
STUDIO_TOKEN: Optional[str] = None
STUDIO_TOKEN_HEADER = "X-Studio-Token"
BIND_HOST = HOST
_BATCH_DIR = OUTPUTS / ".batches"
BATCH_DIR = _BATCH_DIR
_BATCHES: Dict[str, Dict[str, Any]] = {}
_BATCH_LOCK = threading.Lock()
_BATCHES_LOADED = False
_BATCH_LOAD_LOCK = threading.Lock()
_BATCH_WORKERS_LOCK = threading.Lock()
_BATCH_WORKERS = weakref.WeakKeyDictionary()
_REQUEST_INDEX: Dict[str, Dict[str, Any]] = {}
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_ACTIVE_BATCH_STATUSES = frozenset({"queued", "running"})
_DONE_JOB_STATUSES = frozenset({"done"})
_UNFINISHED_JOB_STATUSES = frozenset({"failed", "queued", "skipped", "interrupted"})
_SAFE_RETRY_JOB_STATUSES = frozenset({"failed", "queued", "skipped"})
_artifact_ops_module: Any = None


class StudioConflictError(Exception):
    """HTTP 409 business conflict (idempotency / uncertain retry)."""

    def __init__(self, message: str, *, code: str = "CONFLICT", existing_batch: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status = 409
        self.http_status = 409
        self.code = code
        self.existing_batch = existing_batch


class StudioServiceError(Exception):
    """HTTP 5xx with an explicit machine code."""

    def __init__(self, message: str, *, status: int = 503, code: str = "SERVICE_ERROR") -> None:
        super().__init__(message)
        self.status = status
        self.http_status = status
        self.code = code


_STATIC_LOOPBACK_NAMES = {"127.0.0.1", "::1", "localhost", "0.0.0.0", "::"}


def primary_lan_ipv4() -> Optional[str]:
    """Best-effort local IPv4 without blocking on hostname/mDNS lookup."""
    try:
        import socket as _socket

        with _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = str(sock.getsockname()[0] or "")
            return ip or None
    except OSError:
        return None


def loopback_hostnames() -> "set[str]":
    names = set(_STATIC_LOOPBACK_NAMES)
    lan_ip = primary_lan_ipv4()
    if lan_ip:
        names.add(lan_ip)
    return names


def bound_addresses(bind_host: str) -> "set[str]":
    """Addresses a client can actually reach when we bind ``bind_host``."""
    if bind_host in {"0.0.0.0", "::"}:
        return loopback_hostnames() | {"*"}
    if bind_host in _STATIC_LOOPBACK_NAMES:
        return set(_STATIC_LOOPBACK_NAMES)
    return set(_STATIC_LOOPBACK_NAMES) | {bind_host}


def host_allows(host_header: Any, bind_host: str) -> bool:
    """Board 2026-08-23 P0-A: the Host header must name an address we really bound.

    DNS-rebinding attacks win by making the browser send an attacker-chosen
    Host to a same-origin-seeming request; comparing against the bound
    addresses closes that. Host is optional for CLI clients (no header).
    """
    if not host_header:
        return True
    raw = str(host_header).strip()
    if not raw:
        return False
    netloc = (urlparse(f"//{raw}" if "//" not in raw else raw).netloc or raw).lower()
    hostname = netloc.rsplit(":", 1)[0].strip("[]") if netloc else ""
    if not hostname:
        return False
    allowed_names = {item.lower() for item in bound_addresses(bind_host)}
    if "*" in allowed_names:
        return True
    try:
        import ipaddress as _ipaddress

        candidate = _ipaddress.ip_address(hostname)
        allowed: "set[str]" = set()
        for item in allowed_names:
            try:
                allowed.add(str(_ipaddress.ip_address(item.strip("[]"))))
            except ValueError:
                allowed.add(item)
        return str(candidate) in allowed
    except ValueError:
        return hostname in allowed_names


def issue_studio_token() -> str:
    global STUDIO_TOKEN
    import secrets as _secrets

    STUDIO_TOKEN = _secrets.token_urlsafe(24)
    return STUDIO_TOKEN


def studio_token_required(bind_host: str) -> bool:
    return bind_host not in {"127.0.0.1", "::1", "localhost"}


def studio_token_ok(headers: Any, *, client_host: str = "", request_path: str = "") -> bool:
    if STUDIO_TOKEN is None:
        return True
    if request_path == "/api/runtime" and client_host:
        try:
            import ipaddress as _ipaddress

            if _ipaddress.ip_address(client_host).is_loopback:
                return True
        except ValueError:
            pass
    supplied = str(headers.get(STUDIO_TOKEN_HEADER) or "").strip()
    if not supplied:
        cookie = str(headers.get("Cookie") or "")
        match = re.search(r"(?:^|;\s*)studio_token=([A-Za-z0-9_\-]+)", cookie)
        supplied = match.group(1) if match else ""
    import hmac as _hmac

    return bool(supplied) and _hmac.compare_digest(supplied, STUDIO_TOKEN)


def public_studio_url(host: str, port: int) -> str:
    if host in {"0.0.0.0", "::"}:
        return f"http://127.0.0.1:{port}"
    return f"http://{host}:{port}"


def print_studio_banner(host: str, port: int) -> None:
    if host in {"0.0.0.0", "::"}:
        print(f"local studio  http://127.0.0.1:{port}", flush=True)
        for url in cli.lan_studio_urls(port):
            print(f"LAN          {url}", flush=True)
        print(LAN_WARNING, flush=True)
    else:
        print(f"local studio  http://{host}:{port}", flush=True)
    try:
        resolved = OUTPUTS.resolve()
    except OSError:
        resolved = OUTPUTS
    if resolved != OUTPUTS:
        print(f"outputs      {OUTPUTS} -> {resolved}", flush=True)
    else:
        print(f"outputs      {OUTPUTS}", flush=True)
    if studio_fixture_enabled():
        print("fixture      on  (no model quota; canned images stay in the fixture store above)", flush=True)


def maybe_open_browser(url: str, *, open_browser: bool) -> None:
    if not open_browser:
        return
    try:
        webbrowser.open(url)
    except Exception as exc:
        print(f"warning: could not open browser: {exc}", flush=True)


def json_bytes(payload: Any, status: int = 200) -> tuple[int, bytes, str]:
    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    return status, body, "application/json; charset=utf-8"


def parse_cli_json(text: str) -> Optional[Dict[str, Any]]:
    blob = (text or "").strip()
    if not blob:
        return None
    for candidate in reversed(blob.splitlines()):
        candidate = candidate.strip()
        if not candidate.startswith("{"):
            continue
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _load_image_contract() -> Any:
    """Lazy import Grok's image_contract; absence must not break Studio."""
    try:
        if str(WORKSPACE / "scripts") not in sys.path:
            sys.path.insert(0, str(WORKSPACE / "scripts"))
        import image_contract  # type: ignore

        return image_contract
    except Exception:
        return None


def studio_doctor_payload(*, skip_update_check: bool = True) -> Dict[str, Any]:
    # Fixture startup must not inspect accounts or contact the update service.
    payload = {"success": True, "fixture": True, "providers": []} if studio_fixture_enabled() else run_cli(
        ["doctor"], timeout=25, skip_update_check=skip_update_check
    )
    providers = payload.get("providers")
    if isinstance(providers, list):
        payload["providers"] = annotate_studio_providers(providers)
    payload["studio_runtime"] = {
        "fixture": studio_fixture_enabled(),
        "bind_host": BIND_HOST,
        "outputs_root": str(OUTPUTS),
    }
    contract = _load_image_contract()
    if contract is not None and hasattr(contract, "build_identity"):
        try:
            payload["identity"] = contract.build_identity(
                WORKSPACE, str(getattr(cli, "__version__", "") or "")
            )
        except Exception:
            pass
    return payload


STUDIO_UNSAFE_AGENT_PROVIDERS = {"agy", "antigravity", "cursor"}
STUDIO_SAFE_PROVIDER_ORDER = cli.AUTO_PROVIDER_ORDER

# Aspects a provider can actually draw live in one place (studio/job.py) so the
# brief, the confirm gate and the model catalog can never disagree.
def provider_aspects(provider: Any) -> Tuple[str, ...]:
    return provider_allowed_aspects(str(provider or ""))


def studio_provider_allowed(provider: Any) -> bool:
    return str(provider or "").strip().lower() not in STUDIO_UNSAFE_AGENT_PROVIDERS


def annotate_studio_providers(providers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for raw in providers:
        if not isinstance(raw, dict):
            continue
        row = dict(raw)
        enabled = studio_provider_allowed(row.get("provider"))
        row["studio_enabled"] = enabled
        if not enabled:
            row["studio_disabled_reason"] = "该通路当前依赖通用编程代理，尚未达到 Studio 仅生图权限隔离要求"
        rows.append(row)
    priority = {name: index for index, name in enumerate(STUDIO_SAFE_PROVIDER_ORDER)}
    return sorted(rows, key=lambda row: priority.get(str(row.get("provider")), len(priority)))


def studio_provider_available(row: Dict[str, Any]) -> bool:
    provider = str(row.get("provider") or "")
    if not studio_provider_allowed(provider) or row.get("studio_enabled") is False:
        return False
    if provider == "codex":
        return bool(row.get("subscription"))
    return bool(row.get("subscription") or row.get("api_key"))


def resolve_studio_provider(requested: Any, providers: List[Dict[str, Any]]) -> str:
    wanted = str(requested or "auto").strip().lower() or "auto"
    indexed = {str(row.get("provider") or ""): row for row in providers if isinstance(row, dict)}
    if wanted != "auto":
        if not studio_provider_allowed(wanted):
            raise ValueError(f"Studio 暂未安全开放 {wanted} 通路")
        row = indexed.get(wanted)
        if row is None or not studio_provider_available(row):
            raise ValueError(f"Studio 的 {wanted} 安全通路当前不可用")
        return wanted
    for provider in STUDIO_SAFE_PROVIDER_ORDER:
        row = indexed.get(provider)
        if row is not None and studio_provider_available(row):
            return provider
    raise ValueError("没有可用的 Studio 安全通路；请登录 Grok/Codex 或配置官方 API Key")


def studio_brief_provider(requested: Any, providers: List[Dict[str, Any]], model: Any = "") -> str:
    """Local brief may name a safe provider before login; confirm still fail-closes.

    In `auto` mode a chosen model implies its provider: picking `gpt-image-2` means
    Codex, never "auto → Grok with a Codex model" that the confirm gate would reject.
    """
    if studio_fixture_enabled():
        return "fixture"
    wanted = str(requested or "auto").strip().lower() or "auto"
    if wanted != "auto":
        if not studio_provider_allowed(wanted):
            raise ValueError(f"Studio 暂未安全开放 {wanted} 通路")
        return wanted
    chosen_model = str(model or "").strip()
    if chosen_model:
        indexed = {str(row.get("provider") or ""): row for row in providers if isinstance(row, dict)}
        for provider in STUDIO_SAFE_PROVIDER_ORDER:
            row = indexed.get(provider)
            if row is None or not studio_provider_available(row):
                continue
            if any(
                item.get("provider") == provider and item.get("model") == chosen_model
                for item in studio_models_payload().get("models") or []
            ):
                return provider
    try:
        return resolve_studio_provider("auto", providers)
    except ValueError:
        return "auto"


def current_studio_providers() -> List[Dict[str, Any]]:
    if studio_fixture_enabled():
        return []
    loaded = cli.env_search_files(None)
    return annotate_studio_providers(cli.list_provider_status(loaded))


def studio_models_payload() -> Dict[str, Any]:
    """Expose only models reachable through non-agent Studio providers."""
    contract = _load_image_contract()
    if contract is not None and hasattr(contract, "studio_model_rows"):
        try:
            raw_rows = contract.studio_model_rows()
            rows: List[Dict[str, Any]] = []
            for raw in raw_rows or []:
                if not isinstance(raw, dict):
                    continue
                provider = str(raw.get("provider") or "")
                if not studio_provider_allowed(provider):
                    continue
                if raw.get("studio_allowed") is False:
                    continue
                rows.append(dict(raw))
            if rows:
                priority = {name: index for index, name in enumerate(STUDIO_SAFE_PROVIDER_ORDER)}
                rows.sort(key=lambda row: (
                    priority.get(str(row.get("provider")), len(priority)),
                    row.get("model") != cli.DEFAULT_MODEL_FOR_PROVIDER.get(str(row.get("provider"))),
                ))
                return {"success": True, "models": rows}
        except Exception:
            pass
    return {"success": False, "models": [], "error": "模型能力目录不可用；请检查安装后重启 Studio"}


STUDIO_MODEL_SELECTION_FIELDS = (
    "model_display_name", "model_selection", "model_wire", "image_family",
    "image_family_evidence", "model_transport",
)


def studio_model_selection_context(provider: Any, model: Any) -> Dict[str, Any]:
    """Describe the current selection, independently of actual model evidence."""
    contract = _load_image_contract()
    capability = contract.provider_capability(str(provider or ""), str(model or "")) if contract is not None else {}
    return {
        key: capability.get("display_name" if key == "model_display_name" else key)
        for key in STUDIO_MODEL_SELECTION_FIELDS
    }


def normalize_studio_generation_settings(
    provider: str,
    model: Any,
    resolution: Any,
    providers: List[Dict[str, Any]],
) -> Dict[str, str]:
    indexed = {str(row.get("provider") or ""): row for row in providers if isinstance(row, dict)}
    selected_model = str(model or indexed.get(provider, {}).get("default_model") or "").strip()
    selected_resolution = str(resolution or "").strip()
    warning = ""
    if selected_model and selected_resolution:
        model_row = next(
            (
                row
                for row in studio_models_payload().get("models") or []
                if row.get("provider") == provider and row.get("model") == selected_model
            ),
            None,
        )
        supported = list((model_row or {}).get("resolutions") or [])
        if selected_resolution not in supported:
            warning = f"{provider} / {selected_model} 不接受 {selected_resolution} 清晰度，已改用模型原生尺寸"
            selected_resolution = ""
    return {"model": selected_model, "resolution": selected_resolution, "warning": warning}


def redact_public_text(text: Any) -> str:
    return cli.redact_secrets(str(text or ""))


def _redact_deep(value: Any) -> Any:
    """Board 2026-08-23 P1-4: redact every string, whatever field carries it."""
    if isinstance(value, str):
        return redact_public_text(value)
    if isinstance(value, list):
        return [_redact_deep(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_deep(item) for key, item in value.items()}
    return value


def redact_cli_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Strip keys from CLI JSON before it reaches receipts, batches, or the UI."""
    out = dict(payload)
    if out.get("error"):
        out["error"] = redact_public_text(out["error"])
    if out.get("details"):
        out["details"] = redact_public_text(out["details"])
    notes = out.get("notes")
    if isinstance(notes, list):
        out["notes"] = [redact_public_text(item) for item in notes]
    elif isinstance(notes, str):
        out["notes"] = redact_public_text(notes)
    for key, value in out.items():
        if key not in {"error", "details", "notes"}:
            out[key] = _redact_deep(value)
    return out


def attach_saved_artifact(payload: Dict[str, Any]) -> Dict[str, Any]:
    """If the CLI saved a file then failed aspect check, surface that path."""
    error = payload.get("error")
    if isinstance(error, str) and error.startswith("{"):
        nested = parse_cli_json(error)
        if nested and nested.get("error"):
            payload["error"] = nested["error"]
    text = str(payload.get("error") or "")
    match = re.search(r"(local-generated-image-\S+\.(?:png|jpg|jpeg|webp))", text)
    if not match:
        return payload
    saved = IMAGE_DIR / match.group(1)
    if saved.is_file():
        payload["saved_image"] = str(saved)
        payload["saved_but_failed"] = True
    return payload


def _cli_timeout_message(args: List[str], timeout: int) -> str:
    command = str(args[0]) if args else ""
    if command in {"doctor", "--doctor", "--list-models", "--list-providers"}:
        return (
            f"本机命令 local-image-gen {command} 超过 {timeout} 秒没有返回；"
            "请检查是否有卡住的 local-image-gen 进程，然后点“重新检测”。"
        )
    return (
        f"生图任务超过 {timeout} 秒没有返回。"
        "Codex / Grok 通常需要 1–3 分钟；请稍后重试，或检查本机进程。"
    )


def run_cli(args: List[str], timeout: int = 300, *, skip_update_check: bool = True) -> Dict[str, Any]:
    env = os.environ.copy()
    # Studio already resolved its store. The child must use that root even when the
    # parent shell exported a different LOCAL_IMAGE_GEN_OUTPUTS (fixture/e2e).
    env["LOCAL_IMAGE_GEN_OUTPUTS"] = str(OUTPUTS)
    if skip_update_check:
        env["LOCAL_IMAGE_GEN_SKIP_UPDATE_CHECK"] = "1"
    else:
        env.pop("LOCAL_IMAGE_GEN_SKIP_UPDATE_CHECK", None)
    try:
        proc = subprocess.run(
            [sys.executable, str(CLI), *args],
            cwd=str(WORKSPACE),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "error": _cli_timeout_message(args, timeout),
            "exit_code": None,
            "uncertain": True,
            "retry_safe": False,
            "calls": None,
            "attempts": None,
            "code": "CALL_OUTCOME_UNKNOWN",
        }
    payload = parse_cli_json(proc.stdout) or parse_cli_json(proc.stderr)
    if payload is None:
        detail = (proc.stderr or proc.stdout or "CLI returned no JSON").strip()[:800]
        return {"success": False, "error": redact_public_text(detail), "exit_code": proc.returncode}
    payload.setdefault("success", proc.returncode == 0)
    payload["exit_code"] = proc.returncode
    return attach_saved_artifact(redact_cli_payload(payload))


def crop_to_aspect(src: Path, aspect: str) -> Optional[Path]:
    """Top-aligned crop to the requested ratio. macOS sips only."""
    if sys.platform != "darwin" or not src.is_file() or not aspect or ":" not in aspect:
        return None
    try:
        width, height = cli.read_image_dimensions(src)
    except cli.ImageGenError:
        return None
    if cli.dimensions_match_aspect(width, height, aspect):
        return src
    target = cli.aspect_ratio_value(aspect)
    current = width / height
    if current < target:
        new_w, new_h = width, max(16, int(round(width / target)))
        offset_y, offset_x = 0, 0
    else:
        new_h, new_w = height, max(16, int(round(height * target)))
        offset_y, offset_x = 0, max(0, (width - new_w) // 2)
    dest = src.with_name(f"{src.stem}-{aspect.replace(':', 'x')}{src.suffix}")
    proc = subprocess.run(
        [
            "sips",
            "--cropOffset",
            str(offset_y),
            str(offset_x),
            "--cropToHeightWidth",
            str(new_h),
            str(new_w),
            str(src),
            "--out",
            str(dest),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 or not dest.is_file():
        return None
    try:
        out_w, out_h = cli.read_image_dimensions(dest)
    except cli.ImageGenError:
        return None
    if not cli.dimensions_match_aspect(out_w, out_h, aspect):
        return None
    return dest


CROP_SUFFIX = re.compile(r"-(\d+)x(\d+)$")


def _nonzero(value: Any) -> bool:
    return value not in (None, "", [], {})


def prompt_parts(payload: Dict[str, Any]) -> Dict[str, Any]:
    prompt = payload.get("prompt") if isinstance(payload.get("prompt"), dict) else {}
    used = payload.get("sent_prompt") or prompt.get("used") or payload.get("prompt_used")
    original = prompt.get("original") or payload.get("prompt_original")
    return {"original": original, "used": used}


_SIDECAR_LOCKS: Dict[str, threading.Lock] = {}
_SIDECAR_LOCKS_GUARD = threading.Lock()
_SIDECAR_WARNINGS: List[str] = []

try:  # Board 2026-08-23 P1-3: cross-process mutual exclusion where available.
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX
    _fcntl = None
try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - non-Windows
    _msvcrt = None

import contextlib as _contextlib


@_contextlib.contextmanager
def file_lock(path: Path):
    """Advisory whole-file lock shared across processes (thread lock still applies)."""
    lock_path = path.with_name(path.name + ".lock")
    handle = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+b")
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
    except OSError:
        if handle is not None:
            handle.close()
        yield
        return
    try:
        if _fcntl is not None:
            _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX)
            try:
                yield
            finally:
                _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
        elif _msvcrt is not None:
            _msvcrt.locking(handle.fileno(), _msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                _msvcrt.locking(handle.fileno(), _msvcrt.LK_UNLCK, 1)
        else:
            yield
    finally:
        handle.close()


def sidecar_lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _SIDECAR_LOCKS_GUARD:
        lock = _SIDECAR_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SIDECAR_LOCKS[key] = lock
        return lock


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        # Board 2026-08-23 P2-7: receipts and batches are private to the user.
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        last_error: Optional[OSError] = None
        for attempt in range(8):
            try:
                os.replace(str(tmp), str(path))
                last_error = None
                break
            except PermissionError as exc:
                last_error = exc
                time.sleep(0.02 * (attempt + 1))
        if last_error is not None:
            raise last_error
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise


def drain_sidecar_warnings() -> List[str]:
    items = list(_SIDECAR_WARNINGS)
    _SIDECAR_WARNINGS.clear()
    return items


def read_sidecar(path: Path) -> Dict[str, Any]:
    sidecar = path if path.suffix.lower() == ".json" else path.with_suffix(".json")
    if not sidecar.is_file():
        return {}
    try:
        loaded = json.loads(sidecar.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        corrupt = sidecar.with_name(f"{sidecar.name}.corrupt-{stamp}")
        try:
            os.replace(str(sidecar), str(corrupt))
            _SIDECAR_WARNINGS.append(f"sidecar corrupt, renamed to {corrupt.name}")
        except OSError:
            _SIDECAR_WARNINGS.append(f"sidecar corrupt, could not rename {sidecar.name}")
        return {}
    except OSError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


_CLEARABLE_RECEIPT_FIELDS = frozenset({
    "reference_images", "reference_roles", "user_reference_images", "user_reference_roles",
    "edit_base", "model_reported",
}) | frozenset(STUDIO_MODEL_SELECTION_FIELDS)


def receipt_field_is_update(key: str, value: Any) -> bool:
    return _nonzero(value) or (key in _CLEARABLE_RECEIPT_FIELDS and value in (None, []))


def merge_sidecar(path: Path, fields: Dict[str, Any]) -> Path:
    sidecar = path.with_suffix(".json")
    with sidecar_lock_for(sidecar), file_lock(sidecar):
        existing = read_sidecar(sidecar)
        prompt: Dict[str, Any] = {}
        if isinstance(existing.get("prompt"), dict):
            prompt.update({key: value for key, value in existing["prompt"].items() if _nonzero(value)})
        incoming_prompt = fields.get("prompt") if isinstance(fields.get("prompt"), dict) else {}
        prompt.update({key: value for key, value in incoming_prompt.items() if _nonzero(value)})
        merged = dict(existing)
        for key, value in fields.items():
            if key == "prompt" or not receipt_field_is_update(key, value):
                continue
            merged[key] = value
        if prompt:
            merged["prompt"] = prompt
        atomic_write_text(sidecar, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
        return sidecar


def write_media_receipt(path: Path, payload: Dict[str, Any]) -> None:
    prompt = prompt_parts(payload)
    merge_sidecar(
        path,
        {
            "schema": 1,
            "ok": bool(payload.get("success", True)),
            "created_at": payload.get("created_at")
            or (cli.utc_now_iso() if hasattr(cli, "utc_now_iso") else None),
            "image": path.name,
            "provider": payload.get("provider"),
            "provider_requested": payload.get("provider_requested"),
            "auth": payload.get("auth"),
            "model": payload.get("model"),
            "model_requested": payload.get("model_requested"),
            "model_evidence": payload.get("model_evidence"),
            "model_semantics": payload.get("model_semantics"),
            "aspect_ratio": payload.get("aspect_ratio"),
            "aspect_requested": payload.get("aspect_requested"),
            "quality": payload.get("quality"),
            "quality_requested": payload.get("quality_requested"),
            "resolution": payload.get("resolution"),
            "resolution_reported": payload.get("resolution_reported"),
            "resolution_requested": payload.get("resolution_requested"),
            "size": payload.get("size"),
            "actual_width": payload.get("actual_width"),
            "actual_height": payload.get("actual_height"),
            "actual_mime": payload.get("actual_mime"),
            "cropped_from": payload.get("cropped_from"),
            "notes": payload.get("notes"),
            "warning": payload.get("warning"),
            "aspect_mismatch": payload.get("aspect_mismatch"),
            "prompt": prompt,
            "cli": "local-image-gen",
            "studio": True,
            "version": getattr(cli, "__version__", None),
            "composed_from": payload.get("composed_from"),
            "overlays": payload.get("overlays"),
            "session_id": payload.get("session_id"),
            "parent": payload.get("parent"),
            "batch_id": payload.get("batch_id"),
            "mode": payload.get("mode"),
            "template": payload.get("template"),
            "starred": payload.get("starred"),
            "project_id": payload.get("project_id"),
            "artifact_kind": payload.get("artifact_kind"),
            "model_calls": payload.get("model_calls"),
            "processing": payload.get("processing"),
            "derived_from": payload.get("derived_from"),
            # Missing fields are legacy partial updates; explicit []/None clear
            # references, selection context or model evidence and must persist.
            **{key: payload[key] for key in _CLEARABLE_RECEIPT_FIELDS if key in payload},
        },
    )


def recover_aspect(result: Dict[str, Any], aspect: str) -> Dict[str, Any]:
    saved = result.get("saved_image") or result.get("image")
    if not saved or not aspect:
        return result
    cropped = crop_to_aspect(Path(str(saved)), aspect)
    if not cropped:
        return result
    result["success"] = True
    result["image"] = str(cropped)
    result["images"] = [str(cropped)]
    result["cropped_from"] = str(saved)
    result["aspect_ratio"] = aspect
    notes = list(result.get("notes") or [])
    notes.append(f"后端画出的画幅不对，已顶对齐裁成 {aspect}。")
    result["notes"] = notes
    result["error"] = None
    write_media_receipt(cropped, result)
    return result


def stamp_job_meta(result: Dict[str, Any], job: Dict[str, Any], used: str) -> Dict[str, Any]:
    result = dict(result)
    result["sent_prompt"] = used
    refs = []
    for raw in job.get("images") or []:
        value = str(raw)
        if Path(value).is_absolute():
            try:
                value = Path(value).resolve().relative_to(OUTPUTS.resolve()).as_posix()
            except ValueError:
                value = Path(value).name
        refs.append(value)
    result["reference_images"] = refs
    roles = list(job.get("reference_roles") or [])
    result["reference_roles"] = [roles[i] if i < len(roles) else "auto" for i in range(len(refs))]
    parent = str(job.get("parent") or "")
    if Path(parent).is_absolute():
        try:
            parent = Path(parent).resolve().relative_to(OUTPUTS.resolve()).as_posix()
        except ValueError:
            parent = ""
    edit_base = parent if job.get("profile") == "edit" and parent in refs else None
    result["edit_base"] = edit_base
    result["user_reference_images"] = [ref for ref in refs if ref != edit_base]
    result["user_reference_roles"] = [result["reference_roles"][i] for i, ref in enumerate(refs) if ref != edit_base]
    if job.get("style"):
        result["style"] = job.get("style")
    job_provider = str(job.get("provider") or "").strip()
    if job_provider and job_provider != "auto":
        result["provider_requested"] = job_provider
    if job.get("model"):
        result["model_requested"] = job.get("model")
    result.update(studio_model_selection_context(
        job_provider if job_provider and job_provider != "auto" else result.get("provider"),
        job.get("model") or result.get("model_requested") or result.get("model"),
    ))
    if job.get("quality"):
        result["quality_requested"] = job.get("quality")
    if job.get("resolution"):
        result["resolution_requested"] = job.get("resolution")
        reported_resolution = result.pop("resolution", None)
        if reported_resolution and reported_resolution != job.get("resolution"):
            result["resolution_reported"] = reported_resolution
    aspect = job.get("aspect") or result.get("aspect_ratio")
    if aspect:
        result["aspect_ratio"] = aspect
    if job.get("aspect"):
        result["aspect_requested"] = job["aspect"]
    prompt = result.get("prompt") if isinstance(result.get("prompt"), dict) else {}
    if used:
        result["prompt"] = {
            "original": job.get("user_prompt") or prompt.get("original") or used,
            "used": used,
        }
    return result


def persist_result_receipts(result: Dict[str, Any]) -> None:
    image = result.get("image") or result.get("saved_image")
    if not image:
        return
    path = Path(str(image))
    if path.is_file():
        write_media_receipt(path, result)
    cropped_from = result.get("cropped_from")
    if not cropped_from:
        return
    original = Path(str(cropped_from))
    if original.is_file():
        merge_sidecar(
            original,
            {
                "provider": result.get("provider"),
                "auth": result.get("auth"),
                "model": result.get("model"),
                "model_requested": result.get("model_requested"),
                **{key: result[key] for key in STUDIO_MODEL_SELECTION_FIELDS if key in result},
                "quality": result.get("quality"),
                "quality_requested": result.get("quality_requested"),
                "resolution": result.get("resolution"),
                "resolution_requested": result.get("resolution_requested"),
                "prompt": prompt_parts(result),
                "notes": result.get("notes"),
            },
        )


def finalize_generated(result: Dict[str, Any], job: Dict[str, Any], used: str) -> Dict[str, Any]:
    result = stamp_job_meta(result, job, used)
    studio_committed = bool(result.pop("_studio_committed", False))
    aspect = str(job.get("aspect") or "")
    if result.get("saved_but_failed"):
        # Edits keep the paid canvas. Generations try a crop first; if that fails
        # the image is already in the library, so the same keep-and-warn path
        # must run instead of reporting a total failure over a saved file.
        if aspect and not job.get("images"):
            result = recover_aspect(result, aspect)
        if not result.get("success"):
            result = accept_edit_canvas(result, aspect)
    saved = result.get("image") or result.get("saved_image")
    if saved:
        path = Path(str(saved))
        if path.is_file():
            result.update(actual_image_facts(path))
    try:
        persist_result_receipts(result)
    except Exception:
        if studio_committed:
            saved = result.get("image") or result.get("saved_image")
            if saved:
                Path(str(saved)).unlink(missing_ok=True)
        raise
    invalidate_library_cache()
    return result


def is_under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def sniff_image_suffix(data: bytes) -> Optional[str]:
    if data.startswith(PNG_MAGIC):
        return ".png"
    if data.startswith(JPEG_MAGIC):
        return ".jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def actual_image_facts(path: Path) -> Dict[str, Any]:
    try:
        with path.open("rb") as handle:
            head = handle.read(16)
    except OSError:
        return {}
    suffix = sniff_image_suffix(head)
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}.get(suffix or "")
    try:
        width, height = cli.read_image_dimensions(path)
    except (OSError, ValueError, cli.ImageGenError):
        width = height = None
    facts: Dict[str, Any] = {"actual_mime": mime}
    if width and height:
        facts.update({"actual_width": width, "actual_height": height, "size": f"{width}x{height}"})
    return facts


def save_image_bytes(
    dest_dir: Path,
    data: bytes,
    *,
    max_bytes: int,
    allowed: Tuple[str, ...],
    name_suffix: str = "",
) -> Path:
    if not data:
        raise ValueError("empty upload")
    if len(data) > max_bytes:
        raise ValueError("upload too large")
    sniffed = sniff_image_suffix(data)
    if sniffed is None or sniffed not in allowed:
        raise ValueError("not a PNG or JPEG")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{uuid.uuid4().hex[:10]}{name_suffix}{sniffed}"
    # Board 2026-08-23 P1-8: constrain the parent first, then write via
    # temp + fsync + replace so a crash never leaves a truncated image.
    if not is_under(dest_dir, OUTPUTS):
        raise ValueError("image is outside the library")
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(str(tmp), str(dest))
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    return dest


def load_receipt(path: Path) -> Optional[Dict[str, Any]]:
    own = read_sidecar(path)
    parent: Dict[str, Any] = {}
    stripped = CROP_SUFFIX.sub("", path.stem)
    if stripped != path.stem:
        parent = read_sidecar(path.with_name(stripped + ".json"))
    if not own and not parent:
        return None
    merged = dict(parent)
    parent_prompt = merged.get("prompt") if isinstance(merged.get("prompt"), dict) else {}
    own_prompt = own.get("prompt") if isinstance(own.get("prompt"), dict) else {}
    for key, value in own.items():
        if key == "prompt":
            continue
        if receipt_field_is_update(key, value):
            merged[key] = value
    prompt = dict(parent_prompt)
    prompt.update({key: value for key, value in own_prompt.items() if _nonzero(value)})
    if prompt:
        merged["prompt"] = prompt
    return merged


def aspect_from_pixels(width: int, height: int) -> str:
    """Nearest supported ratio within tolerance, else the exact reduced ratio."""
    described = cli.describe_dimensions(width, height)
    if ":" in described:
        return described
    from math import gcd

    factor = gcd(int(width), int(height)) or 1
    return f"{int(width) // factor}:{int(height) // factor}"


def peek_png_size(path: Path) -> Optional[Tuple[int, int]]:
    try:
        with path.open("rb") as handle:
            head = handle.read(24)
    except OSError:
        return None
    if len(head) >= 24 and head.startswith(b"\x89PNG\r\n\x1a\n"):
        return struct.unpack(">II", head[16:24])
    return None


def media_item(path: Path) -> Dict[str, Any]:
    receipt = load_receipt(path)
    rel = path.resolve().relative_to(OUTPUTS.resolve()).as_posix()
    stat = path.stat()
    prompt = (receipt or {}).get("prompt") if isinstance((receipt or {}).get("prompt"), dict) else {}
    crop_match = CROP_SUFFIX.search(path.stem)
    cropped_from = (receipt or {}).get("cropped_from")
    if crop_match and not cropped_from:
        parent_path = path.with_name(path.stem[: crop_match.start()] + path.suffix)
        if parent_path.is_file():
            cropped_from = str(parent_path)
    aspect = None
    raw_aspect = (receipt or {}).get("aspect_ratio")
    actual = actual_image_facts(path)
    pixels = (
        (int(actual["actual_width"]), int(actual["actual_height"]))
        if actual.get("actual_width") and actual.get("actual_height")
        else None
    )
    if crop_match:
        aspect = f"{crop_match.group(1)}:{crop_match.group(2)}"
    elif pixels:
        # The picture on disk is the truth; the requested ratio stays in aspect_requested.
        aspect = aspect_from_pixels(*pixels)
    elif isinstance(raw_aspect, str) and raw_aspect and " or " not in raw_aspect:
        aspect = raw_aspect
    size = f"{pixels[0]}x{pixels[1]}" if pixels else (receipt or {}).get("size")
    created = (receipt or {}).get("created_at")
    if not created:
        created = dt.datetime.fromtimestamp(stat.st_mtime, dt.timezone.utc).isoformat().replace("+00:00", "Z")
    used = prompt.get("used") or (receipt or {}).get("prompt_used")
    original = prompt.get("original") or (receipt or {}).get("prompt_original")
    return {
        "id": rel,
        "name": path.name,
        "url": "/media/" + rel,
        "mtime": int(stat.st_mtime),
        "bytes": stat.st_size,
        "folder": path.parent.resolve().relative_to(OUTPUTS.resolve()).as_posix(),
        "provider": (receipt or {}).get("provider"),
        "provider_requested": (receipt or {}).get("provider_requested"),
        "model": (receipt or {}).get("model"),
        "model_requested": (receipt or {}).get("model_requested"),
        **{key: (receipt or {}).get(key) for key in STUDIO_MODEL_SELECTION_FIELDS},
        # Never invent an actual model from the legacy requested field.
        "model_reported": (receipt or {}).get("model_reported"),
        "model_evidence": (receipt or {}).get("model_evidence") or "unknown",
        "model_semantics": (receipt or {}).get("model_semantics")
        or (
            "requested_legacy"
            if (receipt or {}).get("model") and (receipt or {}).get("model_reported") in (None, "")
            else None
        ),
        "aspect_ratio": aspect,
        "aspect_requested": (receipt or {}).get("aspect_requested"),
        "quality": (receipt or {}).get("quality"),
        "quality_requested": (receipt or {}).get("quality_requested"),
        "resolution": size,
        "resolution_requested": (receipt or {}).get("resolution_requested"),
        "size": size,
        "actual_width": actual.get("actual_width") or (receipt or {}).get("actual_width"),
        "actual_height": actual.get("actual_height") or (receipt or {}).get("actual_height"),
        "actual_mime": actual.get("actual_mime") or (receipt or {}).get("actual_mime"),
        "auth": (receipt or {}).get("auth"),
        "created_at": created,
        "prompt_original": original,
        "prompt_used": used,
        "has_receipt": receipt is not None,
        "cropped_from": cropped_from,
        "notes": (receipt or {}).get("notes"),
        "warning": (receipt or {}).get("warning"),
        "aspect_mismatch": (receipt or {}).get("aspect_mismatch"),
        "receipt": receipt,
        "composed_from": (receipt or {}).get("composed_from"),
        "overlays": (receipt or {}).get("overlays"),
        "session_id": (receipt or {}).get("session_id"),
        "parent": (receipt or {}).get("parent"),
        "batch_id": (receipt or {}).get("batch_id"),
        "mode": (receipt or {}).get("mode"),
        "template": (receipt or {}).get("template"),
        "starred": (receipt or {}).get("starred"),
        "project_id": (receipt or {}).get("project_id"),
        **{key: (receipt or {}).get(key) for key in ("reference_images", "reference_roles", "user_reference_images", "user_reference_roles", "edit_base", "artifact_kind", "model_calls", "processing", "derived_from")},
    }


def _skip_library_path(path: Path) -> bool:
    try:
        parts = path.resolve().relative_to(OUTPUTS.resolve()).parts
    except (OSError, ValueError):
        return True
    return any(part.startswith(".") or part == "overlays" for part in parts)


def list_library() -> List[Dict[str, Any]]:
    if not OUTPUTS.is_dir():
        return []
    items: List[Dict[str, Any]] = []
    for path in OUTPUTS.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        if _skip_library_path(path):
            continue
        items.append(media_item(path))
    items.sort(key=lambda item: item["mtime"], reverse=True)
    return items


def invalidate_library_cache() -> None:
    try:
        INDEX_PATH.unlink()
    except FileNotFoundError:
        pass


def list_library_cached() -> List[Dict[str, Any]]:
    try:
        payload = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
        items = payload.get("items") if isinstance(payload, dict) and payload.get("schema") == 2 else None
        if isinstance(items, list) and items:
            if all((OUTPUTS / str(item.get("id") or "")).is_file() for item in items):
                return items
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    items = list_library()
    try:
        atomic_write_text(INDEX_PATH, json.dumps({"schema": 2, "items": items}, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        pass
    return items


def _ps_single_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _windows_jpeg_thumb(source: Path, dest: Path) -> bool:
    """Resize with Windows PowerShell + System.Drawing. No extra Python deps."""
    src = _ps_single_quote(str(source))
    out = _ps_single_quote(str(dest))
    script = (
        "Add-Type -AssemblyName System.Drawing; "
        f"$src = [System.Drawing.Image]::FromFile({src}); "
        "try { "
        "$edge = [Math]::Max($src.Width, $src.Height); "
        "$scale = if ($edge -gt 480) { 480.0 / $edge } else { 1.0 }; "
        "$w = [Math]::Max(1, [int][Math]::Round($src.Width * $scale)); "
        "$h = [Math]::Max(1, [int][Math]::Round($src.Height * $scale)); "
        "$bmp = New-Object System.Drawing.Bitmap $w, $h; "
        "$g = [System.Drawing.Graphics]::FromImage($bmp); "
        "$g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic; "
        "$g.DrawImage($src, 0, 0, $w, $h); "
        f"$bmp.Save({out}, [System.Drawing.Imaging.ImageFormat]::Jpeg); "
        "$g.Dispose(); $bmp.Dispose() "
        "} finally { $src.Dispose() }"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0 and dest.is_file()


def _linux_jpeg_thumb(source: Path, dest: Path) -> bool:
    """Create a bounded JPEG with ffmpeg or ImageMagick when available."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.stem}.{uuid.uuid4().hex}.tmp.jpg")
    commands: List[List[str]] = []
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        commands.append(
            [
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(source),
                "-vf",
                "scale=w=480:h=480:force_original_aspect_ratio=decrease",
                "-frames:v",
                "1",
                str(tmp),
            ]
        )
    image_magick = shutil.which("magick") or shutil.which("convert")
    if image_magick:
        commands.append(
            [image_magick, str(source), "-auto-orient", "-thumbnail", "480x480>", "-quality", "84", str(tmp)]
        )
    try:
        for command in commands:
            tmp.unlink(missing_ok=True)
            proc = subprocess.run(command, capture_output=True, text=True, check=False)
            if proc.returncode != 0 or not tmp.is_file():
                continue
            try:
                width, height = cli.read_image_dimensions(tmp)
                with tmp.open("rb") as handle:
                    is_jpeg = handle.read(len(JPEG_MAGIC)) == JPEG_MAGIC
            except (OSError, ValueError, cli.ImageGenError):
                continue
            if not is_jpeg or max(width, height) > 480:
                continue
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(str(tmp), str(dest))
            return True
    finally:
        tmp.unlink(missing_ok=True)
    return False


def thumb_file(rel: str) -> Path:
    """Return a cached JPEG no larger than 480px when a platform encoder exists."""
    source = resolve_library_image(rel)
    cache = THUMB_DIR / (Path(rel).as_posix() + ".jpg")
    if THUMB_DIR.is_symlink() or not is_under(cache, OUTPUTS):
        return source
    # Board 2026-08-23 P1-2: the cache lives under OUTPUTS; a symlinked or
    # escaped cache path must never be served just because it looks fresh.
    cache_ok = (
        cache.is_file()
        and not cache.is_symlink()
        and is_under(cache, OUTPUTS)
        and cache.resolve().is_relative_to(OUTPUTS.resolve())
        and cache.stat().st_mtime >= source.stat().st_mtime
    )
    if cache_ok:
        return cache
    cache.parent.mkdir(parents=True, exist_ok=True)
    if cache.parent.is_symlink() or not is_under(cache, OUTPUTS):
        return source
    made = False
    if sys.platform == "darwin":
        proc = subprocess.run(
            ["sips", "-s", "format", "jpeg", "-Z", "480", str(source), "--out", str(cache)],
            capture_output=True,
            text=True,
        )
        made = proc.returncode == 0 and cache.is_file()
    elif sys.platform == "win32":
        made = _windows_jpeg_thumb(source, cache)
    elif sys.platform.startswith("linux"):
        made = _linux_jpeg_thumb(source, cache)
    if made and cache.is_file() and is_under(cache, OUTPUTS):
        try:
            os.chmod(cache, 0o600)
        except OSError:
            pass
        return cache
    return source


def slugify_project(name: str) -> str:
    raw = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")
    if not raw:
        raw = "project"
    slug = raw[:64]
    if not PROJECT_SLUG.fullmatch(slug):
        slug = re.sub(r"[^a-z0-9-]", "", "p" + slug)[:64]
    if not PROJECT_SLUG.fullmatch(slug):
        slug = ("p" + uuid.uuid4().hex)[:16]
    return slug


def load_project(slug: str) -> Optional[Dict[str, Any]]:
    if not PROJECT_SLUG.fullmatch(str(slug or "")):
        return None
    path = PROJECTS_DIR / slug / "project.json"
    if not path.is_file() or not is_under(path, OUTPUTS):
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def list_projects() -> List[Dict[str, Any]]:
    if not PROJECTS_DIR.is_dir():
        return []
    rows: List[Dict[str, Any]] = []
    for path in sorted(PROJECTS_DIR.glob("*/project.json")):
        if not is_under(path, OUTPUTS):
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            payload.setdefault("id", path.parent.name)
            rows.append(payload)
    return rows


def save_project(body: Dict[str, Any]) -> Dict[str, Any]:
    name = str(body.get("name") or "").strip()
    slug = str(body.get("id") or "").strip()
    if slug:
        if not PROJECT_SLUG.fullmatch(slug):
            raise ValueError("invalid project id")
    else:
        slug = slugify_project(name)
    refs = []
    for raw in body.get("refs") or []:
        path = resolve_library_image(str(raw))
        refs.append(path.resolve().relative_to(OUTPUTS.resolve()).as_posix())
    overlays = []
    for raw in body.get("overlays") or []:
        path = resolve_library_image(str(raw))
        overlays.append(path.resolve().relative_to(OUTPUTS.resolve()).as_posix())
    payload = {
        "id": slug,
        "name": name or slug,
        "refs": refs,
        "overlays": overlays,
        "brand_constraints": [str(item) for item in (body.get("brand_constraints") or []) if str(item).strip()],
        "defaults": body.get("defaults") if isinstance(body.get("defaults"), dict) else {},
    }
    dest = PROJECTS_DIR / slug / "project.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not is_under(dest, OUTPUTS):
        raise ValueError("project is outside the library")
    atomic_write_text(dest, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return payload


def patch_receipt(rel: str, fields: Dict[str, Any]) -> Dict[str, Any]:
    path = resolve_library_image(rel)
    allowed = {key: fields[key] for key in ("starred", "project_id") if key in fields}
    merge_sidecar(path, allowed)
    invalidate_library_cache()
    return media_item(path)


def _rel_of(path: Path) -> str:
    return path.resolve().relative_to(OUTPUTS.resolve()).as_posix()


def trash_item(rel: str) -> Dict[str, Any]:
    root = resolve_library_image(rel)
    wanted = {root}
    sidecar = root.with_suffix(".json")
    if sidecar.is_file():
        wanted.add(sidecar)
    thumb = THUMB_DIR / (rel + ".jpg")
    if thumb.is_file():
        wanted.add(thumb)
    for item in list_library():
        pointers = [item.get("composed_from"), item.get("parent"), item.get("cropped_from")]
        if rel in {str(ptr or "") for ptr in pointers} or any(str(ptr or "").endswith("/" + Path(rel).name) for ptr in pointers):
            child = resolve_library_image(str(item["id"]))
            wanted.add(child)
            child_side = child.with_suffix(".json")
            if child_side.is_file():
                wanted.add(child_side)
    for path in list(wanted):
        if not is_under(path, OUTPUTS):
            raise ValueError("trash path is outside the library")
    moved: List[Tuple[Path, Path]] = []
    try:
        for path in wanted:
            dest = TRASH_DIR / _rel_of(path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                dest = dest.with_name(dest.stem + "-" + uuid.uuid4().hex[:6] + dest.suffix)
            path.replace(dest)
            moved.append((path, dest))
    except OSError as exc:
        for original, dest in reversed(moved):
            original.parent.mkdir(parents=True, exist_ok=True)
            dest.replace(original)
        raise ValueError(f"trash failed: {exc}") from exc
    return {"success": True, "moved": [str(dest) for _src, dest in moved]}


def list_overlays() -> List[Dict[str, Any]]:
    if not OVERLAY_DIR.is_dir():
        return []
    items: List[Dict[str, Any]] = []
    for path in sorted(OVERLAY_DIR.iterdir()):
        if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        if not is_under(path, OUTPUTS):
            continue
        rel = path.resolve().relative_to(OUTPUTS.resolve()).as_posix()
        items.append(
            {
                "id": rel,
                "name": path.name,
                "url": "/media/" + rel,
                "bytes": path.stat().st_size,
            }
        )
    return items


def save_overlay(data: bytes) -> Dict[str, Any]:
    path = save_image_bytes(
        OVERLAY_DIR,
        data,
        max_bytes=OVERLAY_MAX_BYTES,
        allowed=(".png", ".jpg"),
    )
    rel = path.resolve().relative_to(OUTPUTS.resolve()).as_posix()
    return {"id": rel, "name": path.name, "url": "/media/" + rel, "bytes": path.stat().st_size}


def save_inbox_images(bodies: List[bytes]) -> List[str]:
    INBOX.mkdir(parents=True, exist_ok=True)
    saved: List[str] = []
    for body in bodies:
        path = save_image_bytes(
            INBOX,
            body,
            max_bytes=OVERLAY_MAX_BYTES,
            allowed=(".png", ".jpg"),
        )
        saved.append(str(path.resolve().relative_to(OUTPUTS.resolve()).as_posix()))
    invalidate_library_cache()
    return saved


def save_composite(png: bytes, composed_from: str, overlays: Any) -> Dict[str, Any]:
    source = resolve_library_image(composed_from)
    source_rel = source.resolve().relative_to(OUTPUTS.resolve()).as_posix()
    path = save_image_bytes(
        IMAGE_DIR,
        png,
        max_bytes=COMPOSITE_MAX_BYTES,
        allowed=(".png",),
        name_suffix="-composed",
    )
    records = overlays if isinstance(overlays, list) else None
    try:
        write_media_receipt(
            path,
            {
                "success": True,
                "composed_from": source_rel,
                "overlays": records,
            },
        )
    except Exception:
        path.unlink(missing_ok=True)
        raise
    invalidate_library_cache()
    return media_item(path)


def optimize_draft(job: Dict[str, Any]) -> Dict[str, Any]:
    """Rewrite one draft with the family-matched text model via the CLI dry-run.

    Only reachable through the explicit ``POST /api/optimize-draft`` action on the
    confirmation card; nothing calls it automatically.
    """
    prompt = str(job.get("prompt") or "")
    if studio_fixture_enabled():
        return {
            "success": True,
            "dry_run": True,
            "fixture": True,
            "prompt": {
                "original": prompt,
                "used": prompt,
                "optimize": {"family": "imagine", "mode": "off"},
            },
        }
    args = [
        prompt,
        "--provider",
        str(job.get("provider") or "auto"),
        "--optimize",
        "on",
        "--dry-run",
    ]
    if job.get("aspect"):
        args.extend(["--aspect-ratio", str(job["aspect"])])
    if job.get("profile"):
        args.extend(["--prompt-profile", str(job["profile"])])
    if job.get("model"):
        args.extend(["--model", str(job["model"])])
    if job.get("allow_fallback"):
        args.append("--allow-fallback")
    return run_cli(args, timeout=90)


def run_optimize_draft(body: Dict[str, Any]) -> Dict[str, Any]:
    """Explicit, user-triggered rewrite of the confirmation-card draft.

    Cross-provider fallback is off unless body.allow_fallback is true. Call count
    reflects actual text-model attempts, never a hard-coded "once" while retrying.
    """
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("draft required")
    allow_fallback = body.get("allow_fallback", False)
    if type(allow_fallback) is not bool:
        raise ValueError("allow_fallback must be a boolean")
    if studio_fixture_enabled():
        return {
            "success": True,
            "draft": prompt,
            "backend": {"provider": "fixture", "model": None},
            "calls": 0,
            "attempts": 0,
            "attempted_backends": [],
            "allow_fallback": allow_fallback,
            "family": "fixture",
        }
    job = {
        "prompt": prompt,
        "provider": str(body.get("provider") or "auto"),
        "model": str(body.get("model") or ""),
        "aspect": str(body.get("aspect") or ""),
        "profile": str(body.get("profile") or ""),
        "allow_fallback": allow_fallback,
    }
    compiled = optimize_draft(job)
    meta = compiled.get("prompt") if isinstance(compiled.get("prompt"), dict) else {}
    optimize = meta.get("optimize") if isinstance(meta.get("optimize"), dict) else {}
    calls = optimize.get("calls", compiled.get("calls"))
    attempts = optimize.get("attempts", compiled.get("attempts", calls))
    attempted = optimize.get("attempted_backends") or compiled.get("attempted_backends") or []
    if compiled.get("success") is False:
        return {
            "success": False,
            "error": str(compiled.get("error") or "改写失败"),
            "calls": calls,
            "attempts": attempts,
            "attempted_backends": attempted,
            "allow_fallback": allow_fallback,
        }
    used = str(meta.get("used") or "").strip() or prompt
    provider = optimize.get("text_provider") or job.get("provider")
    if provider and not attempted:
        attempted = [str(provider)]
    return {
        "success": True,
        "draft": used,
        "backend": {"provider": optimize.get("text_provider"), "model": optimize.get("text_model")},
        "calls": calls,
        "attempts": attempts,
        "attempted_backends": attempted,
        "allow_fallback": allow_fallback,
        "family": optimize.get("family"),
    }


def saved_image_path(result: Dict[str, Any]) -> Optional[str]:
    for key in ("image", "saved_image"):
        raw = result.get(key)
        if not raw:
            continue
        path = Path(str(raw))
        if not path.is_absolute():
            path = (OUTPUTS / path).resolve()
        if path.is_file():
            return str(path)
    return None


def generate_compiled(job: Dict[str, Any], used: str) -> Dict[str, Any]:
    if studio_fixture_enabled():
        dest = save_image_bytes(
            IMAGE_DIR,
            fixture_png_bytes(),
            max_bytes=COMPOSITE_MAX_BYTES,
            allowed=(".png",),
            name_suffix="-fixture",
        )
        return {
            "success": True,
            "fixture": True,
            "provider": "fixture",
            "auth": "fixture",
            "model": "fixture",
            "image": str(dest),
            "images": [str(dest)],
            "saved_image": str(dest),
            "aspect_ratio": str(job.get("aspect") or "1:1"),
            "prompt": {"original": used, "used": used},
            "_studio_committed": True,
        }
    args = [
        used,
        "--raw",
        "--provider",
        str(job.get("provider") or "auto"),
    ]
    if job.get("aspect"):
        args.extend(["--aspect-ratio", str(job["aspect"])])
    if job.get("quality"):
        args.extend(["--quality", str(job["quality"])])
    if job.get("resolution"):
        args.extend(["--resolution", str(job["resolution"])])
    if job.get("model"):
        args.extend(["--model", str(job["model"])])
    job_dir = JOB_DIR / uuid.uuid4().hex
    job_dir.mkdir(parents=True, mode=0o700, exist_ok=False)
    args.extend(["--out-dir", str(job_dir)])
    try:
        for raw in job.get("images") or []:
            args.extend(["-i", str(reference_image_path(raw))])
        result = run_cli(args, timeout=320)
        if not result.get("success"):
            result = attach_private_artifact(result, job_dir)
        return commit_generated_artifact(result, job_dir)
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


def reference_image_path(raw: Any) -> Path:
    """A reference image must exist inside the library. A missing one is an error,
    never a silent downgrade from edit to text-to-image."""
    path = Path(str(raw))
    if not path.is_absolute():
        path = (OUTPUTS / path).resolve()
    if not path.is_file() or not is_under(path, OUTPUTS):
        raise ValueError(f"参考图 {Path(str(raw)).name} 不在素材库里（可能已移到回收站），请重新选择底图。")
    return path


def attach_private_artifact(result: Dict[str, Any], job_dir: Path) -> Dict[str, Any]:
    """An edit whose backend ignored the requested canvas still produced a paid image
    inside the private job directory. Keep it so finalize_generated can label it."""
    if "Requested aspect" not in str(result.get("error") or ""):
        return result
    if result.get("saved_image") or result.get("image"):
        out = dict(result)
        out["saved_but_failed"] = True
        return out
    if not job_dir.is_dir():
        return result
    candidates = sorted(
        item
        for item in job_dir.iterdir()
        if item.is_file() and item.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
    )
    if len(candidates) != 1:
        return result
    out = dict(result)
    out["saved_image"] = str(candidates[0])
    out["saved_but_failed"] = True
    return out


def accept_edit_canvas(result: Dict[str, Any], aspect: str) -> Dict[str, Any]:
    """Edits keep whatever canvas came back: requested vs actual is recorded, the
    image is not thrown away, and the job succeeds with a visible warning."""
    out = dict(result)
    notes = out.get("notes")
    if isinstance(notes, str) and notes:
        kept = [notes]
    elif isinstance(notes, list):
        kept = [item for item in notes if item]
    else:
        kept = []
    detail = str(out.get("error") or "").strip()
    out["notes"] = kept + ([detail] if detail else [])
    out["success"] = True
    out["aspect_mismatch"] = True
    out["warning"] = f"通路没有按请求的 {aspect or '画幅'} 出图，已按实际尺寸保存并如实记录。"
    out["image"] = out.get("image") or out.get("saved_image")
    out.pop("error", None)
    out.pop("saved_but_failed", None)
    return out


def commit_generated_artifact(result: Dict[str, Any], job_dir: Path) -> Dict[str, Any]:
    out = dict(result)
    if not out.get("success") and not out.get("saved_but_failed"):
        return out
    raw = out.get("image") or out.get("saved_image")
    if not raw:
        raise ValueError("provider finished without an image artifact")
    source = Path(str(raw)).expanduser().resolve()
    private_root = job_dir.resolve()
    if not source.is_file() or not source.is_relative_to(private_root):
        raise ValueError("provider image escaped its private job directory")
    if source.stat().st_size > COMPOSITE_MAX_BYTES:
        raise ValueError(f"provider image too large (limit {COMPOSITE_MAX_BYTES} bytes)")
    with source.open("rb") as handle:
        data = handle.read(COMPOSITE_MAX_BYTES + 1)
    if len(data) > COMPOSITE_MAX_BYTES:
        raise ValueError(f"provider image too large (limit {COMPOSITE_MAX_BYTES} bytes)")
    suffix = sniff_image_suffix(data[:16])
    if suffix not in {".png", ".jpg", ".webp"}:
        raise ValueError("provider returned an unsupported image format")
    saved = save_image_bytes(
        IMAGE_DIR,
        data,
        max_bytes=COMPOSITE_MAX_BYTES,
        allowed=(suffix,),
    )
    out["image"] = str(saved)
    out["saved_image"] = str(saved)
    out["images"] = [str(saved)]
    out["_studio_committed"] = True
    out.update(actual_image_facts(saved))
    return out


def _run_one_job(job: Dict[str, Any]) -> Dict[str, Any]:
    try:
        used = str(job.get("draft") or job.get("prompt") or "").strip()
        generated = generate_compiled(job, used)
        for key in ("session_id", "parent", "batch_id", "mode", "template", "starred", "project_id"):
            if job.get(key) not in (None, ""):
                generated[key] = job[key]
        return finalize_generated(generated, job, used)
    except ValueError as exc:
        return {"success": False, "error": redact_public_text(str(exc))}


def valid_batch_id(batch_id: Any) -> bool:
    """Board 2026-08-23 P1-1: batch ids are 12-hex uuid slices, nothing else."""
    return bool(re.fullmatch(r"[0-9a-f]{12}", str(batch_id or "").strip().lower()))


def valid_request_id(request_id: Any) -> bool:
    return bool(_REQUEST_ID_RE.fullmatch(str(request_id or "").strip()))


def parse_request_id(raw: Any, *, required: bool = False) -> Optional[str]:
    if raw is not None and not isinstance(raw, str):
        raise ValueError("request_id must be a string")
    text = str(raw or "").strip()
    if not text:
        if required:
            raise ValueError("request_id is required")
        return None
    if not valid_request_id(text):
        raise ValueError("request_id must be 8–128 chars: letters, digits, . _ : -")
    return text


def jobs_fingerprint(jobs: List[Dict[str, Any]], *, mode: str = "", context: Optional[Dict[str, Any]] = None) -> str:
    """Stable digest of the compiled confirmation payload for idempotency."""
    slim = []
    for item in jobs:
        if not isinstance(item, dict):
            continue
        slim.append(
            {
                "id": item.get("id"),
                "draft": item.get("draft") or item.get("prompt"),
                "prompt": item.get("prompt"),
                "provider": item.get("provider"),
                "model": item.get("model"),
                "aspect": item.get("aspect"),
                "quality": item.get("quality"),
                "resolution": item.get("resolution"),
                "images": list(item.get("images") or []),
                "reference_roles": list(item.get("reference_roles") or []),
                "chain_prev": bool(item.get("chain_prev")),
                "style": item.get("style"),
                "beat": item.get("beat"),
                **{key: item.get(key) for key in ("profile", "template", "parent", "session_id", "requirements", "base_draft")},
            }
        )
    blob = json.dumps({"mode": mode, "jobs": slim, "context": context or {}}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def index_request_id(request_id: str, batch_id: str, fingerprint: str) -> None:
    _REQUEST_INDEX[request_id] = {"batch_id": batch_id, "fingerprint": fingerprint}


def _mark_interrupted_record(rec: Dict[str, Any]) -> bool:
    """Restart recovery: running batch/jobs become interrupted/unknown, never auto-retried."""
    changed = False
    if rec.get("status") in {"running", "queued"}:
        rec["status"] = "interrupted"
        changed = True
    uncertain = False
    for job in rec.get("jobs") or []:
        if not isinstance(job, dict):
            continue
        status = str(job.get("status") or "")
        if status in {"running"}:
            job["status"] = "interrupted"
            job["retry_safe"] = False
            job.setdefault("attempts", int(job.get("attempts") or 0) or 1)
            uncertain = True
            changed = True
        elif status == "queued" and rec.get("status") == "interrupted":
            # Never started: safe to retry later.
            job.setdefault("retry_safe", True)
    if uncertain:
        rec["uncertain"] = True
        changed = True
    jobs = rec.get("jobs") or []
    if rec.get("status") == "interrupted" and any(job.get("status") == "done" for job in jobs):
        rec["status"] = "partial" if any(job.get("status") != "done" for job in jobs) else "done"
        changed = True
    return changed


def persist_batch(rec: Dict[str, Any]) -> None:
    batch_id = str(rec.get("id") or "").strip()
    if not valid_batch_id(batch_id):
        return
    batch_dir = BATCH_DIR.resolve()
    target = (batch_dir / f"{batch_id}.json").resolve()
    if not target.is_relative_to(batch_dir):
        return
    BATCH_DIR.mkdir(parents=True, exist_ok=True)
    snapshot = {
        "id": rec.get("id"),
        "mode": rec.get("mode"),
        "status": rec.get("status"),
        "started": rec.get("started"),
        "finished": rec.get("finished"),
        "error": redact_public_text(rec.get("error")) if rec.get("error") else rec.get("error"),
        "session_id": rec.get("session_id"),
        "parent": rec.get("parent"),
        "template": rec.get("template"),
        "request_id": rec.get("request_id"),
        "fingerprint": rec.get("fingerprint"),
        "retry_of": rec.get("retry_of"),
        "uncertain": rec.get("uncertain"),
        "jobs": [
            {
                "id": item.get("id"),
                "style": item.get("style"),
                "beat": item.get("beat"),
                "status": item.get("status"),
                "provider": item.get("provider"),
                "model": item.get("model"),
                **{key: item.get(key) for key in STUDIO_MODEL_SELECTION_FIELDS},
                "quality": item.get("quality"),
                "resolution": item.get("resolution"),
                "draft": item.get("draft"),
                "prompt": item.get("prompt"),
                **{key: item.get(key) for key in ("aspect", "profile", "template", "parent", "session_id", "mode", "requirements", "base_draft")},
                "images": list(item.get("images") or []),
                "reference_roles": list(item.get("reference_roles") or []),
                "chain_prev": item.get("chain_prev"),
                "started_at": item.get("started_at"),
                "finished_at": item.get("finished_at"),
                "attempts": item.get("attempts"),
                "retry_safe": item.get("retry_safe"),
                "result": (
                    redact_cli_payload(item.get("result"))
                    if isinstance(item.get("result"), dict)
                    else None
                ),
            }
            for item in rec.get("jobs") or []
        ],
    }
    atomic_write_text(target, json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
    request_id = str(rec.get("request_id") or "").strip()
    if request_id and rec.get("fingerprint"):
        index_request_id(request_id, batch_id, str(rec.get("fingerprint")))


def ensure_batches_loaded() -> None:
    global _BATCHES_LOADED
    # All callers wait for durable request IDs to be rebuilt before accepting
    # new work. Publish loaded only when the complete index is ready.
    with _BATCH_LOAD_LOCK:
        if _BATCHES_LOADED:
            return
        if BATCH_DIR.is_dir():
            for path in BATCH_DIR.glob("*.json"):
                try:
                    rec = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(rec, dict) or not valid_batch_id(rec.get("id")):
                    continue
                if _mark_interrupted_record(rec):
                    persist_batch(rec)
                request_id = str(rec.get("request_id") or "").strip()
                if request_id and rec.get("fingerprint"):
                    index_request_id(request_id, str(rec["id"]), str(rec.get("fingerprint")))
                with _BATCH_LOCK:
                    _BATCHES.setdefault(str(rec["id"]), rec)
        _BATCHES_LOADED = True


def _set_job(batch_id: str, index: int, **fields: Any) -> None:
    with _BATCH_LOCK:
        rec = _BATCHES.get(batch_id)
        if not rec or index >= len(rec["jobs"]):
            return
        job = rec["jobs"][index]
        status = str(fields.get("status") or "")
        if status == "running" and not job.get("started_at") and "started_at" not in fields:
            fields["started_at"] = time.time()
        if status == "running":
            fields.setdefault("attempts", int(job.get("attempts") or 0) + 1)
            fields.setdefault("retry_safe", False)
        if status in {"done", "failed", "interrupted", "skipped"} and not job.get("finished_at") and "finished_at" not in fields:
            fields["finished_at"] = time.time()
        if status == "done":
            fields.setdefault("retry_safe", True)
        if status in {"failed", "skipped"}:
            result = fields.get("result") or {}
            fields.setdefault("retry_safe", not bool(result.get("uncertain") or result.get("retry_safe") is False))
        if status == "interrupted":
            fields.setdefault("retry_safe", False)
        job.update(fields)
        persist_batch(rec)


def derive_batch_status(rec: Dict[str, Any]) -> str:
    jobs = [item for item in (rec.get("jobs") or []) if isinstance(item, dict)]
    if not jobs:
        return str(rec.get("status") or "failed")
    statuses = [str(item.get("status") or "queued") for item in jobs]
    if any(status in _ACTIVE_BATCH_STATUSES for status in statuses) or str(rec.get("status") or "") in _ACTIVE_BATCH_STATUSES:
        if str(rec.get("status") or "") in _ACTIVE_BATCH_STATUSES:
            return str(rec.get("status"))
    done = sum(1 for status in statuses if status in _DONE_JOB_STATUSES)
    unfinished = sum(1 for status in statuses if status in _UNFINISHED_JOB_STATUSES)
    if done and unfinished:
        return "partial"
    if done == len(statuses):
        return "done"
    if any(status == "interrupted" for status in statuses):
        return "interrupted"
    return "failed"


def _finish_batch(batch_id: str, status: Optional[str] = None) -> None:
    with _BATCH_LOCK:
        rec = _BATCHES.get(batch_id)
        if rec:
            rec["status"] = status or derive_batch_status({**rec, "status": "finished"})
            rec["finished"] = time.time()
            persist_batch(rec)


def execute_series(batch_id: str, jobs: List[Dict[str, Any]], *, only_indexes: Optional[List[int]] = None) -> None:
    prev: Optional[str] = None
    allowed = set(only_indexes) if only_indexes is not None else None
    for index, job in enumerate(jobs):
        if allowed is not None and index not in allowed:
            if job.get("status") == "done":
                prev = saved_image_path(job.get("result") or {}) or prev
            continue
        _set_job(batch_id, index, status="running")
        working = dict(job)
        if prev and working.get("chain_prev"):
            images = [prev] + [item for item in (working.get("images") or []) if item != prev]
            old_roles = list(working.get("reference_roles") or [])
            original_refs = list(working.get("images") or [])
            working["reference_roles"] = ["auto"] + [old_roles[i] if i < len(old_roles) else "auto" for i, item in enumerate(original_refs) if item != prev]
            working["images"] = images
        result = _run_one_job(working)
        _set_job(batch_id, index, status="done" if result.get("success") else "failed", result=result)
        if not result.get("success"):
            for later in range(index + 1, len(jobs)):
                if allowed is not None and later not in allowed:
                    continue
                with _BATCH_LOCK:
                    existing = (_BATCHES.get(batch_id) or {}).get("jobs") or []
                    if later < len(existing) and existing[later].get("status") == "done":
                        continue
                _set_job(batch_id, later, status="skipped", retry_safe=True)
            _finish_batch(batch_id)
            return
        prev = saved_image_path(result) or prev
    _finish_batch(batch_id)


def execute_parallel(batch_id: str, jobs: List[Dict[str, Any]], *, only_indexes: Optional[List[int]] = None) -> None:
    indexes = [index for index, _ in enumerate(jobs) if only_indexes is None or index in only_indexes]
    workers = min(MAX_PARALLEL, max(1, len(indexes) or 1))

    def run_index(index: int, job: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        _set_job(batch_id, index, status="running")
        return index, _run_one_job(job)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(run_index, index, jobs[index]) for index in indexes]
        for future in as_completed(futures):
            index, result = future.result()
            ok = bool(result.get("success"))
            _set_job(batch_id, index, status="done" if ok else "failed", result=result)
    _finish_batch(batch_id)


def _worker(
    batch_id: str,
    mode: str,
    jobs: List[Dict[str, Any]],
    only_indexes: Optional[List[int]] = None,
) -> None:
    try:
        if mode == "series":
            execute_series(batch_id, jobs, only_indexes=only_indexes)
        else:
            execute_parallel(batch_id, jobs, only_indexes=only_indexes)
    except Exception as exc:  # noqa: BLE001
        # Board 2026-08-23 P2-2: the failure reason must reach disk, not just memory.
        with _BATCH_LOCK:
            rec = _BATCHES.get(batch_id)
            if rec:
                rec["error"] = redact_public_text(str(exc))
                for item in rec.get("jobs") or []:
                    if item.get("status") == "running":
                        item.update(status="interrupted", retry_safe=False, finished_at=time.time())
                        rec["uncertain"] = True
        _finish_batch(batch_id)


def launch_batch_worker(batch_id: str, mode: str, jobs: List[Dict[str, Any]], only_indexes: Optional[List[int]] = None) -> None:
    """A durable reservation must remain recoverable if no thread can start."""
    completed = threading.Event()

    def tracked_worker():
        try:
            _worker(batch_id, mode, jobs, only_indexes)
        finally:
            # _worker has exited its executor and synchronous child pipelines.
            completed.set()

    try:
        thread = threading.Thread(target=tracked_worker, daemon=True)
        with _BATCH_WORKERS_LOCK:
            _BATCH_WORKERS[thread] = completed
            try:
                thread.start()
            except Exception:
                _BATCH_WORKERS.pop(thread, None)
                raise
    except Exception as exc:  # noqa: BLE001
        with _BATCH_LOCK:
            rec = _BATCHES.get(batch_id)
            if rec is None:
                return
            rec["error"] = redact_public_text(f"无法启动任务执行线程：{exc}")
            for item in rec.get("jobs") or []:
                if item.get("status") == "queued":
                    # _worker sets running durably before a provider is invoked.
                    item["retry_safe"] = True
                elif item.get("status") == "running":
                    item.update(status="interrupted", retry_safe=False, finished_at=time.time())
                    rec["uncertain"] = True
        _finish_batch(batch_id)


def shutdown_studio_server(server, on_drained=None) -> None:
    """Drain every accepted HTTP writer, then its background work, under the lease."""
    finished = threading.Event()
    errors = []
    request_threads = getattr(server, "_threads", ())
    request_threads = tuple(request_threads) if isinstance(request_threads, list) else ()

    def drain():
        try:
            while True:
                try:
                    server.server_close()
                    break
                except KeyboardInterrupt:
                    continue
                except BaseException as exc:
                    errors.append(exc)
                    break
            # serve_forever has stopped accepting requests. Snapshot HTTP threads
            # before close so even a failed close cannot skip their final writes.
            for thread in request_threads:
                thread.join()
            # All batch launch paths belong to HTTP handlers; only now is a
            # worker snapshot safe, including handlers that launched during close.
            while True:
                with _BATCH_WORKERS_LOCK:
                    workers = tuple(_BATCH_WORKERS.items())
                if not workers:
                    break
                for thread, completed in workers:
                    completed.wait()
                    thread.join()
                    with _BATCH_WORKERS_LOCK:
                        _BATCH_WORKERS.pop(thread, None)
        except BaseException as exc:
            # No proof that all writers stopped: retain the lease until process
            # exit, rather than waking main and releasing it on an error.
            print(f"STORE_DRAIN_FAILED: keeping the store locked: {exc}", file=sys.stderr, flush=True)
            return
        if on_drained is not None:
            on_drained()
        finished.set()

    # SIGINT is delivered to main, never this thread. Keeping actual joins here
    # avoids a repeated Ctrl-C interrupting stdlib join and losing its tracking.
    closer = threading.Thread(target=drain, daemon=False)
    try:
        closer.start()
    except BaseException as exc:
        print(f"STORE_DRAIN_FAILED: keeping the store locked: {exc}", file=sys.stderr, flush=True)
    while True:
        try:
            finished.wait()
            break
        except KeyboardInterrupt:
            continue
    if errors:
        raise errors[0]


def job_retry_safe(item: Dict[str, Any]) -> bool:
    if "retry_safe" in item:
        return bool(item.get("retry_safe"))
    status = str(item.get("status") or "")
    return status in _SAFE_RETRY_JOB_STATUSES


def batch_public(rec: Dict[str, Any]) -> Dict[str, Any]:
    jobs = []
    results = []
    for item in rec.get("jobs") or []:
        result = item.get("result") if isinstance(item.get("result"), dict) else None
        status = item.get("status") or "queued"
        row = {
            "id": item.get("id"),
            "style": item.get("style"),
            "beat": item.get("beat"),
            "status": status,
            "attempts": int(item.get("attempts") or 0),
            "retry_safe": job_retry_safe(item),
            **{key: item.get(key) for key in STUDIO_MODEL_SELECTION_FIELDS},
        }
        if result:
            row["error"] = result.get("error")
            row["warning"] = result.get("warning")
            row["image"] = result.get("image") or result.get("saved_image")
            if result.get("success"):
                public_result = dict(result)
                public_result["image_id"] = None
                raw = result.get("image") or result.get("saved_image")
                if raw:
                    path = Path(str(raw))
                    if not path.is_absolute():
                        path = OUTPUTS / path
                    if is_under(path, OUTPUTS):
                        public_result["image_id"] = path.resolve().relative_to(OUTPUTS.resolve()).as_posix()
                results.append(public_result)
        elif item.get("error"):
            row["error"] = item.get("error")
        jobs.append(row)
    status = str(rec.get("status") or "running")
    if status not in _ACTIVE_BATCH_STATUSES:
        status = derive_batch_status({**rec, "status": status})
    done = sum(1 for item in rec.get("jobs") or [] if item.get("status") == "done")
    total = len(rec.get("jobs") or [])
    error = rec.get("error")
    if not error:
        for row in jobs:
            if row.get("error"):
                error = row["error"]
                break
    retryable = any(
        str(item.get("status") or "") in _UNFINISHED_JOB_STATUSES and job_retry_safe(item)
        for item in rec.get("jobs") or []
    ) or any(
        str(item.get("status") or "") in _UNFINISHED_JOB_STATUSES and not job_retry_safe(item)
        for item in rec.get("jobs") or []
    )
    uncertain = bool(rec.get("uncertain")) or any(
        str(item.get("status") or "") in _UNFINISHED_JOB_STATUSES and not job_retry_safe(item)
        for item in rec.get("jobs") or []
    )
    return {
        # The snapshot itself succeeded; the batch outcome lives in `status`, so a
        # failed batch reaches the UI as data instead of a transport error.
        "success": True,
        "batch_id": rec.get("id"),
        "request_id": rec.get("request_id"),
        "mode": rec.get("mode"),
        "status": status,
        "error": error,
        "done": done,
        "total": total,
        "retry_of": rec.get("retry_of"),
        "retryable": bool(retryable and status not in _ACTIVE_BATCH_STATUSES),
        "uncertain": uncertain,
        "session_id": rec.get("session_id"),
        "jobs": jobs,
        "results": results,
    }


def studio_runtime_status() -> Dict[str, int]:
    ensure_batches_loaded()
    with _BATCH_LOCK:
        active_records = [item for item in _BATCHES.values() if item.get("status") in {"queued", "running"}]
        active_jobs = sum(
            1
            for record in active_records
            for job in record.get("jobs") or []
            if job.get("status") in {"queued", "running"}
        )
    return {"active_batches": len(active_records), "active_jobs": active_jobs}


def _normalize_batch_mode(mode: str, jobs: List[Dict[str, Any]]) -> str:
    if mode in {"series", "candidates", "variants", "parallel", "single"}:
        return mode
    return "series" if any(job.get("chain_prev") for job in jobs) else ("parallel" if len(jobs) > 1 else "single")


def normalize_studio_jobs(jobs: List[Dict[str, Any]], *, mode: str = "") -> List[Dict[str, Any]]:
    for index, row in enumerate(jobs):
        images = row.get("images") or []
        roles = row.get("reference_roles") or []
        if not isinstance(images, list) or not all(isinstance(item, str) for item in images):
            raise ValueError("images must be a list of library IDs")
        if not isinstance(roles, list) or len(roles) > len(images) or any(role not in {"auto", "identity", "style", "layout", "product"} for role in roles):
            raise ValueError("reference_roles must match images and use known roles")
        row["reference_roles"] = roles + ["auto"] * (len(images) - len(roles))
        cap = None
        contract = _load_image_contract()
        if contract is not None:
            cap = contract.provider_capability(str(row.get("provider") or ""), str(row.get("model") or "")).get("max_reference_images")
        # Four is the existing local upload/storage boundary, not a claim about
        # an unknown provider limit. Known lower limits take precedence.
        limit = min(4, cap) if isinstance(cap, int) else 4
        reserve = int(mode == "series" and index > 0 and bool(row.get("chain_prev")))
        if len(images) + reserve > limit:
            raise ValueError(f"当前任务最多可带 {limit} 张参考图（含系列前一张），请减少后再确认")
    if studio_fixture_enabled():
        for row in jobs:
            row.update(studio_model_selection_context(row.get("provider"), row.get("model")))
        return jobs
    providers = current_studio_providers()
    model_pairs = {
        (str(row.get("provider") or ""), str(row.get("model") or "")): row
        for row in studio_models_payload().get("models") or []
    }
    normalized: List[Dict[str, Any]] = []
    for index, raw in enumerate(jobs):
        row = dict(raw)
        wanted = studio_brief_provider(row.get("provider"), providers, row.get("model"))
        provider = resolve_studio_provider(wanted, providers)
        settings = normalize_studio_generation_settings(
            provider,
            row.get("model"),
            row.get("resolution"),
            providers,
        )
        if settings["warning"]:
            raise ValueError(f"确认卡上的设置已失效：{settings['warning']}")
        model = settings["model"]
        if model and (provider, model) not in model_pairs:
            raise ValueError(f"模型 {model} 不属于 {provider} 通路，请在设置里换一个模型或通路")
        aspect = str(row.get("aspect") or "")
        allowed_aspects = tuple(model_pairs.get((provider, model), {}).get("aspects") or ())
        if aspect and aspect not in allowed_aspects:
            raise ValueError(f"{provider} / {model} 只能出 {' / '.join(allowed_aspects)}，不支持 {aspect}")
        for image_raw in row.get("images") or []:
            reference_image_path(image_raw)
        row["provider"] = provider
        row["model"] = model
        row["resolution"] = settings["resolution"]
        row.update(studio_model_selection_context(provider, model))
        contract = _load_image_contract()
        cap = contract.provider_capability(provider, model).get("max_reference_images") if contract is not None else None
        reserve = int(mode == "series" and index > 0 and bool(row.get("chain_prev")))
        if isinstance(cap, int) and len(row.get("images") or []) + reserve > cap:
            raise ValueError(f"{provider} 最多 {cap} 张参考图（含系列前一张），请减少后再确认")
        normalized.append(row)
    return normalized


def _lookup_request_locked(request_id: str, fingerprint: str) -> Optional[Dict[str, Any]]:
    entry = _REQUEST_INDEX.get(request_id)
    if not entry:
        return None
    existing_fp = str(entry.get("fingerprint") or "")
    if existing_fp and existing_fp != fingerprint:
        raise StudioConflictError("同一 request_id 已用于不同任务内容", code="REQUEST_ID_CONFLICT")
    batch_id = str(entry.get("batch_id") or "")
    rec = _BATCHES.get(batch_id)
    if rec is None:
        return None
    return rec


def latest_retry_descendant_locked(batch_id: str) -> Optional[Dict[str, Any]]:
    """Follow durable retry_of edges; a stale parent cannot start a second branch."""
    seen = {batch_id}
    latest = None
    while True:
        children = [item for key, item in _BATCHES.items() if key not in seen and item.get("retry_of") == batch_id]
        if not children:
            return latest
        # For old stores that already contain a fork, resume active work first.
        latest = max(children, key=lambda item: (item.get("status") in _ACTIVE_BATCH_STATUSES,
                                                float(item.get("started") or 0), str(item.get("id") or "")))
        batch_id = str(latest.get("id") or "")
        seen.add(batch_id)


def start_confirm_generate(body: Dict[str, Any]) -> Dict[str, Any]:
    ensure_batches_loaded()
    raw_jobs = body.get("jobs")
    if not isinstance(raw_jobs, list) or not raw_jobs:
        raise ValueError("没有可生成的任务，请返回重新整理。")
    if len(raw_jobs) > MAX_BATCH_JOBS:
        raise ValueError(f"一批最多 {MAX_BATCH_JOBS} 张，请减少数量后再确认。")
    jobs = [dict(item) for item in raw_jobs if isinstance(item, dict)]
    if not jobs:
        raise ValueError("没有可生成的任务，请返回重新整理。")
    request_id = parse_request_id(body.get("request_id"))
    mode = _normalize_batch_mode(str(body.get("mode") or jobs[0].get("mode") or "single"), jobs)
    fingerprint = jobs_fingerprint(jobs, mode=mode, context={key: body.get(key) for key in ("session_id", "parent", "template")})
    with _BATCH_LOCK:
        if request_id:
            existing = _lookup_request_locked(request_id, fingerprint)
            if existing is not None:
                return batch_public(existing)
    jobs = normalize_studio_jobs(jobs, mode=mode)
    session_id = str(body.get("session_id") or jobs[0].get("session_id") or uuid.uuid4().hex[:12])
    parent = str(body.get("parent") or jobs[0].get("parent") or "").strip() or None
    template = str(body.get("template") or jobs[0].get("template") or "").strip() or None

    with _BATCH_LOCK:
        if request_id:
            existing = _lookup_request_locked(request_id, fingerprint)
            if existing is not None:
                return batch_public(existing)
        stale = [key for key, item in _BATCHES.items() if not item.get("request_id") and item.get("status") not in _ACTIVE_BATCH_STATUSES and time.time() - float(item.get("started") or 0) > 86400]
        for key in stale:
            _BATCHES.pop(key, None)
        active = sum(1 for item in _BATCHES.values() if item.get("status") in _ACTIVE_BATCH_STATUSES)
        if active >= MAX_ACTIVE_BATCHES:
            raise ValueError(f"本机已有 {MAX_ACTIVE_BATCHES} 批任务在运行，请等它们完成后再开始；右上角“素材库”可查看进度。")
        batch_id = uuid.uuid4().hex[:12]
        stamped = []
        for job in jobs:
            row = dict(job)
            row["session_id"] = session_id
            row["batch_id"] = batch_id
            row["mode"] = mode
            if parent:
                row["parent"] = parent
            if template:
                row["template"] = template
            stamped.append(row)
        record = {
            "id": batch_id,
            "mode": mode,
            "status": "running",
            "started": time.time(),
            "session_id": session_id,
            "parent": parent,
            "template": template,
            "request_id": request_id,
            "fingerprint": fingerprint,
            "retry_of": None,
            "uncertain": False,
            "jobs": [
                {
                    **job,
                    "status": "queued",
                    "result": None,
                    "attempts": 0,
                    "retry_safe": True,
                }
                for job in stamped
            ],
        }
        _BATCHES[batch_id] = record
        try:
            persist_batch(record)
        except OSError:
            _BATCHES.pop(batch_id, None)
            if request_id:
                _REQUEST_INDEX.pop(request_id, None)
            raise
        start_worker = True
    if start_worker:
        exec_mode = "series" if mode == "series" else "parallel"
        launch_batch_worker(batch_id, exec_mode, stamped)
    return batch_public(record)


def get_batch(batch_id: str) -> Optional[Dict[str, Any]]:
    if not valid_batch_id(batch_id):
        return None
    ensure_batches_loaded()
    with _BATCH_LOCK:
        rec = _BATCHES.get(batch_id)
        if rec:
            return batch_public(rec)
    path = BATCH_DIR / f"{batch_id}.json"
    if not path.is_file():
        return None
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(rec, dict):
        return None
    if _mark_interrupted_record(rec):
        persist_batch(rec)
    with _BATCH_LOCK:
        _BATCHES[str(rec.get("id") or batch_id)] = rec
    return batch_public(rec)


def get_batch_by_request_id(request_id: str) -> Optional[Dict[str, Any]]:
    request_id = str(request_id or "").strip()
    if not valid_request_id(request_id):
        return None
    ensure_batches_loaded()
    with _BATCH_LOCK:
        entry = _REQUEST_INDEX.get(request_id)
        batch_id = str((entry or {}).get("batch_id") or "")
        if batch_id and batch_id in _BATCHES:
            return batch_public(_BATCHES[batch_id])
    # Disk scan fallback if index was rebuilt incompletely.
    if not BATCH_DIR.is_dir():
        return None
    for path in BATCH_DIR.glob("*.json"):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(rec, dict) and str(rec.get("request_id") or "") == request_id:
            if _mark_interrupted_record(rec):
                persist_batch(rec)
            with _BATCH_LOCK:
                _BATCHES[str(rec.get("id") or "")] = rec
                if rec.get("fingerprint"):
                    index_request_id(request_id, str(rec.get("id")), str(rec.get("fingerprint")))
            return batch_public(rec)
    return None


def start_retry_batch(body: Dict[str, Any]) -> Dict[str, Any]:
    ensure_batches_loaded()
    batch_id = str(body.get("batch_id") or "").strip()
    if not valid_batch_id(batch_id):
        raise ValueError("batch_id invalid")
    request_id = parse_request_id(body.get("request_id"), required=True)
    allow_uncertain = body.get("allow_uncertain", False)
    if type(allow_uncertain) is not bool:
        raise ValueError("allow_uncertain must be a boolean")
    fingerprint = hashlib.sha256(
        json.dumps(
            {"batch_id": batch_id, "request_id": request_id, "allow_uncertain": allow_uncertain},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    # Ensure source is resident before taking the mutation lock (avoid lock re-entry).
    if get_batch(batch_id) is None:
        raise ValueError("batch not found")

    with _BATCH_LOCK:
        existing = _lookup_request_locked(request_id or "", fingerprint)
        if existing is not None:
            return batch_public(existing)
        source = _BATCHES.get(batch_id)
        if source is None:
            raise ValueError("batch not found")
        if str(source.get("status") or "") in _ACTIVE_BATCH_STATUSES:
            raise StudioConflictError("原任务仍在运行，不能新建重试批", code="BATCH_RUNNING")
        descendant = latest_retry_descendant_locked(batch_id)
        if descendant is not None:
            raise StudioConflictError("该批已有后续重试，请继续已有任务", code="RETRY_SUPERSEDED",
                                      existing_batch=batch_public(descendant))
        retry_indexes: List[int] = []
        stamped_jobs: List[Dict[str, Any]] = []
        for index, item in enumerate(source.get("jobs") or []):
            row = dict(item)
            status = str(row.get("status") or "")
            if status == "done" and isinstance(row.get("result"), dict) and row["result"].get("success"):
                stamped_jobs.append(row)
                continue
            if status in _SAFE_RETRY_JOB_STATUSES and job_retry_safe(row):
                retry_indexes.append(index)
                row = {
                    **{key: value for key, value in row.items() if key not in {"result", "error", "finished_at", "started_at"}},
                    "status": "queued",
                    "result": None,
                    "retry_safe": True,
                    "attempts": int(row.get("attempts") or 0),
                }
                stamped_jobs.append(row)
                continue
            if status == "interrupted" or not job_retry_safe(row):
                if not allow_uncertain:
                    raise StudioConflictError(
                        "存在未知结果的尝试，默认拒绝自动再调用；请显式 allow_uncertain 后重试",
                        code="UNKNOWN_ATTEMPT",
                    )
                retry_indexes.append(index)
                row = {
                    **{key: value for key, value in row.items() if key not in {"result", "error", "finished_at", "started_at"}},
                    "status": "queued",
                    "result": None,
                    "retry_safe": False,
                    "attempts": int(row.get("attempts") or 0),
                }
                stamped_jobs.append(row)
                continue
            stamped_jobs.append(row)
        if not retry_indexes:
            raise ValueError("没有可重试的未完成项")
        active = sum(1 for item in _BATCHES.values() if item.get("status") in _ACTIVE_BATCH_STATUSES)
        if active >= MAX_ACTIVE_BATCHES:
            raise ValueError(f"本机已有 {MAX_ACTIVE_BATCHES} 批任务在运行，请等它们完成后再开始；右上角“素材库”可查看进度。")
        new_id = uuid.uuid4().hex[:12]
        session_id = source.get("session_id")
        parent = source.get("parent")
        mode = source.get("mode") or "parallel"
        for job in stamped_jobs:
            job["session_id"] = session_id
            job["batch_id"] = new_id
            job["mode"] = mode
            if parent:
                job["parent"] = parent
        record = {
            "id": new_id,
            "mode": mode,
            "status": "running",
            "started": time.time(),
            "session_id": session_id,
            "parent": parent,
            "template": source.get("template"),
            "request_id": request_id,
            "fingerprint": fingerprint,
            "retry_of": batch_id,
            "uncertain": False,
            "jobs": stamped_jobs,
        }
        _BATCHES[new_id] = record
        try:
            persist_batch(record)
        except OSError:
            _BATCHES.pop(new_id, None)
            _REQUEST_INDEX.pop(request_id or "", None)
            raise
        exec_jobs = stamped_jobs
        exec_mode = "series" if mode == "series" else "parallel"
        only = retry_indexes
    launch_batch_worker(new_id, exec_mode, exec_jobs, only)
    return batch_public(record)


def load_artifact_ops() -> Any:
    global _artifact_ops_module
    if _artifact_ops_module is not None:
        return _artifact_ops_module
    if str(WORKSPACE / "scripts") not in sys.path:
        sys.path.insert(0, str(WORKSPACE / "scripts"))
    try:
        import artifact_ops  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise StudioServiceError(
            "缺少 scripts/artifact_ops.py（由主控提供）",
            status=503,
            code="OPTIONAL_DEPENDENCY_MISSING",
        ) from exc
    _artifact_ops_module = artifact_ops
    return artifact_ops


def run_export(body: Dict[str, Any]) -> Dict[str, Any]:
    image_id = str(body.get("image") or "").strip()
    if not image_id:
        raise ValueError("image is required")
    if Path(image_id).is_absolute() or ".." in Path(image_id).parts:
        # Library IDs only — never accept arbitrary host paths.
        raise ValueError("image must be a library id")
    source = resolve_library_image(image_id)
    width = body.get("width")
    height = body.get("height")
    if type(width) is not int or type(height) is not int:
        raise ValueError("width/height must be integers")
    if width < 1 or height < 1 or width > 16384 or height > 16384:
        raise ValueError("width/height out of range")
    fmt = str(body.get("format") or "png").strip().lower() or "png"
    if fmt not in {"png", "jpeg", "webp"}:
        raise ValueError("unsupported export format")
    fit = str(body.get("fit") or "contain").strip().lower() or "contain"
    if fit not in {"contain", "cover"}:
        raise ValueError("fit must be contain or cover")
    background = str(body.get("background") or "transparent")
    quality = body.get("quality", 92)
    focus_x = body.get("focus_x", 0.5)
    focus_y = body.get("focus_y", 0.5)
    if not is_under(IMAGE_DIR, OUTPUTS):
        raise ValueError("导出目录必须位于当前素材库内")
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    suffix = {"png": ".png", "jpeg": ".jpg", "webp": ".webp"}[fmt]
    output = IMAGE_DIR / f"{uuid.uuid4().hex[:10]}-export{suffix}"
    ops = load_artifact_ops()
    try:
        exported = ops.export_artifact(
            source,
            output,
            width=width,
            height=height,
            format=fmt,
            fit=fit,
            background=background,
            quality=quality,
            focus_x=focus_x,
            focus_y=focus_y,
            overwrite=False,
            metadata={"source_id": image_id},
        )
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", None)
        if code == "OPTIONAL_DEPENDENCY_MISSING":
            raise StudioServiceError(str(exc), status=503, code=code) from exc
        if exc.__class__.__name__ == "ArtifactError":
            raise StudioServiceError(str(exc), status=500 if code == "ARTIFACT_COMMIT_FAILED" else 400, code=str(code or "ARTIFACT_INVALID")) from exc
        raise
    image_path = Path(str((exported or {}).get("image") or output))
    if image_path.is_file():
        write_media_receipt(
            image_path,
            {
                "success": True,
                "model_calls": 0,
                "model_evidence": "unknown",
                "composed_from": image_id,
                "notes": ["studio export"],
                **{key: exported.get(key) for key in ("actual_width", "actual_height", "actual_mime", "sha256") if isinstance(exported, dict)},
            },
        )
    invalidate_library_cache()
    item = media_item(image_path) if image_path.is_file() else {"id": image_id}
    return {"success": True, "item": item, "model_calls": 0}


def call_build_brief(prompt: str, **kwargs: Any) -> Dict[str, Any]:
    """Forward optional contract fields only when job.brief accepts them (agy)."""
    params = inspect.signature(build_brief).parameters
    has_var_kw = any(item.kind == inspect.Parameter.VAR_KEYWORD for item in params.values())
    filtered: Dict[str, Any] = {}
    for key, value in kwargs.items():
        if key in {"candidate_count", "reference_roles"} and value is None:
            continue
        if has_var_kw or key in params:
            filtered[key] = value
    return build_brief(prompt, **filtered)


def run_confirm_generate(body: Dict[str, Any]) -> Dict[str, Any]:
    """Synchronous helper for tests. Live UI uses start_confirm_generate."""
    jobs = body.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        raise ValueError("没有可生成的任务，请返回重新整理。")
    results: List[Dict[str, Any]] = []
    prev: Optional[str] = None
    mode = str(body.get("mode") or (jobs[0] or {}).get("mode") or "single")
    if mode in {"parallel", "candidates", "variants"} and len(jobs) > 1:
        workers = min(MAX_PARALLEL, len(jobs))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_run_one_job, dict(job)) for job in jobs if isinstance(job, dict)]
            results = [fut.result() for fut in futs]
        ok = all(item.get("success") for item in results) if results else False
        return {"success": ok, "mode": mode, "results": results}
    for job in jobs:
        if not isinstance(job, dict):
            continue
        working = dict(job)
        if prev and working.get("chain_prev"):
            working["images"] = [prev] + [item for item in (working.get("images") or []) if item != prev]
        generated = _run_one_job(working)
        results.append(generated)
        if not generated.get("success"):
            break
        prev = saved_image_path(generated) or prev
    ok = all(item.get("success") for item in results) if results else False
    return {"success": ok, "mode": mode, "results": results}


def resolve_library_image(raw: str) -> Path:
    path = Path(str(raw))
    if not path.is_absolute():
        path = (OUTPUTS / path).resolve()
    else:
        path = path.resolve()
    if not is_under(path, OUTPUTS):
        raise ValueError(f"image is outside the library: {raw}")
    if not path.is_file():
        raise ValueError(f"image not found: {raw}")
    return path


def run_look(body: Dict[str, Any]) -> Dict[str, Any]:
    path = resolve_library_image(str(body.get("image") or ""))
    allow_fallback = body.get("allow_fallback", False)
    if type(allow_fallback) is not bool:
        raise ValueError("allow_fallback must be a boolean")
    if studio_fixture_enabled():
        return {
            "success": True,
            "looked": True,
            "backend": "fixture",
            "summary": "fixture：构图完整，字偏上。",
            "ok": True,
            "issues": [],
            "keep": ["主体还在"],
            "next": "字再大一点",
            "image": str(path),
            "calls": 0,
            "attempts": 0,
            "attempted_backends": [],
            "allow_fallback": allow_fallback,
        }
    return look_at_image(
        path,
        draft=str(body.get("draft") or ""),
        brief=str(body.get("brief") or ""),
        allow_fallback=allow_fallback,
    )


RESTART_TOKENS = ("从头", "重做", "重新画", "restart", "start over")


def revision_restarts(message: str) -> bool:
    """A revision that asks to start over is a fresh generation, not an edit of the last image."""
    lowered = str(message or "").lower()
    return any(token in lowered for token in RESTART_TOKENS)


def run_revise(body: Dict[str, Any]) -> Dict[str, Any]:
    image = str(body.get("image") or "").strip()
    last_image = ""
    receipt = {}
    if image:
        resolved = resolve_library_image(image)
        last_image = str(resolved.resolve().relative_to(OUTPUTS.resolve()).as_posix())
        receipt = read_sidecar(resolved)
    message = str(body.get("message") or "").strip()
    draft = str(body.get("draft") or "").strip()
    mode = "generate" if revision_restarts(message) or not last_image else "edit"
    compiled, requirements = merge_revision_draft(draft, message)
    original_refs = body.get("images", receipt.get("user_reference_images", receipt.get("reference_images") or []))
    original_roles = body.get("reference_roles", receipt.get("user_reference_roles", receipt.get("reference_roles") or []))
    user_refs = set(receipt.get("user_reference_images") or [])
    ancestors = set()
    ancestor = str(receipt.get("edit_base") or receipt.get("parent") or "")
    # Migrate old receipts that only recorded parent + all sent references.
    for _ in range(64):
        if not ancestor:
            break
        try:
            ancestor_path = resolve_library_image(ancestor)
        except ValueError:
            break
        ancestor = ancestor_path.resolve().relative_to(OUTPUTS.resolve()).as_posix()
        if ancestor in ancestors:
            break
        ancestors.add(ancestor)
        ancestor_receipt = read_sidecar(ancestor_path)
        ancestor = str(ancestor_receipt.get("edit_base") or ancestor_receipt.get("parent") or "")
    if not isinstance(original_refs, list) or not isinstance(original_roles, list):
        raise ValueError("images/reference_roles must be arrays")
    if len(original_roles) > len(original_refs):
        raise ValueError("reference_roles must match images")
    images = [last_image] if mode == "edit" and last_image else []
    roles = ["auto"] if images else []
    for index, raw in enumerate(original_refs):
        ref = resolve_library_image(str(raw)).resolve().relative_to(OUTPUTS.resolve()).as_posix()
        role = original_roles[index] if index < len(original_roles) else "auto"
        if role not in {"auto", "identity", "style", "layout", "product"}:
            raise ValueError("unknown reference role")
        if (mode == "generate" and ref == last_image) or (ref in ancestors and ref not in user_refs):
            continue
        if ref in images:
            pos = images.index(ref)
            if roles[pos] == "auto":
                roles[pos] = role
        else:
            images.append(ref)
            roles.append(role)
    base, numbered = split_revision_draft(compiled)
    base = strip_reference_notes(base)
    context = " ".join([base, *numbered, message])
    base = " ".join([base, *reference_notes(context, roles)]).strip()
    compiled = base + ("\n" + REVISION_HEADER + "\n" + "\n".join(f"{i}. {item}" for i, item in enumerate(numbered, 1)) if numbered else "")
    return {
        "success": True,
        "preflight": "local",
        "mode": mode,
        "draft": compiled,
        "requirements": requirements,
        "reason": "本地合并改稿要求；确认前未调用外部文本模型",
        "backend": "local",
        "images": images,
        "reference_roles": roles,
    }


def parse_generate(body: Dict[str, Any]) -> List[str]:
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("prompt is required")
    args = [prompt]
    requested_provider = str(body.get("provider") or "auto").strip()
    if studio_fixture_enabled():
        provider = "fixture"
    elif requested_provider in {"", "auto"}:
        provider = resolve_studio_provider("auto", current_studio_providers())
    elif not studio_provider_allowed(requested_provider):
        raise ValueError(f"Studio 暂未安全开放 {requested_provider} 通路")
    else:
        provider = requested_provider
    if provider:
        args.extend(["--provider", provider])
    model = str(body.get("model") or "").strip()
    if model:
        args.extend(["--model", model])
    aspect = str(body.get("aspect") or "").strip()
    if aspect:
        args.extend(["--aspect-ratio", aspect])
    quality = str(body.get("quality") or "").strip()
    if quality:
        args.extend(["--quality", quality])
    resolution = str(body.get("resolution") or "").strip()
    if resolution:
        args.extend(["--resolution", resolution])
    optimize = str(body.get("optimize") or "off").strip() or "off"
    args.extend(["--optimize", optimize])
    profile = str(body.get("profile") or "").strip()
    if profile:
        args.extend(["--prompt-profile", profile])
    if body.get("raw"):
        args.append("--raw")
    if body.get("scratch"):
        scratch_dir = OUTPUTS / ".repaint"
        scratch_dir.mkdir(parents=True, exist_ok=True)
        args.extend(["--out-dir", str(scratch_dir)])
    else:
        IMAGE_DIR.mkdir(parents=True, exist_ok=True)
        args.extend(["--out-dir", str(IMAGE_DIR)])
    for raw in body.get("images") or []:
        path = Path(str(raw))
        if not path.is_absolute():
            path = (OUTPUTS / path).resolve()
        if not path.is_file() or not is_under(path, OUTPUTS):
            raise ValueError(f"reference image is outside the library: {raw}")
        args.extend(["-i", str(path)])
    mask_raw = str(body.get("mask") or "").strip()
    if mask_raw:
        provider = str(provider or "").strip()
        if provider != "openai":
            raise ValueError("mask requires provider openai")
        mask_path = resolve_library_image(mask_raw)
        args.extend(["--mask", str(mask_path)])
    if body.get("dry_run"):
        args.append("--dry-run")
    return args


def csrf_allows(headers: Any, host: str) -> bool:
    """Scheme A (spec §7): prefer Sec-Fetch-Site=same-origin.

    If that header is missing, Origin's host must equal this request's Host.
    If both headers are missing, allow — curl and scripts do not send them.
    Chosen over Scheme B (session token) so existing CLI POSTs keep working.
    Applied to POST and DELETE.
    """
    site = str(headers.get("Sec-Fetch-Site") or "").strip().lower()
    origin = str(headers.get("Origin") or "").strip()
    if site:
        return site == "same-origin"
    if origin:
        netloc = (urlparse(origin).netloc or "").lower()
        return netloc == str(host or "").lower()
    return True


def routed_request_path(raw_path: str) -> Tuple[Any, str]:
    parsed = urlparse(raw_path)
    path = unquote(parsed.path)
    if path == STUDIO_API_PREFIX:
        path = "/"
    elif path.startswith(STUDIO_API_PREFIX + "/"):
        path = path[len(STUDIO_API_PREFIX) :]
    return parsed, path


class Handler(BaseHTTPRequestHandler):
    server_version = "local-studio/0.1"

    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write("studio: " + (format % args) + "\n")

    def _guard(self, bind_host: str, *, request_path: str = "") -> bool:
        """Shared request guard: Host allowlist (P0-A) and LAN token (P1-6)."""
        host_header = self.headers.get("Host") or ""
        if not host_allows(host_header, bind_host):
            self._send(*json_bytes({"success": False, "error": "host not allowed"}, 403))
            return False
        client_host = str(self.client_address[0] or "") if self.client_address else ""
        if not studio_token_ok(self.headers, client_host=client_host, request_path=request_path):
            self._send(*json_bytes({"success": False, "error": "studio token required"}, 403))
            return False
        return True

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' blob: data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("bad Content-Length")
        if length > MAX_JSON_BYTES:
            raise ValueError(f"request body too large (limit {MAX_JSON_BYTES} bytes)")
        raw = self.rfile.read(length) if length else b"{}"
        payload = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(payload, dict):
            raise ValueError("JSON object required")
        return payload

    def do_GET(self) -> None:  # noqa: N802
        parsed, path = routed_request_path(self.path)
        if not self._guard(BIND_HOST, request_path=path):
            return
        if "\x00" in path:
            self._send(*json_bytes({"error": "not found"}, 404))
            return
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        if path in {"/", "/index.html"}:
            target = CLIENT / "index.html"
            if not target.is_file():
                self._send(*json_bytes({"error": "Studio client is missing; rebuild the local client"}, 503))
                return
            self._send(200, target.read_bytes(), "text/html; charset=utf-8")
            return
        if path.startswith("/assets/"):
            target = (CLIENT / path.lstrip("/")).resolve()
            if not is_under(target, CLIENT) or not target.is_file():
                self._send(*json_bytes({"error": "not found"}, 404))
                return
            mime = STATIC_MIME.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            self._send(200, target.read_bytes(), mime)
            return
        if path.startswith("/static/"):
            # The legacy darkroom UI was removed on 2026-08-30; nothing is served here.
            self._send(*json_bytes({"error": "not found"}, 404))
            return
        if path.startswith("/media/"):
            rel = path[len("/media/") :]
            target = (OUTPUTS / rel).resolve()
            if not is_under(target, OUTPUTS) or not target.is_file():
                self._send(*json_bytes({"error": "not found"}, 404))
                return
            mime = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            self._send(200, target.read_bytes(), mime)
            return
        if path == "/api/doctor":
            self._send(*json_bytes(studio_doctor_payload()))
            return
        if path == "/api/version":
            payload = studio_doctor_payload(skip_update_check=False)
            payload["changelog_available"] = (WORKSPACE / "CHANGELOG.md").is_file()
            payload["releases"] = "https://github.com/DandreYang/local-image-gen/releases"
            self._send(*json_bytes(payload))
            return
        if path == "/api/changelog":
            path_md = WORKSPACE / "CHANGELOG.md"
            if not path_md.is_file():
                self._send(*json_bytes({"success": False, "error": "CHANGELOG.md missing"}, 404))
                return
            self._send(
                *json_bytes(
                    {
                        "success": True,
                        "text": path_md.read_text(encoding="utf-8"),
                        "releases": "https://github.com/DandreYang/local-image-gen/releases",
                    }
                )
            )
            return
        if path == "/api/models":
            self._send(*json_bytes(studio_models_payload()))
            return
        if path == "/api/library":
            items = list_library_cached()
            warnings = drain_sidecar_warnings()
            self._send(*json_bytes({"success": True, "items": items, "warnings": warnings}))
            return
        if path == "/api/runtime":
            self._send(*json_bytes({"success": True, **studio_runtime_status()}))
            return
        if path.startswith("/thumb/"):
            rel = path[len("/thumb/") :]
            try:
                target = thumb_file(rel)
            except ValueError:
                self._send(*json_bytes({"error": "not found"}, 404))
                return
            if not target.is_file():
                self._send(*json_bytes({"error": "not found"}, 404))
                return
            mime = mimetypes.guess_type(str(target))[0] or "image/jpeg"
            self._send(200, target.read_bytes(), mime)
            return
        if path == "/api/projects":
            self._send(*json_bytes({"success": True, "items": list_projects()}))
            return
        if path == "/api/batch":
            query = parse_qs(parsed.query)
            batch_id = (query.get("id") or [""])[0].strip()
            request_id = (query.get("request_id") or [""])[0].strip()
            payload = None
            if batch_id:
                payload = get_batch(batch_id)
            elif request_id:
                payload = get_batch_by_request_id(request_id)
            if not payload:
                self._send(*json_bytes({"success": False, "error": "batch not found"}, 404))
                return
            self._send(*json_bytes(payload))
            return
        if path == "/api/overlays":
            self._send(*json_bytes({"success": True, "items": list_overlays()}))
            return
        if path == "/api/snippets":
            self._send(*json_bytes({"success": True, "snippets": load_snippets()}))
            return
        self._send(*json_bytes({"error": "not found"}, 404))

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard(BIND_HOST):
            return
        parsed, path = routed_request_path(self.path)
        host = (self.headers.get("Host") or f"{HOST}:{DEFAULT_PORT}").strip()
        if not csrf_allows(self.headers, host):
            self._send(*json_bytes({"success": False, "error": "cross-origin request blocked"}, 403))
            return
        if path == "/api/brief":
            try:
                body = self._read_json()
                images = list(body.get("images") or [])
                project = load_project(str(body.get("project_id") or ""))
                if project:
                    for ref in project.get("refs") or []:
                        if ref not in images:
                            images.append(ref)
                providers = current_studio_providers()
                provider = studio_brief_provider(body.get("provider"), providers, body.get("model"))
                normalized = normalize_studio_generation_settings(
                    provider,
                    body.get("model"),
                    body.get("resolution"),
                    providers,
                )
                payload = call_build_brief(
                    str(body.get("prompt") or ""),
                    provider=provider,
                    template_id=str(body.get("template") or ""),
                    aspect=str(body.get("aspect") or ""),
                    quality=str(body.get("quality") or "high"),
                    resolution=normalized["resolution"],
                    model=normalized["model"],
                    images=images,
                    candidate_count=body.get("candidate_count"),
                    reference_roles=body.get("reference_roles"),
                )
                if payload.get("success"):
                    for job in payload.get("jobs") or []:
                        job.update(studio_model_selection_context(
                            job.get("provider") or provider,
                            job.get("model") or normalized["model"],
                        ))
                    if normalized["warning"]:
                        payload.setdefault("warnings", []).append(normalized["warning"])
                    if project:
                        payload["project"] = project
                        payload["brand_constraints"] = list(project.get("brand_constraints") or [])
            except Exception as exc:  # noqa: BLE001
                self._send(*json_bytes({"success": False, "error": str(exc)}, 400))
                return
            self._send(*json_bytes(payload))
            return
        if path == "/api/confirm-generate":
            try:
                body = self._read_json()
                payload = start_confirm_generate(body)
            except StudioConflictError as exc:
                self._send(
                    *json_bytes({"success": False, "error": str(exc), "code": exc.code, **({"existing_batch": exc.existing_batch} if exc.existing_batch is not None else {})}, exc.status)
                )
                return
            except (ValueError, json.JSONDecodeError) as exc:
                self._send(*json_bytes({"success": False, "error": str(exc)}, 400))
                return
            self._send(*json_bytes(payload))
            return
        if path == "/api/retry-batch":
            try:
                body = self._read_json()
                payload = start_retry_batch(body)
            except StudioConflictError as exc:
                self._send(
                    *json_bytes({"success": False, "error": str(exc), "code": exc.code, **({"existing_batch": exc.existing_batch} if exc.existing_batch is not None else {})}, exc.status)
                )
                return
            except (ValueError, json.JSONDecodeError) as exc:
                self._send(*json_bytes({"success": False, "error": str(exc)}, 400))
                return
            self._send(*json_bytes(payload))
            return
        if path == "/api/export":
            try:
                body = self._read_json()
                payload = run_export(body)
            except StudioServiceError as exc:
                self._send(
                    *json_bytes({"success": False, "error": str(exc), "code": exc.code}, exc.status)
                )
                return
            except (ValueError, json.JSONDecodeError, OSError) as exc:
                self._send(*json_bytes({"success": False, "error": str(exc)}, 400))
                return
            self._send(*json_bytes(payload))
            return
        if path == "/api/look":
            try:
                body = self._read_json()
                payload = run_look(body)
            except (ValueError, json.JSONDecodeError) as exc:
                self._send(*json_bytes({"success": False, "looked": False, "error": str(exc)}, 400))
                return
            self._send(*json_bytes(payload))
            return
        if path == "/api/revise":
            try:
                body = self._read_json()
                payload = run_revise(body)
            except (ValueError, json.JSONDecodeError) as exc:
                self._send(*json_bytes({"success": False, "error": str(exc)}, 400))
                return
            self._send(*json_bytes(payload))
            return
        if path == "/api/optimize-draft":
            try:
                body = self._read_json()
                payload = run_optimize_draft(body)
            except (ValueError, json.JSONDecodeError) as exc:
                self._send(*json_bytes({"success": False, "error": str(exc)}, 400))
                return
            self._send(*json_bytes(payload, 200 if payload.get("success") else 502))
            return
        if path == "/api/preview":
            try:
                body = self._read_json()
                body["dry_run"] = True
                payload = run_cli(parse_generate(body), timeout=60)
            except (ValueError, json.JSONDecodeError) as exc:
                self._send(*json_bytes({"success": False, "error": str(exc)}, 400))
                return
            self._send(*json_bytes(payload))
            return
        if path == "/api/generate":
            try:
                body = self._read_json()
                body["dry_run"] = False
                payload = run_cli(parse_generate(body), timeout=320)
                if body.get("composed_from"):
                    source = resolve_library_image(str(body.get("composed_from")))
                    payload["composed_from"] = source.resolve().relative_to(OUTPUTS.resolve()).as_posix()
                if isinstance(body.get("overlays"), list):
                    payload["overlays"] = body.get("overlays")
                prompt_meta = payload.get("prompt") if isinstance(payload.get("prompt"), dict) else {}
                used = str(prompt_meta.get("used") or body.get("prompt") or "")
                payload = finalize_generated(payload, body, used)
            except (ValueError, json.JSONDecodeError) as exc:
                self._send(*json_bytes({"success": False, "error": str(exc)}, 400))
                return
            self._send(*json_bytes(payload))
            return
        if path == "/api/composite":
            try:
                body = self._read_json()
                raw = str(body.get("png_base64") or "").strip()
                if not raw:
                    raise ValueError("png_base64 is required")
                png = base64.b64decode(raw, validate=False)
                item = save_composite(png, str(body.get("composed_from") or ""), body.get("overlays"))
            except (ValueError, json.JSONDecodeError, OSError) as exc:
                self._send(*json_bytes({"success": False, "error": str(exc)}, 400))
                return
            self._send(*json_bytes({"success": True, "item": item}))
            return
        if path == "/api/upload":
            kind = (parse_qs(parsed.query).get("kind") or [""])[0].strip()
            self._send(*json_bytes(self._save_upload(kind)))
            return
        if path == "/api/overlays":
            self._send(*json_bytes(self._save_upload("overlay")))
            return
        if path == "/api/trash":
            try:
                body = self._read_json()
                payload = trash_item(str(body.get("id") or body.get("image") or ""))
            except (ValueError, json.JSONDecodeError, OSError) as exc:
                self._send(*json_bytes({"success": False, "error": str(exc)}, 400))
                return
            self._send(*json_bytes(payload))
            return
        if path == "/api/receipt":
            try:
                body = self._read_json()
                item = patch_receipt(str(body.get("id") or ""), body)
            except (ValueError, json.JSONDecodeError, OSError) as exc:
                self._send(*json_bytes({"success": False, "error": str(exc)}, 400))
                return
            self._send(*json_bytes({"success": True, "item": item}))
            return
        if path == "/api/projects":
            try:
                body = self._read_json()
                item = save_project(body)
            except (ValueError, json.JSONDecodeError, OSError) as exc:
                self._send(*json_bytes({"success": False, "error": str(exc)}, 400))
                return
            self._send(*json_bytes({"success": True, "item": item, "items": list_projects()}))
            return
        if path == "/api/snippets":
            try:
                body = self._read_json()
                if body.get("color"):
                    text = color_sentence(str(body.get("color") or ""))
                    self._send(*json_bytes({"success": True, "text": text}))
                    return
                row = add_snippet(str(body.get("label") or ""), str(body.get("text") or ""))
            except (ValueError, json.JSONDecodeError) as exc:
                self._send(*json_bytes({"success": False, "error": str(exc)}, 400))
                return
            self._send(*json_bytes({"success": True, "snippet": row, "snippets": load_snippets()}))
            return
        self._send(*json_bytes({"error": "not found"}, 404))

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._guard(BIND_HOST):
            return
        host = (self.headers.get("Host") or f"{HOST}:{DEFAULT_PORT}").strip()
        if not csrf_allows(self.headers, host):
            self._send(*json_bytes({"success": False, "error": "cross-origin request blocked"}, 403))
            return
        parsed, path = routed_request_path(self.path)
        if path != "/api/snippets":
            self._send(*json_bytes({"error": "not found"}, 404))
            return
        snippet_id = (parse_qs(parsed.query).get("id") or [""])[0].strip()
        if not delete_snippet(snippet_id):
            self._send(*json_bytes({"success": False, "error": "没有这句。"}, 404))
            return
        self._send(*json_bytes({"success": True, "snippets": load_snippets()}))

    def _read_multipart_images(self, max_bytes: int) -> List[bytes]:
        content_type = self.headers.get("Content-Type") or ""
        if "multipart/form-data" not in content_type:
            raise ValueError("multipart/form-data required")
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > max_bytes:
            raise ValueError("upload too large or empty")
        payload = self.rfile.read(length)
        boundary = None
        for part in content_type.split(";"):
            part = part.strip()
            if part.startswith("boundary="):
                boundary = part.split("=", 1)[1].strip().strip('"')
        if not boundary:
            raise ValueError("missing multipart boundary")
        marker = b"--" + boundary.encode("ascii", "replace")
        bodies: List[bytes] = []
        for chunk in payload.split(marker):
            header_end = chunk.find(b"\r\n\r\n")
            if header_end < 0 or b"filename=" not in chunk[:header_end]:
                continue
            body = chunk[header_end + 4 :]
            if body.endswith(b"\r\n"):
                body = body[:-2]
            if body:
                bodies.append(body)
        if not bodies:
            raise ValueError("no image part found")
        return bodies

    def _save_upload(self, kind: str = "") -> Dict[str, Any]:
        try:
            bodies = self._read_multipart_images(OVERLAY_MAX_BYTES)
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        if kind == "overlay":
            saved = []
            item = None
            for body in bodies:
                try:
                    item = save_overlay(body)
                except ValueError as exc:
                    return {"success": False, "error": str(exc)}
                saved.append(item["id"])
            return {"success": True, "item": item, "items": list_overlays(), "saved": saved}
        if kind == "mask":
            saved: List[str] = []
            for body in bodies:
                try:
                    path = save_image_bytes(
                        MASK_DIR,
                        body,
                        max_bytes=OVERLAY_MAX_BYTES,
                        allowed=(".png",),
                    )
                except ValueError as exc:
                    return {"success": False, "error": str(exc)}
                saved.append(str(path.resolve().relative_to(OUTPUTS.resolve()).as_posix()))
            return {"success": True, "items": saved}
        try:
            saved = save_inbox_images(bodies)
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        return {"success": True, "items": saved}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Local studio for local-image-gen.")
    parser.add_argument("--host", default=HOST, help="Bind address. Default 127.0.0.1. Use 0.0.0.0 for LAN.")
    parser.add_argument("--lan", action="store_true", help="Bind 0.0.0.0 so other devices on the LAN can connect.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-open", action="store_true", help="Do not open a browser.")
    parser.add_argument("--ready-file", help=argparse.SUPPRESS)
    parser.add_argument(
        "--fixture",
        action="store_true",
        help="Return canned images and looks. Does not call image or text backends.",
    )
    args = parser.parse_args(argv)
    if args.fixture:
        os.environ["LOCAL_IMAGE_GEN_STUDIO_FIXTURE"] = "1"
    host = "0.0.0.0" if args.lan else args.host
    global BIND_HOST
    BIND_HOST = host
    writers_drained = True

    def mark_writers_drained():
        nonlocal writers_drained
        writers_drained = True

    try:
        with studio_store_lease(OUTPUTS, safe_to_release=lambda: writers_drained):
            if studio_token_required(host):
                issue_studio_token()
                print(
                    f"LAN token: set cookie studio_token={STUDIO_TOKEN} for this address "
                    f"(header {STUDIO_TOKEN_HEADER} also accepted).",
                    flush=True,
                )
            ensure_private_storage_root(OUTPUTS, IMAGE_DIR)
            writers_drained = False
            try:
                server = ThreadingHTTPServer((host, args.port), Handler)
            except Exception:
                # Construction has not accepted HTTP requests or launched jobs.
                writers_drained = True
                raise
            server.daemon_threads = False
            server.block_on_close = True
            ready_written = False
            try:
                if args.ready_file:
                    ready = Path(args.ready_file).expanduser()
                    ready.parent.mkdir(parents=True, exist_ok=True)
                    tmp = ready.with_name(f".{ready.name}.{os.getpid()}.tmp")
                    tmp.write_text(f"{os.getpid()}\n", encoding="utf-8")
                    try:
                        os.chmod(tmp, 0o600)
                    except OSError:
                        pass
                    os.replace(str(tmp), str(ready))
                    ready_written = True
                print_studio_banner(host, args.port)
                maybe_open_browser(public_studio_url(host, args.port), open_browser=not args.no_open)
                server.serve_forever()
            except KeyboardInterrupt:
                print("\nstopped", flush=True)
            finally:
                try:
                    shutdown_studio_server(server, on_drained=mark_writers_drained)
                finally:
                    if ready_written:
                        try:
                            ready.unlink()
                        except FileNotFoundError:
                            pass
    except StoreLeaseError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
