"""Codex native Images wire contract; no credentials, network, or file access.

The provider default is marketed as Images 2.6. Its official Codex wire model
remains gpt-image-2 and does not select a particular 2.6 variant.
"""
from __future__ import annotations

import base64
import binascii
from typing import Any, Dict, Optional, Sequence, Tuple

import gemini_interactions

MODEL_SELECTOR = "codex-native-default"
WIRE_MODEL = "gpt-image-2"
IMAGE_FAMILY = "gpt-image-2.6"
BASE_URL = "https://chatgpt.com/backend-api/codex"
MAX_REFERENCE_IMAGES = 5
MAX_IMAGE_BYTES = gemini_interactions.artifact_ops.MAX_BYTES
MAX_RESPONSE_BYTES = ((MAX_IMAGE_BYTES + 2) // 3) * 4 + 1024 * 1024


class CodexImagesError(ValueError):
    """An invalid request or synchronous Images response."""


def build_request(
    prompt: str, size: str, quality: str, images: Sequence[Tuple[bytes, str]],
) -> Dict[str, Any]:
    """Use only fields sent by the official Codex non-GIF Images client."""
    if len(images) > MAX_REFERENCE_IMAGES:
        raise CodexImagesError("Codex Images accepts at most 5 reference images.")
    if sum(len(data) for data, _ in images) > MAX_IMAGE_BYTES:
        raise CodexImagesError("Codex Images references exceed the cumulative local byte limit.")
    body: Dict[str, Any] = {
        "model": WIRE_MODEL, "prompt": prompt, "background": "opaque",
        "quality": quality, "size": size,
    }
    if images:
        body["images"] = [{"image_url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"} for data, mime in images]
    return body


def parse_response(payload: Any) -> Tuple[bytes, Dict[str, Any], Optional[str]]:
    """Accept exactly one bounded inline image without fetching output URLs."""
    if not isinstance(payload, dict):
        raise CodexImagesError("Codex Images returned a non-object response.")
    if payload.get("error"):
        raise CodexImagesError("Codex Images returned an error response.")
    reported = payload.get("model")
    if reported is not None and not isinstance(reported, str):
        raise CodexImagesError("Codex Images returned an invalid model identity.")
    reported = (reported.strip() or None) if reported else None
    items = payload.get("data")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        raise CodexImagesError("Codex Images requires exactly one image in response data.")
    encoded = items[0].get("b64_json")
    if not isinstance(encoded, str) or not encoded:
        raise CodexImagesError("Codex Images returned no inline image data; remote image downloads are disabled.")
    if len(encoded) > ((MAX_IMAGE_BYTES + 2) // 3) * 4:
        raise CodexImagesError("Codex Images image exceeds the local byte limit.")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise CodexImagesError("Codex Images image was not valid base64.") from exc
    try:
        details = gemini_interactions.inspect_image(data)
    except gemini_interactions.InteractionsError as exc:
        raise CodexImagesError(str(exc).replace("Gemini Interactions", "Codex Images")) from exc
    return data, details, reported
