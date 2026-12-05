# Ext4 workspace quota implementation plan

> **For agentic workers:** Execute this plan task-by-task. Keep work on PR #13 only; one task at a time; run and inspect CI after each task. Do not merge the PR.

**Goal:** Give quota-enabled Linux benchmark runs a bounded, durable ext4 workspace and preserve candidate data safely across normal finalization and host-process crashes.

**Architecture:** Keep the existing generic runner and Bubblewrap boundary. Add a small filesystem snapshot/inventory module first, then a privileged ext4 lifecycle helper that owns the loop image, root-owned journal, shared lock and systemd watchdog; integrate it with prepare/finalize only after the primitives are tested. The workspace image and journal remain outside the candidate namespace and evidence directory.

**Tech Stack:** Python standard library, Linux ext4/loop devices, systemd transient timer/scope, GitHub Actions Ubuntu 24.04.

**Spec:** `docs/benchmark-runs/LINUX-SANDBOX-DESIGN.md`, especially “Design decision: disk-backed ext4 image for workspace quotas” and “Ext4 watchdog cleanup and recovery probe”.

## Global Constraints

- Only PR #13 and branch `feat/linux-bwrap-runner-integration`; do not change `main`, merge, publish, or create another development branch.
- Linux Ubuntu 24.04 is the supported ext4 backend; Windows is separate; macOS is not in scope.
- Do not expose or enable workspace quota in shipped profiles until the complete lifecycle and adversarial matrix pass.
- The configured `workspace_image_bytes` is the maximum backing-image size, not usable ext4 capacity; report both usable bytes and inode limit.
- Format ext4 with explicit inode count and zero reserved blocks; mount with `nodev,nosuid`.
- State and helper files are root-owned, restrictive, atomically updated and fsynced. The finalizer and watchdog share one per-run lock.
- The watchdog may unmount only the exact recorded loop mount and must preserve the image and journal for recovery.
- Ambiguous recovery states remain BLOCKED; never overwrite unrelated paths or infer ownership from a path name alone.
- Candidate code never receives access to the backing image, state directory, evidence directory, or privileged helper.
- Keep existing profiles and non-quota behavior unchanged until the complete quota lifecycle is verified.

## Review Focus

- Symlink replacement or path-component races during inventory, snapshot, and restore must not read or overwrite outside the workspace.
- Hard links, mount crossings, sockets, FIFOs, device nodes, and unsupported filesystem objects must be rejected rather than silently altered.
- Disk-full, inode exhaustion, image truncation, and snapshot corruption must never produce HARNESS_PASS or delete the only recoverable candidate data.
- Watchdog/finalizer contention, duplicate timer execution, loop-device reuse, and stale mount identities must fail closed.
- Crashes during either restore rename or journal update must be recoverable idempotently; ambiguous states remain BLOCKED.

---

### Task 1: Verified filesystem inventory and durable snapshot primitives

**Files:**
- Create: `scripts/workspace_snapshot.py`
- Create: `tests/test_workspace_snapshot.py`

**Interfaces:**
- Produces `inventory_tree(root: Path) -> list[dict]`, `create_verified_snapshot(source: Path, destination: Path) -> dict`, and `verify_snapshot(source_manifest: list[dict], snapshot: Path) -> None`.
- Inventory records normalized relative path, object type, mode, size and SHA-256 for regular files, and exact link text for symlinks.
- Snapshot supports directories, regular files, and symlinks only; rejects hard links, mount crossings, special files, and unsafe path changes.
- Destination must be absent and on the same filesystem as its parent; writes and directories are fsynced before returning.

