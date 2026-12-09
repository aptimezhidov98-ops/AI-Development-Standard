"""Controller-owned, intent-first preparation of a bounded ext4 workspace.

This module deliberately does not launch a candidate agent and does not alter
the generic benchmark runner. Every externally visible lifecycle side effect is
preceded by a durable journal intent and independently verified before the
journal advances. Ambiguous failures are left for explicit reconciliation.
"""
from __future__ import annotations

import os
from pathlib import Path
import stat
import sys

try:
    from . import ext4_workspace_helper as helper
    from . import initial_image_orphan_inspection
    from . import loop_attachment_recovery
    from . import mount_namespace_witness
    from . import mount_intent_recovery
    from . import recovery_inspection
    from . import recovery_orchestrator
    from . import systemd_lease
    from . import watchdog_recovery
except ImportError:  # Support direct execution from the scripts directory.
    import ext4_workspace_helper as helper
    import initial_image_orphan_inspection
    import loop_attachment_recovery
    import mount_namespace_witness
    import mount_intent_recovery
    import recovery_inspection
    import recovery_orchestrator
    import systemd_lease
    import watchdog_recovery




_RECOVERY_HANDOFF_STATES = frozenset({
    "recovery_inspection_intent",
    "recovery_inspected",
    "recovery_mount_intent",
    "recovery_mounted",
})


_WATCHDOG_RECOVERY_STATES = frozenset({
    "watchdog_expiry_intent",
    "watchdog_candidate_stop_intent",
    "watchdog_candidate_stopped",
    "watchdog_unmount_intent",
    "watchdog_unmounted",
    "watchdog_lease_stop_intent",
    "watchdog_lease_stopped",
    "recovery_required",
})


class WorkspaceRecoveryRequired(RuntimeError):
    """Preparation found a watchdog-cleaned workspace that is not ready."""

    def __init__(self, result: dict):
        self.result = result
        super().__init__("workspace recovery is required; workspace is not ready")


class WorkspaceRecoveryDeferred(RuntimeError):
    """Preparation was deferred because the exact watchdog service is active."""

    def __init__(self, result: dict):
        self.result = result
        super().__init__("workspace recovery is deferred until the watchdog service exits")


def recover_interrupted_watchdog_expiry(
    state_dir: Path, run_id: str, *,
    watchdog_executable: str | None = None,
    watchdog_script: Path | None = None,
    cgroup_root: Path = Path("/sys/fs/cgroup"), runner=None,
) -> dict:
    """Reconcile expiry, then inspect schema-v8 resources after releasing locks."""
    state_dir = Path(state_dir)
    if not state_dir.is_absolute() or str(state_dir) != os.path.abspath(os.fspath(state_dir)):
        raise ValueError("state directory must be a canonical absolute path")
    executable, script = _validate_watchdog_command_paths(
        state_dir, watchdog_executable, watchdog_script
    )
    watchdog_arguments = (str(script), "--state-dir", str(state_dir))
    with helper.workspace_ownership_lock(state_dir):
        with helper.lifecycle_session(state_dir, run_id) as session:
            journal = session.read()
            expected_executable, expected_argv = systemd_lease._watchdog_command(
                executable,
                watchdog_arguments,
                run_id,
                journal.get("run_token"),
            )
            kwargs = {
                "cgroup_root": cgroup_root,
                "expected_executable": expected_executable,
                "expected_argv": expected_argv,
            }
            if runner is not None:
                kwargs["runner"] = runner
            result = watchdog_recovery.reconcile_interrupted_watchdog_expiry(
                session, **kwargs
            )

    # Inspection owns and reacquires both locks itself. Never call it while the
    # non-reentrant LifecycleSession or the ownership lock is still held.
    if result.get("deferred") or result.get("service_active"):
        return {
            **result,
            "workspace_ready": False,
            "recovery_required": False,
        }
    if result.get("state") != "recovery_required":
        return result

    if journal.get("schema_version") != 8:
        return {
            **result,
            "workspace_ready": False,
            "remount_authorized": False,
            "inspection_skipped": "schema_v8_required",
        }

    inspection_kwargs = {"cgroup_root": cgroup_root}
    if runner is not None:
        inspection_kwargs["systemd_runner"] = runner
    inspection = recovery_inspection.inspect_recovery_workspace(
        state_dir, run_id, **inspection_kwargs
    )
    return {
        **result,
        "state": inspection["state"],
        "recovery_required": True,
        "workspace_ready": False,
        "remount_authorized": False,
        "inspection": inspection,
    }

