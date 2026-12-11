#!/usr/bin/env python3
"""Configurable isolated benchmark harness. It does not launch or authenticate an AI model."""
from __future__ import annotations

import argparse
import difflib
import errno
import hashlib
try:
    import fcntl
except ImportError:  # Windows finalization fails closed without descriptor-relative I/O.
    fcntl = None
import json
import os
import re
try:
    import resource
except ImportError:  # Windows keeps the legacy non-sandboxed execution path.
    resource = None
import selectors
import signal
import shutil
import secrets
import subprocess
import stat
import sys
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
_EXT4_WORKSPACE_ROOT = Path("/var/lib/ai-development-standard/workspaces")
_EXT4_HELPER_COMMAND = [
    "/usr/bin/sudo", "-n", "/usr/bin/python3", "-I", "-B",
    "/usr/libexec/ai-development-standard/workspace_helper.py",
]
_EXT4_HELPER_TIMEOUT_SECONDS = 30
# Finalization may snapshot/restore a large ext4 image; never kill the trusted
# lifecycle coordinator after the short request timeout used by inspect/intent.
_EXT4_FINALIZE_HELPER_TIMEOUT_SECONDS = 6 * 60 * 60
_EXT4_MAX_REQUEST_BYTES = 8 * 1024
_EXT4_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
ARTIFACT_FILES = (
    "run.json", "config.json", "manifest-before.json", "baseline.json",
    "baseline.stdout.txt", "plan-before-run.md", "manifest-after.json",
    "final.json", "final.stdout.txt", "result.diff",
)
PLACEHOLDERS = {"{python}": sys.executable, "{runner}": str(Path(__file__).resolve())}


def sha256(path: Path) -> str:
    return hashlib.sha256(read_protected_file(path.parent, path.name)).hexdigest()


def atomic_write(path: Path, data: str, directory_fd: int | None = None) -> None:
    # Pin the destination directory before creating or replacing anything.
    # A caller holding a trusted directory descriptor can keep writes anchored
    # to that inode even if its pathname is renamed or replaced.
    supports_dir_fd = (
        os.open in os.supports_dir_fd
        and os.unlink in os.supports_dir_fd
        and os.rename in os.supports_dir_fd
        and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_DIRECTORY")
    )
    if directory_fd is not None and not supports_dir_fd:
        raise RuntimeError("descriptor-relative atomic writes are unavailable")
    if not supports_dir_fd:
        fd, temporary_name = tempfile.mkstemp(
            prefix="." + path.name + ".", suffix=".tmp", dir=path.parent
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        return

    pinned_fd = os.dup(directory_fd) if directory_fd is not None else os.open(
        path.parent,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
    )
    temporary_name = "." + path.name + "." + secrets.token_hex(12) + ".tmp"
    file_fd = None
    try:
        if not stat.S_ISDIR(os.fstat(pinned_fd).st_mode):
            raise ValueError("atomic-write parent is not a directory")
        file_fd = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=pinned_fd,
        )
        with os.fdopen(file_fd, "w", encoding="utf-8", newline="") as stream:
            file_fd = None
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(
            temporary_name,
            path.name,
            src_dir_fd=pinned_fd,
            dst_dir_fd=pinned_fd,
        )
        os.fsync(pinned_fd)
    except BaseException:
        if file_fd is not None:
            os.close(file_fd)
        try:
            os.unlink(temporary_name, dir_fd=pinned_fd)
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(pinned_fd)


def write_json(path: Path, value: dict, directory_fd: int | None = None) -> None:
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                 directory_fd=directory_fd)


def external_dir(path: Path, label: str) -> Path:
    expanded = path.expanduser()
    if expanded.is_symlink():
        raise ValueError(f"{label} must not be a symbolic link")
    resolved = expanded.resolve()
    if resolved == ROOT or ROOT in resolved.parents or resolved in ROOT.parents:
        raise ValueError(f"{label} must be outside the repository")
    return resolved


def validate_fixture_tree(fixture: Path) -> None:
    """Reject fixture symlinks so copied workspaces cannot expose host paths."""
    for current, directories, filenames in os.walk(fixture, followlinks=False):
        for name in directories + filenames:
            candidate = Path(current) / name
            if candidate.is_symlink():
                raise ValueError(
                    "symlink in fixture tree is not allowed: "
                    + candidate.relative_to(fixture).as_posix()
                )


_SANDBOX_LIMITS = {
    "cpu_seconds": (1, 3600, 60),
    "memory_bytes": (64 * 1024 * 1024, 8 * 1024 * 1024 * 1024, 2 * 1024 * 1024 * 1024),
    "file_size_bytes": (1024 * 1024, 1024 * 1024 * 1024, 64 * 1024 * 1024),
    "open_files": (16, 1024, 128),
    "processes": (16, 1024, 128),
    "cpu_quota_percent": (1, 800, 100),
    "tmpfs_bytes": (1024 * 1024, 1024 * 1024 * 1024, 64 * 1024 * 1024),
    "max_output_bytes": (1024, 64 * 1024 * 1024, 8 * 1024 * 1024),
}

# Keep these bounds aligned with workspace_helper_protocol.py. The runner is
# deliberately launched with isolated Python (-I), so it must not import code
# from its checkout or workspace just to validate configuration.
_EXT4_WORKSPACE_LIMITS = {
    "workspace_image_bytes": (16 * 1024 * 1024, 16 * 1024 * 1024 * 1024),
    "workspace_inode_limit": (128, 1_000_000),
}


def _validate_sandbox_settings(sandbox: object) -> tuple[bool, str, dict[str, int]]:
    if not isinstance(sandbox, dict):
        raise ValueError("sandbox must be an object")
    sandbox_mode = sandbox.get("mode", "disabled")
    if not isinstance(sandbox_mode, str) or sandbox_mode not in {"disabled", "required"}:
        raise ValueError("sandbox.mode must be 'disabled' or 'required'")
    cgroup_mode = sandbox.get("cgroup_mode", "disabled")
    if not isinstance(cgroup_mode, str) or cgroup_mode not in {"disabled", "required"}:
        raise ValueError("sandbox.cgroup_mode must be 'disabled' or 'required'")
    if cgroup_mode == "required" and sandbox_mode != "required":
        raise ValueError("sandbox.cgroup_mode='required' requires sandbox.mode='required'")

    ext4_fields = {"workspace_image_bytes", "workspace_inode_limit"}
    supplied_ext4_fields = ext4_fields.intersection(sandbox)
    if supplied_ext4_fields and supplied_ext4_fields != ext4_fields:
        raise ValueError(
            "sandbox.workspace_image_bytes and sandbox.workspace_inode_limit "
            "must be supplied together"
        )
    if supplied_ext4_fields:
        if sandbox_mode != "required":
            raise ValueError(
                "sandbox.mode='required' is mandatory when ext4 workspace limits are supplied"
            )
        if not sys.platform.startswith("linux"):
            raise ValueError("ext4 workspace settings are supported only on Linux")
        for field, (minimum, maximum) in _EXT4_WORKSPACE_LIMITS.items():
            value = sandbox[field]
            if type(value) is not int:
                raise ValueError(f"sandbox.{field} must be an integer")
            if not minimum <= value <= maximum:
                raise ValueError(f"sandbox.{field} is outside the supported range")

    unknown = (
        set(sandbox)
        - {"mode", "cgroup_mode"}
        - set(_SANDBOX_LIMITS)
        - ext4_fields
    )
    if unknown:
        raise ValueError("unsupported sandbox settings: " + ", ".join(sorted(unknown)))

    limits = {}
    for field, (minimum, maximum, default) in _SANDBOX_LIMITS.items():
        value = sandbox.get(field, default)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"sandbox.{field} must be an integer from {minimum} to {maximum}")
        limits[field] = value
    return sandbox_mode == "required", cgroup_mode, limits


def _reject_unintegrated_ext4_workspace_settings(config: dict) -> None:
    sandbox_settings = config.get("sandbox", {})
    if (
        "workspace_image_bytes" in sandbox_settings
        or "workspace_inode_limit" in sandbox_settings
    ):
        raise ValueError(
            "ext4 workspace settings are not yet integrated with Generic Runner; "
            "refusing to fall back to an ordinary directory workspace"
        )


