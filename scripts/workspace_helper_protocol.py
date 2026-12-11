"""Strict, side-effect-free request validation for the privileged workspace helper."""

from __future__ import annotations

import json
import re


MAX_REQUEST_BYTES = 8 * 1024
PROTOCOL_VERSION = 1

MIN_WORKSPACE_IMAGE_BYTES = 16 * 1024 * 1024
MAX_WORKSPACE_IMAGE_BYTES = 16 * 1024 * 1024 * 1024
MIN_WORKSPACE_INODE_LIMIT = 128
MAX_WORKSPACE_INODE_LIMIT = 1_000_000

_RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_non_finite_number(value: str):
    raise ValueError("non-finite JSON numbers are not supported")


def parse_request(payload: bytes) -> dict:
    """Decode exactly one bounded UTF-8 JSON request and validate its schema."""
    if type(payload) is not bytes:
        raise TypeError("request payload must be bytes")
    if len(payload) > MAX_REQUEST_BYTES:
        raise ValueError("request payload exceeds the 8 KiB limit")

    try:
        decoded = payload.decode("utf-8", errors="strict")
        value = json.loads(
            decoded,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite_number,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError("request payload is not valid UTF-8 JSON") from error

    return validate_request(value)


def validate_request(value: object) -> dict:
    """Validate a decoded request and return a shallow copy of its exact schema."""
    if type(value) is not dict:
        raise ValueError("request must be a JSON object")

    if type(value.get("protocol_version")) is not int or value["protocol_version"] != PROTOCOL_VERSION:
        raise ValueError("unsupported protocol version")

    operation = value.get("operation")
    if type(operation) is not str or operation not in {"prepare", "inspect", "finalizer_intent", "finalize"}:
        raise ValueError("unsupported operation")

    expected_fields = (
        {"protocol_version", "operation", "run_id"}
        if operation == "inspect"
        else {"protocol_version", "operation", "run_id", "launcher_pid"}
        if operation in {"finalizer_intent", "finalize"}
        else {
            "protocol_version",
            "operation",
            "run_id",
            "workspace_image_bytes",
            "workspace_inode_limit",
        }
    )
    if set(value) != expected_fields:
        raise ValueError("request fields do not match the operation schema")

    run_id = value["run_id"]
    if type(run_id) is not str or _RUN_ID_PATTERN.fullmatch(run_id) is None:
        raise ValueError("invalid run_id")

    if operation in {"finalizer_intent", "finalize"}:
        launcher_pid = value["launcher_pid"]
        if type(launcher_pid) is not int or launcher_pid <= 1:
            raise ValueError("invalid finalizer launcher PID")

    if operation == "prepare":
        image_bytes = value["workspace_image_bytes"]
        inode_limit = value["workspace_inode_limit"]

        if type(image_bytes) is not int or not (
            MIN_WORKSPACE_IMAGE_BYTES <= image_bytes <= MAX_WORKSPACE_IMAGE_BYTES
        ):
            raise ValueError("workspace_image_bytes is outside the supported range")

        if type(inode_limit) is not int or not (
            MIN_WORKSPACE_INODE_LIMIT <= inode_limit <= MAX_WORKSPACE_INODE_LIMIT
        ):
            raise ValueError("workspace_inode_limit is outside the supported range")

    return dict(value)
