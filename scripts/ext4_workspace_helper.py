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
    "image_created",
    "filesystem_formatted",
    "mounted",
    "lease_armed",
    "frozen",
    "snapshot_copying",
    "snapshot_verified",
    "unmounted",
    "workspace_restored",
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


def _validate_journal(state: dict) -> None:
    if not isinstance(state, dict) or state.get("schema_version") != 1:
        raise ValueError("unsupported journal schema")
    token = state.get("run_token")
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ValueError("invalid run token")
    if state.get("state") not in _STATE_INDEX:
        raise ValueError("invalid journal lifecycle state")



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

def write_journal(state_dir: Path, run_id: str, state: dict) -> Path:
    _validate_journal(state)
    name = journal_path(state_dir, run_id).name
    dir_fd = _open_state_dir(state_dir)
    temp_name = None
    try:
        try:
            os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError("journal already exists")
        temp_name, fd = _create_unique_temp(dir_fd, "." + name + ".tmp-")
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
        # link() publishes the fully fsynced inode atomically and fails if
        # another entry already occupies the journal name. rename() would
        # silently replace that entry after the earlier absence check.
        os.link(
            temp_name, name,
            src_dir_fd=dir_fd, dst_dir_fd=dir_fd,
            follow_symlinks=False,
        )
        os.unlink(temp_name, dir_fd=dir_fd)
        os.fsync(dir_fd)
    except BaseException:
        if temp_name is not None:
            try:
                os.unlink(temp_name, dir_fd=dir_fd)
            except OSError:
                pass
        raise
    finally:
        os.close(dir_fd)
    return Path(state_dir) / name


def read_journal(state_dir: Path, run_id: str) -> dict:
    name = journal_path(state_dir, run_id).name
    dir_fd = _open_state_dir(state_dir)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=dir_fd)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError("journal must be a private regular file")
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
        return state
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise ValueError("corrupt journal") from error
    finally:
        os.close(dir_fd)


@contextmanager
def _journal_update_lock(dir_fd: int, run_id: str):
    """Serialize journal read-modify-replace transactions for one run."""
    name = "." + run_id + ".lock"
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(name, flags, 0o600, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("journal lock must be a private regular file")
        if os.geteuid() == 0 and info.st_uid != 0:
            raise ValueError("journal lock must be root-owned")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def update_journal(state_dir: Path, run_id: str, changes: dict) -> dict:
    if not isinstance(changes, dict):
        raise TypeError("journal changes must be a mapping")
    path = journal_path(state_dir, run_id)
    dir_fd = _open_state_dir(state_dir)
    temp_name = None
    try:
        with _journal_update_lock(dir_fd, run_id):
            # Read only after taking the lock: otherwise concurrent updates
            # could both derive their replacement from the same stale record.
            current = read_journal(state_dir, run_id)
            if "schema_version" in changes and changes["schema_version"] != current["schema_version"]:
                raise ValueError("journal schema version is immutable")
            if "run_token" in changes and changes["run_token"] != current["run_token"]:
                raise ValueError("journal run token is immutable")
            updated = dict(current)
            updated.update(changes)
            _validate_journal(updated)
            old_state = current["state"]
            new_state = updated["state"]
            if new_state != old_state:
                if old_state in {"blocked", "complete"}:
                    raise ValueError("invalid lifecycle transition from terminal state")
                if new_state != "blocked" and _STATE_INDEX[new_state] != _STATE_INDEX[old_state] + 1:
                    raise ValueError("invalid lifecycle transition")
            temp_name, fd = _create_unique_temp(dir_fd, "." + path.name + ".update-")
            try:
                payload = (json.dumps(updated, sort_keys=True, separators=(",", ":")) + "\n").encode()
                view = memoryview(payload)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError("short journal write")
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(temp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            temp_name = None
            os.fsync(dir_fd)
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name, dir_fd=dir_fd)
            except OSError:
                pass
        os.close(dir_fd)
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


@contextmanager
def run_lock(lock_path: Path, blocking: bool = True):
    path = Path(lock_path)
    if path.is_symlink():
        raise ValueError("lock path must not be a symlink")
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("lock must be a private regular file")
        if os.geteuid() == 0 and info.st_uid != 0:
            raise ValueError("lock must be root-owned")
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield fd
    finally:
        os.close(fd)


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