def recover_ext4_workspace(
    state_dir: Path,
    run_id: str,
    *,
    watchdog_executable: str | None = None,
    watchdog_script: Path | None = None,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    runner=None,
) -> dict:
    """Explicitly resume schema-v8 recovery through verified terminal cleanup.

    This operation is intentionally separate from prepare_ext4_workspace:
    callers must opt into remount, snapshot, restore/publication, and cleanup.
    Watchdog-expiry states are first reconciled and inspected; only an exact
    schema-v8 recovery_inspected handoff may enter the state-driven orchestrator.
    """
    state_dir = Path(state_dir)
    if (
        not state_dir.is_absolute()
        or str(state_dir) != os.path.abspath(os.fspath(state_dir))
    ):
        raise ValueError("state directory must be a canonical absolute path")
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("a valid run identifier is required")

    journal = helper.read_journal(state_dir, run_id)
    if (
        not isinstance(journal, dict)
        or journal.get("run_id") != run_id
        or journal.get("schema_version") not in {7, 8}
        or not isinstance(journal.get("state"), str)
    ):
        raise ValueError("recovery requires the exact run journal")

    state = journal["state"]
    if state in _WATCHDOG_RECOVERY_STATES:
        watchdog_kwargs = {
            "watchdog_executable": watchdog_executable,
            "watchdog_script": watchdog_script,
            "cgroup_root": cgroup_root,
        }
        if runner is not None:
            watchdog_kwargs["runner"] = runner
        handoff = recover_interrupted_watchdog_expiry(
            state_dir, run_id, **watchdog_kwargs
        )
        if handoff.get("deferred") or handoff.get("service_active"):
            raise WorkspaceRecoveryDeferred(handoff)
        if (
            journal.get("schema_version") != 8
            or handoff.get("state") != "recovery_inspected"
            or handoff.get("recovery_required") is not True
            or handoff.get("workspace_ready") is not False
            or handoff.get("remount_authorized") is not False
        ):
            raise WorkspaceRecoveryRequired(handoff)

        # The watchdog reconciler owns its locks. Re-read after it returns so
        # orchestration starts only from the exact durable inspection handoff.
        journal = helper.read_journal(state_dir, run_id)
        if (
            not isinstance(journal, dict)
            or journal.get("schema_version") != 8
            or journal.get("run_id") != run_id
            or journal.get("state") != "recovery_inspected"
        ):
            raise WorkspaceRecoveryRequired({
                **handoff,
                "state": journal.get("state") if isinstance(journal, dict) else None,
                "workspace_ready": False,
                "remount_authorized": False,
            })
        state = journal["state"]

    if journal.get("schema_version") != 8:
        raise ValueError("automatic full recovery requires schema v8")
    if not recovery_orchestrator.supports_recovery_state(state):
        raise ValueError(f"journal state is not a recovery boundary: {state}")

    result = recovery_orchestrator.recover_workspace_to_completion(
        state_dir, run_id
    )
    if (
        not isinstance(result, dict)
        or result.get("state") != "complete"
        or result.get("recovery_complete") is not True
        or result.get("workspace_ready") is not False
        or result.get("quota_enabled") is not False
    ):
        raise RuntimeError("full workspace recovery did not confirm a safe terminal result")
    return result


def _require_protected_directory(path: Path, label: str) -> None:
    path = Path(path)
    if (
        not path.is_absolute()
        or str(path) != os.path.abspath(os.fspath(path))
        or path.is_symlink()
        or not path.is_dir()
    ):
        raise ValueError(f"{label} must be an existing canonical directory")
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"{label} must be a real directory")
    if info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
        raise ValueError(f"{label} must be root-owned and not group/world writable")


