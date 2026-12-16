"""Root-owned one-shot entry point for bounded ext4 workspace operations.

This module intentionally imports only the Python standard library at import
time. The installed controller modules are loaded only after their fixed
root-owned installation tree has been verified.
"""

from __future__ import annotations

import grp
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import stat
import sys
from types import SimpleNamespace


ENTRYPOINT_PATH = Path("/usr/libexec/ai-development-standard/workspace_helper.py")
LIBRARY_ROOT = Path("/usr/lib/ai-development-standard/scripts")
TRUSTED_PREFIX = Path("/usr")
STORAGE_ROOT = Path("/var/lib/ai-development-standard")
WATCHDOG_EXECUTABLE = Path("/usr/bin/python3")
RUNNER_GROUP = "ai-development-standard"

_STORAGE_MODES = {
    "root": 0o711,
    "state_dir": 0o700,
    "image_dir": 0o700,
    "workspace_dir": 0o711,
    "public_dir": 0o755,
}
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
_PUBLIC_FIELDS = {
    "journal_schema_version",
    "run_id",
    "state",
    "journal_revision",
    "workspace",
    "mount",
    "watchdog",
    "ready",
    "verification",
    "prepare_reused",
    "finalizer_scope_unit",
    "finalizer_intent_state",
    "finalization_complete",
    "deferred",
    "recovery_handoff",
    "service_active",
}
_PUBLIC_NESTED_FIELDS = {
    "workspace": {
        "path",
        "parent_device",
        "parent_inode",
        "target_device",
        "target_inode",
        "mount_root_device",
        "mount_root_inode",
    },
    "mount": {
        "generation",
        "mount_id",
        "filesystem",
        "source",
        "major",
        "minor",
        "mount_namespace_device",
        "mount_namespace_inode",
    },
    "watchdog": {
        "timer_state",
        "service_state",
        "pending_jobs_clear",
    },
}


def derive_storage_paths(run_id: str, *, storage_root: Path = STORAGE_ROOT) -> dict:
    """Derive every persistent path from the fixed storage root and run ID."""
    if type(run_id) is not str or _RUN_ID.fullmatch(run_id) is None:
        raise ValueError("invalid run_id")
    root = Path(storage_root)
    if (
        not root.is_absolute()
        or str(root) != os.path.normpath(os.fspath(root))
    ):
        raise ValueError("storage root must be a canonical absolute path")
    state_dir = root / "state"
    image_dir = root / "images"
    workspace_dir = root / "workspaces"
    public_dir = root / "public"
    return {
        "root": root,
        "state_dir": state_dir,
        "image_dir": image_dir,
        "workspace_dir": workspace_dir,
        "public_dir": public_dir,
        "image": image_dir / f"{run_id}.img",
        "workspace": workspace_dir / run_id,
        "public_status": public_dir / f"{run_id}.json",
    }


def resolve_invoker(
    environ=None,
    *,
    user_lookup=pwd.getpwuid,
    group_lookup=grp.getgrnam,
) -> dict:
    """Resolve and authorize the sudo caller without trusting request fields."""
    source = os.environ if environ is None else environ
    uid_text = source.get("SUDO_UID")
    gid_text = source.get("SUDO_GID")
    if (
        type(uid_text) is not str
        or not uid_text.isascii()
        or not uid_text.isdecimal()
        or len(uid_text) > 10
        or type(gid_text) is not str
        or not gid_text.isascii()
        or not gid_text.isdecimal()
        or len(gid_text) > 10
    ):
        raise ValueError("sudo caller identity is missing or malformed")

    uid, gid = int(uid_text), int(gid_text)
    if uid <= 0 or gid <= 0 or uid > 2**31 - 1 or gid > 2**31 - 1:
        raise ValueError("sudo caller identity is outside the supported range")

    try:
        account = user_lookup(uid)
        runner_group = group_lookup(RUNNER_GROUP)
    except (KeyError, LookupError) as error:
        raise ValueError("sudo caller identity cannot be resolved") from error

    if (
        getattr(account, "pw_uid", None) != uid
        or getattr(account, "pw_gid", None) != gid
        or not isinstance(getattr(account, "pw_name", None), str)
        or not account.pw_name
    ):
        raise ValueError("sudo caller identity does not match the system account database")

    members = getattr(runner_group, "gr_mem", ())
    if account.pw_name not in members and gid != getattr(runner_group, "gr_gid", None):
        raise ValueError("sudo caller is not a member of the dedicated runner group")

    return {"uid": uid, "gid": gid, "username": account.pw_name}


