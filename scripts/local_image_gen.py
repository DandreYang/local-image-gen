#!/usr/bin/env python3
"""Generate or edit images from local subscriptions or API keys.

Stdlib only. Reuses Grok / Antigravity / Cursor / Codex logins when present,
and accepts official per-provider API keys as a fallback.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import datetime as dt
import errno
import hashlib
import http.client
import json
import mimetypes
import os
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from studio_report import dogfood_report  # noqa: E402
from image_contract import build_identity, model_catalog, provider_capability, routing_defaults  # noqa: E402
import gemini_interactions  # noqa: E402
import codex_images  # noqa: E402

from prompt_compile import (  # noqa: E402
    OPTIMIZE_MODES,
    PROMPT_PROFILES,
    PromptCompileResult,
    apply_profile,
    build_optimize_messages,
    decide_optimize,
    default_text_model,
    detect_prompt_format,
    fallback_prompt,
    preferred_text_backends,
    prompt_family,
    sanitize_optimized_prompt,
)

__version__ = "0.2.0-preview.1"

CODEX_AUTH_PATH = Path("~/.codex/auth.json").expanduser()
GROK_AUTH_PATH = Path("~/.grok/auth.json").expanduser()

CODEX_RESPONSES_ENDPOINT = "https://chatgpt.com/backend-api/codex/responses"
CODEX_REFRESH_ENDPOINT = "https://auth.openai.com/oauth/token"
CODEX_REFRESH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_RESPONSE_MODEL = os.environ.get("CODEX_RESPONSE_MODEL", "gpt-5.6-terra")

GROK_REFRESH_ENDPOINT = "https://auth.x.ai/oauth2/token"
GROK_DEFAULT_CLIENT_ID = "b1a00492-073a-47ea-816f-4c329264a828"
GROK_API_BASE = "https://api.x.ai/v1"  # official Imagine API; never an unofficial proxy

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"

OPENAI_API_BASE = "https://api.openai.com/v1"

# Non-subscription (API-key) defaults are official vendor hosts only.
# Custom proxies are opt-in via env / dotenv / --base-url.
OFFICIAL_API_BASES = {
    "grok": GROK_API_BASE,
    "xai": GROK_API_BASE,
    "openai": OPENAI_API_BASE,
    "gemini": GEMINI_API_BASE,
}
API_BASE_ENV_NAMES = {
    "grok": ("XAI_BASE_URL", "XAI_API_BASE"),
    "xai": ("XAI_BASE_URL", "XAI_API_BASE"),
    "openai": ("OPENAI_BASE_URL", "OPENAI_API_BASE"),
    "gemini": ("GEMINI_BASE_URL", "GEMINI_API_BASE"),
}

REQUEST_TIMEOUT = 300
OPTIMIZE_TIMEOUT = 25
GROK_MAX_REFERENCE_IMAGES = provider_capability("grok")["max_reference_images"]
TOKEN_EXPIRY_SKEW_SECONDS = 60
DEFAULT_OUTPUT_STEM = "local-generated-image"
DYRO_TOML_NAME = "dyro.toml"
DYRO_OUTPUTS_NAME = "outputs"
DYRO_IMAGE_DIR = Path("outputs") / "images"
GENERATED_IMAGES_NAME = "generated_images"
OUTPUTS_HOME_NAME = ".local-image-gen"
OUTPUTS_BUCKET_RE = re.compile(r"[^a-zA-Z0-9._-]+")

ASPECT_ALIASES = {
    "square": "1:1",
    "landscape": "16:9",
    "portrait": "9:16",
}
SUPPORTED_ASPECTS = tuple(provider_capability("grok")["aspects"])
CODEX_ASPECT_TO_SIZE = {
    "1:1": "1024x1024",
    "16:9": "1536x1024",
    "9:16": "1024x1536",
    "4:3": "1536x1024",
    "3:4": "1024x1536",
    "3:2": "1536x1024",
    "2:3": "1024x1536",
    "2:1": "1536x1024",
    "1:2": "1024x1536",
}
GROK_ASPECTS = set(provider_capability("grok")["aspects"])
GEMINI_ASPECTS = set(provider_capability("gemini")["aspects"])

PROVIDERS = ("auto", "grok", "codex", "gemini", "antigravity", "agy", "cursor", "openai", "xai")
# Generic --provider auto when the user did not name a model family.
AUTO_PROVIDER_ORDER = tuple(routing_defaults()["auto_provider_order"])
PROVIDER_ALIASES = {"agy": "antigravity"}
QUALITY_CHOICES = ("auto", "low", "medium", "high")
RESOLUTION_CHOICES = ("1k", "2k", "4k")

# Gemini CLI public client is used only to refresh an already-issued local token.
MODEL_CATALOG: Dict[str, Dict[str, Any]] = model_catalog()

DEFAULT_MODEL_FOR_PROVIDER = routing_defaults()["models_by_provider"]

ENV_KEY_NAMES = {
    "xai": ("XAI_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY", "NANOBANANA_API_KEY", "NANOBANANA_GEMINI_API_KEY"),
}

SIZE_PATTERN = re.compile(r"^(auto|\d+x\d+)$", re.IGNORECASE)
PUBLISHED_VERSION_RE = re.compile(r'^__version__\s*=\s*["\']([^"\']+)["\']', re.M)
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

DEFAULT_REPO_SLUG = "DandreYang/local-image-gen"
UPDATE_CHECK_TIMEOUT = 2
META_COMMANDS = ("doctor", "update", "studio", "ingest", "export")
ASPECT_PATTERN = re.compile(
    r"^\s*(?:(?P<w>\d+(?:\.\d+)?)\s*[:/x]\s*(?P<h>\d+(?:\.\d+)?)|(?P<name>[A-Za-z][A-Za-z0-9_-]*))\s*$"
)


class ImageGenError(Exception):
    """Expected failure that should be shown to the user. Message is always redacted."""

    def __init__(self, message: str = "") -> None:
        super().__init__(redact_secrets(str(message)))


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat().replace("+00:00", "Z")


def print_json(payload: Dict[str, Any], *, stream: Any = sys.stdout) -> None:
    # Machine JSON must remain lossless when stdout uses a legacy Windows codec.
    stream.write(json.dumps(payload, ensure_ascii=True) + "\n")
    stream.flush()


def fail(message: str, *, details: Optional[str] = None, extra: Optional[Dict[str, Any]] = None) -> None:
    payload: Dict[str, Any] = {"success": False, "error": redact_secrets(message)}
    if details:
        payload["details"] = redact_secrets(details)
    if extra:
        payload.update(extra)
    print_json(payload, stream=sys.stderr)
    raise SystemExit(1)


def alias_to_model() -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    for model, meta in MODEL_CATALOG.items():
        mapping[model.lower()] = model
        for alias in meta.get("aliases") or ():
            mapping[str(alias).lower()] = model
    return mapping


def canonical_model(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    return alias_to_model().get(name.strip().lower(), name.strip())


def catalog_provider(model: Optional[str]) -> Optional[str]:
    resolved = canonical_model(model)
    if not resolved:
        return None
    meta = MODEL_CATALOG.get(resolved)
    if not meta:
        if resolved.startswith("grok-imagine"):
            return "grok"
        if resolved.startswith("gpt-image"):
            # New Images API IDs do not prove subscription-tool compatibility.
            return "openai"
        if resolved.startswith("gemini-") or resolved.startswith("nano-banana"):
            return "antigravity"
        return None
    return str(meta["provider"])


def validate_model_route(model: Optional[str], provider: Optional[str] = None) -> None:
    """Reject unavailable catalog entries before reading credentials or writing."""
    meta = MODEL_CATALOG.get(model or "")
    if not meta:
        return
    lifecycle = meta.get("lifecycle") or {"status": "active"}
    status = lifecycle["status"]
    if status != "active":
        detail = lifecycle.get("reason") or "This model is unavailable."
        replacement = lifecycle.get("replacement")
        suggestion = f" Select {replacement} explicitly." if replacement else ""
        raise ImageGenError(f"{model} is {status}: {detail}{suggestion}")
    if provider and provider not in meta.get("providers", []):
        allowed = ", ".join(meta.get("providers", []))
        raise ImageGenError(f"{model} is not supported with {provider}; supported providers: {allowed}.")


def validate_model_resolution(model: str, resolution: Optional[str]) -> None:
    if not resolution:
        return
    meta = MODEL_CATALOG.get(model)
    if not meta:
        return
    supported = tuple(meta.get("resolutions") or ())
    if resolution not in supported:
        allowed = ", ".join(supported) if supported else "provider-specific size/quality controls"
        raise ImageGenError(
            f"{model} does not support resolution {resolution}; supported: {allowed}."
        )


def normalize_aspect(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    match = ASPECT_PATTERN.match(text)
    if not match:
        raise ImageGenError(f"Unsupported aspect ratio: {raw}")
    if match.group("name"):
        alias = match.group("name").lower()
        if alias in ASPECT_ALIASES:
            return ASPECT_ALIASES[alias]
        raise ImageGenError(f"Unknown aspect alias: {raw}")
    width = float(match.group("w"))
    height = float(match.group("h"))
    if width <= 0 or height <= 0:
        raise ImageGenError("Aspect ratio values must be positive.")
    for candidate in SUPPORTED_ASPECTS:
        cw, ch = candidate.split(":")
        if abs(width / height - float(cw) / float(ch)) < 1e-6:
            return candidate
    # Nearest supported aspect.
    target = width / height
    best = min(
        SUPPORTED_ASPECTS,
        key=lambda item: abs(target - (float(item.split(":")[0]) / float(item.split(":")[1]))),
    )
    return best


def parse_size(size: str) -> Tuple[int, int]:
    width, height = size.lower().split("x", maxsplit=1)
    return int(width), int(height)


def pixel_size_for_aspect(aspect: str, resolution: Optional[str]) -> str:
    """Explicit WIDTHxHEIGHT so OpenAI-compatible hosts cannot default to 16:9."""
    long_edge = 2048 if (resolution or "1k") == "2k" else 1024
    width_n, height_n = (float(part) for part in aspect.split(":", maxsplit=1))
    if width_n >= height_n:
        width = long_edge
        height = max(16, int(round(long_edge * height_n / width_n / 16.0)) * 16)
    else:
        height = long_edge
        width = max(16, int(round(long_edge * width_n / height_n / 16.0)) * 16)
    return f"{width}x{height}"


def aspect_ratio_value(aspect: str) -> float:
    width_n, height_n = (float(part) for part in aspect.split(":", maxsplit=1))
    return width_n / height_n


def dimensions_match_aspect(width: int, height: int, aspect: str, tolerance: float = 0.04) -> bool:
    if width <= 0 or height <= 0:
        return False
    return abs((width / height) - aspect_ratio_value(aspect)) <= tolerance


def describe_dimensions(width: int, height: int) -> str:
    for candidate in SUPPORTED_ASPECTS:
        if dimensions_match_aspect(width, height, candidate):
            return candidate
    return f"{width}x{height}"


def read_image_dimensions(path: Path) -> Tuple[int, int]:
    data = path.read_bytes()
    if len(data) >= 24 and data.startswith(b"\x89PNG\r\n\x1a\n"):
        return struct.unpack(">II", data[16:24])
    if data[:2] == b"\xff\xd8":
        index = 2
        while index + 9 < len(data):
            if data[index] != 0xFF:
                index += 1
                continue
            marker = data[index + 1]
            if marker in {0xC0, 0xC1, 0xC2}:
                height, width = struct.unpack(">HH", data[index + 5 : index + 9])
                return width, height
            if marker == 0xD9:
                break
            if marker in {0xD8, 0x01} or 0xD0 <= marker <= 0xD7:
                index += 2
                continue
            if index + 4 > len(data):
                break
            length = struct.unpack(">H", data[index + 2 : index + 4])[0]
            index += 2 + length
    if len(data) >= 25 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            width = 1 + int.from_bytes(data[24:27], "little")
            height = 1 + int.from_bytes(data[27:30], "little")
            return width, height
        if chunk == b"VP8L" and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if chunk == b"VP8 " and len(data) >= 30:
            width = int.from_bytes(data[26:28], "little") & 0x3FFF
            height = int.from_bytes(data[28:30], "little") & 0x3FFF
            if width and height:
                return width, height
    raise ImageGenError(f"Could not read image dimensions from {path}")


def image_suffix_from_magic(path: Path) -> Optional[str]:
    try:
        head = path.read_bytes()[:16]
    except OSError:
        return None
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"\xff\xd8"):
        return ".jpg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(head) >= 12 and head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return ".webp"
    return None


def assert_saved_aspect(paths: Sequence[Path], *aspects: Optional[str]) -> None:
    accepted = [item for item in aspects if item]
    if not accepted:
        return
    for path in paths:
        width, height = read_image_dimensions(path)
        if any(dimensions_match_aspect(width, height, item) for item in accepted):
            continue
        actual = describe_dimensions(width, height)
        wanted = " or ".join(accepted)
        message = (
            f"Requested aspect {wanted} but {path.name} is {width}x{height} ({actual}). "
            "The backend ignored the ratio (many OpenAI-compatible hosts default to 16:9). "
            "Retry with --provider grok and no XAI_BASE_URL, or pass --size for an explicit canvas."
        )
        write_aspect_fail_receipt(path, message, wanted, f"{width}x{height}", actual)
        raise ImageGenError(message)


def aspect_from_size(size: str) -> str:
    width, height = parse_size(size)
    return normalize_aspect(f"{width}:{height}") or "1:1"


def nearest_codex_size(aspect: Optional[str], size: Optional[str]) -> str:
    if size and size != "auto":
        width, height = parse_size(size)
        aspect = normalize_aspect(f"{width}:{height}")
    aspect = aspect or "1:1"
    return CODEX_ASPECT_TO_SIZE.get(aspect, "1024x1024")


def map_grok_quality(quality: str, resolution: Optional[str]) -> Tuple[Optional[str], Optional[str], List[str]]:
    notes: List[str] = []
    grok_quality: Optional[str] = None
    grok_resolution = resolution
    if quality == "low":
        grok_quality = "low"
    elif quality in {"medium", "auto"}:
        grok_quality = "medium"
    elif quality == "high":
        grok_quality = "medium"
        if not grok_resolution:
            grok_resolution = "2k"
            notes.append("Mapped --quality high to Grok quality=medium and resolution=2k.")
        else:
            notes.append("Mapped --quality high to Grok quality=medium (maximum for grok-imagine-image-2.0).")
    if grok_resolution == "4k":
        raise ImageGenError("Grok Imagine supports resolution 1k or 2k, not 4k.")
    return grok_quality, grok_resolution, notes


def map_gemini_image_size(quality: str, resolution: Optional[str]) -> str:
    if resolution:
        return resolution.upper()
    return "2K" if quality == "high" else "1K"


def detect_harness() -> Optional[str]:
    if os.environ.get("GROK_AGENT") or os.environ.get("GROK_SESSION_ID") or os.environ.get("GROK_HOME"):
        return "grok"
    if os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_HOME"):
        return "codex"
    if (
        os.environ.get("ANTIGRAVITY")
        or os.environ.get("ANTIGRAVITY_PROJECT_ID")
        or os.environ.get("ANTIGRAVITY_LS_ADDRESS")
        or os.environ.get("AGY_BIN")
    ):
        return "antigravity"
    if os.environ.get("CURSOR_AGENT") or os.environ.get("CURSOR_CLI"):
        return "cursor"
    return None


def atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        try:
            tmp_path.chmod(0o600)
        except OSError:
            pass
        tmp_path.replace(path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def read_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ImageGenError(f"Missing file: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ImageGenError(f"Cannot parse {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ImageGenError(f"{path} must contain a JSON object.")
    return data


def pad_base64url(value: str) -> str:
    return value + "=" * (-len(value) % 4)


def decode_jwt_payload(token: str) -> Dict[str, Any]:
    parts = token.split(".")
    if len(parts) < 2:
        raise ImageGenError("Token is not a JWT.")
    try:
        payload = base64.urlsafe_b64decode(pad_base64url(parts[1]))
        data = json.loads(payload.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ImageGenError(f"Cannot decode JWT payload: {exc}") from exc
    if not isinstance(data, dict):
        raise ImageGenError("JWT payload is not an object.")
    return data


def jwt_expired(token: str, *, now: Optional[dt.datetime] = None) -> bool:
    payload = decode_jwt_payload(token)
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)):
        return False
    current = (now or utc_now()).timestamp()
    return current >= (float(exp) - TOKEN_EXPIRY_SKEW_SECONDS)


def iso_expired(value: str, *, now: Optional[dt.datetime] = None) -> bool:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        stamp = dt.datetime.fromisoformat(text)
    except ValueError:
        return True
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=dt.timezone.utc)
    current = now or utc_now()
    return current.timestamp() >= (stamp.timestamp() - TOKEN_EXPIRY_SKEW_SECONDS)


SECRET_QUERY_RE = re.compile(
    r"((?:[?&]|(?<![A-Za-z0-9_]))(?:key|api_key|access_token|token)=)[^&\s\"']+",
    re.IGNORECASE,
)
BEARER_RE = re.compile(r"(Bearer\s+)\S+", re.IGNORECASE)
USERINFO_RE = re.compile(r"(https?://)[^/\s]+@", re.IGNORECASE)
GOOG_HEADER_RE = re.compile(r"(x-goog-api-key\s*[:=]\s*)\S+", re.IGNORECASE)
GEMINI_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")
OPENAI_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{10,}\b")
XAI_KEY_RE = re.compile(r"\bxai-[A-Za-z0-9_-]{10,}\b")
JSON_SECRET_RE = re.compile(
    r'("(?:api[_-]?key|access[_-]?token|token|secret|key)"\s*[:=]\s*)"[^"]{4,}"',
    re.IGNORECASE,
)


def redact_secrets(text: str) -> str:
    """Strip keys from URLs, headers, and common vendor key shapes before they hit logs or disk."""
    out = SECRET_QUERY_RE.sub(r"\1***", str(text or ""))
    out = BEARER_RE.sub(r"\1***", out)
    out = USERINFO_RE.sub(r"\1***@", out)
    out = GOOG_HEADER_RE.sub(r"\1***", out)
    out = GEMINI_KEY_RE.sub("***", out)
    out = OPENAI_KEY_RE.sub("***", out)
    # Board 2026-08-23 P1-4: xAI bare keys and quoted JSON/ini assignments.
    out = XAI_KEY_RE.sub("***", out)
    out = JSON_SECRET_RE.sub(r'\1"***"', out)
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_request(
    url: str,
    *,
    method: str = "POST",
    headers: Optional[Dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: int = REQUEST_TIMEOUT,
    expect_json: bool = True,
    max_response_bytes: Optional[int] = None,
    allow_redirects: bool = True,
) -> Tuple[int, Any, Dict[str, str]]:
    request = urllib.request.Request(url=url, data=body, headers=headers or {}, method=method)
    try:
        open_request = urllib.request.urlopen if allow_redirects else urllib.request.build_opener(_NoRedirect()).open
        with open_request(request, timeout=timeout) as response:
            raw = response.read(max_response_bytes + 1) if max_response_bytes is not None else response.read()
            if max_response_bytes is not None and len(raw) > max_response_bytes:
                raise ImageGenError("HTTP response exceeds the local byte limit.")
            charset = response.headers.get_content_charset() or "utf-8"
            text = raw.decode(charset, errors="replace")
            header_map = {k.lower(): v for k, v in response.headers.items()}
            if not expect_json:
                return response.status, raw, header_map
            if not text.strip():
                return response.status, {}, header_map
            return response.status, json.loads(text), header_map
    except TimeoutError as exc:
        raise ImageGenError("Request timed out.") from exc
    except urllib.error.HTTPError as exc:
        raw_bytes = exc.read(max_response_bytes + 1) if max_response_bytes is not None else exc.read()
        if max_response_bytes is not None and len(raw_bytes) > max_response_bytes:
            raise ImageGenError(f"HTTP {exc.code}: response exceeds the local byte limit.") from exc
        raw = raw_bytes.decode("utf-8", errors="replace")
        raise ImageGenError(f"HTTP {exc.code}: {(raw.strip() or exc.reason)[:800]}") from exc
    except urllib.error.URLError as exc:
        raise ImageGenError(f"Network error: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        parsed = urllib.parse.urlparse(url)
        where = f"{parsed.scheme}://{parsed.netloc}{parsed.path}" if parsed.netloc else "request"
        raise ImageGenError(f"Non-JSON response from {where}: {exc}") from exc


def package_root() -> Path:
    return Path(__file__).resolve().parent.parent


def default_share_home() -> Path:
    override = os.environ.get("LOCAL_IMAGE_GEN_HOME", "").strip()
    if override:
        return Path(os.path.expanduser(override)).resolve()
    return (Path.home() / ".local" / "share" / "local-image-gen").resolve()


def install_source(root: Path) -> str:
    try:
        if root.resolve() == default_share_home():
            return "share"
    except OSError:
        pass
    return "checkout"


def repo_slug() -> str:
    slug = os.environ.get("LOCAL_IMAGE_GEN_REPO", DEFAULT_REPO_SLUG).strip() or DEFAULT_REPO_SLUG
    if not REPO_SLUG_RE.fullmatch(slug):
        raise ImageGenError("LOCAL_IMAGE_GEN_REPO must be owner/name.")
    return slug


def latest_version_url(slug: Optional[str] = None) -> str:
    return f"https://raw.githubusercontent.com/{slug or repo_slug()}/main/scripts/local_image_gen.py"


def strip_remote_userinfo(url: str) -> str:
    return USERINFO_RE.sub(r"\1", (url or "").strip()).rstrip("/")


def origin_is_official(url: str, slug: Optional[str] = None) -> bool:
    text = strip_remote_userinfo(url)
    escaped = re.escape(slug or repo_slug())
    return bool(
        re.fullmatch(
            rf"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/){escaped}(?:\.git)?",
            text,
            re.IGNORECASE,
        )
    )


def parse_published_version(text: str) -> Optional[str]:
    match = PUBLISHED_VERSION_RE.search(text or "")
    return match.group(1) if match else None


def installed_version(root: Path) -> str:
    script = root / "scripts" / "local_image_gen.py"
    try:
        text = script.read_text(encoding="utf-8")
    except OSError:
        return __version__
    return parse_published_version(text) or __version__


def version_tuple(text: str) -> Tuple[int, ...]:
    parts: List[int] = []
    for item in (text or "").split("."):
        if item.isdigit():
            parts.append(int(item))
        else:
            break
    return tuple(parts) or (0,)


def version_is_newer(remote: str, local: str) -> bool:
    return version_tuple(remote) > version_tuple(local)


def update_check_enabled() -> bool:
    flag = os.environ.get("LOCAL_IMAGE_GEN_SKIP_UPDATE_CHECK", "").strip().lower()
    return flag not in {"1", "true", "yes", "on"}


def fetch_latest_version() -> str:
    url = latest_version_url()
    status, raw, _headers = http_request(
        url,
        method="GET",
        timeout=UPDATE_CHECK_TIMEOUT,
        expect_json=False,
    )
    if status != 200:
        raise ImageGenError(f"Version check HTTP {status}.")
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    version = parse_published_version(text)
    if not version:
        raise ImageGenError("Remote script did not contain __version__.")
    return version


def git_run(root: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise ImageGenError("git is required for local-image-gen update.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ImageGenError("git timed out.") from exc


def git_output(root: Path, *args: str, timeout: int = 60) -> str:
    proc = git_run(root, *args, timeout=timeout)
    if proc.returncode != 0:
        err = redact_secrets((proc.stderr or proc.stdout or "git failed").strip())
        raise ImageGenError(err or "git failed")
    return proc.stdout


def inspect_install(root: Optional[Path] = None) -> Dict[str, Any]:
    resolved = (root or package_root()).resolve()
    git = (resolved / ".git").exists()
    dirty: Optional[bool] = None
    if git:
        try:
            dirty = bool(git_output(resolved, "status", "--porcelain", timeout=5).strip())
        except ImageGenError:
            dirty = None
    return {
        "version": installed_version(resolved),
        "latest": None,
        "update_available": None,
        "root": str(resolved),
        "source": install_source(resolved),
        "git": git,
        "dirty": dirty,
        "check_error": None,
    }


def attach_latest_version(info: Dict[str, Any]) -> Dict[str, Any]:
    try:
        latest = fetch_latest_version()
    except ImageGenError as exc:
        info["latest"] = None
        info["update_available"] = None
        info["check_error"] = str(exc)
        return info
    info["latest"] = latest
    info["update_available"] = version_is_newer(latest, str(info.get("version") or ""))
    info["check_error"] = None
    return info


def doctor_payload(loaded_files: Sequence[Path]) -> Dict[str, Any]:
    workspace = find_dyro_workspace()
    output_dir, detected = default_image_dir()
    output_store = None
    if detected is not None:
        name = dyro_workspace_name(detected) or detected.name
        output_store = str(generated_images_root(name))
    install = inspect_install()
    if update_check_enabled():
        attach_latest_version(install)
    else:
        install["check_error"] = "skipped"
    return {
        "success": True,
        "command": "doctor",
        "version": __version__,
        "identity": build_identity(package_root(), __version__),
        "cli": "local-image-gen",
        "harness": detect_harness(),
        "install": install,
        "dyro": {
            "optional": True,
            "cli": dyro_cli_version(),
            "workspace": str(workspace) if workspace else None,
            "workspace_name": dyro_workspace_name(workspace) if workspace else None,
            "output_dir": str(output_dir),
            "output_store": output_store,
        },
        "providers": list_provider_status(loaded_files),
    }


def _run_installer(root: Path, *, dry_run: bool) -> str:
    installer = root / "install.sh"
    if not installer.is_file():
        raise ImageGenError(f"missing {installer}")
    cmd = ["bash", str(installer)]
    if dry_run:
        cmd.append("--dry-run")
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=120,
        )
    except FileNotFoundError as exc:
        raise ImageGenError("bash is required for local-image-gen update.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ImageGenError("install.sh timed out.") from exc
    output = redact_secrets((proc.stdout or proc.stderr or "").strip())
    if proc.returncode != 0:
        raise ImageGenError(output or "install.sh failed")
    return output


def run_update(*, dry_run: bool = False) -> Dict[str, Any]:
    root = package_root()
    before = inspect_install(root)
    if update_check_enabled():
        attach_latest_version(before)
    if not before["git"]:
        raise ImageGenError(
            f"Not a git checkout: {root}. Re-run the official installer from "
            f"https://github.com/{DEFAULT_REPO_SLUG}"
        )
    if before["dirty"] is True:
        raise ImageGenError(
            f"Working tree is dirty: {root}. Commit or stash, or update "
            f"{default_share_home()} instead."
        )
    if before["dirty"] is not False:
        raise ImageGenError(
            f"Could not determine whether {root} is clean. Refusing to update."
        )
    origin = git_output(root, "remote", "get-url", "origin").strip()
    if not origin_is_official(origin):
        raise ImageGenError(
            f"origin is not github.com/{repo_slug()}. Refusing to update."
        )
    branch = git_output(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    if branch not in {"main", "master"}:
        raise ImageGenError(
            f"Refusing to update branch {branch!r}. Checkout main first."
        )
    pull_args = ["pull", "--ff-only", "origin", "main" if branch == "main" else branch]
    if dry_run:
        pull_args.append("--dry-run")
    pull = git_run(root, *pull_args, timeout=120)
    pull_out = redact_secrets((pull.stdout or pull.stderr or "").strip())
    if pull.returncode != 0:
        raise ImageGenError(pull_out or "git pull --ff-only failed")
    installer_out = _run_installer(root, dry_run=dry_run)
    after = inspect_install(root)
    after["latest"] = before.get("latest")
    latest = after.get("latest")
    if latest:
        after["update_available"] = version_is_newer(str(latest), str(after.get("version") or ""))
    after["check_error"] = before.get("check_error")
    return {
        "success": True,
        "command": "update",
        "dry_run": dry_run,
        "from": before["version"],
        "to": after["version"],
        "install": after,
        "steps": [
            {"step": "git pull --ff-only", "dry_run": dry_run, "output": pull_out},
            {"step": "install.sh", "dry_run": dry_run, "output": installer_out},
        ],
    }


def guess_mime(path: Path) -> str:
    return mimetypes.guess_type(str(path))[0] or "application/octet-stream"


def encode_data_url(path: Path) -> str:
    if not path.is_file():
        raise ImageGenError(f"Image not found: {path}")
    payload = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{guess_mime(path)};base64,{payload}"


def normalize_image_source(value: str) -> str:
    text = value.strip()
    if not text:
        raise ImageGenError("Empty image path.")
    lowered = text.lower()
    if lowered.startswith(("http://", "https://", "data:")):
        return text
    return encode_data_url(Path(os.path.expandvars(os.path.expanduser(text))))


def download_bytes(url: str) -> Tuple[bytes, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "local-image-gen/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            mime = response.headers.get_content_type() or "application/octet-stream"
            return response.read(), mime
    except urllib.error.HTTPError as exc:
        raise ImageGenError(f"Failed to download {url} (HTTP {exc.code}).") from exc
    except urllib.error.URLError as exc:
        raise ImageGenError(f"Failed to download {url}: {exc.reason}") from exc


def load_local_image_bytes(source: str) -> Tuple[bytes, str]:
    text = source.strip()
    if text.startswith("data:"):
        match = re.match(r"^data:(?P<mime>[^;,]+)?(?P<b64>;base64)?,(?P<data>.*)$", text, re.DOTALL)
        if not match:
            raise ImageGenError("Invalid data URL.")
        mime = match.group("mime") or "application/octet-stream"
        data = match.group("data")
        if match.group("b64"):
            return base64.b64decode(data), mime
        return urllib.parse.unquote_to_bytes(data), mime
    if text.lower().startswith(("http://", "https://")):
        return download_bytes(text)
    path = Path(os.path.expandvars(os.path.expanduser(text)))
    if not path.is_file():
        raise ImageGenError(f"Image not found: {path}")
    return path.read_bytes(), guess_mime(path)


def suffix_for_mime(mime: str) -> str:
    return {"image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(mime, ".png")


def materialize_image_file(source: str, directory: Path, index: int) -> Path:
    raw, mime = load_local_image_bytes(source)
    target = directory / f"input-{index}{suffix_for_mime(mime)}"
    target.write_bytes(raw)
    return target


def encode_multipart(
    fields: Dict[str, Any],
    file_fields: Sequence[Tuple[str, Path]],
) -> Tuple[str, bytes]:
    boundary = f"----local-image-gen-{uuid.uuid4().hex}"
    chunks: List[bytes] = []
    for name, value in fields.items():
        if value is None:
            continue
        chunks.extend(
            [
                f"--{boundary}\r\n".encode("utf-8"),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"),
                str(value).encode("utf-8"),
                b"\r\n",
            ]
        )
    for field_name, path in file_fields:
        filename = path.name
        content_type = guess_mime(path)
        chunks.extend(
            [
                f"--{boundary}\r\n".encode("utf-8"),
                (
                    f'Content-Disposition: form-data; name="{field_name}"; '
                    f'filename="{filename}"\r\n'
                ).encode("utf-8"),
                f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"),
                path.read_bytes(),
                b"\r\n",
            ]
        )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return boundary, b"".join(chunks)


def unique_output_path(path: Path, overwrite: bool) -> Path:
    if overwrite or not path.exists():
        return path
    for version in range(2, 10000):
        candidate = path.with_name(f"{path.stem}-v{version}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise ImageGenError(f"Could not allocate an output path for {path}")


def default_output_path(prompt: str, out_dir: Path, fmt: str) -> Path:
    digest = hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:12]
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = {".jpg": ".jpg", "jpeg": ".jpg", "jpg": ".jpg", "webp": ".webp"}.get(fmt, ".png")
    if fmt in {".jpg", "jpeg", "jpg"}:
        suffix = ".jpg"
    elif fmt == "webp":
        suffix = ".webp"
    else:
        suffix = ".png"
    return out_dir / f"{DEFAULT_OUTPUT_STEM}-{stamp}-{digest}{suffix}"


def find_dyro_workspace(start: Optional[Path] = None) -> Optional[Path]:
    """Return the nearest ancestor that contains dyro.toml, if any."""
    current = (start or Path.cwd()).expanduser()
    try:
        current = current.resolve()
    except OSError:
        return None
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if (candidate / DYRO_TOML_NAME).is_file():
            return candidate
    return None


def dyro_workspace_name(root: Path) -> Optional[str]:
    path = root / DYRO_TOML_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    in_workspace = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            in_workspace = line == "[workspace]"
            continue
        if not in_workspace:
            continue
        match = re.match(r'^name\s*=\s*"(.*)"\s*$', line)
        if match:
            return match.group(1)
    return None


def dyro_cli_version() -> Optional[str]:
    exe = shutil.which("dyro")
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "present"
    text = (proc.stdout or proc.stderr or "").strip().splitlines()
    return text[0] if text else "present"


def outputs_bucket_name(raw: str) -> str:
    slug = OUTPUTS_BUCKET_RE.sub("-", (raw or "").strip()).strip(".-")
    return slug or "default"


def default_outputs_home() -> Path:
    override = os.environ.get("LOCAL_IMAGE_GEN_OUTPUTS", "").strip()
    if override:
        return Path(os.path.expanduser(override)).resolve()
    return (Path.home() / OUTPUTS_HOME_NAME).resolve()


def _looks_like_outputs_store(path: Path) -> bool:
    if not path.is_dir() or path.is_symlink():
        return False
    return (path / "images").exists() or (path / ".index.json").is_file()


def _legacy_store_paths(bucket: str = "default") -> List[Path]:
    names: List[str] = []
    for raw in (bucket, "local-image-gen", "default"):
        name = outputs_bucket_name(raw)
        if name not in names:
            names.append(name)
    home = default_outputs_home()
    share_root = default_share_home() / GENERATED_IMAGES_NAME
    # With an explicit store override only the override's own nested buckets are
    # flattened; nothing outside the override is ever moved into it.
    include_share = not outputs_store_overridden()
    paths: List[Path] = []
    for name in names:
        if include_share:
            paths.append(share_root / name)
        nested = home / name
        if nested != home:
            paths.append(nested)
    return paths


def _migrate_legacy_generated_images(target: Path, bucket: str = "default") -> None:
    target.mkdir(parents=True, exist_ok=True)
    for legacy in _legacy_store_paths(bucket):
        try:
            if not legacy.exists() or legacy.resolve() == target.resolve():
                continue
        except OSError:
            continue
        if not _looks_like_outputs_store(legacy):
            continue
        _migrate_outputs_dir(legacy, target)
        _remove_empty_dir(legacy)
    _remove_empty_dir(default_share_home() / GENERATED_IMAGES_NAME)


def generated_images_root(bucket: str = "default") -> Path:
    target = default_outputs_home()
    _migrate_legacy_generated_images(target, bucket)
    return target


def _is_junk_name(name: str) -> bool:
    return name in {".DS_Store", "Thumbs.db"}


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    if path.is_dir():
        shutil.rmtree(path)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _files_identical(left: Path, right: Path) -> bool:
    """Byte-identical regular files. Never raises: unreadable pairs count as different."""
    try:
        if left.stat().st_size != right.stat().st_size:
            return False
        return _file_sha256(left) == _file_sha256(right)
    except OSError:
        return False


def _conflict_free_dest(dest: Path) -> Path:
    """A sibling name like ``name.from-legacy.png`` that keeps both copies alive."""
    stem = dest.stem or dest.name
    suffix = dest.suffix
    for number in range(1, 1000):
        tag = "from-legacy" if number == 1 else f"from-legacy-{number}"
        candidate = dest.with_name(f"{stem}.{tag}{suffix}")
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
    return dest.with_name(f"{dest.name}.from-legacy-{os.getpid()}")


def _migrate_outputs_dir(source: Path, target: Path) -> None:
    """Move legacy store contents into the target without ever losing data.

    Name conflicts are resolved by keeping both copies: identical files are
    deduplicated (source dropped only after a hash match), anything else is
    renamed into the target as ``<name>.from-legacy<...>``. The source entry
    is deleted only for exact duplicates or successful moves.
    """
    target.mkdir(parents=True, exist_ok=True)
    for child in list(source.iterdir()):
        if _is_junk_name(child.name):
            try:
                child.unlink()
            except OSError:
                pass
            continue
        dest = target / child.name
        if not dest.exists() and not dest.is_symlink():
            child.rename(dest)
            continue
        if child.is_dir() and not child.is_symlink() and dest.is_dir() and not dest.is_symlink():
            _migrate_outputs_dir(child, dest)
            _remove_empty_dir(child)
            continue
        if (
            child.is_file()
            and not child.is_symlink()
            and dest.is_file()
            and not dest.is_symlink()
            and _files_identical(child, dest)
        ):
            try:
                child.unlink()
                continue
            except OSError:
                pass
        try:
            child.rename(_conflict_free_dest(dest))
        except OSError:
            pass


def _remove_empty_dir(path: Path) -> bool:
    if not path.is_dir() or path.is_symlink():
        return False
    for child in list(path.iterdir()):
        if _is_junk_name(child.name):
            try:
                child.unlink()
            except OSError:
                return False
            continue
        return False
    try:
        path.rmdir()
        return True
    except OSError:
        return False


def ensure_outputs_link(link: Path, target: Path) -> Path:
    """Make project `outputs` a symlink to the user-level generated_images store.

    An existing link that already points at a live directory is respected as-is:
    tests, fixtures and environment overrides must never move a user's workspace
    link. Only a dangling link is repaired.
    """
    target = target.expanduser()
    target.mkdir(parents=True, exist_ok=True)
    (target / "images").mkdir(parents=True, exist_ok=True)
    link = link.expanduser()
    try:
        if link.is_symlink():
            if link.exists():
                return link
            link.unlink()
        elif link.is_dir():
            _migrate_outputs_dir(link, target)
            if not _remove_empty_dir(link):
                return target
        elif link.exists():
            return target
        link.symlink_to(target.resolve(), target_is_directory=True)
        return link
    except OSError:
        return target


def default_image_dir(explicit: Optional[Path] = None, start: Optional[Path] = None) -> Tuple[Path, Optional[Path]]:
    """Return (output_dir, dyro_workspace_or_none).

    Inside a Dyro workspace, files live in ``~/.local-image-gen/``
    and ``<workspace>/outputs`` is a symlink to that directory.
    """
    if explicit:
        return explicit.expanduser(), find_dyro_workspace(start)
    workspace = find_dyro_workspace(start)
    if workspace:
        name = dyro_workspace_name(workspace) or workspace.name
        store = generated_images_root(name)
        if outputs_store_overridden():
            # An explicit store override is a pure sink: use it as-is and never
            # create, migrate into, or re-point the workspace `outputs` link.
            return store / "images", workspace
        return workspace_outputs_dir(workspace, store) / "images", workspace
    return (start or Path(".")).expanduser(), None


def outputs_store_overridden() -> bool:
    return bool(os.environ.get("LOCAL_IMAGE_GEN_OUTPUTS", "").strip())


def workspace_outputs_dir(workspace: Path, store: Path) -> Path:
    """Return the outputs directory for a Dyro workspace without hijacking its link.

    ``<workspace>/outputs`` normally is a symlink to the user's store. When the
    link already points somewhere else that exists — another store, or this
    process runs with ``LOCAL_IMAGE_GEN_OUTPUTS`` / a different ``HOME`` — the
    link is left alone and this process writes to its own ``store`` directly.
    """
    link = workspace / DYRO_OUTPUTS_NAME
    try:
        if link.is_symlink() and link.exists() and link.resolve() != store.expanduser().resolve():
            store.expanduser().mkdir(parents=True, exist_ok=True)
            return store.expanduser()
    except OSError:
        return store.expanduser()
    return ensure_outputs_link(link, store)


def strip_env_value(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        return text[1:-1]
    if " #" in text:
        text = text.split(" #", maxsplit=1)[0].strip()
    return text


def parse_env_file(path: Path) -> Dict[str, str]:
    if not path.is_file():
        return {}
    values: Dict[str, str] = {}
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    pattern = re.compile(r"^(?:export\s+)?([A-Z][A-Z0-9_]+)\s*=\s*(.+?)\s*$")
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = pattern.match(line)
        if match:
            values[match.group(1)] = strip_env_value(match.group(2))
    return values


def env_search_files(explicit: Optional[Path]) -> List[Path]:
    files: List[Path] = []
    if explicit:
        files.append(explicit.expanduser())
    files.extend(
        [
            Path.cwd() / ".env",
            Path.home() / ".local-image-gen.env",
            Path.home() / ".config" / "local-image-gen.env",
        ]
    )
    return files


def lookup_env(name: str, loaded_files: Sequence[Path]) -> Optional[str]:
    value = os.environ.get(name)
    if value and value.strip():
        return value.strip()
    for path in loaded_files:
        parsed = parse_env_file(path)
        if parsed.get(name):
            return parsed[name]
    return None


def first_env(names: Sequence[str], loaded_files: Sequence[Path]) -> Optional[str]:
    for name in names:
        value = lookup_env(name, loaded_files)
        if value:
            return value
    return None


def normalize_api_base(url: str) -> str:
    value = url.strip().rstrip("/")
    if not value:
        raise ImageGenError("API base URL is empty.")
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ImageGenError(f"API base URL must be an absolute http(s) URL: {url}")
    return value


def resolve_api_base(
    provider: str,
    loaded_files: Sequence[Path],
    override: Optional[str] = None,
) -> Tuple[str, str]:
    """Return (base_url, source) for an API-key path.

    Defaults are official vendor hosts. Custom bases are explicit only.
    """
    if override and str(override).strip():
        return normalize_api_base(str(override)), "flag"
    for name in API_BASE_ENV_NAMES.get(provider, ()):
        value = lookup_env(name, loaded_files)
        if value:
            return normalize_api_base(value), name
    official = OFFICIAL_API_BASES.get(provider)
    if official:
        return official.rstrip("/"), "official"
    raise ImageGenError(f"{provider} does not have an API base.")


def optional_api_base(provider: str, loaded_files: Sequence[Path]) -> Tuple[Optional[str], Optional[str]]:
    try:
        base, source = resolve_api_base(provider, loaded_files)
        return base, source
    except ImageGenError:
        return None, None


def grok_auth_available() -> bool:
    return GROK_AUTH_PATH.is_file()


def codex_auth_available() -> bool:
    return CODEX_AUTH_PATH.is_file()


def find_agy() -> Optional[Path]:
    for candidate in (
        os.environ.get("ANTIGRAVITY_CLI"),
        os.environ.get("AGY_BIN"),
        shutil.which("agy"),
        str(Path.home() / ".local" / "bin" / "agy"),
        str(Path.home() / ".gemini" / "antigravity-cli" / "bin" / "agy"),
    ):
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None


def antigravity_auth_available() -> bool:
    if find_agy() is None:
        return False
    home = Path.home() / ".gemini" / "antigravity-cli"
    return (home / "settings.json").is_file() or (home / "cache" / "onboarding.json").is_file()


def find_cursor_agent() -> Optional[Path]:
    for candidate in (
        os.environ.get("CURSOR_AGENT"),
        os.environ.get("CURSOR_CLI"),
        shutil.which("cursor-agent"),
        str(Path.home() / ".local" / "bin" / "cursor-agent"),
    ):
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None


def cursor_auth_available() -> bool:
    if find_cursor_agent() is None:
        return False
    config = Path.home() / ".cursor" / "cli-config.json"
    if not config.is_file():
        return False
    try:
        data = read_json(config)
    except ImageGenError:
        return False
    auth = data.get("authInfo")
    if not isinstance(auth, dict):
        return False
    return bool(auth.get("email") or auth.get("userId") or auth.get("authId"))


def to_agy_image_model(model: str) -> str:
    mapping = {
        "gemini-3.1-flash-image-preview": "gemini-3.1-flash-image",
        "gemini-3-pro-image-preview": "gemini-3-pro-image",
        "gemini-2.5-flash-image": "gemini-2.5-flash-image-preview",
        "gemini-3.1-flash-lite-image-preview": "gemini-3.1-flash-lite-image",
    }
    return mapping.get(model, model)


def build_agy_worker_prompt(
    prompt: str,
    model: str,
    aspect: Optional[str],
    image_size: str,
    images: Sequence[str],
    output: Path,
) -> str:
    image_name = output.stem
    lines = [
        "You are a non-interactive image worker.",
        "Call the generate_image tool exactly once.",
        "Do not write code, search the web, edit files, or create extra documents.",
        f"generate_image.prompt: {prompt}",
        f"generate_image.model_name: {to_agy_image_model(model)}",
        f"generate_image.image_name: {image_name}",
        f"generate_image.aspect_ratio: {aspect or '1:1'}",
        f"Save the generated file to this exact path: {output.resolve()}",
        f"Prefer {image_size} output when the tool allows a resolution choice.",
    ]
    if images:
        abs_images = []
        for item in images:
            if item.lower().startswith(("http://", "https://", "data:")):
                abs_images.append(item)
            else:
                abs_images.append(str(Path(os.path.expandvars(os.path.expanduser(item))).resolve()))
        lines.append("generate_image.image_paths: " + json.dumps(abs_images, ensure_ascii=False))
    lines.append('When finished, print only this JSON: {"success": true, "image": "/absolute/path.png"}')
    return "\n".join(lines)


def build_agy_command(agy: Path, worker_prompt: str) -> List[str]:
    return [
        str(agy),
        "--disable-slash-commands",
        "--output-format",
        "json",
        "--print-timeout",
        "5m0s",
        "--print",
        worker_prompt,
    ]


def extract_image_paths(payload: Any) -> List[Path]:
    found: List[Path] = []

    def consider(value: str) -> None:
        text = value.strip().strip('"').strip("'")
        if not text or len(text) < 4:
            return
        lowered = text.lower()
        if not any(lowered.endswith(suffix) or suffix in lowered for suffix in (".png", ".jpg", ".jpeg", ".webp", ".gif")):
            return
        if lowered.startswith(("http://", "https://", "data:")):
            return
        path = Path(os.path.expandvars(os.path.expanduser(text.split()[0].strip(",;"))))
        if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
            found.append(path)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in {"image", "file_path", "filePath", "path", "generated_image", "generatedImage", "image_path", "imagePath"} and isinstance(value, str):
                    consider(value)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str):
            for match in re.findall(r"(?:~|/|\./)[^\s\"']+\.(?:png|jpg|jpeg|webp|gif)", node, re.IGNORECASE):
                consider(match)

    walk(payload)
    return found


def harvest_new_images(directory: Path, since: float) -> List[Path]:
    if not directory.is_dir():
        return []
    hits: List[Path] = []
    for path in directory.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
            continue
        try:
            if path.stat().st_mtime + 0.05 >= since:
                hits.append(path)
        except OSError:
            continue
    hits.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    return hits


def copy_to_output(source: Path, output: Path, overwrite: bool) -> Path:
    if not source.is_file():
        raise ImageGenError(f"Reported image does not exist: {source}")
    detected_suffix = image_suffix_from_magic(source)
    requested = output.with_suffix(detected_suffix) if detected_suffix else output
    target = unique_output_path(requested, overwrite)
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.resolve() != target.resolve():
        source_was_requested_path = source.resolve() == output.resolve()
        shutil.copy2(source, target)
        if source_was_requested_path and source.suffix.lower() != target.suffix.lower():
            source.unlink()
        return target
    return source


def run_antigravity(
    prompt: str,
    model: str,
    aspect: Optional[str],
    image_size: str,
    images: Sequence[str],
    output: Path,
    overwrite: bool,
    dry_run: bool,
) -> Dict[str, Any]:
    agy = find_agy()
    if agy is None and not dry_run:
        raise ImageGenError("Antigravity CLI (`agy`) was not found. Install it or set AGY_BIN.")
    worker_prompt = build_agy_worker_prompt(prompt, model, aspect, image_size, images, output)
    command = build_agy_command(agy or Path("agy"), worker_prompt)
    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "provider": "antigravity",
            "auth": "subscription",
            **model_identity(model),
            "endpoint": "agy --print generate_image",
            "command": command[:-1] + ["<prompt>"],
            "request": {
                "model_name": to_agy_image_model(model),
                "aspect_ratio": aspect or "1:1",
                "image_size": image_size,
                "image_count": len(images),
                "output": str(output),
            },
            "output": str(output),
        }
    if not antigravity_auth_available():
        raise ImageGenError("Antigravity CLI is not logged in. Open `agy` and complete Google login.")

    started = time.time()
    try:
        completed = subprocess.run(
            command,
            cwd=str(output.parent.resolve()),
            capture_output=True,
            text=True,
            timeout=REQUEST_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ImageGenError("Antigravity CLI timed out while generating the image.") from exc
    except OSError as exc:
        raise ImageGenError(f"Failed to start Antigravity CLI: {exc}") from exc

    combined = (completed.stdout or "") + "\n" + (completed.stderr or "")
    candidates: List[Path] = []
    try:
        parsed = json.loads(completed.stdout) if completed.stdout and completed.stdout.strip().startswith("{") else None
    except json.JSONDecodeError:
        parsed = None
    if parsed is not None:
        candidates.extend(extract_image_paths(parsed))
    candidates.extend(extract_image_paths(combined))
    if output.is_file() and output.stat().st_mtime + 0.05 >= started:
        candidates.insert(0, output)
    candidates.extend(harvest_new_images(output.parent, started))

    existing = [path.expanduser() for path in candidates if path.expanduser().is_file()]
    if not existing:
        details = combined.strip()[-1200:]
        raise ImageGenError(
            "Antigravity CLI finished without a saved image. "
            "Open `agy` and confirm generate_image is available. "
            f"Exit {completed.returncode}. {details}"
        )
    saved = copy_to_output(existing[0], output, overwrite)
    assert_saved_aspect([saved], aspect)
    return {
        "success": True,
        "provider": "antigravity",
        "auth": "subscription",
        **model_identity(model),
        "image": str(saved),
        "images": [str(saved)],
        "aspect_ratio": aspect,
        "resolution": image_size.lower(),
    }


def resolve_local_image_sources(images: Sequence[str]) -> List[str]:
    resolved: List[str] = []
    for item in images:
        if item.lower().startswith(("http://", "https://", "data:")):
            resolved.append(item)
        else:
            resolved.append(str(Path(os.path.expandvars(os.path.expanduser(item))).resolve()))
    return resolved


def build_cursor_worker_prompt(
    prompt: str,
    aspect: Optional[str],
    image_size: str,
    images: Sequence[str],
    output: Path,
) -> str:
    lines = [
        "You are a non-interactive image worker.",
        "Call the GenerateImage / cursor/generate_image tool exactly once.",
        "Do not write code, search the web, or create extra documents.",
        f"GenerateImage.description: {prompt}",
        f"GenerateImage.file_path: {output.resolve()}",
        f"GenerateImage.aspect_ratio: {aspect or '1:1'}",
        f"Prefer {image_size} if the tool exposes a resolution or quality choice.",
        "Cursor's built-in image backend is Google Nano Banana Pro.",
    ]
    refs = resolve_local_image_sources(images)
    if refs:
        lines.append("GenerateImage.reference_image_paths: " + json.dumps(refs, ensure_ascii=False))
    lines.append('When finished, print only this JSON: {"success": true, "image": "/absolute/path.png"}')
    return "\n".join(lines)


def build_cursor_command(binary: Path, worker_prompt: str, workspace: Path) -> List[str]:
    return [
        str(binary),
        "--print",
        "--output-format",
        "json",
        "--workspace",
        str(workspace),
        worker_prompt,
    ]


def collect_cli_image_candidates(stdout: str, stderr: str, output: Path, started: float) -> List[Path]:
    combined = (stdout or "") + "\n" + (stderr or "")
    candidates: List[Path] = []
    try:
        parsed = json.loads(stdout) if stdout and stdout.strip().startswith("{") else None
    except json.JSONDecodeError:
        parsed = None
    if parsed is not None:
        candidates.extend(extract_image_paths(parsed))
    candidates.extend(extract_image_paths(combined))
    if output.is_file() and output.stat().st_mtime + 0.05 >= started:
        candidates.insert(0, output)
    candidates.extend(harvest_new_images(output.parent, started))
    return [path.expanduser() for path in candidates if path.expanduser().is_file()]


def run_cursor(
    prompt: str,
    model: str,
    aspect: Optional[str],
    image_size: str,
    images: Sequence[str],
    output: Path,
    overwrite: bool,
    dry_run: bool,
) -> Dict[str, Any]:
    binary = find_cursor_agent()
    if binary is None and not dry_run:
        raise ImageGenError("Cursor CLI (`cursor-agent`) was not found. Install it or set CURSOR_AGENT.")
    worker_prompt = build_cursor_worker_prompt(prompt, aspect, image_size, images, output)
    command = build_cursor_command(binary or Path("cursor-agent"), worker_prompt, output.parent.resolve())
    notes = [
        "Cursor agent model/quality requests are best-effort. The actual image model is unknown without provider response evidence."
    ]
    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "provider": "cursor",
            "auth": "subscription",
            **model_identity(model),
            "endpoint": "cursor-agent --print GenerateImage",
            "command": command[:-1] + ["<prompt>"],
            "request": {
                "aspect_ratio": aspect or "1:1",
                "image_size": image_size,
                "image_count": len(images),
                "output": str(output),
                "requested_model": model,
            },
            "notes": notes,
            "output": str(output),
        }
    if not cursor_auth_available():
        raise ImageGenError("Cursor CLI is not logged in. Run: cursor-agent login")

    started = time.time()
    try:
        completed = subprocess.run(
            command,
            cwd=str(output.parent.resolve()),
            capture_output=True,
            text=True,
            timeout=REQUEST_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ImageGenError("Cursor CLI timed out while generating the image.") from exc
    except OSError as exc:
        raise ImageGenError(f"Failed to start Cursor CLI: {exc}") from exc

    existing = collect_cli_image_candidates(completed.stdout or "", completed.stderr or "", output, started)
    if not existing:
        details = ((completed.stdout or "") + "\n" + (completed.stderr or "")).strip()[-1200:]
        raise ImageGenError(
            "Cursor CLI finished without a saved image. "
            "Confirm GenerateImage is enabled for this account. "
            f"Exit {completed.returncode}. {details}"
        )
    saved = copy_to_output(existing[0], output, overwrite)
    assert_saved_aspect([saved], aspect)
    return {
        "success": True,
        "provider": "cursor",
        "auth": "subscription",
        **model_identity(model),
        "image": str(saved),
        "images": [str(saved)],
        "aspect_ratio": aspect,
        "resolution": image_size.lower(),
        "notes": notes,
    }


def load_grok_entry(auth_data: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], str, Dict[str, Any]]:
    data = auth_data if auth_data is not None else read_json(GROK_AUTH_PATH)
    if "key" in data and "refresh_token" in data:
        return data, "root", data
    for key, value in data.items():
        if isinstance(value, dict) and (value.get("key") or value.get("refresh_token")):
            return data, str(key), value
    raise ImageGenError(f"{GROK_AUTH_PATH} does not contain a Grok login entry. Run: grok login")


def grok_access_token(entry: Dict[str, Any]) -> str:
    token = entry.get("key") or entry.get("access_token")
    if not isinstance(token, str) or not token.strip():
        raise ImageGenError("Grok auth.json is missing an access token. Run: grok login")
    return token.strip()


def grok_needs_refresh(entry: Dict[str, Any]) -> bool:
    expires_at = entry.get("expires_at")
    token = entry.get("key") or entry.get("access_token")
    if isinstance(expires_at, str) and expires_at.strip():
        return iso_expired(expires_at)
    if isinstance(token, str) and token.count(".") == 2:
        try:
            return jwt_expired(token)
        except ImageGenError:
            return True
    return True


def refresh_grok_auth() -> Tuple[str, str]:
    data, entry_key, entry = load_grok_entry()
    if not grok_needs_refresh(entry):
        return grok_access_token(entry), "subscription"
    refresh_token = entry.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise ImageGenError("Grok access token expired and no refresh_token is stored. Run: grok login")
    client_id = entry.get("oidc_client_id") or GROK_DEFAULT_CLIENT_ID
    form = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
    ).encode("utf-8")
    try:
        _, payload, _ = http_request(
            GROK_REFRESH_ENDPOINT,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            body=form,
        )
    except ImageGenError as exc:
        raise ImageGenError("Failed to refresh Grok login. Run: grok login") from exc
    if not isinstance(payload, dict):
        raise ImageGenError("Grok token endpoint returned a non-object.")
    access = payload.get("access_token")
    if not isinstance(access, str) or not access:
        raise ImageGenError("Grok token refresh did not return access_token. Run: grok login")
    updated = dict(entry)
    updated["key"] = access
    if payload.get("refresh_token"):
        updated["refresh_token"] = payload["refresh_token"]
    expires_in = payload.get("expires_in")
    if isinstance(expires_in, (int, float)):
        updated["expires_at"] = (utc_now() + dt.timedelta(seconds=float(expires_in))).isoformat().replace("+00:00", "Z")
    if entry_key == "root":
        new_data = updated
    else:
        new_data = dict(data)
        new_data[entry_key] = updated
    atomic_write_json(GROK_AUTH_PATH, new_data)
    return access, "subscription"


def refresh_codex_auth() -> Tuple[str, str, str]:
    if not CODEX_AUTH_PATH.is_file():
        raise ImageGenError(f"Missing {CODEX_AUTH_PATH}. Run: codex auth login")
    auth_data = read_json(CODEX_AUTH_PATH)
    tokens = dict(auth_data.get("tokens") or {})
    access = tokens.get("access_token")
    if not isinstance(access, str) or not access:
        raise ImageGenError("Codex auth.json is missing tokens.access_token. Run: codex auth login")
    try:
        expired = jwt_expired(access)
    except ImageGenError:
        expired = True
    if expired:
        refresh_token = tokens.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise ImageGenError("Codex access token expired. Run: codex auth login")
        form = urllib.parse.urlencode(
            {
                "client_id": CODEX_REFRESH_CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            }
        ).encode("utf-8")
        try:
            _, payload, _ = http_request(
                CODEX_REFRESH_ENDPOINT,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                    "User-Agent": "codex_cli_rs/0.0.0 (local-image-gen)",
                },
                body=form,
            )
        except ImageGenError as exc:
            raise ImageGenError("Failed to refresh Codex login. Run: codex auth login") from exc
        if not isinstance(payload, dict):
            raise ImageGenError("Codex token endpoint returned a non-object.")
        updated = dict(tokens)
        for key in ("access_token", "refresh_token", "id_token"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                updated[key] = value
        auth_data = dict(auth_data)
        auth_data["tokens"] = updated
        auth_data["last_refresh"] = utc_now_iso()
        atomic_write_json(CODEX_AUTH_PATH, auth_data)
        tokens = updated
        access = tokens["access_token"]
    payload = decode_jwt_payload(str(access))
    openai_auth = payload.get("https://api.openai.com/auth")
    account_id = None
    if isinstance(openai_auth, dict):
        account_id = openai_auth.get("chatgpt_account_id")
    account_id = account_id or payload.get("chatgpt_account_id") or payload.get("account_id") or tokens.get("account_id")
    if not account_id:
        raise ImageGenError("Cannot extract ChatGPT-Account-ID from Codex login.")
    return str(access), str(account_id), "subscription"


def extract_image_candidates(event_payload: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    finals: List[str] = []
    partials: List[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "image_generation_call" and isinstance(node.get("result"), str) and node["result"].strip():
                finals.append(node["result"].strip())
            partial = node.get("partial_image_b64")
            if isinstance(partial, str) and partial.strip():
                partials.append(partial.strip())
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(event_payload)
    return finals, partials


class _CodexImageData(str):
    def __new__(cls, value: str, model_reported: Optional[str] = None):
        instance = super().__new__(cls, value)
        instance.model_reported = model_reported
        return instance


def stream_codex_image(access_token: str, account_id: str, request_body: Dict[str, Any]) -> str:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": "codex_cli_rs/0.0.0",
        "originator": "codex_cli_rs",
        "ChatGPT-Account-ID": account_id,
    }
    request = urllib.request.Request(
        url=CODEX_RESPONSES_ENDPOINT,
        data=json.dumps(request_body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    finals: List[str] = []
    partials: List[str] = []
    event_lines: List[str] = []
    reported_models: List[Optional[str]] = []

    def consume(lines: Iterable[str]) -> Optional[bool]:
        data_parts = [item[5:].lstrip() for item in lines if item.startswith("data:")]
        if not data_parts:
            return None
        payload_text = "\n".join(data_parts).strip()
        if not payload_text:
            return None
        if payload_text == "[DONE]":
            return True
        try:
            payload = json.loads(payload_text)
        except json.JSONDecodeError:
            return None
        def image_models(node: Any) -> None:
            if isinstance(node, dict):
                reported = node.get("model")
                if node.get("type") == "image_generation_call" and isinstance(node.get("result"), str) and node["result"].strip():
                    reported_models.append(reported if isinstance(reported, str) and reported.strip() else None)
                for value in node.values():
                    image_models(value)
            elif isinstance(node, list):
                for value in node:
                    image_models(value)
        image_models(payload)
        more_finals, more_partials = extract_image_candidates(payload)
        finals.extend(more_finals)
        partials.extend(more_partials)
        return None

    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            while True:
                raw_line = response.readline()
                if not raw_line:
                    if event_lines:
                        consume(event_lines)
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line == "":
                    done = consume(event_lines)
                    event_lines = []
                    if done:
                        break
                    continue
                if line.startswith(":"):
                    continue
                event_lines.append(line)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace").strip()
        if exc.code == 401:
            raise ImageGenError("Codex returned 401. Run: codex auth login") from exc
        if exc.code == 403:
            raise ImageGenError(
                "Codex returned 403. Check User-Agent, originator, and ChatGPT-Account-ID; this is usually not a prompt issue."
            ) from exc
        raise ImageGenError(f"Codex Responses API failed (HTTP {exc.code}): {body or exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise ImageGenError(f"Cannot reach Codex Responses API: {exc.reason}") from exc

    if finals:
        return _CodexImageData(finals[-1], reported_models[-1] if reported_models else None)
    if partials:
        return _CodexImageData(partials[-1])
    raise ImageGenError("Codex SSE stream ended without image data.")


def build_codex_request(prompt: str, model: str, size: str, quality: str, images: Sequence[str]) -> Dict[str, Any]:
    content: List[Dict[str, Any]] = [{"type": "input_text", "text": prompt}]
    for source in images:
        content.append({"type": "input_image", "image_url": normalize_image_source(source)})
    tool_quality = "medium" if quality == "auto" else quality
    return {
        "model": CODEX_RESPONSE_MODEL,
        "store": False,
        "instructions": (
            "You are an assistant that must fulfill image generation and image editing "
            "requests by using the image_generation tool when provided."
        ),
        "input": [{"type": "message", "role": "user", "content": content}],
        "tools": [
            {
                "type": "image_generation",
                "model": model,
                "size": size,
                "quality": tool_quality,
                "output_format": "png",
                "background": "opaque",
                "partial_images": 1,
            }
        ],
        "tool_choice": {
            "type": "allowed_tools",
            "mode": "required",
            "tools": [{"type": "image_generation"}],
        },
        "stream": True,
    }


def save_b64_image(image_b64: str, output: Path) -> Path:
    try:
        payload = base64.b64decode(image_b64, validate=False)
    except binascii.Error as exc:
        raise ImageGenError(f"Returned image was not valid base64: {exc}") from exc
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(payload)
    return output


def save_url_image(url: str, output: Path) -> Path:
    request = urllib.request.Request(url, headers={"User-Agent": "local-image-gen/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            payload = response.read()
    except urllib.error.HTTPError as exc:
        raise ImageGenError(f"Failed to download image URL (HTTP {exc.code}).") from exc
    except urllib.error.URLError as exc:
        raise ImageGenError(f"Failed to download image URL: {exc.reason}") from exc
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(payload)
    return output


def save_openai_image_items(items: Sequence[Dict[str, Any]], output: Path, overwrite: bool) -> List[Path]:
    saved: List[Path] = []
    for index, item in enumerate(items):
        target = output if len(items) == 1 else output.with_name(f"{output.stem}-{index + 1}{output.suffix}")
        target = unique_output_path(target, overwrite)
        b64 = item.get("b64_json")
        url = item.get("url")
        if isinstance(b64, str) and b64:
            save_b64_image(b64, target)
        elif isinstance(url, str) and url:
            save_url_image(url, target)
        else:
            raise ImageGenError("Image result did not contain b64_json or url.")
        saved.append(target)
    return saved


def grok_image_payload(
    prompt: str,
    model: str,
    aspect: Optional[str],
    quality: Optional[str],
    resolution: Optional[str],
    n: int,
    images: Sequence[str],
    base_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the xAI /images/generations body.

    The official Imagine API takes ``aspect_ratio`` and rejects a pixel
    ``size`` (HTTP 400). Custom OpenAI-compatible bases may ignore the ratio
    and default to 16:9, so only those get an explicit pixel ``size``.
    """
    payload: Dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "n": n,
        "response_format": "b64_json",
    }
    if aspect:
        payload["aspect_ratio"] = aspect
        if base_url and base_url.rstrip("/") != GROK_API_BASE:
            payload["size"] = pixel_size_for_aspect(aspect, resolution)
    if quality and model == "grok-imagine-image-2.0":
        payload["quality"] = quality
    if resolution:
        payload["resolution"] = resolution
    if images:
        encoded = [normalize_image_source(item) for item in images]
        # Imagine rejects sending both `image` and `images`.
        if len(encoded) == 1:
            payload["image"] = {"url": encoded[0], "type": "image_url"}
        else:
            payload["images"] = [{"url": item, "type": "image_url"} for item in encoded]
    return payload