def _preflight_paths(state_dir: Path, workspace: Path, image: Path) -> None:
    helper._require_root()
    state_dir = Path(state_dir)
    workspace = Path(workspace)
    image = Path(image)
    if any(".." in path.parts for path in (state_dir, workspace, image)):
        raise ValueError("controller paths must not contain parent traversal")
    for path, label in (
        (state_dir, "state directory"),
        (workspace.parent, "workspace parent"),
        (workspace, "workspace mountpoint"),
        (image.parent, "backing-image parent"),
    ):
        _require_protected_directory(path, label)
    if workspace == image or workspace in image.parents or image in workspace.parents:
        raise ValueError("workspace and backing image must not be nested or overlap")
    if any(character.isspace() for character in str(state_dir)):
        raise ValueError("state directory path cannot contain whitespace in the watchdog command")


def _validate_watchdog_command_paths(
    state_dir: Path, executable: str | None, script: Path | None
) -> tuple[str, Path]:
    """Reject an unusable systemd command before creating storage side effects."""
    executable = executable or sys.executable
    if (
        not isinstance(executable, str)
        or not executable.startswith("/")
        or executable != os.path.normpath(executable)
        or any(character.isspace() for character in executable)
        or ";" in executable
        or chr(0) in executable
    ):
        raise ValueError("watchdog executable must be a canonical absolute single-token path")
    resolved_executable = os.path.realpath(executable)
    if (
        any(character.isspace() for character in resolved_executable)
        or ";" in resolved_executable
        or chr(0) in resolved_executable
        or not os.path.isfile(resolved_executable)
        or not os.access(resolved_executable, os.X_OK)
    ):
        raise ValueError("watchdog executable is not a usable installed executable")

    script_path = Path(
        script or Path(__file__).with_name("watchdog_expiry.py")
    ).resolve()
    script_text = str(script_path)
    if (
        not script_path.is_absolute()
        or any(character.isspace() for character in script_text)
        or ";" in script_text
        or chr(0) in script_text
        or not script_path.is_file()
    ):
        raise ValueError("watchdog script must be an existing canonical single-token path")
    state_text = str(state_dir)
    if (
        any(character.isspace() for character in state_text)
        or ";" in state_text
        or chr(0) in state_text
    ):
        raise ValueError("state directory path is not safe for the watchdog command")
    return executable, script_path


