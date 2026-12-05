"""Fail-closed inspection and quiescence for one systemd watchdog lease.

These helpers deliberately do not create units or wire a watchdog actor. They
inspect the exact timer/service pair recorded in the schema-v5 journal and
stop only that pair after ownership has been revalidated.
"""
from __future__ import annotations

import os
import re
import subprocess


_SYSTEMCTL = "/usr/bin/systemctl"
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_TIMER_UNIT = re.compile(r"^[A-Za-z0-9:_.@-]+\.timer$")
_SERVICE_UNIT = re.compile(r"^[A-Za-z0-9:_.@-]+\.service$")
_TOKEN = re.compile(r"^[0-9a-f]{64}$")
_MAX_OUTPUT = 64 * 1024
_COMMAND_TIMEOUT_SECONDS = 10

_TIMER_PROPERTIES = (
    "Id", "LoadState", "ActiveState", "SubState", "Triggers", "FragmentPath",
)
_SERVICE_PROPERTIES = (
    "Id", "LoadState", "ActiveState", "SubState", "TriggeredBy",
    "ExecStart", "User", "Group", "ControlGroup", "FragmentPath",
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
            result.returncode, command,
            output=getattr(result, "stdout", None),
            stderr=getattr(result, "stderr", None),
        )
    output = getattr(result, "stdout", None)
    if not isinstance(output, str):
        raise ValueError("systemctl returned non-text output")
    if len(output) > _MAX_OUTPUT:
        raise ValueError("systemctl output exceeded the inspection limit")
    return output


def _parse_properties(output: str, required: tuple[str, ...], label: str) -> dict[str, str]:
    properties: dict[str, str] = {}
    for line in output.splitlines():
        if not line:
            continue
        key, separator, value = line.partition("=")
        if not separator or not key or key in properties:
            raise ValueError(f"malformed or duplicate {label} property")
        properties[key] = value
    missing = set(required) - properties.keys()
    if missing:
        raise ValueError(f"{label} inspection omitted required properties")
    return properties


def _parse_exec_start(value: str) -> tuple[str, str]:
    if not value.startswith("{ ") or not value.endswith(" }"):
        raise ValueError("service ExecStart is not one unambiguous command")
    fields: dict[str, str] = {}
    for item in value[2:-2].split(" ; "):
        key, separator, field_value = item.partition("=")
        if not separator or not key or key in fields:
            raise ValueError("service ExecStart fields are malformed or ambiguous")
        fields[key] = field_value
    executable = fields.get("path")
    argv = fields.get("argv[]")
    if not executable or not argv:
        raise ValueError("service ExecStart omitted its executable or argv")
    return executable, argv


def _parse_jobs(output: str) -> list[dict[str, str]]:
    jobs = []
    for line in output.splitlines():
        if not line or line in {"No jobs running.", "0 jobs listed."}:
            continue
        fields = line.split()
        if len(fields) != 4 or not fields[0].isdecimal():
            raise ValueError("systemctl returned an ambiguous pending-job listing")
        jobs.append({
            "id": fields[0],
            "unit": fields[1],
            "type": fields[2],
            "state": fields[3],
        })
    return jobs


def _validate_request(
    lease: dict,
    run_id: str,
    expected_executable: str,
    expected_argv: list[str],
) -> tuple[str, str, str]:
    if not isinstance(lease, dict) or set(lease) != {
        "timer_unit", "service_unit", "run_token", "timer_trigger",
    }:
        raise ValueError("lease identity must contain exactly the schema-v5 fields")
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) or run_id in {".", ".."}:
        raise ValueError("invalid run identifier")
    timer_unit = lease["timer_unit"]
    service_unit = lease["service_unit"]
    run_token = lease["run_token"]
    if not isinstance(timer_unit, str) or not _TIMER_UNIT.fullmatch(timer_unit):
        raise ValueError("invalid recorded timer unit")
    if not isinstance(service_unit, str) or not _SERVICE_UNIT.fullmatch(service_unit):
        raise ValueError("invalid recorded service unit")
    if not isinstance(run_token, str) or not _TOKEN.fullmatch(run_token):
        raise ValueError("invalid recorded run token")
    if lease["timer_trigger"] != service_unit:
        raise ValueError("recorded timer trigger does not match the service unit")
    if (
        not isinstance(expected_executable, str)
        or not expected_executable.startswith("/")
        or not isinstance(expected_argv, list)
        or not expected_argv
        or expected_argv[0] != expected_executable
        or any(
            not isinstance(argument, str)
            or not argument
            or any(character.isspace() for character in argument)
            or ";" in argument
            for argument in expected_argv
        )
    ):
        raise ValueError("expected service command is invalid")
    for flag, expected in (("--run-id", run_id), ("--run-token", run_token)):
        positions = [index for index, value in enumerate(expected_argv) if value == flag]
        if len(positions) != 1 or positions[0] + 1 >= len(expected_argv):
            raise ValueError("expected service command is not bound to this run")
        if expected_argv[positions[0] + 1] != expected:
            raise ValueError("expected service command has a mismatched run identity")
    return timer_unit, service_unit, run_token