def _invoke_workspace_helper(request: dict) -> dict:
    """Invoke only the installed, root-owned helper through its exact sudo rule."""
    if (
        type(request) is not dict
        or type(request.get("protocol_version")) is not int
        or request["protocol_version"] != 1
    ):
        raise ValueError("workspace helper request is invalid")
    operation = request.get("operation")
    expected_fields = (
        {"protocol_version", "operation", "run_id"}
        if operation == "inspect"
        else {"protocol_version", "operation", "run_id", "launcher_pid"}
        if operation in {"finalizer_intent", "finalize"}
        else {
            "protocol_version", "operation", "run_id",
            "workspace_image_bytes", "workspace_inode_limit",
        }
        if operation == "prepare"
        else set()
    )
    if not expected_fields or set(request) != expected_fields:
        raise ValueError("workspace helper request fields are invalid")
    run_id = request.get("run_id")
    if type(run_id) is not str or _EXT4_RUN_ID.fullmatch(run_id) is None:
        raise ValueError("workspace helper run ID is invalid")
    if operation in {"finalizer_intent", "finalize"}:
        if type(request["launcher_pid"]) is not int or request["launcher_pid"] <= 1:
            raise ValueError("workspace helper launcher PID is invalid")
    if operation == "prepare":
        image_bytes = request["workspace_image_bytes"]
        inode_limit = request["workspace_inode_limit"]
        if type(image_bytes) is not int or not (16 * 1024 * 1024 <= image_bytes <= 16 * 1024 * 1024 * 1024):
            raise ValueError("workspace image size is outside the helper protocol range")
        if type(inode_limit) is not int or not (128 <= inode_limit <= 1_000_000):
            raise ValueError("workspace inode limit is outside the helper protocol range")

    try:
        payload = json.dumps(
            request, ensure_ascii=True, allow_nan=False, sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as error:
        raise ValueError("workspace helper request is not valid JSON") from error
    if len(payload.encode("utf-8")) > _EXT4_MAX_REQUEST_BYTES:
        raise ValueError("workspace helper request exceeds the protocol size limit")

    try:
        result = subprocess.run(
            list(_EXT4_HELPER_COMMAND),
            input=payload,
            text=True,
            capture_output=True,
            check=False,
            shell=False,
            timeout=(
                _EXT4_FINALIZE_HELPER_TIMEOUT_SECONDS
                if operation == "finalize"
                else _EXT4_HELPER_TIMEOUT_SECONDS
            ),
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("installed workspace helper invocation failed") from error
    if result.returncode != 0:
        raise RuntimeError("installed workspace helper returned a failure status")
    if not isinstance(result.stdout, str) or len(result.stdout.encode("utf-8")) > _EXT4_MAX_REQUEST_BYTES:
        raise RuntimeError("installed workspace helper returned an invalid response size")
    try:
        response = json.loads(result.stdout)
    except (json.JSONDecodeError, RecursionError) as error:
        raise RuntimeError("installed workspace helper returned malformed JSON") from error
    if type(response) is not dict:
        raise RuntimeError("installed workspace helper returned an invalid response")
    return response


def _validate_workspace_helper_response(
    response: dict, operation: str, run_id: str, workspace: Path
) -> dict:
    """Validate the helper's redacted status without accepting extra fields."""
    if (
        type(response) is not dict
        or set(response) != {"protocol_version", "ok", "operation", "run_id", "status"}
        or type(response.get("protocol_version")) is not int
        or response["protocol_version"] != 1
        or response.get("ok") is not True
        or response.get("operation") != operation
        or response.get("run_id") != run_id
        or type(response.get("status")) is not dict
    ):
        raise ValueError("workspace helper response envelope is invalid")

    status = response["status"]
    status_fields = {
        "journal_schema_version", "run_id", "state", "journal_revision",
        "workspace", "mount", "watchdog", "ready", "verification",
    }
    if operation == "prepare":
        status_fields.add("prepare_reused")
    if set(status) != status_fields:
        raise ValueError("workspace helper status fields are invalid")
    if operation == "prepare":
        if type(status["prepare_reused"]) is not bool:
            raise ValueError("workspace helper reuse marker is invalid")
        if status["prepare_reused"] is True:
            raise ValueError(
                "workspace is already prepared; choose a new run ID or recover it before retrying"
            )
    if (
        type(status["journal_schema_version"]) is not int
        or status["journal_schema_version"] != 8
        or status["run_id"] != run_id
        or status["state"] != "lease_armed"
        or type(status["journal_revision"]) is not int
        or status["journal_revision"] < 0
        or status["ready"] is not True
        or status["verification"] != "verified"
    ):
        raise ValueError("workspace helper journal is not at the verified ready boundary")

    workspace_status = status["workspace"]
    base_workspace_fields = {
        "path", "parent_device", "parent_inode", "target_device", "target_inode",
    }
    root_identity_fields = {"mount_root_device", "mount_root_inode"}
    expected_workspace_fields = base_workspace_fields | (
        root_identity_fields if operation == "prepare" else set()
    )
    if type(workspace_status) is not dict or set(workspace_status) != expected_workspace_fields:
        raise ValueError("workspace helper workspace identity is invalid")
    if (
        workspace_status["path"] != str(workspace)
        or not workspace.is_absolute()
        or str(workspace) != os.path.normpath(str(workspace))
    ):
        raise ValueError("workspace helper returned a different or noncanonical workspace path")
    for key in ("parent_device", "parent_inode", "target_device", "target_inode"):
        if type(workspace_status[key]) is not int or workspace_status[key] < 0:
            raise ValueError("workspace helper workspace identity is incomplete")
    if operation == "prepare":
        for key in ("mount_root_device", "mount_root_inode"):
            if type(workspace_status[key]) is not int or workspace_status[key] < 0:
                raise ValueError("workspace helper mount-root identity is incomplete")

    mount = status["mount"]
    mount_fields = {
        "generation", "mount_id", "filesystem", "source", "major", "minor",
        "mount_namespace_device", "mount_namespace_inode",
    }
    if type(mount) is not dict or set(mount) != mount_fields:
        raise ValueError("workspace helper mount identity is invalid")
    source_match = (
        re.fullmatch(r"/dev/loop([0-9]+)", mount["source"])
        if type(mount["source"]) is str else None
    )
    if (
        type(mount["generation"]) is not int or mount["generation"] != 1
        or type(mount["mount_id"]) is not str or not mount["mount_id"].isdecimal()
        or mount["filesystem"] != "ext4"
        or source_match is None
        or type(mount["major"]) is not int or mount["major"] != 7
        or type(mount["minor"]) is not int
        or mount["minor"] != int(source_match.group(1))
    ):
        raise ValueError("workspace helper mount is not the expected first ext4 loop-device generation")
    for key in ("major", "minor", "mount_namespace_device", "mount_namespace_inode"):
        if type(mount[key]) is not int or mount[key] < 0:
            raise ValueError("workspace helper live mount identity is incomplete")

    watchdog = status["watchdog"]
    if (
        type(watchdog) is not dict
        or set(watchdog) != {"timer_state", "service_state", "pending_jobs_clear"}
        or watchdog["timer_state"] != "active"
        or watchdog["service_state"] != "inactive"
        or watchdog["pending_jobs_clear"] is not True
    ):
        raise ValueError("workspace helper watchdog is not in the ready state")
    return status


def _ext4_status_identity(status: dict) -> dict:
    """Return fields that must remain identical across independent inspections."""
    workspace_status = {
        key: value for key, value in status["workspace"].items()
        if key not in {"mount_root_device", "mount_root_inode"}
    }
    return {
        "journal_schema_version": status["journal_schema_version"],
        "run_id": status["run_id"],
        "state": status["state"],
        "journal_revision": status["journal_revision"],
        "workspace": workspace_status,
        "mount": status["mount"],
        "watchdog": status["watchdog"],
        "ready": status["ready"],
        "verification": status["verification"],
    }


def _verify_ext4_workspace_parent(workspace: Path, workspace_status: dict) -> None:
    """Require the fixed workspace parent to retain the journaled directory identity."""
    try:
        entry = workspace.parent.lstat()
        info = workspace.parent.stat()
    except OSError as error:
        raise ValueError("ext4 workspace parent is unavailable") from error
    if (
        stat.S_ISLNK(entry.st_mode)
        or not stat.S_ISDIR(entry.st_mode)
        or type(workspace_status.get("parent_device")) is not int
        or type(workspace_status.get("parent_inode")) is not int
        or info.st_dev != workspace_status["parent_device"]
        or info.st_ino != workspace_status["parent_inode"]
    ):
        raise ValueError("ext4 workspace parent no longer matches the journaled identity")


def _derive_ext4_workspace_root_identity(
    workspace: Path, mount: dict, workspace_status: dict
) -> dict:
    """Capture the visible mount-root inode and verify its journaled parent."""
    _verify_ext4_workspace_parent(workspace, workspace_status)
    try:
        entry = workspace.lstat()
        info = workspace.stat()
    except OSError as error:
        raise ValueError("verified ext4 workspace path is unavailable") from error
    mismatches = []
    if stat.S_ISLNK(entry.st_mode):
        mismatches.append("symlink")
    if not stat.S_ISDIR(entry.st_mode):
        mismatches.append("not_directory")
    if (
        os.major(info.st_dev) != mount["major"]
        or os.minor(info.st_dev) != mount["minor"]
    ):
        mismatches.append("device")
    if info.st_uid != os.getuid():
        mismatches.append("uid")
    if info.st_gid != os.getgid():
        mismatches.append("gid")
    actual_mode = stat.S_IMODE(info.st_mode)
    if actual_mode != 0o755:
        mismatches.append(
            f"mode (actual=0o{actual_mode:04o}, expected=0o755)"
        )
    if mismatches:
        raise ValueError(
            "workspace path does not expose the verified ext4 mount root "
            "(mismatch: " + ",".join(mismatches) + ")"
        )
    return {"mount_root_device": info.st_dev, "mount_root_inode": info.st_ino}


def _prepare_ext4_workspace(config: dict, workspace: Path) -> dict:
    """Prepare and independently inspect one fixed-path ext4 workspace."""
    if (
        not isinstance(workspace, Path)
        or not workspace.is_absolute()
        or workspace.parent != _EXT4_WORKSPACE_ROOT
        or str(workspace) != os.path.normpath(str(workspace))
        or _EXT4_RUN_ID.fullmatch(workspace.name) is None
    ):
        raise ValueError("ext4 workspace must be a canonical child of the fixed workspace root")
    sandbox = config.get("sandbox", {})
    image_bytes = sandbox.get("workspace_image_bytes") if type(sandbox) is dict else None
    inode_limit = sandbox.get("workspace_inode_limit") if type(sandbox) is dict else None
    if (
        type(image_bytes) is not int or type(inode_limit) is not int
        or not (16 * 1024 * 1024 <= image_bytes <= 16 * 1024 * 1024 * 1024)
        or not (128 <= inode_limit <= 1_000_000)
    ):
        raise ValueError("ext4 workspace settings are incomplete or outside the supported range")

    run_id = workspace.name
    prepared_response = _invoke_workspace_helper({
        "protocol_version": 1,
        "operation": "prepare",
        "run_id": run_id,
        "workspace_image_bytes": image_bytes,
        "workspace_inode_limit": inode_limit,
    })
    prepared = _validate_workspace_helper_response(
        prepared_response, "prepare", run_id, workspace
    )
    root_identity = {
        "mount_root_device": prepared["workspace"]["mount_root_device"],
        "mount_root_inode": prepared["workspace"]["mount_root_inode"],
    }
    inspected_response = _invoke_workspace_helper({
        "protocol_version": 1,
        "operation": "inspect",
        "run_id": run_id,
    })
    inspected = _validate_workspace_helper_response(
        inspected_response, "inspect", run_id, workspace
    )
    if _ext4_status_identity(prepared) != _ext4_status_identity(inspected):
        raise ValueError("workspace helper prepare and inspect identities differ")
    combined = dict(inspected)
    combined["workspace"] = dict(inspected["workspace"])
    combined["workspace"].update(root_identity)
    return combined


def _copy_fixture_contents(fixture: Path, workspace: Path) -> None:
    """Copy fixture entries without applying fixture-root metadata to a mounted workspace."""
    fixture_stat = fixture.lstat()
    workspace_stat = workspace.lstat()
    if (
        stat.S_ISLNK(fixture_stat.st_mode)
        or not stat.S_ISDIR(fixture_stat.st_mode)
        or stat.S_ISLNK(workspace_stat.st_mode)
        or not stat.S_ISDIR(workspace_stat.st_mode)
    ):
        raise ValueError("fixture and ext4 workspace must be real directories")

    for source in fixture.iterdir():
        destination = workspace / source.name
        if source.is_symlink():
            os.symlink(os.readlink(source), destination)
        elif source.is_dir():
            shutil.copytree(source, destination, symlinks=True)
        elif source.is_file():
            shutil.copy2(source, destination, follow_symlinks=False)
        else:
            raise ValueError("unsupported file type in fixture tree")


def _verify_ext4_workspace_initially_empty(workspace: Path) -> None:
    """Allow only mkfs.ext4's untouched, root-owned lost+found directory."""
    entries = list(workspace.iterdir())
    if not entries:
        return
    if len(entries) != 1 or entries[0].name != "lost+found":
        raise ValueError("prepared ext4 workspace contains unexpected entries")

    lost_found = entries[0]
    try:
        entry = lost_found.lstat()
    except OSError as error:
        raise ValueError("ext4 lost+found directory is unavailable") from error
    if (
        stat.S_ISLNK(entry.st_mode)
        or not stat.S_ISDIR(entry.st_mode)
        or entry.st_uid != 0
        or entry.st_gid != 0
        or stat.S_IMODE(entry.st_mode) != 0o700
    ):
        raise ValueError("ext4 lost+found directory is not in its pristine mkfs state")

def _verify_ext4_workspace_path(workspace: Path, status: dict) -> dict:
    """Bind the visible workspace path to the exact device and inode helper observed."""
    workspace_status = status.get("workspace", {}) if type(status) is dict else {}
    mount = status.get("mount", {}) if type(status) is dict else {}
    if (
        workspace_status.get("path") != str(workspace)
        or type(mount.get("major")) is not int
        or type(mount.get("minor")) is not int
        or type(workspace_status.get("mount_root_device")) is not int
        or type(workspace_status.get("mount_root_inode")) is not int
    ):
        raise ValueError("workspace helper did not provide a complete mount-root identity")
    identity = _derive_ext4_workspace_root_identity(workspace, mount, workspace_status)
    if (
        identity["mount_root_device"] != workspace_status["mount_root_device"]
        or identity["mount_root_inode"] != workspace_status["mount_root_inode"]
    ):
        raise ValueError("workspace path no longer identifies the verified ext4 mount root")
    return {"device": identity["mount_root_device"], "inode": identity["mount_root_inode"]}


def _inspect_ext4_workspace(workspace: Path, expected_status: dict) -> dict:
    """Re-inspect the live helper state and require the original mount identity."""
    run_id = workspace.name
    response = _invoke_workspace_helper({
        "protocol_version": 1,
        "operation": "inspect",
        "run_id": run_id,
    })
    inspected = _validate_workspace_helper_response(
        response, "inspect", run_id, workspace
    )
    if _ext4_status_identity(expected_status) != _ext4_status_identity(inspected):
        raise ValueError("ext4 workspace identity changed after preparation")
    return inspected


def _request_finalizer_scope_intent(workspace: Path) -> str:
    """Ask the trusted helper to persist and return this run's exact scope identity."""
    if (
        not isinstance(workspace, Path)
        or not workspace.is_absolute()
        or workspace.parent != _EXT4_WORKSPACE_ROOT
        or _EXT4_RUN_ID.fullmatch(workspace.name) is None
    ):
        raise ValueError("finalizer workspace path is not a canonical ext4 run path")
    run_id = workspace.name
    response = _invoke_workspace_helper({
        "protocol_version": 1,
        "operation": "finalizer_intent",
        "run_id": run_id,
        "launcher_pid": os.getpid(),
    })
    if (
        type(response) is not dict
        or set(response) != {"protocol_version", "ok", "operation", "run_id", "status"}
        or response.get("protocol_version") != 1
        or response.get("ok") is not True
        or response.get("operation") != "finalizer_intent"
        or response.get("run_id") != run_id
        or type(response.get("status")) is not dict
    ):
        raise ValueError("finalizer launch-intent helper response envelope is invalid")
    status = response["status"]
    if (
        set(status) != {"finalizer_scope_unit", "finalizer_intent_state"}
        or status.get("finalizer_intent_state") != "launch_intent"
        or type(status.get("finalizer_scope_unit")) is not str
        or re.fullmatch(
            re.escape("agent-finalizer-" + run_id + "-") + r"[0-9a-f]{64}\.scope",
            status["finalizer_scope_unit"],
        ) is None
    ):
        raise ValueError("finalizer launch-intent helper returned an invalid scope identity")
    return status["finalizer_scope_unit"]


def _request_normal_finalization(workspace: Path) -> dict:
    """Ask the trusted helper to complete the exact run's resource lifecycle."""
    if (
        not isinstance(workspace, Path)
        or not workspace.is_absolute()
        or workspace.parent != _EXT4_WORKSPACE_ROOT
        or _EXT4_RUN_ID.fullmatch(workspace.name) is None
    ):
        raise ValueError("finalizer workspace path is not a canonical ext4 run path")
    run_id = workspace.name
    response = _invoke_workspace_helper({
        "protocol_version": 1,
        "operation": "finalize",
        "run_id": run_id,
        "launcher_pid": os.getpid(),
    })
    if (
        type(response) is not dict
        or set(response) != {"protocol_version", "ok", "operation", "run_id", "status"}
        or response.get("protocol_version") != 1
        or response.get("ok") is not True
        or response.get("operation") != "finalize"
        or response.get("run_id") != run_id
        or type(response.get("status")) is not dict
    ):
        raise ValueError("normal finalization helper response envelope is invalid")
    status = response["status"]
    expected = {
        "state", "journal_revision", "finalization_complete",
        "deferred", "recovery_handoff", "service_active",
    }
    if (
        set(status) != expected
        or type(status["state"]) is not str
        or type(status["journal_revision"]) is not int
        or status["journal_revision"] < 0
        or any(type(status[key]) is not bool for key in expected - {"state", "journal_revision"})
        or (status["finalization_complete"] and (
            status["state"] != "complete" or status["deferred"]
        ))
        or (status["recovery_handoff"] and not status["deferred"])
        or (status["service_active"] and not status["deferred"])
    ):
        raise ValueError("normal finalization helper returned an invalid state contract")
    return status


def load_config(path: Path) -> tuple[dict, Path, str]:
    config_path = path.expanduser().resolve(strict=True)
    raw = config_path.read_bytes()
    config = json.loads(raw)
    if not isinstance(config, dict) or config.get("schema_version") != 1:
        raise ValueError("config must be a JSON object with schema_version=1")
    required = ("name", "fixture", "command", "protected_files",
                "expected_baseline_exit_code", "baseline_required_patterns")
    if any(key not in config for key in required):
        raise ValueError("config is missing a required field")
    if not isinstance(config["name"], str) or not config["name"].strip():
        raise ValueError("name must be a non-empty string")
    if not isinstance(config["fixture"], str) or not config["fixture"].strip():
        raise ValueError("fixture must be a non-empty repository-relative path")
    command = config["command"]
    if (not isinstance(command, list) or not command or
            any(not isinstance(item, str) or not item for item in command)):
        raise ValueError("command must be a non-empty array of non-empty strings")
    protected = config["protected_files"]
    if (not isinstance(protected, list) or not protected or
            any(not isinstance(item, str) or not item for item in protected) or
            len(set(protected)) != len(protected)):
        raise ValueError("protected_files must be a non-empty unique string array")
    patterns = config["baseline_required_patterns"]
    if not isinstance(patterns, list) or not patterns or any(not isinstance(x, str) or not x for x in patterns):
        raise ValueError("baseline_required_patterns must be a non-empty string array")
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as error:
            raise ValueError(f"invalid baseline_required_patterns regex: {pattern!r}") from error
    if "baseline_expected_failures" not in config or "baseline_expected_passes" not in config:
        raise ValueError("config must declare baseline_expected_failures and baseline_expected_passes")
    expected_failures = config["baseline_expected_failures"]
    expected_passes = config["baseline_expected_passes"]
    for field, values in (("baseline_expected_failures", expected_failures),
                          ("baseline_expected_passes", expected_passes)):
        if (not isinstance(values, list)
                or any(not isinstance(value, str) or not value.strip() for value in values)
                or len(set(values)) != len(values)):
            raise ValueError(f"{field} must be a unique array of non-empty test names")
    if set(expected_failures) & set(expected_passes):
        raise ValueError("a baseline test cannot be expected to both fail and pass")
    expected = config["expected_baseline_exit_code"]
    if type(expected) is not int or expected == 0:
        raise ValueError("expected_baseline_exit_code must be a non-zero integer")
    environment = config.get("environment", {})
    if not isinstance(environment, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in environment.items()):
        raise ValueError("environment must be a string-to-string object")
    timeout = config.get("timeout_seconds", 300)
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise ValueError("timeout_seconds must be an integer from 1 to 3600")
    fixture_arg = Path(config["fixture"])
    fixture = (ROOT / fixture_arg).resolve(strict=True) if not fixture_arg.is_absolute() else fixture_arg.resolve(strict=True)
    if not fixture.is_dir() or (fixture != ROOT and ROOT not in fixture.parents):
        raise ValueError("fixture must be a directory inside this repository")
    validate_fixture_tree(fixture)
    for relative in protected:
        rel = Path(relative)
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"unsafe protected path: {relative}")
        candidate = fixture / rel
        current = fixture
        for part in rel.parts:
            current = current / part
            if current.is_symlink():
                raise ValueError(f"symlink in protected path: {relative}")
        if not candidate.is_file():
            raise ValueError(f"missing protected file: {relative}")
        candidate.resolve().relative_to(fixture)
    _validate_sandbox_settings(config.get("sandbox", {"mode": "disabled"}))
    return config, fixture, hashlib.sha256(raw).hexdigest()


def read_protected_file(root: Path, relative: str, root_fd: int | None = None) -> bytes:
    """Read a regular file without following symlinks in any path component."""
    parts = Path(relative).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"unsafe protected path: {relative}")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory = getattr(os, "O_DIRECTORY", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    supports_dir_fd = os.open in getattr(os, "supports_dir_fd", set()) and nofollow and directory
    if root_fd is not None and not supports_dir_fd:
        raise RuntimeError("descriptor-relative protected reads are unavailable")
    if supports_dir_fd:
        current_fd = os.dup(root_fd) if root_fd is not None else os.open(root, flags | directory | nofollow)
        opened = [current_fd]
        try:
            if not stat.S_ISDIR(os.fstat(current_fd).st_mode):
                raise ValueError("protected root is not a directory")
            for part in parts[:-1]:
                current_fd = os.open(part, flags | directory | nofollow, dir_fd=current_fd)
                opened.append(current_fd)
            file_fd = os.open(parts[-1], flags | nofollow | nonblock, dir_fd=current_fd)
            opened.append(file_fd)
            before = os.fstat(file_fd)
            if not stat.S_ISREG(before.st_mode):
                raise ValueError(f"protected path is not a regular file: {relative}")
            chunks = []
            while True:
                chunk = os.read(file_fd, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            after = os.fstat(file_fd)
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise ValueError(f"protected file changed while hashing: {relative}")
            return b"".join(chunks)
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.ENOTDIR):
                raise ValueError(f"symlink in protected path or non-directory component: {relative}") from error
            raise
        finally:
            for fd in reversed(opened):
                os.close(fd)
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f"symlink in protected path: {relative}")
    fd = os.open(path, flags | nonblock | nofollow)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"protected path is not a regular file: {relative}")
        chunks = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError(f"protected file changed while reading: {relative}")
        return b"".join(chunks)
    finally:
        os.close(fd)


