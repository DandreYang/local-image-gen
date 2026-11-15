"""Look at a result and rewrite the next turn. Grok first, then Codex / OpenAI / Gemini."""

from __future__ import annotations

import base64
import contextvars
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import local_image_gen as cli  # noqa: E402
from job import _extract_json_object, _research_token, _response_text  # noqa: E402

LOOK_TIMEOUT = 90
_LOOK_CALLS = contextvars.ContextVar("local_image_gen_look_calls", default=None)


def _record_look_call() -> None:
    counter = _LOOK_CALLS.get()
    if counter is not None:
        counter["calls"] += 1

LOOK_MODEL = "grok-4.6"
OFFICIAL_GROK = "https://api.x.ai/v1"
LOOK_MODELS = {
    "grok": LOOK_MODEL,
    "codex": getattr(cli, "CODEX_RESPONSE_MODEL", "gpt-5.6-terra"),
    "openai": "gpt-5.6-terra",
    "gemini": "gemini-2.5-flash",
}

LOOK_INSTRUCTIONS = (
    "You look at one generated image for a local image studio. "
    "Compare it to the user's brief and the prompt that was sent. "
    "Return ONLY JSON: "
    '{"summary":"...","ok":false,"issues":[{"area":"text|face|composition|aspect|extra","detail":"..."}],'
    '"keep":["..."],"next":"one short suggestion in the user language"} . '
    "Check: verbatim titles, whether a person became a still life, face/clothes drift vs a reference, "
    "cropped or overflowing type, collage, extra props. "
    "Do not invent a company, person, or brand the user did not write. "
    "Do not offer to write code or run tools. Chinese if the user wrote Chinese."
)

def data_url_for_look(path: Path) -> str:
    src = path
    if sys.platform == "darwin" and path.is_file():
        dest = Path(tempfile.gettempdir()) / f"studio-look-{path.stem[:48]}.jpg"
        proc = subprocess.run(
            ["sips", "-s", "format", "jpeg", "-Z", "1280", str(path), "--out", str(dest)],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 32:
            src = dest
    raw = src.read_bytes()
    suffix = src.suffix.lower()
    mime = "image/jpeg" if suffix in {".jpg", ".jpeg"} else "image/png"
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def parse_look_payload(text: str) -> Dict[str, Any]:
    parsed = _extract_json_object(text) or {}
    issues = []
    for item in parsed.get("issues") or []:
        if isinstance(item, dict) and item.get("detail"):
            issues.append(
                {
                    "area": str(item.get("area") or "extra"),
                    "detail": str(item["detail"]).strip(),
                }
            )
        elif isinstance(item, str) and item.strip():
            issues.append({"area": "extra", "detail": item.strip()})
    keep = [str(item).strip() for item in (parsed.get("keep") or []) if str(item).strip()]
    summary = str(parsed.get("summary") or "").strip() or (text or "").strip()[:400]
    return {
        "summary": summary,
        "ok": bool(parsed.get("ok")) if "ok" in parsed else not issues,
        "issues": issues[:8],
        "keep": keep[:6],
        "next": str(parsed.get("next") or "").strip(),
    }


def list_look_backends() -> List[Dict[str, str]]:
    loaded = cli.env_search_files(None)
    backends: List[Dict[str, str]] = []
    grok = cli.grok_optimize_token(loaded, None)
    if grok:
        backends.append(grok)
    if cli.codex_auth_available():
        backends.append({"provider": "codex", "auth": "subscription"})
    openai = cli.openai_optimize_token(loaded, None)
    if openai:
        backends.append(openai)
    gemini = cli.gemini_optimize_token(loaded, None)
    if gemini:
        backends.append(gemini)
    return backends


def _split_data_url(data_url: str) -> Tuple[str, str]:
    header, _, blob = data_url.partition(",")
    mime = "image/jpeg" if "jpeg" in header else "image/png"
    return mime, blob


def _no_look_backend_error() -> str:
    return (
        "没有可用的看图通道（需要 grok login、codex auth login、OPENAI_API_KEY 或 GEMINI_API_KEY）。"
    )


def _call_grok_director(backend: Dict[str, str], system: str, user: str, image_url: Optional[str]) -> str:
    auth = _research_token()
    if not auth:
        token = backend.get("token") or ""
        if not token:
            raise cli.ImageGenError("没有可用的官方 Grok 文本（需要 grok login 或 XAI_API_KEY）。")
        auth = {"token": token, "base_url": backend.get("base_url") or OFFICIAL_GROK}
    content: List[Dict[str, Any]] = [{"type": "input_text", "text": user}]
    if image_url:
        content.insert(0, {"type": "input_image", "image_url": image_url})
    _record_look_call()
    _, payload, _ = cli.http_request(
        f"{auth['base_url'].rstrip('/')}/responses",
        headers={
            "Authorization": f"Bearer {auth['token']}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        body=json.dumps(
            {
                "model": LOOK_MODELS["grok"],
                "input": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": content},
                ],
            }
        ).encode("utf-8"),
        timeout=LOOK_TIMEOUT,
    )
    return _response_text(payload)


