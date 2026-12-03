#!/usr/bin/env python3
"""Install a local snapshot of AI-Development-Standard into another repository.

The installer is offline and uses only the Python standard library.
It refuses to overwrite differing files unless --force is supplied.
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


def build_plan(target: Path) -> dict[Path, Path]:
    plan: dict[Path, Path] = {}
    for relative in DOC_FILES:
        source = ROOT / relative
        if not source.is_file():
            raise FileNotFoundError(f"Required standard file is missing: {source}")
        plan[target / ".ai-standard" / relative] = source
    readme = target / ".ai-standard" / "README.md"
    plan[readme] = ROOT / "templates/integration/STANDARD-README.md"
    version = target / ".ai-standard" / "STANDARD_VERSION"
    plan[version] = ROOT / "templates/integration/STANDARD_VERSION"
    for relative, source in ADAPTER_FILES.items():
        if not source.is_file():
            raise FileNotFoundError(f"Adapter template is missing: {source}")
        plan[target / relative] = source
    return plan


def install(target: Path, force: bool = False, dry_run: bool = False) -> int:
    target = target.expanduser().resolve()
    if not target.exists() or not target.is_dir():
        print(f"Target directory does not exist or is not a directory: {target}", file=sys.stderr)
        return 2
    plan = build_plan(target)
    conflicts = [
        destination for destination, source in plan.items()
        if destination.exists() and destination.read_bytes() != source.read_bytes()
    ]
    if conflicts and not force:
        print("Installation stopped: these files already exist with different contents:", file=sys.stderr)
        for path in conflicts:
            print(f"- {path.relative_to(target)}", file=sys.stderr)
        print("Back up or review them, then rerun with --force to replace these managed files.", file=sys.stderr)
        return 3

    for destination, source in plan.items():
        action = "UPDATE" if destination.exists() else "CREATE"
        print(f"{action} {destination.relative_to(target)}")
        if not dry_run:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)

    print(f"{'Dry run complete' if dry_run else 'Installation complete'}: {len(plan)} managed files.")
    print("Review AGENTS.md and .github/copilot-instructions.md; adapt project-specific rules if needed.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path, help="Path to the root of the target repository")
    parser.add_argument("--force", action="store_true", help="Replace differing managed files after reviewing conflicts")
    parser.add_argument("--dry-run", action="store_true", help="Show planned changes without writing files")
    args = parser.parse_args()
    return install(args.target, force=args.force, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