def _require_canonical_path(path: Path) -> Path:
    path = Path(path)
    if not path.is_absolute() or str(path) != os.path.normpath(os.fspath(path)):
        raise ValueError("trusted installation paths must be canonical and absolute")
    return path


def _check_owned_directory(path: Path, owner_uid: int) -> None:
    try:
        metadata = path.lstat()
    except OSError as error:
        raise ValueError("trusted installation directory is unavailable") from error
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != owner_uid
        or stat.S_IMODE(metadata.st_mode) & 0o022
    ):
        raise ValueError("trusted installation directory ownership or permissions are unsafe")


def _check_directory_chain(directory: Path, trusted_prefix: Path, owner_uid: int) -> None:
    directory = _require_canonical_path(directory)
    trusted_prefix = _require_canonical_path(trusted_prefix)
    try:
        directory.relative_to(trusted_prefix)
    except ValueError as error:
        raise ValueError("trusted path escapes its installation prefix") from error

    current = directory
    while True:
        _check_owned_directory(current, owner_uid)
        if current == trusted_prefix:
            break
        parent = current.parent
        if parent == current:
            raise ValueError("trusted path does not reach its installation prefix")
        current = parent


def _raise_walk_error(error: OSError) -> None:
    raise ValueError("trusted library tree could not be completely verified") from error


def _check_trusted_tree(root: Path, owner_uid: int) -> None:
    _check_owned_directory(root, owner_uid)
    for directory, child_directories, files in os.walk(
        root, topdown=True, followlinks=False, onerror=_raise_walk_error
    ):
        for name in child_directories + files:
            child = Path(directory) / name
            try:
                metadata = child.lstat()
            except OSError as error:
                raise ValueError("trusted library tree changed during verification") from error
            if metadata.st_uid != owner_uid or stat.S_IMODE(metadata.st_mode) & 0o022:
                raise ValueError("trusted library tree contains an unsafe owner or mode")
            if stat.S_ISLNK(metadata.st_mode):
                raise ValueError("trusted library tree must not contain symlinks")
            if not (stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode)):
                raise ValueError("trusted library tree contains an unsupported file type")


def verify_trusted_install(
    *,
    entrypoint: Path = ENTRYPOINT_PATH,
    library_root: Path = LIBRARY_ROOT,
    trusted_prefix: Path = TRUSTED_PREFIX,
    owner_uid: int = 0,
) -> None:
    """Fail closed unless the entry point and every installed module are trusted."""
    entrypoint = _require_canonical_path(entrypoint)
    library_root = _require_canonical_path(library_root)
    trusted_prefix = _require_canonical_path(trusted_prefix)

    if entrypoint.name != "workspace_helper.py":
        raise ValueError("unexpected privileged helper entry point")
    _check_directory_chain(entrypoint.parent, trusted_prefix, owner_uid)
    try:
        entry_stat = entrypoint.lstat()
    except OSError as error:
        raise ValueError("trusted helper entry point is unavailable") from error
    if (
        not stat.S_ISREG(entry_stat.st_mode)
        or entry_stat.st_uid != owner_uid
        or stat.S_IMODE(entry_stat.st_mode) & 0o022
    ):
        raise ValueError("trusted helper entry point ownership or permissions are unsafe")

    _check_directory_chain(library_root, trusted_prefix, owner_uid)
    _check_trusted_tree(library_root, owner_uid)
    package_marker = library_root / "__init__.py"
    protocol_module = library_root / "workspace_helper_protocol.py"
    if (
        not package_marker.is_file()
        or package_marker.is_symlink()
        or not protocol_module.is_file()
        or protocol_module.is_symlink()
    ):
        raise ValueError("trusted scripts package marker or request protocol module is missing")


def dispatch_request(
    payload: bytes,
    *,
    protocol_module,
    invoker: dict,
    prepare_handler,
    inspect_handler,
    finalizer_intent_handler=None,
    finalize_handler=None,
) -> dict:
    """Validate one request, call exactly one allowlisted handler, and bound output."""
    request = protocol_module.parse_request(payload)
    return _dispatch_validated_request(
        request,
        invoker=invoker,
        prepare_handler=prepare_handler,
        inspect_handler=inspect_handler,
        finalizer_intent_handler=finalizer_intent_handler,
        finalize_handler=finalize_handler,
    )


