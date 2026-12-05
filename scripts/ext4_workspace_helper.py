"""Partial privileged ext4 workspace primitives; not a complete lifecycle.

This module currently provides image creation, journal/identity utilities, and
basic mount helpers. It does not yet own loop-device allocation, a watchdog,
freeze/snapshot/restore, or crash-safe end-to-end recovery. Do not enable a
workspace quota or treat these helpers as production-ready until those stages
and their adversarial tests are implemented.
"""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import tempfile
from contextlib import contextmanager


_STATES = (
    "image_create_intent",
    "image_created",
    "filesystem_format_intent",
    "filesystem_formatted",
    "loop_attach_intent",
    "loop_attached",
    "mount_intent",
    "mounted",
    "lease_armed",
    "lease_stop_intent",
    "lease_stopped",
    "freeze_intent",
    "frozen",
    "snapshot_copying",
    "snapshot_verified",
    "unmount_intent",
    "unmounted",
    "loop_detach_intent",
    "loop_detached",
    "restore_displace_intent",
    "workspace_displaced",
    "restore_publish_intent",
    "workspace_restored",
    "cleanup_intent",
    "complete",
    "blocked",
)
_STATE_INDEX = {name: index for index, name in enumerate(_STATES)}
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")


def journal_path(state_dir: Path, run_id: str) -> Path:
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) or run_id in {".", ".."}:
        raise ValueError("invalid run identifier")
    return Path(state_dir) / (run_id + ".json")


