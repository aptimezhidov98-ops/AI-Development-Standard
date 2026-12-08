"""Read-only inspection of an unjournaled ext4 image after interrupted creation.

This actor never adopts, deletes, renames, or modifies an artifact. Its output
is evidence for an operator deciding whether an explicit recovery procedure
is appropriate.
"""

from __future__ import annotations

import os
from pathlib import Path
import stat

from scripts import ext4_workspace_helper as helper


def _stat_record(info: os.stat_result) -> dict:
    if stat.S_ISREG(info.st_mode):
        kind = "regular_file"
    elif stat.S_ISDIR(info.st_mode):
        kind = "directory"
    elif stat.S_ISLNK(info.st_mode):
        kind = "symlink"
    elif stat.S_ISFIFO(info.st_mode):
        kind = "fifo"
    elif stat.S_ISSOCK(info.st_mode):
        kind = "socket"
    elif stat.S_ISBLK(info.st_mode):
        kind = "block_device"
    elif stat.S_ISCHR(info.st_mode):
        kind = "character_device"
    else:
        kind = "unknown"
    return {
        "kind": kind,
        "device": info.st_dev,
        "inode": info.st_ino,
        "mode": stat.S_IMODE(info.st_mode),
        "uid": info.st_uid,
        "gid": info.st_gid,
        "links": info.st_nlink,
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "ctime_ns": info.st_ctime_ns,
    }


def _same_observation(left: os.stat_result, right: os.stat_result) -> bool:
    fields = (
        "st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_nlink",
        "st_size", "st_mtime_ns", "st_ctime_ns",
    )
    return all(getattr(left, field) == getattr(right, field) for field in fields)


def inspect_unrecorded_initial_image(
    state_dir: Path,
    run_id: str,
    workspace: Path,
    image: Path,
    byte_limit: int,
    inode_limit: int,
) -> dict:
    """Inspect, but never adopt or remove, an image at image_create_intent."""
    workspace = Path(os.path.abspath(os.fspath(workspace)))
    image = Path(os.path.abspath(os.fspath(image)))
    if (
        type(byte_limit) is not int
        or type(inode_limit) is not int
        or not 16 * 1024 * 1024 <= byte_limit <= 16 * 1024 * 1024 * 1024
        or not 128 <= inode_limit <= 1_000_000
    ):
        raise ValueError("invalid initial image inspection bounds")

    with helper.workspace_ownership_lock(state_dir) as ownership_dir_fd:
        with helper.lifecycle_session(state_dir, run_id) as session:
            journal = session.read()
            if journal.get("schema_version") != 8 or journal.get("run_id") != run_id:
                raise ValueError("image inspection requires the exact schema-v8 run journal")
            if journal.get("state") != "image_create_intent":
                raise ValueError("image inspection requires image_create_intent state")

            identity = journal["identity"]
            workspace_record = identity["workspace"]
            image_record = identity["image"]
            if (
                workspace_record.get("path") != str(workspace)
                or image_record.get("path") != str(image)
                or image_record.get("byte_limit") != byte_limit
                or image_record.get("inode_limit") != inode_limit
                or any(image_record.get(key) is not None for key in ("device", "inode", "size"))
                or identity.get("loop") is not None
                or identity.get("mount_history") != []
                or identity.get("current_mount") is not None
                or identity.get("lease") is not None
            ):
                raise ValueError("inspection request differs from the durable image-create intent")

            helper.verify_workspace_identity(workspace, workspace_record)
            helper.assert_workspace_unowned(
                ownership_dir_fd, run_id, str(workspace), str(image),
                workspace_record, image_record,
            )

            parent_fd = helper._open_directory_path(image.parent)
            try:
                parent_info = os.fstat(parent_fd)
                if (parent_info.st_dev, parent_info.st_ino) != (
                    image_record["parent_device"], image_record["parent_inode"]
                ):
                    raise ValueError("backing image parent directory identity changed")
                try:
                    before = os.stat(image.name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    return {
                        "run_id": run_id,
                        "state": "image_create_intent",
                        "status": "image_absent_retryable",
                        "safe_to_retry_creation": True,
                        "artifact": None,
                        "mutated": False,
                    }

                if stat.S_ISREG(before.st_mode):
                    fd = os.open(
                        image.name,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                        | getattr(os, "O_CLOEXEC", 0),
                        dir_fd=parent_fd,
                    )
                    try:
                        opened = os.fstat(fd)
                        after = os.stat(image.name, dir_fd=parent_fd, follow_symlinks=False)
                        if not _same_observation(before, opened) or not _same_observation(opened, after):
                            raise RuntimeError("unrecorded image changed during read-only inspection")
                    finally:
                        os.close(fd)
                else:
                    after = os.stat(image.name, dir_fd=parent_fd, follow_symlinks=False)
                    if not _same_observation(before, after):
                        raise RuntimeError("unrecorded artifact changed during read-only inspection")

                return {
                    "run_id": run_id,
                    "state": "image_create_intent",
                    "status": "unrecorded_artifact_requires_operator_review",
                    "safe_to_retry_creation": False,
                    "artifact": _stat_record(after),
                    "mutated": False,
                }
            finally:
                os.close(parent_fd)
