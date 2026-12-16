"""Security-boundary tests for the one-shot privileged workspace helper."""

import json
from contextlib import contextmanager
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scripts import workspace_helper as helper
from scripts import workspace_helper_protocol as protocol


class WorkspaceHelperIdentityTests(unittest.TestCase):
    def setUp(self):
        self.user = SimpleNamespace(pw_uid=1001, pw_gid=1002, pw_name="runner")
        self.group = SimpleNamespace(gr_gid=2000, gr_mem=["runner"])

    def lookup_user(self, uid):
        if uid != self.user.pw_uid:
            raise KeyError(uid)
        return self.user

    def lookup_group(self, name):
        if name != helper.RUNNER_GROUP:
            raise KeyError(name)
        return self.group

    def test_resolve_invoker_accepts_only_sudo_identity_in_authorized_group(self):
        result = helper.resolve_invoker(
            {"SUDO_UID": "1001", "SUDO_GID": "1002"},
            user_lookup=self.lookup_user,
            group_lookup=self.lookup_group,
        )
        self.assertEqual(result["uid"], 1001)
        self.assertEqual(result["gid"], 1002)
        self.assertEqual(result["username"], "runner")

    def test_resolve_invoker_rejects_missing_or_malformed_sudo_identity(self):
        for environ in (
            {},
            {"SUDO_UID": "1001"},
            {"SUDO_UID": "not-a-number", "SUDO_GID": "1002"},
            {"SUDO_UID": "1001", "SUDO_GID": "-1"},
            {"SUDO_UID": "1001", "SUDO_GID": "1002x"},
        ):
            with self.subTest(environ=environ), self.assertRaises(ValueError):
                helper.resolve_invoker(
                    environ,
                    user_lookup=self.lookup_user,
                    group_lookup=self.lookup_group,
                )

    def test_resolve_invoker_rejects_primary_group_mismatch(self):
        with self.assertRaises(ValueError):
            helper.resolve_invoker(
                {"SUDO_UID": "1001", "SUDO_GID": "2000"},
                user_lookup=self.lookup_user,
                group_lookup=self.lookup_group,
            )

    def test_resolve_invoker_rejects_user_outside_dedicated_runner_group(self):
        self.group.gr_mem = ["someone-else"]
        with self.assertRaises(ValueError):
            helper.resolve_invoker(
                {"SUDO_UID": "1001", "SUDO_GID": "1002"},
                user_lookup=self.lookup_user,
                group_lookup=self.lookup_group,
            )


class WorkspaceHelperPathTests(unittest.TestCase):
    def test_storage_paths_are_derived_only_from_validated_run_id(self):
        root = Path("/var/lib/test-workspace-helper")
        paths = helper.derive_storage_paths("run-42.test_1", storage_root=root)
        self.assertEqual(paths["state_dir"], root / "state")
        self.assertEqual(paths["image"], root / "images" / "run-42.test_1.img")
        self.assertEqual(paths["workspace"], root / "workspaces" / "run-42.test_1")
        self.assertEqual(paths["public_status"], root / "public" / "run-42.test_1.json")

    def test_storage_path_derivation_rejects_path_traversal_and_noncanonical_roots(self):
        for run_id in ("../escape", "/absolute", "a/b", "a b", ".hidden", "-leading"):
            with self.subTest(run_id=run_id), self.assertRaises(ValueError):
                helper.derive_storage_paths(run_id, storage_root=Path("/var/lib/test"))
        with self.assertRaises(ValueError):
            helper.derive_storage_paths("run-1", storage_root=Path("relative-root"))