def _validate_control_group(control_group: str, service_unit: str, active_state: str) -> None:
    if control_group == "":
        if active_state != "inactive":
            raise ValueError("active systemd service has no ControlGroup identity")
        return
    group_parts = control_group.split("/") if isinstance(control_group, str) else []
    if (
        not isinstance(control_group, str)
        or not control_group.startswith("/")
        or control_group == "/"
        or control_group != os.path.normpath(control_group)
        or any(character.isspace() for character in control_group)
        or "\\x00" in control_group
        or any(part in {"", ".", ".."} for part in group_parts[1:])
        or not group_parts
        or group_parts[-1] != service_unit
    ):
        raise ValueError("systemd service ControlGroup does not match the recorded unit")


def inspect_systemd_lease(
    lease: dict,
    run_id: str,
    expected_executable: str,
    expected_argv: list[str],
    runner=subprocess.run,
) -> dict:
    """Verify timer/service ownership, command identity, root execution, and jobs.

    The function is read-only. Any missing, malformed, replaced, failed, or
    ambiguous observation raises; callers must treat that as a blocked lease.
    """
    timer_unit, service_unit, _run_token = _validate_request(
        lease, run_id, expected_executable, expected_argv
    )
    timer_output = _invoke_systemctl(
        [
            "show", "--no-pager", "--property=" + ",".join(_TIMER_PROPERTIES),
            timer_unit,
        ],
        runner,
    )
    service_output = _invoke_systemctl(
        [
            "show", "--no-pager", "--property=" + ",".join(_SERVICE_PROPERTIES),
            service_unit,
        ],
        runner,
    )
    jobs_output = _invoke_systemctl(
        ["list-jobs", "--no-legend", "--no-pager"],
        runner,
    )
    timer = _parse_properties(timer_output, _TIMER_PROPERTIES, "timer")
    service = _parse_properties(service_output, _SERVICE_PROPERTIES, "service")
    jobs = _parse_jobs(jobs_output)

    if timer["Id"] != timer_unit or service["Id"] != service_unit:
        raise ValueError("systemd unit identity differs from the journal")
    if timer["LoadState"] != "loaded" or service["LoadState"] != "loaded":
        raise ValueError("recorded systemd lease unit is not loaded")
    if timer["ActiveState"] not in {"active", "inactive"}:
        raise ValueError("timer is failed or in a transitional state")
    if service["ActiveState"] not in {"active", "inactive"}:
        raise ValueError("service is failed or in a transitional state")
    if not timer["SubState"] or not service["SubState"]:
        raise ValueError("systemd lease unit state is incomplete")
    if timer["Triggers"] != service_unit or service["TriggeredBy"] != timer_unit:
        raise ValueError("timer/service trigger relationship does not match the journal")
    if not timer["FragmentPath"].startswith("/") or not service["FragmentPath"].startswith("/"):
        raise ValueError("systemd lease unit fragment path is missing")
    control_group = service["ControlGroup"]
    _validate_control_group(control_group, service_unit, service["ActiveState"])
    if service["User"] not in {"", "root", "0"} or service["Group"] not in {"", "root", "0"}:
        raise ValueError("watchdog service is not configured to run as root")

    actual_executable, actual_argv = _parse_exec_start(service["ExecStart"])
    if actual_executable != expected_executable or actual_argv != " ".join(expected_argv):
        raise ValueError("watchdog service executable or arguments do not match this run")

    pending = [job for job in jobs if job["unit"] in {timer_unit, service_unit}]
    if pending:
        raise ValueError("pending systemd jobs exist for the recorded lease units")

    return {
        "timer": {
            "unit": timer_unit,
            "load_state": timer["LoadState"],
            "active_state": timer["ActiveState"],
            "sub_state": timer["SubState"],
            "triggers": timer["Triggers"],
            "fragment_path": timer["FragmentPath"],
        },
        "service": {
            "unit": service_unit,
            "load_state": service["LoadState"],
            "active_state": service["ActiveState"],
            "sub_state": service["SubState"],
            "triggered_by": service["TriggeredBy"],
            "executable": actual_executable,
            "argv": expected_argv.copy(),
            "user": service["User"],
            "group": service["Group"],
            "fragment_path": service["FragmentPath"],
            "control_group": control_group,
        },
        "pending_jobs": [],
    }


