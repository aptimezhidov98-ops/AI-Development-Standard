"""Read-only, fail-closed observation of one systemd cgroup-v2 process scope."""

from __future__ import annotations

import os
from pathlib import Path
import stat


_DEFAULT_CGROUP_ROOT = Path("/sys/fs/cgroup")
_MAX_FILE_BYTES = 4096
_HAS_SECURE_DIR_OPEN = (
    hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and os.open in getattr(os, "supports_dir_fd", set())
)
_DIRECTORY_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _require_secure_dir_open() -> None:
    if not _HAS_SECURE_DIR_OPEN:
        raise NotImplementedError(
            "cgroup-v2 observation requires POSIX descriptor-relative no-follow opens"
        )


def _canonical_absolute_path(value: str, label: str) -> tuple[str, ...]:
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or value == "/"
        or value != os.path.normpath(value)
        or "\x00" in value
    ):
        raise ValueError(f"{label} must be a canonical non-root absolute path")
    parts = value.split("/")[1:]
    if not parts or any(part in {"", ".", ".."} or any(character.isspace() for character in part) for part in parts):
        raise ValueError(f"{label} contains an unsafe path component")
    return tuple(parts)


def _open_directory(path: Path) -> int:
    _require_secure_dir_open()
    raw = os.fspath(path)
    parts = _canonical_absolute_path(raw, "cgroup root")
    fd = os.open("/", _DIRECTORY_FLAGS)
    try:
        for part in parts:
            next_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise ValueError("cgroup root is not a directory")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_file_at(directory_fd: int, name: str) -> str:
    _require_secure_dir_open()
    if name not in {"cgroup.controllers", "cgroup.events", "cgroup.procs", "cgroup.threads"}:
        raise ValueError("unsupported cgroup observation file")
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=directory_fd)
    except FileNotFoundError as error:
        raise ValueError("required cgroup observation file is missing") from error
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("cgroup observation file is not a regular pseudo-file")
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, min(1024, _MAX_FILE_BYTES + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_FILE_BYTES:
                raise ValueError("cgroup observation file exceeded the size limit")
            chunks.append(chunk)
        try:
            return b"".join(chunks).decode("ascii")
        except UnicodeDecodeError as error:
            raise ValueError("cgroup observation file is not ASCII") from error
    finally:
        os.close(fd)


def _parse_events(output: str) -> dict[str, int]:
    events: dict[str, int] = {}
    for line in output.splitlines():
        fields = line.split()
        if len(fields) != 2 or fields[0] not in {"populated", "frozen"}:
            raise ValueError("cgroup.events contains malformed or unknown data")
        key, value = fields
        if key in events or value not in {"0", "1"}:
            raise ValueError("cgroup.events contains duplicate or invalid values")
        events[key] = int(value)
    if "populated" not in events:
        raise ValueError("cgroup.events omitted the populated field")
    return events


def _parse_ids(output: str, label: str) -> list[int]:
    identifiers = []
    seen = set()
    for line in output.splitlines():
        if not line:
            continue
        if not line.isascii() or not line.isdecimal() or str(int(line)) != line:
            raise ValueError(f"{label} contains a malformed process identifier")
        identifier = int(line)
        if identifier <= 0 or identifier in seen:
            raise ValueError(f"{label} contains an invalid or duplicate process identifier")
        seen.add(identifier)
        identifiers.append(identifier)
    return identifiers


def inspect_cgroup_v2_scope(
    control_group: str,
    expected_unit: str,
    cgroup_root: Path = _DEFAULT_CGROUP_ROOT,
    *,
    allow_missing: bool = False,
) -> dict:
    """Read one exact cgroup-v2 unit path without mutating it.

    A missing final cgroup directory is reported as removed only when the
    caller has independently proved that the exact systemd unit is inactive
    or garbage-collected and has no pending jobs. Missing ancestors always
    fail closed. The expected unit binds the final path component.
    """
    if (
        not isinstance(expected_unit, str)
        or not expected_unit
        or "/" in expected_unit
        or control_group == ""
    ):
        raise ValueError("an exact cgroup path and unit identity are required")
    group_parts = _canonical_absolute_path(control_group, "systemd ControlGroup")
    if group_parts[-1] != expected_unit:
        raise ValueError("cgroup path does not identify the expected systemd unit")

    root_fd = _open_directory(Path(cgroup_root))
    group_fd = None
    try:
        _read_file_at(root_fd, "cgroup.controllers")
        group_fd = os.dup(root_fd)
        for index, part in enumerate(group_parts):
            try:
                next_fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=group_fd)
            except FileNotFoundError as error:
                if index != len(group_parts) - 1:
                    raise ValueError("ancestor cgroup directory is missing") from error
                if not allow_missing:
                    raise ValueError("exact cgroup directory is missing") from error
                return {
                    "control_group": control_group,
                    "empty": True,
                    "removed": True,
                    "populated": False,
                    "process_count": 0,
                    "thread_count": 0,
                }
            os.close(group_fd)
            group_fd = next_fd

        if not stat.S_ISDIR(os.fstat(group_fd).st_mode):
            raise ValueError("recorded cgroup path is not a directory")
        events_before = _parse_events(_read_file_at(group_fd, "cgroup.events"))
        processes = _parse_ids(_read_file_at(group_fd, "cgroup.procs"), "cgroup.procs")
        threads = _parse_ids(_read_file_at(group_fd, "cgroup.threads"), "cgroup.threads")
        events_after = _parse_events(_read_file_at(group_fd, "cgroup.events"))
        if events_before["populated"] != events_after["populated"]:
            raise ValueError("cgroup population changed during observation")
        populated = events_after["populated"] == 1
        if not populated and (processes or threads):
            raise ValueError("cgroup.events and process lists contain contradictory observations")
        return {
            "control_group": control_group,
            "empty": not populated,
            "removed": False,
            "populated": populated,
            "process_count": len(processes),
            "thread_count": len(threads),
        }
    finally:
        if group_fd is not None:
            os.close(group_fd)
        os.close(root_fd)


