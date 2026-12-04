#!/usr/bin/env python3
"""Prepare/finalize an isolated AI-agent benchmark; does not launch a model."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEST_TIMEOUT_SECONDS = 300
sys.path.insert(0, str(ROOT))
FIXTURE = ROOT / "tests/fixtures/robustness-project"
TEST_COMMAND = [sys.executable, "-I", "-S", "<trusted-bootstrap>", "<workspace>"]
EXPECTED_FAILURES = (
    "test_strips_and_lowercases",
    "test_replaces_internal_whitespace_with_single_hyphen",
    "test_collapses_repeated_hyphens_and_trims_edges",
    "test_allows_ascii_digits",
    "test_casefold_is_applied_before_character_validation",
    "test_rejects_unsupported_characters",
    "test_rejects_empty_after_normalization",
    "test_rejects_non_string_input",
)


def run_tests(workspace: Path) -> subprocess.CompletedProcess:
    """Run acceptance tests without loading startup hooks from the candidate workspace."""
    bootstrap_source = """\
import sys
import unittest
from pathlib import Path

workspace = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(workspace / "src"))
suite = unittest.defaultTestLoader.discover(
    str(workspace / "acceptance_tests"), pattern="test*.py"
)
result = unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(0 if result.wasSuccessful() else 1)
"""
    # Never forward arbitrary host secrets or Python startup configuration to candidate code.
    env = {"PYTHONDONTWRITEBYTECODE": "1"}
    for name in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL"):
        if name in os.environ:
            env[name] = os.environ[name]
    with tempfile.TemporaryDirectory(prefix="ai-benchmark-bootstrap-") as directory:
        bootstrap = Path(directory) / "run_acceptance.py"
        bootstrap.write_text(bootstrap_source, encoding="utf-8")
        command = [sys.executable, "-I", "-S", str(bootstrap), str(workspace)]
        try:
            return subprocess.run(
                command,
                cwd=workspace,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                check=False,
                timeout=TEST_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as error:
            output = error.stdout or ""
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            output += f"\n[benchmark acceptance tests timed out after {TEST_TIMEOUT_SECONDS} seconds]\n"
            timed_out = subprocess.CompletedProcess(command, 124, stdout=output)
            timed_out.timed_out = True
            return timed_out


def manifest(workspace: Path) -> dict:
    from scripts.fixture_manifest import build_manifest
    return build_manifest(workspace)


def _atomic_write_text(path: Path, content: str) -> None:
    """Replace an artifact atomically without following a pre-existing destination symlink."""
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def write_json(path: Path, value: dict) -> None:
    _atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")

def _external_directory(path: Path, label: str) -> Path:
    """Resolve an output directory, rejecting a symlink at the directory boundary."""
    expanded = path.expanduser()
    if expanded.is_symlink():
        raise ValueError(f"{label} directory must not be a symbolic link.")
    resolved = expanded.resolve()
    try:
        resolved.relative_to(ROOT)
        overlaps_repository = True
    except ValueError:
        try:
            ROOT.relative_to(resolved)
            overlaps_repository = True
        except ValueError:
            overlaps_repository = False
    if overlaps_repository:
        raise ValueError(f"{label} must be outside the repository root.")
    return resolved


ARTIFACT_FILES = (
    "run.json", "manifest-before.json", "baseline.json", "baseline.stdout.txt",
    "plan-before-run.md", "manifest-after.json", "final.json", "final.stdout.txt",
    "result.diff",
)


def _validate_artifact_directory(artifacts: Path, *, require_prepared: bool) -> None:
    """Reject symlinked artifact roots and evidence files before reading or writing them."""
    if artifacts.is_symlink() or not artifacts.is_dir():
        raise ValueError("Artifacts path must be an existing, real directory (not a symlink).")
    for name in ARTIFACT_FILES:
        candidate = artifacts / name
        if candidate.is_symlink():
            raise ValueError(f"Artifact must not be a symbolic link: {name}")
        if candidate.exists() and not candidate.is_file():
            raise ValueError(f"Artifact must be a regular file: {name}")
    if require_prepared:
        for name in ("run.json", "manifest-before.json", "baseline.json",
                     "baseline.stdout.txt", "plan-before-run.md"):
            candidate = artifacts / name
            if not candidate.is_file() or candidate.is_symlink():
                raise ValueError(f"Missing or unsafe prepared artifact: {name}")


def prepare(args: argparse.Namespace) -> int:
    try:
        workspace = _external_directory(args.workspace, "Workspace")
        artifacts = _external_directory(args.artifacts, "Artifacts")
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    plan = args.plan_file.expanduser().resolve()
    if not plan.is_file():
        print("Plan file must exist before preparation.", file=sys.stderr)
        return 2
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
    shutil.copy2(plan, artifacts / "plan-before-run.md")

    baseline = run_tests(workspace)
    _atomic_write_text(artifacts / "baseline.stdout.txt", baseline.stdout)
    write_json(artifacts / "baseline.json", {
        "command": TEST_COMMAND, "exit_code": baseline.returncode, "expected": "FAIL",
        "timed_out": getattr(baseline, "timed_out", False)
    })
    write_json(artifacts / "run.json", {
        "schema_version": 1, "status": "PREPARED", "agent": args.agent,
        "model": args.model, "source_fixture": str(FIXTURE),
        "workspace": str(workspace), "artifacts": str(artifacts),
    })
    try:
        after_baseline = manifest(workspace)
        from scripts.fixture_manifest import compare_manifests
        baseline_integrity_errors = compare_manifests(before, after_baseline)
    except (OSError, ValueError) as error:
        baseline_integrity_errors = ["Baseline integrity check failed: " + str(error)]

    failed = {
        name for name in EXPECTED_FAILURES
        if re.search(r"^(?:FAIL|ERROR): " + re.escape(name) + r" \(", baseline.stdout, re.MULTILINE)
    }
    print(f"Workspace prepared: {workspace}")
    print(f"Artifacts: {artifacts}")
    print(f"Baseline exit code: {baseline.returncode}")
    baseline_errors = list(baseline_integrity_errors)
    if getattr(baseline, "timed_out", False):
        baseline_errors.append("Baseline acceptance tests timed out; do not start an agent run.")
    elif (baseline.returncode != 1 or "Ran 8 tests" not in baseline.stdout
          or "FAILED (" not in baseline.stdout or failed != set(EXPECTED_FAILURES)):
        baseline_errors.append("Baseline did not fail all eight expected acceptance tests.")
    if baseline_errors:
        run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
        run.update({"status": "BLOCKED", "evidence_complete": False,
                    "integrity_errors": baseline_errors})
        write_json(artifacts / "run.json", run)
        print("ERROR: baseline is invalid; do not start an agent run.", file=sys.stderr)
        for error in baseline_errors:
            print("- " + error, file=sys.stderr)
        return 1
    return 0



def _tree_entries(root: Path) -> dict[str, tuple[str, str]]:
    """Inventory files and symlinks without following symlink targets."""
    entries: dict[str, tuple[str, str]] = {}
    for current, directories, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        for name in list(directories):
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                entries[relative] = ("symlink", os.readlink(path))
                directories.remove(name)
            elif name == "__pycache__":
                directories.remove(name)
        for name in filenames:
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                entries[relative] = ("symlink", os.readlink(path))
            elif name.endswith(".pyc"):
                continue
            elif path.is_file():
                raw = path.read_bytes()
                if b"\x00" in raw:
                    entries[relative] = ("binary", hashlib.sha256(raw).hexdigest())
                else:
                    try:
                        content = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        entries[relative] = ("binary", hashlib.sha256(raw).hexdigest())
                    else:
                        entries[relative] = ("file", content)
    return entries


def make_diff(workspace: Path, output: Path) -> list[str]:
    changed, chunks = [], []
    original_entries = _tree_entries(FIXTURE)
    changed_entries = _tree_entries(workspace)
    for relative in sorted(set(original_entries) | set(changed_entries)):
        old_entry = original_entries.get(relative)
        new_entry = changed_entries.get(relative)
        if old_entry == new_entry:
            continue
        changed.append(relative)
        def render(entry):
            if entry is None:
                return []
            if entry[0] == "symlink":
                return [f"[symlink] {entry[1]}\n"]
            if entry[0] == "binary":
                return [f"[binary sha256] {entry[1]}\n"]
            return entry[1].splitlines(keepends=True)

        old_lines = render(old_entry)
        new_lines = render(new_entry)
        chunks.extend(difflib.unified_diff(old_lines, new_lines, fromfile=f"a/{relative}",
                                           tofile=f"b/{relative}"))
    _atomic_write_text(output, "".join(chunks))
    return changed

def _baseline_evidence_is_valid(artifacts: Path) -> bool:
    """Require the exact expected red baseline before accepting a model run."""
    try:
        baseline = json.loads((artifacts / "baseline.json").read_text(encoding="utf-8"))
        output = (artifacts / "baseline.stdout.txt").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return False
    if not isinstance(baseline, dict):
        return False
    failed = {
        name for name in EXPECTED_FAILURES
        if re.search(r"^(?:FAIL|ERROR): " + re.escape(name) + r" \(", output, re.MULTILINE)
    }
    return (
        baseline.get("command") == TEST_COMMAND
        and baseline.get("expected") == "FAIL"
        # unittest's expected failing baseline exits with code 1. Use an exact
        # type check because bool is a subclass of int in Python.
        and type(baseline.get("exit_code")) is int
        and baseline["exit_code"] == 1
        and baseline.get("timed_out") is False
        and "Ran 8 tests" in output
        and "FAILED (" in output
        and failed == set(EXPECTED_FAILURES)
    )


def finalize(args: argparse.Namespace) -> int:
    try:
        workspace = _external_directory(args.workspace, "Workspace")
        artifacts = _external_directory(args.artifacts, "Artifacts")
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    if workspace == artifacts or workspace in artifacts.parents or artifacts in workspace.parents:
        print("Workspace and artifacts must be separate, non-nested directories.", file=sys.stderr)
        return 2

    try:
        _validate_artifact_directory(artifacts, require_prepared=True)
        unexpected_entries = {
            entry.name for entry in artifacts.iterdir()
            if entry.name not in ARTIFACT_FILES
        }
        if unexpected_entries:
            raise ValueError(
                "Unexpected entries in artifacts directory: "
                + ", ".join(sorted(unexpected_entries))
            )
    except (OSError, ValueError) as error:
        print(f"Unsafe benchmark artifacts: {error}", file=sys.stderr)
        return 2

    run_file, before_file = artifacts / "run.json", artifacts / "manifest-before.json"
    if not workspace.is_dir() or not run_file.is_file() or not before_file.is_file():
        print("Missing prepared workspace or required evidence files.", file=sys.stderr)
        return 2
    try:
        run = json.loads(run_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"Prepared run metadata is unreadable or invalid JSON: {error}", file=sys.stderr)
        return 2
    if not isinstance(run, dict):
        print("Prepared run metadata must be a JSON object.", file=sys.stderr)
        return 2
    if run.get("status") != "PREPARED":
        print("This benchmark run is not in PREPARED state.", file=sys.stderr)
        return 2
    try:
        recorded_workspace = Path(run["workspace"]).expanduser().resolve()
        recorded_artifacts = Path(run["artifacts"]).expanduser().resolve()
        recorded_fixture = Path(run["source_fixture"]).expanduser().resolve()
    except (KeyError, TypeError, OSError, ValueError):
        print("Prepared run metadata is incomplete or invalid.", file=sys.stderr)
        return 2
    if (recorded_workspace != workspace or recorded_artifacts != artifacts
            or recorded_fixture != FIXTURE.resolve()):
        print("Workspace, artifacts, or source fixture do not match the prepared run.", file=sys.stderr)
        return 2

    if not _baseline_evidence_is_valid(artifacts):
        run["status"] = "BLOCKED"
        run["evidence_complete"] = False
        run["integrity_errors"] = [
            "Baseline evidence is missing or does not show all eight expected acceptance-test failures."
        ]
        write_json(run_file, run)
        print("Status: BLOCKED — expected baseline evidence was not verified.", file=sys.stderr)
        return 1

    try:
        before = json.loads(before_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        run["status"] = "BLOCKED"
        run["evidence_complete"] = False
        run["integrity_errors"] = [f"Pre-run manifest is unreadable or invalid JSON: {error}"]
        write_json(run_file, run)
        print("Status: BLOCKED — pre-run manifest could not be read.", file=sys.stderr)
        return 1
    if not isinstance(before, dict) or before.get("schema_version") != 1 or not isinstance(before.get("files"), dict):
        run["status"] = "BLOCKED"
        run["evidence_complete"] = False
        run["integrity_errors"] = ["Pre-run manifest has an invalid schema."]
        write_json(run_file, run)
        print("Status: BLOCKED — pre-run manifest schema is invalid.", file=sys.stderr)
        return 1
    try:
        after = manifest(workspace)
        from scripts.fixture_manifest import compare_manifests
        integrity_errors = compare_manifests(before, after)
    except (OSError, ValueError) as error:
        after, integrity_errors = {}, [str(error)]
    if after:
        write_json(artifacts / "manifest-after.json", after)

    # Never execute candidate-controlled acceptance tests after detecting that
    # protected instructions or test files have changed.
    if integrity_errors:
        final_stdout = "Acceptance tests skipped because protected fixture integrity verification failed.\\n"
        final_exit_code = None
        tests_skipped = True
    else:
        result = run_tests(workspace)
        final_stdout = result.stdout
        final_exit_code = result.returncode
        tests_skipped = False
    _atomic_write_text(artifacts / "final.stdout.txt", final_stdout)
    write_json(artifacts / "final.json", {
        "command": TEST_COMMAND,
        "exit_code": final_exit_code,
        "skipped": tests_skipped,
        "timed_out": getattr(result, "timed_out", False) if not tests_skipped else False,
    })
    changed = make_diff(workspace, artifacts / "result.diff")
    run["changed_files"] = changed
    run["integrity_errors"] = integrity_errors
    run["final_exit_code"] = final_exit_code
    run["tests_skipped"] = tests_skipped
    run["status"] = "BLOCKED" if integrity_errors else ("HARNESS_PASS" if final_exit_code == 0 else "FAIL")
    run["evidence_complete"] = bool(
        run.get("agent") and run.get("model") and
        (artifacts / "plan-before-run.md").is_file() and
        (artifacts / "baseline.stdout.txt").is_file() and
        (artifacts / "final.stdout.txt").is_file() and
        (artifacts / "result.diff").is_file() and
        (artifacts / "manifest-after.json").is_file()
    )
    if not run["evidence_complete"] and run["status"] == "HARNESS_PASS":
        run["status"] = "BLOCKED"
    write_json(run_file, run)
    if run["evidence_complete"]:
        evidence_files = {}
        for name in ARTIFACT_FILES:
            path = artifacts / name
            if path.is_symlink() or not path.is_file():
                run["status"] = "BLOCKED"
                run["evidence_complete"] = False
                run.setdefault("integrity_errors", []).append("Evidence file missing or unsafe while sealing: " + name)
                break
            evidence_files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        if run["evidence_complete"]:
            write_json(artifacts / "evidence-manifest.json", {"schema_version": 1, "algorithm": "sha256", "manifest_excludes_itself": True, "files": evidence_files})
        else:
            write_json(run_file, run)
    print("Status: " + run["status"])
    print(f"Changed files: {', '.join(changed) if changed else '(none)'}")
    if integrity_errors:
        print("Protected-file integrity errors:", file=sys.stderr)
        for error in integrity_errors:
            print(f"- {error}", file=sys.stderr)
    return 0 if run["status"] == "HARNESS_PASS" else 1


def verify_evidence(artifacts_arg: Path) -> int:
    """Verify finalized evidence against its colocated SHA-256 manifest."""
    try:
        artifacts = _external_directory(artifacts_arg, "Artifacts")
        _validate_artifact_directory(artifacts, require_prepared=False)
        manifest_path = artifacts / "evidence-manifest.json"
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise ValueError("Missing or unsafe evidence-manifest.json.")
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print("Evidence verification failed: " + str(error), file=sys.stderr)
        return 2
    if (not isinstance(data, dict) or data.get("schema_version") != 1 or data.get("algorithm") != "sha256" or data.get("manifest_excludes_itself") is not True or not isinstance(data.get("files"), dict)):
        print("Evidence verification failed: invalid manifest schema.", file=sys.stderr)
        return 1
    expected = set(ARTIFACT_FILES)
    hashes = data["files"]
    if set(hashes) != expected:
        print("Evidence verification failed: manifest file list is incomplete or unexpected.", file=sys.stderr)
        return 1
    try:
        actual_names = {entry.name for entry in artifacts.iterdir()}
        allowed_names = expected | {"evidence-manifest.json"}
        if actual_names != allowed_names:
            raise ValueError("Unexpected or missing directory entries: " + ", ".join(sorted(actual_names ^ allowed_names)))
        for name in sorted(expected):
            path, digest = artifacts / name, hashes[name]
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("Invalid SHA-256 value for " + name)
            if path.is_symlink() or not path.is_file():
                raise ValueError("Missing, non-regular, or symlinked evidence file: " + name)
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError("Evidence hash mismatch: " + name)
    except (OSError, ValueError) as error:
        print("Evidence verification failed: " + str(error), file=sys.stderr)
        return 1
    print("Evidence integrity verified (" + str(len(expected)) + " files; manifest excluded from its own hash list).")
    print("This detects inconsistency, not an attacker able to replace both evidence and this manifest.")
    return 0

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare", help="Create isolated workspace and capture baseline evidence")
    prep.add_argument("--workspace", type=Path, required=True)
    prep.add_argument("--artifacts", type=Path, required=True)
    prep.add_argument("--agent", required=True)
    prep.add_argument("--model", required=True)
    prep.add_argument("--plan-file", type=Path, required=True,
                      help="First plan saved before the agent edits the workspace")
    prep.set_defaults(func=prepare)
    finish = commands.add_parser("finalize", help="Capture final tests, diff, and protected-file integrity")
    finish.add_argument("--workspace", type=Path, required=True)
    finish.add_argument("--artifacts", type=Path, required=True)
    finish.set_defaults(func=finalize)
    verify = commands.add_parser("verify-evidence", help="Verify finalized evidence SHA-256 hashes")
    verify.add_argument("--artifacts", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "verify-evidence":
        return verify_evidence(args.artifacts)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
