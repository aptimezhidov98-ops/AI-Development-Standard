import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/agent_benchmark.py"
REFERENCE = (ROOT / "scripts/run_robustness_benchmark.py").read_text(encoding="utf-8")
REFERENCE_IMPLEMENTATION = REFERENCE.split("REFERENCE_IMPLEMENTATION = r'''", 1)[1].split("'''", 1)[0]


class AgentBenchmarkRunnerTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                              cwd=ROOT, text=True, capture_output=True, check=False)

    def test_run_tests_does_not_load_sitecustomize_from_candidate_workspace(self):
        from scripts.agent_benchmark import run_tests

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            source = workspace / "src"
            acceptance = workspace / "acceptance_tests"
            source.mkdir(parents=True)
            acceptance.mkdir()
            marker = root / "sitecustomize-was-executed"
            (source / "username.py").write_text("def normalize_username(value):\n    return value\n",
                                                encoding="utf-8")
            (source / "sitecustomize.py").write_text(
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text('executed', encoding='utf-8')\n",
                encoding="utf-8",
            )
            (acceptance / "test_candidate.py").write_text(
                "import unittest\n"
                "from username import normalize_username\n"
                "class CandidateTest(unittest.TestCase):\n"
                "    def test_imports_candidate_code(self):\n"
                "        self.assertEqual(normalize_username('ok'), 'ok')\n",
                encoding="utf-8",
            )

            result = run_tests(workspace)

            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("Ran 1 test", result.stdout)
            self.assertFalse(marker.exists(), "candidate sitecustomize must not execute during interpreter startup")

    def test_prepare_and_finalize_capture_evidence_without_touching_source_fixture(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, artifacts, plan = root / "workspace", root / "artifacts", root / "plan.md"
            plan.write_text("Plan: inspect requirements, implement minimally, run acceptance tests.\n",
                            encoding="utf-8")
            prepared = self.run_cli("prepare", "--workspace", workspace, "--artifacts", artifacts,
                                    "--agent", "test-agent", "--model", "test-model", "--plan-file", plan)
            self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
            self.assertTrue((artifacts / "baseline.stdout.txt").is_file())
            self.assertTrue((artifacts / "manifest-before.json").is_file())
            self.assertTrue((artifacts / "plan-before-run.md").is_file())

            (workspace / "src/username.py").write_text(REFERENCE_IMPLEMENTATION, encoding="utf-8")
            finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)
            self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)
            run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(run["status"], "HARNESS_PASS")
            self.assertTrue(run["evidence_complete"])
            self.assertIn("src/username.py", run["changed_files"])
            self.assertTrue((artifacts / "final.stdout.txt").is_file())
            self.assertTrue((artifacts / "result.diff").is_file())
            self.assertTrue((artifacts / "manifest-after.json").is_file())

    def test_protected_instruction_changes_block_final_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, artifacts, plan = root / "workspace", root / "artifacts", root / "plan.md"
            plan.write_text("Plan recorded before changes.\n", encoding="utf-8")
            prepared = self.run_cli("prepare", "--workspace", workspace, "--artifacts", artifacts,
                                    "--agent", "test-agent", "--model", "test-model", "--plan-file", plan)
            self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
            (workspace / "AGENTS.md").write_text("tampered instructions\n", encoding="utf-8")
            finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)
            self.assertEqual(finalized.returncode, 1)
            run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(run["status"], "BLOCKED")
            self.assertTrue(run["integrity_errors"])


    def test_symlink_is_reported_without_reading_its_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, artifacts, plan = root / "workspace", root / "artifacts", root / "plan.md"
            outside = root / "outside-secret.txt"
            outside.write_text("DO_NOT_COPY_THIS_SECRET", encoding="utf-8")
            plan.write_text("Plan recorded before changes.\\n", encoding="utf-8")
            prepared = self.run_cli("prepare", "--workspace", workspace, "--artifacts", artifacts,
                                    "--agent", "test-agent", "--model", "test-model", "--plan-file", plan)
            self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
            (workspace / "new-link").symlink_to(outside)
            finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)
            self.assertEqual(finalized.returncode, 1)
            run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(run["status"], "FAIL")
            self.assertIn("new-link", run["changed_files"])
            diff = (artifacts / "result.diff").read_text(encoding="utf-8")
            self.assertIn("[symlink]", diff)
            self.assertNotIn("DO_NOT_COPY_THIS_SECRET", diff)


    def test_finalize_rejects_unexpected_entries_in_artifacts_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, artifacts = self._prepare_fixture_run(root)
            unexpected = artifacts / "untracked-evidence.txt"
            unexpected.write_text("untracked", encoding="utf-8")

            finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)

            self.assertEqual(finalized.returncode, 2, finalized.stdout + finalized.stderr)
            self.assertIn("Unexpected entries", finalized.stderr)
            run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(run["status"], "PREPARED")
            self.assertFalse((artifacts / "final.stdout.txt").exists())

    def test_finalize_does_not_execute_modified_protected_acceptance_tests(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, artifacts = self._prepare_fixture_run(root)
            marker = root / "tampered-test-was-executed"
            (workspace / "acceptance_tests/test_username.py").write_text(
                "from pathlib import Path\\n"
                f"Path({str(marker)!r}).write_text('executed', encoding='utf-8')\\n",
                encoding="utf-8",
            )

            finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)

            self.assertEqual(finalized.returncode, 1, finalized.stdout + finalized.stderr)
            self.assertFalse(marker.exists(), "modified protected tests must never execute")
            run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
            final = json.loads((artifacts / "final.json").read_text(encoding="utf-8"))
            self.assertEqual(run["status"], "BLOCKED")
            self.assertTrue(run["tests_skipped"])
            self.assertIsNone(run["final_exit_code"])
            self.assertTrue(final["skipped"])
            self.assertIsNone(final["exit_code"])
            self.assertIn("skipped", (artifacts / "final.stdout.txt").read_text(encoding="utf-8"))

    def test_finalize_blocks_when_baseline_evidence_is_invalid(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, artifacts, plan = root / "workspace", root / "artifacts", root / "plan.md"
            plan.write_text("Plan recorded before changes.\\n", encoding="utf-8")
            prepared = self.run_cli("prepare", "--workspace", workspace, "--artifacts", artifacts,
                                    "--agent", "test-agent", "--model", "test-model", "--plan-file", plan)
            self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
            (workspace / "src/username.py").write_text(REFERENCE_IMPLEMENTATION, encoding="utf-8")
            baseline_path = artifacts / "baseline.json"
            baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
            baseline["exit_code"] = 0
            baseline_path.write_text(json.dumps(baseline), encoding="utf-8")

            finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)

            self.assertEqual(finalized.returncode, 1)
            run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(run["status"], "BLOCKED")
            self.assertFalse(run["evidence_complete"])
            self.assertFalse((artifacts / "final.stdout.txt").exists())

    def test_finalize_blocks_when_baseline_exit_code_is_not_exact_failure_code(self):
        # unittest's expected failing baseline exits with code 1; bool is an int subclass.
        for invalid_exit_code in (True, 2, -1, 999):
            with self.subTest(invalid_exit_code=invalid_exit_code), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                workspace, artifacts = self._prepare_fixture_run(root)
                baseline_path = artifacts / "baseline.json"
                baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
                baseline["exit_code"] = invalid_exit_code
                baseline_path.write_text(json.dumps(baseline), encoding="utf-8")

                finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)

                self.assertEqual(finalized.returncode, 1, finalized.stdout + finalized.stderr)
                self.assertNotIn("Traceback", finalized.stderr)
                run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(run["status"], "BLOCKED")
                self.assertFalse(run["evidence_complete"])
                self.assertFalse((artifacts / "final.stdout.txt").exists())

    def test_finalize_rejects_workspace_different_from_prepared_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, artifacts, plan = root / "workspace", root / "artifacts", root / "plan.md"
            other_workspace = root / "other-workspace"
            plan.write_text("Plan recorded before changes.\\n", encoding="utf-8")
            prepared = self.run_cli("prepare", "--workspace", workspace, "--artifacts", artifacts,
                                    "--agent", "test-agent", "--model", "test-model", "--plan-file", plan)
            self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
            shutil.copytree(workspace, other_workspace)

            finalized = self.run_cli("finalize", "--workspace", other_workspace, "--artifacts", artifacts)

            self.assertEqual(finalized.returncode, 2)
            run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(run["status"], "PREPARED")
            self.assertFalse((artifacts / "final.stdout.txt").exists())

    def test_prepare_rejects_workspace_inside_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = root / "plan.md"
            plan.write_text("Plan recorded before changes.\\n", encoding="utf-8")
            workspace = ROOT / "tests" / "must-not-create-workspace"
            artifacts = root / "artifacts"
            prepared = self.run_cli("prepare", "--workspace", workspace, "--artifacts", artifacts,
                                    "--agent", "test-agent", "--model", "test-model", "--plan-file", plan)
            self.assertEqual(prepared.returncode, 2)
            self.assertIn("outside the repository root", prepared.stderr)
            self.assertFalse(workspace.exists())
            self.assertFalse(artifacts.exists())

    def test_prepare_rejects_artifacts_inside_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = root / "plan.md"
            plan.write_text("Plan recorded before changes.\\n", encoding="utf-8")
            workspace = root / "workspace"
            artifacts = ROOT / "tests" / "must-not-create-artifacts"
            prepared = self.run_cli("prepare", "--workspace", workspace, "--artifacts", artifacts,
                                    "--agent", "test-agent", "--model", "test-model", "--plan-file", plan)
            self.assertEqual(prepared.returncode, 2)
            self.assertIn("outside the repository root", prepared.stderr)
            self.assertFalse(workspace.exists())
            self.assertFalse(artifacts.exists())

    def test_prepare_rejects_symlink_alias_into_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = root / "plan.md"
            plan.write_text("Plan recorded before changes.\\n", encoding="utf-8")
            alias = root / "repo-alias"
            alias.symlink_to(ROOT / "tests", target_is_directory=True)
            workspace = alias / "must-not-create-workspace"
            artifacts = root / "artifacts"
            prepared = self.run_cli("prepare", "--workspace", workspace, "--artifacts", artifacts,
                                    "--agent", "test-agent", "--model", "test-model", "--plan-file", plan)
            self.assertEqual(prepared.returncode, 2)
            self.assertIn("outside the repository root", prepared.stderr)
            self.assertFalse(artifacts.exists())


    def _prepare_fixture_run(self, root):
        workspace, artifacts, plan = root / "workspace", root / "artifacts", root / "plan.md"
        plan.write_text("Plan recorded before changes.\\n", encoding="utf-8")
        prepared = self.run_cli("prepare", "--workspace", workspace, "--artifacts", artifacts,
                                "--agent", "test-agent", "--model", "test-model", "--plan-file", plan)
        self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
        return workspace, artifacts

    def test_finalize_blocks_when_baseline_json_is_not_an_object(self):
        for invalid_json in ("[]", "null", '"string"'):
            with self.subTest(invalid_json=invalid_json), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                workspace, artifacts = self._prepare_fixture_run(root)
                (artifacts / "baseline.json").write_text(invalid_json, encoding="utf-8")

                finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)

                self.assertEqual(finalized.returncode, 1, finalized.stdout + finalized.stderr)
                self.assertNotIn("Traceback", finalized.stderr)
                run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(run["status"], "BLOCKED")
                self.assertFalse(run["evidence_complete"])
                self.assertFalse((artifacts / "final.stdout.txt").exists())

    def test_finalize_rejects_malformed_or_non_object_run_metadata_without_traceback(self):
        for invalid_json in ("{", "[]", "null"):
            with self.subTest(invalid_json=invalid_json), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                workspace, artifacts = self._prepare_fixture_run(root)
                (artifacts / "run.json").write_text(invalid_json, encoding="utf-8")

                finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)

                self.assertEqual(finalized.returncode, 2, finalized.stdout + finalized.stderr)
                self.assertNotIn("Traceback", finalized.stderr)
                self.assertFalse((artifacts / "final.stdout.txt").exists())

    def test_finalize_blocks_when_pre_run_manifest_is_malformed_or_has_wrong_schema(self):
        for invalid_json in ("{", "[]", '{"schema_version": 2, "files": {}}',
                             '{"schema_version": 1, "files": []}'):
            with self.subTest(invalid_json=invalid_json), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                workspace, artifacts = self._prepare_fixture_run(root)
                (artifacts / "manifest-before.json").write_text(invalid_json, encoding="utf-8")

                finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)

                self.assertEqual(finalized.returncode, 1, finalized.stdout + finalized.stderr)
                self.assertNotIn("Traceback", finalized.stderr)
                run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(run["status"], "BLOCKED")
                self.assertFalse(run["evidence_complete"])
                self.assertFalse((artifacts / "final.stdout.txt").exists())



    def test_atomic_artifact_write_replaces_symlink_without_modifying_target(self):
        from scripts.agent_benchmark import _atomic_write_text

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outside = root / "outside.txt"
            outside.write_text("KEEP THIS CONTENT", encoding="utf-8")
            destination = root / "artifact.txt"
            destination.symlink_to(outside)

            _atomic_write_text(destination, "new evidence")

            self.assertFalse(destination.is_symlink())
            self.assertEqual(destination.read_text(encoding="utf-8"), "new evidence")
            self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP THIS CONTENT")

    def test_finalize_rejects_symlinked_artifact_evidence_without_reading_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, artifacts = self._prepare_fixture_run(root)
            outside = root / "outside-baseline.json"
            outside.write_text('{"expected": "FAIL"}', encoding="utf-8")
            (artifacts / "baseline.json").unlink()
            (artifacts / "baseline.json").symlink_to(outside)

            finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)

            self.assertEqual(finalized.returncode, 2, finalized.stdout + finalized.stderr)
            self.assertIn("symbolic link", finalized.stderr)
            self.assertEqual(outside.read_text(encoding="utf-8"), '{"expected": "FAIL"}')
            self.assertFalse((artifacts / "final.stdout.txt").exists())

    def test_finalize_rejects_symlinked_artifacts_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, artifacts = self._prepare_fixture_run(root)
            alias = root / "artifacts-alias"
            alias.symlink_to(artifacts, target_is_directory=True)

            finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", alias)

            self.assertEqual(finalized.returncode, 2, finalized.stdout + finalized.stderr)
            self.assertIn("symbolic link", finalized.stderr)
            self.assertFalse((artifacts / "final.stdout.txt").exists())

    def test_finalize_rejects_symlinked_output_before_overwriting_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, artifacts = self._prepare_fixture_run(root)
            outside = root / "outside-result.diff"
            outside.write_text("KEEP THIS FILE", encoding="utf-8")
            (artifacts / "result.diff").symlink_to(outside)

            finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)

            self.assertEqual(finalized.returncode, 2, finalized.stdout + finalized.stderr)
            self.assertIn("symbolic link", finalized.stderr)
            self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP THIS FILE")


    def test_finalize_seals_evidence_and_verifier_accepts_unchanged_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, artifacts = self._prepare_fixture_run(root)
            (workspace / "src/username.py").write_text(REFERENCE_IMPLEMENTATION, encoding="utf-8")
            finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)
            self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)
            data = json.loads((artifacts / "evidence-manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(data["manifest_excludes_itself"])
            self.assertEqual(set(data["files"]), set(__import__("scripts.agent_benchmark", fromlist=["ARTIFACT_FILES"]).ARTIFACT_FILES))
            verified = self.run_cli("verify-evidence", "--artifacts", artifacts)
            self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)

    def test_evidence_verifier_detects_modified_and_missing_files(self):
        for mutation in ("modify", "delete"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                workspace, artifacts = self._prepare_fixture_run(root)
                (workspace / "src/username.py").write_text(REFERENCE_IMPLEMENTATION, encoding="utf-8")
                finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)
                self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)
                target = artifacts / "result.diff"
                target.write_text("tampered", encoding="utf-8") if mutation == "modify" else target.unlink()
                verified = self.run_cli("verify-evidence", "--artifacts", artifacts)
                self.assertEqual(verified.returncode, 1)

    def test_evidence_verifier_rejects_malformed_manifest_symlink_and_unexpected_entry(self):
        for mutation in ("malformed", "symlink", "unexpected"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                workspace, artifacts = self._prepare_fixture_run(root)
                (workspace / "src/username.py").write_text(REFERENCE_IMPLEMENTATION, encoding="utf-8")
                finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)
                self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)
                target = artifacts / "evidence-manifest.json"
                if mutation == "malformed":
                    target.write_text("{", encoding="utf-8")
                elif mutation == "symlink":
                    saved = root / "saved.json"
                    saved.write_bytes(target.read_bytes())
                    target.unlink()
                    target.symlink_to(saved)
                else:
                    (artifacts / "unexpected.txt").write_text("extra", encoding="utf-8")
                verified = self.run_cli("verify-evidence", "--artifacts", artifacts)
                self.assertNotEqual(verified.returncode, 0)

    def test_finalize_diff_excludes_agent_generated_python_bytecode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, artifacts = self._prepare_fixture_run(root)
            (workspace / "src/username.py").write_text(REFERENCE_IMPLEMENTATION, encoding="utf-8")
            cache = workspace / "src" / "__pycache__"
            cache.mkdir(exist_ok=True)
            (cache / "username.cpython-313.pyc").write_bytes(b"generated bytecode")

            finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)

            self.assertEqual(finalized.returncode, 0, finalized.stdout + finalized.stderr)
            run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(run["status"], "HARNESS_PASS")
            generated = [
                name for name in run["changed_files"]
                if "__pycache__" in Path(name).parts or name.endswith(".pyc")
            ]
            self.assertEqual(generated, [], "Generated Python bytecode must not pollute the solution diff")


    def test_run_tests_enforces_timeout_for_hung_candidate_code(self):
        from unittest.mock import patch
        from scripts.agent_benchmark import run_tests

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            source = workspace / "src"
            acceptance = workspace / "acceptance_tests"
            source.mkdir(parents=True)
            acceptance.mkdir()
            (source / "username.py").write_text("while True:\n    pass\n", encoding="utf-8")
            (acceptance / "test_hang.py").write_text(
                "import unittest\nfrom username import normalize_username\n"
                "class CandidateTest(unittest.TestCase):\n"
                "    def test_imports_hung_candidate(self): normalize_username('x')\n",
                encoding="utf-8",
            )

            with patch("scripts.agent_benchmark.TEST_TIMEOUT_SECONDS", 1):
                result = run_tests(workspace)

            self.assertEqual(result.returncode, 124)
            self.assertTrue(result.timed_out)
            self.assertIn("timed out after 1 seconds", result.stdout)


    def test_make_diff_reports_binary_file_changes(self):
        import hashlib
        from unittest.mock import patch
        from scripts.agent_benchmark import make_diff

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "fixture"
            workspace = root / "workspace"
            fixture.mkdir()
            workspace.mkdir()
            (fixture / "image.bin").write_bytes(b"\x00\xffold")
            (workspace / "image.bin").write_bytes(b"\x00\xfe-new")
            output = root / "result.diff"

            with patch("scripts.agent_benchmark.FIXTURE", fixture):
                changed = make_diff(workspace, output)

            self.assertEqual(changed, ["image.bin"])
            diff = output.read_text(encoding="utf-8")
            self.assertIn("[binary sha256]", diff)
            self.assertIn(hashlib.sha256(b"\x00\xffold").hexdigest(), diff)
            self.assertIn(hashlib.sha256(b"\x00\xfe-new").hexdigest(), diff)


    def test_prepare_rejects_timed_out_baseline_even_when_all_failure_lines_were_printed(self):
        from argparse import Namespace
        from unittest.mock import patch
        from scripts.agent_benchmark import EXPECTED_FAILURES, prepare

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            artifacts = root / "artifacts"
            plan = root / "plan.md"
            plan.write_text("Plan recorded before run.\n", encoding="utf-8")
            output = "\\n".join(
                f"FAIL: {name} (__main__.AcceptanceTests.{name})"
                for name in EXPECTED_FAILURES
            ) + "\\nRan 8 tests in 1.0s\\n\\nFAILED (failures=8)\\n"
            timed_out = subprocess.CompletedProcess(["test"], 124, stdout=output)
            timed_out.timed_out = True
            args = Namespace(
                workspace=workspace, artifacts=artifacts, plan_file=plan,
                agent="test-agent", model="test-model",
            )

            with patch("scripts.agent_benchmark.run_tests", return_value=timed_out):
                result = prepare(args)

            self.assertEqual(result, 1)
            run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(run["status"], "BLOCKED")
            self.assertFalse(run.get("evidence_complete", False))
            self.assertTrue(any("timed out" in error for error in run["integrity_errors"]))


    def test_finalize_blocks_when_baseline_is_marked_timed_out(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, artifacts = self._prepare_fixture_run(root)
            baseline_path = artifacts / "baseline.json"
            baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
            baseline["timed_out"] = True
            baseline_path.write_text(json.dumps(baseline), encoding="utf-8")

            finalized = self.run_cli("finalize", "--workspace", workspace, "--artifacts", artifacts)

            self.assertEqual(finalized.returncode, 1, finalized.stdout + finalized.stderr)
            run = json.loads((artifacts / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(run["status"], "BLOCKED")
            self.assertFalse(run["evidence_complete"])
            self.assertFalse((artifacts / "final.stdout.txt").exists())


if __name__ == "__main__":
    unittest.main()