def _dispatch_validated_request(
    request: dict,
    *,
    invoker: dict,
    prepare_handler,
    inspect_handler,
    finalizer_intent_handler=None,
    finalize_handler=None,
) -> dict:
    if (
        type(invoker) is not dict
        or set(invoker) != {"uid", "gid", "username"}
        or type(invoker.get("uid")) is not int
        or type(invoker.get("gid")) is not int
        or type(invoker.get("username")) is not str
    ):
        raise ValueError("resolved caller identity is invalid")

    handlers = {
        "prepare": prepare_handler,
        "inspect": inspect_handler,
        "finalizer_intent": finalizer_intent_handler,
        "finalize": finalize_handler,
    }
    handler = handlers.get(request["operation"])
    if handler is None:
        raise ValueError("requested helper operation is not enabled")
    status = handler(request, invoker)
    status = _validate_public_status(status)
    return {
        "protocol_version": 1,
        "ok": True,
        "operation": request["operation"],
        "run_id": request["run_id"],
        "status": status,
    }


def _validate_public_status(status: object) -> dict:
    if type(status) is not dict or not set(status).issubset(_PUBLIC_FIELDS):
        raise ValueError("operation handler returned an unsupported public status shape")
    for key, allowed in _PUBLIC_NESTED_FIELDS.items():
        value = status.get(key)
        if value is not None and (
            type(value) is not dict or not set(value).issubset(allowed)
        ):
            raise ValueError("operation handler returned an unsafe nested status shape")
    if "prepare_reused" in status and type(status["prepare_reused"]) is not bool:
        raise ValueError("operation handler returned an invalid prepare reuse marker")
    for key in ("finalization_complete", "deferred", "recovery_handoff", "service_active"):
        if key in status and type(status[key]) is not bool:
            raise ValueError("operation handler returned an invalid finalization state marker")
    if status.get("finalization_complete") is True and status.get("deferred") is True:
        raise ValueError("completed finalization cannot also be deferred")
    if "journal_revision" in status and (
        type(status["journal_revision"]) is not int or status["journal_revision"] < 0
    ):
        raise ValueError("operation handler returned an invalid journal revision")
    if "finalizer_scope_unit" in status:
        if (
            type(status["finalizer_scope_unit"]) is not str
            or re.fullmatch(r"agent-finalizer-[A-Za-z0-9_.-]{1,80}-[0-9a-f]{64}\.scope", status["finalizer_scope_unit"]) is None
            or status.get("finalizer_intent_state") != "launch_intent"
        ):
            raise ValueError("operation handler returned an invalid finalizer launch identity")
    elif "finalizer_intent_state" in status:
        raise ValueError("operation handler returned a finalizer state without its scope identity")
    try:
        json.dumps(status, ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ValueError("operation handler returned non-JSON status data") from error
    return dict(status)


def redact_status(journal: dict, mount_observation: dict | None = None, lease_observation: dict | None = None) -> dict:
    """Select only the public, non-secret fields from the authoritative journal."""
    if (
        type(journal) is not dict
        or type(journal.get("schema_version")) is not int
        or journal["schema_version"] != 8
        or type(journal.get("run_id")) is not str
        or _RUN_ID.fullmatch(journal["run_id"]) is None
        or type(journal.get("revision")) is not int
        or journal["revision"] < 0
        or type(journal.get("state")) is not str
        or type(journal.get("identity")) is not dict
    ):
        raise ValueError("schema-v8 journal is incomplete or invalid")

    identity = journal["identity"]
    workspace = identity.get("workspace")
    if type(workspace) is not dict:
        raise ValueError("journal workspace identity is missing")
    path = workspace.get("path")
    if (
        type(path) is not str
        or not path.startswith("/")
        or path != os.path.normpath(path)
    ):
        raise ValueError("journal workspace path is not canonical")
    workspace_status = {"path": path}
    for key in ("parent_device", "parent_inode", "target_device", "target_inode"):
        value = workspace.get(key)
        if type(value) is not int or value < 0:
            raise ValueError("journal workspace identity is incomplete")
        workspace_status[key] = value

    status = {
        "journal_schema_version": 8,
        "run_id": journal["run_id"],
        "state": journal["state"],
        "journal_revision": journal["revision"],
        "workspace": workspace_status,
        "ready": False,
    }

    if mount_observation is None or lease_observation is None:
        status["verification"] = "not_performed"
        return status

    generation = identity.get("current_mount")
    if type(generation) is not int or generation < 1:
        raise ValueError("journal current mount generation is invalid")
    if type(mount_observation) is not dict or type(lease_observation) is not dict:
        raise ValueError("live mount or watchdog observation is invalid")

    mount_status = {"generation": generation}
    for key in (
        "mount_id", "filesystem", "source", "major", "minor",
        "mount_namespace_device", "mount_namespace_inode",
    ):
        value = mount_observation.get(key)
        if key in {"major", "minor", "mount_namespace_device", "mount_namespace_inode"}:
            if type(value) is not int or value < 0:
                raise ValueError("live mount identity is incomplete")
        elif type(value) is not str or not value:
            raise ValueError("live mount identity is incomplete")
        mount_status[key] = value
    if mount_status["filesystem"] != "ext4" or not mount_status["mount_id"].isdecimal():
        raise ValueError("live mount identity is not a verified ext4 mount")

    timer = lease_observation.get("timer")
    service = lease_observation.get("service")
    pending_jobs = lease_observation.get("pending_jobs")
    if (
        type(timer) is not dict
        or type(service) is not dict
        or type(timer.get("active_state")) is not str
        or type(service.get("active_state")) is not str
        or type(pending_jobs) is not list
    ):
        raise ValueError("live watchdog observation is incomplete")

    watchdog_status = {
        "timer_state": timer["active_state"],
        "service_state": service["active_state"],
        "pending_jobs_clear": pending_jobs == [],
    }
    status["mount"] = mount_status
    status["watchdog"] = watchdog_status
    status["ready"] = (
        journal["state"] == "lease_armed"
        and timer["active_state"] == "active"
        and service["active_state"] == "inactive"
        and pending_jobs == []
    )
    status["verification"] = "verified"
    return status


def _verify_storage_layout(paths: dict, owner_uid: int = 0) -> None:
    _check_directory_chain(paths["root"], Path("/"), owner_uid)
    expected = {
        "root": paths["root"],
        "state_dir": paths["state_dir"],
        "image_dir": paths["image_dir"],
        "workspace_dir": paths["workspace_dir"],
        "public_dir": paths["public_dir"],
    }
    for key, path in expected.items():
        _require_canonical_path(path)
        try:
            metadata = path.lstat()
        except OSError as error:
            raise ValueError("workspace helper storage layout is not installed") from error
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != owner_uid
            or stat.S_IMODE(metadata.st_mode) != _STORAGE_MODES[key]
        ):
            raise ValueError("workspace helper storage directory ownership or mode is unsafe")


