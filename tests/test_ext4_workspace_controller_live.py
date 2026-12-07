"""Privileged live integration for the ext4 workspace preparation controller.

Runs the production controller against a real ext4 image, loop device, mount,
and systemd watchdog lease. The watchdog must unmount the exact recorded mount
while preserving the backing image and its contents.
"""
import errno
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

from scripts import ext4_workspace_controller
from scripts import ext4_workspace_helper as helper
from scripts import recovery_freeze_snapshot
from scripts import recovery_cleanup
from scripts import recovery_inspection
from scripts import recovery_remount
from scripts import recovery_unmount_detach
from scripts import recovery_restore_publish
from scripts import watchdog_recovery
from scripts import systemd_lease


_REQUIRED = (
    Path("/usr/bin/python3"),
    Path("/usr/bin/systemd-run"),
    Path("/usr/bin/systemctl"),
    Path("/dev/loop-control"),
)


@unittest.skipUnless(
    os.name == "posix"
    and hasattr(os, "geteuid")
    and os.geteuid() == 0
    and all(path.exists() for path in _REQUIRED)
    and shutil.which("mkfs.ext4")
    and shutil.which("debugfs")
    and shutil.which("losetup"),
    "requires root, ext4 tools, Linux loop devices, and systemd",
)
class Ext4WorkspaceControllerLiveTests(unittest.TestCase):
    def test_controller_prepares_real_ext4_and_watchdog_preserves_image(self):
        manager = subprocess.run(
            ["/usr/bin/systemctl", "--system", "show-environment"],
            check=False, text=True, capture_output=True, timeout=10,
        )
        if manager.returncode != 0:
            self.skipTest("systemd system manager is unavailable")

        run_id = f"ext4-controller-live-{os.getpid()}-{os.urandom(4).hex()}"
        script = Path(__file__).resolve().parents[1] / "scripts" / "watchdog_expiry.py"

        root = Path(tempfile.mkdtemp(prefix="ext4-controller-live-"))
        root.chmod(0o700)
        state_dir = root / "state"
        workspace_parent = root / "workspaces"
        image_parent = root / "images"
        for directory in (state_dir, workspace_parent, image_parent):
            directory.mkdir(mode=0o700)
        workspace = workspace_parent / run_id
        image = image_parent / f"{run_id}.img"
        workspace.mkdir(mode=0o700)

        prepared = ext4_workspace_controller.prepare_ext4_workspace(
            state_dir,
            run_id,
            workspace,
            image,
            64 * 1024 * 1024,
            1024,
            watchdog_delay_seconds=60,
            watchdog_executable="/usr/bin/python3",
            watchdog_script=script,
        )
        self.assertEqual(prepared["state"], "lease_armed")
        journal = helper.read_journal(state_dir, run_id)
        self.assertEqual(journal["schema_version"], 8)
        self.assertEqual(journal["state"], "lease_armed")
        self.assertEqual(journal["identity"]["current_mount"], 1)

        marker_text = "controller-created data survives watchdog expiry\n"
        marker = workspace / "controller-live-marker.txt"
        marker.write_text(marker_text, encoding="utf-8")

        # Exhaust the image's inode table while leaving data blocks available.
        # Recovery must still snapshot, restore, and preserve the workspace.
        inode_dir = workspace / "inode-pressure"
        inode_dir.mkdir()
        inode_files = []
        exhausted_name = None
        for index in range(2048):
            candidate = inode_dir / f"entry-{index:04d}"
            try:
                candidate.touch()
            except OSError as error:
                if error.errno != errno.ENOSPC:
                    raise
                exhausted_name = candidate
                break
            inode_files.append(candidate)
        self.assertTrue(inode_files, "the ext4 image did not allocate any test inodes")
        self.assertIsNotNone(exhausted_name, "the configured inode ceiling was not reached")
        self.assertFalse(exhausted_name.exists())
        inode_stats = os.statvfs(inode_dir)
        self.assertEqual(inode_stats.f_favail, 0)
        self.assertGreater(inode_stats.f_bavail, 0)

        lease = journal["identity"]["lease"]
        token = journal["run_token"]
        executable = os.path.realpath("/usr/bin/python3")
        watchdog_argv = [
            executable, str(script), "--state-dir", str(state_dir),
            "--run-id", run_id, "--run-token", token,
        ]
        armed = systemd_lease.inspect_systemd_lease(
            lease, run_id, executable, watchdog_argv,
            require_timer_only_start=True,
        )
        self.assertEqual(armed["timer"]["active_state"], "active")
        self.assertEqual(armed["service"]["active_state"], "inactive")

        deadline = time.monotonic() + 105
        while time.monotonic() < deadline:
            journal = helper.read_journal(state_dir, run_id)
            if journal["state"] == "watchdog_lease_stop_intent":
                break
            time.sleep(0.25)
        if journal["state"] != "watchdog_lease_stop_intent":
            service_state = subprocess.run(
                [
                    "/usr/bin/systemctl", "--system", "show", "--no-pager",
                    "--property=Id,ActiveState,SubState,MainPID,ExecMainStatus,ControlGroup",
                    lease["service_unit"],
                ],
                check=False, text=True, capture_output=True, timeout=10,
            )
            service_log = subprocess.run(
                [
                    "/usr/bin/journalctl", "--system", "--no-pager", "-n", "40",
                    "--unit", lease["service_unit"],
                ],
                check=False, text=True, capture_output=True, timeout=10,
            )
            properties = {}
            for line in service_state.stdout.splitlines():
                key, separator, value = line.partition("=")
                if separator:
                    properties[key] = value
            pid = properties.get("MainPID", "")
            process_wait = ""
            if pid.isdecimal() and int(pid) > 0:
                wait_path = Path(f"/proc/{pid}/wchan")
                if wait_path.exists():
                    process_wait = wait_path.read_text(encoding="utf-8").strip()
            self.fail(
                "watchdog did not reach its durable lease-stop boundary; "
                f"journal_state={journal['state']}; service={service_state.stdout!r}; "
                f"process_wchan={process_wait!r}; "
                f"journalctl={service_log.stdout[-12000:]!r}; "
                f"journalctl_error={service_log.stderr[-2000:]!r}"
            )

        mount = journal["identity"]["mount_history"][-1]
        absence = helper.verify_mount_absent_in_namespace(
            workspace,
            mount["mount_namespace_device"],
            mount["mount_namespace_inode"],
        )
        self.assertEqual(
            absence["mount_namespace_inode"], mount["mount_namespace_inode"]
        )
        self.assertTrue(image.is_file())
        helper.verify_image_identity(image, journal["identity"]["image"])

        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            service = subprocess.run(
                ["/usr/bin/systemctl", "--system", "is-active", lease["service_unit"]],
                check=False, text=True, capture_output=True, timeout=5,
            )
            if service.returncode != 0:
                break
            time.sleep(0.2)
        self.assertNotEqual(service.returncode, 0, "watchdog service did not exit")

        with helper.lifecycle_session(state_dir, run_id) as session:
            reconciled = watchdog_recovery.reconcile_watchdog_service_exit(session)
            self.assertEqual(session.read()["state"], "recovery_required")
        self.assertTrue(reconciled["recovery_required"])
        journal = helper.read_journal(state_dir, run_id)
        self.assertEqual(journal["state"], "recovery_required")

        # Exercise the production recovery path on the exact image preserved
        # by watchdog expiry: inspect, remount, freeze, snapshot, and thaw.
        inspected = recovery_inspection.inspect_recovery_workspace(state_dir, run_id)
        self.assertEqual(inspected["state"], "recovery_inspected")
        remounted = recovery_remount.remount_recovery_workspace(state_dir, run_id)
        self.assertEqual(remounted["state"], "recovery_mounted")
        snapshot = recovery_freeze_snapshot.freeze_and_snapshot_recovery_workspace(
            state_dir, run_id
        )
        self.assertEqual(snapshot["state"], "recovery_snapshot_verified")
        self.assertTrue(snapshot["filesystem_thawed"])
        snapshot_marker = Path(snapshot["snapshot"]["path"]) / "controller-live-marker.txt"
        self.assertEqual(snapshot_marker.read_text(encoding="utf-8"), marker_text)

        # The production recovery actor must unmount the exact generation,
        # detach only its journal-bound loop device, and leave the image intact.
        finalized = recovery_unmount_detach.unmount_and_detach_recovery_workspace(
            state_dir, run_id
        )
        self.assertEqual(finalized["state"], "loop_detached")
        journal = helper.read_journal(state_dir, run_id)
        self.assertEqual(journal["state"], "loop_detached")
        self.assertIsNone(journal["identity"]["current_mount"])

        # Exercise the production atomic restore actor against the real
        # unmounted mountpoint and verified ext4 snapshot.
        restored = recovery_restore_publish.restore_and_publish_recovery_workspace(
            state_dir, run_id
        )
        self.assertEqual(restored["state"], "workspace_restored")
        self.assertEqual(
            (workspace / "controller-live-marker.txt").read_text(encoding="utf-8"),
            marker_text,
        )
        restored_inode_files = list((workspace / "inode-pressure").iterdir())
        self.assertEqual(len(restored_inode_files), len(inode_files))
        self.assertTrue(all(path.is_file() for path in restored_inode_files))
        displaced = recovery_restore_publish._displaced_path(str(workspace), run_id)
        self.assertTrue(displaced.is_dir())
        self.assertEqual(list(displaced.iterdir()), [])
        self.assertFalse(Path(snapshot["snapshot"]["path"]).exists())
        self.assertTrue(image.is_file())
        journal = helper.read_journal(state_dir, run_id)
        self.assertEqual(journal["state"], "workspace_restored")
        self.assertEqual(journal["identity"]["displaced"]["inode"], journal["identity"]["workspace"]["target_inode"])

        debugfs = shutil.which("debugfs")
        self.assertIsNotNone(debugfs)
        recovered = subprocess.run(
            [debugfs, "-R", "cat /controller-live-marker.txt", str(image)],
            check=True, text=True, capture_output=True, timeout=10,
        )
        self.assertIn(marker_text.strip(), recovered.stdout)
        helper.verify_image_identity(image, journal["identity"]["image"])

        cleaned = recovery_cleanup.cleanup_recovery_artifacts(state_dir, run_id)
        self.assertEqual(cleaned["state"], "complete")
        self.assertFalse(displaced.exists())
        self.assertFalse(image.exists())
        self.assertFalse(
            (state_dir / recovery_freeze_snapshot._manifest_name(run_id)).exists()
        )
        self.assertEqual(helper.read_journal(state_dir, run_id)["state"], "complete")
        self.assertEqual(
            (workspace / "controller-live-marker.txt").read_text(encoding="utf-8"),
            marker_text,
        )
        shutil.rmtree(root)


if __name__ == "__main__":
    unittest.main()