"""Fail-closed recovery of an interrupted schema-v8 loop attachment."""

from __future__ import annotations

import errno
import fcntl
import os
from pathlib import Path
import re
import stat

from scripts import ext4_workspace_helper as helper


_LOOP_NAME = re.compile(r"^loop[0-9]+$")
_LOOP_GET_STATUS64 = helper._LOOP_GET_STATUS64


def _device_names(sysfs_root: Path) -> tuple[str, ...]:
    block_root = Path(sysfs_root) / "block"
    try:
        names = tuple(sorted(
            entry.name for entry in block_root.iterdir()
            if _LOOP_NAME.fullmatch(entry.name)
        ))
    except OSError as error:
        raise RuntimeError("loop-device inventory is unavailable") from error
    if not names:
        raise RuntimeError("loop-device inventory is empty or unavailable")
    return names


def _read_sysfs_identity(sysfs_root: Path, name: str) -> tuple[int, int, str, int, int]:
    block = Path(sysfs_root) / "block" / name
    loop = block / "loop"
    try:
        major_text, minor_text = (block / "dev").read_text(encoding="ascii").strip().split(":", 1)
        backing_file = (loop / "backing_file").read_text(encoding="utf-8").strip()
        offset = int((loop / "offset").read_text(encoding="ascii").strip())
        size_limit = int((loop / "sizelimit").read_text(encoding="ascii").strip())
        return int(major_text), int(minor_text), backing_file, offset, size_limit
    except (OSError, ValueError) as error:
        raise RuntimeError("loop sysfs inventory is incomplete or malformed") from error


def _kernel_status(fd: int, ioctl_fn) -> dict | None:
    payload = bytearray(helper._LOOP_INFO64.size)
    try:
        ioctl_fn(fd, _LOOP_GET_STATUS64, payload, True)
    except OSError as error:
        if error.errno == errno.ENXIO:
            return None
        raise RuntimeError("cannot inspect a loop device through the kernel") from error
    try:
        return helper._decode_loop_status(payload)
    except (TypeError, ValueError) as error:
        raise RuntimeError("kernel returned malformed loop status") from error


def _open_and_inspect(
    name: str,
    image_path: Path,
    image_identity: dict,
    dev_root: Path,
    sysfs_root: Path,
    open_fn,
    fstat_fn,
    ioctl_fn,
):
    path = Path(dev_root) / name
    fd = None
    try:
        fd = open_fn(
            str(path),
            os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
        )
        info = fstat_fn(fd)
        if not stat.S_ISBLK(info.st_mode):
            raise RuntimeError("loop inventory entry is not a block device")
        major, minor = os.major(info.st_rdev), os.minor(info.st_rdev)
        # An enumerated loop block node may exist before the kernel has
        # attached a backing file. LOOP_GET_STATUS64 is the authoritative
        # attachment check: ENXIO means this entry is currently unused, so
        # optional sysfs loop attributes must not be required for it.
        status = _kernel_status(fd, ioctl_fn)
        if status is None:
            os.close(fd)
            return None
        sys_major, sys_minor, backing_file, offset, size_limit = _read_sysfs_identity(sysfs_root, name)
        if (major, minor) != (sys_major, sys_minor):
            raise RuntimeError("loop sysfs and device-node identities disagree")
        if (
            status["number"] != int(name[4:])
            or status["offset"] != offset
            or status["size_limit"] != size_limit
        ):
            raise RuntimeError("loop kernel and sysfs observations disagree")
        same_inode = (
            status["backing_device"] == image_identity["device"]
            and status["backing_inode"] == image_identity["inode"]
        )
        if not same_inode:
            if not backing_file:
                raise RuntimeError("attached loop device has no sysfs backing-file identity")
            os.close(fd)
            return None
        if (
            backing_file != str(image_path)
            or offset != 0
            or size_limit != image_identity["size"]
            or status["flags"] != 0
        ):
            raise RuntimeError("matching backing inode has conflicting loop parameters")
        attachment = helper.LoopDeviceAttachment(
            Path("/dev") / name, major, minor, fd, image_path, image_identity
        )
        # Independent kernel + sysfs verification also checks flags and image bounds.
        observed = helper.verify_loop_attachment(
            attachment, image_identity, sysfs_root, ioctl_fn=ioctl_fn, fstat_fn=fstat_fn
        )
        fd = None
        return attachment, observed
    except BaseException:
        if fd is not None:
            os.close(fd)
        raise