def _open_state_dir(state_dir: Path) -> int:
    raw_path = Path(state_dir)
    if ".." in raw_path.parts:
        raise ValueError("state directory path must not contain parent traversal")
    path = Path(os.path.abspath(os.fspath(raw_path)))
    if path.is_symlink() or not path.is_dir() or path.resolve(strict=True) != path:
        raise ValueError("state directory must be a real directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("state directory is not a directory")
        if os.geteuid() == 0 and info.st_uid != 0:
            raise ValueError("state directory must be root-owned")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("state directory permissions must be 0700 or stricter")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_canonical_absolute_path(value) -> bool:
    return isinstance(value, str) and value.startswith("/") and os.path.normpath(value) == value and ".." not in Path(value).parts


def _require_exact_keys(value: dict, keys: set, label: str) -> None:
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError(f"invalid {label} fields")


def _validate_identity(identity: dict, lifecycle_state: str) -> None:
    _require_exact_keys(
        identity,
        {"workspace", "image", "loop", "mount", "lease", "snapshot", "displaced"},
        "journal identity",
    )
    workspace = identity["workspace"]
    _require_exact_keys(workspace, {"path", "parent_device", "parent_inode"}, "workspace identity")
    if not _is_canonical_absolute_path(workspace["path"]):
        raise ValueError("invalid workspace path")
    if not _is_int(workspace["parent_device"]) or not _is_int(workspace["parent_inode"]):
        raise ValueError("invalid workspace parent identity")

    image = identity["image"]
    _require_exact_keys(
        image,
        {"path", "parent_device", "parent_inode", "device", "inode", "size", "byte_limit", "inode_limit"},
        "image identity",
    )
    if not _is_canonical_absolute_path(image["path"]):
        raise ValueError("invalid image path")
    for key in ("parent_device", "parent_inode", "byte_limit", "inode_limit"):
        if not _is_int(image[key]) or (key in {"byte_limit", "inode_limit"} and image[key] == 0):
            raise ValueError("invalid image identity bounds")
    for key in ("device", "inode", "size"):
        if image[key] is not None and not _is_int(image[key]):
            raise ValueError("invalid observed image identity")
    observed_image = all(image[key] is not None for key in ("device", "inode", "size"))
    partial_image = any(image[key] is not None for key in ("device", "inode", "size"))
    if partial_image and not observed_image:
        raise ValueError("image identity observation must be complete")
    if observed_image and image["size"] != image["byte_limit"]:
        raise ValueError("observed image size must equal the configured byte ceiling")
    if lifecycle_state != "blocked":
        if _STATE_INDEX[lifecycle_state] >= _STATE_INDEX["image_created"] and not observed_image:
            raise ValueError("image identity is required after image_created")
        if _STATE_INDEX[lifecycle_state] < _STATE_INDEX["image_created"] and observed_image:
            raise ValueError("image identity cannot be observed before image_created")

    optional_objects = {
        "loop": {"path", "major", "minor", "backing_device", "backing_inode", "offset", "size_limit"},
        "mount": {"mount_id", "target", "filesystem", "source", "major", "minor"},
        "lease": {"unit"},
        "snapshot": {"path", "device", "inode"},
        "displaced": {"path", "device", "inode"},
    }
    required_states = {
        "loop": "loop_attached",
        "mount": "mounted",
        "lease": "lease_armed",
        "snapshot": "snapshot_verified",
        "displaced": "workspace_displaced",
    }
    for category, keys in optional_objects.items():
        value = identity[category]
        if value is not None:
            _require_exact_keys(value, keys, f"{category} identity")
            if category in {"loop", "mount"}:
                for key in ({"major", "minor", "backing_device", "backing_inode", "offset", "size_limit"} if category == "loop" else {"major", "minor"}):
                    if not _is_int(value[key]):
                        raise ValueError(f"invalid {category} identity number")
            if category in {"snapshot", "displaced"}:
                if not _is_canonical_absolute_path(value["path"]) or not _is_int(value["device"]) or not _is_int(value["inode"]):
                    raise ValueError(f"invalid {category} identity")
            if category == "mount":
                if not isinstance(value["mount_id"], str) or not value["mount_id"].isdigit():
                    raise ValueError("invalid mount identity")
                if not all(isinstance(value[key], str) and value[key] for key in ("target", "filesystem", "source")):
                    raise ValueError("invalid mount identity strings")
            if category == "loop":
                if not isinstance(value["path"], str) or not re.fullmatch(r"/dev/loop[0-9]+", value["path"]):
                    raise ValueError("invalid loop device path")
                if (
                    value["backing_device"] != image["device"]
                    or value["backing_inode"] != image["inode"]
                    or value["offset"] != 0
                    or value["size_limit"] != image["byte_limit"]
                ):
                    raise ValueError("loop identity does not match the pinned image")
            if category == "mount":
                loop = identity["loop"]
                if (
                    loop is None
                    or value["major"] != loop["major"]
                    or value["minor"] != loop["minor"]
                    or value["source"] != loop["path"]
                    or value["filesystem"] != "ext4"
                    or value["target"] != workspace["path"]
                ):
                    raise ValueError("mount identity does not match the recorded loop/workspace")
            if category == "lease" and (not isinstance(value["unit"], str) or not value["unit"]):
                raise ValueError("invalid lease identity")
        if lifecycle_state != "blocked":
            if _STATE_INDEX[lifecycle_state] < _STATE_INDEX[required_states[category]] and value is not None:
                raise ValueError(f"{category} identity cannot be present before {required_states[category]}")
            if _STATE_INDEX[lifecycle_state] >= _STATE_INDEX[required_states[category]] and value is None:
                raise ValueError(f"{category} identity is required after {required_states[category]}")


def _validate_journal(state: dict) -> None:
    keys = {"schema_version", "run_id", "run_token", "created_at", "state", "revision", "identity"}
    _require_exact_keys(state, keys, "journal")
    if state["schema_version"] != 2:
        raise ValueError("unsupported journal schema")
    if not isinstance(state["run_id"], str) or not _RUN_ID.fullmatch(state["run_id"]) or state["run_id"] in {".", ".."}:
        raise ValueError("invalid journal run identifier")
    token = state["run_token"]
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ValueError("invalid run token")
    if not isinstance(state["created_at"], str) or not state["created_at"]:
        raise ValueError("invalid journal creation timestamp")
    try:
        from datetime import datetime
        datetime.fromisoformat(state["created_at"].replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("invalid journal creation timestamp") from error
    if state["state"] not in _STATE_INDEX:
        raise ValueError("invalid journal lifecycle state")
    if not _is_int(state["revision"]):
        raise ValueError("invalid journal revision")
    if not isinstance(state["identity"], dict):
        raise ValueError("invalid journal identity")
    _validate_identity(state["identity"], state["state"])


def _create_unique_temp(dir_fd: int, prefix: str) -> tuple[str, int]:
    """Create a private temporary file without reusing stale names."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    for _ in range(32):
        name = prefix + secrets.token_hex(16)
        try:
            fd = os.open(name, flags, 0o600, dir_fd=dir_fd)
        except FileExistsError:
            continue
        return name, fd
    raise FileExistsError("could not allocate a unique journal temporary file")


def _open_run_lock(dir_fd: int, run_id: str) -> int:
    name = "." + run_id + ".lock"
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(name, flags | os.O_EXCL, 0o600, dir_fd=dir_fd)
    except FileExistsError:
        fd = os.open(name, flags, dir_fd=dir_fd)
    else:
        os.fsync(dir_fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077:
        os.close(fd)
        raise ValueError("run lock must be a private, singly-linked regular file")
    if os.geteuid() == 0 and info.st_uid != 0:
        os.close(fd)
        raise ValueError("run lock must be root-owned")
    return fd


@contextmanager
def _locked_state_dir(state_dir: Path, run_id: str, blocking: bool = False):
    """Pin the protected state directory and acquire its stable per-run lock."""
    journal_path(state_dir, run_id)
    dir_fd = _open_state_dir(state_dir)
    lock_fd = None
    try:
        lock_fd = _open_run_lock(dir_fd, run_id)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield dir_fd, lock_fd
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        os.close(dir_fd)


@contextmanager
def run_lock(state_dir: Path, run_id: str, blocking: bool = False):
    """Acquire the stable per-run lock stored inside the protected state directory."""
    with _locked_state_dir(state_dir, run_id, blocking=blocking) as (_, lock_fd):
        yield lock_fd

def _read_journal_at(dir_fd: int, run_id: str) -> dict:
    name = run_id + ".json"
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077 or info.st_nlink != 1:
            raise ValueError("journal must be a private singly-linked regular file")
        if os.geteuid() == 0 and info.st_uid != 0:
            raise ValueError("journal must be root-owned")
        chunks = []
        while True:
            block = os.read(fd, 65536)
            if not block:
                break
            chunks.append(block)
        state = json.loads(b"".join(chunks))
    finally:
        os.close(fd)
    _validate_journal(state)
    if state["run_id"] != run_id:
        raise ValueError("journal run identifier does not match its filename")
    return state


def read_journal(state_dir: Path, run_id: str) -> dict:
    journal_path(state_dir, run_id)
    dir_fd = _open_state_dir(state_dir)
    try:
        return _read_journal_at(dir_fd, run_id)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise ValueError("corrupt journal") from error
    finally:
        os.close(dir_fd)


def _write_journal_locked(dir_fd: int, run_id: str, state: dict, initial: bool = False) -> None:
    _validate_journal(state)
    if state["run_id"] != run_id:
        raise ValueError("journal run identifier does not match its filename")
    name = run_id + ".json"
    temp_name = None
    try:
        temp_name, fd = _create_unique_temp(dir_fd, "." + name + (".tmp-" if initial else ".update-"))
        try:
            payload = (json.dumps(state, sort_keys=True, separators=(",", ":")) + "\n").encode()
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short journal write")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        if initial:
            os.link(temp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
            os.unlink(temp_name, dir_fd=dir_fd)
        else:
            os.replace(temp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        temp_name = None
        os.fsync(dir_fd)
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name, dir_fd=dir_fd)
            except OSError:
                pass


def write_journal(state_dir: Path, run_id: str, state: dict) -> Path:
    """Create the initial schema-v2 journal under the same lock used by all actors."""
    journal_path(state_dir, run_id)
    if (
        not isinstance(state, dict)
        or state.get("run_id") != run_id
        or state.get("state") != "image_create_intent"
        or state.get("revision") != 0
    ):
        raise ValueError("initial journal must start at image_create_intent with revision zero")
    _validate_journal(state)
    with _locked_state_dir(state_dir, run_id) as (dir_fd, _):
        _write_journal_locked(dir_fd, run_id, state, initial=True)
    return journal_path(state_dir, run_id)


def _merge_identity(current: dict, updates: dict, new_state: str) -> dict:
    if not isinstance(updates, dict) or not updates:
        raise ValueError("identity updates must be a non-empty mapping")
    allowed_stage = {
        "image": "image_created",
        "loop": "loop_attached",
        "mount": "mounted",
        "lease": "lease_armed",
        "snapshot": "snapshot_verified",
        "displaced": "workspace_displaced",
    }
    if set(updates) - set(allowed_stage):
        raise ValueError("unknown identity category")
    merged = json.loads(json.dumps(current))
    for category, value in updates.items():
        existing = merged[category]
        if category == "image":
            if existing["device"] is not None or existing["inode"] is not None or existing["size"] is not None:
                raise ValueError("image identity is write-once")
        elif existing is not None:
            raise ValueError(f"{category} identity is write-once")
        if new_state != allowed_stage[category]:
            raise ValueError(f"{category} identity can only be recorded at {allowed_stage[category]}")
        if category == "image":
            if not isinstance(value, dict) or set(value) != {"device", "inode", "size"}:
                raise ValueError("image observation must contain device, inode, and size")
            merged[category].update(value)
        else:
            merged[category] = value
    return merged


def transition_journal(
    state_dir: Path,
    run_id: str,
    expected_state: str,
    new_state: str,
    identity_updates: dict | None = None,
    blocking: bool = False,
) -> dict:
    """Perform one compare-and-transition under the lifecycle-wide per-run lock."""
    journal_path(state_dir, run_id)
    if (
        not isinstance(expected_state, str)
        or expected_state not in _STATE_INDEX
        or not isinstance(new_state, str)
        or new_state not in _STATE_INDEX
    ):
        raise ValueError("unknown lifecycle state")
    with _locked_state_dir(state_dir, run_id, blocking=blocking) as (dir_fd, _):
        current = _read_journal_at(dir_fd, run_id)
        if current["state"] != expected_state:
            raise ValueError("journal state changed; expected state mismatch")
        if expected_state in {"complete", "blocked"}:
            raise ValueError("terminal journal state cannot transition")
        if new_state != "blocked" and _STATE_INDEX[new_state] != _STATE_INDEX[expected_state] + 1:
            raise ValueError("invalid lifecycle transition")
        updated = dict(current)
        updated["state"] = new_state
        updated["revision"] = current["revision"] + 1
        if identity_updates is not None:
            updated["identity"] = _merge_identity(current["identity"], identity_updates, new_state)
        _validate_journal(updated)
        _write_journal_locked(dir_fd, run_id, updated)
        return updated

def verify_mount_identity(mountinfo: str, record: dict) -> dict:
    matches = []
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) < 10 or "-" not in fields:
            continue
        separator = fields.index("-")
        if separator + 3 >= len(fields):
            continue
        target = fields[4].replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\")
        if target == record.get("target"):
            matches.append({
                "mount_id": fields[0],
                "target": target,
                "filesystem": fields[separator + 1],
                "source": fields[separator + 2],
            })
    if len(matches) != 1 or any(matches[0].get(key) != record.get(key) for key in ("mount_id", "filesystem", "source")):
        raise ValueError("mount identity is missing, ambiguous, or changed")
    return matches[0]


def _open_directory_path(path: Path, create: bool = False) -> int:
    """Open a directory by walking from / without following any symlink."""
    raw_path = Path(path)
    if ".." in raw_path.parts:
        raise ValueError("directory path must not contain parent traversal")
    absolute = Path(os.path.abspath(os.fspath(raw_path)))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open("/", flags)
    try:
        for part in absolute.parts[1:]:
            try:
                next_fd = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise ValueError("parent directory does not exist")
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                next_fd = os.open(part, flags, dir_fd=fd)
            except OSError as error:
                raise ValueError("parent directory path contains a symlink or unsafe component") from error
            os.close(fd)
            fd = next_fd
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("parent directory is not a directory")
        if os.geteuid() == 0:
            mode = stat.S_IMODE(info.st_mode)
            if info.st_uid != 0 or (mode & 0o022 and not info.st_mode & stat.S_ISVTX):
                raise ValueError("parent directory must be root-controlled")
        return fd
    except BaseException:
        os.close(fd)
        raise


def image_identity(image: Path) -> dict:
    path = Path(image)
    parent_fd = _open_directory_path(path.parent)
    try:
        fd = os.open(
            path.name,
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_fd,
        )
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("backing image must be a regular file")
            if os.geteuid() == 0 and info.st_uid != 0:
                raise ValueError("backing image must be root-owned")
            return {"device": info.st_dev, "inode": info.st_ino, "size": info.st_size}
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)


def verify_image_identity(image: Path, expected: dict) -> None:
    actual = image_identity(image)
    if any(actual.get(key) != expected.get(key) for key in ("device", "inode", "size")):
        raise ValueError("backing image identity changed")



def _run(command: list[str], runner=subprocess.run, pass_fds: tuple[int, ...] = ()):
    kwargs = {"check": True, "text": True, "capture_output": True}
    if pass_fds:
        kwargs["pass_fds"] = pass_fds
    return runner(command, **kwargs)


def create_image(image: Path, image_bytes: int, runner=subprocess.run) -> dict:
    if os.geteuid() != 0:
        raise PermissionError("ext4 workspace operations require root")
    if not isinstance(image_bytes, int) or isinstance(image_bytes, bool) or not 16 * 1024 * 1024 <= image_bytes <= 16 * 1024 * 1024 * 1024:
        raise ValueError("image size must be between 16 MiB and 16 GiB")
    image = Path(image)
    if ".." in image.parts:
        raise ValueError("backing image path must not contain parent traversal")
    image = Path(os.path.abspath(os.fspath(image)))
    if image.name in {"", ".", ".."}:
        raise ValueError("invalid backing image name")
    parent_fd = _open_directory_path(image.parent, create=True)
    parent_info = os.fstat(parent_fd)
    fd = None
    created_identity = None
    try:
        try:
            os.stat(image.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("backing image destination must be absent")
        fd = os.open(
            image.name,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=parent_fd,
        )
        created = os.fstat(fd)
        created_identity = {"device": created.st_dev, "inode": created.st_ino}
        os.ftruncate(fd, image_bytes)
        os.fsync(fd)
        # Pass the already-open inode to mkfs. Re-resolving the pathname in
        # the child would permit a rename/replacement race to format another file.
        _run(
            ["/usr/sbin/mkfs.ext4", "-F", "-N", str(max(128, image_bytes // (1024 * 1024))), "-m", "0", f"/proc/self/fd/{fd}"],
            runner,
            pass_fds=(fd,),
        )
        current = os.stat(image.name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(current.st_mode) or (
            current.st_dev, current.st_ino
        ) != (created_identity["device"], created_identity["inode"]):
            raise ValueError("backing image path changed during formatting")
        # Re-open the configured parent path without following symlinks. This
        # detects a renamed/replaced parent while all cleanup remains anchored
        # to the original directory descriptor.
        check_parent_fd = _open_directory_path(image.parent)
        try:
            check_parent = os.fstat(check_parent_fd)
            if (check_parent.st_dev, check_parent.st_ino) != (parent_info.st_dev, parent_info.st_ino):
                raise ValueError("parent directory changed during formatting")
        finally:
            os.close(check_parent_fd)
        os.fsync(fd)
        # Persist the directory entry as well as the image contents. Without
        # this, a power loss can lose the newly-created name after mkfs/fsync.
        os.fsync(parent_fd)
        result = os.fstat(fd)
        return {"device": result.st_dev, "inode": result.st_ino, "size": result.st_size}
    except BaseException:
        # The pinned directory descriptor prevents cleanup from traversing a
        # replaced parent path. A private/root-controlled parent prevents an
        # untrusted process from swapping entries between identity check/unlink.
        if created_identity is not None:
            try:
                current = os.stat(image.name, dir_fd=parent_fd, follow_symlinks=False)
                if (
                    stat.S_ISREG(current.st_mode)
                    and current.st_dev == created_identity["device"]
                    and current.st_ino == created_identity["inode"]
                ):
                    os.unlink(image.name, dir_fd=parent_fd)
                    os.fsync(parent_fd)
            except FileNotFoundError:
                pass
        raise
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent_fd)


def inspect_mount(target: Path, record: dict) -> dict:
    return verify_mount_identity(Path("/proc/self/mountinfo").read_text(encoding="utf-8"), record)


def mount_image(image: Path, target: Path, record: dict, runner=subprocess.run) -> dict:
    if os.geteuid() != 0:
        raise PermissionError("ext4 workspace operations require root")
    verify_image_identity(image, record["image"])
    target = Path(target)
    if target.is_symlink() or not target.is_dir():
        raise ValueError("mount target must be an existing real directory")
    _run(["/usr/bin/mount", "-o", "loop,nodev,nosuid", str(image), str(target)], runner)
    return inspect_mount(target, record["mount"])


def unmount_exact(target: Path, record: dict, runner=subprocess.run) -> None:
    if os.geteuid() != 0:
        raise PermissionError("ext4 workspace operations require root")
    mount = verify_mount_identity(Path("/proc/self/mountinfo").read_text(encoding="utf-8"), record["mount"])
    if mount["target"] != str(target):
        raise ValueError("refusing to unmount a different target")
    _run(["/usr/bin/umount", str(target)], runner)


def recover_image(image: Path, record: dict) -> dict:
    """Validate preserved image identity before an operator-controlled recovery."""
    verify_image_identity(image, record["image"])
    if record.get("state") not in {"mounted", "lease_armed", "blocked", "unmounted", "snapshot_verified"}:
        raise ValueError("journal state is not recoverable")
    return {"image": str(image), "state": record["state"], "recovery_required": True}
