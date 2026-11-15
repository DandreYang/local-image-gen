"""Shared capabilities stay conservative and independent of credentials."""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


class ImageContractTests(unittest.TestCase):
    def contract(self):
        import image_contract
        return image_contract

    def test_known_rows_share_the_single_catalog(self):
        contract = self.contract()
        data = json.loads((ROOT / "contracts/image-capabilities.v1.json").read_text(encoding="utf-8"))
        self.assertEqual(contract.CONTRACT_VERSION, "1.0")
        rows = contract.studio_model_rows()
        self.assertTrue(rows)
        for row in rows:
            self.assertIn(row["model"], data["models"])
            self.assertNotIn(row["provider"], {"agy", "antigravity", "cursor"})
            self.assertEqual(row["max_reference_images"], contract.provider_capability(row["provider"], row["model"])["max_reference_images"])
            self.assertIn("source", row["verification"])
            self.assertIn("date", row["verification"])
        self.assertFalse(any(r["model"] == "gpt-image-1" for r in rows))

    def test_unknown_model_does_not_inherit_verified_claims(self):
        cap = self.contract().provider_capability("openai", "unlisted-future-model")
        self.assertEqual(cap["verification"]["status"], "unknown")
        self.assertIsNone(cap["can_pin_model"])
        self.assertIsNone(cap["max_reference_images"])
        self.assertFalse(cap["studio_allowed"])
        self.assertEqual(cap["resolutions"], [])
        self.assertEqual(cap["lifecycle"]["status"], "unknown")

    def test_shared_defaults_and_nested_metadata_are_isolated(self):
        contract = self.contract()
        defaults = contract.routing_defaults()
        self.assertEqual(defaults["auto_provider_order"][0], "codex")
        self.assertEqual(defaults["models_by_provider"]["codex"], "codex-native-default")
        defaults["auto_provider_order"].clear()
        defaults["models_by_provider"]["codex"] = "changed"
        self.assertEqual(contract.routing_defaults()["auto_provider_order"][0], "codex")
        self.assertEqual(contract.routing_defaults()["models_by_provider"]["codex"], "codex-native-default")
        cap = contract.provider_capability("openai", "gpt-image-2.6-sunburst")
        self.assertFalse(cap["verification"]["real_generation_verified"])
        self.assertEqual(cap["verification"]["status"], "docs_and_implementation")
        cap["lifecycle"]["status"] = "changed"
        self.assertEqual(contract.provider_capability("openai", "gpt-image-2.6-sunburst")["lifecycle"]["status"], "active")

    def test_model_lifecycle_and_transport_boundaries_shape_studio_options(self):
        contract = self.contract()
        rows = contract.studio_model_rows()
        for name in ("gpt-image-1", "grok-imagine-image-quality"):
            self.assertFalse(any(row["model"] == name for row in rows), name)
        self.assertEqual(contract.provider_capability("grok", "grok-imagine-image-quality")["lifecycle"]["status"], "retired")
        nb21 = contract.provider_capability("gemini", "nano-banana-2.1")
        self.assertEqual(nb21["lifecycle"]["status"], "active")
        self.assertTrue(nb21["studio_allowed"])
        self.assertEqual(nb21["max_reference_images"], 14)
        self.assertFalse(nb21["verification"]["real_generation_verified"])
        self.assertNotIn("2:1", nb21["aspects"])
        self.assertEqual({r["provider"] for r in rows if r["model"] == "gemini-nano-banana-2.1"}, {"gemini"})
        nb21["aspects"].clear()
        self.assertTrue(contract.provider_capability("gemini", "nano-banana-2.1")["aspects"])
        self.assertFalse(contract.provider_capability("codex", "gpt-image-2.6-flare")["studio_allowed"])
        self.assertTrue(contract.provider_capability("openai", "gpt-image-2.6-flare")["studio_allowed"])
        self.assertFalse(contract.provider_capability("openai", "chatgpt-image-latest")["can_pin_model"])
        self.assertTrue(contract.provider_capability("openai", "gpt-image-2.5-flare-2026-09-08")["can_pin_model"])

    def test_gemini_legacy_and_lite_do_not_inherit_unsupported_ratios(self):
        contract = self.contract()
        for model in ("gemini-2.5-flash-image", "gemini-3.1-flash-lite-image"):
            cap = contract.provider_capability("gemini", model)
            self.assertEqual(cap["resolutions"], ["1k"])
            self.assertNotIn("2:1", cap["aspects"])
            self.assertNotIn("1:2", cap["aspects"])
            cap["aspects"].clear()
            self.assertTrue(contract.provider_capability("gemini", model)["aspects"])

    def test_provider_overrides_and_return_values_are_isolated(self):
        contract = self.contract()
        self.assertFalse(contract.provider_capability("cursor", "gemini-3-pro-image")["can_pin_model"])
        self.assertEqual(contract.provider_capability("grok", "imagine-2")["max_reference_images"], 3)
        cap = contract.provider_capability("grok", "imagine-2")
        cap["aspects"].clear()
        self.assertTrue(contract.provider_capability("grok", "imagine-2")["aspects"])

    def test_packaged_identity_uses_asset_content_and_no_accounts(self):
        contract = self.contract()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / "studio/client/assets"
            assets.mkdir(parents=True)
            (assets / "index-example.js").write_text("version one")
            with patch.object(contract.subprocess, "run", side_effect=FileNotFoundError):
                first = contract.build_identity(root, "0.test")
                (assets / "index-example.js").write_text("version two")
                second = contract.build_identity(root, "0.test")
        self.assertEqual(first["version"], "0.test")
        self.assertIsNone(first["revision"])
        self.assertEqual(first["channel"], "packaged")
        self.assertEqual(first["contract_version"], "1.0")
        self.assertNotEqual(first["client_build"], second["client_build"])

    @unittest.skipUnless(shutil.which("git"), "Git is required for the ancestor-repository regression")
    def test_packaged_copy_does_not_inherit_parent_repository_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            subprocess.run(["git", "init", "-q", str(parent)], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(parent), "-c", "user.name=Fixture", "-c", "user.email=fixture@local",
                 "commit", "--allow-empty", "-qm", "parent fixture"],
                check=True, capture_output=True,
            )
            package = parent / "unpacked candidate"
            package.mkdir()
            identity = self.contract().build_identity(package, "0.test")
            revision = subprocess.run(
                ["git", "-C", str(parent), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            worktree = parent / "linked checkout"
            subprocess.run(["git", "-C", str(parent), "worktree", "add", "-q", "--detach", str(worktree)],
                           check=True, capture_output=True)
            worktree_identity = self.contract().build_identity(worktree, "0.test")
        self.assertIsNone(identity["revision"])
        self.assertIsNone(identity["dirty"])
        self.assertEqual(identity["channel"], "packaged")
        self.assertEqual(worktree_identity["revision"], revision)
        self.assertFalse(worktree_identity["dirty"])

    def test_doctor_exposes_shared_build_identity_without_account_refresh(self):
        import local_image_gen as cli
        with patch.object(cli, "find_dyro_workspace", return_value=None), \
                patch.object(cli, "default_image_dir", return_value=(Path("/unused"), None)), \
                patch.object(cli, "inspect_install", return_value={}), \
                patch.object(cli, "update_check_enabled", return_value=False), \
                patch.object(cli, "dyro_cli_version", return_value=None), \
                patch.object(cli, "list_provider_status", return_value=[]), \
                patch.object(cli, "refresh_grok_auth", side_effect=AssertionError("no refresh")), \
                patch.object(cli, "refresh_codex_auth", side_effect=AssertionError("no refresh")):
            payload = cli.doctor_payload([])
        identity = payload.get("identity")
        self.assertIsInstance(identity, dict)
        self.assertEqual(identity, self.contract().build_identity(ROOT, cli.__version__))

    def test_source_identity_marks_dirty_worktree(self):
        contract = self.contract()
        with patch.object(contract, "_git", side_effect=["abc123", "prototype/studio", " M scripts/local_image_gen.py"]):
            identity = contract.build_identity(Path("/missing"), "0.test")
        self.assertEqual(identity["revision"], "abc123")
        self.assertEqual(identity["channel"], "prototype/studio")
        self.assertTrue(identity["dirty"])


if __name__ == "__main__":
    unittest.main()
