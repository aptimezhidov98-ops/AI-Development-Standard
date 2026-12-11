"""TDD coverage for Generic Runner's ext4 prepare adapter."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import agent_benchmark_generic as runner
from scripts import workspace_helper as privileged_workspace_helper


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
                "minor": 7,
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
        status = self.status(workspace, prepare=prepare, mount_id=mount_id)
        if operation == "prepare":
            status["prepare_reused"] = False
        return {
            "protocol_version": 1,
            "ok": True,
            "operation": operation,
            "run_id": workspace.name,
            "status": status,
        }

    def test_runner_workspace_root_matches_privileged_helper_storage_layout(self):
        paths = privileged_workspace_helper.derive_storage_paths("path-parity-check")
        self.assertEqual(runner._EXT4_WORKSPACE_ROOT, paths["workspace"].parent)

    def test_helper_invocation_rejects_boolean_protocol_version(self):
        with mock.patch.object(runner.subprocess, "run") as subprocess_run:
            with self.assertRaises(ValueError):
                runner._invoke_workspace_helper({
                    "protocol_version": True,
                    "operation": "inspect",
                    "run_id": "run-1",
                })
        subprocess_run.assert_not_called()

    def test_prepare_adapter_rejects_non_loop_mount_source(self):
        prepare = self.require("_prepare_ext4_workspace")
        workspace = self.workspace("run-1")
        response = self.response("prepare", workspace)
        response["status"]["mount"]["source"] = "/dev/sda"
        response["status"]["mount"]["major"] = 8
        config = {
            "sandbox": {
                "workspace_image_bytes": 64 * 1024 * 1024,
                "workspace_inode_limit": 1024,
            }
        }
        inspect_response = self.response("inspect", workspace, prepare=False)
        inspect_response["status"]["mount"]["source"] = "/dev/sda"
        inspect_response["status"]["mount"]["major"] = 8
        with mock.patch.object(
            runner, "_invoke_workspace_helper", side_effect=[response, inspect_response]
        ) as invoke:
            with self.assertRaisesRegex(ValueError, "loop"):
                prepare(config, workspace)
        self.assertEqual(invoke.call_count, 1)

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
            status["workspace"]["parent_device"] = os.stat(workspace.parent).st_dev
            status["workspace"]["parent_inode"] = os.stat(workspace.parent).st_ino
            status["workspace"]["mount_root_device"] = info.st_dev
            status["workspace"]["mount_root_inode"] = info.st_ino
            status["mount"]["major"] = os.major(info.st_dev)
            status["mount"]["minor"] = os.minor(info.st_dev)
            verify(workspace, status)

            status["workspace"]["mount_root_inode"] = info.st_ino + 1
            with self.assertRaises(ValueError):
                verify(workspace, status)


    def test_workspace_path_verification_rejects_replaced_parent_identity(self):
        verify = self.require("_verify_ext4_workspace_path")
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary) / "workspace"
            workspace.mkdir()
            workspace.chmod(0o755)
            info = workspace.stat()
            parent = workspace.parent.stat()
            status = self.status(workspace)
            status["workspace"]["parent_device"] = parent.st_dev
            status["workspace"]["parent_inode"] = parent.st_ino
            status["workspace"]["mount_root_device"] = info.st_dev
            status["workspace"]["mount_root_inode"] = info.st_ino
            status["mount"]["major"] = os.major(info.st_dev)
            status["mount"]["minor"] = os.minor(info.st_dev)
            verify(workspace, status)

            status["workspace"]["parent_inode"] = parent.st_ino + 1
            with self.assertRaises(ValueError):
                verify(workspace, status)

    def test_workspace_path_verification_rejects_wrong_owner_or_mode(self):
        verify = self.require("_verify_ext4_workspace_path")
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary) / "workspace"
            workspace.mkdir(mode=0o700)
            info = workspace.stat()
            status = self.status(workspace)
            parent = workspace.parent.stat()
            status["workspace"]["parent_device"] = parent.st_dev
            status["workspace"]["parent_inode"] = parent.st_ino
            status["workspace"]["mount_root_device"] = info.st_dev
            status["workspace"]["mount_root_inode"] = info.st_ino
            status["mount"]["major"] = os.major(info.st_dev)
            status["mount"]["minor"] = os.minor(info.st_dev)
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




    def test_prepare_adapter_rejects_reused_ready_workspace(self):
        prepare = self.require("_prepare_ext4_workspace")
        workspace = self.workspace("run-1")
        reused_status = self.status(workspace, prepare=False)
        reused_status["prepare_reused"] = True
        response = {
            "protocol_version": 1,
            "ok": True,
            "operation": "prepare",
            "run_id": workspace.name,
            "status": reused_status,
        }
        config = {
            "sandbox": {
                "workspace_image_bytes": 64 * 1024 * 1024,
                "workspace_inode_limit": 1024,
            }
        }

        with mock.patch.object(runner, "_invoke_workspace_helper", return_value=response) as invoke:
            with self.assertRaisesRegex(ValueError, "already prepared"):
                prepare(config, workspace)
        self.assertEqual(invoke.call_count, 1)


class GenericRunnerExt4PrepareFlowTests(unittest.TestCase):
    def make_inputs(self, root):
        root = Path(root)
        fixture = root / "fixture"
        fixture.mkdir()
        (fixture / "TASK.md").write_text("Protected task instructions.\n", encoding="utf-8")
        plan = root / "plan.md"
        plan.write_text("Approved plan.\n", encoding="utf-8")
        config_path = root / "config.json"
        config_path.write_text("{}", encoding="utf-8")
        workspace_root = root / "ext4-workspaces"
        workspace_root.mkdir()
        workspace = workspace_root / "run-1"
        artifacts = root / "artifacts"
        config = {
            "schema_version": 1,
            "name": "ext4-test-profile",
            "fixture": "tests/fixtures/unused-for-mocked-load",
            "command": ["{python}", "-m", "unittest"],
            "timeout_seconds": 30,
            "expected_baseline_exit_code": 1,
            "baseline_required_patterns": ["FAIL: case"],
            "baseline_expected_failures": ["case"],
            "baseline_expected_passes": [],
            "protected_files": ["TASK.md"],
            "sandbox": {
                "mode": "required",
                "workspace_image_bytes": 64 * 1024 * 1024,
                "workspace_inode_limit": 1024,
            },
        }
        status = {
            "journal_schema_version": 8,
            "run_id": "run-1",
            "state": "lease_armed",
            "journal_revision": 9,
            "workspace": {
                "path": str(workspace),
                "parent_device": 8,
                "parent_inode": 10,
                "target_device": 8,
                "target_inode": 11,
                "mount_root_device": 1793,
                "mount_root_inode": 99,
            },
            "mount": {
                "generation": 1,
                "mount_id": "42",
                "filesystem": "ext4",
                "source": "/dev/loop7",
                "major": 7,
                "minor": 7,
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
            "prepare_reused": False,
        }
        args = runner.argparse.Namespace(
            config=config_path,
            workspace=workspace,
            artifacts=artifacts,
            plan_file=plan,
            agent="test-agent",
            model="test-model",
        )
        return args, config, fixture, workspace_root, workspace, artifacts, status

    def test_prepare_calls_helper_before_copy_and_binds_redacted_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            args, config, fixture, workspace_root, workspace, artifacts, status = self.make_inputs(temporary)
            events = []
            original_copy_fixture_contents = runner._copy_fixture_contents

            def prepare_helper(_config, path):
                events.append("helper")
                path.mkdir()
                return status

            def copy_fixture_contents(*copy_args, **copy_kwargs):
                events.append("copy")
                return original_copy_fixture_contents(*copy_args, **copy_kwargs)

            def inspect(path, expected):
                events.append("inspect")
                return expected

            baseline_output = "FAIL: case (Suite.case) ...\nRan 1 test in 0.001s\n"
            baseline = subprocess.CompletedProcess(args=[], returncode=1, stdout=baseline_output)

            with (
                mock.patch.object(runner, "_EXT4_WORKSPACE_ROOT", workspace_root),
                mock.patch.object(runner, "load_config", return_value=(config, fixture, "a" * 64)),
                mock.patch.object(runner, "_prepare_ext4_workspace", side_effect=prepare_helper),
                mock.patch.object(runner, "_verify_ext4_workspace_path", return_value={"device": 1793, "inode": 99}) as verify,
                mock.patch.object(runner, "_inspect_ext4_workspace", side_effect=inspect) as inspect_mock,
                mock.patch.object(runner, "_copy_fixture_contents", side_effect=copy_fixture_contents),
                mock.patch.object(runner, "run_command", side_effect=lambda *a, **k: (events.append("baseline") or baseline)),
            ):
                result = runner.prepare(args)

            self.assertEqual(result, 0)
            self.assertLess(events.index("helper"), events.index("copy"))
            self.assertLess(events.index("copy"), events.index("baseline"))
            self.assertEqual(events[-1], "inspect")
            self.assertEqual(inspect_mock.call_count, 3)
            self.assertGreaterEqual(verify.call_count, 4)
            run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(run["status"], "PREPARED")
            self.assertEqual(run["workspace_ext4"], status)
            self.assertNotIn("run_token", json.dumps(run))
            self.assertEqual(runner.run_identity(run)["workspace_ext4"], status)

    def test_prepare_preserves_nonempty_ext4_workspace_without_copying_fixture(self):
        with tempfile.TemporaryDirectory() as temporary:
            args, config, fixture, workspace_root, workspace, artifacts, status = self.make_inputs(temporary)

            def prepare_helper(_config, path):
                path.mkdir()
                (path / "preexisting").write_text("preserve for recovery", encoding="utf-8")
                return status

            with (
                mock.patch.object(runner, "_EXT4_WORKSPACE_ROOT", workspace_root),
                mock.patch.object(runner, "load_config", return_value=(config, fixture, "a" * 64)),
                mock.patch.object(runner, "_prepare_ext4_workspace", side_effect=prepare_helper),
                mock.patch.object(runner, "_verify_ext4_workspace_path", return_value={"device": 1, "inode": 2}),
                mock.patch.object(runner.shutil, "copytree") as copytree,
                mock.patch.object(runner, "run_command") as run_command,
            ):
                result = runner.prepare(args)

            self.assertEqual(result, 2)
            self.assertEqual((workspace / "preexisting").read_text(encoding="utf-8"), "preserve for recovery")
            self.assertFalse(artifacts.exists())
            copytree.assert_not_called()
            run_command.assert_not_called()

    def test_prepare_preserves_ext4_workspace_when_helper_fails_after_side_effect(self):
        with tempfile.TemporaryDirectory() as temporary:
            args, config, fixture, workspace_root, workspace, artifacts, _ = self.make_inputs(temporary)

            def failed_prepare(_config, path):
                path.mkdir()
                raise RuntimeError("helper response lost after possible mount creation")

            with (
                mock.patch.object(runner, "_EXT4_WORKSPACE_ROOT", workspace_root),
                mock.patch.object(runner, "load_config", return_value=(config, fixture, "a" * 64)),
                mock.patch.object(runner, "_prepare_ext4_workspace", side_effect=failed_prepare),
            ):
                result = runner.prepare(args)

            self.assertEqual(result, 2)
            self.assertTrue(workspace.is_dir(), "ambiguous ext4 workspace must be preserved")
            self.assertFalse(artifacts.exists(), "runner-owned partial artifacts may be removed")

    def test_prepare_rejects_existing_ext4_workspace_before_helper_invocation(self):
        with tempfile.TemporaryDirectory() as temporary:
            args, config, fixture, workspace_root, workspace, artifacts, _ = self.make_inputs(temporary)
            workspace.mkdir()
            with (
                mock.patch.object(runner, "_EXT4_WORKSPACE_ROOT", workspace_root),
                mock.patch.object(runner, "load_config", return_value=(config, fixture, "a" * 64)),
                mock.patch.object(runner, "_prepare_ext4_workspace") as helper,
            ):
                result = runner.prepare(args)

            self.assertEqual(result, 2)
            helper.assert_not_called()
            self.assertTrue(workspace.is_dir(), "existing ext4 workspace must be preserved")
            self.assertFalse(artifacts.exists())

    def test_prepare_rejects_workspace_outside_fixed_ext4_root_before_side_effects(self):
        with tempfile.TemporaryDirectory() as temporary:
            args, config, fixture, workspace_root, workspace, artifacts, _ = self.make_inputs(temporary)
            args.workspace = Path(temporary) / "other-root" / "run-1"
            args.workspace.parent.mkdir()
            with (
                mock.patch.object(runner, "_EXT4_WORKSPACE_ROOT", workspace_root),
                mock.patch.object(runner, "load_config", return_value=(config, fixture, "a" * 64)),
                mock.patch.object(runner, "_prepare_ext4_workspace") as helper,
            ):
                result = runner.prepare(args)

            self.assertEqual(result, 2)
            helper.assert_not_called()
            self.assertFalse(artifacts.exists())
            self.assertFalse(args.workspace.exists())


if __name__ == "__main__":
    unittest.main()
