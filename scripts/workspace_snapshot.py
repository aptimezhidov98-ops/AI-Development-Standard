"""Race-resistant inventory and durable snapshot helpers for Linux workspaces.

Only regular files, directories, and symlinks are supported. Symlinks are
copied as link text and are never followed.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat


_DIRECTORY_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
)
_FILE_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
_WRITE_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NOFOLLOW", 0)
)
_HAS_DIR_FD_OPEN = os.open in getattr(os, "supports_dir_fd", set())


def _canonical_existing_directory(path: Path) -> Path:
    raw = Path(os.path.abspath(os.fspath(path)))
    try:
        resolved = raw.resolve(strict=True)
    except OSError as error:
        raise ValueError("path must be an existing real directory") from error
    if raw != resolved or raw.is_symlink() or not raw.is_dir():
        raise ValueError("path must be an existing real directory")
    return raw


def _open_directory(path: Path) -> int:
    """Open every path component relative to a pinned directory descriptor.

    O_NOFOLLOW on the final component alone is insufficient: an attacker could
    replace an ancestor with a symlink between path validation and open().
    """
    if not (
        getattr(os, "O_DIRECTORY", 0)
        and getattr(os, "O_NOFOLLOW", 0)
        and _HAS_DIR_FD_OPEN
    ):
        raise RuntimeError("no-follow descriptor-relative directory opens are unavailable")

    canonical = _canonical_existing_directory(path)
    descriptor = os.open("/", _DIRECTORY_FLAGS)
    try:
        for component in canonical.parts[1:]:
            next_descriptor = os.open(
                component, _DIRECTORY_FLAGS, dir_fd=descriptor
            )
            os.close(descriptor)
            descriptor = next_descriptor
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise ValueError("path must be an existing real directory")
        return descriptor
    except OSError as error:
        os.close(descriptor)
        raise ValueError("path must be an existing real directory") from error
    except BaseException:
        os.close(descriptor)
        raise


def _same_object(before: os.stat_result, after: os.stat_result) -> bool:
    return (
        before.st_dev == after.st_dev
        and before.st_ino == after.st_ino
        and stat.S_IFMT(before.st_mode) == stat.S_IFMT(after.st_mode)
        and before.st_size == after.st_size
        and before.st_mtime_ns == after.st_mtime_ns
        and before.st_ctime_ns == after.st_ctime_ns
        and before.st_nlink == after.st_nlink
    )


def _entry_name(name: str) -> str:
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\x00" in name:
        raise ValueError("unsafe workspace entry name")
    return name


def _inventory_directory(directory_fd: int, root_device: int, prefix: str = "",
                         ownership: bool = False) -> list[dict]:
    before_directory = os.fstat(directory_fd)
    entries: list[dict] = []
    for raw_name in sorted(os.listdir(directory_fd)):
        name = _entry_name(raw_name)
        relative = f"{prefix}/{name}" if prefix else name
        before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if before.st_dev != root_device:
            raise ValueError("workspace mount crossing is not supported: " + relative)

        if stat.S_ISDIR(before.st_mode):
            child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=directory_fd)
            try:
                opened = os.fstat(child_fd)
                if not _same_object(before, opened):
                    raise ValueError("workspace path changed during inventory: " + relative)
                entries.append({
                    "path": relative,
                    "type": "directory",
                    "mode": stat.S_IMODE(before.st_mode),
                    **({"uid": before.st_uid, "gid": before.st_gid} if ownership else {}),
                    "size": 0,
                    "mtime_ns": before.st_mtime_ns,
                })
                entries.extend(_inventory_directory(child_fd, root_device, relative, ownership))
                after = os.fstat(child_fd)
                if not _same_object(opened, after):
                    raise ValueError("workspace directory changed during inventory: " + relative)
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(before.st_mode):
            if before.st_nlink != 1:
                raise ValueError("hard link is not supported: " + relative)
            file_fd = os.open(name, _FILE_FLAGS, dir_fd=directory_fd)
            try:
                opened = os.fstat(file_fd)
                if not stat.S_ISREG(opened.st_mode) or not _same_object(before, opened):
                    raise ValueError("workspace file changed during inventory: " + relative)
                digest = hashlib.sha256()
                while True:
                    chunk = os.read(file_fd, 1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                after = os.fstat(file_fd)
                if not _same_object(opened, after):
                    raise ValueError("workspace file changed while being read: " + relative)
                entries.append({
                    "path": relative,
                    "type": "file",
                    "mode": stat.S_IMODE(before.st_mode),
                    **({"uid": before.st_uid, "gid": before.st_gid} if ownership else {}),
                    "size": before.st_size,
                    "mtime_ns": before.st_mtime_ns,
                    "sha256": digest.hexdigest(),
                })
            finally:
                os.close(file_fd)
        elif stat.S_ISLNK(before.st_mode):
            link_text = os.readlink(name, dir_fd=directory_fd)
            after = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if not _same_object(before, after):
                raise ValueError("workspace symlink changed during inventory: " + relative)
            entries.append({
                "path": relative,
                "type": "symlink",
                "mode": stat.S_IMODE(before.st_mode),
                "size": len(os.fsencode(link_text)),
                "mtime_ns": before.st_mtime_ns,
                "link_text": link_text,
            })
        else:
            raise ValueError("unsupported filesystem object: " + relative)

    after_directory = os.fstat(directory_fd)
    if not _same_object(before_directory, after_directory):
        raise ValueError("workspace directory changed during inventory")
    return entries


def _inventory_fd(root_fd: int, ownership: bool = False) -> list[dict]:
    root = os.fstat(root_fd)
    if not stat.S_ISDIR(root.st_mode):
        raise ValueError("workspace root must be a real directory")
    return _inventory_directory(root_fd, root.st_dev, ownership=ownership)


def inventory_tree(root: Path, *, ownership: bool = False) -> list[dict]:
    """Return a stable, sorted manifest without following symlinks or mounts."""
    root_fd = _open_directory(Path(root))
    try:
        return _inventory_fd(root_fd, ownership)
    finally:
        os.close(root_fd)


def _apply_entry_mode(fd: int, source: os.stat_result, owner: tuple[int, int] | None) -> None:
    mode = stat.S_IMODE(source.st_mode)
    if owner is not None:
        # Only the verified launcher and root-created ext4 metadata (lost+found).
        identity = (source.st_uid, source.st_gid)
        if identity not in (owner, (0, 0)) or mode & (stat.S_ISUID | stat.S_ISGID):
            raise ValueError("unsupported owner or special mode in normal workspace")
        os.fchown(fd, *identity)
    os.fchmod(fd, mode)


def _copy_file(source_fd: int, destination_fd: int, name: str, before: os.stat_result,
               owner: tuple[int, int] | None = None) -> None:
    if before.st_nlink != 1:
        raise ValueError("hard link is not supported: " + name)
    input_fd = os.open(name, _FILE_FLAGS, dir_fd=source_fd)
    output_fd = -1
    try:
        opened = os.fstat(input_fd)
        if not stat.S_ISREG(opened.st_mode) or not _same_object(before, opened):
            raise ValueError("workspace file changed before snapshot: " + name)
        output_fd = os.open(
            name, _WRITE_FLAGS, 0o600, dir_fd=destination_fd
        )
        digest = hashlib.sha256()
        while True:
            chunk = os.read(input_fd, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            view = memoryview(chunk)
            while view:
                written = os.write(output_fd, view)
                if written <= 0:
                    raise OSError("short write while creating workspace snapshot")
                view = view[written:]
        after = os.fstat(input_fd)
        if not _same_object(opened, after):
            raise ValueError("workspace file changed while snapshotting: " + name)
        _apply_entry_mode(output_fd, before, owner)
        os.utime(output_fd, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.fsync(output_fd)
    finally:
        if output_fd >= 0:
            os.close(output_fd)
        os.close(input_fd)


def _copy_directory(source_fd: int, destination_fd: int, root_device: int, prefix: str = "",
                    owner: tuple[int, int] | None = None) -> None:
    before_directory = os.fstat(source_fd)
    for raw_name in sorted(os.listdir(source_fd)):
        name = _entry_name(raw_name)
        relative = f"{prefix}/{name}" if prefix else name
        before = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
        if before.st_dev != root_device:
            raise ValueError("workspace mount crossing is not supported: " + relative)

        if stat.S_ISDIR(before.st_mode):
            child_source_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=source_fd)
            try:
                opened = os.fstat(child_source_fd)
                if not _same_object(before, opened):
                    raise ValueError("workspace path changed during snapshot: " + relative)
                os.mkdir(name, 0o700, dir_fd=destination_fd)
                child_destination_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=destination_fd)
                try:
                    _copy_directory(child_source_fd, child_destination_fd, root_device, relative, owner)
                    _apply_entry_mode(child_destination_fd, before, owner)
                    os.utime(
                        child_destination_fd,
                        ns=(before.st_atime_ns, before.st_mtime_ns),
                    )
                    os.fsync(child_destination_fd)
                finally:
                    os.close(child_destination_fd)
                if not _same_object(opened, os.fstat(child_source_fd)):
                    raise ValueError("workspace directory changed during snapshot: " + relative)
            finally:
                os.close(child_source_fd)
        elif stat.S_ISREG(before.st_mode):
            _copy_file(source_fd, destination_fd, name, before, owner)
        elif stat.S_ISLNK(before.st_mode):
            link_text = os.readlink(name, dir_fd=source_fd)
            after = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
            if not _same_object(before, after):
                raise ValueError("workspace symlink changed during snapshot: " + relative)
            os.symlink(link_text, name, dir_fd=destination_fd)
            os.utime(
                name,
                ns=(before.st_atime_ns, before.st_mtime_ns),
                dir_fd=destination_fd,
                follow_symlinks=False,
            )
        else:
            raise ValueError("unsupported filesystem object: " + relative)

    if not _same_object(before_directory, os.fstat(source_fd)):
        raise ValueError("workspace directory changed during snapshot: " + (prefix or "."))


def _manifest_digest(entries: list[dict]) -> str:
    payload = json.dumps(
        entries, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def create_verified_snapshot(source: Path, destination: Path, *,
                             mounted_owner_uid: int | None = None) -> dict:
    """Copy a workspace to an absent sibling directory and verify it before return."""
    source = Path(source)
    destination = Path(destination)
    source_fd = _open_directory(source)
    parent_fd = -1
    snapshot_fd = -1
    try:
        source_absolute = _canonical_existing_directory(source)
        destination_absolute = Path(os.path.abspath(os.fspath(destination)))
        parent = _canonical_existing_directory(destination_absolute.parent)
        if destination_absolute != destination_absolute.resolve(strict=False):
            raise ValueError("destination parent must be an existing real directory")
        if (
            destination_absolute == source_absolute
            or source_absolute in destination_absolute.parents
            or destination_absolute in source_absolute.parents
        ):
            raise ValueError("snapshot destination must be separate from the workspace")
        name = _entry_name(destination_absolute.name)
        parent_fd = _open_directory(parent)
        try:
            os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("destination must not exist")

        source_before = os.fstat(source_fd)
        owner = None
        if mounted_owner_uid is not None:
            if (type(mounted_owner_uid) is not int or mounted_owner_uid <= 0
                    or source_before.st_uid != mounted_owner_uid
                    or stat.S_IMODE(source_before.st_mode) != 0o755):
                raise ValueError("normal snapshot source differs from the verified mounted root")
            owner = (mounted_owner_uid, source_before.st_gid)
        entries = _inventory_fd(source_fd, ownership=owner is not None)
        os.mkdir(name, 0o700, dir_fd=parent_fd)
        os.fsync(parent_fd)
        snapshot_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
        snapshot_stat = os.fstat(snapshot_fd)
        parent_stat = os.fstat(parent_fd)
        if (
            not stat.S_ISDIR(snapshot_stat.st_mode)
            or snapshot_stat.st_dev != parent_stat.st_dev
        ):
            raise ValueError("snapshot destination is not on its parent's filesystem")

        _copy_directory(source_fd, snapshot_fd, source_before.st_dev, owner=owner)
        # Keep user-owned entries inaccessible until the helper confirms complete.
        os.fchmod(snapshot_fd, 0o700 if owner else stat.S_IMODE(source_before.st_mode))
        os.utime(
            snapshot_fd,
            ns=(source_before.st_atime_ns, source_before.st_mtime_ns),
        )
        os.fsync(snapshot_fd)
        if not _same_object(source_before, os.fstat(source_fd)):
            raise ValueError("workspace root changed during snapshot")
        if entries != _inventory_fd(source_fd, ownership=owner is not None):
            raise ValueError("workspace changed while snapshot was being created")
        if entries != _inventory_fd(snapshot_fd, ownership=owner is not None):
            raise ValueError("snapshot verification failed")
        os.fsync(parent_fd)
        return {
            "schema_version": 1,
            "entries": entries,
            "manifest_sha256": _manifest_digest(entries),
        }
    finally:
        if snapshot_fd >= 0:
            os.close(snapshot_fd)
        if parent_fd >= 0:
            os.close(parent_fd)
        os.close(source_fd)


def verify_snapshot(source_manifest: list[dict], snapshot: Path) -> None:
    """Verify that a snapshot exactly matches a previously captured manifest."""
    if not isinstance(source_manifest, list):
        raise ValueError("snapshot verification failed: manifest must be a list")
    try:
        ownership = any(isinstance(entry, dict) and ("uid" in entry or "gid" in entry)
                        for entry in source_manifest)
        actual = inventory_tree(Path(snapshot), ownership=ownership)
    except (OSError, ValueError, RuntimeError) as error:
        raise ValueError("snapshot verification failed: " + str(error)) from error
    if actual != source_manifest:
        raise ValueError("snapshot verification failed")
