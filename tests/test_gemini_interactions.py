"""Offline request and final-output contract for Nano Banana 2.1."""
from __future__ import annotations

import base64
import email.message
import io
import json
import os
import struct
import sys
import tempfile
import unittest
import urllib.error
import zlib
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
with tempfile.TemporaryDirectory(prefix="nb21-import-") as _import_root, patch.dict(os.environ, {
    "LOCAL_IMAGE_GEN_HOME": str(Path(_import_root) / "share"),
    "LOCAL_IMAGE_GEN_OUTPUTS": str(Path(_import_root) / "outputs"),
    "LOCAL_IMAGE_GEN_STUDIO_OUTPUTS": str(Path(_import_root) / "studio"),
}):
    import local_image_gen as cli
    import gemini_interactions as interactions

MODEL = "gemini-nano-banana-2.1"


def varied_png(side=3):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"".join(b"\0" + bytes((x * 37 + y * 71) % 256 for x in range(side * 3)) for y in range(side))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


PNG = varied_png(1)
JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAABAAEDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDiKKKK9g8s/9k="
)
WEBP = base64.b64decode("UklGRjQAAABXRUJQVlA4ICgAAACQAQCdASoBAAEAAUAmJZACdLoAA5gA/vSIh/VcnYnxw/ubHOLZDAAA")


def response(content=None, **changes):
    payload = {
        "status": "completed", "model": MODEL,
        "steps": [{"type": "model_output", "content": content if content is not None else [
            {"type": "image", "mime_type": "image/png", "data": base64.b64encode(PNG).decode("ascii")}
        ]}],
    }
    payload.update(changes)
    return payload


class RequestTests(unittest.TestCase):
    def test_request_preserves_image_settings_without_tools_or_server_state(self):
        for size in ("1K", "2K", "4K"):
            with self.subTest(size=size):
                body = interactions.build_request("literal prompt", MODEL, "3:2", size, [(PNG, "image/png")])
                self.assertEqual(body["model"], MODEL)
                self.assertEqual(body["input"][0], {"type": "text", "text": "literal prompt"})
                self.assertEqual(body["input"][1], {"type": "image", "mime_type": "image/png", "data": base64.b64encode(PNG).decode("ascii")})
                self.assertEqual(body["response_format"], {"type": "image", "aspect_ratio": "3:2", "image_size": size, "delivery": "inline"})
                self.assertIs(body["store"], False)
                self.assertIs(body["background"], False)
                self.assertIs(body["stream"], False)
                self.assertTrue({"tools", "previous_interaction_id"}.isdisjoint(body))

    def test_request_retains_reference_order(self):
        body = interactions.build_request("edit", MODEL, None, "1K", [(b"first", "image/png"), (b"second", "image/webp")])
        self.assertEqual([base64.b64decode(x["data"]) for x in body["input"][1:]], [b"first", b"second"])
        self.assertEqual(body["response_format"]["aspect_ratio"], "1:1")

    def test_request_rejects_unsupported_size_and_too_many_references(self):
        with self.assertRaisesRegex(interactions.InteractionsError, "size"):
            interactions.build_request("edit", MODEL, None, "512px", [])
        with self.assertRaisesRegex(interactions.InteractionsError, "14 reference"):
            interactions.build_request("edit", MODEL, None, "1K", [(PNG, "image/png")] * 15)

    def test_dry_run_never_reads_references_or_calls_http(self):
        with patch.object(cli, "load_interactions_reference", side_effect=AssertionError("no image read")), patch.object(cli, "http_request", side_effect=AssertionError("no network")):
            result = cli.run_gemini("draft", MODEL, "3:2", "2K", ["/never/read.png"], "secret-placeholder", Path("/unused.png"), False, True)
        self.assertEqual(result["endpoint"], "https://generativelanguage.googleapis.com/v1beta/interactions")
        self.assertEqual(result["request"]["response_format"]["image_size"], "2K")
        self.assertEqual(result["request"]["model"], MODEL)
        self.assertNotIn("secret-placeholder", json.dumps(result))
        self.assertNotIn("/never/read.png", json.dumps(result))
        self.assertEqual(result["image_count"], 1)
        self.assertTrue(result["reference_data_omitted"])
        self.assertIsNone(result["model_reported"])


