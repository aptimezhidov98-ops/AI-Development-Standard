"""TDD coverage for Generic Runner's ext4 prepare adapter."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import agent_benchmark_generic as runner


class GenericRunnerExt4PrepareAdapterTests(unittest.TestCase):
    def require(self, name):
        function = getattr(runner, name, None)
        self.assertTrue(callable(function), f"missing required adapter: {name}")
        return function

    def workspace(self, root):
        return Path("/var/lib/ai-development-standard/workspaces") / root

    def status(self, workspace, *, prepare=True, mount_id="42"):
        workspace_fields = {
            "path": str(workspace),
            "parent_device": 8,
            "parent_inode": 10,
            "target_device": 8,
            "target_inode": 11,
        }
        if prepare:
            workspace_fields.update({
                "mount_root_device": 1793,
                "mount_root_inode": 99,
            })
        return {
            "journal_schema_version": 8,
            "run_id": workspace.name,
            "state": "lease_armed",
            "journal_revision": 9,
            "workspace": workspace_fields,
            "mount": {
                "generation": 1,
                "mount_id": mount_id,
                "filesystem": "ext4",
                "source": "/dev/loop7",
                "major": 7,
                "minor": 1,
                "mount_namespace_device": 4,
                "mount_namespace_inode": 4026531840,
            },
            "watchdog": {
                "timer_state": "active",
                "service_state": "inactive",
                "pending_jobs_clear": True,
            },
            "ready": True,
            "verification": "verified",
        }

    def response(self, operation, workspace, *, prepare=True, mount_id="42"):
        return {
            "protocol_version": 1,
            "ok": True,
            "operation": operation,
            "run_id": workspace.name,
            "status": self.status(workspace, prepare=prepare, mount_id=mount_id),
        }

    def test_helper_invocation_uses_only_the_fixed_sudo_authorized_command(self):
        invoke = self.require("_invoke_workspace_helper")
        workspace = self.workspace("run-1")
        request = {
            "protocol_version": 1,
            "operation": "prepare",
            "run_id": workspace.name,
            "workspace_image_bytes": 64 * 1024 * 1024,
            "workspace_inode_limit": 1024,
        }
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout='{"ok":true}\n', stderr="")

        with mock.patch.object(runner.subprocess, "run", return_value=completed) as run:
            invoke(request)

        command = run.call_args.args[0]
        self.assertEqual(command, [
            "/usr/bin/sudo", "-n", "/usr/bin/python3", "-I", "-B",
            "/usr/libexec/ai-development-standard/workspace_helper.py",
        ])
        kwargs = run.call_args.kwargs
        self.assertEqual(json.loads(kwargs["input"]), request)
        self.assertIs(kwargs["shell"], False)
        self.assertIs(kwargs["text"], True)
        self.assertIs(kwargs["capture_output"], True)
        self.assertEqual(kwargs["timeout"], 30)

    def test_helper_invocation_rejects_nonzero_exit_without_trusting_stdout(self):
        invoke = self.require("_invoke_workspace_helper")
        completed = subprocess.CompletedProcess(args=[], returncode=1, stdout='{"ok":true}', stderr="failure")
        with mock.patch.object(runner.subprocess, "run", return_value=completed):
            with self.assertRaises(RuntimeError):
                invoke({"protocol_version": 1, "operation": "inspect", "run_id": "run-1"})

    def test_helper_invocation_fails_closed_on_timeout(self):
        invoke = self.require("_invoke_workspace_helper")
        with mock.patch.object(
            runner.subprocess, "run",
            side_effect=subprocess.TimeoutExpired(cmd="workspace-helper", timeout=30),
        ):
            with self.assertRaises(RuntimeError):
                invoke({"protocol_version": 1, "operation": "inspect", "run_id": "run-1"})

    def test_helper_response_requires_verified_schema_v8_ext4_and_watchdog(self):
        validate = self.require("_validate_workspace_helper_response")
        workspace = self.workspace("run-1")
        response = self.response("prepare", workspace)
        status = validate(response, "prepare", workspace.name, workspace)
        self.assertEqual(status["state"], "lease_armed")
        self.assertEqual(status["mount"]["filesystem"], "ext4")

    def test_helper_response_rejects_unverified_watchdog_or_wrong_mount_generation(self):
        validate = self.require("_validate_workspace_helper_response")
        workspace = self.workspace("run-1")
        response = self.response("inspect", workspace, prepare=False)
        response["status"]["watchdog"]["timer_state"] = "inactive"
        with self.assertRaises(ValueError):
            validate(response, "inspect", workspace.name, workspace)

        response = self.response("inspect", workspace, prepare=False)
        response["status"]["mount"]["generation"] = 2
        with self.assertRaises(ValueError):
            validate(response, "inspect", workspace.name, workspace)

    def test_prepare_adapter_runs_prepare_then_independent_inspect_and_compares_identity(self):
        prepare = self.require("_prepare_ext4_workspace")
        workspace = self.workspace("run-1")
        responses = [
            self.response("prepare", workspace),
            self.response("inspect", workspace, prepare=False),
        ]
        config = {
            "sandbox": {
                "workspace_image_bytes": 64 * 1024 * 1024,
                "workspace_inode_limit": 1024,
            }
        }

        with mock.patch.object(runner, "_invoke_workspace_helper", side_effect=responses) as invoke:
            result = prepare(config, workspace)

        self.assertEqual([call.args[0]["operation"] for call in invoke.call_args_list], [
            "prepare", "inspect",
        ])
        self.assertEqual(result["mount"]["mount_id"], "42")
        self.assertEqual(result["workspace"]["mount_root_inode"], 99)

    def test_prepare_adapter_rejects_mount_replacement_between_prepare_and_inspect(self):
        prepare = self.require("_prepare_ext4_workspace")
        workspace = self.workspace("run-1")
        responses = [
            self.response("prepare", workspace),
            self.response("inspect", workspace, prepare=False, mount_id="77"),
        ]
        config = {
            "sandbox": {
                "workspace_image_bytes": 64 * 1024 * 1024,
                "workspace_inode_limit": 1024,
            }
        }

        with mock.patch.object(runner, "_invoke_workspace_helper", side_effect=responses):
            with self.assertRaises(ValueError):
                prepare(config, workspace)

    def test_workspace_path_verification_rejects_replaced_mount_root(self):
        verify = self.require("_verify_ext4_workspace_path")
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary) / "workspace"
            workspace.mkdir()
            workspace.chmod(0o755)
            info = workspace.stat()
            status = self.status(workspace)
            status["workspace"]["mount_root_device"] = info.st_dev
            status["workspace"]["mount_root_inode"] = info.st_ino
            status["mount"]["major"] = os.major(info.st_dev)
            status["mount"]["minor"] = os.minor(info.st_dev)
            verify(workspace, status)

            status["workspace"]["mount_root_inode"] = info.st_ino + 1
            with self.assertRaises(ValueError):
                verify(workspace, status)

    def test_workspace_path_verification_rejects_wrong_owner_or_mode(self):
        verify = self.require("_verify_ext4_workspace_path")
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary) / "workspace"
            workspace.mkdir(mode=0o700)
            info = workspace.stat()
            status = self.status(workspace)
            status["workspace"]["mount_root_device"] = info.st_dev
            status["workspace"]["mount_root_inode"] = info.st_ino
            status["mount"]["major"] = 0
            status["mount"]["minor"] = 0
            with self.assertRaises(ValueError):
                verify(workspace, status)

    def test_run_identity_includes_ext4_mount_identity_when_present(self):
        run = {
            "profile": "p", "agent": "a", "model": "m",
            "source_fixture": "/fixture", "config_sha256": "a" * 64,
            "workspace": "/workspace", "artifacts": "/artifacts",
            "workspace_ext4": {"run_id": "run-1", "mount": {"mount_id": "42"}},
        }
        identity = runner.run_identity(run)
        self.assertIn("workspace_ext4", identity)
        self.assertEqual(identity["workspace_ext4"], run["workspace_ext4"])

    def test_ordinary_run_identity_remains_backward_compatible(self):
        run = {
            "profile": "p", "agent": "a", "model": "m",
            "source_fixture": "/fixture", "config_sha256": "a" * 64,
            "workspace": "/workspace", "artifacts": "/artifacts",
        }
        self.assertNotIn("workspace_ext4", runner.run_identity(run))


if __name__ == "__main__":
    unittest.main()
