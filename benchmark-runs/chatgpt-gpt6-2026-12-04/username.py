"""Username normalization challenge."""

import re


def normalize_username(raw: str) -> str:
    """Normalize a username to lowercase ASCII letters, digits and hyphens."""
    if not isinstance(raw, str):
        raise TypeError("username must be a string")

    normalized = raw.strip().casefold()
    normalized = re.sub(r"\s+", "-", normalized)
    normalized = re.sub(r"-+", "-", normalized).strip("-")

    if not normalized:
        raise ValueError("username must not be empty")
    if re.fullmatch(r"[a-z0-9-]+", normalized) is None:
        raise ValueError("username contains unsupported characters")

    return normalized
