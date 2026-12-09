"""Configuration contract for the optional ext4-backed Generic Runner workspace."""

import json
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from scripts.agent_benchmark_generic import _validate_sandbox_settings
from scripts.workspace_helper_protocol import (
    MAX_WORKSPACE_IMAGE_BYTES,
    MAX_WORKSPACE_INODE_LIMIT,
    MIN_WORKSPACE_IMAGE_BYTES,
    MIN_WORKSPACE_INODE_LIMIT,
)

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts" / "agent_benchmark_generic.py"
FIXTURE = "tests/fixtures/robustness-project"


class Ext4WorkspaceConfigContractTests(unittest.TestCase):
    def valid_settings(self, image_bytes=MIN_WORKSPACE_IMAGE_BYTES,
                       inode_limit=MIN_WORKSPACE_INODE_LIMIT):
        return {
            "mode": "required",
            "workspace_image_bytes": image_bytes,
            "workspace_inode_limit": inode_limit,
        }

    def test_runner_ext4_limits_match_privileged_helper_protocol(self):
        from scripts import agent_benchmark_generic as runner

        self.assertEqual(
            getattr(runner, "_EXT4_WORKSPACE_LIMITS", None),
            {
                "workspace_image_bytes": (
                    MIN_WORKSPACE_IMAGE_BYTES,
                    MAX_WORKSPACE_IMAGE_BYTES,
                ),
                "workspace_inode_limit": (
                    MIN_WORKSPACE_INODE_LIMIT,
                    MAX_WORKSPACE_INODE_LIMIT,
                ),
            },
        )

    def test_absent_ext4_settings_preserve_existing_sandbox_defaults(self):
        required, cgroup_mode, limits = _validate_sandbox_settings({"mode": "required"})

        self.assertTrue(required)
        self.assertEqual(cgroup_mode, "disabled")
        self.assertEqual(limits["cpu_seconds"], 60)
        self.assertEqual(limits["memory_bytes"], 2 * 1024 * 1024 * 1024)

    def test_accepts_ext4_settings_at_inclusive_minimum_and_maximum(self):
        for image_bytes, inode_limit in (
            (MIN_WORKSPACE_IMAGE_BYTES, MIN_WORKSPACE_INODE_LIMIT),
            (MAX_WORKSPACE_IMAGE_BYTES, MAX_WORKSPACE_INODE_LIMIT),
        ):
            with self.subTest(image_bytes=image_bytes, inode_limit=inode_limit):
                required, cgroup_mode, _ = _validate_sandbox_settings(
                    self.valid_settings(image_bytes, inode_limit)
                )
                self.assertTrue(required)
                self.assertEqual(cgroup_mode, "disabled")

    def test_rejects_ext4_settings_when_only_image_limit_is_present(self):
        settings = self.valid_settings()
        del settings["workspace_inode_limit"]

        with self.assertRaisesRegex(ValueError, "must be supplied together"):
            _validate_sandbox_settings(settings)

    def test_rejects_ext4_settings_when_only_inode_limit_is_present(self):
        settings = self.valid_settings()
        del settings["workspace_image_bytes"]

        with self.assertRaisesRegex(ValueError, "must be supplied together"):
            _validate_sandbox_settings(settings)

    def test_rejects_ext4_settings_unless_sandbox_mode_is_required(self):
        for mode in ("disabled", None):
            settings = self.valid_settings()
            if mode is None:
                del settings["mode"]
            else:
                settings["mode"] = mode
            with self.subTest(mode=mode):
                with self.assertRaisesRegex(ValueError, "sandbox.mode='required'"):
                    _validate_sandbox_settings(settings)

    def test_rejects_boolean_values_for_ext4_integer_limits(self):
        for field in ("workspace_image_bytes", "workspace_inode_limit"):
            settings = self.valid_settings()
            settings[field] = True
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, "must be an integer"):
                    _validate_sandbox_settings(settings)

    def test_rejects_ext4_limits_outside_helper_protocol_bounds(self):
        invalid_pairs = (
            (MIN_WORKSPACE_IMAGE_BYTES - 1, MIN_WORKSPACE_INODE_LIMIT),
            (MAX_WORKSPACE_IMAGE_BYTES + 1, MIN_WORKSPACE_INODE_LIMIT),
            (MIN_WORKSPACE_IMAGE_BYTES, MIN_WORKSPACE_INODE_LIMIT - 1),
            (MIN_WORKSPACE_IMAGE_BYTES, MAX_WORKSPACE_INODE_LIMIT + 1),
        )
        for image_bytes, inode_limit in invalid_pairs:
            with self.subTest(image_bytes=image_bytes, inode_limit=inode_limit):
                with self.assertRaisesRegex(ValueError, "outside the supported range"):
                    _validate_sandbox_settings(self.valid_settings(image_bytes, inode_limit))

    def test_rejects_ext4_settings_on_non_linux_hosts(self):
        settings = self.valid_settings()
        with mock.patch("scripts.agent_benchmark_generic.sys.platform", "win32"):
            with self.assertRaisesRegex(ValueError, "supported only on Linux"):
                _validate_sandbox_settings(settings)

    def test_existing_non_ext4_sandbox_config_remains_valid_on_non_linux_hosts(self):
        with unittest.mock.patch("scripts.agent_benchmark_generic.sys.platform", "win32"):
            required, cgroup_mode, _ = _validate_sandbox_settings({"mode": "required"})
        self.assertTrue(required)
        self.assertEqual(cgroup_mode, "disabled")

    def test_prepare_fails_closed_before_creating_workspace_for_unintegrated_ext4_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "profile.json"
            plan_path = root / "plan.md"
            workspace = root / "workspace"
            artifacts = root / "artifacts"
            plan_path.write_text("plan\n", encoding="utf-8")
            config = {
                "schema_version": 1,
                "name": "ext4-config-contract-test",
                "fixture": FIXTURE,
                "command": [sys.executable, "-c", "raise SystemExit(99)"],
                "protected_files": ["TASK.md"],
                "expected_baseline_exit_code": 1,
                "baseline_required_patterns": ["must-not-run"],
                "baseline_expected_failures": [],
                "baseline_expected_passes": [],
                "sandbox": self.valid_settings(),
            }
            config_path.write_text(json.dumps(config), encoding="utf-8")

            result = subprocess.run(
                [
                    sys.executable, str(RUNNER), "prepare",
                    "--config", str(config_path),
                    "--workspace", str(workspace),
                    "--artifacts", str(artifacts),
                    "--agent", "test-agent",
                    "--model", "test-model",
                    "--plan-file", str(plan_path),
                ],
                cwd=ROOT, text=True, capture_output=True, check=False,
            )

            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("not yet integrated", result.stderr)
            self.assertFalse(workspace.exists())
            self.assertFalse(artifacts.exists())


    def test_finalize_fails_closed_before_acceptance_for_unintegrated_ext4_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "profile.json"
            workspace = root / "workspace"
            artifacts = root / "artifacts"
            workspace.mkdir()
            artifacts.mkdir()
            config = {
                "schema_version": 1,
                "name": "ext4-finalize-contract-test",
                "fixture": FIXTURE,
                "command": [sys.executable, "-c", "raise SystemExit(99)"],
                "protected_files": ["TASK.md"],
                "expected_baseline_exit_code": 1,
                "baseline_required_patterns": ["must-not-run"],
                "baseline_expected_failures": [],
                "baseline_expected_passes": [],
                "sandbox": self.valid_settings(),
            }
            config_path.write_text(json.dumps(config), encoding="utf-8")

            result = subprocess.run(
                [
                    sys.executable, str(RUNNER), "finalize",
                    "--config", str(config_path),
                    "--workspace", str(workspace),
                    "--artifacts", str(artifacts),
                ],
                cwd=ROOT, text=True, capture_output=True, check=False,
            )

            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("not yet integrated", result.stderr)
            self.assertFalse((artifacts / "run.json").exists())
            self.assertFalse((artifacts / "final.json").exists())
            self.assertEqual(list(workspace.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
