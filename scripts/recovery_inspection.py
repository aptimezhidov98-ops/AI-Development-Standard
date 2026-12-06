"""Read-only, lock-serialized inspection gate for schema-v8 workspace recovery."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Callable

from scripts import candidate_process_scope, ext4_workspace_helper, systemd_lease


def inspect_recovery_workspace(
    state_dir: Path,
    run_id: str,
    *,
    systemd_runner=subprocess.run,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    workspace_verifier: Callable = ext4_workspace_helper.verify_workspace_identity,
    image_verifier: Callable = ext4_workspace_helper.verify_image_identity,
    loop_opener: Callable = ext4_workspace_helper.open_recorded_loop_device,
    loop_verifier: Callable = ext4_workspace_helper.verify_loop_attachment,
    mount_absence_verifier: Callable = ext4_workspace_helper.verify_mount_absent_in_namespace,
    lease_verifier: Callable = systemd_lease.verify_watchdog_lease_stopped,
    candidate_inspector: Callable = candidate_process_scope.inspect_candidate_scope,
) -> dict:
    """Inspect every prerequisite for recovery without mounting or mutating data.

    The state-directory ownership lock is acquired before the per-run lifecycle
    lock and held for the complete observation window. A successful inspection
    advances only the durable journal state to recovery_inspected. It does not
    authorize a later mount: the remount actor must repeat all live observations
    under the same lock immediately before its fd-pinned mount operation.
    """
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("a valid run identifier is required")

    with ext4_workspace_helper.workspace_ownership_lock(state_dir) as ownership_dir_fd:
        with ext4_workspace_helper.lifecycle_session(state_dir, run_id) as session:
            journal = session.read()
            if journal.get("schema_version") != 8:
                raise ValueError("automatic workspace recovery requires schema v8")
            if journal.get("run_id") != run_id:
                raise ValueError("recovery journal run identity differs from the request")
            if journal.get("state") == "recovery_required":
                session.transition("recovery_required", "recovery_inspection_intent")
                journal = session.read()
            elif journal.get("state") != "recovery_inspection_intent":
                raise ValueError("journal is not at a retryable recovery inspection boundary")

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
                raise ValueError("recovery journal does not contain a complete unmounted resource identity")

            # The inventory is held under the global ownership lock. The
            # current run is excluded; every other non-complete run remains an
            # owner, including blocked journals.
            ext4_workspace_helper.assert_workspace_unowned(
                ownership_dir_fd, run_id, workspace["path"], image["path"],
                workspace, image,
            )

            expected_lease = systemd_lease.systemd_lease_identity(
                run_id, journal["run_token"]
            )
            if lease != expected_lease:
                raise ValueError("watchdog lease pair differs from the exact run identity")

            workspace_observation = workspace_verifier(
                Path(workspace["path"]), workspace
            )
            image_verifier(Path(image["path"]), image)

            loop_attachment = loop_opener(journal)
            try:
                loop_observation = loop_verifier(
                    loop_attachment,
                    {
                        "device": image["device"],
                        "inode": image["inode"],
                        "size": image["size"],
                    },
                )
                if loop_observation != loop:
                    raise ValueError("live loop attachment differs from the immutable journal identity")
            finally:
                loop_attachment.close()

            previous_mount = history[-1]
            mount_observation = mount_absence_verifier(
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

            before = session.read()
            if (
                before.get("state") != "recovery_inspection_intent"
                or before.get("revision") != journal.get("revision")
                or before.get("identity") != identity
            ):
                raise RuntimeError("recovery journal changed during read-only inspection")

            completed = session.transition(
                "recovery_inspection_intent", "recovery_inspected"
            )
            verified = session.read()
            if (
                verified.get("state") != "recovery_inspected"
                or verified.get("revision") != completed.get("revision")
                or verified.get("identity") != identity
            ):
                raise RuntimeError("recovery inspection result was not durably verified")

            return {
                "run_id": run_id,
                "state": verified["state"],
                "revision": verified["revision"],
                "workspace": workspace_observation,
                "image": {"verified": True},
                "loop": loop_observation,
                "mount_absence": mount_observation,
                "lease": lease_observation,
                "candidate_scope": candidate_observation,
                "remount_authorized": False,
            }