def _call_openai_director(backend: Dict[str, str], system: str, user: str, image_url: Optional[str]) -> str:
    user_content: Any = user
    if image_url:
        user_content = [
            {"type": "text", "text": user},
            {"type": "image_url", "image_url": {"url": image_url}},
        ]
    _record_look_call()
    _, payload, _ = cli.http_request(
        f"{backend['base_url'].rstrip('/')}/chat/completions",
        headers={
            "Authorization": f"Bearer {backend['token']}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        body=json.dumps(
            {
                "model": LOOK_MODELS["openai"],
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_content},
                ],
                "temperature": 0.2,
                "max_tokens": 800,
            }
        ).encode("utf-8"),
        timeout=LOOK_TIMEOUT,
    )
    return _response_text(payload) or cli.extract_chat_text(payload)


def _call_gemini_director(backend: Dict[str, str], system: str, user: str, image_url: Optional[str]) -> str:
    parts: List[Dict[str, Any]] = [{"text": f"{system}\n\n---\n\n{user}"}]
    if image_url:
        mime, blob = _split_data_url(image_url)
        parts.append({"inline_data": {"mime_type": mime, "data": blob}})
    _record_look_call()
    _, payload, _ = cli.http_request(
        f"{backend['base_url'].rstrip('/')}/models/{LOOK_MODELS['gemini']}:generateContent",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "x-goog-api-key": backend["token"],
        },
        body=json.dumps(
            {
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": {"temperature": 0.2, "maxOutputTokens": 800},
            }
        ).encode("utf-8"),
        timeout=LOOK_TIMEOUT,
    )
    return cli.extract_gemini_text(payload)


def _call_codex_director(system: str, user: str, image_url: Optional[str]) -> str:
    access, account_id, _mode = cli.refresh_codex_auth()
    content: List[Dict[str, Any]] = [{"type": "input_text", "text": user}]
    if image_url:
        content.insert(0, {"type": "input_image", "image_url": image_url})
    _record_look_call()
    _, payload, _ = cli.http_request(
        cli.CODEX_RESPONSES_ENDPOINT,
        headers={
            "Authorization": f"Bearer {access}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "codex_cli_rs/0.0.0",
            "originator": "codex_cli_rs",
            "ChatGPT-Account-ID": account_id,
        },
        body=json.dumps(
            {
                "model": LOOK_MODELS["codex"],
                "store": False,
                "stream": False,
                "instructions": system,
                "input": [{"type": "message", "role": "user", "content": content}],
            }
        ).encode("utf-8"),
        timeout=LOOK_TIMEOUT,
    )
    return _response_text(payload)


def _call_director(backend: Dict[str, str], system: str, user: str, image_url: Optional[str] = None) -> str:
    provider = backend.get("provider")
    if provider == "grok":
        return _call_grok_director(backend, system, user, image_url)
    if provider == "openai":
        return _call_openai_director(backend, system, user, image_url)
    if provider == "gemini":
        return _call_gemini_director(backend, system, user, image_url)
    if provider == "codex":
        return _call_codex_director(system, user, image_url)
    raise cli.ImageGenError(f"unsupported look backend: {provider}")


def _call_director_with_fallback(system: str, user: str, image_url: Optional[str] = None, *, allow_fallback: bool = False) -> Tuple[str, Dict[str, Any]]:
    backends = list_look_backends()
    if not backends:
        error = cli.ImageGenError(_no_look_backend_error())
        error.attempted_backends = []
        raise error
    errors: List[str] = []
    attempted: List[str] = []
    for backend in backends if allow_fallback else backends[:1]:
        attempted.append(str(backend.get("provider") or "unknown"))
        try:
            text = _call_director(backend, system, user, image_url)
        except cli.ImageGenError as exc:
            errors.append(f"{backend.get('provider')}: {exc}")
            continue
        if text and str(text).strip():
            return str(text), {**backend, "attempted_backends": attempted}
        errors.append(f"{backend.get('provider')}: empty")
    error = cli.ImageGenError("看图通道失败。 " + " | ".join(errors[:4]))
    error.attempted_backends = attempted
    raise error


def look_at_image(path: Path, *, draft: str = "", brief: str = "", allow_fallback: bool = False) -> Dict[str, Any]:
    if not path.is_file():
        return {"success": False, "looked": False, "error": "image missing", "calls": 0, "attempts": 0, "attempted_backends": []}
    user_text = (
        "用户原话：\n"
        + (brief or "（无）")
        + "\n\n发给生图模型的终稿：\n"
        + (draft or "（无）")
        + "\n\n请看图并对照。"
    )
    counter = {"calls": 0}
    token = _LOOK_CALLS.set(counter)
    try:
        text, backend = _call_director_with_fallback(
            LOOK_INSTRUCTIONS,
            user_text,
            data_url_for_look(path),
            allow_fallback=allow_fallback,
        )
    except (cli.ImageGenError, OSError) as exc:
        attempted = getattr(exc, "attempted_backends", [])
        return {"success": False, "looked": False, "error": cli.redact_secrets(str(exc)),
                "attempted_backends": attempted, "calls": counter["calls"], "attempts": len(attempted),
                "allow_fallback": allow_fallback}
    finally:
        _LOOK_CALLS.reset(token)
    if not text.strip():
        return {"success": False, "looked": False, "error": "看图没有返回文字。"}
    payload = parse_look_payload(text)
    payload["success"] = True
    payload["looked"] = True
    payload["backend"] = backend.get("provider")
    payload["raw"] = text[:1500]
    attempted = backend.get("attempted_backends") or []
    payload.update(attempted_backends=attempted, calls=counter["calls"], attempts=len(attempted), allow_fallback=allow_fallback)
    return payload
