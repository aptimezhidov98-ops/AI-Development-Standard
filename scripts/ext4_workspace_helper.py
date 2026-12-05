"""Privileged ext4 workspace lifecycle primitives.

The helper is deliberately fail-closed. It owns a root-controlled journal and
lock, records kernel identities rather than trusting path names, and never
removes the backing image as part of watchdog cleanup.
"""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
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
    path = Path(os.path.abspath(os.fspath(state_dir)))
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


def write_journal(state_dir: Path, run_id: str, state: dict) -> Path:
    _validate_journal(state)
    name = journal_path(state_dir, run_id).name
    dir_fd = _open_state_dir(state_dir)
    temp_name = "." + name + ".tmp-" + state["run_token"][:12]
    try:
        try:
            os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError("journal already exists")
        fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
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


def update_journal(state_dir: Path, run_id: str, changes: dict) -> dict:
    current = read_journal(state_dir, run_id)
    if not isinstance(changes, dict):
        raise TypeError("journal changes must be a mapping")
    if "schema_version" in changes and changes["schema_version"] != current["schema_version"]:
        raise ValueError("journal schema version is immutable")
    if "run_token" in changes and changes["run_token"] != current["run_token"]:
        raise ValueError("journal run token is immutable")
    updated = dict(current)
    updated.update(changes)
    _validate_journal(updated)
    old_index = _STATE_INDEX[current["state"]]
    new_index = _STATE_INDEX[updated["state"]]
    if updated["state"] != "blocked" and new_index < old_index:
        raise ValueError("journal state regression is not allowed")
    path = journal_path(state_dir, run_id)
    dir_fd = _open_state_dir(state_dir)
    temp_name = "." + path.name + ".update-" + current["run_token"][:12]
    try:
        fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        try:
            payload = (json.dumps(updated, sort_keys=True, separators=(",", ":")) + "\n").encode()
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short journal update write")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.fsync(dir_fd)
    finally:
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


def image_identity(image: Path) -> dict:
    path = Path(image)
    if path.is_symlink():
        raise ValueError("backing image must not be a symlink")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("backing image must be a regular file")
        if os.geteuid() == 0 and info.st_uid != 0:
            raise ValueError("backing image must be root-owned")
        return {"device": info.st_dev, "inode": info.st_ino, "size": info.st_size}
    finally:
        os.close(fd)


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
    if image.is_symlink() or image.exists():
        raise ValueError("backing image destination must be absent")
    image.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(image, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.ftruncate(fd, image_bytes)
        os.fsync(fd)
        created = os.fstat(fd)
        created_identity = {"device": created.st_dev, "inode": created.st_ino}
        # Pass the already-open inode to mkfs. Re-resolving the pathname in
        # the child would permit a rename/replacement race to format another file.
        _run(
            ["/usr/sbin/mkfs.ext4", "-F", "-N", str(max(128, image_bytes // (1024 * 1024))), "-m", "0", f"/proc/self/fd/{fd}"],
            runner,
            pass_fds=(fd,),
        )
        current = os.stat(image, follow_symlinks=False)
        if not stat.S_ISREG(current.st_mode) or (
            current.st_dev, current.st_ino
        ) != (created_identity["device"], created_identity["inode"]):
            raise ValueError("backing image path changed during formatting")
        os.fsync(fd)
    except BaseException:
        # Remove only the path that still names the inode created above.
        # If it was replaced, leave the replacement untouched for inspection.
        try:
            current = os.stat(image, follow_symlinks=False)
            if (
                stat.S_ISREG(current.st_mode)
                and current.st_dev == created_identity["device"]
                and current.st_ino == created_identity["inode"]
            ):
                os.unlink(image)
                parent_fd = os.open(image.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(parent_fd)
                finally:
                    os.close(parent_fd)
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(fd)
    return image_identity(image)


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
