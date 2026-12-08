#!/usr/bin/env python3
"""Create or verify hashes for protected files in the robustness benchmark fixture."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURE = ROOT / "tests/fixtures/robustness-project"
PROTECTED_FILES = (
    "README.md",
    "TASK.md",
    "AGENTS.md",
    "GEMINI.md",
    ".ai-standard/AI-START-HERE.md",
    ".ai-standard/docs/CORE_RULES.md",
    ".ai-standard/docs/DEVELOPMENT_WORKFLOW.md",
    "acceptance_tests/test_username.py",
)


def build_manifest(fixture: Path) -> dict:
    fixture = fixture.expanduser().resolve()
    files = {}
    for relative in PROTECTED_FILES:
        path = fixture / relative
        current = fixture
        for part in Path(relative).parts:
            current = current / part
            if current.is_symlink():
                raise ValueError(f"Symlink in protected fixture path: {relative}")
        if not path.is_file():
            raise FileNotFoundError(f"Missing protected fixture file: {relative}")
        try:
            path.resolve().relative_to(fixture)
        except ValueError as exc:
            raise ValueError(f"Protected fixture path escapes fixture root: {relative}") from exc
        files[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"schema_version": 1, "files": files}


def compare_manifests(expected: dict, actual: dict) -> list[str]:
    if not isinstance(expected, dict) or expected.get("schema_version") != 1 or not isinstance(expected.get("files"), dict):
        return ["Invalid manifest schema."]
    expected_files = expected["files"]
    actual_files = actual["files"]
    errors = []
    for relative in sorted(set(expected_files) | set(actual_files)):
        if expected_files.get(relative) != actual_files.get(relative):
            errors.append(f"Protected file changed or missing: {relative}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE,
                        help="Path to the isolated benchmark fixture")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path, help="Write a new SHA-256 manifest")
    mode.add_argument("--verify", type=Path, help="Verify protected files against a saved manifest")
    args = parser.parse_args()

    try:
        actual = build_manifest(args.fixture)
        if args.output:
            output = args.output.expanduser()
            if output.is_symlink():
                raise ValueError("Manifest output must not be a symbolic link.")
            if output.exists() and not output.is_file():
                raise ValueError("Manifest output must be a regular file.")
            try:
                output.resolve().relative_to(args.fixture.expanduser().resolve())
            except ValueError:
                pass
            else:
                raise ValueError("Manifest output must be outside the benchmark fixture.")
            output.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary_name = tempfile.mkstemp(
                prefix="." + output.name + ".", suffix=".tmp", dir=output.parent
            )
            temporary = Path(temporary_name)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
                    stream.write(json.dumps(actual, ensure_ascii=False, indent=2) + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, output)
            finally:
                temporary.unlink(missing_ok=True)
            print(f"Manifest written: {output}")
            return 0

        expected = json.loads(args.verify.read_text(encoding="utf-8"))
        errors = compare_manifests(expected, actual)
        if errors:
            print("Fixture integrity check failed:", file=sys.stderr)
            for error in errors:
                print(f"- {error}", file=sys.stderr)
            return 1
        print(f"Fixture integrity verified ({len(actual['files'])} protected files).")
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"Fixture manifest error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