def read_protected_text(root: Path, relative: str, root_fd: int | None = None) -> str:
    return read_protected_file(root, relative, root_fd=root_fd).decode("utf-8")


def hash_protected_file(root: Path, relative: str, root_fd: int | None = None) -> str:
    return hashlib.sha256(read_protected_file(root, relative, root_fd=root_fd)).hexdigest()


def manifest(root: Path, protected: list[str]) -> dict:
    files = {}
    for relative in protected:
        files[relative] = hash_protected_file(root, relative)
    return {"schema_version": 1, "files": files}


def baseline_status_errors(config: dict, output: str) -> list[str]:
    errors = []
    for name in config.get("baseline_expected_failures", []):
        pattern = rf"(?m)^(?:FAIL|ERROR): {re.escape(name)}(?:\s|\()"
        if not re.search(pattern, output):
            errors.append(f"expected baseline test failure not observed: {name}")
    for name in config.get("baseline_expected_passes", []):
        pattern = rf"(?m)^{re.escape(name)}(?:\s|\().*\.\.\. ok$"
        if not re.search(pattern, output):
            errors.append(f"expected baseline test success not observed: {name}")
    return errors


def final_status_errors(config: dict, output: str) -> list[str]:
    """Require every declared acceptance test to execute and pass in the final run."""
    expected = config.get("baseline_expected_failures", []) + config.get("baseline_expected_passes", [])
    errors = []
    if not expected:
        return ["profile does not declare any acceptance-test outcomes"]
    for name in expected:
        passed = re.search(rf"(?m)^{re.escape(name)} \(.*\) \.\.\. ok$", output)
        if not passed:
            errors.append(f"final acceptance test did not pass: {name}")
    summary = re.search(r"(?m)^Ran (\d+) tests? in ", output)
    if not summary or int(summary.group(1)) != len(expected):
        actual = summary.group(1) if summary else "missing"
        errors.append(f"final acceptance test count mismatch: expected {len(expected)}, got {actual}")
    if re.search(r"(?m)^OK \(skipped=|^FAILED \(skipped=", output):
        errors.append("final acceptance run reported skipped tests")
    return errors

