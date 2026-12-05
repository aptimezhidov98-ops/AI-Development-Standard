"""Unit tests for ext4 workspace lifecycle journal and identity validation."""

import json
import multiprocessing
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import ext4_workspace_helper as helper


def _concurrent_journal_update(state_dir, run_id, key, barrier):
    barrier.wait()
    helper.update_journal(Path(state_dir), run_id, {key: True})


class Ext4WorkspaceJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)

    def tearDown(self):
        self.temp.cleanup()

    def test_journal_is_created_atomically_with_restrictive_permissions(self):
        state = {
            "schema_version": 1,
            "run_token": "a" * 64,
            "state": "image_created",
            "image": {"path": "/var/lib/benchmark/run.img", "device": 8, "inode": 123},
        }
        path = helper.write_journal(self.state_dir, "run-1", state)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.stat().st_uid, os.getuid())
        self.assertEqual(helper.read_journal(self.state_dir, "run-1"), state)
        self.assertFalse(list(self.state_dir.glob("*.tmp")))

    def test_journal_creation_never_replaces_an_existing_record(self):
        original = {
            "schema_version": 1,
            "run_token": "d" * 64,
            "state": "image_created",
        }
        helper.write_journal(self.state_dir, "run-no-clobber", original)
        journal = self.state_dir / "run-no-clobber.json"
        before = journal.read_bytes()

        replacement = {
            "schema_version": 1,
            "run_token": "e" * 64,
            "state": "mounted",
        }
        with self.assertRaises(FileExistsError):
            helper.write_journal(self.state_dir, "run-no-clobber", replacement)

        self.assertEqual(journal.read_bytes(), before)
        self.assertEqual(helper.read_journal(self.state_dir, "run-no-clobber"), original)

    def test_journal_creation_ignores_stale_temporary_file_without_overwriting_it(self):
        token = "1" * 64
        stale = self.state_dir / (".run-stale.json.tmp-" + token[:12])
        stale.write_text("stale crash residue", encoding="utf-8")
        state = {"schema_version": 1, "run_token": token, "state": "image_created"}

        path = helper.write_journal(self.state_dir, "run-stale", state)

        self.assertEqual(helper.read_journal(self.state_dir, "run-stale"), state)
        self.assertEqual(stale.read_text(encoding="utf-8"), "stale crash residue")

    def test_journal_update_ignores_stale_temporary_file_without_overwriting_it(self):
        token = "2" * 64
        initial = {"schema_version": 1, "run_token": token, "state": "image_created"}
        helper.write_journal(self.state_dir, "run-update-stale", initial)
        stale = self.state_dir / (".run-update-stale.json.update-" + token[:12])
        stale.write_text("stale crash residue", encoding="utf-8")

        updated = helper.update_journal(self.state_dir, "run-update-stale", {"state": "filesystem_formatted"})

        self.assertEqual(updated["state"], "filesystem_formatted")
        self.assertEqual(helper.read_journal(self.state_dir, "run-update-stale")["state"], "filesystem_formatted")
        self.assertEqual(stale.read_text(encoding="utf-8"), "stale crash residue")

    @unittest.skipUnless("fork" in multiprocessing.get_all_start_methods(), "requires POSIX fork")
    def test_concurrent_journal_updates_do_not_lose_fields(self):
        initial = {
            "schema_version": 1,
            "run_token": "9" * 64,
            "state": "image_created",
        }
        helper.write_journal(self.state_dir, "run-concurrent", initial)
        context = multiprocessing.get_context("fork")
        workers = 8
        barrier = context.Barrier(workers)
        processes = [
            context.Process(
                target=_concurrent_journal_update,
                args=(str(self.state_dir), "run-concurrent", f"field_{index}", barrier),
            )
            for index in range(workers)
        ]
        for process in processes:
            process.start()
        for process in processes:
            process.join(10)
        for process in processes:
            self.assertFalse(process.is_alive(), "journal update worker did not finish")
            self.assertEqual(process.exitcode, 0)
        final = helper.read_journal(self.state_dir, "run-concurrent")
        for index in range(workers):
            self.assertIs(final.get(f"field_{index}"), True)

    def test_journal_update_cannot_change_run_token_or_schema(self):
        initial = {
            "schema_version": 1,
            "run_token": "f" * 64,
            "state": "image_created",
        }
        helper.write_journal(self.state_dir, "run-immutable", initial)

        with self.assertRaisesRegex(ValueError, "run token is immutable"):
            helper.update_journal(
                self.state_dir, "run-immutable", {"run_token": "0" * 64}
            )
        with self.assertRaisesRegex(ValueError, "schema version is immutable"):
            helper.update_journal(
                self.state_dir, "run-immutable", {"schema_version": 2}
            )

        self.assertEqual(helper.read_journal(self.state_dir, "run-immutable"), initial)

    def test_journal_rejects_parent_traversal_in_state_directory_path(self):
        traversing_path = self.state_dir / ".." / "state"
        state = {"schema_version": 1, "run_token": "c" * 64, "state": "image_created"}

        with self.assertRaisesRegex(ValueError, "parent traversal"):
            helper.write_journal(traversing_path, "run-traversal", state)

    def test_journal_rejects_symlink_state_directory_and_journal_file(self):
        state = {"schema_version": 1, "run_token": "b" * 64, "state": "image_created"}
        link_dir = self.root / "state-link"
        link_dir.symlink_to(self.state_dir, target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            helper.write_journal(link_dir, "run-2", state)

        journal = self.state_dir / "run-2.json"
        journal.symlink_to(self.root / "victim")
        with self.assertRaises((ValueError, OSError)):
            helper.read_journal(self.state_dir, "run-2")

    def test_journal_rejects_corruption_and_unexpected_schema(self):
        path = self.state_dir / "run-3.json"
        path.write_text("{broken", encoding="utf-8")
        path.chmod(0o600)
        with self.assertRaises(ValueError):
            helper.read_journal(self.state_dir, "run-3")

        path.write_text(json.dumps({"schema_version": 99}), encoding="utf-8")
        with self.assertRaises(ValueError):
            helper.read_journal(self.state_dir, "run-3")

    def test_run_id_is_validated_before_path_construction(self):
        for run_id in ("../escape", "/tmp/escape", "", ".", "a/b"):
            with self.subTest(run_id=run_id):
                with self.assertRaises(ValueError):
                    helper.journal_path(self.state_dir, run_id)

    def test_journal_transition_rejects_state_regression(self):
        initial = {
            "schema_version": 1,
            "run_token": "c" * 64,
            "state": "snapshot_verified",
        }
        helper.write_journal(self.state_dir, "run-4", initial)
        with self.assertRaises(ValueError):
            helper.update_journal(self.state_dir, "run-4", {"state": "image_created"})

    def test_journal_transition_rejects_skipping_required_lifecycle_states(self):
        initial = {
            "schema_version": 1,
            "run_token": "d" * 64,
            "state": "image_created",
        }
        helper.write_journal(self.state_dir, "run-skip", initial)

        with self.assertRaisesRegex(ValueError, "invalid lifecycle transition"):
            helper.update_journal(self.state_dir, "run-skip", {"state": "complete"})

        self.assertEqual(helper.read_journal(self.state_dir, "run-skip")["state"], "image_created")

    def test_journal_transition_allows_next_state_and_blocks_terminal_reentry(self):
        initial = {
            "schema_version": 1,
            "run_token": "e" * 64,
            "state": "image_created",
        }
        helper.write_journal(self.state_dir, "run-terminal", initial)

        updated = helper.update_journal(
            self.state_dir, "run-terminal", {"state": "filesystem_formatted"}
        )
        self.assertEqual(updated["state"], "filesystem_formatted")

        helper.update_journal(self.state_dir, "run-terminal", {"state": "blocked"})
        with self.assertRaisesRegex(ValueError, "terminal state"):
            helper.update_journal(self.state_dir, "run-terminal", {"state": "complete"})

    def test_mount_identity_parser_requires_exact_single_mount(self):
        record = {
            "mount_id": "42",
            "target": "/run/benchmark/workspace",
            "filesystem": "ext4",
            "source": "/dev/loop7",
        }
        mountinfo = (
            "42 30 7:7 / /run/benchmark/workspace rw,relatime - ext4 /dev/loop7 rw\n"
            "43 30 7:8 / /run/benchmark/workspace rw,relatime - ext4 /dev/loop8 rw\n"
        )
        with self.assertRaises(ValueError):
            helper.verify_mount_identity(mountinfo, record)

    def test_mount_identity_parser_rejects_wrong_type_source_and_mount_id(self):
        record = {
            "mount_id": "42",
            "target": "/run/benchmark/workspace",
            "filesystem": "ext4",
            "source": "/dev/loop7",
        }
        for line in (
            "41 30 7:7 / /run/benchmark/workspace rw - ext4 /dev/loop7 rw",
            "42 30 7:7 / /run/benchmark/workspace rw - tmpfs tmpfs rw",
            "42 30 7:7 / /run/benchmark/workspace rw - ext4 /dev/loop8 rw",
        ):
            with self.subTest(line=line), self.assertRaises(ValueError):
                helper.verify_mount_identity(line, record)

    def test_image_identity_checks_device_and_inode_not_path_only(self):
        image = self.root / "workspace.img"
        image.write_bytes(b"image")
        identity = helper.image_identity(image)
        self.assertEqual(identity["device"], image.stat().st_dev)
        self.assertEqual(identity["inode"], image.stat().st_ino)
        replacement = self.root / "replacement.img"
        replacement.write_bytes(b"image")
        with self.assertRaises(ValueError):
            helper.verify_image_identity(replacement, identity)

        image.write_bytes(b"truncated")
        with self.assertRaisesRegex(ValueError, "identity changed"):
            helper.verify_image_identity(image, identity)

    def test_shared_lock_is_exclusive_and_released_after_exception(self):
        lock_path = self.state_dir / "run-5.lock"
        with helper.run_lock(lock_path):
            with self.assertRaises(BlockingIOError):
                with helper.run_lock(lock_path, blocking=False):
                    pass
        with helper.run_lock(lock_path, blocking=False):
            pass


    def test_mkfs_uses_the_open_image_inode_not_a_re_resolved_path(self):
        image = self.root / "pinned.img"
        observed = {}

        def inspect_mkfs(command, check, text, capture_output, pass_fds):
            fd = int(command[-1].rsplit("/", 1)[1])
            self.assertIn(fd, pass_fds)
            info = os.fstat(fd)
            path_info = os.stat(command[-1])
            observed["device"] = info.st_dev
            observed["inode"] = info.st_ino
            self.assertEqual((path_info.st_dev, path_info.st_ino), (info.st_dev, info.st_ino))
            self.assertTrue(command[-1].startswith("/proc/self/fd/"))

        # Simulate the privileged entry point while allowing the test-owned
        # temporary parent directory to pass the host ownership guard.
        with mock.patch.object(helper.os, "geteuid", side_effect=[0, os.getuid(), os.getuid()]):
            identity = helper.create_image(image, 16 * 1024 * 1024, runner=inspect_mkfs)

        self.assertEqual(identity["device"], observed["device"])
        self.assertEqual(identity["inode"], observed["inode"])

    def test_image_creation_rejects_parent_traversal(self):
        image_parent = self.root / "nested"
        image_parent.mkdir()
        image = image_parent / ".." / "workspace.img"

        def fake_mkfs(command, check, text, capture_output, pass_fds):
            pass

        with mock.patch.object(helper.os, "geteuid", side_effect=[0, os.getuid(), os.getuid()]):
            with self.assertRaisesRegex(ValueError, "parent traversal"):
                helper.create_image(image, 16 * 1024 * 1024, runner=fake_mkfs)

        self.assertFalse((self.root / "workspace.img").exists())

    def test_image_creation_rejects_symlinked_parent_components(self):
        real_parent = self.root / "real-parent"
        real_parent.mkdir()
        linked_parent = self.root / "linked-parent"
        linked_parent.symlink_to(real_parent, target_is_directory=True)
        image = linked_parent / "workspace.img"

        def fake_mkfs(command, check, text, capture_output, pass_fds):
            pass

        with mock.patch.object(helper.os, "geteuid", side_effect=[0, os.getuid()]):
            with self.assertRaisesRegex(ValueError, "parent directory"):
                helper.create_image(image, 16 * 1024 * 1024, runner=fake_mkfs)

        self.assertFalse((real_parent / "workspace.img").exists())

    def test_image_creation_detects_parent_directory_replacement(self):
        parent = self.root / "workspace-parent"
        parent.mkdir()
        moved_parent = self.root / "workspace-parent-original"
        image = parent / "workspace.img"

        def replace_parent(command, check, text, capture_output, pass_fds):
            os.rename(parent, moved_parent)
            parent.mkdir(mode=0o700)

        with mock.patch.object(helper.os, "geteuid", side_effect=[0, os.getuid(), os.getuid()]):
            with self.assertRaisesRegex(ValueError, "parent directory changed"):
                helper.create_image(image, 16 * 1024 * 1024, runner=replace_parent)

        self.assertFalse(image.exists(), "replacement parent must not receive the image")
        self.assertFalse((moved_parent / "workspace.img").exists(), "partial image in pinned parent must be cleaned")

    def test_image_creation_fsyncs_parent_directory_after_publishing_image(self):
        image = self.root / "durable.img"
        fsynced_directories = []
        real_fsync = os.fsync

        def track_fsync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                fsynced_directories.append((os.fstat(fd).st_dev, os.fstat(fd).st_ino))
            return real_fsync(fd)

        def fake_mkfs(command, check, text, capture_output, pass_fds):
            fd = int(command[-1].rsplit("/", 1)[1])
            self.assertIn(fd, pass_fds)

        with mock.patch.object(helper.os, "geteuid", side_effect=[0, os.getuid(), os.getuid()]):
            with mock.patch.object(helper.os, "fsync", side_effect=track_fsync):
                helper.create_image(image, 16 * 1024 * 1024, runner=fake_mkfs)

        parent = image.parent.stat()
        self.assertIn(
            (parent.st_dev, parent.st_ino),
            fsynced_directories,
            "publishing a new backing-image directory entry must be followed by parent-directory fsync",
        )

    def test_image_creation_removes_only_its_partial_image_when_formatting_fails(self):
        image = self.root / "partial.img"

        def fail_mkfs(command, check, text, capture_output, pass_fds):
            raise RuntimeError("mkfs failed")

        with mock.patch.object(helper.os, "geteuid", side_effect=[0, os.getuid()]):
            with self.assertRaisesRegex(RuntimeError, "mkfs failed"):
                helper.create_image(image, 16 * 1024 * 1024, runner=fail_mkfs)

        self.assertFalse(image.exists(), "failed formatting must not leave an orphaned partial image")


if __name__ == "__main__":
    unittest.main()

    def test_mount_image_captures_kernel_assigned_mount_identity(self):
        image = self.root / "workspace.img"
        image.write_bytes(b"image")
        target = self.root / "workspace"
        target.mkdir()
        mountinfo = f"42 30 7:7 / {target} rw,relatime - ext4 /dev/loop7 rw\\n"
        real_read_text = Path.read_text

        def read_text(path, *args, **kwargs):
            if str(path) == "/proc/self/mountinfo":
                return mountinfo
            return real_read_text(path, *args, **kwargs)

        record = {"image": {"device": 1, "inode": 2, "size": 5}, "mount": {"target": str(target)}}
        with mock.patch.object(helper.os, "geteuid", return_value=0):
            with mock.patch.object(helper, "verify_image_identity"):
                with mock.patch.object(helper, "_run") as run:
                    with mock.patch.object(Path, "read_text", new=read_text):
                        identity = helper.mount_image(image, target, record)

        self.assertEqual(identity, {
            "mount_id": "42",
            "target": str(target),
            "filesystem": "ext4",
            "source": "/dev/loop7",
        })
        run.assert_called_once()

