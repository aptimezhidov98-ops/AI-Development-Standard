"""Tests for exact candidate-scope observation and quiescence."""

import hashlib
import os
import secrets
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from scripts import candidate_process_scope
from scripts.candidate_scope import (
    candidate_scope_control_group,
    candidate_scope_description,
    candidate_scope_unit,
)


RUN_ID = "run-1"
RUN_TOKEN = "a" * 64
UNIT = candidate_scope_unit(RUN_ID, RUN_TOKEN)
CONTROL_GROUP = candidate_scope_control_group(RUN_ID, RUN_TOKEN)
IDENTITY = {
    "scope_unit": UNIT,
    "argv_sha256": "b" * 64,
    "adapter_id": "test.adapter",
    "launch_intent_revision": 7,
}


class FakeLifecycleSession:
    def __init__(
        self, *, state="candidate_stop_intent", identity=IDENTITY,
        run_id=RUN_ID, run_token=RUN_TOKEN,
    ):
        self._run_id = run_id
        self._dir_fd = 1
        self.journal = {
            "schema_version": 6,
            "run_id": run_id,
            "run_token": run_token,
            "revision": 9,
            "state": state,
            "identity": {"candidate": identity},
        }

    def read(self):
        return self.journal

    def transition(self, *args, **kwargs):
        raise AssertionError("quiescer must not mutate journal transitions")


class FakeSystemctl:
    def __init__(self, *, stop_result=0, remove_after_stop=True):
        self.load_state = "loaded"
        self.description = candidate_scope_description(RUN_ID, RUN_TOKEN)
        self.active_state = "active"
        self.sub_state = "running"
        self.control_group = CONTROL_GROUP
        self.unit_type = "scope"
        self.slice = "system.slice"
        self.kill_mode = "control-group"
        self.send_sigkill = "yes"
        self.delegate = "no"
        self.pending_jobs = []
        self.stop_result = stop_result
        self.remove_after_stop = remove_after_stop
        self.commands = []
        self.on_stop = None

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        if "show" in command:
            values = {
                "Id": UNIT,
                "Description": self.description,
                "LoadState": self.load_state,
                "ActiveState": self.active_state,
                "SubState": self.sub_state,
                "ControlGroup": self.control_group,
                "Type": self.unit_type,
                "Slice": self.slice,
                "KillMode": self.kill_mode,
                "SendSIGKILL": self.send_sigkill,
                "Delegate": self.delegate,
            }
            output = "\n".join(f"{key}={value}" for key, value in values.items())
            return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")
        if "list-jobs" in command:
            output = "\n".join(
                f"{job_id} {unit} {job_type} {state}"
                for job_id, unit, job_type, state in self.pending_jobs
            ) or "No jobs running.\n"
            return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")
        if "stop" in command:
            if command[-1] != UNIT:
                raise AssertionError("quiescer attempted to stop a non-candidate unit")
            if self.stop_result:
                return subprocess.CompletedProcess(command, self.stop_result, stdout="", stderr="stop failed")
            self.active_state = "inactive"
            self.sub_state = "dead"
            if self.remove_after_stop:
                self.load_state = "not-found"
                self.description = ""
                self.control_group = ""
                self.unit_type = ""
                self.slice = ""
                self.kill_mode = ""
                self.send_sigkill = ""
                self.delegate = ""
            if self.on_stop is not None:
                self.on_stop()
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        raise AssertionError("unexpected systemctl command")


