"""Atomic, retry-safe publication of a verified normal or recovery snapshot.

The actor runs only after the exact mount is absent and its journal-bound loop
device is detached. A one-generation history is the normal-finalization route;
a longer append-only history is the recovery route. Both preserve the displaced
mountpoint for the separate cleanup actor.
"""
from __future__ import annotations

import ctypes
import errno
import os
import stat
import subprocess
from pathlib import Path
from typing import Callable

from scripts import (
    candidate_process_scope,
    ext4_workspace_helper as helper,
    recovery_freeze_snapshot,
    recovery_unmount_detach,
    systemd_lease,
    workspace_snapshot,
)


_RENAME_NOREPLACE = 1
_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _displaced_path(workspace_path: str, run_id: str) -> Path:
    workspace = Path(workspace_path)
    return workspace.parent / f".{workspace.name}.recovery-displaced.{run_id}"


def _exists_at(parent_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def _directory_at(
    parent_fd: int,
    name: str,
    *,
    expected_device: int | None = None,
    expected_inode: int | None = None,
    require_empty: bool = False,
) -> dict:
    before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if not stat.S_ISDIR(before.st_mode):
        raise ValueError("recovery publication path is not a real directory")
    if expected_device is not None and before.st_dev != expected_device:
        raise ValueError("recovery publication directory device changed")
    if expected_inode is not None and before.st_ino != expected_inode:
        raise ValueError("recovery publication directory inode changed")
    fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
    try:
        opened = os.fstat(fd)
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ValueError("recovery publication directory changed while opening")
        if (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError("recovery publication directory was replaced")
        if os.geteuid() == 0 and (
            opened.st_uid != 0 or stat.S_IMODE(opened.st_mode) & 0o022
        ):
            raise ValueError("recovery publication directory is not root-controlled")
        if require_empty and os.listdir(fd):
            raise ValueError("displaced workspace mountpoint is not empty")
        return {"device": opened.st_dev, "inode": opened.st_ino}
    finally:
        os.close(fd)


def _rename_noreplace(
    source: str,
    destination: str,
    parent_fd: int,
    *,
    renameat2_fn: Callable | None = None,
) -> None:
    if renameat2_fn is None:
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2_fn = getattr(libc, "renameat2", None)
        if renameat2_fn is None:
            raise RuntimeError("renameat2(RENAME_NOREPLACE) is required for safe recovery publication")
        renameat2_fn.argtypes = (
            ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint
        )
        renameat2_fn.restype = ctypes.c_int
    result = renameat2_fn(
        parent_fd, os.fsencode(source), parent_fd, os.fsencode(destination),
        _RENAME_NOREPLACE,
    )
    if result != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number), destination)


def _verify_displaced(
    parent_fd: int, path: Path, expected: dict, run_id: str,
    workspace_path: str, workspace_identity: dict,
) -> dict:
    if (
        path != _displaced_path(workspace_path, run_id)
        or expected.get("path") != str(path)
        or expected.get("device") != workspace_identity.get("target_device")
        or expected.get("inode") != workspace_identity.get("target_inode")
    ):
        raise ValueError("displaced directory identity is not bound to the original workspace target")
    return _directory_at(
        parent_fd, path.name,
        expected_device=workspace_identity["target_device"],
        expected_inode=workspace_identity["target_inode"],
        require_empty=True,
    )


