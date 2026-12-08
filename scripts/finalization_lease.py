"""Normal finalization gate for the journal-bound watchdog lease.

This actor never stops an active watchdog service. It stops only the exact
run-bound timer, defers if its service is active, and records lease_stopped
only after independent post-stop verification.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Callable

from scripts import candidate_process_scope, ext4_workspace_helper as helper, systemd_lease


def stop_watchdog_lease_for_finalization(
    state_dir: Path,
    run_id: str,
    *,
    watchdog_executable: str,
    watchdog_arguments: tuple[str, ...] | list[str],
    runner=subprocess.run,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    candidate_inspector: Callable = candidate_process_scope.inspect_candidate_scope,
    lease_stopper: Callable = systemd_lease.stop_watchdog_timer_for_external_recovery,
    lease_verifier: Callable = systemd_lease.verify_watchdog_lease_stopped,
) -> dict:
    """Stop the exact watchdog timer before normal snapshot/finalization.

    The caller must stop any candidate first. If a candidate identity exists,
    its durable state must be candidate_stopped and its exact scope must be
    independently observed inactive and empty. An active watchdog service is
    never killed by this external actor: the operation returns deferred so the
    in-service watchdog can finish after this actor releases the lifecycle lock.
    """
    if not isinstance(run_id, str) or not helper._RUN_ID.fullmatch(run_id):
        raise ValueError("a valid run identifier is required")

    with helper.workspace_ownership_lock(state_dir):
        with helper.lifecycle_session(state_dir, run_id) as session:
            journal = session.read()
            if (
                not isinstance(journal, dict)
                or journal.get("schema_version") != 8
                or journal.get("run_id") != run_id
                or not isinstance(journal.get("run_token"), str)
                or not isinstance(journal.get("identity"), dict)
            ):
                raise ValueError("normal finalization requires the exact schema-v8 run journal")

            state = journal.get("state")
            if state in {"candidate_launch_intent", "candidate_started", "candidate_stop_intent"}:
                raise ValueError("candidate must reach candidate_stopped before watchdog finalization")
            if state not in {"lease_armed", "candidate_stopped", "lease_stop_intent", "lease_stopped"}:
                raise ValueError("journal is not at a normal watchdog-lease finalization boundary")

            identity = journal["identity"]
            lease = identity.get("lease")
            expected_lease = systemd_lease.systemd_lease_identity(
                run_id, journal["run_token"]
            )
            if lease != expected_lease:
                raise ValueError("watchdog lease pair differs from the exact run identity")

            candidate = identity.get("candidate")
            if candidate is not None:
                if state not in {"candidate_stopped", "lease_stop_intent", "lease_stopped"}:
                    raise ValueError("candidate must reach candidate_stopped before watchdog finalization")
                observed_candidate = candidate_inspector(
                    candidate,
                    run_id,
                    journal["run_token"],
                    cgroup_root=cgroup_root,
                    runner=runner,
                )
                if (
                    observed_candidate.get("active_state") != "inactive"
                    or observed_candidate.get("sub_state") != "dead"
                    or observed_candidate.get("populated") is not False
                    or observed_candidate.get("empty") is not True
                ):
                    raise ValueError("candidate scope is not independently proven inactive and empty")
            else:
                observed_candidate = None
                if state == "candidate_stopped":
                    raise ValueError("candidate_stopped journal has no immutable candidate identity")

            expected_executable, expected_argv = systemd_lease._watchdog_command(
                watchdog_executable,
                watchdog_arguments,
                run_id,
                journal["run_token"],
            )

            if state == "lease_stopped":
                stopped = lease_verifier(
                    lease, run_id, journal["run_token"], runner=runner
                )
                if stopped.get("stopped") is not True or stopped.get("pending_jobs") != []:
                    raise RuntimeError("watchdog lease is not independently proven stopped")
                return {
                    "run_id": run_id,
                    "state": "lease_stopped",
                    "revision": journal.get("revision"),
                    "lease": stopped,
                    "candidate_scope": observed_candidate,
                    "already_stopped": True,
                }

            if state in {"lease_armed", "candidate_stopped"}:
                recorded = session.transition(state, "lease_stop_intent")
                intent = session.read()
                if (
                    not isinstance(recorded, dict)
                    or intent.get("state") != "lease_stop_intent"
                    or intent.get("revision") != journal.get("revision", -1) + 1
                    or intent.get("identity", {}).get("lease") != lease
                    or intent.get("identity", {}).get("candidate") != candidate
                    or recorded != intent
                ):
                    raise RuntimeError("watchdog lease-stop intent was not durably verified")
                journal = intent

            result = lease_stopper(
                lease,
                run_id,
                journal["run_token"],
                expected_executable,
                expected_argv,
                runner=runner,
            )
            if result.get("service_active"):
                return {
                    "run_id": run_id,
                    "state": "lease_stop_intent",
                    "revision": journal.get("revision"),
                    "deferred": True,
                    "service_active": True,
                    "timer_stop_performed": bool(result.get("timer_stop_performed")),
                    "candidate_scope": observed_candidate,
                }
            if result.get("stopped") is not True or result.get("pending_jobs") != []:
                raise RuntimeError("watchdog timer/service pair was not proven quiescent")

            stopped = lease_verifier(
                lease, run_id, journal["run_token"], runner=runner
            )
            if stopped.get("stopped") is not True or stopped.get("pending_jobs") != []:
                raise RuntimeError("watchdog lease post-stop verification failed")

            recorded = session.transition("lease_stop_intent", "lease_stopped")
            verified = session.read()
            if (
                not isinstance(recorded, dict)
                or verified.get("state") != "lease_stopped"
                or verified.get("revision") != journal.get("revision", -1) + 1
                or verified.get("identity", {}).get("lease") != lease
                or verified.get("identity", {}).get("candidate") != candidate
                or recorded != verified
            ):
                raise RuntimeError("lease_stopped state was not durably verified")

            return {
                "run_id": run_id,
                "state": "lease_stopped",
                "revision": verified["revision"],
                "lease": stopped,
                "candidate_scope": observed_candidate,
                "already_stopped": False,
            }