def _ensure_workspace_mountpoint(paths: dict, owner_uid: int = 0) -> None:
    """Create the per-run mountpoint without following or replacing filesystem entries.

    The workspace parent is root-owned and not writable by the runner group.
    Creation is relative to an already-open parent directory descriptor so a
    path substitution cannot redirect mkdir or the subsequent identity check.
    """
    parent = Path(paths["workspace_dir"])
    workspace = Path(paths["workspace"])
    if (
        not parent.is_absolute()
        or not workspace.is_absolute()
        or workspace.parent != parent
        or workspace.name in {"", ".", ".."}
    ):
        raise ValueError("workspace mountpoint is outside its fixed storage parent")

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    parent_fd = os.open(parent, flags)
    try:
        parent_stat = os.fstat(parent_fd)
        if (
            not stat.S_ISDIR(parent_stat.st_mode)
            or parent_stat.st_uid != owner_uid
            or stat.S_IMODE(parent_stat.st_mode) != _STORAGE_MODES["workspace_dir"]
        ):
            raise ValueError("workspace parent ownership or mode is unsafe")

        try:
            os.mkdir(workspace.name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass

        workspace_stat = os.stat(
            workspace.name, dir_fd=parent_fd, follow_symlinks=False
        )
        if (
            not stat.S_ISDIR(workspace_stat.st_mode)
            or workspace_stat.st_uid != owner_uid
            or stat.S_IMODE(workspace_stat.st_mode) != 0o700
        ):
            raise ValueError("workspace mountpoint ownership or mode is unsafe")
    finally:
        os.close(parent_fd)


def _open_workspace_root(path: Path) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    return os.open(path, flags)


def _set_workspace_root_owner(path: Path, invoker: dict, mount_observation: dict) -> dict:
    """Change only the mounted filesystem root's owner; never recurse."""
    descriptor = _open_workspace_root(path)
    try:
        before = os.fstat(descriptor)
        if (
            os.major(before.st_dev) != mount_observation["major"]
            or os.minor(before.st_dev) != mount_observation["minor"]
        ):
            raise ValueError("workspace root is not the verified ext4 mount")
        os.fchown(descriptor, invoker["uid"], invoker["gid"])
        os.fchmod(descriptor, 0o755)
        after = os.fstat(descriptor)
        if (
            after.st_uid != invoker["uid"]
            or after.st_gid != invoker["gid"]
            or stat.S_IMODE(after.st_mode) != 0o755
        ):
            raise ValueError("workspace root ownership or mode could not be verified")
        return {"mount_root_device": after.st_dev, "mount_root_inode": after.st_ino}
    finally:
        os.close(descriptor)


def _write_public_status(path: Path, status: dict) -> None:
    """Atomically publish a redacted root-owned status record by directory FD."""
    payload = (json.dumps(status, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    directory_fd = os.open(path.parent, directory_flags)
    temporary_name = f".{path.name}.{secrets.token_hex(12)}.tmp"
    file_fd = None
    try:
        directory_stat = os.fstat(directory_fd)
        if directory_stat.st_uid != 0 or stat.S_IMODE(directory_stat.st_mode) != 0o755:
            raise ValueError("public status directory ownership or mode is unsafe")
        file_fd = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            0o644,
            dir_fd=directory_fd,
        )
        view = memoryview(payload)
        while view:
            written = os.write(file_fd, view)
            if written <= 0:
                raise OSError("short write while publishing public status")
            view = view[written:]
        os.fchown(file_fd, 0, 0)
        os.fchmod(file_fd, 0o644)
        os.fsync(file_fd)
        os.close(file_fd)
        file_fd = None
        os.rename(temporary_name, path.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        os.fsync(directory_fd)
    except BaseException:
        if file_fd is not None:
            os.close(file_fd)
        try:
            os.unlink(temporary_name, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(directory_fd)


def _observe_ready_run(journal: dict, paths: dict, modules) -> tuple[dict, dict]:
    if (
        journal.get("schema_version") != 8
        or journal.get("run_id") != paths["workspace"].name
        or journal.get("state") != "lease_armed"
    ):
        raise ValueError("workspace journal is not at the verified ready boundary")
    identity = journal.get("identity")
    if type(identity) is not dict:
        raise ValueError("workspace journal identity is missing")
    workspace = identity.get("workspace")
    image = identity.get("image")
    loop = identity.get("loop")
    lease = identity.get("lease")
    history = identity.get("mount_history")
    generation = identity.get("current_mount")
    if (
        type(workspace) is not dict
        or workspace.get("path") != str(paths["workspace"])
        or type(image) is not dict
        or image.get("path") != str(paths["image"])
        or type(loop) is not dict
        or type(lease) is not dict
        or type(history) is not list
        or not history
        or type(generation) is not int
        or history[-1].get("generation") != generation
    ):
        raise ValueError("workspace journal does not match its fixed storage identity")

    modules.workspace_helper.verify_image_identity(paths["image"], image)
    attachment = modules.workspace_helper.open_recorded_loop_device(journal)
    try:
        loop_observation = modules.workspace_helper.verify_loop_attachment(
            attachment,
            {"device": image["device"], "inode": image["inode"], "size": image["size"]},
        )
        if loop_observation != loop:
            raise ValueError("live loop attachment differs from the durable journal")
    finally:
        attachment.close()

    mount_observation = modules.workspace_helper.observe_mount_namespace(
        paths["workspace"], loop
    )
    recorded_mount = history[-1]
    for key in (
        "mount_id", "mount_namespace_device", "mount_namespace_inode",
        "target", "filesystem", "source", "major", "minor",
    ):
        if recorded_mount.get(key) != mount_observation.get(key):
            raise ValueError("live mount differs from the durable mount generation")

    expected_executable, expected_argv = modules.systemd_lease._watchdog_command(
        str(WATCHDOG_EXECUTABLE),
        (str(LIBRARY_ROOT / "watchdog_expiry.py"), "--state-dir", str(paths["state_dir"])),
        journal["run_id"],
        journal["run_token"],
    )
    lease_observation = modules.systemd_lease.inspect_systemd_lease(
        lease,
        journal["run_id"],
        expected_executable,
        expected_argv,
        require_timer_only_start=True,
    )
    return mount_observation, lease_observation


def _prepare_operation(request: dict, invoker: dict, modules) -> dict:
    modules.diagnostic_stage = "prepare_storage_layout"
    paths = derive_storage_paths(request["run_id"])
    _verify_storage_layout(paths)

    # A completed prepare may be retried if the caller did not receive its
    # response. Inspect that exact ready journal instead of re-entering the
    # controller with an already-mounted filesystem owned by the invoker.
    modules.diagnostic_stage = "prepare_existing_ready_check"
    try:
        existing = modules.workspace_helper.read_journal(
            paths["state_dir"], request["run_id"]
        )
    except FileNotFoundError:
        existing = None
    if existing is not None and existing.get("state") == "lease_armed":
        existing_status = _inspect_operation(request, invoker, modules)
        if existing_status.get("ready") is True:
            # The runner must distinguish a newly prepared workspace from an
            # idempotent retry. Reuse is safe to inspect, but must not permit a
            # second prepare process to populate the same mount concurrently.
            existing_status["prepare_reused"] = True
            return existing_status
        raise ValueError("existing workspace is no longer at the verified ready boundary")

    modules.diagnostic_stage = "prepare_workspace_mountpoint"
    _ensure_workspace_mountpoint(paths)
    modules.diagnostic_stage = "prepare_controller"
    controller_result = modules.controller.prepare_ext4_workspace(
        state_dir=paths["state_dir"],
        run_id=request["run_id"],
        workspace=paths["workspace"],
        image=paths["image"],
        byte_limit=request["workspace_image_bytes"],
        inode_limit=request["workspace_inode_limit"],
        watchdog_executable=str(WATCHDOG_EXECUTABLE),
        watchdog_script=LIBRARY_ROOT / "watchdog_expiry.py",
        diagnostic_callback=lambda stage: setattr(modules, "diagnostic_stage", stage),
    )
    if (
        not isinstance(controller_result, dict)
        or controller_result.get("state") != "lease_armed"
        or type(controller_result.get("created_by_this_call")) is not bool
    ):
        raise ValueError("controller did not identify the origin of the prepared workspace")
    if controller_result["created_by_this_call"] is False:
        # The controller may have resumed a journal created by a concurrent
        # invocation after our initial read found no journal. Inspect it, but
        # never transfer the reused mount to Generic Runner for population.
        modules.diagnostic_stage = "prepare_concurrent_reuse_inspection"
        existing_status = _inspect_operation(request, invoker, modules)
        if existing_status.get("ready") is not True:
            raise ValueError("concurrently prepared workspace is not at the verified ready boundary")
        existing_status["prepare_reused"] = True
        return existing_status

    # The controller releases its locks before returning. Reacquire the same
    # lifecycle lock before independent verification, ownership change, and
    # public-status publication so watchdog expiry cannot race this boundary.
    modules.diagnostic_stage = "prepare_post_controller_lock"
    with modules.workspace_helper.lifecycle_session(
        paths["state_dir"], request["run_id"]
    ) as session:
        modules.diagnostic_stage = "prepare_read_journal"
        journal = session.read()
        if (
            controller_result.get("journal") != journal
        ):
            raise ValueError("controller result differs from the durable workspace journal")

        modules.diagnostic_stage = "prepare_independent_verification"
        mount_observation, lease_observation = _observe_ready_run(journal, paths, modules)
        if controller_result.get("mount_observation") != mount_observation:
            raise ValueError("controller mount observation differs from the independent observation")

        modules.diagnostic_stage = "prepare_workspace_ownership"
        root_identity = _set_workspace_root_owner(
            paths["workspace"], invoker, mount_observation
        )
        modules.diagnostic_stage = "prepare_public_status"
        status = redact_status(journal, mount_observation, lease_observation)
        if status.get("ready") is not True:
            raise ValueError("prepared workspace did not pass the complete readiness check")
        status["workspace"].update(root_identity)
        status["prepare_reused"] = False
        _write_public_status(paths["public_status"], status)
        modules.diagnostic_stage = "prepare_final_journal_check"
        if session.read() != journal:
            raise ValueError("workspace journal changed during helper preparation")
        return status


def _inspect_operation(request: dict, invoker: dict, modules) -> dict:
    del invoker  # Inspection is read-only and does not change workspace ownership.
    paths = derive_storage_paths(request["run_id"])
    _verify_storage_layout(paths)

    # Watchdog expiry takes this same lock before unmounting. Keep it held for
    # the complete read-only journal, mount, and lease observation window.
    with modules.workspace_helper.lifecycle_session(
        paths["state_dir"], request["run_id"]
    ) as session:
        journal = session.read()
        if (
            journal.get("run_id") != request["run_id"]
            or journal.get("identity", {}).get("workspace", {}).get("path") != str(paths["workspace"])
        ):
            raise ValueError("workspace journal identity differs from the fixed storage layout")
        if journal.get("state") != "lease_armed":
            return redact_status(journal)

        try:
            mount_observation, lease_observation = _observe_ready_run(journal, paths, modules)
            if session.read() != journal:
                raise ValueError("workspace journal changed during read-only inspection")
        except Exception:
            status = redact_status(journal)
            status["verification"] = "failed"
            return status
        return redact_status(journal, mount_observation, lease_observation)


def _finalizer_intent_operation(request: dict, invoker: dict, modules) -> dict:
    """Persist one exact, root-owned finalizer launch intent under the run lock."""
    modules.diagnostic_stage = "finalizer_intent_storage_layout"
    paths = derive_storage_paths(request["run_id"])
    _verify_storage_layout(paths)

    modules.diagnostic_stage = "finalizer_intent_lifecycle_lock"
    with modules.workspace_helper.lifecycle_session(
        paths["state_dir"], request["run_id"]
    ) as session:
        journal = session.read()
        if (
            journal.get("schema_version") != 8
            or journal.get("run_id") != request["run_id"]
            or journal.get("state") != "lease_armed"
            or not isinstance(journal.get("run_token"), str)
        ):
            raise ValueError("finalizer launch requires the exact ready schema-v8 journal")
        run_token = journal["run_token"]
        modules.diagnostic_stage = "finalizer_intent_ready_verification"
        _observe_ready_run(journal, paths, modules)
        if session.read() != journal:
            raise ValueError("workspace journal changed during finalizer launch verification")

        modules.diagnostic_stage = "finalizer_intent_scope_collision_check"
        available = modules.finalizer_process_scope.assert_finalizer_scope_available(
            request["run_id"], run_token
        )
        if available.get("available") is not True:
            raise ValueError("finalizer scope is not proven available")

        modules.diagnostic_stage = "finalizer_intent_record_creation"
        record = modules.finalizer_launch_intent.create_finalizer_launch_intent(
            paths["state_dir"],
            request["run_id"],
            run_token,
            request["launcher_pid"],
            invoker["uid"],
            owner_uid=0,
        )
        if session.read() != journal:
            raise ValueError("workspace journal changed while finalizer launch intent was created")
        return {
            "finalizer_scope_unit": record["scope_unit"],
            "finalizer_intent_state": record["state"],
        }


def _release_verified_root(path: Path, journal: dict, *, allow_release: bool,
                           owner_uid: int = 0) -> None:
    """Restore prepare's traversal mode only on the exact completed snapshot root."""
    if journal.get("state") != "complete":
        raise ValueError("normal workspace is not complete")
    snapshot = journal["identity"]["snapshot"]
    descriptor = _open_workspace_root(path)
    try:
        info = os.fstat(descriptor)
        if ((info.st_dev, info.st_ino) != (snapshot["device"], snapshot["inode"])
                or info.st_uid != owner_uid or stat.S_IMODE(info.st_mode) not in (0o700, 0o755)):
            raise ValueError("restored workspace identity or mode is unsafe")
        if stat.S_IMODE(info.st_mode) == 0o700:
            if not allow_release:
                raise ValueError("sealed terminal workspace requires trusted review")
            os.fchmod(descriptor, 0o755)
        os.fsync(descriptor)
        if stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o755:
            raise ValueError("restored workspace traversal mode not confirmed")
    finally:
        os.close(descriptor)


def _finalize_operation(request: dict, invoker: dict, modules) -> dict:
    """Run the state-driven normal finalization coordinator for the exact caller."""
    modules.diagnostic_stage = "finalize_storage_layout"
    paths = derive_storage_paths(request["run_id"])
    _verify_storage_layout(paths)

    modules.diagnostic_stage = "normal_finalization_coordinator"
    result = modules.normal_finalization_coordinator.finalize_normal_workspace(
        paths["state_dir"],
        request["run_id"],
        request["launcher_pid"],
        invoker["uid"],
        stage_observer=lambda stage: setattr(
            modules, "diagnostic_stage", "normal_finalization_" + stage
        ),
    )
    modules.diagnostic_stage = "normal_finalization_result_verification"
    journal = modules.workspace_helper.read_journal(
        paths["state_dir"], request["run_id"]
    )
    if journal.get("run_id") != request["run_id"] or journal.get("schema_version") != 8:
        raise ValueError("normal finalization result is not bound to the exact schema-v8 journal")
    if result.get("finalization_complete") is True:
        if (result.get("state") != "complete" or result.get("deferred")
                or result.get("recovery_handoff") or result.get("revision") != journal["revision"]):
            raise ValueError("inconsistent normal finalization result")
        modules.diagnostic_stage = "normal_finalization_release_workspace"
        _release_verified_root(paths["workspace"], journal,
                               allow_release="cleanup" in result.get("completed_stages", ()))
    return {
        "state": journal["state"],
        "journal_revision": journal["revision"],
        "finalization_complete": result.get("finalization_complete") is True,
        "deferred": result.get("deferred") is True,
        "recovery_handoff": result.get("recovery_handoff") is True,
        "service_active": result.get("service_active") is True,
    }


def _load_trusted_modules():
    trusted_parent = str(LIBRARY_ROOT.parent)
    if trusted_parent in sys.path:
        sys.path.remove(trusted_parent)
    sys.path.insert(0, trusted_parent)
    from scripts import (  # noqa: PLC0415 - import only after trusted-path verification
        ext4_workspace_controller,
        ext4_workspace_helper,
        finalizer_launch_intent,
        finalizer_process_scope,
        finalization_lease,
        normal_finalization_coordinator,
        systemd_lease,
        workspace_helper_protocol,
    )
    return SimpleNamespace(
        controller=ext4_workspace_controller,
        workspace_helper=ext4_workspace_helper,
        finalizer_launch_intent=finalizer_launch_intent,
        finalizer_process_scope=finalizer_process_scope,
        finalization_lease=finalization_lease,
        normal_finalization_coordinator=normal_finalization_coordinator,
        systemd_lease=systemd_lease,
        protocol=workspace_helper_protocol,
    )


def main(stdin=None, stdout=None, environ=None) -> int:
    """Run one bounded request and emit one redacted JSON response."""
    input_stream = sys.stdin.buffer if stdin is None else stdin
    output_stream = sys.stdout if stdout is None else stdout
    environment = os.environ if environ is None else environ
    response = {"protocol_version": 1, "ok": False, "error": "operation_failed"}

    try:
        if os.geteuid() != 0 or Path(__file__) != ENTRYPOINT_PATH:
            raise PermissionError("privileged helper installation identity is invalid")
        if len(sys.argv) != 1:
            raise ValueError("command-line arguments are not supported")
        verify_trusted_install()
        modules = _load_trusted_modules()
        payload = input_stream.read(modules.protocol.MAX_REQUEST_BYTES + 1)
        if type(payload) is not bytes:
            raise ValueError("request stream must provide bytes")
    except Exception:
        response = {"protocol_version": 1, "ok": False, "error": "operation_failed"}
    else:
        try:
            request = modules.protocol.parse_request(payload)
        except Exception:
            response = {"protocol_version": 1, "ok": False, "error": "invalid_request"}
        else:
            try:
                invoker = resolve_invoker(environment)
            except Exception:
                response = {"protocol_version": 1, "ok": False, "error": "authorization_failed"}
            else:
                try:
                    modules.diagnostic_stage = "dispatch_handler"
                    response = _dispatch_validated_request(
                        request,
                        invoker=invoker,
                        prepare_handler=lambda item, caller: _prepare_operation(item, caller, modules),
                        inspect_handler=lambda item, caller: _inspect_operation(item, caller, modules),
                        finalizer_intent_handler=lambda item, caller: _finalizer_intent_operation(item, caller, modules),
                        finalize_handler=lambda item, caller: _finalize_operation(item, caller, modules),
                    )
                except Exception:
                    response = {
                        "protocol_version": 1,
                        "ok": False,
                        "error": "operation_failed",
                        "stage": getattr(modules, "diagnostic_stage", "dispatch_handler"),
                    }

    output_stream.write(json.dumps(response, sort_keys=True, separators=(",", ":"), allow_nan=False) + chr(10))
    output_stream.flush()
    return 0 if response.get("ok") is True else 1

if __name__ == "__main__":
    raise SystemExit(main())
