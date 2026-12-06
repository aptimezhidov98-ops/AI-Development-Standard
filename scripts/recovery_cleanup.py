"""Fail-closed, crash-retryable cleanup of completed ext4 recovery artifacts."""

import os
from pathlib import Path
import stat
import subprocess
from typing import Callable

from scripts import (
    candidate_process_scope,
    ext4_workspace_helper as helper,
    mount_namespace_witness,
    recovery_freeze_snapshot,
    recovery_restore_publish,
    recovery_unmount_detach,
    systemd_lease,
    workspace_snapshot,
)


def _exists_at(parent_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def _verify_regular_at(parent_fd: int, name: str, expected: dict) -> dict:
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(name, flags, dir_fd=parent_fd)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
            or (os.geteuid() == 0 and info.st_uid != 0)
            or (info.st_dev, info.st_ino, info.st_size)
            != (expected["device"], expected["inode"], expected["size"])
        ):
            raise ValueError("backing image is not the exact protected journal-bound regular file")
        return {"device": info.st_dev, "inode": info.st_ino, "size": info.st_size}
    finally:
        os.close(fd)


def _verify_manifest(state_fd: int, run_id: str, token: str, snapshot_path: Path):
    return recovery_freeze_snapshot._read_manifest(
        state_fd,
        recovery_freeze_snapshot._manifest_name(run_id),
        run_id,
        token,
        snapshot_path,
    )