def prepare_ext4_workspace(
    state_dir: Path,
    run_id: str,
    workspace: Path,
    image: Path,
    byte_limit: int,
    inode_limit: int,
    *,
    watchdog_delay_seconds: int = 3600,
    watchdog_executable: str | None = None,
    watchdog_script: Path | None = None,
    diagnostic_callback=None,
) -> dict:
    """Prepare and lease one ext4 workspace; never start an external agent.

    On failure, durable intent and any created kernel/storage resources remain
    available for a future reconciler. This function intentionally performs no
    best-effort rollback after an intent may correspond to a real side effect.
    """
    def mark(stage: str) -> None:
        if diagnostic_callback is not None:
            diagnostic_callback(stage)

    mark("controller_preflight")
    state_dir = Path(state_dir)
    workspace = Path(workspace)
    image = Path(image)
    _preflight_paths(state_dir, workspace, image)
    executable, script = _validate_watchdog_command_paths(
        state_dir, watchdog_executable, watchdog_script
    )

    # The constructor takes the global ownership lock internally. Do not hold
    # it here: its lock is non-reentrant and must precede the per-run lock.
    try:
        existing = helper.read_journal(state_dir, run_id)
    except FileNotFoundError:
        existing = None

    recovered_attachment = None
    watchdog_arguments = (str(script), "--state-dir", str(state_dir))
    created_by_this_call = False

    if existing is not None and existing.get("state") in _WATCHDOG_RECOVERY_STATES:
        recovery = recover_interrupted_watchdog_expiry(
            state_dir,
            run_id,
            watchdog_executable=executable,
            watchdog_script=script,
        )
        if recovery.get("deferred") or recovery.get("service_active"):
            raise WorkspaceRecoveryDeferred(recovery)
        if recovery.get("recovery_required") or recovery.get("state") == "recovery_required":
            raise WorkspaceRecoveryRequired(recovery)
        raise RuntimeError("watchdog recovery did not produce an explicit non-ready outcome")

    if existing is not None and existing.get("state") == "recovery_inspection_intent":
        inspection = recovery_inspection.inspect_recovery_workspace(state_dir, run_id)
        raise WorkspaceRecoveryRequired({
            "state": inspection["state"],
            "recovery_required": True,
            "workspace_ready": False,
            "remount_authorized": False,
            "inspection": inspection,
        })

    if existing is not None and existing.get("state") in _RECOVERY_HANDOFF_STATES:
        raise WorkspaceRecoveryRequired({
            "state": existing["state"],
            "recovery_required": True,
            "workspace_ready": False,
            "remount_authorized": False,
        })

    def finish_watchdog_lease(record):
        """Arm, reconcile, or read-only inspect the exact run-bound watchdog lease."""
        state = record.get("state")
        with helper.workspace_ownership_lock(state_dir) as ownership_dir_fd:
            with helper.lifecycle_session(state_dir, run_id) as session:
                current = session.read()
                if (
                    current.get("schema_version") != 8
                    or current.get("run_id") != run_id
                    or current.get("run_token") != record.get("run_token")
                    or current.get("state") != state
                    or current.get("revision") != record.get("revision")
                    or current.get("identity") != record.get("identity")
                ):
                    raise RuntimeError("workspace journal changed before watchdog lease continuation")
    
                mount_verification = mount_intent_recovery.verify_recorded_initial_mount_at(
                    ownership_dir_fd,
                    session,
                    workspace,
                    image,
                    byte_limit,
                    inode_limit,
                )

                if state == "mounted":
                    if current.get("identity", {}).get("lease") is not None:
                        raise ValueError("mounted journal unexpectedly already contains a watchdog lease")
                    lease_result = systemd_lease.arm_systemd_lease(
                        session,
                        executable,
                        watchdog_arguments,
                        delay_seconds=watchdog_delay_seconds,
                    )
                elif state == "lease_arm_intent":
                    expected_lease = systemd_lease.systemd_lease_identity(
                        run_id, current["run_token"]
                    )
                    if current.get("identity", {}).get("lease") != expected_lease:
                        raise ValueError("lease-arm intent does not contain this run's exact unit pair")
                    lease_result = systemd_lease.reconcile_systemd_lease_arm(
                        session,
                        executable,
                        watchdog_arguments,
                        delay_seconds=watchdog_delay_seconds,
                    )
                elif state == "lease_armed":
                    lease = current.get("identity", {}).get("lease")
                    expected_lease = systemd_lease.systemd_lease_identity(
                        run_id, current["run_token"]
                    )
                    if lease != expected_lease:
                        raise ValueError("armed watchdog lease does not match this run's exact unit pair")
                    expected_executable, expected_argv = systemd_lease._watchdog_command(
                        executable, watchdog_arguments, run_id, current["run_token"]
                    )
                    observation = systemd_lease.inspect_systemd_lease(
                        lease,
                        run_id,
                        expected_executable,
                        expected_argv,
                        require_timer_only_start=True,
                    )
                    if (
                        observation.get("timer", {}).get("active_state") != "active"
                        or observation.get("service", {}).get("active_state") != "inactive"
                        or observation.get("pending_jobs") != []
                    ):
                        raise RuntimeError("recorded watchdog lease is not in the exact armed state")
                    if session.read() != current:
                        raise RuntimeError("watchdog journal changed during read-only lease inspection")
                    lease_result = {"journal": current, "observation": observation}
                else:
                    raise ValueError("journal is not at a supported watchdog lease continuation boundary")

        final_journal = helper.read_journal(state_dir, run_id)
        if (
            final_journal.get("schema_version") != 8
            or final_journal.get("state") != "lease_armed"
            or final_journal.get("identity", {}).get("lease") is None
            or not isinstance(lease_result, dict)
            or lease_result.get("journal") != final_journal
            or not isinstance(lease_result.get("observation"), dict)
        ):
            raise RuntimeError("watchdog lease identity/state could not be independently confirmed")
        return {
            "run_id": run_id,
            "state": "lease_armed",
            "journal": final_journal,
            "lease_observation": lease_result["observation"],
            "mount_observation": mount_verification["mount"],
            "created_by_this_call": created_by_this_call,
        }

    def resume_known_journal(record):
        nonlocal recovered_attachment
        state = record.get("state")
        if state == "image_create_intent":
            try:
                return helper.resume_initial_image_creation(
                    state_dir, run_id, workspace, image, byte_limit, inode_limit
                )
            except ValueError as resume_error:
                # The inspector is diagnostic-only. It must never turn an
                # ambiguous image into a successful recovery or mask the
                # original fail-closed exception when its own checks fail.
                try:
                    report = initial_image_orphan_inspection.inspect_unrecorded_initial_image(
                        state_dir, run_id, workspace, image, byte_limit, inode_limit
                    )
                except Exception:
                    raise resume_error
                resume_error.orphan_inspection = report
                if hasattr(resume_error, "add_note"):
                    resume_error.add_note(
                        "Read-only orphan image inspection: "
                        f"{report.get('status', 'inspection completed without a status')}"
                    )
                raise
        if state in {"image_created", "filesystem_formatted"}:
            return record
        if state == "filesystem_format_intent":
            return helper.resume_initial_formatting(
                state_dir, run_id, workspace, image, byte_limit, inode_limit
            )
        if state in {"loop_attach_intent", "loop_attached"}:
            recovered_attachment, recovered_journal = (
                loop_attachment_recovery.recover_loop_attachment_intent(
                    state_dir, run_id
                )
            )
            return recovered_journal
        if state == "mount_intent":
            recovery_result = mount_intent_recovery.reconcile_initial_mount_intent(
                state_dir, run_id, workspace, image, byte_limit, inode_limit
            )
            recovered_journal = helper.read_journal(state_dir, run_id)
            if (
                not isinstance(recovery_result, dict)
                or recovery_result.get("state") != "mounted"
                or recovery_result.get("mount_generation") != 1
                or recovered_journal.get("state") != "mounted"
                or recovered_journal.get("identity", {}).get("current_mount") != 1
                or len(recovered_journal.get("identity", {}).get("mount_history", [])) != 1
            ):
                raise RuntimeError("initial mount-intent recovery did not durably verify generation one")
            return recovered_journal
        if state in {"mounted", "lease_arm_intent", "lease_armed"}:
            return record
        raise ValueError("existing journal is not at a supported initial preparation recovery boundary")

    if existing is None:
        mark("controller_create_initial_journal")
        try:
            initial = helper.create_initial_workspace_journal(
                state_dir, run_id, workspace, image, byte_limit, inode_limit
            )
            created_by_this_call = True
        except (FileExistsError, ValueError):
            # Recheck after a concurrent creator may have won the initial
            # journal race. Never reinterpret the constructor error without
            # finding and validating the winner's durable journal.
            try:
                concurrent = helper.read_journal(state_dir, run_id)
            except FileNotFoundError:
                raise
            initial = resume_known_journal(concurrent)
            created_by_this_call = False
    else:
        mark("controller_resume_existing_journal")
        initial = resume_known_journal(existing)
        created_by_this_call = False

    if initial.get("schema_version") != 8:
        raise RuntimeError("initial schema-v8 journal was not durably verified")
    if initial.get("state") in {"mounted", "lease_arm_intent", "lease_armed"}:
        return finish_watchdog_lease(initial)
    if initial.get("state") == "image_create_intent":
        mark("controller_create_sparse_image")
        image_identity = helper.create_sparse_image(image, byte_limit)
        journal = helper.transition_journal(
            state_dir, run_id, "image_create_intent", "image_created",
            {"image": image_identity},
        )
        if journal.get("state") != "image_created":
            raise RuntimeError("image-created journal transition was not verified")
    elif initial.get("state") in {"image_created", "filesystem_formatted", "loop_attached"}:
        journal = initial
    else:
        raise ValueError("existing journal is not at a supported initial preparation boundary")

    if journal.get("state") == "image_created":
        journal = helper.transition_journal(
            state_dir, run_id, "image_created", "filesystem_format_intent"
        )
        if journal.get("state") != "filesystem_format_intent":
            raise RuntimeError("filesystem-format intent was not persisted")

        image_record = journal["identity"]["image"]
        mark("controller_format_ext4_image")
        helper.format_image(image, image_record, inode_limit)
        helper.verify_formatted_image(image, image_record, inode_limit)
        journal = helper.transition_journal(
            state_dir, run_id, "filesystem_format_intent", "filesystem_formatted"
        )
        if journal.get("state") != "filesystem_formatted":
            raise RuntimeError("formatted-filesystem journal transition was not verified")
    elif journal.get("state") not in {"filesystem_formatted", "loop_attached"}:
        raise ValueError("filesystem-format recovery did not reach a verified state")

    # Recovered format-intent journals skip the formatting branch above.
    # Reload the immutable image identity from the durable journal in both paths.
    image_record = journal["identity"]["image"]

    if journal.get("state") == "filesystem_formatted":
        journal = helper.transition_journal(
            state_dir, run_id, "filesystem_formatted", "loop_attach_intent"
        )
        if journal.get("state") != "loop_attach_intent":
            raise RuntimeError("loop-attach intent was not persisted")
        mark("controller_attach_loop_device")
        attachment = helper.attach_loop_device(image, image_record)
    elif journal.get("state") == "loop_attached" and recovered_attachment is not None:
        attachment = recovered_attachment
    else:
        raise ValueError("loop attachment recovery did not provide a verified open descriptor")

    try:
        loop_identity = helper.verify_loop_attachment(attachment, image_record)
        if journal.get("state") == "loop_attach_intent":
            journal = helper.transition_journal(
                state_dir, run_id, "loop_attach_intent", "loop_attached",
                {"loop": loop_identity},
            )
            if journal.get("state") != "loop_attached":
                raise RuntimeError("loop attachment journal transition was not verified")
        elif journal.get("identity", {}).get("loop") != loop_identity:
            raise RuntimeError("recovered loop identity differs from the durable journal")

        # Publish and read back the exact namespace witness before the
        # durable mount_intent transition. The witness helper owns the
        # ownership-lock -> per-run-lock order and performs no mount.
        mark("controller_prepare_mount_namespace_witness")
        witness = mount_namespace_witness.prepare_mount_namespace_witness(
            state_dir, run_id
        )
        expected_witness = {
            "run_id": run_id,
            "run_token": journal.get("run_token"),
            "journal_revision": journal.get("revision", -1) + 1,
            "workspace_identity": journal.get("identity", {}).get("workspace"),
            "image_identity": journal.get("identity", {}).get("image"),
            "loop_identity": journal.get("identity", {}).get("loop"),
        }
        if (
            not isinstance(witness, dict)
            or any(witness.get(key) != value for key, value in expected_witness.items())
            or type(witness.get("namespace_device")) is not int
            or type(witness.get("namespace_inode")) is not int
            or witness.get("namespace_inode", 0) <= 0
            or type(witness.get("protocol_version")) is not int
            or witness.get("protocol_version") != 1
        ):
            raise RuntimeError("durable mount namespace witness could not be independently confirmed")

        journal = helper.transition_journal(
            state_dir, run_id, "loop_attached", "mount_intent"
        )
        if journal.get("state") != "mount_intent":
            raise RuntimeError("mount intent was not persisted")

        # mount_image_and_record owns its lifecycle lock. Never wrap it in an
        # outer lifecycle_session, which would deadlock on the non-reentrant lock.
        mark("controller_mount_image")
        journal = helper.mount_image_and_record(
            state_dir, run_id, image, workspace, attachment
        )
        if journal.get("state") != "mounted":
            raise RuntimeError("mount was not independently observed and journaled")

        mark("controller_finish_watchdog_lease")
        return finish_watchdog_lease(journal)
    finally:
        # Closing the descriptor does not detach the loop device. The journal
        # owns its identity; detachment is a separate intent-first lifecycle step.
        attachment.close()
