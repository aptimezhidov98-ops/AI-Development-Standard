"""Post-exit reconciliation for the journal-bound systemd watchdog lease."""

from __future__ import annotations

import subprocess

from scripts import systemd_lease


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
