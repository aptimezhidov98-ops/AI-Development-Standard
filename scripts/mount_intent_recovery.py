"""Fail-closed reconciliation of a schema-v8 initial mount_intent."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from scripts import (
    ext4_workspace_helper,
    loop_attachment_recovery,
    mount_namespace_witness,
)


def _verify_workspace_parent_identity(workspace: dict) -> None:
    """Verify the durable parent identity even when a mount covers the target."""
    target = Path(workspace["path"])
    parent_fd = ext4_workspace_helper._open_directory_path(target.parent)
    try:
        info = os.fstat(parent_fd)
        if (info.st_dev, info.st_ino) != (
            workspace["parent_device"], workspace["parent_inode"]
        ):
            raise ValueError("workspace parent directory identity changed")
    finally:
        os.close(parent_fd)


def _target_mount_records(mountinfo: str, target: str) -> list[dict]:
    """Parse exact-target mount records and reject malformed target entries."""
    records = []
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue
        decoded_target = (
            fields[4]
            .replace("\\040", " ")
            .replace("\\011", "\t")
            .replace("\\012", "\n")
            .replace("\\134", "\\")
        )
        if decoded_target != target:
            continue
        parsed = ext4_workspace_helper._mountinfo_records_for_target(line, target)
        if len(parsed) != 1:
            raise ValueError("mountinfo contains a malformed record for the exact workspace target")
        if not parsed[0]["mount_id"].isdecimal():
            raise ValueError("mountinfo contains an invalid mount identifier for the workspace target")
        records.extend(parsed)
    return records


def _validate_mount_record(record: dict, target: str, loop: dict) -> None:
    expected = {
        "target": target,
        "filesystem": "ext4",
        "source": loop["path"],
        "major": loop["major"],
        "minor": loop["minor"],
    }
    if any(record.get(key) != value for key, value in expected.items()):
        raise ValueError("existing workspace mount does not match the exact ext4 loop identity")


def _validate_observation(
    observation: dict,
    expected_mount: dict,
    witness: dict,
) -> None:
    if not isinstance(observation, dict):
        raise ValueError("mount namespace observer returned an invalid result")
    required = (
        "mount_id", "target", "filesystem", "source", "major", "minor",
        "mount_namespace_device", "mount_namespace_inode",
    )
    if any(key not in observation for key in required):
        raise ValueError("mount namespace observation is incomplete")
    if any(observation.get(key) != value for key, value in expected_mount.items()):
        raise ValueError("mount namespace observation differs from the exact workspace and loop device")
    if (
        observation["mount_namespace_device"] != witness["namespace_device"]
        or observation["mount_namespace_inode"] != witness["namespace_inode"]
    ):
        raise ValueError("observed mount is not in the witnessed mount namespace")


def reconcile_initial_mount_intent(
    state_dir: Path,
    run_id: str,
    workspace: Path,
    image: Path,
    byte_limit: int,
    inode_limit: int,
    *,
    dev_root: Path = Path("/dev"),
    sysfs_root: Path = Path("/sys"),
    mountinfo_path: Path = Path("/proc/thread-self/mountinfo"),
    namespace_path: Path = Path("/proc/thread-self/ns/mnt"),
    namespace_capturer: Callable = mount_namespace_witness.capture_namespace_identity,
    witness_reader: Callable = mount_namespace_witness.read_witness_at,
    image_verifier: Callable = ext4_workspace_helper.verify_image_identity,
    loop_discoverer: Callable = loop_attachment_recovery.discover_unique_loop_attachment,
    loop_verifier: Callable = ext4_workspace_helper.verify_loop_attachment,
    workspace_verifier: Callable = ext4_workspace_helper.verify_workspace_identity,
    target_opener: Callable = ext4_workspace_helper._open_workspace_target,
    mountinfo_reader: Callable | None = None,
    mount_operation: Callable = ext4_workspace_helper._mount_ext4_at_fd,
    mount_observer: Callable = ext4_workspace_helper.observe_mount_namespace,
    close_fd: Callable = os.close,
) -> dict:
    """Adopt an exact witnessed mount or retry it only in that same namespace.

    The ownership lock is always acquired before the per-run lifecycle lock.
    An existing mount is never stacked. Ambiguous evidence is a hard failure;
    a mount created before an observation/journal failure is left untouched for
    the next pass to inspect and adopt.
    """
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("a valid run identifier is required")
    if type(byte_limit) is not int or type(inode_limit) is not int:
        raise ValueError("workspace byte and inode limits must be integers")

    workspace = Path(workspace)
    image = Path(image)
    mountinfo_path = Path(mountinfo_path)
    namespace_path = Path(namespace_path)
    mountinfo_reader = mountinfo_reader or (
        lambda path: Path(path).read_text(encoding="utf-8")
    )

    if (
        not workspace.is_absolute()
        or str(workspace) != os.path.abspath(os.fspath(workspace))
        or workspace.name in {"", ".", ".."}
        or not image.is_absolute()
        or str(image) != os.path.abspath(os.fspath(image))
        or image.name in {"", ".", ".."}
    ):
        raise ValueError("workspace and image paths must be canonical absolute paths")

    attachment = None
    parent_fd = None
    target_fd = None
    try:
        with ext4_workspace_helper.workspace_ownership_lock(state_dir) as ownership_dir_fd:
            with ext4_workspace_helper.lifecycle_session(state_dir, run_id) as session:
                journal = session.read()
                if journal.get("schema_version") != 8 or journal.get("run_id") != run_id:
                    raise ValueError("initial mount recovery requires the exact schema-v8 run journal")
                if journal.get("state") != "mount_intent":
                    raise ValueError("journal is not at the initial mount_intent recovery boundary")
    
                identity = journal.get("identity")
                if not isinstance(identity, dict):
                    raise ValueError("mount-intent journal identity is missing")
                workspace_identity = identity.get("workspace")
                image_identity = identity.get("image")
                loop_identity = identity.get("loop")
                if (
                    not isinstance(workspace_identity, dict)
                    or not isinstance(image_identity, dict)
                    or not isinstance(loop_identity, dict)
                    or identity.get("mount_history") != []
                    or identity.get("current_mount") is not None
                ):
                    raise ValueError("mount-intent journal lacks exact initial workspace, image, or loop identity")
                if (
                    workspace_identity.get("path") != str(workspace)
                    or image_identity.get("path") != str(image)
                    or image_identity.get("byte_limit") != byte_limit
                    or image_identity.get("inode_limit") != inode_limit
                ):
                    raise ValueError("requested workspace/image limits differ from the durable journal")
    
                ext4_workspace_helper.assert_workspace_unowned(
                    ownership_dir_fd,
                    run_id,
                    workspace_identity["path"],
                    image_identity["path"],
                    workspace_identity,
                    image_identity,
                )
    
                # The mountinfo read below is authoritative only after this exact
                # process has proved it is still in the namespace persisted pre-mount.
                namespace = namespace_capturer(namespace_path)
                if not isinstance(namespace, dict) or set(namespace) != {"device", "inode"}:
                    raise ValueError("current mount namespace identity is unavailable")
                witness = witness_reader(ownership_dir_fd, journal, namespace)
                if witness is None:
                    raise ValueError(
                        "mount_intent has no durable namespace witness; operator review required"
                    )
                if (
                    witness.get("namespace_device") != namespace["device"]
                    or witness.get("namespace_inode") != namespace["inode"]
                ):
                    raise ValueError("current process is not in the witnessed mount namespace")
    
                _verify_workspace_parent_identity(workspace_identity)
                image_verifier(image, image_identity)
    
                mountinfo = mountinfo_reader(mountinfo_path)
                records = _target_mount_records(mountinfo, str(workspace))
                if len(records) > 1:
                    raise ValueError("multiple or duplicate mounts occupy the exact workspace target")
                already_mounted = bool(records)
                if already_mounted:
                    _validate_mount_record(records[0], str(workspace), loop_identity)
                else:
                    # The underlying target inode is visible only while vacant.
                    # When occupied, its original identity is bound by the durable
                    # pre-mount witness and the exact mount record in that namespace.
                    observed_workspace = workspace_verifier(
                        workspace, workspace_identity, mountinfo_path
                    )
                    if observed_workspace != workspace_identity:
                        raise ValueError("workspace target identity differs from the durable journal")
    
                image_verifier(image, image_identity)
                attachment = loop_discoverer(
                    image,
                    {
                        "device": image_identity["device"],
                        "inode": image_identity["inode"],
                        "size": image_identity["size"],
                    },
                    dev_root,
                    sysfs_root,
                )
                observed_loop = loop_verifier(
                    attachment,
                    {
                        "device": image_identity["device"],
                        "inode": image_identity["inode"],
                        "size": image_identity["size"],
                    },
                    sysfs_root,
                )
                if observed_loop != loop_identity or attachment.journal_identity() != loop_identity:
                    raise ValueError("unique live loop attachment differs from the exact journal identity")
    
                expected_mount = {
                    "target": str(workspace),
                    "filesystem": "ext4",
                    "source": loop_identity["path"],
                    "major": loop_identity["major"],
                    "minor": loop_identity["minor"],
                }
    
                if already_mounted:
                    observation = mount_observer(
                        workspace,
                        loop_identity,
                        mountinfo_path=mountinfo_path,
                        namespace_path=namespace_path,
                    )
                    _validate_observation(observation, expected_mount, witness)
                    if any(observation.get(key) != records[0].get(key) for key in (
                        "mount_id", "target", "filesystem", "source", "major", "minor"
                    )):
                        raise ValueError("mountinfo changed during exact-namespace mount adoption")
                else:
                    parent_fd, target_fd, target_identity = target_opener(
                        workspace, workspace_identity
                    )
                    if target_identity != (
                        workspace_identity["target_device"], workspace_identity["target_inode"]
                    ):
                        raise ValueError("pinned workspace target identity differs from the durable journal")
                    # Close the observation-to-side-effect race as far as the
                    # kernel interface permits: re-read exact target occupancy
                    # immediately before mounting through the pinned target fd.
                    if _target_mount_records(
                        mountinfo_reader(mountinfo_path), str(workspace)
                    ):
                        raise ValueError("workspace target became occupied before the retry mount")
                    mount_operation(loop_identity["path"], target_fd)
                    try:
                        observation = mount_observer(
                            workspace,
                            loop_identity,
                            mountinfo_path=mountinfo_path,
                            namespace_path=namespace_path,
                        )
                        _validate_observation(observation, expected_mount, witness)
                    except Exception as error:
                        raise RuntimeError(
                            "mount side effect occurred but exact namespace observation failed; "
                            "the mount was left untouched for reconciliation"
                        ) from error
    
                # Recheck immutable storage identities after the kernel observation,
                # then append generation one exactly once.
                image_verifier(image, image_identity)
                loop_after = loop_verifier(
                    attachment,
                    {
                        "device": image_identity["device"],
                        "inode": image_identity["inode"],
                        "size": image_identity["size"],
                    },
                    sysfs_root,
                )
                if loop_after != loop_identity:
                    raise ValueError("loop attachment changed during initial mount reconciliation")
    
                try:
                    recorded = session.record_initial_mount(observation)
                except Exception as error:
                    raise RuntimeError(
                        "mount was verified but generation-one journalization failed; "
                        "the mount was left untouched for reconciliation"
                    ) from error
                verified = session.read()
                if (
                    verified.get("state") != "mounted"
                    or verified.get("revision") != recorded.get("revision")
                    or verified.get("identity", {}).get("current_mount") != 1
                    or len(verified.get("identity", {}).get("mount_history", [])) != 1
                    or verified["identity"]["mount_history"][0].get("mount_id") != observation.get("mount_id")
                ):
                    raise RuntimeError("initial mount generation was not durably verified")
    
                return {
                    "run_id": run_id,
                    "state": "mounted",
                    "revision": verified["revision"],
                    "mount_generation": 1,
                    "mount": observation,
                    "loop": loop_after,
                    "adopted_existing_mount": already_mounted,
                }
    # The lock contexts above own their descriptors. These are only the
    # target-parent and target handles opened for a vacant-target retry.
    finally:
        try:
            if target_fd is not None:
                close_fd(target_fd)
        finally:
            try:
                if parent_fd is not None:
                    close_fd(parent_fd)
            finally:
                if attachment is not None:
                    attachment.close()


def verify_recorded_initial_mount_at(
    state_dir_fd: int,
    session,
    workspace: Path,
    image: Path,
    byte_limit: int,
    inode_limit: int,
    *,
    dev_root: Path = Path("/dev"),
    sysfs_root: Path = Path("/sys"),
    mountinfo_path: Path = Path("/proc/thread-self/mountinfo"),
    namespace_path: Path = Path("/proc/thread-self/ns/mnt"),
    namespace_capturer: Callable = mount_namespace_witness.capture_namespace_identity,
    witness_reader: Callable = mount_namespace_witness.read_initial_mount_witness_at,
    image_verifier: Callable = ext4_workspace_helper.verify_image_identity,
    loop_discoverer: Callable = loop_attachment_recovery.discover_unique_loop_attachment,
    loop_verifier: Callable = ext4_workspace_helper.verify_loop_attachment,
    mountinfo_reader: Callable | None = None,
    mount_observer: Callable = ext4_workspace_helper.observe_mount_namespace,
) -> dict:
    """Read-only verify generation one while the caller holds both lifecycle locks.

    This gate is required before arming or reconciling the systemd watchdog.
    It proves the exact namespace, durable pre-mount witness, image, unique
    loop attachment, and current ext4 mount all still describe generation one.
    """
    workspace = Path(workspace)
    image = Path(image)
    mountinfo_path = Path(mountinfo_path)
    namespace_path = Path(namespace_path)
    mountinfo_reader = mountinfo_reader or (
        lambda path: Path(path).read_text(encoding="utf-8")
    )

    journal = session.read()
    state = journal.get("state")
    if (
        journal.get("schema_version") != 8
        or state not in {"mounted", "lease_arm_intent", "lease_armed"}
    ):
        raise ValueError("recorded initial mount verification requires a mounted or lease state")
    identity = journal.get("identity")
    if not isinstance(identity, dict):
        raise ValueError("recorded initial mount journal identity is missing")
    workspace_identity = identity.get("workspace")
    image_identity = identity.get("image")
    loop_identity = identity.get("loop")
    history = identity.get("mount_history")
    if (
        not isinstance(workspace_identity, dict)
        or not isinstance(image_identity, dict)
        or not isinstance(loop_identity, dict)
        or not isinstance(history, list)
        or len(history) != 1
        or identity.get("current_mount") != 1
        or workspace_identity.get("path") != str(workspace)
        or image_identity.get("path") != str(image)
        or image_identity.get("byte_limit") != byte_limit
        or image_identity.get("inode_limit") != inode_limit
    ):
        raise ValueError("recorded workspace does not contain the exact initial mount generation")
    generation = history[0]
    ext4_workspace_helper.assert_workspace_unowned(
        state_dir_fd,
        journal["run_id"],
        workspace_identity["path"],
        image_identity["path"],
        workspace_identity,
        image_identity,
    )

    namespace = namespace_capturer(namespace_path)
    if not isinstance(namespace, dict) or set(namespace) != {"device", "inode"}:
        raise ValueError("current mount namespace identity is unavailable")
    witness = witness_reader(state_dir_fd, journal, namespace)
    if witness is None:
        raise ValueError("initial mount namespace witness is missing; operator review required")
    if (
        generation.get("mount_namespace_device") != witness["namespace_device"]
        or generation.get("mount_namespace_inode") != witness["namespace_inode"]
    ):
        raise ValueError("mount generation one does not match the durable namespace witness")

    _verify_workspace_parent_identity(workspace_identity)
    image_verifier(image, image_identity)
    mountinfo = mountinfo_reader(mountinfo_path)
    records = _target_mount_records(mountinfo, str(workspace))
    if len(records) != 1:
        raise ValueError("recorded initial workspace mount is missing or ambiguous")
    _validate_mount_record(records[0], str(workspace), loop_identity)
    for key in ("mount_id", "target", "filesystem", "source", "major", "minor"):
        if records[0].get(key) != generation.get(key):
            raise ValueError("live mountinfo differs from journaled mount generation one")

    attachment = None
    try:
        attachment = loop_discoverer(
            image,
            {
                "device": image_identity["device"],
                "inode": image_identity["inode"],
                "size": image_identity["size"],
            },
            dev_root,
            sysfs_root,
        )
        observed_loop = loop_verifier(
            attachment,
            {
                "device": image_identity["device"],
                "inode": image_identity["inode"],
                "size": image_identity["size"],
            },
            sysfs_root,
        )
        if observed_loop != loop_identity or attachment.journal_identity() != loop_identity:
            raise ValueError("live unique loop attachment differs from mount generation one")

        expected_mount = {
            "target": str(workspace),
            "filesystem": "ext4",
            "source": loop_identity["path"],
            "major": loop_identity["major"],
            "minor": loop_identity["minor"],
        }
        observation = mount_observer(
            workspace,
            loop_identity,
            mountinfo_path=mountinfo_path,
            namespace_path=namespace_path,
        )
        _validate_observation(observation, expected_mount, witness)
        for key in ("mount_id", "target", "filesystem", "source", "major", "minor"):
            if observation.get(key) != generation.get(key):
                raise ValueError("observed mount differs from journaled mount generation one")

        image_verifier(image, image_identity)
        loop_after = loop_verifier(
            attachment,
            {
                "device": image_identity["device"],
                "inode": image_identity["inode"],
                "size": image_identity["size"],
            },
            sysfs_root,
        )
        if loop_after != loop_identity:
            raise ValueError("loop attachment changed during initial mount verification")
        if session.read() != journal:
            raise RuntimeError("workspace journal changed during read-only initial mount verification")
        return {
            "run_id": journal["run_id"],
            "state": state,
            "mount_generation": 1,
            "mount": observation,
            "loop": loop_after,
            "witness": witness,
        }
    finally:
        if attachment is not None:
            attachment.close()