class ResponseTests(unittest.TestCase):
    def test_extracts_final_output_only_without_recursing_into_other_steps(self):
        payload = response()
        payload["steps"][:0] = [
            {"type": "thought", "summary": [{"type": "image", "mime_type": "image/png", "data": "not-final"}]},
            {"type": "tool_result", "content": [{"type": "model_output", "content": payload["steps"][0]["content"]}]},
            {"type": "user_input", "content": payload["steps"][0]["content"]},
        ]
        data, details, reported = interactions.parse_response(payload, MODEL)
        self.assertEqual(data, PNG)
        self.assertEqual((details["actual_width"], details["actual_height"]), (1, 1))
        self.assertEqual(reported, MODEL)

    def test_no_reported_model_remains_unknown_and_snapshot_is_preserved(self):
        self.assertIsNone(interactions.parse_response(response(model=None), MODEL)[2])
        self.assertEqual(interactions.parse_response(response(model=MODEL + "-2026-10-01"), MODEL)[2], MODEL + "-2026-10-01")

    def test_rejects_every_noncompleted_state(self):
        for status in (None, "in_progress", "requires_action", "failed", "cancelled", "incomplete", "requires_continuation"):
            with self.subTest(status=status), self.assertRaisesRegex(interactions.InteractionsError, "did not complete"):
                interactions.parse_response(response(status=status), MODEL)

    def test_rejects_controller_identity_and_embedded_error(self):
        for payload in (response(model="gemini-4-hydrogen"), response(model={"name": MODEL}), response(error={"code": "blocked"})):
            with self.subTest(payload=payload), self.assertRaises(interactions.InteractionsError):
                interactions.parse_response(payload, MODEL)

    def test_text_thoughts_empty_and_multiple_images_never_become_success(self):
        image = response()["steps"][0]["content"][0]
        for content in ([], [{"type": "text", "text": "blocked"}], [{**image, "thought": True}], [image, image]):
            with self.subTest(content=content), self.assertRaisesRegex(interactions.InteractionsError, "final images"):
                interactions.parse_response(response(content), MODEL)

    def test_rejects_uri_only_bad_base64_mime_mismatch_and_unsupported_format(self):
        image = response()["steps"][0]["content"][0]
        cases = [
            {"type": "image", "mime_type": "image/png", "uri": "https://never.fetch/image.png"},
            {**image, "data": "@@@notbase64@@@"},
            {**image, "data": base64.b64encode(b"not an image").decode("ascii")},
            {**image, "mime_type": "image/jpeg"},
            {**image, "mime_type": "image/gif"},
            {**image, "mime_type": []},
            {**image, "mime_type": {}},
        ]
        for part in cases:
            with self.subTest(part=part), self.assertRaises(interactions.InteractionsError):
                interactions.parse_response(response([part]), MODEL)

    def test_bounded_bytes_and_pixels_are_checked_before_commit(self):
        with patch.object(interactions.artifact_ops, "MAX_BYTES", 8), self.assertRaisesRegex(interactions.InteractionsError, "byte limit"):
            interactions.parse_response(response(), MODEL)
        huge = bytearray(PNG)
        huge[16:20] = (20000).to_bytes(4, "big")
        part = {"type": "image", "mime_type": "image/png", "data": base64.b64encode(huge).decode("ascii")}
        with self.assertRaisesRegex(interactions.InteractionsError, "invalid image"):
            interactions.parse_response(response([part]), MODEL)

    def test_complete_png_jpeg_webp_containers_have_actual_metadata(self):
        for raw, mime in ((PNG, "image/png"), (JPEG, "image/jpeg"), (WEBP, "image/webp")):
            with self.subTest(mime=mime):
                data, details, _ = interactions.parse_response(response([{"type": "image", "mime_type": mime, "data": base64.b64encode(raw).decode("ascii")}]), MODEL)
                self.assertEqual(data, raw)
                self.assertEqual(details["actual_mime"], mime)
                self.assertEqual((details["actual_width"], details["actual_height"]), (1, 1))

    def test_rejects_header_only_truncated_bad_crc_and_bad_riff_containers(self):
        bad_crc = bytearray(PNG)
        bad_crc[29] ^= 1
        bad_riff = bytearray(WEBP)
        bad_riff[4:8] = (1).to_bytes(4, "little")
        cases = [(PNG[:33], "image/png"), (PNG[:-12], "image/png"), (bytes(bad_crc), "image/png"), (PNG + b"trailing", "image/png"), (JPEG[:-2], "image/jpeg"), (WEBP[:-1], "image/webp"), (bytes(bad_riff), "image/webp")]
        for raw, mime in cases:
            with self.subTest(mime=mime, length=len(raw)), self.assertRaises(interactions.InteractionsError):
                interactions.parse_response(response([{"type": "image", "mime_type": mime, "data": base64.b64encode(raw).decode("ascii")}]), MODEL)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="nb21-adapter-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / "output.jpg"

    def run_response(self, payload, **options):
        with patch.object(cli, "http_request", return_value=(200, payload, {})) as http:
            result = cli.run_gemini("edit", MODEL, options.get("aspect", "1:1"), "1K", [], "offline-test-key", self.output, options.get("overwrite", False), False, options.get("base"))
        return result, http

    def test_preserves_selected_route_revision_and_inline_contract(self):
        result, http = self.run_response(response(), base="https://custom.example/v1beta/")
        self.assertEqual(http.call_count, 1)
        self.assertEqual(http.call_args.args[0], "https://custom.example/v1beta/interactions")
        headers = http.call_args.kwargs["headers"]
        self.assertEqual(headers["x-goog-api-key"], "offline-test-key")
        self.assertEqual(headers["Api-Revision"], "2026-05-20")
        self.assertEqual(http.call_args.kwargs["max_response_bytes"], interactions.MAX_RESPONSE_BYTES)
        body = json.loads(http.call_args.kwargs["body"])
        self.assertFalse(body["store"])
        self.assertFalse(body["background"])
        self.assertFalse(body["stream"])
        self.assertEqual(body["response_format"]["delivery"], "inline")
        self.assertEqual(result["provider"], "gemini")
        self.assertEqual(Path(result["image"]).suffix, ".png")
        self.assertEqual(Path(result["image"]).read_bytes(), PNG)
        self.assertEqual(result["actual_mime"], "image/png")
        self.assertEqual(result["model_evidence"], "provider_response")
        self.assertEqual(result["validation_level"], "bounded_headers_and_container")

    def test_multiple_references_are_materialized_once_and_keep_order(self):
        first = self.root / "first.png"
        second = self.root / "second.png"
        first.write_bytes(PNG)
        second.write_bytes(PNG)
        with patch.object(cli, "http_request", return_value=(200, response(), {})) as http, patch.object(cli, "load_interactions_reference", wraps=cli.load_interactions_reference) as load:
            cli.run_gemini("edit", MODEL, "1:1", "1K", [str(first), str(second)], "offline-key", self.output, False, False)
        self.assertEqual([c.args[0] for c in load.call_args_list], [str(first), str(second)])
        self.assertEqual(len(json.loads(http.call_args.kwargs["body"])["input"]), 3)

    def test_invalid_response_never_commits_files(self):
        valid = response()["steps"][0]["content"][0]
        for payload in (response(status="failed"), response([]), response([valid, valid]), response([{**valid, "mime_type": "image/jpeg"}]), response([{**valid, "data": "broken"}])):
            with self.subTest(payload=payload), self.assertRaises(cli.ImageGenError):
                self.run_response(payload)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_wrong_actual_aspect_is_rejected_before_output(self):
        with self.assertRaisesRegex(cli.ImageGenError, "was not saved"):
            self.run_response(response(), aspect="3:2")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_http_failure_does_not_fallback_or_write(self):
        with patch.object(cli, "http_request", side_effect=cli.ImageGenError("HTTP 429")) as http, self.assertRaisesRegex(cli.ImageGenError, "HTTP 429"):
            cli.run_gemini("edit", MODEL, "1:1", "1K", [], "offline-key", self.output, False, False)
        http.assert_called_once()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_key_fails_without_network_or_output(self):
        with patch.object(cli, "http_request", side_effect=AssertionError("no request")), patch.object(cli, "load_interactions_reference", side_effect=AssertionError("no ref fetch")), self.assertRaisesRegex(cli.ImageGenError, "key is missing"):
            cli.run_gemini("edit", MODEL, "1:1", "1K", ["https://never.fetch/ref.png"], None, self.output, False, False)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_atomic_commit_failure_keeps_existing_output_and_cleans_temporary(self):
        target = self.output.with_suffix(".png")
        target.write_bytes(b"existing")
        with patch.object(cli.os, "replace", side_effect=OSError("synthetic failed commit")), self.assertRaisesRegex(cli.ImageGenError, "Cannot save"):
            self.run_response(response(), overwrite=True)
        self.assertEqual(target.read_bytes(), b"existing")
        self.assertEqual(list(self.root.iterdir()), [target])

    def test_output_directory_error_is_structured(self):
        with patch.object(Path, "mkdir", side_effect=PermissionError("synthetic mkdir denial")), self.assertRaisesRegex(cli.ImageGenError, "Cannot save"):
            self.run_response(response())

    def test_cleanup_failure_after_commit_preserves_success_and_saved_path(self):
        original = Path.unlink
        def deny_temporary(path, *args, **kwargs):
            if path.suffix == ".part":
                raise PermissionError("synthetic cleanup denial")
            return original(path, *args, **kwargs)
        with patch.object(Path, "unlink", autospec=True, side_effect=deny_temporary):
            result, _ = self.run_response(response())
        self.assertTrue(result["success"])
        self.assertEqual(Path(result["image"]).read_bytes(), PNG)
        self.assertTrue(any("temporary cleanup failed" in note for note in result["notes"]))

    def test_primary_commit_error_is_preserved_when_cleanup_also_fails(self):
        with patch.object(cli.os, "link", side_effect=OSError("synthetic primary failure")), patch.object(Path, "unlink", side_effect=PermissionError("synthetic cleanup denial")):
            with self.assertRaisesRegex(cli.ImageGenError, "primary failure.*cleanup also failed") as caught:
                self.run_response(response())
        self.assertEqual(str(caught.exception.__cause__), "synthetic primary failure")

    def test_cumulative_reference_limit_is_checked_before_provider_request(self):
        first = self.root / "first.png"
        second = self.root / "second.png"
        first.write_bytes(PNG)
        second.write_bytes(PNG)
        with patch.object(interactions.artifact_ops, "MAX_BYTES", len(PNG) + 8), patch.object(cli, "http_request", side_effect=AssertionError("no provider request")), self.assertRaisesRegex(cli.ImageGenError, "cumulative"):
            cli.run_gemini("edit", MODEL, "1:1", "1K", [str(first), str(second)], "offline-key", self.output, False, False)
        with patch.object(interactions.artifact_ops, "MAX_BYTES", len(PNG) * 2 - 1), self.assertRaisesRegex(interactions.InteractionsError, "cumulative"):
            interactions.build_request("edit", MODEL, "1:1", "1K", [(PNG, "image/png")] * 2)

    def test_reference_file_data_url_and_remote_reads_are_bounded(self):
        source = self.root / "wrong-extension.jpg"
        source.write_bytes(PNG)
        self.assertEqual(cli.load_interactions_reference(str(source), len(PNG)), (PNG, "image/png"))
        data_url = "data:image/png;base64," + base64.b64encode(PNG).decode("ascii")
        self.assertEqual(cli.load_interactions_reference(data_url, len(PNG)), (PNG, "image/png"))
        with self.assertRaisesRegex(cli.ImageGenError, "byte limit"):
            cli.load_interactions_reference(str(source), len(PNG) - 1)
        with patch.object(cli, "http_request", return_value=(200, PNG, {})) as http:
            self.assertEqual(cli.load_interactions_reference("https://explicit.example/reference.png", len(PNG)), (PNG, "image/png"))
        self.assertEqual(http.call_args.kwargs["max_response_bytes"], len(PNG))
        self.assertEqual(http.call_args.kwargs["method"], "GET")
        self.assertNotIn("x-goog-api-key", http.call_args.kwargs["headers"])

    def test_nonregular_reference_is_rejected_without_reading(self):
        with self.assertRaisesRegex(cli.ImageGenError, "regular image file"):
            cli.load_interactions_reference(str(self.root), 1000)

    def test_run_job_alias_uses_interactions_and_writes_actual_receipt(self):
        args = cli.parse_args(["literal", "--provider", "gemini", "--model", "nano-banana-2.1", "--raw", "--quality", "auto"])
        with patch.object(cli, "env_search_files", return_value=[]), patch.object(cli, "first_env", return_value="offline-key"), patch.object(cli, "resolve_api_base", return_value=(cli.GEMINI_API_BASE, "official")), patch.object(cli, "prepare_output", return_value=(self.output, None)), patch.object(cli, "http_request", return_value=(200, response(model=None), {})) as http, patch.object(cli, "build_identity", return_value={"version": "test"}):
            result = cli.run_job(args)
        self.assertTrue(http.call_args.args[0].endswith("/interactions"))
        receipt = json.loads(Path(result["receipt"]).read_text(encoding="utf-8"))
        self.assertEqual(receipt["provider"], "gemini")
        self.assertEqual(receipt["model_requested"], MODEL)
        self.assertIsNone(receipt["model_reported"])
        self.assertEqual(receipt["model_evidence"], "unknown")
        self.assertEqual((receipt["actual_width"], receipt["actual_height"]), (1, 1))
        self.assertEqual(receipt["actual_mime"], "image/png")
        self.assertEqual(receipt["resolution"], "1k")
        self.assertEqual(receipt["prompt"]["used"], "literal")

    def test_older_model_still_uses_generate_content(self):
        payload = {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": base64.b64encode(PNG).decode("ascii")}}]}}]}
        # The old parser's existing minimum encoded length requires a larger fixture.
        payload["candidates"][0]["content"]["parts"][0]["inlineData"]["data"] = base64.b64encode(varied_png()).decode("ascii")
        payload["candidates"][0]["content"]["parts"].insert(0, {"thought": True, "inlineData": {"mimeType": "image/png", "data": base64.b64encode(varied_png(4)).decode("ascii")}})
        with patch.object(cli, "http_request", return_value=(200, payload, {})) as http:
            result = cli.run_gemini("old", "gemini-3.1-flash-image", "1:1", "1K", [], "offline-key", self.output, False, False)
        self.assertTrue(http.call_args.args[0].endswith("/models/gemini-3.1-flash-image:generateContent"))
        self.assertIn("generationConfig", json.loads(http.call_args.kwargs["body"]))
        self.assertNotIn("Api-Revision", http.call_args.kwargs["headers"])
        self.assertTrue(result["success"])
        self.assertEqual(len(result["images"]), 1)
        self.assertEqual(Path(result["image"]).read_bytes(), varied_png())

    def test_response_byte_budget_is_applied_before_json_decode(self):
        class Reply(io.BytesIO):
            status = 200
            headers = email.message.Message()
        reply = Reply(b"x" * 32)
        with patch.object(cli.urllib.request, "urlopen", return_value=reply), self.assertRaisesRegex(cli.ImageGenError, "byte limit"):
            cli.http_request("https://no-network.example/interactions", max_response_bytes=8)
        self.assertTrue(reply.closed)

    def test_error_response_body_obeys_the_same_byte_budget(self):
        body = io.BytesIO(b"x" * 32)
        error = urllib.error.HTTPError("https://no-network.example/interactions", 429, "synthetic", {}, body)
        with patch.object(cli.urllib.request, "urlopen", side_effect=error), self.assertRaisesRegex(cli.ImageGenError, "HTTP 429: response exceeds"):
            cli.http_request("https://no-network.example/interactions", max_response_bytes=8)
        self.assertEqual(body.tell(), 9)


if __name__ == "__main__":
    unittest.main()
