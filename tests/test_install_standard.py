import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import install_standard
from scripts.install_standard import install

FIXTURE = Path(__file__).parent / "fixtures" / "consumer-project"


class InstallerTests(unittest.TestCase):
    def test_repository_hygiene_and_version_metadata_are_present(self):
        root = Path(__file__).resolve().parents[1]
        version = (root / "templates/integration/STANDARD_VERSION").read_text(encoding="utf-8").strip()
        readme = (root / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"Версия: **{version}", readme)
        self.assertTrue((root / ".gitignore").is_file())
        self.assertTrue((root / "CHANGELOG.md").is_file())
        self.assertTrue((root / "CONTRIBUTING.md").is_file())

    def test_installs_into_empty_target(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            result = install(target)
            self.assertEqual(result, 0)
            self.assertTrue((target / "AGENTS.md").is_file())
            self.assertTrue((target / ".github/copilot-instructions.md").is_file())
            self.assertTrue((target / "GEMINI.md").is_file())
            self.assertIn(".ai-standard/AI-START-HERE.md", (target / "GEMINI.md").read_text(encoding="utf-8"))
            self.assertTrue((target / ".ai-standard/AI-START-HERE.md").is_file())
            self.assertTrue((target / ".ai-standard/docs/SECURITY.md").is_file())
            self.assertTrue((target / ".ai-standard/docs/AI_OPERATIONS.md").is_file())
            self.assertTrue((target / ".ai-standard/docs/RELEASE_AND_RECOVERY.md").is_file())
            self.assertTrue((target / ".ai-standard/STANDARD_VERSION").is_file())

    def test_refuses_to_overwrite_existing_user_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            existing = target / "AGENTS.md"
            existing.write_text("project-specific rules\\n", encoding="utf-8")
            result = install(target)
            self.assertEqual(result, 3)
            self.assertEqual(existing.read_text(encoding="utf-8"), "project-specific rules\\n")
            self.assertFalse((target / ".ai-standard").exists())

    def test_rejects_nonexistent_target(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "missing"
            self.assertEqual(install(target), 2)

    def test_rejects_conflicting_install_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            self.assertEqual(install(target, check=True, update=True), 2)
            self.assertEqual(list(target.iterdir()), [])

    def test_force_replaces_adapter_only_when_explicitly_requested(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            adapter = target / "AGENTS.md"
            adapter.write_text("custom instructions\\n", encoding="utf-8")
            self.assertEqual(install(target), 3)
            self.assertEqual(adapter.read_text(encoding="utf-8"), "custom instructions\\n")
            self.assertEqual(install(target, force=True), 0)
            self.assertIn("AI-Development-Standard", adapter.read_text(encoding="utf-8"))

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
            version.write_text("0.0.1\\n", encoding="utf-8")
            self.assertEqual(install(target, check=True), 4)

    def test_update_refreshes_snapshot_but_preserves_custom_adapters(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            self.assertEqual(install(target), 0)
            adapter = target / "AGENTS.md"
            adapter.write_text("project-specific instructions\\n", encoding="utf-8")
            readme = target / ".ai-standard/README.md"
            readme.write_text("old snapshot\\n", encoding="utf-8")
            version = target / ".ai-standard/STANDARD_VERSION"
            version.write_text("0.0.1\\n", encoding="utf-8")

            self.assertEqual(install(target, update=True), 0)
            self.assertEqual(adapter.read_text(encoding="utf-8"), "project-specific instructions\\n")
            self.assertNotEqual(readme.read_text(encoding="utf-8"), "old snapshot\\n")
            self.assertEqual(version.read_text(encoding="utf-8").strip(), "1.0.0")
            self.assertEqual(install(target, check=True), 0)  # custom adapters are project-owned

    def test_integrates_with_existing_consumer_project_without_overwriting_project_files(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "consumer-project"
            shutil.copytree(FIXTURE, target)

            original_readme = (target / "README.md").read_bytes()
            original_app = (target / "src/app.py").read_bytes()
            original_agents = (target / "AGENTS.md").read_bytes()
            original_copilot = (target / ".github/copilot-instructions.md").read_bytes()

            # --update is the safe onboarding path when a project already owns
            # its instruction adapters.
            self.assertEqual(install(target, update=True), 0)
            self.assertTrue((target / ".ai-standard/AI-START-HERE.md").is_file())
            self.assertTrue((target / "GEMINI.md").is_file())
            self.assertEqual((target / "README.md").read_bytes(), original_readme)
            self.assertEqual((target / "src/app.py").read_bytes(), original_app)
            self.assertEqual((target / "AGENTS.md").read_bytes(), original_agents)
            self.assertEqual((target / ".github/copilot-instructions.md").read_bytes(), original_copilot)
            self.assertEqual(install(target, check=True), 0)

            # A later update refreshes the standard snapshot, not application
            # source or project-owned instruction files.
            standard_readme = target / ".ai-standard/README.md"
            standard_readme.write_text("deliberately stale snapshot\\n", encoding="utf-8")
            self.assertEqual(install(target, update=True), 0)
            self.assertEqual((target / "README.md").read_bytes(), original_readme)
            self.assertEqual((target / "src/app.py").read_bytes(), original_app)
            self.assertEqual((target / "AGENTS.md").read_bytes(), original_agents)
            self.assertEqual((target / ".github/copilot-instructions.md").read_bytes(), original_copilot)
            self.assertEqual(install(target, check=True), 0)

    def test_update_adds_missing_adapter_but_preserves_existing_custom_adapter(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "consumer-project"
            shutil.copytree(FIXTURE, target)
            custom_agents = (target / "AGENTS.md").read_bytes()
            copilot = target / ".github/copilot-instructions.md"
            copilot.unlink()
            gemini = target / "GEMINI.md"
            gemini.write_text("custom Gemini instructions\\n", encoding="utf-8")

            self.assertEqual(install(target, update=True), 0)
            self.assertEqual((target / "AGENTS.md").read_bytes(), custom_agents)
            self.assertTrue(copilot.is_file())
            self.assertIn("AI-Development-Standard", copilot.read_text(encoding="utf-8"))
            self.assertEqual(gemini.read_text(encoding="utf-8"), "custom Gemini instructions\\n")
            self.assertEqual(install(target, check=True), 0)

    def test_refuses_symlinked_managed_directory_without_writing_outside_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "project"
            outside = root / "outside"
            target.mkdir()
            outside.mkdir()
            protected = outside / "AI-START-HERE.md"
            protected.write_text("do not overwrite\\n", encoding="utf-8")
            (target / ".ai-standard").symlink_to(outside, target_is_directory=True)

            result = install(target)

            self.assertEqual(result, 5)
            self.assertEqual(protected.read_text(encoding="utf-8"), "do not overwrite\\n")
            self.assertFalse((target / "AGENTS.md").exists())

    def test_refuses_directory_at_managed_file_path_before_any_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            (target / "AGENTS.md").mkdir()

            result = install(target)

            self.assertEqual(result, 5)
            self.assertFalse((target / ".ai-standard").exists())

    def test_check_rejects_broken_symlink_in_managed_path(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            snapshot = target / ".ai-standard"
            snapshot.mkdir()
            (snapshot / "AI-START-HERE.md").symlink_to(target / "missing-target.md")

            result = install(target, check=True)

            self.assertEqual(result, 5)

    def test_write_failure_is_reported_and_install_can_be_resumed(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            real_atomic_copy = install_standard.atomic_copy
            calls = 0

            def fail_second_copy(source, destination):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("simulated disk full")
                real_atomic_copy(source, destination)

            with patch("scripts.install_standard.atomic_copy", side_effect=fail_second_copy):
                self.assertEqual(install(target), 6)

            first_file = target / ".ai-standard/AI-START-HERE.md"
            second_file = target / ".ai-standard/docs/CORE_RULES.md"
            self.assertTrue(first_file.is_file())
            self.assertFalse(second_file.exists())

            # A retry skips the already-correct first file and completes the rest.
            self.assertEqual(install(target), 0)
            self.assertTrue(second_file.is_file())
            self.assertEqual(install(target, check=True), 0)

    def test_check_does_not_modify_files(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            self.assertEqual(install(target), 0)
            adapter = target / "AGENTS.md"
            adapter.write_text("custom\\n", encoding="utf-8")
            before = adapter.read_bytes()
            self.assertEqual(install(target, check=True), 0)
            self.assertEqual(adapter.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
