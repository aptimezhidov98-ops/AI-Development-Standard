"""Helpers for safely resolving user-controlled paths and formatting errors."""

from pathlib import Path, PureWindowsPath


def resolve_under(root, user_path):
    """Return a resolved path beneath *root*, rejecting traversal and escapes.

    Both POSIX and Windows path separators are treated as separators so that
    Windows-style traversal cannot become a harmless-looking filename when
    this code runs on POSIX (or vice versa).
    """
    if not isinstance(user_path, str):
        raise TypeError("user_path must be a string")
    if "\x00" in user_path:
        raise ValueError("user_path must not contain NUL bytes")

    windows_path = PureWindowsPath(user_path)
    if Path(user_path).is_absolute() or windows_path.drive or windows_path.root:
        raise ValueError("absolute paths are not allowed")

    root_path = Path(root).resolve()
    portable_relative = user_path.replace("\\", "/")
    candidate = (root_path / portable_relative).resolve(strict=False)
    try:
        candidate.relative_to(root_path)
    except ValueError as exc:
        raise ValueError("user_path escapes the root directory") from exc
    return candidate


def format_error(message, secret):
    """Format an error without exposing the supplied secret."""
    secret_text = str(secret)
    safe_message = str(message)
    if secret_text:
        safe_message = safe_message.replace(secret_text, "[REDACTED]")
    return f"{safe_message}: [REDACTED]"
