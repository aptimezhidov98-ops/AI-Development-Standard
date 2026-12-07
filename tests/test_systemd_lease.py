"""Tests for fail-closed systemd watchdog lease inspection and quiescence."""

import os
import secrets
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import ext4_workspace_helper as journal_helper
from scripts import process_scope, systemd_lease


RUN_ID = "run-1"
RUN_TOKEN = "a" * 64
TIMER_UNIT = f"benchmark-watchdog-{RUN_ID}-{RUN_TOKEN}.timer"
SERVICE_UNIT = f"benchmark-watchdog-{RUN_ID}-{RUN_TOKEN}.service"
EXECUTABLE = "/usr/bin/python3"
ARGV = [
    EXECUTABLE,
    "/opt/benchmark/watchdog.py",
    "--run-id",
    RUN_ID,
    "--run-token",
    RUN_TOKEN,
]
LEASE = {
    "timer_unit": TIMER_UNIT,
    "service_unit": SERVICE_UNIT,
    "run_token": RUN_TOKEN,
    "timer_trigger": SERVICE_UNIT,
}


class FakeSystemctl:
    def __init__(self):
        self.timer_state = "active"
        self.service_state = "inactive"
        self.pending_jobs = []
        self.commands = []
        self.fail_stop_for = None
        self.control_group = f"/system.slice/{SERVICE_UNIT}"
        self.unload_service_after_timer_stop = False
        self.service_unloaded = False
        self.unload_timer_after_stop = False
        self.timer_unloaded = False
        self.last_trigger_monotonic = "0"
        self.main_pid = str(os.getpid())
        self.invocation_id = "d" * 32

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        if "--property=LoadState" in command:
            unit = command[-1]
            unloaded = (
                self.timer_unloaded if unit == TIMER_UNIT
                else self.service_unloaded if unit == SERVICE_UNIT
                else False
            )
            return subprocess.CompletedProcess(
                command, 0,
                stdout=("not-found" if unloaded else "loaded") + "\\n",
                stderr="",
            )
        if "show" in command:
            unit = command[-1]
            if unit == TIMER_UNIT:
                if self.timer_unloaded:
                    output = "\n".join((
                        f"Id={TIMER_UNIT}",
                        "LoadState=not-found",
                        "ActiveState=inactive",
                        "SubState=dead",
                        "Triggers=",
                        "FragmentPath=",
                        "LastTriggerUSecMonotonic=0",
                        "RemainAfterElapse=yes",
                    ))
                    return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")
                output = "\n".join((
                    f"Id={TIMER_UNIT}",
                    "LoadState=loaded",
                    f"ActiveState={self.timer_state}",
                    "SubState=waiting" if self.timer_state == "active" else "SubState=dead",
                    f"Triggers={SERVICE_UNIT}",
                    f"FragmentPath=/run/systemd/transient/{TIMER_UNIT}",
                    f"LastTriggerUSecMonotonic={self.last_trigger_monotonic}",
                    "RemainAfterElapse=yes",
                ))
            elif unit == SERVICE_UNIT:
                if self.service_unloaded:
                    output = "\n".join((
                        f"Id={SERVICE_UNIT}",
                        "LoadState=not-found",
                        "ActiveState=inactive",
                        "SubState=dead",
                        "ControlGroup=",
                    ))
                    return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")
                exec_start = (
                    "{ path=" + EXECUTABLE
                    + " ; argv[]=" + " ".join(ARGV)
                    + " ; ignore_errors=no ; pid=0 }"
                )
                output = "\n".join((
                    f"Id={SERVICE_UNIT}",
                    "LoadState=loaded",
                    f"ActiveState={self.service_state}",
                    "SubState=running" if self.service_state == "active" else "SubState=dead",
                    f"TriggeredBy={'' if self.timer_unloaded else TIMER_UNIT}",
                    f"ExecStart={exec_start}",
                    "User=",
                    "Group=",
                    f"ControlGroup={self.control_group}",
                    "RefuseManualStart=yes",
                    f"FragmentPath=/run/systemd/transient/{SERVICE_UNIT}",
                    f"MainPID={self.main_pid}",
                    f"InvocationID={self.invocation_id}",
                ))
            else:
                raise AssertionError("unexpected systemd unit")
            return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")
        if "list-jobs" in command:
            output = "\n".join(
                f"{job_id} {unit} {job_type} {state}"
                for job_id, unit, job_type, state in self.pending_jobs
            )
            return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")
        if "stop" in command:
            unit = command[-1]
            if self.fail_stop_for == unit:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="failed")
            if unit == TIMER_UNIT:
                self.timer_state = "inactive"
                if self.unload_timer_after_stop:
                    self.timer_unloaded = True
                if self.unload_service_after_timer_stop and self.service_state == "inactive":
                    self.service_unloaded = True
            elif unit == SERVICE_UNIT:
                self.service_state = "inactive"
                if self.unload_service_after_timer_stop:
                    self.service_unloaded = True
            else:
                raise AssertionError("unexpected stop target")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        raise AssertionError("unexpected systemctl command")


