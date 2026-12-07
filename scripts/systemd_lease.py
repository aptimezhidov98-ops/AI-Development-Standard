"""Journal-first creation, fail-closed inspection, and quiescence for one systemd watchdog lease.

The v7 arm actor records the exact timer/service identity before invoking
systemd-run. Runtime readback, not the command's exit status, confirms arming.
Legacy inspection and quiescence remain available for existing v5/v6 leases.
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
    "LastTriggerUSecMonotonic",
)
_SERVICE_PROPERTIES = (
    "Id", "LoadState", "ActiveState", "SubState", "TriggeredBy",
    "ExecStart", "User", "Group", "ControlGroup", "FragmentPath", "RefuseManualStart",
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
        or "\x00" in control_group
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
    *,
    require_timer_only_start: bool = False,
) -> dict:
    """Verify timer/service ownership, command identity, root execution, and jobs.

    The function is read-only. Any missing, malformed, replaced, failed, or
    ambiguous observation raises; callers must treat that as a blocked lease.
    """
    timer_unit, service_unit, _run_token = _validate_request(
        lease, run_id, expected_executable, expected_argv
    )
    timer_properties = _TIMER_PROPERTIES
    timer_output = _invoke_systemctl(
        [
            "show", "--no-pager", "--property=" + ",".join(timer_properties),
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
    timer = _parse_properties(timer_output, timer_properties, "timer")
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
    if timer["LastTriggerUSecMonotonic"] not in {"", "0"} and not timer["LastTriggerUSecMonotonic"].isdecimal():
        raise ValueError("watchdog timer trigger timestamp is malformed")
    if not timer["FragmentPath"].startswith("/") or not service["FragmentPath"].startswith("/"):
        raise ValueError("systemd lease unit fragment path is missing")
    control_group = service["ControlGroup"]
    _validate_control_group(control_group, service_unit, service["ActiveState"])
    if service["User"] not in {"", "root", "0"} or service["Group"] not in {"", "root", "0"}:
        raise ValueError("watchdog service is not configured to run as root")
    if require_timer_only_start and service["RefuseManualStart"].lower() != "yes":
        raise ValueError("watchdog service permits manual start outside its timer trigger")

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
            "last_trigger_monotonic_usec": timer["LastTriggerUSecMonotonic"],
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
            "refuse_manual_start": service["RefuseManualStart"].lower(),
        },
        "pending_jobs": [],
    }



def inspect_fired_watchdog_invocation(
    lease: dict,
    run_id: str,
    expected_executable: str,
    expected_argv: list[str],
    *,
    pid: int | None = None,
    invocation_id: str | None = None,
    timer_trigger_unit: str | None = None,
    timer_trigger_monotonic_usec: str | None = None,
    runner=subprocess.run,
) -> dict:
    """Prove this process is the exact service invocation triggered by its lease timer.

    systemd may garbage-collect a transient timer after it fires. If the timer
    remains queryable, its exact identity and trigger relationship are checked;
    a nonzero LastTrigger timestamp is corroborating evidence when available.
    If it remains loaded, systemd may omit transient-unit relationship and
    fragment metadata after elapse; any metadata it does expose must match.
    If it has been unloaded, the exact active service invocation is still
    checked, including RefuseManualStart=yes: the unique service cannot be
    manually started. Trigger environment variables are best-effort.
    """
    timer_unit, service_unit, _run_token = _validate_request(
        lease, run_id, expected_executable, expected_argv
    )
    expected_pid = os.getpid() if pid is None else pid
    expected_invocation = (
        os.environ.get("INVOCATION_ID") if invocation_id is None else invocation_id
    )
    trigger_unit = (
        os.environ.get("TRIGGER_UNIT")
        if timer_trigger_unit is None else timer_trigger_unit
    )
    trigger_usec = (
        os.environ.get("TRIGGER_TIMER_MONOTONIC_USEC")
        if timer_trigger_monotonic_usec is None else timer_trigger_monotonic_usec
    )
    if type(expected_pid) is not int or expected_pid <= 0:
        raise ValueError("watchdog process PID is invalid")
    if (
        not isinstance(expected_invocation, str)
        or not re.fullmatch(r"[0-9a-f]{32}", expected_invocation)
    ):
        raise ValueError("systemd watchdog invocation ID is missing or invalid")
    if trigger_unit is not None and trigger_unit != timer_unit:
        raise ValueError("systemd timer trigger unit does not match the recorded lease")
    if trigger_usec is not None and (
        not isinstance(trigger_usec, str)
        or not trigger_usec.isdecimal()
        or int(trigger_usec) <= 0
    ):
        raise ValueError("systemd timer trigger monotonic timestamp is invalid")

    timer = _parse_properties(
        _invoke_systemctl(
            [
                "show", "--no-pager",
                "--property=Id,LoadState,ActiveState,SubState,Triggers,FragmentPath,LastTriggerUSecMonotonic",
                timer_unit,
            ],
            runner,
        ),
        (
            "Id", "LoadState", "ActiveState", "SubState", "Triggers",
            "FragmentPath", "LastTriggerUSecMonotonic",
        ),
        "watchdog timer firing",
    )
    service = _parse_properties(
        _invoke_systemctl(
            [
                "show", "--no-pager",
                "--property=Id,LoadState,ActiveState,SubState,TriggeredBy,ExecStart,User,Group,ControlGroup,FragmentPath,RefuseManualStart,MainPID,InvocationID",
                service_unit,
            ],
            runner,
        ),
        (
            "Id", "LoadState", "ActiveState", "SubState", "TriggeredBy",
            "ExecStart", "User", "Group", "ControlGroup", "FragmentPath",
            "RefuseManualStart", "MainPID", "InvocationID",
        ),
        "watchdog service invocation",
    )
    jobs = _parse_jobs(
        _invoke_systemctl(["list-jobs", "--no-legend", "--no-pager"], runner)
    )
    pending = [job for job in jobs if job["unit"] in {timer_unit, service_unit}]

    observed_trigger = timer["LastTriggerUSecMonotonic"]
    timer_loaded = timer["LoadState"] == "loaded"
    timer_unloaded = timer["LoadState"] == "not-found"
    if timer["Id"] != timer_unit:
        raise ValueError("watchdog timer identity differs from the recorded lease")
    if timer_loaded:
        if (
            timer["ActiveState"] not in {"active", "inactive"}
            or not timer["SubState"]
            or timer["Triggers"] not in {"", service_unit}
            or (
                timer["FragmentPath"] != ""
                and not timer["FragmentPath"].startswith("/")
            )
            or (
                observed_trigger.isdecimal()
                and int(observed_trigger) > 0
                and trigger_usec is not None
                and observed_trigger != trigger_usec
            )
        ):
            raise ValueError("loaded watchdog timer identity or firing observation is ambiguous")
    elif timer_unloaded:
        if (
            timer["ActiveState"] != "inactive"
            or timer["SubState"] != "dead"
            or (trigger_usec is not None and int(trigger_usec) <= 0)
        ):
            raise ValueError("unloaded watchdog timer has an ambiguous runtime state")
    else:
        raise ValueError("watchdog timer load state is unsupported or ambiguous")

    if (
        service["Id"] != service_unit
        or service["LoadState"] != "loaded"
        or service["ActiveState"] != "active"
        or service["TriggeredBy"] not in {"", timer_unit}
        or not service["FragmentPath"].startswith("/")
        or service["User"] not in {"", "root", "0"}
        or service["Group"] not in {"", "root", "0"}
        or service["RefuseManualStart"].lower() != "yes"
    ):
        raise ValueError("watchdog service identity or runtime state is not active and exact")
    _validate_control_group(service["ControlGroup"], service_unit, service["ActiveState"])
    actual_executable, actual_argv = _parse_exec_start(service["ExecStart"])
    if actual_executable != expected_executable or actual_argv != " ".join(expected_argv):
        raise ValueError("watchdog service executable or arguments do not match this run")
    if not service["MainPID"].isdecimal() or int(service["MainPID"]) != expected_pid:
        raise ValueError("current process is not the exact watchdog service MainPID")
    if service["InvocationID"] != expected_invocation:
        raise ValueError("current process does not match the systemd service invocation ID")
    if pending:
        raise ValueError("pending systemd jobs exist for the recorded lease units")

    return {
        "timer": {
            "unit": timer_unit,
            "last_trigger_monotonic_usec": (
                int(observed_trigger)
                if observed_trigger.isdecimal() and int(observed_trigger) > 0
                else (int(trigger_usec) if trigger_usec is not None else None)
            ),
            "active_state": timer["ActiveState"] if timer_loaded else "unloaded",
            "load_state": timer["LoadState"],
        },
        "service": {
            "unit": service_unit,
            "main_pid": expected_pid,
            "invocation_id": expected_invocation,
            "control_group": service["ControlGroup"],
        },
        "pending_jobs": [],
    }


def stop_watchdog_timer_for_current_invocation(
    lease: dict,
    run_id: str,
    expected_executable: str,
    expected_argv: list[str],
    *,
    pid: int | None = None,
    invocation_id: str | None = None,
    runner=subprocess.run,
) -> dict:
    """Stop only the exact fired timer while proving this watchdog service survives.

    The currently executing service is never stopped by this function. The
    service MainPID and InvocationID must remain unchanged after the timer stop.
    """
    evidence = inspect_fired_watchdog_invocation(
        lease, run_id, expected_executable, expected_argv,
        pid=pid, invocation_id=invocation_id, runner=runner,
    )
    timer_unit = evidence["timer"]["unit"]
    service_unit = evidence["service"]["unit"]
    expected_pid = evidence["service"]["main_pid"]
    expected_invocation = evidence["service"]["invocation_id"]
    _invoke_systemctl(["--job-mode=fail", "stop", timer_unit], runner)

    timer_after = _parse_properties(
        _invoke_systemctl(
            ["show", "--no-pager", "--property=Id,LoadState,ActiveState,SubState", timer_unit],
            runner,
        ),
        ("Id", "LoadState", "ActiveState", "SubState"),
        "stopped watchdog timer",
    )
    service_after = _parse_properties(
        _invoke_systemctl(
            ["show", "--no-pager", "--property=Id,LoadState,ActiveState,SubState,MainPID,InvocationID,ControlGroup", service_unit],
            runner,
        ),
        ("Id", "LoadState", "ActiveState", "SubState", "MainPID", "InvocationID", "ControlGroup"),
        "surviving watchdog service",
    )
    jobs = _parse_jobs(
        _invoke_systemctl(["list-jobs", "--no-legend", "--no-pager"], runner)
    )
    pending = [job for job in jobs if job["unit"] in {timer_unit, service_unit}]
    timer_id_valid = timer_after["Id"] in {"", timer_unit}
    timer_inactive = (
        timer_after["ActiveState"] == "inactive"
        and timer_after["SubState"] == "dead"
        and timer_after["LoadState"] in {"loaded", "not-found"}
    )
    service_survived = (
        service_after["Id"] == service_unit
        and service_after["LoadState"] == "loaded"
        and service_after["ActiveState"] == "active"
        and service_after["SubState"] == "running"
        and service_after["MainPID"].isdecimal()
        and int(service_after["MainPID"]) == expected_pid
        and service_after["InvocationID"] == expected_invocation
    )
    _validate_control_group(
        service_after["ControlGroup"], service_unit, service_after["ActiveState"]
    )
    if not timer_id_valid or not timer_inactive:
        raise RuntimeError("exact watchdog timer did not become inactive")
    if not service_survived:
        raise RuntimeError("watchdog service did not survive its timer-only stop")
    if pending:
        raise ValueError("pending systemd jobs remain after watchdog timer stop")
    return {
        **evidence,
        "timer": {**evidence["timer"], "active_state": "inactive"},
        "service": {
            **evidence["service"],
            "main_pid": expected_pid,
            "invocation_id": expected_invocation,
        },
        "timer_stop_verified": True,
    }

def _inspect_quiesced_lease(lease: dict, runner=subprocess.run) -> dict:
    """Recheck runtime facts after the exact pair was fully verified pre-stop.

    systemd may garbage-collect inactive transient timer and service units after
    they are stopped. This observation therefore checks only their exact IDs,
    inactive states, the service ControlGroup, and pending jobs. Configuration,
    executable, token, and trigger ownership were fully verified before stop.
    """
    timer_unit = lease["timer_unit"]
    service_unit = lease["service_unit"]
    timer_output = _invoke_systemctl(
        [
            "show", "--no-pager", "--property=Id,ActiveState,SubState",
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
    timer = _parse_properties(
        timer_output, ("Id", "ActiveState", "SubState"), "timer"
    )
    service = _parse_properties(
        service_output, ("Id", "ActiveState", "SubState", "ControlGroup"), "service"
    )
    jobs = _parse_jobs(jobs_output)

    if timer["Id"] != timer_unit:
        raise ValueError("systemd timer identity differs from the journal")
    if timer["ActiveState"] not in {"active", "inactive"} or not timer["SubState"]:
        raise ValueError("recorded watchdog timer is failed or transitional")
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
            "load_state": timer.get("LoadState", "not-rechecked"),
            "active_state": timer["ActiveState"],
            "sub_state": timer["SubState"],
            "triggers": service_unit,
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



def verify_watchdog_lease_stopped(
    lease: dict,
    run_id: str,
    run_token: str,
    runner=subprocess.run,
) -> dict:
    """Read-only proof that the exact journal-bound watchdog pair has exited.

    This is for an external controller after the watchdog service has returned.
    It never stops units. systemd may retain inactive transient units or
    garbage-collect them; both exact-ID observations are accepted only in the
    inactive/dead state, with no pending start/stop jobs.
    """
    expected = systemd_lease_identity(run_id, run_token)
    if lease != expected:
        raise ValueError("watchdog lease identity differs from the exact run-derived pair")

    timer_unit = expected["timer_unit"]
    service_unit = expected["service_unit"]
    timer = _parse_properties(
        _invoke_systemctl(
            [
                "show", "--no-pager",
                "--property=Id,LoadState,ActiveState,SubState",
                timer_unit,
            ],
            runner,
        ),
        ("Id", "LoadState", "ActiveState", "SubState"),
        "post-exit watchdog timer",
    )
    service = _parse_properties(
        _invoke_systemctl(
            [
                "show", "--no-pager",
                "--property=Id,LoadState,ActiveState,SubState,ControlGroup",
                service_unit,
            ],
            runner,
        ),
        ("Id", "LoadState", "ActiveState", "SubState", "ControlGroup"),
        "post-exit watchdog service",
    )
    jobs = _parse_jobs(
        _invoke_systemctl(["list-jobs", "--no-legend", "--no-pager"], runner)
    )
    pending = [job for job in jobs if job["unit"] in {timer_unit, service_unit}]

    for label, observed, expected_unit in (
        ("timer", timer, timer_unit),
        ("service", service, service_unit),
    ):
        load_state = observed["LoadState"]
        if load_state not in {"loaded", "not-found"}:
            raise ValueError(f"post-exit watchdog {label} has an unsupported load state")
        if load_state == "loaded" and observed["Id"] != expected_unit:
            raise ValueError(f"post-exit watchdog {label} ID differs from the journal")
        if load_state == "not-found" and observed["Id"] not in {"", expected_unit}:
            raise ValueError(f"garbage-collected watchdog {label} has a contradictory ID")
        if observed["ActiveState"] != "inactive" or observed["SubState"] != "dead":
            raise ValueError(f"post-exit watchdog {label} is not inactive/dead")

    if service["LoadState"] == "not-found" and service["ControlGroup"] != "":
        raise ValueError("garbage-collected watchdog service retained a ControlGroup")
    _validate_control_group(
        service["ControlGroup"], service_unit, service["ActiveState"]
    )
    if pending:
        raise ValueError("pending systemd jobs remain for the stopped watchdog lease")

    return {
        "timer": {
            "unit": timer_unit,
            "load_state": timer["LoadState"],
            "active_state": timer["ActiveState"],
            "sub_state": timer["SubState"],
        },
        "service": {
            "unit": service_unit,
            "load_state": service["LoadState"],
            "active_state": service["ActiveState"],
            "sub_state": service["SubState"],
            "control_group": service["ControlGroup"],
        },
        "pending_jobs": [],
        "stopped": True,
    }



def stop_watchdog_timer_for_external_recovery(
    lease: dict,
    run_id: str,
    run_token: str,
    expected_executable: str,
    expected_argv: list[str],
    runner=subprocess.run,
) -> dict:
    """Stop only the exact timer when its service is independently inactive.

    This external-controller operation never stops the watchdog service. If
    that service is active, it returns a deferred result so the caller can
    release the lifecycle lock and let the in-service actor finish. If systemd
    has garbage-collected the pair, read-only post-exit verification is used;
    an active or ambiguous service remains fail-closed.
    """
    expected = systemd_lease_identity(run_id, run_token)
    if lease != expected:
        raise ValueError("watchdog lease identity differs from the exact run-derived pair")

    timer_load = _unit_load_state(expected["timer_unit"], runner=runner)
    service_load = _unit_load_state(expected["service_unit"], runner=runner)
    if timer_load == "not-found" or service_load == "not-found":
        # A transient pair may be garbage-collected asymmetrically. In that
        # case no unit may be stopped; the read-only post-exit verifier must
        # prove both exact IDs inactive/dead and no pending jobs.
        stopped = verify_watchdog_lease_stopped(
            lease, run_id, run_token, runner=runner
        )
        return {
            **stopped,
            "service_active": False,
            "timer_stop_performed": False,
        }

    try:
        observation = inspect_systemd_lease(
            lease,
            run_id,
            expected_executable,
            expected_argv,
            runner=runner,
            require_timer_only_start=True,
        )
    except ValueError as error:
        # A transient pair may already have been garbage-collected. Only this
        # exact observation error permits the read-only post-exit verifier;
        # command, trigger, load-state, or pending-job contradictions do not.
        if "recorded systemd lease unit is not loaded" not in str(error):
            raise
        stopped = verify_watchdog_lease_stopped(
            lease, run_id, run_token, runner=runner
        )
        return {
            **stopped,
            "service_active": False,
            "timer_stop_performed": False,
        }

    if observation["service"]["active_state"] == "active":
        return {
            "stopped": False,
            "service_active": True,
            "timer_stop_performed": False,
            "observation": observation,
        }

    timer_stop_performed = False
    if observation["timer"]["active_state"] == "active":
        _invoke_systemctl(
            ["--job-mode=fail", "stop", expected["timer_unit"]],
            runner,
        )
        timer_stop_performed = True
        after_timer_stop = _inspect_quiesced_lease(lease, runner=runner)
        if after_timer_stop["timer"]["active_state"] != "inactive":
            raise RuntimeError("recorded watchdog timer did not become inactive")
        if after_timer_stop["service"]["active_state"] == "active":
            # The timer stop raced with a service start. Never stop that
            # invocation; release the caller's lock and retry after it exits.
            return {
                "stopped": False,
                "service_active": True,
                "timer_stop_performed": True,
                "observation": after_timer_stop,
            }
    elif observation["timer"]["active_state"] != "inactive":
        raise ValueError("recorded watchdog timer is not in an inactive or active state")

    stopped = verify_watchdog_lease_stopped(
        lease, run_id, run_token, runner=runner
    )
    return {
        **stopped,
        "service_active": False,
        "timer_stop_performed": timer_stop_performed,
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


_SYSTEMD_RUN = "/usr/bin/systemd-run"
_SYSTEMD_RUN_TIMEOUT_SECONDS = 15
_MIN_LEASE_DELAY_SECONDS = 60
_MAX_LEASE_DELAY_SECONDS = 7 * 24 * 60 * 60
_SYSTEMD_RUN_ENV = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
    "LC_ALL": "C",
}


def systemd_lease_identity(run_id: str, run_token: str) -> dict:
    """Derive the only unit pair that a schema-v7/v8 run may create."""
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) or run_id in {".", ".."}:
        raise ValueError("invalid run identifier")
    if not isinstance(run_token, str) or not _TOKEN.fullmatch(run_token):
        raise ValueError("invalid run token")
    base = f"benchmark-watchdog-{run_id}-{run_token}"
    return {
        "timer_unit": base + ".timer",
        "service_unit": base + ".service",
        "run_token": run_token,
        "timer_trigger": base + ".service",
    }


def _validate_v7_session(session, expected_state: str) -> tuple[dict, str, str]:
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
        or journal.get("schema_version") not in {7, 8}
        or journal.get("run_id") != run_id
        or journal.get("state") != expected_state
        or not isinstance(journal.get("run_token"), str)
        or not isinstance(journal.get("identity"), dict)
    ):
        raise ValueError(f"systemd lease operation requires a schema-v7 mounted journal (schema v8 is also supported) for {expected_state}")
    identity = journal["identity"]
    if expected_state == "mounted":
        if identity.get("lease") is not None or identity.get("current_mount") is None:
            raise ValueError("lease arming requires a mounted workspace without a prior lease")
        if identity.get("candidate") is not None:
            raise ValueError("lease arming cannot begin after candidate identity exists")
    elif identity.get("lease") != systemd_lease_identity(run_id, journal["run_token"]):
        raise ValueError("lease-arm intent does not contain the exact derived unit-pair identity")
    return journal, run_id, journal["run_token"]


def _watchdog_command(
    executable: str,
    arguments: tuple[str, ...] | list[str],
    run_id: str,
    run_token: str,
) -> tuple[str, list[str]]:
    if (
        not isinstance(executable, str)
        or not executable.startswith("/")
        or executable != os.path.normpath(executable)
        or any(character.isspace() for character in executable)
        or ";" in executable
    ):
        raise ValueError("watchdog executable must be a canonical absolute path")
    resolved = os.path.realpath(executable)
    if (
        any(character.isspace() for character in resolved)
        or ";" in resolved
        or chr(0) in resolved
    ):
        raise ValueError("resolved watchdog executable path is not a safe single token")
    if not os.path.isfile(resolved) or not os.access(resolved, os.X_OK):
        raise ValueError("watchdog executable is not an installed executable")
    if not isinstance(arguments, (tuple, list)):
        raise ValueError("watchdog arguments must be a tuple or list")
    if any(
        not isinstance(argument, str)
        or not argument
        or any(character.isspace() for character in argument)
        or ";" in argument
        or chr(0) in argument
        for argument in arguments
    ):
        raise ValueError("watchdog arguments must be nonempty, single-token strings")
    if "--run-id" in arguments or "--run-token" in arguments:
        raise ValueError("watchdog run identity arguments are controller-owned")
    if sum(len(argument) for argument in arguments) + len(resolved) + len(run_id) + len(run_token) > _MAX_OUTPUT:
        raise ValueError("watchdog command exceeds the argument-size limit")
    argv = [
        resolved, *arguments,
        "--run-id", run_id,
        "--run-token", run_token,
    ]
    return resolved, argv


def _unit_load_state(unit: str, runner=subprocess.run) -> str:
    output = _invoke_systemctl(
        ["show", "--no-pager", "--property=LoadState", "--value", unit],
        runner,
    )
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if len(lines) != 1 or lines[0] not in {"not-found", "loaded"}:
        raise ValueError("systemd unit load state is missing, ambiguous, or unsupported")
    return lines[0]


def _observe_lease_unit_pair(lease: dict, runner=subprocess.run) -> dict:
    timer_unit = lease["timer_unit"]
    service_unit = lease["service_unit"]
    timer_load = _unit_load_state(timer_unit, runner)
    service_load = _unit_load_state(service_unit, runner)
    jobs = _parse_jobs(_invoke_systemctl(
        ["list-jobs", "--no-legend", "--no-pager"], runner
    ))
    pending = [job for job in jobs if job["unit"] in {timer_unit, service_unit}]
    if pending:
        raise ValueError("pending systemd jobs exist for the recorded lease units")
    return {
        "timer_load_state": timer_load,
        "service_load_state": service_load,
        "pending_jobs": [],
    }


def assert_systemd_lease_available(
    lease: dict,
    run_id: str,
    runner=subprocess.run,
) -> dict:
    """Require both deterministic v7 unit names to be absent before intent."""
    if not isinstance(lease, dict):
        raise ValueError("lease identity must be an object")
    expected = systemd_lease_identity(run_id, lease.get("run_token"))
    if lease != expected:
        raise ValueError("lease unit pair is not derived from this run identity")
    observed = _observe_lease_unit_pair(lease, runner=runner)
    if (
        observed["timer_load_state"] != "not-found"
        or observed["service_load_state"] != "not-found"
    ):
        raise ValueError("a deterministic watchdog timer or service unit already exists")
    return {"available": True, **observed}


def _invoke_systemd_run(
    lease: dict,
    executable: str,
    argv: list[str],
    delay_seconds: int,
    runner=subprocess.run,
) -> list[str]:
    if not argv or argv[0] != executable:
        raise ValueError("watchdog command executable and argv do not match")
    base = lease["service_unit"][:-len(".service")]
    command = [
        _SYSTEMD_RUN,
        "--system",
        "--quiet",
        f"--unit={base}",
        f"--on-active={delay_seconds}s",
        "--property=User=root",
        "--property=Group=root",
        "--property=RefuseManualStart=yes",
        *argv,
    ]
    result = runner(
        command,
        check=True,
        text=True,
        capture_output=True,
        timeout=_SYSTEMD_RUN_TIMEOUT_SECONDS,
        env=dict(_SYSTEMD_RUN_ENV),
    )
    if getattr(result, "returncode", 0) != 0:
        raise subprocess.CalledProcessError(
            result.returncode, command,
            output=getattr(result, "stdout", None),
            stderr=getattr(result, "stderr", None),
        )
    output = getattr(result, "stdout", "")
    if not isinstance(output, str) or len(output) > _MAX_OUTPUT:
        raise ValueError("systemd-run returned invalid or excessive output")
    return command


def _validate_lease_delay(delay_seconds: int) -> None:
    if (
        type(delay_seconds) is not int
        or delay_seconds < _MIN_LEASE_DELAY_SECONDS
        or delay_seconds > _MAX_LEASE_DELAY_SECONDS
    ):
        raise ValueError("watchdog delay must be an integer from 60 seconds to 7 days")


def reconcile_systemd_lease_arm(
    session,
    watchdog_executable: str,
    watchdog_arguments: tuple[str, ...] | list[str] = (),
    *,
    delay_seconds: int = 3600,
    runner=subprocess.run,
) -> dict:
    """Reconcile a durable v7 lease-arm intent without changing its unit identity.

    If both units are absent, the exact recorded pair is created. If both are
    loaded, only a fully matching active-timer/inactive-service observation can
    confirm the arm. Partial, pending, fired, failed, or ambiguous states remain
    in lease_arm_intent for explicit recovery.
    """
    _validate_lease_delay(delay_seconds)
    journal, run_id, run_token = _validate_v7_session(session, "lease_arm_intent")
    lease = journal["identity"]["lease"]
    executable, argv = _watchdog_command(
        watchdog_executable, watchdog_arguments, run_id, run_token
    )
    observed_units = _observe_lease_unit_pair(lease, runner=runner)
    timer_load = observed_units["timer_load_state"]
    service_load = observed_units["service_load_state"]
    if timer_load == "not-found" and service_load == "not-found":
        _invoke_systemd_run(
            lease, executable, argv, delay_seconds, runner=runner
        )
    elif timer_load == "loaded" and service_load == "loaded":
        pass
    else:
        raise ValueError("watchdog lease is only partially present; leaving durable arm intent")

    # Confirm the exact timer/service pair while it is still armed. After
    # expiry systemd may garbage-collect the transient timer; the watchdog actor
    # separately validates the protected service invocation in that state.
    observation = inspect_systemd_lease(
        lease, run_id, executable, argv,
        runner=runner, require_timer_only_start=True,
    )
    if (
        observation.get("timer", {}).get("active_state") != "active"
        or observation.get("service", {}).get("active_state") != "inactive"
        or observation.get("pending_jobs")
    ):
        raise RuntimeError("watchdog lease did not reach the exact armed state")

    current = session.read()
    if (
        current.get("schema_version") not in {7, 8}
        or current.get("run_id") != run_id
        or current.get("run_token") != run_token
        or current.get("state") != "lease_arm_intent"
        or current.get("revision") != journal["revision"]
        or current.get("identity") != journal["identity"]
    ):
        raise RuntimeError("lease-arm journal changed during systemd reconciliation")

    recorded = session.transition("lease_arm_intent", "lease_armed")
    verified = session.read()
    if (
        not isinstance(recorded, dict)
        or not isinstance(verified, dict)
        or verified.get("state") != "lease_armed"
        or verified.get("revision") != journal["revision"] + 1
        or verified.get("identity", {}).get("lease") != lease
        or recorded != verified
    ):
        raise RuntimeError("lease_armed transition could not be verified after persistence")
    return {"journal": verified, "observation": observation, "argv": argv}


def arm_systemd_lease(
    session,
    watchdog_executable: str,
    watchdog_arguments: tuple[str, ...] | list[str] = (),
    *,
    delay_seconds: int = 3600,
    runner=subprocess.run,
) -> dict:
    """Persist schema-v7/v8 lease intent, create the exact systemd pair, then verify it.

    The caller must hold lifecycle_session(state_dir, run_id) for the complete
    operation. Any failure after intent persistence leaves lease_arm_intent
    durable; callers must reconcile it rather than silently retrying or cleaning
    up by broad unit-name matching.
    """
    _validate_lease_delay(delay_seconds)
    journal, run_id, run_token = _validate_v7_session(session, "mounted")
    executable, argv = _watchdog_command(
        watchdog_executable, watchdog_arguments, run_id, run_token
    )
    lease = systemd_lease_identity(run_id, run_token)
    assert_systemd_lease_available(lease, run_id, runner=runner)

    current = session.read()
    if (
        current.get("schema_version") not in {7, 8}
        or current.get("run_id") != run_id
        or current.get("run_token") != run_token
        or current.get("state") != "mounted"
        or current.get("revision") != journal["revision"]
        or current.get("identity") != journal["identity"]
    ):
        raise RuntimeError("lease-arm journal changed during systemd preflight")

    recorded_intent = session.transition(
        "mounted", "lease_arm_intent", {"lease": lease}
    )
    intent = session.read()
    if (
        not isinstance(recorded_intent, dict)
        or not isinstance(intent, dict)
        or intent.get("state") != "lease_arm_intent"
        or intent.get("revision") != journal["revision"] + 1
        or intent.get("identity", {}).get("lease") != lease
        or recorded_intent != intent
    ):
        raise RuntimeError("lease-arm intent could not be verified after persistence")

    # The reconciler rechecks exact unit load states after the durable write.
    # This closes the preflight-to-create race without changing the unit pair.
    return reconcile_systemd_lease_arm(
        session,
        executable,
        tuple(watchdog_arguments),
        delay_seconds=delay_seconds,
        runner=runner,
    )
