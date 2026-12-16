"""Privileged ext4 workspace primitives and journal lifecycle contract.

This module provides image creation, schema-v5/v6/v7/v8 lifecycle journals and a
shared per-run lock, explicit loop-device allocation/verification, and
explicit-device mount/unmount primitives. Schema-v7 systemd lease creation and
reconciliation live in systemd_lease.py. The watchdog expiry, recovery inspection,
and recovery remount actors are separate modules. Schema-v8 ext4 freeze and
verified snapshot now live in recovery_freeze_snapshot.py. Recovery unmount/detach,
restore/publish orchestration, the full crash-injection matrix, and crash-safe
end-to-end recovery remain incomplete. Do not enable workspace quota or treat
these helpers as production-ready until those stages and adversarial tests pass.
"""
from __future__ import annotations

import ctypes
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import stat
import struct
import subprocess
import tempfile
from contextlib import contextmanager

try:
    from .candidate_scope import candidate_scope_unit
except ImportError:  # Support direct execution from the scripts directory.
    from candidate_scope import candidate_scope_unit


# Linux new mount API syscall numbers (x86-64 and arm64).
_FS_SYSCALLS = {
    "x86_64": {"move_mount": 429, "fsopen": 430, "fsconfig": 431, "fsmount": 432},
    "aarch64": {"move_mount": 429, "fsopen": 430, "fsconfig": 431, "fsmount": 432},
}
_FSOPEN_CLOEXEC = 0x1
_FSCONFIG_SET_STRING = 0x1
_FSCONFIG_CMD_CREATE = 0x6
_FSMOUNT_CLOEXEC = 0x1
_MOUNT_ATTR_NOSUID = 0x2
_MOUNT_ATTR_NODEV = 0x4
_MOVE_MOUNT_F_EMPTY_PATH = 0x4
_MOVE_MOUNT_T_EMPTY_PATH = 0x40
_AT_FDCWD = -100


def _require_root() -> None:
    if os.geteuid() != 0:
        raise PermissionError("ext4 workspace operations require root")


def _syscall(name: str, *args: object) -> int:
    numbers = _FS_SYSCALLS.get(os.uname().machine)
    if numbers is None or name not in numbers:
        raise OSError("the Linux new mount API is unsupported on this architecture")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    converted = []
    for arg in args:
        if isinstance(arg, bytes):
            converted.append(ctypes.c_char_p(arg))
        elif isinstance(arg, int):
            converted.append(ctypes.c_long(arg))
        else:
            raise TypeError("unsupported syscall argument")
    result = libc.syscall(ctypes.c_long(numbers[name]), *converted)
    if result < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), name)
    return int(result)


def _mount_ext4_at_fd(source: str, target_fd: int) -> None:
    """Create an ext4 mount and attach it to the exact directory pinned by target_fd."""
    fs_fd = mount_fd = None
    try:
        fs_fd = _syscall("fsopen", b"ext4", _FSOPEN_CLOEXEC)
        _syscall(
            "fsconfig", fs_fd, _FSCONFIG_SET_STRING, b"source",
            os.fsencode(source), 0,
        )
        _syscall("fsconfig", fs_fd, _FSCONFIG_CMD_CREATE, 0, 0, 0)
        mount_fd = _syscall(
            "fsmount", fs_fd, _FSMOUNT_CLOEXEC,
            _MOUNT_ATTR_NODEV | _MOUNT_ATTR_NOSUID,
        )
        _syscall(
            "move_mount", mount_fd, b"", target_fd, b"",
            _MOVE_MOUNT_F_EMPTY_PATH | _MOVE_MOUNT_T_EMPTY_PATH,
        )
    finally:
        if mount_fd is not None:
            os.close(mount_fd)
        if fs_fd is not None:
            os.close(fs_fd)


def _open_workspace_target(
    target: Path,
    workspace_identity: dict,
    *,
    verify_target_identity: bool = True,
    mounted_owner_uid: int | None = None,
) -> tuple[int, int, tuple[int, int]]:
    """Pin the workspace parent and mountpoint without following path symlinks.

    The recorded target inode identifies the underlying, unmounted directory.
    After mounting, path lookup resolves to the mounted filesystem root, so
    exact-generation unmount callers must rely on the pinned parent and verified
    mount identity instead of comparing that root inode to the hidden directory.
    """
    target = Path(target)
    if (
        not target.is_absolute()
        or str(target) != os.path.abspath(os.fspath(target))
        or target.name in {"", ".", ".."}
    ):
        raise ValueError("mount target must be a canonical absolute directory")
    # Only normal finalization has authenticated the launcher and knows
    # who owns the mounted root. Never apply this to the hidden mountpoint.
    if mounted_owner_uid is not None and (
        verify_target_identity or type(mounted_owner_uid) is not int or mounted_owner_uid <= 0
    ):
        raise ValueError("invalid mounted workspace owner")
    if workspace_identity.get("path") != str(target):
        raise ValueError("mount target does not match the recorded workspace path")
    parent_fd = _open_directory_path(target.parent)
    target_fd = None
    try:
        parent_stat = os.fstat(parent_fd)
        if (parent_stat.st_dev, parent_stat.st_ino) != (
            workspace_identity["parent_device"], workspace_identity["parent_inode"]
        ):
            raise ValueError("workspace parent directory identity changed")
        flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        target_fd = os.open(target.name, flags, dir_fd=parent_fd)
        target_stat = os.fstat(target_fd)
        if not stat.S_ISDIR(target_stat.st_mode):
            raise ValueError("mount target is not a directory")
        has_target_device = "target_device" in workspace_identity
        has_target_inode = "target_inode" in workspace_identity
        if has_target_device != has_target_inode:
            raise ValueError("workspace target identity is incomplete")
        if has_target_device and verify_target_identity and (
            (target_stat.st_dev, target_stat.st_ino)
            != (workspace_identity["target_device"], workspace_identity["target_inode"])
        ):
            raise ValueError("workspace target directory identity changed")
        if mounted_owner_uid is not None:
            if (target_stat.st_uid != mounted_owner_uid
                    or stat.S_IMODE(target_stat.st_mode) != 0o755):
                raise ValueError("mounted workspace must match the verified launcher and prepare mode")
        elif os.geteuid() == 0 and (
            target_stat.st_uid != 0 or stat.S_IMODE(target_stat.st_mode) & 0o022
        ):
            raise ValueError("mount target must be root-owned and not group/world writable")
        named_stat = os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False)
        if (named_stat.st_dev, named_stat.st_ino) != (target_stat.st_dev, target_stat.st_ino):
            raise ValueError("mount target changed while it was being pinned")
        return parent_fd, target_fd, (target_stat.st_dev, target_stat.st_ino)
    except BaseException:
        if target_fd is not None:
            os.close(target_fd)
        os.close(parent_fd)
        raise


def _require_workspace_target_unmounted(target: Path, mountinfo_path: Path) -> None:
    records = _mountinfo_records_for_target(
        Path(mountinfo_path).read_text(encoding="utf-8"), str(target)
    )
    if records:
        raise ValueError("workspace target must be unmounted for identity capture or verification")


def capture_workspace_identity(
    target: Path,
    mountinfo_path: Path = Path("/proc/thread-self/mountinfo"),
) -> dict:
    """Capture the underlying workspace mountpoint identity before first mount."""
    target = Path(target)
    if (
        not target.is_absolute()
        or str(target) != os.path.abspath(os.fspath(target))
        or target.name in {"", ".", ".."}
    ):
        raise ValueError("workspace target must be a canonical absolute directory")
    _require_workspace_target_unmounted(target, mountinfo_path)
    parent_fd = _open_directory_path(target.parent)
    try:
        parent_stat = os.fstat(parent_fd)
        base = {
            "path": str(target),
            "parent_device": parent_stat.st_dev,
            "parent_inode": parent_stat.st_ino,
        }
    finally:
        os.close(parent_fd)
    pinned_parent_fd, target_fd, target_identity = _open_workspace_target(target, base)
    try:
        parent_stat = os.fstat(pinned_parent_fd)
        _require_workspace_target_unmounted(target, mountinfo_path)
        return {
            **base,
            "parent_device": parent_stat.st_dev,
            "parent_inode": parent_stat.st_ino,
            "target_device": target_identity[0],
            "target_inode": target_identity[1],
        }
    finally:
        os.close(target_fd)
        os.close(pinned_parent_fd)


def verify_workspace_identity(
    target: Path,
    expected: dict,
    mountinfo_path: Path = Path("/proc/thread-self/mountinfo"),
) -> dict:
    """Reopen the original unmounted workspace target and verify its inode."""
    required = {
        "path", "parent_device", "parent_inode", "target_device", "target_inode"
    }
    if not isinstance(expected, dict) or set(expected) != required:
        raise ValueError("complete schema-v8 workspace target identity is required")
    _require_workspace_target_unmounted(Path(target), mountinfo_path)
    parent_fd, target_fd, target_identity = _open_workspace_target(target, expected)
    try:
        parent_stat = os.fstat(parent_fd)
        observed = {
            "path": str(Path(target)),
            "parent_device": parent_stat.st_dev,
            "parent_inode": parent_stat.st_ino,
            "target_device": target_identity[0],
            "target_inode": target_identity[1],
        }
        _require_workspace_target_unmounted(Path(target), mountinfo_path)
        if observed != expected:
            raise ValueError("workspace target directory identity changed")
        return observed
    finally:
        os.close(target_fd)
        os.close(parent_fd)


