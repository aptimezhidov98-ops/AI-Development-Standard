"""Unit tests for immutable candidate launch specifications."""

from dataclasses import FrozenInstanceError
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

from scripts.candidate_adapter import (
    CandidateLaunchSpec,
    build_candidate_launch_spec,
)


class CandidateLaunchSpecTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp.name) / "workspace"
        self.workspace.mkdir()
        self.project = self.workspace / "project"
        self.project.mkdir()
        self.executable = str(Path(sys.executable).resolve())
        self.argv = (self.executable, "--version")

    def tearDown(self):
        self.temp.cleanup()

    def build(self, **overrides):
        values = {
            "adapter_id": "test.adapter",
            "executable": self.executable,
            "executable_version": "Python-3.12.0",
            "argv": self.argv,
            "workspace": self.workspace,
            "working_directory": self.project,
            "environment_names": ("LANG", "TERM"),
            "deadline_seconds": 300,
            "max_output_bytes": 4096,
        }
        values.update(overrides)
        return build_candidate_launch_spec(**values)

    def test_builds_frozen_spec_with_canonical_argv_digest(self):
        spec = self.build()
        self.assertIsInstance(spec, CandidateLaunchSpec)
        expected = hashlib.sha256(
            json.dumps(list(self.argv), ensure_ascii=True, separators=(",", ":")).encode("ascii")
        ).hexdigest()
        self.assertEqual(spec.argv_sha256, expected)
        self.assertEqual(spec.argv, self.argv)
        self.assertEqual(
            spec.executable_sha256,
            hashlib.sha256(Path(self.executable).read_bytes()).hexdigest(),
        )
        self.assertEqual(spec.environment_names, ("LANG", "TERM"))
        self.assertEqual(spec.workspace, str(self.workspace.resolve()))
        self.assertEqual(spec.working_directory, str(self.project.resolve()))
        with self.assertRaises(FrozenInstanceError):
            spec.adapter_id = "changed"

    def test_same_arguments_have_same_digest_independent_of_environment_order(self):
        first = self.build(environment_names=("TERM", "LANG"))
        second = self.build(environment_names=("LANG", "TERM"))
        self.assertEqual(first.argv_sha256, second.argv_sha256)
        self.assertEqual(first.environment_names, second.environment_names)

    def test_changed_argument_changes_digest(self):
        changed = self.build(argv=(self.executable, "--help"))
        self.assertNotEqual(changed.argv_sha256, self.build().argv_sha256)

    def test_digest_does_not_include_environment_values_or_workspace_path(self):
        first = self.build(workspace=self.workspace, working_directory=self.project)
        other_workspace = Path(self.temp.name) / "other"
        other_workspace.mkdir()
        second = self.build(
            workspace=other_workspace,
            working_directory=other_workspace,
            environment_names=("LANG",),
        )
        self.assertEqual(first.argv_sha256, second.argv_sha256)

    def test_rejects_noncanonical_or_invalid_adapter_ids(self):
        for value in ("", "Upper", "../adapter", "a" * 65, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.build(adapter_id=value)

    def test_rejects_relative_executable_paths(self):
        with self.assertRaisesRegex(ValueError, "absolute"):
            self.build(executable="python", argv=("python", "--version"))

    def test_rejects_missing_or_non_executable_program(self):
        missing = str(self.workspace / "missing-agent")
        with self.assertRaisesRegex(ValueError, "installed executable"):
            self.build(executable=missing, argv=(missing, "--version"))

    def test_rejects_argv_that_does_not_start_with_exact_executable(self):
        with self.assertRaisesRegex(ValueError, "argv\[0\]"):
            self.build(argv=("python", "--version"))

    def test_rejects_credential_like_argv_flags_and_values(self):
        cases = (
            (self.executable, "--api-key", "secret-value"),
            (self.executable, "--password=secret-value"),
            (self.executable, "Bearer abc123"),
            (self.executable, "--credential-file", "/tmp/key"),
        )
        for argv in cases:
            with self.subTest(argv=argv), self.assertRaisesRegex(ValueError, "credential"):
                self.build(argv=argv)

    def test_rejects_non_string_and_control_character_arguments(self):
        for argv in (
            (self.executable, None),
            (self.executable, "bad\x00argument"),
            (self.executable, "bad\nargument"),
            (),
            (self.executable,) * 257,
        ):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                self.build(argv=argv)

    def test_rejects_oversized_argv(self):
        arguments = (self.executable,) + ("x" * 16000,) * 9
        with self.assertRaisesRegex(ValueError, "size limit"):
            self.build(argv=arguments)

    def test_rejects_workspace_escape(self):
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        with self.assertRaisesRegex(ValueError, "inside"):
            self.build(working_directory=outside)

    def test_rejects_nonexistent_or_non_directory_paths(self):
        with self.assertRaisesRegex(ValueError, "inside"):
            self.build(working_directory=self.workspace / "missing")
        file_path = self.workspace / "file"
        file_path.write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "working directory"):
            self.build(working_directory=file_path)

    def test_rejects_symlink_that_escapes_workspace(self):
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        link = self.workspace / "escape"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("directory symlinks are unavailable")
        with self.assertRaisesRegex(ValueError, "inside"):
            self.build(working_directory=link)

    def test_rejects_environment_values_instead_of_names(self):
        with self.assertRaises(ValueError):
            self.build(environment_names=("LANG=en_US.UTF-8",))

    def test_rejects_sensitive_or_host_environment_names(self):
        for name in (
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "GITHUB_TOKEN",
            "SSH_AUTH_SOCK",
            "HOME",
            "MY_SECRET",
            "CUSTOM_PASSWORD",
            "CLOUD_CREDENTIAL_FILE",
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "forbidden"):
                self.build(environment_names=(name,))

    def test_rejects_invalid_and_duplicate_environment_names(self):
        for names in (("bad-name",), ("lowercase",), ("LANG", "LANG"), ("",)):
            with self.subTest(names=names), self.assertRaises(ValueError):
                self.build(environment_names=names)

    def test_rejects_non_string_environment_entries_cleanly(self):
        with self.assertRaisesRegex(ValueError, "invalid variable name"):
            self.build(environment_names=(["LANG"],))

    def test_rejects_invalid_deadline_and_output_limits(self):
        for field, value in (
            ("deadline_seconds", 0),
            ("deadline_seconds", -1),
            ("deadline_seconds", True),
            ("deadline_seconds", 24 * 60 * 60 + 1),
            ("max_output_bytes", 0),
            ("max_output_bytes", -1),
            ("max_output_bytes", True),
            ("max_output_bytes", 64 * 1024 * 1024 + 1),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                self.build(**{field: value})

    def test_spec_creation_has_no_process_or_journal_side_effects(self):
        spec = self.build()
        self.assertIsInstance(spec, CandidateLaunchSpec)
        self.assertFalse((self.workspace / "candidate-launch.json").exists())


if __name__ == "__main__":
    unittest.main()
