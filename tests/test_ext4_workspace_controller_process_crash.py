"""Durable process-death matrix for the initial ext4 prepare controller.

Journal I/O, locks, sparse-image allocation, and process death are real.
Formatting, loop attachment, mount, and transient systemd creation are
injected side effects; the privileged live test covers real kernel/systemd use.
"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import (
    ext4_workspace_controller as controller,
    ext4_workspace_helper as helper,
    systemd_lease,
)


class FakeAttachment:
    def __init__(self, identity):
        self.identity = identity
        self.closed = False

    def close(self):
        self.closed = True


@unittest.skipUnless(hasattr(os, "fork"), "requires POSIX process semantics")
class Ext4WorkspaceControllerProcessCrashTests(unittest.TestCase):
    def _run_crash_case(self, index, point, expected_state, expected_markers):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state_dir = root / "state"
            workspace_parent = root / "workspaces"
            image_parent = root / "images"
            for directory in (state_dir, workspace_parent, image_parent):
                directory.mkdir(mode=0o700)

            run_id = f"prepare-crash-{os.getpid()}-{index}"
            workspace = workspace_parent / run_id
            image = image_parent / f"{run_id}.img"
            workspace.mkdir(mode=0o700)
            markers = {
                name: root / f"{name}.side-effect"
                for name in ("format", "loop", "mount", "lease")
            }
            exit_code = 70 + index

            pid = os.fork()
            if pid == 0:
                try:
                    real_sparse_image = helper.create_sparse_image
                    real_transition = helper.transition_journal

                    def mark(name):
                        path = markers[name]
                        fd = os.open(
                            path,
                            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                            0o600,
                        )
                        try:
                            os.write(fd, b"durable side-effect marker\n")
                            os.fsync(fd)
                        finally:
                            os.close(fd)
                        parent_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
                        try:
                            os.fsync(parent_fd)
                        finally:
                            os.close(parent_fd)

                    def create_image(path, byte_limit):
                        result = real_sparse_image(path, byte_limit)
                        if point == "after_sparse_image":
                            os._exit(exit_code)
                        return result

                    def transition(*args, **kwargs):
                        result = real_transition(*args, **kwargs)
                        new_state = args[3] if len(args) > 3 else kwargs["new_state"]
                        if point == f"after_{new_state}":
                            os._exit(exit_code)
                        return result

                    def format_image(*args, **kwargs):
                        mark("format")
                        if point == "after_format_side_effect":
                            os._exit(exit_code)

                    def attach_loop(path, image_record, *args, **kwargs):
                        identity = {
                            "path": "/dev/loop7", "major": 7, "minor": 7,
                            "backing_device": image_record["device"],
                            "backing_inode": image_record["inode"],
                            "offset": 0, "size_limit": image_record["size"],
                        }
                        mark("loop")
                        if point == "after_loop_side_effect":
                            os._exit(exit_code)
                        return FakeAttachment(identity)

                    def verify_loop(attachment, image_record):
                        return attachment.identity

                    def mount_and_record(state_path, identifier, image_path, target, attachment):
                        mark("mount")
                        if point == "after_mount_side_effect":
                            os._exit(exit_code)
                        result = helper.record_initial_mount(
                            state_path,
                            identifier,
                            {
                                "mount_id": "222",
                                "mount_namespace_device": 10,
                                "mount_namespace_inode": 20,
                                "target": str(target),
                                "filesystem": "ext4",
                                "source": attachment.identity["path"],
                                "major": attachment.identity["major"],
                                "minor": attachment.identity["minor"],
                            },
                        )
                        if point == "after_mounted":
                            os._exit(exit_code)
                        return result

                    def arm_lease(session, executable, arguments, delay_seconds):
                        journal = session.read()
                        lease = systemd_lease.systemd_lease_identity(
                            run_id, journal["run_token"]
                        )
                        session.transition("mounted", "lease_arm_intent", {"lease": lease})
                        if point == "after_lease_arm_intent":
                            os._exit(exit_code)
                        mark("lease")
                        if point == "after_systemd_pair_side_effect":
                            os._exit(exit_code)
                        session.transition("lease_arm_intent", "lease_armed")
                        if point == "after_lease_armed":
                            os._exit(exit_code)
                        return {"journal": session.read(), "observation": {"verified": True}}

                    with (
                        mock.patch.object(controller, "_preflight_paths"),
                        mock.patch.object(
                            controller, "_validate_watchdog_command_paths",
                            return_value=("/usr/bin/python3", root / "watchdog.py"),
                        ),
                        mock.patch.object(helper, "_require_root"),
                        mock.patch.object(helper, "create_sparse_image", side_effect=create_image),
                        mock.patch.object(helper, "transition_journal", side_effect=transition),
                        mock.patch.object(helper, "format_image", side_effect=format_image),
                        mock.patch.object(helper, "verify_formatted_image"),
                        mock.patch.object(helper, "attach_loop_device", side_effect=attach_loop),
                        mock.patch.object(helper, "verify_loop_attachment", side_effect=verify_loop),
                        mock.patch.object(helper, "mount_image_and_record", side_effect=mount_and_record),
                        mock.patch.object(
                            controller.mount_intent_recovery,
                            "verify_recorded_initial_mount_at",
                            return_value={"state": "mounted", "mount": {"mount_id": "222"}},
                        ),
                        mock.patch.object(systemd_lease, "arm_systemd_lease", side_effect=arm_lease),
                    ):
                        controller.prepare_ext4_workspace(
                            state_dir, run_id, workspace, image,
                            16 * 1024 * 1024, 128,
                            watchdog_executable="/usr/bin/python3",
                            watchdog_script=root / "watchdog.py",
                        )
                except BaseException:
                    os._exit(99)
                os._exit(0)

            _, status = os.waitpid(pid, 0)
            self.assertTrue(os.WIFEXITED(status))
            self.assertEqual(os.WEXITSTATUS(status), exit_code, point)

            journal = helper.read_journal(state_dir, run_id)
            self.assertEqual(journal["state"], expected_state, point)
            for name, should_exist in expected_markers.items():
                self.assertEqual(markers[name].exists(), should_exist, (point, name))
            self.assertEqual(image.exists(), point != "before_image_creation")
            if expected_state in {"image_create_intent"}:
                self.assertIsNone(journal["identity"]["image"]["device"])
            if expected_state in {
                "loop_attach_intent", "filesystem_format_intent",
                "filesystem_formatted", "image_created", "mount_intent",
                "mounted", "lease_arm_intent", "lease_armed",
            }:
                self.assertIsNotNone(journal["identity"]["image"]["device"])
            if expected_state == "loop_attach_intent":
                self.assertIsNone(journal["identity"]["loop"])
            if expected_state in {"loop_attached", "mount_intent", "mounted", "lease_arm_intent", "lease_armed"}:
                self.assertEqual(journal["identity"]["loop"]["path"], "/dev/loop7")
            if expected_state == "mount_intent":
                self.assertEqual(journal["identity"]["mount_history"], [])
                self.assertIsNone(journal["identity"]["current_mount"])
            if expected_state in {"mounted", "lease_arm_intent", "lease_armed"}:
                self.assertEqual(len(journal["identity"]["mount_history"]), 1)
                self.assertEqual(journal["identity"]["current_mount"], 1)
            if expected_state in {"lease_arm_intent", "lease_armed"}:
                self.assertIsNotNone(journal["identity"]["lease"])

    def test_initial_prepare_process_death_matrix_preserves_exact_durable_boundary(self):
        cases = [
            ("after_sparse_image", "image_create_intent", {}),
            ("after_image_created", "image_created", {}),
            ("after_filesystem_format_intent", "filesystem_format_intent", {}),
            ("after_format_side_effect", "filesystem_format_intent", {"format": True}),
            ("after_filesystem_formatted", "filesystem_formatted", {"format": True}),
            ("after_loop_attach_intent", "loop_attach_intent", {"format": True}),
            ("after_loop_side_effect", "loop_attach_intent", {"format": True, "loop": True}),
            ("after_loop_attached", "loop_attached", {"format": True, "loop": True}),
            ("after_mount_intent", "mount_intent", {"format": True, "loop": True}),
            ("after_mount_side_effect", "mount_intent", {"format": True, "loop": True, "mount": True}),
            ("after_mounted", "mounted", {"format": True, "loop": True, "mount": True}),
            ("after_lease_arm_intent", "lease_arm_intent", {"format": True, "loop": True, "mount": True}),
            ("after_systemd_pair_side_effect", "lease_arm_intent", {"format": True, "loop": True, "mount": True, "lease": True}),
            ("after_lease_armed", "lease_armed", {"format": True, "loop": True, "mount": True, "lease": True}),
        ]
        for index, (point, state, markers) in enumerate(cases, start=1):
            with self.subTest(point=point):
                self._run_crash_case(index, point, state, markers)


if __name__ == "__main__":
    unittest.main()
