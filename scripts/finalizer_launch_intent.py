"""Root-owned, token-bound finalizer launch intent and launcher identity checks."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat

from scripts import finalizer_process_scope


_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_TOKEN = re.compile(r"^[0-9a-f]{64}$")
_MAX_RECORD_BYTES = 4096
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _validate_identity(run_id: str, run_token: str) -> None:
    if (
        not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id)
        or run_id in {".", ".."}
        or not isinstance(run_token, str) or not _TOKEN.fullmatch(run_token)
    ):
        raise ValueError("invalid finalizer launch journal identity")


def _open_state_dir(state_dir: Path, owner_uid: int) -> int:
    path = Path(state_dir)
    if not path.is_absolute() or str(path) != os.path.normpath(os.fspath(path)):
        raise ValueError("finalizer state directory path is not canonical")
    before = path.lstat()
    if not stat.S_ISDIR(before.st_mode) or stat.S_ISLNK(before.st_mode):
        raise ValueError("finalizer state path is not a real directory")
    if before.st_uid != owner_uid or stat.S_IMODE(before.st_mode) != 0o700:
        raise ValueError("finalizer state directory ownership or mode is unsafe")
    fd = os.open(path, _DIR_FLAGS)
    opened = os.fstat(fd)
    named = path.lstat()
    if (
        not stat.S_ISDIR(opened.st_mode)
        or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
        or (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino)
        or opened.st_uid != owner_uid
        or stat.S_IMODE(opened.st_mode) != 0o700
    ):
        os.close(fd)
        raise ValueError("finalizer state directory changed during secure open")
    return fd


def _launcher_identity(pid: int, expected_uid: int, proc_root: Path) -> dict:
    if type(pid) is not int or pid <= 1 or type(expected_uid) is not int or expected_uid <= 0:
        raise ValueError("finalizer launcher PID or UID is invalid")
    process = Path(proc_root) / str(pid)
    try:
        stat_text = (process / "stat").read_text(encoding="ascii")
        status_text = (process / "status").read_text(encoding="ascii")
    except OSError as error:
        raise ValueError("finalizer launcher process identity is unavailable") from error
    close = stat_text.rfind(")")
    if close < 0:
        raise ValueError("finalizer launcher stat record is malformed")
    fields = stat_text[close + 1:].split()
    if len(fields) < 20 or not fields[19].isdecimal():
        raise ValueError("finalizer launcher start-time identity is malformed")
    uid_lines = [line.split() for line in status_text.splitlines() if line.startswith("Uid:")]
    if len(uid_lines) != 1 or len(uid_lines[0]) < 2 or not uid_lines[0][1].isdecimal():
        raise ValueError("finalizer launcher UID identity is malformed")
    actual_uid = int(uid_lines[0][1])
    if actual_uid != expected_uid:
        raise ValueError("finalizer launcher does not belong to the invoking user")
    return {"pid": pid, "start_time_ticks": int(fields[19]), "uid": actual_uid}


def capture_launcher_identity(pid: int, expected_uid: int, proc_root: Path = Path("/proc")) -> dict:
    """Capture a PID/start-time/UID tuple that resists PID reuse."""
    return _launcher_identity(pid, expected_uid, proc_root)


def launcher_identity_alive(identity: dict, proc_root: Path = Path("/proc")) -> bool:
    """Return true only for the same live PID, start time, and real UID."""
    if type(identity) is not dict or set(identity) != {"pid", "start_time_ticks", "uid"}:
        raise ValueError("finalizer launcher identity record is malformed")
    try:
        current = _launcher_identity(identity["pid"], identity["uid"], proc_root)
    except ValueError as error:
        if "process identity is unavailable" in str(error):
            return False
        raise
    return current == identity


def _record_name(run_id: str) -> str:
    # Both ownership and snapshot inventories treat *.json as run journals.
    return f"finalizer-{run_id}.intent"


def _legacy_name(run_id: str) -> str:
    return f"finalizer-{run_id}.json"


def _entry_at(directory_fd: int, name: str):
    try:
        return os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def create_finalizer_launch_intent(
    state_dir: Path,
    run_id: str,
    run_token: str,
    launcher_pid: int,
    launcher_uid: int,
    *,
    owner_uid: int = 0,
    proc_root: Path = Path("/proc"),
) -> dict:
    """Atomically create the one-way root-owned launch intent; never overwrite."""
    _validate_identity(run_id, run_token)
    launcher = capture_launcher_identity(launcher_pid, launcher_uid, proc_root)
    token_digest = hashlib.sha256(run_token.encode("ascii")).hexdigest()
    from scripts.finalizer_process_scope import finalizer_scope_unit

    record = {
        "schema_version": 1,
        "run_id": run_id,
        "token_sha256": token_digest,
        "scope_unit": finalizer_scope_unit(run_id, run_token),
        "launcher": launcher,
        "state": "launch_intent",
    }
    payload = (json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")
    if len(payload) > _MAX_RECORD_BYTES:
        raise ValueError("finalizer launch intent exceeds the record size limit")

    directory_fd = _open_state_dir(state_dir, owner_uid)
    name = _record_name(run_id)
    fd = None
    created_identity = None
    try:
        # Never authorize a second launch after upgrading the helper. Even a
        # dangling symlink or an unrelated journal at this name blocks creation.
        if _entry_at(directory_fd, _legacy_name(run_id)) is not None:
            raise FileExistsError("legacy finalizer name is occupied")
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=directory_fd,
        )
        created = os.fstat(fd)
        created_identity = (created.st_dev, created.st_ino)
        if os.geteuid() == owner_uid:
            os.fchmod(fd, 0o600)
        offset = 0
        while offset < len(payload):
            offset += os.write(fd, payload[offset:])
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.fsync(directory_fd)
    except BaseException:
        if fd is not None:
            os.close(fd)
        # O_EXCL failure means this invocation did not create the file. Never
        # unlink a pre-existing one-way intent. If this invocation did create
        # it, remove only the same inode so a replacement cannot be deleted.
        if created_identity is not None:
            try:
                current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if (current.st_dev, current.st_ino) == created_identity:
                    os.unlink(name, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
        raise
    finally:
        os.close(directory_fd)
    return record


def read_finalizer_launch_intent(
    state_dir: Path,
    run_id: str,
    run_token: str,
    *,
    owner_uid: int = 0,
) -> dict:
    """Read and authenticate the exact protected launch intent for one run."""
    _validate_identity(run_id, run_token)
    directory_fd = _open_state_dir(state_dir, owner_uid)
    fd = None
    try:
        name = _record_name(run_id)
        legacy = _legacy_name(run_id)
        previous = _entry_at(directory_fd, legacy)
        if previous is not None:
            if _entry_at(directory_fd, name) is not None:
                raise ValueError("ambiguous finalizer launch intent records")
            if not stat.S_ISREG(previous.st_mode):
                raise ValueError("legacy finalizer launch intent is not a regular file")
            name = legacy
        try:
            fd = os.open(name, _FILE_FLAGS | os.O_NONBLOCK, dir_fd=directory_fd)
        except FileNotFoundError as error:
            # The watchdog treats FileNotFoundError as proof of no intent.
            if previous is not None:
                raise ValueError("legacy finalizer launch intent disappeared") from error
            raise
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != owner_uid or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > _MAX_RECORD_BYTES
        ):
            raise ValueError("finalizer launch intent file ownership or shape is unsafe")
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, min(1024, _MAX_RECORD_BYTES + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_RECORD_BYTES:
                raise ValueError("finalizer launch intent exceeds the read limit")
            chunks.append(chunk)
        try:
            record = json.loads(b"".join(chunks).decode("ascii"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("finalizer launch intent is not valid canonical JSON") from error
        expected = {
            "schema_version": 1,
            "run_id": run_id,
            "token_sha256": hashlib.sha256(run_token.encode("ascii")).hexdigest(),
            "scope_unit": finalizer_process_scope.finalizer_scope_unit(run_id, run_token),
            "state": "launch_intent",
        }
        if (
            type(record) is not dict
            or set(record) != {"schema_version", "run_id", "token_sha256", "scope_unit", "launcher", "state"}
            or any(record.get(key) != value for key, value in expected.items())
        ):
            raise ValueError("finalizer launch intent does not match the journal identity")
        launcher = record["launcher"]
        if type(launcher) is not dict or set(launcher) != {"pid", "start_time_ticks", "uid"}:
            raise ValueError("finalizer launch intent launcher identity is malformed")
        if (
            type(launcher["pid"]) is not int or launcher["pid"] <= 1
            or type(launcher["start_time_ticks"]) is not int or launcher["start_time_ticks"] <= 0
            or type(launcher["uid"]) is not int or launcher["uid"] <= 0
        ):
            raise ValueError("finalizer launch intent launcher identity is invalid")
        return record
    finally:
        if fd is not None:
            os.close(fd)
        os.close(directory_fd)
