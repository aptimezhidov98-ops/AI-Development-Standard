"""Crash-safe exact-generation recovery unmount and loop-detach actor.

The actor consumes a schema-v8 verified normal or recovery snapshot. It deliberately
stops after the recorded loop device is proven detached; restore/publication is
a separate lifecycle stage.
"""
from __future__ import annotations

import errno
import os
from pathlib import Path
import stat
import subprocess
from typing import Callable

from scripts import (
    candidate_process_scope,
    ext4_workspace_helper as helper,
    recovery_freeze_snapshot,
    systemd_lease,
    workspace_snapshot,
)


def _verify_snapshot_identity(snapshot: dict, workspace: dict, run_id: str) -> Path:
    expected = recovery_freeze_snapshot._snapshot_path(workspace["path"], run_id)
    if not isinstance(snapshot, dict) or snapshot.get("path") != str(expected):
        raise ValueError("journal snapshot path is not the exact run-bound sibling")
    parent_fd = helper._open_directory_path(expected.parent)
    snapshot_fd = None
    try:
        snapshot_fd = os.open(
            expected.name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_fd,
        )
        info = os.fstat(snapshot_fd)
        parent = os.fstat(parent_fd)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_dev != parent.st_dev
            or info.st_dev != snapshot.get("device")
            or info.st_ino != snapshot.get("inode")
        ):
            raise ValueError("recovery snapshot directory identity changed")
        return expected
    finally:
        if snapshot_fd is not None:
            os.close(snapshot_fd)
        os.close(parent_fd)


def _verify_recorded_loop_detached(
    loop: dict,
    *,
    dev_root: Path = Path("/dev"),
    sysfs_root: Path = Path("/sys"),
    open_fn=os.open,
    close_fn=os.close,
    fstat_fn=os.fstat,
    ioctl_fn=None,
) -> dict:
    """Prove the journal-bound block device is currently unbound.

    This is used only to reconcile a crash after LOOP_CLR_FD. If the device is
    still attached (including to the old image), the actor refuses to repeat
    the destructive ioctl because the durable intent cannot prove whether an
    intervening external detach/reattach occurred.
    """
    import fcntl

    ioctl_fn = ioctl_fn or fcntl.ioctl
    path = loop.get("path")
    name = Path(path).name if isinstance(path, str) else ""
    if (
        not isinstance(path, str)
        or path != f"/dev/{name}"
        or not name.startswith("loop")
        or not name[4:].isdigit()
    ):
        raise ValueError("journal loop path is not canonical")
    fd = open_fn(
        str(Path(dev_root) / name),
        os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
    )
    try:
        info = fstat_fn(fd)
        if (
            not stat.S_ISBLK(info.st_mode)
            or (os.major(info.st_rdev), os.minor(info.st_rdev))
            != (loop["major"], loop["minor"])
        ):
            raise ValueError("recorded loop block-device identity changed")
        sysfs_block = Path(sysfs_root) / "block" / name
        sysfs_loop = sysfs_block / "loop"
        # Some kernels remove the per-loop sysfs directory immediately after
        # LOOP_CLR_FD. If the block directory remains, its major/minor must
        # still match; if the loop directory remains, backing_file must be empty.
        if sysfs_block.exists():
            try:
                sysfs_device = (sysfs_block / "dev").read_text(encoding="ascii").strip()
                major_text, minor_text = sysfs_device.split(":", 1)
                sysfs_identity = (int(major_text), int(minor_text))
            except (OSError, ValueError) as error:
                raise ValueError("detached loop block sysfs identity is unavailable") from error
            if sysfs_identity != (loop["major"], loop["minor"]):
                raise ValueError("detached loop sysfs major/minor identity changed")
            if sysfs_loop.exists():
                try:
                    backing = (sysfs_loop / "backing_file").read_text(encoding="utf-8").strip()
                except OSError as error:
                    raise ValueError("detached loop backing-file identity is unavailable") from error
                if backing:
                    raise ValueError("recorded loop device remains attached in sysfs")
        payload = bytearray(helper._LOOP_INFO64.size)
        try:
            ioctl_fn(fd, helper._LOOP_GET_STATUS64, payload, True)
        except OSError as error:
            if error.errno != errno.ENXIO:
                raise ValueError("loop detach status is ambiguous") from error
        else:
            raise ValueError("recorded loop device remains attached")
        return {"path": path, "major": loop["major"], "minor": loop["minor"], "detached": True}
    finally:
        close_fn(fd)