def model_identity(requested: str, response: Any = None, *, response_key: str = "model") -> Dict[str, Any]:
    reported = response.get(response_key) if isinstance(response, dict) else None
    if not isinstance(reported, str) or not reported.strip():
        reported = None
    return {"model": requested, "model_semantics": "requested_legacy", "model_requested": requested,
            "model_reported": reported, "model_evidence": "provider_response" if reported else "unknown"}


def run_grok(
    prompt: str,
    model: str,
    aspect: Optional[str],
    quality: Optional[str],
    resolution: Optional[str],
    n: int,
    images: Sequence[str],
    token: str,
    auth_mode: str,
    output: Path,
    overwrite: bool,
    dry_run: bool,
    base_url: Optional[str] = None,
) -> Dict[str, Any]:
    payload = grok_image_payload(prompt, model, aspect, quality, resolution, n, images, base_url)
    endpoint = f"{(base_url or GROK_API_BASE).rstrip('/')}/{'images/edits' if images else 'images/generations'}"
    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "provider": "grok",
            "auth": auth_mode,
            **model_identity(model),
            "endpoint": endpoint,
            "request": {k: v for k, v in payload.items() if k not in {"image", "images"}},
            "images": list(images),
            "output": str(output),
        }
    _, body, _ = http_request(
        endpoint,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        body=json.dumps(payload).encode("utf-8"),
    )
    if not isinstance(body, dict):
        raise ImageGenError("Grok image API returned a non-object.")
    data = body.get("data")
    if not isinstance(data, list) or not data:
        raise ImageGenError(f"Grok image API returned no image data: {json.dumps(body)[:800]}")
    saved = save_openai_image_items([item for item in data if isinstance(item, dict)], output, overwrite)
    assert_saved_aspect(saved, aspect)
    return {
        "success": True,
        "provider": "grok",
        "auth": auth_mode,
        **model_identity(model, body),
        "image": str(saved[0]),
        "images": [str(path) for path in saved],
        "aspect_ratio": aspect,
        "size": payload.get("size"),
        "quality": quality,
        "resolution": resolution,
    }


