from __future__ import annotations

import base64
import contextlib
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import artifact_ops as ops

try:
    from PIL import Image
except ImportError:
    Image = None

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aMGQAAAAASUVORK5CYII="
)


class IngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "native-wrong-extension.jpg"
        self.source.write_bytes(PNG)

    def test_ingest_keeps_source_and_uses_actual_format_and_unknown_model(self) -> None:
        result = ops.ingest_artifact(
            self.source, self.root / "store", source_tool="codex.image_gen", requested_model="user-label"
        )
        image = Path(result["image"])
        receipt = json.loads(Path(result["receipt"]).read_text())
        self.assertEqual(image.suffix, ".png")
        self.assertEqual(image.read_bytes(), PNG)
        self.assertEqual(self.source.read_bytes(), PNG)
        self.assertEqual((result["actual_width"], result["actual_height"]), (1, 1))
        self.assertEqual(result["actual_mime"], "image/png")
        self.assertEqual(result["model_calls"], 0)
        self.assertEqual(receipt["source_tool"], "codex.image_gen")
        self.assertEqual(receipt["model_requested"], "user-label")
        self.assertIsNone(receipt["model_reported"])
        self.assertEqual(receipt["model_evidence"], "unknown")
        self.assertNotIn(str(self.root), Path(result["receipt"]).read_text())

    def test_concurrent_identical_ingest_deduplicates_without_clobbering_receipt(self) -> None:
        store = self.root / "store"
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: ops.ingest_artifact(self.source, store), range(4)))
        self.assertEqual(len({r["image"] for r in results}), 1)
        self.assertEqual(len(list((store / "images").glob("*.png"))), 1)
        self.assertEqual(sum(not r["deduplicated"] for r in results), 1)
        self.assertEqual(json.loads(Path(results[0]["receipt"]).read_text())["sha256"], results[0]["sha256"])

    def test_ingest_rejects_nonimage_and_oversized_header(self) -> None:
        self.source.write_bytes(b"not an image")
        with self.assertRaises(ops.ArtifactError):
            ops.ingest_artifact(self.source, self.root / "store")
        data = bytearray(PNG)
        data[16:20] = (100000).to_bytes(4, "big")
        self.source.write_bytes(data)
        with self.assertRaises(ops.ArtifactError):
            ops.ingest_artifact(self.source, self.root / "store")

    def test_ingest_does_not_require_pillow_or_scan_siblings(self) -> None:
        (self.root / "private.txt").write_text("unrelated")
        with patch.object(ops, "_pillow", side_effect=AssertionError("must stay stdlib")):
            result = ops.ingest_artifact(self.source, self.root / "store")
        self.assertTrue(Path(result["image"]).is_file())
        self.assertFalse((self.root / "store" / "private.txt").exists())

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires POSIX FIFO")
    def test_fifo_is_rejected_without_waiting_for_a_writer(self) -> None:
        fifo = self.root / "source.fifo"
        os.mkfifo(fifo)
        with self.assertRaises(ops.ArtifactError):
            ops.ingest_artifact(fifo, self.root / "store")


