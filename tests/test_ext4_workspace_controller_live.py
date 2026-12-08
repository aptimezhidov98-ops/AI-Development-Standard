"""Privileged live integration for the ext4 workspace preparation controller.

Runs the production controller against a real ext4 image, loop device, mount,
and systemd watchdog lease. The watchdog must unmount the exact recorded mount
while preserving the backing image and its contents.
"""
import errno
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from scripts import ext4_workspace_controller
from scripts import ext4_workspace_helper as helper
from scripts import loop_attachment_recovery
from scripts import recovery_cleanup
from scripts import recovery_freeze_snapshot
from scripts import recovery_inspection
from scripts import recovery_remount
from scripts import recovery_restore_publish
from scripts import recovery_unmount_detach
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

        # Crash a real controller process after the kernel mount and its
        # independent namespace observation, but before generation one is
        # durably appended to the journal. The retry below must adopt that
        # exact mount rather than stack another mount or allocate a new loop.
        crash_exit = 86
        pid = os.fork()
        if pid == 0:
            try:
                def die_before_mount_journalization(session, observation):
                    os._exit(crash_exit)

                helper.LifecycleSession.record_initial_mount = (
                    die_before_mount_journalization
                )
                ext4_workspace_controller.prepare_ext4_workspace(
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
            except BaseException:
                os._exit(99)
            os._exit(0)

        _, child_status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(child_status))
        self.assertEqual(os.WEXITSTATUS(child_status), crash_exit)
        interrupted = helper.read_journal(state_dir, run_id)
        self.assertEqual(interrupted["state"], "mount_intent")
        self.assertEqual(interrupted["identity"]["current_mount"], None)
        self.assertEqual(interrupted["identity"]["mount_history"], [])

        original_reconciler = (
            ext4_workspace_controller.mount_intent_recovery
            .reconcile_initial_mount_intent
        )
        mount_recovery_results = []

        def capture_mount_recovery_result(*args, **kwargs):
            result = original_reconciler(*args, **kwargs)
            mount_recovery_results.append(result)
            return result

        with mock.patch.object(
            ext4_workspace_controller.mount_intent_recovery,
            "reconcile_initial_mount_intent",
            side_effect=capture_mount_recovery_result,
        ) as mount_recovery:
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
        mount_recovery.assert_called_once()
        self.assertEqual(len(mount_recovery_results), 1)
        self.assertTrue(mount_recovery_results[0]["adopted_existing_mount"])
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

        # Keep one inode sentinel, then independently exhaust data blocks while
        # leaving free inodes. The later recovery must snapshot the full image
        # without requiring free blocks inside the exhausted ext4 filesystem.
        for candidate in inode_files[1:]:
            candidate.unlink()
        inode_files = inode_files[:1]

        data_file = workspace / "data-pressure.bin"
        data_fd = os.open(
            data_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
        data_block = os.urandom(1024 * 1024)
        data_digest = hashlib.sha256()
        data_bytes = 0
        data_exhausted = False
        try:
            while data_bytes < 128 * 1024 * 1024:
                offset = 0
                while offset < len(data_block):
                    try:
                        count = os.write(data_fd, data_block[offset:])
                    except OSError as error:
                        if error.errno != errno.ENOSPC:
                            raise
                        data_exhausted = True
                        break
                    if count <= 0:
                        raise AssertionError("data-pressure write made no progress")
                    data_digest.update(data_block[offset:offset + count])
                    offset += count
                    data_bytes += count
                if data_exhausted:
                    break
            try:
                os.fsync(data_fd)
            except OSError as error:
                if error.errno != errno.ENOSPC:
                    raise
                data_exhausted = True
        finally:
            os.close(data_fd)
        self.assertGreater(data_bytes, 0)
        self.assertTrue(
            data_exhausted,
            "the configured ext4 image did not reach data-block ENOSPC",
        )
        data_stats = os.statvfs(workspace)
        # ext4 can retain a small metadata allocation reserve even with
        # ENOSPC observed by the unprivileged workspace writer. Bound the
        # remaining space rather than requiring statvfs to report literal zero.
        self.assertLessEqual(data_stats.f_bavail * data_stats.f_frsize, 1024 * 1024)
        self.assertGreater(
            data_stats.f_favail, 0,
            "data blocks must be exhausted while free inodes remain",
        )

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

        # Kill a separate process after each production controller/actor
        # hand-off has durably advanced the journal but before its caller can
        # observe the result. Every restart must resume from that exact state.
        crash_plan = (
            ("controller_inspection", "recovery_inspected", 80),
            ("remount", "recovery_mounted", 81),
            ("snapshot", "recovery_snapshot_verified", 82),
            ("unmount", "loop_detached", 83),
            ("restore", "workspace_restored", 84),
            ("cleanup", "complete", 85),
        )
        orchestrator = ext4_workspace_controller.recovery_orchestrator
        original_orchestrator = orchestrator.recover_workspace_to_completion

        for crash_stage, expected_state, exit_code in crash_plan:
            pid = os.fork()
            if pid == 0:
                try:
                    if crash_stage == "controller_inspection":
                        original_inspection = (
                            ext4_workspace_controller.recovery_inspection
                            .inspect_recovery_workspace
                        )

                        def crash_after_inspection(*args, **kwargs):
                            original_inspection(*args, **kwargs)
                            os._exit(exit_code)

                        ext4_workspace_controller.recovery_inspection.inspect_recovery_workspace = (
                            crash_after_inspection
                        )
                    else:
                        def dispatch_with_crash(state_path, identifier):
                            actors = {
                                "journal_reader": helper.read_journal,
                                "inspection_actor": recovery_inspection.inspect_recovery_workspace,
                                "remount_actor": recovery_remount.remount_recovery_workspace,
                                "snapshot_actor": recovery_freeze_snapshot.freeze_and_snapshot_recovery_workspace,
                                "unmount_actor": recovery_unmount_detach.unmount_and_detach_recovery_workspace,
                                "restore_actor": recovery_restore_publish.restore_and_publish_recovery_workspace,
                                "cleanup_actor": recovery_cleanup.cleanup_recovery_artifacts,
                            }
                            actor_key = f"{crash_stage}_actor"
                            original_actor = actors[actor_key]

                            def crash_after_actor(*args, **kwargs):
                                original_actor(*args, **kwargs)
                                os._exit(exit_code)

                            actors[actor_key] = crash_after_actor
                            return original_orchestrator(
                                state_path, identifier, **actors
                            )

                        orchestrator.recover_workspace_to_completion = (
                            dispatch_with_crash
                        )

                    ext4_workspace_controller.recover_ext4_workspace(
                        state_dir,
                        run_id,
                        watchdog_executable="/usr/bin/python3",
                        watchdog_script=script,
                    )
                except BaseException:
                    os._exit(99)
                os._exit(0)

            _, status = os.waitpid(pid, 0)
            self.assertTrue(os.WIFEXITED(status))
            self.assertEqual(os.WEXITSTATUS(status), exit_code)
            journal = helper.read_journal(state_dir, run_id)
            self.assertEqual(journal["state"], expected_state)

        # A fresh controller invocation must verify terminal cleanup rather
        # than trusting the child process's last in-memory result.
        recovery = ext4_workspace_controller.recover_ext4_workspace(
            state_dir,
            run_id,
            watchdog_executable="/usr/bin/python3",
            watchdog_script=script,
        )
        self.assertEqual(recovery["state"], "complete")
        self.assertTrue(recovery["recovery_complete"])
        self.assertFalse(recovery["workspace_ready"])
        self.assertFalse(recovery["quota_enabled"])
        # completed_stages is intentionally process-local: prior actors
        # completed in child processes that were terminated at each hand-off.
        # This final invocation only performs terminal cleanup verification.
        self.assertEqual(recovery["completed_stages"], ["cleanup"])
        journal = helper.read_journal(state_dir, run_id)
        self.assertEqual(journal["state"], "complete")
        self.assertEqual(
            (workspace / "controller-live-marker.txt").read_text(encoding="utf-8"),
            marker_text,
        )
        restored_inode_files = list((workspace / "inode-pressure").iterdir())
        self.assertEqual(len(restored_inode_files), len(inode_files))
        self.assertTrue(all(path.is_file() for path in restored_inode_files))
        self.assertEqual((workspace / "data-pressure.bin").stat().st_size, data_bytes)
        restored_digest = hashlib.sha256()
        with (workspace / "data-pressure.bin").open("rb") as restored_data:
            for chunk in iter(lambda: restored_data.read(1024 * 1024), b""):
                restored_digest.update(chunk)
        self.assertEqual(restored_digest.hexdigest(), data_digest.hexdigest())
        displaced = recovery_restore_publish._displaced_path(str(workspace), run_id)
        self.assertFalse(displaced.exists())
        self.assertFalse(image.exists())
        self.assertFalse(
            (state_dir / recovery_freeze_snapshot._manifest_name(run_id)).exists()
        )
        shutil.rmtree(root)


    def _create_real_filesystem_format_intent(self, root, run_id):
        state_dir = root / "state"
        workspace_parent = root / "workspaces"
        image_parent = root / "images"
        for directory in (state_dir, workspace_parent, image_parent):
            directory.mkdir(mode=0o700)
        workspace = workspace_parent / run_id
        workspace.mkdir(mode=0o700)
        image = image_parent / f"{run_id}.img"

        helper.create_initial_workspace_journal(
            state_dir, run_id, workspace, image,
            64 * 1024 * 1024, 1024, run_token=os.urandom(32).hex(),
        )
        image_identity = helper.create_sparse_image(image, 64 * 1024 * 1024)
        journal = helper.transition_journal(
            state_dir, run_id, "image_create_intent", "image_created",
            {"image": image_identity},
        )
        journal = helper.transition_journal(
            state_dir, run_id, "image_created", "filesystem_format_intent"
        )
        self.assertEqual(journal["state"], "filesystem_format_intent")
        return state_dir, workspace, image, journal["identity"]["image"]

    def test_recovers_real_ext4_format_after_process_death_before_journal_write(self):
        run_id = f"ext4-format-recovery-live-{os.getpid()}-{os.urandom(4).hex()}"
        root = Path(tempfile.mkdtemp(prefix="ext4-format-recovery-live-"))
        root.chmod(0o700)
        try:
            state_dir, workspace, image, image_record = (
                self._create_real_filesystem_format_intent(root, run_id)
            )
            pid = os.fork()
            if pid == 0:
                try:
                    helper.format_image(image, image_record, 1024)
                except BaseException:
                    os._exit(99)
                os._exit(87)

            _, status = os.waitpid(pid, 0)
            self.assertTrue(os.WIFEXITED(status))
            self.assertEqual(os.WEXITSTATUS(status), 87)
            interrupted = helper.read_journal(state_dir, run_id)
            self.assertEqual(interrupted["state"], "filesystem_format_intent")
            self.assertEqual(interrupted["identity"]["image"], image_record)

            with mock.patch.object(
                helper, "format_image",
                side_effect=AssertionError("recovery must never repeat mkfs.ext4"),
            ) as format_again:
                recovered = helper.resume_initial_formatting(
                    state_dir, run_id, workspace, image, 64 * 1024 * 1024, 1024
                )
            format_again.assert_not_called()
            self.assertEqual(recovered["state"], "filesystem_formatted")
            self.assertEqual(recovered["identity"]["image"], image_record)
            verified = helper.verify_formatted_image(image, image_record, 1024)
            self.assertEqual(verified["filesystem"], "ext4")
            self.assertEqual(verified["image_bytes"], 64 * 1024 * 1024)
            self.assertEqual(verified["inode_count"], 1024)
            self.assertEqual(verified["reserved_blocks"], 0)
            final_journal = helper.read_journal(state_dir, run_id)
            self.assertEqual(final_journal["state"], "filesystem_formatted")
            self.assertEqual(final_journal["identity"]["image"], image_record)
        finally:
            shutil.rmtree(root)

    def test_invalid_real_ext4_format_intent_fails_closed_without_reformatting(self):
        run_id = f"ext4-format-invalid-live-{os.getpid()}-{os.urandom(4).hex()}"
        root = Path(tempfile.mkdtemp(prefix="ext4-format-invalid-live-"))
        root.chmod(0o700)
        try:
            state_dir, workspace, image, image_record = (
                self._create_real_filesystem_format_intent(root, run_id)
            )
            before = image.stat()
            journal_before = helper.read_journal(state_dir, run_id)
            self.assertEqual(journal_before["state"], "filesystem_format_intent")

            with mock.patch.object(
                helper, "format_image",
                side_effect=AssertionError("fail-closed recovery must not invoke mkfs.ext4"),
            ) as format_again:
                with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                    helper.resume_initial_formatting(
                        state_dir, run_id, workspace, image, 64 * 1024 * 1024, 1024
                    )
            format_again.assert_not_called()
            after = image.stat()
            self.assertEqual(
                (after.st_dev, after.st_ino, after.st_size),
                (before.st_dev, before.st_ino, before.st_size),
            )
            self.assertEqual(
                helper.read_journal(state_dir, run_id), journal_before
            )
            self.assertEqual(image_record["inode"], before.st_ino)
        finally:
            shutil.rmtree(root)


    def _create_real_loop_attach_intent(self, root, run_id):
        state_dir = root / "state"
        workspace_parent = root / "workspaces"
        image_parent = root / "images"
        for directory in (state_dir, workspace_parent, image_parent):
            directory.mkdir(mode=0o700)
        workspace = workspace_parent / run_id
        workspace.mkdir(mode=0o700)
        image = image_parent / f"{run_id}.img"

        helper.create_initial_workspace_journal(
            state_dir, run_id, workspace, image,
            64 * 1024 * 1024, 1024, run_token=os.urandom(32).hex(),
        )
        image_identity = helper.create_sparse_image(image, 64 * 1024 * 1024)
        journal = helper.transition_journal(
            state_dir, run_id, "image_create_intent", "image_created",
            {"image": image_identity},
        )
        journal = helper.transition_journal(
            state_dir, run_id, "image_created", "filesystem_format_intent"
        )
        image_record = journal["identity"]["image"]
        helper.format_image(image, image_record, 1024)
        helper.verify_formatted_image(image, image_record, 1024)
        journal = helper.transition_journal(
            state_dir, run_id, "filesystem_format_intent", "filesystem_formatted"
        )
        journal = helper.transition_journal(
            state_dir, run_id, "filesystem_formatted", "loop_attach_intent"
        )
        self.assertEqual(journal["state"], "loop_attach_intent")
        return state_dir, image, image_record

    def test_recovers_real_loop_attachment_after_process_death_before_journal_write(self):
        run_id = f"ext4-loop-recovery-live-{os.getpid()}-{os.urandom(4).hex()}"
        root = Path(tempfile.mkdtemp(prefix="ext4-loop-recovery-live-"))
        root.chmod(0o700)
        attachment = None
        image_record = None
        state_dir = root / "state"
        image = root / "images" / f"{run_id}.img"
        try:
            state_dir, image, image_record = self._create_real_loop_attach_intent(root, run_id)
            read_fd, write_fd = os.pipe()
            pid = os.fork()
            if pid == 0:
                try:
                    os.close(read_fd)
                    child_attachment = helper.attach_loop_device(
                        image,
                        {
                            "device": image_record["device"],
                            "inode": image_record["inode"],
                            "size": image_record["size"],
                        },
                    )
                    os.write(write_fd, child_attachment.path.encode("ascii"))
                    os._exit(87)
                except BaseException:
                    os._exit(99)

            os.close(write_fd)
            child_loop_path = os.read(read_fd, 256).decode("ascii")
            os.close(read_fd)
            _, status = os.waitpid(pid, 0)
            self.assertTrue(os.WIFEXITED(status))
            self.assertEqual(os.WEXITSTATUS(status), 87)
            self.assertTrue(child_loop_path.startswith("/dev/loop"))
            self.assertEqual(
                helper.read_journal(state_dir, run_id)["state"],
                "loop_attach_intent",
            )

            attachment, recovered = loop_attachment_recovery.recover_loop_attachment_intent(
                state_dir, run_id
            )
            self.assertEqual(recovered["state"], "loop_attached")
            self.assertEqual(recovered["identity"]["loop"], attachment.journal_identity())
            self.assertEqual(recovered["identity"]["loop"]["path"], child_loop_path)

            independently_opened = helper.open_recorded_loop_device(recovered)
            try:
                self.assertEqual(
                    helper.verify_loop_attachment(
                        independently_opened,
                        {
                            "device": image_record["device"],
                            "inode": image_record["inode"],
                            "size": image_record["size"],
                        },
                    ),
                    recovered["identity"]["loop"],
                )
            finally:
                independently_opened.close()
        finally:
            if attachment is not None and attachment.fd is not None:
                helper.detach_loop_device(
                    attachment,
                    {
                        "device": image_record["device"],
                        "inode": image_record["inode"],
                        "size": image_record["size"],
                    },
                )
            elif image.exists() and image_record is not None:
                try:
                    orphan = loop_attachment_recovery.discover_unique_loop_attachment(
                        image,
                        {
                            "device": image_record["device"],
                            "inode": image_record["inode"],
                            "size": image_record["size"],
                        },
                    )
                except (RuntimeError, ValueError, OSError):
                    orphan = None
                if orphan is not None:
                    helper.detach_loop_device(
                        orphan,
                        {
                            "device": image_record["device"],
                            "inode": image_record["inode"],
                            "size": image_record["size"],
                        },
                    )
            shutil.rmtree(root)

    def test_duplicate_real_loop_attachments_block_recovery_without_detaching_either(self):
        run_id = f"ext4-loop-duplicate-live-{os.getpid()}-{os.urandom(4).hex()}"
        root = Path(tempfile.mkdtemp(prefix="ext4-loop-duplicate-live-"))
        root.chmod(0o700)
        attachments = []
        image_record = None
        try:
            state_dir, image, image_record = self._create_real_loop_attach_intent(root, run_id)
            expected_image = {
                "device": image_record["device"],
                "inode": image_record["inode"],
                "size": image_record["size"],
            }
            attachments.append(helper.attach_loop_device(image, expected_image))
            attachments.append(helper.attach_loop_device(image, expected_image))
            before = [helper.verify_loop_attachment(item, expected_image) for item in attachments]
            self.assertNotEqual(before[0]["path"], before[1]["path"])

            with self.assertRaisesRegex(RuntimeError, "exactly one matching loop attachment"):
                loop_attachment_recovery.recover_loop_attachment_intent(state_dir, run_id)

            self.assertEqual(
                helper.read_journal(state_dir, run_id)["state"],
                "loop_attach_intent",
            )
            after = [helper.verify_loop_attachment(item, expected_image) for item in attachments]
            self.assertEqual(after, before)
        finally:
            if image_record is not None:
                expected_image = {
                    "device": image_record["device"],
                    "inode": image_record["inode"],
                    "size": image_record["size"],
                }
                for item in attachments:
                    if item.fd is not None:
                        helper.detach_loop_device(item, expected_image)
            shutil.rmtree(root)



if __name__ == "__main__":
    unittest.main()
