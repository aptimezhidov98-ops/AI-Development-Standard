"""Controller-owned candidate lifecycle actors.

These actors persist journal intent and verify exact candidate systemd scopes.
They do not start an external agent, invoke systemd-run, or read credential
values. The caller must hold the shared per-run LifecycleSession lock
throughout each operation.
"""

from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Callable

from scripts.candidate_adapter import CandidateLaunchSpec, build_candidate_launch_spec
from scripts.candidate_process_scope import (
    assert_candidate_scope_available,
    inspect_candidate_scope,
    quiesce_candidate_scope,
)
from scripts.candidate_scope import candidate_scope_unit


def _revalidate_spec(spec: CandidateLaunchSpec) -> CandidateLaunchSpec:
    if not isinstance(spec, CandidateLaunchSpec):
        raise ValueError("a validated CandidateLaunchSpec is required")
    # Rebuild instead of trusting a caller-constructed dataclass instance. This
    # rechecks the executable fingerprint, argv digest, workspace and bounds.
    rebuilt = build_candidate_launch_spec(
        adapter_id=spec.adapter_id,
        executable=spec.executable,
        executable_version=spec.executable_version,
        argv=spec.argv,
        workspace=Path(spec.workspace),
        working_directory=Path(spec.working_directory),
        environment_names=spec.environment_names,
        deadline_seconds=spec.deadline_seconds,
        max_output_bytes=spec.max_output_bytes,
    )
    if rebuilt != spec:
        raise ValueError("candidate launch specification changed after validation")
    return rebuilt


def record_candidate_launch_intent(
    session,
    spec: CandidateLaunchSpec,
    *,
    availability_check: Callable = assert_candidate_scope_available,
) -> dict:
    """Preflight and durably record candidate intent without launching anything.

    The session must come from lifecycle_session(...); its per-run lock must
    remain held until the caller finishes the surrounding actor operation.
    """
    if (
        not isinstance(getattr(session, "_run_id", None), str)
        or not isinstance(getattr(session, "_dir_fd", None), int)
        or not callable(getattr(session, "read", None))
        or not callable(getattr(session, "transition", None))
    ):
        raise ValueError("an active per-run LifecycleSession is required")

    journal = session.read()
    run_id = session._run_id
    if (
        not isinstance(journal, dict)
        or journal.get("schema_version") not in {6, 7, 8}
        or journal.get("run_id") != run_id
        or journal.get("state") != "lease_armed"
    ):
        raise ValueError("candidate launch requires a schema-v6/v7/v8 lease_armed journal")
    revision = journal.get("revision")
    run_token = journal.get("run_token")
    identity = journal.get("identity")
    if (
        type(revision) is not int
        or revision < 0
        or not isinstance(run_token, str)
        or not isinstance(identity, dict)
        or not isinstance(identity.get("workspace"), dict)
    ):
        raise ValueError("candidate launch journal identity is invalid")
    if identity["workspace"].get("path") != spec.workspace:
        raise ValueError("candidate workspace does not match the journal workspace")

    validated = _revalidate_spec(spec)
    unit = candidate_scope_unit(run_id, run_token)
    expected_identity = {
        "scope_unit": unit,
        "argv_sha256": validated.argv_sha256,
        "adapter_id": validated.adapter_id,
        "launch_intent_revision": revision + 1,
    }

    # Collision or ambiguous observation fails closed and leaves the journal
    # untouched. This must happen before the durable launch intent.
    availability_check(run_id, run_token)

    current = session.read()
    if (
        current.get("schema_version") not in {6, 7, 8}
        or current.get("run_id") != run_id
        or current.get("run_token") != run_token
        or current.get("state") != "lease_armed"
        or current.get("revision") != revision
        or current.get("identity") != identity
    ):
        raise ValueError("candidate journal changed during launch preflight")

    recorded = session.transition(
        "lease_armed",
        "candidate_launch_intent",
        {"candidate": expected_identity},
    )
    verified = session.read()
    if (
        not isinstance(recorded, dict)
        or not isinstance(verified, dict)
        or verified.get("state") != "candidate_launch_intent"
        or verified.get("revision") != revision + 1
        or verified.get("identity", {}).get("candidate") != expected_identity
        or recorded != verified
    ):
        # The intent may already be durable. Never retry by launching; require
        # controller reconciliation from the journal.
        raise RuntimeError("candidate launch intent could not be verified after persistence")
    return verified


