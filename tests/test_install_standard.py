import tempfile
import unittest
from pathlib import Path

from scripts.install_standard import install


class InstallerTests(unittest.TestCase):
    def test_installs_into_empty_target(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            result = install(target)
            self.assertEqual(result, 0)
            self.assertTrue((target / "AGENTS.md").is_file())
            self.assertTrue((target / ".github/copilot-instructions.md").is_file())
            self.assertTrue((target / ".ai-standard/AI-START-HERE.md").is_file())
            self.assertTrue((target / ".ai-standard/docs/SECURITY.md").is_file())
            self.assertTrue((target / ".ai-standard/STANDARD_VERSION").is_file())

    def test_refuses_to_overwrite_existing_user_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            existing = target / "AGENTS.md"
            existing.write_text("project-specific rules\n", encoding="utf-8")
            result = install(target)
            self.assertEqual(result, 3)
            self.assertEqual(existing.read_text(encoding="utf-8"), "project-specific rules\n")

    def test_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            result = install(target, dry_run=True)
            self.assertEqual(result, 0)
            self.assertEqual(list(target.iterdir()), [])

    def test_check_reports_current_installation(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            self.assertEqual(install(target), 0)
            self.assertEqual(install(target, check=True), 0)

    def test_check_detects_outdated_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            self.assertEqual(install(target), 0)
            version = target / ".ai-standard/STANDARD_VERSION"
            version.write_text("0.0.1\n", encoding="utf-8")
            self.assertEqual(install(target, check=True), 4)

    def test_update_refreshes_snapshot_but_preserves_custom_adapters(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            self.assertEqual(install(target), 0)
            adapter = target / "AGENTS.md"
            adapter.write_text("project-specific instructions\n", encoding="utf-8")
            readme = target / ".ai-standard/README.md"
            readme.write_text("old snapshot\n", encoding="utf-8")
            version = target / ".ai-standard/STANDARD_VERSION"
            version.write_text("0.0.1\n", encoding="utf-8")

            self.assertEqual(install(target, update=True), 0)
            self.assertEqual(adapter.read_text(encoding="utf-8"), "project-specific instructions\n")
            self.assertNotEqual(readme.read_text(encoding="utf-8"), "old snapshot\n")
            self.assertEqual(version.read_text(encoding="utf-8").strip(), "0.2.0")
            self.assertEqual(install(target, check=True), 4)  # custom adapter is reported, not overwritten

    def test_check_does_not_modify_files(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            self.assertEqual(install(target), 0)
            adapter = target / "AGENTS.md"
            adapter.write_text("custom\n", encoding="utf-8")
            before = adapter.read_bytes()
            self.assertEqual(install(target, check=True), 4)
            self.assertEqual(adapter.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