def restore_and_publish_recovery_workspace(
    state_dir: Path,
    run_id: str,
    *,
    systemd_runner=subprocess.run,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    image_verifier: Callable = helper.verify_image_identity,
    detached_verifier: Callable = recovery_unmount_detach._verify_recorded_loop_detached,
    mount_absence_verifier: Callable = helper.verify_mount_absent_in_namespace,
    lease_verifier: Callable = systemd_lease.verify_watchdog_lease_stopped,
    candidate_inspector: Callable = candidate_process_scope.inspect_candidate_scope,
    snapshot_verifier: Callable = workspace_snapshot.verify_snapshot,
    rename_noreplace: Callable = _rename_noreplace,
    fsync_fn: Callable = os.fsync,
) -> dict:
    """Atomically displace the empty mountpoint and publish a verified snapshot.

    Supports normal finalization from immutable generation 1 and the
    multi-generation recovery route. Durable intents precede both renames; a
    retry reconciles exact source/destination inode identities without overwrite.
    """
    if not isinstance(run_id, str) or not helper._RUN_ID.fullmatch(run_id):
        raise ValueError("a valid run identifier is required")

    with helper.workspace_ownership_lock(state_dir) as ownership_dir_fd:
        with helper.lifecycle_session(state_dir, run_id) as session:
            journal = session.read()
            if journal.get("schema_version") != 8 or journal.get("run_id") != run_id:
                raise ValueError("recovery publication requires the exact schema-v8 journal")
            state = journal.get("state")
            allowed = {
                "loop_detached", "restore_displace_intent", "workspace_displaced",
                "restore_publish_intent", "workspace_restored",
            }
            if state not in allowed:
                raise ValueError("journal is not at a retryable recovery publication boundary")

            identity = journal["identity"]
            workspace = identity["workspace"]
            image = identity["image"]
            loop = identity["loop"]
            lease = identity["lease"]
            snapshot = identity["snapshot"]
            displaced = identity["displaced"]
            candidate = identity["candidate"]
            if (
                not isinstance(loop, dict) or not isinstance(lease, dict)
                or not isinstance(snapshot, dict)
            ):
                raise ValueError("recovery publication journal lacks resource identities")
            if identity.get("current_mount") is not None:
                raise ValueError("recovery workspace still records an attached mount")
            if not isinstance(identity.get("mount_history"), list) or not identity["mount_history"]:
                raise ValueError("recovery publication requires append-only mount history")
            history = identity["mount_history"]
            generation = history[-1]
            normal_finalization = len(history) == 1
            if normal_finalization and generation.get("generation") != 1:
                raise ValueError("normal publication requires the immutable initial mount generation")
            if (
                generation.get("generation") != len(history)
                or generation.get("target") != workspace["path"]
                or generation.get("filesystem") != "ext4"
                or generation.get("source") != loop.get("path")
                or generation.get("major") != loop.get("major")
                or generation.get("minor") != loop.get("minor")
            ):
                raise ValueError("latest recovery mount generation differs from immutable resource identity")

            workspace_path = Path(workspace["path"])
            snapshot_path = recovery_freeze_snapshot._snapshot_path(str(workspace_path), run_id)
            displaced_path = _displaced_path(str(workspace_path), run_id)
            if (
                not workspace_path.is_absolute()
                or snapshot.get("path") != str(snapshot_path)
                or snapshot_path.parent != workspace_path.parent
                or displaced_path.parent != workspace_path.parent
                or len({workspace_path.name, snapshot_path.name, displaced_path.name}) != 3
            ):
                raise ValueError("recovery publication paths are not canonical run-bound siblings")

            helper.assert_workspace_unowned(
                ownership_dir_fd, run_id, str(workspace_path), image["path"],
                workspace, image,
            )
            state_fd = os.dup(ownership_dir_fd)
            try:
                entries = recovery_freeze_snapshot._read_manifest(
                    state_fd,
                    recovery_freeze_snapshot._manifest_name(run_id),
                    run_id,
                    journal["run_token"],
                    snapshot_path,
                )
                if entries is None:
                    raise ValueError("verified recovery snapshot has no durable source manifest")
                recovery_freeze_snapshot._assert_snapshot_unreserved(
                    ownership_dir_fd, run_id, snapshot_path
                )
                recovery_freeze_snapshot._assert_snapshot_unreserved(
                    ownership_dir_fd, run_id, displaced_path
                )
            finally:
                os.close(state_fd)

            image_verifier(Path(image["path"]), image)
            mount_absence_verifier(
                workspace_path,
                generation["mount_namespace_device"],
                generation["mount_namespace_inode"],
            )
            detached = detached_verifier(loop)
            if detached.get("detached") is not True:
                raise ValueError("journal-bound recovery loop is not proven detached")

            expected_lease = systemd_lease.systemd_lease_identity(
                run_id, journal["run_token"]
            )
            if lease != expected_lease:
                raise ValueError("watchdog lease pair differs from the exact run identity")
            lease_observation = lease_verifier(
                lease, run_id, journal["run_token"], runner=systemd_runner
            )
            if (
                lease_observation.get("stopped") is not True
                or lease_observation.get("pending_jobs") != []
            ):
                raise ValueError("watchdog lease is not proven quiescent")

            candidate_observation = None
            if candidate is not None:
                candidate_observation = candidate_inspector(
                    candidate, run_id, journal["run_token"],
                    cgroup_root=cgroup_root, runner=systemd_runner,
                )
                if (
                    candidate_observation.get("active_state") != "inactive"
                    or candidate_observation.get("sub_state") != "dead"
                    or candidate_observation.get("populated") is not False
                ):
                    raise ValueError("candidate process scope is not proven quiescent")

            parent_fd = helper._open_directory_path(workspace_path.parent)
            try:
                parent_stat = os.fstat(parent_fd)
                if (parent_stat.st_dev, parent_stat.st_ino) != (
                    workspace["parent_device"], workspace["parent_inode"]
                ):
                    raise ValueError("workspace parent directory identity changed")

                snapshot_exists = _exists_at(parent_fd, snapshot_path.name)
                workspace_exists = _exists_at(parent_fd, workspace_path.name)
                displaced_exists = _exists_at(parent_fd, displaced_path.name)

                # Before publication the snapshot must still be present at its
                # canonical sibling path and match the pinned parent/device/inode.
                # After the second rename, it is intentionally absent: the same
                # identity is then verified at workspace_path below.
                if snapshot_exists:
                    recovery_unmount_detach._verify_snapshot_identity(
                        snapshot, workspace, run_id
                    )

                if state in {"loop_detached", "restore_displace_intent"}:
                    if state == "loop_detached":
                        if displaced is not None or not workspace_exists or displaced_exists:
                            raise ValueError("workspace displacement has an ambiguous path arrangement")
                        original = _directory_at(
                            parent_fd, workspace_path.name,
                            expected_device=workspace["target_device"],
                            expected_inode=workspace["target_inode"],
                            require_empty=True,
                        )
                        displaced_record = {
                            "path": str(displaced_path),
                            "device": original["device"],
                            "inode": original["inode"],
                        }
                        if not snapshot_exists:
                            raise ValueError("verified recovery snapshot is missing before publication")
                        _directory_at(
                            parent_fd, snapshot_path.name,
                            expected_device=snapshot["device"],
                            expected_inode=snapshot["inode"],
                        )
                        snapshot_verifier(entries, snapshot_path)
                        intent = session.transition(
                            "loop_detached", "restore_displace_intent",
                            {"displaced": displaced_record},
                        )
                        persisted_intent = session.read()
                        if (
                            persisted_intent.get("state") != "restore_displace_intent"
                            or persisted_intent["identity"].get("displaced") != displaced_record
                            or persisted_intent.get("revision") != intent.get("revision")
                        ):
                            raise RuntimeError("workspace displacement identity was not durably recorded")
                        state = "restore_displace_intent"
                        displaced = displaced_record
                    elif not isinstance(displaced, dict):
                        raise ValueError("restore displacement intent lacks its pinned directory identity")

                    if (
                        displaced.get("path") != str(displaced_path)
                        or displaced.get("device") != workspace["target_device"]
                        or displaced.get("inode") != workspace["target_inode"]
                    ):
                        raise ValueError("displaced directory identity is not bound to the original workspace target")
                    if workspace_exists and not displaced_exists:
                        _directory_at(
                            parent_fd, workspace_path.name,
                            expected_device=workspace["target_device"],
                            expected_inode=workspace["target_inode"],
                            require_empty=True,
                        )
                        if not snapshot_exists:
                            raise ValueError("verified recovery snapshot is missing before publication")
                        _directory_at(
                            parent_fd, snapshot_path.name,
                            expected_device=snapshot["device"],
                            expected_inode=snapshot["inode"],
                        )
                        snapshot_verifier(entries, snapshot_path)
                        rename_noreplace(
                            workspace_path.name, displaced_path.name, parent_fd
                        )
                        fsync_fn(parent_fd)
                    elif not workspace_exists and displaced_exists:
                        # Reconcile only the exact inode pinned by the durable intent.
                        _directory_at(
                            parent_fd, displaced_path.name,
                            expected_device=displaced["device"],
                            expected_inode=displaced["inode"],
                            require_empty=True,
                        )
                        if not snapshot_exists:
                            raise ValueError("snapshot disappeared before workspace publication")
                        _directory_at(
                            parent_fd, snapshot_path.name,
                            expected_device=snapshot["device"],
                            expected_inode=snapshot["inode"],
                        )
                        snapshot_verifier(entries, snapshot_path)
                    else:
                        raise ValueError("workspace displacement has an ambiguous path arrangement")

                    displaced_identity = _directory_at(
                        parent_fd, displaced_path.name,
                        expected_device=displaced["device"],
                        expected_inode=displaced["inode"],
                        require_empty=True,
                    )
                    completed = session.transition(
                        "restore_displace_intent", "workspace_displaced"
                    )
                    verified = session.read()
                    if (
                        verified.get("state") != "workspace_displaced"
                        or verified.get("revision") != completed.get("revision")
                        or verified["identity"].get("displaced") != displaced
                    ):
                        raise RuntimeError("displaced workspace identity was not durably recorded")
                    state = "workspace_displaced"
                    displaced = verified["identity"]["displaced"]
                    workspace_exists = False
                    displaced_exists = True

                if state in {"workspace_displaced", "restore_publish_intent"}:
                    if not isinstance(displaced, dict):
                        raise ValueError("workspace publication lacks a durable displaced identity")
                    _verify_displaced(
                        parent_fd, displaced_path, displaced, run_id,
                        str(workspace_path), workspace,
                    )
                    workspace_exists = _exists_at(parent_fd, workspace_path.name)
                    snapshot_exists = _exists_at(parent_fd, snapshot_path.name)
                    if state == "workspace_displaced":
                        if workspace_exists or not snapshot_exists:
                            raise ValueError("workspace-displaced state has an ambiguous publication layout")
                        session.transition("workspace_displaced", "restore_publish_intent")
                        intent = session.read()
                        if intent.get("state") != "restore_publish_intent":
                            raise RuntimeError("snapshot publication intent was not durable")
                        state = "restore_publish_intent"

                    if snapshot_exists and not workspace_exists:
                        _directory_at(
                            parent_fd, snapshot_path.name,
                            expected_device=snapshot["device"],
                            expected_inode=snapshot["inode"],
                        )
                        snapshot_verifier(entries, snapshot_path)
                        rename_noreplace(
                            snapshot_path.name, workspace_path.name, parent_fd
                        )
                        fsync_fn(parent_fd)
                    elif workspace_exists and not snapshot_exists:
                        _directory_at(
                            parent_fd, workspace_path.name,
                            expected_device=snapshot["device"],
                            expected_inode=snapshot["inode"],
                        )
                    else:
                        raise ValueError("snapshot publication has an ambiguous path arrangement")

                    restored_identity = _directory_at(
                        parent_fd, workspace_path.name,
                        expected_device=snapshot["device"],
                        expected_inode=snapshot["inode"],
                    )
                    snapshot_verifier(entries, workspace_path)
                    completed = session.transition(
                        "restore_publish_intent", "workspace_restored"
                    )
                    verified = session.read()
                    if (
                        verified.get("state") != "workspace_restored"
                        or verified.get("revision") != completed.get("revision")
                        or verified["identity"].get("displaced") != displaced
                    ):
                        raise RuntimeError("restored workspace state was not durably recorded")
                    return {
                        "run_id": run_id, "state": "workspace_restored",
                        "revision": verified["revision"], "workspace": {
                            "path": str(workspace_path), **restored_identity,
                        },
                        "displaced": displaced, "snapshot_verified": True,
                        "image_preserved": True,
                        "watchdog_lease": lease_observation,
                        "candidate_scope": candidate_observation,
                    }

                if state == "workspace_restored":
                    if not isinstance(displaced, dict):
                        raise ValueError("restored workspace lacks its displaced identity")
                    _verify_displaced(
                        parent_fd, displaced_path, displaced, run_id,
                        str(workspace_path), workspace,
                    )
                    if _exists_at(parent_fd, snapshot_path.name):
                        raise ValueError("snapshot path unexpectedly exists after publication")
                    restored_identity = _directory_at(
                        parent_fd, workspace_path.name,
                        expected_device=snapshot["device"],
                        expected_inode=snapshot["inode"],
                    )
                    snapshot_verifier(entries, workspace_path)
                    return {
                        "run_id": run_id, "state": "workspace_restored",
                        "revision": journal["revision"], "workspace": {
                            "path": str(workspace_path), **restored_identity,
                        },
                        "displaced": displaced, "snapshot_verified": True,
                        "image_preserved": True, "reconciled": True,
                        "watchdog_lease": lease_observation,
                        "candidate_scope": candidate_observation,
                    }
                raise RuntimeError("unhandled recovery publication state")
            finally:
                os.close(parent_fd)
