"""Post-exit reconciliation for the journal-bound systemd watchdog lease."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from scripts import candidate_process_scope, ext4_workspace_helper, finalizer_process_scope, systemd_lease


def _transition_verified(session, expected_state: str, new_state: str) -> dict:
    before = session.read()
    if before.get("state") != expected_state:
        raise ValueError("watchdog recovery journal state changed before transition")
    revision = before.get("revision")
    if type(revision) is not int or revision < 0:
        raise ValueError("watchdog recovery journal revision is invalid")
    session.transition(expected_state, new_state)
    after = session.read()
    if (
        after.get("state") != new_state
        or after.get("revision") != revision + 1
        or after.get("identity") != before.get("identity")
    ):
        raise RuntimeError("watchdog recovery transition was not durably verified")
    return after


def reconcile_watchdog_service_exit(
    session,
    *,
    runner=subprocess.run,
) -> dict:
    """Advance the watchdog lease only after an external post-exit proof.

    The caller must hold the per-run LifecycleSession lock. This operation is
    read-only with respect to systemd: it never starts, stops, or kills units.
    It is safe to retry from watchdog_lease_stop_intent or
    watchdog_lease_stopped. A repeated call from recovery_required verifies
    quiescence again and returns without changing the journal.
    """
    if not callable(getattr(session, "read", None)) or not callable(
        getattr(session, "transition", None)
    ):
        raise TypeError("an already-held LifecycleSession is required")

    journal = session.read()
    if journal.get("schema_version") not in {7, 8}:
        raise ValueError("watchdog post-exit reconciliation requires journal schema v7/v8")
    run_id = journal.get("run_id")
    run_token = journal.get("run_token")
    identity = journal.get("identity")
    if not isinstance(identity, dict):
        raise ValueError("watchdog recovery journal identity is missing")
    expected_lease = systemd_lease.systemd_lease_identity(run_id, run_token)
    if identity.get("lease") != expected_lease:
        raise ValueError("watchdog recovery lease differs from the exact run identity")
    if identity.get("current_mount") is not None or not identity.get("mount_history"):
        raise ValueError("watchdog recovery requires a verified unmounted workspace")
    state = journal.get("state")
    if state not in {
        "watchdog_lease_stop_intent",
        "watchdog_lease_stopped",
        "recovery_required",
    }:
        raise ValueError("journal is not at the watchdog service-exit boundary")

    observation = systemd_lease.verify_watchdog_lease_stopped(
        expected_lease, run_id, run_token, runner=runner
    )
    if state == "watchdog_lease_stop_intent":
        journal = _transition_verified(
            session, "watchdog_lease_stop_intent", "watchdog_lease_stopped"
        )
        state = journal["state"]

    if state == "watchdog_lease_stopped":
        # Re-read systemd after the durable intermediate transition. If a
        # pending reactivation appeared, leave the journal non-successful here.
        observation = systemd_lease.verify_watchdog_lease_stopped(
            expected_lease, run_id, run_token, runner=runner
        )
        journal = _transition_verified(
            session, "watchdog_lease_stopped", "recovery_required"
        )

    return {
        "state": journal["state"],
        "revision": journal["revision"],
        "lease": observation,
        "recovery_required": journal["state"] == "recovery_required",
    }


def reconcile_interrupted_watchdog_expiry(
    session, *, cgroup_root: Path = Path("/sys/fs/cgroup"),
    runner=subprocess.run, candidate_quiescer=None,
    candidate_inspector=None, finalizer_quiescer=None,
    finalizer_inspector=None, unmount_actor=None,
    expected_executable: str | None = None,
    expected_argv: list[str] | None = None,
) -> dict:
    """Resume watchdog cleanup externally after its original process exits.

    The exact journal-bound timer and service must be quiescent before any
    candidate or workspace cleanup. When the controller supplies the exact
    expected watchdog command, an orphaned timer may be stopped only after
    independently verifying that its service is inactive. An active service
    is never stopped; recovery is deferred so the in-service actor can finish.
    Durable candidate and unmount intents are resumed through existing actors.
    """
    if (
        not isinstance(getattr(session, "_run_id", None), str)
        or not isinstance(getattr(session, "_dir_fd", None), int)
        or not callable(getattr(session, "read", None))
        or not callable(getattr(session, "transition", None))
    ):
        raise TypeError("an active per-run LifecycleSession is required")
    journal = session.read()
    if journal.get("schema_version") not in {7, 8}:
        raise ValueError("interrupted watchdog recovery requires journal schema v7/v8")
    run_id, token, identity = session._run_id, journal.get("run_token"), journal.get("identity")
    if journal.get("run_id") != run_id or not isinstance(token, str) or not isinstance(identity, dict):
        raise ValueError("interrupted watchdog journal identity is invalid")
    lease = systemd_lease.systemd_lease_identity(run_id, token)
    if identity.get("lease") != lease:
        raise ValueError("interrupted watchdog lease differs from the exact run identity")
    states = {
        "watchdog_expiry_intent", "watchdog_candidate_stop_intent",
        "watchdog_candidate_stopped", "watchdog_unmount_intent",
        "watchdog_unmounted", "watchdog_lease_stop_intent",
        "watchdog_lease_stopped", "recovery_required",
    }
    state = journal.get("state")
    if state not in states:
        raise ValueError("journal is not at an interrupted watchdog recovery boundary")

    if (expected_executable is None) != (expected_argv is None):
        raise ValueError("expected executable and argv must be provided together")

    needs_service_quiescence = state not in {
        "watchdog_lease_stopped", "recovery_required",
    }
    if needs_service_quiescence:
        if expected_executable is not None:
            quiescence = systemd_lease.stop_watchdog_timer_for_external_recovery(
                lease,
                run_id,
                token,
                expected_executable,
                expected_argv,
                runner=runner,
            )
            if quiescence.get("service_active"):
                return {
                    "state": state,
                    "deferred": True,
                    "service_active": True,
                    "timer_stop_performed": bool(quiescence.get("timer_stop_performed")),
                    "recovery_required": False,
                    "workspace_ready": False,
                }
            if not quiescence.get("stopped"):
                raise RuntimeError("external watchdog timer recovery did not prove quiescence")
        else:
            # Compatibility for direct actor callers: without a controller-
            # supplied command identity, retain the previous read-only proof.
            systemd_lease.verify_watchdog_lease_stopped(
                lease, run_id, token, runner=runner
            )

    before_service_exit = states - {
        "watchdog_lease_stop_intent", "watchdog_lease_stopped", "recovery_required"
    }
    if state in before_service_exit:
        workspace = identity.get("workspace")
        if not isinstance(workspace, dict) or not isinstance(workspace.get("path"), str):
            raise ValueError("interrupted watchdog workspace identity is missing")
        target = Path(workspace["path"])
        if not target.is_absolute() or str(target) != os.path.abspath(os.fspath(target)):
            raise ValueError("interrupted watchdog workspace path is not canonical")
        candidate = identity.get("candidate")
        quiesce = candidate_quiescer or candidate_process_scope.quiesce_candidate_scope
        inspect = candidate_inspector or candidate_process_scope.inspect_candidate_scope
        quiesce_finalizer = finalizer_quiescer or finalizer_process_scope.quiesce_finalizer_scope
        inspect_finalizer = finalizer_inspector or finalizer_process_scope.inspect_finalizer_scope
        unmount = unmount_actor or ext4_workspace_helper._unmount_image_and_record_at

        state = session.read().get("state")
        if state == "watchdog_expiry_intent":
            if identity.get("current_mount") is None:
                raise ValueError("watchdog expiry intent has no current mount generation")
            next_state = "watchdog_candidate_stop_intent" if candidate is not None else "watchdog_unmount_intent"
            journal = _transition_verified(session, state, next_state)
            state = journal["state"]

        if state in {"watchdog_candidate_stop_intent", "watchdog_candidate_stopped"}:
            if not isinstance(candidate, dict):
                raise ValueError("watchdog candidate state has no immutable candidate identity")
            stopped = quiesce(session, cgroup_root=cgroup_root, runner=runner)
            if not stopped.get("quiesced") or not stopped.get("empty"):
                raise RuntimeError("candidate scope quiescence was not independently verified")
            observed = inspect(candidate, run_id, token, cgroup_root, runner)
            if not observed.get("empty") or observed.get("populated"):
                raise RuntimeError("candidate scope is not independently confirmed empty")
            if state == "watchdog_candidate_stop_intent":
                journal = _transition_verified(session, state, "watchdog_candidate_stopped")
                state = journal["state"]
            if state == "watchdog_candidate_stopped":
                journal = _transition_verified(session, state, "watchdog_unmount_intent")
                state = journal["state"]

        if state == "watchdog_unmount_intent":
            if candidate is not None:
                observed = inspect(candidate, run_id, token, cgroup_root, runner)
                if not observed.get("empty") or observed.get("populated"):
                    raise RuntimeError("candidate scope is not empty before workspace unmount")
            finalizer_stopped = quiesce_finalizer(
                run_id, token, cgroup_root=cgroup_root, runner=runner,
                state_dir=getattr(session, "_state_dir", None),
            )
            if not finalizer_stopped.get("quiesced"):
                if finalizer_stopped.get("launch_pending") or finalizer_stopped.get("launcher_pending"):
                    return {
                        "state": state,
                        "deferred": True,
                        "finalizer_pending": True,
                        "recovery_required": False,
                        "workspace_ready": False,
                    }
                raise RuntimeError("finalizer scope quiescence was not independently verified")
            if not finalizer_stopped.get("empty"):
                raise RuntimeError("finalizer scope quiescence was not independently verified")
            finalizer_observed = inspect_finalizer(
                run_id, token, cgroup_root=cgroup_root, runner=runner
            )
            if not finalizer_observed.get("empty") or finalizer_observed.get("populated"):
                raise RuntimeError("finalizer scope is not independently confirmed empty")
            unmount(session, target)
            journal = session.read()
            if journal.get("state") != "watchdog_unmounted" or journal.get("identity", {}).get("current_mount") is not None:
                raise RuntimeError("interrupted watchdog unmount was not durably verified")
            state = journal["state"]

        if state == "watchdog_unmounted":
            _transition_verified(session, state, "watchdog_lease_stop_intent")

    # Existing post-exit logic re-proves quiescence twice and is idempotent.
    return reconcile_watchdog_service_exit(session, runner=runner)