def run_codex(
    prompt: str,
    model: str,
    size: str,
    quality: str,
    images: Sequence[str],
    output: Path,
    overwrite: bool,
    dry_run: bool,
    requested_aspect: Optional[str] = None,
) -> Dict[str, Any]:
    if canonical_model(model) == codex_images.MODEL_SELECTOR:
        return run_codex_native(prompt, size, quality, images, output, overwrite, dry_run, requested_aspect)
    request_body = build_codex_request(prompt, model, size, quality, images)
    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "provider": "codex",
            "auth": "subscription",
            **model_identity(model),
            "endpoint": CODEX_RESPONSES_ENDPOINT,
            "experimental": True,
            "request": {
                "response_model": CODEX_RESPONSE_MODEL,
                "size": size,
                "quality": quality,
                "image_count": len(images),
            },
            "output": str(output),
        }
    access, account_id, auth_mode = refresh_codex_auth()
    image_b64 = stream_codex_image(access, account_id, request_body)
    codex_response = {"model": getattr(image_b64, "model_reported", None)}
    saved = unique_output_path(output, overwrite)
    save_b64_image(image_b64, saved)
    write_job_receipt(
        {
            "success": True,
            "provider": "codex",
            "auth": auth_mode,
            "experimental": True,
            **model_identity(model, codex_response),
            "image": str(saved),
            "images": [str(saved)],
            "aspect_ratio": requested_aspect,
            "size": size,
            "quality": quality,
            "prompt": {"original": prompt, "used": prompt},
        }
    )
    mapped = aspect_from_size(size) if size and size != "auto" else None
    assert_saved_aspect([saved], requested_aspect, mapped)
    return {
        "success": True,
        "provider": "codex",
        "auth": auth_mode,
        "experimental": True,
        **model_identity(model, codex_response),
        "image": str(saved),
        "images": [str(saved)],
        "size": size,
        "quality": quality,
    }


