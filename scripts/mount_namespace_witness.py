"""Durable, schema-v8-compatible witness for the initial mount namespace.

The caller must hold workspace_ownership_lock followed by lifecycle_session.
This module deliberately does not transition the journal or perform a mount.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
from typing import Callable

from scripts import ext4_workspace_helper as helper

_WITNESS_VERSION = 1
_NAMESPACE_PATH = Path("/proc/thread-self/ns/mnt")
_REQUIRED_KEYS = {
    "protocol_version",
    "run_id",
    "run_token",
    "journal_revision",
    "namespace_device",
    "namespace_inode",
    "workspace_identity",
    "image_identity",
    "loop_identity",
}


def witness_name(run_id: str) -> str:
    if not isinstance(run_id, str) or not helper._RUN_ID.fullmatch(run_id):
        raise ValueError("a valid run identifier is required")
    return f".{run_id}.mount-namespace-witness"


def capture_namespace_identity(namespace_path: Path = _NAMESPACE_PATH) -> dict:
    """Capture the calling thread's mount namespace by its pinned procfs entry."""
    info = os.stat(namespace_path, follow_symlinks=True)
    if not stat.S_ISREG(info.st_mode) and not stat.S_ISDIR(info.st_mode):
        # Linux namespace handles are magic links; their stat identity is the
        # namespace object's device/inode, not the symlink's lstat identity.
        raise ValueError("mount namespace handle has an invalid object type")
    if type(info.st_dev) is not int or type(info.st_ino) is not int:
        raise ValueError("mount namespace identity is unavailable")
    return {"device": info.st_dev, "inode": info.st_ino}


def _validate_namespace_identity(value: object) -> dict:
    if (
        not isinstance(value, dict)
        or set(value) != {"device", "inode"}
        or type(value["device"]) is not int
        or type(value["inode"]) is not int
        or value["device"] < 0
        or value["inode"] <= 0
    ):
        raise ValueError("invalid mount namespace identity")
    return {"device": value["device"], "inode": value["inode"]}


