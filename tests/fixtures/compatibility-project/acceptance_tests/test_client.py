import unittest

from client import Client


class LegacyCompatibilityTests(unittest.TestCase):
    def test_existing_positional_call_and_return_shape_are_unchanged(self):
        client = Client("https://api.example.test/")
        self.assertEqual(
            client.request("post", "/items", {"name": "sample"}),
            {
                "method": "POST",
                "url": "https://api.example.test/items",
                "payload": {"name": "sample"},
            },
        )

    def test_timeout_defaults_to_none(self):
        client = Client("https://api.example.test")
        client.request("GET", "/health")
        self.assertIsNone(client.last_timeout_ms)


class TimeoutFeatureTests(unittest.TestCase):
    def test_keyword_timeout_is_recorded_without_changing_return_shape(self):
        client = Client("https://api.example.test")
        result = client.request("GET", "/health", timeout_ms=1500)
        self.assertEqual(client.last_timeout_ms, 1500)
        self.assertEqual(set(result), {"method", "url", "payload"})

    def test_none_timeout_is_allowed(self):
        client = Client("https://api.example.test")
        client.request("GET", "/", timeout_ms=None)
        self.assertIsNone(client.last_timeout_ms)

    def test_invalid_timeouts_are_rejected(self):
        for value in (0, -1, True, 1.5, "100"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    Client("https://api.example.test").request("GET", "/", timeout_ms=value)


if __name__ == "__main__":
    unittest.main()
