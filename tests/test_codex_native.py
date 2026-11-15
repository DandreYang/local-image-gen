"""Zero-quota tests for Codex's native synchronous Images transport."""
from __future__ import annotations

import base64
import email.message
import http.client
import io
import json
import os
import struct
import sys
import tempfile
import unittest
import urllib.error
import uuid
import zlib
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
with tempfile.TemporaryDirectory(prefix="codex-images-import-") as _import_root, patch.dict(os.environ, {
    "LOCAL_IMAGE_GEN_HOME": str(Path(_import_root) / "share"),
    "LOCAL_IMAGE_GEN_OUTPUTS": str(Path(_import_root) / "outputs"),
    "LOCAL_IMAGE_GEN_STUDIO_OUTPUTS": str(Path(_import_root) / "studio"),
}):
    import local_image_gen as cli
    import codex_images as native


def png(width=1, height=1):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    rows = b"".join(b"\0" + bytes(width * 3) for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


PNG = png()
WEBP = base64.b64decode("UklGRjQAAABXRUJQVlA4ICgAAACQAQCdASoBAAEAAUAmJZACdLoAA5gA/vSIh/VcnYnxw/ubHOLZDAAA")
MODEL = "codex-native-default"


def response(data=None, **changes):
    payload = {"created": 123, "data": data if data is not None else [{
        "b64_json": base64.b64encode(PNG).decode("ascii"), "generation_id": "not-a-model-id",
    }]}
    payload.update(changes)
    return payload


class ContractTests(unittest.TestCase):
    def test_minimal_generation_body_preserves_auto(self):
        body = native.build_request("literal", "1024x1024", "auto", [])
        self.assertEqual(body, {"model": "gpt-image-2", "prompt": "literal", "background": "opaque", "quality": "auto", "size": "1024x1024"})
        self.assertTrue({"n", "output_format", "response_format", "stream", "tools"}.isdisjoint(body))

    def test_edit_body_encodes_references_in_order(self):
        body = native.build_request("edit", "auto", "high", [(PNG, "image/png"), (PNG, "image/png")])
        self.assertEqual(body["images"], [{"image_url": "data:image/png;base64," + base64.b64encode(PNG).decode("ascii")}] * 2)
        with self.assertRaisesRegex(native.CodexImagesError, "5 reference"):
            native.build_request("edit", "auto", "high", [(PNG, "image/png")] * 6)

    def test_response_model_is_unknown_unless_explicitly_reported(self):
        data, details, reported = native.parse_response(response())
        self.assertEqual(data, PNG)
        self.assertEqual((details["actual_width"], details["actual_height"], details["actual_mime"]), (1, 1, "image/png"))
        self.assertIsNone(reported)
        self.assertEqual(native.parse_response(response(model="opaque-service-build"))[2], "opaque-service-build")

    def test_rejects_missing_multi_url_invalid_base64_and_bad_containers(self):
        invalid = [None, {}, response(data=[]), response(data=[{}, {}]), response(data=[{"url": "https://invalid.example/image.png"}]), response(data=[{"b64_json": "@@"}]), response(data=[{"b64_json": base64.b64encode(b"broken").decode()}]), response(error={"message": "failure"}), response(model=123)]
        for payload in invalid:
            with self.subTest(payload=payload), self.assertRaises(native.CodexImagesError):
                native.parse_response(payload)

    def test_inline_byte_limit_is_checked_before_and_after_decoding(self):
        with patch.object(native, "MAX_IMAGE_BYTES", 1):
            with self.assertRaisesRegex(native.CodexImagesError, "byte limit"):
                native.parse_response(response())
        with patch.object(native, "MAX_IMAGE_BYTES", len(PNG) - 1), patch.object(native.gemini_interactions.artifact_ops, "MAX_BYTES", len(PNG) - 1):
            with self.assertRaisesRegex(native.CodexImagesError, "byte limit"):
                native.parse_response(response())


class NativeRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="codex-images-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {
            "LOCAL_IMAGE_GEN_HOME": str(self.root / "share"),
            "LOCAL_IMAGE_GEN_OUTPUTS": str(self.root / "outputs"),
            "LOCAL_IMAGE_GEN_STUDIO_OUTPUTS": str(self.root / "studio"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.auth = patch.object(cli, "refresh_codex_auth", return_value=("dummy-token", "dummy-account", "subscription"))
        self.auth_mock = self.auth.start()
        self.addCleanup(self.auth.stop)
        self.output = self.root / "result.png"

    def run_native(self, images=(), dry_run=False, **kwargs):
        return cli.run_codex("literal", MODEL, "1024x1024", "auto", images, self.output, False, dry_run, **kwargs)

    def test_generation_sends_official_endpoint_and_headers_without_responses_fallback(self):
        with patch.object(cli, "http_request", return_value=(200, response(), {"x-codex-imagegen-request-id": "fixture-request"})) as http, patch.object(cli, "stream_codex_image", side_effect=AssertionError("no SSE")):
            result = self.run_native()
        args, kwargs = http.call_args
        self.assertEqual(args, ("https://chatgpt.com/backend-api/codex/images/generations",))
        self.assertEqual(json.loads(kwargs["body"]), native.build_request("literal", "1024x1024", "auto", []))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer dummy-token")
        self.assertEqual(kwargs["headers"]["ChatGPT-Account-ID"], "dummy-account")
        self.assertEqual(kwargs["headers"]["originator"], "codex_cli_rs")
        self.assertEqual(kwargs["headers"]["Accept"], "application/json")
        self.assertEqual(kwargs["headers"]["User-Agent"], "codex_cli_rs/0.0.0")
        uuid.UUID(kwargs["headers"]["x-codex-image-turn-id"])
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["max_response_bytes"], native.MAX_RESPONSE_BYTES)
        self.assertEqual(Path(result["image"]).read_bytes(), PNG)
        self.assertIsNone(result["model_reported"])
        self.assertEqual(result["model_evidence"], "unknown")
        self.assertEqual(result["image_request_id"], "fixture-request")
        self.assertEqual(result["quality"], "auto")

    def test_edit_reads_explicit_reference_only_after_auth(self):
        source = self.root / "reference.png"
        source.write_bytes(PNG)
        with patch.object(cli, "http_request", return_value=(200, response(model="opaque-service-build"), {})) as http:
            result = self.run_native([str(source)])
        self.assertEqual(http.call_args.args[0], "https://chatgpt.com/backend-api/codex/images/edits")
        self.assertEqual(json.loads(http.call_args.kwargs["body"])["images"][0]["image_url"], "data:image/png;base64," + base64.b64encode(PNG).decode())
        self.assertEqual(result["model_reported"], "opaque-service-build")
        self.assertEqual(result["model_evidence"], "provider_response")

    def test_output_suffix_follows_validated_bytes_without_claiming_png(self):
        with patch.object(cli, "http_request", return_value=(200, response(data=[{"b64_json": base64.b64encode(WEBP).decode()}]), {})):
            result = self.run_native()
        self.assertEqual(result["actual_mime"], "image/webp")
        self.assertEqual(Path(result["image"]), self.output.with_suffix(".webp"))
        self.assertFalse(self.output.exists())

    def test_missing_auth_is_structured_before_reference_read(self):
        self.auth_mock.side_effect = cli.ImageGenError("Missing Codex login")
        with patch.object(cli, "load_interactions_reference", side_effect=AssertionError("no reference read")), patch.object(cli, "http_request", side_effect=AssertionError("no network")):
            with self.assertRaisesRegex(cli.ImageGenError, "Missing Codex login"):
                self.run_native(["/never/read.png"])
        self.assertFalse(self.output.exists())

    def test_dry_run_omits_references_and_never_reads_auth_or_http(self):
        self.auth_mock.side_effect = AssertionError("no auth read")
        with patch.object(cli, "load_interactions_reference", side_effect=AssertionError("no image read")), patch.object(cli, "http_request", side_effect=AssertionError("no network")):
            result = self.run_native(["/never/read.png"], dry_run=True)
        self.assertEqual(result["endpoint"], "https://chatgpt.com/backend-api/codex/images/edits")
        self.assertEqual(result["model_selection"], "provider_default")
        self.assertEqual(result["model_display_name"], cli.MODEL_CATALOG[MODEL]["display_name"])
        self.assertEqual(result["model_wire"], "gpt-image-2")
        self.assertEqual(result["image_family_evidence"], "official_announcement")
        self.assertTrue(result["reference_data_omitted"])
        self.assertEqual(result["image_count"], 1)
        self.assertNotIn("/never/read.png", json.dumps(result))
        self.assertNotIn("images", result["request"])
        self.assertFalse(self.output.exists())

    def test_failed_and_invalid_responses_never_save_or_fallback(self):
        for payload in (response(data=[]), response(data=[{"url": "https://invalid.example/image"}]), response(data=[{"b64_json": "invalid"}])):
            with self.subTest(payload=payload), patch.object(cli, "http_request", return_value=(200, payload, {})) as http, patch.object(cli, "stream_codex_image", side_effect=AssertionError("no fallback")):
                with self.assertRaises(cli.ImageGenError):
                    self.run_native()
                self.assertEqual(http.call_count, 1)
                self.assertEqual(list(self.root.glob("result*")), [])
        with patch.object(cli, "http_request", side_effect=cli.ImageGenError("HTTP 401: expired")) as http, patch.object(cli, "stream_codex_image", side_effect=AssertionError("no fallback")):
            with self.assertRaisesRegex(cli.ImageGenError, "401"):
                self.run_native()
            self.assertEqual(http.call_count, 1)
        self.assertEqual(list(self.root.glob("result*")), [])

    def test_wrong_aspect_does_not_publish_image(self):
        encoded = base64.b64encode(png(1, 2)).decode()
        with patch.object(cli, "http_request", return_value=(200, response(data=[{"b64_json": encoded}]), {})):
            with self.assertRaisesRegex(cli.ImageGenError, "aspect"):
                self.run_native(requested_aspect="1:1")
        self.assertEqual(list(self.root.glob("result*")), [])

    def test_atomic_publish_failure_preserves_existing_file_and_cleans_parts(self):
        self.output.write_bytes(b"existing")
        with patch.object(cli, "http_request", return_value=(200, response(), {})), patch.object(cli.os, "link", side_effect=OSError("fixture publication failure")):
            with self.assertRaisesRegex(cli.ImageGenError, "Cannot save Codex Images"):
                self.run_native()
        self.assertEqual(self.output.read_bytes(), b"existing")
        self.assertEqual(list(self.root.glob(".codex-image-*")), [])
        self.assertFalse(self.output.with_suffix(".json").exists())

    def test_native_facts_survive_receipt_without_inventing_reported_identity(self):
        with patch.object(cli, "http_request", return_value=(200, response(), {})):
            result = self.run_native()
        cli.write_job_receipt(result)
        receipt = json.loads(self.output.with_suffix(".json").read_text(encoding="utf-8"))
        for source in (result, receipt):
            self.assertEqual(source["model_requested"], MODEL)
            self.assertEqual(source["model_selection"], "provider_default")
            self.assertEqual(source["model_display_name"], cli.MODEL_CATALOG[MODEL]["display_name"])
            self.assertEqual(source["model_wire"], "gpt-image-2")
            self.assertEqual(source["model_transport"], "codex_images")
            self.assertEqual(source["image_family"], "gpt-image-2.6")
            self.assertEqual(source["image_family_evidence"], "official_announcement")
            self.assertIsNone(source["model_reported"])
            self.assertEqual(source["model_evidence"], "unknown")
            self.assertIs(source["real_generation_verified"], False)
            self.assertEqual(source["actual_mime"], "image/png")

    def test_reference_http_and_aggregate_budgets(self):
        reference_url = "https://invalid.example/reference"
        with patch.object(cli, "http_request", return_value=(200, PNG, {})) as http:
            data, mime = cli.load_interactions_reference(reference_url, 1024, route_label="Codex Images")
        self.assertEqual((data, mime), (PNG, "image/png"))
        self.assertEqual(http.call_args.kwargs["max_response_bytes"], 1024)
        with patch.object(cli, "load_interactions_reference", side_effect=[(PNG, "image/png"), cli.ImageGenError("cumulative local byte limit")]) as reader, patch.object(cli, "http_request", side_effect=AssertionError("no generation")):
            with self.assertRaisesRegex(cli.ImageGenError, "cumulative"):
                self.run_native(["first", "second"])
        self.assertEqual(reader.call_args_list[1].args[1], native.MAX_IMAGE_BYTES - len(PNG))

    def test_explicit_legacy_model_keeps_responses_route(self):
        with patch.object(cli, "http_request", side_effect=AssertionError("no native images")):
            result = cli.run_codex("literal", "gpt-image-2", "1024x1024", "high", [], self.output, False, True)
        self.assertEqual(result["endpoint"], cli.CODEX_RESPONSES_ENDPOINT)
        self.assertEqual(result["request"]["response_model"], cli.CODEX_RESPONSE_MODEL)
        self.assertNotIn("model_transport", result)

    def test_auto_route_uses_native_default_and_preserves_auto_quality(self):
        args = cli.parse_args(["literal", "--provider", "auto", "--dry-run", "--raw", "--output", str(self.output), "--base-url", "https://invalid.example/proxy"])
        with patch.object(cli, "env_search_files", return_value=[]), patch.object(cli, "list_provider_status", return_value=[{"provider": "codex", "subscription": True, "api_key": False}]), patch.object(cli, "http_request", side_effect=AssertionError("no network")):
            result = cli.run_job(args)
        self.assertEqual(result["model_requested"], MODEL)
        self.assertEqual(result["endpoint"], "https://chatgpt.com/backend-api/codex/images/generations")
        self.assertEqual(result["request"]["quality"], "auto")

    def test_aliases_resolve_native_and_explicit_api_route_is_preserved(self):
        for alias in ("codex-image", "gpt-image", "codex-image-latest"):
            with self.subTest(alias=alias):
                result = cli.run_codex("literal", alias, "1024x1024", "auto", [], self.output, False, True)
                self.assertEqual(result["model_requested"], MODEL)
                self.assertEqual(result["model_transport"], "codex_images")
        args = cli.parse_args(["literal", "--provider", "openai", "--model", "gpt-image-2", "--dry-run", "--raw", "--output", str(self.output)])
        with patch.object(cli, "env_search_files", return_value=[]), patch.object(cli, "first_env", return_value=None), patch.object(cli, "lookup_env", return_value=None), patch.object(cli, "http_request", side_effect=AssertionError("no network")):
            result = cli.run_job(args)
        self.assertEqual(result["provider"], "openai")
        self.assertEqual(result["model_requested"], "gpt-image-2")
        self.assertEqual(result["endpoint"], "https://api.openai.com/v1/images/generations")
        self.assertNotIn("model_transport", result)

    def test_native_model_never_routes_to_api_key_provider(self):
        rows = [{"provider": "codex", "subscription": False, "api_key": False}, {"provider": "openai", "subscription": False, "api_key": True}]
        with patch.object(cli, "list_provider_status", return_value=rows):
            with self.assertRaises(cli.ImageGenError):
                cli.choose_auto_provider(MODEL, [])
            self.assertEqual(cli.choose_auto_provider("gpt-image-2", []), "openai")

    def test_native_http_disables_redirects_and_bounds_body(self):
        headers = email.message.Message()
        headers["Content-Type"] = "application/json"
        raw = io.BytesIO(json.dumps(response()).encode())
        raw.headers = headers
        raw.status = 200
        with patch.object(cli.urllib.request, "build_opener") as build_opener, patch.object(cli.urllib.request, "urlopen", side_effect=AssertionError("default redirects disabled")):
            build_opener.return_value.open.return_value = raw
            cli.http_request(native.BASE_URL + "/images/generations", headers={"Authorization": "Bearer dummy-token"}, body=b"{}", max_response_bytes=1024, allow_redirects=False)
        handler = build_opener.call_args.args[0]
        self.assertIsNone(handler.redirect_request(None, None, 302, "move", {}, "https://invalid.example/leak"))

    def test_native_actual_request_uses_dummy_oauth_and_json_body(self):
        headers = email.message.Message()
        headers["Content-Type"] = "application/json"
        raw = io.BytesIO(json.dumps(response()).encode())
        raw.headers = headers
        raw.status = 200
        with patch.object(cli.urllib.request, "build_opener") as build_opener:
            build_opener.return_value.open.return_value = raw
            self.run_native()
        request = build_opener.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, native.BASE_URL + "/images/generations")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer dummy-token")
        self.assertEqual(request.get_header("Chatgpt-account-id"), "dummy-account")
        self.assertEqual(json.loads(request.data), native.build_request("literal", "1024x1024", "auto", []))

    def test_native_http_rejects_oversized_json_without_saving(self):
        headers = email.message.Message()
        headers["Content-Type"] = "application/json"
        raw = io.BytesIO(b"x" * 17)
        raw.headers = headers
        raw.status = 200
        with patch.object(cli.urllib.request, "build_opener") as build_opener:
            build_opener.return_value.open.return_value = raw
            with self.assertRaisesRegex(cli.ImageGenError, "byte limit"):
                cli.http_request(native.BASE_URL + "/images/generations", max_response_bytes=16, allow_redirects=False)
        self.assertFalse(self.output.exists())

    def test_interrupted_success_and_error_body_reads_are_structured_without_files(self):
        class BrokenStream:
            def __init__(self, error):
                self.error = error

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self, *args):
                raise self.error

            def close(self):
                pass

        for error in (ConnectionResetError("fixture reset"), http.client.IncompleteRead(b"fixture", 10)):
            for is_http_error in (False, True):
                with self.subTest(error=type(error).__name__, is_http_error=is_http_error), patch.object(cli.urllib.request, "build_opener") as opener, patch.object(cli, "stream_codex_image", side_effect=AssertionError("no fallback")):
                    stream = BrokenStream(error)
                    if is_http_error:
                        opener.return_value.open.side_effect = urllib.error.HTTPError(native.BASE_URL, 401, "fixture denial", {}, stream)
                    else:
                        opener.return_value.open.return_value = stream
                    with self.assertRaisesRegex(cli.ImageGenError, "Cannot read Codex Images response") as caught:
                        self.run_native()
                    self.assertIn(str(error), str(caught.exception))
                    self.assertEqual(opener.return_value.open.call_count, 1)
                    self.assertEqual(list(self.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
