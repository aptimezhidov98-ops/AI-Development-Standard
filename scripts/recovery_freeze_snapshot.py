"""Crash-retryable schema-v8 ext4 recovery freeze and verified snapshot actor.

This actor deliberately stops after a durable snapshot. It does not unmount,
detach the loop device, or publish a restored workspace.
"""
from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Callable

from scripts import (
    candidate_process_scope,
    ext4_workspace_helper as helper,
    systemd_lease,
    workspace_snapshot,
)

_DIAGNOSTIC_STAGES = frozenset({
    "acquire_lifecycle_lock",
    "acquire_ownership_lock",
    "cleanup_thaw",
    "close_descriptors",
    "close_loop_attachment",
    "create_snapshot",
    "duplicate_state_directory",
    "freeze_filesystem",
    "inspect_candidate_quiescence",
    "inspect_snapshot_destination",
    "inventory_source",
    "open_loop_device",
    "open_mounted_root",
    "open_workspace_target",
    "persist_freeze_intent",
    "persist_frozen_state",
    "persist_snapshot_copy_intent",
    "persist_snapshot_verified",
    "publish_source_manifest",
    "read_journal",
    "read_source_manifest",
    "sync_filesystem",
    "thaw_filesystem",
    "validate_journal",
    "validate_run_id",
    "verify_final_live_mount",
    "verify_frozen_source",
    "verify_image_identity",
    "verify_initial_live_mount",
    "verify_lease_identity",
    "verify_loop_attachment",
    "verify_mount_before_freeze",
    "verify_parent_identity",
    "verify_snapshot",
    "verify_snapshot_directory",
    "verify_snapshot_reservation",
    "verify_snapshot_verified_journal",
    "verify_source_manifest",
    "verify_watchdog_quiescence",
    "verify_workspace_ownership",
})


def _observe_stage(observer: Callable | None, stage: str) -> None:
    """Report only fixed, non-sensitive actor stages to a trusted observer."""
    if stage not in _DIAGNOSTIC_STAGES:
        raise ValueError("snapshot diagnostic stage is not allowlisted")
    if observer is not None:
        observer(stage)


# Linux fs.h: _IOWR('X', 119/120, int).
_FIFREEZE = 0xC0045877
_FITHAW = 0xC0045878
_DIRECTORY_FLAGS = (
    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
)
_MOUNT_ROOT_FLAGS = (
    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
)


def _syncfs(fd: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    function = libc.syncfs
    function.argtypes = [ctypes.c_int]
    function.restype = ctypes.c_int
    if function(fd) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), "syncfs")


def _ioctl(fd: int, request: int) -> None:
    import fcntl
    fcntl.ioctl(fd, request, 0)


def _thaw_if_frozen(fd: int, ioctl_fn: Callable = _ioctl) -> bool:
    """Thaw this verified mount; EINVAL means it was already thawed."""
    try:
        ioctl_fn(fd, _FITHAW)
        return True
    except OSError as error:
        if error.errno == errno.EINVAL:
            return False
        raise


def _mount_id_for_fd(fd: int) -> str:
    path = Path(f"/proc/self/fdinfo/{fd}")
    try:
        lines = path.read_text(encoding="ascii").splitlines()
    except OSError as error:
        raise ValueError("cannot inspect pinned mount descriptor") from error
    values = [line.split(":", 1)[1].strip() for line in lines if line.startswith("mnt_id:")]
    if len(values) != 1 or not values[0].isdigit() or values[0] == "0":
        raise ValueError("pinned mount descriptor has no unique mount ID")
    return values[0]