def cleanup_recovery_artifacts(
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
    rmdir_fn: Callable = os.rmdir,
    unlink_fn: Callable = os.unlink,
    fsync_fn: Callable = os.fsync,
) -> dict:
    """Remove only run-bound displaced/image/manifest artifacts after verified restore.

    Deletion order is deliberate: displaced directory, backing image,
    recovery manifest, then the original mount-namespace witness. The manifest
    remains available to verify the restored tree until the earlier destructive
    operations are complete; the witness is retained until every other artifact
    is durably gone. A retry from cleanup_intent infers completed operations
    only from absent names and the strict ordering.
    """
    if not isinstance(run_id, str) or not helper._RUN_ID.fullmatch(run_id):
        raise ValueError("a valid run identifier is required")

    with helper.workspace_ownership_lock(state_dir) as ownership_dir_fd:
        with helper.lifecycle_session(state_dir, run_id) as session:
            journal = session.read()
            if journal.get("schema_version") != 8 or journal.get("run_id") != run_id:
                raise ValueError("recovery cleanup requires the exact schema-v8 journal")
            state = journal.get("state")
            if state not in {"workspace_restored", "cleanup_intent", "complete"}:
                raise ValueError("journal is not at a permitted recovery cleanup boundary")

            identity = journal["identity"]
            workspace = identity["workspace"]
            image = identity["image"]
            loop = identity["loop"]
            lease = identity["lease"]
            snapshot = identity["snapshot"]
            displaced = identity["displaced"]
            candidate = identity["candidate"]
            history = identity["mount_history"]
            if (
                not isinstance(image, dict) or not isinstance(loop, dict)
                or not isinstance(lease, dict) or not isinstance(snapshot, dict)
                or not isinstance(displaced, dict) or not history
                or identity.get("current_mount") is not None
            ):
                raise ValueError("cleanup journal lacks immutable recovery resource identities")
            generation = history[-1]
            if (
                generation.get("generation") != len(history)
                or generation.get("target") != workspace["path"]
                or generation.get("filesystem") != "ext4"
                or generation.get("source") != loop.get("path")
                or generation.get("major") != loop.get("major")
                or generation.get("minor") != loop.get("minor")
            ):
                raise ValueError("latest recovery mount generation differs from immutable identity")

            workspace_path = Path(workspace["path"])
            image_path = Path(image["path"])
            snapshot_path = recovery_freeze_snapshot._snapshot_path(str(workspace_path), run_id)
            displaced_path = recovery_restore_publish._displaced_path(str(workspace_path), run_id)
            manifest_name = recovery_freeze_snapshot._manifest_name(run_id)
            if (
                snapshot.get("path") != str(snapshot_path)
                or displaced.get("path") != str(displaced_path)
                or image_path == workspace_path
                or image_path.parent == workspace_path
                or snapshot_path.parent != workspace_path.parent
                or displaced_path.parent != workspace_path.parent
            ):
                raise ValueError("cleanup paths are not canonical run-bound recovery artifacts")

            helper.assert_workspace_unowned(
                ownership_dir_fd, run_id, str(workspace_path), str(image_path),
                workspace, image,
            )

            expected_lease = systemd_lease.systemd_lease_identity(
                run_id, journal["run_token"]
            )
            if lease != expected_lease:
                raise ValueError("watchdog lease differs from exact run identity")
            lease_observation = lease_verifier(
                lease, run_id, journal["run_token"], runner=systemd_runner
            )
            if (
                lease_observation.get("stopped") is not True
                or lease_observation.get("pending_jobs") != []
            ):
                raise ValueError("watchdog lease is not proven stopped and quiescent")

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
                    raise ValueError("candidate scope is not proven quiescent")

            mount_absence_verifier(
                workspace_path,
                generation["mount_namespace_device"],
                generation["mount_namespace_inode"],
            )
            detached = detached_verifier(loop)
            if detached.get("detached") is not True:
                raise ValueError("journal-bound recovery loop is not proven detached")

            workspace_parent_fd = helper._open_directory_path(workspace_path.parent)
            image_parent_fd = helper._open_directory_path(image_path.parent)
            try:
                workspace_parent = os.fstat(workspace_parent_fd)
                image_parent = os.fstat(image_parent_fd)
                if (workspace_parent.st_dev, workspace_parent.st_ino) != (
                    workspace["parent_device"], workspace["parent_inode"]
                ):
                    raise ValueError("workspace parent identity changed")
                if (image_parent.st_dev, image_parent.st_ino) != (
                    image["parent_device"], image["parent_inode"]
                ):
                    raise ValueError("backing image parent identity changed")

                restored = recovery_restore_publish._directory_at(
                    workspace_parent_fd,
                    workspace_path.name,
                    expected_device=snapshot["device"],
                    expected_inode=snapshot["inode"],
                )
                if _exists_at(workspace_parent_fd, snapshot_path.name):
                    raise ValueError("snapshot sibling unexpectedly exists after publication")

                displaced_exists = _exists_at(workspace_parent_fd, displaced_path.name)
                image_exists = _exists_at(image_parent_fd, image_path.name)
                manifest_exists = _exists_at(ownership_dir_fd, manifest_name)
                witness_name = mount_namespace_witness.witness_name(run_id)
                witness_exists = _exists_at(ownership_dir_fd, witness_name)

                if state == "workspace_restored":
                    if (
                        not displaced_exists or not image_exists or not manifest_exists
                        or not witness_exists
                    ):
                        raise ValueError(
                            "a cleanup artifact or original mount witness is missing before durable cleanup intent"
                        )
                    witness = mount_namespace_witness.read_cleanup_mount_witness_at(
                        ownership_dir_fd, journal
                    )
                    if witness is None:
                        raise ValueError("original mount namespace witness is missing")
                    recovery_restore_publish._verify_displaced(
                        workspace_parent_fd, displaced_path, displaced, run_id,
                        str(workspace_path), workspace,
                    )
                    image_verifier(image_path, image)
                    entries = _verify_manifest(
                        ownership_dir_fd, run_id, journal["run_token"], snapshot_path
                    )
                    if entries is None:
                        raise ValueError("durable recovery source manifest is missing")
                    snapshot_verifier(entries, workspace_path)
                    intent = session.transition("workspace_restored", "cleanup_intent")
                    persisted = session.read()
                    if (
                        persisted.get("state") != "cleanup_intent"
                        or persisted.get("revision") != intent.get("revision")
                    ):
                        raise RuntimeError("cleanup intent was not durably verified")
                    state = "cleanup_intent"
                elif state == "cleanup_intent":
                    # Absence is accepted only in the strict reverse dependency
                    # order established by this actor's durable intent.
                    if not image_exists and displaced_exists:
                        raise ValueError("backing image disappeared before displaced-directory cleanup")
                    if not manifest_exists and (displaced_exists or image_exists):
                        raise ValueError("manifest disappeared before all earlier cleanup operations")
                    if witness_exists:
                        witness = mount_namespace_witness.read_cleanup_mount_witness_at(
                            ownership_dir_fd, journal
                        )
                        if witness is None:
                            raise ValueError("original mount namespace witness is missing")
                    elif displaced_exists or image_exists or manifest_exists:
                        raise ValueError(
                            "original mount namespace witness disappeared before earlier cleanup artifacts"
                        )
                    if displaced_exists:
                        recovery_restore_publish._verify_displaced(
                            workspace_parent_fd, displaced_path, displaced, run_id,
                            str(workspace_path), workspace,
                        )
                    if image_exists:
                        _verify_regular_at(image_parent_fd, image_path.name, image)
                    if manifest_exists:
                        entries = _verify_manifest(
                            ownership_dir_fd, run_id, journal["run_token"], snapshot_path
                        )
                        if entries is None:
                            raise ValueError("durable recovery source manifest disappeared")
                        snapshot_verifier(entries, workspace_path)
                else:  # complete is a read-only idempotent terminal state.
                    if displaced_exists or image_exists or manifest_exists or witness_exists:
                        raise ValueError("completed cleanup has unexpected surviving artifacts")
                    return {
                        "run_id": run_id, "state": "complete",
                        "revision": journal["revision"], "workspace": str(workspace_path),
                        "artifacts_removed": True, "reconciled": True,
                    }

                # Keep the durable manifest until the displaced directory and
                # backing image are both gone, so retries can re-verify content.
                if displaced_exists:
                    recovery_restore_publish._verify_displaced(
                        workspace_parent_fd, displaced_path, displaced, run_id,
                        str(workspace_path), workspace,
                    )
                    rmdir_fn(displaced_path.name, dir_fd=workspace_parent_fd)
                    fsync_fn(workspace_parent_fd)
                    displaced_exists = False

                if image_exists:
                    _verify_regular_at(image_parent_fd, image_path.name, image)
                    unlink_fn(image_path.name, dir_fd=image_parent_fd)
                    fsync_fn(image_parent_fd)
                    image_exists = False
                else:
                    # Re-fsync the pinned parent after a crash may have
                    # interrupted the previous unlink's durability boundary.
                    fsync_fn(image_parent_fd)

                if manifest_exists:
                    entries = _verify_manifest(
                        ownership_dir_fd, run_id, journal["run_token"], snapshot_path
                    )
                    if entries is None:
                        raise ValueError("durable recovery source manifest disappeared")
                    snapshot_verifier(entries, workspace_path)
                    unlink_fn(manifest_name, dir_fd=ownership_dir_fd)
                    fsync_fn(ownership_dir_fd)
                else:
                    fsync_fn(ownership_dir_fd)

                # The namespace witness is the final removable artifact. Re-read
                # it against generation one immediately before unlinking, even
                # when later recovery mounts used different namespaces.
                if witness_exists:
                    current_journal = session.read()
                    witness = mount_namespace_witness.read_cleanup_mount_witness_at(
                        ownership_dir_fd, current_journal
                    )
                    if witness is None:
                        raise ValueError("original mount namespace witness disappeared before final removal")
                    unlink_fn(witness_name, dir_fd=ownership_dir_fd)
                    fsync_fn(ownership_dir_fd)
                    witness_exists = False
                else:
                    # A retry may observe the witness unlink after a crash but
                    # before its directory fsync. Make the absence durable now.
                    fsync_fn(ownership_dir_fd)

                if (
                    _exists_at(workspace_parent_fd, displaced_path.name)
                    or _exists_at(image_parent_fd, image_path.name)
                    or _exists_at(ownership_dir_fd, manifest_name)
                    or _exists_at(ownership_dir_fd, witness_name)
                ):
                    raise RuntimeError("recovery cleanup artifacts remain after removal")
                final_workspace = recovery_restore_publish._directory_at(
                    workspace_parent_fd,
                    workspace_path.name,
                    expected_device=snapshot["device"],
                    expected_inode=snapshot["inode"],
                )
                completed = session.transition("cleanup_intent", "complete")
                verified = session.read()
                if (
                    verified.get("state") != "complete"
                    or verified.get("revision") != completed.get("revision")
                ):
                    raise RuntimeError("terminal cleanup state was not durably verified")
                return {
                    "run_id": run_id, "state": "complete",
                    "revision": verified["revision"],
                    "workspace": {"path": str(workspace_path), **final_workspace},
                    "artifacts_removed": True,
                    "watchdog_lease": lease_observation,
                    "candidate_scope": candidate_observation,
                    "reconciled": state == "cleanup_intent",
                }
            finally:
                os.close(image_parent_fd)
                os.close(workspace_parent_fd)