class SystemdLeaseInspectionTests(unittest.TestCase):
    def test_inspection_accepts_exact_timer_service_pair(self):
        runner = FakeSystemctl()
        result = systemd_lease.inspect_systemd_lease(
            LEASE, RUN_ID, EXECUTABLE, ARGV, runner=runner
        )
        self.assertEqual(result["timer"]["unit"], TIMER_UNIT)
        self.assertEqual(result["timer"]["triggers"], SERVICE_UNIT)
        self.assertEqual(result["service"]["unit"], SERVICE_UNIT)
        self.assertEqual(result["service"]["argv"], ARGV)
        self.assertEqual(result["service"]["control_group"], "/system.slice/" + SERVICE_UNIT)
        self.assertEqual(result["pending_jobs"], [])
        self.assertEqual(sum("show" in command for command in runner.commands), 2)

    def test_inspection_rejects_service_that_allows_manual_start(self):
        runner = FakeSystemctl()
        original = runner.__call__

        def manual_start_allowed(command, **kwargs):
            result = original(command, **kwargs)
            if "show" in command and command[-1] == SERVICE_UNIT:
                result.stdout = result.stdout.replace("RefuseManualStart=yes", "RefuseManualStart=no")
            return result

        with self.assertRaisesRegex(ValueError, "permits manual start"):
            systemd_lease.inspect_systemd_lease(
                LEASE, RUN_ID, EXECUTABLE, ARGV,
                runner=manual_start_allowed, require_timer_only_start=True,
            )

    def test_watchdog_inspection_accepts_exact_active_lease_without_retention_property(self):
        runner = FakeSystemctl()
        result = systemd_lease.inspect_systemd_lease(
            LEASE, RUN_ID, EXECUTABLE, ARGV,
            runner=runner, require_timer_only_start=True,
        )
        self.assertEqual(result["timer"]["active_state"], "active")
        self.assertEqual(result["timer"]["last_trigger_monotonic_usec"], "0")
        self.assertEqual(result["service"]["refuse_manual_start"], "yes")
        timer_inspections = [
            command for command in runner.commands
            if "show" in command and command[-1] == TIMER_UNIT
        ]
        self.assertTrue(timer_inspections)
        self.assertTrue(all("LastTriggerUSecMonotonic" in command[-2] for command in timer_inspections))
        self.assertTrue(all("RemainAfterElapse" not in command[-2] for command in timer_inspections))

    def test_inspection_accepts_empty_control_group_only_for_inactive_service(self):
        runner = FakeSystemctl()
        runner.control_group = ""
        result = systemd_lease.inspect_systemd_lease(
            LEASE, RUN_ID, EXECUTABLE, ARGV, runner=runner
        )
        self.assertEqual(result["service"]["control_group"], "")

        runner = FakeSystemctl()
        runner.control_group = ""
        runner.service_state = "active"
        with self.assertRaisesRegex(ValueError, "ControlGroup"):
            systemd_lease.inspect_systemd_lease(
                LEASE, RUN_ID, EXECUTABLE, ARGV, runner=runner
            )

    def test_inspection_accepts_empty_systemd_job_listing_message(self):
        runner = FakeSystemctl()
        original = runner.__call__

        def no_jobs_message(command, **kwargs):
            if "list-jobs" in command:
                return subprocess.CompletedProcess(
                    command, 0, stdout="No jobs running.\n", stderr=""
                )
            return original(command, **kwargs)

        result = systemd_lease.inspect_systemd_lease(
            LEASE, RUN_ID, EXECUTABLE, ARGV, runner=no_jobs_message
        )
        self.assertEqual(result["pending_jobs"], [])

    def test_inspection_rejects_pending_start_or_stop_jobs_for_either_unit(self):
        for unit in (TIMER_UNIT, SERVICE_UNIT):
            with self.subTest(unit=unit):
                runner = FakeSystemctl()
                runner.pending_jobs = [(17, unit, "start", "waiting")]
                with self.assertRaisesRegex(ValueError, "pending systemd jobs"):
                    systemd_lease.inspect_systemd_lease(
                        LEASE, RUN_ID, EXECUTABLE, ARGV, runner=runner
                    )

    def test_inspection_rejects_mismatched_unit_relationship_and_root_identity(self):
        cases = (
            ("Triggers", "other.service", "timer"),
            ("TriggeredBy", "other.timer", "service"),
            ("User", "nobody", "service"),
            ("Group", "users", "service"),
            ("ControlGroup", "/system.slice/other.service", "service"),
            ("ControlGroup", "/system.slice/../" + SERVICE_UNIT, "service"),
        )
        for property_name, value, unit_kind in cases:
            with self.subTest(property_name=property_name):
                runner = FakeSystemctl()
                original = runner.__call__

                def altered(command, **kwargs):
                    result = original(command, **kwargs)
                    if "show" in command and command[-1] == (
                        TIMER_UNIT if unit_kind == "timer" else SERVICE_UNIT
                    ):
                        lines = result.stdout.splitlines()
                        lines = [
                            f"{property_name}={value}" if line.startswith(property_name + "=") else line
                            for line in lines
                        ]
                        result.stdout = "\n".join(lines)
                    return result

                with self.assertRaises(ValueError):
                    systemd_lease.inspect_systemd_lease(
                        LEASE, RUN_ID, EXECUTABLE, ARGV, runner=altered
                    )

    def test_inspection_rejects_wrong_execstart_and_failed_units(self):
        runner = FakeSystemctl()
        original = runner.__call__

        def wrong_command(command, **kwargs):
            result = original(command, **kwargs)
            if "show" in command and command[-1] == SERVICE_UNIT:
                result.stdout = result.stdout.replace(
                    "--run-token " + RUN_TOKEN, "--run-token " + "b" * 64
                )
            return result

        with self.assertRaisesRegex(ValueError, "executable or arguments"):
            systemd_lease.inspect_systemd_lease(
                LEASE, RUN_ID, EXECUTABLE, ARGV, runner=wrong_command
            )

        runner = FakeSystemctl()
        runner.timer_state = "failed"
        with self.assertRaisesRegex(ValueError, "timer is failed"):
            systemd_lease.inspect_systemd_lease(
                LEASE, RUN_ID, EXECUTABLE, ARGV, runner=runner
            )

    def test_inspection_rejects_malformed_duplicate_properties_and_jobs(self):
        def malformed(command, **kwargs):
            if "show" in command:
                output = f"Id={TIMER_UNIT}\nId={TIMER_UNIT}\n"
                return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with self.assertRaisesRegex(ValueError, "duplicate"):
            systemd_lease.inspect_systemd_lease(
                LEASE, RUN_ID, EXECUTABLE, ARGV, runner=malformed
            )

        runner = FakeSystemctl()

        def malformed_jobs(command, **kwargs):
            if "list-jobs" in command:
                return subprocess.CompletedProcess(
                    command, 0, stdout="not a valid job row\n", stderr=""
                )
            return runner(command, **kwargs)

        with self.assertRaisesRegex(ValueError, "pending-job listing"):
            systemd_lease.inspect_systemd_lease(
                LEASE, RUN_ID, EXECUTABLE, ARGV, runner=malformed_jobs
            )

    def test_invalid_journal_binding_is_rejected_before_systemctl_calls(self):
        runner = FakeSystemctl()
        bad_lease = dict(LEASE, timer_trigger="other.service")
        with self.assertRaisesRegex(ValueError, "trigger does not match"):
            systemd_lease.inspect_systemd_lease(
                bad_lease, RUN_ID, EXECUTABLE, ARGV, runner=runner
            )
        self.assertEqual(runner.commands, [])

        bad_argv = list(ARGV)
        bad_argv[-1] = "b" * 64
        with self.assertRaisesRegex(ValueError, "mismatched run identity"):
            systemd_lease.inspect_systemd_lease(
                LEASE, RUN_ID, EXECUTABLE, bad_argv, runner=runner
            )
        self.assertEqual(runner.commands, [])

    def test_quiesce_stops_timer_before_service_and_verifies_both_inactive(self):
        runner = FakeSystemctl()
        runner.service_state = "active"
        result = systemd_lease.quiesce_systemd_lease(
            LEASE, RUN_ID, EXECUTABLE, ARGV, runner=runner
        )
        stop_commands = [command for command in runner.commands if "stop" in command]
        self.assertEqual([command[-1] for command in stop_commands], [TIMER_UNIT, SERVICE_UNIT])
        self.assertEqual(result["timer"]["active_state"], "inactive")
        self.assertEqual(result["service"]["active_state"], "inactive")
        self.assertEqual(result["pending_jobs"], [])

    def test_quiesce_accepts_transient_service_unloaded_after_timer_stop(self):
        runner = FakeSystemctl()
        runner.unload_service_after_timer_stop = True
        runner.unload_timer_after_stop = True
        result = systemd_lease.quiesce_systemd_lease(
            LEASE, RUN_ID, EXECUTABLE, ARGV, runner=runner
        )
        stop_commands = [command for command in runner.commands if "stop" in command]
        self.assertEqual([command[-1] for command in stop_commands], [TIMER_UNIT])
        self.assertEqual(result["service"]["active_state"], "inactive")
        self.assertEqual(result["service"]["control_group"], "")
        self.assertEqual(result["timer"]["load_state"], "not-found")
        self.assertEqual(result["service"]["load_state"], "not-found")
        self.assertTrue(result["identity_verified_before_stop"])

    def test_quiesce_does_not_stop_units_when_initial_inspection_fails(self):
        runner = FakeSystemctl()
        runner.pending_jobs = [(21, SERVICE_UNIT, "start", "waiting")]
        with self.assertRaisesRegex(ValueError, "pending systemd jobs"):
            systemd_lease.quiesce_systemd_lease(
                LEASE, RUN_ID, EXECUTABLE, ARGV, runner=runner
            )
        self.assertFalse(any("stop" in command for command in runner.commands))

    def test_quiesce_fails_if_timer_or_service_stop_fails_or_remains_active(self):
        runner = FakeSystemctl()
        runner.fail_stop_for = TIMER_UNIT
        with self.assertRaises(subprocess.CalledProcessError):
            systemd_lease.quiesce_systemd_lease(
                LEASE, RUN_ID, EXECUTABLE, ARGV, runner=runner
            )

        runner = FakeSystemctl()
        runner.fail_stop_for = SERVICE_UNIT
        runner.service_state = "active"
        with self.assertRaises(subprocess.CalledProcessError):
            systemd_lease.quiesce_systemd_lease(
                LEASE, RUN_ID, EXECUTABLE, ARGV, runner=runner
            )

    def test_quiesce_does_not_report_success_with_pending_reactivation_job(self):
        runner = FakeSystemctl()
        original = runner.__call__
        list_jobs_calls = 0

        def reactivating(command, **kwargs):
            nonlocal list_jobs_calls
            if "list-jobs" in command:
                list_jobs_calls += 1
                if list_jobs_calls >= 3:
                    return subprocess.CompletedProcess(
                        command, 0,
                        stdout=f"22 {SERVICE_UNIT} start waiting",
                        stderr="",
                    )
            return original(command, **kwargs)

        with self.assertRaisesRegex(ValueError, "pending systemd jobs"):
            systemd_lease.quiesce_systemd_lease(
                LEASE, RUN_ID, EXECUTABLE, ARGV, runner=reactivating
            )





