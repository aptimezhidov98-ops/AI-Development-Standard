"""Tiny sample application used by installer integration tests."""

def answer() -> int:
    return 42


def safe_divide(numerator: float, denominator: float) -> float:
    """Return numerator divided by denominator.

    Raises the standard ZeroDivisionError when denominator is zero.
    """
    return numerator / denominator