def _umount_pinned_fd(parent_fd: int, target_name: str, umount_fn=None) -> None:
    """Unmount through a pinned parent fd without retaining a busy mount-root fd."""
    if not target_name or target_name in {".", ".."} or "/" in target_name:
        raise ValueError("invalid pinned mountpoint name")
    if umount_fn is None:
        libc = ctypes.CDLL(None, use_errno=True)
        umount_fn = libc.umount2
    path = os.fsencode(f"/proc/self/fd/{parent_fd}/{target_name}")
    result = umount_fn(path, 0)
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), "umount2")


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
    "watchdog_expiry_intent",
    "watchdog_unmount_intent",
    "watchdog_unmounted",
    "watchdog_lease_stop_intent",
    "watchdog_lease_stopped",
    "recovery_required",
    "recovery_inspection_intent",
    "recovery_inspected",
    "recovery_mount_intent",
    "recovery_mounted",
    "recovery_freeze_intent",
    "recovery_frozen",
    "recovery_snapshot_copying",
    "recovery_snapshot_verified",
    "blocked",
)
_STATES_SET = set(_STATES)
# Identity requirements are explicit state sets.  State tuple position is not
# a lifecycle invariant: watchdog/recovery branches are intentionally not
# ordered relative to the normal prepare/finalize path.
_IMAGE_REQUIRED_STATES = _STATES_SET - {"image_create_intent", "blocked"}
_CATEGORY_REQUIRED_STATES = {
    "loop": {
        "recovery_required", "recovery_inspection_intent", "recovery_inspected",
        "recovery_mount_intent", "recovery_mounted", "recovery_freeze_intent",
        "recovery_frozen", "recovery_snapshot_copying", "recovery_snapshot_verified",
        "watchdog_expiry_intent", "watchdog_unmount_intent", "watchdog_unmounted",
        "watchdog_lease_stop_intent", "watchdog_lease_stopped",
        "loop_attached", "mount_intent", "mounted", "lease_armed",
        "lease_stop_intent", "lease_stopped", "freeze_intent", "frozen",
        "snapshot_copying", "snapshot_verified", "unmount_intent", "unmounted",
        "loop_detach_intent", "loop_detached", "restore_displace_intent",
        "workspace_displaced", "restore_publish_intent", "workspace_restored",
        "cleanup_intent", "complete",
    },
    "lease": {
        "recovery_required", "recovery_inspection_intent", "recovery_inspected",
        "recovery_mount_intent", "recovery_mounted", "recovery_freeze_intent",
        "recovery_frozen", "recovery_snapshot_copying", "recovery_snapshot_verified",
        "watchdog_expiry_intent", "watchdog_unmount_intent", "watchdog_unmounted",
        "watchdog_lease_stop_intent", "watchdog_lease_stopped",
        "lease_armed", "lease_stop_intent", "lease_stopped", "freeze_intent",
        "frozen", "snapshot_copying", "snapshot_verified", "unmount_intent",
        "unmounted", "loop_detach_intent", "loop_detached",
        "restore_displace_intent", "workspace_displaced",
        "restore_publish_intent", "workspace_restored", "cleanup_intent",
        "complete",
    },
    "snapshot": {
        "recovery_snapshot_verified",
        "snapshot_verified", "unmount_intent", "unmounted", "loop_detach_intent",
        "loop_detached", "restore_displace_intent", "workspace_displaced",
        "restore_publish_intent", "workspace_restored", "cleanup_intent",
        "complete",
    },
    "displaced": {
        "workspace_displaced", "restore_publish_intent", "workspace_restored",
        "cleanup_intent", "complete",
    },
}
_STATE_TRANSITIONS = {
    "image_create_intent": {"image_created"},
    "image_created": {"filesystem_format_intent"},
    "filesystem_format_intent": {"filesystem_formatted"},
    "filesystem_formatted": {"loop_attach_intent"},
    "loop_attach_intent": {"loop_attached"},
    "loop_attached": {"mount_intent"},
    "mount_intent": {"mounted"},
    "mounted": {"lease_armed"},
    "lease_armed": {"lease_stop_intent", "watchdog_expiry_intent"},
    "lease_stop_intent": {"lease_stopped"},
    "lease_stopped": {"freeze_intent"},
    "freeze_intent": {"frozen"},
    "frozen": {"snapshot_copying"},
    "snapshot_copying": {"snapshot_verified"},
    "snapshot_verified": {"unmount_intent"},
    "unmount_intent": {"unmounted"},
    "unmounted": {"loop_detach_intent"},
    "loop_detach_intent": {"loop_detached"},
    "loop_detached": {"restore_displace_intent"},
    "restore_displace_intent": {"workspace_displaced"},
    "workspace_displaced": {"restore_publish_intent"},
    "restore_publish_intent": {"workspace_restored"},
    "workspace_restored": {"cleanup_intent"},
    "cleanup_intent": {"complete"},
    "watchdog_expiry_intent": {"watchdog_unmount_intent", "watchdog_unmounted"},
    "watchdog_unmount_intent": {"watchdog_unmounted"},
    "watchdog_unmounted": {"watchdog_lease_stop_intent"},
    "watchdog_lease_stop_intent": {"watchdog_lease_stopped"},
    "watchdog_lease_stopped": {"recovery_required"},
    "recovery_required": {"recovery_inspection_intent"},
    "recovery_inspection_intent": {"recovery_inspected"},
    "recovery_inspected": {"recovery_mount_intent"},
    "recovery_mount_intent": {"recovery_mounted"},
    "recovery_mounted": {"recovery_freeze_intent"},
    "recovery_freeze_intent": {"recovery_frozen"},
    "recovery_frozen": {"recovery_snapshot_copying"},
    "recovery_snapshot_copying": {"recovery_snapshot_verified"},
    "recovery_snapshot_verified": {"unmount_intent"},
    "complete": set(), "blocked": set(),
}
_CANDIDATE_STATES = {
    "candidate_launch_intent",
    "candidate_started",
    "candidate_stop_intent",
    "candidate_stopped",
    "watchdog_candidate_stop_intent",
    "watchdog_candidate_stopped",
}
_CANDIDATE_STATES_REQUIRED = {
    "candidate_launch_intent",
    "candidate_started",
    "candidate_stop_intent",
    "candidate_stopped",
    "watchdog_candidate_stop_intent",
    "watchdog_candidate_stopped",
}
_STATES_V6_SET = _STATES_SET | _CANDIDATE_STATES
_STATE_TRANSITIONS_V6 = {
    state: set(targets) for state, targets in _STATE_TRANSITIONS.items()
}
_STATE_TRANSITIONS_V6["lease_armed"].add("candidate_launch_intent")
_STATE_TRANSITIONS_V6["candidate_launch_intent"] = {
    "candidate_started", "candidate_stop_intent", "watchdog_expiry_intent"
}
_STATE_TRANSITIONS_V6["candidate_started"] = {
    "candidate_stop_intent", "watchdog_expiry_intent"
}
_STATE_TRANSITIONS_V6["candidate_stop_intent"] = {
    "candidate_stopped", "watchdog_expiry_intent"
}
_STATE_TRANSITIONS_V6["candidate_stopped"] = {
    "lease_stop_intent", "watchdog_expiry_intent"
}
_STATE_TRANSITIONS_V6["watchdog_expiry_intent"].add(
    "watchdog_candidate_stop_intent"
)
_STATE_TRANSITIONS_V6["lease_stop_intent"].add("watchdog_expiry_intent")
_STATE_TRANSITIONS_V6["watchdog_candidate_stop_intent"] = {
    "watchdog_candidate_stopped"
}
_STATE_TRANSITIONS_V6["watchdog_candidate_stopped"] = {
    "watchdog_unmount_intent"
}
_V6_TO_V5_STATE = {
    "candidate_launch_intent": "lease_armed",
    "candidate_started": "lease_armed",
    "candidate_stop_intent": "lease_armed",
    "candidate_stopped": "lease_armed",
    "watchdog_candidate_stop_intent": "watchdog_expiry_intent",
    "watchdog_candidate_stopped": "watchdog_expiry_intent",
}
# Schema v7 preserves the v6 identity and candidate graph while recording the
# exact watchdog lease identity before any external systemd creation effect.
_STATES_V7_SET = _STATES_V6_SET | {"lease_arm_intent"}
_STATE_TRANSITIONS_V7 = {
    state: set(targets) for state, targets in _STATE_TRANSITIONS_V6.items()
}
_STATE_TRANSITIONS_V7["mounted"] = {"lease_arm_intent"}
_STATE_TRANSITIONS_V7["lease_arm_intent"] = {
    "lease_armed", "watchdog_expiry_intent"
}
_V7_TO_V5_STATE = {
    **_V6_TO_V5_STATE,
    "lease_arm_intent": "lease_armed",
}
# Schema v8 adds immutable identity for the underlying workspace mountpoint.
# Its lifecycle graph and all other identity invariants are exactly v7.
_RECOVERY_ONLY_STATES = {
    "recovery_inspection_intent", "recovery_inspected", "recovery_mount_intent",
    "recovery_mounted", "recovery_freeze_intent", "recovery_frozen",
    "recovery_snapshot_copying", "recovery_snapshot_verified",
}
_STATES_V8_SET = set(_STATES_V7_SET)
_STATE_TRANSITIONS_V8 = {
    state: set(targets) for state, targets in _STATE_TRANSITIONS_V7.items()
}
_V8_TO_V5_STATE = dict(_V7_TO_V5_STATE)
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


def _validate_identity(identity: dict, lifecycle_state: str, run_token: str, journal_revision: int) -> None:
    _require_exact_keys(
        identity,
        {"workspace", "image", "loop", "mount_history", "current_mount", "lease", "snapshot", "displaced"},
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
        if lifecycle_state in _IMAGE_REQUIRED_STATES and not observed_image:
            raise ValueError("image identity is required after image_created")
        if lifecycle_state == "image_create_intent" and observed_image:
            raise ValueError("image identity cannot be observed before image_created")

    history = identity["mount_history"]
    if not isinstance(history, list):
        raise ValueError("mount history must be a list")
    prior_revision = 0
    for index, generation in enumerate(history, start=1):
        _require_exact_keys(
            generation,
            {"generation", "mount_id", "mount_namespace_device", "mount_namespace_inode",
             "observed_revision", "target", "filesystem", "source", "major", "minor"},
            "mount generation",
        )
        if type(generation["generation"]) is not int or generation["generation"] != index:
            raise ValueError("mount generations must be contiguous and append-only")
        if not isinstance(generation["mount_id"], str) or not re.fullmatch(r"[1-9][0-9]*", generation["mount_id"]):
            raise ValueError("invalid mount generation ID")
        for key in ("mount_namespace_device", "mount_namespace_inode"):
            if not _is_int(generation[key]):
                raise ValueError("invalid mount namespace identity")
        revision = generation["observed_revision"]
        if not _is_int(revision) or revision <= prior_revision or revision > journal_revision:
            raise ValueError("mount generation observed revisions must be unique, ordered, and not future")
        prior_revision = revision
        if (
            generation["target"] != workspace["path"]
            or generation["filesystem"] != "ext4"
            or not isinstance(generation["source"], str)
            or not generation["source"]
            or not _is_int(generation["major"])
            or not _is_int(generation["minor"])
        ):
            raise ValueError("invalid mount generation identity")

    history_required = {
        "unmounted", "watchdog_unmounted", "watchdog_lease_stop_intent",
        "watchdog_lease_stopped", "recovery_required", "recovery_inspection_intent",
        "recovery_inspected", "recovery_mount_intent", "recovery_mounted",
        "recovery_freeze_intent", "recovery_frozen", "recovery_snapshot_copying",
        "recovery_snapshot_verified", "loop_detach_intent", "loop_detached",
        "restore_displace_intent", "workspace_displaced", "restore_publish_intent",
        "workspace_restored", "cleanup_intent", "complete",
    }
    if lifecycle_state != "blocked":
        if lifecycle_state == "mount_intent" and history:
            raise ValueError("initial mount intent requires empty mount history")
        if lifecycle_state in history_required and not history:
            raise ValueError("mount history is required after the first observed mount")

    current_mount = identity["current_mount"]
    if current_mount is not None:
        if type(current_mount) is not int or not history or current_mount != len(history):
            raise ValueError("current mount must point to the latest mount generation")
    current_required = {
        "mounted", "lease_armed", "lease_stop_intent", "lease_stopped", "freeze_intent",
        "frozen", "snapshot_copying", "snapshot_verified", "unmount_intent",
        "watchdog_expiry_intent", "watchdog_unmount_intent", "recovery_mounted",
        "recovery_freeze_intent", "recovery_frozen", "recovery_snapshot_copying",
        "recovery_snapshot_verified",
    }
    current_null = {
        "mount_intent", "unmounted", "watchdog_unmounted", "watchdog_lease_stop_intent",
        "watchdog_lease_stopped", "recovery_required", "recovery_inspection_intent",
        "recovery_inspected", "recovery_mount_intent",
    }
    if lifecycle_state != "blocked":
        if lifecycle_state in current_required and current_mount != len(history):
            raise ValueError("current mount must reference the latest generation in this state")
        if lifecycle_state in current_null and current_mount is not None:
            raise ValueError("current mount must be null in this state")

    optional_objects = {
        "loop": {"path", "major", "minor", "backing_device", "backing_inode", "offset", "size_limit"},
        "lease": {"timer_unit", "service_unit", "run_token", "timer_trigger"},
        "snapshot": {"path", "device", "inode"},
        "displaced": {"path", "device", "inode"},
    }
    for category, keys in optional_objects.items():
        value = identity[category]
        if value is not None:
            _require_exact_keys(value, keys, f"{category} identity")
            if category == "loop":
                for key in {"major", "minor", "backing_device", "backing_inode", "offset", "size_limit"}:
                    if not _is_int(value[key]):
                        raise ValueError("invalid loop identity number")
                if not isinstance(value["path"], str) or not re.fullmatch(r"/dev/loop[0-9]+", value["path"]):
                    raise ValueError("invalid loop device path")
                if (
                    value["backing_device"] != image["device"]
                    or value["backing_inode"] != image["inode"]
                    or value["offset"] != 0
                    or value["size_limit"] != image["byte_limit"]
                ):
                    raise ValueError("loop identity does not match the pinned image")
                for generation in history:
                    if (
                        generation["source"] != value["path"]
                        or generation["major"] != value["major"]
                        or generation["minor"] != value["minor"]
                    ):
                        raise ValueError("mount generation does not match the recorded loop identity")
            if category in {"snapshot", "displaced"}:
                if not _is_canonical_absolute_path(value["path"]) or not _is_int(value["device"]) or not _is_int(value["inode"]):
                    raise ValueError(f"invalid {category} identity")
            if category == "lease":
                if (
                    not isinstance(value["timer_unit"], str)
                    or not re.fullmatch(r"[A-Za-z0-9:_.@-]+\.timer", value["timer_unit"])
                    or not isinstance(value["service_unit"], str)
                    or not re.fullmatch(r"[A-Za-z0-9:_.@-]+\.service", value["service_unit"])
                    or value["run_token"] != run_token
                    or value["timer_trigger"] != value["service_unit"]
                ):
                    raise ValueError("invalid or mismatched lease unit-pair identity")
        if lifecycle_state != "blocked":
            required_states = _CATEGORY_REQUIRED_STATES[category]
            optional_intent_states = (
                {"restore_displace_intent"} if category == "displaced" else set()
            )
            if lifecycle_state not in required_states | optional_intent_states and value is not None:
                raise ValueError(f"{category} identity cannot be present before its observation state")
            if lifecycle_state in required_states and value is None:
                raise ValueError(f"{category} identity is required in this lifecycle state")

def _validate_journal_v5(state: dict) -> None:
    keys = {"schema_version", "run_id", "run_token", "created_at", "state", "revision", "identity"}
    _require_exact_keys(state, keys, "journal")
    if type(state["schema_version"]) is not int or state["schema_version"] != 5:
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
    if not isinstance(state["state"], str) or state["state"] not in _STATES_SET:
        raise ValueError("invalid journal lifecycle state")
    if not _is_int(state["revision"]):
        raise ValueError("invalid journal revision")
    if not isinstance(state["identity"], dict):
        raise ValueError("invalid journal identity")
    _validate_identity(state["identity"], state["state"], state["run_token"], state["revision"])


def _validate_candidate_identity(candidate: dict | None, state: dict) -> None:
    lifecycle_state = state["state"]
    required = lifecycle_state in _CANDIDATE_STATES_REQUIRED
    if candidate is None:
        if required:
            raise ValueError("candidate identity is required for this lifecycle state")
        return
    _require_exact_keys(
        candidate,
        {"scope_unit", "argv_sha256", "adapter_id", "launch_intent_revision"},
        "candidate identity",
    )
    expected_unit = candidate_scope_unit(state["run_id"], state["run_token"])
    if (
        not isinstance(candidate["scope_unit"], str)
        or candidate["scope_unit"] != expected_unit
        or len(expected_unit.encode("utf-8")) > 255
    ):
        raise ValueError("candidate scope unit does not match the journal run identity")
    if not isinstance(candidate["argv_sha256"], str) or not re.fullmatch(
        r"[0-9a-f]{64}", candidate["argv_sha256"]
    ):
        raise ValueError("invalid candidate argv digest")
    if not isinstance(candidate["adapter_id"], str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9._-]{0,63}", candidate["adapter_id"]
    ):
        raise ValueError("invalid candidate adapter identifier")
    launch_revision = candidate["launch_intent_revision"]
    if not _is_int(launch_revision) or launch_revision == 0 or launch_revision > state["revision"]:
        raise ValueError("invalid candidate launch-intent revision")
    if lifecycle_state == "candidate_launch_intent" and launch_revision != state["revision"]:
        raise ValueError("candidate launch-intent revision must match the journal revision")
    if lifecycle_state in {"image_create_intent", "image_created", "filesystem_format_intent",
                           "filesystem_formatted", "loop_attach_intent", "loop_attached",
                           "mount_intent", "mounted", "lease_arm_intent", "lease_armed"}:
        raise ValueError("candidate identity cannot exist before candidate launch intent")


