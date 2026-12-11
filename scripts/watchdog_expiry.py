"""Journal-bound production watchdog expiry actor.

The actor runs only as the exact systemd watchdog service invocation. It never
stops its own service; it leaves a durable lease-stop intent and exits normally.
A separate controller reconciles service inactivity after this process exits.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import time

# A systemd-run service may start with / as its working directory. Keep direct
# script execution able to import the repository package without relying on cwd.
if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import candidate_process_scope, ext4_workspace_helper, finalizer_process_scope, systemd_lease


_EXPIRY_ENTRY_STATES = {
    "lease_arm_intent",
    "lease_armed",
    "candidate_launch_intent",
    "candidate_started",
    "candidate_stop_intent",
    "candidate_stopped",
    "lease_stop_intent",
}
_ACTIVE_ACTOR_STATES = {
    "watchdog_expiry_intent",
    "watchdog_candidate_stop_intent",
    "watchdog_candidate_stopped",
    "watchdog_unmount_intent",
}


def _require_session(session) -> tuple[dict, str, str]:
    if (
        not isinstance(getattr(session, "_run_id", None), str)
        or not isinstance(getattr(session, "_dir_fd", None), int)
        or not callable(getattr(session, "read", None))
        or not callable(getattr(session, "transition", None))
        or not callable(getattr(session, "record_verified_unmount", None))
    ):
        raise ValueError("an active per-run LifecycleSession is required")
    journal = session.read()
    run_id = session._run_id
    if (
        not isinstance(journal, dict)
        or journal.get("schema_version") not in {7, 8}
        or journal.get("run_id") != run_id
        or not isinstance(journal.get("run_token"), str)
        or not isinstance(journal.get("identity"), dict)
        or not isinstance(journal["identity"].get("lease"), dict)
    ):
        raise ValueError("watchdog expiry requires a complete schema-v7/v8 lease journal")
    lease = systemd_lease.systemd_lease_identity(run_id, journal["run_token"])
    if journal["identity"]["lease"] != lease:
        raise ValueError("journal lease identity differs from the exact derived unit pair")
    return journal, run_id, journal["run_token"]


def _transition_verified(session, expected: str, new: str) -> dict:
    before = session.read()
    if before.get("state") != expected:
        raise ValueError("watchdog journal state changed before durable transition")
    recorded = session.transition(expected, new)
    verified = session.read()
    if (
        not isinstance(recorded, dict)
        or recorded != verified
        or verified.get("state") != new
        or verified.get("revision") != before.get("revision", -2) + 1
        or verified.get("identity") != before.get("identity")
    ):
        raise RuntimeError(f"durable {new} transition could not be verified")
    return verified


def _run_watchdog_expiry(
    session,
    expected_executable: str,
    expected_argv: list[str],
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    runner=subprocess.run,
    fired_invocation_inspector=None,
    timer_stopper=None,
    candidate_quiescer=None,
    candidate_inspector=None,
    finalizer_quiescer=None,
    finalizer_inspector=None,
    unmount_actor=None,
) -> dict:
    """Execute expiry while the caller holds the same LifecycleSession lock."""
    journal, run_id, run_token = _require_session(session)
    state_dir = getattr(session, "_state_dir", None)
    state = journal["state"]
    allowed = _EXPIRY_ENTRY_STATES | _ACTIVE_ACTOR_STATES | {
        "watchdog_unmounted",
        "watchdog_lease_stop_intent",
    }
    if state not in allowed:
        raise ValueError(f"watchdog expiry cannot run from journal state {state!r}")

    lease = journal["identity"]["lease"]
    candidate = journal["identity"].get("candidate")
    workspace = journal["identity"]["workspace"]
    if not isinstance(workspace, dict) or not isinstance(workspace.get("path"), str):
        raise ValueError("journal workspace identity is missing")

    # Once the unmount is durably recorded, the only remaining in-service
    # operation is to persist the service-exit intent and return normally.
    if state == "watchdog_lease_stop_intent":
        return {"journal": journal, "service_exit_required": True}
    if state == "watchdog_unmounted":
        final = _transition_verified(
            session, "watchdog_unmounted", "watchdog_lease_stop_intent"
        )
        return {"journal": final, "service_exit_required": True}

    inspect_fired = (
        fired_invocation_inspector
        if fired_invocation_inspector is not None
        else systemd_lease.inspect_fired_watchdog_invocation
    )
    stop_timer = (
        timer_stopper
        if timer_stopper is not None
        else systemd_lease.stop_watchdog_timer_for_current_invocation
    )
    quiesce_candidate = (
        candidate_quiescer
        if candidate_quiescer is not None
        else candidate_process_scope.quiesce_candidate_scope
    )
    inspect_candidate = (
        candidate_inspector
        if candidate_inspector is not None
        else candidate_process_scope.inspect_candidate_scope
    )
    quiesce_finalizer = (
        finalizer_quiescer
        if finalizer_quiescer is not None
        else finalizer_process_scope.quiesce_finalizer_scope
    )
    inspect_finalizer = (
        finalizer_inspector
        if finalizer_inspector is not None
        else finalizer_process_scope.inspect_finalizer_scope
    )
    unmount = (
        unmount_actor
        if unmount_actor is not None
        else ext4_workspace_helper._unmount_image_and_record_at
    )

    # The first destructive action is forbidden until exact timer firing and
    # current systemd MainPID/InvocationID ownership have been proved.
    if state in _EXPIRY_ENTRY_STATES:
        inspect_fired(lease, run_id, expected_executable, expected_argv, runner=runner)
        journal = _transition_verified(session, state, "watchdog_expiry_intent")
        state = journal["state"]
    elif state in _ACTIVE_ACTOR_STATES:
        inspect_fired(lease, run_id, expected_executable, expected_argv, runner=runner)

    # Re-check the current service identity while stopping only its exact timer.
    # This helper never issues a stop for the service that is executing it.
    if state != "watchdog_unmount_intent":
        stop_timer(lease, run_id, expected_executable, expected_argv, runner=runner)

    if state == "watchdog_expiry_intent":
        if candidate is not None:
            journal = _transition_verified(
                session, "watchdog_expiry_intent", "watchdog_candidate_stop_intent"
            )
            state = journal["state"]
        else:
            journal = _transition_verified(
                session, "watchdog_expiry_intent", "watchdog_unmount_intent"
            )
            state = journal["state"]

    if state in {"watchdog_candidate_stop_intent", "watchdog_candidate_stopped"}:
        if candidate is None:
            raise ValueError("watchdog candidate state has no immutable candidate identity")
        quiesced = quiesce_candidate(
            session, cgroup_root=cgroup_root, runner=runner
        )
        if not quiesced.get("quiesced") or not quiesced.get("empty"):
            raise RuntimeError("candidate scope quiescence was not independently verified")
        # A second read-only observation is deliberately separate from the
        # quiescer's post-stop check and is required before the durable stopped state.
        final_candidate = inspect_candidate(
            candidate, run_id, run_token, cgroup_root, runner
        )
        if not final_candidate.get("empty") or final_candidate.get("populated"):
            raise RuntimeError("candidate scope is not independently confirmed empty")
        if state == "watchdog_candidate_stop_intent":
            journal = _transition_verified(
                session, "watchdog_candidate_stop_intent", "watchdog_candidate_stopped"
            )
            state = journal["state"]
        if state == "watchdog_candidate_stopped":
            journal = _transition_verified(
                session, "watchdog_candidate_stopped", "watchdog_unmount_intent"
            )
            state = journal["state"]

    if state == "watchdog_unmount_intent":
        if candidate is not None:
            final_candidate = inspect_candidate(
                candidate, run_id, run_token, cgroup_root, runner
            )
            if not final_candidate.get("empty") or final_candidate.get("populated"):
                raise RuntimeError("candidate scope is not empty before workspace unmount")
        finalizer_quiesced = quiesce_finalizer(
            run_id, run_token, cgroup_root=cgroup_root, runner=runner,
            state_dir=state_dir,
        )
        if not finalizer_quiesced.get("quiesced"):
            if finalizer_quiesced.get("launch_pending") or finalizer_quiesced.get("launcher_pending"):
                return {"journal": session.read(), "deferred": True}
            raise RuntimeError("finalizer scope quiescence was not independently verified")
        if not finalizer_quiesced.get("empty"):
            raise RuntimeError("finalizer scope quiescence was not independently verified")
        finalizer_observation = inspect_finalizer(
            run_id, run_token, cgroup_root=cgroup_root, runner=runner
        )
        if not finalizer_observation.get("empty") or finalizer_observation.get("populated"):
            raise RuntimeError("finalizer scope is not independently confirmed empty")
        unmount(session, Path(workspace["path"]))
        journal = session.read()
        if (
            journal.get("state") != "watchdog_unmounted"
            or journal.get("identity", {}).get("current_mount") is not None
        ):
            raise RuntimeError("exact-generation workspace unmount was not durably verified")
        journal = _transition_verified(
            session, "watchdog_unmounted", "watchdog_lease_stop_intent"
        )

    if journal.get("state") != "watchdog_lease_stop_intent":
        raise RuntimeError("watchdog actor did not reach its service-exit boundary")
    return {"journal": journal, "service_exit_required": True}


def run_watchdog_expiry(
    session,
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    runner=subprocess.run,
) -> dict:
    """Run using this process's actual executable and argv as the expected command."""
    executable = os.path.realpath(sys.executable)
    argv = [executable, *sys.argv]
    return _run_watchdog_expiry(
        session, executable, argv, cgroup_root=cgroup_root, runner=runner
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the journal-bound watchdog expiry actor")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-token", required=True)
    args = parser.parse_args(argv)
    state_dir = Path(args.state_dir)
    journal = ext4_workspace_helper.read_journal(state_dir, args.run_id)
    if journal.get("run_token") != args.run_token:
        raise ValueError("watchdog run token does not match the journal")
    for _ in range(300):
        with ext4_workspace_helper.lifecycle_session(state_dir, args.run_id) as session:
            result = run_watchdog_expiry(session)
        if not result.get("deferred"):
            return 0
        # Never hold the per-run lifecycle lock while waiting for the runner
        # to finish creating or exiting its exact finalizer scope.
        time.sleep(0.1)
    raise RuntimeError("finalizer launcher did not quiesce within the watchdog retry window")


if __name__ == "__main__":
    raise SystemExit(main())
