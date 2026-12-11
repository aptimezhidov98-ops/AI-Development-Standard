"""State-driven normal finalization coordinator for schema-v8 ext4 workspaces.

The coordinator never holds the per-run lifecycle lock while waiting for the
watchdog service or while invoking an actor that owns its own locks.
"""

from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Callable

from scripts import (
    candidate_process_scope,
    ext4_workspace_helper,
    finalizer_launch_intent,
    finalizer_process_scope,
    recovery_cleanup,
    recovery_freeze_snapshot,
    recovery_restore_publish,
    recovery_unmount_detach,
    systemd_lease,
)


# Resolve the watchdog from this trusted module's own installed directory.
# In the Debian package this is the fixed root-owned library directory; do not
# import the workspace_helper entrypoint as a package module because it is
# deliberately installed separately under /usr/libexec.
_WATCHDOG_EXECUTABLE = Path("/usr/bin/python3")
_WATCHDOG_SCRIPT = Path(__file__).resolve().parent / "watchdog_expiry.py"


def _read_exact_journal(state_dir: Path, run_id: str, reader: Callable) -> dict:
    journal = reader(state_dir, run_id)
    if (
        type(journal) is not dict
        or journal.get("schema_version") != 8
        or journal.get("run_id") != run_id
        or type(journal.get("run_token")) is not str
        or type(journal.get("identity")) is not dict
        or type(journal.get("state")) is not str
    ):
        raise ValueError("normal finalization requires the exact schema-v8 run journal")
    return journal


def _verify_finalizer_owner(
    state_dir: Path,
    run_id: str,
    journal: dict,
    launcher_pid: int,
    launcher_uid: int,
    *,
    intent_reader: Callable,
    launcher_checker: Callable,
    scope_inspector: Callable,
    cgroup_root: Path,
    runner: Callable,
) -> dict:
    record = intent_reader(state_dir, run_id, journal["run_token"], owner_uid=0)
    launcher = record.get("launcher")
    if (
        type(launcher) is not dict
        or launcher.get("pid") != launcher_pid
        or launcher.get("uid") != launcher_uid
        or launcher_checker(launcher) is not True
    ):
        raise ValueError("normal finalization caller is not the recorded live launcher")
    observed = scope_inspector(
        run_id, journal["run_token"], cgroup_root=cgroup_root, runner=runner
    )
    if (
        observed.get("empty") is not True
        or observed.get("populated") is not False
        or observed.get("active_state") != "inactive"
    ):
        return {"deferred": True, "finalizer_scope": observed}
    return {"deferred": False, "finalizer_scope": observed, "intent": record}


def _stop_candidate_and_record_intent(
    state_dir: Path,
    run_id: str,
    *,
    cgroup_root: Path,
    runner: Callable,
    candidate_quiescer: Callable,
    candidate_inspector: Callable,
    session_factory: Callable,
    journal_reader: Callable,
) -> dict:
    with session_factory(state_dir, run_id) as session:
        journal = session.read()
        if journal.get("schema_version") != 8 or journal.get("run_id") != run_id:
            raise ValueError("candidate stop requires the exact schema-v8 run journal")
        state = journal.get("state")
        candidate = journal.get("identity", {}).get("candidate")
        if candidate is None:
            if state == "lease_armed":
                session.transition("lease_armed", "lease_stop_intent")
            elif state != "lease_stop_intent":
                raise ValueError("normal finalization has no candidate at an unsupported state")
            return session.read()

        if state in {"candidate_launch_intent", "candidate_started"}:
            session.transition(state, "candidate_stop_intent")
            state = "candidate_stop_intent"
        if state == "candidate_stop_intent":
            stopped = candidate_quiescer(session, cgroup_root=cgroup_root, runner=runner)
            if stopped.get("quiesced") is not True or stopped.get("empty") is not True:
                raise RuntimeError("candidate scope did not become independently quiescent")
            observed = candidate_inspector(
                candidate, run_id, journal["run_token"], cgroup_root, runner
            )
            if observed.get("empty") is not True or observed.get("populated") is not False:
                raise RuntimeError("candidate scope is not independently confirmed empty")
            session.transition("candidate_stop_intent", "candidate_stopped")
            state = "candidate_stopped"
        if state == "candidate_stopped":
            session.transition("candidate_stopped", "lease_stop_intent")
        elif state != "lease_stop_intent":
            raise ValueError("candidate journal is not at a retryable normal stop boundary")
        return session.read()


