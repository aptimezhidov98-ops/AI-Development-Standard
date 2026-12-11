"""Exact, fail-closed observation and quiescence of Generic Runner finalizer scopes.

The finalizer scope is deliberately distinct from the candidate-agent scope.
Its identity is derived from the root-only journal token; only the token digest
appears in the public systemd unit name and Description.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import subprocess
import time

from scripts import process_scope


_SYSTEMCTL = "/usr/bin/systemctl"
_MAX_OUTPUT = 64 * 1024
_COMMAND_TIMEOUT_SECONDS = 10
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_RUN_TOKEN = re.compile(r"^[0-9a-f]{64}$")
_UNIT = re.compile(r"^[A-Za-z0-9:_.@-]+\.scope$")
_PROPERTIES = (
    "Id", "Description", "LoadState", "ActiveState", "SubState",
    "ControlGroup", "Slice", "KillMode", "SendSIGKILL", "Delegate",
)


def finalizer_scope_unit(run_id: str, run_token: str) -> str:
    """Derive a deterministic finalizer unit without exposing the journal token."""
    if (
        not isinstance(run_id, str)
        or not _RUN_ID.fullmatch(run_id)
        or run_id in {".", ".."}
        or not isinstance(run_token, str)
        or not _RUN_TOKEN.fullmatch(run_token)
    ):
        raise ValueError("invalid finalizer scope journal identity")
    digest = hashlib.sha256(
        b"ai-development-standard-finalizer\0"
        + run_id.encode("ascii") + b"\0" + run_token.encode("ascii")
    ).hexdigest()
    unit = f"agent-finalizer-{run_id}-{digest}.scope"
    if len(unit.encode("utf-8")) > 255 or not _UNIT.fullmatch(unit):
        raise ValueError("derived finalizer scope unit name is invalid")
    return unit


def finalizer_scope_description(run_id: str, run_token: str) -> str:
    unit = finalizer_scope_unit(run_id, run_token)
    digest = unit.removeprefix(f"agent-finalizer-{run_id}-").removesuffix(".scope")
    return (
        "AI Development Standard finalizer "
        + "run_id=" + run_id
        + " identity_sha256=" + digest
    )


def finalizer_scope_control_group(run_id: str, run_token: str) -> str:
    return "/system.slice/" + finalizer_scope_unit(run_id, run_token)


def _invoke_systemctl(arguments: list[str], runner=subprocess.run) -> str:
    command = [_SYSTEMCTL, "--system", *arguments]
    result = runner(
        command, check=True, text=True, capture_output=True,
        timeout=_COMMAND_TIMEOUT_SECONDS,
        env={**os.environ, "LC_ALL": "C"},
    )
    if getattr(result, "returncode", 0) != 0:
        raise subprocess.CalledProcessError(
            result.returncode, command,
            output=getattr(result, "stdout", None),
            stderr=getattr(result, "stderr", None),
        )
    output = getattr(result, "stdout", None)
    if not isinstance(output, str):
        raise ValueError("systemctl returned non-text finalizer scope output")
    if len(output) > _MAX_OUTPUT:
        raise ValueError("systemctl finalizer scope output exceeded the inspection limit")
    return output


def _parse_properties(output: str) -> dict[str, str]:
    properties = {}
    for line in output.splitlines():
        if not line:
            continue
        key, separator, value = line.partition("=")
        if not separator or not key or key in properties:
            raise ValueError("finalizer scope properties are malformed or duplicated")
        properties[key] = value
    required = {"Id", "LoadState", "ActiveState", "SubState", "ControlGroup"}
    if required - properties.keys():
        raise ValueError("systemctl omitted required finalizer scope properties")
    return properties


def _parse_jobs(output: str) -> list[dict[str, str]]:
    jobs = []
    seen = set()
    for line in output.splitlines():
        if not line or line in {"No jobs running.", "0 jobs listed."}:
            continue
        fields = line.split()
        if len(fields) != 4 or not fields[0].isdecimal() or fields[0] in seen:
            raise ValueError("systemctl returned an ambiguous finalizer pending-job listing")
        seen.add(fields[0])
        jobs.append({"id": fields[0], "unit": fields[1], "type": fields[2], "state": fields[3]})
    return jobs


def _read_snapshot(unit: str, runner) -> dict:
    properties = _parse_properties(_invoke_systemctl([
        "show", "--no-pager", "--property=" + ",".join(_PROPERTIES), unit,
    ], runner))
    if properties["Id"] != unit:
        raise ValueError("systemd finalizer scope ID differs from its derived identity")
    jobs = _parse_jobs(_invoke_systemctl([
        "list-jobs", "--no-legend", "--no-pager",
    ], runner))
    if any(job["unit"] == unit for job in jobs):
        raise ValueError("pending systemd jobs exist for the finalizer scope")
    return properties


def _validate_scope(properties: dict[str, str], unit: str, control_group: str,
                    description: str) -> tuple[bool, bool]:
    load_state = properties["LoadState"]
    active_state = properties["ActiveState"]
    sub_state = properties["SubState"]
    if active_state not in {"active", "inactive"}:
        raise ValueError("finalizer scope is failed or in a transitional state")
    if (active_state == "active" and sub_state != "running") or (
        active_state == "inactive" and sub_state != "dead"
    ):
        raise ValueError("finalizer scope has an unexpected active/substate pair")

    if load_state == "loaded":
        if set(_PROPERTIES) - properties.keys():
            raise ValueError("loaded finalizer scope omitted ownership properties")
        if (
            properties["Description"] != description
            or properties["Slice"] != "system.slice"
            or properties["KillMode"] != "control-group"
            or properties["SendSIGKILL"].lower() != "yes"
            or properties["Delegate"].lower() != "no"
        ):
            raise ValueError("finalizer scope ownership or kill policy is unsafe")
        if properties["ControlGroup"] not in {"", control_group}:
            raise ValueError("finalizer ControlGroup differs from its derived identity")
        if active_state == "active" and properties["ControlGroup"] != control_group:
            raise ValueError("active finalizer scope has no exact ControlGroup")
        return True, active_state == "active"

    if load_state == "not-found":
        if (
            active_state != "inactive" or sub_state != "dead"
            or properties["ControlGroup"] != ""
            or properties.get("Description", "") not in {"", unit}
            or properties.get("Slice", "") != ""
        ):
            raise ValueError("garbage-collected finalizer scope has contradictory state")
        return False, False
    raise ValueError("finalizer scope is not loaded or safely garbage-collected")


def assert_finalizer_worker_scope(
    run_id: str,
    scope_unit: str,
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup_path: Path = Path("/proc/self/cgroup"),
) -> dict:
    """Prove the current unprivileged worker is inside its exact run-bound scope."""
    if (
        not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id)
        or run_id in {".", ".."}
        or not isinstance(scope_unit, str)
        or re.fullmatch(
            rf"agent-finalizer-{re.escape(run_id)}-[0-9a-f]{{64}}\\.scope",
            scope_unit,
        ) is None
    ):
        raise ValueError("finalizer worker scope identity is invalid")
    try:
        lines = Path(proc_cgroup_path).read_text(encoding="ascii").splitlines()
    except OSError as error:
        raise ValueError("finalizer worker cgroup membership is unavailable") from error
    memberships = [
        line[3:] for line in lines if line.startswith("0::")
    ]
    expected = "/system.slice/" + scope_unit
    if len(memberships) != 1 or memberships[0] != expected:
        raise ValueError("finalizer worker is not running inside its exact systemd scope")
    observation = process_scope.inspect_cgroup_v2_scope(
        expected, scope_unit, cgroup_root, allow_missing=False
    )
    if not observation.get("populated"):
        raise ValueError("finalizer worker scope is not populated")
    return observation


def assert_finalizer_scope_available(
    run_id: str, run_token: str,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    runner=subprocess.run,
) -> dict:
    """Prove the exact run-derived finalizer unit is unused before acceptance."""
    if not process_scope._HAS_SECURE_DIR_OPEN:
        raise NotImplementedError("finalizer scope requires secure POSIX cgroup observation")
    unit = finalizer_scope_unit(run_id, run_token)
    control_group = finalizer_scope_control_group(run_id, run_token)
    description = finalizer_scope_description(run_id, run_token)
    before = _read_snapshot(unit, runner)
    loaded, active = _validate_scope(before, unit, control_group, description)
    if loaded or active:
        raise ValueError("finalizer scope unit is already loaded; refusing to adopt it")
    cgroup = process_scope.inspect_cgroup_v2_scope(
        control_group, unit, cgroup_root, allow_missing=True
    )
    if not cgroup["removed"]:
        raise ValueError("finalizer cgroup path already exists; refusing collision")
    if _read_snapshot(unit, runner) != before:
        raise ValueError("finalizer scope changed during collision check")
    return {
        "unit": unit, "control_group": control_group,
        "description": description, "available": True,
    }


def inspect_finalizer_scope(
    run_id: str, run_token: str,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    runner=subprocess.run,
) -> dict:
    """Observe the exact finalizer scope; never mutates systemd or cgroups."""
    if not process_scope._HAS_SECURE_DIR_OPEN:
        raise NotImplementedError("finalizer scope requires secure POSIX cgroup observation")
    unit = finalizer_scope_unit(run_id, run_token)
    control_group = finalizer_scope_control_group(run_id, run_token)
    description = finalizer_scope_description(run_id, run_token)
    before = _read_snapshot(unit, runner)
    loaded, active = _validate_scope(before, unit, control_group, description)
    actual_group = before["ControlGroup"] or control_group
    cgroup = process_scope.inspect_cgroup_v2_scope(
        actual_group, unit, cgroup_root, allow_missing=not active
    )
    if active and not cgroup["populated"]:
        raise ValueError("active finalizer scope has no populated cgroup")
    if not active and cgroup["populated"]:
        raise ValueError("inactive finalizer scope still has populated processes")
    if _read_snapshot(unit, runner) != before:
        raise ValueError("finalizer systemd scope changed during observation")
    return {
        "unit": unit, "unit_loaded": loaded,
        "active_state": before["ActiveState"], "sub_state": before["SubState"],
        **cgroup,
    }


def quiesce_finalizer_scope(
    run_id: str, run_token: str,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    runner=subprocess.run,
    *,
    state_dir: Path | None = None,
    launcher_wait_seconds: float = 30.0,
    poll_interval_seconds: float = 0.1,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
    proc_root: Path = Path("/proc"),
) -> dict:
    """Stop the exact scope and prove both it and its outer launcher are gone.

    When a root-owned launch-intent record exists, an absent scope is not
    considered quiescent while the recorded launcher is still alive: it may
    be between the durable intent and systemd scope creation. After stopping
    the scope, wait for systemd-run's outer launcher to return before allowing
    watchdog unmount. Timeout is fail-closed.
    """
    intent = None
    if state_dir is not None:
        from scripts import finalizer_launch_intent
        try:
            intent = finalizer_launch_intent.read_finalizer_launch_intent(
                state_dir, run_id, run_token, owner_uid=0
            )
        except FileNotFoundError:
            intent = None

    deadline = monotonic_fn() + launcher_wait_seconds
    observed = inspect_finalizer_scope(run_id, run_token, cgroup_root, runner)
    while (
        intent is not None
        and observed["empty"]
        and finalizer_launch_intent.launcher_identity_alive(
            intent["launcher"], proc_root
        )
    ):
        if monotonic_fn() >= deadline:
            raise RuntimeError(
                "finalizer launcher is alive but its exact scope is not observable"
            )
        sleep_fn(poll_interval_seconds)
        observed = inspect_finalizer_scope(run_id, run_token, cgroup_root, runner)

    if not observed["empty"]:
        unit = finalizer_scope_unit(run_id, run_token)
        _invoke_systemctl(["--job-mode=fail", "stop", unit], runner)
        observed = inspect_finalizer_scope(run_id, run_token, cgroup_root, runner)
    if not observed["empty"] or observed["active_state"] != "inactive":
        raise ValueError("finalizer scope did not become inactive and empty")

    if intent is not None:
        while finalizer_launch_intent.launcher_identity_alive(
            intent["launcher"], proc_root
        ):
            if monotonic_fn() >= deadline:
                raise RuntimeError(
                    "finalizer scope is empty but its outer launcher has not exited"
                )
            sleep_fn(poll_interval_seconds)

    return {**observed, "quiesced": True, "launcher_gone": True}
