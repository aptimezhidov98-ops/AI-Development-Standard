"""Unit tests for the dedicated ext4 workspace prepare controller."""
from contextlib import contextmanager
from pathlib import Path
import unittest
from unittest import mock

from scripts import ext4_workspace_controller as controller


class FakeAttachment:
    def __init__(self):
        self.closed = False

    def journal_identity(self):
        return {"path": "/dev/loop7", "major": 7, "minor": 7,
                "backing_device": 8, "backing_inode": 99,
                "offset": 0, "size_limit": 64 * 1024 * 1024}

    def close(self):
        self.closed = True


class ControllerHarness:
    def __init__(self):
        self.state = None
        self.identity = {
            "workspace": {
                "path": "/workspaces/run-one", "parent_device": 8,
                "parent_inode": 10, "target_device": 8, "target_inode": 11,
            },
            "image": None, "loop": None, "lease": None,
            "mount_history": [], "current_mount": None,
        }
        self.revision = 0
        self.calls = []
        self.attachment = FakeAttachment()
        self.fail_at = None
        self.lease_call = None

    def journal(self):
        return {
            "schema_version": 8, "state": self.state, "run_id": "run-one",
            "run_token": "a" * 64, "revision": self.revision,
            "identity": dict(self.identity),
        }

    def create_journal(self, *args, **kwargs):
        self.calls.append("journal")
        self.state = "image_create_intent"
        return self.journal()

    def transition(self, state_dir, run_id, old, new, updates=None):
        self.calls.append(new)
        if self.state != old:
            raise AssertionError(f"expected {old}, found {self.state}")
        self.state = new
        self.revision += 1
        if updates:
            self.identity.update(updates)
        if self.fail_at == new:
            raise RuntimeError("injected transition failure")
        return self.journal()

    def create_image(self, *args):
        self.calls.append("create_image")
        if self.fail_at == "create_image":
            raise RuntimeError("injected image failure")
        return {"device": 8, "inode": 99, "size": 64 * 1024 * 1024}

    def resume_image(self, *args):
        self.calls.append("resume_image")
        if self.state != "image_create_intent":
            raise AssertionError(f"expected image_create_intent, found {self.state}")
        if self.fail_at == "resume_image":
            raise ValueError("preserving ambiguous artifact")
        self.state = "image_created"
        self.identity["image"] = {
            "device": 8, "inode": 99, "size": 64 * 1024 * 1024,
        }
        return self.journal()


    def recover_loop(self, *args):
        self.calls.append("recover_loop")
        if self.fail_at == "recover_loop":
            raise RuntimeError("ambiguous loop attachment")
        self.state = "loop_attached"
        self.identity["loop"] = self.attachment.journal_identity()
        return self.attachment, self.journal()

    def recover_mount(self, *args, **kwargs):
        self.calls.append("recover_mount")
        if self.fail_at == "recover_mount":
            raise ValueError("mount namespace recovery is ambiguous")
        self.state = "mounted"
        self.revision += 1
        self.identity["mount_history"] = [{
            "generation": 1, "mount_id": "44",
        }]
        self.identity["current_mount"] = 1
        return {
            "state": "mounted",
            "mount_generation": 1,
            "journal": self.journal(),
        }

    def reconcile_lease(self, session, executable, arguments, delay_seconds=3600):
        self.calls.append("reconcile_lease")
        if self.fail_at == "reconcile_lease":
            raise ValueError("lease pair is ambiguous")
        self.state = "lease_armed"
        self.revision += 1
        return {"journal": self.journal(), "observation": self.lease_observation()}

    def inspect_lease(self, *args, **kwargs):
        self.calls.append("inspect_lease")
        return self.lease_observation()

    @staticmethod
    def lease_observation(timer_state="active", service_state="inactive"):
        return {
            "timer": {"active_state": timer_state},
            "service": {"active_state": service_state},
            "pending_jobs": [],
        }

    def resume_format(self, *args):
        self.calls.append("resume_format")
        if self.state != "filesystem_format_intent":
            raise AssertionError(f"expected filesystem_format_intent, found {self.state}")
        if self.fail_at == "resume_format":
            raise ValueError("preserving unverifiable formatted image")
        self.state = "filesystem_formatted"
        return self.journal()

    def format_image(self, *args):
        self.calls.append("format_image")
        if self.fail_at == "format_image":
            raise RuntimeError("injected format failure")

    def verify_image(self, *args):
        self.calls.append("verify_image")

    def attach_loop(self, *args):
        self.calls.append("attach_loop")
        return self.attachment

    def verify_loop(self, *args):
        self.calls.append("verify_loop")
        if self.fail_at == "verify_loop":
            raise RuntimeError("injected loop verification failure")
        return self.attachment.journal_identity()

    def publish_namespace_witness(self, state_dir, run_id):
        self.calls.append("namespace_witness")
        if self.fail_at == "namespace_witness":
            raise ValueError("namespace witness publication failed")
        journal = self.journal()
        return {
            "protocol_version": 1,
            "run_id": run_id,
            "run_token": journal["run_token"],
            "journal_revision": journal["revision"] + 1,
            "namespace_device": 0,
            "namespace_inode": 4026531840,
            "workspace_identity": journal["identity"]["workspace"],
            "image_identity": journal["identity"]["image"],
            "loop_identity": journal["identity"]["loop"],
        }
    def mount(self, *args):
        self.calls.append("mount")
        self.state = "mounted"
        return self.journal()

    @contextmanager
    def ownership_lock(self, *args):
        yield 123

    @contextmanager
    def session(self, *args):
        yield self

    def read(self):
        return self.journal()

    def verify_mount(self, *args, **kwargs):
        self.calls.append("verify_mount")
        if self.fail_at == "verify_mount":
            raise ValueError("recorded mount verification failed")
        return {"state": self.state, "mount": {"mount_id": "44"}}

    def arm_lease(self, session, executable, arguments, delay_seconds):
        self.calls.append("arm_lease")
        self.lease_call = (executable, tuple(arguments), delay_seconds)
        self.state = "lease_armed"
        self.identity["lease"] = {"timer_unit": "timer", "service_unit": "service"}
        result = {"journal": self.journal(), "observation": {"verified": True}}
        return result

    def read_journal(self, *args):
        if self.state is None:
            raise FileNotFoundError("initial journal does not exist")
        return self.journal()


