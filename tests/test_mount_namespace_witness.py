"""Tests for durable schema-v8 initial mount namespace witnesses."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import ext4_workspace_helper as helper
from scripts import mount_namespace_witness as witness


class MountNamespaceWitnessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(mode=0o700)
        self.image = self.root / "workspace.img"
        self.run_id = "mount-witness-run"
        self.token = "a" * 64
        self.limit = 16 * 1024 * 1024
        helper.create_initial_workspace_journal(
            self.state_dir, self.run_id, self.workspace, self.image,
            self.limit, 128, run_token=self.token,
        )
        with self.image.open("wb") as stream:
            stream.truncate(self.limit)
        image = helper.image_identity(self.image)
        self.loop = {
            "path": "/dev/loop17",
            "major": 7,
            "minor": 17,
            "backing_device": image["device"],
            "backing_inode": image["inode"],
            "offset": 0,
            "size_limit": self.limit,
        }
        with helper.lifecycle_session(self.state_dir, self.run_id) as session:
            session.transition(
                "image_create_intent", "image_created",
                {"image": {"device": image["device"], "inode": image["inode"], "size": image["size"]}},
            )
            session.transition("image_created", "filesystem_format_intent")
            session.transition("filesystem_format_intent", "filesystem_formatted")
            session.transition("filesystem_formatted", "loop_attach_intent")
            session.transition("loop_attach_intent", "loop_attached", {"loop": self.loop})
        self.namespace = {"device": 7, "inode": 17001}

    def open_state(self):
        return os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)

    def test_publish_is_durable_and_bound_to_next_journal_revision(self):
        fd = self.open_state()
        try:
            journal = helper.read_journal(self.state_dir, self.run_id)
            record = witness.publish_witness_at(fd, journal, self.namespace)
            self.assertEqual(record["journal_revision"], journal["revision"] + 1)
            self.assertEqual(record["namespace_device"], self.namespace["device"])
            self.assertEqual(record["namespace_inode"], self.namespace["inode"])
            self.assertEqual(
                witness.read_witness_at(fd, journal, self.namespace), record
            )
            self.assertEqual(
                (self.state_dir / witness.witness_name(self.run_id)).stat().st_mode & 0o777,
                0o600,
            )
        finally:
            os.close(fd)

    def test_existing_witness_is_immutable_and_idempotent(self):
        fd = self.open_state()
        try:
            journal = helper.read_journal(self.state_dir, self.run_id)
            first = witness.publish_witness_at(fd, journal, self.namespace)
            with mock.patch.object(witness, "_create_unique_temp", side_effect=AssertionError("must not rewrite")):
                second = witness.publish_witness_at(fd, journal, self.namespace)
            self.assertEqual(first, second)
        finally:
            os.close(fd)

    def test_namespace_or_journal_identity_mismatch_fails_closed(self):
        fd = self.open_state()
        try:
            journal = helper.read_journal(self.state_dir, self.run_id)
            witness.publish_witness_at(fd, journal, self.namespace)
            with self.assertRaisesRegex(ValueError, "differs"):
                witness.read_witness_at(fd, journal, {"device": 7, "inode": 17002})
            changed = dict(journal)
            changed["revision"] += 1
            with self.assertRaisesRegex(ValueError, "differs"):
                witness.read_witness_at(fd, changed, self.namespace)
        finally:
            os.close(fd)

    def test_exact_key_schema_rejects_extra_fields_and_boolean_integer(self):
        fd = self.open_state()
        try:
            journal = helper.read_journal(self.state_dir, self.run_id)
            witness.publish_witness_at(fd, journal, self.namespace)
            path = self.state_dir / witness.witness_name(self.run_id)
            record = json.loads(path.read_text(encoding="utf-8"))
            record["unexpected"] = True
            path.write_text(json.dumps(record), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "exact-key"):
                witness.read_witness_at(fd, journal, self.namespace)
            record.pop("unexpected")
            record["journal_revision"] = True
            path.write_text(json.dumps(record), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "invalid integer"):
                witness.read_witness_at(fd, journal, self.namespace)
        finally:
            os.close(fd)

    def test_failed_file_write_or_fsync_never_publishes_final_name(self):
        fd = self.open_state()
        try:
            journal = helper.read_journal(self.state_dir, self.run_id)
            name = witness.witness_name(self.run_id)
            with self.assertRaisesRegex(OSError, "injected write"):
                witness.publish_witness_at(
                    fd, journal, self.namespace,
                    write_fn=lambda *_: (_ for _ in ()).throw(OSError("injected write")),
                )
            self.assertFalse((self.state_dir / name).exists())
            with self.assertRaisesRegex(OSError, "injected fsync"):
                witness.publish_witness_at(
                    fd, journal, self.namespace,
                    fsync_fn=lambda *_: (_ for _ in ()).throw(OSError("injected fsync")),
                )
            self.assertFalse((self.state_dir / name).exists())
        finally:
            os.close(fd)

    def test_directory_fsync_failure_leaves_exact_witness_for_safe_retry(self):
        fd = self.open_state()
        try:
            journal = helper.read_journal(self.state_dir, self.run_id)
            calls = 0

            def fail_directory_sync(target_fd):
                nonlocal calls
                if os.path.isdir(f"/proc/self/fd/{target_fd}"):
                    calls += 1
                    if calls == 1:
                        raise OSError("injected directory fsync")
                os.fsync(target_fd)

            with self.assertRaisesRegex(OSError, "directory fsync"):
                witness.publish_witness_at(
                    fd, journal, self.namespace, fsync_fn=fail_directory_sync
                )
            record = witness.publish_witness_at(fd, journal, self.namespace)
            self.assertEqual(record["journal_revision"], journal["revision"] + 1)
        finally:
            os.close(fd)

    def test_prepare_entrypoint_obeys_existing_journal_boundary(self):
        namespace_path = self.root / "namespace-handle"
        namespace_path.write_text("test", encoding="utf-8")
        record = witness.prepare_mount_namespace_witness(
            self.state_dir, self.run_id, namespace_path=namespace_path
        )
        self.assertEqual(record["journal_revision"], helper.read_journal(
            self.state_dir, self.run_id
        )["revision"] + 1)
        self.assertEqual(helper.read_journal(self.state_dir, self.run_id)["state"], "loop_attached")

    def test_existing_mount_intent_without_witness_is_never_repaired(self):
        with helper.lifecycle_session(self.state_dir, self.run_id) as session:
            session.transition("loop_attached", "mount_intent")
        namespace_path = self.root / "namespace-handle"
        namespace_path.write_text("test", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "operator review"):
            witness.prepare_mount_namespace_witness(
                self.state_dir, self.run_id, namespace_path=namespace_path
            )
        self.assertFalse((self.state_dir / witness.witness_name(self.run_id)).exists())

    def test_witness_remains_valid_after_matching_mount_intent_transition(self):
        fd = self.open_state()
        try:
            journal = helper.read_journal(self.state_dir, self.run_id)
            witness.publish_witness_at(fd, journal, self.namespace)
            with helper.lifecycle_session(self.state_dir, self.run_id) as session:
                session.transition("loop_attached", "mount_intent")
            intent = helper.read_journal(self.state_dir, self.run_id)
            self.assertEqual(intent["revision"], journal["revision"] + 1)
            self.assertIsNotNone(witness.read_witness_at(fd, intent, self.namespace))
        finally:
            os.close(fd)


if __name__ == "__main__":
    unittest.main()
