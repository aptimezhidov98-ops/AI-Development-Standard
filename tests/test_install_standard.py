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


if __name__ == "__main__":
    unittest.main()
