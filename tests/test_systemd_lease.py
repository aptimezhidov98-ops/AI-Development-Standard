"""Tests for fail-closed systemd watchdog lease inspection and quiescence."""

import os
import secrets
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts import process_scope, systemd_lease


RUN_ID = "run-1"
RUN_TOKEN = "a" * 64
TIMER_UNIT = "benchmark-run-1.timer"
SERVICE_UNIT = "benchmark-run-1.service"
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

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        if "show" in command:
            unit = command[-1]
            if unit == TIMER_UNIT:
                if self.timer_unloaded:
                    output = "\n".join((
                        f"Id={TIMER_UNIT}",
                        "ActiveState=inactive",
                        "SubState=dead",
                    ))
                    return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")
                output = "\n".join((
                    f"Id={TIMER_UNIT}",
                    "LoadState=loaded",
                    f"ActiveState={self.timer_state}",
                    "SubState=waiting" if self.timer_state == "active" else "SubState=dead",
                    f"Triggers={SERVICE_UNIT}",
                    f"FragmentPath=/run/systemd/transient/{TIMER_UNIT}",
                ))
            elif unit == SERVICE_UNIT:
                if self.service_unloaded:
                    output = "\n".join((
                        f"Id={SERVICE_UNIT}",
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
                    f"TriggeredBy={TIMER_UNIT}",
                    f"ExecStart={exec_start}",
                    "User=",
                    "Group=",
                    f"ControlGroup={self.control_group}",
                    f"FragmentPath=/run/systemd/transient/{SERVICE_UNIT}",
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
        self.assertEqual(result["timer"]["load_state"], "not-rechecked")
        self.assertEqual(result["service"]["load_state"], "not-rechecked")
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
                        *expected_argv,
                    ],
                    check=True,
                    text=True,
                    capture_output=True,
                    timeout=15,
                )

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
                    lease, run_id, "/usr/bin/python3", expected_argv
                )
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


if __name__ == "__main__":
    unittest.main()
