"""Controller-owned, journal-first candidate launch preparation.

This module records launch intent only. It never starts a process, invokes
systemd-run, reads credential values, or changes the lease/watchdog state.
The caller must hold the shared per-run LifecycleSession lock throughout.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from scripts.candidate_adapter import CandidateLaunchSpec, build_candidate_launch_spec
from scripts.candidate_process_scope import assert_candidate_scope_available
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
        or journal.get("schema_version") != 6
        or journal.get("run_id") != run_id
        or journal.get("state") != "lease_armed"
    ):
        raise ValueError("candidate launch requires a schema-v6 lease_armed journal")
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
        current.get("schema_version") != 6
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