- [x] Add seven focused tests covering nested/empty trees, executable mode and timestamp preservation, relative/absolute/dangling/outside-pointing symlinks, corruption detection, special-file and hard-link rejection, existing-destination protection, and symlinked source/parent rejection.
- [x] Verify RED: CI run #562 reported seven assertion failures because the snapshot API was absent.
- [x] Implement the inventory/snapshot API using the standard library and no-follow descriptor-relative operations.
- [x] Verify GREEN: Validate standard run #563 passed; 141 repository tests passed (3 skipped). Linux sandbox probe run #328 passed, including its full unit suite and ext4/watchdog probes.
- [x] Inspect the test output and CI for commit `26edd156052d69641dee316f9598d878d6c43626`. Actual mount-crossing and concurrent destination-replacement adversarial tests remain assigned to Task 5; the implementation already rejects differing `st_dev` values.

### Task 2: Root-owned ext4 image and lifecycle journal

**Files:**
- Create: `scripts/ext4_workspace_helper.py`
- Create: `tests/test_ext4_workspace_helper.py`
- Modify: `.github/workflows/linux-sandbox-probe.yml`

**Interfaces:**
- Provide explicit operations to create/mount, inspect, freeze, unmount, preserve, and recover an image-backed workspace.
- Bind random run token, parent and image device/inode identity, loop device, mount ID/type/source, byte/inode limits, timer identity and lifecycle state in a root-owned journal.
- Use one root-owned per-run lock shared by finalizer and watchdog; use atomic journal updates with file and parent fsync.
- Add injectable command/system-root paths for unit tests; real privileged integration tests run only in the Ubuntu 24.04 workflow.

### Task 3: Quota configuration and prepare/handoff integration

**Files:**
- Modify: `scripts/agent_benchmark_generic.py`
- Modify: `tests/test_agent_benchmark_generic.py`
- Modify: `examples/benchmark-profiles/*.json` only for schema coverage; do not enable quota in shipped profiles.

**Interfaces:**
- Validate `sandbox.workspace_image_bytes` and `sandbox.workspace_inode_limit` with documented bounds.
- Create the ext4 workspace before fixture copy, verify mount/image limits and arm the watchdog lease before returning PREPARED.
- On prepare failure, unmount only the exact mount created by that invocation; preserve ambiguous state for watchdog/recovery.

### Task 4: Freeze, verified snapshot, restore, and finalize integration

**Files:**
- Modify: `scripts/agent_benchmark_generic.py`
- Modify: `scripts/ext4_workspace_helper.py`
- Modify: `tests/test_agent_benchmark_generic.py`
- Modify: `tests/test_ext4_workspace_helper.py`

**Interfaces:**
- Under the shared lock, stop and verify cancellation of the watchdog lease, establish a verified write barrier, create and verify a durable sibling snapshot, then unmount the exact loop mount.
- Restore by directory-relative atomic renames and parent fsync; verify the restored tree before terminal evidence/status publication.
- Any failed freeze, snapshot, unmount, restore, or verification produces BLOCKED and never HARNESS_PASS.

### Task 5: Watchdog recovery and crash-injection matrix

**Files:**
- Modify: `scripts/ext4_workspace_helper.py`
- Modify: `tests/test_ext4_workspace_helper.py`
- Modify: `.github/workflows/linux-sandbox-probe.yml`

**Interfaces:**
- Watchdog and recovery use the same lock and journal; watchdog unmounts only the exact recorded mount and preserves image/journal.
- Recovery is idempotent across every durable journal transition and both restore renames.
- Exercise stale/replaced mount and image identities, loop reuse, duplicate attachments, concurrent mount/unmount, disk-full, inode exhaustion, corruption/truncation, timer races, lock contention, process-crash injection, nested mount crossings, and destination/path replacement races.

### Task 6: Documentation and rollout gate

**Files:**
- Modify: `docs/benchmark-runs/LINUX-SANDBOX-DESIGN.md`
- Modify: `docs/benchmark-runs/GENERIC-RUNNER.md`
- Modify: `PROJECT_STATUS.md`

- [ ] Document exact configuration, usable capacity versus image size, state locations, recovery commands, reboot limitation, and supported host requirements.
- [ ] Keep all shipped profiles quota-disabled until Tasks 1–5 and the full Ubuntu 24.04 matrix pass.
- [ ] Re-run complete CI on the final PR head; inspect the full diff and report all remaining limitations.

