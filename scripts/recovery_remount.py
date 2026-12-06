"""Fail-closed schema-v8 recovery remount actor."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Callable

from scripts import candidate_process_scope, ext4_workspace_helper, systemd_lease


def remount_recovery_workspace(
    state_dir: Path,
    run_id: str,
    *,
    systemd_runner=subprocess.run,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    workspace_verifier: Callable = ext4_workspace_helper.verify_workspace_identity,
    image_verifier: Callable = ext4_workspace_helper.verify_image_identity,
    loop_opener: Callable = ext4_workspace_helper.open_recorded_loop_device,
    loop_verifier: Callable = ext4_workspace_helper.verify_loop_attachment,
    target_opener: Callable = ext4_workspace_helper._open_workspace_target,
    mount_absence_verifier: Callable = ext4_workspace_helper.verify_mount_absent_in_namespace,
    lease_verifier: Callable = systemd_lease.verify_watchdog_lease_stopped,
    candidate_inspector: Callable = candidate_process_scope.inspect_candidate_scope,
    mount_operation: Callable = ext4_workspace_helper._mount_ext4_at_fd,
    mount_observer: Callable = ext4_workspace_helper.observe_mount_namespace,
    close_fd: Callable = os.close,
) -> dict:
    """Mount only the journal-recorded loop device at the pinned schema-v8 target.

    All inspection evidence is freshly reacquired under the state-directory
    ownership lock and per-run lifecycle lock. The actor never allocates,
    configures, detaches, or substitutes a loop device. If a failure occurs
    after the kernel mount side effect, it leaves recovery_mount_intent durable
    and does not attempt an unverified rollback; the next pass must observe the
    mount and reconcile or block.
    """
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("a valid run identifier is required")

    with ext4_workspace_helper.workspace_ownership_lock(state_dir) as ownership_dir_fd:
        with ext4_workspace_helper.lifecycle_session(state_dir, run_id) as session:
            journal = session.read()
            if journal.get("schema_version") != 8 or journal.get("run_id") != run_id:
                raise ValueError("recovery remount requires the exact schema-v8 run journal")
            if journal.get("state") not in {"recovery_inspected", "recovery_mount_intent"}:
                raise ValueError("journal is not at a retryable recovery remount boundary")

            identity = journal.get("identity")
            if not isinstance(identity, dict):
                raise ValueError("recovery journal identity is missing")
            workspace = identity.get("workspace")
            image = identity.get("image")
            loop = identity.get("loop")
            lease = identity.get("lease")
            history = identity.get("mount_history")
            if (
                not isinstance(workspace, dict)
                or not isinstance(image, dict)
                or not isinstance(loop, dict)
                or not isinstance(lease, dict)
                or not isinstance(history, list)
                or not history
                or identity.get("current_mount") is not None
            ):
                raise ValueError("recovery journal lacks a complete unmounted resource identity")

            ext4_workspace_helper.assert_workspace_unowned(
                ownership_dir_fd,
                run_id,
                workspace["path"],
                image["path"],
                workspace,
                image,
            )
            expected_lease = systemd_lease.systemd_lease_identity(
                run_id, journal["run_token"]
            )
            if lease != expected_lease:
                raise ValueError("watchdog lease pair differs from the exact run identity")

            # Re-observe every prerequisite. recovery_inspected is a durable
            # checkpoint, not a lease on the underlying kernel state.
            workspace_observation = workspace_verifier(Path(workspace["path"]), workspace)
            image_verifier(Path(image["path"]), image)
            previous_mount = history[-1]
            mount_absence_verifier(
                Path(workspace["path"]),
                previous_mount["mount_namespace_device"],
                previous_mount["mount_namespace_inode"],
            )
            lease_observation = lease_verifier(
                lease, run_id, journal["run_token"], runner=systemd_runner
            )
            if lease_observation.get("stopped") is not True or lease_observation.get("pending_jobs") != []:
                raise ValueError("watchdog lease is not proven quiescent")

            candidate_observation = None
            candidate = identity.get("candidate")
            if candidate is not None:
                candidate_observation = candidate_inspector(
                    candidate,
                    run_id,
                    journal["run_token"],
                    cgroup_root=cgroup_root,
                    runner=systemd_runner,
                )
                if (
                    candidate_observation.get("active_state") != "inactive"
                    or candidate_observation.get("sub_state") != "dead"
                    or candidate_observation.get("populated") is not False
                ):
                    raise ValueError("candidate process scope is not proven quiescent")

            loop_attachment = None
            parent_fd = target_fd = None
            mounted = False
            try:
                loop_attachment = loop_opener(journal)
                expected_image = {
                    "device": image["device"],
                    "inode": image["inode"],
                    "size": image["size"],
                }
                loop_observation = loop_verifier(loop_attachment, expected_image)
                if loop_observation != loop:
                    raise ValueError("live loop attachment differs from immutable journal identity")

                parent_fd, target_fd, target_identity = target_opener(
                    Path(workspace["path"]), workspace
                )
                if target_identity != (
                    workspace["target_device"], workspace["target_inode"]
                ):
                    raise ValueError("pinned workspace target differs from schema-v8 identity")

                # Recheck absence after pinning the underlying target and
                # immediately before persisting intent / performing move_mount.
                mount_absence_verifier(
                    Path(workspace["path"]),
                    previous_mount["mount_namespace_device"],
                    previous_mount["mount_namespace_inode"],
                )

                if journal["state"] == "recovery_inspected":
                    session.transition(
                        "recovery_inspected", "recovery_mount_intent"
                    )
                intent = session.read()
                if (
                    intent.get("state") != "recovery_mount_intent"
                    or intent.get("identity") != identity
                ):
                    raise RuntimeError("recovery mount intent was not durably verified")

                mount_operation(loop["path"], target_fd)
                mounted = True

                # Verify the exact new mount and loop binding before journaling
                # a new generation. Any failure leaves the durable intent and
                # the live mount untouched for explicit reconciliation.
                observation = mount_observer(
                    Path(workspace["path"]), loop
                )
                loop_after = loop_verifier(loop_attachment, expected_image)
                if loop_after != loop:
                    raise ValueError("loop attachment changed during recovery mount")

                recorded = session.record_recovery_mount(observation)
                verified = session.read()
                expected_generation = len(history) + 1
                if (
                    verified.get("state") != "recovery_mounted"
                    or verified.get("revision") != recorded.get("revision")
                    or verified.get("identity", {}).get("current_mount") != expected_generation
                    or len(verified.get("identity", {}).get("mount_history", [])) != expected_generation
                    or verified["identity"]["mount_history"][-1].get("mount_id") != observation.get("mount_id")
                ):
                    raise RuntimeError("recovery mount generation was not durably verified")

                return {
                    "run_id": run_id,
                    "state": "recovery_mounted",
                    "revision": verified["revision"],
                    "generation": expected_generation,
                    "mount": observation,
                    "workspace": workspace_observation,
                    "loop": loop_after,
                    "lease": lease_observation,
                    "candidate_scope": candidate_observation,
                    "mounted": mounted,
                }
            finally:
                try:
                    if target_fd is not None:
                        close_fd(target_fd)
                finally:
                    try:
                        if parent_fd is not None:
                            close_fd(parent_fd)
                    finally:
                        if loop_attachment is not None:
                            loop_attachment.close()