def _manifest_digest(entries: list[dict]) -> str:
    payload = json.dumps(
        entries, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _manifest_name(run_id: str) -> str:
    return f"{run_id}.recovery-snapshot-manifest.json"


def _snapshot_path(workspace_path: str, run_id: str) -> Path:
    workspace = Path(workspace_path)
    return workspace.parent / f".{workspace.name}.recovery-snapshot.{run_id}"


def _validate_manifest(value: object, run_id: str, run_token: str, destination: Path) -> list[dict]:
    required = {
        "schema_version", "run_id", "run_token", "snapshot_path",
        "entries", "manifest_sha256",
    }
    if not isinstance(value, dict) or set(value) != required:
        raise ValueError("recovery snapshot manifest has an invalid schema")
    entries = value["entries"]
    if (
        value["schema_version"] != 1
        or value["run_id"] != run_id
        or value["run_token"] != run_token
        or value["snapshot_path"] != str(destination)
        or not isinstance(entries, list)
        or value["manifest_sha256"] != _manifest_digest(entries)
    ):
        raise ValueError("recovery snapshot manifest identity or digest is invalid")
    return entries


def _read_manifest(state_dir_fd: int, name: str, run_id: str, run_token: str, destination: Path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(name, flags, dir_fd=state_dir_fd)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
            or (os.geteuid() == 0 and info.st_uid != 0)
        ):
            raise ValueError("recovery snapshot manifest is not a protected regular file")
        chunks = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        try:
            value = json.loads(b"".join(chunks).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("recovery snapshot manifest is corrupt") from error
        return _validate_manifest(value, run_id, run_token, destination)
    finally:
        os.close(fd)


def _publish_manifest(state_dir_fd: int, name: str, run_id: str, run_token: str,
                      destination: Path, entries: list[dict]) -> None:
    value = {
        "schema_version": 1,
        "run_id": run_id,
        "run_token": run_token,
        "snapshot_path": str(destination),
        "entries": entries,
        "manifest_sha256": _manifest_digest(entries),
    }
    payload = (json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":")) + "\n").encode("utf-8")
    temp_name, fd = helper._create_unique_temp(state_dir_fd, f".{name}.tmp-")
    try:
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write while publishing recovery manifest")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        # link() is exclusive: an interrupted/competing publication is never
        # overwritten. The caller re-reads and validates an existing manifest.
        os.link(temp_name, name, src_dir_fd=state_dir_fd,
                dst_dir_fd=state_dir_fd, follow_symlinks=False)
        os.fsync(state_dir_fd)
    finally:
        try:
            os.unlink(temp_name, dir_fd=state_dir_fd)
        except FileNotFoundError:
            pass


def _assert_snapshot_unreserved(state_dir_fd: int, run_id: str, destination: Path) -> None:
    for name in sorted(os.listdir(state_dir_fd)):
        if not name.endswith(".json") or name.endswith(".recovery-snapshot-manifest.json"):
            continue
        other_run = name[:-5]
        if other_run == run_id:
            continue
        if not helper._RUN_ID.fullmatch(other_run):
            raise ValueError("workspace ownership inventory contains an invalid journal name")
        other = helper._read_journal_at(state_dir_fd, other_run)
        other_identity = other["identity"]
        reserved_paths = {
            other_identity["workspace"]["path"],
            other_identity["image"]["path"],
            str(_snapshot_path(other_identity["workspace"]["path"], other_run)),
        }
        for category in ("snapshot", "displaced"):
            record = other_identity.get(category)
            if record is not None:
                reserved_paths.add(record["path"])
        if str(destination) in reserved_paths:
            raise ValueError("recovery snapshot path is reserved by another run")


