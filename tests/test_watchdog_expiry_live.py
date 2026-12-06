"""Privileged live integration for the production watchdog expiry actor."""

import hashlib
import os
import pwd
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import unittest

from scripts import ext4_workspace_helper as helper
from scripts import systemd_lease
from scripts import watchdog_recovery
from scripts import candidate_process_scope
from scripts.candidate_scope import (
    candidate_scope_description,
    candidate_scope_unit,
)


@unittest.skipUnless(
    os.name == "posix"
    and hasattr(os, "geteuid")
    and os.geteuid() == 0
    and Path("/dev/loop-control").exists()
    and Path("/usr/bin/systemd-run").exists()
    and Path("/usr/bin/systemctl").exists(),
    "requires root, Linux loop devices, and a systemd system manager",
)
class WatchdogExpiryLiveIntegrationTests(unittest.TestCase):
    def test_real_timer_runs_actor_and_unmounts_only_the_recorded_ext4_generation(self):
        manager = subprocess.run(
            ["/usr/bin/systemctl", "--system", "show-environment"],
            check=False, text=True, capture_output=True, timeout=10,
        )
        if manager.returncode != 0:
            self.skipTest("systemd system manager is unavailable")

        run_id = f"watchdog-live-{os.getpid()}-{secrets.token_hex(3)}"
        run_token = secrets.token_hex(32)
        executable = os.path.realpath(sys.executable)
        actor_script = Path(__file__).resolve().parents[1] / "scripts" / "watchdog_expiry.py"
        attachment = None
        mounted = None
        candidate_process = None
        candidate_unit = None
        candidate = None
        lease = systemd_lease.systemd_lease_identity(run_id, run_token)

        with tempfile.TemporaryDirectory(prefix="watchdog-expiry-live-") as directory:
            root = Path(directory)
            # The candidate runs as nobody and must be able to create only its
            # test PID marker; protected state remains in a mode-0700 child.
            root.chmod(0o755)
            state_dir = root / "state"
            state_dir.mkdir(mode=0o700)
            image = root / "workspace.img"
            target = root / "workspace"
            target.mkdir(mode=0o700)

            image_identity = helper.create_image(
                image, 64 * 1024 * 1024, inode_limit=1024
            )
            image_parent = image.parent.stat()
            workspace_parent = target.parent.stat()
            workspace_identity = {
                "path": str(target),
                "parent_device": workspace_parent.st_dev,
                "parent_inode": workspace_parent.st_ino,
            }
            initial = {
                "schema_version": 7,
                "run_id": run_id,
                "run_token": run_token,
                "created_at": "2026-12-06T00:00:00+00:00",
                "state": "image_create_intent",
                "revision": 0,
                "identity": {
                    "workspace": workspace_identity,
                    "image": {
                        "path": str(image),
                        "parent_device": image_parent.st_dev,
                        "parent_inode": image_parent.st_ino,
                        "device": None,
                        "inode": None,
                        "size": None,
                        "byte_limit": 64 * 1024 * 1024,
                        "inode_limit": 1024,
                    },
                    "loop": None,
                    "mount_history": [],
                    "current_mount": None,
                    "lease": None,
                    "snapshot": None,
                    "displaced": None,
                    "candidate": None,
                },
            }
            helper.write_journal(state_dir, run_id, initial)
            helper.transition_journal(
                state_dir, run_id, "image_create_intent", "image_created",
                {"image": image_identity},
            )
            helper.transition_journal(
                state_dir, run_id, "image_created", "filesystem_format_intent"
            )
            helper.transition_journal(
                state_dir, run_id, "filesystem_format_intent", "filesystem_formatted"
            )
            helper.transition_journal(
                state_dir, run_id, "filesystem_formatted", "loop_attach_intent"
            )

            try:
                attachment = helper.attach_loop_device(image, image_identity)
                helper.transition_journal(
                    state_dir, run_id, "loop_attach_intent", "loop_attached",
                    {"loop": attachment.journal_identity()},
                )
                helper.transition_journal(
                    state_dir, run_id, "loop_attached", "mount_intent"
                )
                mounted_journal = helper.mount_image_and_record(
                    state_dir, run_id, image, target, attachment
                )
                mounted = mounted_journal["identity"]["mount_history"][-1]
                helper.transition_journal(
                    state_dir, run_id, "mounted", "lease_arm_intent",
                    {"lease": lease},
                )
                (target / "survives-watchdog-unmount.txt").write_text(
                    "backing image remains recoverable", encoding="utf-8"
                )

                unit_base = lease["timer_unit"][:-len(".timer")]
                command = [
                    "/usr/bin/systemd-run",
                    "--system",
                    "--quiet",
                    f"--unit={unit_base}",
                    "--on-active=10s",
                    "--timer-property=AccuracySec=1us",
                    "--property=User=root",
                    "--property=Group=root",
                    "--property=RefuseManualStart=yes",
                    executable,
                    str(actor_script),
                    "--state-dir",
                    str(state_dir),
                    "--run-id",
                    run_id,
                    "--run-token",
                    run_token,
                ]
                subprocess.run(
                    command, check=True, text=True, capture_output=True, timeout=15
                )
                watchdog_argv = [
                    executable,
                    str(actor_script),
                    "--state-dir",
                    str(state_dir),
                    "--run-id",
                    run_id,
                    "--run-token",
                    run_token,
                ]
                armed = systemd_lease.inspect_systemd_lease(
                    lease,
                    run_id,
                    executable,
                    watchdog_argv,
                    require_timer_only_start=True,
                )
                self.assertEqual(armed["timer"]["active_state"], "active")
                self.assertEqual(armed["service"]["active_state"], "inactive")
                self.assertEqual(armed["pending_jobs"], [])
                with helper.lifecycle_session(state_dir, run_id) as session:
                    session.transition("lease_arm_intent", "lease_armed")

                # Exercise the real candidate-scope branch of the watchdog actor:
                # the direct child exits, but a detached descendant remains in
                # the exact scope until the watchdog quiesces it.
                marker_dir = root / "candidate-marker"
                marker_dir.mkdir(mode=0o700)
                nobody = pwd.getpwnam("nobody")
                os.chown(marker_dir, nobody.pw_uid, nobody.pw_gid)
                marker_dir.chmod(0o700)
                child_pid_file = marker_dir / "child.pid"
                candidate_unit = candidate_scope_unit(run_id, run_token)
                candidate_script = (
                    "import os,subprocess,sys\n"
                    "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(300)'], "
                    "start_new_session=True)\n"
                    "with open(sys.argv[1],'w',encoding='ascii') as marker:\n"
                    "    marker.write(str(child.pid))\n"
                    "os._exit(0)\n"
                )
                candidate_argv = [
                    "/usr/sbin/runuser", "-u", "nobody", "--",
                    "/usr/bin/python3", "-c", candidate_script, str(child_pid_file),
                ]
                candidate = {
                    "scope_unit": candidate_unit,
                    "argv_sha256": hashlib.sha256(
                        "\0".join(candidate_argv).encode("utf-8")
                    ).hexdigest(),
                    "adapter_id": "test.watchdog-live",
                    "launch_intent_revision": None,
                }
                candidate_process_scope.assert_candidate_scope_available(
                    run_id, run_token
                )
                with helper.lifecycle_session(state_dir, run_id) as session:
                    before = session.read()
                    candidate["launch_intent_revision"] = before["revision"] + 1
                    session.transition(
                        "lease_armed",
                        "candidate_launch_intent",
                        {"candidate": candidate},
                    )
                candidate_command = [
                    "/usr/bin/systemd-run",
                    "--system",
                    "--scope",
                    "--quiet",
                    f"--unit={candidate_unit}",
                    "--slice=system.slice",
                    "--property=KillMode=control-group",
                    "--property=SendSIGKILL=yes",
                    "--property=Delegate=no",
                    "--property=Description=" + candidate_scope_description(run_id, run_token),
                    "--property=TimeoutStopSec=2s",
                    "--",
                    *candidate_argv,
                ]
                candidate_stderr_path = root / "candidate-runner.stderr"
                with candidate_stderr_path.open("w", encoding="utf-8") as candidate_stderr:
                    candidate_process = subprocess.Popen(
                        candidate_command,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=candidate_stderr,
                    )
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and not child_pid_file.exists():
                    if candidate_process.poll() is not None:
                        self.fail(
                            "systemd-run exited before the candidate child created its marker: "
                            f"returncode={candidate_process.returncode}; "
                            f"stderr={candidate_stderr_path.read_text(encoding='utf-8')}"
                        )
                    time.sleep(0.05)
                self.assertTrue(child_pid_file.exists(), "candidate child did not start")
                candidate_observation = candidate_process_scope.inspect_candidate_scope(
                    candidate, run_id, run_token
                )
                self.assertTrue(candidate_observation["populated"])
                self.assertFalse(candidate_observation["empty"])
                with helper.lifecycle_session(state_dir, run_id) as session:
                    session.transition("candidate_launch_intent", "candidate_started")

                # Keep the live expiry probe deterministic and short.
                deadline = time.monotonic() + 30
                observed = None
                while time.monotonic() < deadline:
                    observed = helper.read_journal(state_dir, run_id)
                    if observed["state"] == "watchdog_lease_stop_intent":
                        break
                    time.sleep(0.1)
                self.assertIsNotNone(observed)
                if observed["state"] != "watchdog_lease_stop_intent":
                    properties = (
                        "Id,LoadState,ActiveState,SubState,Triggers,TriggeredBy,"
                        "LastTriggerUSecMonotonic,Result,MainPID,InvocationID,"
                        "RefuseManualStart,User,Group,ControlGroup,FragmentPath"
                    )
                    diagnostics = {}
                    for unit in (lease["timer_unit"], lease["service_unit"]):
                        shown = subprocess.run(
                            ["/usr/bin/systemctl", "--system", "show", "--no-pager",
                             f"--property={properties}", unit],
                            check=False, text=True, capture_output=True, timeout=5,
                        )
                        diagnostics[unit.rsplit(".", 1)[-1]] = (
                            shown.stdout.strip() or shown.stderr.strip()
                        ).replace(run_token, "<redacted>")
                    logs = subprocess.run(
                        ["/usr/bin/journalctl", "--system", "-u", lease["service_unit"],
                         "--no-pager", "-n", "40"],
                        check=False, text=True, capture_output=True, timeout=5,
                    )
                    self.fail(
                        "watchdog actor did not reach service-exit intent; "
                        f"journal_state={observed['state']}; units={diagnostics}; "
                        f"service_log={logs.stdout.replace(run_token, '<redacted>')[-8000:]}"
                    )
                self.assertIsNone(observed["identity"]["current_mount"])

                # The actor must return normally. The test process, acting as
                # the external observer, verifies service exit independently.
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    active = subprocess.run(
                        ["/usr/bin/systemctl", "--system", "is-active", lease["service_unit"]],
                        check=False, text=True, capture_output=True, timeout=5,
                    )
                    if active.returncode != 0:
                        break
                    time.sleep(0.1)
                self.assertNotEqual(active.returncode, 0, "watchdog service did not exit normally")

                timer_active = subprocess.run(
                    ["/usr/bin/systemctl", "--system", "is-active", lease["timer_unit"]],
                    check=False, text=True, capture_output=True, timeout=5,
                )
                self.assertNotEqual(timer_active.returncode, 0, "watchdog timer remained active")
                self.assertIsNotNone(candidate)
                candidate_after = candidate_process_scope.inspect_candidate_scope(
                    candidate, run_id, run_token
                )
                self.assertTrue(candidate_after["empty"])
                self.assertFalse(candidate_after["populated"])
                self.assertIsNotNone(candidate_process)
                candidate_process.wait(timeout=10)
                jobs = subprocess.run(
                    ["/usr/bin/systemctl", "--system", "list-jobs", "--no-legend", "--no-pager"],
                    check=True, text=True, capture_output=True, timeout=5,
                ).stdout
                self.assertFalse(any(
                    unit in line for unit in (lease["timer_unit"], lease["service_unit"])
                    for line in jobs.splitlines()
                ), f"pending watchdog systemd job remains: {jobs}")

                # Only the external controller, after normal service exit, may
                # advance the durable lease-stop boundary to recovery_required.
                with helper.lifecycle_session(state_dir, run_id) as session:
                    reconciled = watchdog_recovery.reconcile_watchdog_service_exit(
                        session
                    )
                    self.assertEqual(session.read()["state"], "recovery_required")
                self.assertTrue(reconciled["recovery_required"])
                self.assertTrue(reconciled["lease"]["stopped"])

                absence = helper.verify_mount_absent_in_namespace(
                    target,
                    mounted["mount_namespace_device"],
                    mounted["mount_namespace_inode"],
                )
                self.assertEqual(
                    absence["mount_namespace_inode"],
                    mounted["mount_namespace_inode"],
                )
                self.assertTrue(image.is_file())
                helper.verify_image_identity(image, image_identity)
                self.assertTrue(
                    (image.stat().st_size == image_identity["size"]),
                    "watchdog must preserve the ext4 backing image",
                )
            finally:
                # Test-owned cleanup is exact and is not part of the production actor.
                subprocess.run(
                    [
                        "/usr/bin/systemctl", "--system", "stop",
                        lease["timer_unit"], lease["service_unit"],
                    ],
                    check=False, text=True, capture_output=True, timeout=15,
                )
                if candidate_unit is not None:
                    subprocess.run(
                        ["/usr/bin/systemctl", "--system", "stop", candidate_unit],
                        check=False, text=True, capture_output=True, timeout=10,
                    )
                if candidate_process is not None:
                    if candidate_process.poll() is None:
                        candidate_process.kill()
                    candidate_process.communicate(timeout=5)
                if mounted is not None:
                    try:
                        helper.verify_mount_absent_in_namespace(
                            target,
                            mounted["mount_namespace_device"],
                            mounted["mount_namespace_inode"],
                        )
                    except ValueError as error:
                        if str(error) != "mount target remains occupied after unmount":
                            raise
                        mount_record = {
                            key: mounted[key]
                            for key in ("mount_id", "target", "filesystem", "source", "major", "minor")
                        }
                        helper.unmount_exact(
                            target, {"mount": mount_record, "workspace": workspace_identity}
                        )
                if attachment is not None:
                    helper.detach_loop_device(attachment, image_identity)
                    attachment = None


if __name__ == "__main__":
    unittest.main()