def run_command(
    config: dict,
    workspace: Path,
    *,
    systemd_scope_unit: str | None = None,
    inherited_systemd_scope_unit: str | None = None,
) -> subprocess.CompletedProcess:
    sandbox_required, cgroup_mode, limits = _validate_sandbox_settings(
        config.get("sandbox", {"mode": "disabled"})
    )

    if sandbox_required:
        if not sys.platform.startswith("linux"):
            raise RuntimeError("required Bubblewrap sandbox is supported only on Linux")
        bwrap = shutil.which("bwrap")
        if not bwrap:
            raise RuntimeError("required Bubblewrap sandbox is unavailable; refusing unsandboxed execution")
        workspace = workspace.resolve(strict=True)
        if not workspace.is_dir():
            raise ValueError("sandbox workspace must be an existing directory")
        runner_path = Path(__file__).resolve(strict=True)
        command = []
        for token in config["command"]:
            token = token.replace("{workspace}", "/workspace").replace("{fixture}", "/workspace")
            token = token.replace("{python}", "/usr/bin/python3")
            token = token.replace("{runner}", "/opt/benchmark/runner.py")
            command.append(token)
    else:
        command = []
        for token in config["command"]:
            token = token.replace("{workspace}", str(workspace)).replace("{fixture}", str(workspace))
            for marker, value in PLACEHOLDERS.items():
                token = token.replace(marker, value)
            command.append(token)

    # Python's site module executes sitecustomize before the command starts.
    # Disable it for candidate-controlled Python processes while retaining the
    # explicit PYTHONPATH configured by trusted benchmark profiles.
    executable = shutil.which(command[0]) if command else None
    executable_name = Path(executable or command[0]).name.lower() if command else ""
    is_python = bool(re.fullmatch(
        r"(?:python(?:\d+(?:\.\d+)*)?|pypy(?:\d+(?:\.\d+)*))(?:\.exe)?",
        executable_name,
    ))
    if is_python and "-S" not in command[1:]:
        command.insert(1, "-S")

    env = {"PYTHONDONTWRITEBYTECODE": "1"}
    for key in (("LANG", "LC_ALL") if sandbox_required else
                ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL")):
        if key in os.environ:
            env[key] = os.environ[key]
    extra_env = config.get("environment", {})
    if not isinstance(extra_env, dict):
        raise ValueError("environment must be a string-to-string object")
    reserved = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}
    if sandbox_required:
        reserved.add("HOME")
    for key, value in extra_env.items():
        if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                or key in reserved):
            raise ValueError("invalid or reserved environment variable: " + str(key))
        if not isinstance(value, str):
            raise ValueError("environment values must be strings")
        if sandbox_required:
            value = value.replace("{workspace}", "/workspace").replace("{fixture}", "/workspace")
            value = value.replace("{python}", "/usr/bin/python3")
            value = value.replace("{runner}", "/opt/benchmark/runner.py")
        else:
            value = value.replace("{workspace}", str(workspace)).replace("{fixture}", str(workspace))
        env[key] = value

    if sandbox_required:
        # Only the candidate workspace and the trusted runner entry-point are
        # exposed. The checkout and evidence directories are deliberately not
        # mounted. The runner file is read-only; evidence writing stays in the
        # trusted parent process outside this namespace.
        sandbox_env = {
            "HOME": "/tmp",
            "PATH": "/usr/bin:/bin",
            "TMPDIR": "/tmp",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for key in ("LANG", "LC_ALL"):
            if key in env:
                sandbox_env[key] = env[key]
        for key, value in env.items():
            if key not in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}:
                sandbox_env[key] = value
        wrapped = [
            bwrap,
            # Require a user namespace explicitly so Bubblewrap can also
            # prevent candidate code from creating nested user namespaces.
            "--unshare-user",
            "--unshare-ipc",
            "--unshare-pid",
            "--unshare-net",
            "--unshare-uts",
            "--unshare-cgroup-try",
            "--disable-userns",
            "--uid", "65534",
            "--gid", "65534",
            "--die-with-parent",
            "--new-session",
            "--ro-bind", "/usr", "/usr",
            "--ro-bind", "/lib", "/lib",
            "--ro-bind", "/lib64", "/lib64",
            "--proc", "/proc",
            "--dev", "/dev",
            "--size", str(limits["tmpfs_bytes"]),
            "--tmpfs", "/tmp",
            "--dir", "/opt",
            "--dir", "/opt/benchmark",
            "--ro-bind", str(runner_path), "/opt/benchmark/runner.py",
            "--bind", str(workspace), "/workspace",
            "--chdir", "/workspace",
            "--clearenv",
        ]
        for key, value in sorted(sandbox_env.items()):
            wrapped.extend(["--setenv", key, value])
        command = wrapped + ["--"] + command
        # The host-side bwrap process needs only a minimal environment. The
        # candidate receives the separately constructed namespace environment.
        env = {"PATH": os.path.dirname(bwrap), "LANG": env.get("LANG", "C.UTF-8")}

    systemd_scope = None
    if systemd_scope_unit is not None and inherited_systemd_scope_unit is not None:
        raise ValueError("cannot launch and inherit a finalizer scope at the same time")
    if (systemd_scope_unit is not None or inherited_systemd_scope_unit is not None) and cgroup_mode != "required":
        raise ValueError("deterministic finalizer scope requires systemd cgroup mode")
    if cgroup_mode == "required":
        inherited_scope = inherited_systemd_scope_unit is not None
        if inherited_scope:
            if (
                workspace.parent != _EXT4_WORKSPACE_ROOT
                or _EXT4_RUN_ID.fullmatch(workspace.name) is None
                or not isinstance(inherited_systemd_scope_unit, str)
                or re.fullmatch(
                    rf"agent-finalizer-{re.escape(workspace.name)}-[0-9a-f]{{64}}\.scope",
                    inherited_systemd_scope_unit,
                ) is None
            ):
                raise ValueError("inherited finalizer scope does not match the canonical run workspace")
            from scripts import finalizer_process_scope
            observed_scope = finalizer_process_scope.assert_finalizer_worker_scope(
                workspace.name, inherited_systemd_scope_unit
            )
            if observed_scope.get("populated") is not True:
                raise ValueError("inherited finalizer scope is not independently populated")
            sudo = systemd_run = runuser = systemctl = None
            host_username = host_group = None
        else:
            sudo = shutil.which("sudo")
            systemd_run = shutil.which("systemd-run")
            runuser = shutil.which("runuser")
            systemctl = shutil.which("systemctl")
            if not all((sudo, systemd_run, runuser, systemctl)):
                raise RuntimeError(
                    "required systemd cgroup controls need sudo, systemd-run, runuser and systemctl"
                )
            try:
                import grp
                import pwd
                host_username = pwd.getpwuid(os.getuid()).pw_name
                host_group = grp.getgrgid(os.getgid()).gr_name
            except (ImportError, KeyError) as error:
                raise RuntimeError("cannot resolve the unprivileged host runner identity") from error
        finalizer_scope = systemd_scope_unit is not None
        if finalizer_scope:
            if (
                workspace.parent != _EXT4_WORKSPACE_ROOT
                or _EXT4_RUN_ID.fullmatch(workspace.name) is None
            ):
                raise ValueError("deterministic finalizer scope requires a canonical ext4 run workspace")
            prefix = f"agent-finalizer-{workspace.name}-"
            suffix = ".scope"
            if (
                not isinstance(systemd_scope_unit, str)
                or not systemd_scope_unit.startswith(prefix)
                or not systemd_scope_unit.endswith(suffix)
            ):
                raise ValueError("deterministic finalizer scope unit does not match the run")
            digest = systemd_scope_unit[len(prefix):-len(suffix)]
            if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
                raise ValueError("deterministic finalizer scope digest is invalid")
            scope_description = (
                f"AI Development Standard finalizer run_id={workspace.name} "
                f"identity_sha256={digest}"
            )
            unit = systemd_scope_unit
        else:
            scope_description = None
            unit = f"agent-benchmark-{os.getpid()}-{secrets.token_hex(6)}.scope"
        tasks_max = limits["processes"] + 8
        cgroup_guard = (
            "import os, pathlib, sys\n"
            "expected_memory, expected_tasks, expected_cpu = map(int, sys.argv[1:4])\n"
            "expected_scope = sys.argv[4]\n"
            "target = sys.argv[5:]\n"
            "membership = next(line.split(':', 2)[2].strip() for line in "
            "pathlib.Path('/proc/self/cgroup').read_text().splitlines() if line.startswith('0::'))\n"
            "assert not expected_scope or membership == '/system.slice/' + expected_scope, ('scope', membership)\n"
            "cgroup = pathlib.Path('/sys/fs/cgroup') / membership.lstrip('/')\n"
            "memory_max = int((cgroup / 'memory.max').read_text().strip())\n"
            "tasks = int((cgroup / 'pids.max').read_text().strip())\n"
            "quota, period = map(int, (cgroup / 'cpu.max').read_text().split())\n"
            "assert memory_max == expected_memory, ('memory.max', memory_max)\n"
            "assert tasks == expected_tasks, ('pids.max', tasks)\n"
            "assert 0 < quota * 100 <= expected_cpu * period, ('cpu.max', quota, period)\n"
            "print('PASS: aggregate cgroup limits verified', flush=True)\n"
            "os.execvpe(target[0], target, os.environ)\n"
        )
        target_command = command
        if inherited_scope:
            command = [
                sys.executable, "-S", "-c", cgroup_guard,
                str(limits["memory_bytes"]), str(tasks_max),
                str(limits["cpu_quota_percent"]), inherited_systemd_scope_unit,
                *target_command,
            ]
        else:
            command = [
                sudo, "-n", systemd_run, "--scope", "--quiet",
                "--unit", unit,
            ]
        if not inherited_scope:
            if finalizer_scope:
                command.extend([
                    "--description", scope_description,
                    "--property", "Slice=system.slice",
                    "--property", "KillMode=control-group",
                    "--property", "SendSIGKILL=yes",
                    "--property", "Delegate=no",
                ])
            command.extend([
                "--expand-environment=no",
                "--property", f"MemoryMax={limits['memory_bytes']}",
                "--property", f"TasksMax={tasks_max}",
                "--property", f"CPUQuota={limits['cpu_quota_percent']}%",
                runuser, "-u", host_username, "-g", host_group, "--",
                sys.executable, "-S", "-c", cgroup_guard,
                str(limits["memory_bytes"]), str(tasks_max), str(limits["cpu_quota_percent"]),
                systemd_scope_unit or "",
                *target_command,
            ])
            systemd_scope = (sudo, systemctl, unit)

    timeout = config.get("timeout_seconds", 300)

    def cleanup_systemd_scope():
        if systemd_scope is None:
            return True
        sudo, systemctl, unit = systemd_scope
        commands = (
            [sudo, "-n", systemctl, "kill", "--kill-whom=all", "--signal=SIGKILL", unit],
            [sudo, "-n", systemctl, "stop", unit],
        )
        for cleanup_command in commands:
            try:
                subprocess.run(
                    cleanup_command,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=5,
                )
            except (OSError, subprocess.TimeoutExpired):
                return False
        try:
            status = subprocess.run(
                [sudo, "-n", systemctl, "show", "--property=ControlGroup", "--value", unit],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        if status.returncode != 0:
            message = (status.stderr or "").lower()
            return "not found" in message or "not loaded" in message
        cgroup = status.stdout.strip()
        if not cgroup:
            return True
        pids_current = Path("/sys/fs/cgroup") / cgroup.lstrip("/") / "pids.current"
        if not pids_current.exists():
            return True
        try:
            return int(pids_current.read_text(encoding="ascii").strip()) == 0
        except (OSError, ValueError):
            return False

    def apply_resource_limits():
        # Per-process ceilings inherited by descendants; systemd scopes optionally add aggregate quotas.
        def lower_limit(kind, soft_target, hard_target=None):
            _, current_hard = resource.getrlimit(kind)
            if hard_target is None:
                hard_target = soft_target
            hard = min(hard_target, current_hard) if current_hard != resource.RLIM_INFINITY else hard_target
            soft = min(soft_target, hard)
            resource.setrlimit(kind, (soft, hard))

        cpu = limits["cpu_seconds"]
        lower_limit(resource.RLIMIT_CPU, cpu, cpu + 1)
        lower_limit(resource.RLIMIT_AS, limits["memory_bytes"])
        lower_limit(resource.RLIMIT_FSIZE, limits["file_size_bytes"])
        lower_limit(resource.RLIMIT_NOFILE, limits["open_files"])
        if not hasattr(resource, "RLIMIT_NPROC"):
            raise RuntimeError("required process-count limit RLIMIT_NPROC is unavailable")
        lower_limit(resource.RLIMIT_NPROC, limits["processes"])
        if hasattr(resource, "RLIMIT_CORE"):
            lower_limit(resource.RLIMIT_CORE, 0)

    process = subprocess.Popen(
        command,
        cwd=workspace,
        env=env,
        shell=False,
        stdin=subprocess.DEVNULL,
        text=not sandbox_required,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=(os.name == "posix"),
        preexec_fn=apply_resource_limits if sandbox_required else None,
    )
    if sandbox_required:
        # Drain output incrementally and retain at most the configured byte cap.
        output = bytearray()
        output_limit = limits["max_output_bytes"]
        output_exceeded = False
        timed_out = False
        cleanup_failed = False
        deadline = time.monotonic() + timeout
        selector = selectors.DefaultSelector()
        assert process.stdout is not None
        os.set_blocking(process.stdout.fileno(), False)
        selector.register(process.stdout, selectors.EVENT_READ)
        while selector.get_map() or process.poll() is None:
            if not timed_out and not output_exceeded and time.monotonic() >= deadline:
                timed_out = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                if not cleanup_systemd_scope():
                    cleanup_failed = True
                    for registered in list(selector.get_map().values()):
                        selector.unregister(registered.fileobj)
                    break
            for key, _ in selector.select(0.05):
                try:
                    chunk = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                if not output_exceeded:
                    remaining = output_limit - len(output)
                    output.extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        output_exceeded = True
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        if not cleanup_systemd_scope():
                            cleanup_failed = True
                            for registered in list(selector.get_map().values()):
                                selector.unregister(registered.fileobj)
                            break
        selector.close()
        process.stdout.close()
        process.wait()
        cleanup_failed = not cleanup_systemd_scope()
        rendered = output.decode("utf-8", errors="replace")
        if timed_out:
            rendered += f"\n[benchmark command timed out after {timeout} seconds]\n"
            if cleanup_failed:
                rendered += "\n[systemd cgroup cleanup could not be verified]\n"
            result = subprocess.CompletedProcess(command, 124, stdout=rendered)
            result.timed_out = True
            return result
        if output_exceeded:
            rendered += f"\n[benchmark output exceeded {output_limit} bytes; process tree terminated]\n"
            if cleanup_failed:
                rendered += "\n[systemd cgroup cleanup could not be verified]\n"
            result = subprocess.CompletedProcess(command, 125, stdout=rendered)
            result.output_exceeded = True
            return result
        if cleanup_failed:
            rendered += "\n[systemd cgroup cleanup could not be verified; refusing success]\n"
            return subprocess.CompletedProcess(command, 125, stdout=rendered)
        return subprocess.CompletedProcess(command, process.returncode, stdout=rendered)
    try:
        output, _ = process.communicate(timeout=timeout)
        if os.name == "posix":
            # The command leader may exit successfully while a detached
            # descendant (with redirected stdio) keeps modifying the workspace.
            # The process group is owned by this invocation, so close it now.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return subprocess.CompletedProcess(command, process.returncode, stdout=output)
    except subprocess.TimeoutExpired:
        # On POSIX, terminate the complete process group, not only its leader.
        # Descendants inherit the group and may otherwise keep writing to the
        # workspace or retain the captured output pipe after the parent exits.
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            process.kill()
        output, _ = process.communicate()
        output += f"\n[benchmark command timed out after {timeout} seconds]\n"
        timed_out = subprocess.CompletedProcess(command, 124, stdout=output)
        timed_out.timed_out = True
        return timed_out


def tree(root: Path) -> dict[str, tuple[str, str]]:
    result = {}
    for current, dirs, files in os.walk(root, followlinks=False):
        base = Path(current)
        for name in list(dirs):
            path = base / name
            mode = path.lstat().st_mode
            relative = path.relative_to(root).as_posix()
            if stat.S_ISLNK(mode):
                result[relative] = ("symlink", os.readlink(path))
                dirs.remove(name)
            elif not stat.S_ISDIR(mode):
                result[relative] = ("special", oct(stat.S_IFMT(mode)))
                dirs.remove(name)
            elif name == "__pycache__":
                dirs.remove(name)
        for name in files:
            path = base / name
            rel = path.relative_to(root).as_posix()
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                result[rel] = ("symlink", os.readlink(path))
            elif path.suffix == ".pyc":
                continue
            elif stat.S_ISREG(mode):
                # The lstat above is only a classification hint: the entry may
                # be swapped before it is opened. Re-open relative to the pinned
                # root with O_NOFOLLOW checks so a race cannot read outside data.
                raw = read_protected_file(root, rel)
                if b"\x00" in raw:
                    result[rel] = ("binary", hashlib.sha256(raw).hexdigest())
                else:
                    try:
                        content = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        result[rel] = ("binary", hashlib.sha256(raw).hexdigest())
                    else:
                        result[rel] = ("file", content)
            else:
                result[rel] = ("special", oct(stat.S_IFMT(mode)))
    return result


def make_diff(fixture: Path, workspace: Path, output: Path, output_dir_fd: int | None = None) -> list[str]:
    before, after = tree(fixture), tree(workspace)
    changed, chunks = [], []
    for relative in sorted(set(before) | set(after)):
        old, new = before.get(relative), after.get(relative)
        if old == new:
            continue
        changed.append(relative)

        def render(item):
            if item is None:
                return []
            if item[0] == "symlink":
                return [f"[symlink] {item[1]}\n"]
            if item[0] == "binary":
                return [f"[binary sha256] {item[1]}\n"]
            if item[0] == "special":
                return [f"[special file type] {item[1]}\\n"]
            return item[1].splitlines(True)

        chunks.extend(difflib.unified_diff(
            render(old), render(new),
            fromfile="a/" + relative, tofile="b/" + relative,
        ))
    atomic_write(output, "".join(chunks), directory_fd=output_dir_fd)
    return changed


def validate_artifacts(path: Path, prepared: bool, root_fd: int | None = None) -> None:
    if root_fd is None:
        if path.is_symlink() or not path.is_dir():
            raise ValueError("artifacts must be an existing real directory")
        for name in ARTIFACT_FILES + ("evidence-manifest.json",):
            candidate = path / name
            if candidate.is_symlink() or (candidate.exists() and not candidate.is_file()):
                raise ValueError("unsafe artifact (symlink or non-file): " + name)
        if prepared:
            for name in ("run.json", "config.json", "manifest-before.json", "baseline.json",
                         "baseline.stdout.txt", "plan-before-run.md"):
                if not (path / name).is_file():
                    raise ValueError("missing prepared artifact: " + name)
        return

    if not stat.S_ISDIR(os.fstat(root_fd).st_mode):
        raise ValueError("pinned artifacts descriptor is not a directory")
    for name in ARTIFACT_FILES + ("evidence-manifest.json",):
        try:
            mode = os.stat(name, dir_fd=root_fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise ValueError("unsafe artifact (symlink or non-file): " + name)
    if prepared:
        for name in ("run.json", "config.json", "manifest-before.json", "baseline.json",
                     "baseline.stdout.txt", "plan-before-run.md"):
            try:
                mode = os.stat(name, dir_fd=root_fd, follow_symlinks=False).st_mode
            except FileNotFoundError as error:
                raise ValueError("missing prepared artifact: " + name) from error
            if not stat.S_ISREG(mode):
                raise ValueError("unsafe prepared artifact: " + name)


def release_finalization_lock(lock_fd: int) -> None:
    os.close(lock_fd)


def acquire_finalization_lock(artifacts: Path) -> int:
    """Acquire a non-blocking lock only where directory-relative I/O is supported."""
    if not (
        fcntl is not None
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and os.open in getattr(os, "supports_dir_fd", set())
    ):
        raise RuntimeError(
            "safe descriptor-relative finalization is unavailable on this platform; "
            "refusing path-based evidence writes"
        )
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        directory_fd = os.open(artifacts, flags)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError("artifacts must be a real directory, not a symbolic link") from error
        raise
    try:
        opened = os.fstat(directory_fd)
        if not stat.S_ISDIR(opened.st_mode):
            raise ValueError("artifacts must be a real directory")
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("another finalization is already active for this artifacts directory") from error
        current = os.stat(artifacts, follow_symlinks=False)
        pinned = os.fstat(directory_fd)
        if (not stat.S_ISDIR(current.st_mode)
                or (current.st_dev, current.st_ino) != (pinned.st_dev, pinned.st_ino)):
            raise RuntimeError("artifacts directory identity changed while acquiring finalization lock")
        return directory_fd
    except BaseException:
        os.close(directory_fd)
        raise

def prepared_evidence_hash(artifacts: Path, identity: dict, root_fd: int | None = None) -> str:
    """Fingerprint prepare evidence and the run identity before handoff."""
    names = ("config.json", "manifest-before.json", "baseline.json",
             "baseline.stdout.txt", "plan-before-run.md")
    digest = hashlib.sha256()
    for name in names:
        encoded_name = name.encode("utf-8")
        file_digest = bytes.fromhex(hash_protected_file(artifacts, name, root_fd=root_fd))
        digest.update(len(encoded_name).to_bytes(8, "big"))
        digest.update(encoded_name)
        digest.update(file_digest)
    identity_bytes = json.dumps(
        identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    digest.update(len(identity_bytes).to_bytes(8, "big"))
    digest.update(identity_bytes)
    return digest.hexdigest()


def run_identity(run: dict) -> dict:
    """Fields identifying the run that must remain unchanged after handoff."""
    keys = ("profile", "agent", "model", "source_fixture",
            "config_sha256", "workspace", "artifacts")
    identity = {key: run[key] for key in keys}
    if "workspace_ext4" in run:
        identity["workspace_ext4"] = run["workspace_ext4"]
    return identity

def prepare(args: argparse.Namespace) -> int:
    created_directories: list[tuple[Path, int, int]] = []
    try:
        config, fixture, config_hash = load_config(args.config)
        sandbox_settings = config.get("sandbox", {})
        ext4_enabled = (
            type(sandbox_settings) is dict
            and (
                "workspace_image_bytes" in sandbox_settings
                or "workspace_inode_limit" in sandbox_settings
            )
        )
        if not ext4_enabled:
            _reject_unintegrated_ext4_workspace_settings(config)

        workspace = external_dir(args.workspace, "workspace")
        artifacts = external_dir(args.artifacts, "artifacts")
        plan = args.plan_file.expanduser().resolve(strict=True)
        if not plan.is_file() or workspace.exists() or artifacts.exists():
            raise ValueError("plan must exist and workspace/artifacts must not already exist")
        if ext4_enabled and (
            workspace.parent != _EXT4_WORKSPACE_ROOT
            or not workspace.is_absolute()
            or str(workspace) != os.path.normpath(str(workspace))
            or _EXT4_RUN_ID.fullmatch(workspace.name) is None
        ):
            raise ValueError(
                "ext4 workspace must be a canonical child of /var/lib/ai-development-standard/workspaces"
            )
        if workspace == artifacts or workspace in artifacts.parents or artifacts in workspace.parents:
            raise ValueError("workspace and artifacts must be separate, non-nested directories")
        if workspace == fixture or fixture in workspace.parents or workspace in fixture.parents:
            raise ValueError("workspace must be separate from the source fixture")

        # The ext4 parent is created and protected by the installed package.
        # Generic Runner must never create or replace that privileged storage path.
        if not ext4_enabled:
            workspace.parent.mkdir(parents=True, exist_ok=True)
        artifacts.mkdir(parents=True, exist_ok=False)
        artifact_stat = artifacts.lstat()
        created_directories.append((artifacts, artifact_stat.st_dev, artifact_stat.st_ino))

        ext4_status = None
        if ext4_enabled:
            # From this point onward helper side effects may have happened.
            # Never add this workspace to created_directories: ambiguous mount,
            # loop, and journal state belongs to the privileged recovery path.
            ext4_status = _prepare_ext4_workspace(config, workspace)
            _verify_ext4_workspace_path(workspace, ext4_status)
            _verify_ext4_workspace_initially_empty(workspace)
        else:
            workspace.mkdir(parents=True, exist_ok=False)
            workspace_stat = workspace.lstat()
            created_directories.append((workspace, workspace_stat.st_dev, workspace_stat.st_ino))

        if ext4_enabled:
            _copy_fixture_contents(fixture, workspace)
        else:
            shutil.copytree(fixture, workspace, symlinks=True, dirs_exist_ok=True)
        if ext4_enabled:
            _verify_ext4_workspace_path(workspace, ext4_status)
            _inspect_ext4_workspace(workspace, ext4_status)

        before = manifest(workspace, config["protected_files"])
        write_json(artifacts / "manifest-before.json", before)
        shutil.copy2(plan, artifacts / "plan-before-run.md")
        shutil.copy2(args.config.resolve(), artifacts / "config.json")
        if ext4_enabled:
            _verify_ext4_workspace_path(workspace, ext4_status)

        baseline = run_command(config, workspace)
        if ext4_enabled:
            _verify_ext4_workspace_path(workspace, ext4_status)
            _inspect_ext4_workspace(workspace, ext4_status)
        atomic_write(artifacts / "baseline.stdout.txt", baseline.stdout)
        after_baseline = manifest(workspace, config["protected_files"])
        if ext4_enabled:
            _verify_ext4_workspace_path(workspace, ext4_status)
        baseline_changes = [
            name for name in sorted(set(before["files"]) | set(after_baseline["files"]))
            if before["files"].get(name) != after_baseline["files"].get(name)
        ]
        write_json(artifacts / "baseline.json", {
            "command": config["command"],
            "exit_code": baseline.returncode,
            "expected_exit_code": config["expected_baseline_exit_code"],
            "timed_out": getattr(baseline, "timed_out", False),
        })

        identity = {
            "profile": config["name"],
            "agent": args.agent,
            "model": args.model,
            "source_fixture": str(fixture),
            "config_sha256": config_hash,
            "workspace": str(workspace),
            "artifacts": str(artifacts),
        }
        if ext4_enabled:
            identity["workspace_ext4"] = ext4_status
        prepare_seal = prepared_evidence_hash(artifacts, identity)

        matched = [
            pattern for pattern in config["baseline_required_patterns"]
            if re.search(pattern, baseline.stdout, re.MULTILINE)
        ]
        status_errors = baseline_status_errors(config, baseline.stdout)
        declared_tests = config["baseline_expected_failures"] + config["baseline_expected_passes"]
        summary = re.search(r"(?m)^Ran (\d+) tests? in ", baseline.stdout)
        if not declared_tests:
            status_errors.append("profile must declare at least one expected baseline test outcome")
        if not summary or int(summary.group(1)) != len(declared_tests):
            status_errors.append(
                f"baseline test count mismatch: expected {len(declared_tests)}, "
                f"got {summary.group(1) if summary else 'missing'}"
            )

        baseline_failed = (
            getattr(baseline, "timed_out", False)
            or baseline.returncode != config["expected_baseline_exit_code"]
            or len(matched) != len(config["baseline_required_patterns"])
            or bool(status_errors)
        )
        run_record = {
            "schema_version": 1,
            "status": "BLOCKED" if baseline_changes or baseline_failed else "PREPARED",
            **identity,
            "prepare_evidence_sha256": prepare_seal,
        }
        if baseline_changes:
            run_record.update({
                "evidence_complete": False,
                "integrity_errors": [
                    "Baseline command modified protected files: " + ", ".join(baseline_changes)
                ],
            })
        elif baseline_failed:
            run_record.update({
                "evidence_complete": False,
                "integrity_errors": [
                    "Baseline did not match its configured failure contract"
                    + (" (timeout)" if getattr(baseline, "timed_out", False) else "")
                ] + status_errors,
            })

        # Make the final live helper observation immediately before publishing
        # the terminal prepare decision. PREPARED is never visible if the lease
        # expired or the mount identity changed during evidence construction.
        if ext4_enabled:
            _verify_ext4_workspace_path(workspace, ext4_status)
            _inspect_ext4_workspace(workspace, ext4_status)
        write_json(artifacts / "run.json", run_record)
        print(
            f"Profile: {config['name']}\nWorkspace: {workspace}\n"
            f"Baseline exit code: {baseline.returncode}"
        )
        if baseline_changes:
            print("Baseline command modified protected files; do not start an agent run.", file=sys.stderr)
            return 1
        if baseline_failed:
            print("Baseline did not match its configured failure contract; do not start an agent run.", file=sys.stderr)
            for status_error in status_errors:
                print("- " + status_error, file=sys.stderr)
            return 1
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, json.JSONDecodeError, subprocess.TimeoutExpired) as error:
        # A failed ordinary prepare may remove only directories created by this
        # invocation. An ext4 workspace is never in this list: helper invocation
        # may already have created a loop device, mount, or durable journal.
        cleanup_errors = []
        for directory, device, inode in reversed(created_directories):
            try:
                current = directory.lstat()
                if (
                    stat.S_ISDIR(current.st_mode)
                    and (current.st_dev, current.st_ino) == (device, inode)
                ):
                    shutil.rmtree(directory)
            except FileNotFoundError:
                pass
            except OSError as cleanup_error:
                cleanup_errors.append(f"{directory}: {cleanup_error}")
        print("Preparation failed: " + str(error), file=sys.stderr)
        for cleanup_error in cleanup_errors:
            print("Preparation cleanup failed: " + cleanup_error, file=sys.stderr)
        return 2


def finalize(args: argparse.Namespace) -> int:
    try:
        artifacts = external_dir(args.artifacts, "artifacts")
        lock_fd = acquire_finalization_lock(artifacts)
        try:
            pinned_fd = lock_fd if fcntl is not None and hasattr(os, "O_DIRECTORY") else None
            return _finalize_locked(args, artifacts, pinned_fd)
        finally:
            release_finalization_lock(lock_fd)
    except (OSError, ValueError, RuntimeError) as error:
        print("Finalization failed: " + str(error), file=sys.stderr)
        return 2


def _finalize_ext4_locked(
    config: dict,
    fixture: Path,
    workspace: Path,
    artifacts: Path,
    run: dict,
    before: dict,
    before_final: dict,
    errors: list[str],
    artifacts_fd: int | None,
) -> int:
    """Finalize ext4 only after its trusted lifecycle reaches durable complete."""
    ext4_status = run.get("workspace_ext4")
    if (
        type(ext4_status) is not dict
        or ext4_status.get("journal_schema_version") != 8
        or ext4_status.get("run_id") != workspace.name
        or ext4_status.get("state") != "lease_armed"
    ):
        raise ValueError("prepared run has no exact ready schema-v8 ext4 workspace identity")

    _verify_ext4_workspace_path(workspace, ext4_status)
    _inspect_ext4_workspace(workspace, ext4_status)
    changed_before = [
        name for name in sorted(set(before["files"]) | set(before_final["files"]))
        if before["files"].get(name) != before_final["files"].get(name)
    ]
    errors.extend(changed_before)

    # FINALIZING is a one-way barrier: a retry must never infer that acceptance
    # did not start merely because its result is absent.
    run["status"] = "FINALIZING"
    run["finalization_started_at_ns"] = time.time_ns()
    run["acceptance_started"] = False
    write_json(artifacts / "run.json", run, directory_fd=artifacts_fd)

    scope_unit = _request_finalizer_scope_intent(workspace)
    run["finalizer_scope_unit"] = scope_unit

    if changed_before:
        after = before_final
        final = {
            "exit_code": None,
            "skipped": True,
            "reason": "protected files changed before acceptance",
            "timed_out": False,
        }
        final_output = "Acceptance command skipped: protected files changed before acceptance.\n"
    else:
        # Persist the acceptance-start intent before running candidate code.
        run["acceptance_started"] = True
        run["acceptance_started_at_ns"] = time.time_ns()
        write_json(artifacts / "run.json", run, directory_fd=artifacts_fd)
        try:
            result = run_command(config, workspace, systemd_scope_unit=scope_unit)
            final_output = result.stdout
            final = {
                "exit_code": result.returncode,
                "skipped": False,
                "timed_out": getattr(result, "timed_out", False),
            }
            acceptance_errors = (
                final_status_errors(config, final_output)
                if not final["timed_out"]
                else ["final acceptance command timed out"]
            )
            if acceptance_errors:
                final["acceptance_errors"] = acceptance_errors
        except (OSError, RuntimeError, subprocess.SubprocessError, subprocess.TimeoutExpired) as acceptance_error:
            # The worker may have started before the parent observed the error.
            # Preserve ambiguity; never retry acceptance or claim success.
            final_output = "Acceptance outcome is ambiguous: " + str(acceptance_error) + "\n"
            final = {
                "exit_code": None,
                "skipped": True,
                "timed_out": False,
                "acceptance_errors": ["acceptance outcome is ambiguous; acceptance will not be retried"],
            }
            errors.append("acceptance outcome is ambiguous; resource recovery only")

        _verify_ext4_workspace_path(workspace, ext4_status)
        _inspect_ext4_workspace(workspace, ext4_status)
        try:
            after = manifest(workspace, config["protected_files"])
            post_run_changes = [
                name for name in sorted(set(before["files"]) | set(after["files"]))
                if before["files"].get(name) != after["files"].get(name)
            ]
            if post_run_changes:
                errors.extend(post_run_changes)
                final["integrity_error"] = "Acceptance command modified protected files"
        except (OSError, ValueError) as integrity_error:
            after = before_final
            errors.append("post-acceptance integrity check failed: " + str(integrity_error))
            final["integrity_error"] = str(integrity_error)

    write_json(artifacts / "manifest-after.json", after, directory_fd=artifacts_fd)
    atomic_write(artifacts / "final.stdout.txt", final_output, directory_fd=artifacts_fd)
    write_json(artifacts / "final.json", final, directory_fd=artifacts_fd)
    try:
        current_prepare_seal = prepared_evidence_hash(
            artifacts, run_identity(run), root_fd=artifacts_fd
        )
        if current_prepare_seal != run.get("prepare_evidence_sha256"):
            errors.append("prepared evidence changed during acceptance execution")
    except (OSError, ValueError) as evidence_error:
        errors.append("prepared evidence integrity check failed after acceptance: " + str(evidence_error))
    run["acceptance_result_sha256"] = hashlib.sha256(
        (
            hash_protected_file(artifacts, "final.json", root_fd=artifacts_fd)
            + hash_protected_file(artifacts, "final.stdout.txt", root_fd=artifacts_fd)
            + hash_protected_file(artifacts, "manifest-after.json", root_fd=artifacts_fd)
        ).encode("ascii")
    ).hexdigest()
    run["final_exit_code"] = final["exit_code"]
    run["tests_skipped"] = final["skipped"]
    run["integrity_errors"] = list(errors)
    write_json(artifacts / "run.json", run, directory_fd=artifacts_fd)

    # The helper verifies the root-owned launch intent, empty finalizer scope,
    # launcher identity, journal and each lifecycle stage independently.
    lifecycle = _request_normal_finalization(workspace)
    if lifecycle.get("deferred") or lifecycle.get("recovery_handoff"):
        print("Ext4 finalization deferred; run remains FINALIZING and cannot pass.", file=sys.stderr)
        return 2
    if lifecycle.get("finalization_complete") is not True or lifecycle.get("state") != "complete":
        raise RuntimeError("trusted ext4 finalization did not confirm durable complete")

    # The restore actor must publish the exact snapshotted workspace before
    # evidence is committed. Recheck protected content after publication.
    restored = manifest(workspace, config["protected_files"])
    restore_changes = [
        name for name in sorted(set(after["files"]) | set(restored["files"]))
        if after["files"].get(name) != restored["files"].get(name)
    ]
    if restore_changes:
        errors.extend(
            "restored workspace differs from acceptance snapshot: " + name
            for name in restore_changes
        )

    changed = make_diff(fixture, workspace, artifacts / "result.diff", output_dir_fd=artifacts_fd)
    run.update({
        "changed_files": changed,
        "integrity_errors": errors,
        "workspace_ext4_finalization": lifecycle,
        "final_exit_code": final["exit_code"],
        "tests_skipped": final["skipped"],
        "evidence_complete": True,
    })
    if errors:
        run["status"] = "BLOCKED"
    elif (
        final["exit_code"] == 0
        and not final["skipped"]
        and not final.get("timed_out")
        and not final.get("acceptance_errors")
    ):
        run["status"] = "HARNESS_PASS"
    else:
        run["status"] = "FAIL"

    pending_name = ".run.json.pending"
    pending_path = artifacts / pending_name
    if artifacts_fd is None and pending_path.exists():
        raise ValueError("pending terminal run record already exists")
    write_json(pending_path, run, directory_fd=artifacts_fd)
    hashes = {
        name: hash_protected_file(artifacts, name, root_fd=artifacts_fd)
        for name in ARTIFACT_FILES if name != "run.json"
    }
    hashes["run.json"] = hash_protected_file(artifacts, pending_name, root_fd=artifacts_fd)
    write_json(
        artifacts / "evidence-manifest.json",
        {
            "schema_version": 1,
            "algorithm": "sha256",
            "manifest_excludes_itself": True,
            "files": hashes,
        },
        directory_fd=artifacts_fd,
    )
    # Verify the exact pending terminal bytes and complete artifact set before
    # making a terminal status visible as run.json. On failure, FINALIZING
    # remains the durable public state and watchdog/re-entry owns recovery.
    expected_manifest_digest = hash_protected_file(
        artifacts, "evidence-manifest.json", root_fd=artifacts_fd
    )
    verification = verify(
        argparse.Namespace(
            artifacts=artifacts,
            expected_manifest_sha256=expected_manifest_digest,
        ),
        run_name=pending_name,
        pending=True,
        root_fd=artifacts_fd,
    )
    if verification != 0:
        print("Terminal evidence verification failed; run.json remains FINALIZING.", file=sys.stderr)
        return 2

    if artifacts_fd is not None:
        os.replace(pending_name, "run.json", src_dir_fd=artifacts_fd, dst_dir_fd=artifacts_fd)
        os.fsync(artifacts_fd)
    else:
        os.replace(pending_path, artifacts / "run.json")

    print("Status: " + run["status"])
    print("Evidence manifest SHA-256: " + hashlib.sha256(
        read_protected_file(artifacts, "evidence-manifest.json", root_fd=artifacts_fd)
    ).hexdigest())
    print("Changed files: " + (", ".join(changed) if changed else "(none)"))
    if errors:
        print("Protected files changed: " + ", ".join(errors), file=sys.stderr)
    return 0 if run["status"] == "HARNESS_PASS" else 1


def _finalize_locked(
    args: argparse.Namespace,
    artifacts: Path | None = None,
    artifacts_fd: int | None = None,
) -> int:
    try:
        config, fixture, config_hash = load_config(args.config)
        workspace = external_dir(args.workspace, "workspace")
        artifacts = artifacts if artifacts is not None else external_dir(args.artifacts, "artifacts")
        validate_artifacts(artifacts, True, root_fd=artifacts_fd)
        run = json.loads(read_protected_text(artifacts, "run.json", root_fd=artifacts_fd))
        if not isinstance(run, dict):
            raise ValueError("run metadata is invalid")
        sandbox_settings = config.get("sandbox", {})
        ext4_enabled = (
            type(sandbox_settings) is dict
            and "workspace_image_bytes" in sandbox_settings
            and "workspace_inode_limit" in sandbox_settings
        )
        if ext4_enabled and run.get("status") == "FINALIZING":
            # The prior launcher may have started acceptance before it died.
            # Never rerun it from a new process; preserve resources for watchdog
            # recovery and make the ambiguous outcome explicit in run evidence.
            run["status"] = "BLOCKED"
            run["evidence_complete"] = False
            integrity_errors = run.get("integrity_errors", [])
            if not isinstance(integrity_errors, list):
                integrity_errors = []
            integrity_errors.append(
                "finalization was re-entered after its one-way start intent; "
                "acceptance will not be retried and watchdog recovery owns resources"
            )
            run["integrity_errors"] = integrity_errors
            run["finalization_reentry_blocked"] = True
            write_json(artifacts / "run.json", run, directory_fd=artifacts_fd)
            print(
                "Ext4 finalization re-entry blocked; acceptance was not repeated. "
                "Watchdog recovery must reconcile the workspace.",
                file=sys.stderr,
            )
            return 2

        entries = set(os.listdir(artifacts_fd)) if artifacts_fd is not None else {
            path.name for path in artifacts.iterdir()
        }
        if entries != set(ARTIFACT_FILES[:6]):
            raise ValueError("unexpected or missing entries in prepared artifacts")
        if run.get("status") != "PREPARED":
            raise ValueError("run metadata is invalid or not PREPARED")
        expected_prepare_seal = run.get("prepare_evidence_sha256")
        if (not isinstance(expected_prepare_seal, str)
                or not re.fullmatch(r"[0-9a-f]{64}", expected_prepare_seal)
                or prepared_evidence_hash(artifacts, run_identity(run), root_fd=artifacts_fd) != expected_prepare_seal):
            raise ValueError("prepared evidence changed after handoff; refusing finalization")
        config_digest = (
            hash_protected_file(artifacts, "config.json", root_fd=artifacts_fd)
            if artifacts_fd is not None else sha256(artifacts / "config.json")
        )
        if (run.get("workspace") != str(workspace) or run.get("artifacts") != str(artifacts)
                or run.get("source_fixture") != str(fixture) or run.get("config_sha256") != config_hash
                or config_digest != config_hash):
            raise ValueError("workspace, fixture, or benchmark config differs from prepared run")
        baseline = json.loads(read_protected_text(artifacts, "baseline.json", root_fd=artifacts_fd))
        baseline_output = read_protected_text(artifacts, "baseline.stdout.txt", root_fd=artifacts_fd)
        if (not isinstance(baseline, dict) or baseline.get("expected_exit_code") != config["expected_baseline_exit_code"]
                or baseline.get("exit_code") != config["expected_baseline_exit_code"]
                or baseline.get("timed_out") is not False
                or any(not re.search(p, baseline_output, re.MULTILINE) for p in config["baseline_required_patterns"])
                or baseline_status_errors(config, baseline_output)
                or not re.search(rf"(?m)^Ran {len(config['baseline_expected_failures']) + len(config['baseline_expected_passes'])} tests? in ", baseline_output)):
            raise ValueError("baseline evidence does not satisfy configured failure contract")

        before = json.loads(read_protected_text(artifacts, "manifest-before.json", root_fd=artifacts_fd))
        if not isinstance(before, dict) or before.get("schema_version") != 1 or not isinstance(before.get("files"), dict):
            raise ValueError("pre-run manifest schema is invalid")
        before_final = manifest(workspace, config["protected_files"])
        errors = [name for name in sorted(set(before["files"]) | set(before_final["files"]))
                  if before["files"].get(name) != before_final["files"].get(name)]

        sandbox_settings = config.get("sandbox", {})
        if (
            type(sandbox_settings) is dict
            and "workspace_image_bytes" in sandbox_settings
            and "workspace_inode_limit" in sandbox_settings
        ):
            return _finalize_ext4_locked(
                config, fixture, workspace, artifacts, run,
                before, before_final, errors, artifacts_fd,
            )

        # Persist the one-way transition before running candidate-controlled acceptance code.
        # If the process crashes, a retry sees FINALIZING and cannot execute tests twice.
        run["status"] = "FINALIZING"
        run["finalization_started_at_ns"] = time.time_ns()
        write_json(artifacts / "run.json", run, directory_fd=artifacts_fd)

        if errors:
            after = before_final
            final = {"exit_code": None, "skipped": True, "reason": "protected files changed before acceptance"}
            final_output = "Acceptance command skipped: protected files changed before acceptance.\n"
        else:
            result = run_command(config, workspace)
            final = {"exit_code": result.returncode, "skipped": False,
                     "timed_out": getattr(result, "timed_out", False)}
            final_output = result.stdout
            acceptance_errors = final_status_errors(config, final_output) if not getattr(result, "timed_out", False) else ["final acceptance command timed out"]
            if acceptance_errors:
                final["acceptance_errors"] = acceptance_errors
            try:
                after = manifest(workspace, config["protected_files"])
                post_run_changes = [
                    name for name in sorted(set(before["files"]) | set(after["files"]))
                    if before["files"].get(name) != after["files"].get(name)
                ]
                if post_run_changes:
                    errors.extend(post_run_changes)
                    final["integrity_error"] = "Acceptance command modified protected files"
            except (OSError, ValueError) as integrity_error:
                after = before_final
                errors.append("post-acceptance integrity check failed: " + str(integrity_error))
                final["integrity_error"] = str(integrity_error)
        try:
            current_prepare_seal = prepared_evidence_hash(artifacts, run_identity(run), root_fd=artifacts_fd)
            if current_prepare_seal != expected_prepare_seal:
                errors.append("prepared evidence changed during acceptance execution")
        except (OSError, ValueError) as evidence_error:
            errors.append("prepared evidence integrity check failed after acceptance: " + str(evidence_error))

        write_json(artifacts / "manifest-after.json", after, directory_fd=artifacts_fd)
        atomic_write(artifacts / "final.stdout.txt", final_output, directory_fd=artifacts_fd)
        write_json(artifacts / "final.json", final, directory_fd=artifacts_fd)
        changed = make_diff(fixture, workspace, artifacts / "result.diff", output_dir_fd=artifacts_fd)
        run.update({"changed_files": changed, "integrity_errors": errors,
                    "final_exit_code": final["exit_code"], "tests_skipped": final["skipped"]})
        run["status"] = "BLOCKED" if errors else ("HARNESS_PASS" if final["exit_code"] == 0 and not final.get("acceptance_errors") else "FAIL")
        run["evidence_complete"] = True

        # Prepare the terminal run record under a non-consumable name. Keep
        # run.json at FINALIZING until every other artifact and the manifest
        # are durable; publishing run.json is the final commit point.
        pending_name = ".run.json.pending"
        pending_path = artifacts / pending_name
        if artifacts_fd is None and pending_path.exists():
            raise ValueError("pending terminal run record already exists")
        write_json(pending_path, run, directory_fd=artifacts_fd)
        hashes = {
            name: hash_protected_file(artifacts, name, root_fd=artifacts_fd)
            for name in ARTIFACT_FILES
            if name != "run.json"
        }
        hashes["run.json"] = hash_protected_file(
            artifacts, pending_name, root_fd=artifacts_fd
        )
        write_json(artifacts / "evidence-manifest.json", {"schema_version": 1, "algorithm": "sha256",
                    "manifest_excludes_itself": True, "files": hashes}, directory_fd=artifacts_fd)

        # The manifest is now durable and already contains the digest of the
        # exact terminal run.json bytes. A crash before this replace leaves
        # FINALIZING visible; a crash after it leaves a verifiable terminal run.
        if artifacts_fd is not None:
            os.replace(
                pending_name, "run.json",
                src_dir_fd=artifacts_fd, dst_dir_fd=artifacts_fd,
            )
            os.fsync(artifacts_fd)
        else:
            os.replace(pending_path, artifacts / "run.json")
        print("Status: " + run["status"])
        print("Evidence manifest SHA-256: " + hashlib.sha256(
            read_protected_file(artifacts, "evidence-manifest.json", root_fd=artifacts_fd)
        ).hexdigest())
        print("Changed files: " + (", ".join(changed) if changed else "(none)"))
        if errors:
            print("Protected files changed: " + ", ".join(errors), file=sys.stderr)
        return 0 if run["status"] == "HARNESS_PASS" else 1
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError, TypeError, json.JSONDecodeError, subprocess.TimeoutExpired) as error:
        print("Finalization failed: " + str(error), file=sys.stderr)
        return 2


def verify(
    args: argparse.Namespace,
    *,
    run_name: str = "run.json",
    pending: bool = False,
    root_fd: int | None = None,
) -> int:
    """Verify terminal evidence, optionally before atomically publishing run.json."""
    if pending and run_name != ".run.json.pending":
        raise ValueError("pending evidence must use the exact internal pending filename")
    if not pending and run_name != "run.json":
        raise ValueError("published evidence must use run.json")
    artifacts_fd = None
    try:
        artifacts = external_dir(args.artifacts, "artifacts")
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        directory = getattr(os, "O_DIRECTORY", 0)
        supports_dir_fd = (
            os.open in getattr(os, "supports_dir_fd", set())
            and nofollow
            and directory
        )
        if root_fd is not None:
            if not stat.S_ISDIR(os.fstat(root_fd).st_mode):
                raise ValueError("pinned artifacts descriptor is not a directory")
            artifacts_fd = os.dup(root_fd)
        elif supports_dir_fd:
            flags = os.O_RDONLY | directory | nofollow | getattr(os, "O_CLOEXEC", 0)
            try:
                artifacts_fd = os.open(artifacts, flags)
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError("artifacts must be a real directory, not a symbolic link") from error
                raise
            if not stat.S_ISDIR(os.fstat(artifacts_fd).st_mode):
                raise ValueError("artifacts must be a real directory")

        validate_artifacts(artifacts, False, root_fd=artifacts_fd)

        def read_artifact(name: str) -> bytes:
            return read_protected_file(artifacts, name, root_fd=artifacts_fd)

        def read_artifact_text(name: str) -> str:
            return read_artifact(name).decode("utf-8")

        manifest_raw = read_artifact("evidence-manifest.json")
        manifest_digest = hashlib.sha256(manifest_raw).hexdigest()
        if args.expected_manifest_sha256 is not None:
            if (not re.fullmatch(r"[0-9a-f]{64}", args.expected_manifest_sha256)
                    or manifest_digest != args.expected_manifest_sha256):
                raise ValueError("evidence manifest does not match the independently stored SHA-256")
        data = json.loads(manifest_raw.decode("utf-8"))
        if (not isinstance(data, dict) or data.get("schema_version") != 1
                or data.get("algorithm") != "sha256" or not isinstance(data.get("files"), dict)):
            raise ValueError("invalid evidence manifest schema")
        expected = set(ARTIFACT_FILES)
        if set(data["files"]) != expected:
            raise ValueError("evidence manifest file list mismatch")
        entries = (
            set(os.listdir(artifacts_fd))
            if artifacts_fd is not None
            else {path.name for path in artifacts.iterdir()}
        )
        run_entry = run_name
        expected_entries = (expected - {"run.json"}) | {run_entry, "evidence-manifest.json"}
        if entries != expected_entries:
            raise ValueError("unexpected or missing artifact directory entries")
        for name, digest in data["files"].items():
            actual_name = run_entry if name == "run.json" else name
            if (not isinstance(digest, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", digest)
                    or hashlib.sha256(read_artifact(actual_name)).hexdigest() != digest):
                raise ValueError("evidence hash mismatch: " + name)

        # Hash consistency alone does not prove that the report describes its
        # own final result. Validate the cross-file status contract as well.
        run = json.loads(read_artifact_text(run_name))
        final = json.loads(read_artifact_text("final.json"))
        if not isinstance(run, dict) or not isinstance(final, dict):
            raise ValueError("run/final evidence must be JSON objects")
        if run.get("schema_version") != 1 or run.get("evidence_complete") is not True:
            raise ValueError("run evidence schema or completion marker is invalid")
        if run.get("status") not in {"HARNESS_PASS", "FAIL", "BLOCKED"}:
            raise ValueError("run status is invalid")
        if type(final.get("skipped")) is not bool:
            raise ValueError("final skipped marker must be boolean")
        final_exit = final.get("exit_code")
        if final["skipped"]:
            if final_exit is not None:
                raise ValueError("skipped final run must have a null exit code")
        elif type(final_exit) is not int:
            raise ValueError("executed final run must have an integer exit code")
        if run.get("final_exit_code") != final_exit:
            raise ValueError("run/final exit-code mismatch")
        if run.get("tests_skipped") is not final["skipped"]:
            raise ValueError("run/final skipped-state mismatch")
        integrity_errors = run.get("integrity_errors")
        acceptance_errors = final.get("acceptance_errors", [])
        if (not isinstance(integrity_errors, list)
                or any(not isinstance(item, str) for item in integrity_errors)
                or not isinstance(acceptance_errors, list)
                or any(not isinstance(item, str) for item in acceptance_errors)):
            raise ValueError("run/final error lists are invalid")
        final_integrity_error = final.get("integrity_error")
        if final_integrity_error is not None and (
                not isinstance(final_integrity_error, str)
                or not final_integrity_error
                or not integrity_errors):
            raise ValueError("final integrity error is not reflected in run integrity errors")
        timed_out = final.get("timed_out", False)
        if type(timed_out) is not bool:
            raise ValueError("final timeout marker is invalid")
        if integrity_errors:
            expected_status = "BLOCKED"
        elif final["skipped"] or timed_out or final_exit != 0 or acceptance_errors:
            expected_status = "FAIL"
        else:
            expected_status = "HARNESS_PASS"
        if run["status"] != expected_status:
            raise ValueError("run status is inconsistent with final result and integrity errors")

        if artifacts_fd is not None:
            current = os.stat(artifacts, follow_symlinks=False)
            pinned = os.fstat(artifacts_fd)
            if (not stat.S_ISDIR(current.st_mode)
                    or (current.st_dev, current.st_ino) != (pinned.st_dev, pinned.st_ino)):
                raise ValueError("artifacts directory identity changed during evidence verification")

        print(f"Evidence integrity verified ({len(expected)} files).")
        print("Evidence manifest SHA-256: " + manifest_digest)
        if args.expected_manifest_sha256 is None:
            print("No external digest supplied; verification checks internal consistency only.")
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print("Evidence verification failed: " + str(error), file=sys.stderr)
        return 1
    finally:
        if artifacts_fd is not None:
            os.close(artifacts_fd)



def run_acceptance_tests(args: argparse.Namespace) -> int:
    """Run acceptance tests with result handling protected during execution."""
    try:
        workspace = args.workspace.expanduser().resolve(strict=True)
        if not workspace.is_dir():
            raise ValueError("workspace must be a directory")
        import unittest
        import unittest.runner

        # Capture trusted entry points before importing candidate-controlled modules.
        discover_tests = unittest.defaultTestLoader.discover
        text_test_runner = unittest.TextTestRunner
        text_result_class = unittest.runner.TextTestResult
        test_result_class = unittest.TestResult
        test_loader_class = unittest.TestLoader
        default_test_loader = unittest.defaultTestLoader
        def method_identity(method):
            # Bound-method objects are recreated on attribute access; compare
            # their stable owner/function pair instead of object identity.
            return (
                getattr(method, "__self__", None),
                getattr(method, "__func__", method),
            )

        trusted_test_loader_setting_names = (
            "testMethodPrefix",
            "sortTestMethodsUsing",
            "suiteClass",
            "testNamePatterns",
        )

        def snapshot_setting(value):
            if isinstance(value, list):
                return ("list", tuple(value))
            if isinstance(value, (str, int, float, bool, type(None))):
                return ("value", value)
            return ("identity", value)

        def current_test_loader_settings():
            settings = {
                "TestLoader": unittest.TestLoader,
                "defaultTestLoader": unittest.defaultTestLoader,
            }
            for name in trusted_test_loader_setting_names:
                settings["TestLoader." + name] = snapshot_setting(
                    getattr(test_loader_class, name, None)
                )
                settings["defaultTestLoader." + name] = snapshot_setting(
                    getattr(default_test_loader, name, None)
                )
            return settings

        trusted_test_loader_settings = current_test_loader_settings()

        trusted_test_loader_method_names = (
            "loadTestsFromTestCase",
            "loadTestsFromModule",
            "loadTestsFromName",
            "loadTestsFromNames",
            "getTestCaseNames",
            "discover",
            "_find_tests",
            "_find_test_path",
            "_get_name_from_path",
            "_match_path",
        )
        trusted_test_loader_methods = {
            name: method_identity(getattr(test_loader_class, name, None))
            for name in trusted_test_loader_method_names
        }
        trusted_test_loader_instance_methods = {
            name: method_identity(getattr(default_test_loader, name, None))
            for name in trusted_test_loader_method_names
        }
        trusted_unittest_methods = {
            "TestCase.run": unittest.TestCase.run,
            "TestCase.__call__": unittest.TestCase.__call__,
            "TestSuite.run": unittest.TestSuite.run,
            "TestResult.addSuccess": test_result_class.addSuccess,
            "TestResult.addFailure": test_result_class.addFailure,
            "TestResult.addError": test_result_class.addError,
            "TestResult.addSkip": test_result_class.addSkip,
            "TestResult.addExpectedFailure": test_result_class.addExpectedFailure,
            "TestResult.addUnexpectedSuccess": test_result_class.addUnexpectedSuccess,
            "TestResult.wasSuccessful": test_result_class.wasSuccessful,
            "TextTestRunner": text_test_runner,
            "TextTestRunner.__init__": text_test_runner.__init__,
            "TextTestRunner._makeResult": text_test_runner._makeResult,
            "TextTestRunner.run": text_test_runner.run,
            "TextTestResult.__init__": text_result_class.__init__,
            "TextTestResult.addSuccess": text_result_class.addSuccess,
            "TextTestResult.addFailure": text_result_class.addFailure,
            "TextTestResult.addError": text_result_class.addError,
            "TextTestResult.addSkip": text_result_class.addSkip,
            "TextTestResult.addExpectedFailure": text_result_class.addExpectedFailure,
            "TextTestResult.addUnexpectedSuccess": text_result_class.addUnexpectedSuccess,
            "TextTestResult._write_status": getattr(text_result_class, "_write_status", None),
            "TextTestResult.getDescription": text_result_class.getDescription,
            "TextTestResult.printErrors": text_result_class.printErrors,
            "TextTestResult.printErrorList": text_result_class.printErrorList,
        }

        def current_test_loader_methods():
            current = {
                "TestLoader": unittest.TestLoader,
                "defaultTestLoader": unittest.defaultTestLoader,
            }
            current.update({
                name: method_identity(getattr(test_loader_class, name, None))
                for name in trusted_test_loader_method_names
            })
            current.update({
                "defaultTestLoader." + name: method_identity(getattr(default_test_loader, name, None))
                for name in trusted_test_loader_method_names
            })
            return current

        trusted_test_loader_state = {
            "TestLoader": test_loader_class,
            "defaultTestLoader": default_test_loader,
            **trusted_test_loader_methods,
            **{
                "defaultTestLoader." + name: method
                for name, method in trusted_test_loader_instance_methods.items()
            },
        }

        def current_unittest_methods():
            return {
                "TestCase.run": unittest.TestCase.run,
                "TestCase.__call__": unittest.TestCase.__call__,
                "TestSuite.run": unittest.TestSuite.run,
                "TestResult.addSuccess": test_result_class.addSuccess,
                "TestResult.addFailure": test_result_class.addFailure,
                "TestResult.addError": test_result_class.addError,
                "TestResult.addSkip": test_result_class.addSkip,
                "TestResult.addExpectedFailure": test_result_class.addExpectedFailure,
                "TestResult.addUnexpectedSuccess": test_result_class.addUnexpectedSuccess,
                "TestResult.wasSuccessful": test_result_class.wasSuccessful,
                "TextTestRunner": unittest.TextTestRunner,
                "TextTestRunner.__init__": getattr(unittest.TextTestRunner, "__init__", None),
                "TextTestRunner._makeResult": getattr(unittest.TextTestRunner, "_makeResult", None),
                "TextTestRunner.run": getattr(unittest.TextTestRunner, "run", None),
                "TextTestResult.__init__": getattr(text_result_class, "__init__", None),
                "TextTestResult.addSuccess": text_result_class.addSuccess,
                "TextTestResult.addFailure": text_result_class.addFailure,
                "TextTestResult.addError": text_result_class.addError,
                "TextTestResult.addSkip": text_result_class.addSkip,
                "TextTestResult.addExpectedFailure": text_result_class.addExpectedFailure,
                "TextTestResult.addUnexpectedSuccess": text_result_class.addUnexpectedSuccess,
                "TextTestResult._write_status": getattr(text_result_class, "_write_status", None),
                "TextTestResult.getDescription": text_result_class.getDescription,
                "TextTestResult.printErrors": text_result_class.printErrors,
                "TextTestResult.printErrorList": text_result_class.printErrorList,
            }

        trusted_result_methods = {
            "startTest": test_result_class.startTest,
            "stopTest": test_result_class.stopTest,
            "addSuccess": test_result_class.addSuccess,
            "addFailure": test_result_class.addFailure,
            "addError": test_result_class.addError,
            "addSkip": test_result_class.addSkip,
            "addExpectedFailure": test_result_class.addExpectedFailure,
            "addUnexpectedSuccess": test_result_class.addUnexpectedSuccess,
            "wasSuccessful": test_result_class.wasSuccessful,
            "addSubTest": test_result_class.addSubTest,
        }
        trusted_write_status = getattr(text_result_class, "_write_status", None)
        trusted_get_description = text_result_class.getDescription
        trusted_print_errors = text_result_class.printErrors
        trusted_print_error_list = text_result_class.printErrorList

        def write_status(result, test, status):
            if trusted_write_status is not None:
                trusted_write_status(result, test, status)
            else:
                result.stream.writeln(status)
                result.stream.flush()

        source = workspace / "src"
        if source.is_dir():
            sys.path.insert(0, str(source))
        suite = discover_tests(
            str(workspace / "acceptance_tests"),
            pattern="test*.py",
        )
        mutated = [
            name for name, trusted in trusted_unittest_methods.items()
            if current_unittest_methods()[name] is not trusted
        ]
        mutated_loader = [
            name for name, trusted in trusted_test_loader_state.items()
            if current_test_loader_methods()[name] != trusted
        ]
        mutated.extend(
            name if name.startswith("defaultTestLoader.") else "TestLoader." + name
            for name in mutated_loader
        )
        current_loader_settings = current_test_loader_settings()
        mutated.extend(
            name for name, trusted in trusted_test_loader_settings.items()
            if current_loader_settings[name] != trusted
        )
        if mutated:
            print(
                "ACCEPTANCE_EXECUTION_ABORTED: unittest internals modified during discovery: "
                + ", ".join(mutated),
                file=sys.stderr,
            )
            return 86

        class GuardedTextTestResult(text_result_class):
            """Keep result recording on captured methods and detect live tampering."""

            def __init__(self, *result_args, **result_kwargs):
                trusted_unittest_methods["TextTestResult.__init__"](
                    self, *result_args, **result_kwargs
                )
                self.integrity_errors = []

            def _check_integrity(self, test=None):
                changed = [
                    name for name, trusted in trusted_unittest_methods.items()
                    if current_unittest_methods()[name] is not trusted
                ]
                changed.extend(
                    "TestLoader." + name
                    for name, trusted in trusted_test_loader_state.items()
                    if current_test_loader_methods()[name] != trusted
                    and not name.startswith("defaultTestLoader.")
                )
                changed.extend(
                    name for name, trusted in trusted_test_loader_state.items()
                    if name.startswith("defaultTestLoader.")
                    and current_test_loader_methods()[name] != trusted
                )
                current_loader_settings = current_test_loader_settings()
                changed.extend(
                    name for name, trusted in trusted_test_loader_settings.items()
                    if current_loader_settings[name] != trusted
                )
                if changed and not self.integrity_errors:
                    self.integrity_errors.extend(changed)
                    self.shouldStop = True
                return not changed

            def startTest(self, test):
                if not self._check_integrity(test):
                    return
                trusted_result_methods["startTest"](self, test)
                if self.showAll:
                    self.stream.write(trusted_get_description(self, test))
                    self.stream.write(" ... ")
                    self.stream.flush()
                    if hasattr(self, "_newline"):
                        self._newline = False
                elif self.dots:
                    self.stream.write(".")
                    self.stream.flush()

            def stopTest(self, test):
                trusted_result_methods["stopTest"](self, test)
                self._check_integrity(test)

            def addSuccess(self, test):
                if not self._check_integrity(test):
                    return
                trusted_result_methods["addSuccess"](self, test)
                write_status(self, test, "ok")

            def addFailure(self, test, err):
                if not self._check_integrity(test):
                    return
                trusted_result_methods["addFailure"](self, test, err)
                write_status(self, test, "FAIL")

            def addError(self, test, err):
                if not self._check_integrity(test):
                    return
                trusted_result_methods["addError"](self, test, err)
                write_status(self, test, "ERROR")

            def addSkip(self, test, reason):
                if not self._check_integrity(test):
                    return
                trusted_result_methods["addSkip"](self, test, reason)
                write_status(self, test, "skipped {0!r}".format(reason))

            def addExpectedFailure(self, test, err):
                if not self._check_integrity(test):
                    return
                trusted_result_methods["addExpectedFailure"](self, test, err)
                self.stream.writeln("expected failure")
                self.stream.flush()

            def addUnexpectedSuccess(self, test):
                if not self._check_integrity(test):
                    return
                trusted_result_methods["addUnexpectedSuccess"](self, test)
                self.stream.writeln("unexpected success")
                self.stream.flush()

            def addSubTest(self, test, subtest, err):
                if not self._check_integrity(test):
                    return
                if err is not None and self.showAll:
                    status = "FAIL" if issubclass(err[0], subtest.failureException) else "ERROR"
                    write_status(self, subtest, status)
                elif err is not None and self.dots:
                    self.stream.write("F" if issubclass(err[0], subtest.failureException) else "E")
                    self.stream.flush()
                trusted_result_methods["addSubTest"](self, test, subtest, err)

            def wasSuccessful(self):
                self._check_integrity()
                return (
                    not self.integrity_errors
                    and trusted_result_methods["wasSuccessful"](self)
                )

            def printErrors(self):
                trusted_print_errors(self)

            def printErrorList(self, flavour, errors):
                trusted_print_error_list(self, flavour, errors)

        result = text_test_runner(
            verbosity=2,
            resultclass=GuardedTextTestResult,
        ).run(suite)
        if result.integrity_errors:
            print(
                "ACCEPTANCE_EXECUTION_ABORTED: unittest internals modified during execution: "
                + ", ".join(result.integrity_errors),
                file=sys.stderr,
            )
            return 86
        # A final check catches modifications made after the last result callback.
        mutated_after_run = [
            name for name, trusted in trusted_unittest_methods.items()
            if current_unittest_methods()[name] is not trusted
        ]
        mutated_after_run.extend(
            "TestLoader." + name
            for name, trusted in trusted_test_loader_state.items()
            if current_test_loader_methods()[name] != trusted
            and not name.startswith("defaultTestLoader.")
        )
        mutated_after_run.extend(
            name for name, trusted in trusted_test_loader_state.items()
            if name.startswith("defaultTestLoader.")
            and current_test_loader_methods()[name] != trusted
        )
        current_loader_settings = current_test_loader_settings()
        mutated_after_run.extend(
            name for name, trusted in trusted_test_loader_settings.items()
            if current_loader_settings[name] != trusted
        )
        if mutated_after_run:
            print(
                "ACCEPTANCE_EXECUTION_ABORTED: unittest internals modified during execution: "
                + ", ".join(mutated_after_run),
                file=sys.stderr,
            )
            return 86
        if result.testsRun == 0:
            print("ACCEPTANCE_EXECUTION_ABORTED: no tests were discovered", file=sys.stderr)
            return 86
        return 0 if result.wasSuccessful() else 1
    except BaseException as error:
        # Candidate modules are imported during discovery. In particular,
        # SystemExit(0) during import must never escape as a successful process.
        import traceback
        print(
            "ACCEPTANCE_EXECUTION_ABORTED: "
            + type(error).__name__ + ": " + str(error),
            file=sys.stderr,
        )
        traceback.print_exc()
        return 86


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    prep = commands.add_parser("prepare")
    finish = commands.add_parser("finalize")
    for item in (prep, finish):
        item.add_argument("--config", type=Path, required=True)
        item.add_argument("--workspace", type=Path, required=True)
        item.add_argument("--artifacts", type=Path, required=True)
    prep.add_argument("--agent", required=True)
    prep.add_argument("--model", required=True)
    prep.add_argument("--plan-file", type=Path, required=True)
    prep.set_defaults(func=prepare)
    finish.set_defaults(func=finalize)
    test_run = commands.add_parser("run-tests")
    test_run.add_argument("--workspace", type=Path, required=True)
    test_run.set_defaults(func=run_acceptance_tests)
    check = commands.add_parser("verify-evidence")
    check.add_argument("--artifacts", type=Path, required=True)
    check.add_argument("--expected-manifest-sha256", help="Digest stored independently of the artifacts directory")
    check.set_defaults(func=verify)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