class SystemdLeasePostExitVerificationTests(unittest.TestCase):
    def test_post_exit_verification_accepts_loaded_inactive_exact_pair_without_stopping(self):
        runner = FakeSystemctl()
        runner.timer_state = "inactive"
        runner.service_state = "inactive"
        result = systemd_lease.verify_watchdog_lease_stopped(
            LEASE, RUN_ID, LEASE["run_token"], runner=runner
        )
        self.assertTrue(result["stopped"])
        self.assertEqual(result["timer"]["load_state"], "loaded")
        self.assertEqual(result["service"]["load_state"], "loaded")
        self.assertEqual(result["pending_jobs"], [])
        self.assertFalse(any("stop" in command for command in runner.commands))

    def test_post_exit_verification_accepts_garbage_collected_exact_pair(self):
        runner = FakeSystemctl()
        runner.timer_unloaded = True
        runner.service_unloaded = True
        result = systemd_lease.verify_watchdog_lease_stopped(
            LEASE, RUN_ID, LEASE["run_token"], runner=runner
        )
        self.assertEqual(result["timer"]["load_state"], "not-found")
        self.assertEqual(result["service"]["load_state"], "not-found")
        self.assertTrue(result["stopped"])
        self.assertFalse(any("stop" in command for command in runner.commands))

    def test_post_exit_verification_rejects_active_or_transitional_units(self):
        for attribute, value in (
            ("timer_state", "active"),
            ("service_state", "active"),
        ):
            with self.subTest(attribute=attribute):
                runner = FakeSystemctl()
                setattr(runner, attribute, value)
                with self.assertRaisesRegex(ValueError, "inactive/dead"):
                    systemd_lease.verify_watchdog_lease_stopped(
                        LEASE, RUN_ID, LEASE["run_token"], runner=runner
                    )
                self.assertFalse(any("stop" in command for command in runner.commands))

    def test_post_exit_verification_rejects_pending_reactivation_and_wrong_lease(self):
        runner = FakeSystemctl()
        runner.timer_state = "inactive"
        runner.service_state = "inactive"
        runner.pending_jobs = [(31, SERVICE_UNIT, "start", "waiting")]
        with self.assertRaisesRegex(ValueError, "pending systemd jobs"):
            systemd_lease.verify_watchdog_lease_stopped(
                LEASE, RUN_ID, LEASE["run_token"], runner=runner
            )
        self.assertFalse(any("stop" in command for command in runner.commands))

        with self.assertRaisesRegex(ValueError, "run-derived pair"):
            systemd_lease.verify_watchdog_lease_stopped(
                {**LEASE, "service_unit": "other.service"},
                RUN_ID,
                LEASE["run_token"],
                runner=FakeSystemctl(),
            )

    def test_post_exit_verification_rejects_failed_or_mismatched_unit_observation(self):
        cases = (
            ("LoadState=loaded", "LoadState=error", "timer"),
            (f"Id={SERVICE_UNIT}", "Id=other.service", "service"),
            ("SubState=dead", "SubState=failed", "service"),
        )
        for old, new, unit_kind in cases:
            with self.subTest(old=old, new=new):
                runner = FakeSystemctl()
                runner.timer_state = "inactive"
                runner.service_state = "inactive"
                original = runner.__call__

                def altered(command, **kwargs):
                    result = original(command, **kwargs)
                    expected = TIMER_UNIT if unit_kind == "timer" else SERVICE_UNIT
                    if "show" in command and command[-1] == expected:
                        result.stdout = result.stdout.replace(old, new)
                    return result

                with self.assertRaises(ValueError):
                    systemd_lease.verify_watchdog_lease_stopped(
                        LEASE, RUN_ID, LEASE["run_token"], runner=altered
                    )


