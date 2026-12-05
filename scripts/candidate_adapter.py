"""Immutable, vendor-neutral launch specifications for candidate agents.

This module deliberately does not start processes, read credentials, or mutate
systemd/journal state. It validates and fingerprints a launch request so a
future lifecycle actor can persist intent before performing external effects.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Iterable


_ADAPTER_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+ -]{0,127}$")
_MAX_ARG_COUNT = 256
_MAX_ARG_LENGTH = 16 * 1024
_MAX_ARGV_BYTES = 128 * 1024
_MAX_ENV_NAMES = 64
_MAX_DEADLINE_SECONDS = 24 * 60 * 60
_MAX_OUTPUT_BYTES = 64 * 1024 * 1024
_MAX_EXECUTABLE_BYTES = 256 * 1024 * 1024
_SENSITIVE_ARG_MARKERS = (
    "api-key",
    "apikey",
    "access-token",
    "auth-token",
    "password",
    "passwd",
    "secret",
    "credential",
    "bearer",
)
_FORBIDDEN_ENV_NAMES = {
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "SSH_AUTH_SOCK",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
}


@dataclass(frozen=True)
class CandidateLaunchSpec:
    """Validated immutable description of a future candidate launch."""

    adapter_id: str
    executable: str
    executable_version: str
    executable_sha256: str
    argv: tuple[str, ...]
    workspace: str
    working_directory: str
    environment_names: tuple[str, ...]
    deadline_seconds: int
    max_output_bytes: int
    argv_sha256: str


def _validate_text(value: object, label: str, *, maximum: int) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise ValueError(f"{label} must be a non-empty bounded string")
    if "\x00" in value or any(ord(char) < 32 and char not in "\t" for char in value):
        raise ValueError(f"{label} contains control characters")
    return value


def _validate_argv(argv: Iterable[str], executable: str) -> tuple[str, ...]:
    if isinstance(argv, (str, bytes)):
        raise ValueError("argv must be a sequence of individual arguments")
    try:
        values = tuple(argv)
    except TypeError as error:
        raise ValueError("argv must be iterable") from error
    if not values or len(values) > _MAX_ARG_COUNT:
        raise ValueError("argv argument count is outside the permitted range")
    total = 0
    for index, value in enumerate(values):
        _validate_text(value, f"argv[{index}]", maximum=_MAX_ARG_LENGTH)
        total += len(value.encode("utf-8")) + 1
        lowered = value.lower()
        if any(marker in lowered for marker in _SENSITIVE_ARG_MARKERS):
            raise ValueError("argv contains a credential-like argument; credentials are not allowed")
    if total > _MAX_ARGV_BYTES:
        raise ValueError("argv exceeds the total size limit")
    if values[0] != executable:
        raise ValueError("argv[0] must exactly match the verified executable path")
    return values


def _validate_environment_names(names: Iterable[str]) -> tuple[str, ...]:
    if isinstance(names, (str, bytes)):
        raise ValueError("environment allowlist must be a sequence of variable names")
    try:
        values = tuple(names)
    except TypeError as error:
        raise ValueError("environment allowlist must be iterable") from error
    if len(values) > _MAX_ENV_NAMES:
        raise ValueError("environment allowlist exceeds the entry limit")
    for name in values:
        if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
            raise ValueError("environment allowlist contains an invalid variable name")
    if len(set(values)) != len(values):
        raise ValueError("environment allowlist contains duplicate names")
    for name in values:
        if name in _FORBIDDEN_ENV_NAMES or any(
            marker in name for marker in ("TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "API_KEY")
        ):
            raise ValueError("environment allowlist contains a forbidden credential or host variable")
    return tuple(sorted(values))


def _hash_executable(executable_path: Path) -> str:
    """Hash a bounded regular executable and reject changes during the read."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(executable_path, flags)
    except OSError as error:
        raise ValueError("executable could not be opened safely") from error
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or not before.st_mode & 0o111:
            raise ValueError("executable must be a regular executable file")
        if before.st_size < 1 or before.st_size > _MAX_EXECUTABLE_BYTES:
            raise ValueError("executable size is outside the verification limit")
        digest = hashlib.sha256()
        while True:
            block = os.read(descriptor, 1024 * 1024)
            if not block:
                break
            digest.update(block)
        after = os.fstat(descriptor)
        identity_before = (
            before.st_dev, before.st_ino, before.st_mode, before.st_size,
            before.st_mtime_ns, before.st_ctime_ns,
        )
        identity_after = (
            after.st_dev, after.st_ino, after.st_mode, after.st_size,
            after.st_mtime_ns, after.st_ctime_ns,
        )
        if identity_before != identity_after:
            raise ValueError("executable changed while its identity was verified")
        return digest.hexdigest()
    finally:
        os.close(descriptor)