def unmount_and_detach_recovery_workspace(
    state_dir: Path,
    run_id: str,
    *,
    mounted_owner_uid: int | None = None,
    systemd_runner=subprocess.run,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    image_verifier: Callable = helper.verify_image_identity,
    loop_opener: Callable = helper.open_recorded_loop_device,
    loop_verifier: Callable = helper.verify_loop_attachment,
    loop_detacher: Callable = helper.detach_loop_device,
    detached_verifier: Callable = _verify_recorded_loop_detached,
    mount_absence_verifier: Callable = helper.verify_mount_absent_in_namespace,
    lease_verifier: Callable = systemd_lease.verify_watchdog_lease_stopped,
    candidate_inspector: Callable = candidate_process_scope.inspect_candidate_scope,
    unmount_operation: Callable = helper._unmount_image_and_record_at,
    snapshot_verifier: Callable = workspace_snapshot.verify_snapshot,
) -> dict:
    """Unmount the exact current recovery mount, then detach its exact loop.

    Lock order is global ownership lock followed by per-run lifecycle lock.
    A retry in loop_detach_intent may only prove an already-detached device;
    it never repeats LOOP_CLR_FD when attachment status is still present.
    """
    if not isinstance(run_id, str) or not helper._RUN_ID.fullmatch(run_id):
        raise ValueError("a valid run identifier is required")

    with helper.workspace_ownership_lock(state_dir) as ownership_dir_fd:
        with helper.lifecycle_session(state_dir, run_id) as session:
            journal = session.read()
            if journal.get("schema_version") != 8 or journal.get("run_id") != run_id:
                raise ValueError("recovery unmount/detach requires the exact schema-v8 journal")
            state = journal.get("state")
            allowed = {
                "snapshot_verified", "recovery_snapshot_verified",
                "unmount_intent", "unmounted", "loop_detach_intent",
            }
            if state not in allowed:
                raise ValueError("journal is not at a retryable recovery unmount/detach boundary")

            identity = journal["identity"]
            workspace = identity["workspace"]
            image = identity["image"]
            loop = identity["loop"]
            lease = identity["lease"]
            history = identity["mount_history"]
            snapshot = identity["snapshot"]
            candidate = identity["candidate"]
            if (
                not isinstance(loop, dict) or not isinstance(lease, dict)
                or not isinstance(history, list) or not history
                or not isinstance(snapshot, dict)
            ):
                raise ValueError("recovery journal lacks a complete snapshot/resource identity")
            generation = history[-1]
            if generation.get("generation") != len(history):
                raise ValueError("latest mount generation is inconsistent with append-only history")
            normal_finalization = len(history) == 1
            if mounted_owner_uid is not None and not normal_finalization:
                raise ValueError("launcher ownership requires normal finalization")
            if normal_finalization:
                if generation.get("generation") != 1:
                    raise ValueError("normal finalization requires the immutable initial mount generation")
                if state == "recovery_snapshot_verified":
                    raise ValueError("recovery snapshot state cannot consume a normal generation")
            elif state == "snapshot_verified":
                raise ValueError("normal snapshot state cannot consume a recovery mount history")
            if state in {"snapshot_verified", "recovery_snapshot_verified", "unmount_intent"}:
                if identity.get("current_mount") != len(history):
                    raise ValueError("journal does not identify the exact current mount generation")
            elif identity.get("current_mount") is not None:
                raise ValueError("unmounted recovery state still records a current mount")

            helper.assert_workspace_unowned(
                ownership_dir_fd, run_id, workspace["path"], image["path"],
                workspace, image,
            )
            image_verifier(Path(image["path"]), image)
            snapshot_path = _verify_snapshot_identity(snapshot, workspace, run_id)
            state_fd = os.dup(ownership_dir_fd)
            try:
                entries = recovery_freeze_snapshot._read_manifest(
                    state_fd,
                    recovery_freeze_snapshot._manifest_name(run_id),
                    run_id,
                    journal["run_token"],
                    snapshot_path,
                )
            finally:
                os.close(state_fd)
            if entries is None:
                raise ValueError("verified recovery snapshot has no durable source manifest")
            snapshot_verifier(entries, snapshot_path)
            recovery_freeze_snapshot._assert_snapshot_unreserved(
                ownership_dir_fd, run_id, snapshot_path
            )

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

            if state == "loop_detach_intent":
                # Never repeat LOOP_CLR_FD from an ambiguous durable intent.
                detached = detached_verifier(loop)
                completed = session.transition("loop_detach_intent", "loop_detached")
                verified = session.read()
                if verified.get("state") != "loop_detached" or verified.get("revision") != completed.get("revision"):
                    raise RuntimeError("detached loop state was not durably recorded")
                return {
                    "run_id": run_id, "state": "loop_detached",
                    "revision": verified["revision"], "snapshot": snapshot,
                    "loop": detached, "reconciled": True,
                }

            attachment = None
            try:
                attachment = loop_opener(journal)
                live_loop = loop_verifier(attachment, {
                    "device": image["device"], "inode": image["inode"], "size": image["size"],
                })
                if live_loop != loop:
                    raise ValueError("live loop attachment differs from immutable journal identity")

                if state in {"snapshot_verified", "recovery_snapshot_verified", "unmount_intent"}:
                    if state in {"snapshot_verified", "recovery_snapshot_verified"}:
                        session.transition(state, "unmount_intent")
                    intent = session.read()
                    if intent.get("state") != "unmount_intent":
                        raise RuntimeError("unmount intent was not durably verified")
                    if mounted_owner_uid is None:
                        unmount_operation(session, Path(workspace["path"]))
                    else:
                        unmount_operation(session, Path(workspace["path"]),
                                          mounted_owner_uid=mounted_owner_uid)
                    after_unmount = session.read()
                    if (
                        after_unmount.get("state") != "unmounted"
                        or after_unmount["identity"].get("current_mount") is not None
                    ):
                        raise RuntimeError("exact mount absence was not durably recorded")
                    state = "unmounted"

                mount_absence_verifier(
                    Path(workspace["path"]),
                    generation["mount_namespace_device"],
                    generation["mount_namespace_inode"],
                )
                session.transition("unmounted", "loop_detach_intent")
                intent = session.read()
                if intent.get("state") != "loop_detach_intent":
                    raise RuntimeError("loop detach intent was not durably verified")

                # The attachment descriptor remains pinned from before unmount.
                loop_detacher(attachment, {
                    "device": image["device"], "inode": image["inode"], "size": image["size"],
                })
                attachment = None  # detach_loop_device closes the descriptor.
                detached = detached_verifier(loop)
                completed = session.transition("loop_detach_intent", "loop_detached")
                verified = session.read()
                if (
                    verified.get("state") != "loop_detached"
                    or verified.get("revision") != completed.get("revision")
                    or verified["identity"].get("current_mount") is not None
                ):
                    raise RuntimeError("recovery loop detach was not durably recorded")
                return {
                    "run_id": run_id, "state": "loop_detached",
                    "revision": verified["revision"], "snapshot": snapshot,
                    "mount_generation": generation["generation"],
                    "loop": detached, "reconciled": False,
                    "candidate_scope": candidate_observation,
                    "watchdog_lease": lease_observation,
                }
            finally:
                if attachment is not None:
                    attachment.close()