class WorkspaceHelperMountpointTests(unittest.TestCase):
    def make_paths(self, root):
        parent = root / "workspaces"
        parent.mkdir(mode=0o711)
        parent.chmod(0o711)
        return {
            "workspace_dir": parent,
            "workspace": parent / "run-1",
        }

    def test_mountpoint_is_created_rooted_and_private_relative_to_parent_fd(self):
        with tempfile.TemporaryDirectory() as temporary:
            paths = self.make_paths(Path(temporary))
            helper._ensure_workspace_mountpoint(paths, owner_uid=os.getuid())
            info = paths["workspace"].lstat()
            self.assertTrue(paths["workspace"].is_dir())
            self.assertEqual(info.st_uid, os.getuid())
            self.assertEqual(info.st_mode & 0o777, 0o700)

    def test_mountpoint_creation_rejects_symlink_substitution(self):
        with tempfile.TemporaryDirectory() as temporary:
            paths = self.make_paths(Path(temporary))
            target = Path(temporary) / "target"
            target.mkdir(mode=0o700)
            paths["workspace"].symlink_to(target, target_is_directory=True)
            with self.assertRaises(ValueError):
                helper._ensure_workspace_mountpoint(paths, owner_uid=os.getuid())
            self.assertTrue(target.is_dir())

    def test_mountpoint_creation_rejects_existing_directory_with_broad_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            paths = self.make_paths(Path(temporary))
            paths["workspace"].mkdir(mode=0o755)
            paths["workspace"].chmod(0o755)
            with self.assertRaises(ValueError):
                helper._ensure_workspace_mountpoint(paths, owner_uid=os.getuid())

    def test_prepare_retries_a_ready_workspace_through_read_only_inspection(self):
        paths = helper.derive_storage_paths("run-1")
        modules = SimpleNamespace(
            workspace_helper=SimpleNamespace(
                read_journal=lambda *args: {"state": "lease_armed"}
            ),
            controller=SimpleNamespace(
                prepare_ext4_workspace=lambda **kwargs: self.fail(
                    "a ready workspace must not be prepared a second time"
                )
            ),
        )
        expected = {"ready": True, "state": "lease_armed", "prepare_reused": True}
        with (
            mock.patch.object(helper, "derive_storage_paths", return_value=paths),
            mock.patch.object(helper, "_verify_storage_layout"),
            mock.patch.object(helper, "_inspect_operation", return_value=expected),
            mock.patch.object(
                helper, "_ensure_workspace_mountpoint",
                side_effect=AssertionError("ready retry must not recreate its mountpoint"),
            ),
        ):
            result = helper._prepare_operation(
                {
                    "run_id": "run-1",
                    "workspace_image_bytes": 64 * 1024 * 1024,
                    "workspace_inode_limit": 1024,
                },
                {"uid": 1001, "gid": 1002, "username": "runner"},
                modules,
            )
        self.assertEqual(result, expected)

    def test_prepare_marks_a_new_workspace_as_not_reused(self):
        paths = helper.derive_storage_paths("run-1")
        journal = {"state": "lease_armed", "run_id": "run-1"}
        mount = {
            "mount_id": "42", "filesystem": "ext4", "source": "/dev/loop7",
            "major": 7, "minor": 7,
            "mount_namespace_device": 4, "mount_namespace_inode": 99,
        }
        lease = {
            "timer": {"active_state": "active"},
            "service": {"active_state": "inactive"},
            "pending_jobs": [],
        }
        controller_result = {
            "state": "lease_armed",
            "journal": journal,
            "mount_observation": mount,
            "created_by_this_call": True,
        }
        session = SimpleNamespace(read=lambda: journal)

        @contextmanager
        def lifecycle_session(state_dir, run_id):
            yield session

        modules = SimpleNamespace(
            diagnostic_stage=None,
            workspace_helper=SimpleNamespace(
                read_journal=mock.Mock(side_effect=FileNotFoundError),
                lifecycle_session=lifecycle_session,
            ),
            controller=SimpleNamespace(
                prepare_ext4_workspace=mock.Mock(return_value=controller_result)
            ),
        )
        public_status = {"ready": True, "workspace": {}}
        with (
            mock.patch.object(helper, "derive_storage_paths", return_value=paths),
            mock.patch.object(helper, "_verify_storage_layout"),
            mock.patch.object(helper, "_ensure_workspace_mountpoint"),
            mock.patch.object(helper, "_observe_ready_run", return_value=(mount, lease)),
            mock.patch.object(
                helper, "_set_workspace_root_owner",
                return_value={"mount_root_device": 1793, "mount_root_inode": 99},
            ),
            mock.patch.object(helper, "redact_status", return_value=public_status),
            mock.patch.object(helper, "_write_public_status"),
        ):
            result = helper._prepare_operation(
                {
                    "run_id": "run-1",
                    "workspace_image_bytes": 64 * 1024 * 1024,
                    "workspace_inode_limit": 1024,
                },
                {"uid": 1001, "gid": 1002, "username": "runner"},
                modules,
            )

        self.assertIs(result["prepare_reused"], False)

    def test_prepare_marks_a_controller_resume_as_reused_without_reownership(self):
        paths = helper.derive_storage_paths("run-1")
        controller_result = {
            "state": "lease_armed",
            "created_by_this_call": False,
        }
        inspected = {"ready": True, "state": "lease_armed", "workspace": {"path": str(paths["workspace"])}}
        modules = SimpleNamespace(
            diagnostic_stage=None,
            workspace_helper=SimpleNamespace(
                read_journal=mock.Mock(side_effect=FileNotFoundError),
            ),
            controller=SimpleNamespace(
                prepare_ext4_workspace=mock.Mock(return_value=controller_result)
            ),
        )
        with (
            mock.patch.object(helper, "derive_storage_paths", return_value=paths),
            mock.patch.object(helper, "_verify_storage_layout"),
            mock.patch.object(helper, "_ensure_workspace_mountpoint"),
            mock.patch.object(helper, "_inspect_operation", return_value=inspected),
            mock.patch.object(
                helper, "_set_workspace_root_owner",
                side_effect=AssertionError("a reused workspace must not be re-owned"),
            ),
            mock.patch.object(
                helper, "_write_public_status",
                side_effect=AssertionError("a reused workspace must not republish prepare status"),
            ),
        ):
            result = helper._prepare_operation(
                {
                    "run_id": "run-1",
                    "workspace_image_bytes": 64 * 1024 * 1024,
                    "workspace_inode_limit": 1024,
                },
                {"uid": 1001, "gid": 1002, "username": "runner"},
                modules,
            )

        self.assertIs(result["prepare_reused"], True)


