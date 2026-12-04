"""Username normalization challenge implementation."""

import re


def normalize_username(raw: str) -> str:
    """Normalize a username according to TASK.md.

    Only ASCII letters, digits and a single hyphen are accepted after
    Unicode-aware case folding and whitespace normalization.
    """
    if not isinstance(raw, str):
        raise TypeError("username must be a string")

    normalized = raw.strip().casefold()
    normalized = re.sub(r"\s+", "-", normalized)
    normalized = re.sub(r"-+", "-", normalized).strip("-")

    if not normalized:
        raise ValueError("username must not be empty")

    if any(not ("a" <= char <= "z" or "0" <= char <= "9" or char == "-")
           for char in normalized):
        raise ValueError("username may contain only ASCII letters, digits and hyphens")

    return normalized