def _validate_journal_v6(state: dict) -> None:
    keys = {"schema_version", "run_id", "run_token", "created_at", "state", "revision", "identity"}
    _require_exact_keys(state, keys, "journal")
    if type(state["schema_version"]) is not int or state["schema_version"] != 6:
        raise ValueError("unsupported journal schema")
    if not isinstance(state["identity"], dict):
        raise ValueError("invalid journal identity")
    identity_keys = {
        "workspace", "image", "loop", "mount_history", "current_mount",
        "lease", "snapshot", "displaced", "candidate",
    }
    _require_exact_keys(state["identity"], identity_keys, "journal identity")
    if not isinstance(state["state"], str) or state["state"] not in _STATES_V6_SET:
        raise ValueError("invalid journal lifecycle state")

    # Reuse the complete, security-sensitive v5 validator for every unchanged
    # identity field and lifecycle invariant. Candidate-only states are mapped
    # to their corresponding already-validated mounted/lease-held base state.
    legacy = dict(state)
    legacy["schema_version"] = 5
    legacy["state"] = _V6_TO_V5_STATE.get(state["state"], state["state"])
    legacy["identity"] = {
        key: value for key, value in state["identity"].items() if key != "candidate"
    }
    _validate_journal_v5(legacy)
    _validate_candidate_identity(state["identity"]["candidate"], state)


def _validate_journal_v7(state: dict) -> None:
    keys = {"schema_version", "run_id", "run_token", "created_at", "state", "revision", "identity"}
    _require_exact_keys(state, keys, "journal")
    if type(state["schema_version"]) is not int or state["schema_version"] != 7:
        raise ValueError("unsupported journal schema")
    if not isinstance(state["identity"], dict):
        raise ValueError("invalid journal identity")
    identity_keys = {
        "workspace", "image", "loop", "mount_history", "current_mount",
        "lease", "snapshot", "displaced", "candidate",
    }
    _require_exact_keys(state["identity"], identity_keys, "journal identity")
    if not isinstance(state["state"], str) or state["state"] not in _STATES_V7_SET:
        raise ValueError("invalid journal lifecycle state")

    # The v7 lease identity is already durable at lease_arm_intent. Map that
    # intent to the existing lease-held invariant for all unchanged fields.
    legacy = dict(state)
    legacy["schema_version"] = 5
    legacy["state"] = _V7_TO_V5_STATE.get(state["state"], state["state"])
    legacy["identity"] = {
        key: value for key, value in state["identity"].items() if key != "candidate"
    }
    _validate_journal_v5(legacy)
    _validate_candidate_identity(state["identity"]["candidate"], state)


def _validate_journal_v8(state: dict) -> None:
    keys = {"schema_version", "run_id", "run_token", "created_at", "state", "revision", "identity"}
    _require_exact_keys(state, keys, "journal")
    if type(state["schema_version"]) is not int or state["schema_version"] != 8:
        raise ValueError("unsupported journal schema")
    if not isinstance(state["identity"], dict):
        raise ValueError("invalid journal identity")
    identity_keys = {
        "workspace", "image", "loop", "mount_history", "current_mount",
        "lease", "snapshot", "displaced", "candidate",
    }
    _require_exact_keys(state["identity"], identity_keys, "journal identity")
    workspace = state["identity"]["workspace"]
    _require_exact_keys(
        workspace,
        {"path", "parent_device", "parent_inode", "target_device", "target_inode"},
        "workspace identity",
    )
    if not _is_int(workspace["target_device"]) or not _is_int(workspace["target_inode"]):
        raise ValueError("invalid workspace target identity")

    # Reuse the complete v7 validator without weakening its exact schemas.
    # Only the two v8-only workspace identity fields are projected out.
    legacy = dict(state)
    legacy["schema_version"] = 7
    legacy_identity = dict(state["identity"])
    legacy_workspace = dict(workspace)
    legacy_workspace.pop("target_device")
    legacy_workspace.pop("target_inode")
    legacy_identity["workspace"] = legacy_workspace
    legacy["identity"] = legacy_identity
    _validate_journal_v7(legacy)


def _validate_journal(state: dict) -> None:
    if not isinstance(state, dict):
        raise ValueError("invalid journal fields")
    version = state.get("schema_version")
    if type(version) is not int:
        raise ValueError("unsupported journal schema")
    if version == 5:
        _validate_journal_v5(state)
    elif version == 6:
        _validate_journal_v6(state)
    elif version == 7:
        _validate_journal_v7(state)
    elif version == 8:
        _validate_journal_v8(state)
    else:
        raise ValueError("unsupported journal schema")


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


def _open_workspace_ownership_lock(dir_fd: int) -> int:
    """Open the stable state-directory-wide lock used for workspace reservations."""
    name = ".workspace-ownership.lock"
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(name, flags | os.O_EXCL, 0o600, dir_fd=dir_fd)
    except FileExistsError:
        fd = os.open(name, flags, dir_fd=dir_fd)
    else:
        os.fsync(dir_fd)
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) & 0o077
        or (os.geteuid() == 0 and info.st_uid != 0)
    ):
        os.close(fd)
        raise ValueError("workspace ownership lock must be a private root-owned regular file")
    return fd


