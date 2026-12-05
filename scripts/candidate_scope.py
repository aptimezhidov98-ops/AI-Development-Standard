"""Deterministic identity helpers for controller-owned candidate systemd scopes."""

from __future__ import annotations

import hashlib
import re


_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_RUN_TOKEN = re.compile(r"^[0-9a-f]{64}$")
_SCOPE_UNIT = re.compile(r"^[A-Za-z0-9:_.@-]+\.scope$")
_SYSTEMD_UNIT_NAME_MAX_BYTES = 255


def candidate_scope_description(run_id: str, run_token: str) -> str:
    """Derive a non-secret second ownership marker for the transient scope."""
    candidate_scope_unit(run_id, run_token)
    fingerprint = hashlib.sha256(
        b"ai-development-standard-candidate\\0"
        + run_id.encode("ascii")
        + b"\\0"
        + run_token.encode("ascii")
    ).hexdigest()
    return (
        "AI Development Standard candidate "
        + "run_id=" + run_id
        + " identity_sha256=" + fingerprint
    )


def candidate_scope_control_group(run_id: str, run_token: str) -> str:
    """Derive the exact cgroup-v2 path used by controller-owned candidate scopes.

    Candidate scopes are created explicitly in system.slice. The adapter must
    pass --slice=system.slice; observers never trust a caller-supplied path.
    """
    return f"/system.slice/{candidate_scope_unit(run_id, run_token)}"


def candidate_scope_unit(run_id: str, run_token: str) -> str:
    """Derive the only permitted candidate scope unit from a journal identity.

    The random 256-bit run token prevents cross-run name reuse. The function
    deliberately accepts no caller-supplied unit name, PID, or workspace path.
    """
    if (
        not isinstance(run_id, str)
        or not _RUN_ID.fullmatch(run_id)
        or run_id in {".", ".."}
    ):
        raise ValueError("invalid run identifier")
    if not isinstance(run_token, str) or not _RUN_TOKEN.fullmatch(run_token):
        raise ValueError("invalid run token")

    unit = f"agent-candidate-{run_id}-{run_token}.scope"
    if (
        len(unit.encode("utf-8")) > _SYSTEMD_UNIT_NAME_MAX_BYTES
        or not _SCOPE_UNIT.fullmatch(unit)
    ):
        raise ValueError("derived candidate scope unit name is invalid")
    return unit