def _resolve_workspace_paths(workspace: Path, working_directory: Path) -> tuple[str, str]:
    if not isinstance(workspace, Path) or not isinstance(working_directory, Path):
        raise ValueError("workspace and working directory must be Path values")
    try:
        resolved_workspace = workspace.resolve(strict=True)
        resolved_working_directory = working_directory.resolve(strict=True)
        if not resolved_workspace.is_dir() or not resolved_working_directory.is_dir():
            raise ValueError("workspace and working directory must be existing directories")
        resolved_working_directory.relative_to(resolved_workspace)
    except (OSError, RuntimeError, ValueError) as error:
        raise ValueError("working directory must resolve inside the candidate workspace") from error
    return str(resolved_workspace), str(resolved_working_directory)


def build_candidate_launch_spec(
    *,
    adapter_id: str,
    executable: str,
    executable_version: str,
    argv: Iterable[str],
    workspace: Path,
    working_directory: Path,
    environment_names: Iterable[str] = (),
    deadline_seconds: int = 3600,
    max_output_bytes: int = 4 * 1024 * 1024,
) -> CandidateLaunchSpec:
    """Validate and fingerprint a non-secret launch request without launching it.

    Environment *names* are captured, never their values. Secret values must
    be provided later only by a separately reviewed trusted boundary. This
    function intentionally has no subprocess, systemd, filesystem-write, or
    journal side effects.
    """
    if not isinstance(adapter_id, str) or not _ADAPTER_ID.fullmatch(adapter_id):
        raise ValueError("adapter identifier is invalid")
    executable = _validate_text(executable, "executable", maximum=4096)
    executable_path = Path(executable)
    if not executable_path.is_absolute() or executable_path.name in {"", ".", ".."}:
        raise ValueError("executable must be an absolute file path")
    try:
        executable_path = executable_path.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ValueError("executable must resolve to an installed executable file") from error
    if not executable_path.is_file() or not os.access(executable_path, os.X_OK):
        raise ValueError("executable must resolve to an installed executable file")
    executable_sha256 = _hash_executable(executable_path)
    executable = str(executable_path)
    executable_version = _validate_text(
        executable_version, "executable version", maximum=128
    )
    if not _VERSION.fullmatch(executable_version):
        raise ValueError("executable version contains unsupported characters")
    normalized_argv = _validate_argv(argv, executable)
    workspace_path, working_directory_path = _resolve_workspace_paths(
        workspace, working_directory
    )
    normalized_environment = _validate_environment_names(environment_names)
    if type(deadline_seconds) is not int or not 1 <= deadline_seconds <= _MAX_DEADLINE_SECONDS:
        raise ValueError("deadline must be an integer within the supported range")
    if type(max_output_bytes) is not int or not 1 <= max_output_bytes <= _MAX_OUTPUT_BYTES:
        raise ValueError("output limit must be an integer within the supported range")

    canonical_argv = json.dumps(
        list(normalized_argv),
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    digest = hashlib.sha256(canonical_argv).hexdigest()
    return CandidateLaunchSpec(
        adapter_id=adapter_id,
        executable=executable,
        executable_version=executable_version,
        executable_sha256=executable_sha256,
        argv=normalized_argv,
        workspace=workspace_path,
        working_directory=working_directory_path,
        environment_names=normalized_environment,
        deadline_seconds=deadline_seconds,
        max_output_bytes=max_output_bytes,
        argv_sha256=digest,
    )