def inspect_cgroup_v2_process_scope(
    lease_observation: dict,
    cgroup_root: Path = _DEFAULT_CGROUP_ROOT,
) -> dict:
    """Prove whether the exact, already-quiescent systemd service scope is empty.

    Pass the fresh result from systemd_lease.inspect_systemd_lease. Both units
    must be inactive and the pending-job list empty before a missing cgroup
    directory can be interpreted as systemd having removed an empty scope.
    This function never mutates cgroups or invokes systemctl.
    """
    if not isinstance(lease_observation, dict):
        raise ValueError("a validated systemd lease observation is required")
    timer = lease_observation.get("timer")
    service = lease_observation.get("service")
    jobs = lease_observation.get("pending_jobs")
    if not isinstance(timer, dict) or not isinstance(service, dict):
        raise ValueError("systemd lease observation is incomplete")
    timer_unit = timer.get("unit")
    service_unit = service.get("unit")
    pre_stop_verified = lease_observation.get("identity_verified_before_stop") is True
    service_load_state = service.get("load_state")
    if (
        not isinstance(timer_unit, str) or not timer_unit.endswith(".timer")
        or not isinstance(service_unit, str) or not service_unit.endswith(".service")
        or timer.get("load_state") != "loaded" and not (
            pre_stop_verified and timer.get("load_state") == "not-rechecked"
        )
        or service_load_state != "loaded" and not (
            pre_stop_verified and service_load_state == "not-rechecked"
        )
        or timer.get("triggers") != service_unit
        or service.get("triggered_by") != timer_unit
    ):
        raise ValueError("systemd lease observation does not identify the exact loaded timer/service pair")
    if timer.get("active_state") != "inactive" or service.get("active_state") != "inactive":
        raise ValueError("systemd timer and service must both be inactive")
    if jobs != []:
        raise ValueError("systemd lease has pending jobs")
    control_group = service.get("control_group")
    if control_group == "":
        return {
            "control_group": "",
            "empty": True,
            "removed": True,
            "populated": False,
            "process_count": 0,
            "thread_count": 0,
        }
    return inspect_cgroup_v2_scope(
        control_group, service_unit, cgroup_root, allow_missing=True
    )
