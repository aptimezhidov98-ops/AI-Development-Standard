"""Privileged live integration for the production watchdog expiry actor."""

import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import unittest

from scripts import ext4_workspace_helper as helper
from scripts import systemd_lease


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
        lease = systemd_lease.systemd_lease_identity(run_id, run_token)

        with tempfile.TemporaryDirectory(prefix="watchdog-expiry-live-") as directory:
            root = Path(directory)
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
                    "--timer-property=OnActiveSec=5s",
                    "--timer-property=AccuracySec=1us",
                    "--timer-property=RemainAfterElapse=yes",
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
                subprocess.run(
                    [
                        "/usr/bin/systemctl", "--system", "edit", "--runtime", "--stdin",
                        lease["timer_unit"],
                    ],
                    input="[Timer]\\nRemainAfterElapse=yes\\n",
                    check=True, text=True, capture_output=True, timeout=10,
                )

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
                        "LastTriggerUSecMonotonic,RemainAfterElapse,Result,MainPID,InvocationID,"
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
                jobs = subprocess.run(
                    ["/usr/bin/systemctl", "--system", "list-jobs", "--no-legend", "--no-pager"],
                    check=True, text=True, capture_output=True, timeout=5,
                ).stdout
                self.assertFalse(any(
                    unit in line for unit in (lease["timer_unit"], lease["service_unit"])
                    for line in jobs.splitlines()
                ), f"pending watchdog systemd job remains: {jobs}")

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