class Ext4WorkspaceControllerTests(unittest.TestCase):
    def setUp(self):
        self.h = ControllerHarness()
        self.patches = [
            mock.patch.object(controller, "_preflight_paths"),
            mock.patch.object(controller.helper, "create_initial_workspace_journal", side_effect=self.h.create_journal),
            mock.patch.object(controller.helper, "create_sparse_image", side_effect=self.h.create_image),
            mock.patch.object(controller.helper, "resume_initial_image_creation", side_effect=self.h.resume_image),
            mock.patch.object(controller.helper, "resume_initial_formatting", side_effect=self.h.resume_format),
            mock.patch.object(controller.loop_attachment_recovery, "recover_loop_attachment_intent", side_effect=self.h.recover_loop),
            mock.patch.object(controller.mount_namespace_witness, "prepare_mount_namespace_witness", side_effect=self.h.publish_namespace_witness),
            mock.patch.object(controller.helper, "transition_journal", side_effect=self.h.transition),
            mock.patch.object(controller.helper, "format_image", side_effect=self.h.format_image),
            mock.patch.object(controller.helper, "verify_formatted_image", side_effect=self.h.verify_image),
            mock.patch.object(controller.helper, "attach_loop_device", side_effect=self.h.attach_loop),
            mock.patch.object(controller.helper, "verify_loop_attachment", side_effect=self.h.verify_loop),
            mock.patch.object(controller.helper, "mount_image_and_record", side_effect=self.h.mount),
            mock.patch.object(controller.helper, "lifecycle_session", side_effect=self.h.session),
            mock.patch.object(controller.helper, "workspace_ownership_lock", side_effect=self.h.ownership_lock),
            mock.patch.object(controller.helper, "read_journal", side_effect=self.h.read_journal),
            mock.patch.object(
                controller.mount_intent_recovery,
                "reconcile_initial_mount_intent",
                side_effect=self.h.recover_mount,
            ),
            mock.patch.object(
                controller.mount_intent_recovery,
                "verify_recorded_initial_mount_at",
                side_effect=self.h.verify_mount,
            ),
            mock.patch.object(controller.systemd_lease, "arm_systemd_lease", side_effect=self.h.arm_lease),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def prepare(self):
        return controller.prepare_ext4_workspace(
            Path("/state"), "run-one", Path("/workspaces/run-one"),
            Path("/images/run-one.img"), 64 * 1024 * 1024, 1024,
            watchdog_executable="/usr/bin/python3",
            watchdog_script=Path(controller.__file__).with_name("watchdog_expiry.py"),
        )

    def test_completes_prepare_in_intent_first_order_without_launching_agent(self):
        result = self.prepare()
        self.assertEqual(result["state"], "lease_armed")
        self.assertIs(result["created_by_this_call"], True)
        self.assertEqual(
            self.h.calls,
            ["journal", "create_image", "image_created", "filesystem_format_intent",
             "format_image", "verify_image", "filesystem_formatted",
             "loop_attach_intent", "attach_loop", "verify_loop", "loop_attached",
             "namespace_witness", "mount_intent", "mount", "verify_mount", "arm_lease"],
        )
        self.assertTrue(self.h.attachment.closed)
        self.assertEqual(self.h.lease_call, (
            "/usr/bin/python3",
            (str(Path(controller.__file__).with_name("watchdog_expiry.py").resolve()), "--state-dir", "/state"),
            3600,
        ))
        self.assertNotIn("launch_agent", self.h.calls)

    def test_concurrent_initial_journal_winner_is_reported_as_reused_prepare(self):
        def concurrent_creator(*args, **kwargs):
            self.h.create_journal(*args, **kwargs)
            raise FileExistsError("another prepare invocation created the journal")

        with mock.patch.object(
            controller.helper,
            "create_initial_workspace_journal",
            side_effect=concurrent_creator,
        ):
            result = self.prepare()

        self.assertEqual(result["state"], "lease_armed")
        self.assertIs(result["created_by_this_call"], False)
        self.assertIn("resume_image", self.h.calls)
        self.assertNotIn("create_image", self.h.calls)

    def test_mount_intent_uses_exact_namespace_recovery_before_arming_lease(self):
        self.h.state = "mount_intent"
        self.h.identity["image"] = {"device": 8, "inode": 99, "size": 64 * 1024 * 1024}
        self.h.identity["loop"] = self.h.attachment.journal_identity()
        result = self.prepare()

        self.assertEqual(result["state"], "lease_armed")
        self.assertEqual(self.h.calls, ["recover_mount", "verify_mount", "arm_lease"])
        self.assertEqual(self.h.identity["current_mount"], 1)
        self.assertNotIn("format_image", self.h.calls)
        self.assertNotIn("mount", self.h.calls)

    def test_mount_recovery_failure_never_arms_watchdog(self):
        self.h.state = "mount_intent"
        self.h.identity["image"] = {"device": 8, "inode": 99, "size": 64 * 1024 * 1024}
        self.h.identity["loop"] = self.h.attachment.journal_identity()
        self.h.fail_at = "recover_mount"
        with self.assertRaisesRegex(ValueError, "mount namespace recovery is ambiguous"):
            self.prepare()
        self.assertEqual(self.h.calls, ["recover_mount"])
        self.assertNotIn("arm_lease", self.h.calls)

    def test_recorded_mount_verification_failure_never_arms_watchdog(self):
        self.h.state = "mounted"
        self.h.identity["image"] = {"device": 8, "inode": 99, "size": 64 * 1024 * 1024}
        self.h.identity["loop"] = self.h.attachment.journal_identity()
        self.h.fail_at = "verify_mount"
        with self.assertRaisesRegex(ValueError, "recorded mount verification failed"):
            self.prepare()
        self.assertEqual(self.h.calls, ["verify_mount"])
        self.assertNotIn("arm_lease", self.h.calls)
        self.assertNotIn("reconcile_lease", self.h.calls)

    def test_existing_mounted_state_arms_lease_without_repeating_mount(self):
        self.h.state = "mounted"
        self.h.identity["image"] = {"device": 8, "inode": 99, "size": 64 * 1024 * 1024}
        self.h.identity["loop"] = self.h.attachment.journal_identity()
        result = self.prepare()
        self.assertEqual(result["state"], "lease_armed")
        self.assertEqual(self.h.calls, ["verify_mount", "arm_lease"])
        self.assertNotIn("mount", self.h.calls)
        self.assertNotIn("attach_loop", self.h.calls)

    def test_existing_lease_arm_intent_reconciles_the_recorded_pair(self):
        self.h.state = "lease_arm_intent"
        self.h.identity["lease"] = {"timer_unit": "timer", "service_unit": "service"}
        with (
            mock.patch.object(
                controller.systemd_lease, "systemd_lease_identity",
                return_value=self.h.identity["lease"],
            ),
            mock.patch.object(
                controller.systemd_lease, "reconcile_systemd_lease_arm",
                side_effect=self.h.reconcile_lease,
            ),
        ):
            result = self.prepare()
        self.assertEqual(result["state"], "lease_armed")
        self.assertEqual(self.h.calls, ["verify_mount", "reconcile_lease"])
        self.assertNotIn("arm_lease", self.h.calls)
        self.assertNotIn("mount", self.h.calls)

    def test_existing_lease_armed_state_is_read_only_inspected(self):
        self.h.state = "lease_armed"
        self.h.identity["lease"] = {"timer_unit": "timer", "service_unit": "service"}
        before = self.h.journal()
        with (
            mock.patch.object(
                controller.systemd_lease, "systemd_lease_identity",
                return_value=self.h.identity["lease"],
            ),
            mock.patch.object(
                controller.systemd_lease, "_watchdog_command",
                return_value=("/usr/bin/python3", ["python3", "watchdog"]),
            ),
            mock.patch.object(
                controller.systemd_lease, "inspect_systemd_lease",
                side_effect=self.h.inspect_lease,
            ),
        ):
            result = self.prepare()
        self.assertEqual(result["state"], "lease_armed")
        self.assertIs(result["created_by_this_call"], False)
        self.assertEqual(self.h.calls, ["verify_mount", "inspect_lease"])
        self.assertEqual(self.h.journal(), before)
        self.assertNotIn("arm_lease", self.h.calls)
        self.assertNotIn("reconcile_lease", self.h.calls)

    def test_existing_lease_armed_state_rejects_inactive_timer_without_mutation(self):
        self.h.state = "lease_armed"
        self.h.identity["lease"] = {"timer_unit": "timer", "service_unit": "service"}
        before = self.h.journal()
        with (
            mock.patch.object(
                controller.systemd_lease, "systemd_lease_identity",
                return_value=self.h.identity["lease"],
            ),
            mock.patch.object(
                controller.systemd_lease, "_watchdog_command",
                return_value=("/usr/bin/python3", ["python3", "watchdog"]),
            ),
            mock.patch.object(
                controller.systemd_lease, "inspect_systemd_lease",
                return_value=self.h.lease_observation(timer_state="inactive"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "not in the exact armed state"):
                self.prepare()
        self.assertEqual(self.h.journal(), before)
        self.assertNotIn("arm_lease", self.h.calls)

    def test_namespace_witness_failure_stops_before_mount_intent_or_mount(self):
        self.h.fail_at = "namespace_witness"
        with self.assertRaisesRegex(ValueError, "namespace witness publication failed"):
            self.prepare()
        self.assertEqual(self.h.state, "loop_attached")
        self.assertIn("namespace_witness", self.h.calls)
        self.assertNotIn("mount_intent", self.h.calls)
        self.assertNotIn("mount", self.h.calls)
        self.assertNotIn("arm_lease", self.h.calls)
        self.assertTrue(self.h.attachment.closed)

    def test_ambiguous_initial_image_surfaces_read_only_report_and_preserves_failure(self):
        self.h.state = "image_create_intent"
        self.h.fail_at = "resume_image"
        report = {
            "status": "unrecorded_artifact_requires_operator_review",
            "safe_to_retry_creation": False,
            "artifact": {"kind": "regular_file", "inode": 123},
        }
        with mock.patch.object(
            controller.initial_image_orphan_inspection,
            "inspect_unrecorded_initial_image",
            return_value=report,
        ) as inspect:
            with self.assertRaisesRegex(ValueError, "preserving ambiguous artifact") as caught:
                self.prepare()

        self.assertIs(caught.exception.orphan_inspection, report)
        inspect.assert_called_once_with(
            Path("/state"), "run-one", Path("/workspaces/run-one"),
            Path("/images/run-one.img"), 64 * 1024 * 1024, 1024,
        )
        self.assertEqual(self.h.calls, ["resume_image"])
        self.assertEqual(self.h.state, "image_create_intent")
        self.assertIsNone(self.h.identity["image"])

    def test_inspection_failure_does_not_mask_original_resume_error(self):
        self.h.state = "image_create_intent"
        self.h.fail_at = "resume_image"
        with mock.patch.object(
            controller.initial_image_orphan_inspection,
            "inspect_unrecorded_initial_image",
            side_effect=RuntimeError("diagnostic unavailable"),
        ):
            with self.assertRaisesRegex(ValueError, "preserving ambiguous artifact"):
                self.prepare()
        self.assertEqual(self.h.calls, ["resume_image"])
        self.assertEqual(self.h.state, "image_create_intent")
        self.assertIsNone(self.h.identity["image"])

    def test_existing_initial_intent_resumes_before_formatting(self):
        self.h.state = "image_create_intent"
        result = self.prepare()
        self.assertEqual(result["state"], "lease_armed")
        self.assertEqual(self.h.calls[:3], ["resume_image", "filesystem_format_intent", "format_image"])
        self.assertNotIn("journal", self.h.calls)
        self.assertNotIn("create_image", self.h.calls)
        self.assertEqual(self.h.identity["image"]["inode"], 99)

    def test_ambiguous_existing_image_fails_closed_before_format_or_mount(self):
        self.h.state = "image_create_intent"
        self.h.fail_at = "resume_image"
        with self.assertRaisesRegex(ValueError, "preserving ambiguous artifact"):
            self.prepare()
        self.assertEqual(self.h.state, "image_create_intent")
        self.assertEqual(self.h.calls, ["resume_image"])
        self.assertNotIn("format_image", self.h.calls)
        self.assertNotIn("mount", self.h.calls)
        self.assertNotIn("arm_lease", self.h.calls)


    def test_existing_filesystem_formatted_state_resumes_at_loop_attach(self):
        self.h.state = "filesystem_formatted"
        self.h.identity["image"] = {
            "device": 8, "inode": 99, "size": 64 * 1024 * 1024,
        }

        result = self.prepare()

        self.assertEqual(result["state"], "lease_armed")
        self.assertEqual(self.h.calls[:4], [
            "loop_attach_intent", "attach_loop", "verify_loop", "loop_attached",
        ])
        self.assertNotIn("resume_format", self.h.calls)
        self.assertNotIn("format_image", self.h.calls)
        self.assertNotIn("verify_image", self.h.calls)
        self.assertNotIn("filesystem_format_intent", self.h.calls)
        self.assertTrue(self.h.attachment.closed)

    def test_existing_format_intent_verifies_without_reformatting(self):
        self.h.state = "filesystem_format_intent"
        self.h.identity["image"] = {
            "device": 8, "inode": 99, "size": 64 * 1024 * 1024,
        }
        result = self.prepare()
        self.assertEqual(result["state"], "lease_armed")
        self.assertEqual(self.h.calls[:3], ["resume_format", "loop_attach_intent", "attach_loop"])
        self.assertNotIn("format_image", self.h.calls)
        self.assertNotIn("verify_image", self.h.calls)
        self.assertEqual(self.h.state, "lease_armed")

    def test_unverifiable_format_intent_fails_closed_before_loop_attach(self):
        self.h.state = "filesystem_format_intent"
        self.h.identity["image"] = {
            "device": 8, "inode": 99, "size": 64 * 1024 * 1024,
        }
        self.h.fail_at = "resume_format"
        with self.assertRaisesRegex(ValueError, "preserving unverifiable"):
            self.prepare()
        self.assertEqual(self.h.state, "filesystem_format_intent")
        self.assertEqual(self.h.calls, ["resume_format"])
        self.assertNotIn("format_image", self.h.calls)
        self.assertNotIn("attach_loop", self.h.calls)
        self.assertNotIn("mount", self.h.calls)

    def test_existing_loop_attach_intent_recovers_exact_attachment_without_allocating_another(self):
        self.h.state = "loop_attach_intent"
        self.h.identity["image"] = {
            "device": 8, "inode": 99, "size": 64 * 1024 * 1024,
        }
        result = self.prepare()
        self.assertEqual(result["state"], "lease_armed")
        self.assertEqual(self.h.calls[:5], ["recover_loop", "verify_loop", "namespace_witness", "mount_intent", "mount"])
        self.assertNotIn("attach_loop", self.h.calls)
        self.assertNotIn("loop_attach_intent", self.h.calls)
        self.assertTrue(self.h.attachment.closed)

    def test_existing_loop_attached_state_revalidates_instead_of_allocating_again(self):
        self.h.state = "loop_attached"
        self.h.identity["image"] = {
            "device": 8, "inode": 99, "size": 64 * 1024 * 1024,
        }
        self.h.identity["loop"] = self.h.attachment.journal_identity()
        result = self.prepare()
        self.assertEqual(result["state"], "lease_armed")
        self.assertEqual(self.h.calls[:5], ["recover_loop", "verify_loop", "namespace_witness", "mount_intent", "mount"])
        self.assertNotIn("attach_loop", self.h.calls)
        self.assertTrue(self.h.attachment.closed)

    def test_ambiguous_loop_attach_intent_fails_closed_without_mount_or_new_attachment(self):
        self.h.state = "loop_attach_intent"
        self.h.identity["image"] = {
            "device": 8, "inode": 99, "size": 64 * 1024 * 1024,
        }
        self.h.fail_at = "recover_loop"
        with self.assertRaisesRegex(RuntimeError, "ambiguous loop attachment"):
            self.prepare()
        self.assertEqual(self.h.calls, ["recover_loop"])
        self.assertNotIn("attach_loop", self.h.calls)
        self.assertNotIn("mount", self.h.calls)
        self.assertNotIn("arm_lease", self.h.calls)

    def test_invalid_watchdog_path_is_rejected_before_journal_or_storage_side_effects(self):
        with self.assertRaisesRegex(ValueError, "single-token path"):
            controller.prepare_ext4_workspace(
                Path("/state"), "run-one", Path("/workspaces/run-one"),
                Path("/images/run-one.img"), 64 * 1024 * 1024, 1024,
                watchdog_executable="/usr/bin/python3",
                watchdog_script=Path("/scripts/watchdog expiry.py"),
            )
        self.assertEqual(self.h.calls, [])

    def test_format_failure_leaves_durable_format_intent_and_never_mounts(self):
        self.h.fail_at = "format_image"
        with self.assertRaisesRegex(RuntimeError, "format failure"):
            self.prepare()
        self.assertEqual(self.h.state, "filesystem_format_intent")
        self.assertNotIn("mount", self.h.calls)
        self.assertNotIn("arm_lease", self.h.calls)

    def test_loop_verification_failure_leaves_attach_intent_and_never_mounts(self):
        self.h.fail_at = "verify_loop"
        with self.assertRaisesRegex(RuntimeError, "verification failure"):
            self.prepare()
        self.assertEqual(self.h.state, "loop_attach_intent")
        self.assertTrue(self.h.attachment.closed)
        self.assertNotIn("mount", self.h.calls)
        self.assertNotIn("arm_lease", self.h.calls)


    def test_prepare_hands_watchdog_recovery_to_explicit_non_ready_result(self):
        self.h.state = "watchdog_expiry_intent"
        self.h.identity["lease"] = controller.systemd_lease.systemd_lease_identity(
            "run-one", "a" * 64
        )
        self.h.identity["current_mount"] = 1
        recovery = {
            "state": "recovery_required",
            "recovery_required": True,
            "workspace_ready": False,
        }
        script = Path(controller.__file__).with_name("watchdog_expiry.py").resolve()
        with mock.patch.object(
            controller, "recover_interrupted_watchdog_expiry",
            return_value=recovery,
        ) as recover:
            with self.assertRaises(controller.WorkspaceRecoveryRequired) as raised:
                self.prepare()
        self.assertEqual(raised.exception.result, recovery)
        recover.assert_called_once_with(
            Path("/state"), "run-one",
            watchdog_executable="/usr/bin/python3",
            watchdog_script=script,
        )
        self.assertEqual(self.h.calls, [])

    def test_prepare_defers_without_claiming_ready_when_watchdog_service_is_active(self):
        self.h.state = "watchdog_expiry_intent"
        self.h.identity["lease"] = controller.systemd_lease.systemd_lease_identity(
            "run-one", "a" * 64
        )
        self.h.identity["current_mount"] = 1
        deferred = {
            "state": "watchdog_expiry_intent",
            "deferred": True,
            "service_active": True,
            "workspace_ready": False,
            "recovery_required": False,
        }
        with mock.patch.object(
            controller, "recover_interrupted_watchdog_expiry",
            return_value=deferred,
        ):
            with self.assertRaises(controller.WorkspaceRecoveryDeferred) as raised:
                self.prepare()
        self.assertEqual(raised.exception.result, deferred)
        self.assertEqual(self.h.calls, [])


    def test_prepare_retries_interrupted_recovery_inspection_without_remounting(self):
        self.h.state = "recovery_inspection_intent"
        inspection = {
            "state": "recovery_inspected",
            "remount_authorized": False,
        }
        with mock.patch.object(
            controller.recovery_inspection,
            "inspect_recovery_workspace",
            return_value=inspection,
        ) as inspect:
            with self.assertRaises(controller.WorkspaceRecoveryRequired) as raised:
                self.prepare()
        self.assertEqual(raised.exception.result["state"], "recovery_inspected")
        self.assertTrue(raised.exception.result["recovery_required"])
        self.assertFalse(raised.exception.result["workspace_ready"])
        self.assertFalse(raised.exception.result["remount_authorized"])
        inspect.assert_called_once_with(Path("/state"), "run-one")
        self.assertEqual(self.h.calls, [])

    def test_prepare_does_not_repeat_completed_inspection_or_claim_workspace_ready(self):
        self.h.state = "recovery_inspected"
        with mock.patch.object(
            controller.recovery_inspection, "inspect_recovery_workspace"
        ) as inspect:
            with self.assertRaises(controller.WorkspaceRecoveryRequired) as raised:
                self.prepare()
        self.assertEqual(raised.exception.result["state"], "recovery_inspected")
        self.assertTrue(raised.exception.result["recovery_required"])
        self.assertFalse(raised.exception.result["workspace_ready"])
        self.assertFalse(raised.exception.result["remount_authorized"])
        inspect.assert_not_called()
        self.assertEqual(self.h.calls, [])



class WatchdogRecoveryControllerEntryTests(unittest.TestCase):
    def _lock_contexts(self, events, session):
        @contextmanager
        def ownership_lock(state_dir):
            events.append("ownership-enter")
            yield 41
            events.append("ownership-exit")

        @contextmanager
        def lifecycle_session(state_dir, requested_run_id):
            events.append("session-enter")
            yield session
            events.append("session-exit")

        return ownership_lock, lifecycle_session

    @contextmanager
    def _command_patches(self, run_id, token, script, executable, argv):
        with (
            mock.patch.object(
                controller, "_validate_watchdog_command_paths",
                return_value=(executable, script),
            ),
            mock.patch.object(
                controller.systemd_lease, "_watchdog_command",
                return_value=(executable, argv),
            ),
        ):
            yield

    def test_recovery_inspects_after_releasing_lifecycle_and_ownership_locks(self):
        events = []
        session = mock.Mock()
        run_id = "run-one"
        token = "a" * 64
        session.read.return_value = {"schema_version": 8, "run_token": token}
        script = Path("/opt/watchdog_expiry.py")
        executable = "/usr/bin/python3"
        argv = [
            executable, str(script), "--state-dir", "/state",
            "--run-id", run_id, "--run-token", token,
        ]
        ownership_lock, lifecycle_session = self._lock_contexts(events, session)
        inspection = {
            "state": "recovery_inspected",
            "remount_authorized": False,
        }

        def inspect_after_release(state_dir, requested_run_id, **kwargs):
            events.append("inspection")
            return inspection

        with (
            mock.patch.object(controller.helper, "workspace_ownership_lock", side_effect=ownership_lock),
            mock.patch.object(controller.helper, "lifecycle_session", side_effect=lifecycle_session),
            self._command_patches(run_id, token, script, executable, argv),
            mock.patch.object(
                controller.watchdog_recovery, "reconcile_interrupted_watchdog_expiry",
                return_value={"state": "recovery_required", "recovery_required": True},
            ) as reconcile,
            mock.patch.object(
                controller.recovery_inspection, "inspect_recovery_workspace",
                side_effect=inspect_after_release,
            ) as inspect,
        ):
            result = controller.recover_interrupted_watchdog_expiry(
                Path("/state"), run_id
            )

        self.assertEqual(events, [
            "ownership-enter", "session-enter", "session-exit",
            "ownership-exit", "inspection",
        ])
        self.assertEqual(result["state"], "recovery_inspected")
        self.assertTrue(result["recovery_required"])
        self.assertFalse(result["workspace_ready"])
        self.assertFalse(result["remount_authorized"])
        reconcile.assert_called_once_with(
            session,
            cgroup_root=Path("/sys/fs/cgroup"),
            expected_executable=executable,
            expected_argv=argv,
        )
        inspect.assert_called_once_with(
            Path("/state"), run_id, cgroup_root=Path("/sys/fs/cgroup")
        )

    def test_active_watchdog_service_defers_without_running_recovery_inspection(self):
        events = []
        session = mock.Mock()
        run_id = "run-one"
        token = "a" * 64
        session.read.return_value = {"schema_version": 8, "run_token": token}
        script = Path("/opt/watchdog_expiry.py")
        executable = "/usr/bin/python3"
        argv = [
            executable, str(script), "--state-dir", "/state",
            "--run-id", run_id, "--run-token", token,
        ]
        ownership_lock, lifecycle_session = self._lock_contexts(events, session)
        deferred = {
            "state": "watchdog_expiry_intent",
            "deferred": True,
            "service_active": True,
            "workspace_ready": False,
            "recovery_required": False,
        }

        with (
            mock.patch.object(controller.helper, "workspace_ownership_lock", side_effect=ownership_lock),
            mock.patch.object(controller.helper, "lifecycle_session", side_effect=lifecycle_session),
            self._command_patches(run_id, token, script, executable, argv),
            mock.patch.object(
                controller.watchdog_recovery, "reconcile_interrupted_watchdog_expiry",
                return_value=deferred,
            ),
            mock.patch.object(
                controller.recovery_inspection, "inspect_recovery_workspace"
            ) as inspect,
        ):
            result = controller.recover_interrupted_watchdog_expiry(
                Path("/state"), run_id
            )

        self.assertEqual(result, deferred)
        self.assertEqual(events, [
            "ownership-enter", "session-enter", "session-exit", "ownership-exit",
        ])
        inspect.assert_not_called()

    def test_schema_v7_recovery_stays_recovery_required_without_v8_inspection(self):
        events = []
        session = mock.Mock()
        run_id = "run-one"
        token = "a" * 64
        session.read.return_value = {"schema_version": 7, "run_token": token}
        script = Path("/opt/watchdog_expiry.py")
        executable = "/usr/bin/python3"
        argv = [
            executable, str(script), "--state-dir", "/state",
            "--run-id", run_id, "--run-token", token,
        ]
        ownership_lock, lifecycle_session = self._lock_contexts(events, session)
        recovery_required = {
            "state": "recovery_required",
            "recovery_required": True,
            "workspace_ready": False,
            "remount_authorized": False,
            "inspection_skipped": "schema_v8_required",
        }

        with (
            mock.patch.object(controller.helper, "workspace_ownership_lock", side_effect=ownership_lock),
            mock.patch.object(controller.helper, "lifecycle_session", side_effect=lifecycle_session),
            self._command_patches(run_id, token, script, executable, argv),
            mock.patch.object(
                controller.watchdog_recovery, "reconcile_interrupted_watchdog_expiry",
                return_value=recovery_required,
            ),
            mock.patch.object(
                controller.recovery_inspection, "inspect_recovery_workspace"
            ) as inspect,
        ):
            result = controller.recover_interrupted_watchdog_expiry(
                Path("/state"), run_id
            )

        self.assertEqual(result, recovery_required)
        inspect.assert_not_called()


class ExplicitWorkspaceRecoveryEntryTests(unittest.TestCase):
    def setUp(self):
        self.state_dir = Path("/state")
        self.run_id = "run-one"
        self.journal = {
            "schema_version": 8,
            "run_id": self.run_id,
            "state": "recovery_inspected",
        }
        self.completed = {
            "run_id": self.run_id,
            "state": "complete",
            "recovery_complete": True,
            "workspace_ready": False,
            "quota_enabled": False,
        }

    def test_explicit_recovery_resumes_inspected_journal_without_watchdog_replay(self):
        with (
            mock.patch.object(
                controller.helper, "read_journal", return_value=self.journal
            ),
            mock.patch.object(
                controller.recovery_orchestrator, "recover_workspace_to_completion"
            ) as orchestrator,
            mock.patch.object(
                controller, "recover_interrupted_watchdog_expiry"
            ) as watchdog,
        ):
            orchestrator.return_value = self.completed
            result = controller.recover_ext4_workspace(
                self.state_dir, self.run_id
            )

        self.assertEqual(result, self.completed)
        watchdog.assert_not_called()
        orchestrator.assert_called_once_with(
            self.state_dir, self.run_id
        )

    def test_explicit_recovery_reconciles_watchdog_before_dispatching_actors(self):
        self.journal["state"] = "watchdog_lease_stop_intent"
        events = []
        watchdog_result = {
            "state": "recovery_inspected",
            "recovery_required": True,
            "workspace_ready": False,
            "remount_authorized": False,
        }

        def watchdog_recovery(*args, **kwargs):
            events.append("watchdog")
            return watchdog_result

        def orchestrate(*args, **kwargs):
            events.append("orchestrator")
            return self.completed

        with (
            mock.patch.object(
                controller.helper, "read_journal",
                side_effect=[self.journal, {
                    "schema_version": 8, "run_id": self.run_id,
                    "state": "recovery_inspected",
                }],
            ),
            mock.patch.object(
                controller, "recover_interrupted_watchdog_expiry",
                side_effect=watchdog_recovery,
            ) as watchdog,
            mock.patch.object(
                controller.recovery_orchestrator, "recover_workspace_to_completion"
            ) as orchestrator,
        ):
            orchestrator.side_effect = orchestrate
            result = controller.recover_ext4_workspace(
                self.state_dir, self.run_id,
                watchdog_executable="/usr/bin/python3",
                watchdog_script=Path("/opt/watchdog_expiry.py"),
                cgroup_root=Path("/sys/fs/cgroup/custom"),
            )

        self.assertEqual(result, self.completed)
        self.assertEqual(events, ["watchdog", "orchestrator"])
        watchdog.assert_called_once_with(
            self.state_dir,
            self.run_id,
            watchdog_executable="/usr/bin/python3",
            watchdog_script=Path("/opt/watchdog_expiry.py"),
            cgroup_root=Path("/sys/fs/cgroup/custom"),
        )
        orchestrator.assert_called_once_with(
            self.state_dir, self.run_id
        )

    def test_active_watchdog_defers_and_never_starts_destructive_recovery(self):
        self.journal["state"] = "watchdog_expiry_intent"
        deferred = {
            "state": "watchdog_expiry_intent",
            "deferred": True,
            "service_active": True,
            "workspace_ready": False,
        }
        with (
            mock.patch.object(
                controller.helper, "read_journal", return_value=self.journal
            ),
            mock.patch.object(
                controller, "recover_interrupted_watchdog_expiry",
                return_value=deferred,
            ),
            mock.patch.object(
                controller.recovery_orchestrator, "recover_workspace_to_completion"
            ) as orchestrator,
        ):
            with self.assertRaises(controller.WorkspaceRecoveryDeferred) as raised:
                controller.recover_ext4_workspace(self.state_dir, self.run_id)

        self.assertEqual(raised.exception.result, deferred)
        orchestrator.assert_not_called()

    def test_legacy_watchdog_recovery_remains_operator_review_only(self):
        self.journal.update(schema_version=7, state="watchdog_lease_stop_intent")
        blocked = {
            "state": "recovery_required",
            "recovery_required": True,
            "workspace_ready": False,
            "inspection_skipped": "schema_v8_required",
        }
        with (
            mock.patch.object(
                controller.helper, "read_journal", return_value=self.journal
            ),
            mock.patch.object(
                controller, "recover_interrupted_watchdog_expiry",
                return_value=blocked,
            ),
            mock.patch.object(
                controller.recovery_orchestrator, "recover_workspace_to_completion"
            ) as orchestrator,
        ):
            with self.assertRaises(controller.WorkspaceRecoveryRequired) as raised:
                controller.recover_ext4_workspace(self.state_dir, self.run_id)

        self.assertEqual(raised.exception.result, blocked)
        orchestrator.assert_not_called()

    def test_non_recovery_journal_is_rejected_without_dispatch(self):
        self.journal["state"] = "mounted"
        with (
            mock.patch.object(
                controller.helper, "read_journal", return_value=self.journal
            ),
            mock.patch.object(
                controller.recovery_orchestrator, "recover_workspace_to_completion"
            ) as orchestrator,
        ):
            with self.assertRaisesRegex(ValueError, "not a recovery boundary"):
                controller.recover_ext4_workspace(self.state_dir, self.run_id)

        orchestrator.assert_not_called()



if __name__ == "__main__":
    unittest.main()