@unittest.skipUnless(
    candidate_process_scope._HAS_SECURE_DIR_OPEN,
    "requires POSIX descriptor-relative no-follow opens",
)
class CandidateScopeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "cgroup"
        self.root.mkdir()
        (self.root / "cgroup.controllers").write_text("cpu memory pids\n", encoding="ascii")
        self.group = self.root / "system.slice" / UNIT
        self.group.mkdir(parents=True)
        self.write_scope(events="populated 1\nfrozen 0\n")
        self.runner = FakeSystemctl()
        self.session = FakeLifecycleSession()

    def tearDown(self):
        self.temp.cleanup()

    def write_scope(self, *, events="populated 0\nfrozen 0\n", procs="", threads=""):
        self.group.mkdir(parents=True, exist_ok=True)
        (self.group / "cgroup.events").write_text(events, encoding="ascii")
        (self.group / "cgroup.procs").write_text(procs, encoding="ascii")
        (self.group / "cgroup.threads").write_text(threads, encoding="ascii")

    def remove_scope(self):
        if self.group.is_dir() and not self.group.is_symlink():
            for child in self.group.iterdir():
                child.unlink()
            self.group.rmdir()

    def inspect(self, runner=None, identity=IDENTITY):
        return candidate_process_scope.inspect_candidate_scope(
            identity, RUN_ID, RUN_TOKEN,
            cgroup_root=self.root,
            runner=self.runner if runner is None else runner,
        )

    def test_preflight_rejects_an_existing_scope_name_instead_of_adopting_it(self):
        with self.assertRaisesRegex(ValueError, "already loaded"):
            candidate_process_scope.assert_candidate_scope_available(
                RUN_ID, RUN_TOKEN, cgroup_root=self.root, runner=self.runner
            )
        self.assertFalse(any("stop" in command for command in self.runner.commands))

    def test_preflight_accepts_only_not_found_unit_and_absent_derived_cgroup(self):
        self.remove_scope()
        self.runner.load_state = "not-found"
        self.runner.description = ""
        self.runner.active_state = "inactive"
        self.runner.sub_state = "dead"
        self.runner.control_group = ""
        self.runner.unit_type = ""
        self.runner.slice = ""
        self.runner.kill_mode = ""
        self.runner.send_sigkill = ""
        self.runner.delegate = ""
        result = candidate_process_scope.assert_candidate_scope_available(
            RUN_ID, RUN_TOKEN, cgroup_root=self.root, runner=self.runner
        )
        self.assertTrue(result["available"])

    def test_preflight_accepts_minimal_properties_for_not_found_unit(self):
        self.remove_scope()
        self.runner.load_state = "not-found"
        self.runner.description = ""
        self.runner.active_state = "inactive"
        self.runner.sub_state = "dead"
        self.runner.control_group = ""
        self.runner.unit_type = ""
        self.runner.slice = ""
        self.runner.kill_mode = ""
        self.runner.send_sigkill = ""
        self.runner.delegate = ""
        original = self.runner.__call__

        def minimal_not_found(command, **kwargs):
            result = original(command, **kwargs)
            if "show" in command:
                result.stdout = "\n".join(
                    line for line in result.stdout.splitlines()
                    if line.split("=", 1)[0] in {
                        "Id", "LoadState", "ActiveState", "SubState", "ControlGroup"
                    }
                )
            return result

        result = candidate_process_scope.assert_candidate_scope_available(
            RUN_ID, RUN_TOKEN, cgroup_root=self.root, runner=minimal_not_found
        )
        self.assertTrue(result["available"])

    def test_preflight_accepts_systemd_default_description_for_not_found_unit(self):
        self.remove_scope()
        self.runner.load_state = "not-found"
        self.runner.description = UNIT
        self.runner.active_state = "inactive"
        self.runner.sub_state = "dead"
        self.runner.control_group = ""
        self.runner.unit_type = ""
        self.runner.slice = ""
        self.runner.kill_mode = ""
        self.runner.send_sigkill = ""
        self.runner.delegate = ""
        result = candidate_process_scope.assert_candidate_scope_available(
            RUN_ID, RUN_TOKEN, cgroup_root=self.root, runner=self.runner
        )
        self.assertTrue(result["available"])

    def test_preflight_rejects_a_leftover_cgroup_even_if_unit_is_not_found(self):
        self.runner.load_state = "not-found"
        self.runner.description = ""
        self.runner.active_state = "inactive"
        self.runner.sub_state = "dead"
        self.runner.control_group = ""
        self.runner.unit_type = ""
        self.runner.slice = ""
        self.runner.kill_mode = ""
        self.runner.send_sigkill = ""
        self.runner.delegate = ""
        with self.assertRaisesRegex(ValueError, "cgroup path already exists"):
            candidate_process_scope.assert_candidate_scope_available(
                RUN_ID, RUN_TOKEN, cgroup_root=self.root, runner=self.runner
            )

    def test_exact_active_candidate_scope_is_observed(self):
        result = self.inspect()
        self.assertEqual(result["unit"], UNIT)
        self.assertEqual(result["control_group"], CONTROL_GROUP)
        self.assertFalse(result["empty"])
        self.assertFalse(result["removed"])
        self.assertEqual(result["process_count"], 0)

    def test_populated_descendant_is_not_empty_without_direct_process_ids(self):
        self.write_scope(events="populated 1\nfrozen 0\n")
        result = self.inspect()
        self.assertTrue(result["populated"])
        self.assertFalse(result["empty"])

    def test_direct_process_and_thread_are_counted(self):
        self.write_scope(events="populated 1\nfrozen 0\n", procs="123\n", threads="456\n")
        result = self.inspect()
        self.assertEqual(result["process_count"], 1)
        self.assertEqual(result["thread_count"], 1)
        self.assertFalse(result["empty"])

    def test_candidate_identity_requires_persisted_launch_intent_and_exact_derived_unit(self):
        for identity in (
            None,
            {},
            {**IDENTITY, "scope_unit": "other.scope"},
            {**IDENTITY, "launch_intent_revision": 0},
            {**IDENTITY, "argv_sha256": "B" * 64},
            {**IDENTITY, "adapter_id": "../adapter"},
        ):
            with self.subTest(identity=identity):
                runner = FakeSystemctl()
                with self.assertRaises(ValueError):
                    self.inspect(runner=runner, identity=identity)
                self.assertEqual(runner.commands, [])

    def test_mismatched_unit_type_slice_control_group_and_kill_policy_are_rejected(self):
        cases = (
            ("Id", "other.scope"),
            ("Description", "foreign transient unit"),
            ("Slice", "user.slice"),
            ("ControlGroup", "/system.slice/other.scope"),
            ("KillMode", "process"),
            ("SendSIGKILL", "no"),
            ("Delegate", "yes"),
            ("ActiveState", "activating"),
            ("SubState", "start"),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                runner = FakeSystemctl()
                attribute = {
                    "Id": None,
                    "Description": "description",
                    "Slice": "slice",
                    "ControlGroup": "control_group",
                    "KillMode": "kill_mode",
                    "SendSIGKILL": "send_sigkill",
                    "Delegate": "delegate",
                    "ActiveState": "active_state",
                    "SubState": "sub_state",
                }[field]
                if field == "Description":
                    runner.description = value
                if field == "Id":
                    original = runner.__call__
                    def wrong_id(command, **kwargs):
                        result = original(command, **kwargs)
                        if "show" in command:
                            result.stdout = result.stdout.replace(f"Id={UNIT}", "Id=other.scope")
                        return result
                    runner = wrong_id
                else:
                    setattr(runner, attribute, value)
                with self.assertRaises(ValueError):
                    self.inspect(runner=runner)

    def test_systemd_state_change_during_cgroup_observation_is_rejected(self):
        show_calls = 0

        def changing_runner(command, **kwargs):
            nonlocal show_calls
            if "show" in command:
                show_calls += 1
                if show_calls == 2:
                    self.runner.active_state = "inactive"
                    self.runner.sub_state = "dead"
            return self.runner(command, **kwargs)

        with self.assertRaisesRegex(ValueError, "changed during observation"):
            self.inspect(runner=changing_runner)

    def test_pending_start_or_stop_job_for_exact_candidate_blocks_observation(self):
        for job_type in ("start", "stop"):
            runner = FakeSystemctl()
            runner.pending_jobs = [(19, UNIT, job_type, "waiting")]
            with self.subTest(job_type=job_type):
                with self.assertRaisesRegex(ValueError, "pending"):
                    self.inspect(runner=runner)

    def test_unrelated_systemd_jobs_do_not_change_candidate_identity(self):
        runner = FakeSystemctl()
        runner.pending_jobs = [(20, "unrelated.service", "start", "waiting")]
        self.assertFalse(self.inspect(runner=runner)["empty"])

    def test_missing_cgroup_is_not_accepted_while_scope_is_active(self):
        self.remove_scope()
        with self.assertRaises(ValueError):
            self.inspect()

    def test_garbage_collected_scope_is_empty_only_when_derived_cgroup_is_absent(self):
        self.remove_scope()
        runner = FakeSystemctl()
        runner.load_state = "not-found"
        runner.description = ""
        runner.active_state = "inactive"
        runner.sub_state = "dead"
        runner.control_group = ""
        runner.unit_type = ""
        runner.slice = ""
        runner.kill_mode = ""
        runner.send_sigkill = ""
        runner.delegate = ""
        result = self.inspect(runner=runner)
        self.assertTrue(result["empty"])
        self.assertTrue(result["removed"])
        self.assertFalse(result["unit_loaded"])

    def test_missing_ancestor_and_symlinked_candidate_cgroup_are_rejected(self):
        self.remove_scope()
        (self.root / "system.slice").rmdir()
        runner = FakeSystemctl()
        runner.load_state = "not-found"
        runner.description = ""
        runner.active_state = "inactive"
        runner.sub_state = "dead"
        runner.control_group = ""
        runner.unit_type = ""
        runner.slice = ""
        runner.kill_mode = ""
        runner.send_sigkill = ""
        runner.delegate = ""
        with self.assertRaisesRegex(ValueError, "ancestor"):
            self.inspect(runner=runner)

        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        slice_path = self.root / "system.slice"
        slice_path.mkdir()
        (slice_path / UNIT).symlink_to(outside, target_is_directory=True)
        with self.assertRaises((OSError, ValueError)):
            self.inspect(runner=runner)

    def test_quiescer_stops_only_exact_scope_and_verifies_post_stop_emptiness(self):
        self.write_scope(events="populated 1\nfrozen 0\n", procs="123\n")
        def empty_cgroup():
            for child in self.group.iterdir():
                child.unlink()
            self.remove_scope()
        self.runner.on_stop = empty_cgroup
        result = candidate_process_scope.quiesce_candidate_scope(
            self.session, cgroup_root=self.root, runner=self.runner,
        )
        self.assertTrue(result["empty"])
        self.assertTrue(result["quiesced"])
        stop_commands = [command for command in self.runner.commands if "stop" in command]
        self.assertEqual(len(stop_commands), 1)
        self.assertEqual(stop_commands[0][-1], UNIT)

    def test_quiescer_requires_schema_v6_and_durable_candidate_stop_intent(self):
        for state, version in (("candidate_started", 6), ("candidate_stop_intent", 5)):
            session = FakeLifecycleSession(state=state)
            session.journal["schema_version"] = version
            with self.subTest(state=state, version=version):
                with self.assertRaises(ValueError):
                    candidate_process_scope.quiesce_candidate_scope(
                        session, cgroup_root=self.root, runner=self.runner
                    )
        self.assertFalse(any("stop" in command for command in self.runner.commands))

    def test_quiescer_rejects_session_for_a_different_run(self):
        session = FakeLifecycleSession()
        session._run_id = "other-run"
        with self.assertRaises(ValueError):
            candidate_process_scope.quiesce_candidate_scope(
                session, cgroup_root=self.root, runner=self.runner
            )
        self.assertFalse(any("stop" in command for command in self.runner.commands))

    def test_quiescer_does_not_stop_when_pre_stop_inspection_is_ambiguous(self):
        self.runner.pending_jobs = [(21, UNIT, "start", "waiting")]
        with self.assertRaises(ValueError):
            candidate_process_scope.quiesce_candidate_scope(
                self.session, cgroup_root=self.root, runner=self.runner,
            )
        self.assertFalse(any("stop" in command for command in self.runner.commands))

    def test_quiescer_does_not_report_success_when_stop_fails(self):
        self.runner.stop_result = 1
        self.write_scope(events="populated 1\nfrozen 0\n", procs="123\n")
        with self.assertRaises(Exception):
            candidate_process_scope.quiesce_candidate_scope(
                self.session, cgroup_root=self.root, runner=self.runner,
            )

    def test_quiescer_rejects_reactivation_job_after_stop(self):
        self.write_scope(events="populated 1\nfrozen 0\n", procs="123\n")
        def add_pending_start():
            for child in self.group.iterdir():
                child.unlink()
            self.remove_scope()
            self.runner.pending_jobs = [(22, UNIT, "start", "waiting")]
        self.runner.on_stop = add_pending_start
        with self.assertRaisesRegex(ValueError, "pending"):
            candidate_process_scope.quiesce_candidate_scope(
                self.session, cgroup_root=self.root, runner=self.runner,
            )

    def test_quiescer_rechecks_population_and_pending_jobs_after_stop(self):
        self.write_scope(events="populated 1\nfrozen 0\n", procs="123\n")
        def keep_populated():
            (self.group / "cgroup.events").write_text("populated 1\nfrozen 0\n", encoding="ascii")
        self.runner.on_stop = keep_populated
        with self.assertRaises(ValueError):
            candidate_process_scope.quiesce_candidate_scope(
                self.session, cgroup_root=self.root, runner=self.runner,
            )

    def test_quiescer_is_idempotent_for_a_proven_garbage_collected_scope(self):
        self.remove_scope()
        self.runner.load_state = "not-found"
        self.runner.description = ""
        self.runner.active_state = "inactive"
        self.runner.sub_state = "dead"
        self.runner.control_group = ""
        self.runner.unit_type = ""
        self.runner.slice = ""
        self.runner.kill_mode = ""
        self.runner.send_sigkill = ""
        self.runner.delegate = ""
        result = candidate_process_scope.quiesce_candidate_scope(
            self.session, cgroup_root=self.root, runner=self.runner,
        )
        self.assertTrue(result["empty"])
        self.assertTrue(result["quiesced"])
        self.assertFalse(any("stop" in command for command in self.runner.commands))


@unittest.skipUnless(
    os.name == "posix"
    and hasattr(os, "geteuid")
    and os.geteuid() == 0
    and Path("/usr/bin/systemctl").exists()
    and Path("/usr/bin/systemd-run").exists(),
    "requires root and a systemd system manager",
)
class CandidateScopeIntegrationTests(unittest.TestCase):
    def test_real_systemd_candidate_scope_contains_and_quiesces_descendants(self):
        manager = subprocess.run(
            ["/usr/bin/systemctl", "--system", "show-environment"],
            check=False,
            text=True,
            capture_output=True,
            timeout=10,
        )
        if manager.returncode != 0:
            self.skipTest("systemd system manager is unavailable")

        run_id = f"candidate-probe-{os.getpid()}-{secrets.token_hex(4)}"
        run_token = secrets.token_hex(32)
        unit = candidate_scope_unit(run_id, run_token)
        control_group = candidate_scope_control_group(run_id, run_token)
        cgroup_directory = Path("/sys/fs/cgroup") / control_group.lstrip("/")
        if cgroup_directory.exists():
            self.skipTest("generated candidate scope cgroup already exists")

        with tempfile.TemporaryDirectory(prefix="candidate-scope-probe-") as directory:
            child_pid_file = Path(directory) / "child.pid"
            script = (
                "import os,subprocess,sys\n"
                "parent_pid=os.getpid()\n"
                "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(300)'], "
                "start_new_session=True)\n"
                "with open(sys.argv[1],'w',encoding='ascii') as marker:\n"
                "    marker.write(str(parent_pid) + '\\n' + str(child.pid))\n"
                "os._exit(0)\n"
            )
            argv = ["/usr/bin/python3", "-c", script, str(child_pid_file)]
            identity = {
                "scope_unit": unit,
                "argv_sha256": hashlib.sha256("\0".join(argv).encode()).hexdigest(),
                "adapter_id": "test.live",
                "launch_intent_revision": 7,
            }
            available = candidate_process_scope.assert_candidate_scope_available(
                run_id, run_token
            )
            self.assertTrue(available["available"])
            command = [
                "/usr/bin/systemd-run",
                "--system",
                "--scope",
                "--quiet",
                f"--unit={unit}",
                "--slice=system.slice",
                "--property=KillMode=control-group",
                "--property=SendSIGKILL=yes",
                "--property=Delegate=no",
                "--property=Description=" + candidate_scope_description(run_id, run_token),
                "--property=TimeoutStopSec=2s",
                "--",
                *argv,
            ]
            process = subprocess.Popen(
                command,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and not child_pid_file.exists():
                    if process.poll() is not None:
                        stdout, stderr = process.communicate(timeout=2)
                        self.fail(
                            "systemd-run exited before candidate child started: "
                            + stdout + stderr
                        )
                    time.sleep(0.05)
                self.assertTrue(child_pid_file.exists(), "candidate child did not start")
                parent_pid, child_pid = (
                    int(value)
                    for value in child_pid_file.read_text(encoding="ascii").splitlines()
                )
                cgroup_procs_path = cgroup_directory / "cgroup.procs"
                deadline = time.monotonic() + 5
                pids = cgroup_procs_path.read_text(encoding="ascii").split()
                while str(parent_pid) in pids and time.monotonic() < deadline:
                    time.sleep(0.05)
                    pids = cgroup_procs_path.read_text(encoding="ascii").split()
                self.assertNotIn(str(parent_pid), pids)
                observed = candidate_process_scope.inspect_candidate_scope(
                    identity, run_id, run_token
                )
                self.assertTrue(observed["populated"])
                self.assertFalse(observed["empty"])
                pids = (Path("/sys/fs/cgroup") / observed["control_group"].lstrip("/")
                        / "cgroup.procs").read_text(encoding="ascii").split()
                self.assertIn(str(child_pid), pids)
                self.assertNotIn(str(parent_pid), pids)

                stopped = candidate_process_scope.quiesce_candidate_scope(
                    FakeLifecycleSession(
                        state="candidate_stop_intent",
                        identity=identity,
                        run_id=run_id,
                        run_token=run_token,
                    )
                )
                self.assertTrue(stopped["quiesced"])
                self.assertTrue(stopped["empty"])
                process.wait(timeout=10)
            finally:
                subprocess.run(
                    ["/usr/bin/systemctl", "--system", "stop", unit],
                    check=False,
                    text=True,
                    capture_output=True,
                    timeout=10,
                )
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
                process.communicate(timeout=2)


if __name__ == "__main__":
    unittest.main()