def run_codex_native(
    prompt: str,
    size: str,
    quality: str,
    images: Sequence[str],
    output: Path,
    overwrite: bool,
    dry_run: bool,
    requested_aspect: Optional[str] = None,
) -> Dict[str, Any]:
    """Call the fixed OAuth Images endpoint using the provider's default model."""
    if len(images) > codex_images.MAX_REFERENCE_IMAGES:
        raise ImageGenError("Codex Images accepts at most 5 reference images.")
    endpoint = f"{codex_images.BASE_URL}/images/{'edits' if images else 'generations'}"
    identity = {
        "model_selection": "provider_default", "model_wire": codex_images.WIRE_MODEL,
        "model_display_name": MODEL_CATALOG.get(codex_images.MODEL_SELECTOR, {}).get("display_name"),
        "model_transport": "codex_images", "image_family": codex_images.IMAGE_FAMILY,
        "image_family_evidence": "official_announcement", "real_generation_verified": False,
    }
    if dry_run:
        return {
            "success": True, "dry_run": True, "provider": "codex", "auth": "subscription",
            **model_identity(codex_images.MODEL_SELECTOR), **identity,
            "endpoint": endpoint, "experimental": True,
            "selection_mode": "provider_default", "wire_model": codex_images.WIRE_MODEL,
            "request": codex_images.build_request(prompt, size, quality, []),
            "image_count": len(images), "reference_data_omitted": bool(images),
            "output": str(output),
        }
    # Resolve login before reading any explicit reference or making its HTTP GET.
    access, account_id, auth_mode = refresh_codex_auth()
    references = []
    reference_bytes = 0
    for source in images:
        reference = load_interactions_reference(
            source, codex_images.MAX_IMAGE_BYTES - reference_bytes, route_label="Codex Images",
        )
        references.append(reference)
        reference_bytes += len(reference[0])
    try:
        body = codex_images.build_request(prompt, size, quality, references)
    except codex_images.CodexImagesError as exc:
        raise ImageGenError(str(exc)) from exc
    try:
        _, payload, response_headers = http_request(
            endpoint,
            headers={
                "Authorization": f"Bearer {access}", "ChatGPT-Account-ID": account_id,
                "Content-Type": "application/json", "Accept": "application/json",
                "originator": "codex_cli_rs", "User-Agent": "codex_cli_rs/0.0.0",
                "x-codex-image-turn-id": str(uuid.uuid4()),
            },
            body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            max_response_bytes=codex_images.MAX_RESPONSE_BYTES, allow_redirects=False,
        )
    except (OSError, http.client.HTTPException) as exc:
        raise ImageGenError(f"Cannot read Codex Images response: {exc}") from exc
    try:
        data, details, reported = codex_images.parse_response(payload)
    except codex_images.CodexImagesError as exc:
        raise ImageGenError(str(exc)) from exc
    allowed_aspects = [value for value in (requested_aspect, aspect_from_size(size) if size != "auto" else None) if value]
    if allowed_aspects and not any(dimensions_match_aspect(details["actual_width"], details["actual_height"], aspect) for aspect in allowed_aspects):
        raise ImageGenError(
            f"Codex Images returned {details['actual_width']}x{details['actual_height']} "
            f"instead of requested aspect {' or '.join(allowed_aspects)}; the image was not saved."
        )
    saved, save_notes = save_interactions_image(data, output, overwrite, details["suffix"], route_label="Codex Images")
    return {
        "success": True, "provider": "codex", "auth": auth_mode, "experimental": True,
        **model_identity(codex_images.MODEL_SELECTOR, {"model": reported}), **identity,
        "endpoint": endpoint, "image_request_id": response_headers.get("x-codex-imagegen-request-id"),
        "image": str(saved), "images": [str(saved)], "aspect_ratio": requested_aspect,
        "size": size, "quality": quality,
        "actual_width": details["actual_width"], "actual_height": details["actual_height"],
        "actual_mime": details["actual_mime"], "validation_level": "bounded_headers_and_container",
        "notes": save_notes,
    }


