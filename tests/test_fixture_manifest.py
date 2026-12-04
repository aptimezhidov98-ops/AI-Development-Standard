import shutil
import tempfile
import unittest
from pathlib import Path

from scripts.fixture_manifest import build_manifest, compare_manifests

FIXTURE = Path(__file__).parent / "fixtures" / "robustness-project"


class FixtureManifestTests(unittest.TestCase):
    def test_manifest_matches_unchanged_fixture(self):
        manifest = build_manifest(FIXTURE)
        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(len(manifest["files"]), 7)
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

    def test_manifest_detects_missing_protected_file(self):
        with tempfile.TemporaryDirectory() as directory:
            copy = Path(directory) / "fixture"
            shutil.copytree(FIXTURE, copy)
            manifest = build_manifest(copy)
            (copy / "GEMINI.md").unlink()
            with self.assertRaises(FileNotFoundError):
                build_manifest(copy)


if __name__ == "__main__":
    unittest.main()