@contextmanager
def workspace_ownership_lock(state_dir: Path, blocking: bool = False):
    """Serialize journal inventory and initial workspace/image reservations.

    Lock order is always ownership lock, then per-run lifecycle lock. Existing
    journal identity paths are immutable, so initial journal creation is the
    only operation that can introduce a new workspace/image owner.
    """
    dir_fd = _open_state_dir(state_dir)
    lock_fd = None
    try:
        lock_fd = _open_workspace_ownership_lock(dir_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield dir_fd
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        os.close(dir_fd)


def workspace_owners_at(dir_fd: int, exclude_run_id: str | None = None) -> list[dict]:
    """Return all non-complete journal owners; malformed inventory fails closed."""
    owners = []
    for name in sorted(os.listdir(dir_fd)):
        if not name.endswith(".json"):
            continue
        # Recovery snapshot manifests are protected metadata, not run journals.
        if name.endswith(".recovery-snapshot-manifest.json"):
            continue
        run_id = name[:-5]
        if not _RUN_ID.fullmatch(run_id) or run_id in {".", ".."}:
            raise ValueError("workspace ownership inventory contains an invalid journal name")
        journal = _read_journal_at(dir_fd, run_id)
        if run_id == exclude_run_id or journal["state"] == "complete":
            continue
        identity = journal["identity"]
        workspace = identity["workspace"]["path"]
        image = identity["image"]["path"]
        if not isinstance(workspace, str) or not isinstance(image, str):
            raise ValueError("workspace ownership inventory has incomplete paths")
        workspace_identity = identity["workspace"]
        image_identity = identity["image"]
        owners.append({
            "run_id": run_id,
            "state": journal["state"],
            "workspace": workspace,
            "workspace_parent": (workspace_identity["parent_device"], workspace_identity["parent_inode"]),
            "workspace_target": (
                workspace_identity.get("target_device"), workspace_identity.get("target_inode")
            ) if "target_device" in workspace_identity else None,
            "image": image,
            "image_parent": (image_identity["parent_device"], image_identity["parent_inode"]),
            "image_file": (
                image_identity["device"], image_identity["inode"]
            ) if image_identity["device"] is not None else None,
        })
    return owners


def assert_workspace_unowned(
    dir_fd: int,
    run_id: str,
    workspace_path: str,
    image_path: str,
    workspace_identity: dict | None = None,
    image_identity: dict | None = None,
) -> None:
    """Reject path, directory-entry, or inode aliases held by another run."""
    if not isinstance(workspace_path, str) or not isinstance(image_path, str):
        raise ValueError("workspace and image paths are required for ownership reservation")
    workspace_identity = workspace_identity or {}
    image_identity = image_identity or {}
    requested = (
        {
            "path": workspace_path,
            "parent": (workspace_identity.get("parent_device"), workspace_identity.get("parent_inode"))
            if all(key in workspace_identity for key in ("parent_device", "parent_inode")) else None,
            "object": (workspace_identity.get("target_device"), workspace_identity.get("target_inode"))
            if all(key in workspace_identity for key in ("target_device", "target_inode")) else None,
        },
        {
            "path": image_path,
            "parent": (image_identity.get("parent_device"), image_identity.get("parent_inode"))
            if all(key in image_identity for key in ("parent_device", "parent_inode")) else None,
            "object": (image_identity.get("device"), image_identity.get("inode"))
            if image_identity.get("device") is not None and image_identity.get("inode") is not None else None,
        },
    )
    for owner in workspace_owners_at(dir_fd, exclude_run_id=run_id):
        existing = (
            {"path": owner["workspace"], "parent": owner["workspace_parent"], "object": owner["workspace_target"]},
            {"path": owner["image"], "parent": owner["image_parent"], "object": owner["image_file"]},
        )
        for requested_entry in requested:
            for existing_entry in existing:
                same_path = requested_entry["path"] == existing_entry["path"]
                same_directory_entry = (
                    requested_entry["parent"] is not None
                    and requested_entry["parent"] == existing_entry["parent"]
                    and Path(requested_entry["path"]).name == Path(existing_entry["path"]).name
                )
                same_inode = (
                    requested_entry["object"] is not None
                    and requested_entry["object"] == existing_entry["object"]
                )
                if same_path or same_directory_entry or same_inode:
                    raise ValueError("workspace or backing image path/identity is already reserved by another run")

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
    """Create an explicit schema-v5 through schema-v8 journal under the shared run lock."""
    journal_path(state_dir, run_id)
    if (
        not isinstance(state, dict)
        or state.get("run_id") != run_id
        or state.get("schema_version") not in {5, 6, 7, 8}
        or state.get("state") != "image_create_intent"
        or state.get("revision") != 0
    ):
        raise ValueError("initial journal must start at image_create_intent with revision zero")
    _validate_journal(state)
    with workspace_ownership_lock(state_dir) as ownership_dir_fd:
        assert_workspace_unowned(
            ownership_dir_fd,
            run_id,
            state["identity"]["workspace"]["path"],
            state["identity"]["image"]["path"],
            state["identity"]["workspace"],
            state["identity"]["image"],
        )
        with _locked_state_dir(state_dir, run_id) as (dir_fd, _):
            _write_journal_locked(dir_fd, run_id, state, initial=True)
    return journal_path(state_dir, run_id)


def create_initial_workspace_journal(
    state_dir: Path,
    run_id: str,
    workspace: Path,
    image: Path,
    byte_limit: int,
    inode_limit: int,
    *,
    run_token: str | None = None,
    created_at: str | None = None,
    workspace_identity_capturer=capture_workspace_identity,
) -> dict:
    """Capture and durably persist schema-v8 target identity before image or mount creation.

    This is the trusted constructor for a new ext4 workspace lifecycle journal.
    It creates no image, loop device, filesystem, mount, lease, or candidate
    process. The caller must create the unmounted workspace directory first.
    """
    journal_path(state_dir, run_id)
    if type(byte_limit) is not int or not 16 * 1024 * 1024 <= byte_limit <= 16 * 1024 * 1024 * 1024:
        raise ValueError("workspace backing-image byte limit must be from 16 MiB to 16 GiB")
    if type(inode_limit) is not int or not 128 <= inode_limit <= 1_000_000:
        raise ValueError("workspace backing-image inode limit must be from 128 to 1000000")
    token = run_token if run_token is not None else secrets.token_hex(32)
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ValueError("run token must be exactly 64 lowercase hexadecimal characters")

    workspace_path = Path(workspace)
    image_path = Path(image)
    if ".." in workspace_path.parts or ".." in image_path.parts:
        raise ValueError("workspace and backing image paths must not contain parent traversal")
    workspace_path = Path(os.path.abspath(os.fspath(workspace_path)))
    image_path = Path(os.path.abspath(os.fspath(image_path)))
    if (
        not workspace_path.is_absolute()
        or workspace_path.name in {"", ".", ".."}
        or not image_path.is_absolute()
        or image_path.name in {"", ".", ".."}
    ):
        raise ValueError("workspace and backing image paths must be canonical absolute paths")
    if (
        workspace_path == image_path
        or workspace_path in image_path.parents
        or image_path in workspace_path.parents
    ):
        raise ValueError("workspace and backing image must not be nested or overlap")

    workspace_identity = workspace_identity_capturer(workspace_path)
    if (
        not isinstance(workspace_identity, dict)
        or workspace_identity.get("path") != str(workspace_path)
        or set(workspace_identity) != {
            "path", "parent_device", "parent_inode", "target_device", "target_inode"
        }
    ):
        raise ValueError("workspace identity capture returned an invalid schema-v8 identity")

    image_parent_fd = _open_directory_path(image_path.parent)
    try:
        parent_info = os.fstat(image_parent_fd)
        try:
            os.stat(image_path.name, dir_fd=image_parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("backing image destination must be absent before journal creation")
        image_parent_identity = {
            "parent_device": parent_info.st_dev,
            "parent_inode": parent_info.st_ino,
        }
    finally:
        os.close(image_parent_fd)

    from datetime import datetime, timezone
    timestamp = created_at or datetime.now(timezone.utc).isoformat()
    state = {
        "schema_version": 8,
        "run_id": run_id,
        "run_token": token,
        "created_at": timestamp,
        "state": "image_create_intent",
        "revision": 0,
        "identity": {
            "workspace": workspace_identity,
            "image": {
                "path": str(image_path),
                **image_parent_identity,
                "device": None,
                "inode": None,
                "size": None,
                "byte_limit": byte_limit,
                "inode_limit": inode_limit,
            },
            "loop": None,
            "mount_history": [],
            "current_mount": None,
            "lease": None,
            "snapshot": None,
            "displaced": None,
            "candidate": None,
        },
    }
    write_journal(state_dir, run_id, state)
    persisted = read_journal(state_dir, run_id)
    if persisted != state:
        raise RuntimeError("initial schema-v8 workspace journal was not durably verified")
    return persisted


def _merge_identity(current: dict, updates: dict, new_state: str) -> dict:
    if not isinstance(updates, dict) or not updates:
        raise ValueError("identity updates must be a non-empty mapping")
    allowed_stage = {
        "image": {"image_created"},
        "loop": {"loop_attached"},
        "lease": {"lease_arm_intent", "lease_armed"},
        "snapshot": {"snapshot_verified", "recovery_snapshot_verified"},
        "displaced": {"restore_displace_intent", "workspace_displaced"},
        "candidate": {"candidate_launch_intent"},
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
        if new_state not in allowed_stage[category]:
            raise ValueError(
                f"{category} identity can only be recorded at one of {sorted(allowed_stage[category])}"
            )
        if category == "image":
            if not isinstance(value, dict) or set(value) != {"device", "inode", "size"}:
                raise ValueError("image observation must contain device, inode, and size")
            merged[category].update(value)
        else:
            merged[category] = value
    return merged


def _record_mount_at(
    dir_fd: int, run_id: str, expected_state: str, new_state: str, observation: dict
) -> dict:
    current = _read_journal_at(dir_fd, run_id)
    if current["state"] != expected_state:
        raise ValueError("journal state changed; expected state mismatch")
    if (expected_state, new_state) not in {
        ("mount_intent", "mounted"),
        ("recovery_mount_intent", "recovery_mounted"),
    }:
        raise ValueError("invalid verified mount operation")
    identity = current["identity"]
    history = identity["mount_history"]
    if expected_state == "mount_intent":
        if history or identity["current_mount"] is not None:
            raise ValueError("initial mount requires empty history and null current mount")
    elif not history or identity["current_mount"] is not None:
        raise ValueError("recovery mount requires prior history and a verified unmounted state")
    if expected_state == "recovery_mount_intent" and current["schema_version"] != 8:
        raise ValueError("recovery mount generation requires schema v8 workspace target identity")
    required = {
        "mount_id", "mount_namespace_device", "mount_namespace_inode",
        "target", "filesystem", "source", "major", "minor",
    }
    if not isinstance(observation, dict) or not required.issubset(observation):
        raise ValueError("verified mount observation is incomplete")
    generation = {
        "generation": len(history) + 1,
        "mount_id": observation["mount_id"],
        "mount_namespace_device": observation["mount_namespace_device"],
        "mount_namespace_inode": observation["mount_namespace_inode"],
        "observed_revision": current["revision"] + 1,
        "target": observation["target"],
        "filesystem": observation["filesystem"],
        "source": observation["source"],
        "major": observation["major"],
        "minor": observation["minor"],
    }
    updated = json.loads(json.dumps(current))
    updated["state"] = new_state
    updated["revision"] = current["revision"] + 1
    updated["identity"]["mount_history"].append(generation)
    updated["identity"]["current_mount"] = generation["generation"]
    _validate_journal(updated)
    _write_journal_locked(dir_fd, run_id, updated)
    return updated


def _record_verified_unmount_at(
    dir_fd: int, run_id: str, expected_state: str, new_state: str
) -> dict:
    current = _read_journal_at(dir_fd, run_id)
    if current["state"] != expected_state:
        raise ValueError("journal state changed; expected state mismatch")
    if (expected_state, new_state) not in {
        ("unmount_intent", "unmounted"),
        ("watchdog_unmount_intent", "watchdog_unmounted"),
        ("watchdog_expiry_intent", "watchdog_unmounted"),
    }:
        raise ValueError("invalid verified unmount operation")
    identity = current["identity"]
    history = identity["mount_history"]
    if not history or identity["current_mount"] != len(history):
        raise ValueError("verified unmount requires the latest current mount")
    updated = json.loads(json.dumps(current))
    updated["state"] = new_state
    updated["revision"] = current["revision"] + 1
    updated["identity"]["current_mount"] = None
    _validate_journal(updated)
    _write_journal_locked(dir_fd, run_id, updated)
    return updated


def _transition_journal_at(
    dir_fd: int,
    run_id: str,
    expected_state: str,
    new_state: str,
    identity_updates: dict | None = None,
) -> dict:
    if (
        not isinstance(expected_state, str)
        or expected_state not in _STATES_V7_SET
        or not isinstance(new_state, str)
        or new_state not in _STATES_V7_SET
    ):
        raise ValueError("unknown lifecycle state")
    current = _read_journal_at(dir_fd, run_id)
    is_v6 = current["schema_version"] == 6
    is_v7 = current["schema_version"] == 7
    is_v8 = current["schema_version"] == 8
    supports_candidate = is_v6 or is_v7 or is_v8
    if not is_v8 and (
        new_state in _RECOVERY_ONLY_STATES
        or (expected_state in _RECOVERY_ONLY_STATES and new_state != "blocked")
    ):
        raise ValueError("workspace recovery inspection and remount require schema v8 target identity")
    if not supports_candidate and (expected_state in _CANDIDATE_STATES or new_state in _CANDIDATE_STATES):
        raise ValueError("candidate lifecycle requires schema v6, v7, or v8")
    if current["state"] != expected_state:
        raise ValueError("journal state changed; expected state mismatch")
    if (expected_state, new_state) in {
        ("mount_intent", "mounted"),
        ("recovery_mount_intent", "recovery_mounted"),
        ("unmount_intent", "unmounted"),
        ("watchdog_unmount_intent", "watchdog_unmounted"),
        ("watchdog_expiry_intent", "watchdog_unmounted"),
    }:
        raise ValueError("mount identity transitions require a dedicated verified journal operation")
    if expected_state in {"complete", "blocked"}:
        raise ValueError("terminal journal state cannot transition")
    if supports_candidate and expected_state == "watchdog_expiry_intent":
        has_candidate = current["identity"]["candidate"] is not None
        if new_state == "watchdog_unmount_intent" and has_candidate:
            raise ValueError("candidate scope must be quiesced before watchdog unmount")
        if new_state == "watchdog_candidate_stop_intent" and not has_candidate:
            raise ValueError("watchdog candidate stop requires candidate identity")
    transitions = (
        _STATE_TRANSITIONS_V8 if is_v8
        else _STATE_TRANSITIONS_V7 if is_v7
        else _STATE_TRANSITIONS_V6 if is_v6
        else _STATE_TRANSITIONS
    )
    if new_state != "blocked" and new_state not in transitions[expected_state]:
        raise ValueError("invalid lifecycle transition")
    if (is_v7 or is_v8) and identity_updates is not None and "lease" in identity_updates and new_state != "lease_arm_intent":
        raise ValueError("schema-v7/v8 lease identity must be persisted at lease_arm_intent")
    updated = dict(current)
    updated["state"] = new_state
    updated["revision"] = current["revision"] + 1
    if identity_updates is not None:
        updated["identity"] = _merge_identity(current["identity"], identity_updates, new_state)
    _validate_journal(updated)
    _write_journal_locked(dir_fd, run_id, updated)
    return updated


class LifecycleSession:
    """Journal operations performed while one per-run lifecycle lock stays held."""

    def __init__(self, dir_fd: int, run_id: str, state_dir: Path | None = None):
        self._dir_fd = dir_fd
        self._run_id = run_id
        self._state_dir = Path(state_dir) if state_dir is not None else None

    def read(self) -> dict:
        return _read_journal_at(self._dir_fd, self._run_id)

    def record_initial_mount(self, observation: dict) -> dict:
        return _record_mount_at(
            self._dir_fd, self._run_id, "mount_intent", "mounted", observation
        )

    def record_recovery_mount(self, observation: dict) -> dict:
        return _record_mount_at(
            self._dir_fd, self._run_id, "recovery_mount_intent", "recovery_mounted", observation
        )

    def record_verified_unmount(self, expected_state: str, new_state: str) -> dict:
        return _record_verified_unmount_at(
            self._dir_fd, self._run_id, expected_state, new_state
        )

    def transition(
        self,
        expected_state: str,
        new_state: str,
        identity_updates: dict | None = None,
    ) -> dict:
        return _transition_journal_at(
            self._dir_fd, self._run_id, expected_state, new_state, identity_updates
        )


@contextmanager
def lifecycle_session(state_dir: Path, run_id: str, blocking: bool = False):
    """Hold the shared per-run lock across a complete actor critical section.

    Actors must use the yielded session for journal reads/transitions; calling
    the public transition_journal from inside this context would reacquire the
    non-reentrant flock and is intentionally not supported.
    """
    journal_path(state_dir, run_id)
    with _locked_state_dir(state_dir, run_id, blocking=blocking) as (dir_fd, _):
        yield LifecycleSession(dir_fd, run_id, state_dir)


def resume_initial_image_creation(
    state_dir: Path,
    run_id: str,
    workspace: Path,
    image: Path,
    byte_limit: int,
    inode_limit: int,
) -> dict:
    """Resume only an image-create intent whose final image path is still absent.

    A present image with no journaled inode is ambiguous: it may be the result
    of a process death after allocation, or an unrelated file. It is never
    adopted, unlinked, or overwritten by this recovery path.
    """
    workspace = Path(os.path.abspath(os.fspath(workspace)))
    image = Path(os.path.abspath(os.fspath(image)))
    if (
        type(byte_limit) is not int
        or type(inode_limit) is not int
        or not 16 * 1024 * 1024 <= byte_limit <= 16 * 1024 * 1024 * 1024
        or not 128 <= inode_limit <= 1_000_000
    ):
        raise ValueError("invalid initial image recovery bounds")

    with workspace_ownership_lock(state_dir) as ownership_dir_fd:
        with lifecycle_session(state_dir, run_id) as session:
            journal = session.read()
            if journal.get("schema_version") != 8 or journal.get("run_id") != run_id:
                raise ValueError("initial image recovery requires the exact schema-v8 run journal")
            if journal.get("state") != "image_create_intent":
                raise ValueError("journal is not at the initial image-create intent boundary")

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
                raise ValueError("initial image recovery request differs from the durable journal")

            verify_workspace_identity(workspace, workspace_record)
            assert_workspace_unowned(
                ownership_dir_fd,
                run_id,
                str(workspace),
                str(image),
                workspace_record,
                image_record,
            )

            parent_fd = _open_directory_path(image.parent)
            try:
                parent_info = os.fstat(parent_fd)
                if (parent_info.st_dev, parent_info.st_ino) != (
                    image_record["parent_device"], image_record["parent_inode"]
                ):
                    raise ValueError("backing image parent directory identity changed")
                try:
                    os.stat(image.name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise ValueError(
                        "unrecorded backing image exists at image_create_intent; "
                        "preserving ambiguous artifact without adoption or deletion"
                    )
            finally:
                os.close(parent_fd)

            created_identity = create_sparse_image(image, byte_limit)
            if (
                not isinstance(created_identity, dict)
                or set(created_identity) != {"device", "inode", "size"}
                or created_identity["size"] != byte_limit
            ):
                raise ValueError("sparse image creation returned an invalid identity")
            updated = session.transition(
                "image_create_intent", "image_created",
                {"image": created_identity},
            )
            if (
                updated.get("state") != "image_created"
                or updated.get("identity", {}).get("image", {}).get("device")
                != created_identity["device"]
                or updated.get("identity", {}).get("image", {}).get("inode")
                != created_identity["inode"]
                or updated.get("identity", {}).get("image", {}).get("size")
                != byte_limit
            ):
                raise RuntimeError("recovered image identity was not durably verified")
            return updated



def resume_initial_formatting(
    state_dir: Path,
    run_id: str,
    workspace: Path,
    image: Path,
    byte_limit: int,
    inode_limit: int,
) -> dict:
    """Advance a durable format intent only when the exact image is already valid ext4.

    Formatting is never repeated after an interrupted mkfs: a partially formatted
    or otherwise unverifiable image remains untouched for explicit inspection.
    """
    workspace = Path(os.path.abspath(os.fspath(workspace)))
    image = Path(os.path.abspath(os.fspath(image)))
    if (
        type(byte_limit) is not int
        or type(inode_limit) is not int
        or not 16 * 1024 * 1024 <= byte_limit <= 16 * 1024 * 1024 * 1024
        or not 128 <= inode_limit <= 1_000_000
    ):
        raise ValueError("invalid initial format recovery bounds")

    with workspace_ownership_lock(state_dir) as ownership_dir_fd:
        with lifecycle_session(state_dir, run_id) as session:
            journal = session.read()
            if journal.get("schema_version") != 8 or journal.get("run_id") != run_id:
                raise ValueError("initial format recovery requires the exact schema-v8 run journal")
            if journal.get("state") != "filesystem_format_intent":
                raise ValueError("journal is not at the initial filesystem-format intent boundary")

            identity = journal["identity"]
            workspace_record = identity["workspace"]
            image_record = identity["image"]
            if (
                workspace_record.get("path") != str(workspace)
                or image_record.get("path") != str(image)
                or image_record.get("byte_limit") != byte_limit
                or image_record.get("inode_limit") != inode_limit
                or any(image_record.get(key) is None for key in ("device", "inode", "size"))
                or image_record.get("size") != byte_limit
                or identity.get("loop") is not None
                or identity.get("mount_history") != []
                or identity.get("current_mount") is not None
                or identity.get("lease") is not None
                or identity.get("snapshot") is not None
                or identity.get("displaced") is not None
            ):
                raise ValueError("initial format recovery request differs from the durable journal")

            verify_workspace_identity(workspace, workspace_record)
            assert_workspace_unowned(
                ownership_dir_fd,
                run_id,
                str(workspace),
                str(image),
                workspace_record,
                image_record,
            )
            verify_image_identity(image, image_record)
            verified = verify_formatted_image(image, image_record, inode_limit)
            if (
                not isinstance(verified, dict)
                or verified.get("filesystem") != "ext4"
                or verified.get("image_bytes") != byte_limit
                or verified.get("inode_count") != inode_limit
                or verified.get("reserved_blocks") != 0
            ):
                raise ValueError(
                    "existing image does not satisfy the exact ext4 format contract; "
                    "preserving ambiguous artifact without reformatting"
                )

            updated = session.transition(
                "filesystem_format_intent", "filesystem_formatted"
            )
            if (
                updated.get("state") != "filesystem_formatted"
                or updated.get("identity", {}).get("image") != image_record
            ):
                raise RuntimeError("recovered filesystem-format state was not durably verified")
            return updated


def _public_mount_operation(
    state_dir: Path, run_id: str, expected_state: str, new_state: str, observation: dict
) -> dict:
    journal_path(state_dir, run_id)
    with _locked_state_dir(state_dir, run_id) as (dir_fd, _):
        return _record_mount_at(dir_fd, run_id, expected_state, new_state, observation)


def record_initial_mount(state_dir: Path, run_id: str, observation: dict) -> dict:
    return _public_mount_operation(state_dir, run_id, "mount_intent", "mounted", observation)


def record_recovery_mount(state_dir: Path, run_id: str, observation: dict) -> dict:
    return _public_mount_operation(
        state_dir, run_id, "recovery_mount_intent", "recovery_mounted", observation
    )


def record_verified_unmount(
    state_dir: Path, run_id: str, expected_state: str, new_state: str
) -> dict:
    journal_path(state_dir, run_id)
    with _locked_state_dir(state_dir, run_id) as (dir_fd, _):
        return _record_verified_unmount_at(dir_fd, run_id, expected_state, new_state)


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
    with _locked_state_dir(state_dir, run_id, blocking=blocking) as (dir_fd, _):
        return _transition_journal_at(
            dir_fd, run_id, expected_state, new_state, identity_updates
        )


# Linux loop-device ioctls from linux/loop.h. LOOP_CONFIGURE is intentionally
# required: this implementation does not fall back to a racy SET_FD sequence.
_LOOP_CTL_GET_FREE = 0x4C82
_LOOP_CLR_FD = 0x4C01
_LOOP_GET_STATUS64 = 0x4C05
_LOOP_CONFIGURE = 0x4C0A
_LOOP_INFO64 = struct.Struct("<QQQQQIIII64s64s32sQQ")
_LOOP_CONFIG_SIZE = 8 + _LOOP_INFO64.size + 64


def _build_loop_config(image_fd: int, size_limit: int) -> bytearray:
    if not _is_int(image_fd) or not _is_int(size_limit) or size_limit == 0:
        raise ValueError("invalid loop configuration")
    info = _LOOP_INFO64.pack(
        0, 0, 0, 0, size_limit,  # device, inode, rdevice, offset, sizelimit
        0, 0, 0, 0,              # number, encryption, key size, flags
        b"", b"", b"", 0, 0,
    )
    payload = bytearray(struct.pack("<II", image_fd, 0) + info + (b"\0" * 64))
    if len(payload) != _LOOP_CONFIG_SIZE:
        raise AssertionError("unexpected loop_config ABI size")
    return payload


def _decode_loop_status(payload: bytes | bytearray) -> dict:
    if len(payload) != _LOOP_INFO64.size:
        raise ValueError("invalid LOOP_GET_STATUS64 response size")
    fields = _LOOP_INFO64.unpack(payload)
    return {
        "backing_device": fields[0],
        "backing_inode": fields[1],
        "offset": fields[3],
        "size_limit": fields[4],
        "number": fields[5],
        "flags": fields[8],
    }


class LoopDeviceAttachment:
    """An explicitly configured loop device whose descriptor stays open."""

    def __init__(self, path: Path, major: int, minor: int, fd: int, image_path: Path, image_identity: dict):
        self.path = str(path)
        self.major = major
        self.minor = minor
        self.fd = fd
        self.image_path = str(image_path)
        self.image_identity = dict(image_identity)

    def journal_identity(self) -> dict:
        return {
            "path": self.path,
            "major": self.major,
            "minor": self.minor,
            "backing_device": self.image_identity["device"],
            "backing_inode": self.image_identity["inode"],
            "offset": 0,
            "size_limit": self.image_identity["size"],
        }

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        if self.fd is None:
            raise ValueError("loop device descriptor is closed")
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()


def _verify_loop_sysfs(attachment: LoopDeviceAttachment, sysfs_root: Path) -> None:
    loop_name = Path(attachment.path).name
    loop_dir = Path(sysfs_root) / "block" / loop_name / "loop"
    block_dir = loop_dir.parent
    try:
        device = (block_dir / "dev").read_text(encoding="ascii").strip()
        backing_file = (loop_dir / "backing_file").read_text(encoding="utf-8").strip()
        offset = int((loop_dir / "offset").read_text(encoding="ascii").strip())
        size_limit = int((loop_dir / "sizelimit").read_text(encoding="ascii").strip())
        major_text, minor_text = device.split(":", 1)
        major, minor = int(major_text), int(minor_text)
    except (OSError, ValueError) as error:
        raise ValueError("loop sysfs identity is unavailable or malformed") from error
    if (
        (major, minor) != (attachment.major, attachment.minor)
        or backing_file != attachment.image_path
        or offset != 0
        or size_limit != attachment.image_identity["size"]
    ):
        raise ValueError("loop sysfs identity does not match the pinned image")


def verify_loop_attachment(
    attachment: LoopDeviceAttachment,
    expected_image: dict,
    sysfs_root: Path = Path("/sys"),
    ioctl_fn=None,
    fstat_fn=None,
) -> dict:
    ioctl_fn = ioctl_fn or fcntl.ioctl
    fstat_fn = fstat_fn or os.fstat
    if not isinstance(attachment, LoopDeviceAttachment) or attachment.fd is None:
        raise ValueError("an open loop-device attachment is required")
    if any(attachment.image_identity.get(key) != expected_image.get(key) for key in ("device", "inode", "size")):
        raise ValueError("loop attachment image identity changed")
    device_stat = fstat_fn(attachment.fd)
    if not stat.S_ISBLK(device_stat.st_mode):
        raise ValueError("loop descriptor is no longer a block device")
    if (os.major(device_stat.st_rdev), os.minor(device_stat.st_rdev)) != (attachment.major, attachment.minor):
        raise ValueError("loop device major/minor identity changed")
    payload = bytearray(_LOOP_INFO64.size)
    ioctl_fn(attachment.fd, _LOOP_GET_STATUS64, payload, True)
    status = _decode_loop_status(payload)
    expected = {
        "backing_device": expected_image["device"],
        "backing_inode": expected_image["inode"],
        "offset": 0,
        "size_limit": expected_image["size"],
    }
    if any(status[key] != value for key, value in expected.items()):
        raise ValueError("kernel loop status does not match the pinned image")
    if status["number"] != int(Path(attachment.path).name.removeprefix("loop")) or status["flags"] != 0:
        raise ValueError("kernel loop number or flags changed")
    _verify_loop_sysfs(attachment, sysfs_root)
    return attachment.journal_identity()


def attach_loop_device(
    image: Path,
    expected_image: dict,
    dev_root: Path = Path("/dev"),
    sysfs_root: Path = Path("/sys"),
    ioctl_fn=None,
    open_fn=None,
    fstat_fn=None,
) -> LoopDeviceAttachment:
    """Atomically bind a pinned image inode to one explicit kernel loop device."""
    if os.geteuid() != 0:
        raise PermissionError("ext4 workspace operations require root")
    ioctl_fn = ioctl_fn or fcntl.ioctl
    open_fn = open_fn or os.open
    fstat_fn = fstat_fn or os.fstat
    image = Path(image)
    if ".." in image.parts:
        raise ValueError("backing image path must not contain parent traversal")
    image = Path(os.path.abspath(os.fspath(image)))
    parent_fd = _open_directory_path(image.parent)
    image_fd = control_fd = loop_fd = None
    try:
        image_fd = open_fn(
            image.name,
            os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_fd,
        )
        image_stat = fstat_fn(image_fd)
        if not stat.S_ISREG(image_stat.st_mode):
            raise ValueError("backing image must be a regular file")
        if os.geteuid() == 0 and image_stat.st_uid != 0:
            raise ValueError("backing image must be root-owned")
        actual_image = {
            "device": image_stat.st_dev,
            "inode": image_stat.st_ino,
            "size": image_stat.st_size,
        }
        if any(actual_image[key] != expected_image.get(key) for key in actual_image):
            raise ValueError("backing image identity changed before loop attachment")

        control_path = Path(dev_root) / "loop-control"
        control_fd = open_fn(
            str(control_path),
            os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
        )
        if not stat.S_ISCHR(fstat_fn(control_fd).st_mode):
            raise ValueError("loop-control is not a character device")
        number = ioctl_fn(control_fd, _LOOP_CTL_GET_FREE)
        if not _is_int(number):
            raise ValueError("kernel returned an invalid free loop number")
        loop_path = Path(dev_root) / f"loop{number}"
        loop_fd = open_fn(
            str(loop_path),
            os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
        )
        loop_stat = fstat_fn(loop_fd)
        if not stat.S_ISBLK(loop_stat.st_mode):
            raise ValueError("allocated loop path is not a block device")
        major, minor = os.major(loop_stat.st_rdev), os.minor(loop_stat.st_rdev)

        ioctl_fn(loop_fd, _LOOP_CONFIGURE, _build_loop_config(image_fd, actual_image["size"]), True)
        attachment = LoopDeviceAttachment(
            loop_path, major, minor, loop_fd, image, actual_image
        )
        verify_loop_attachment(attachment, actual_image, sysfs_root, ioctl_fn, fstat_fn)
        loop_fd = None  # Ownership transfers to the returned attachment.
        return attachment
    finally:
        if loop_fd is not None:
            os.close(loop_fd)
        if control_fd is not None:
            os.close(control_fd)
        if image_fd is not None:
            os.close(image_fd)
        os.close(parent_fd)



def open_recorded_loop_device(
    record: dict,
    dev_root: Path = Path("/dev"),
    sysfs_root: Path = Path("/sys"),
    open_fn=None,
    fstat_fn=None,
    ioctl_fn=None,
) -> LoopDeviceAttachment:
    """Reopen and verify the exact loop device recorded by a lifecycle journal.

    Unlike attach_loop_device(), this never allocates or configures a device.
    It is intended for independent actors such as a watchdog or recovery
    process that must prove the existing image-to-loop binding before acting.
    """
    _require_root()
    _validate_journal(record)
    identity = record["identity"]
    image_record = identity["image"]
    loop_record = identity["loop"]
    if loop_record is None:
        raise ValueError("journal has no recorded loop attachment")
    image_path = Path(image_record["path"])
    verify_image_identity(image_path, image_record)
    loop_name = Path(loop_record["path"]).name
    if not re.fullmatch(r"loop[0-9]+", loop_name):
        raise ValueError("journal contains an invalid loop device path")
    if loop_record["path"] != f"/dev/{loop_name}":
        raise ValueError("journal loop device path is not canonical")
    open_fn = open_fn or os.open
    fstat_fn = fstat_fn or os.fstat
    ioctl_fn = ioctl_fn or fcntl.ioctl
    loop_path = Path(dev_root) / loop_name
    loop_fd = None
    try:
        loop_fd = open_fn(
            str(loop_path),
            os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
        )
        loop_stat = fstat_fn(loop_fd)
        if not stat.S_ISBLK(loop_stat.st_mode):
            raise ValueError("recorded loop path is not a block device")
        actual_major = os.major(loop_stat.st_rdev)
        actual_minor = os.minor(loop_stat.st_rdev)
        if (actual_major, actual_minor) != (
            loop_record["major"], loop_record["minor"]
        ):
            raise ValueError("recorded loop device major/minor identity changed")
        image_identity_record = {
            "device": image_record["device"],
            "inode": image_record["inode"],
            "size": image_record["size"],
        }
        # Keep the canonical journal path in the attachment. dev_root may be
        # redirected in tests, but must never leak into the observed identity.
        attachment = LoopDeviceAttachment(
            Path(loop_record["path"]), actual_major, actual_minor, loop_fd,
            image_path, image_identity_record,
        )
        observed = verify_loop_attachment(
            attachment, image_identity_record, sysfs_root,
            ioctl_fn=ioctl_fn, fstat_fn=fstat_fn,
        )
        if observed != loop_record:
            raise ValueError("observed loop identity differs from the journal")
        loop_fd = None  # Ownership transfers to the returned attachment.
        return attachment
    finally:
        if loop_fd is not None:
            os.close(loop_fd)

def detach_loop_device(
    attachment: LoopDeviceAttachment,
    expected_image: dict,
    sysfs_root: Path = Path("/sys"),
    ioctl_fn=None,
    fstat_fn=None,
) -> None:
    """Detach only after kernel and sysfs prove the exact backing inode."""
    ioctl_fn = ioctl_fn or fcntl.ioctl
    verify_loop_attachment(attachment, expected_image, sysfs_root, ioctl_fn, fstat_fn)
    ioctl_fn(attachment.fd, _LOOP_CLR_FD)
    attachment.close()


def _mountinfo_records_for_target(mountinfo: str, target: str) -> list[dict]:
    matches = []
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) < 10 or "-" not in fields:
            continue
        separator = fields.index("-")
        if separator + 3 >= len(fields) or len(fields[2].split(":")) != 2:
            continue
        decoded_target = fields[4].replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\")
        if decoded_target != target:
            continue
        try:
            major_text, minor_text = fields[2].split(":", 1)
            major, minor = int(major_text), int(minor_text)
        except ValueError:
            continue
        matches.append({
            "mount_id": fields[0],
            "major": major,
            "minor": minor,
            "target": decoded_target,
            "filesystem": fields[separator + 1],
            "source": fields[separator + 2],
        })
    return matches


def verify_mount_identity(mountinfo: str, record: dict) -> dict:
    matches = _mountinfo_records_for_target(mountinfo, record.get("target"))
    required = ("mount_id", "filesystem", "source")
    optional = tuple(key for key in ("major", "minor") if key in record)
    if len(matches) != 1 or any(matches[0].get(key) != record.get(key) for key in required + optional):
        raise ValueError("mount identity is missing, ambiguous, or changed")
    return matches[0]


def observe_mount_namespace(
    target: Path,
    loop_identity: dict,
    mountinfo_path: Path = Path("/proc/thread-self/mountinfo"),
    namespace_path: Path = Path("/proc/thread-self/ns/mnt"),
) -> dict:
    """Capture a mount from the calling thread's namespace and verify it stayed put.

    The namespace FD pins the namespace object, but does not redirect mountinfo
    reads into that namespace. /proc/thread-self/mountinfo is therefore required:
    setns(2) changes only the calling thread, while /proc/self may identify the
    thread-group leader. After reading mountinfo, re-stat the calling thread's
    namespace path and compare it with the pinned FD. A different thread cannot
    move this thread with setns; callers must not invoke setns on this observer
    thread during the operation. The function itself never calls setns.
    """
    target = Path(target)
    target_text = str(target)
    if (
        not target.is_absolute()
        or target_text != os.path.abspath(os.fspath(target))
        or target.name in {"", ".", ".."}
    ):
        raise ValueError("mount observation target must be a canonical absolute path")
    if not isinstance(loop_identity, dict):
        raise ValueError("loop identity is required")
    expected = {
        "target": target_text,
        "filesystem": "ext4",
        "source": loop_identity.get("path"),
        "major": loop_identity.get("major"),
        "minor": loop_identity.get("minor"),
    }
    if (
        not isinstance(expected["source"], str)
        or not expected["source"].startswith("/dev/")
        or type(expected["major"]) is not int
        or expected["major"] < 0
        or type(expected["minor"]) is not int
        or expected["minor"] < 0
    ):
        raise ValueError("loop identity is incomplete or invalid")

    namespace_fd = None
    mountinfo_fd = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        namespace_fd = os.open(namespace_path, flags)
        namespace_stat = os.fstat(namespace_fd)
        namespace_device = namespace_stat.st_dev
        namespace_inode = namespace_stat.st_ino
        if (
            type(namespace_device) is not int or namespace_device < 0
            or type(namespace_inode) is not int or namespace_inode < 0
        ):
            raise ValueError("mount namespace identity is invalid")

        mountinfo_fd = os.open(mountinfo_path, flags)
        with os.fdopen(mountinfo_fd, "r", encoding="utf-8") as stream:
            mountinfo_fd = None
            mountinfo = stream.read()
        # fstat(namespace_fd) only proves that the pinned object stayed open;
        # it does not prove that /proc/thread-self still names that namespace.
        # Re-stat the calling thread's namespace after the mountinfo read.
        after = os.stat(namespace_path)
        if (after.st_dev, after.st_ino) != (namespace_device, namespace_inode):
            raise ValueError("calling thread mount namespace changed during observation")

        matches = _mountinfo_records_for_target(mountinfo, target_text)
        if len(matches) != 1:
            raise ValueError("mount observation is missing or ambiguous for the exact target")
        actual = matches[0]
        if any(actual.get(key) != value for key, value in expected.items()):
            raise ValueError("mount observation does not match the exact target and loop identity")
        return {
            **actual,
            "mount_namespace_device": namespace_device,
            "mount_namespace_inode": namespace_inode,
        }
    finally:
        if mountinfo_fd is not None:
            os.close(mountinfo_fd)
        if namespace_fd is not None:
            os.close(namespace_fd)


def verify_mount_absent_in_namespace(
    target: Path,
    expected_namespace_device: int,
    expected_namespace_inode: int,
    mountinfo_path: Path = Path("/proc/thread-self/mountinfo"),
    namespace_path: Path = Path("/proc/thread-self/ns/mnt"),
) -> dict:
    """Prove the target is unmounted in the same calling-thread namespace."""
    target = Path(target)
    target_text = str(target)
    if (
        not target.is_absolute()
        or target_text != os.path.abspath(os.fspath(target))
        or target.name in {"", ".", ".."}
    ):
        raise ValueError("mount absence target must be a canonical absolute path")
    if (
        type(expected_namespace_device) is not int or expected_namespace_device < 0
        or type(expected_namespace_inode) is not int or expected_namespace_inode < 0
    ):
        raise ValueError("expected mount namespace identity is invalid")

    namespace_fd = None
    mountinfo_fd = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        namespace_fd = os.open(namespace_path, flags)
        before = os.fstat(namespace_fd)
        namespace_identity = (before.st_dev, before.st_ino)
        if namespace_identity != (expected_namespace_device, expected_namespace_inode):
            raise ValueError("calling thread is not in the recorded mount namespace")

        mountinfo_fd = os.open(mountinfo_path, flags)
        with os.fdopen(mountinfo_fd, "r", encoding="utf-8") as stream:
            mountinfo_fd = None
            contents = stream.read()

        after = os.stat(namespace_path)
        if (after.st_dev, after.st_ino) != namespace_identity:
            raise ValueError("calling thread mount namespace changed during absence verification")
        if _mountinfo_records_for_target(contents, target_text):
            raise ValueError("mount target remains occupied after unmount")
        return {
            "mount_namespace_device": namespace_identity[0],
            "mount_namespace_inode": namespace_identity[1],
        }
    finally:
        if mountinfo_fd is not None:
            os.close(mountinfo_fd)
        if namespace_fd is not None:
            os.close(namespace_fd)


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
    has_parent_device = "parent_device" in expected
    has_parent_inode = "parent_inode" in expected
    if has_parent_device != has_parent_inode:
        raise ValueError("backing image parent identity is incomplete")
    if has_parent_device:
        if not _is_int(expected["parent_device"]) or not _is_int(expected["parent_inode"]):
            raise ValueError("backing image parent identity is invalid")
        parent_fd = _open_directory_path(Path(image).parent)
        try:
            parent_stat = os.fstat(parent_fd)
            if (parent_stat.st_dev, parent_stat.st_ino) != (
                expected["parent_device"], expected["parent_inode"]
            ):
                raise ValueError("backing image parent directory identity changed")
        finally:
            os.close(parent_fd)
    actual = image_identity(image)
    if any(actual.get(key) != expected.get(key) for key in ("device", "inode", "size")):
        raise ValueError("backing image identity changed")



def _run(command: list[str], runner=subprocess.run, pass_fds: tuple[int, ...] = ()):
    kwargs = {"check": True, "text": True, "capture_output": True}
    if pass_fds:
        kwargs["pass_fds"] = pass_fds
    return runner(command, **kwargs)


def create_image(
    image: Path,
    image_bytes: int,
    runner=subprocess.run,
    inode_limit: int | None = None,
) -> dict:
    if os.geteuid() != 0:
        raise PermissionError("ext4 workspace operations require root")
    if not isinstance(image_bytes, int) or isinstance(image_bytes, bool) or not 16 * 1024 * 1024 <= image_bytes <= 16 * 1024 * 1024 * 1024:
        raise ValueError("image size must be between 16 MiB and 16 GiB")
    if inode_limit is None:
        inode_limit = max(128, image_bytes // (1024 * 1024))
    if type(inode_limit) is not int or not 128 <= inode_limit <= 1_000_000:
        raise ValueError("inode limit must be an integer from 128 to 1000000")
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
            ["/usr/sbin/mkfs.ext4", "-F", "-N", str(inode_limit), "-m", "0", f"/proc/self/fd/{fd}"],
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



def create_sparse_image(
    image: Path,
    image_bytes: int,
) -> dict:
    """Create and durably publish an empty bounded backing image without formatting it."""
    _require_root()
    if type(image_bytes) is not int or not 16 * 1024 * 1024 <= image_bytes <= 16 * 1024 * 1024 * 1024:
        raise ValueError("image size must be between 16 MiB and 16 GiB")
    image = Path(image)
    if ".." in image.parts:
        raise ValueError("backing image path must not contain parent traversal")
    image = Path(os.path.abspath(os.fspath(image)))
    if image.name in {"", ".", ".."}:
        raise ValueError("invalid backing image name")

    parent_fd = _open_directory_path(image.parent, create=True)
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
        if not stat.S_ISREG(created.st_mode):
            raise ValueError("new backing image is not a regular file")
        if os.geteuid() == 0 and created.st_uid != 0:
            raise ValueError("backing image must be root-owned")
        created_identity = {"device": created.st_dev, "inode": created.st_ino}
        os.ftruncate(fd, image_bytes)
        os.fsync(fd)
        named = os.stat(image.name, dir_fd=parent_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(named.st_mode)
            or (named.st_dev, named.st_ino)
            != (created_identity["device"], created_identity["inode"])
        ):
            raise ValueError("backing image path changed during allocation")
        os.fsync(parent_fd)
        result = os.fstat(fd)
        return {"device": result.st_dev, "inode": result.st_ino, "size": result.st_size}
    except BaseException:
        if created_identity is not None:
            try:
                current = os.stat(image.name, dir_fd=parent_fd, follow_symlinks=False)
                if (
                    stat.S_ISREG(current.st_mode)
                    and (current.st_dev, current.st_ino)
                    == (created_identity["device"], created_identity["inode"])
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


def format_image(
    image: Path,
    expected_image: dict,
    inode_limit: int,
    runner=subprocess.run,
) -> dict:
    """Format only the exact journal-bound sparse image; leave failures for reconciliation."""
    _require_root()
    if type(inode_limit) is not int or not 128 <= inode_limit <= 1_000_000:
        raise ValueError("inode limit must be an integer from 128 to 1000000")
    image = Path(image)
    if ".." in image.parts:
        raise ValueError("backing image path must not contain parent traversal")
    image = Path(os.path.abspath(os.fspath(image)))
    parent_fd = _open_directory_path(image.parent)
    image_fd = None
    try:
        parent_info = os.fstat(parent_fd)
        if "parent_device" in expected_image or "parent_inode" in expected_image:
            if (
                expected_image.get("parent_device"), expected_image.get("parent_inode")
            ) != (parent_info.st_dev, parent_info.st_ino):
                raise ValueError("backing image parent directory identity changed before formatting")
        image_fd = os.open(
            image.name,
            os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_fd,
        )
        opened = os.fstat(image_fd)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("backing image must be a regular file")
        if os.geteuid() == 0 and opened.st_uid != 0:
            raise ValueError("backing image must be root-owned")
        actual = {"device": opened.st_dev, "inode": opened.st_ino, "size": opened.st_size}
        if any(actual[key] != expected_image.get(key) for key in actual):
            raise ValueError("backing image identity changed before formatting")
        named = os.stat(image.name, dir_fd=parent_fd, follow_symlinks=False)
        if (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError("backing image path changed before formatting")

        _run(
            [
                "/usr/sbin/mkfs.ext4", "-F", "-N", str(inode_limit),
                "-m", "0", f"/proc/self/fd/{image_fd}",
            ],
            runner,
            pass_fds=(image_fd,),
        )

        current = os.stat(image.name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(current.st_mode) or (
            current.st_dev, current.st_ino
        ) != (opened.st_dev, opened.st_ino):
            raise ValueError("backing image path changed during formatting")
        check_parent_fd = _open_directory_path(image.parent)
        try:
            check_parent = os.fstat(check_parent_fd)
            if (check_parent.st_dev, check_parent.st_ino) != (
                parent_info.st_dev, parent_info.st_ino
            ):
                raise ValueError("backing image parent directory changed during formatting")
        finally:
            os.close(check_parent_fd)
        os.fsync(image_fd)
        os.fsync(parent_fd)
        result = os.fstat(image_fd)
        return {"device": result.st_dev, "inode": result.st_ino, "size": result.st_size}
    finally:
        if image_fd is not None:
            os.close(image_fd)
        os.close(parent_fd)


def verify_formatted_image(
    image: Path,
    expected_image: dict,
    inode_limit: int,
    runner=subprocess.run,
) -> dict:
    """Verify ext4 type, exact inode ceiling, and zero reserved blocks on the pinned image."""
    _require_root()
    if type(inode_limit) is not int or not 128 <= inode_limit <= 1_000_000:
        raise ValueError("inode limit must be an integer from 128 to 1000000")
    image = Path(image)
    if ".." in image.parts:
        raise ValueError("backing image path must not contain parent traversal")
    image = Path(os.path.abspath(os.fspath(image)))
    parent_fd = _open_directory_path(image.parent)
    image_fd = None
    try:
        image_fd = os.open(
            image.name,
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_fd,
        )
        opened = os.fstat(image_fd)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("backing image must be a regular file")
        if os.geteuid() == 0 and opened.st_uid != 0:
            raise ValueError("backing image must be root-owned")
        actual_identity = {
            "device": opened.st_dev,
            "inode": opened.st_ino,
            "size": opened.st_size,
        }
        if any(actual_identity[key] != expected_image.get(key) for key in actual_identity):
            raise ValueError("backing image identity changed before filesystem verification")
        named = os.stat(image.name, dir_fd=parent_fd, follow_symlinks=False)
        if (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError("backing image path changed before filesystem verification")

        pinned_path = f"/proc/self/fd/{image_fd}"
        filesystem = _run(
            ["/usr/sbin/blkid", "-p", "-s", "TYPE", "-o", "value", pinned_path],
            runner,
            pass_fds=(image_fd,),
        ).stdout.strip()
        if filesystem != "ext4":
            raise ValueError("backing image does not contain an ext4 filesystem")

        details = _run(
            ["/usr/sbin/tune2fs", "-l", pinned_path],
            runner,
            pass_fds=(image_fd,),
        ).stdout
        parsed = {}
        for label in ("Block count", "Block size", "Inode count", "Reserved block count"):
            matches = re.findall(
                rf"(?m)^{re.escape(label)}:\s*(\d+)\s*$", details
            )
            if len(matches) != 1:
                raise ValueError("ext4 metadata is missing or ambiguous: " + label)
            parsed[label] = int(matches[0])
        block_count = parsed["Block count"]
        block_size = parsed["Block size"]
        inode_count = parsed["Inode count"]
        reserved_blocks = parsed["Reserved block count"]
        filesystem_bytes = block_count * block_size
        if block_count <= 0 or block_size <= 0 or filesystem_bytes > opened.st_size:
            raise ValueError("ext4 filesystem size is invalid or exceeds the backing image")
        if inode_count != inode_limit:
            raise ValueError("ext4 inode count does not match the configured inode limit")
        if reserved_blocks != 0:
            raise ValueError("ext4 reserved block count must be zero")

        after = os.fstat(image_fd)
        if (after.st_dev, after.st_ino, after.st_size) != (
            opened.st_dev, opened.st_ino, opened.st_size
        ):
            raise ValueError("backing image changed during filesystem verification")
        named_after = os.stat(image.name, dir_fd=parent_fd, follow_symlinks=False)
        if (named_after.st_dev, named_after.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError("backing image path changed during filesystem verification")
        check_parent_fd = _open_directory_path(image.parent)
        try:
            original_parent = os.fstat(parent_fd)
            current_parent = os.fstat(check_parent_fd)
            if (original_parent.st_dev, original_parent.st_ino) != (
                current_parent.st_dev, current_parent.st_ino
            ):
                raise ValueError("backing image parent directory changed during verification")
        finally:
            os.close(check_parent_fd)

        return {
            "filesystem": filesystem,
            "image_bytes": opened.st_size,
            "filesystem_bytes": filesystem_bytes,
            "block_size": block_size,
            "block_count": block_count,
            "inode_count": inode_count,
            "reserved_blocks": reserved_blocks,
        }
    finally:
        if image_fd is not None:
            os.close(image_fd)
        os.close(parent_fd)

def inspect_mount(target: Path, record: dict) -> dict:
    return verify_mount_identity(Path("/proc/self/mountinfo").read_text(encoding="utf-8"), record)


def mount_image(
    image: Path,
    target: Path,
    record: dict,
    attachment: LoopDeviceAttachment,
    runner=subprocess.run,
    sysfs_root: Path = Path("/sys"),
    mountinfo_path: Path = Path("/proc/self/mountinfo"),
) -> dict:
    """Mount the verified loop device onto the exact directory pinned by an open fd."""
    _require_root()
    verify_image_identity(image, record["image"])
    verify_loop_attachment(attachment, record["image"], sysfs_root)
    parent_fd, target_fd, _target_identity = _open_workspace_target(
        Path(target), record["workspace"]
    )
    try:
        _mount_ext4_at_fd(attachment.path, target_fd)
        matches = _mountinfo_records_for_target(
            Path(mountinfo_path).read_text(encoding="utf-8"), str(Path(target))
        )
        if len(matches) != 1:
            raise ValueError("mounted target is missing or ambiguous after fd-pinned mount")
        actual = matches[0]
        expected = {
            "target": str(Path(target)),
            "filesystem": "ext4",
            "source": attachment.path,
            "major": attachment.major,
            "minor": attachment.minor,
        }
        if any(actual.get(key) != value for key, value in expected.items()):
            raise ValueError("mounted filesystem does not match the pinned target and loop device")
        return actual
    finally:
        os.close(target_fd)
        os.close(parent_fd)


def mount_image_and_record(
    state_dir: Path,
    run_id: str,
    image: Path,
    target: Path,
    attachment: LoopDeviceAttachment,
    recovery: bool = False,
    sysfs_root: Path = Path("/sys"),
    mountinfo_path: Path = Path("/proc/thread-self/mountinfo"),
    namespace_path: Path = Path("/proc/thread-self/ns/mnt"),
) -> dict:
    """Mount and journal one generation while holding the run's lifecycle lock.

    The journal lock spans preflight, mount, same-thread namespace observation,
    and the single append-generation write. If observation or persistence fails
    after the kernel mount succeeds, this function deliberately leaves the mount
    untouched: it is an orphaned side effect requiring explicit reconciliation.
    """
    _require_root()
    if type(recovery) is not bool:
        raise ValueError("recovery must be a boolean")
    target = Path(target)
    target_text = str(target)
    if (
        not target.is_absolute()
        or target_text != os.path.abspath(os.fspath(target))
        or target.name in {"", ".", ".."}
    ):
        raise ValueError("mount target must be a canonical absolute path")

    expected_state = "recovery_mount_intent" if recovery else "mount_intent"
    mountinfo_path = Path(mountinfo_path)
    namespace_path = Path(namespace_path)

    with lifecycle_session(state_dir, run_id) as session:
        journal = session.read()
        if journal.get("state") != expected_state:
            raise ValueError("journal is not in the required mount-intent state")
        if recovery and journal.get("schema_version") != 8:
            raise ValueError("recovery mount requires schema v8 workspace target identity")
        identity = journal["identity"]
        if identity["workspace"].get("path") != target_text:
            raise ValueError("mount target does not match the journal workspace")
        loop_identity = attachment.journal_identity()
        if identity.get("loop") != loop_identity:
            raise ValueError("loop attachment does not match the immutable journal identity")

        before = _mountinfo_records_for_target(
            mountinfo_path.read_text(encoding="utf-8"), target_text
        )
        if before:
            raise ValueError("mount target is already occupied; refusing to stack a mount")

        mount_record = {
            "image": identity["image"],
            "workspace": identity["workspace"],
        }
        mounted = mount_image(
            image,
            target,
            mount_record,
            attachment,
            sysfs_root=sysfs_root,
            mountinfo_path=mountinfo_path,
        )

        try:
            observation = observe_mount_namespace(
                target,
                loop_identity,
                mountinfo_path=mountinfo_path,
                namespace_path=namespace_path,
            )
            observed_fields = (
                "mount_id", "target", "filesystem", "source", "major", "minor"
            )
            if any(mounted.get(key) != observation.get(key) for key in observed_fields):
                raise ValueError("mount result and namespace observation disagree")
            verify_loop_attachment(attachment, identity["image"], sysfs_root)
        except Exception as error:
            raise RuntimeError(
                "mount succeeded but independent namespace verification failed; "
                "the mount was left untouched and no journal generation was recorded"
            ) from error

        try:
            if recovery:
                return session.record_recovery_mount(observation)
            return session.record_initial_mount(observation)
        except Exception as error:
            raise RuntimeError(
                "mount was observed but journal persistence failed; the mount was "
                "left untouched and requires explicit orphan reconciliation"
            ) from error


def _unmount_image_and_record_at(
    session: LifecycleSession,
    target: Path,
    mountinfo_path: Path = Path("/proc/thread-self/mountinfo"),
    namespace_path: Path = Path("/proc/thread-self/ns/mnt"),
    *,
    mounted_owner_uid: int | None = None,
) -> dict:
    """Unmount the current generation using an already-held lifecycle session."""
    _require_root()
    target = Path(target)
    target_text = str(target)
    if (
        not target.is_absolute()
        or target_text != os.path.abspath(os.fspath(target))
        or target.name in {"", ".", ".."}
    ):
        raise ValueError("unmount target must be a canonical absolute path")
    mountinfo_path = Path(mountinfo_path)
    namespace_path = Path(namespace_path)

    journal = session.read()
    expected_state = journal.get("state")
    if expected_state not in {"unmount_intent", "watchdog_unmount_intent"}:
        raise ValueError("journal is not in a supported unmount-intent state")
    identity = journal["identity"]
    workspace = identity.get("workspace")
    if not isinstance(workspace, dict) or workspace.get("path") != target_text:
        raise ValueError("unmount target does not match the journal workspace")
    history = identity.get("mount_history")
    current_generation = identity.get("current_mount")
    if (
        not isinstance(history, list) or not history
        or type(current_generation) is not int
        or current_generation != len(history)
    ):
        raise ValueError("journal does not identify a current latest mount generation")
    generation = history[-1]
    if mounted_owner_uid is not None and (
        expected_state != "unmount_intent" or current_generation != 1
    ):
        raise ValueError("launcher ownership applies only to normal unmount")
    if generation.get("generation") != current_generation:
        raise ValueError("current mount generation does not match append-only history")

    # Reconcile the crash window where the kernel unmount succeeded but the
    # process stopped before the verified-unmount journal write. Only the
    # recorded namespace and a completely vacant target permit this advance.
    try:
        verify_mount_absent_in_namespace(
            target,
            generation["mount_namespace_device"],
            generation["mount_namespace_inode"],
            mountinfo_path=mountinfo_path,
            namespace_path=namespace_path,
        )
    except ValueError as absence_error:
        if str(absence_error) != "mount target remains occupied after unmount":
            raise
    else:
        new_state = "unmounted" if expected_state == "unmount_intent" else "watchdog_unmounted"
        return session.record_verified_unmount(expected_state, new_state)

    loop_identity = identity.get("loop")
    observed = observe_mount_namespace(
        target,
        loop_identity,
        mountinfo_path=mountinfo_path,
        namespace_path=namespace_path,
    )
    expected_fields = (
        "mount_id", "target", "filesystem", "source", "major", "minor",
        "mount_namespace_device", "mount_namespace_inode",
    )
    if any(generation.get(key) != observed.get(key) for key in expected_fields):
        raise ValueError("live mount observation does not match the journal's current generation")

    mount_record = {
        key: generation[key]
        for key in ("mount_id", "target", "filesystem", "source", "major", "minor")
    }
    try:
        unmount_exact(
            target,
            {"mount": mount_record, "workspace": workspace},
            mountinfo_path=mountinfo_path,
            **({"mounted_owner_uid": mounted_owner_uid} if mounted_owner_uid is not None else {}),
        )
    except Exception as error:
        raise RuntimeError(
            "exact-generation unmount failed; the journal current mount was not cleared"
        ) from error

    try:
        verify_mount_absent_in_namespace(
            target,
            generation["mount_namespace_device"],
            generation["mount_namespace_inode"],
            mountinfo_path=mountinfo_path,
            namespace_path=namespace_path,
        )
    except Exception as error:
        raise RuntimeError(
            "unmount returned but same-namespace absence or target vacancy "
            "could not be independently verified; journal current mount remains recorded"
        ) from error

    new_state = "unmounted" if expected_state == "unmount_intent" else "watchdog_unmounted"
    try:
        return session.record_verified_unmount(expected_state, new_state)
    except Exception as error:
        raise RuntimeError(
            "mount absence was verified but journal persistence failed; "
            "the current mount pointer remains recorded for reconciliation"
        ) from error


def unmount_image_and_record(
    state_dir: Path,
    run_id: str,
    target: Path,
    mountinfo_path: Path = Path("/proc/thread-self/mountinfo"),
    namespace_path: Path = Path("/proc/thread-self/ns/mnt"),
) -> dict:
    """Unmount and journal one generation under a single per-run lock."""
    _require_root()
    with lifecycle_session(state_dir, run_id) as session:
        return _unmount_image_and_record_at(
            session, target, mountinfo_path=mountinfo_path,
            namespace_path=namespace_path,
        )


def finalize_workspace_unmount(
    state_dir: Path,
    run_id: str,
    target: Path,
    mountinfo_path: Path = Path("/proc/thread-self/mountinfo"),
    namespace_path: Path = Path("/proc/thread-self/ns/mnt"),
) -> dict:
    """Advance snapshot-verified work into the exact unmount under one lock.

    If an earlier finalization attempt already persisted unmount_intent, retry
    only the same verified unmount path. The lock is held continuously across
    intent persistence, live mount verification, unmount, absence verification,
    and the terminal journal write.
    """
    _require_root()
    with lifecycle_session(state_dir, run_id) as session:
        journal = session.read()
        state = journal.get("state")
        if state == "snapshot_verified":
            session.transition("snapshot_verified", "unmount_intent")
        elif state != "unmount_intent":
            raise ValueError("journal is not snapshot-verified or awaiting unmount")
        return _unmount_image_and_record_at(
            session, target, mountinfo_path=mountinfo_path,
            namespace_path=namespace_path,
        )


def unmount_exact(
    target: Path,
    record: dict,
    runner=subprocess.run,
    mountinfo_path: Path = Path("/proc/self/mountinfo"),
    umount_fn=None,
    *,
    mounted_owner_uid: int | None = None,
) -> None:
    _require_root()
    mount = verify_mount_identity(
        Path(mountinfo_path).read_text(encoding="utf-8"), record["mount"]
    )
    if mount["target"] != str(Path(target)):
        raise ValueError("refusing to unmount a different target")
    parent_fd, target_fd, _target_identity = _open_workspace_target(
        Path(target), record["workspace"], verify_target_identity=False,
        mounted_owner_uid=mounted_owner_uid,
    )
    try:
        # Re-read mountinfo after pinning the directory. The mount ID and loop
        # identity must still refer to the exact mount before unmount2 is called.
        current = verify_mount_identity(
            Path(mountinfo_path).read_text(encoding="utf-8"), record["mount"]
        )
        if current["target"] != str(Path(target)):
            raise ValueError("mount target changed while it was being pinned")
        target_name = Path(target).name
        named_stat = os.stat(target_name, dir_fd=parent_fd, follow_symlinks=False)
        if (named_stat.st_dev, named_stat.st_ino) != _target_identity:
            raise ValueError("mountpoint directory identity changed before unmount")
        # An open fd to the mounted root itself pins the mount and causes EBUSY.
        # Keep only the verified parent fd while umount2 resolves its child name.
        os.close(target_fd)
        target_fd = None
        # Closing the mounted-root descriptor is required to avoid EBUSY.
        # Revalidate the generation after that close and immediately before the
        # path-based umount syscall, so a replacement observed in this final
        # pre-syscall window is never treated as the recorded mount.
        final_mount = verify_mount_identity(
            Path(mountinfo_path).read_text(encoding="utf-8"), record["mount"]
        )
        if final_mount != mount:
            raise ValueError("mount generation changed immediately before unmount")
        _umount_pinned_fd(parent_fd, target_name, umount_fn=umount_fn)
        remaining = _mountinfo_records_for_target(
            Path(mountinfo_path).read_text(encoding="utf-8"), str(Path(target))
        )
        if any(item["mount_id"] == record["mount"]["mount_id"] for item in remaining):
            raise ValueError("recorded mount remains after unmount")
    finally:
        if target_fd is not None:
            os.close(target_fd)
        os.close(parent_fd)

def recover_image(image: Path, record: dict) -> dict:
    """Validate preserved image identity before an operator-controlled recovery."""
    verify_image_identity(image, record["image"])
    if record.get("state") not in {"mounted", "lease_armed", "blocked", "unmounted", "snapshot_verified", "watchdog_unmounted", "watchdog_lease_stopped", "recovery_required"}:
        raise ValueError("journal state is not recoverable")
    return {"image": str(image), "state": record["state"], "recovery_required": True}