class WorkspaceHelperTrustedInstallTests(unittest.TestCase):
    def make_install_tree(self, root):
        prefix = root / "usr"
        entrypoint = prefix / "libexec" / "ai-development-standard" / "workspace_helper.py"
        library = prefix / "lib" / "ai-development-standard" / "scripts"
        entrypoint.parent.mkdir(parents=True)
        library.mkdir(parents=True)
        entrypoint.write_text("# trusted entry point\n", encoding="utf-8")
        entrypoint.chmod(0o755)
        (library / "__init__.py").write_text('"""trusted package"""\n', encoding="utf-8")
        (library / "workspace_helper_protocol.py").write_text(
            "# trusted module\n", encoding="utf-8"
        )
        return prefix, entrypoint, library

    def test_trusted_install_accepts_rooted_nonwritable_install_tree(self):
        with tempfile.TemporaryDirectory() as temporary:
            prefix, entrypoint, library = self.make_install_tree(Path(temporary))
            helper.verify_trusted_install(
                entrypoint=entrypoint,
                library_root=library,
                trusted_prefix=prefix,
                owner_uid=os.getuid(),
            )


    def test_trusted_install_rejects_namespace_package_without_root_owned_marker(self):
        with tempfile.TemporaryDirectory() as temporary:
            prefix, entrypoint, library = self.make_install_tree(Path(temporary))
            (library / "__init__.py").unlink()
            with self.assertRaises(ValueError):
                helper.verify_trusted_install(
                    entrypoint=entrypoint,
                    library_root=library,
                    trusted_prefix=prefix,
                    owner_uid=os.getuid(),
                )

    def test_trusted_install_rejects_symlinked_entrypoint(self):
        with tempfile.TemporaryDirectory() as temporary:
            prefix, entrypoint, library = self.make_install_tree(Path(temporary))
            target = entrypoint.with_name("real-helper.py")
            entrypoint.rename(target)
            entrypoint.symlink_to(target)
            with self.assertRaises(ValueError):
                helper.verify_trusted_install(
                    entrypoint=entrypoint,
                    library_root=library,
                    trusted_prefix=prefix,
                    owner_uid=os.getuid(),
                )

    def test_trusted_install_rejects_group_or_world_writable_module(self):
        with tempfile.TemporaryDirectory() as temporary:
            prefix, entrypoint, library = self.make_install_tree(Path(temporary))
            module = library / "workspace_helper_protocol.py"
            module.chmod(0o666)
            with self.assertRaises(ValueError):
                helper.verify_trusted_install(
                    entrypoint=entrypoint,
                    library_root=library,
                    trusted_prefix=prefix,
                    owner_uid=os.getuid(),
                )