def _candidate_session_identity(session) -> tuple[dict, str, str]:
    if (
        not isinstance(getattr(session, "_run_id", None), str)
        or not isinstance(getattr(session, "_dir_fd", None), int)
        or not callable(getattr(session, "read", None))
        or not callable(getattr(session, "transition", None))
    ):
        raise ValueError("an active per-run LifecycleSession is required")
    journal = session.read()
    run_id = session._run_id
    if (
        not isinstance(journal, dict)
        or journal.get("schema_version") not in {6, 7, 8}
        or journal.get("run_id") != run_id
        or not isinstance(journal.get("run_token"), str)
        or type(journal.get("revision")) is not int
        or not isinstance(journal.get("identity"), dict)
        or not isinstance(journal["identity"].get("candidate"), dict)
    ):
        raise ValueError("a complete schema-v6/v7/v8 candidate journal is required")
    candidate = journal["identity"]["candidate"]
    launch_revision = candidate.get("launch_intent_revision")
    if type(launch_revision) is not int or launch_revision < 1 or launch_revision > journal["revision"]:
        raise ValueError("candidate launch intent is not durable in the journal")
    return journal, run_id, journal["run_token"]


def mark_candidate_started(
    session,
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    runner=subprocess.run,
) -> dict:
    """Persist candidate_started only after the exact journal-bound scope is live."""
    journal, run_id, run_token = _candidate_session_identity(session)
    if journal.get("state") != "candidate_launch_intent":
        raise ValueError("candidate start confirmation requires candidate_launch_intent")
    candidate_identity = journal["identity"]["candidate"]
    observed = inspect_candidate_scope(
        candidate_identity, run_id, run_token, cgroup_root, runner
    )
    if (
        observed.get("active_state") != "active"
        or not observed.get("populated")
        or observed.get("empty")
    ):
        raise ValueError("candidate scope is not active and populated; refusing candidate_started")

    recorded = session.transition("candidate_launch_intent", "candidate_started")
    verified = session.read()
    if (
        not isinstance(recorded, dict)
        or verified.get("state") != "candidate_started"
        or verified.get("revision") != journal["revision"] + 1
        or verified.get("identity", {}).get("candidate") != candidate_identity
        or recorded != verified
    ):
        raise RuntimeError("candidate_started transition could not be verified")
    return {"journal": verified, "observation": observed}


def stop_candidate(
    session,
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    runner=subprocess.run,
) -> dict:
    """Persist stop intent, quiesce the exact candidate scope, then persist stopped.

    If quiescence fails, the durable stop-intent remains for later reconciliation.
    No broad PID, process-name, or caller-supplied unit cleanup is performed.
    """
    journal, _, _ = _candidate_session_identity(session)
    state = journal.get("state")
    if state in {"candidate_launch_intent", "candidate_started"}:
        recorded_intent = session.transition(state, "candidate_stop_intent")
        intent = session.read()
        if (
            not isinstance(recorded_intent, dict)
            or intent.get("state") != "candidate_stop_intent"
            or intent.get("revision") != journal["revision"] + 1
            or intent.get("identity", {}).get("candidate") != journal["identity"]["candidate"]
            or recorded_intent != intent
        ):
            raise RuntimeError("candidate stop intent could not be verified")
    elif state in {"candidate_stop_intent", "candidate_stopped"}:
        intent = journal
    else:
        raise ValueError("candidate stop requires launch-intent, started, or stop-intent state")

    quiesced = quiesce_candidate_scope(
        session, cgroup_root=cgroup_root, runner=runner
    )
    if not quiesced.get("quiesced") or not quiesced.get("empty"):
        raise RuntimeError("candidate scope quiescence was not independently verified")

    if intent.get("state") == "candidate_stopped":
        verified = session.read()
        if verified.get("state") != "candidate_stopped":
            raise RuntimeError("candidate stopped journal state changed during verification")
        return {"journal": verified, "quiescence": quiesced}

    recorded_stopped = session.transition("candidate_stop_intent", "candidate_stopped")
    verified = session.read()
    if (
        not isinstance(recorded_stopped, dict)
        or verified.get("state") != "candidate_stopped"
        or verified.get("revision") != intent["revision"] + 1
        or verified.get("identity", {}).get("candidate") != intent["identity"]["candidate"]
        or recorded_stopped != verified
    ):
        raise RuntimeError("candidate_stopped transition could not be verified")
    return {"journal": verified, "quiescence": quiesced}
