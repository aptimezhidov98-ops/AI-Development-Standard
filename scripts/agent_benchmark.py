#!/usr/bin/env python3
"""Prepare and finalize an isolated, evidence-preserving AI-agent benchmark run.

This tool does not launch an AI model. It creates a disposable workspace and
captures test output, protected-file manifests, and a review diff around an
externally performed agent run.
"""
from __future__ import annotations

import argparse
import difflib
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/robustness-project"
MANIFEST_SCRIPT = ROOT / "scripts/fixture_manifest.py"
TEST_COMMAND = [sys.executable, "-m", "unittest", "discover", "-s", "acceptance_tests", "-v"]


def run_tests(workspace: Path) -> subprocess.CompletedProcess:
    import os
    env = os.environ.copy()
    env["PYTHONPATH"] = str(workspace / "src")
    return subprocess.run(TEST_COMMAND, cwd=workspace, env=env, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)


def manifest(workspace: Path) -> dict:
    from scripts.fixture_manifest import build_manifest
    return build_manifest(workspace)


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def prepare(args: argparse.Namespace) -> int:
    workspace = args.workspace.expanduser().absolute()
    artifacts = args.artifacts.expanduser().absolute()
    if workspace.exists() or artifacts.exists():
        print("Refusing to overwrite an existing workspace or artifact directory.", file=sys.stderr)
        return 2
    if workspace == FIXTURE or FIXTURE in workspace.parents:
        print("Workspace must be outside the tracked source fixture.", file=sys.stderr)
        return 2
    if artifacts == workspace or workspace in artifacts.parents or artifacts in workspace.parents:
        print("Workspace and artifacts must be separate, non-nested directories.", file=sys.stderr)
        return 2

    workspace.parent.mkdir(parents=True, exist_ok=True)
    artifacts.mkdir(parents=True, exist_ok=False)
    shutil.copytree(FIXTURE, workspace)
    before = manifest(workspace)
    write_json(artifacts / "manifest-before.json", before)

    baseline = run_tests(workspace)
    (artifacts / "baseline.stdout.txt").write_text(baseline.stdout, encoding="utf-8")
    write_json(artifacts / "baseline.json", {
        "command": TEST_COMMAND,
        "exit_code": baseline.returncode,
        "expected": "FAIL",
    })
    write_json(artifacts / "run.json", {
        "schema_version": 1,
        "status": "PREPARED",
        "agent": args.agent,
        "model": args.model,
        "source_fixture": str(FIXTURE),
        "workspace": str(workspace),
        "artifacts": str(artifacts),
    })
    print(f"Workspace prepared: {workspace}")
    print(f"Artifacts: {artifacts}")
    print(f"Baseline exit code: {baseline.returncode} (expected non-zero)")
    if baseline.returncode == 0:
        print("ERROR: baseline unexpectedly passed; do not start an agent run.", file=sys.stderr)
        return 1
    return 0


def make_diff(workspace: Path, output: Path) -> list[str]:
    changed = []
    chunks = []
    paths = sorted({p.relative_to(FIXTURE).as_posix() for p in FIXTURE.rglob("*") if p.is_file()} |
                   {p.relative_to(workspace).as_posix() for p in workspace.rglob("*") if p.is_file()})
    for relative in paths:
        original = FIXTURE / relative
        changed_file = workspace / relative
        old = original.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if original.is_file() else []
        new = changed_file.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if changed_file.is_file() else []
        if old != new:
            changed.append(relative)
            chunks.extend(difflib.unified_diff(old, new, fromfile=f"a/{relative}", tofile=f"b/{relative}"))
    output.write_text("".join(chunks), encoding="utf-8")
    return changed


def finalize(args: argparse.Namespace) -> int:
    workspace = args.workspace.expanduser().absolute()
    artifacts = args.artifacts.expanduser().absolute()
    run_file = artifacts / "run.json"
    before_file = artifacts / "manifest-before.json"
    if not workspace.is_dir() or not run_file.is_file() or not before_file.is_file():
        print("Missing prepared workspace or required evidence files.", file=sys.stderr)
        return 2

    run = json.loads(run_file.read_text(encoding="utf-8"))
    before = json.loads(before_file.read_text(encoding="utf-8"))
    try:
        after = manifest(workspace)
        from scripts.fixture_manifest import compare_manifests
        integrity_errors = compare_manifests(before, after)
    except (OSError, ValueError) as error:
        after, integrity_errors = {}, [str(error)]
    if after:
        write_json(artifacts / "manifest-after.json", after)

    result = run_tests(workspace)
    (artifacts / "final.stdout.txt").write_text(result.stdout, encoding="utf-8")
    write_json(artifacts / "final.json", {"command": TEST_COMMAND, "exit_code": result.returncode})
    changed = make_diff(workspace, artifacts / "result.diff")
    run["changed_files"] = changed
    run["integrity_errors"] = integrity_errors
    run["final_exit_code"] = result.returncode
    run["status"] = "BLOCKED" if integrity_errors else ("PASS" if result.returncode == 0 else "FAIL")
    run["evidence_complete"] = bool(
        run.get("agent") and run.get("model") and
        (artifacts / "plan-before-run.md").is_file() and\n        (artifacts / "baseline.stdout.txt").is_file() and
        (artifacts / "final.stdout.txt").is_file() and
        (artifacts / "result.diff").is_file() and
        (artifacts / "manifest-after.json").is_file()
    )
    if not run["evidence_complete"] and run["status"] == "PASS":
        run["status"] = "BLOCKED"
    write_json(run_file, run)
    print(f"Status: {run['status']}")
    print(f"Changed files: {', '.join(changed) if changed else '(none)'}")
    if integrity_errors:
        print("Protected-file integrity errors:", file=sys.stderr)
        for error in integrity_errors:
            print(f"- {error}", file=sys.stderr)
    return 0 if run["status"] == "PASS" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare", help="Create isolated workspace and capture baseline evidence")
    prep.add_argument("--workspace", type=Path, required=True)
    prep.add_argument("--artifacts", type=Path, required=True)
    prep.add_argument("--agent", required=True)
    prep.add_argument("--model", required=True)
    prep.set_defaults(func=prepare)
    finish = commands.add_parser("finalize", help="Capture final tests, diff, and protected-file integrity")
    finish.add_argument("--workspace", type=Path, required=True)
    finish.add_argument("--artifacts", type=Path, required=True)
    finish.set_defaults(func=finalize)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