def gemini_parts(prompt: str, images: Sequence[str]) -> List[Dict[str, Any]]:
    parts: List[Dict[str, Any]] = [{"text": prompt}]
    for source in images:
        raw, mime = load_local_image_bytes(source)
        parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(raw).decode("ascii")}})
    return parts


def extract_gemini_images(payload: Any) -> List[Tuple[str, str]]:
    found: List[Tuple[str, str]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("thought") is True:
                return
            inline = node.get("inlineData") or node.get("inline_data")
            if isinstance(inline, dict) and isinstance(inline.get("data"), str) and len(inline["data"]) > 100:
                mime = str(inline.get("mimeType") or inline.get("mime_type") or "image/png")
                if mime.startswith("image/"):
                    found.append((inline["data"], mime))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return found


def load_interactions_reference(source: str, max_bytes: int, *, route_label: str = "Nano Banana 2.1") -> Tuple[bytes, str]:
    """Read one explicit reference with a remaining aggregate byte budget."""
    if max_bytes < 1:
        raise ImageGenError(f"{route_label} references exceed the cumulative local byte limit.")
    text = source.strip()
    try:
        if text.lower().startswith("data:"):
            if len(text) > max_bytes * 3 + 1024:
                raise ImageGenError(f"{route_label} reference exceeds the local byte limit.")
            match = re.fullmatch(r"data:([^;,]+)?(;base64)?,(.*)", text, flags=re.DOTALL | re.IGNORECASE)
            if not match:
                raise ImageGenError("Invalid reference data URL.")
            encoded = match.group(3)
            if match.group(2):
                if len(encoded) > ((max_bytes + 2) // 3) * 4:
                    raise ImageGenError(f"{route_label} reference exceeds the local byte limit.")
                data = base64.b64decode(encoded, validate=True)
            else:
                data = urllib.parse.unquote_to_bytes(encoded)
        elif text.lower().startswith(("http://", "https://")):
            _, data, _ = http_request(
                text, method="GET", expect_json=False,
                headers={"User-Agent": "local-image-gen/1.0", "Accept": "image/*"},
                max_response_bytes=max_bytes,
            )
        else:
            path = Path(os.path.expandvars(os.path.expanduser(text)))
            if not stat.S_ISREG(path.stat().st_mode):
                raise ImageGenError(f"{route_label} reference must be a regular image file.")
            fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ImageGenError(f"{route_label} reference must be a regular image file.")
                with os.fdopen(fd, "rb") as handle:
                    fd = -1
                    data = handle.read(max_bytes + 1)
            finally:
                if fd >= 0:
                    os.close(fd)
        if len(data) > max_bytes:
            raise ImageGenError(f"{route_label} references exceed the cumulative local byte limit.")
        details = gemini_interactions.inspect_image(data)
    except (OSError, ValueError, binascii.Error) as exc:
        detail = str(exc).replace("Gemini Interactions", "Codex Images") if route_label == "Codex Images" else str(exc)
        raise ImageGenError(f"Cannot read {route_label} reference: {detail}") from exc
    return data, details["actual_mime"]


def save_interactions_image(data: bytes, output: Path, overwrite: bool, suffix: str, *, route_label: str = "Gemini Interactions") -> Tuple[Path, List[str]]:
    """Commit already-validated response bytes without exposing a partial image."""
    target = output.with_suffix(suffix)
    temporary: Optional[Path] = None
    primary_error: Optional[OSError] = None
    cleanup_error: Optional[OSError] = None
    try:
        target = unique_output_path(target, overwrite)
        target.parent.mkdir(parents=True, exist_ok=True)
        prefix = ".codex-image-" if route_label == "Codex Images" else ".gemini-image-"
        fd, name = tempfile.mkstemp(prefix=prefix, suffix=".part", dir=str(target.parent))
        temporary = Path(name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if overwrite:
            os.replace(str(temporary), str(target))
        else:
            os.link(str(temporary), str(target))
    except OSError as exc:
        primary_error = exc
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as exc:
                cleanup_error = exc
    if primary_error:
        detail = f"; temporary cleanup also failed: {cleanup_error}" if cleanup_error else ""
        raise ImageGenError(f"Cannot save {route_label} image: {primary_error}{detail}") from primary_error
    notes = [f"Image saved to {target}; temporary cleanup failed for {temporary}: {cleanup_error}"] if cleanup_error else []
    return target, notes


def run_gemini_interactions(
    prompt: str,
    model: str,
    aspect: Optional[str],
    image_size: str,
    images: Sequence[str],
    api_key: Optional[str],
    output: Path,
    overwrite: bool,
    dry_run: bool,
    base_url: Optional[str],
) -> Dict[str, Any]:
    endpoint = f"{(base_url or GEMINI_API_BASE).rstrip('/')}/interactions"
    if not dry_run and not api_key:
        raise ImageGenError("Gemini API key is missing.")
    max_references = provider_capability("gemini", model).get("max_reference_images")
    if isinstance(max_references, int) and len(images) > max_references:
        raise ImageGenError(f"{model} accepts at most {max_references} reference images.")
    references = []
    reference_bytes = 0
    if not dry_run:
        for source in images:
            reference = load_interactions_reference(source, gemini_interactions.artifact_ops.MAX_BYTES - reference_bytes)
            references.append(reference)
            reference_bytes += len(reference[0])
    try:
        body = gemini_interactions.build_request(prompt, model, aspect, image_size, references)
    except gemini_interactions.InteractionsError as exc:
        raise ImageGenError(str(exc)) from exc
    if dry_run:
        return {
            "success": True, "dry_run": True, "provider": "gemini", "auth": "api_key",
            **model_identity(model), "endpoint": endpoint,
            "request": body, "api_revision": gemini_interactions.API_REVISION,
            "image_count": len(images), "reference_data_omitted": bool(images),
            "output": str(output),
        }
    _, payload, _ = http_request(
        endpoint,
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "x-goog-api-key": api_key, "Api-Revision": gemini_interactions.API_REVISION},
        body=json.dumps(body).encode("utf-8"),
        max_response_bytes=gemini_interactions.MAX_RESPONSE_BYTES,
    )
    try:
        data, details, reported = gemini_interactions.parse_response(payload, model)
    except gemini_interactions.InteractionsError as exc:
        raise ImageGenError(str(exc)) from exc
    if aspect and not dimensions_match_aspect(details["actual_width"], details["actual_height"], aspect):
        raise ImageGenError(
            f"Gemini Interactions returned {details['actual_width']}x{details['actual_height']} "
            f"instead of requested aspect {aspect}; the image was not saved."
        )
    saved, save_notes = save_interactions_image(data, output, overwrite, details["suffix"])
    return {
        "success": True, "provider": "gemini", "auth": "api_key",
        **model_identity(model, {"model": reported}),
        "image": str(saved), "images": [str(saved)],
        "aspect_ratio": aspect, "resolution": image_size.lower(),
        "actual_width": details["actual_width"], "actual_height": details["actual_height"],
        "actual_mime": details["actual_mime"], "validation_level": "bounded_headers_and_container",
        "notes": save_notes,
    }


def run_gemini(
    prompt: str,
    model: str,
    aspect: Optional[str],
    image_size: str,
    images: Sequence[str],
    api_key: Optional[str],
    output: Path,
    overwrite: bool,
    dry_run: bool,
    base_url: Optional[str] = None,
) -> Dict[str, Any]:
    if canonical_model(model) == gemini_interactions.MODEL:
        return run_gemini_interactions(
            prompt, gemini_interactions.MODEL, aspect, image_size, images,
            api_key, output, overwrite, dry_run, base_url,
        )
    generation_config = {
        "responseModalities": ["TEXT", "IMAGE"],
        "imageConfig": {"aspectRatio": aspect or "1:1", "imageSize": image_size},
    }
    contents = [{"role": "user", "parts": gemini_parts(prompt, images) if not dry_run else [{"text": prompt}]}]
    api_root = (base_url or GEMINI_API_BASE).rstrip("/")
    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "provider": "gemini",
            "auth": "api_key",
            **model_identity(model),
            "endpoint": f"{api_root}/models/{model}:generateContent",
            "request": {"generationConfig": generation_config, "image_count": len(images)},
            "output": str(output),
        }

    if not api_key:
        raise ImageGenError("Gemini API key is missing.")
    url = f"{api_root}/models/{model}:generateContent"
    _, payload, _ = http_request(
        url,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "x-goog-api-key": api_key,
        },
        body=json.dumps({"contents": contents, "generationConfig": generation_config}).encode("utf-8"),
    )

    extracted = extract_gemini_images(payload)
    if not extracted:
        raise ImageGenError("Gemini returned no image parts. The subscription may not include this image model.")
    saved: List[Path] = []
    for index, (b64, mime) in enumerate(extracted):
        suffix = { "image/jpeg": ".jpg", "image/webp": ".webp"}.get(mime, output.suffix or ".png")
        target = output if len(extracted) == 1 else output.with_name(f"{output.stem}-{index + 1}{suffix}")
        if target.suffix != suffix:
            target = target.with_suffix(suffix)
        target = unique_output_path(target, overwrite)
        save_b64_image(b64, target)
        saved.append(target)
    assert_saved_aspect(saved, aspect)
    return {
        "success": True,
        "provider": "gemini",
        "auth": "api_key",
        **model_identity(model, payload, response_key="modelVersion"),
        "image": str(saved[0]),
        "images": [str(path) for path in saved],
        "aspect_ratio": aspect,
        "resolution": image_size.lower(),
    }