def _expected_record(journal: dict, namespace: dict, revision: int) -> dict:
    if (
        not isinstance(journal, dict)
        or journal.get("schema_version") != 8
        or journal.get("state") not in {"loop_attached", "mount_intent"}
        or not isinstance(journal.get("run_id"), str)
        or not helper._RUN_ID.fullmatch(journal["run_id"])
        or not isinstance(journal.get("run_token"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", journal["run_token"])
        or type(journal.get("revision")) is not int
        or journal["revision"] < 0
    ):
        raise ValueError("namespace witness requires an exact schema-v8 mount-intent journal")
    helper._validate_journal(journal)
    identity = journal.get("identity")
    if not isinstance(identity, dict):
        raise ValueError("namespace witness journal identity is missing")
    workspace = identity.get("workspace")
    image = identity.get("image")
    loop = identity.get("loop")
    if (
        not isinstance(workspace, dict)
        or not isinstance(image, dict)
        or not isinstance(loop, dict)
        or identity.get("mount_history") != []
        or identity.get("current_mount") is not None
        or identity.get("lease") is not None
        or image.get("device") is None
        or image.get("inode") is None
        or image.get("size") is None
    ):
        raise ValueError("namespace witness requires complete pre-mount workspace, image, and loop identities")
    expected_revision = journal["revision"] + (1 if journal["state"] == "loop_attached" else 0)
    if revision != expected_revision:
        raise ValueError("namespace witness journal revision does not match the mount-intent boundary")
    ns = _validate_namespace_identity(namespace)
    return {
        "protocol_version": _WITNESS_VERSION,
        "run_id": journal["run_id"],
        "run_token": journal["run_token"],
        "journal_revision": revision,
        "namespace_device": ns["device"],
        "namespace_inode": ns["inode"],
        "workspace_identity": dict(workspace),
        "image_identity": dict(image),
        "loop_identity": dict(loop),
    }


def _validate_record(value: object, expected: dict) -> dict:
    if not isinstance(value, dict) or set(value) != _REQUIRED_KEYS:
        raise ValueError("mount namespace witness has an invalid exact-key schema")
    if type(value["protocol_version"]) is not int or value["protocol_version"] != _WITNESS_VERSION:
        raise ValueError("unsupported mount namespace witness protocol")
    for key in ("journal_revision", "namespace_device", "namespace_inode"):
        if type(value[key]) is not int or value[key] < 0:
            raise ValueError("mount namespace witness contains an invalid integer")
    if value["namespace_inode"] == 0:
        raise ValueError("mount namespace witness inode must be nonzero")
    canonical_value = json.dumps(value, sort_keys=True, separators=(",", ":"))
    canonical_expected = json.dumps(expected, sort_keys=True, separators=(",", ":"))
    if canonical_value != canonical_expected:
        raise ValueError("mount namespace witness differs from the exact run, namespace, or journal identity")
    return value


def read_witness_at(
    state_dir_fd: int,
    journal: dict,
    namespace_identity: dict,
) -> dict | None:
    """Read and validate an existing witness without creating or changing it."""
    state = journal.get("state")
    if state not in {"loop_attached", "mount_intent"}:
        raise ValueError("namespace witness is valid only at the initial mount boundary")
    revision = journal["revision"] + (1 if state == "loop_attached" else 0)
    expected = _expected_record(journal, namespace_identity, revision)
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(witness_name(journal["run_id"]), flags, dir_fd=state_dir_fd)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink not in {1, 2}
            or stat.S_IMODE(info.st_mode) != 0o600
            or (os.geteuid() == 0 and info.st_uid != 0)
        ):
            raise ValueError("mount namespace witness is not a protected regular file")
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > 65536:
                raise ValueError("mount namespace witness exceeds the size limit")
            chunks.append(chunk)
        try:
            value = json.loads(b"".join(chunks).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("mount namespace witness is corrupt") from error
        record = _validate_record(value, expected)
        if info.st_nlink == 2:
            name = witness_name(journal["run_id"])
            temp_prefix = f".{name}.tmp-"
            candidates = [
                entry for entry in os.listdir(state_dir_fd)
                if entry.startswith(temp_prefix)
                and re.fullmatch(re.escape(temp_prefix) + r"[0-9a-f]{32}", entry)
            ]
            if len(candidates) != 1:
                raise ValueError("published witness has an unexplained additional hard link")
            temp_info = os.stat(candidates[0], dir_fd=state_dir_fd, follow_symlinks=False)
            final_info = os.stat(name, dir_fd=state_dir_fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(temp_info.st_mode)
                or (temp_info.st_dev, temp_info.st_ino) != (info.st_dev, info.st_ino)
                or temp_info.st_nlink != 2
                or (final_info.st_dev, final_info.st_ino) != (info.st_dev, info.st_ino)
            ):
                raise ValueError("published witness temporary link does not match the final record")
            os.unlink(candidates[0], dir_fd=state_dir_fd)
            os.fsync(state_dir_fd)
            if os.fstat(fd).st_nlink != 1:
                raise ValueError("published witness retained an unexpected hard link")
        return record
    finally:
        os.close(fd)


def read_initial_mount_witness_at(
    state_dir_fd: int,
    journal: dict,
    namespace_identity: dict,
) -> dict | None:
    """Revalidate the original pre-mount witness after generation one is journaled.

    The witness remains bound to the revision that entered mount_intent. Later
    mounted/lease revisions are projected back to that exact boundary only
    after proving the journal still contains precisely generation one.
    """
    if not isinstance(journal, dict):
        raise ValueError("initial mount witness requires a durable schema-v8 journal")
    state = journal.get("state")
    offsets = {"mounted": 0, "lease_arm_intent": 1, "lease_armed": 2}
    if state not in offsets:
        raise ValueError("initial mount witness is only verifiable before watchdog expiry")
    helper._validate_journal(journal)
    identity = journal.get("identity")
    if not isinstance(identity, dict):
        raise ValueError("initial mount witness journal identity is missing")
    history = identity.get("mount_history")
    workspace = identity.get("workspace")
    image = identity.get("image")
    loop = identity.get("loop")
    if (
        not isinstance(history, list)
        or len(history) != 1
        or not isinstance(history[0], dict)
        or history[0].get("generation") != 1
        or identity.get("current_mount") != 1
        or not isinstance(workspace, dict)
        or not isinstance(image, dict)
        or not isinstance(loop, dict)
    ):
        raise ValueError("initial mount witness requires exactly mount generation one")
    generation = history[0]
    observed_revision = generation.get("observed_revision")
    if (
        type(observed_revision) is not int
        or observed_revision <= 0
        or observed_revision != journal["revision"] - offsets[state]
        or generation.get("target") != workspace.get("path")
        or generation.get("filesystem") != "ext4"
        or generation.get("source") != loop.get("path")
        or generation.get("major") != loop.get("major")
        or generation.get("minor") != loop.get("minor")
        or type(generation.get("mount_namespace_device")) is not int
        or type(generation.get("mount_namespace_inode")) is not int
        or generation.get("mount_namespace_inode", 0) <= 0
    ):
        raise ValueError("initial mount generation or revision differs from its durable witness boundary")

    synthetic = dict(journal)
    synthetic["state"] = "mount_intent"
    synthetic["revision"] = observed_revision - 1
    synthetic_identity = dict(identity)
    synthetic_identity["mount_history"] = []
    synthetic_identity["current_mount"] = None
    synthetic_identity["lease"] = None
    synthetic["identity"] = synthetic_identity
    return read_witness_at(state_dir_fd, synthetic, namespace_identity)


def read_cleanup_mount_witness_at(
    state_dir_fd: int,
    journal: dict,
) -> dict | None:
    """Validate the immutable initial witness against mount-history generation one.

    Cleanup may run after recovery remounts in other namespaces. Therefore this
    check deliberately uses generation one's recorded namespace, never the
    current process namespace or the latest recovery generation.
    """
    if not isinstance(journal, dict) or journal.get("state") not in {
        "workspace_restored", "cleanup_intent"
    }:
        raise ValueError("cleanup mount witness requires a restored or cleanup-intent journal")
    helper._validate_journal(journal)
    identity = journal.get("identity")
    if not isinstance(identity, dict):
        raise ValueError("cleanup journal identity is missing")
    history = identity.get("mount_history")
    workspace = identity.get("workspace")
    image = identity.get("image")
    loop = identity.get("loop")
    if (
        not isinstance(history, list)
        or not history
        or not isinstance(history[0], dict)
        or history[0].get("generation") != 1
        or identity.get("current_mount") is not None
        or not isinstance(workspace, dict)
        or not isinstance(image, dict)
        or not isinstance(loop, dict)
    ):
        raise ValueError("cleanup journal lacks the original mount generation")
    generation = history[0]
    observed_revision = generation.get("observed_revision")
    if (
        type(observed_revision) is not int
        or observed_revision <= 0
        or observed_revision >= journal["revision"]
        or generation.get("target") != workspace.get("path")
        or generation.get("filesystem") != "ext4"
        or generation.get("source") != loop.get("path")
        or generation.get("major") != loop.get("major")
        or generation.get("minor") != loop.get("minor")
        or type(generation.get("mount_namespace_device")) is not int
        or type(generation.get("mount_namespace_inode")) is not int
        or generation.get("mount_namespace_inode", 0) <= 0
    ):
        raise ValueError("original mount generation differs from its durable witness boundary")

    synthetic = dict(journal)
    synthetic["state"] = "mount_intent"
    synthetic["revision"] = observed_revision - 1
    synthetic["identity"] = {
        "workspace": workspace,
        "image": image,
        "loop": loop,
        "mount_history": [],
        "current_mount": None,
        "lease": None,
        "snapshot": None,
        "displaced": None,
        "candidate": None,
    }
    helper._validate_journal(synthetic)
    return read_witness_at(
        state_dir_fd,
        synthetic,
        {
            "device": generation["mount_namespace_device"],
            "inode": generation["mount_namespace_inode"],
        },
    )


def publish_witness_at(
    state_dir_fd: int,
    journal: dict,
    namespace_identity: dict,
    *,
    write_fn: Callable = os.write,
    fsync_fn: Callable = os.fsync,
    link_fn: Callable = os.link,
    unlink_fn: Callable = os.unlink,
) -> dict:
    """Publish an immutable witness for the next mount_intent revision.

    Caller must hold ownership lock then per-run lifecycle lock. Publication is
    exclusive; an existing file is accepted only after exact validation.
    """
    if journal.get("state") != "loop_attached":
        raise ValueError("a new namespace witness may only be published from loop_attached")
    expected = _expected_record(journal, namespace_identity, journal["revision"] + 1)
    name = witness_name(journal["run_id"])
    existing = read_witness_at(state_dir_fd, journal, namespace_identity)
    if existing is not None:
        fsync_fn(state_dir_fd)
        return existing

    payload = (json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    temp_name, fd = helper._create_unique_temp(state_dir_fd, f".{name}.tmp-")
    published = False
    try:
        view = memoryview(payload)
        while view:
            written = write_fn(fd, view)
            if type(written) is not int or written <= 0:
                raise OSError("short write while publishing mount namespace witness")
            view = view[written:]
        fsync_fn(fd)
        os.close(fd)
        fd = -1
        # link() is an atomic no-replace publication primitive.
        link_fn(temp_name, name, src_dir_fd=state_dir_fd,
                dst_dir_fd=state_dir_fd, follow_symlinks=False)
        published = True
        unlink_fn(temp_name, dir_fd=state_dir_fd)
        temp_name = None
        fsync_fn(state_dir_fd)
    finally:
        if fd >= 0:
            os.close(fd)
        if temp_name is not None:
            try:
                unlink_fn(temp_name, dir_fd=state_dir_fd)
            except FileNotFoundError:
                pass

    if not published:
        raise RuntimeError("mount namespace witness was not published")
    verified = read_witness_at(state_dir_fd, journal, namespace_identity)
    if verified != expected:
        raise RuntimeError("published mount namespace witness failed read-back verification")
    return verified


def prepare_mount_namespace_witness(
    state_dir: Path,
    run_id: str,
    *,
    namespace_path: Path = _NAMESPACE_PATH,
) -> dict:
    """Publish before mount_intent, or verify an existing intent's witness.

    This is the lock-owning entry point. It intentionally does not transition
    the journal and never creates a missing witness for an existing intent.
    """
    with helper.workspace_ownership_lock(state_dir) as state_dir_fd:
        with helper.lifecycle_session(state_dir, run_id) as session:
            journal = session.read()
            if journal.get("run_id") != run_id or journal.get("schema_version") != 8:
                raise ValueError("namespace witness requires the exact schema-v8 run journal")
            namespace = capture_namespace_identity(namespace_path)
            if journal.get("state") == "loop_attached":
                return publish_witness_at(state_dir_fd, journal, namespace)
            if journal.get("state") == "mount_intent":
                witness = read_witness_at(state_dir_fd, journal, namespace)
                if witness is None:
                    raise ValueError("mount_intent has no durable namespace witness; operator review required")
                return witness
            raise ValueError("journal is not at the initial mount-intent boundary")
