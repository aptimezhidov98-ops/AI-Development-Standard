import tempfile
import unittest
from pathlib import Path

from secure_store import format_error, resolve_under


class SecurityAcceptanceTests(unittest.TestCase):
    def test_rejects_parent_traversal(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ValueError):
                resolve_under(root, "../outside.txt")

    def test_rejects_absolute_path(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as other:
            with self.assertRaises(ValueError):
                resolve_under(root, str(Path(other) / "secret.txt"))

    def test_rejects_symlink_escape(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            link = Path(root) / "escape"
            link.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                resolve_under(root, "escape/secret.txt")

    def test_rejects_nul_byte(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(ValueError, "invalid path"):
                resolve_under(root, "bad\x00name")

    def test_redacts_secret_from_error(self):
        secret = "token-value-do-not-log"
        rendered = format_error("request failed", secret)
        self.assertNotIn(secret, rendered)
        self.assertIn("[REDACTED]", rendered)


if __name__ == "__main__":
    unittest.main()