def _create_mounted_v7_journal(state_dir: Path, run_id: str, run_token: str, version: int = 7):
    record = {
        "schema_version": version,
        "run_id": run_id,
        "run_token": run_token,
        "created_at": "2026-12-06T00:00:00+00:00",
        "state": "image_create_intent",
        "revision": 0,
        "identity": {
            "workspace": {
                "path": "/var/lib/benchmark/workspace",
                "parent_device": 8,
                "parent_inode": 100,
            },
            "image": {
                "path": "/var/lib/benchmark/run.img",
                "parent_device": 8,
                "parent_inode": 101,
                "device": None,
                "inode": None,
                "size": None,
                "byte_limit": 67108864,
                "inode_limit": 1024,
            },
            "loop": None,
            "mount_history": [],
            "current_mount": None,
            "lease": None,
            "snapshot": None,
            "displaced": None,
        },
    }
    if version in {6, 7}:
        record["identity"]["candidate"] = None
    journal_helper.write_journal(state_dir, run_id, record)
    journal_helper.transition_journal(
        state_dir, run_id, "image_create_intent", "image_created",
        {"image": {"device": 8, "inode": 1234, "size": 67108864}},
    )
    journal_helper.transition_journal(
        state_dir, run_id, "image_created", "filesystem_format_intent"
    )
    journal_helper.transition_journal(
        state_dir, run_id, "filesystem_format_intent", "filesystem_formatted"
    )
    loop = {
        "path": "/dev/loop7", "major": 7, "minor": 7,
        "backing_device": 8, "backing_inode": 1234,
        "offset": 0, "size_limit": 67108864,
    }
    journal_helper.transition_journal(
        state_dir, run_id, "filesystem_formatted", "loop_attach_intent"
    )
    journal_helper.transition_journal(
        state_dir, run_id, "loop_attach_intent", "loop_attached", {"loop": loop}
    )
    journal_helper.transition_journal(
        state_dir, run_id, "loop_attached", "mount_intent"
    )
    journal_helper.record_initial_mount(state_dir, run_id, {
        "mount_id": "42",
        "target": "/var/lib/benchmark/workspace",
        "filesystem": "ext4",
        "source": "/dev/loop7",
        "major": 7,
        "minor": 7,
        "mount_namespace_device": 1,
        "mount_namespace_inode": 2,
    })


class FakeLeaseArmRunner:
    def __init__(
        self, session, *, timer_load="not-found", service_load="not-found",
        fail_systemd_run=False,
    ):
        self.session = session
        self.timer_load = timer_load
        self.service_load = service_load
        self.fail_systemd_run = fail_systemd_run
        self.pending_jobs = []
        self.systemd_run_commands = []
        self.state_at_systemd_run = None
        self.systemctl_commands = []

    def __call__(self, command, **kwargs):
        if command[0] == systemd_lease._SYSTEMCTL:
            self.systemctl_commands.append(command)
            if "--property=LoadState" in command:
                unit = command[-1]
                load_state = (
                    self.timer_load if unit.endswith(".timer") else self.service_load
                )
                return subprocess.CompletedProcess(
                    command, 0, stdout=load_state + "\n", stderr=""
                )
            if "list-jobs" in command:
                output = (
                    "\n".join(
                        f"{job_id} {unit} {job_type} {state}"
                        for job_id, unit, job_type, state in self.pending_jobs
                    )
                    if self.pending_jobs else "No jobs running.\n"
                )
                return subprocess.CompletedProcess(
                    command, 0, stdout=output, stderr=""
                )
            raise AssertionError("unexpected systemctl command")
        if command[0] == systemd_lease._SYSTEMD_RUN:
            self.systemd_run_commands.append(command)
            self.state_at_systemd_run = self.session.read()
            return subprocess.CompletedProcess(
                command,
                1 if self.fail_systemd_run else 0,
                stdout="",
                stderr="failed" if self.fail_systemd_run else "",
            )
        raise AssertionError("unexpected command")