def run_openai_compat(
    provider: str,
    prompt: str,
    model: str,
    size: str,
    quality: str,
    images: Sequence[str],
    n: int,
    api_key: str,
    base_url: str,
    output: Path,
    overwrite: bool,
    dry_run: bool,
    mask: Optional[Path] = None,
) -> Dict[str, Any]:
    endpoint = f"{base_url}/{'images/edits' if images else 'images/generations'}"
    body: Dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "n": n,
        "size": size,
        "quality": quality,
    }
    if dry_run:
        request = dict(body)
        if images and provider != "xai":
            request["transport"] = "multipart"
            request["image_count"] = len(images)
            request["mask"] = str(mask) if mask else None
        return {
            "success": True,
            "dry_run": True,
            "provider": provider,
            "auth": "api_key",
            **model_identity(model),
            "endpoint": endpoint,
            "request": request,
            "images": list(images),
            "output": str(output),
        }
    if images:
        # xAI Imagine edits stay JSON. Official OpenAI Images edits are multipart.
        if provider == "xai":
            payload = grok_image_payload(prompt, model, None, None if quality == "auto" else quality, None, n, images)
            payload["size"] = size
            _, response, _ = http_request(
                endpoint,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                body=json.dumps(payload).encode("utf-8"),
            )
        else:
            with tempfile.TemporaryDirectory(prefix="local-image-gen-edit-") as tmp:
                tmpdir = Path(tmp)
                file_fields: List[Tuple[str, Path]] = [
                    ("image", materialize_image_file(source, tmpdir, index))
                    for index, source in enumerate(images)
                ]
                if mask:
                    file_fields.append(("mask", mask))
                boundary, payload = encode_multipart(body, file_fields)
                _, response, _ = http_request(
                    endpoint,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": f"multipart/form-data; boundary={boundary}",
                        "Accept": "application/json",
                    },
                    body=payload,
                )
    else:
        _, response, _ = http_request(
            endpoint,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            body=json.dumps(body).encode("utf-8"),
        )
    if not isinstance(response, dict):
        raise ImageGenError(f"{provider} image API returned a non-object.")
    data = response.get("data")
    if not isinstance(data, list) or not data:
        raise ImageGenError(f"{provider} image API returned no image data: {json.dumps(response)[:800]}")
    saved = save_openai_image_items([item for item in data if isinstance(item, dict)], output, overwrite)
    requested = None
    if size and size != "auto":
        requested = aspect_from_size(size)
    assert_saved_aspect(saved, requested)
    return {
        "success": True,
        "provider": provider,
        "auth": "api_key",
        **model_identity(model, response),
        "image": str(saved[0]),
        "images": [str(path) for path in saved],
        "size": size,
        "quality": quality,
    }


def list_provider_status(loaded_files: Sequence[Path]) -> List[Dict[str, Any]]:
    grok_base, grok_base_source = optional_api_base("xai", loaded_files)
    gemini_base, gemini_base_source = optional_api_base("gemini", loaded_files)
    openai_base, openai_base_source = optional_api_base("openai", loaded_files)
    rows = [
        {
            "provider": "grok",
            "subscription": grok_auth_available(),
            "login": "grok login" if not grok_auth_available() else str(GROK_AUTH_PATH),
            "api_key": bool(first_env(ENV_KEY_NAMES["xai"], loaded_files)),
            "api_base": grok_base,
            "api_base_source": grok_base_source,
            "default_model": DEFAULT_MODEL_FOR_PROVIDER["grok"],
        },
        {
            "provider": "codex",
            "subscription": codex_auth_available(),
            "login": "codex auth login" if not codex_auth_available() else str(CODEX_AUTH_PATH),
            "api_key": False,
            "experimental": True,
            "notes": "Unofficial ChatGPT Codex image backend. May change or break; review OpenAI terms before depending on it.",
            "default_model": DEFAULT_MODEL_FOR_PROVIDER["codex"],
        },
        {
            "provider": "antigravity",
            "subscription": antigravity_auth_available(),
            "login": "agy (Antigravity login)" if not antigravity_auth_available() else str(find_agy() or "agy"),
            "api_key": False,
            "default_model": DEFAULT_MODEL_FOR_PROVIDER["antigravity"],
        },
        {
            "provider": "cursor",
            "subscription": cursor_auth_available(),
            "login": "cursor-agent login" if not cursor_auth_available() else str(find_cursor_agent() or "cursor-agent"),
            "api_key": False,
            "default_model": DEFAULT_MODEL_FOR_PROVIDER["cursor"],
        },
        {
            "provider": "gemini",
            "subscription": False,
            "login": None,
            "api_key": bool(first_env(ENV_KEY_NAMES["gemini"], loaded_files)),
            "api_base": gemini_base,
            "api_base_source": gemini_base_source,
            "default_model": DEFAULT_MODEL_FOR_PROVIDER["gemini"],
        },
        {
            "provider": "openai",
            "subscription": False,
            "login": None,
            "api_key": bool(first_env(ENV_KEY_NAMES["openai"], loaded_files)),
            "api_base": openai_base,
            "api_base_source": openai_base_source,
            "default_model": DEFAULT_MODEL_FOR_PROVIDER["openai"],
        },
        {
            "provider": "xai",
            "subscription": False,
            "login": None,
            "api_key": bool(first_env(ENV_KEY_NAMES["xai"], loaded_files)),
            "api_base": grok_base,
            "api_base_source": grok_base_source,
            "default_model": DEFAULT_MODEL_FOR_PROVIDER["xai"],
        },
    ]
    return rows


def list_models_payload() -> List[Dict[str, Any]]:
    rows = []
    for model, meta in MODEL_CATALOG.items():
        rows.append(
            {
                "model": model,
                "provider": meta["provider"],
                "providers": list(meta.get("providers") or ()),
                "aliases": list(meta.get("aliases") or ()),
                "resolutions": list(meta.get("resolutions") or ()),
                "qualities": list(meta.get("qualities") or ()),
                **provider_capability(str(meta["provider"]), model),
            }
        )
    return rows


def choose_auto_provider(model: Optional[str], loaded_files: Sequence[Path]) -> str:
    validate_model_route(canonical_model(model))
    hinted = catalog_provider(model)
    status = {row["provider"]: row for row in list_provider_status(loaded_files)}

    def usable(name: str) -> bool:
        row = status.get(name)
        if not row:
            return False
        if name == "codex":
            return bool(row["subscription"])
        return bool(row["subscription"] or row["api_key"])

    if hinted == "grok":
        if usable("grok"):
            return "grok"
        if usable("xai"):
            return "xai"
        raise ImageGenError("This Grok Imagine model needs `grok login` or XAI_API_KEY.")
    if hinted == "codex":
        allowed = MODEL_CATALOG.get(canonical_model(model) or "", {}).get("providers") or ("codex", "openai")
        if usable("codex"):
            return "codex"
        if "openai" in allowed and usable("openai"):
            return "openai"
        if "openai" not in allowed:
            raise ImageGenError("The Codex native default requires `codex auth login` and cannot use an API-key provider.")
        raise ImageGenError("This gpt-image model needs `codex auth login` or OPENAI_API_KEY.")
    if hinted == "openai":
        if usable("openai"):
            return "openai"
        raise ImageGenError("This image model requires the official OpenAI Images API and OPENAI_API_KEY; Codex compatibility is unverified.")
    if hinted in {"gemini", "antigravity", "cursor"}:
        if usable("gemini"):
            return "gemini"
        raise ImageGenError(
            "This Nano Banana model needs GEMINI_API_KEY. Agent routes require an explicit provider and --experimental-agent."
        )
    for name in AUTO_PROVIDER_ORDER:
        if usable(name):
            return name
    raise ImageGenError(
        "No eligible image backend is available. Login with grok or Codex, or set an API key. Run --list-providers. Agent routes require an explicit provider and --experimental-agent."
    )


def resolve_provider(requested: str, model: Optional[str], loaded_files: Sequence[Path]) -> str:
    requested = PROVIDER_ALIASES.get(requested, requested)
    if requested != "auto":
        return requested
    return choose_auto_provider(model, loaded_files)


def extract_chat_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        raise ImageGenError("Prompt compiler returned a non-object.")
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            message = first.get("message")
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                return message["content"]
            if isinstance(first.get("text"), str):
                return first["text"]
    raise ImageGenError("Prompt compiler returned no text.")


def extract_gemini_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        raise ImageGenError("Prompt compiler returned a non-object.")
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ImageGenError("Gemini prompt compiler returned no text.")
    chunks: List[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("thought") is True:
                return
            text = node.get("text")
            if isinstance(text, str) and text.strip():
                chunks.append(text)
            for key, value in node.items():
                if key in {"text", "thought"}:
                    continue
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(candidates)
    if chunks:
        return "\n".join(chunks)
    raise ImageGenError("Gemini prompt compiler returned no text.")


def grok_optimize_token(loaded_files: Sequence[Path], base_override: Optional[str]) -> Optional[Dict[str, str]]:
    if grok_auth_available():
        return {"provider": "grok", "auth": "subscription", "token": "", "base_url": GROK_API_BASE}
    key = first_env(ENV_KEY_NAMES["xai"], loaded_files)
    if not key:
        return None
    base, _source = resolve_api_base("xai", loaded_files, base_override)
    return {"provider": "grok", "auth": "api_key", "token": key, "base_url": base}


def openai_optimize_token(loaded_files: Sequence[Path], base_override: Optional[str]) -> Optional[Dict[str, str]]:
    key = first_env(ENV_KEY_NAMES["openai"], loaded_files)
    if not key:
        return None
    base, _source = resolve_api_base("openai", loaded_files, base_override)
    return {"provider": "openai", "auth": "api_key", "token": key, "base_url": base}


def gemini_optimize_token(loaded_files: Sequence[Path], base_override: Optional[str]) -> Optional[Dict[str, str]]:
    key = first_env(ENV_KEY_NAMES["gemini"], loaded_files)
    if not key:
        return None
    base, _source = resolve_api_base("gemini", loaded_files, base_override)
    return {"provider": "gemini", "auth": "api_key", "token": key, "base_url": base}


def _optimize_base_override(text_backend: str, image_provider: str, override: Optional[str]) -> Optional[str]:
    if not override:
        return None
    if text_backend == "grok" and image_provider in {"grok", "xai"}:
        return override
    if text_backend == "openai" and image_provider == "openai":
        return override
    if text_backend == "gemini" and image_provider == "gemini":
        return override
    return None


def list_optimize_backends(
    family: str,
    loaded_files: Sequence[Path],
    *,
    allow_missing_preferred: bool,
    image_provider: str,
    base_override: Optional[str],
) -> List[Dict[str, str]]:
    resolvers = {
        "grok": grok_optimize_token,
        "openai": openai_optimize_token,
        "gemini": gemini_optimize_token,
    }
    order = preferred_text_backends(family)
    available: List[Dict[str, str]] = []
    for name in order:
        try:
            resolved = resolvers[name](
                loaded_files, _optimize_base_override(name, image_provider, base_override)
            )
        except ImageGenError:
            continue
        if resolved:
            available.append(resolved)
    if not available:
        return []
    preferred_name = order[0]
    preferred = [item for item in available if item["provider"] == preferred_name]
    others = [item for item in available if item["provider"] != preferred_name]
    if preferred:
        return preferred + others
    if allow_missing_preferred:
        return others
    return []


def resolve_optimize_token(backend: Dict[str, str]) -> Dict[str, str]:
    if backend.get("provider") == "grok" and backend.get("auth") == "subscription":
        token, _auth = refresh_grok_auth()
        resolved = dict(backend)
        resolved["token"] = token
        return resolved
    return backend


def invoke_optimize_model(
    backend: Dict[str, str],
    family: str,
    system: str,
    user: str,
    model_override: Optional[str] = None,
) -> Tuple[str, str]:
    try:
        backend = resolve_optimize_token(backend)
    except ImageGenError as exc:
        exc.model_calls = 0
        raise
    provider = backend["provider"]
    preferred = preferred_text_backends(family)[0]
    model = default_text_model(
        provider,
        model_override,
        allow_override=provider == preferred,
    )
    if provider in {"grok", "openai"}:
        endpoint = f"{backend['base_url'].rstrip('/')}/chat/completions"
        body: Dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.35,
            "max_tokens": 500,
        }
        # grok-4.6 defaults to high reasoning and can stall a 2-5 sentence compile.
        if provider == "grok" and "grok-4." in model:
            body["reasoning_effort"] = "low"
        if provider == "openai" and "gpt-5.6" in model:
            body["reasoning_effort"] = "low"
        _, payload, _ = http_request(
            endpoint,
            headers={
                "Authorization": f"Bearer {backend['token']}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            body=json.dumps(body).encode("utf-8"),
            timeout=OPTIMIZE_TIMEOUT,
        )
        return extract_chat_text(payload), model
    api_root = backend["base_url"].rstrip("/")
    url = f"{api_root}/models/{model}:generateContent"
    _, payload, _ = http_request(
        url,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "x-goog-api-key": backend["token"],
        },
        body=json.dumps(
            {
                "contents": [{"role": "user", "parts": [{"text": f"{system}\n\n---\n\n{user}"}]}],
                "generationConfig": {"temperature": 0.35, "maxOutputTokens": 500},
            }
        ).encode("utf-8"),
        timeout=OPTIMIZE_TIMEOUT,
    )
    return extract_gemini_text(payload), model


class _TrackedPromptCompileResult(PromptCompileResult):
    def __init__(self, *args: Any, attempt_meta: Dict[str, Any], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.attempt_meta = attempt_meta

    def as_dict(self) -> Dict[str, Any]:
        payload = super().as_dict()
        payload["optimize"].update(self.attempt_meta)
        return payload


def compile_job_prompt(
    args: argparse.Namespace,
    provider: str,
    aspect: Optional[str],
    images: Sequence[str],
    loaded_files: Sequence[Path],
    *,
    allow_fallback: Optional[bool] = None,
) -> PromptCompileResult:
    attempted_backends: List[str] = []
    calls = 0
    allow_fallback = bool(getattr(args, "allow_fallback", False)) if allow_fallback is None else bool(allow_fallback)

    def attempt_meta() -> Dict[str, Any]:
        return {"attempted_backends": list(attempted_backends), "calls": calls,
                "attempts": len(attempted_backends), "allow_fallback": allow_fallback}

    def result(*values: Any, **options: Any) -> PromptCompileResult:
        return _TrackedPromptCompileResult(*values, attempt_meta=attempt_meta(), **options)

    def failed(message: str) -> ImageGenError:
        error = ImageGenError(message)
        error.extra = {**attempt_meta(), "prompt": {"optimize": attempt_meta()}}
        return error

    original = str(args.prompt).strip()
    profile = getattr(args, "prompt_profile", None)
    optimize_mode = getattr(args, "optimize", "off") or "off"
    raw = bool(getattr(args, "raw", False))
    from_file = bool(getattr(args, "prompt_from_file", False))
    family = prompt_family(provider)
    source_format = detect_prompt_format(original)
    notes: List[str] = []

    if raw and (profile or optimize_mode != "off"):
        notes.append("--raw sent the prompt verbatim and ignored --prompt-profile / --optimize.")

    should, skipped = decide_optimize(
        optimize_mode,
        original,
        raw=raw,
        from_file=from_file,
        provider=provider,
    )
    adapt_reason = None
    if should and skipped == "family_mismatch":
        adapt_reason = "family_mismatch"
        notes.append(
            f"Re-adapting a {source_format} prompt for {family} ({provider})."
        )
        skipped = None
    if not should:
        used = original if raw else fallback_prompt(original, profile, aspect, family)
        return result(
            original,
            used,
            profile=None if raw else profile,
            optimize_mode=optimize_mode,
            applied=False,
            skipped_reason=skipped,
            family=family,
            source_format=source_format,
            notes=notes,
        )

    backends = list_optimize_backends(
        family,
        loaded_files,
        allow_missing_preferred=optimize_mode == "on",
        image_provider=provider,
        base_override=getattr(args, "base_url", None),
    )
    if not allow_fallback:
        preferred_provider = preferred_text_backends(family)[0]
        backends = [backend for backend in backends if backend["provider"] == preferred_provider][:1]
    if not backends:
        if optimize_mode == "on":
            raise failed(
                "--optimize on needs a text backend: grok login / XAI_API_KEY, "
                "OPENAI_API_KEY, or GEMINI_API_KEY. It will not launch agy or cursor-agent."
            )
        notes.append("Skipped --optimize auto; no family-matched text backend is available.")
        used = fallback_prompt(original, profile, aspect, family)
        return result(
            original,
            used,
            profile=profile,
            optimize_mode=optimize_mode,
            applied=False,
            skipped_reason="no_text_backend",
            family=family,
            source_format=source_format,
            adapt_reason=adapt_reason,
            notes=notes,
        )

    preferred = preferred_text_backends(family)[0]
    system, user = build_optimize_messages(
        original,
        family=family,
        edit=bool(images),
        aspect=aspect,
        profile=None if raw else profile,
        image_count=len(images),
    )
    last_error: Optional[str] = None
    last_backend: Optional[Dict[str, str]] = None
    last_model: Optional[str] = None
    for backend in backends:
        last_backend = backend
        if backend["provider"] != preferred:
            notes.append(
                f"Optimize trying {backend['provider']} text; preferred family backend is {preferred}."
            )
        attempted_backends.append(backend["provider"])
        try:
            raw_text, model = invoke_optimize_model(
                backend, family, system, user, getattr(args, "optimize_model", None)
            )
        except ImageGenError as exc:
            calls += getattr(exc, "model_calls", 1)
            last_error = redact_secrets(str(exc))
            last_model = None
            notes.append(f"{backend['provider']} optimize failed: {last_error}")
            continue
        calls += 1
        last_model = model
        compiled = sanitize_optimized_prompt(raw_text)
        if compiled:
            return result(
                original,
                compiled,
                profile=profile,
                optimize_mode=optimize_mode,
                applied=True,
                family=family,
                text_model=model,
                text_provider=backend["provider"],
                source_format=source_format,
                adapt_reason=adapt_reason,
                notes=notes,
            )
        last_error = "compiler output was empty or a refusal"
        notes.append(f"{backend['provider']} optimize returned unusable text.")

    if optimize_mode == "on":
        raise failed(f"Prompt optimize failed: {last_error or 'no usable text'}")
    notes.append(f"Skipped --optimize auto after text-model errors: {last_error or 'no usable text'}")
    used = fallback_prompt(original, profile, aspect, family)
    return result(
        original,
        used,
        profile=profile,
        optimize_mode=optimize_mode,
        applied=False,
        skipped_reason="optimize_failed",
        family=family,
        text_model=last_model,
        text_provider=last_backend["provider"] if last_backend else None,
        source_format=source_format,
        adapt_reason=adapt_reason,
        notes=notes,
    )


def job_image_paths(result: Dict[str, Any]) -> List[Path]:
    paths: List[Path] = []
    seen = set()
    for raw in list(result.get("images") or []) + [result.get("image")]:
        if not raw:
            continue
        path = Path(str(raw))
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        paths.append(path)
    return paths


def read_sidecar(path: Path) -> Dict[str, Any]:
    sidecar = path if path.suffix.lower() == ".json" else path.with_suffix(".json")
    if not sidecar.is_file():
        return {}
    try:
        loaded = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def write_aspect_fail_receipt(
    path: Path,
    error: str,
    requested: str,
    size: str,
    actual: str,
) -> Optional[Path]:
    if not path.is_file():
        return None
    existing = read_sidecar(path)
    receipt = {
        **model_identity(str(existing.get("model_requested") or existing.get("model") or "")),
        **existing,
        **actual_image_metadata(path),
        "schema": 1,
        "ok": False,
        "created_at": existing.get("created_at") or utc_now_iso(),
        "image": path.name,
        "error": error,
        "aspect_ratio": requested,
        "size": size,
        "actual_aspect": actual,
        "cli": "local-image-gen",
        "version": __version__,
    }
    sidecar = path.with_suffix(".json")
    atomic_write_json(sidecar, receipt)
    return sidecar


def actual_image_metadata(path: Path) -> Dict[str, Any]:
    try:
        width, height = read_image_dimensions(path)
    except (ImageGenError, OSError):
        width = height = None
    suffix = image_suffix_from_magic(path)
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}.get(suffix)
    return {"actual_width": width, "actual_height": height, "actual_mime": mime}


