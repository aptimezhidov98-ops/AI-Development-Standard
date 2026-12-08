"""State-driven, crash-resumable orchestration for schema-v8 workspace recovery.

Actors own their locks and revalidate live evidence. The orchestrator therefore
never holds a lifecycle lock while dispatching an actor; it reads the durable
journal before and after each call and advances only on an exact state match.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from scripts import (
    ext4_workspace_helper,
    recovery_cleanup,
    recovery_freeze_snapshot,
    recovery_inspection,
    recovery_remount,
    recovery_restore_publish,
    recovery_unmount_detach,
)

# Each entry maps durable journal states to the actor that can safely resume
# that stage, plus the exact state the actor must durably publish.
_STAGE_BY_STATE = {
    "recovery_required": ("inspection", "recovery_inspected"),
    "recovery_inspection_intent": ("inspection", "recovery_inspected"),
    "recovery_inspected": ("remount", "recovery_mounted"),
    "recovery_mount_intent": ("remount", "recovery_mounted"),
    "recovery_mounted": ("snapshot", "recovery_snapshot_verified"),
    "recovery_freeze_intent": ("snapshot", "recovery_snapshot_verified"),
    "recovery_frozen": ("snapshot", "recovery_snapshot_verified"),
    "recovery_snapshot_copying": ("snapshot", "recovery_snapshot_verified"),
    "recovery_snapshot_verified": ("unmount", "loop_detached"),
    "unmount_intent": ("unmount", "loop_detached"),
    "unmounted": ("unmount", "loop_detached"),
    "loop_detach_intent": ("unmount", "loop_detached"),
    "loop_detached": ("restore", "workspace_restored"),
    "restore_displace_intent": ("restore", "workspace_restored"),
    "workspace_displaced": ("restore", "workspace_restored"),
    "restore_publish_intent": ("restore", "workspace_restored"),
    "workspace_restored": ("cleanup", "complete"),
    "cleanup_intent": ("cleanup", "complete"),
    "complete": ("cleanup", "complete"),
}


def supports_recovery_state(state: str) -> bool:
    """Return whether a durable journal state is a supported recovery boundary."""
    return isinstance(state, str) and state in _STAGE_BY_STATE


def recover_workspace_to_completion(
    state_dir: Path,
    run_id: str,
    *,
    journal_reader: Callable = ext4_workspace_helper.read_journal,
    inspection_actor: Callable = recovery_inspection.inspect_recovery_workspace,
    remount_actor: Callable = recovery_remount.remount_recovery_workspace,
    snapshot_actor: Callable = recovery_freeze_snapshot.freeze_and_snapshot_recovery_workspace,
    unmount_actor: Callable = recovery_unmount_detach.unmount_and_detach_recovery_workspace,
    restore_actor: Callable = recovery_restore_publish.restore_and_publish_recovery_workspace,
    cleanup_actor: Callable = recovery_cleanup.cleanup_recovery_artifacts,
) -> dict:
    """Resume schema-v8 recovery through verified terminal cleanup.

    The actor selected for a journal state is responsible for reconciling that
    state's intent boundary. A stage is considered complete only when both the
    actor result and a fresh journal read report the exact expected state.
    Exceptions, no-progress results, malformed journals, and unknown states
    stop the workflow immediately. The complete state is checked by invoking
    cleanup's read-only terminal verification path.
    """
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("a valid run identifier is required")

    actors = {
        "inspection": inspection_actor,
        "remount": remount_actor,
        "snapshot": snapshot_actor,
        "unmount": unmount_actor,
        "restore": restore_actor,
        "cleanup": cleanup_actor,
    }
    completed_stages = []

    # At most one invocation per recovery stage. Every actor must advance to
    # the next stage; the terminal cleanup actor is the only same-state call.
    for _ in range(len(actors)):
        journal = journal_reader(state_dir, run_id)
        if (
            not isinstance(journal, dict)
            or journal.get("schema_version") != 8
            or journal.get("run_id") != run_id
            or not isinstance(journal.get("state"), str)
        ):
            raise ValueError("recovery requires the exact schema-v8 run journal")

        state = journal["state"]
        stage = _STAGE_BY_STATE.get(state)
        if stage is None:
            raise ValueError(f"journal state is not a supported recovery boundary: {state}")
        actor_name, expected_state = stage
        result = actors[actor_name](state_dir, run_id)

        if not isinstance(result, dict) or result.get("state") != expected_state:
            raise RuntimeError(
                f"{actor_name} actor did not report expected state {expected_state}"
            )

        verified = journal_reader(state_dir, run_id)
        if (
            not isinstance(verified, dict)
            or verified.get("schema_version") != 8
            or verified.get("run_id") != run_id
            or verified.get("state") != expected_state
        ):
            raise RuntimeError(
                f"{actor_name} actor result was not confirmed by the durable journal"
            )

        completed_stages.append(actor_name)
        if expected_state == "complete":
            return {
                "run_id": run_id,
                "state": "complete",
                "revision": verified.get("revision"),
                "completed_stages": completed_stages,
                "recovery_complete": True,
                "workspace_ready": False,
                "quota_enabled": False,
            }

    raise RuntimeError("recovery did not reach complete within the bounded stage sequence")
