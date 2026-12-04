import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.fixture_manifest import build_manifest, compare_manifests

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).parent / "fixtures" / "robustness-project"
SCRIPT = ROOT / "scripts/fixture_manifest.py"


class FixtureManifestTests(unittest.TestCase):
    def test_manifest_matches_unchanged_fixture(self):
        manifest = build_manifest(FIXTURE)
        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(len(manifest["files"]), 8)
        self.assertEqual(compare_manifests(manifest, build_manifest(FIXTURE)), [])

    def test_manifest_detects_modified_acceptance_tests(self):
        with tempfile.TemporaryDirectory() as directory:
            copy = Path(directory) / "fixture"
            shutil.copytree(FIXTURE, copy)
            manifest = build_manifest(copy)
            acceptance = copy / "acceptance_tests/test_username.py"
            acceptance.write_text(acceptance.read_text(encoding="utf-8") + "\n# changed\n",
                                  encoding="utf-8")
            errors = compare_manifests(manifest, build_manifest(copy))
            self.assertIn("Protected file changed or missing: acceptance_tests/test_username.py", errors)

    def test_manifest_rejects_symlinked_parent_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            copy = Path(directory) / "fixture"
            shutil.copytree(FIXTURE, copy)
            docs = copy / ".ai-standard/docs"
            real_docs = copy / ".ai-standard/docs-real"
            docs.rename(real_docs)
            docs.symlink_to(real_docs, target_is_directory=True)
            with self.assertRaises(ValueError):
                build_manifest(copy)

    def test_manifest_rejects_invalid_schema(self):
        self.assertEqual(compare_manifests({"schema_version": 2, "files": {}}, {"files": {}}),
                         ["Invalid manifest schema."])

    def test_cli_writes_and_verifies_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "fixture"
            shutil.copytree(FIXTURE, fixture)
            manifest = root / "protected.json"
            created = subprocess.run(
                [sys.executable, str(SCRIPT), "--fixture", str(fixture), "--output", str(manifest)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(created.returncode, 0, created.stderr)
            verified = subprocess.run(
                [sys.executable, str(SCRIPT), "--fixture", str(fixture), "--verify", str(manifest)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(verified.returncode, 0, verified.stderr)
            (fixture / "acceptance_tests/test_username.py").write_text("changed", encoding="utf-8")
            rejected = subprocess.run(
                [sys.executable, str(SCRIPT), "--fixture", str(fixture), "--verify", str(manifest)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(rejected.returncode, 1)
            self.assertIn("Fixture integrity check failed", rejected.stderr)

    def test_manifest_detects_missing_protected_file(self):
        with tempfile.TemporaryDirectory() as directory:
            copy = Path(directory) / "fixture"
            shutil.copytree(FIXTURE, copy)
            manifest = build_manifest(copy)
            (copy / "GEMINI.md").unlink()
            with self.assertRaises(FileNotFoundError):
                build_manifest(copy)


    def test_cli_rejects_symlink_manifest_output_without_overwriting_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "fixture"
            shutil.copytree(FIXTURE, fixture)
            outside = root / "important.txt"
            outside.write_text("keep this file", encoding="utf-8")
            output = root / "manifest.json"
            output.symlink_to(outside)

            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--fixture", str(fixture), "--output", str(output)],
                text=True, capture_output=True, check=False,
            )

            self.assertEqual(result.returncode, 2)
            self.assertIn("symbolic link", result.stderr)
            self.assertEqual(outside.read_text(encoding="utf-8"), "keep this file")
            self.assertTrue(output.is_symlink())


if __name__ == "__main__":
    unittest.main()