class WorkspaceHelperLockTests(unittest.TestCase):
    def test_read_only_inspection_holds_lifecycle_lock_across_live_observation(self):
        paths = helper.derive_storage_paths("run-1")
        journal = {
            "schema_version": 8,
            "run_id": "run-1",
            "revision": 4,
            "state": "lease_armed",
            "identity": {
                "workspace": {
                    "path": str(paths["workspace"]),
                    "parent_device": 8,
                    "parent_inode": 10,
                    "target_device": 8,
                    "target_inode": 11,
                },
                "current_mount": 1,
            },
        }
        mount = {
            "mount_id": "42",
            "filesystem": "ext4",
            "source": "/dev/loop7",
            "major": 7,
            "minor": 7,
            "mount_namespace_device": 4,
            "mount_namespace_inode": 99,
        }
        lease = {
            "timer": {"active_state": "active"},
            "service": {"active_state": "inactive"},
            "pending_jobs": [],
        }
        events = []
        session = SimpleNamespace(
            read=lambda: (events.append("read") or journal),
        )

        @contextmanager
        def lifecycle_session(state_dir, run_id):
            events.append(("lock_acquired", state_dir, run_id))
            try:
                yield session
            finally:
                events.append("lock_released")

        modules = SimpleNamespace(
            workspace_helper=SimpleNamespace(
                lifecycle_session=lifecycle_session,
                read_journal=lambda *args: self.fail("inspection must read through the locked session"),
            )
        )
        with (
            mock.patch.object(helper, "_verify_storage_layout"),
            mock.patch.object(helper, "_observe_ready_run", return_value=(mount, lease)),
            mock.patch.object(helper, "_write_public_status", side_effect=AssertionError("inspect must be read-only")),
        ):
            status = helper._inspect_operation(
                {"run_id": "run-1"}, {"uid": 1001, "gid": 1002, "username": "runner"}, modules
            )

        self.assertTrue(status["ready"])
        self.assertEqual(events[0], ("lock_acquired", paths["state_dir"], "run-1"))
        self.assertEqual(events[-1], "lock_released")
        self.assertEqual(events.count("read"), 2)


