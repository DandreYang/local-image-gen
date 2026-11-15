"""Real CLI local commands must exit before any account or generation work."""
from __future__ import annotations

import base64
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location("artifact_command_cli", ROOT / "scripts" / "local_image_gen.py")
cli = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = cli
spec.loader.exec_module(cli)

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aMGQAAAAASUVORK5CYII=")


class LocalCommandTests(unittest.TestCase):
    def invoke(self, argv):
        try:
            return cli.main(argv)
        except SystemExit as exc:
            return exc.code

    def test_ingest_never_discovers_credentials_or_routes_a_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.png"
            source.write_bytes(PNG)
            store = Path(tmp) / "store"
            with patch.object(cli, "env_search_files", side_effect=AssertionError("must not inspect dotenv")), \
                 patch.object(cli, "run_job", side_effect=AssertionError("must not generate")), \
                 patch.object(cli, "print_json") as emit:
                code = self.invoke(["ingest", str(source), "--out-dir", str(store),
                                 "--source-tool", "native-harness", "--model-requested", "requested-only"])
            self.assertEqual(code, 0)
            result = emit.call_args.args[0]
            self.assertEqual(result["model_calls"], 0)
            self.assertIsNone(result["model_reported"])
            self.assertTrue(Path(result["image"]).is_file())

    def test_export_missing_dependency_is_structured_before_credentials(self):
        import artifact_ops
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.png"
            source.write_bytes(PNG)
            with patch.object(cli, "env_search_files", side_effect=AssertionError("must not inspect dotenv")), \
                 patch.object(artifact_ops, "_pillow", side_effect=artifact_ops.ArtifactError(
                     "install optional Pillow dependency", code="OPTIONAL_DEPENDENCY_MISSING")), \
                 patch.object(cli, "print_json") as emit:
                code = self.invoke(["export", str(source), "-o", str(Path(tmp) / "out.png"),
                                 "--width", "16", "--height", "16"])
            self.assertEqual(code, 1)
            error = emit.call_args.args[0]
            self.assertFalse(error["success"])
            self.assertEqual(error["code"], "OPTIONAL_DEPENDENCY_MISSING")


if __name__ == "__main__":
    unittest.main()
