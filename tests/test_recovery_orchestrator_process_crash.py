"""Process-death/re-entry tests for the durable recovery orchestrator boundary."""

import json
import os
from pathlib import Path
import tempfile
import unittest

from scripts import recovery_orchestrator as orchestrator


_NEXT = {
    "inspection": "recovery_inspected",
    "remount": "recovery_mounted",
    "snapshot": "recovery_snapshot_verified",
    "unmount": "loop_detached",
    "restore": "workspace_restored",
    "cleanup": "complete",
}


@unittest.skipUnless(
    os.name == "posix" and hasattr(os, "fork"),
    "requires POSIX fork semantics to simulate abrupt process death",
)
class RecoveryOrchestratorProcessCrashTests(unittest.TestCase):
    def _write_journal(self, path: Path, value: dict) -> None:
        temporary = path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def _actors(self, root: Path, crash_after: str | None):
        journal_path = root / "journal.json"
        calls_path = root / "calls.log"

        def reader(state_dir, run_id):
            self.assertEqual(run_id, "run-crash")
            return json.loads(journal_path.read_text(encoding="utf-8"))

        def actor(name):
            def invoke(state_dir, run_id):
                self.assertEqual(run_id, "run-crash")
                with calls_path.open("a", encoding="utf-8") as stream:
                    stream.write(name + "\\n")
                    stream.flush()
                    os.fsync(stream.fileno())

                journal = json.loads(journal_path.read_text(encoding="utf-8"))
                if not (name == "cleanup" and journal["state"] == "complete"):
                    journal["state"] = _NEXT[name]
                    journal["revision"] += 1
                    self._write_journal(journal_path, journal)

                # The durable transition has happened, but the actor has not
                # returned to the orchestrator. This models abrupt process death
                # in the narrowest orchestration hand-off window.
                if name == crash_after:
                    os._exit(80 + list(_NEXT).index(name))
                return {"state": _NEXT[name]}
            return invoke

        return {
            "journal_reader": reader,
            "inspection_actor": actor("inspection"),
            "remount_actor": actor("remount"),
            "snapshot_actor": actor("snapshot"),
            "unmount_actor": actor("unmount"),
            "restore_actor": actor("restore"),
            "cleanup_actor": actor("cleanup"),
        }

    def test_restart_after_each_durable_actor_transition_never_replays_prior_stage(self):
        for crash_after in _NEXT:
            with self.subTest(crash_after=crash_after):
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    self._write_journal(
                        root / "journal.json",
                        {
                            "schema_version": 8,
                            "run_id": "run-crash",
                            "state": "recovery_required",
                            "revision": 0,
                        },
                    )

                    pid = os.fork()
                    if pid == 0:
                        try:
                            orchestrator.recover_workspace_to_completion(
                                root, "run-crash", **self._actors(root, crash_after)
                            )
                        except BaseException:
                            os._exit(99)
                        os._exit(0)

                    _, status = os.waitpid(pid, 0)
                    self.assertTrue(os.WIFEXITED(status))
                    self.assertEqual(
                        os.WEXITSTATUS(status),
                        80 + list(_NEXT).index(crash_after),
                    )

                    # Re-entry uses the durable journal, not process-local
                    # progress. The already committed stage must not be replayed.
                    result = orchestrator.recover_workspace_to_completion(
                        root, "run-crash", **self._actors(root, None)
                    )
                    calls = (root / "calls.log").read_text(
                        encoding="utf-8"
                    ).splitlines()
                    expected = list(_NEXT)
                    if crash_after == "cleanup":
                        # Terminal cleanup is intentionally re-invoked in its
                        # read-only verification mode after a crash at complete.
                        expected.append("cleanup")
                    self.assertEqual(calls, expected)
                    self.assertEqual(result["state"], "complete")
                    self.assertTrue(result["recovery_complete"])
                    self.assertFalse(result["workspace_ready"])
                    self.assertFalse(result["quota_enabled"])
                    final_journal = json.loads(
                        (root / "journal.json").read_text(encoding="utf-8")
                    )
                    self.assertEqual(final_journal["state"], "complete")
                    self.assertEqual(final_journal["revision"], len(_NEXT))


if __name__ == "__main__":
    unittest.main()
