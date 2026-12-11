"""Build and inspect the least-privilege workspace-helper Debian package."""

import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
BUILDER = REPOSITORY_ROOT / "packaging" / "build_deb.py"

EXPECTED_TRUSTED_MODULES = {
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
}


class WorkspaceHelperPackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("dpkg-deb") is None:
            raise unittest.SkipTest("dpkg-deb is required for Debian package tests")
        cls.temporary = tempfile.TemporaryDirectory()
        cls.output_dir = Path(cls.temporary.name)
        cls.package = cls.output_dir / "ai-development-standard-workspace-helper.deb"
        result = subprocess.run(
            [sys.executable, str(BUILDER), "--output", str(cls.package)],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(
                "Debian package build failed:\n"
                + result.stdout
                + result.stderr
            )
        if not cls.package.is_file():
            raise AssertionError("package builder did not create its requested output")

        process = subprocess.Popen(
            ["dpkg-deb", "--fsys-tarfile", str(cls.package)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        with tarfile.open(fileobj=process.stdout, mode="r|*") as archive:
            cls.members = {}
            for member in archive:
                name = member.name
                while name.startswith("./"):
                    name = name[2:]
                cls.members[name.rstrip("/") or "/"] = member
        stderr = process.stderr.read().decode("utf-8", errors="replace")
        if process.wait() != 0:
            raise AssertionError("could not inspect package filesystem archive: " + stderr)

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "temporary"):
            cls.temporary.cleanup()

    def test_package_metadata_declares_supported_runtime_dependencies(self):
        package_name = subprocess.check_output(
            ["dpkg-deb", "--field", str(self.package), "Package"], text=True
        ).strip()
        architecture = subprocess.check_output(
            ["dpkg-deb", "--field", str(self.package), "Architecture"], text=True
        ).strip()
        dependencies = subprocess.check_output(
            ["dpkg-deb", "--field", str(self.package), "Depends"], text=True
        ).strip()
        self.assertEqual(package_name, "ai-development-standard-workspace-helper")
        self.assertEqual(architecture, "all")
        for dependency in ("python3", "e2fsprogs", "util-linux", "systemd", "sudo"):
            self.assertIn(dependency, dependencies)


    def test_package_records_the_exact_source_commit_for_privileged_probe(self):
        expected_commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=REPOSITORY_ROOT, text=True
        ).strip()
        build_info = self._extract_member_text(
            self.members[
                "usr/share/doc/ai-development-standard-workspace-helper/BUILD-INFO"
            ]
        )
        self.assertIn(f"Source-Commit: {expected_commit}", build_info)
        self.assertIn("Package-Version: 0.1.0", build_info)
        self.assertIn("Source-Tracked-Tree-Clean: yes", build_info)

    def test_entrypoint_and_exact_trusted_module_allowlist_are_installed(self):
        entrypoint = self.members[
            "usr/libexec/ai-development-standard/workspace_helper.py"
        ]
        self.assertTrue(entrypoint.isfile())
        self.assertEqual(entrypoint.mode & 0o777, 0o755)

        prefix = "usr/lib/ai-development-standard/scripts/"
        installed = {
            name[len(prefix):]
            for name, member in self.members.items()
            if name.startswith(prefix) and member.isfile()
        }
        self.assertEqual(installed, EXPECTED_TRUSTED_MODULES)
        self.assertNotIn(
            "usr/lib/ai-development-standard/scripts/workspace_helper.py",
            self.members,
        )
        for forbidden in (
            "agent_benchmark_generic.py",
            "run_robustness_benchmark.py",
            "install_standard.py",
            "candidate_adapter.py",
            "candidate_lifecycle.py",
        ):
            self.assertNotIn(forbidden, installed)


    def test_all_installed_trusted_modules_import_from_the_fixed_library_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            subprocess.run(
                ["dpkg-deb", "--extract", str(self.package), temporary],
                check=True,
                capture_output=True,
            )
            library_root = (
                Path(temporary) / "usr" / "lib" / "ai-development-standard" / "scripts"
            )
            import_script = """
import importlib
import sys
from pathlib import Path

library_root = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(library_root.parent))
modules = sorted(sys.argv[2:])
for name in modules:
    module = importlib.import_module("scripts." + name)
    module_path = Path(module.__file__).resolve()
    if library_root not in module_path.parents:
        raise SystemExit(f"module escaped trusted library root: {name} -> {module_path}")
for name, module in tuple(sys.modules.items()):
    if name == "scripts" or name.startswith("scripts."):
        module_file = getattr(module, "__file__", None)
        if module_file is not None and library_root not in Path(module_file).resolve().parents:
            raise SystemExit(f"imported package member escaped trusted root: {name}")
print(f"PASS: imported {len(modules)} trusted modules from {library_root}")
"""
            modules = sorted(name[:-3] for name in EXPECTED_TRUSTED_MODULES if name.endswith(".py") and name != "__init__.py")
            try:
                subprocess.run(
                    [sys.executable, "-I", "-B", "-c", import_script, str(library_root), *modules],
                    check=True,
                    text=True,
                    capture_output=True,
                )
            except subprocess.CalledProcessError as error:
                self.fail(
                    "trusted package import failed: "
                    + (error.stdout or "")
                    + (error.stderr or "")
                )

    def test_all_package_payload_entries_are_root_owned(self):
        payload = [
            member for name, member in self.members.items()
            if name != "/" and not name.startswith("DEBIAN/")
        ]
        self.assertTrue(payload)
        for member in payload:
            with self.subTest(path=member.name):
                self.assertEqual(member.uid, 0)
                self.assertEqual(member.gid, 0)

    def test_storage_directories_have_exact_protected_modes(self):
        expected = {
            "var/lib/ai-development-standard": 0o711,
            "var/lib/ai-development-standard/state": 0o700,
            "var/lib/ai-development-standard/images": 0o700,
            "var/lib/ai-development-standard/workspaces": 0o711,
            "var/lib/ai-development-standard/public": 0o755,
        }
        for path, mode in expected.items():
            member = self.members[path]
            self.assertTrue(member.isdir())
            self.assertEqual(member.mode & 0o777, mode)

    def test_package_contains_no_maintainer_scripts(self):
        with tempfile.TemporaryDirectory() as temporary:
            control_dir = Path(temporary) / "control"
            subprocess.run(
                ["dpkg-deb", "--control", str(self.package), str(control_dir)],
                check=True,
                capture_output=True,
            )
            forbidden = {"preinst", "postinst", "prerm", "postrm", "config", "triggers"}
            self.assertFalse(forbidden.intersection(p.name for p in control_dir.iterdir()))

    def test_sudoers_example_is_inactive_and_restricts_one_exact_command(self):
        path = "usr/share/doc/ai-development-standard-workspace-helper/sudoers.example"
        example = self.members[path]
        stream = self._extract_member_text(example)
        self.assertIn("%ai-development-standard", stream)
        self.assertIn("NOPASSWD:", stream)
        self.assertIn("NOSETENV:", stream)
        self.assertIn(
            "/usr/bin/python3 ^-I -B /usr/libexec/ai-development-standard/workspace_helper[.]py$",
            stream,
        )
        # sudo 1.9.10+ supports anchored POSIX EREs for command arguments.
        # Pin the complete interpreter argument string so -c, extra args,
        # and alternate script paths cannot be authorized as root.
        self.assertIn("^", stream)
        self.assertIn("$", stream)
        self.assertNotIn('workspace_helper.py ""', stream)
        self.assertNotIn("*", stream)
        self.assertNotIn("systemctl", stream)
        self.assertNotIn("/bin/sh", stream)
        self.assertFalse(any(name.startswith("etc/sudoers.d/") for name in self.members))

    def _extract_member_text(self, member):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "sudoers.example"
            subprocess.run(
                ["dpkg-deb", "--extract", str(self.package), temporary],
                check=True,
                capture_output=True,
            )
            extracted = Path(temporary) / member.name
            return extracted.read_text(encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
