"""Stateless Nano Banana 2.1 request and final-image response contract.

Parsing deliberately ignores thought/tool/input steps. Image validation uses the
same bounded-header/resource checks as local artifact ingest, not full decoding.
"""
from __future__ import annotations

import base64
import binascii
import zlib
from typing import Any, Dict, Optional, Sequence, Tuple

import artifact_ops

MODEL = "gemini-nano-banana-2.1"
API_REVISION = "2026-05-20"
MAX_RESPONSE_BYTES = ((artifact_ops.MAX_BYTES + 2) // 3) * 4 + 1024 * 1024


class InteractionsError(ValueError):
    """The synchronous interaction did not produce one valid final image."""


def build_request(
    prompt: str,
    model: str,
    aspect: Optional[str],
    image_size: str,
    images: Sequence[Tuple[bytes, str]],
) -> Dict[str, Any]:
    if model != MODEL:
        raise InteractionsError("This Interactions image adapter only supports Nano Banana 2.1.")
    if len(images) > 14:
        raise InteractionsError("Nano Banana 2.1 accepts at most 14 reference images.")
    if image_size not in {"1K", "2K", "4K"}:
        raise InteractionsError("Nano Banana 2.1 image size must be 1K, 2K or 4K.")
    if sum(len(data) for data, _ in images) > artifact_ops.MAX_BYTES:
        raise InteractionsError("Nano Banana 2.1 references exceed the cumulative local byte limit.")
    inputs = [{"type": "text", "text": prompt}]
    inputs.extend({"type": "image", "mime_type": mime, "data": base64.b64encode(data).decode("ascii")} for data, mime in images)
    return {
        "model": model,
        "input": inputs,
        "response_format": {"type": "image", "aspect_ratio": aspect or "1:1", "image_size": image_size, "delivery": "inline"},
        "store": False,
        "background": False,
        "stream": False,
    }


def _check_png(data: bytes) -> None:
    offset = 8
    saw_header = saw_data = False
    while offset + 12 <= len(data):
        size = int.from_bytes(data[offset:offset + 4], "big")
        kind = data[offset + 4:offset + 8]
        end = offset + 12 + size
        if end > len(data):
            break
        content = data[offset + 8:offset + 8 + size]
        expected_crc = int.from_bytes(data[offset + 8 + size:end], "big")
        if zlib.crc32(kind + content) & 0xFFFFFFFF != expected_crc:
            raise InteractionsError("PNG image has an invalid chunk CRC.")
        if not saw_header:
            if kind != b"IHDR" or size != 13:
                raise InteractionsError("PNG image is missing a valid IHDR.")
            saw_header = True
        elif kind == b"IHDR":
            raise InteractionsError("PNG image has duplicate headers.")
        if kind == b"IDAT" and size:
            saw_data = True
        if kind == b"IEND":
            if size or not saw_data or end != len(data):
                raise InteractionsError("PNG image has an invalid final IEND or no image payload.")
            return
        offset = end
    raise InteractionsError("PNG image container is truncated or incomplete.")


def _check_jpeg(data: bytes) -> None:
    offset = 2
    saw_scan = saw_payload = False
    while offset < len(data):
        if data[offset] != 0xFF:
            break
        while offset < len(data) and data[offset] == 0xFF:
            offset += 1
        if offset >= len(data):
            break
        marker = data[offset]
        offset += 1
        if marker == 0xD9:
            if saw_scan and saw_payload and offset == len(data):
                return
            break
        if marker in (0x00, 0xD8, *range(0xD0, 0xD8)) or offset + 2 > len(data):
            break
        if marker == 0x01:
            continue
        size = int.from_bytes(data[offset:offset + 2], "big")
        end = offset + size
        if size < 2 or end > len(data):
            break
        if marker != 0xDA:
            offset = end
            continue
        if size < 6 or data[offset + 2] < 1 or size != 6 + 2 * data[offset + 2]:
            break
        saw_scan = True
        offset = end
        while offset < len(data):
            if data[offset] != 0xFF:
                saw_payload = True
                offset += 1
                continue
            if offset + 1 >= len(data):
                break
            following = data[offset + 1]
            if following == 0x00:
                saw_payload = True
                offset += 2
            elif 0xD0 <= following <= 0xD7:
                offset += 2
            else:
                break
    raise InteractionsError("JPEG image container is truncated or has no complete scan/EOI.")


def _check_webp(data: bytes) -> None:
    if int.from_bytes(data[4:8], "little") + 8 != len(data):
        raise InteractionsError("WebP RIFF length does not match the image bytes.")
    offset = 12
    image_chunks = 0
    while offset + 8 <= len(data):
        kind = data[offset:offset + 4]
        size = int.from_bytes(data[offset + 4:offset + 8], "little")
        end = offset + 8 + size
        padded_end = end + size % 2
        if padded_end > len(data) or (size % 2 and data[end] != 0):
            raise InteractionsError("WebP image has a truncated chunk or invalid padding.")
        content = data[offset + 8:end]
        if kind == b"VP8 ":
            if size < 10 or content[3:6] != b"\x9d\x01\x2a":
                raise InteractionsError("WebP image has an invalid VP8 payload.")
            image_chunks += 1
        elif kind == b"VP8L":
            if size < 5 or content[0] != 0x2F:
                raise InteractionsError("WebP image has an invalid VP8L payload.")
            image_chunks += 1
        offset = padded_end
    if offset != len(data) or image_chunks != 1:
        raise InteractionsError("WebP image container is incomplete or has no single image payload.")


def inspect_image(data: bytes, mime: Optional[str] = None) -> Dict[str, Any]:
    """Validate bounded metadata and complete containers, without pixel decoding."""
    if not data or len(data) > artifact_ops.MAX_BYTES:
        raise InteractionsError("Gemini Interactions image exceeds the local byte limit or is empty.")
    try:
        details = artifact_ops._inspect(data)
    except artifact_ops.ArtifactError as exc:
        raise InteractionsError(f"Gemini Interactions returned an invalid image: {exc}") from exc
    if mime is not None and details["actual_mime"] != mime:
        raise InteractionsError("Gemini Interactions image MIME does not match its bytes.")
    {"image/png": _check_png, "image/jpeg": _check_jpeg, "image/webp": _check_webp}[details["actual_mime"]](data)
    return details


def parse_response(payload: Any, requested_model: str) -> Tuple[bytes, Dict[str, Any], Optional[str]]:
    """Read one inline image from completed model_output content only."""
    if not isinstance(payload, dict):
        raise InteractionsError("Gemini Interactions returned a non-object response.")
    status = payload.get("status")
    if status != "completed" or payload.get("error"):
        raise InteractionsError(f"Gemini Interactions did not complete (status={status!r}).")
    reported = payload.get("model")
    if reported is not None and not isinstance(reported, str):
        raise InteractionsError("Gemini Interactions returned an invalid model identity.")
    reported = (reported.strip() or None) if reported else None
    if reported and reported != requested_model and not reported.startswith(requested_model + "-"):
        raise InteractionsError("Gemini Interactions returned a different image model than requested.")
    steps = payload.get("steps")
    if not isinstance(steps, list):
        raise InteractionsError("Gemini Interactions returned no final output steps.")
    final_images = []
    for step in steps:
        if not isinstance(step, dict) or step.get("type") != "model_output":
            continue
        content = step.get("content")
        if not isinstance(content, list):
            raise InteractionsError("Gemini Interactions returned malformed final content.")
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image" and part.get("thought") is not True:
                final_images.append(part)
    if len(final_images) != 1:
        raise InteractionsError(f"Gemini Interactions returned {len(final_images)} final images; this route requires exactly one.")
    image = final_images[0]
    mime = image.get("mime_type")
    if not isinstance(mime, str) or mime not in {"image/png", "image/jpeg", "image/webp"}:
        raise InteractionsError("Gemini Interactions returned an unsupported image MIME type.")
    encoded = image.get("data")
    if not isinstance(encoded, str) or not encoded:
        raise InteractionsError("Gemini Interactions returned no inline image data; remote image downloads are disabled.")
    if len(encoded) > ((artifact_ops.MAX_BYTES + 2) // 3) * 4:
        raise InteractionsError("Gemini Interactions image exceeds the local byte limit.")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise InteractionsError("Gemini Interactions image was not valid base64.") from exc
    if not data or len(data) > artifact_ops.MAX_BYTES:
        raise InteractionsError("Gemini Interactions image exceeds the local byte limit or is empty.")
    details = inspect_image(data, mime)
    return data, details, reported