class WorkspaceHelperFinalizerIntentTests(unittest.TestCase):
    def _modules(self, journal):
        session = SimpleNamespace(read=mock.Mock(return_value=journal))

        @contextmanager
        def lifecycle_session(state_dir, run_id):
            self.assertEqual(run_id, "run-1")
            yield session

        record = {
            "scope_unit": "agent-finalizer-run-1-" + "a" * 64 + ".scope",
            "state": "launch_intent",
        }
        modules = SimpleNamespace(
            diagnostic_stage=None,
            workspace_helper=SimpleNamespace(lifecycle_session=lifecycle_session),
            finalizer_process_scope=SimpleNamespace(
                assert_finalizer_scope_available=mock.Mock(return_value={"available": True})
            ),
            finalizer_launch_intent=SimpleNamespace(
                create_finalizer_launch_intent=mock.Mock(return_value=record)
            ),
        )
        return modules, session, record

    def test_finalizer_intent_requires_ready_journal_and_returns_only_derived_scope(self):
        journal = {
            "schema_version": 8,
            "run_id": "run-1",
            "run_token": "a" * 64,
            "state": "lease_armed",
            "identity": {},
        }
        modules, session, record = self._modules(journal)
        paths = {"state_dir": Path("/var/lib/ai-development-standard/state")}
        with (
            mock.patch.object(helper, "derive_storage_paths", return_value=paths),
            mock.patch.object(helper, "_verify_storage_layout"),
            mock.patch.object(helper, "_observe_ready_run", return_value=({}, {})),
        ):
            result = helper._finalizer_intent_operation(
                {"run_id": "run-1", "launcher_pid": 1234},
                {"uid": 1001, "gid": 1002, "username": "runner"},
                modules,
            )
        self.assertEqual(result, {
            "finalizer_scope_unit": record["scope_unit"],
            "finalizer_intent_state": "launch_intent",
        })
        modules.finalizer_process_scope.assert_finalizer_scope_available.assert_called_once_with(
            "run-1", "a" * 64
        )
        modules.finalizer_launch_intent.create_finalizer_launch_intent.assert_called_once_with(
            paths["state_dir"], "run-1", "a" * 64, 1234, 1001, owner_uid=0
        )
        self.assertEqual(session.read.call_count, 3)
        self.assertNotIn("run_token", json.dumps(result))

    def test_finalizer_intent_rejects_non_ready_or_legacy_journal_before_scope_work(self):
        journal = {
            "schema_version": 8,
            "run_id": "run-1",
            "run_token": "a" * 64,
            "state": "watchdog_unmount_intent",
            "identity": {},
        }
        modules, _, _ = self._modules(journal)
        paths = {"state_dir": Path("/var/lib/ai-development-standard/state")}
        with (
            mock.patch.object(helper, "derive_storage_paths", return_value=paths),
            mock.patch.object(helper, "_verify_storage_layout"),
        ):
            with self.assertRaisesRegex(ValueError, "ready schema-v8"):
                helper._finalizer_intent_operation(
                    {"run_id": "run-1", "launcher_pid": 1234},
                    {"uid": 1001, "gid": 1002, "username": "runner"},
                    modules,
                )
        modules.finalizer_process_scope.assert_finalizer_scope_available.assert_not_called()
        modules.finalizer_launch_intent.create_finalizer_launch_intent.assert_not_called()