@unittest.skipIf(Image is None, "optional Pillow export dependency is not installed")
class ExportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "original.png"
        image = Image.new("RGBA", (80, 40), (255, 0, 0, 255))
        image.paste((0, 255, 0, 0), (40, 0, 80, 40))
        image.save(self.source)
        self.original = self.source.read_bytes()

    def test_avatar_exact_jpeg_white_background_and_derived_receipt(self) -> None:
        result = ops.export_artifact(
            self.source, self.root / "avatar.jpg", width=256, height=256,
            format="jpeg", fit="contain", metadata={"source_id": "images/original.png"}
        )
        with Image.open(result["image"]) as image:
            self.assertEqual(image.size, (256, 256))
            self.assertEqual(image.format, "JPEG")
            self.assertTrue(all(value > 245 for value in image.getpixel((0, 0))))
        receipt = json.loads(Path(result["receipt"]).read_text())
        self.assertEqual(receipt["derived_from"], "images/original.png")
        self.assertEqual(receipt["artifact_kind"], "export")
        self.assertEqual(receipt["model_calls"], 0)
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_banner_exact_png_preserves_transparency(self) -> None:
        result = ops.export_artifact(
            self.source, self.root / "banner.png", width=1372, height=560,
            format="png", fit="contain", background="transparent"
        )
        with Image.open(result["image"]) as image:
            self.assertEqual(image.size, (1372, 560))
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.convert("RGBA").getpixel((1371, 0))[3], 0)

    def test_cover_uses_explicit_focus_and_webp_keeps_alpha(self) -> None:
        result = ops.export_artifact(
            self.source, self.root / "focused.webp", width=40, height=40,
            format="webp", fit="cover", focus_x=1, background="transparent"
        )
        with Image.open(result["image"]) as image:
            self.assertEqual(image.size, (40, 40))
            self.assertEqual(image.format, "WEBP")
            self.assertEqual(image.convert("RGBA").getpixel((39, 20))[3], 0)

    def test_repeat_exports_version_and_never_replace_original(self) -> None:
        target = self.root / "out.png"
        a = ops.export_artifact(self.source, target, width=64, height=64)
        b = ops.export_artifact(self.source, target, width=32, height=32)
        self.assertNotEqual(a["image"], b["image"])
        with Image.open(a["image"]) as image:
            self.assertEqual(image.size, (64, 64))
        with self.assertRaises(ops.ArtifactError):
            ops.export_artifact(self.source, self.source, width=32, height=32, overwrite=True)

    def test_misnamed_source_cannot_be_overwritten_by_receipt(self) -> None:
        source = self.root / "misnamed.json"
        source.write_bytes(self.original)
        with self.assertRaises(ops.ArtifactError):
            ops.export_artifact(source, self.root / "misnamed.png", width=32, height=32, overwrite=True)
        self.assertEqual(source.read_bytes(), self.original)

    def test_invalid_or_resource_heavy_request_writes_no_output(self) -> None:
        target = self.root / "invalid.png"
        for kwargs in [
            {"width": 0, "height": 256}, {"width": True, "height": 256},
            {"width": 16000, "height": 16000},
            {"width": 20, "height": 20, "format": "gif"},
            {"width": 20, "height": 20, "fit": "stretch"},
            {"width": 20, "height": 20, "focus_x": float("nan")},
        ]:
            with self.subTest(kwargs=kwargs), self.assertRaises(ops.ArtifactError):
                ops.export_artifact(self.source, target, **kwargs)
        self.assertFalse(target.exists())

    def test_receipt_failure_rolls_back_existing_target(self) -> None:
        target = self.root / "out.png"
        old = ops.export_artifact(self.source, target, width=16, height=16)
        old_image, old_receipt = target.read_bytes(), Path(old["receipt"]).read_bytes()
        real_replace = ops.os.replace

        def failing_replace(source, destination):
            if Path(destination) == Path(old["receipt"]) and str(source).endswith(".tmp"):
                raise OSError("simulated receipt commit failure")
            return real_replace(source, destination)

        with patch.object(ops.os, "replace", side_effect=failing_replace):
            with self.assertRaises(ops.ArtifactError):
                ops.export_artifact(self.source, target, width=32, height=32, overwrite=True)
        self.assertEqual(target.read_bytes(), old_image)
        self.assertEqual(Path(old["receipt"]).read_bytes(), old_receipt)

    def test_failed_restoration_reports_and_preserves_recovery_copy(self) -> None:
        target = self.root / "out.png"
        old = ops.export_artifact(self.source, target, width=16, height=16)
        original = target.read_bytes()
        real_replace = ops.os.replace
        calls = 0

        def failing_replace(source, destination):
            nonlocal calls
            calls += 1
            if calls >= 2:
                raise OSError("simulated write and restore failure")
            return real_replace(source, destination)

        with patch.object(ops.os, "replace", side_effect=failing_replace):
            with self.assertRaises(ops.ArtifactError) as caught:
                ops.export_artifact(self.source, target, width=32, height=32, overwrite=True)
        self.assertEqual(caught.exception.code, "ARTIFACT_COMMIT_FAILED")
        recovery = Path(str(caught.exception).split("recovery copy: ", 1)[1])
        self.assertTrue(recovery.is_file())
        self.assertEqual(recovery.read_bytes(), original)
        self.assertTrue(Path(old["receipt"]).is_file())

    def test_resource_slot_is_held_until_commit(self) -> None:
        real_lock = ops._directory_lock

        @contextlib.contextmanager
        def inspect_lock(directory):
            one = ops._EXPORT_SLOTS.acquire(blocking=False)
            two = ops._EXPORT_SLOTS.acquire(blocking=False)
            if one:
                ops._EXPORT_SLOTS.release()
            if two:
                ops._EXPORT_SLOTS.release()
            self.assertTrue(one)
            self.assertFalse(two, "the export must still own a slot while awaiting commit")
            with real_lock(directory):
                yield

        with patch.object(ops, "_directory_lock", side_effect=inspect_lock):
            ops.export_artifact(self.source, self.root / "out.png", width=32, height=32)

    def test_export_drops_private_source_metadata(self) -> None:
        from PIL.PngImagePlugin import PngInfo
        info = PngInfo()
        info.add_text("private", "private source annotation")
        with Image.open(self.source) as image:
            image.save(self.source, pnginfo=info)
        result = ops.export_artifact(self.source, self.root / "clean.png", width=32, height=32,
                                     metadata={"source_id": str(self.source), "private": "no copy"})
        with Image.open(result["image"]) as image:
            self.assertNotIn("private", image.info)
        receipt = Path(result["receipt"]).read_text()
        self.assertNotIn("no copy", receipt)
        self.assertNotIn(str(self.root), receipt)

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink")
    def test_symlink_receipt_never_overwrites_an_unrelated_file(self) -> None:
        private = self.root / "private.json"
        private.write_text("unrelated")
        target = self.root / "out.png"
        try:
            target.with_suffix(".json").symlink_to(private)
        except OSError:
            self.skipTest("symlink creation not permitted on this host")
        with self.assertRaises(ops.ArtifactError):
            ops.export_artifact(self.source, target, width=32, height=32, overwrite=True)
        self.assertEqual(private.read_text(), "unrelated")
        self.assertFalse(target.exists())


class OptionalDependencyTests(unittest.TestCase):
    def test_missing_codec_is_explicit_and_never_installs_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.png"
            source.write_bytes(PNG)
            with patch.object(ops, "_pillow", side_effect=ops.ArtifactError(
                "install optional artifact requirements", code="OPTIONAL_DEPENDENCY_MISSING"
            )):
                with self.assertRaises(ops.ArtifactError) as error:
                    ops.export_artifact(source, Path(tmp) / "out.png", width=16, height=16)
            self.assertEqual(error.exception.code, "OPTIONAL_DEPENDENCY_MISSING")


if __name__ == "__main__":
    unittest.main()
