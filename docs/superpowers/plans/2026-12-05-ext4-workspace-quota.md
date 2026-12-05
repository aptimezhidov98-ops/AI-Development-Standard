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
- Modify: `scripts/ext4_workspace_helper.py` (partial primitives already exist; lifecycle is not implemented)
- Modify: `tests/test_ext4_workspace_helper.py`
- Modify: `.github/workflows/linux-sandbox-probe.yml`

**Interfaces:**
- Complete the missing lifecycle operations. Current code only provides image creation, journal primitives, basic mount inspection, a path-based loop mount attempt, exact-record unmount validation, and a recovery preflight; it does not yet implement explicit loop ownership, freeze, lease/watchdog, snapshot/restore, or end-to-end recovery.
- Bind random run token, parent and image device/inode identity, loop device, mount ID/type/source, byte/inode limits, timer identity and lifecycle state in a root-owned journal.
- Use one root-owned per-run lock shared by finalizer and watchdog; use atomic journal updates with file and parent fsync.
- Add injectable command/system-root paths for unit tests; real privileged integration tests run only in the Ubuntu 24.04 workflow.

#### Task 2A: Explicit loop-device and mount-identity contract (design gate)

Do not implement the mount path until this contract and its tests are reviewed.

1. **Pin the image first.** Open the image through a no-follow descriptor relative to a pinned, root-controlled parent directory. Retain the descriptor through loop attachment and verify its device, inode, and size against the journal.
2. **Own loop allocation explicitly.** Allocate a loop device through `/dev/loop-control`; configure it against the already-open image descriptor using the Linux loop-device API (prefer the atomic `LOOP_CONFIGURE` operation where supported, otherwise a carefully serialized attach sequence). Request exclusive use where supported. Do not pass the `loop` option to `mount`, and do not let `mount` choose an implicit loop device.
3. **Verify the loop binding.** Read back kernel loop status and verify the loop device's major/minor and backing-file device/inode identity against the pinned image descriptor. Independently inspect the corresponding sysfs backing-file identity where available. Reject a reused device, changed image, unexpected offset/size limit, or any duplicate/ambiguous attachment. Keep the loop device descriptor open while the mount is active.
4. **Persist intent before side effects.** Extend the journal lifecycle with durable intent/confirmation stages for loop attachment and mount creation. Fsync the journal and state directory before starting each externally visible operation. Record the loop device identity before invoking mount. A crash between an operation and its confirmation must be recoverable by inspecting kernel state against the previously persisted intent; if the match is not unique, transition to BLOCKED and preserve the image.
5. **Mount the explicit device.** Mount `/dev/loopN` (not the image path and not `-o loop`) at the pinned, verified target with `nodev,nosuid`. Afterward parse `/proc/self/mountinfo`: require exactly one entry for the target, filesystem `ext4`, and a major/minor matching the pinned loop device. Capture the kernel-assigned mount ID and source from that entry; do not accept caller-supplied mount identity as proof.
6. **Verify the complete chain.** Before reporting PREPARED, verify the journal's image identity, loop status/backing identity, mount ID, mount target, filesystem, source device major/minor, and ext4 byte/inode limits as one consistent chain. Re-read the identities immediately before handoff.
7. **Recover conservatively.** On restart, reconcile the durable intent stage with mountinfo, loop status, sysfs, and the pinned image identity. A unique exact match may advance recovery; missing or conflicting evidence must remain BLOCKED. Never detach or unmount a device merely because its path or loop number matches. The watchdog and finalizer must use the same per-run lock and the same exact-identity verifier.
8. **Test every interruption boundary.** Unit-test loop ioctl/status parsing and mountinfo parsing independently. Inject failure/crash after loop allocation, after loop attachment but before journal confirmation, after mount but before mount confirmation, and during cleanup. Add real Ubuntu 24.04 probes for exclusive attachment, duplicate attachment detection, loop-device reuse, source/major-minor mismatch, mount-ID replacement, and preserved-image recovery.

The current journal state list and schema are not yet sufficient for these intent stages. Before implementation, explicitly update the state transition table and schema version; do not silently reinterpret existing schema-version-1 records. Add tests proving invalid/skipped transitions remain rejected.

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

