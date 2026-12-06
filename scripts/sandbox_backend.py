"""Typed sandbox backend contract and a non-executing test double.

The fake backend models lifecycle transitions only. It never starts argv and is
not an isolation boundary. Production code must not select it for execution.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Dict, Mapping, Optional, Protocol, Tuple, runtime_checkable


class SandboxBackendError(RuntimeError):
    """Base error for sandbox backend failures."""


class SandboxUnavailableError(SandboxBackendError):
    """Raised when a backend cannot satisfy the requested isolation policy."""


class InvalidLifecycleError(SandboxBackendError):
    """Raised when a handle is used in an invalid lifecycle state."""


@dataclass(frozen=True)
class SandboxPolicy:
    """Explicit minimum policy required before untrusted execution."""

    required_capabilities: Tuple[str, ...] = (
        "process_isolation",
        "filesystem_isolation",
        "network_isolation",
        "resource_limits",
    )
    network_enabled: bool = False
    timeout_seconds: int = 300
    cpu_seconds: int = 300
    memory_bytes: int = 536870912
    pids_limit: int = 64
    disk_bytes: int = 1073741824
    output_bytes: int = 1048576
    open_files_limit: int = 256

    def __post_init__(self) -> None:
        if not isinstance(self.required_capabilities, tuple) or not self.required_capabilities:
            raise ValueError("required_capabilities must be a non-empty tuple")
        if any(not isinstance(item, str) or not item for item in self.required_capabilities):
            raise ValueError("required_capabilities must contain non-empty strings")
        if len(set(self.required_capabilities)) != len(self.required_capabilities):
            raise ValueError("required_capabilities must not contain duplicates")
        limits = {
            "timeout_seconds": self.timeout_seconds,
            "cpu_seconds": self.cpu_seconds,
            "memory_bytes": self.memory_bytes,
            "pids_limit": self.pids_limit,
            "disk_bytes": self.disk_bytes,
            "output_bytes": self.output_bytes,
            "open_files_limit": self.open_files_limit,
        }
        for name, value in limits.items():
            if type(value) is not int or value < 1:
                raise ValueError(name + " must be a positive integer")
        if type(self.network_enabled) is not bool:
            raise TypeError("network_enabled must be a bool")
        # Even when selected egress is allowed, network policy enforcement is mandatory.
        if self.network_enabled and "network_isolation" not in self.required_capabilities:
            raise ValueError("network isolation capability is mandatory when network is enabled")


@dataclass(frozen=True)
class BackendCapabilities:
    backend_id: str
    backend_version: str
    platform: str
    supported: bool
    isolation_enforced: bool
    capabilities: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ExecutionRequest:
    """Validated execution intent; argv is data, never a shell command."""

    argv: Tuple[str, ...]
    workspace: Path
    read_only_inputs: Tuple[Path, ...] = ()
    environment: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.argv, tuple) or not self.argv or any(
            not isinstance(arg, str) or not arg for arg in self.argv
        ):
            raise ValueError("argv must be a non-empty tuple of non-empty strings")
        if any("\x00" in arg for arg in self.argv):
            raise ValueError("argv cannot contain NUL characters")
        if not isinstance(self.workspace, Path):
            raise TypeError("workspace must be a pathlib.Path")
        if any(not isinstance(path, Path) for path in self.read_only_inputs):
            raise TypeError("read_only_inputs must contain pathlib.Path values")
        if any(
            not isinstance(key, str) or not key or "=" in key or "\x00" in key
            or not isinstance(value, str) or "\x00" in value
            for key, value in self.environment.items()
        ):
            raise TypeError("environment must map valid strings to strings")
        object.__setattr__(self, "environment", MappingProxyType(dict(self.environment)))


@dataclass(frozen=True)
class ExecutionHandle:
    handle_id: str
    backend_id: str


@dataclass(frozen=True)
class ExecutionResult:
    backend_id: str
    exit_code: Optional[int]
    timed_out: bool = False
    termination_reason: Optional[str] = None
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class TerminationResult:
    terminated: bool
    reason: str


@dataclass(frozen=True)
class ArtifactManifest:
    files: Tuple[str, ...] = ()


@runtime_checkable
class SandboxBackend(Protocol):
    """Backend lifecycle contract. Implementations must enforce policy pre-start."""

    def probe(self, policy: SandboxPolicy) -> BackendCapabilities: ...
    def prepare(self, request: ExecutionRequest, policy: SandboxPolicy) -> ExecutionHandle: ...
    def start(self, handle: ExecutionHandle) -> None: ...
    def wait(self, handle: ExecutionHandle, timeout: int) -> ExecutionResult: ...
    def terminate(self, handle: ExecutionHandle, reason: str) -> TerminationResult: ...
    def collect(self, handle: ExecutionHandle, destination: Path) -> ArtifactManifest: ...
    def cleanup(self, handle: ExecutionHandle) -> None: ...


@dataclass
class _FakeHandleState:
    prepared: bool = True
    started: bool = False
    waited: bool = False
    terminated: bool = False
    collected: bool = False
    cleaned: bool = False


class FakeSandboxBackend:
    """Deterministic lifecycle test double; never executes candidate code.

    Its capabilities deliberately state isolation_enforced=False. The fake is
    useful for orchestration tests only and must never be treated as secure.
    """

    is_test_double = True

    def __init__(self, exit_code: int = 0) -> None:
        self.exit_code = exit_code
        self.calls = []
        self._states: Dict[str, _FakeHandleState] = {}
        self._next_id = 1

    def probe(self, policy: SandboxPolicy) -> BackendCapabilities:
        self.calls.append(("probe", policy))
        return BackendCapabilities(
            backend_id="fake",
            backend_version="1",
            platform="test",
            supported=True,
            isolation_enforced=False,
            capabilities=("lifecycle_simulation",),
        )

    def prepare(self, request: ExecutionRequest, policy: SandboxPolicy) -> ExecutionHandle:
        self.calls.append(("prepare", request, policy))
        handle = ExecutionHandle("fake-{0}".format(self._next_id), "fake")
        self._next_id += 1
        self._states[handle.handle_id] = _FakeHandleState()
        return handle

    def _state(self, handle: ExecutionHandle) -> _FakeHandleState:
        if handle.backend_id != "fake" or handle.handle_id not in self._states:
            raise InvalidLifecycleError("unknown fake execution handle")
        return self._states[handle.handle_id]

    def start(self, handle: ExecutionHandle) -> None:
        state = self._state(handle)
        if state.cleaned or state.started or state.terminated:
            raise InvalidLifecycleError("handle cannot be started in its current state")
        state.started = True
        self.calls.append(("start", handle))
        # Deliberately do not execute handle/request argv.

    def wait(self, handle: ExecutionHandle, timeout: int) -> ExecutionResult:
        state = self._state(handle)
        if not state.started or state.cleaned or state.waited or state.terminated:
            raise InvalidLifecycleError("handle is not waiting for completion")
        if timeout < 1:
            raise ValueError("timeout must be positive")
        state.waited = True
        self.calls.append(("wait", handle, timeout))
        return ExecutionResult(backend_id="fake", exit_code=self.exit_code)

    def terminate(self, handle: ExecutionHandle, reason: str) -> TerminationResult:
        state = self._state(handle)
        if state.cleaned:
            raise InvalidLifecycleError("cannot terminate a cleaned handle")
        state.terminated = True
        self.calls.append(("terminate", handle, reason))
        return TerminationResult(terminated=True, reason=reason)

    def collect(self, handle: ExecutionHandle, destination: Path) -> ArtifactManifest:
        state = self._state(handle)
        if not state.waited and not state.terminated:
            raise InvalidLifecycleError("execution must stop before artifact collection")
        if state.cleaned:
            raise InvalidLifecycleError("cannot collect from a cleaned handle")
        state.collected = True
        self.calls.append(("collect", handle, destination))
        return ArtifactManifest()

    def cleanup(self, handle: ExecutionHandle) -> None:
        state = self._state(handle)
        if state.cleaned:
            return
        if state.started and not state.waited and not state.terminated:
            raise InvalidLifecycleError("cannot clean up while execution may still be active")
        state.cleaned = True
        self.calls.append(("cleanup", handle))
