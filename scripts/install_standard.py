#!/usr/bin/env python3
"""Install, check, or update a local snapshot of AI-Development-Standard.

Uses only the Python standard library. The default install refuses to overwrite
changed files. --check is read-only. --update refreshes only .ai-standard and
never overwrites project-specific instruction adapters.
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC_FILES = (
    "AI-START-HERE.md",
    "docs/CORE_RULES.md",
    "docs/DEVELOPMENT_WORKFLOW.md",
    "docs/QUALITY_GATES.md",
    "docs/SECURITY.md",
    "docs/PROJECT_PROFILES.md",
    "docs/AI_OPERATIONS.md",
    "docs/RELEASE_AND_RECOVERY.md",
    "docs/SYSTEM_ARCHITECTURE.md",
    "docs/TOOLCHAIN.md",
    "docs/AUTOMATION.md",
    "docs/RESULT_ACCEPTANCE.md",
    "docs/ADOPTION.md",
)
ADAPTER_FILES = {
    "AGENTS.md": ROOT / "templates/integration/AGENTS.md",
    ".github/copilot-instructions.md": ROOT / "templates/integration/copilot-instructions.md",
}
SNAPSHOT_FILES = tuple(f".ai-standard/{name}" for name in DOC_FILES) + (
    ".ai-standard/README.md",
    ".ai-standard/STANDARD_VERSION",
)


def build_plan(target: Path) -> dict[Path, Path]:
    plan: dict[Path, Path] = {}
    for relative in DOC_FILES:
        source = ROOT / relative
        if not source.is_file():
            raise FileNotFoundError(f"Required standard file is missing: {source}")
        plan[target / ".ai-standard" / relative] = source
    plan[target / ".ai-standard/README.md"] = ROOT / "templates/integration/STANDARD-README.md"
    plan[target / ".ai-standard/STANDARD_VERSION"] = ROOT / "templates/integration/STANDARD_VERSION"
    for relative, source in ADAPTER_FILES.items():
        if not source.is_file():
            raise FileNotFoundError(f"Adapter template is missing: {source}")
        plan[target / relative] = source
    return plan


def install(target: Path, force: bool = False, dry_run: bool = False,
            check: bool = False, update: bool = False) -> int:
    target = target.expanduser().resolve()
    if not target.exists() or not target.is_dir():
        print(f"Target directory does not exist or is not a directory: {target}", file=sys.stderr)
        return 2
    if sum((check, update, force)) > 1:
        print("Use only one of --check, --update, or --force.", file=sys.stderr)
        return 2

    plan = build_plan(target)
    snapshot = {destination: source for destination, source in plan.items()
                if destination.relative_to(target).as_posix() in SNAPSHOT_FILES}
    adapters = {destination: source for destination, source in plan.items()
                if destination not in snapshot}

    if check:
        missing = [dst for dst in plan if not dst.exists()]
        # Compare the versioned snapshot byte-for-byte. Existing adapters are
        # project-owned and may be customized; only their presence is required.
        outdated = [dst for dst, src in snapshot.items()
                    if dst.is_file() and dst.read_bytes() != src.read_bytes()]
        if not missing and not outdated:
            version = (target / ".ai-standard/STANDARD_VERSION").read_text(encoding="utf-8").strip()
            print(f"Standard is up to date (version {version}).")
            return 0
        print("Standard is not up to date.")
        for path in missing:
            print(f"MISSING {path.relative_to(target)}")
        for path in outdated:
            print(f"OUTDATED {path.relative_to(target)}")
        print("Run with --update to refresh .ai-standard. Project instruction adapters are left unchanged.")
        return 4

    if update:
        # Project-owned adapters are intentionally never overwritten by --update.
        # Missing adapters may be added; existing adapters are preserved.
        write_plan = dict(snapshot)
        for dst, src in adapters.items():
            if not dst.exists():
                write_plan[dst] = src
        conflicts = []
    else:
        write_plan = plan
        conflicts = [
            dst for dst, src in write_plan.items()
            if dst.exists() and dst.read_bytes() != src.read_bytes()
        ]
        if conflicts and not force:
            print("Installation stopped: these files already exist with different contents:", file=sys.stderr)
            for path in conflicts:
                print(f"- {path.relative_to(target)}", file=sys.stderr)
            print("Review the files; use --update for the standard snapshot or --force only when replacement is intended.", file=sys.stderr)
            return 3

    for destination, source in write_plan.items():
        if destination.exists() and destination.read_bytes() == source.read_bytes():
            print(f"OK {destination.relative_to(target)}")
            continue
        action = "UPDATE" if destination.exists() else "CREATE"
        print(f"{action} {destination.relative_to(target)}")
        if not dry_run:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)

    if dry_run:
        print(f"Dry run complete: {len(write_plan)} managed files examined; no files written.")
    elif update:
        version = (target / ".ai-standard/STANDARD_VERSION").read_text(encoding="utf-8").strip()
        print(f"Standard snapshot updated to version {version}. Existing project adapters were preserved.")
    else:
        print(f"Installation complete: {len(write_plan)} managed files examined.")
    print("Review project-specific instructions before asking an AI assistant to modify the project.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path, help="Path to the root of the target repository")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="Read-only check for missing or outdated files")
    modes.add_argument("--update", action="store_true", help="Update .ai-standard snapshot; preserve existing project adapters")
    modes.add_argument("--force", action="store_true", help="Replace all managed files, including adapters, after reviewing conflicts")
    parser.add_argument("--dry-run", action="store_true", help="Show planned changes without writing files")
    args = parser.parse_args()
    return install(args.target, force=args.force, dry_run=args.dry_run,
                   check=args.check, update=args.update)


if __name__ == "__main__":
    raise SystemExit(main())
