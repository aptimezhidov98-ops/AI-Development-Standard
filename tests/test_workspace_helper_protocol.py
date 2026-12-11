"""Strict JSON protocol tests for the privileged workspace helper."""

import json
import unittest

from scripts import workspace_helper_protocol as protocol


class WorkspaceHelperProtocolTests(unittest.TestCase):
    def prepare_request(self):
        return {
            "protocol_version": 1,
            "operation": "prepare",
            "run_id": "run-2026.12_test-1",
            "workspace_image_bytes": 64 * 1024 * 1024,
            "workspace_inode_limit": 1024,
        }

    def inspect_request(self):
        return {
            "protocol_version": 1,
            "operation": "inspect",
            "run_id": "run-2026.12_test-1",
        }

    def encode(self, value):
        return json.dumps(value, separators=(",", ":")).encode("utf-8")

    def test_parse_accepts_valid_prepare_request(self):
        request = self.prepare_request()
        self.assertEqual(protocol.parse_request(self.encode(request)), request)

    def test_parse_accepts_valid_inspect_request(self):
        request = self.inspect_request()
        self.assertEqual(protocol.parse_request(self.encode(request)), request)

    def test_parse_accepts_valid_finalizer_intent_request(self):
        request = {
            "protocol_version": 1,
            "operation": "finalizer_intent",
            "run_id": "run-1",
            "launcher_pid": 1234,
        }
        self.assertEqual(protocol.parse_request(json.dumps(request).encode()), request)

    def test_validate_request_accepts_only_supported_exact_shapes(self):
        self.assertEqual(protocol.validate_request(self.prepare_request()), self.prepare_request())
        self.assertEqual(protocol.validate_request(self.inspect_request()), self.inspect_request())

    def test_parse_rejects_non_bytes_payload(self):
        with self.assertRaises((TypeError, ValueError)):
            protocol.parse_request("{}".encode("utf-8").decode("utf-8"))

    def test_parse_rejects_payload_larger_than_eight_kibibytes(self):
        payload = b" " * (protocol.MAX_REQUEST_BYTES + 1)
        with self.assertRaises(ValueError):
            protocol.parse_request(payload)

    def test_parse_rejects_invalid_utf8(self):
        with self.assertRaises(ValueError):
            protocol.parse_request(b'{"protocol_version":1,"operation":"inspect","run_id":"x"}\xff')

    def test_parse_rejects_malformed_json(self):
        with self.assertRaises(ValueError):
            protocol.parse_request(b'{"protocol_version":')

    def test_parse_rejects_duplicate_json_keys(self):
        payload = (
            b'{"protocol_version":1,"operation":"inspect",'
            b'"run_id":"safe","run_id":"attacker"}'
        )
        with self.assertRaises(ValueError):
            protocol.parse_request(payload)

    def test_parse_rejects_trailing_json_document(self):
        payload = self.encode(self.inspect_request()) + b'{}'
        with self.assertRaises(ValueError):
            protocol.parse_request(payload)

    def test_validate_request_rejects_non_object(self):
        for value in (None, [], (), "inspect", 1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                protocol.validate_request(value)

    def test_validate_request_rejects_unknown_or_missing_fields(self):
        unknown = self.inspect_request()
        unknown["command"] = "id"
        missing = self.prepare_request()
        del missing["workspace_inode_limit"]
        for value in (unknown, missing):
            with self.subTest(value=value), self.assertRaises(ValueError):
                protocol.validate_request(value)

    def test_parse_accepts_valid_finalize_request(self):
        request = {
            "protocol_version": 1,
            "operation": "finalize",
            "run_id": "run-1",
            "launcher_pid": 1234,
        }
        self.assertEqual(protocol.parse_request(json.dumps(request).encode()), request)

    def test_finalizer_intent_rejects_invalid_launcher_pid(self):
        base = {
            "protocol_version": 1,
            "operation": "finalizer_intent",
            "run_id": "run-1",
            "launcher_pid": 1234,
        }
        for pid in (True, 1, 0, "1234", None):
            request = dict(base, launcher_pid=pid)
            with self.subTest(pid=pid), self.assertRaises(ValueError):
                protocol.validate_request(request)

    def test_finalize_rejects_invalid_launcher_pid(self):
        base = {
            "protocol_version": 1,
            "operation": "finalize",
            "run_id": "run-1",
            "launcher_pid": 1234,
        }
        for pid in (True, 1, 0, "1234", None):
            with self.subTest(pid=pid), self.assertRaises(ValueError):
                protocol.validate_request(dict(base, launcher_pid=pid))

    def test_validate_request_rejects_unsupported_protocol_and_operation(self):
        bad_version = self.inspect_request()
        bad_version["protocol_version"] = 2
        bad_operation = self.inspect_request()
        bad_operation["operation"] = "cleanup"
        for value in (bad_version, bad_operation):
            with self.subTest(value=value), self.assertRaises(ValueError):
                protocol.validate_request(value)

    def test_validate_request_rejects_boolean_protocol_version(self):
        request = self.inspect_request()
        request["protocol_version"] = True
        with self.assertRaises(ValueError):
            protocol.validate_request(request)

    def test_validate_request_rejects_invalid_run_ids(self):
        for run_id in ("", "../escape", "/absolute", "a/b", "a b", ".hidden", "-leading", "x" * 81):
            request = self.inspect_request()
            request["run_id"] = run_id
            with self.subTest(run_id=run_id), self.assertRaises(ValueError):
                protocol.validate_request(request)

    def test_validate_request_rejects_boolean_and_non_integer_limits(self):
        for field, value in (
            ("workspace_image_bytes", True),
            ("workspace_inode_limit", False),
            ("workspace_image_bytes", 64.0 * 1024 * 1024),
            ("workspace_inode_limit", "1024"),
        ):
            request = self.prepare_request()
            request[field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                protocol.validate_request(request)

    def test_validate_request_rejects_image_size_outside_supported_range(self):
        for value in (16 * 1024 * 1024 - 1, 16 * 1024 * 1024 * 1024 + 1):
            request = self.prepare_request()
            request["workspace_image_bytes"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                protocol.validate_request(request)

    def test_validate_request_rejects_inode_limit_outside_supported_range(self):
        for value in (127, 1_000_001):
            request = self.prepare_request()
            request["workspace_inode_limit"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                protocol.validate_request(request)

    def test_validate_request_rejects_one_sided_limit_configuration(self):
        request = self.prepare_request()
        del request["workspace_inode_limit"]
        with self.assertRaises(ValueError):
            protocol.validate_request(request)


if __name__ == "__main__":
    unittest.main()
