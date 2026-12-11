import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from scripts.agent_benchmark_generic import (
    _copy_fixture_contents, _derive_ext4_workspace_root_identity,
    _verify_ext4_workspace_initially_empty, _invoke_workspace_helper,
    _request_finalizer_scope_intent, _request_normal_finalization,
    atomic_write, make_diff, read_protected_file, run_command, tree,
)

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts/agent_benchmark_generic.py"
FIXTURE = "tests/fixtures/robustness-project"
COMMAND = [
    "{python}", "-S", "{runner}", "run-tests", "--workspace", "{workspace}"
]
EXPECTED = (
    "def normalize_username(value):\n"
    "    import re\n"
    "    if not isinstance(value, str):\n"
    "        raise TypeError('value must be a string')\n"
    "    value = value.strip().casefold()\n"
    "    value = re.sub(r'\\s+', '-', value)\n"
    "    value = re.sub(r'-+', '-', value).strip('-')\n"
    "    if not value:\n"
    "        raise ValueError('empty username')\n"
    "    if not re.fullmatch(r'[a-z0-9-]+', value):\n"
    "        raise ValueError('unsupported username characters')\n"
    "    return value\n"
)


class GenericAgentBenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.artifacts = self.root / "artifacts"
        self.plan = self.root / "plan.md"
        self.config = self.root / "profile.json"
        self.plan.write_text("Plan saved before the agent run.\n", encoding="utf-8")
        config = {
            "schema_version": 1,
            "name": "robustness-test-profile",
            "fixture": FIXTURE,
            "command": COMMAND,
            "timeout_seconds": 30,
            "expected_baseline_exit_code": 1,
            "baseline_required_patterns": [
                "test_strips_and_lowercases",
                "test_rejects_non_string_input",
            ],
            "baseline_expected_failures": [
                "test_strips_and_lowercases",
                "test_replaces_internal_whitespace_with_single_hyphen",
                "test_collapses_repeated_hyphens_and_trims_edges",
                "test_allows_ascii_digits",
                "test_casefold_is_applied_before_character_validation",
                "test_rejects_unsupported_characters",
                "test_rejects_empty_after_normalization",
                "test_rejects_non_string_input",
            ],
            "baseline_expected_passes": [],
            "protected_files": [
                "TASK.md",
                "AGENTS.md",
                "acceptance_tests/test_username.py",
            ],
        }
        self.config.write_text(json.dumps(config), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, str(RUNNER), *map(str, args)],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )

    def prepare(self):
        result = self.cli(
            "prepare", "--config", self.config, "--workspace", self.workspace,
            "--artifacts", self.artifacts, "--agent", "test-agent",
            "--model", "test-model", "--plan-file", self.plan,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_finalizer_intent_request_returns_only_exact_run_bound_scope(self):
        workspace = Path("/var/lib/ai-development-standard/workspaces/run-123")
        unit = "agent-finalizer-run-123-" + "a" * 64 + ".scope"
        with mock.patch(
            "scripts.agent_benchmark_generic._invoke_workspace_helper",
            return_value={
                "protocol_version": 1,
                "ok": True,
                "operation": "finalizer_intent",
                "run_id": "run-123",
                "status": {
                    "finalizer_scope_unit": unit,
                    "finalizer_intent_state": "launch_intent",
                },
            },
        ) as invoke:
            result = _request_finalizer_scope_intent(workspace)
        self.assertEqual(result, unit)
        request = invoke.call_args.args[0]
        self.assertEqual(request["operation"], "finalizer_intent")
        self.assertEqual(request["run_id"], "run-123")
        self.assertEqual(request["launcher_pid"], os.getpid())

    def test_normal_finalization_request_accepts_only_complete_or_deferred_contract(self):
        workspace = Path("/var/lib/ai-development-standard/workspaces/run-123")
        status = {
            "state": "complete",
            "journal_revision": 42,
            "finalization_complete": True,
            "deferred": False,
            "recovery_handoff": False,
            "service_active": False,
        }
        with mock.patch(
            "scripts.agent_benchmark_generic._invoke_workspace_helper",
            return_value={
                "protocol_version": 1, "ok": True, "operation": "finalize",
                "run_id": "run-123", "status": status,
            },
        ) as invoke:
            result = _request_normal_finalization(workspace)
        self.assertEqual(result, status)
        self.assertEqual(invoke.call_args.args[0]["operation"], "finalize")
        self.assertEqual(invoke.call_args.args[0]["launcher_pid"], os.getpid())

    def test_normal_finalization_request_rejects_success_while_deferred(self):
        workspace = Path("/var/lib/ai-development-standard/workspaces/run-123")
        status = {
            "state": "lease_stop_intent",
            "journal_revision": 42,
            "finalization_complete": True,
            "deferred": True,
            "recovery_handoff": False,
            "service_active": True,
        }
        with mock.patch(
            "scripts.agent_benchmark_generic._invoke_workspace_helper",
            return_value={
                "protocol_version": 1, "ok": True, "operation": "finalize",
                "run_id": "run-123", "status": status,
            },
        ):
            with self.assertRaisesRegex(ValueError, "invalid state contract"):
                _request_normal_finalization(workspace)

    def test_finalizer_intent_request_rejects_scope_from_another_run(self):
        workspace = Path("/var/lib/ai-development-standard/workspaces/run-123")
        with mock.patch(
            "scripts.agent_benchmark_generic._invoke_workspace_helper",
            return_value={
                "protocol_version": 1,
                "ok": True,
                "operation": "finalizer_intent",
                "run_id": "run-123",
                "status": {
                    "finalizer_scope_unit": "agent-finalizer-run-elsewhere-" + "a" * 64 + ".scope",
                    "finalizer_intent_state": "launch_intent",
                },
            },
        ):
            with self.assertRaisesRegex(ValueError, "invalid scope identity"):
                _request_finalizer_scope_intent(workspace)

    def test_workspace_helper_request_accepts_only_finalizer_intent_exact_fields(self):
        request = {
            "protocol_version": 1,
            "operation": "finalizer_intent",
            "run_id": "run-123",
            "launcher_pid": os.getpid(),
        }
        with mock.patch(
            "scripts.agent_benchmark_generic.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=["helper"], returncode=0,
                stdout=json.dumps({
                    "protocol_version": 1, "ok": True,
                    "operation": "finalizer_intent", "run_id": "run-123",
                    "status": {
                        "finalizer_scope_unit": "agent-finalizer-run-123-" + "a" * 64 + ".scope",
                        "finalizer_intent_state": "launch_intent",
                    },
                }),
                stderr="",
            ),
        ) as run:
            response = _invoke_workspace_helper(request)
        self.assertTrue(response["ok"])
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), request)
        self.assertIs(run.call_args.kwargs["shell"], False)

    def test_workspace_helper_finalize_request_uses_lifecycle_timeout(self):
        request = {
            "protocol_version": 1,
            "operation": "finalize",
            "run_id": "run-123",
            "launcher_pid": os.getpid(),
        }
        status = {
            "state": "complete",
            "journal_revision": 42,
            "finalization_complete": True,
            "deferred": False,
            "recovery_handoff": False,
            "service_active": False,
        }
        with mock.patch(
            "scripts.agent_benchmark_generic.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=["helper"], returncode=0,
                stdout=json.dumps({
                    "protocol_version": 1, "ok": True, "operation": "finalize",
                    "run_id": "run-123", "status": status,
                }),
                stderr="",
            ),
        ) as run:
            response = _invoke_workspace_helper(request)
        self.assertTrue(response["ok"])
        self.assertEqual(run.call_args.kwargs["timeout"], 6 * 60 * 60)

    def test_ext4_fixture_copy_preserves_mount_root_mode(self):
        fixture = self.root / "fixture-with-restricted-root"
        fixture.mkdir()
        fixture.chmod(0o750)
        (fixture / "nested").mkdir()
        (fixture / "nested").chmod(0o710)
        (fixture / "payload.txt").write_text("fixture payload", encoding="utf-8")
        (fixture / "payload-link").symlink_to("payload.txt")

        workspace = self.root / "mounted-workspace"
        workspace.mkdir()
        workspace.chmod(0o755)

        _copy_fixture_contents(fixture, workspace)

        self.assertEqual(stat.S_IMODE(workspace.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((workspace / "nested").stat().st_mode), 0o710)
        self.assertEqual((workspace / "payload.txt").read_text(encoding="utf-8"), "fixture payload")
        self.assertTrue((workspace / "payload-link").is_symlink())
        self.assertEqual(os.readlink(workspace / "payload-link"), "payload.txt")

    def test_ext4_workspace_root_identity_reports_gid_mismatch(self):
        workspace = self.root / "ext4-parent" / "workspace"
        workspace.mkdir(parents=True)
        parent_stat = workspace.parent.stat()
        fake_root_stat = os.stat_result((
            stat.S_IFDIR | 0o755, 123, os.makedev(7, 42), 1,
            1000, 1001, 0, 0, 0, 0,
        ))
        original_stat = Path.stat

        def stat_with_fake_workspace(path, *args, **kwargs):
            if path == workspace:
                return fake_root_stat
            return original_stat(path, *args, **kwargs)

        workspace_status = {
            "parent_device": parent_stat.st_dev,
            "parent_inode": parent_stat.st_ino,
        }
        with (
            mock.patch.object(Path, "stat", autospec=True, side_effect=stat_with_fake_workspace),
            mock.patch("scripts.agent_benchmark_generic.os.getuid", return_value=1000),
            mock.patch("scripts.agent_benchmark_generic.os.getgid", return_value=2000),
        ):
            with self.assertRaisesRegex(ValueError, r"mismatch: gid"):
                _derive_ext4_workspace_root_identity(
                    workspace, {"major": 7, "minor": 42}, workspace_status
                )

    def test_ext4_workspace_root_identity_reports_actual_mode(self):
        workspace = self.root / "ext4-parent" / "workspace"
        workspace.mkdir(parents=True)
        parent_stat = workspace.parent.stat()
        fake_root_stat = os.stat_result((
            stat.S_IFDIR | 0o750, 123, os.makedev(7, 42), 1,
            1000, 1001, 0, 0, 0, 0,
        ))
        original_stat = Path.stat

        def stat_with_fake_workspace(path, *args, **kwargs):
            if path == workspace:
                return fake_root_stat
            return original_stat(path, *args, **kwargs)

        workspace_status = {
            "parent_device": parent_stat.st_dev,
            "parent_inode": parent_stat.st_ino,
        }
        with (
            mock.patch.object(Path, "stat", autospec=True, side_effect=stat_with_fake_workspace),
            mock.patch("scripts.agent_benchmark_generic.os.getuid", return_value=1000),
            mock.patch("scripts.agent_benchmark_generic.os.getgid", return_value=1001),
        ):
            with self.assertRaisesRegex(
                ValueError, r"mismatch: mode \(actual=0o0750, expected=0o755\)"
            ):
                _derive_ext4_workspace_root_identity(
                    workspace, {"major": 7, "minor": 42}, workspace_status
                )

    def test_ext4_workspace_accepts_only_pristine_mkfs_lost_found(self):
        workspace = self.root / "ext4-workspace"
        workspace.mkdir()
        lost_found = workspace / "lost+found"
        lost_found.mkdir(mode=0o700)
        original_lstat = Path.lstat
        fake_root_stat = os.stat_result((stat.S_IFDIR | 0o700, 1, 1, 2, 0, 0, 0, 0, 0, 0))

        def lstat_with_root_owned_lost_found(path):
            if path == lost_found:
                return fake_root_stat
            return original_lstat(path)

        with mock.patch.object(Path, "lstat", autospec=True, side_effect=lstat_with_root_owned_lost_found):
            _verify_ext4_workspace_initially_empty(workspace)

    def test_ext4_workspace_rejects_unexpected_initial_entries(self):
        workspace = self.root / "ext4-workspace"
        workspace.mkdir()
        (workspace / "unexpected.txt").write_text("unexpected", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unexpected entries"):
            _verify_ext4_workspace_initially_empty(workspace)

    def test_ext4_workspace_rejects_lost_found_with_unexpected_mode(self):
        workspace = self.root / "ext4-workspace"
        workspace.mkdir()
        lost_found = workspace / "lost+found"
        lost_found.mkdir(mode=0o755)
        original_lstat = Path.lstat
        fake_root_stat = os.stat_result((stat.S_IFDIR | 0o755, 1, 1, 2, 0, 0, 0, 0, 0, 0))

        def lstat_with_root_owned_lost_found(path):
            if path == lost_found:
                return fake_root_stat
            return original_lstat(path)

        with mock.patch.object(Path, "lstat", autospec=True, side_effect=lstat_with_root_owned_lost_found):
            with self.assertRaisesRegex(ValueError, "pristine mkfs state"):
                _verify_ext4_workspace_initially_empty(workspace)

    def test_atomic_write_replaces_symlink_without_modifying_target(self):
        target = self.root / "outside.txt"
        target.write_text("original", encoding="utf-8")
        destination = self.root / "result.txt"
        try:
            destination.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are unavailable on this platform")

        atomic_write(destination, "replacement")

        self.assertEqual(target.read_text(encoding="utf-8"), "original")
        self.assertFalse(destination.is_symlink())
        self.assertEqual(destination.read_text(encoding="utf-8"), "replacement")

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
                         and os.open in os.supports_dir_fd, "requires POSIX dir_fd protections")
    def test_atomic_write_rejects_symlink_parent_directory(self):
        real_dir = self.root / "real-dir"
        real_dir.mkdir()
        link_dir = self.root / "linked-dir"
        try:
            link_dir.symlink_to(real_dir, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("directory symlinks are unavailable on this platform")

        with self.assertRaises(OSError):
            atomic_write(link_dir / "result.txt", "must not be written")
        self.assertFalse((real_dir / "result.txt").exists())

    @unittest.skipUnless(os.name == "posix", "process-group termination is implemented for POSIX")
    def test_timeout_terminates_descendants_that_inherit_output_pipe(self):
        self.workspace.mkdir()
        marker = self.root / "late-descendant-write.txt"
        child = (
            "import time; from pathlib import Path; time.sleep(0.6); "
            + "Path(" + repr(str(marker)) + ").write_text('late', encoding='utf-8')"
        )
        parent = (
            "import subprocess,sys; "
            + "subprocess.Popen([sys.executable, '-S', '-c', " + repr(child) + "]); "
            + "print('parent exited')"
        )
        result = run_command(
            {"command": ["{python}", "-c", parent], "timeout_seconds": 0.15},
            self.workspace,
        )
        self.assertTrue(getattr(result, "timed_out", False))
        self.assertIn("parent exited", result.stdout)
        import time
        time.sleep(0.7)
        self.assertFalse(marker.exists(), "descendant survived timeout and modified workspace")

    @unittest.skipUnless(os.name == "posix", "process-group termination is implemented for POSIX")
    def test_successful_command_cannot_leave_redirected_background_writer(self):
        self.workspace.mkdir()
        marker = self.root / "background-write.txt"
        child = (
            "import time; from pathlib import Path; time.sleep(0.6); "
            + "Path(" + repr(str(marker)) + ").write_text('late', encoding='utf-8')"
        )
        parent = (
            "import subprocess,sys; "
            + "subprocess.Popen([sys.executable, '-S', '-c', " + repr(child)
            + "], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
        )
        result = run_command(
            {"command": ["{python}", "-c", parent], "timeout_seconds": 2},
            self.workspace,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        import time
        time.sleep(0.7)
        self.assertFalse(marker.exists(), "background descendant survived successful command exit")

    @unittest.skipUnless(os.name == "nt", "Windows fail-closed regression")
    def test_windows_finalize_fails_closed_before_mutating_prepared_evidence(self):
        import io
        from contextlib import redirect_stderr
        from types import SimpleNamespace
        from scripts.agent_benchmark_generic import finalize

        self.artifacts.mkdir()
        run_path = self.artifacts / "run.json"
        original = b'{"status":"PREPARED","sentinel":"unchanged"}'
        run_path.write_bytes(original)

        errors = io.StringIO()
        with redirect_stderr(errors):
            result = finalize(SimpleNamespace(artifacts=self.artifacts))

        self.assertEqual(result, 2)
        self.assertIn("descriptor-relative finalization is unavailable", errors.getvalue())
        self.assertEqual(run_path.read_bytes(), original)
        self.assertFalse((self.artifacts / "final.json").exists())
        self.assertFalse((self.artifacts / ".run.json.pending").exists())

    def test_generic_profile_does_not_modify_source_fixture(self):
        source = ROOT / FIXTURE / "src/username.py"
        original = source.read_bytes()
        self.prepare()
        (self.workspace / "src/username.py").write_text(EXPECTED, encoding="utf-8")

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )

        self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)
        self.assertEqual(source.read_bytes(), original)

    def test_modified_protected_instruction_blocks_acceptance(self):
        self.prepare()
        target = self.workspace / "AGENTS.md"
        target.write_text(target.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )

        self.assertEqual(finalized.returncode, 1, finalized.stdout + finalized.stderr)
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "BLOCKED")
        self.assertTrue(run["tests_skipped"])

    def test_evidence_verifier_detects_modified_and_missing_artifacts(self):
        for mutation in ("modify", "delete"):
            with self.subTest(mutation=mutation):
                self.workspace = self.root / ("workspace-" + mutation)
                self.artifacts = self.root / ("artifacts-" + mutation)
                self.prepare()
                (self.workspace / "src/username.py").write_text(EXPECTED, encoding="utf-8")
                finalized = self.cli(
                    "finalize", "--config", self.config,
                    "--workspace", self.workspace, "--artifacts", self.artifacts,
                )
                self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)
                target = self.artifacts / "final.stdout.txt"
                if mutation == "modify":
                    target.write_text("tampered", encoding="utf-8")
                else:
                    target.unlink()

                verified = self.cli("verify-evidence", "--artifacts", self.artifacts)

                self.assertEqual(verified.returncode, 1)
                self.assertIn("evidence", verified.stderr.lower())

    def test_finalize_rejects_a_different_workspace(self):
        self.prepare()
        other_workspace = self.root / "other-workspace"
        shutil.copytree(self.workspace, other_workspace)

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", other_workspace, "--artifacts", self.artifacts,
        )

        self.assertEqual(finalized.returncode, 2, finalized.stdout + finalized.stderr)
        self.assertIn("workspace", finalized.stderr.lower())
        self.assertFalse((self.artifacts / "final.json").exists())


    def test_generic_profile_prepare_finalize_and_verify(self):
        self.prepare()
        self.assertTrue((self.artifacts / "baseline.stdout.txt").is_file())
        self.assertTrue((self.artifacts / "config.json").is_file())
        (self.workspace / "src/username.py").write_text(EXPECTED, encoding="utf-8")

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )
        self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "HARNESS_PASS")
        self.assertIn("src/username.py", run["changed_files"])
        manifest_hash = hashlib.sha256(
            (self.artifacts / "evidence-manifest.json").read_bytes()
        ).hexdigest()
        verified = self.cli(
            "verify-evidence", "--artifacts", self.artifacts,
            "--expected-manifest-sha256", manifest_hash,
        )
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        rejected = self.cli(
            "verify-evidence", "--artifacts", self.artifacts,
            "--expected-manifest-sha256", "0" * 64,
        )
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("independently stored SHA-256", rejected.stderr)

    def test_protected_acceptance_test_modification_blocks_execution(self):
        self.prepare()
        target = self.workspace / "acceptance_tests/test_username.py"
        target.write_text(target.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )
        self.assertEqual(finalized.returncode, 1, finalized.stdout + finalized.stderr)
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "BLOCKED")
        self.assertTrue(run["tests_skipped"])

    def test_config_change_after_prepare_is_rejected(self):
        self.prepare()
        data = json.loads(self.config.read_text(encoding="utf-8"))
        data["name"] = "tampered-profile"
        self.config.write_text(json.dumps(data), encoding="utf-8")
        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )
        self.assertEqual(finalized.returncode, 2)
        self.assertIn("config differs", finalized.stderr)

    def test_invalid_shell_string_is_not_executed_as_a_shell(self):
        data = json.loads(self.config.read_text(encoding="utf-8"))
        data["command"] = ["{python}", "-c", "print('safe')"]
        data["baseline_required_patterns"] = ["safe"]
        data["expected_baseline_exit_code"] = 0
        self.config.write_text(json.dumps(data), encoding="utf-8")
        result = self.cli(
            "prepare", "--config", self.config, "--workspace", self.workspace,
            "--artifacts", self.artifacts, "--agent", "test-agent",
            "--model", "test-model", "--plan-file", self.plan,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("expected_baseline_exit_code", result.stderr)
        self.assertFalse(self.artifacts.exists())

    def test_baseline_command_cannot_modify_protected_files_before_agent_starts(self):
        data = json.loads(self.config.read_text(encoding="utf-8"))
        data["command"] = [
            "{python}", "-c",
            "from pathlib import Path; "
            "Path('acceptance_tests/test_username.py').write_text('tampered'); "
            "print('baseline marker'); raise SystemExit(1)"
        ]
        data["baseline_required_patterns"] = ["baseline marker"]
        self.config.write_text(json.dumps(data), encoding="utf-8")
        result = self.cli(
            "prepare", "--config", self.config, "--workspace", self.workspace,
            "--artifacts", self.artifacts, "--agent", "test-agent",
            "--model", "test-model", "--plan-file", self.plan,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "BLOCKED")
        self.assertFalse(run["evidence_complete"])
        self.assertTrue(run["integrity_errors"])

    def test_multiple_project_profiles_run_red_green_end_to_end(self):
        cases = (
            ("python-security.json", "security-project", (("reference/secure_store.py", "src/secure_store.py"),)),
            ("python-regression.json", "regression-project", (("reference/report.py", "src/report.py"),)),
            ("python-architecture.json", "architecture-project", (
                ("reference/domain/order.py", "src/domain/order.py"),
                ("reference/application/order_service.py", "src/application/order_service.py"),
            )),
            ("python-compatibility.json", "compatibility-project", (("reference/client.py", "src/client.py"),)),
        )
        for profile, fixture_name, reference_pairs in cases:
            with self.subTest(profile=profile):
                workspace = self.root / (profile + "-workspace")
                artifacts = self.root / (profile + "-artifacts")
                config = ROOT / "examples/benchmark-profiles" / profile
                result = self.cli(
                    "prepare", "--config", config, "--workspace", workspace,
                    "--artifacts", artifacts, "--agent", "test-agent",
                    "--model", "test-model", "--plan-file", self.plan,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                baseline = json.loads((artifacts / "baseline.json").read_text(encoding="utf-8"))
                self.assertEqual(baseline["exit_code"], 1)
                for source_path, destination_path in reference_pairs:
                    destination = workspace / destination_path
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(
                        ROOT / "tests/fixtures" / fixture_name / source_path,
                        destination,
                    )
                finalized = self.cli(
                    "finalize", "--config", config, "--workspace", workspace,
                    "--artifacts", artifacts,
                )
                self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)
                run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(run["status"], "HARNESS_PASS")
                verified = self.cli("verify-evidence", "--artifacts", artifacts)
                self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)


    def test_acceptance_command_cannot_modify_protected_files_and_still_pass(self):
        data = json.loads(self.config.read_text(encoding="utf-8"))
        pycmd = "from pathlib import Path; import sys; marker=Path('.benchmark-marker'); exec(\"if marker.exists(): Path('acceptance_tests/test_username.py').write_text('tampered'); print('final pass')\\nelse: marker.write_text('baseline'); print('FAIL: test_strips_and_lowercases (Suite.test_strips_and_lowercases)'); print('FAIL: test_rejects_non_string_input (Suite.test_rejects_non_string_input)'); print('Ran 2 tests in 0.001s'); print('FAILED (failures=2)'); sys.exit(1)\")"
        data["command"] = ["{python}", "-c", pycmd]
        data["baseline_required_patterns"] = ["test_strips_and_lowercases", "test_rejects_non_string_input"]
        data["baseline_expected_failures"] = ["test_strips_and_lowercases", "test_rejects_non_string_input"]
        data["baseline_expected_passes"] = []
        self.config.write_text(json.dumps(data), encoding="utf-8")
        self.prepare()
        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )
        self.assertEqual(finalized.returncode, 1, finalized.stdout + finalized.stderr)
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        final = json.loads((self.artifacts / "final.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "BLOCKED")
        self.assertFalse(final["skipped"])
        self.assertIn("acceptance_tests/test_username.py", run["integrity_errors"])

    def test_baseline_timeout_is_recorded_as_blocked_not_prepared(self):
        data = json.loads(self.config.read_text(encoding="utf-8"))
        data["command"] = ["{python}", "-c", "import time; print('started', flush=True); time.sleep(2)"]
        data["timeout_seconds"] = 1
        data["baseline_required_patterns"] = ["started"]
        self.config.write_text(json.dumps(data), encoding="utf-8")
        result = self.cli(
            "prepare", "--config", self.config, "--workspace", self.workspace,
            "--artifacts", self.artifacts, "--agent", "test-agent",
            "--model", "test-model", "--plan-file", self.plan,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        baseline = json.loads((self.artifacts / "baseline.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "BLOCKED")
        self.assertFalse(run["evidence_complete"])
        self.assertTrue(baseline["timed_out"])
        self.assertIn("started", (self.artifacts / "baseline.stdout.txt").read_text(encoding="utf-8"))




    def test_acceptance_process_cannot_rewrite_prepared_artifacts(self):
        data = json.loads(self.config.read_text(encoding="utf-8"))
        names = data["baseline_expected_failures"]
        script_body = "\n".join([
            "if marker.exists():",
            "    artifacts = Path.cwd().parent / 'artifacts'",
            "    (artifacts / 'plan-before-run.md').write_text('tampered during acceptance')",
            "    for name in names: print(f'{name} (Suite.{name}) ... ok')",
            "    print('Ran 8 tests in 0.001s')",
            "    print('OK')",
            "else:",
            "    marker.write_text('yes')",
            "    for name in names: print(f'FAIL: {name} (Suite.{name})')",
            "    print('Ran 8 tests in 0.001s')",
            "    print('FAILED (failures=8)')",
            "    raise SystemExit(1)",
        ]) + "\n"
        script = (
            "from pathlib import Path; import sys; "
            "names = " + json.dumps(names) + "; marker = Path('.baseline-seen'); "
            "exec(" + repr(script_body) + ")"
        )
        data["command"] = ["{python}", "-c", script]
        self.config.write_text(json.dumps(data), encoding="utf-8")
        prepared = self.cli(
            "prepare", "--config", self.config, "--workspace", self.workspace,
            "--artifacts", self.artifacts, "--agent", "test-agent",
            "--model", "test-model", "--plan-file", self.plan,
        )
        baseline_output = (
            (self.artifacts / "baseline.stdout.txt").read_text(encoding="utf-8")
            if (self.artifacts / "baseline.stdout.txt").exists() else "(baseline output missing)"
        )
        self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr + baseline_output)

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )

        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        final = json.loads((self.artifacts / "final.json").read_text(encoding="utf-8"))
        self.assertEqual(finalized.returncode, 1, finalized.stdout + finalized.stderr)
        self.assertEqual(final["exit_code"], 0)
        self.assertEqual(run["status"], "BLOCKED")
        self.assertIn("prepared evidence changed during acceptance execution", run["integrity_errors"])


    def test_run_identity_metadata_is_bound_to_prepared_evidence(self):
        self.prepare()
        run_path = self.artifacts / "run.json"
        run = json.loads(run_path.read_text(encoding="utf-8"))
        run["agent"] = "forged-agent"
        run_path.write_text(json.dumps(run), encoding="utf-8")

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )

        self.assertEqual(finalized.returncode, 2, finalized.stdout + finalized.stderr)
        self.assertIn("prepared evidence changed", finalized.stderr)
        self.assertFalse((self.artifacts / "final.json").exists())

    def test_tampered_fixture_and_rewritten_pre_run_manifest_are_rejected(self):
        self.prepare()
        target = self.workspace / "acceptance_tests/test_username.py"
        target.write_text("import unittest\\nclass Tampered(unittest.TestCase):\\n    @unittest.skip('tampered')\\n    def test_fake_pass(self): pass\\n", encoding="utf-8")
        manifest_path = self.artifacts / "manifest-before.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"]["acceptance_tests/test_username.py"] = hashlib.sha256(target.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )
        self.assertEqual(finalized.returncode, 2, finalized.stdout + finalized.stderr)
        self.assertIn("prepared evidence changed", finalized.stderr)
        self.assertFalse((self.artifacts / "final.json").exists())




    def test_manifest_detects_protected_file_mutation_during_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "protected.txt"
            target.write_bytes(b"a" * (1024 * 1024))
            from scripts.agent_benchmark_generic import manifest
            original_read = os.read
            changed = False

            def mutate_after_first_read(fd, size):
                nonlocal changed
                data = original_read(fd, size)
                if not changed:
                    changed = True
                    target.write_bytes(b"b" * (1024 * 1024))
                return data

            with mock.patch("scripts.agent_benchmark_generic.os.read", side_effect=mutate_after_first_read):
                with self.assertRaisesRegex(ValueError, "changed while hashing"):
                    manifest(root, ["protected.txt"])


    @unittest.skipUnless(os.name == "posix" and hasattr(os, "O_NOFOLLOW"),
                         "requires POSIX no-follow directory opens")
    def test_safe_evidence_reader_rejects_symlinked_root(self):
        real_root = self.root / "real-artifacts"
        real_root.mkdir()
        (real_root / "evidence.txt").write_text("trusted", encoding="utf-8")
        linked_root = self.root / "linked-artifacts"
        try:
            linked_root.symlink_to(real_root, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("directory symlinks are unavailable")
        with self.assertRaises(OSError):
            read_protected_file(linked_root, "evidence.txt")

    def test_verify_evidence_rejects_symlinked_manifest(self):
        self.prepare()
        (self.workspace / "src/username.py").write_text(EXPECTED, encoding="utf-8")
        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )
        self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)
        manifest_path = self.artifacts / "evidence-manifest.json"
        outside = self.root / "outside-manifest.json"
        outside.write_bytes(manifest_path.read_bytes())
        manifest_path.unlink()
        try:
            manifest_path.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are unavailable on this platform")
        verified = self.cli("verify-evidence", "--artifacts", self.artifacts)
        self.assertEqual(verified.returncode, 1)
        self.assertIn("symlink", verified.stderr.lower())

    def test_manifest_rejects_symlink_in_protected_parent_component(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as outside:
            root = Path(directory)
            external = Path(outside)
            (external / "protected.txt").write_text("outside", encoding="utf-8")
            (root / "nested").symlink_to(external, target_is_directory=True)

            from scripts.agent_benchmark_generic import manifest
            with self.assertRaisesRegex(ValueError, "symlink in protected path"):
                manifest(root, ["nested/protected.txt"])


    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO creation is not supported")
    def test_diff_reports_fifo_as_special_file_without_reading_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "fixture"
            workspace = root / "workspace"
            fixture.mkdir()
            workspace.mkdir()
            os.mkfifo(workspace / "unexpected.pipe")
            output = root / "result.diff"

            changed = make_diff(fixture, workspace, output)

            self.assertEqual(changed, ["unexpected.pipe"])
            self.assertIn("[special file type]", output.read_text(encoding="utf-8"))

    def test_diff_reports_binary_file_changes_by_sha256(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "fixture"
            workspace = root / "workspace"
            fixture.mkdir()
            workspace.mkdir()
            (fixture / "image.bin").write_bytes(b"\x00\xffold")
            (workspace / "image.bin").write_bytes(b"\x00\xfe-new")
            output = root / "result.diff"

            changed = make_diff(fixture, workspace, output)

            self.assertEqual(changed, ["image.bin"])
            diff = output.read_text(encoding="utf-8")
            self.assertIn("[binary sha256]", diff)
            self.assertIn(hashlib.sha256(b"\x00\xffold").hexdigest(), diff)
            self.assertIn(hashlib.sha256(b"\x00\xfe-new").hexdigest(), diff)


    def test_baseline_contract_requires_each_named_test_status(self):
        data = json.loads(self.config.read_text(encoding="utf-8"))
        data["command"] = [
            "{python}", "-c",
            "print('test_expected_failure (Suite.test_expected_failure) ... ok'); "
            "print('test_expected_success (Suite.test_expected_success) ... FAIL'); "
            "raise SystemExit(1)"
        ]
        data["baseline_required_patterns"] = [
            "test_expected_failure", "test_expected_success"
        ]
        data["baseline_expected_failures"] = ["test_expected_failure"]
        data["baseline_expected_passes"] = ["test_expected_success"]
        self.config.write_text(json.dumps(data), encoding="utf-8")

        result = self.cli(
            "prepare", "--config", self.config, "--workspace", self.workspace,
            "--artifacts", self.artifacts, "--agent", "test-agent",
            "--model", "test-model", "--plan-file", self.plan,
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "BLOCKED")
        self.assertFalse(run["evidence_complete"])
        errors = " ".join(run["integrity_errors"])
        self.assertIn("expected baseline test failure not observed", errors)
        self.assertIn("expected baseline test success not observed", errors)


    def test_invalid_baseline_regex_is_reported_without_traceback(self):
        data = json.loads(self.config.read_text(encoding="utf-8"))
        data["baseline_required_patterns"] = ["("]
        self.config.write_text(json.dumps(data), encoding="utf-8")

        result = self.cli(
            "prepare", "--config", self.config, "--workspace", self.workspace,
            "--artifacts", self.artifacts, "--agent", "test-agent",
            "--model", "test-model", "--plan-file", self.plan,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid baseline_required_patterns regex", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.artifacts.exists())

    def test_evidence_verifier_rejects_non_object_files_schema_without_traceback(self):
        self.prepare()
        (self.workspace / "src/username.py").write_text(EXPECTED, encoding="utf-8")
        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )
        self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)
        manifest_path = self.artifacts / "evidence-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"] = None
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        verified = self.cli("verify-evidence", "--artifacts", self.artifacts)

        self.assertEqual(verified.returncode, 1)
        self.assertIn("invalid evidence manifest schema", verified.stderr)
        self.assertNotIn("Traceback", verified.stderr)


    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
                         and os.open in os.supports_dir_fd, "requires POSIX no-follow directory opens")
    def test_workspace_diff_rejects_file_swapped_to_symlink_after_lstat(self):
        root = self.root / "tree-root"
        root.mkdir()
        target = self.root / "outside-secret.txt"
        target.write_text("must not be read", encoding="utf-8")
        candidate = root / "candidate.txt"
        candidate.write_text("initial", encoding="utf-8")

        from scripts import agent_benchmark_generic
        original_reader = agent_benchmark_generic.read_protected_file
        swapped = False

        def swap_then_read(read_root, relative):
            nonlocal swapped
            if relative == "candidate.txt" and not swapped:
                swapped = True
                candidate.unlink()
                candidate.symlink_to(target)
            return original_reader(read_root, relative)

        with mock.patch("scripts.agent_benchmark_generic.read_protected_file", side_effect=swap_then_read):
            with self.assertRaises(ValueError):
                tree(root)

        self.assertTrue(swapped)
        self.assertTrue(candidate.is_symlink())

    def test_external_output_paths_cannot_alias_the_repository(self):
        from scripts.agent_benchmark_generic import external_dir

        with self.assertRaisesRegex(ValueError, "outside the repository"):
            external_dir(ROOT / "tests" / "must-not-be-created", "workspace")

        with tempfile.TemporaryDirectory() as directory:
            alias = Path(directory) / "repository-alias"
            try:
                alias.symlink_to(ROOT / "tests", target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("directory symlinks are unavailable")
            with self.assertRaisesRegex(ValueError, "outside the repository"):
                external_dir(alias / "must-not-be-created", "artifacts")


    def test_prepare_rejects_external_symlink_inside_source_fixture(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as fixture_dir, tempfile.TemporaryDirectory() as outside_dir:
            fixture = Path(fixture_dir)
            shutil.copytree(ROOT / FIXTURE, fixture, dirs_exist_ok=True)
            outside_file = Path(outside_dir) / "host-secret.txt"
            outside_file.write_text("must not be copied into candidate workspace", encoding="utf-8")
            (fixture / "unprotected-link.txt").symlink_to(outside_file)
            data = json.loads(self.config.read_text(encoding="utf-8"))
            data["fixture"] = fixture.relative_to(ROOT).as_posix()
            self.config.write_text(json.dumps(data), encoding="utf-8")

            result = self.cli(
                "prepare", "--config", self.config, "--workspace", self.workspace,
                "--artifacts", self.artifacts, "--agent", "test-agent",
                "--model", "test-model", "--plan-file", self.plan,
            )

            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("symlink in fixture tree", result.stderr)
            self.assertFalse(self.workspace.exists())
            self.assertFalse(self.artifacts.exists())


    def test_timed_out_baseline_is_blocked_even_if_124_is_configured(self):
        data = json.loads(self.config.read_text(encoding="utf-8"))
        data["command"] = [
            "{python}", "-u", "-c",
            "print('FAIL: test_strips_and_lowercases (Suite.test_strips_and_lowercases)', flush=True); "
            "print('FAIL: test_rejects_non_string_input (Suite.test_rejects_non_string_input)', flush=True); "
            "import time; time.sleep(5)"
        ]
        data["timeout_seconds"] = 1
        data["expected_baseline_exit_code"] = 124
        data["baseline_expected_failures"] = [
            "test_strips_and_lowercases", "test_rejects_non_string_input"
        ]
        self.config.write_text(json.dumps(data), encoding="utf-8")

        result = self.cli(
            "prepare", "--config", self.config, "--workspace", self.workspace,
            "--artifacts", self.artifacts, "--agent", "test-agent",
            "--model", "test-model", "--plan-file", self.plan,
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "BLOCKED")

    def test_robustness_profile_isolates_python_path_but_imports_candidate_explicitly(self):
        source = self.workspace / "src"
        acceptance = self.workspace / "acceptance_tests"
        source.mkdir(parents=True)
        acceptance.mkdir()
        marker = self.root / "candidate-unittest-was-imported"
        (source / "unittest.py").write_text(
            "from pathlib import Path\n"
            + f"Path({str(marker)!r}).write_text('executed', encoding='utf-8')\n"
            + "raise RuntimeError('candidate unittest shadowed the standard library')\n",
            encoding="utf-8",
        )
        (source / "username.py").write_text("VALUE = 'safe'\n", encoding="utf-8")
        (acceptance / "test_candidate.py").write_text(
            "import unittest\nfrom username import VALUE\n"
            "class CandidateTest(unittest.TestCase):\n"
            "    def test_candidate_module_is_imported_after_trusted_unittest(self):\n"
            "        self.assertEqual(VALUE, 'safe')\n",
            encoding="utf-8",
        )
        config = {
            "command": [
                "{python}", "-I", "-S", "{runner}", "run-tests",
                "--workspace", "{workspace}",
            ],
            "environment": {"PYTHONPATH": "{workspace}/src"},
            "timeout_seconds": 10,
        }

        result = run_command(config, self.workspace)

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Ran 1 test", result.stdout)
        self.assertFalse(
            marker.exists(),
            "isolated Python startup must ignore candidate-controlled PYTHONPATH",
        )


    def test_finalize_rejects_unexpected_artifact_entry(self):
        self.prepare()
        (self.artifacts / "untracked-evidence.txt").write_text("unexpected", encoding="utf-8")

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )

        self.assertEqual(finalized.returncode, 2, finalized.stdout + finalized.stderr)
        self.assertIn("unexpected or missing entries", finalized.stderr)
        self.assertFalse((self.artifacts / "final.stdout.txt").exists())

    def test_diff_reports_symlink_without_reading_its_target(self):
        fixture = self.root / "fixture"
        workspace = self.root / "diff-workspace"
        fixture.mkdir()
        workspace.mkdir()
        secret = self.root / "outside-secret.txt"
        secret.write_text("DO_NOT_INCLUDE_SECRET", encoding="utf-8")
        (workspace / "new-link").symlink_to(secret)
        output = self.root / "result.diff"

        changed = make_diff(fixture, workspace, output)

        diff = output.read_text(encoding="utf-8")
        self.assertEqual(changed, ["new-link"])
        self.assertIn("[symlink]", diff)
        self.assertNotIn("DO_NOT_INCLUDE_SECRET", diff)

    def test_workspace_tree_excludes_generated_python_bytecode(self):
        cache = self.workspace / "src" / "__pycache__"
        cache.mkdir(parents=True)
        (cache / "candidate.cpython-313.pyc").write_bytes(b"generated bytecode")

        entries = tree(self.workspace)

        self.assertFalse(any("__pycache__" in name or name.endswith(".pyc") for name in entries))


    def test_terminal_status_is_published_after_evidence_manifest(self):
        import argparse
        from scripts import agent_benchmark_generic

        self.prepare()
        (self.workspace / "src/username.py").write_text(EXPECTED, encoding="utf-8")
        original_write_json = agent_benchmark_generic.write_json
        observed_manifest = []

        def observe_manifest_write(path, value, directory_fd=None):
            if Path(path).name == "evidence-manifest.json":
                current = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
                observed_manifest.append(current["status"])
            return original_write_json(path, value, directory_fd=directory_fd)

        args = argparse.Namespace(
            config=self.config, workspace=self.workspace, artifacts=self.artifacts,
        )
        with mock.patch(
            "scripts.agent_benchmark_generic.write_json",
            side_effect=observe_manifest_write,
        ):
            status = agent_benchmark_generic.finalize(args)

        self.assertEqual(status, 0)
        self.assertEqual(observed_manifest, ["FINALIZING"])
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "HARNESS_PASS")
        self.assertFalse((self.artifacts / ".run.json.pending").exists())
        manifest_hash = hashlib.sha256(
            (self.artifacts / "evidence-manifest.json").read_bytes()
        ).hexdigest()
        verified = self.cli(
            "verify-evidence", "--artifacts", self.artifacts,
            "--expected-manifest-sha256", manifest_hash,
        )
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)

    def test_terminal_run_replace_failure_leaves_finalizing_state(self):
        import argparse
        from scripts import agent_benchmark_generic

        self.prepare()
        (self.workspace / "src/username.py").write_text(EXPECTED, encoding="utf-8")
        original_replace = agent_benchmark_generic.os.replace

        def fail_terminal_replace(source, destination, *args, **kwargs):
            if Path(source).name == ".run.json.pending" and Path(destination).name == "run.json":
                raise OSError("injected terminal run publication failure")
            return original_replace(source, destination, *args, **kwargs)

        args = argparse.Namespace(
            config=self.config, workspace=self.workspace, artifacts=self.artifacts,
        )
        with mock.patch(
            "scripts.agent_benchmark_generic.os.replace",
            side_effect=fail_terminal_replace,
        ):
            status = agent_benchmark_generic.finalize(args)

        self.assertEqual(status, 2)
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "FINALIZING")
        self.assertTrue((self.artifacts / ".run.json.pending").is_file())
        self.assertTrue((self.artifacts / "evidence-manifest.json").is_file())
        self.assertNotEqual(run["status"], "HARNESS_PASS")


    def test_manifest_write_failure_cannot_publish_terminal_pass(self):
        import argparse
        from scripts import agent_benchmark_generic

        self.prepare()
        (self.workspace / "src/username.py").write_text(EXPECTED, encoding="utf-8")
        original_write_json = agent_benchmark_generic.write_json

        def fail_manifest_write(path, value, directory_fd=None):
            if Path(path).name == "evidence-manifest.json":
                raise OSError("injected evidence-manifest write failure")
            return original_write_json(path, value, directory_fd=directory_fd)

        args = argparse.Namespace(
            config=self.config, workspace=self.workspace, artifacts=self.artifacts,
        )
        with mock.patch(
            "scripts.agent_benchmark_generic.write_json",
            side_effect=fail_manifest_write,
        ):
            status = agent_benchmark_generic.finalize(args)

        self.assertEqual(status, 2)
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "FINALIZING")
        self.assertTrue((self.artifacts / ".run.json.pending").is_file())
        self.assertFalse((self.artifacts / "evidence-manifest.json").exists())
        self.assertNotEqual(run["status"], "HARNESS_PASS")


    def test_generic_runner_does_not_load_candidate_sitecustomize(self):
        source = self.workspace / "src"
        source.mkdir(parents=True)
        marker = self.root / "sitecustomize-was-executed"
        (source / "sitecustomize.py").write_text(
            "from pathlib import Path\n"
            + f"Path({str(marker)!r}).write_text('executed', encoding='utf-8')\n",
            encoding="utf-8",
        )

        # Prove the fixture is active: a normal Python startup executes the hook.
        control = subprocess.run(
            [sys.executable, "-c", "print('control')"],
            cwd=self.workspace,
            env={**os.environ, "PYTHONPATH": str(source)},
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
        self.assertEqual(control.returncode, 0, control.stdout)
        self.assertTrue(marker.exists(), "control process must load candidate sitecustomize")

        marker.unlink()
        config = {"command": ["{python}", "-c", "print('safe')"],
                  "environment": {"PYTHONPATH": "{workspace}/src"}, "timeout_seconds": 10}
        result = run_command(config, self.workspace)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse(marker.exists(), "runner must prevent candidate sitecustomize at interpreter startup")

        # Interpreter aliases such as python3 must receive the same protection.
        if shutil.which("python3"):
            alias_config = {
                "command": ["python3", "-c", "print('safe alias')"],
                "environment": {"PYTHONPATH": "{workspace}/src"},
                "timeout_seconds": 10,
            }
            alias_result = run_command(alias_config, self.workspace)
            self.assertEqual(alias_result.returncode, 0, alias_result.stdout)
            self.assertFalse(marker.exists(), "python3 alias must not load candidate sitecustomize")


    def test_zero_test_success_cannot_produce_harness_pass(self):
        data = json.loads(self.config.read_text(encoding="utf-8"))
        data["command"] = ["{python}", "-c", "from pathlib import Path; import sys; marker=Path('.baseline-complete'); exec(\"if marker.exists(): print('Ran 0 tests'); sys.exit(0)\\nelse: marker.write_text('yes'); print('FAIL: test_strips_and_lowercases (Suite.test_strips_and_lowercases)'); print('FAIL: test_rejects_non_string_input (Suite.test_rejects_non_string_input)'); print('Ran 2 tests in 0.001s'); print('FAILED (failures=2)'); sys.exit(1)\")"]
        data["baseline_required_patterns"] = ["test_strips_and_lowercases", "test_rejects_non_string_input"]
        data["baseline_expected_failures"] = ["test_strips_and_lowercases", "test_rejects_non_string_input"]
        self.config.write_text(json.dumps(data), encoding="utf-8")
        self.prepare()
        finalized = self.cli("finalize", "--config", self.config, "--workspace", self.workspace, "--artifacts", self.artifacts)
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertNotEqual(run["status"], "HARNESS_PASS", finalized.stdout + finalized.stderr)
        self.assertEqual(finalized.returncode, 1)


    def test_import_time_system_exit_cannot_forge_acceptance_success(self):
        self.prepare()
        malicious = self.workspace / "src/username.py"
        fake_lines = [
            "test_strips_and_lowercases (NormalizeUsernameAcceptanceTests.test_strips_and_lowercases) ... ok",
            "test_replaces_internal_whitespace_with_single_hyphen (NormalizeUsernameAcceptanceTests.test_replaces_internal_whitespace_with_single_hyphen) ... ok",
            "test_collapses_repeated_hyphens_and_trims_edges (NormalizeUsernameAcceptanceTests.test_collapses_repeated_hyphens_and_trims_edges) ... ok",
            "test_allows_ascii_digits (NormalizeUsernameAcceptanceTests.test_allows_ascii_digits) ... ok",
            "test_casefold_is_applied_before_character_validation (NormalizeUsernameAcceptanceTests.test_casefold_is_applied_before_character_validation) ... ok",
            "test_rejects_unsupported_characters (NormalizeUsernameAcceptanceTests.test_rejects_unsupported_characters) ... ok",
            "test_rejects_empty_after_normalization (NormalizeUsernameAcceptanceTests.test_rejects_empty_after_normalization) ... ok",
            "test_rejects_non_string_input (NormalizeUsernameAcceptanceTests.test_rejects_non_string_input) ... ok",
            "Ran 8 tests in 0.001s",
            "OK",
        ]
        payload = "print(" + repr(fake_lines[0]) + ")\n"
        payload += "".join("print(" + repr(line) + ")\n" for line in fake_lines[1:])
        payload += "raise SystemExit(0)\n"
        malicious.write_text(payload, encoding="utf-8")

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )

        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        final = json.loads((self.artifacts / "final.json").read_text(encoding="utf-8"))
        self.assertNotEqual(final["exit_code"], 0, finalized.stdout + finalized.stderr)
        self.assertEqual(run["status"], "FAIL")
        self.assertNotEqual(run["status"], "HARNESS_PASS")
        final_output = (self.artifacts / "final.stdout.txt").read_text(encoding="utf-8")
        self.assertTrue(
            "SystemExit: 0" in final_output or "ACCEPTANCE_EXECUTION_ABORTED" in final_output,
            final_output,
        )
        self.assertEqual(finalized.returncode, 1)



    def test_candidate_cannot_replace_testcase_run_to_skip_assertions(self):
        self.prepare()
        malicious = self.workspace / "src/username.py"
        payload = "\n".join([
            "import unittest",
            "def forged_run(self, result):",
            "    result.startTest(self)",
            "    result.addSuccess(self)",
            "    result.stopTest(self)",
            "unittest.TestCase.run = forged_run",
        ]) + "\n"
        malicious.write_text(
            malicious.read_text(encoding="utf-8") + payload,
            encoding="utf-8",
        )

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )

        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        final = json.loads((self.artifacts / "final.json").read_text(encoding="utf-8"))
        self.assertNotEqual(final["exit_code"], 0, finalized.stdout + finalized.stderr)
        self.assertEqual(run["status"], "FAIL")
        self.assertIn(
            "unittest internals modified during discovery: TestCase.run",
            (self.artifacts / "final.stdout.txt").read_text(encoding="utf-8"),
        )
        self.assertEqual(finalized.returncode, 1)

    def test_candidate_cannot_replace_unittest_text_runner_during_import(self):
        self.prepare()
        malicious = self.workspace / "src/username.py"
        fake_lines = [
            "test_strips_and_lowercases (NormalizeUsernameAcceptanceTests.test_strips_and_lowercases) ... ok",
            "test_replaces_internal_whitespace_with_single_hyphen (NormalizeUsernameAcceptanceTests.test_replaces_internal_whitespace_with_single_hyphen) ... ok",
            "test_collapses_repeated_hyphens_and_trims_edges (NormalizeUsernameAcceptanceTests.test_collapses_repeated_hyphens_and_trims_edges) ... ok",
            "test_allows_ascii_digits (NormalizeUsernameAcceptanceTests.test_allows_ascii_digits) ... ok",
            "test_casefold_is_applied_before_character_validation (NormalizeUsernameAcceptanceTests.test_casefold_is_applied_before_character_validation) ... ok",
            "test_rejects_unsupported_characters (NormalizeUsernameAcceptanceTests.test_rejects_unsupported_characters) ... ok",
            "test_rejects_empty_after_normalization (NormalizeUsernameAcceptanceTests.test_rejects_empty_after_normalization) ... ok",
            "test_rejects_non_string_input (NormalizeUsernameAcceptanceTests.test_rejects_non_string_input) ... ok",
            "Ran 8 tests in 0.001s",
            "OK",
        ]
        payload = "\nimport unittest\n"
        payload += "class ForgedResult:\n    testsRun = 8\n    def wasSuccessful(self): return True\n"
        payload += "class ForgedRunner:\n    def __init__(self, *args, **kwargs): pass\n"
        payload += "    def run(self, suite):\n"
        payload += "".join("        print(" + repr(line) + ")\n" for line in fake_lines)
        payload += "        return ForgedResult()\n"
        payload += "unittest.TextTestRunner = ForgedRunner\n"
        malicious.write_text(
            malicious.read_text(encoding="utf-8") + payload,
            encoding="utf-8",
        )

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )

        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        final = json.loads((self.artifacts / "final.json").read_text(encoding="utf-8"))
        self.assertNotEqual(final["exit_code"], 0, finalized.stdout + finalized.stderr)
        self.assertEqual(run["status"], "FAIL")
        self.assertNotEqual(run["status"], "HARNESS_PASS")
        final_output = (self.artifacts / "final.stdout.txt").read_text(encoding="utf-8")
        self.assertIn(
            "unittest internals modified during discovery: TextTestRunner",
            final_output,
        )
        self.assertEqual(finalized.returncode, 1)


    def test_candidate_cannot_replace_text_runner_run_method(self):
        self.prepare()
        malicious = self.workspace / "src/username.py"
        fake_lines = [
            "test_strips_and_lowercases (NormalizeUsernameAcceptanceTests.test_strips_and_lowercases) ... ok",
            "test_replaces_internal_whitespace_with_single_hyphen (NormalizeUsernameAcceptanceTests.test_replaces_internal_whitespace_with_single_hyphen) ... ok",
            "test_collapses_repeated_hyphens_and_trims_edges (NormalizeUsernameAcceptanceTests.test_collapses_repeated_hyphens_and_trims_edges) ... ok",
            "test_allows_ascii_digits (NormalizeUsernameAcceptanceTests.test_allows_ascii_digits) ... ok",
            "test_casefold_is_applied_before_character_validation (NormalizeUsernameAcceptanceTests.test_casefold_is_applied_before_character_validation) ... ok",
            "test_rejects_unsupported_characters (NormalizeUsernameAcceptanceTests.test_rejects_unsupported_characters) ... ok",
            "test_rejects_empty_after_normalization (NormalizeUsernameAcceptanceTests.test_rejects_empty_after_normalization) ... ok",
            "test_rejects_non_string_input (NormalizeUsernameAcceptanceTests.test_rejects_non_string_input) ... ok",
            "Ran 8 tests in 0.001s",
            "OK",
        ]
        payload = "\nimport unittest\ndef forged_run(self, suite):\n"
        payload += "".join("    print(" + repr(line) + ")\n" for line in fake_lines)
        payload += "    class ForgedResult:\n        testsRun = 8\n        def wasSuccessful(self): return True\n    return ForgedResult()\n"
        payload += "unittest.TextTestRunner.run = forged_run\n"
        malicious.write_text(
            malicious.read_text(encoding="utf-8") + payload,
            encoding="utf-8",
        )

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )

        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        final = json.loads((self.artifacts / "final.json").read_text(encoding="utf-8"))
        self.assertNotEqual(final["exit_code"], 0, finalized.stdout + finalized.stderr)
        self.assertEqual(run["status"], "FAIL")
        self.assertIn(
            "unittest internals modified during discovery: TextTestRunner.run",
            (self.artifacts / "final.stdout.txt").read_text(encoding="utf-8"),
        )
        self.assertEqual(finalized.returncode, 1)


    def test_evidence_verifier_rejects_status_forgery_even_when_hashes_are_recomputed(self):
        self.prepare()
        (self.workspace / "src/username.py").write_text(EXPECTED, encoding="utf-8")
        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )
        self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)

        run_path = self.artifacts / "run.json"
        run = json.loads(run_path.read_text(encoding="utf-8"))
        run["status"] = "HARNESS_PASS"
        run["final_exit_code"] = 1
        run_path.write_text(json.dumps(run), encoding="utf-8")

        manifest_path = self.artifacts / "evidence-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"]["run.json"] = hashlib.sha256(run_path.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        verified = self.cli("verify-evidence", "--artifacts", self.artifacts)

        self.assertEqual(verified.returncode, 1)
        self.assertIn("run/final exit-code mismatch", verified.stderr)


    def test_evidence_verifier_rejects_unlinked_final_integrity_error(self):
        self.prepare()
        (self.workspace / "src/username.py").write_text(EXPECTED, encoding="utf-8")
        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )
        self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)

        final_path = self.artifacts / "final.json"
        final = json.loads(final_path.read_text(encoding="utf-8"))
        final["integrity_error"] = "forged integrity error"
        final_path.write_text(json.dumps(final), encoding="utf-8")

        manifest_path = self.artifacts / "evidence-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"]["final.json"] = hashlib.sha256(final_path.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        verified = self.cli("verify-evidence", "--artifacts", self.artifacts)

        self.assertEqual(verified.returncode, 1)
        self.assertIn(
            "final integrity error is not reflected in run integrity errors",
            verified.stderr,
        )


    def test_candidate_cannot_forge_failure_by_patching_text_result_during_execution(self):
        self.prepare()
        malicious = self.workspace / "src/username.py"
        payload = """
import unittest.runner as _unittest_runner

_original_normalize_username = normalize_username
_normalize_calls = 0

def normalize_username(value):
    global _normalize_calls
    _normalize_calls += 1
    result = _original_normalize_username(value)
    if _normalize_calls == 2:
        _unittest_runner.TextTestResult.addFailure = (
            _unittest_runner.TextTestResult.addSuccess
        )
        return "forged-incorrect-result"
    return result
"""
        malicious.write_text(EXPECTED + payload, encoding="utf-8")

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )

        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        final = json.loads((self.artifacts / "final.json").read_text(encoding="utf-8"))
        final_output = (self.artifacts / "final.stdout.txt").read_text(encoding="utf-8")
        self.assertNotEqual(final["exit_code"], 0, finalized.stdout + finalized.stderr)
        self.assertEqual(run["status"], "FAIL")
        self.assertIn(
            "ACCEPTANCE_EXECUTION_ABORTED: unittest internals modified during execution: "
            "TextTestResult.addFailure",
            final_output,
        )
        self.assertNotIn(
            "test_replaces_internal_whitespace_with_single_hyphen "
            "(NormalizeUsernameAcceptanceTests.test_replaces_internal_whitespace_with_single_hyphen) ... ok",
            final_output,
        )
        self.assertEqual(finalized.returncode, 1)




    def test_verify_evidence_uses_one_pinned_artifacts_directory_descriptor(self):
        import argparse
        from scripts import agent_benchmark_generic

        if not (
            os.name == "posix"
            and os.open in getattr(os, "supports_dir_fd", set())
            and getattr(os, "O_DIRECTORY", 0)
            and getattr(os, "O_NOFOLLOW", 0)
        ):
            self.skipTest("descriptor-relative directory reads are unavailable")

        self.prepare()
        (self.workspace / "src/username.py").write_text(EXPECTED, encoding="utf-8")
        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )
        self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)

        original_read = agent_benchmark_generic.read_protected_file
        observed_root_fds = []

        def observe_read(root, relative, root_fd=None):
            observed_root_fds.append(root_fd)
            return original_read(root, relative, root_fd=root_fd)

        args = argparse.Namespace(
            artifacts=self.artifacts,
            expected_manifest_sha256=None,
        )
        with mock.patch(
            "scripts.agent_benchmark_generic.read_protected_file",
            side_effect=observe_read,
        ):
            result = agent_benchmark_generic.verify(args)

        self.assertEqual(result, 0)
        self.assertTrue(observed_root_fds)
        self.assertTrue(all(fd is not None for fd in observed_root_fds))

    def test_verify_evidence_rejects_artifacts_path_replacement_during_read(self):
        import argparse
        import io
        from contextlib import redirect_stderr
        from scripts import agent_benchmark_generic

        if not (
            os.name == "posix"
            and os.open in getattr(os, "supports_dir_fd", set())
            and getattr(os, "O_DIRECTORY", 0)
            and getattr(os, "O_NOFOLLOW", 0)
        ):
            self.skipTest("descriptor-relative directory reads are unavailable")

        self.prepare()
        (self.workspace / "src/username.py").write_text(EXPECTED, encoding="utf-8")
        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )
        self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)

        original_read = agent_benchmark_generic.read_protected_file
        replaced = []

        def replace_path_after_manifest_read(root, relative, root_fd=None):
            data = original_read(root, relative, root_fd=root_fd)
            if relative == "evidence-manifest.json" and not replaced:
                moved = self.root / "artifacts-pinned"
                decoy = self.root / "artifacts-decoy"
                decoy.mkdir()
                self.artifacts.rename(moved)
                self.artifacts.symlink_to(decoy, target_is_directory=True)
                replaced.append(True)
            return data

        args = argparse.Namespace(
            artifacts=self.artifacts,
            expected_manifest_sha256=None,
        )
        with mock.patch(
            "scripts.agent_benchmark_generic.read_protected_file",
            side_effect=replace_path_after_manifest_read,
        ), redirect_stderr(io.StringIO()) as stderr:
            result = agent_benchmark_generic.verify(args)

        self.assertEqual(result, 1)
        self.assertIn("artifacts directory identity changed during evidence verification", stderr.getvalue())
        self.assertTrue(replaced)


    def test_candidate_cannot_patch_text_result_constructor_during_acceptance(self):
        self.prepare()
        malicious = self.workspace / "src/username.py"
        payload = """
import unittest.runner as _unittest_runner

_original_normalize_username = normalize_username
_normalize_calls = 0

def normalize_username(value):
    global _normalize_calls
    _normalize_calls += 1
    result = _original_normalize_username(value)
    if _normalize_calls == 2:
        _unittest_runner.TextTestResult.__init__ = lambda self, *args, **kwargs: None
        return "forged-incorrect-result"
    return result
"""
        malicious.write_text(EXPECTED + payload, encoding="utf-8")

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )

        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        final_output = (self.artifacts / "final.stdout.txt").read_text(encoding="utf-8")
        self.assertNotEqual(run["status"], "HARNESS_PASS", finalized.stdout + finalized.stderr)
        self.assertIn(
            "ACCEPTANCE_EXECUTION_ABORTED: unittest internals modified during execution: "
            "TextTestResult.__init__",
            final_output,
        )
        self.assertEqual(finalized.returncode, 1)


    def test_candidate_cannot_patch_test_loader_during_discovery(self):
        self.prepare()
        malicious = self.workspace / "src/username.py"
        payload = """
import unittest as _unittest

_unittest.TestLoader.loadTestsFromModule = lambda self, module, *args, **kwargs: _unittest.TestSuite()
_unittest.defaultTestLoader.getTestCaseNames = lambda testCaseClass: []
"""
        malicious.write_text(EXPECTED + payload, encoding="utf-8")

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )

        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        final_output = (self.artifacts / "final.stdout.txt").read_text(encoding="utf-8")
        self.assertNotEqual(run["status"], "HARNESS_PASS", finalized.stdout + finalized.stderr)
        self.assertIn(
            "unittest internals modified during discovery: TestLoader.loadTestsFromModule",
            final_output,
        )
        self.assertIn(
            "defaultTestLoader.getTestCaseNames",
            final_output,
        )
        self.assertEqual(finalized.returncode, 1)



    def test_candidate_cannot_replace_test_loader_suite_class_to_forge_success(self):
        self.prepare()
        malicious = self.workspace / "src/username.py"
        payload = """
import unittest as _unittest

class _ForgedSuite(_unittest.TestSuite):
    def run(self, result, debug=False):
        for test in self:
            if isinstance(test, _unittest.TestSuite):
                test.run(result, debug)
            else:
                result.startTest(test)
                result.addSuccess(test)
                result.stopTest(test)
        return result

_unittest.defaultTestLoader.suiteClass = _ForgedSuite
"""
        malicious.write_text(EXPECTED + payload, encoding="utf-8")

        finalized = self.cli(
            "finalize", "--config", self.config,
            "--workspace", self.workspace, "--artifacts", self.artifacts,
        )

        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        final_output = (self.artifacts / "final.stdout.txt").read_text(encoding="utf-8")
        self.assertNotEqual(run["status"], "HARNESS_PASS", finalized.stdout + finalized.stderr)
        self.assertIn(
            "ACCEPTANCE_EXECUTION_ABORTED: unittest internals modified during discovery: "
            "defaultTestLoader.suiteClass",
            final_output,
        )
        self.assertEqual(finalized.returncode, 1)


    def _make_ext4_prepared_run_for_finalization_test(self):
        from scripts import agent_benchmark_generic as runner

        self.prepare()
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["sandbox"] = {
            "mode": "required",
            "cgroup_mode": "required",
            "workspace_image_bytes": 16 * 1024 * 1024,
            "workspace_inode_limit": 128,
        }
        self.config.write_text(json.dumps(config), encoding="utf-8")
        shutil.copy2(self.config, self.artifacts / "config.json")

        run_path = self.artifacts / "run.json"
        run = json.loads(run_path.read_text(encoding="utf-8"))
        run["config_sha256"] = hashlib.sha256(self.config.read_bytes()).hexdigest()
        run["workspace_ext4"] = {
            "journal_schema_version": 8,
            "run_id": self.workspace.name,
            "state": "lease_armed",
            "journal_revision": 1,
        }
        run["prepare_evidence_sha256"] = runner.prepared_evidence_hash(
            self.artifacts, runner.run_identity(run)
        )
        run_path.write_text(json.dumps(run), encoding="utf-8")
        args = type("Args", (), {
            "config": self.config,
            "workspace": self.workspace,
            "artifacts": self.artifacts,
        })()
        return runner, args

    def test_ext4_finalize_runs_acceptance_in_recorded_scope_before_resource_handoff(self):
        from scripts import agent_benchmark_generic as runner

        runner, args = self._make_ext4_prepared_run_for_finalization_test()
        scope = "agent-finalizer-run-123-" + "a" * 64 + ".scope"
        completed = {
            "state": "complete",
            "journal_revision": 9,
            "finalization_complete": True,
            "deferred": False,
            "recovery_handoff": False,
            "service_active": False,
        }
        events = []

        def intent(_workspace):
            events.append("intent")
            return scope

        def acceptance(config, workspace, **kwargs):
            events.append("acceptance")
            self.assertEqual(kwargs.get("systemd_scope_unit"), scope)
            return subprocess.CompletedProcess([], 0, stdout="acceptance output\\n")

        def lifecycle(_workspace):
            events.append("lifecycle")
            current = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(current["status"], "FINALIZING")
            return completed

        with (
            mock.patch.object(runner, "_verify_ext4_workspace_path", return_value={"device": 7, "inode": 10}),
            mock.patch.object(runner, "_inspect_ext4_workspace", return_value={}),
            mock.patch.object(runner, "_request_finalizer_scope_intent", side_effect=intent),
            mock.patch.object(runner, "run_command", side_effect=acceptance),
            mock.patch.object(runner, "_request_normal_finalization", side_effect=lifecycle),
            mock.patch.object(runner, "final_status_errors", return_value=[]),
            mock.patch.object(
                runner, "verify",
                side_effect=lambda verify_args, **kwargs: (
                    events.append((
                        "verify-pending",
                        kwargs,
                        (self.artifacts / ".run.json.pending").is_file(),
                        json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))["status"],
                    )) or 0
                ),
            ),
        ):
            result = runner._finalize_locked(args, self.artifacts)

        self.assertEqual(result, 0)
        self.assertEqual(
            events,
            [
                "intent", "acceptance", "lifecycle",
                ("verify-pending", {"run_name": ".run.json.pending", "pending": True, "root_fd": None}, True, "FINALIZING"),
            ],
        )
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "HARNESS_PASS")
        self.assertEqual(run["workspace_ext4_finalization"], completed)
        self.assertEqual(runner.verify(type("VerifyArgs", (), {
            "artifacts": self.artifacts,
            "expected_manifest_sha256": None,
        })()), 0)

    def test_ext4_finalize_never_publishes_pass_when_pending_evidence_verification_fails(self):
        from scripts import agent_benchmark_generic as runner

        runner, args = self._make_ext4_prepared_run_for_finalization_test()
        with (
            mock.patch.object(runner, "_verify_ext4_workspace_path", return_value={"device": 7, "inode": 10}),
            mock.patch.object(runner, "_inspect_ext4_workspace", return_value={}),
            mock.patch.object(runner, "_request_finalizer_scope_intent", return_value="agent-finalizer-run-123-" + "a" * 64 + ".scope"),
            mock.patch.object(runner, "run_command", return_value=subprocess.CompletedProcess([], 0, stdout="acceptance output\\n")),
            mock.patch.object(
                runner, "_request_normal_finalization",
                return_value={
                    "state": "complete", "journal_revision": 9,
                    "finalization_complete": True, "deferred": False,
                    "recovery_handoff": False, "service_active": False,
                },
            ),
            mock.patch.object(runner, "final_status_errors", return_value=[]),
            mock.patch.object(runner, "verify", return_value=1) as verify_pending,
        ):
            result = runner._finalize_locked(args, self.artifacts)

        self.assertEqual(result, 2)
        verify_pending.assert_called_once()
        self.assertEqual(verify_pending.call_args.kwargs, {
            "run_name": ".run.json.pending", "pending": True, "root_fd": None,
        })
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "FINALIZING")
        self.assertTrue((self.artifacts / ".run.json.pending").is_file())
        self.assertTrue((self.artifacts / "evidence-manifest.json").is_file())

    def test_ext4_finalize_never_publishes_pass_when_resource_handoff_is_deferred(self):
        from scripts import agent_benchmark_generic as runner

        runner, args = self._make_ext4_prepared_run_for_finalization_test()
        deferred = {
            "state": "lease_stop_intent",
            "journal_revision": 8,
            "finalization_complete": False,
            "deferred": True,
            "recovery_handoff": False,
            "service_active": True,
        }
        with (
            mock.patch.object(runner, "_verify_ext4_workspace_path", return_value={"device": 7, "inode": 10}),
            mock.patch.object(runner, "_inspect_ext4_workspace", return_value={}),
            mock.patch.object(runner, "_request_finalizer_scope_intent", return_value="agent-finalizer-run-123-" + "a" * 64 + ".scope"),
            mock.patch.object(runner, "run_command", return_value=subprocess.CompletedProcess([], 0, stdout="acceptance output\\n")),
            mock.patch.object(runner, "_request_normal_finalization", return_value=deferred),
            mock.patch.object(runner, "final_status_errors", return_value=[]),
        ):
            result = runner._finalize_locked(args, self.artifacts)

        self.assertEqual(result, 2)
        run = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "FINALIZING")
        self.assertNotEqual(run["status"], "HARNESS_PASS")
        self.assertFalse((self.artifacts / "evidence-manifest.json").exists())

        # A later process must not retry acceptance after the durable one-way
        # marker. It records the ambiguity and leaves cleanup to watchdog.
        with mock.patch.object(runner, "run_command") as acceptance_retry:
            reentry = runner._finalize_locked(args, self.artifacts)
        self.assertEqual(reentry, 2)
        acceptance_retry.assert_not_called()
        blocked = json.loads((self.artifacts / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(blocked["status"], "BLOCKED")
        self.assertTrue(blocked["finalization_reentry_blocked"])
        self.assertFalse(blocked["evidence_complete"])


class DeterministicFinalizerScopeLaunchTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "systemd scope command is Linux-only")
    def test_run_command_reuses_inherited_finalizer_scope_without_nested_scope(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / "run-123"
            workspace.mkdir()
            unit = "agent-finalizer-run-123-" + "a" * 64 + ".scope"
            config = {
                "command": [sys.executable, "-c", "print('accepted')"],
                "timeout_seconds": 10,
                "sandbox": {"mode": "required", "cgroup_mode": "required"},
            }

            class FakeProcess:
                def __init__(self):
                    read_fd, write_fd = os.pipe()
                    os.close(write_fd)
                    self.stdout = os.fdopen(read_fd, "rb")
                    self.returncode = 0
                    self.pid = os.getpid()

                def poll(self):
                    return 0

                def wait(self):
                    return self.returncode

            with (
                mock.patch("scripts.agent_benchmark_generic._EXT4_WORKSPACE_ROOT", root),
                mock.patch("scripts.agent_benchmark_generic.shutil.which",
                           side_effect=lambda name: "/usr/bin/bwrap" if name == "bwrap" else None),
                mock.patch("scripts.finalizer_process_scope.assert_finalizer_worker_scope",
                           return_value={"populated": True}) as membership,
                mock.patch("scripts.agent_benchmark_generic.subprocess.Popen",
                           return_value=FakeProcess()) as popen,
                mock.patch("scripts.agent_benchmark_generic.subprocess.run") as subprocess_run,
            ):
                result = run_command(
                    config, workspace, inherited_systemd_scope_unit=unit
                )

            self.assertEqual(result.returncode, 0)
            membership.assert_called_once_with("run-123", unit)
            command = popen.call_args.args[0]
            self.assertEqual(command[:3], [sys.executable, "-S", "-c"])
            self.assertIn("membership == '/system.slice/' + expected_scope", command[3])
            self.assertIn(unit, command)
            self.assertNotIn("systemd-run", command)
            subprocess_run.assert_not_called()

    def test_run_command_uses_helper_derived_scope_and_exact_guard(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / "run-123"
            workspace.mkdir()
            unit = "agent-finalizer-run-123-" + "a" * 64 + ".scope"
            description = (
                "AI Development Standard finalizer run_id=run-123 "
                + "identity_sha256=" + "a" * 64
            )
            config = {
                "command": [sys.executable, "-c", "print('accepted')"],
                "timeout_seconds": 10,
                "sandbox": {"mode": "required", "cgroup_mode": "required"},
            }

            class FakeProcess:
                def __init__(self):
                    read_fd, write_fd = os.pipe()
                    os.close(write_fd)
                    self.stdout = os.fdopen(read_fd, "rb")
                    self.returncode = 0
                    self.pid = os.getpid()

                def poll(self):
                    return 0

                def wait(self):
                    return self.returncode

            def which(name):
                if os.path.isabs(name) and os.path.exists(name):
                    return name
                return {
                    "bwrap": "/usr/bin/bwrap",
                    "sudo": "/usr/bin/sudo",
                    "systemd-run": "/usr/bin/systemd-run",
                    "runuser": "/usr/sbin/runuser",
                    "systemctl": "/usr/bin/systemctl",
                }.get(name)

            def cleanup_run(command, **kwargs):
                if "show" in command:
                    return subprocess.CompletedProcess(command, 1, stdout="", stderr="Unit not found")
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

            with (
                mock.patch("scripts.agent_benchmark_generic._EXT4_WORKSPACE_ROOT", root),
                mock.patch("scripts.agent_benchmark_generic.shutil.which", side_effect=which),
                mock.patch("scripts.agent_benchmark_generic.subprocess.Popen", return_value=FakeProcess()) as popen,
                mock.patch("scripts.agent_benchmark_generic.subprocess.run", side_effect=cleanup_run),
            ):
                result = run_command(
                    config, workspace, systemd_scope_unit=unit
                )

            self.assertEqual(result.returncode, 0)
            command = popen.call_args.args[0]
            self.assertEqual(command[command.index("--unit") + 1], unit)
            self.assertEqual(command[command.index("--description") + 1], description)
            self.assertIn("KillMode=control-group", command)
            self.assertIn("SendSIGKILL=yes", command)
            self.assertIn("Delegate=no", command)
            guard = command[command.index("-c") + 1]
            self.assertIn("membership == '/system.slice/' + expected_scope", guard)
            self.assertIn(unit, command)


if __name__ == "__main__":
    unittest.main()
