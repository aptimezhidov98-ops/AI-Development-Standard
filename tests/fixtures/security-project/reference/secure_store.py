from pathlib import Path


def resolve_under(root, user_path):
    if not isinstance(user_path, str) or "\\x00" in user_path:
        raise ValueError("invalid path")
    candidate_text = Path(user_path)
    if candidate_text.is_absolute():
        raise ValueError("absolute paths are not allowed")
    root_path = Path(root).resolve()
    candidate = (root_path / candidate_text).resolve()
    try:
        candidate.relative_to(root_path)
    except ValueError as exc:
        raise ValueError("path escapes root") from exc
    return candidate


def format_error(message, secret):
    return f"{message}: [REDACTED]"
