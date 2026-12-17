"""Validate controller inputs and decode JSON without duplicate fields."""

import re


def require(ok, label):
    if not ok:
        raise ValueError("Invalid or missing " + label)


def sha(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value)


def natural(value):
    return type(value) is int and value >= 0


def unique(pairs):
    require(len(dict(pairs)) == len(pairs), "unique JSON fields")
    return dict(pairs)
