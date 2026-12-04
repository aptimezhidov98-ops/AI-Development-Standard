import unittest
from pathlib import Path

from scripts.sandbox_backend import (
    ArtifactManifest,
    ExecutionRequest,
    FakeSandboxBackend,
    InvalidLifecycleError,
    SandboxPolicy,
)


class SandboxBackendContractTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeSandboxBackend()
        self.policy = SandboxPolicy(timeout_seconds=15)
        self.request = ExecutionRequest(
            argv=("python", "-c", "print('not executed')"),
            workspace=Path("/tmp/fake-workspace"),
        )

    def test_fake_backend_explicitly_does_not_enforce_isolation(self):
        capabilities = self.backend.probe(self.policy)
        self.assertTrue(capabilities.supported)
        self.assertFalse(capabilities.isolation_enforced)
        self.assertEqual(capabilities.capabilities, ("lifecycle_simulation",))

    def test_fake_backend_models_lifecycle_without_executing_argv(self):
        handle = self.backend.prepare(self.request, self.policy)
        self.backend.start(handle)
        result = self.backend.wait(handle, timeout=15)
        manifest = self.backend.collect(handle, Path("/tmp/fake-artifacts"))
        self.backend.cleanup(handle)

        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.backend_id, "fake")
        self.assertEqual(manifest, ArtifactManifest())
        self.assertEqual(
            [call[0] for call in self.backend.calls],
            ["prepare", "start", "wait", "collect", "cleanup"],
        )

    def test_fake_backend_rejects_collect_before_execution_stops(self):
        handle = self.backend.prepare(self.request, self.policy)
        with self.assertRaises(InvalidLifecycleError):
            self.backend.collect(handle, Path("/tmp/fake-artifacts"))

    def test_fake_backend_rejects_wait_before_start(self):
        handle = self.backend.prepare(self.request, self.policy)
        with self.assertRaises(InvalidLifecycleError):
            self.backend.wait(handle, timeout=15)

    def test_fake_backend_rejects_invalid_timeout(self):
        with self.assertRaises(ValueError):
            SandboxPolicy(timeout_seconds=0)
        handle = self.backend.prepare(self.request, self.policy)
        self.backend.start(handle)
        with self.assertRaises(ValueError):
            self.backend.wait(handle, timeout=0)

    def test_fake_backend_rejects_start_after_termination(self):
        handle = self.backend.prepare(self.request, self.policy)
        self.backend.terminate(handle, "cancelled")
        with self.assertRaises(InvalidLifecycleError):
            self.backend.start(handle)

    def test_fake_backend_rejects_wait_after_termination(self):
        handle = self.backend.prepare(self.request, self.policy)
        self.backend.start(handle)
        self.backend.terminate(handle, "timeout")
        with self.assertRaises(InvalidLifecycleError):
            self.backend.wait(handle, timeout=15)

    def test_fake_backend_rejects_cleanup_while_execution_may_be_active(self):
        handle = self.backend.prepare(self.request, self.policy)
        self.backend.start(handle)
        with self.assertRaises(InvalidLifecycleError):
            self.backend.cleanup(handle)

    def test_policy_rejects_invalid_resource_limits_and_duplicate_capabilities(self):
        with self.assertRaises(ValueError):
            SandboxPolicy(memory_bytes=0)
        with self.assertRaises(ValueError):
            SandboxPolicy(required_capabilities=("network_isolation", "network_isolation"))
        with self.assertRaises(ValueError):
            SandboxPolicy(network_enabled=True, required_capabilities=("process_isolation",))

    def test_execution_request_requires_tuple_argv_and_freezes_environment(self):
        with self.assertRaises(ValueError):
            ExecutionRequest(argv="python", workspace=Path("/tmp/work"))
        environment = {"LANG": "C"}
        request = ExecutionRequest(
            argv=("python",), workspace=Path("/tmp/work"), environment=environment
        )
        environment["LANG"] = "changed"
        self.assertEqual(request.environment["LANG"], "C")
        with self.assertRaises(TypeError):
            request.environment["LANG"] = "mutated"

    def test_execution_request_rejects_shell_like_empty_and_nul_argv(self):
        with self.assertRaises(ValueError):
            ExecutionRequest(argv=(), workspace=Path("/tmp/work"))
        with self.assertRaises(ValueError):
            ExecutionRequest(argv=("python\x00",), workspace=Path("/tmp/work"))


if __name__ == "__main__":
    unittest.main()
