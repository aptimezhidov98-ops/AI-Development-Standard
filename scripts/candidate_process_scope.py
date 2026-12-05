"""Exact, fail-closed observation and quiescence of candidate systemd scopes."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

from scripts import process_scope
from scripts.candidate_scope import (
    candidate_scope_control_group,
    candidate_scope_description,
    candidate_scope_unit,
)


_HAS_SECURE_DIR_OPEN = process_scope._HAS_SECURE_DIR_OPEN
_SYSTEMCTL = "/usr/bin/systemctl"
_MAX_OUTPUT = 64 * 1024
_COMMAND_TIMEOUT_SECONDS = 10
_ADAPTER_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_PROPERTIES = (
    "Id",
    "Description",
    "LoadState",
    "ActiveState",
    "SubState",
    "ControlGroup",
    "Type",
    "Slice",
    "KillMode",
    "SendSIGKILL",
    "Delegate",
)


def _invoke_systemctl(arguments: list[str], runner=subprocess.run) -> str:
    command = [_SYSTEMCTL, "--system", *arguments]
    result = runner(
        command,
        check=True,
        text=True,
        capture_output=True,
        timeout=_COMMAND_TIMEOUT_SECONDS,
        env={**os.environ, "LC_ALL": "C"},
    )
    if getattr(result, "returncode", 0) != 0:
        raise subprocess.CalledProcessError(
            result.returncode,
            command,
            output=getattr(result, "stdout", None),
            stderr=getattr(result, "stderr", None),
        )
    output = getattr(result, "stdout", None)
    if not isinstance(output, str):
        raise ValueError("systemctl returned non-text output")
    if len(output) > _MAX_OUTPUT:
        raise ValueError("systemctl output exceeded the inspection limit")
    return output


def _parse_properties(output: str) -> dict[str, str]:
    properties: dict[str, str] = {}
    for line in output.splitlines():
        if not line:
            continue
        key, separator, value = line.partition("=")
        if not separator or not key or key in properties:
            raise ValueError("candidate scope properties are malformed or duplicated")
        properties[key] = value
    required = {"Id", "LoadState", "ActiveState", "SubState", "ControlGroup"}
    missing = required - properties.keys()
    if missing:
        raise ValueError(
            "candidate scope inspection omitted required properties: "
            + ", ".join(sorted(missing))
        )
    return properties


def _parse_jobs(output: str) -> list[dict[str, str]]:
    jobs = []
    seen_ids = set()
    for line in output.splitlines():
        if not line or line in {"No jobs running.", "0 jobs listed."}:
            continue
        fields = line.split()
        if len(fields) != 4 or not fields[0].isdecimal() or fields[0] in seen_ids:
            raise ValueError("systemctl returned an ambiguous pending-job listing")
        seen_ids.add(fields[0])
        jobs.append({
            "id": fields[0],
            "unit": fields[1],
            "type": fields[2],
            "state": fields[3],
        })
    return jobs


def _validate_candidate_identity(
    candidate_identity: dict,
    run_id: str,
    run_token: str,
) -> tuple[str, str, str]:
    if not isinstance(candidate_identity, dict) or set(candidate_identity) != {
        "scope_unit",
        "argv_sha256",
        "adapter_id",
        "launch_intent_revision",
    }:
        raise ValueError("a complete persisted candidate launch identity is required")
    expected_unit = candidate_scope_unit(run_id, run_token)
    expected_control_group = candidate_scope_control_group(run_id, run_token)
    if candidate_identity["scope_unit"] != expected_unit:
        raise ValueError("candidate scope unit does not match the journal run identity")
    if (
        not isinstance(candidate_identity["argv_sha256"], str)
        or not _SHA256.fullmatch(candidate_identity["argv_sha256"])
    ):
        raise ValueError("candidate argv digest is invalid")
    if (
        not isinstance(candidate_identity["adapter_id"], str)
        or not _ADAPTER_ID.fullmatch(candidate_identity["adapter_id"])
    ):
        raise ValueError("candidate adapter identity is invalid")
    revision = candidate_identity["launch_intent_revision"]
    if type(revision) is not int or revision < 1:
        raise ValueError("candidate launch intent revision is invalid")
    return expected_unit, expected_control_group, candidate_scope_description(run_id, run_token)


def _read_systemd_snapshot(unit: str, runner) -> tuple[dict[str, str], list[dict[str, str]]]:
    properties_output = _invoke_systemctl(
        [
            "show",
            "--no-pager",
            "--property=" + ",".join(_PROPERTIES),
            unit,
        ],
        runner,
    )
    properties = _parse_properties(properties_output)
    if properties["Id"] != unit:
        raise ValueError("systemd candidate scope ID differs from the journal")
    jobs = _parse_jobs(
        _invoke_systemctl(["list-jobs", "--no-legend", "--no-pager"], runner)
    )
    pending = [job for job in jobs if job["unit"] == unit]
    if pending:
        raise ValueError("pending systemd jobs exist for the candidate scope")
    return properties, pending


def _validate_systemd_scope(
    properties: dict[str, str],
    unit: str,
    expected_control_group: str,
    expected_description: str,
) -> tuple[bool, bool]:
    """Return (unit_loaded, unit_active) after exact ownership checks."""
    load_state = properties["LoadState"]
    active_state = properties["ActiveState"]
    sub_state = properties["SubState"]
    control_group = properties["ControlGroup"]

    if active_state not in {"active", "inactive"}:
        raise ValueError("candidate scope is failed or in a transitional state")
    if active_state == "active" and sub_state != "running":
        raise ValueError("active candidate scope has an unexpected substate")
    if active_state == "inactive" and sub_state != "dead":
        raise ValueError("inactive candidate scope has an unexpected substate")

    if load_state == "loaded":
        missing = set(_PROPERTIES) - properties.keys()
        if missing:
            raise ValueError(
                "loaded candidate scope omitted required ownership properties: "
                + ", ".join(sorted(missing))
            )
        if (
            properties["Description"] != expected_description
            or properties["Type"] != "scope"
            or properties["Slice"] != "system.slice"
            or properties["KillMode"] != "control-group"
            or properties["SendSIGKILL"].lower() != "yes"
            or properties["Delegate"].lower() != "no"
        ):
            raise ValueError("candidate scope type, slice, or kill policy is unsafe")
        if control_group not in {"", expected_control_group}:
            raise ValueError("candidate scope ControlGroup differs from its derived identity")
        if active_state == "active" and control_group != expected_control_group:
            raise ValueError("active candidate scope has no exact ControlGroup")
        return True, active_state == "active"

    if load_state == "not-found":
        if (
            active_state != "inactive"
            or sub_state != "dead"
            or control_group != ""
            or properties.get("Description", "") not in {"", unit}
            or properties.get("Type", "") != ""
            or properties.get("Slice", "") != ""
        ):
            raise ValueError("garbage-collected candidate scope has contradictory unit state")
        return False, False

    raise ValueError("candidate scope is not loaded or safely garbage-collected")


def assert_candidate_scope_available(
    run_id: str,
    run_token: str,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    runner=subprocess.run,
) -> dict:
    """Prove the token-derived unit name is unused before launch intent.

    Any loaded unit, pending job, or pre-existing cgroup directory is a
    collision. The controller must call this before writing candidate launch
    intent; it must never adopt or stop a pre-existing unit.
    """
    if not process_scope._HAS_SECURE_DIR_OPEN:
        raise NotImplementedError(
            "candidate scope observation requires POSIX descriptor-relative no-follow opens"
        )
    unit = candidate_scope_unit(run_id, run_token)
    expected_control_group = candidate_scope_control_group(run_id, run_token)
    expected_description = candidate_scope_description(run_id, run_token)

    before, _ = _read_systemd_snapshot(unit, runner)
    unit_loaded, unit_active = _validate_systemd_scope(
        before, unit, expected_control_group, expected_description
    )
    if unit_loaded or unit_active:
        raise ValueError("candidate scope unit name is already loaded; refusing collision")

    cgroup = process_scope.inspect_cgroup_v2_scope(
        expected_control_group, unit, cgroup_root, allow_missing=True
    )
    if not cgroup["removed"]:
        raise ValueError("candidate cgroup path already exists; refusing collision")

    after, _ = _read_systemd_snapshot(unit, runner)
    if after != before:
        raise ValueError("candidate scope state changed during collision check")
    return {"unit": unit, "control_group": expected_control_group, "available": True}


def inspect_candidate_scope(
    candidate_identity: dict,
    run_id: str,
    run_token: str,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    runner=subprocess.run,
) -> dict:
    """Observe the exact journal-bound candidate scope without mutating it.

    The systemd state and pending-job list are sampled both before and after
    the descriptor-relative cgroup observation. A missing final cgroup is
    accepted only when the exact derived unit is inactive or not-found and no
    matching systemd job is pending. Missing ancestors and path substitutions
    always fail closed.
    """
    if not process_scope._HAS_SECURE_DIR_OPEN:
        raise NotImplementedError(
            "candidate scope observation requires POSIX descriptor-relative no-follow opens"
        )
    unit, expected_control_group, expected_description = _validate_candidate_identity(
        candidate_identity, run_id, run_token
    )
    before, _ = _read_systemd_snapshot(unit, runner)
    unit_loaded, unit_active = _validate_systemd_scope(
        before, unit, expected_control_group, expected_description
    )

    actual_control_group = before["ControlGroup"] or expected_control_group
    cgroup = process_scope.inspect_cgroup_v2_scope(
        actual_control_group,
        unit,
        cgroup_root,
        allow_missing=not unit_active,
    )
    if unit_active and not cgroup["populated"]:
        raise ValueError("active candidate scope has no populated cgroup")
    if not unit_active and cgroup["populated"]:
        raise ValueError("inactive candidate scope still has populated processes")

    after, _ = _read_systemd_snapshot(unit, runner)
    if after != before:
        raise ValueError("candidate systemd scope state changed during observation")

    return {
        "unit": unit,
        "unit_loaded": unit_loaded,
        "active_state": before["ActiveState"],
        "sub_state": before["SubState"],
        "control_group": actual_control_group,
        "expected_control_group": expected_control_group,
        **cgroup,
    }


def quiesce_candidate_scope(
    session,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    runner=subprocess.run,
) -> dict:
    """Stop only the journal-bound candidate scope and independently prove it empty.

    The caller MUST hold the existing per-run lifecycle_session lock for the
    entire operation. The session must show schema v6, the immutable candidate
    identity, and a durable candidate-stop intent before this function may
    mutate systemd. The scope's KillMode=control-group, SendSIGKILL=yes, and
    Delegate=no properties are verified before stop. A successful systemctl
    exit is not accepted as proof: a fresh systemd/job/cgroup observation must
    confirm inactivity and an empty or safely garbage-collected cgroup.
    """
    run_id = getattr(session, "_run_id", None)
    if (
        not isinstance(run_id, str)
        or not isinstance(getattr(session, "_dir_fd", None), int)
        or not callable(getattr(session, "read", None))
        or not callable(getattr(session, "transition", None))
    ):
        raise ValueError("an active per-run LifecycleSession is required")
    journal = session.read()
    if (
        not isinstance(journal, dict)
        or journal.get("schema_version") != 6
        or journal.get("run_id") != run_id
        or journal.get("state") not in {
            "candidate_stop_intent",
            "candidate_stopped",
            "watchdog_candidate_stop_intent",
            "watchdog_candidate_stopped",
        }
    ):
        raise ValueError("candidate quiescence requires a schema-v6 durable stop state")
    identity = journal.get("identity")
    if not isinstance(identity, dict):
        raise ValueError("candidate journal identity is missing")
    candidate_identity = identity.get("candidate")
    if not isinstance(candidate_identity, dict):
        raise ValueError("candidate journal identity is missing")
    run_token = journal.get("run_token")
    if not isinstance(run_token, str):
        raise ValueError("candidate journal run token is invalid")
    revision = journal.get("revision")
    launch_revision = candidate_identity.get("launch_intent_revision")
    if (
        type(revision) is not int
        or type(launch_revision) is not int
        or launch_revision > revision
    ):
        raise ValueError("candidate launch intent revision is not present in the journal history")

    observed = inspect_candidate_scope(
        candidate_identity, run_id, run_token, cgroup_root, runner
    )
    if observed["empty"]:
        return {**observed, "quiesced": True}

    unit = observed["unit"]
    _invoke_systemctl(["stop", unit], runner)
    final = inspect_candidate_scope(
        candidate_identity, run_id, run_token, cgroup_root, runner
    )
    if not final["empty"] or final["active_state"] != "inactive":
        raise ValueError("candidate scope did not become inactive and empty")
    return {**final, "quiesced": True}
