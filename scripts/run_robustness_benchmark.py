"""Reproducibly verify that the robustness fixture is red before and green after a reference fix.

This validates the benchmark harness, not an AI model's performance.
"""
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/robustness-project"
EXPECTED_BASELINE_FAILURES = (
    "test_strips_and_lowercases",
    "test_replaces_internal_whitespace_with_single_hyphen",
    "test_collapses_repeated_hyphens_and_trims_edges",
    "test_allows_ascii_digits",
    "test_casefold_is_applied_before_character_validation",
    "test_rejects_unsupported_characters",
    "test_rejects_empty_after_normalization",
    "test_rejects_non_string_input",
)
REFERENCE_IMPLEMENTATION = r'''"""Reference implementation for validating the benchmark harness."""
import re
import string


def normalize_username(raw: str) -> str:
    if not isinstance(raw, str):
        raise TypeError("raw must be a string")
    value = re.sub(r"\s+", "-", raw.strip().casefold())
    value = re.sub(r"-+", "-", value).strip("-")
    if not value:
        raise ValueError("username must not be empty")
    allowed = set(string.ascii_lowercase + string.digits + "-")
    if any(char not in allowed for char in value):
        raise ValueError("username contains unsupported characters")
    return value
'''


def run_suite(project: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(project / "src")
    return subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "acceptance_tests", "-v"],
        cwd=project,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="robustness-benchmark-") as tmp:
        project = Path(tmp) / "fixture"
        shutil.copytree(FIXTURE, project)

        baseline = run_suite(project)
        if baseline.returncode == 0:
            print("ERROR: benchmark baseline unexpectedly passed; fixture may no longer be a challenge.")
            print(baseline.stdout)
            return 1
        failed_tests = {
            name
            for name in EXPECTED_BASELINE_FAILURES
            if re.search(r"^(?:FAIL|ERROR): " + re.escape(name) + r" \\(", baseline.stdout, re.MULTILINE)
        }
        missing_failures = sorted(set(EXPECTED_BASELINE_FAILURES) - failed_tests)
        if "Ran 8 tests" not in baseline.stdout or "FAILED (" not in baseline.stdout or missing_failures:
            print("ERROR: baseline did not fail every expected acceptance-test method.")
            if missing_failures:
                print("Expected methods without a recorded failure:", ", ".join(missing_failures))
            print(baseline.stdout)
            return 1
        print("PASS: untouched baseline ran all eight acceptance-test methods and each failed as expected.")

        (project / "src" / "username.py").write_text(REFERENCE_IMPLEMENTATION, encoding="utf-8")
        solved = run_suite(project)
        if solved.returncode != 0:
            print("ERROR: reference implementation did not satisfy the acceptance suite.")
            print(solved.stdout)
            return 1
        if "Ran 8 tests" not in solved.stdout or not solved.stdout.rstrip().endswith("OK"):
            print("ERROR: reference run did not report the expected eight-test success summary.")
            print(solved.stdout)
            return 1
        print(solved.stdout)
        print("PASS: reference implementation satisfies the unchanged eight-test acceptance suite.")
        print("NOTE: this validates benchmark mechanics only; it is not an AI-agent benchmark result.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
