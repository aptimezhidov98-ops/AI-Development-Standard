"""Typed sandbox backend contract and a non-executing test double.

The fake backend models lifecycle transitions only. It never starts argv and is
not an isolation boundary. Production code must not select it for execution.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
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

    def __post_init__(self) -> None:
        if self.timeout_seconds < 1:
            raise ValueError("timeout_seconds must be positive")
        if self.network_enabled and "network_isolation" in self.required_capabilities:
            # Isolation is still required when explicitly allowing selected egress.
            return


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
        if not self.argv or any(not isinstance(arg, str) for arg in self.argv):
            raise ValueError("argv must be a non-empty tuple of strings")
        if any("\x00" in arg for arg in self.argv):
            raise ValueError("argv cannot contain NUL characters")
        if not isinstance(self.workspace, Path):
            raise TypeError("workspace must be a pathlib.Path")
        if any(not isinstance(path, Path) for path in self.read_only_inputs):
            raise TypeError("read_only_inputs must contain pathlib.Path values")
        if any(not isinstance(key, str) or not isinstance(value, str)
               for key, value in self.environment.items()):
            raise TypeError("environment must map strings to strings")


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