def write_job_receipt(result: Dict[str, Any]) -> Optional[Path]:
    """Write a sidecar JSON next to each saved image. Prototype primitive."""
    if result.get("dry_run"):
        return None
    if not result.get("success") and not job_image_paths(result):
        return None
    written: Optional[Path] = None
    for path in job_image_paths(result):
        if not path.is_file():
            continue
        receipt = {
            "schema": 1,
            "ok": bool(result.get("success")),
            "created_at": utc_now_iso(),
            "image": path.name,
            "provider": result.get("provider"),
            "auth": result.get("auth"),
            **model_identity(str(result.get("model_requested") or result.get("model") or "")),
            "model_reported": result.get("model_reported") if result.get("model_evidence") == "provider_response" else None,
            "model_evidence": "provider_response" if result.get("model_evidence") == "provider_response" and result.get("model_reported") else "unknown",
            **{key: result[key] for key in (
                "model_selection", "model_wire", "model_display_name", "model_transport", "image_family",
                "image_family_evidence", "real_generation_verified", "validation_level", "image_request_id",
            ) if key in result},
            **actual_image_metadata(path),
            "aspect_ratio": result.get("aspect_ratio"),
            "size": result.get("size"),
            "quality": result.get("quality"),
            "resolution": result.get("resolution"),
            "prompt": result.get("prompt"),
            "notes": result.get("notes"),
            "cli": "local-image-gen",
            "version": __version__,
        }
        sidecar = path.with_suffix(".json")
        atomic_write_json(sidecar, receipt)
        written = sidecar
    if written:
        result["receipt"] = str(written)
    return written


def attach_prompt_meta(
    result: Dict[str, Any],
    compiled: PromptCompileResult,
    workspace: Optional[Path],
    notes: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    requested = str(result.get("model_requested") or result.get("model") or "")
    for key, value in model_identity(requested).items():
        result.setdefault(key, value)
    result["identity"] = build_identity(package_root(), __version__)
    if not result.get("dry_run") and result.get("image"):
        result.update(actual_image_metadata(Path(str(result["image"]))))
    result["prompt_original"] = compiled.original
    result["prompt_used"] = compiled.used
    result["prompt"] = compiled.as_dict()
    attached = attach_workspace(result, workspace, list(notes or []) + compiled.notes)
    write_job_receipt(attached)
    return attached


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    tokens = list(sys.argv[1:] if argv is None else argv)
    command: Optional[str] = None
    if tokens and tokens[0] in META_COMMANDS:
        command = tokens[0]
        tokens = tokens[1:]
    if command in {"ingest", "export"}:
        return parse_artifact_args(command, tokens)
    if command == "update":
        return parse_update_args(tokens)
    if command == "doctor":
        return parse_doctor_args(tokens)
    if command == "studio":
        return parse_studio_args(tokens)
    return parse_job_args(tokens)


def parse_artifact_args(command: str, argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=f"local-image-gen {command}", description="Local image processing; model_calls=0.")
    parser.add_argument("source", type=Path)
    if command == "ingest":
        parser.add_argument("--source-tool", default="external")
        parser.add_argument("--model-requested", default="")
        parser.add_argument("--out-dir", type=Path, required=True)
    else:
        parser.add_argument("-o", "--output", type=Path, required=True)
        parser.add_argument("--width", type=int, required=True)
        parser.add_argument("--height", type=int, required=True)
        parser.add_argument("--format", choices=("png", "jpeg", "webp"), default="png")
        parser.add_argument("--fit", choices=("contain", "cover"), default="contain")
        parser.add_argument("--background", default="transparent")
        parser.add_argument("--quality", type=int, default=92)
        parser.add_argument("--focus-x", type=float, default=.5)
        parser.add_argument("--focus-y", type=float, default=.5)
        parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args(list(argv))
    args.command = command
    return args


def run_artifact_command(args: argparse.Namespace) -> int:
    from artifact_ops import ArtifactError, export_artifact, ingest_artifact
    try:
        if args.command == "ingest":
            result = ingest_artifact(args.source.expanduser(), args.out_dir.expanduser(),
                                     source_tool=args.source_tool, requested_model=args.model_requested)
        else:
            result = export_artifact(args.source.expanduser(), args.output.expanduser(), width=args.width,
                                     height=args.height, format=args.format, fit=args.fit, background=args.background,
                                     quality=args.quality, focus_x=args.focus_x, focus_y=args.focus_y,
                                     overwrite=args.overwrite)
    except ArtifactError as exc:
        print_json({"success": False, "code": exc.code, "error": redact_secrets(str(exc)), "model_calls": 0})
        return 1
    print_json(result)
    return 0


def parse_update_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="local-image-gen update",
        description="Fast-forward this git checkout and refresh the CLI wrapper and skill links.",
    )
    parser.add_argument("--version", action="version", version=f"local-image-gen {__version__}")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the git pull and installer steps without changing files.",
    )
    args = parser.parse_args(list(argv))
    args.command = "update"
    args.doctor = False
    args.list_providers = False
    args.list_models = False
    args.prompt = None
    return args


def parse_doctor_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="local-image-gen doctor",
        description="Report backends, optional Dyro detection, and whether this install is behind main.",
    )
    parser.add_argument("--version", action="version", version=f"local-image-gen {__version__}")
    parser.add_argument("--doctor", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(list(argv))
    args.command = "doctor"
    args.doctor = True
    args.list_providers = False
    args.list_models = False
    args.prompt = None
    args.dry_run = False
    return args


def parse_studio_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="local-image-gen studio",
        description="Start the local Studio UI.",
    )
    parser.add_argument("--version", action="version", version=f"local-image-gen {__version__}")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address. Default 127.0.0.1.")
    parser.add_argument("--lan", action="store_true", help="Bind 0.0.0.0 so other devices on the LAN can connect.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-open", action="store_true", dest="no_open", help="Do not open a browser.")
    parser.add_argument("--daemon", action="store_true", help="Detach from this terminal. Implies --no-open.")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--stop", action="store_true", help="Stop the Studio started from this install home.")
    action.add_argument(
        "--report",
        action="store_true",
        help="Print a privacy-preserving local dogfood report instead of starting Studio.",
    )
    parser.add_argument("--days", type=int, default=None, help="Report window in days (default 7).")
    parser.add_argument(
        "--force-stop",
        action="store_true",
        help="Stop even when Studio reports an active generation batch.",
    )
    parser.add_argument(
        "--fixture",
        action="store_true",
        help="Studio returns canned images/looks and does not spend model quota.",
    )
    args = parser.parse_args(list(argv))
    if args.days is not None and not args.report:
        parser.error("--days requires --report")
    if args.report and not 1 <= int(args.days or 7) <= 3650:
        parser.error("--days must be between 1 and 3650")
    args.command = "studio"
    args.doctor = False
    args.list_providers = False
    args.list_models = False
    args.prompt = None
    args.dry_run = False
    return args


def studio_server_path() -> Path:
    return package_root() / "studio" / "server.py"


def studio_runtime_dir() -> Path:
    return default_share_home()


def studio_pid_path() -> Path:
    return studio_runtime_dir() / "studio.pid"


def studio_log_path() -> Path:
    return studio_runtime_dir() / "studio.log"


def studio_ready_path() -> Path:
    return studio_runtime_dir() / "studio.ready"


def studio_bind_host(args: argparse.Namespace) -> str:
    return "0.0.0.0" if getattr(args, "lan", False) else str(args.host)


def studio_outputs_root() -> Path:
    override = os.environ.get("LOCAL_IMAGE_GEN_STUDIO_OUTPUTS", "").strip()
    if override:
        return Path(os.path.expanduser(override)).resolve()
    if os.environ.get("LOCAL_IMAGE_GEN_STUDIO_FIXTURE", "").strip().lower() in {"1", "true", "yes"}:
        return (default_share_home() / "fixture-outputs").resolve()
    outputs_override = os.environ.get("LOCAL_IMAGE_GEN_OUTPUTS", "").strip()
    if outputs_override:
        return Path(os.path.expanduser(outputs_override)).resolve()
    workspace = find_dyro_workspace()
    if workspace is not None:
        candidate = workspace / DYRO_OUTPUTS_NAME
        if candidate.exists() or candidate.is_symlink():
            try:
                return candidate.resolve()
            except OSError:
                pass
    return package_root() / "outputs"


def studio_url(host: str, port: int) -> str:
    if host in {"0.0.0.0", "::"}:
        return f"http://127.0.0.1:{port}"
    return f"http://{host}:{port}"


LAN_WARNING = "warning: LAN bind shares this machine's image backends with the network."


def is_usable_lan_ipv4(ip: str) -> bool:
    text = (ip or "").strip()
    if not text or ":" in text:
        return False
    parts = text.split(".")
    if len(parts) != 4:
        return False
    try:
        nums = [int(part) for part in parts]
    except ValueError:
        return False
    if any(part < 0 or part > 255 for part in nums):
        return False
    if nums[0] in {0, 127, 224, 225, 226, 227, 228, 229, 230, 231, 232, 233, 234, 235, 236, 237, 238, 239, 255}:
        return False
    if nums[0] == 169 and nums[1] == 254:
        return False
    if nums[0] == 198 and nums[1] in {18, 19}:
        return False
    if nums[0] == 100 and 64 <= nums[1] <= 127:
        return False
    return True


def _lan_ipv4_rank(ip: str) -> int:
    nums = [int(part) for part in ip.split(".")]
    if nums[0] == 192 and nums[1] == 168:
        return 0
    if nums[0] == 10:
        return 1
    if nums[0] == 172 and 16 <= nums[1] <= 31:
        return 2
    return 9


def lan_ipv4_addresses() -> List[str]:
    found: List[str] = []

    def add(ip: str) -> None:
        if is_usable_lan_ipv4(ip) and ip not in found:
            found.append(ip)

    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("1.1.1.1", 80))
            add(probe.getsockname()[0])
        finally:
            probe.close()
    except OSError:
        pass
    try:
        hostname = socket.gethostname()
        try:
            add(socket.gethostbyname(hostname))
        except OSError:
            pass
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET, socket.SOCK_DGRAM):
            add(info[4][0])
    except OSError:
        pass
    found.sort(key=_lan_ipv4_rank)
    return found


def lan_studio_urls(port: int) -> List[str]:
    ips = lan_ipv4_addresses()
    if not ips:
        return [f"http://<this-machine-ip>:{int(port)}"]
    return [f"http://{ip}:{int(port)}" for ip in ips]


def print_studio_banner(host: str, port: int) -> None:
    if host in {"0.0.0.0", "::"}:
        print(f"local studio  http://127.0.0.1:{port}", flush=True)
        for url in lan_studio_urls(port):
            print(f"LAN          {url}", flush=True)
        print(LAN_WARNING, flush=True)
    else:
        print(f"local studio  http://{host}:{port}", flush=True)


def read_studio_record() -> Optional[Dict[str, Any]]:
    path = studio_pid_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or "pid" not in data:
        return None
    try:
        data["pid"] = int(data["pid"])
        data["port"] = int(data.get("port", 8765))
        data["host"] = str(data.get("host") or "127.0.0.1")
    except (TypeError, ValueError):
        return None
    return data


def write_studio_record(pid: int, host: str, port: int) -> None:
    studio_runtime_dir().mkdir(parents=True, exist_ok=True)
    payload = {"pid": int(pid), "host": host, "port": int(port)}
    studio_pid_path().write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chmod(studio_pid_path(), 0o600)
    except OSError:
        pass


def remove_studio_record() -> None:
    for path in (studio_pid_path(), studio_ready_path()):
        try:
            path.unlink()
        except FileNotFoundError:
            continue


def studio_cmdline(pid: int) -> Optional[str]:
    proc = Path("/proc") / str(pid) / "cmdline"
    try:
        raw = proc.read_bytes()
        if raw:
            return raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
    except OSError:
        pass
    try:
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    text = (completed.stdout or "").strip()
    return text or None


def studio_pid_status(record: Dict[str, Any]) -> str:
    pid = int(record["pid"])
    try:
        os.kill(pid, 0)
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return "dead"
        if exc.errno == errno.EPERM:
            return "alive"
        return "dead"
    cmdline = studio_cmdline(pid)
    if cmdline is not None and "studio/server.py" not in cmdline:
        return "stale"
    return "alive"