def discover_unique_loop_attachment(
    image_path: Path,
    image_identity: dict,
    dev_root: Path = Path("/dev"),
    sysfs_root: Path = Path("/sys"),
    open_fn=None,
    fstat_fn=None,
    ioctl_fn=None,
):
    """Return the sole exact existing attachment; never allocate or retarget a loop."""
    open_fn = open_fn or os.open
    fstat_fn = fstat_fn or os.fstat
    ioctl_fn = ioctl_fn or fcntl.ioctl
    image_path = Path(image_path)
    if not image_path.is_absolute() or image_path != Path(os.path.normpath(image_path)):
        raise ValueError("image path must be canonical and absolute")
    if set(image_identity) != {"device", "inode", "size"} or any(
        type(image_identity[key]) is not int or image_identity[key] < 0
        for key in ("device", "inode", "size")
    ):
        raise ValueError("journal image identity is incomplete")
    helper.verify_image_identity(image_path, image_identity)

    def scan_inventory():
        names = _device_names(sysfs_root)
        found = []
        try:
            for name in names:
                inspected = _open_and_inspect(
                    name, image_path, image_identity, Path(dev_root), Path(sysfs_root),
                    open_fn, fstat_fn, ioctl_fn,
                )
                if inspected is not None:
                    found.append(inspected)
            if _device_names(sysfs_root) != names:
                raise RuntimeError("loop-device inventory changed during recovery scan")
            return names, found
        except BaseException:
            for item, _ in found:
                item.close()
            raise

    matches = []
    confirmation = []
    try:
        names_before, matches = scan_inventory()
        if len(matches) != 1:
            raise RuntimeError(
                "expected exactly one matching loop attachment; refusing automatic allocation"
            )
        attachment, observed = matches[0]

        # A second full scan catches a device that became attached after its
        # entry was inspected in the first pass. This narrows, but cannot
        # eliminate, races with arbitrary external root processes.
        names_confirmed, confirmation = scan_inventory()
        if names_confirmed != names_before or len(confirmation) != 1:
            raise RuntimeError("loop attachment inventory is not uniquely stable")
        confirmed_attachment, confirmed_identity = confirmation[0]
        if (
            confirmed_identity != observed
            or confirmed_attachment.path != attachment.path
            or (confirmed_attachment.major, confirmed_attachment.minor)
            != (attachment.major, attachment.minor)
        ):
            raise RuntimeError("loop attachment changed during full inventory revalidation")

        helper.verify_image_identity(image_path, image_identity)
        final_identity = helper.verify_loop_attachment(
            attachment, image_identity, sysfs_root, ioctl_fn=ioctl_fn, fstat_fn=fstat_fn
        )
        if final_identity != observed:
            raise RuntimeError("held loop descriptor changed during final revalidation")
        return attachment
    except BaseException:
        for item, _ in matches:
            item.close()
        raise
    finally:
        for item, _ in confirmation:
            item.close()


def recover_loop_attachment_intent(
    state_dir: Path,
    run_id: str,
    dev_root: Path = Path("/dev"),
    sysfs_root: Path = Path("/sys"),
    open_fn=None,
    fstat_fn=None,
    ioctl_fn=None,
):
    """Reconcile loop_attach_intent to loop_attached from one proven existing binding."""
    attachment = None
    try:
        with helper.workspace_ownership_lock(state_dir) as ownership_fd:
            owners = helper.workspace_owners_at(ownership_fd, exclude_run_id=run_id)
            del owners  # Parsing every journal is the fail-closed inventory check.
            with helper.lifecycle_session(state_dir, run_id) as session:
                journal = session.read()
                state = journal["state"]
                if journal["schema_version"] != 8 or state not in {
                    "loop_attach_intent", "loop_attached"
                }:
                    raise ValueError("journal is not at a supported schema-v8 loop attachment boundary")
                image = journal["identity"]["image"]
                image_path = Path(image["path"])
                image_identity = {
                    "device": image["device"], "inode": image["inode"], "size": image["size"]
                }
                helper.assert_workspace_unowned(
                    ownership_fd, run_id, journal["identity"]["workspace"]["path"],
                    image["path"], journal["identity"]["workspace"], image,
                )
                attachment = discover_unique_loop_attachment(
                    image_path, image_identity, dev_root, sysfs_root,
                    open_fn, fstat_fn, ioctl_fn,
                )
                identity = helper.verify_loop_attachment(
                    attachment, image_identity, sysfs_root,
                    ioctl_fn=ioctl_fn, fstat_fn=fstat_fn,
                )
                if state == "loop_attach_intent":
                    result = session.transition(
                        "loop_attach_intent", "loop_attached", {"loop": identity}
                    )
                    if result["state"] != "loop_attached" or result["identity"]["loop"] != identity:
                        raise RuntimeError("recovered loop identity was not durably recorded")
                else:
                    result = journal
                    if journal.get("identity", {}).get("loop") != identity:
                        raise RuntimeError("recorded loop identity differs from the live attachment")
                return attachment, result
    except BaseException:
        if attachment is not None:
            attachment.close()
        raise