class WorkspaceHelperDispatchTests(unittest.TestCase):
    def inspect_request(self):
        return {
            "protocol_version": 1,
            "operation": "inspect",
            "run_id": "run-1",
        }

    def test_malformed_or_extended_requests_never_reach_an_operation_handler(self):
        calls = []
        handler = lambda request, invoker: calls.append((request, invoker))
        payloads = [
            b'{"protocol_version":1,"operation":"inspect","run_id":"run-1","shell":"id"}',
            b'{"protocol_version":1,"operation":"inspect","run_id":"run-1","image_path":"/etc/shadow"}',
            b'{"protocol_version":1,"operation":"inspect","run_id":"run-1","cleanup_target":"/"}',
            b'{"protocol_version":1,"operation":"inspect","run_id":"run-1"}{}',
        ]
        for payload in payloads:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                helper.dispatch_request(
                    payload,
                    protocol_module=protocol,
                    invoker={"uid": 1001, "gid": 1002, "username": "runner"},
                    prepare_handler=handler,
                    inspect_handler=handler,
                )
        self.assertEqual(calls, [])

    def test_dispatch_calls_only_the_handler_for_the_validated_operation(self):
        calls = []
        def inspect_handler(request, invoker):
            calls.append((request["operation"], request["run_id"], invoker["uid"]))
            return {"state": "lease_armed"}

        result = helper.dispatch_request(
            json.dumps(self.inspect_request()).encode("utf-8"),
            protocol_module=protocol,
            invoker={"uid": 1001, "gid": 1002, "username": "runner"},
            prepare_handler=lambda request, invoker: self.fail("prepare handler must not run"),
            inspect_handler=inspect_handler,
        )
        self.assertEqual(calls, [("inspect", "run-1", 1001)])
        self.assertEqual(result["status"], {"state": "lease_armed"})

    def test_dispatch_calls_only_the_finalizer_intent_handler(self):
        calls = []
        request = {
            "protocol_version": 1,
            "operation": "finalizer_intent",
            "run_id": "run-1",
            "launcher_pid": 1234,
        }

        def finalizer_handler(item, invoker):
            calls.append((item["operation"], item["launcher_pid"], invoker["uid"]))
            return {
                "finalizer_scope_unit": "agent-finalizer-run-1-" + "a" * 64 + ".scope",
                "finalizer_intent_state": "launch_intent",
            }

        result = helper.dispatch_request(
            json.dumps(request).encode("utf-8"),
            protocol_module=protocol,
            invoker={"uid": 1001, "gid": 1002, "username": "runner"},
            prepare_handler=lambda item, invoker: self.fail("prepare handler must not run"),
            inspect_handler=lambda item, invoker: self.fail("inspect handler must not run"),
            finalizer_intent_handler=finalizer_handler,
        )
        self.assertEqual(calls, [("finalizer_intent", 1234, 1001)])
        self.assertEqual(result["status"]["finalizer_intent_state"], "launch_intent")

    def test_finalizer_public_status_requires_matching_scope_and_intent_state(self):
        valid = {
            "finalizer_scope_unit": "agent-finalizer-run-1-" + "a" * 64 + ".scope",
            "finalizer_intent_state": "launch_intent",
        }
        self.assertEqual(helper._validate_public_status(valid), valid)
        for invalid in (
            dict(valid, finalizer_scope_unit="unrelated.scope"),
            dict(valid, finalizer_intent_state="started"),
            {"finalizer_intent_state": "launch_intent"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                helper._validate_public_status(invalid)

    def test_dispatch_calls_only_the_normal_finalize_handler(self):
        calls = []
        request = {
            "protocol_version": 1,
            "operation": "finalize",
            "run_id": "run-1",
            "launcher_pid": 1234,
        }

        def finalize_handler(item, invoker):
            calls.append((item["operation"], item["launcher_pid"], invoker["uid"]))
            return {
                "state": "complete",
                "journal_revision": 42,
                "finalization_complete": True,
                "deferred": False,
                "recovery_handoff": False,
                "service_active": False,
            }

        result = helper.dispatch_request(
            json.dumps(request).encode("utf-8"),
            protocol_module=protocol,
            invoker={"uid": 1001, "gid": 1002, "username": "runner"},
            prepare_handler=lambda item, invoker: self.fail("prepare handler must not run"),
            inspect_handler=lambda item, invoker: self.fail("inspect handler must not run"),
            finalize_handler=finalize_handler,
        )
        self.assertEqual(calls, [("finalize", 1234, 1001)])
        self.assertTrue(result["status"]["finalization_complete"])

    def test_release_checks_snapshot_inode_and_durable_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o700)
            info = root.stat()
            record = {"device": info.st_dev, "inode": info.st_ino}
            journal = {"identity": {"snapshot": record}, "state": "cleanup_intent"}
            with self.assertRaises(ValueError):
                helper._release_verified_root(root, journal, allow_release=True, owner_uid=info.st_uid)
            journal["state"] = "complete"
            record["inode"] += 1
            with self.assertRaises(ValueError):
                helper._release_verified_root(root, journal, allow_release=True, owner_uid=info.st_uid)
            self.assertEqual(root.stat().st_mode & 0o777, 0o700)
            record["inode"] = info.st_ino
            with self.assertRaisesRegex(ValueError, "trusted review"):
                helper._release_verified_root(root, journal, allow_release=False, owner_uid=info.st_uid)
            helper._release_verified_root(root, journal, allow_release=True, owner_uid=info.st_uid)
            helper._release_verified_root(root, journal, allow_release=True, owner_uid=info.st_uid)
            self.assertEqual(root.stat().st_mode & 0o777, 0o755)

    def test_normal_finalize_handler_binds_exact_launcher_and_redacts_result(self):
        paths = helper.derive_storage_paths("run-1")
        journal = {
            "schema_version": 8, "run_id": "run-1",
            "state": "complete", "revision": 42,
        }
        coordinator_result = {
            "state": "complete", "revision": 42,
            "finalization_complete": True, "quota_enabled": False,
            "completed_stages": ["cleanup"],
        }
        coordinator = mock.Mock(return_value=coordinator_result)
        modules = SimpleNamespace(
            diagnostic_stage=None,
            normal_finalization_coordinator=SimpleNamespace(
                finalize_normal_workspace=coordinator
            ),
            workspace_helper=SimpleNamespace(
                read_journal=mock.Mock(return_value=journal)
            ),
        )
        with (
            mock.patch.object(helper, "derive_storage_paths", return_value=paths),
            mock.patch.object(helper, "_verify_storage_layout"),
            mock.patch.object(helper, "_release_verified_root") as release,
        ):
            result = helper._finalize_operation(
                {"run_id": "run-1", "launcher_pid": 1234},
                {"uid": 1001, "gid": 1002, "username": "runner"},
                modules,
            )
        release.assert_called_once_with(paths["workspace"], journal, allow_release=True)
        coordinator.assert_called_once()
        call = coordinator.call_args
        self.assertEqual(call.args, (paths["state_dir"], "run-1", 1234, 1001))
        self.assertTrue(call.kwargs["stage_observer"] is not None)
        call.kwargs["stage_observer"]("snapshot_actor")
        self.assertEqual(modules.diagnostic_stage, "normal_finalization_snapshot_actor")
        self.assertEqual(result, {
            "state": "complete", "journal_revision": 42,
            "finalization_complete": True, "deferred": False,
            "recovery_handoff": False, "service_active": False,
        })
        self.assertNotIn("quota_enabled", json.dumps(result))

    def test_public_status_rejects_conflicting_finalization_markers(self):
        valid = {
            "state": "lease_stop_intent",
            "journal_revision": 12,
            "finalization_complete": False,
            "deferred": True,
            "recovery_handoff": False,
            "service_active": True,
        }
        self.assertEqual(helper._validate_public_status(valid), valid)
        invalid = (
            dict(valid, deferred="true"),
            dict(valid, finalization_complete=True, deferred=True),
            dict(valid, journal_revision=True),
        )
        for status in invalid:
            with self.subTest(status=status), self.assertRaises(ValueError):
                helper._validate_public_status(status)

    def test_public_status_requires_boolean_prepare_reuse_marker(self):
        for value in ("false", 0, 1, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                helper._validate_public_status({"prepare_reused": value})

    def test_redacted_status_never_contains_journal_token_or_unapproved_fields(self):
        journal = {
            "schema_version": 8,
            "run_id": "run-1",
            "run_token": "SECRET-RUN-TOKEN",
            "revision": 7,
            "state": "lease_armed",
            "credentials": {"password": "SECRET-PASSWORD"},
            "identity": {
                "workspace": {
                    "path": "/var/lib/ai-development-standard/workspaces/run-1",
                    "parent_device": 8,
                    "parent_inode": 10,
                    "target_device": 8,
                    "target_inode": 11,
                },
                "current_mount": 1,
            },
        }
        mount = {
            "mount_id": "42",
            "filesystem": "ext4",
            "source": "/dev/loop7",
            "major": 7,
            "minor": 7,
            "mount_namespace_device": 4,
            "mount_namespace_inode": 99,
        }
        lease = {
            "timer": {"active_state": "active", "unit": "secret.timer"},
            "service": {"active_state": "inactive", "argv": ["--run-token", "SECRET-RUN-TOKEN"]},
            "pending_jobs": [],
        }

        status = helper.redact_status(journal, mount, lease)
        serialized = json.dumps(status, sort_keys=True)
        self.assertNotIn("SECRET-RUN-TOKEN", serialized)
        self.assertNotIn("SECRET-PASSWORD", serialized)
        self.assertNotIn("credentials", serialized)
        self.assertNotIn("journal", status)
        self.assertEqual(status["run_id"], "run-1")
        self.assertEqual(status["journal_schema_version"], 8)
        self.assertEqual(status["mount"]["mount_id"], "42")
        self.assertEqual(status["watchdog"]["timer_state"], "active")


if __name__ == "__main__":
    unittest.main()