def studio_runtime_status(record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    port = int(record.get("port") or 8765)
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/runtime")
    try:
        with urllib.request.urlopen(request, timeout=1) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def stop_studio(*, force: bool = False) -> int:
    record = read_studio_record()
    if record is None:
        remove_studio_record()
        print("studio is not running", flush=True)
        return 0
    status = studio_pid_status(record)
    if status in {"dead", "stale"}:
        remove_studio_record()
        print("studio is not running", flush=True)
        return 0
    runtime = studio_runtime_status(record)
    if not force and runtime and int(runtime.get("active_batches") or 0) > 0:
        active_batches = int(runtime.get("active_batches") or 0)
        active_jobs = int(runtime.get("active_jobs") or 0)
        sys.stderr.write(
            f"studio has {active_batches} active batch(es) / {active_jobs} job(s); "
            "wait for completion or use --force-stop\n"
        )
        return 1
    pid = int(record["pid"])
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        remove_studio_record()
        print("studio is not running", flush=True)
        return 0
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except OSError as exc:
            if exc.errno == errno.ESRCH:
                remove_studio_record()
                print("stopped", flush=True)
                return 0
            break
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    remove_studio_record()
    print("stopped", flush=True)
    return 0


def studio_server_argv(args: argparse.Namespace) -> List[str]:
    argv = [sys.executable, str(studio_server_path()), "--port", str(args.port)]
    if args.lan:
        argv.append("--lan")
    else:
        argv.extend(["--host", str(args.host)])
    if args.daemon or args.no_open:
        argv.append("--no-open")
    if args.daemon:
        argv.extend(["--ready-file", str(studio_ready_path())])
    if getattr(args, "fixture", False):
        argv.append("--fixture")
    return argv


def _clear_stale_studio() -> Optional[Dict[str, Any]]:
    record = read_studio_record()
    if record is None:
        return None
    status = studio_pid_status(record)
    if status == "alive":
        return record
    remove_studio_record()
    return None


def _stop_child(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    deadline = time.time() + 5
    while time.time() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    proc.kill()


def wait_for_studio_ready(
    proc: subprocess.Popen,
    ready_file: Path,
    *,
    timeout: float = 8.0,
) -> bool:
    deadline = time.time() + timeout
    while time.time() <= deadline:
        if proc.poll() is not None:
            return False
        try:
            if ready_file.read_text(encoding="utf-8").strip() == str(int(proc.pid)):
                return True
        except (OSError, ValueError):
            pass
        if time.time() >= deadline:
            break
        time.sleep(0.05)
    return False


def run_studio(args: argparse.Namespace) -> int:
    if getattr(args, "fixture", False):
        # Fixture runs (and their reports) live in an isolated store; the child
        # server resolves its root at import time, so the env flag must be set first.
        os.environ["LOCAL_IMAGE_GEN_STUDIO_FIXTURE"] = "1"
    if getattr(args, "report", False):
        print_json(dogfood_report(studio_outputs_root() / ".batches", days=int(args.days or 7)))
        return 0
    if args.stop:
        return stop_studio(force=bool(getattr(args, "force_stop", False)))
    server = studio_server_path()
    if not server.is_file():
        sys.stderr.write("studio is not in this install\n")
        return 1
    live = _clear_stale_studio()
    if live is not None:
        url = studio_url(str(live["host"]), int(live["port"]))
        sys.stderr.write(f"studio is already running (pid {live['pid']}, {url})\n")
        return 1
    host = studio_bind_host(args)
    argv = studio_server_argv(args)
    if args.daemon:
        studio_runtime_dir().mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(studio_runtime_dir(), 0o700)
        except OSError:
            pass
        try:
            studio_ready_path().unlink()
        except FileNotFoundError:
            pass
        log = studio_log_path().open("a", encoding="utf-8")
        try:
            os.chmod(studio_log_path(), 0o600)
        except OSError:
            pass
        try:
            proc = subprocess.Popen(
                argv,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except Exception:
            log.close()
            raise
        log.close()
        if not wait_for_studio_ready(proc, studio_ready_path()):
            _stop_child(proc)
            remove_studio_record()
            sys.stderr.write(f"studio failed to bind {host}:{int(args.port)}; see {studio_log_path()}\n")
            return 1
        write_studio_record(int(proc.pid), host, int(args.port))
        print_studio_banner(host, int(args.port))
        print(f"log   {studio_log_path()}", flush=True)
        print("stop  local-image-gen studio --stop", flush=True)
        return 0
    proc = subprocess.Popen(argv)
    write_studio_record(int(proc.pid), host, int(args.port))
    try:
        return int(proc.wait() or 0)
    except KeyboardInterrupt:
        _stop_child(proc)
        print("stopped", flush=True)
        return 0
    finally:
        remove_studio_record()


def parse_job_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate or edit images via local subscriptions or official API keys.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Tool commands:\n"
            "  local-image-gen doctor            Diagnose backends and install freshness\n"
            "  local-image-gen update            Fast-forward this install\n"
            "  local-image-gen update --dry-run  Show the update steps only\n"
            "  local-image-gen studio            Start the local Studio UI\n"
            "  local-image-gen studio --no-open  Start without opening a browser\n"
            "  local-image-gen studio --lan --daemon\n"
            "  local-image-gen studio --stop     Stop a detached Studio\n"
            "  local-image-gen studio --report --days 7\n"
            "  local-image-gen ingest image.png --out-dir ./library\n"
            "  local-image-gen export image.png -o exact.png --width 1200 --height 800\n"
        ),
    )
    parser.add_argument("--version", action="version", version=f"local-image-gen {__version__}")
    parser.add_argument("prompt", nargs="?", help="Image prompt.")
    parser.add_argument("-p", "--prompt-file", type=Path, help="Read the prompt from a UTF-8 file.")
    parser.add_argument("-o", "--output", type=Path, help="Output image path.")
    parser.add_argument("--out-dir", type=Path, help="Output directory when --output is omitted.")
    parser.add_argument("-i", "--image", "--reference-image", action="append", dest="images", default=[], help="Reference/edit image. Repeatable.")
    parser.add_argument("--mask", type=Path, help="PNG mask for OpenAI inpaint. Transparent regions are edited. Only --provider openai.")
    parser.add_argument("--raw", action="store_true", help="Send the prompt verbatim. Skips --prompt-profile and --optimize.")
    parser.add_argument(
        "--prompt-profile",
        choices=PROMPT_PROFILES,
        help="Wrap a short prompt in a deterministic asset template (cover, isometric, infographic, snapshot, ...).",
    )
    parser.add_argument(
        "--optimize",
        choices=OPTIMIZE_MODES,
        default="off",
        help="Compile the prompt for the target image family. Default off. auto rewrites short/generic prompts and remaps a prompt written for a different family.",
    )
    parser.add_argument("--allow-fallback", action="store_true", help="Allow prompt optimization to try another text provider after failure.")
    parser.add_argument("--experimental-agent", action="store_true", help="Explicitly opt into agy/Cursor agent execution under host permission controls.")
    parser.add_argument("--optimize-model", help="Override the text model used by --optimize.")
    parser.add_argument("--provider", choices=PROVIDERS, default="auto")
    parser.add_argument("--model", help="Image model id or alias.")
    parser.add_argument("--aspect-ratio", "--aspect", dest="aspect_ratio", help="Aspect ratio such as 16:9, 9:16, square, landscape, portrait.")
    parser.add_argument("--size", help="Pixel size auto or WIDTHxHEIGHT.")
    parser.add_argument("--quality", choices=QUALITY_CHOICES, default="auto")
    parser.add_argument("--resolution", choices=RESOLUTION_CHOICES, help="Clarity: 1k, 2k, or 4k.")
    parser.add_argument("--n", type=int, default=1, help="Variant count where the backend allows it.")
    parser.add_argument("--api-key-file", type=Path, help="Optional dotenv file containing provider API keys and optional *_BASE_URL values.")
    parser.add_argument(
        "--base-url",
        "--api-base",
        dest="base_url",
        help="API-key path only. Override the official API base. Unofficial hosts are never the default.",
    )
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--list-providers", action="store_true")
    parser.add_argument("--list-models", action="store_true")
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="Alias for the doctor command. Prefer: local-image-gen doctor.",
    )
    args = parser.parse_args(list(argv))
    if args.doctor:
        args.command = "doctor"
        return args
    if args.list_providers or args.list_models:
        args.command = "list"
        return args
    if args.prompt and args.prompt_file:
        parser.error("Use either a prompt argument or --prompt-file, not both.")
    args.prompt_from_file = False
    if args.prompt_file:
        args.prompt = args.prompt_file.expanduser().read_text(encoding="utf-8")
        args.prompt_from_file = True
    if not args.prompt or not str(args.prompt).strip():
        parser.error("A prompt is required unless doctor, update, studio, --list-providers, or --list-models is used.")
    args.prompt = str(args.prompt).strip()
    if args.mask:
        args.mask = args.mask.expanduser()
        if not args.mask.is_file():
            parser.error(f"Mask file not found: {args.mask}")
    if args.n < 1 or args.n > 10:
        parser.error("--n must be between 1 and 10.")
    if args.size and args.aspect_ratio:
        parser.error("Use either --size or --aspect-ratio, not both.")
    if args.size and not SIZE_PATTERN.match(args.size):
        parser.error("--size must be auto or WIDTHxHEIGHT.")
    args.command = "generate"
    return args


def attach_workspace(result: Dict[str, Any], workspace: Optional[Path], notes: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    extra = [item for item in (notes or []) if item]
    if extra:
        existing = result.get("notes")
        if isinstance(existing, list):
            result["notes"] = list(existing) + extra
        elif existing:
            result["notes"] = [str(existing), *extra]
        else:
            result["notes"] = extra
    if workspace:
        result["dyro_workspace"] = str(workspace)
    return result


def prepare_output(args: argparse.Namespace) -> Tuple[Path, Optional[Path]]:
    workspace = find_dyro_workspace()
    if args.output:
        path = args.output.expanduser()
        if not path.suffix:
            path = path.with_suffix(".png")
        return path, workspace
    directory, workspace = default_image_dir(args.out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    return default_output_path(args.prompt, directory, "png"), workspace


def run_job(args: argparse.Namespace) -> Dict[str, Any]:
    requested_provider = PROVIDER_ALIASES.get(args.provider, args.provider)
    model = canonical_model(args.model)
    validate_model_route(model, requested_provider if requested_provider != "auto" else None)
    if requested_provider in {"antigravity", "cursor"} and not getattr(args, "experimental_agent", False):
        raise ImageGenError("Agent providers require an explicit --experimental-agent opt-in and host permission controls.")
    loaded_files = env_search_files(args.api_key_file)
    provider = resolve_provider(args.provider, model, loaded_files)
    if not model:
        model = DEFAULT_MODEL_FOR_PROVIDER.get(provider, "grok-imagine-image-2.0")
        model = canonical_model(model) or model
    validate_model_route(model, provider)
    validate_model_resolution(model, args.resolution)

    aspect = normalize_aspect(args.aspect_ratio) if args.aspect_ratio else None
    if args.size and args.size != "auto" and not aspect:
        aspect = aspect_from_size(args.size)
    if not aspect and not args.size:
        aspect = "1:1"

    capability = provider_capability(provider, model)
    allowed_aspects = capability.get("aspects") or []
    if provider == "gemini" and aspect and allowed_aspects and aspect not in allowed_aspects:
        raise ImageGenError(f"{model} does not support aspect ratio {aspect}; supported: {', '.join(allowed_aspects)}.")
    images = list(args.images or [])
    max_outputs = capability.get("max_outputs_per_call")
    # Unknown explicit API models remain routable; do not silently drop n on single-output transports.
    if provider in {"codex", "gemini", "antigravity", "cursor"}:
        max_outputs = 1
    if max_outputs is not None and args.n > max_outputs:
        raise ImageGenError(f"{provider} accepts at most {max_outputs} output(s) per call in this implementation.")
    max_references = capability.get("max_reference_images")
    if max_references is not None and len(images) > max_references:
        raise ImageGenError(f"{provider} accepts at most {max_references} reference images.")

    notes: List[str] = []
    image_size = ""
    if provider in {"gemini", "antigravity", "cursor"}:
        image_size = map_gemini_image_size(args.quality, args.resolution)
        supported_resolutions = capability.get("resolutions") or []
        if supported_resolutions and image_size.lower() not in supported_resolutions:
            # Quality is not a native Gemini image option. Its convenience size
            # mapping must never exceed the selected model's supported sizes.
            mapped_size = image_size
            image_size = supported_resolutions[0].upper()
            notes.append(f"{model} does not expose a quality setting; its {mapped_size} convenience mapping is unavailable, so requested {image_size}.")
    mask = getattr(args, "mask", None)
    if mask and provider != "openai":
        raise ImageGenError("--mask is only supported with --provider openai.")
    if mask and not images:
        raise ImageGenError("--mask requires at least one --image.")
    if provider in {"grok", "xai"} and len(images) > GROK_MAX_REFERENCE_IMAGES:
        raise ImageGenError(
            f"Grok Imagine accepts at most {GROK_MAX_REFERENCE_IMAGES} reference images."
        )

    output, workspace = prepare_output(args)
    compiled = compile_job_prompt(args, provider, aspect, images, loaded_files)
    prompt = compiled.used

    if provider == "grok":
        grok_quality, grok_resolution, map_notes = map_grok_quality(args.quality, args.resolution)
        notes.extend(map_notes)
        grok_base = GROK_API_BASE
        if grok_auth_available():
            token, auth_mode = (None, "subscription") if args.dry_run else refresh_grok_auth()
            if args.dry_run:
                token, auth_mode = "dry-run", "subscription"
        else:
            key = first_env(ENV_KEY_NAMES["xai"], loaded_files)
            if not key and not args.dry_run:
                raise ImageGenError("Grok login not found and XAI_API_KEY is unset. Run: grok login")
            token, auth_mode = key or "dry-run", "api_key"
            grok_base, _source = resolve_api_base("xai", loaded_files, getattr(args, "base_url", None))
        result = run_grok(
            prompt,
            model,
            aspect,
            grok_quality,
            grok_resolution,
            args.n,
            images,
            token or "",
            auth_mode,
            unique_output_path(output, args.overwrite) if not args.dry_run else output,
            args.overwrite,
            args.dry_run,
            grok_base,
        )
        return attach_prompt_meta(result, compiled, workspace, notes)

    if provider == "codex":
        if not (codex_auth_available() or args.dry_run):
            raise ImageGenError(f"Missing {CODEX_AUTH_PATH}. Run: codex auth login")
        size = nearest_codex_size(aspect, args.size)
        quality = args.quality
        if model != codex_images.MODEL_SELECTOR:
            quality = "high" if args.quality == "auto" and args.resolution in {"2k", "4k"} else args.quality
            if quality == "auto":
                quality = "medium"
        return attach_prompt_meta(
            run_codex(
                prompt, model, size, quality, images, output, args.overwrite, args.dry_run, aspect
            ),
            compiled,
            workspace,
            notes,
        )

    if provider == "antigravity":
        return attach_prompt_meta(
            run_antigravity(
                prompt,
                model,
                aspect,
                image_size,
                images,
                output,
                args.overwrite,
                args.dry_run,
            ),
            compiled,
            workspace,
            notes,
        )

    if provider == "cursor":
        return attach_prompt_meta(
            run_cursor(
                prompt,
                model,
                aspect,
                image_size,
                images,
                output,
                args.overwrite,
                args.dry_run,
            ),
            compiled,
            workspace,
            notes,
        )

    if provider == "gemini":
        api_key = first_env(ENV_KEY_NAMES["gemini"], loaded_files)
        if not api_key and not args.dry_run:
            raise ImageGenError(
                "Gemini API key is missing. Use --provider antigravity after `agy` login, or set GEMINI_API_KEY."
            )
        gemini_base, _source = resolve_api_base("gemini", loaded_files, getattr(args, "base_url", None))
        return attach_prompt_meta(
            run_gemini(
                prompt,
                model,
                aspect,
                image_size,
                images,
                api_key or "dry-run",
                output,
                args.overwrite,
                args.dry_run,
                gemini_base,
            ),
            compiled,
            workspace,
            notes,
        )

    if provider in {"openai", "xai"}:
        key_names = ENV_KEY_NAMES[provider]
        api_key = first_env(key_names, loaded_files)
        if not api_key and not args.dry_run:
            raise ImageGenError(f"{provider} requires {key_names[0]}.")
        size = args.size or nearest_codex_size(aspect, None)
        quality = args.quality
        key_base, _source = resolve_api_base(provider, loaded_files, getattr(args, "base_url", None))
        if provider == "xai" and catalog_provider(model) == "grok":
            grok_quality, grok_resolution, map_notes = map_grok_quality(args.quality, args.resolution)
            notes.extend(map_notes)
            token = api_key or "dry-run"
            result = run_grok(
                prompt,
                model,
                aspect,
                grok_quality,
                grok_resolution,
                args.n,
                images,
                token,
                "api_key",
                output,
                args.overwrite,
                args.dry_run,
                key_base,
            )
            result["provider"] = "xai"
            return attach_prompt_meta(result, compiled, workspace, notes)
        return attach_prompt_meta(
            run_openai_compat(
                provider,
                prompt,
                model,
                size,
                quality,
                images,
                args.n,
                api_key or "dry-run",
                key_base,
                output,
                args.overwrite,
                args.dry_run,
                mask if provider == "openai" else None,
            ),
            compiled,
            workspace,
            notes,
        )

    raise ImageGenError(f"Unsupported provider: {provider}")


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if getattr(args, "command", None) in {"ingest", "export"}:
        return run_artifact_command(args)
    if args.list_providers:
        loaded_files = env_search_files(getattr(args, "api_key_file", None))
        print_json(
            {
                "success": True,
                "harness": detect_harness(),
                "providers": list_provider_status(loaded_files),
            }
        )
        return 0
    if args.list_models:
        print_json({"success": True, "models": list_models_payload()})
        return 0
    if getattr(args, "command", None) == "update":
        try:
            print_json(run_update(dry_run=bool(getattr(args, "dry_run", False))))
        except ImageGenError as exc:
            fail(str(exc))
            return 1
        return 0
    if getattr(args, "command", None) == "studio":
        try:
            return run_studio(args)
        except ImageGenError as exc:
            sys.stderr.write(str(exc) + "\n")
            return 1
    if args.doctor:
        loaded_files = env_search_files(getattr(args, "api_key_file", None))
        print_json(doctor_payload(loaded_files))
        return 0
    try:
        result = run_job(args)
    except ImageGenError as exc:
        fail(str(exc), extra=getattr(exc, "extra", None))
        return 1
    print_json(result)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ImageGenError as exc:
        fail(str(exc), extra=getattr(exc, "extra", None))