def _inspect_quiesced_lease(lease: dict, runner=subprocess.run) -> dict:
    """Recheck only the runtime facts needed after the exact pair was verified.

    systemd may garbage-collect an inactive transient service after its timer is
    stopped. The pre-stop full inspection already bound the service command and
    trigger relationship; this observation checks the exact unit ID, inactive
    state, ControlGroup, timer state, and pending jobs without requiring the
    unloaded unit's discarded ExecStart metadata.
    """
    timer_unit = lease["timer_unit"]
    service_unit = lease["service_unit"]
    timer_output = _invoke_systemctl(
        [
            "show", "--no-pager", "--property=" + ",".join(_TIMER_PROPERTIES),
            timer_unit,
        ],
        runner,
    )
    service_output = _invoke_systemctl(
        [
            "show", "--no-pager",
            "--property=Id,ActiveState,SubState,ControlGroup",
            service_unit,
        ],
        runner,
    )
    jobs_output = _invoke_systemctl(
        ["list-jobs", "--no-legend", "--no-pager"],
        runner,
    )
    timer = _parse_properties(timer_output, _TIMER_PROPERTIES, "timer")
    service = _parse_properties(
        service_output, ("Id", "ActiveState", "SubState", "ControlGroup"), "service"
    )
    jobs = _parse_jobs(jobs_output)

    if timer["Id"] != timer_unit or timer["LoadState"] != "loaded":
        raise ValueError("recorded watchdog timer identity is no longer loaded")
    if timer["ActiveState"] not in {"active", "inactive"} or not timer["SubState"]:
        raise ValueError("recorded watchdog timer is failed or transitional")
    if timer["Triggers"] != service_unit or not timer["FragmentPath"].startswith("/"):
        raise ValueError("recorded watchdog timer relationship changed")
    if service["Id"] != service_unit:
        raise ValueError("systemd service identity differs from the journal")
    if service["ActiveState"] not in {"active", "inactive"} or not service["SubState"]:
        raise ValueError("recorded watchdog service is failed or transitional")
    _validate_control_group(service["ControlGroup"], service_unit, service["ActiveState"])

    pending = [job for job in jobs if job["unit"] in {timer_unit, service_unit}]
    if pending:
        raise ValueError("pending systemd jobs exist for the recorded lease units")

    return {
        "timer": {
            "unit": timer_unit,
            "load_state": timer["LoadState"],
            "active_state": timer["ActiveState"],
            "sub_state": timer["SubState"],
            "triggers": timer["Triggers"],
            "fragment_path": timer["FragmentPath"],
        },
        "service": {
            "unit": service_unit,
            "load_state": service.get("LoadState", "not-rechecked"),
            "active_state": service["ActiveState"],
            "sub_state": service["SubState"],
            "triggered_by": timer_unit,
            "control_group": service["ControlGroup"],
        },
        "pending_jobs": [],
        "identity_verified_before_stop": True,
    }


def quiesce_systemd_lease(
    lease: dict,
    run_id: str,
    expected_executable: str,
    expected_argv: list[str],
    runner=subprocess.run,
) -> dict:
    """Stop only a freshly verified timer/service pair and verify quiescence.

    The complete unit identity is checked before any stop. The timer is stopped
    first; afterward systemd may unload an inactive transient service. A
    minimal read-only observation is therefore used to verify its exact ID,
    inactive state, ControlGroup, and pending jobs. An already-inactive service
    is not stopped again.
    """
    timer_unit, service_unit, _run_token = _validate_request(
        lease, run_id, expected_executable, expected_argv
    )
    inspect_systemd_lease(
        lease, run_id, expected_executable, expected_argv, runner=runner
    )
    _invoke_systemctl(
        ["--job-mode=fail", "stop", timer_unit],
        runner,
    )
    after_timer_stop = _inspect_quiesced_lease(lease, runner=runner)
    if after_timer_stop["timer"]["active_state"] != "inactive":
        raise RuntimeError("recorded watchdog timer did not become inactive")

    if after_timer_stop["service"]["active_state"] == "active":
        _invoke_systemctl(
            ["--job-mode=fail", "stop", service_unit],
            runner,
        )
    after_service_stop = _inspect_quiesced_lease(lease, runner=runner)
    if (
        after_service_stop["timer"]["active_state"] != "inactive"
        or after_service_stop["service"]["active_state"] != "inactive"
        or after_service_stop["pending_jobs"]
    ):
        raise RuntimeError("recorded watchdog lease is not fully quiescent")
    return after_service_stop