def finalize_normal_workspace(
    state_dir: Path,
    run_id: str,
    launcher_pid: int,
    launcher_uid: int,
    *,
    journal_reader: Callable = ext4_workspace_helper.read_journal,
    session_factory: Callable = ext4_workspace_helper.lifecycle_session,
    intent_reader: Callable = finalizer_launch_intent.read_finalizer_launch_intent,
    launcher_checker: Callable = finalizer_launch_intent.launcher_identity_alive,
    finalizer_inspector: Callable = finalizer_process_scope.inspect_finalizer_scope,
    candidate_quiescer: Callable = candidate_process_scope.quiesce_candidate_scope,
    candidate_inspector: Callable = candidate_process_scope.inspect_candidate_scope,
    lease_stopper: Callable = systemd_lease.stop_watchdog_timer_for_external_recovery,
    lease_verifier: Callable = systemd_lease.verify_watchdog_lease_stopped,
    snapshot_actor: Callable = recovery_freeze_snapshot.freeze_and_snapshot_recovery_workspace,
    unmount_actor: Callable = recovery_unmount_detach.unmount_and_detach_recovery_workspace,
    restore_actor: Callable = recovery_restore_publish.restore_and_publish_recovery_workspace,
    cleanup_actor: Callable = recovery_cleanup.cleanup_recovery_artifacts,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    runner=subprocess.run,
) -> dict:
    """Stop candidate/lease, then resume normal snapshot-to-cleanup actors.

    The caller must be the exact unprivileged launcher recorded by the trusted
    helper. Its acceptance scope must already be empty. The outer launcher may
    remain alive because it is the authorized caller performing the trusted
    lifecycle handoff; watchdog expiry separately waits for this PID to exit.
    """
    if (
        not isinstance(run_id, str) or not ext4_workspace_helper._RUN_ID.fullmatch(run_id)
        or type(launcher_pid) is not int or launcher_pid <= 1
        or type(launcher_uid) is not int or launcher_uid <= 0
    ):
        raise ValueError("normal finalization caller identity is invalid")

    journal = _read_exact_journal(state_dir, run_id, journal_reader)
    state = journal["state"]
    history = journal["identity"].get("mount_history")
    recovery_path = (
        state.startswith("recovery_")
        or state.startswith("watchdog_")
        or state == "recovery_required"
        or (isinstance(history, list) and len(history) > 1)
    )
    if recovery_path:
        return {
            "run_id": run_id, "state": state, "deferred": True,
            "recovery_handoff": True, "finalization_complete": False,
        }
    if state == "complete":
        result = cleanup_actor(state_dir, run_id)
        if result.get("state") != "complete":
            raise RuntimeError("completed normal finalization failed terminal cleanup verification")
        return {**result, "finalization_complete": True}

    owner = _verify_finalizer_owner(
        state_dir, run_id, journal, launcher_pid, launcher_uid,
        intent_reader=intent_reader,
        launcher_checker=launcher_checker,
        scope_inspector=finalizer_inspector,
        cgroup_root=cgroup_root,
        runner=runner,
    )
    if owner["deferred"]:
        return {
            "run_id": run_id, "state": state, "deferred": True,
            "finalizer_scope": owner["finalizer_scope"],
            "finalization_complete": False,
        }

    # Persist the candidate and lease stop intents while holding the journal
    # lock. The timer/service interaction happens only after releasing it.
    if state in {
        "lease_armed", "candidate_launch_intent", "candidate_started",
        "candidate_stop_intent", "candidate_stopped", "lease_stop_intent",
    }:
        journal = _stop_candidate_and_record_intent(
            state_dir, run_id,
            cgroup_root=cgroup_root, runner=runner,
            candidate_quiescer=candidate_quiescer,
            candidate_inspector=candidate_inspector,
            session_factory=session_factory,
            journal_reader=journal_reader,
        )
        state = journal["state"]

    if state == "lease_stop_intent":
        lease = journal["identity"]["lease"]
        executable, argv = systemd_lease._watchdog_command(
            str(_WATCHDOG_EXECUTABLE),
            (str(_WATCHDOG_SCRIPT), "--state-dir", str(state_dir)),
            run_id,
            journal["run_token"],
        )
        stopped = lease_stopper(
            lease, run_id, journal["run_token"], executable, argv, runner=runner
        )
        if stopped.get("service_active"):
            return {
                "run_id": run_id, "state": "lease_stop_intent",
                "deferred": True, "service_active": True,
                "finalization_complete": False,
            }
        if stopped.get("stopped") is not True or stopped.get("pending_jobs") != []:
            raise RuntimeError("watchdog timer/service pair is not proven quiescent")
        with session_factory(state_dir, run_id) as session:
            current = session.read()
            if current.get("state") == "watchdog_expiry_intent" or current.get("state", "").startswith("watchdog_"):
                return {
                    "run_id": run_id, "state": current["state"], "deferred": True,
                    "recovery_handoff": True, "finalization_complete": False,
                }
            if current.get("state") != "lease_stop_intent":
                raise RuntimeError("normal lease-stop journal state changed during timer quiescence")
            verified_lease = lease_verifier(
                lease, run_id, journal["run_token"], runner=runner
            )
            if verified_lease.get("stopped") is not True or verified_lease.get("pending_jobs") != []:
                raise RuntimeError("watchdog lease stop was not independently verified")
            session.transition("lease_stop_intent", "lease_stopped")
            journal = session.read()
            if journal.get("state") != "lease_stopped":
                raise RuntimeError("lease_stopped state was not durably verified")
            state = "lease_stopped"

    actors = {
        "snapshot": ({"lease_stopped", "freeze_intent", "frozen", "snapshot_copying"}, snapshot_actor, "snapshot_verified"),
        "unmount": ({"snapshot_verified", "unmount_intent", "unmounted", "loop_detach_intent"}, unmount_actor, "loop_detached"),
        "restore": ({"loop_detached", "restore_displace_intent", "workspace_displaced", "restore_publish_intent"}, restore_actor, "workspace_restored"),
        "cleanup": ({"workspace_restored", "cleanup_intent", "complete"}, cleanup_actor, "complete"),
    }
    completed = []
    for name, (states, actor, expected) in actors.items():
        journal = _read_exact_journal(state_dir, run_id, journal_reader)
        state = journal["state"]
        if state not in states:
            continue
        result = actor(state_dir, run_id)
        if type(result) is not dict or result.get("state") != expected:
            raise RuntimeError(f"normal {name} actor did not report {expected}")
        verified = _read_exact_journal(state_dir, run_id, journal_reader)
        if verified.get("state") != expected:
            raise RuntimeError(f"normal {name} state was not confirmed by the durable journal")
        completed.append(name)
        if expected == "complete":
            return {
                "run_id": run_id,
                "state": "complete",
                "revision": verified.get("revision"),
                "completed_stages": completed,
                "finalization_complete": True,
                "quota_enabled": False,
            }

    final = _read_exact_journal(state_dir, run_id, journal_reader)
    if final.get("state") == "complete":
        return {
            "run_id": run_id, "state": "complete",
            "revision": final.get("revision"), "completed_stages": completed,
            "finalization_complete": True, "quota_enabled": False,
        }
    raise RuntimeError("normal finalization did not reach durable complete")
