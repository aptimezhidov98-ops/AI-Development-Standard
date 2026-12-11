#!/usr/bin/env python3
"""Build a minimal Debian package for the trusted workspace helper.

The build is unprivileged. The resulting archive assigns root ownership through
dpkg-deb's --root-owner-group option and contains no maintainer scripts.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


PACKAGE_NAME = "ai-development-standard-workspace-helper"
PACKAGE_VERSION = "0.1.0"

TRUSTED_MODULES = (
    "__init__.py",
    "candidate_process_scope.py",
    "candidate_scope.py",
    "ext4_workspace_controller.py",
    "ext4_workspace_helper.py",
    "finalizer_process_scope.py",
    "finalization_lease.py",
    "finalizer_launch_intent.py",
    "normal_finalization_coordinator.py",
    "initial_image_orphan_inspection.py",
    "loop_attachment_recovery.py",
    "mount_intent_recovery.py",
    "mount_namespace_witness.py",
    "process_scope.py",
    "recovery_cleanup.py",
    "recovery_freeze_snapshot.py",
    "recovery_inspection.py",
    "recovery_orchestrator.py",
    "recovery_remount.py",
    "recovery_restore_publish.py",
    "recovery_unmount_detach.py",
    "systemd_lease.py",
    "watchdog_expiry.py",
    "watchdog_recovery.py",
    "workspace_helper_protocol.py",
    "workspace_snapshot.py",
)

STORAGE_DIRECTORIES = {
    "var/lib/ai-development-standard": 0o711,
    "var/lib/ai-development-standard/state": 0o700,
    "var/lib/ai-development-standard/images": 0o700,
    "var/lib/ai-development-standard/workspaces": 0o711,
    "var/lib/ai-development-standard/public": 0o755,
}


def _copy_file(source: Path, destination: Path, mode: int) -> None:
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"required package source is missing or unsafe: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    destination.chmod(mode)


def _make_directory(root: Path, relative: str, mode: int) -> None:
    directory = root / relative
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(mode)


def build_package(source_root: Path, output: Path) -> Path:
    source_root = Path(source_root).resolve()
    output = Path(output).expanduser().resolve()
    control_source = source_root / "packaging" / "debian" / "control"
    sudoers_source = source_root / "packaging" / "debian" / "sudoers.example"
    install_guide = source_root / "docs" / "benchmark-runs" / "PRIVILEGED-WORKSPACE-HELPER-INSTALL.md"

    for required in (control_source, sudoers_source, install_guide):
        if required.is_symlink() or not required.is_file():
            raise ValueError(f"required package metadata or documentation is missing: {required}")

    clean_result = subprocess.run(
        ["git", "diff", "--quiet", "HEAD", "--"],
        cwd=source_root,
        check=False,
    )
    if clean_result.returncode != 0:
        raise ValueError("build the helper package only from a clean tracked worktree")
    source_commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"],
        cwd=source_root,
        text=True,
    ).strip()
    if re.fullmatch(r"[0-9a-f]{40}", source_commit) is None:
        raise ValueError("could not identify the exact source commit")

    output.parent.mkdir(parents=True, exist_ok=True)
    output.unlink(missing_ok=True)

    with tempfile.TemporaryDirectory(prefix="ai-development-standard-package-") as temporary:
        stage = Path(temporary) / "root"
        (stage / "DEBIAN").mkdir(parents=True)
        _copy_file(control_source, stage / "DEBIAN" / "control", 0o644)

        entrypoint_source = source_root / "scripts" / "workspace_helper.py"
        entrypoint_destination = (
            stage / "usr" / "libexec" / "ai-development-standard" / "workspace_helper.py"
        )
        _copy_file(entrypoint_source, entrypoint_destination, 0o755)

        library_root = stage / "usr" / "lib" / "ai-development-standard" / "scripts"
        library_root.mkdir(parents=True)
        library_root.chmod(0o755)
        for module_name in TRUSTED_MODULES:
            _copy_file(
                source_root / "scripts" / module_name,
                library_root / module_name,
                0o644,
            )

        documentation_root = (
            stage / "usr" / "share" / "doc" / PACKAGE_NAME
        )
        _copy_file(sudoers_source, documentation_root / "sudoers.example", 0o440)
        _copy_file(install_guide, documentation_root / "README.install", 0o644)
        build_info = (
            f"Package: {PACKAGE_NAME}\n"
            f"Package-Version: {PACKAGE_VERSION}\n"
            f"Source-Commit: {source_commit}\n"
            "Source-Tracked-Tree-Clean: yes\n"
        )
        build_info_path = documentation_root / "BUILD-INFO"
        build_info_path.write_text(build_info, encoding="utf-8")
        build_info_path.chmod(0o644)

        for relative, mode in STORAGE_DIRECTORIES.items():
            _make_directory(stage, relative, mode)

        if shutil.which("dpkg-deb") is None:
            raise RuntimeError("dpkg-deb is required to build the Debian package")

        subprocess.run(
            [
                "dpkg-deb",
                "--build",
                "--root-owner-group",
                str(stage),
                str(output),
            ],
            check=True,
            text=True,
            capture_output=True,
        )

    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        required=True,
        help="destination .deb path (the parent directory is created if needed)",
    )
    arguments = parser.parse_args()
    repository_root = Path(__file__).resolve().parents[1]
    package = build_package(repository_root, Path(arguments.output))
    print(package)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