def _verify_snapshot_directory(parent_fd: int, destination: Path) -> dict:
    name = destination.name
    fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
    try:
        info = os.fstat(fd)
        parent = os.fstat(parent_fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_dev != parent.st_dev:
            raise ValueError("recovery snapshot is not a directory on the pinned parent filesystem")
        os.fsync(fd)
        os.fsync(parent_fd)
        return {"path": str(destination), "device": info.st_dev, "inode": info.st_ino}
    finally:
        os.close(fd)


def _verify_live_mount(mount_fd: int, target: Path, loop: dict, generation: dict,
                       mount_observer: Callable) -> dict:
    info = os.fstat(mount_fd)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("pinned recovery mount root is not a directory")
    if os.major(info.st_dev) != loop["major"] or os.minor(info.st_dev) != loop["minor"]:
        raise ValueError("pinned recovery mount root is not on the recorded loop device")
    mount_id = _mount_id_for_fd(mount_fd)
    if mount_id != generation["mount_id"]:
        raise ValueError("pinned recovery mount ID differs from the latest journal generation")
    observation = mount_observer(target, loop)
    expected = {
        "mount_id": generation["mount_id"],
        "mount_namespace_device": generation["mount_namespace_device"],
        "mount_namespace_inode": generation["mount_namespace_inode"],
        "target": generation["target"],
        "filesystem": generation["filesystem"],
        "source": generation["source"],
        "major": generation["major"],
        "minor": generation["minor"],
    }
    if any(observation.get(key) != value for key, value in expected.items()):
        raise ValueError("live recovery mount differs from the exact journal generation")
    return observation


def freeze_and_snapshot_recovery_workspace(
    state_dir: Path,
    run_id: str,
    *,
    systemd_runner=None,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    workspace_verifier: Callable = helper.verify_workspace_identity,
    image_verifier: Callable = helper.verify_image_identity,
    loop_opener: Callable = helper.open_recorded_loop_device,
    loop_verifier: Callable = helper.verify_loop_attachment,
    lease_verifier: Callable = systemd_lease.verify_watchdog_lease_stopped,
    candidate_inspector: Callable = candidate_process_scope.inspect_candidate_scope,
    mount_observer: Callable = helper.observe_mount_namespace,
    inventory: Callable = workspace_snapshot.inventory_tree,
    snapshot_creator: Callable = workspace_snapshot.create_verified_snapshot,
    snapshot_verifier: Callable = workspace_snapshot.verify_snapshot,
    syncfs_fn: Callable = _syncfs,
    ioctl_fn: Callable = _ioctl,
    open_fn: Callable = os.open,
    mounted_owner_uid: int | None = None,
    stage_observer: Callable[[str], None] | None = None,
) -> dict:
    """Freeze the exact normal or recovery mount and persist a verified snapshot."""
    _observe_stage(stage_observer, "validate_run_id")
    if not isinstance(run_id, str) or not helper._RUN_ID.fullmatch(run_id):
        raise ValueError("a valid run identifier is required")
    if systemd_runner is None:
        import subprocess
        systemd_runner = subprocess.run

    _observe_stage(stage_observer, "acquire_ownership_lock")
    with helper.workspace_ownership_lock(state_dir) as ownership_dir_fd:
        _observe_stage(stage_observer, "acquire_lifecycle_lock")
        with helper.lifecycle_session(state_dir, run_id) as session:
            _observe_stage(stage_observer, "read_journal")
            journal = session.read()
            _observe_stage(stage_observer, "validate_journal")
            if journal.get("schema_version") != 8 or journal.get("run_id") != run_id:
                raise ValueError("recovery freeze/snapshot requires the exact schema-v8 journal")
            state = journal.get("state")
            normal_states = {
                "lease_stopped", "freeze_intent", "frozen", "snapshot_copying",
            }
            recovery_states = {
                "recovery_mounted", "recovery_freeze_intent",
                "recovery_frozen", "recovery_snapshot_copying",
            }
            normal = state in normal_states
            if mounted_owner_uid is not None and not normal:
                raise ValueError("launcher ownership requires normal finalization")
            if not normal and state not in recovery_states:
                raise ValueError("journal is not at a retryable normal/recovery freeze/snapshot boundary")
            prefix = "" if normal else "recovery_"
            mounted_state = "lease_stopped" if normal else "recovery_mounted"
            freeze_intent_state = f"{prefix}freeze_intent"
            frozen_state = f"{prefix}frozen"
            copying_state = f"{prefix}snapshot_copying"
            verified_state = f"{prefix}snapshot_verified"
            identity = journal["identity"]
            workspace = identity["workspace"]
            image = identity["image"]
            loop = identity["loop"]
            lease = identity["lease"]
            history = identity["mount_history"]
            candidate = identity["candidate"]
            if (
                not isinstance(loop, dict) or not isinstance(lease, dict)
                or not isinstance(history, list) or not history
                or identity["current_mount"] != len(history)
                or identity["snapshot"] is not None
            ):
                raise ValueError("journal lacks a complete current mount identity")
            if normal and len(history) != 1:
                raise ValueError("normal finalization requires the immutable initial mount generation")
            if normal and candidate is not None and state not in {
                "lease_stopped", "freeze_intent", "frozen", "snapshot_copying",
            }:
                raise ValueError("candidate must be durably stopped before normal snapshot")
            generation = history[-1]
            destination = _snapshot_path(workspace["path"], run_id)
            if destination.parent != Path(workspace["path"]).parent:
                raise ValueError("recovery snapshot must be an external sibling of the workspace")

            _observe_stage(stage_observer, "verify_workspace_ownership")
            helper.assert_workspace_unowned(
                ownership_dir_fd, run_id, workspace["path"], image["path"],
                workspace, image,
            )
            _observe_stage(stage_observer, "verify_snapshot_reservation")
            _assert_snapshot_unreserved(ownership_dir_fd, run_id, destination)
            _observe_stage(stage_observer, "verify_lease_identity")
            expected_lease = systemd_lease.systemd_lease_identity(run_id, journal["run_token"])
            if lease != expected_lease:
                raise ValueError("watchdog lease pair differs from the exact run identity")

            # The original mountpoint inode is hidden while mounted. Pin and
            # verify its parent, then prove the mounted root by mount ID/device.
            parent_fd = target_fd = mount_fd = state_fd = loop_attachment = None
            frozen = False
            verified_snapshot = False
            try:
                _observe_stage(stage_observer, "open_workspace_target")
                parent_fd, target_fd, _ = helper._open_workspace_target(
                    Path(workspace["path"]), workspace, verify_target_identity=False,
                    mounted_owner_uid=mounted_owner_uid,
                )
                _observe_stage(stage_observer, "verify_parent_identity")
                workspace_verifier_result = os.fstat(parent_fd)
                if (workspace_verifier_result.st_dev, workspace_verifier_result.st_ino) != (
                    workspace["parent_device"], workspace["parent_inode"]
                ):
                    raise ValueError("workspace parent identity changed")
                _observe_stage(stage_observer, "verify_image_identity")
                image_verifier(Path(image["path"]), image)
                _observe_stage(stage_observer, "open_loop_device")
                loop_attachment = loop_opener(journal)
                _observe_stage(stage_observer, "verify_loop_attachment")
                live_loop = loop_verifier(loop_attachment, {
                    "device": image["device"], "inode": image["inode"], "size": image["size"],
                })
                if live_loop != loop:
                    raise ValueError("live loop attachment differs from immutable journal identity")
                _observe_stage(stage_observer, "verify_watchdog_quiescence")
                lease_observation = lease_verifier(
                    lease, run_id, journal["run_token"], runner=systemd_runner
                )
                if lease_observation.get("stopped") is not True or lease_observation.get("pending_jobs") != []:
                    raise ValueError("watchdog lease is not proven quiescent")
                candidate_observation = None
                if candidate is not None:
                    _observe_stage(stage_observer, "inspect_candidate_quiescence")
                    candidate_observation = candidate_inspector(
                        candidate, run_id, journal["run_token"],
                        cgroup_root=cgroup_root, runner=systemd_runner,
                    )
                    if (
                        candidate_observation.get("active_state") != "inactive"
                        or candidate_observation.get("sub_state") != "dead"
                        or candidate_observation.get("populated") is not False
                        or candidate_observation.get("empty") is not True
                    ):
                        raise ValueError("candidate process scope is not proven quiescent and empty")

                _observe_stage(stage_observer, "open_mounted_root")
                mount_fd = open_fn(
                    workspace["path"], _MOUNT_ROOT_FLAGS
                )
                _observe_stage(stage_observer, "verify_initial_live_mount")
                mount_observation = _verify_live_mount(
                    mount_fd, Path(workspace["path"]), loop, generation, mount_observer
                )
                # Reuse the directory inode protected by the global ownership lock.
                _observe_stage(stage_observer, "duplicate_state_directory")
                state_fd = os.dup(ownership_dir_fd)

                # A retry may have died after the kernel freeze but before the
                # journal advanced, or after snapshot creation. Revalidate the
                # mount first, then safely thaw before establishing a fresh
                # write barrier. EINVAL means already thawed; other errors block.
                if state in {freeze_intent_state, frozen_state, copying_state}:
                    _observe_stage(stage_observer, "cleanup_thaw")
                    _thaw_if_frozen(mount_fd, ioctl_fn)
                _observe_stage(stage_observer, "sync_filesystem")
                if state == mounted_state:
                    syncfs_fn(mount_fd)
                    _observe_stage(stage_observer, "persist_freeze_intent")
                    session.transition(mounted_state, freeze_intent_state)
                    journal = session.read()
                    if journal["state"] != freeze_intent_state:
                        raise RuntimeError("freeze intent was not durably verified")
                else:
                    syncfs_fn(mount_fd)

                # Revalidate the exact mount immediately before the write barrier.
                _observe_stage(stage_observer, "verify_mount_before_freeze")
                _verify_live_mount(mount_fd, Path(workspace["path"]), loop, generation, mount_observer)
                _observe_stage(stage_observer, "freeze_filesystem")
                ioctl_fn(mount_fd, _FIFREEZE)
                frozen = True
                if state in {mounted_state, freeze_intent_state}:
                    _observe_stage(stage_observer, "persist_frozen_state")
                    session.transition(freeze_intent_state, frozen_state)
                    journal = session.read()
                    if journal["state"] != frozen_state:
                        raise RuntimeError("frozen state was not durably verified")

                manifest_name = _manifest_name(run_id)
                _observe_stage(stage_observer, "read_source_manifest")
                entries = _read_manifest(
                    state_fd, manifest_name, run_id, journal["run_token"], destination
                )
                manifest_preexisting = entries is not None
                if state in {mounted_state, freeze_intent_state} and manifest_preexisting:
                    raise ValueError("source manifest exists before the durable frozen boundary")
                if state == copying_state and not manifest_preexisting:
                    raise ValueError("retryable snapshot-copy state has no durable source manifest")
                _observe_stage(stage_observer, "inventory_source")
                owner_options = {"ownership": True} if mounted_owner_uid is not None else {}
                current_entries = inventory(Path(workspace["path"]), **owner_options)
                if entries is None:
                    # A destination without a previously published manifest is
                    # not evidence of an interrupted copy and must never be adopted.
                    try:
                        os.stat(destination.name, dir_fd=parent_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        raise ValueError("snapshot destination exists without a durable source manifest")
                    entries = current_entries
                    _observe_stage(stage_observer, "publish_source_manifest")
                    _publish_manifest(
                        state_fd, manifest_name, run_id, journal["run_token"],
                        destination, entries,
                    )
                    entries = _read_manifest(
                        state_fd, manifest_name, run_id, journal["run_token"], destination
                    )
                _observe_stage(stage_observer, "verify_source_manifest")
                if entries != current_entries:
                    raise ValueError("frozen workspace differs from its durable source manifest")

                if journal["state"] == frozen_state:
                    _observe_stage(stage_observer, "persist_snapshot_copy_intent")
                    session.transition(frozen_state, copying_state)
                    journal = session.read()
                    if journal["state"] != copying_state:
                        raise RuntimeError("snapshot-copy intent was not durably verified")

                # Existing destinations are never overwritten or removed. A
                # complete interrupted copy may be accepted only if it matches
                # the durable source manifest exactly.
                _observe_stage(stage_observer, "inspect_snapshot_destination")
                try:
                    os.stat(destination.name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    _observe_stage(stage_observer, "create_snapshot")
                    if mounted_owner_uid is None:
                        snapshot_creator(Path(workspace["path"]), destination)
                    else:
                        snapshot_creator(Path(workspace["path"]), destination,
                                         mounted_owner_uid=mounted_owner_uid)
                else:
                    if state != copying_state or not manifest_preexisting:
                        raise ValueError("snapshot destination exists outside a retryable copy boundary")
                    snapshot_verifier(entries, destination)
                _observe_stage(stage_observer, "verify_snapshot")
                snapshot_verifier(entries, destination)
                _observe_stage(stage_observer, "verify_snapshot_directory")
                snapshot_identity = _verify_snapshot_directory(parent_fd, destination)
                # Recheck source while still frozen; no writer can change it.
                _observe_stage(stage_observer, "verify_frozen_source")
                if inventory(Path(workspace["path"]), **owner_options) != entries:
                    raise ValueError("frozen workspace changed during recovery snapshot")
                _observe_stage(stage_observer, "verify_final_live_mount")
                _verify_live_mount(mount_fd, Path(workspace["path"]), loop, generation, mount_observer)

                # Release the write barrier before declaring snapshot success.
                _observe_stage(stage_observer, "thaw_filesystem")
                _thaw_if_frozen(mount_fd, ioctl_fn)
                frozen = False
                _observe_stage(stage_observer, "persist_snapshot_verified")
                completed = session.transition(
                    copying_state,
                    verified_state,
                    {"snapshot": snapshot_identity},
                )
                _observe_stage(stage_observer, "verify_snapshot_verified_journal")
                verified = session.read()
                if (
                    verified["state"] != verified_state
                    or verified["revision"] != completed["revision"]
                    or verified["identity"]["snapshot"] != snapshot_identity
                    or verified["identity"]["current_mount"] != len(history)
                ):
                    raise RuntimeError("verified snapshot was not durably recorded")
                verified_snapshot = True
                return {
                    "run_id": run_id,
                    "state": verified["state"],
                    "revision": verified["revision"],
                    "snapshot": snapshot_identity,
                    "mount": mount_observation,
                    "lease": lease_observation,
                    "candidate_scope": candidate_observation,
                    "filesystem_thawed": True,
                }
            finally:
                thaw_error = None
                if frozen and mount_fd is not None:
                    try:
                        _thaw_if_frozen(mount_fd, ioctl_fn)
                    except BaseException as error:
                        thaw_error = error
                # Do not replace a failed operation with successful cleanup diagnostics.
                if verified_snapshot:
                    _observe_stage(stage_observer, "close_descriptors")
                for descriptor in (state_fd, mount_fd, target_fd, parent_fd):
                    if descriptor is not None:
                        os.close(descriptor)
                if loop_attachment is not None:
                    if verified_snapshot:
                        _observe_stage(stage_observer, "close_loop_attachment")
                    loop_attachment.close()
                if thaw_error is not None:
                    raise RuntimeError("failed to release the recovery filesystem freeze") from thaw_error