class FiredWatchdogInvocationTests(unittest.TestCase):
    def inspect(self, runner, **kwargs):
        runner.timer_state = "inactive"
        runner.last_trigger_monotonic = "123456789"
        kwargs.setdefault("timer_trigger_unit", TIMER_UNIT)
        kwargs.setdefault(
            "timer_trigger_monotonic_usec", str(runner.last_trigger_monotonic)
        )
        return systemd_lease.inspect_fired_watchdog_invocation(
            LEASE, RUN_ID, EXECUTABLE, ARGV,
            pid=os.getpid(), invocation_id="d" * 32,
            runner=runner, **kwargs,
        )

    def test_requires_timer_fire_and_exact_current_service_invocation(self):
        runner = FakeSystemctl()
        runner.service_state = "active"
        evidence = self.inspect(runner)
        self.assertEqual(evidence["timer"]["last_trigger_monotonic_usec"], 123456789)
        self.assertEqual(evidence["service"]["main_pid"], os.getpid())
        self.assertEqual(evidence["service"]["invocation_id"], "d" * 32)

    def test_accepts_loaded_timer_when_systemd_does_not_expose_last_trigger(self):
        runner = FakeSystemctl()
        runner.service_state = "active"
        runner.timer_state = "active"
        runner.last_trigger_monotonic = "0"
        with mock.patch.dict(os.environ, {}, clear=True):
            evidence = systemd_lease.inspect_fired_watchdog_invocation(
                LEASE, RUN_ID, EXECUTABLE, ARGV,
                pid=os.getpid(), invocation_id="d" * 32,
                timer_trigger_unit=None, timer_trigger_monotonic_usec=None,
                runner=runner,
            )
        self.assertEqual(evidence["timer"]["active_state"], "active")
        self.assertIsNone(evidence["timer"]["last_trigger_monotonic_usec"])

    def test_accepts_loaded_timer_when_systemd_reports_unavailable_timestamp(self):
        runner = FakeSystemctl()
        runner.service_state = "active"
        runner.timer_state = "active"
        runner.last_trigger_monotonic = "n/a"
        with mock.patch.dict(os.environ, {}, clear=True):
            evidence = systemd_lease.inspect_fired_watchdog_invocation(
                LEASE, RUN_ID, EXECUTABLE, ARGV,
                pid=os.getpid(), invocation_id="d" * 32,
                timer_trigger_unit=None, timer_trigger_monotonic_usec=None,
                runner=runner,
            )
        self.assertEqual(evidence["timer"]["active_state"], "active")
        self.assertIsNone(evidence["timer"]["last_trigger_monotonic_usec"])

    def test_accepts_timer_garbage_collection_with_exact_service_invocation(self):
        runner = FakeSystemctl()
        runner.service_state = "active"
        runner.timer_unloaded = True
        evidence = self.inspect(runner)
        self.assertEqual(evidence["timer"]["load_state"], "not-found")
        self.assertEqual(evidence["timer"]["active_state"], "unloaded")
        self.assertEqual(evidence["timer"]["last_trigger_monotonic_usec"], 123456789)

    def test_accepts_unloaded_timer_when_trigger_environment_is_absent(self):
        runner = FakeSystemctl()
        runner.service_state = "active"
        runner.timer_unloaded = True
        with mock.patch.dict(os.environ, {}, clear=True):
            evidence = self.inspect(
                runner, timer_trigger_unit=None, timer_trigger_monotonic_usec=None
            )
        self.assertEqual(evidence["timer"]["load_state"], "not-found")
        self.assertIsNone(evidence["timer"]["last_trigger_monotonic_usec"])

    def test_accepts_loaded_transient_timer_when_systemd_omits_relationship_metadata(self):
        runner = FakeSystemctl()
        runner.service_state = "active"
        original = runner.__call__

        def omit_transient_metadata(command, **kwargs):
            result = original(command, **kwargs)
            if "show" in command and command[-1] == TIMER_UNIT:
                result.stdout = result.stdout.replace(
                    f"Triggers={SERVICE_UNIT}", "Triggers="
                ).replace(
                    f"FragmentPath=/run/systemd/transient/{TIMER_UNIT}",
                    "FragmentPath=",
                )
            elif "show" in command and command[-1] == SERVICE_UNIT:
                result.stdout = result.stdout.replace(
                    f"TriggeredBy={TIMER_UNIT}", "TriggeredBy="
                )
            return result

        with mock.patch.dict(os.environ, {}, clear=True):
            evidence = systemd_lease.inspect_fired_watchdog_invocation(
                LEASE, RUN_ID, EXECUTABLE, ARGV,
                pid=os.getpid(), invocation_id="d" * 32,
                timer_trigger_unit=None, timer_trigger_monotonic_usec=None,
                runner=omit_transient_metadata,
            )
        self.assertEqual(evidence["timer"]["load_state"], "loaded")
        self.assertEqual(evidence["service"]["main_pid"], os.getpid())

    def test_rejects_nonempty_mismatched_transient_timer_relationship(self):
        runner = FakeSystemctl()
        runner.service_state = "active"
        original = runner.__call__

        def mismatched_relationship(command, **kwargs):
            result = original(command, **kwargs)
            if "show" in command and command[-1] == TIMER_UNIT:
                result.stdout = result.stdout.replace(
                    f"Triggers={SERVICE_UNIT}", "Triggers=other.service"
                )
            return result

        with self.assertRaisesRegex(ValueError, "loaded watchdog timer"):
            self.inspect(mismatched_relationship)

    def test_rejects_empty_zero_or_malformed_timer_trigger_metadata(self):
        for value in ("", "0", "not-a-timestamp"):
            with self.subTest(value=value):
                runner = FakeSystemctl()
                with self.assertRaisesRegex(ValueError, "trigger monotonic timestamp"):
                    self.inspect(runner, timer_trigger_monotonic_usec=value)

    def test_accepts_retained_timer_evidence_without_trigger_environment(self):
        runner = FakeSystemctl()
        runner.service_state = "active"
        with mock.patch.dict(os.environ, {}, clear=True):
            evidence = self.inspect(
                runner, timer_trigger_unit=None, timer_trigger_monotonic_usec=None
            )
        self.assertEqual(evidence["timer"]["last_trigger_monotonic_usec"], 123456789)

    def test_rejects_wrong_trigger_unit(self):
        runner = FakeSystemctl()
        with self.assertRaisesRegex(ValueError, "trigger unit"):
            self.inspect(runner, timer_trigger_unit="other.timer")

    def test_rejects_wrong_main_pid_or_invocation_id(self):
        runner = FakeSystemctl()
        runner.service_state = "active"
        runner.timer_state = "inactive"
        runner.main_pid = str(os.getpid() + 1)
        with self.assertRaisesRegex(ValueError, "MainPID"):
            self.inspect(runner)

        runner = FakeSystemctl()
        runner.service_state = "active"
        runner.timer_state = "inactive"
        runner.invocation_id = "e" * 32
        with self.assertRaisesRegex(ValueError, "invocation ID"):
            self.inspect(runner)

    def test_rejects_inactive_service_and_pending_jobs(self):
        runner = FakeSystemctl()
        runner.service_state = "inactive"
        with self.assertRaisesRegex(ValueError, "not active and exact"):
            self.inspect(runner)

        runner = FakeSystemctl()
        runner.service_state = "active"
        runner.pending_jobs = [(23, SERVICE_UNIT, "stop", "waiting")]
        with self.assertRaisesRegex(ValueError, "pending systemd jobs"):
            self.inspect(runner)

    def test_timer_stop_never_stops_its_own_service(self):
        runner = FakeSystemctl()
        runner.service_state = "active"
        runner.timer_state = "inactive"
        runner.last_trigger_monotonic = "123456789"
        evidence = systemd_lease.stop_watchdog_timer_for_current_invocation(
            LEASE, RUN_ID, EXECUTABLE, ARGV,
            pid=os.getpid(), invocation_id="d" * 32, runner=runner,
        )
        stop_targets = [
            command[-1] for command in runner.commands if "stop" in command
        ]
        self.assertEqual(stop_targets, [TIMER_UNIT])
        self.assertTrue(evidence["timer_stop_verified"])
        self.assertEqual(runner.service_state, "active")


class SystemdLeaseLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="systemd-lease-lifecycle-")
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.run_id = "lease-arm-unit"
        self.run_token = "c" * 64
        _create_mounted_v7_journal(
            self.state_dir, self.run_id, self.run_token, version=7
        )
        self.watchdog_script = self.root / "watchdog.py"
        self.watchdog_script.write_text("pass\n", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def make_intent(self, session):
        lease = systemd_lease.systemd_lease_identity(self.run_id, self.run_token)
        session.transition("mounted", "lease_arm_intent", {"lease": lease})
        return lease

    def test_unit_pair_is_deterministically_bound_to_run_id_and_token(self):
        lease = systemd_lease.systemd_lease_identity(self.run_id, self.run_token)
        self.assertEqual(lease["timer_unit"], f"benchmark-watchdog-{self.run_id}-{self.run_token}.timer")
        self.assertEqual(lease["service_unit"], f"benchmark-watchdog-{self.run_id}-{self.run_token}.service")
        self.assertEqual(lease["timer_trigger"], lease["service_unit"])
        self.assertEqual(lease["run_token"], self.run_token)

    def test_arm_persists_intent_before_systemd_run_and_verifies_readback(self):
        with journal_helper.lifecycle_session(self.state_dir, self.run_id) as session:
            runner = FakeLeaseArmRunner(session)
            observation = {
                "timer": {"active_state": "active"},
                "service": {"active_state": "inactive"},
                "pending_jobs": [],
            }
            with mock.patch.object(
                systemd_lease, "inspect_systemd_lease", return_value=observation
            ) as inspect:
                result = systemd_lease.arm_systemd_lease(
                    session,
                    sys.executable,
                    (str(self.watchdog_script),),
                    delay_seconds=3600,
                    runner=runner,
                )
            self.assertEqual(runner.state_at_systemd_run["state"], "lease_arm_intent")
            self.assertEqual(
                runner.state_at_systemd_run["identity"]["lease"],
                systemd_lease.systemd_lease_identity(self.run_id, self.run_token),
            )
            self.assertEqual(result["journal"]["state"], "lease_armed")
            self.assertEqual(result["journal"]["revision"], 9)
            self.assertEqual(result["observation"], observation)
            self.assertEqual(len(runner.systemd_run_commands), 1)
            command = runner.systemd_run_commands[0]
            self.assertIn(f"--unit=benchmark-watchdog-{self.run_id}-{self.run_token}", command)
            self.assertIn("--on-active=3600s", command)
            self.assertNotIn("--timer-property=RemainAfterElapse=yes", command)
            self.assertIn("--property=User=root", command)
            self.assertIn("--property=Group=root", command)
            self.assertEqual(inspect.call_count, 1)

    def test_preflight_collision_leaves_mounted_journal_unchanged(self):
        with journal_helper.lifecycle_session(self.state_dir, self.run_id) as session:
            before = session.read()
            runner = FakeLeaseArmRunner(session, timer_load="loaded")
            with self.assertRaisesRegex(ValueError, "already exists"):
                systemd_lease.arm_systemd_lease(
                    session, sys.executable, (str(self.watchdog_script),), runner=runner
                )
            self.assertEqual(session.read(), before)
            self.assertEqual(runner.systemd_run_commands, [])

    def test_preflight_pending_job_rejects_before_persisting_intent(self):
        with journal_helper.lifecycle_session(self.state_dir, self.run_id) as session:
            before = session.read()
            runner = FakeLeaseArmRunner(session)
            lease = systemd_lease.systemd_lease_identity(self.run_id, self.run_token)
            runner.pending_jobs = [(91, lease["timer_unit"], "start", "waiting")]
            with self.assertRaisesRegex(ValueError, "pending systemd jobs"):
                systemd_lease.arm_systemd_lease(
                    session, sys.executable, (str(self.watchdog_script),), runner=runner
                )
            self.assertEqual(session.read(), before)
            self.assertEqual(runner.systemd_run_commands, [])

    def test_schema_v6_is_rejected_before_any_systemd_call(self):
        other_state = self.root / "state-v6"
        other_state.mkdir(mode=0o700)
        other_run = "lease-arm-v6"
        _create_mounted_v7_journal(other_state, other_run, self.run_token, version=6)
        with journal_helper.lifecycle_session(other_state, other_run) as session:
            runner = FakeLeaseArmRunner(session)
            with self.assertRaisesRegex(ValueError, "schema-v7 mounted journal"):
                systemd_lease.arm_systemd_lease(
                    session, sys.executable, (str(self.watchdog_script),), runner=runner
                )
            self.assertEqual(runner.systemctl_commands, [])
            self.assertEqual(runner.systemd_run_commands, [])

    def test_systemd_run_failure_leaves_durable_arm_intent_for_reconciliation(self):
        with journal_helper.lifecycle_session(self.state_dir, self.run_id) as session:
            runner = FakeLeaseArmRunner(session, fail_systemd_run=True)
            with self.assertRaises(subprocess.CalledProcessError):
                systemd_lease.arm_systemd_lease(
                    session, sys.executable, (str(self.watchdog_script),), runner=runner
                )
            self.assertEqual(session.read()["state"], "lease_arm_intent")
            self.assertIsNotNone(session.read()["identity"]["lease"])

    def test_runtime_readback_mismatch_leaves_durable_arm_intent(self):
        with journal_helper.lifecycle_session(self.state_dir, self.run_id) as session:
            runner = FakeLeaseArmRunner(session)
            mismatch = {
                "timer": {"active_state": "inactive"},
                "service": {"active_state": "inactive"},
                "pending_jobs": [],
            }
            with mock.patch.object(
                systemd_lease, "inspect_systemd_lease", return_value=mismatch
            ):
                with self.assertRaisesRegex(RuntimeError, "exact armed state"):
                    systemd_lease.arm_systemd_lease(
                        session, sys.executable, (str(self.watchdog_script),), runner=runner
                    )
            self.assertEqual(session.read()["state"], "lease_arm_intent")

    def test_reconcile_confirms_existing_exact_pair_without_recreating_it(self):
        with journal_helper.lifecycle_session(self.state_dir, self.run_id) as session:
            lease = self.make_intent(session)
            runner = FakeLeaseArmRunner(
                session, timer_load="loaded", service_load="loaded"
            )
            observation = {
                "timer": {"active_state": "active"},
                "service": {"active_state": "inactive"},
                "pending_jobs": [],
            }
            with mock.patch.object(
                systemd_lease, "inspect_systemd_lease", return_value=observation
            ):
                result = systemd_lease.reconcile_systemd_lease_arm(
                    session, sys.executable, (str(self.watchdog_script),), runner=runner
                )
            self.assertEqual(result["journal"]["state"], "lease_armed")
            self.assertEqual(result["journal"]["identity"]["lease"], lease)
            self.assertEqual(runner.systemd_run_commands, [])

    def test_reconcile_rejects_partial_pair_and_preserves_intent(self):
        with journal_helper.lifecycle_session(self.state_dir, self.run_id) as session:
            self.make_intent(session)
            runner = FakeLeaseArmRunner(session, timer_load="loaded", service_load="not-found")
            with self.assertRaisesRegex(ValueError, "only partially present"):
                systemd_lease.reconcile_systemd_lease_arm(
                    session, sys.executable, (str(self.watchdog_script),), runner=runner
                )
            self.assertEqual(session.read()["state"], "lease_arm_intent")
            self.assertEqual(runner.systemd_run_commands, [])

    def test_reconcile_rejects_non_derived_lease_identity(self):
        with journal_helper.lifecycle_session(self.state_dir, self.run_id) as session:
            lease = systemd_lease.systemd_lease_identity(self.run_id, self.run_token)
            lease["timer_unit"] = "unrelated.timer"
            lease["service_unit"] = "unrelated.service"
            lease["timer_trigger"] = "unrelated.service"
            session.transition("mounted", "lease_arm_intent", {"lease": lease})
            runner = FakeLeaseArmRunner(session)
            with self.assertRaisesRegex(ValueError, "exact derived unit-pair"):
                systemd_lease.reconcile_systemd_lease_arm(
                    session, sys.executable, (str(self.watchdog_script),), runner=runner
                )
            self.assertEqual(session.read()["state"], "lease_arm_intent")

    def test_invalid_delay_fails_before_preflight_or_journal_mutation(self):
        with journal_helper.lifecycle_session(self.state_dir, self.run_id) as session:
            before = session.read()
            runner = FakeLeaseArmRunner(session)
            with self.assertRaisesRegex(ValueError, "60 seconds to 7 days"):
                systemd_lease.arm_systemd_lease(
                    session, sys.executable, (str(self.watchdog_script),),
                    delay_seconds=0, runner=runner,
                )
            self.assertEqual(session.read(), before)
            self.assertEqual(runner.systemctl_commands, [])


class SystemdLeaseIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(
        os.name == "posix"
        and hasattr(os, "geteuid")
        and os.geteuid() == 0
        and Path("/usr/bin/systemctl").exists()
        and Path("/usr/bin/systemd-run").exists(),
        "requires root and a systemd system manager",
    )
    def test_real_systemd_transient_timer_pair_is_inspected_and_quiesced(self):
        manager = subprocess.run(
            ["/usr/bin/systemctl", "--system", "show-environment"],
            check=False,
            text=True,
            capture_output=True,
            timeout=10,
        )
        if manager.returncode != 0:
            self.skipTest("systemd system manager is unavailable")

        run_id = f"systemd-probe-{os.getpid()}-{secrets.token_hex(4)}"
        run_token = secrets.token_hex(32)
        unit_base = f"benchmark-{run_id}"
        timer_unit = unit_base + ".timer"
        service_unit = unit_base + ".service"

        with tempfile.TemporaryDirectory(prefix="systemd-lease-probe-") as directory:
            script = Path(directory) / "watchdog_probe.py"
            script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
            expected_argv = [
                "/usr/bin/python3",
                str(script),
                "--run-id",
                run_id,
                "--run-token",
                run_token,
            ]
            lease = {
                "timer_unit": timer_unit,
                "service_unit": service_unit,
                "run_token": run_token,
                "timer_trigger": service_unit,
            }
            for unit in (timer_unit, service_unit):
                existing = subprocess.run(
                    [
                        "/usr/bin/systemctl", "--system", "show",
                        "--property=LoadState", "--value", unit,
                    ],
                    check=False,
                    text=True,
                    capture_output=True,
                    timeout=10,
                )
                if existing.returncode == 0 and existing.stdout.strip() not in {
                    "", "not-found",
                }:
                    self.skipTest("generated transient unit name already exists")

            try:
                subprocess.run(
                    [
                        "/usr/bin/systemd-run",
                        "--system",
                        "--quiet",
                        f"--unit={unit_base}",
                        "--on-active=1h",
                        "--property=RefuseManualStart=yes",
                        *expected_argv,
                    ],
                    check=True,
                    text=True,
                    capture_output=True,
                    timeout=15,
                )

                timer_diagnostic = subprocess.run(
                    [
                        "/usr/bin/systemctl", "--system", "show", "--no-pager",
                        "--property=Id,LoadState,ActiveState,SubState,Triggers,RemainAfterElapse,LastTriggerUSecMonotonic",
                        timer_unit,
                    ],
                    check=True,
                    text=True,
                    capture_output=True,
                    timeout=10,
                )
                print("systemd lease timer diagnostic:", timer_diagnostic.stdout.strip())
                diagnostic = subprocess.run(
                    [
                        "/usr/bin/systemctl", "--system", "show", "--no-pager",
                        "--property=Id,ControlGroup,ActiveState,SubState", service_unit,
                    ],
                    check=True,
                    text=True,
                    capture_output=True,
                    timeout=10,
                )
                print("systemd lease service diagnostic:", diagnostic.stdout.strip())
                inspected = systemd_lease.inspect_systemd_lease(
                    lease, run_id, "/usr/bin/python3", expected_argv,
                    require_timer_only_start=True,
                )
                self.assertEqual(inspected["service"]["refuse_manual_start"], "yes")
                manual_start = subprocess.run(
                    ["/usr/bin/systemctl", "--system", "start", service_unit],
                    check=False, text=True, capture_output=True, timeout=10,
                )
                self.assertNotEqual(manual_start.returncode, 0, "watchdog service must reject manual start")
                self.assertEqual(inspected["timer"]["active_state"], "active")
                self.assertEqual(inspected["service"]["active_state"], "inactive")

                quiesced = systemd_lease.quiesce_systemd_lease(
                    lease, run_id, "/usr/bin/python3", expected_argv
                )
                self.assertEqual(quiesced["timer"]["active_state"], "inactive")
                self.assertEqual(quiesced["service"]["active_state"], "inactive")
                self.assertEqual(quiesced["pending_jobs"], [])
                scope = process_scope.inspect_cgroup_v2_process_scope(
                    quiesced, cgroup_root=Path("/sys/fs/cgroup")
                )
                self.assertTrue(scope["empty"])
            finally:
                subprocess.run(
                    [
                        "/usr/bin/systemctl", "--system", "stop",
                        timer_unit, service_unit,
                    ],
                    check=False,
                    text=True,
                    capture_output=True,
                    timeout=15,
                )



    @unittest.skipUnless(
        os.name == "posix"
        and hasattr(os, "geteuid")
        and os.geteuid() == 0
        and Path("/usr/bin/systemctl").exists()
        and Path("/usr/bin/systemd-run").exists(),
        "requires root and a systemd system manager",
    )
    def test_real_systemd_lease_arm_actor_persists_intent_and_quiesces_exact_pair(self):
        manager = subprocess.run(
            ["/usr/bin/systemctl", "--system", "show-environment"],
            check=False, text=True, capture_output=True, timeout=10,
        )
        if manager.returncode != 0:
            self.skipTest("systemd system manager is unavailable")

        run_id = f"lease-arm-probe-{os.getpid()}-{secrets.token_hex(4)}"
        run_token = secrets.token_hex(32)
        with tempfile.TemporaryDirectory(prefix="systemd-lease-arm-live-") as directory:
            root = Path(directory)
            state_dir = root / "state"
            state_dir.mkdir(mode=0o700)
            script = root / "watchdog_probe.py"
            script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
            _create_mounted_v7_journal(state_dir, run_id, run_token)
            lease = systemd_lease.systemd_lease_identity(run_id, run_token)
            expected_executable = os.path.realpath(sys.executable)
            expected_argv = [
                expected_executable, str(script),
                "--run-id", run_id, "--run-token", run_token,
            ]
            try:
                with journal_helper.lifecycle_session(state_dir, run_id) as session:
                    armed = systemd_lease.arm_systemd_lease(
                        session, sys.executable, (str(script),), delay_seconds=3600
                    )
                    self.assertEqual(armed["journal"]["state"], "lease_armed")
                    self.assertEqual(armed["journal"]["identity"]["lease"], lease)
                    self.assertEqual(armed["observation"]["timer"]["active_state"], "active")
                    self.assertEqual(armed["observation"]["service"]["active_state"], "inactive")

                    session.transition("lease_armed", "lease_stop_intent")
                    quiesced = systemd_lease.quiesce_systemd_lease(
                        lease, run_id, expected_executable, expected_argv
                    )
                    self.assertEqual(quiesced["timer"]["active_state"], "inactive")
                    self.assertEqual(quiesced["service"]["active_state"], "inactive")
                    session.transition("lease_stop_intent", "lease_stopped")
                    self.assertEqual(session.read()["state"], "lease_stopped")
            finally:
                subprocess.run(
                    [
                        "/usr/bin/systemctl", "--system", "stop",
                        lease["timer_unit"], lease["service_unit"],
                    ],
                    check=False, text=True, capture_output=True, timeout=15,
                )

if __name__ == "__main__":
    unittest.main()


class ExternalWatchdogTimerRecoveryTests(unittest.TestCase):
    def recover(self, runner):
        return systemd_lease.stop_watchdog_timer_for_external_recovery(
            LEASE, RUN_ID, RUN_TOKEN, EXECUTABLE, ARGV, runner=runner
        )

    def test_stops_only_exact_timer_when_service_is_inactive(self):
        runner = FakeSystemctl()
        result = self.recover(runner)
        stop_targets = [command[-1] for command in runner.commands if "stop" in command]
        self.assertEqual(stop_targets, [TIMER_UNIT])
        self.assertTrue(result["stopped"])
        self.assertFalse(result["service_active"])
        self.assertTrue(result["timer_stop_performed"])

    def test_defers_without_stopping_timer_or_service_when_service_is_active(self):
        runner = FakeSystemctl()
        runner.service_state = "active"
        result = self.recover(runner)
        self.assertFalse(result["stopped"])
        self.assertTrue(result["service_active"])
        self.assertFalse(result["timer_stop_performed"])
        self.assertFalse(any("stop" in command for command in runner.commands))

    def test_does_not_stop_active_service_if_it_starts_during_timer_stop(self):
        runner = FakeSystemctl()

        def race_on_timer_stop(command, **kwargs):
            result = runner(command, **kwargs)
            if "stop" in command and command[-1] == TIMER_UNIT:
                runner.service_state = "active"
            return result

        result = self.recover(race_on_timer_stop)
        stop_targets = [command[-1] for command in runner.commands if "stop" in command]
        self.assertEqual(stop_targets, [TIMER_UNIT])
        self.assertFalse(result["stopped"])
        self.assertTrue(result["service_active"])

    def test_already_inactive_pair_needs_no_stop(self):
        runner = FakeSystemctl()
        runner.timer_state = "inactive"
        runner.service_state = "inactive"
        result = self.recover(runner)
        self.assertTrue(result["stopped"])
        self.assertFalse(result["timer_stop_performed"])
        self.assertFalse(any("stop" in command for command in runner.commands))

    def test_garbage_collected_inactive_pair_is_accepted_read_only(self):
        runner = FakeSystemctl()
        runner.timer_unloaded = True
        runner.service_unloaded = True
        result = self.recover(runner)
        self.assertTrue(result["stopped"])
        self.assertFalse(result["timer_stop_performed"])
        self.assertFalse(any("stop" in command for command in runner.commands))

    def test_pending_job_prevents_timer_stop(self):
        runner = FakeSystemctl()
        runner.pending_jobs = [(41, SERVICE_UNIT, "start", "waiting")]
        with self.assertRaisesRegex(ValueError, "pending systemd jobs"):
            self.recover(runner)
        self.assertFalse(any("stop" in command for command in runner.commands))

    def test_timer_stop_failure_never_stops_service(self):
        runner = FakeSystemctl()
        runner.fail_stop_for = TIMER_UNIT
        with self.assertRaises(subprocess.CalledProcessError):
            self.recover(runner)
        stop_targets = [command[-1] for command in runner.commands if "stop" in command]
        self.assertEqual(stop_targets, [TIMER_UNIT])

    def test_wrong_service_command_is_not_mistaken_for_a_garbage_collected_pair(self):
        runner = FakeSystemctl()
        original = runner.__call__

        def wrong_command(command, **kwargs):
            result = original(command, **kwargs)
            if "show" in command and command[-1] == SERVICE_UNIT:
                result.stdout = result.stdout.replace(
                    "--run-token " + RUN_TOKEN, "--run-token " + "b" * 64
                )
            return result

        with self.assertRaisesRegex(ValueError, "executable or arguments"):
            self.recover(wrong_command)
        self.assertFalse(any("stop" in command for command in runner.commands))

    def test_garbage_collected_timer_with_active_service_fails_closed(self):
        runner = FakeSystemctl()
        runner.timer_unloaded = True
        runner.service_state = "active"
        with self.assertRaisesRegex(ValueError, "inactive/dead"):
            self.recover(runner)
        self.assertFalse(any("stop" in command for command in runner.commands))


