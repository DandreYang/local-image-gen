"""Exercise local candidate archives without accounts, installers, or models."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import struct
import sys
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("candidate_under_test", ROOT / "scripts/build_local_candidate.py")
candidate = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = candidate
SPEC.loader.exec_module(candidate)

# Deliberately independent of the implementation's allowlist.
EXPECTED = {
    ".env.example",
    "scripts/local_image_gen.py", "scripts/prompt_compile.py", "scripts/studio_report.py",
    "scripts/image_contract.py", "scripts/artifact_ops.py", "scripts/build_local_candidate.py",
    "scripts/gemini_interactions.py",
    "scripts/codex_images.py",
    "studio/server.py", "studio/director.py", "studio/job.py", "studio/templates.py",
    "studio/snippets.py", "studio/store_lease.py",
    "contracts/image-capabilities.v1.json", "contracts/studio-workflow.v1.schema.json",
    "studio/client/index.html", "studio/client/assets/index-fixture.js",
    "studio/client/assets/index-fixture.css", "studio/client/assets/deep-space-grid.png",
    "CHANGELOG.md", "LICENSE", "requirements-artifacts.txt", "SKILL.md", "README.md",
    "README.zh-CN.md", "install.sh", "references/prompts.md", "references/providers.md",
    "docs/local-artifacts.md", "docs/local-candidate.md",
}
MANIFEST = "local-image-gen/candidate-manifest.json"


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / "source with spaces"
        self.root.mkdir()
        for relative in EXPECTED:
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(("uncommitted fixture bytes: " + relative + "\n").encode())
        (self.root / "studio/client/index.html").write_text(
            '<script type="module" src="/assets/index-fixture.js"></script>\n'
            '<link rel="stylesheet" href="/assets/index-fixture.css">\n')
        self.output = self.base / "candidate.zip"

    def build(self, output=None):
        return candidate.build_candidate(self.root, output or self.output)

    def rewrite(self, transform):
        with zipfile.ZipFile(self.output) as archive:
            entries = [(info, archive.read(info)) for info in archive.infolist()]
        entries = transform(entries)
        changed = self.base / "changed.zip"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(changed, "w") as archive:
                for info, data in entries:
                    archive.writestr(info, data)
        return changed

    def test_roundtrip_preserves_required_untracked_runtime_bytes(self):
        result = self.build()
        verified = candidate.verify_candidate(self.output)
        self.assertEqual(result["candidate_id"], verified["candidate_id"])
        self.assertEqual(result["sha256"], verified["sha256"])
        self.assertEqual(verified["file_count"], len(EXPECTED))
        with zipfile.ZipFile(self.output) as archive:
            names = set(archive.namelist())
            self.assertEqual(names, {"local-image-gen/" + p for p in EXPECTED} | {MANIFEST})
            for relative in EXPECTED:
                self.assertEqual(archive.read("local-image-gen/" + relative), (self.root / relative).read_bytes())
            manifest = json.loads(archive.read(MANIFEST))
        self.assertIsNone(manifest["source_build_identity"]["head"])
        self.assertEqual(manifest["packaged_runtime_identity"], {"revision": None, "channel": "packaged"})
        self.assertEqual(manifest["verification"], "integrity_only_not_a_signature")

    def test_same_payload_reproduces_archive_despite_mtimes_and_modes(self):
        first = self.build()
        for relative in EXPECTED:
            os.utime(self.root / relative, (1_700_000_001, 1_700_000_001))
            (self.root / relative).chmod(0o600)
        second_path = self.base / "second.zip"
        second = self.build(second_path)
        self.assertEqual(first["candidate_id"], second["candidate_id"])
        self.assertEqual(self.output.read_bytes(), second_path.read_bytes())
        with zipfile.ZipFile(self.output) as archive:
            self.assertEqual(archive.getinfo("local-image-gen/install.sh").external_attr >> 16, stat.S_IFREG | 0o755)
            self.assertEqual(archive.getinfo("local-image-gen/LICENSE").external_attr >> 16, stat.S_IFREG | 0o644)

    def test_credential_outputs_tests_and_stale_assets_are_excluded(self):
        for relative in [".env", ".git/auth", "auth.json", "outputs/private.png", "scripts/secrets.py",
                         "tests/test_private.py", "prototypes/report.txt", "references/private.json",
                         "studio/client/assets/index-stale.js", "studio/client/assets/customer.png"]:
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"DO-NOT-PACK-PRIVATE-FIXTURE")
        self.build()
        with zipfile.ZipFile(self.output) as archive:
            self.assertEqual(len(archive.namelist()), len(EXPECTED) + 1)
            self.assertFalse(any(b"DO-NOT-PACK" in archive.read(name) for name in archive.namelist()))

    def test_source_symlink_hardlink_and_missing_are_rejected(self):
        license_path = self.root / "LICENSE"
        license_path.unlink()
        outside = self.base / "outside"
        outside.write_text("private fixture")
        license_path.symlink_to(outside)
        with self.assertRaises(candidate.CandidateError):
            self.build()
        license_path.unlink()
        os.link(outside, license_path)
        with self.assertRaises(candidate.CandidateError):
            self.build()
        license_path.unlink()
        with self.assertRaises(candidate.CandidateError):
            self.build()
        self.assertFalse(self.output.exists())

    def test_source_parent_symlink_is_rejected(self):
        original = self.root / "references"
        moved = self.root / "references-real"
        original.rename(moved)
        original.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(candidate.CandidateError):
            self.build()

    def test_source_change_after_read_prevents_publish(self):
        original_read = candidate._read_source
        changed = False
        def read(root, relative):
            nonlocal changed
            result = original_read(root, relative)
            if relative == "LICENSE" and not changed:
                changed = True
                (root / relative).write_bytes(b"changed after snapshot")
            return result
        with patch.object(candidate, "_read_source", side_effect=read):
            with self.assertRaises(candidate.CandidateError):
                self.build()
        self.assertFalse(self.output.exists())

    def test_windows_build_and_verify_allow_distinct_path_and_fd_change_times(self):
        original_fstat = os.fstat
        def fstat(fd):
            info = original_fstat(fd)
            fields = {name: getattr(info, name) for name in (
                "st_dev", "st_ino", "st_mode", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")}
            fields["st_birthtime_ns"] = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
            fields["st_ctime_ns"] += 1
            return SimpleNamespace(**fields)
        with patch.object(candidate.sys, "platform", "win32"), patch.object(candidate.os, "fstat", side_effect=fstat):
            data, _ = candidate._read_source(self.root, "LICENSE")
            built = self.build()
            verified = candidate.verify_candidate(self.output)
        self.assertEqual(data, (self.root / "LICENSE").read_bytes())
        self.assertEqual(built["sha256"], verified["sha256"])
        self.assertEqual(verified["file_count"], len(EXPECTED))

    def test_zip_descriptor_change_time_during_verification_is_rejected(self):
        self.build()
        original_fstat = os.fstat
        calls = 0
        def fstat(fd):
            nonlocal calls
            calls += 1
            info = original_fstat(fd)
            fields = {name: getattr(info, name) for name in (
                "st_dev", "st_ino", "st_mode", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")}
            fields["st_birthtime_ns"] = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
            if calls > 1:
                fields["st_ctime_ns"] += 1
            return SimpleNamespace(**fields)
        with patch.object(candidate.sys, "platform", "win32"), patch.object(candidate.os, "fstat", side_effect=fstat):
            with self.assertRaisesRegex(candidate.CandidateError, "ZIP changed while reading"):
                candidate.verify_candidate(self.output)

    def test_descriptor_change_time_during_read_is_rejected(self):
        original_fstat = os.fstat
        calls = 0
        def fstat(fd):
            nonlocal calls
            calls += 1
            info = original_fstat(fd)
            fields = {name: getattr(info, name) for name in (
                "st_dev", "st_ino", "st_mode", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")}
            fields["st_birthtime_ns"] = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
            if calls > 1:
                fields["st_ctime_ns"] += 1
            return SimpleNamespace(**fields)
        with patch.object(candidate.sys, "platform", "win32"), patch.object(candidate.os, "fstat", side_effect=fstat):
            with self.assertRaises(candidate.CandidateError) as raised:
                candidate._read_source(self.root, "LICENSE")
        self.assertEqual(raised.exception.code, "SOURCE_CHANGED")

    def test_same_size_mutation_with_restored_mtime_prevents_publish(self):
        original_read = candidate._read_source
        changed = False
        def read(root, relative):
            nonlocal changed
            result = original_read(root, relative)
            if relative == "LICENSE" and not changed:
                changed = True
                source = root / relative
                before = source.stat()
                source.write_bytes(b"X" * before.st_size)
                os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
            return result
        with patch.object(candidate, "_read_source", side_effect=read):
            with self.assertRaises(candidate.CandidateError) as raised:
                self.build()
        self.assertEqual(raised.exception.code, "SOURCE_CHANGED")
        self.assertFalse(self.output.exists())

    def test_existing_destination_is_preserved(self):
        self.output.write_bytes(b"existing original output")
        with self.assertRaises(candidate.CandidateError):
            self.build()
        self.assertEqual(self.output.read_bytes(), b"existing original output")

    def test_payload_tamper_is_rejected(self):
        self.build()
        changed = self.rewrite(lambda entries: [(info, b"changed" if info.filename.endswith("/LICENSE") else data) for info, data in entries])
        with self.assertRaises(candidate.CandidateError):
            candidate.verify_candidate(changed)

    def test_extra_missing_duplicate_and_traversal_entries_are_rejected(self):
        self.build()
        for extra in ["local-image-gen/.env", "../escape", "/absolute", "local-image-gen/../escape",
                      "local-image-gen//LICENSE", "local-image-gen/./LICENSE", "local-image-gen\\LICENSE"]:
            with self.subTest(extra=extra):
                changed = self.rewrite(lambda entries: entries + [(extra, b"no")])
                with self.assertRaises(candidate.CandidateError):
                    candidate.verify_candidate(changed)
        missing = self.rewrite(lambda entries: [(info, data) for info, data in entries if not info.filename.endswith("/LICENSE")])
        duplicate = self.rewrite(lambda entries: entries + [entries[0]])
        for path in [missing, duplicate]:
            with self.assertRaises(candidate.CandidateError):
                candidate.verify_candidate(path)

    def test_symlink_mode_and_size_budget_are_rejected(self):
        self.build()
        def symlink(entries):
            for info, _ in entries:
                if info.filename.endswith("/LICENSE"):
                    info.external_attr = (stat.S_IFLNK | 0o777) << 16
            return entries
        changed = self.rewrite(symlink)
        with self.assertRaises(candidate.CandidateError):
            candidate.verify_candidate(changed)
        with patch.object(candidate, "MAX_TOTAL_BYTES", 8):
            with self.assertRaises(candidate.CandidateError):
                candidate.verify_candidate(self.output)
        with patch.object(candidate, "MAX_ENTRIES", 2):
            with self.assertRaises(candidate.CandidateError):
                candidate.verify_candidate(self.output)
        with patch.object(candidate, "MAX_MANIFEST_BYTES", 8):
            with self.assertRaises(candidate.CandidateError):
                candidate.verify_candidate(self.output)

    def test_manifest_tamper_and_its_own_file_hash_are_rejected(self):
        self.build()
        def transform(entries):
            changed = []
            for info, data in entries:
                if info.filename == MANIFEST:
                    manifest = json.loads(data)
                    manifest["files"]["candidate-manifest.json"] = {"bytes": 0, "sha256": "0" * 64, "mode": 0o644}
                    data = json.dumps(manifest).encode()
                changed.append((info, data))
            return changed
        changed = self.rewrite(transform)
        with self.assertRaises(candidate.CandidateError):
            candidate.verify_candidate(changed)

    def test_source_identity_changes_candidate_id_without_claiming_clean_head_bytes(self):
        def source_identity(root, payload, assets):
            return {"head": "a" * 40, "channel": "prototype/studio", "dirty": True,
                    "clienthash": candidate._source_identity_clienthash(payload, assets)}
        with patch.object(candidate, "_source_identity", side_effect=source_identity):
            first = self.build()
        with zipfile.ZipFile(self.output) as archive:
            manifest = json.loads(archive.read(MANIFEST))
        self.assertTrue(manifest["source_build_identity"]["dirty"])
        second = self.build(self.base / "other-source.zip")
        self.assertNotEqual(first["candidate_id"], second["candidate_id"])

    def test_destination_created_during_publish_is_preserved(self):
        original_link = os.link
        def race(source, destination):
            Path(destination).write_bytes(b"concurrent output")
            return original_link(source, destination)
        with patch.object(candidate.os, "link", side_effect=race):
            with self.assertRaises(candidate.CandidateError):
                self.build()
        self.assertEqual(self.output.read_bytes(), b"concurrent output")
        self.assertFalse(list(self.output.parent.glob(".local-image-gen-candidate-*.zip")))

    def test_unindexed_zip_bytes_are_rejected(self):
        self.build()
        original = self.output.read_bytes()
        offset = struct.unpack_from("<L", original, len(original) - 6)[0]
        hidden = b"unindexed private fixture bytes"
        changed_bytes = bytearray(original[:offset] + hidden + original[offset:])
        struct.pack_into("<L", changed_bytes, len(changed_bytes) - 6, offset + len(hidden))
        changed = self.base / "unindexed.zip"
        changed.write_bytes(changed_bytes)
        with self.assertRaises(candidate.CandidateError):
            candidate.verify_candidate(changed)

    def test_entry_budget_rejects_before_zip_directory_is_loaded(self):
        self.build()
        with patch.object(candidate, "MAX_ENTRIES", 2), \
             patch.object(candidate.zipfile, "ZipFile", side_effect=AssertionError("must preflight first")):
            with self.assertRaises(candidate.CandidateError):
                candidate.verify_candidate(self.output)

    def test_cli_errors_are_json_without_source_content(self):
        self.build()
        changed = self.rewrite(lambda entries: [(info, b"PRIVATE-TEST-TOKEN" if info.filename == MANIFEST else data) for info, data in entries])
        stream = io.StringIO()
        with patch("sys.stdout", stream):
            code = candidate.main(["--verify", str(changed)])
        result = json.loads(stream.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(result["success"])
        self.assertNotIn("PRIVATE-TEST-TOKEN", stream.getvalue())


if __name__ == "__main__":
    unittest.main()
