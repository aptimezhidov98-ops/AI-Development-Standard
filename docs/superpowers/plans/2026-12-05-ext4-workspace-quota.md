# Ext4 workspace quota implementation plan

> **For agentic workers:** Execute this plan task-by-task. Keep work on PR #13 only; one task at a time; run and inspect CI after each task. Do not merge the PR.
>
> **Current implementation note (2026-12-06):** the journal has evolved through schema v6 and v7. Use [schema v7](../../benchmark-runs/CANDIDATE-JOURNAL-SCHEMA-V7.md) as the current lease-arm/candidate journal contract. The schema-v7 lease-arm actor creates and verifies the exact systemd timer/service pair. The journal-bound watchdog expiry actor is now implemented and passed privileged Ubuntu 24.04 live integration on code HEAD `45d2770d6fb58248632643453e39d7190a8534d1`: real transient timer/service, real ext4 loop mount, candidate scope with a detached descendant, timer-only stop, empty-cgroup proof, exact-generation unmount, normal service exit, and backing-image preservation. The actor ends at `watchdog_lease_stop_intent`; external post-exit controller reconciliation, recovery mount/snapshot/restore orchestration, full crash-injection, prepare/finalize wiring, and workspace quota enablement remain unfinished. Older Task 2A schema-v2/v3/v5 text below is retained as design history and must not be treated as the current schema or current actor implementation.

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
- Complete the remaining lifecycle operations. Current code provides image creation, schema-v7 journal/lock primitives, explicit loop allocation and mount verification, systemd lease-arm/reconciliation, candidate-scope inspection/quiescence, a journal-bound watchdog expiry actor, and exact-generation watchdog unmount. It does not yet provide the external post-exit controller reconciler, end-to-end recovery/remount generations, freeze/snapshot/restore integration, or full crash-injection matrix.
- Bind random run token, parent and image device/inode identity, loop device, mount ID/type/source, byte/inode limits, timer identity and lifecycle state in a root-owned journal.
- Use one root-owned per-run lock shared by finalizer and watchdog; use atomic journal updates with file and parent fsync.
- Add injectable command/system-root paths for unit tests; real privileged integration tests run only in the Ubuntu 24.04 workflow.

#### Task 2A: Explicit loop-device and mount-identity contract

The design gate is satisfied for the explicit loop/mount primitives implemented below. Lifecycle actor integration and crash recovery remain separate unfinished work.

1. **Pin the image first.** Open the image through a no-follow descriptor relative to a pinned, root-controlled parent directory. Retain the descriptor through loop attachment and verify its device, inode, and size against the journal.
2. **Own loop allocation explicitly.** Allocate a loop device through `/dev/loop-control`; configure it against the already-open image descriptor using atomic `LOOP_CONFIGURE`. If the kernel does not support this ioctl, fail closed; do not silently fall back to a multi-ioctl attach sequence. Concurrent claims are resolved by the kernel's atomic unbound-device check; an allocation race fails without mounting. Do not pass the `loop` option to `mount`, and do not let `mount` choose an implicit loop device.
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
- The watchdog actor now uses the same lock and journal, stops only its exact timer, quiesces the exact candidate scope, unmounts only the exact recorded mount, preserves image/journal, and exits normally at `watchdog_lease_stop_intent`.
- Still implement the external post-exit controller/recovery actor: verify exact service/timer inactivity and no pending jobs before advancing to `recovery_required`; reconcile loop/mount generations and snapshot/restore.
- Recovery must be idempotent across every durable journal transition and both restore renames.
- Exercise stale/replaced mount and image identities, loop reuse, duplicate attachments, concurrent mount/unmount, disk-full, inode exhaustion, corruption/truncation, timer races, lock contention, process-crash injection, nested mount crossings, and destination/path replacement races.

### Task 6: Documentation and rollout gate

**Files:**
- Modify: `docs/benchmark-runs/LINUX-SANDBOX-DESIGN.md`
- Modify: `docs/benchmark-runs/GENERIC-RUNNER.md`
- Modify: `PROJECT_STATUS.md`

- [ ] Document exact configuration, usable capacity versus image size, state locations, recovery commands, reboot limitation, and supported host requirements.
- [ ] Keep all shipped profiles quota-disabled until Tasks 1–5 and the full Ubuntu 24.04 matrix pass.
- [ ] Re-run complete CI on the final PR head; inspect the full diff and report all remaining limitations.



#### Task 2A design contract: journal schema v2 and lifecycle serialization

This section records the schema-v2 lifecycle contract. Schema-v1 records are not migrated in place. The journal and lock infrastructure, plus explicit loop allocation/mount primitives, are implemented; complete lifecycle actors and recovery remain open.

**Schema version and compatibility**

- New records use `schema_version: 2`. Readers accept only the explicitly supported version; a v1 record is reported as unsupported and preserved for operator inspection. Never infer v2 fields from a v1 record.
- The journal has a stable `run_token`, `run_id`, and `created_at`; these are immutable after initial creation.
- It contains `state`, `revision` (strictly increasing integer), and a structured `identity` object. The initial identity binds the canonical workspace path and pinned parent `st_dev/st_ino`, image path and `st_dev/st_ino/size`, configured image-byte ceiling, and explicit inode limit.
- Kernel-assigned identities are initially absent, not guessed: `identity.loop` and `identity.mount` are populated only by their corresponding verified observation transitions. Lease/unit identity is similarly write-once when the lease is actually created and verified.
- Identity values are write-once: a transition may fill a previously absent identity at its designated observation stage, but may never replace or clear a populated identity. A mismatch requires `blocked`, not mutation of the old identity. Path strings are descriptive locators; device/inode and kernel identities are the ownership evidence.
- Every record is validated as a complete schema-v2 object, including exact types, nonnegative numeric bounds, required/forbidden fields for each state, token format, and identity consistency. Unknown keys are rejected so a typo cannot silently weaken validation.

**State transition table**

The ordered states are:

1. `image_create_intent` — durable intent before creating the image.
2. `image_created` — image inode/device/size observed, fsynced, and recorded.
3. `filesystem_format_intent` — durable intent before invoking mkfs on the pinned image descriptor.
4. `filesystem_formatted` — ext4 format verified against the pinned image.
5. `loop_attach_intent` — durable intent before allocating/configuring a loop device.
6. `loop_attached` — exactly one loop binding verified against image device/inode, loop major/minor, offset zero, expected size limit, and sysfs where available.
7. `mount_intent` — durable intent after loop identity is recorded and before mount.
8. `mounted` — exactly one mountinfo entry observed for the pinned target; ext4 and source major/minor match the recorded loop device; kernel mount ID/source are captured.
9. `lease_armed` — watchdog/timer identity created and independently verified.
10. `lease_stop_intent` — durable intent before cancelling/stopping the watchdog lease during finalization.
11. `lease_stopped` — timer cancellation and absence of pending/running watchdog work independently verified.
12. `freeze_intent` — durable intent before establishing the workspace write barrier.
13. `frozen` — read-only/freeze barrier is active and independently verified.
14. `snapshot_copying` — durable intent before snapshot creation.
15. `snapshot_verified` — staging snapshot inventory/hash verified and all required file and parent directories fsynced.
16. `unmount_intent` — durable intent before unmounting the exact recorded mount.
17. `unmounted` — absence of the recorded mount ID/target verified after unmount; no replacement mount is treated as the original.
18. `loop_detach_intent` — durable intent before detaching the exact recorded loop device.
19. `loop_detached` — loop device is verified detached and its prior identity is retained in the journal as immutable history.
20. `restore_displace_intent` — durable intent before moving the original empty mountpoint aside.
21. `workspace_displaced` — the displaced directory identity and staging-directory identity are recorded and verified after the first rename.
22. `restore_publish_intent` — durable intent before publishing the verified staging tree at the workspace path.
23. `workspace_restored` — atomic publish completed, parent fsynced, and restored tree verified.
24. `cleanup_intent` — durable intent before deleting only identity-verified temporary/displaced objects and applying the documented image-retention policy.
25. `complete` — terminal success after all cleanup and evidence prerequisites.
26. `blocked` — terminal fail-closed state; preserve journal and any backing image, staging tree, or candidate data that may be needed for recovery.

Only the immediately next state is allowed. Any nonterminal state may transition to `blocked`; `complete` and `blocked` have no outgoing transitions. No generic caller-supplied patch/update API may change `state` or identity. Dedicated transition functions validate the expected current state, permitted newly populated identity fields, and revision increment.

**Intent/observation recovery rule**

An intent state means the external operation may or may not have happened. Recovery must inspect kernel/filesystem state and compare it with the durable pre-operation identity. It may advance only when exactly one match is proven. Zero matches, multiple matches, unsupported kernel evidence, or any mismatch transitions to `blocked` and preserves recoverable data. In particular, mount target or loop-device pathname alone is never sufficient authority to unmount/detach.

**One lock for all lifecycle actors**

- Replace the separate journal-update lock and arbitrary-path lifecycle lock with one root-owned per-run lock file in the protected state directory, named from the validated run ID.
- Prepare, finalizer, watchdog, and recovery acquire this exact lock before reading lifecycle state or performing any external side effect. They retain it across the complete critical operation, including timer cancellation, mount/loop inspection, snapshot barrier, unmount, and restore steps as applicable.
- Journal mutation while the lock is held uses an internal already-locked writer; it must not open/flock a second descriptor and deadlock itself. Public standalone journal-transition entry points acquire the same lock before reading and writing. Initial journal publication also occurs while holding this lock, with exclusive create semantics.
- Lock acquisition failure is fail-closed: watchdog retries/exits without touching the mount; finalizer/recovery reports contention and does not proceed. Never unlink or replace the lock file, because doing so could split contenders across different inodes.
- The lock serializes cooperating actors; exact kernel identity verification remains mandatory because a lock does not prevent unrelated privileged processes from changing mounts or loop devices.

**Required tests before Task 2B implementation**

- Accept a valid v2 record; reject v1, unknown versions/keys, malformed nested identity, invalid state-specific missing/present fields, and invalid revision.
- Reject identity replacement, clearing, or mutation of run token, run ID, workspace parent identity, image identity, loop identity, mount identity, and lease identity after each has been recorded.
- Exercise every allowed transition, every skipped/backward transition, every transition out of terminal states, and every nonterminal-to-`blocked` transition.
- Prove an intent with no external side effect, an exact observed side effect, duplicate/ambiguous side effects, and mismatched identity map respectively to safe retry/advance/`blocked` outcomes as specified.
- Prove initial journal creation, journal updates, finalizer, watchdog, and recovery contend on the same lock inode; lock contention must leave mount/image untouched. Prove internal locked journal writes do not recursively acquire the lock.
- Inject process failure immediately before and after each durable intent/observation write and verify that restart never guesses ownership.

This design checkpoint is superseded in part by the implementation checkpoints below. The schema-v2 journal foundation, shared per-run lock infrastructure, explicit loop allocation, and explicit-device mount primitive are implemented. This does **not** mean lifecycle actors, watchdog, snapshot/restore, or crash recovery are complete.

### Implementation checkpoint — 2026-12-05

**Implemented on PR #13, commit `27a88cb206c43e730fa53a73c7554e38fb99db6c`:**
- Strict schema-v2 journal with exact top-level and nested identity keys; schema-v1 records are rejected without migration.
- Full 26-state lifecycle ordering, expected-state compare-and-transition, monotonically increasing revision, and terminal-state enforcement.
- Write-once identity observations at their designated states, with consistency checks linking image, loop, and mount identities.
- Dedicated `transition_journal()`; the arbitrary `update_journal(changes)` API has been removed.
- Initial journal creation and transitions use one stable per-run lock file in the protected state directory. Journal operations retain the pinned directory descriptor while the lock is held. Lock files are not unlinked or replaced.
- Regression coverage exercises the complete ordered transition path, identity write-once behavior, fail-closed BLOCKED transitions, and lock contention.

**Validation on this exact commit:**
- `Validate standard`: passed; 166 repository tests passed, 3 skipped.
- `Probe Linux benchmark sandbox`: passed on both push and pull-request events, including privileged ext4 image and watchdog probes.
- `Verify finalization locking on Windows`: passed.


**Kernel ABI correction:** Linux `<linux/loop.h>` defines `LOOP_CONFIGURE` and `LOOP_GET_STATUS64` as raw command values `0x4C0A` and `0x4C05`, not size-encoded `_IOW/_IOR` values. The first real Ubuntu probe caught the incorrect encoded constants with `EINVAL`; the implementation and regression assertions now use the UAPI values.


### Task 2B implementation checkpoint — 2026-12-05

**Implemented on PR #13, commit `9d30cbc4e9e47c33441cf6b9fb168f2c6171d78b`:**
- Atomic loop binding through `LOOP_CONFIGURE` using an already-open, no-follow image descriptor. No fallback to a multi-ioctl attach sequence is attempted; unsupported kernels fail closed.
- The loop device is opened and kept open for the mounted lifetime. Kernel `LOOP_GET_STATUS64` and sysfs backing-file path, major/minor, offset, and size limit are checked against the pinned image identity.
- Mount helper now mounts the explicit `/dev/loopN` path with `nodev,nosuid`; it verifies one mountinfo entry and exact ext4 source plus major/minor. It never uses `mount -o loop`.
- Exact detach re-verifies the loop binding before `LOOP_CLR_FD`; the kernel refuses detach while the device remains mounted.
- Unit coverage validates ioctl payload/status parsing, mount major/minor, fake loop allocation, and explicit mount command. A privileged Ubuntu 24.04 integration test exercises the real kernel path from configure through detach.

**Validation on this exact commit:**
- `Validate standard`: success; 172 repository tests passed, 4 skipped.
- `Probe Linux benchmark sandbox`: success on push and pull-request events.
- The privileged ext4 helper suite passed, including the real loop configure/mount/unmount/detach test (29 tests).
- Existing watchdog/ext4 persistence probes also passed.

**Still open:** The primitives are not yet integrated into prepare/finalizer/watchdog/recovery as one locked lifecycle. Durable intent/reconciliation across crashes, lease lifecycle, freeze/snapshot/restore, path-race defenses, and full quota rollout remain unfinished. No workspace quota is enabled.

**Remaining work (current status):**
- The shared lock is infrastructure only. Prepare/finalizer/watchdog/recovery actors are not yet integrated to hold it across their external side effects.
- Durable intent reconciliation, crash-injection boundaries, duplicate/reused loop detection, and the full recovery matrix remain open.
- The explicit loop/mount functions are primitives; they are not yet orchestrated by a complete lifecycle API or persisted intent/observation flow.
- Freeze, snapshot, restore, lease/watchdog integration, and end-to-end recovery remain unimplemented.
- No workspace quota is enabled or claimed in shipped profiles.


### Task 2C implementation checkpoint — 2026-12-05

**Implemented on PR #13, commit `68c9069fe63e7d08d9b7cec87ba6adc9da4538ad`:**
- Workspace parent traversal is opened component-by-component without following symlinks. The opened parent directory's device/inode must match the immutable workspace identity in the journal.
- The workspace mountpoint is opened relative to that pinned parent with `O_PATH|O_DIRECTORY|O_NOFOLLOW`. Its recorded path must match exactly; the mountpoint must be a root-owned directory that is not group/world writable.
- Mount creation uses Linux's file-descriptor-based new mount API: `fsopen`, `fsconfig`, `fsmount`, and `move_mount`. The detached ext4 mount is attached to the exact pinned target directory descriptor, not by resolving the target pathname again. `nodev,nosuid` are applied at mount creation.
- The ext4 generic `source` parameter is supplied using `FSCONFIG_SET_STRING`; after attachment, mountinfo must contain exactly one entry for the requested target with ext4 source and the expected loop major/minor.
- Unmount revalidates the recorded mount ID/source/device identity, pins and verifies the parent and mountpoint inode, then closes the mount-root descriptor before unmounting. Keeping that descriptor open causes the kernel to return `EBUSY`; the actual `umount2` path is therefore resolved through `/proc/self/fd/<pinned-parent-fd>/<target-name>`. The parent is required to remain root-controlled, and the recorded mount ID must disappear afterward.
- Added a regression test that renames/replaces the parent pathname after opening it and proves the descriptor still references the original directory inode.

**Validation on this exact commit:**
- `Validate standard`: success.
- `Probe Linux benchmark sandbox`: success on the pull-request event.
- The complete repository unit-test suite passed.
- The privileged Ubuntu 24.04 ext4 helper test passed against the real kernel, including explicit loop configure, fd-pinned mount, exact unmount, and loop detach.
- Existing durable ext4 watchdog and persistence probes passed.

**Remaining limitation:** The mount/unmount primitives are still not orchestrated by prepare/finalizer/watchdog/recovery under the shared lifecycle lock. The pathname used for `umount2` is anchored to a pinned, root-controlled parent directory; this does not protect against a concurrent privileged root actor changing that directory. Full lifecycle intents, crash reconciliation, freeze/snapshot/restore, and rollout remain unfinished. No workspace quota is enabled.


### Task 3 primitive checkpoint — explicit ext4 inode ceiling

- `create_image()` now accepts an explicit `inode_limit` and passes it to `mkfs.ext4 -N`; reserved blocks remain zero via `-m 0`.
- Explicit inode limits are validated as integers from 128 through 1,000,000. Existing callers that omit the parameter retain the previous size-derived default for compatibility.
- Added tests proving the configured count reaches mkfs and invalid limits fail before image creation.
- This is only a formatting primitive. The generic runner does not yet create or mount ext4 workspaces, and quota settings are not enabled in profiles. Prepare/handoff integration, shared lifecycle locking across actors, lease/watchdog, snapshot/restore, and crash recovery remain open.


### Durable watchdog lifecycle design checkpoint — 2026-12-05

This checkpoint resolves the state-machine ambiguity identified after Task 2C. It is a design decision only; no watchdog actor, lease manager, recovery actor, or workspace quota is implemented by this section.

**Schema compatibility**

- The current implementation is schema v2 and records `identity.lease` as only `{"unit": "..."}`. That shape cannot prove ownership of both the timer and the service, so it must not be reinterpreted.
- Before adding watchdog states or changing lease identity, introduce schema v3. Schema-v2 records remain readable only by an explicitly retained v2 reader or are rejected as unsupported; never migrate them in place and never infer a service unit from a v2 timer name.
- The v3 reader must reject mixed/partial lease identity and unknown fields. The journal's immutable run token remains the binding between the run and its lease.

**Lease ownership contract**

A v3 lease observation must identify both exact systemd units:
- `timer_unit`: unique timer unit allocated for this run;
- `service_unit`: exact service unit triggered by that timer;
- `run_token`: the journal token passed as an explicit service argument;
- `timer_trigger`: exact `Triggers=`/timer `Unit=` relationship observed from systemd.

The unit names must be generated from the run identity and checked for collision before creation. After creation, the actor must independently inspect systemd properties for both units and verify the timer-to-service relationship, expected executable/arguments (including the exact run ID and run token), root execution identity, unit load state, and absence of conflicting pending jobs. A name match alone is not ownership evidence. Every later stop/status operation must revalidate this same pair and run-token binding. Missing, replaced, ambiguous, or mismatched units mean `blocked`; never stop a unit based only on a journal string.

**Watchdog branch and crash semantics**

The watchdog and all other actors use the same per-run `LifecycleSession` lock. The watchdog must acquire it non-blocking and perform no external action if another actor owns it.

The watchdog branch is entered only from `lease_armed` and uses durable transitions in this order:

1. `watchdog_expiry_intent`: after validating the exact lease pair and confirming the timer has fired/expired; before inspecting or changing the mount.
2. `watchdog_unmount_intent`: after validating the exact recorded image, loop binding, mount ID, target, source and major/minor; immediately before the unmount side effect.
3. `watchdog_unmounted`: only after independent mountinfo inspection proves that the recorded mount ID is absent. The loop binding and backing image remain attached/preserved; watchdog must not detach the loop device or delete/rename the image.
4. The watchdog releases the lifecycle lock and exits. It must not claim its own service is inactive while it is still executing.
5. A separate recovery/finalizer actor may advance to `watchdog_lease_stopped` only after independently proving both exact units are inactive, no pending start/stop job can reactivate them, and the timer cannot fire again.

Crash handling is deliberately conservative:
- Crash in `watchdog_expiry_intent`: inspect the exact recorded mount. If it is still mounted exactly once, proceed by recording `watchdog_unmount_intent`; if it is absent, record the unmounted observation only after proving the recorded mount ID is absent and the image/loop identities still match; any replacement or ambiguity blocks.
- Crash in `watchdog_unmount_intent`: the unmount may or may not have happened. Reconcile by mount ID plus target/source/device identity. Exact recorded mount still present permits one retry; exact recorded mount absent permits the observation transition; a different mount at the target, duplicate match, changed loop binding, or changed image blocks without destructive cleanup.
- Crash in `watchdog_unmounted`: never repeat unmount based on the old pathname. Preserve the image and loop; a recovery actor verifies lease quiescence before proceeding.
- Crash while quiescing the lease: the stop intent is durable first. Recovery revalidates the exact timer/service pair, cancels the timer, stops only those units, waits for systemd jobs to settle, and verifies both units inactive. Any unit replacement or pending reactivation blocks.
- Lock contention: no mount, loop, or systemd side effect is allowed. The actor exits for a later retry.

**Recovery boundary after watchdog cleanup**

A watchdog-unmounted workspace is not equivalent to the normal `unmounted` state: the normal finalizer has a verified frozen snapshot, while the watchdog path does not. Therefore the watchdog branch must not jump directly into `loop_detach_intent`, `restore_displace_intent`, or `complete`.

Schema v3 must represent mount observations as immutable history/generations rather than overwrite the original `identity.mount`. Recovery must be able to record a new mount generation after reopening the exact recorded loop binding, then establish a write barrier, create and verify a durable snapshot, unmount that new exact mount, and continue the normal restore protocol. Until that recovery path exists, watchdog cleanup preserves the image and journal in a non-success recovery-required state. It must never publish `HARNESS_PASS` or enable quota.

**Implementation sequence**

1. Add schema-v3 data model and explicit state-transition graph, including separate watchdog and recovery branches; retain strict v2 rejection/no in-place migration.
2. Add unit tests for every branch edge, every skipped/backward edge, immutable mount generations, incomplete lease pairs, and the crash reconciliation decision table.
3. Implement lease creation/inspection/quiescence helpers with mocked systemd property and job results; no real actor wiring yet.
4. Implement watchdog actor under the shared lock, with crash injection around each intent and side effect.
5. Implement recovery mount generation, freeze/snapshot/restore and the privileged Ubuntu crash matrix.
6. Only after all stages pass may quota integration be considered. Shipped profiles remain quota-disabled.



### Schema v3 watchdog journal checkpoint — 2026-12-05

**Implemented on PR #13, commit `9d865d3b01ea9a32c3b76683625d81e896be2857` (code changes introduced in `ea05e23`, followed by a test-fixture migration and unit-suffix validation fix):**

- Journal creation and validation now require schema v3. Schema-v2 records are rejected as unsupported; no in-place migration or implicit interpretation is performed.
- Lease identity now records the exact `timer_unit`, `service_unit`, `run_token`, and expected `timer_trigger`. Validation requires a timer/service suffix pair, requires the trigger to name the recorded service, and binds the lease token to the journal run token.
- The transition graph is explicit rather than relying only on adjacent numeric state indexes.
- A separate watchdog journal branch is represented:
  `lease_armed -> watchdog_expiry_intent -> watchdog_unmount_intent -> watchdog_unmounted -> watchdog_lease_stop_intent -> watchdog_lease_stopped -> recovery_required`.
- `watchdog_expiry_intent` may advance directly to `watchdog_unmounted` only for the crash-reconciliation case where independent observation has already proved the recorded mount ID absent. The state graph records this legal observation path; no actor currently performs that observation.
- `recovery_required` has no success/cleanup transition. It can only remain there or be failed closed to `blocked`; it cannot skip to loop detach, workspace restore, or `complete`.
- Added tests for the explicit watchdog branch, rejection of skipped transitions, and rejection of lease token/unit-pair mismatch.

**Validation on the exact code commit `9d865d3`:**
- The pull-request Linux sandbox workflow completed successfully, including the complete repository unit-test suite and privileged ext4 loopback probe.
- The Windows finalization-locking job completed successfully.
- The documentation/standard validation job completed successfully.

**Not implemented by this checkpoint:**
- No watchdog/finalizer/recovery actor or systemd command integration exists. The new lease fields are journal identity data, not proof of systemd unit ownership or runtime status.
- No timer/service inspection, pending-job reconciliation, timer cancellation, or stop verification exists.
- The original mount identity is still a single immutable record, not a mount-generation history. Recovery must not remount or overwrite it until a later schema-v3 extension records append-only mount generations.
- No durable crash-injection matrix, freeze/snapshot/restore recovery, or production quota rollout exists.



### Schema-v4 checkpoint — append-only mount-generation foundation — 2026-12-05

The schema-v3 journal is advanced to schema v4 before changing its identity shape; v3 records are rejected as unsupported rather than being silently reinterpreted.

- `identity.mount` remains the immutable first observed mount identity.
- `identity.mount_history` is an explicit ordered list. The first verified mount observation appends generation 1; every entry records generation number, kernel mount ID, target, filesystem, source, and major/minor.
- Validation requires contiguous generation numbers, unique mount IDs, the exact workspace target, ext4, and generation 1 to match the immutable initial mount identity.
- Tests cover the initial generation, skipped generation numbers, duplicate mount IDs, and attempted replacement of the initial mount observation.

**Boundary:** this checkpoint establishes and validates the history representation and first generation only. No recovery/remount actor exists yet, so no later generation can be appended by a runtime actor. Do not claim remount/recovery history is operational. Watchdog, recovery actors, systemd lease inspection, crash reconciliation, and quota rollout remain unfinished; no workspace quota is enabled.

### Real-kernel finalizer and systemd lease helper checkpoints — 2026-12-05

**Real ext4 finalizer integration verified on PR #13:** the schema-v5 journal and lifecycle lock now have a privileged Ubuntu integration test that performs a real loop attachment, fd-pinned ext4 mount, namespace observation, real kernel unmount, and loop detach. It injects interruption after the real unmount and successful absence observation but before the terminal journal write. A retry proves the recorded namespace and target vacancy before clearing the current-mount pointer. The test deliberately prepares lease/freeze/snapshot journal states as fixtures; it does not claim those actors exist.

**Systemd lease inspection/quiescence helpers added on PR #13:**
- scripts/systemd_lease.py adds read-only inspection of the exact schema-v5 timer/service pair. It checks unit IDs/load and active states, reciprocal timer/service trigger relationships, configured executable and full argv including run ID/token, root execution identity, and pending jobs for either recorded unit.
- quiesce_systemd_lease(...) first verifies the exact pair, stops only the recorded timer, then rechecks minimal unit state and pending jobs. It accounts for systemd garbage-collecting inactive transient units; it stops the service if it remains active and verifies both units are inactive with no pending jobs. systemctl calls use argument arrays, a bounded timeout, and the system manager.
- tests/test_systemd_lease.py covers exact matches, malformed/duplicate properties, command and identity mismatch, non-root service configuration, pending jobs, stop failures, and reactivation jobs using an injected fake systemctl runner.

**Still not implemented or claimed:** timer/service creation and collision-safe unit allocation; lifecycle actor wiring; durable binding of the separate candidate execution scope; candidate process-scope quiescence; full watchdog orchestration (the exact-mount unmount actor exists, but lease/scope orchestration is not wired); crash reconciliation around timer expiry/stop; freeze/snapshot/restore; full crash matrix; workspace quota rollout. The helpers are not yet called by the ext4 lifecycle and do not close races against unrelated privileged root actors. Workspace quotas remain disabled.



### Systemd lease and watchdog-service cgroup observer checkpoint — 2026-12-05

- Verified PR #13 at HEAD `f1972d160972138904748ab197e6ccaade953d3c`; PR remains open Draft against `main`, and `main` is unchanged.
- Both workflows on this exact HEAD completed SUCCESS: Linux sandbox probe `47532190008` and Validate standard `47532189974`. Linux CI ran 239 repository unit tests, 26 sandbox tests, 58 ext4 tests, 14 systemd lease tests, privileged ext4/loop/watchdog probes, and the live systemd timer/service integration test. The live integration test passed after explicitly handling systemd garbage collection of inactive transient timer and service units.
- `scripts/systemd_lease.py` now performs full pre-stop verification of exact timer/service identity and command, then stops the timer first and uses minimal exact-ID/state/ControlGroup/pending-job observations after stop. It stops the service only if still active. The post-stop observation explicitly records that full identity was verified before stop.
- `scripts/process_scope.py` now provides a read-only cgroup-v2 observer for the watchdog service ControlGroup. It validates no-follow directory/file access, populated/process/thread state, contradictory observations, and population changes during the read. Empty/removed ControlGroup is accepted only with both lease units inactive and no pending jobs.
- **Scope limitation:** this is the watchdog service cgroup, not the separate candidate execution scope. `agent_benchmark_generic.run_command` currently generates `agent-benchmark-{pid}-{random}.scope` locally and cleans it up itself. That exact unit is not durably bound to the ext4 journal/watchdog lease, so a watchdog/recovery actor cannot yet prove the candidate scope empty after a parent crash.
- Schema-v5 journal operations, initial mount actor, exact-generation unmount actor, normal finalizer, and watchdog unmount actor are present. Full watchdog orchestration is not. `recover_image(...)` remains an identity-validation stub; there is no end-to-end recovery actor.
- Next implementation stage: define a deterministic, collision-resistant candidate-scope identity bound to the existing run ID/token (or explicitly justify a schema revision if derivation is insufficient); pass that exact identity from the lifecycle orchestrator into the generic runner and watchdog service; implement read-only candidate-scope inspection and quiescence; add negative/race/crash tests before wiring the recovery actor. Do not mark recovery complete or enable workspace quota before the crash-injection matrix passes.


### Cgroup observer hardening checkpoint — 2026-12-05

- A missing intermediate cgroup ancestor is treated as unknown and blocks finalization; only absence of the final service-cgroup leaf is treated as a removed scope.
- The Linux-only descriptor-relative observer is safe to import on platforms without POSIX no-follow directory opens; its tests skip where those primitives are unavailable.
- The privileged live-systemd integration test now passes the quiescer's post-stop observation into the cgroup-v2 observer and requires an empty scope.
- Focused process-scope coverage: 18 tests. Full repository suite: 239 tests.



### Controller-managed candidate-agent execution contract checkpoint — 2026-12-05

- Architecture decision: keep the AI agent as a replaceable external executable, but launch it only through a controller-owned adapter. The adapter owns the run lock, environment boundary, process containment, resource limits, and cleanup. Do not embed a vendor-specific agent runtime in lifecycle/recovery code.
- Added docs/benchmark-runs/CANDIDATE-AGENT-EXECUTION-CONTRACT.md with the adapter, scope identity, observer/quiescence, lifecycle ordering, recovery gate, and required test contracts.
- Candidate scope identity is derived as agent-candidate-{run_id}-{run_token}.scope from the exact schema-v5 journal identity. Current run-ID and token bounds keep the name within systemd's unit-name length limit. A collision is rejected; arbitrary unit names and the generic runner's acceptance-test scope are not candidate identity.
- This derivation avoids a redundant persisted unit-name field, but does not yet solve durable launch-state tracking. Before implementation, prove that the existing append-only journal operations can represent launch intent, verified activation, and verified quiescence. If not, design an explicit schema bump; never silently add a field to schema v5.
- The generic runner's systemd scope still encloses baseline/final acceptance commands only. It must not be presented as containment of the external agent.
- Next: inspect the journal transition/operation API and systemd command boundary; implement and test the pure deterministic scope-identity helper first. Then implement the separate candidate-scope observer/quiescer and adapter wiring. Do not enable workspace quota or claim recovery complete.



### Candidate scope identity helper and journal-version finding — 2026-12-05

- Inspected the actual schema-v5 journal validator, exact-key identity validator, state enum, transition graph, and LifecycleSession API. There are no candidate launch-intent, candidate-active, or candidate-quiescent states; the existing transition API rejects unknown states and all unlisted transitions.
- Therefore the candidate-agent lifecycle requires schema v6. Do not extend the schema-v5 state enum in place, add an unrecognized identity field, or silently reinterpret old records. Define an explicit fail-closed policy for schema-v5 journals before implementing v6 recovery.
- Added scripts/candidate_scope.py with candidate_scope_unit(run_id, run_token). It validates the existing run-ID grammar and exact 64-character lowercase hex token, derives agent-candidate-{run_id}-{run_token}.scope, and enforces the systemd unit-name length/grammar boundary.
- Added tests/test_candidate_scope.py covering deterministic identity, token/run-ID separation, allowed run-ID characters, maximum length, and malformed IDs/tokens.
- Added both new paths to push and pull_request filters in linux-sandbox-probe.yml so the focused helper and complete repository suite run in CI.
- The helper is deliberately pure: it does not create, inspect, stop, or claim ownership of a systemd unit. Candidate process containment, observer/quiescer, adapter launch, schema-v6 journal states, and recovery integration remain unfinished.

### Schema-v6 candidate journal implementation checkpoint — 2026-12-05

- Implemented strict schema-v6 journal validation in scripts/ext4_workspace_helper.py while retaining the original schema-v5 validator unchanged. V6 reuses the full v5 validator through a compatibility projection for all pre-existing identity and mount invariants.
- V6 adds one exact identity key, candidate: null until launch intent, then a write-once object containing deterministic scope_unit, argv_sha256, adapter_id, and launch_intent_revision. Scope identity validation reuses scripts/candidate_scope.py rather than duplicating the naming algorithm.
- Added candidate_launch_intent -> candidate_started -> candidate_stop_intent -> candidate_stopped states. Candidate identity is required in these states and retained afterward.
- Added watchdog_candidate_stop_intent -> watchdog_candidate_stopped. If candidate identity exists, watchdog_expiry_intent cannot proceed directly to watchdog_unmount_intent; the transition is rejected unless candidate quiescence is separately recorded. Runs without candidate identity retain the direct watchdog path.
- Added schema-v6 compatibility tests for normal launch/stop, invalid identity, v5 strictness/no implicit promotion, watchdog quiescence, and the watchdog-without-candidate path. Added a race edge allowing watchdog expiry to preempt lease_stop_intent; the candidate scope is rechecked even if normal shutdown had already recorded candidate_stopped.
- CI on baseline implementation HEAD c82b7f693403df39d63ab10195a6d05aaa40a5fd completed SUCCESS for Validate standard, Linux PR probe, and Linux push probe. The race-edge change and this checkpoint update were verified by full CI on exact HEAD c70f5751262b67574e61f1d56b5b0e684e420f28: Validate standard run 47543179470, Linux PR probe 47543179461, and Linux push probe 47543173280 all completed SUCCESS. The Linux PR suite reported 257 repository unit tests (6 skipped), 26 sandbox tests, 58 ext4 tests, and 14 systemd lease tests; privileged loop/ext4/systemd/watchdog probes passed.
- Still not implemented: candidate systemd observer/quiescer, controller-owned agent launcher, watchdog/recovery actor wiring, crash-injection matrix, and live integration proving external agent descendants remain in the exact scope. Workspace quota remains disabled.



### Recovery identity gap and schema-v8 design checkpoint — 2026-12-06

A fresh review of the schema-v7 validator, workspace open helpers, and recovery contract found a missing durable identity needed before recovery can be implemented safely:

- The journal records `workspace.path`, `parent_device`, and `parent_inode`, but does not record the device/inode of the underlying mountpoint directory itself.
- `_open_workspace_target()` currently proves that the path resolves without symlinks to a root-controlled directory beneath the recorded parent. It cannot prove that this is the same directory that existed before the first mount.
- Once the ext4 mount is removed, an attacker or unrelated privileged process could replace the underlying mountpoint directory while preserving the same path and parent. The existing journal has no value against which to compare the replacement.
- The recovery contract explicitly requires the original workspace parent/mountpoint identity to be reopened and matched before remount. Therefore schema v7 cannot safely authorize `recovery_inspected` or `recovery_mount_intent` on its own.

**Decision:** introduce schema v8 rather than adding optional fields to v7 or reinterpreting existing records.

1. Schema v8 adds immutable `workspace.target_device` and `workspace.target_inode`, captured by opening the unmounted mountpoint with descriptor-relative `O_NOFOLLOW` before the first mount.
2. Keep schema-v5, schema-v6, and schema-v7 validators strict and unchanged. Preserve v5/v6 transition graphs and v7 watchdog expiry/post-exit reconciliation through `recovery_required`, but reject v7 transitions into recovery inspection/remount because those require the missing target identity. No in-place migration and no inferred target identity for older journals.
3. Schema-v8 validation requires nonnegative integer target device/inode values and preserves them unchanged through every lifecycle transition.
4. Recovery must reopen the workspace parent and target without following symlinks after the old mount is proven absent, then compare both parent and target device/inode with the journal before any remount.
5. The initial mount path must capture the underlying target identity before attaching ext4. The recovery mount path must revalidate it immediately before the fd-pinned mount. A mismatch or unavailable observation blocks recovery and preserves the image.
6. Update all schema-version gates and consumers (watchdog actor, systemd lease helpers, candidate-scope helpers, recovery actors, fixtures, tests, and docs) as one compatibility change. Existing v7 watchdog journals remain readable for their already-supported watchdog cleanup/reconciliation path but are not eligible for automatic workspace recovery.

**Current status:** design decision only; no schema-v8 code or migration has been implemented. Workspace quota remains disabled. The next implementation step is tests-first schema-v8 validation and target-identity capture, followed by a full consumer/compatibility audit before recovery actor work resumes.


### Schema-v8 implementation checkpoint — 2026-12-06

**Verified HEAD at implementation checkpoint:** `7986f4f9f2ad5c98452e9cde7ed6dbfb330190d7`. On this exact HEAD, Linux sandbox probe run #47630596206 and Validate standard run #47630596201 completed SUCCESS; Validate standard ran 374 unit tests. Subsequent commits in this branch update only the checkpoint documentation and are being revalidated separately.

Implemented:

- Strict schema-v8 journal validator. It requires exact workspace keys including nonnegative integer `target_device` and `target_inode`, and validates the rest of the journal through the strict schema-v7 projection. v5/v6/v7 validators remain unchanged.
- `capture_workspace_identity()` and `verify_workspace_identity()`: descriptor-relative no-follow opens, parent and target device/inode comparisons, root-owned/non-writable target checks when privileged, and mountinfo checks that the target is unmounted before and after capture/verification.
- `_open_workspace_target()` compares the recorded target device/inode whenever the v8 identity fields are present, so the first mount and later recovery mount cannot silently use a replacement directory.
- `verify_image_identity()` now also checks the recorded backing-image parent device/inode when present; a test preserves the image inode while replacing its parent and verifies fail-closed rejection.
- v8 lifecycle gates are accepted by systemd lease, watchdog expiry/reconciliation, and candidate-scope helpers. Schema v7 can still reach `recovery_required`, but transitions into recovery inspection/remount states and recovery mount operations are rejected unless schema v8.
- Regression tests cover schema-v8 exact identity requirements, write-once behavior across transitions, symlink rejection, mountpoint replacement, image-parent replacement, and v7 recovery refusal. The watchdog recovery branch test now runs through schema v8.

Not yet implemented or claimed complete:

- A production journal constructor/runner path that captures and persists the schema-v8 workspace identity before first mount.
- Read-only recovery inspection actor and conflict-free ownership registry/lock across runs.
- Recovery mount generation, freeze/snapshot/restore orchestration, generic runner prepare/finalize integration, and crash-injection matrix.
- Live end-to-end recovery integration. Workspace quota remains disabled.

**Next step:** implement the read-only schema-v8 recovery inspection actor only after defining the shared ownership lock and exact journal-inventory policy. It must not mount, allocate a new loop device, or mutate workspace data. The eventual remount actor must re-run the full inspection under the shared ownership lock immediately before the fd-pinned mount.


### Cross-run workspace ownership reservation checkpoint — 2026-12-06

**Implementation HEAD:** `c24077fe469cd5fcc2abc5b4a60cad6502ae8378`. Validate standard run #47631805301 and Linux sandbox probe run #47631805312 both completed SUCCESS on this exact HEAD. Validate standard ran 378 repository unit tests; documentation validation passed (24 required files/sections/links). The Linux privileged sandbox probe completed SUCCESS.

Implemented:

- Added a stable state-directory-wide `.workspace-ownership.lock`, opened without following symlinks and validated as a private singly-linked regular file (root-owned when privileged).
- Added `workspace_ownership_lock()` and `workspace_owners_at()`. Inventory reads every journal descriptor-relatively and through existing strict schema validation. Invalid journal names, unreadable/corrupt journals, and unsupported/invalid records fail closed.
- Added `assert_workspace_unowned()`, rejecting collisions across both workspace and backing-image paths, including cross-category collisions.
- Initial `write_journal()` now takes the global ownership lock, inventories and reserves paths, then acquires the per-run lifecycle lock and writes the initial journal. Lock order is fixed: global ownership lock before per-run lock.
- Non-`complete` journals retain both reservations, including `blocked` records. Only the durable `complete` terminal state releases a reservation. The workspace/image path identity is immutable after initial journal creation.
- Added four tests covering active inventory, workspace/image collision rejection, exclusive nonblocking lock behavior, and fail-closed handling of corrupt journals.
- Updated the recovery contract to require the recovery inspection actor to hold the global ownership lock throughout inventory and observation, then acquire the per-run lock in the defined order. The lock does not replace mountinfo, loop, systemd, cgroup, or pinned-inode checks.

Not yet implemented:

- Read-only schema-v8 recovery inspection actor that performs the required live observations under this lock.
- Production runner wiring to capture schema-v8 target identity before first mount.
- Recovery mount generation, freeze/snapshot/restore orchestration, generic runner prepare/finalize integration, and crash-injection matrix.
- Live end-to-end recovery. Workspace quota remains disabled.

**Next step:** implement a read-only recovery inspection actor using the ownership lock and per-run lock, with no mount, loop allocation, or workspace mutation. Define and test exact observations for watchdog timer/service quiescence, candidate scope quiescence, old mount absence, workspace/image/parent/loop identity, and conflicting owners. A separate remount actor must re-inspect under the same lock immediately before fd-pinned mount.


### Read-only schema-v8 recovery inspection checkpoint — 2026-12-06

**Verified code HEAD:** `2288e9425f3cb4a099875348d11f48cb048ad993`. On this exact HEAD, Validate standard run #47633324448 and Linux sandbox probe run #47633324479 completed SUCCESS. The repository unit suite ran 382 tests successfully; documentation validation passed (24 required files/sections/links); Windows finalization-lock checks and the full Ubuntu 24.04 privileged sandbox probe passed.

Implemented:

- `scripts/recovery_inspection.py::inspect_recovery_workspace()` accepts only schema-v8 journals at `recovery_required` or retryable `recovery_inspection_intent`.
- Acquires the global ownership lock before the per-run lifecycle lock and holds both across inventory, observations, and durable inspection transition.
- Verifies pinned workspace parent/target identity, backing-image parent/file identity, exact pre-existing loop device identity, absence of the previous mount in the recorded namespace, exact watchdog timer/service quiescence, and empty candidate scope where applicable.
- Rechecks global journal ownership and fails closed on malformed inventory or path/identity conflicts.
- Performs no mount, unmount, loop allocation/configuration/detach, systemd mutation, candidate termination, workspace write, snapshot, or restore. On success it only advances the journal to `recovery_inspected`; result explicitly states `remount_authorized=false`.
- A failed observation leaves the journal in `recovery_inspection_intent`, a non-success retryable state. The eventual remount actor must repeat every live observation under the same lock order immediately before the fd-pinned mount.
- Added three recovery inspection tests and a hardlink-alias ownership regression test. Total repository unit tests: 382 passed.

Not yet implemented:

- Production runner wiring that captures and persists schema-v8 workspace identity before first mount.
- Recovery remount actor and live remount integration.
- Freeze/snapshot/restore orchestration and generic runner prepare/finalize integration.
- Full crash-injection matrix across all durable/kernel boundaries.
- Live end-to-end recovery. Workspace quota remains disabled.

**Next step:** design and implement the remount actor as a separate, tightly bounded operation. It must reacquire ownership lock then per-run lock, require `recovery_inspected`, repeat all live checks (not trust prior inspection output), persist `recovery_mount_intent`, mount only the recorded loop device using the fd-pinned target, verify the fresh mount generation, and durably record `recovery_mounted`. Any uncertainty must block without allocating or detaching devices.


### Schema-v8 recovery remount actor checkpoint — 2026-12-06

**Verified code HEAD:** `17e757e18a54e2f54e85310ce7f89b924ea0f0fb`. On this exact HEAD, Validate standard run #47633917273 and Linux sandbox probe run #47633917280 completed SUCCESS. The repository unit suite ran 386 tests successfully; documentation validation, Windows finalization-lock checks, and the full Ubuntu 24.04 privileged sandbox probe passed.

Implemented:

- `scripts/recovery_remount.py::remount_recovery_workspace()` accepts only `recovery_inspected` or retryable `recovery_mount_intent`.
- Acquires the global ownership lock before the per-run lifecycle lock and repeats all live prerequisite observations; it does not trust a previous inspection result.
- Revalidates workspace target/parent, image/parent, exact loop attachment, previous mount absence, watchdog pair quiescence, candidate scope emptiness, and cross-run ownership.
- Opens and pins the schema-v8 target directory and compares its device/inode to the immutable journal identity.
- Persists `recovery_mount_intent`, mounts only the recorded loop path through the existing fd-pinned `fsopen/fsconfig/fsmount/move_mount` implementation, observes the exact new mount, rechecks loop identity, and records the next append-only mount generation through the held LifecycleSession.
- Failure after the kernel mount side effect never triggers rollback or a second mount. It leaves the durable intent and requires a later fresh observation/reconciliation. Descriptors are closed on every exit path.
- Added four tests: successful generation-two recording; conflict rejection before opening the loop device; candidate-scope rejection; and post-mount observation failure with no rollback.
- Total repository unit tests: 386 passed.

Important limitation: the recovery remount actor has unit coverage, but **has not yet been exercised by a privileged live end-to-end recovery-remount integration test**. Existing Linux live probes validate lower-level ext4 mount, loop, systemd, and watchdog primitives separately. Do not describe that as live recovery validation.

Not yet implemented:

- Production runner wiring that captures and persists schema-v8 workspace identity before first mount.
- Privileged live end-to-end recovery inspection/remount integration and crash-injection at remount/journal boundaries.
- Freeze/snapshot/restore orchestration and generic runner prepare/finalize integration.
- Full crash-injection matrix across all durable/kernel boundaries. Workspace quota remains disabled.

**Next step:** trace the existing generic runner prepare path and its ext4 workspace creation/mount call sites, then wire `capture_workspace_identity()` into the production schema-v8 journal constructor before the first mount. Keep the existing runner contract stable, preserve strict v5/v6/v7 compatibility, and add tests proving no schema-v8 mount can start without the persisted target identity. After that, add the privileged live recovery-remount probe; do not enable workspace quota yet.


### Schema-v8 initial journal constructor checkpoint — 2026-12-06

**Verified code HEAD:** `1c33a9cea2bb66b63fe87d8e58304799e1a67632`; the subsequent `PROJECT_STATUS.md`-only commit `d8ac8c6b28e2f0b533c562767e809d260bc5f62c` was also covered by successful CI. On d8ac8c6b, Validate standard run #47634520111 and Linux sandbox probe run #47634520233 completed SUCCESS. The repository unit suite ran 391 tests successfully; documentation validation, Windows finalization-lock checks, and the full Ubuntu 24.04 privileged sandbox probe passed.

Implemented:

- `create_initial_workspace_journal()` captures the underlying unmounted workspace target and parent identity before any image, loop, filesystem, or mount creation.
- It pins and records the backing-image parent identity, rejects an existing image destination and workspace/image path nesting, generates or validates the exact run token, persists a strict schema-v8 `image_create_intent` record through the ownership reservation path, and reads it back to verify exact durable contents.
- It creates no image, loop device, filesystem, mount, lease, or candidate process.
- Five tests cover exact identity persistence, pre-existing image rejection, failed capture, path nesting, and invalid bounds/token. Total repository unit tests: 391 passed.

Architecture finding from the runner-path audit:

- `scripts/agent_benchmark_generic.py prepare/finalize` is the baseline/final acceptance harness. Its existing execution scopes are not the external agent's scope and it has no ext4 lifecycle call sites.
- The candidate-agent contract explicitly keeps the external agent process separate from the generic runner's baseline/final acceptance-test scopes.
- Therefore, do not wire ext4 lifecycle mutations directly into `agent_benchmark_generic.prepare/finalize`. That would conflate trust domains and alter the established generic runner contract.
- The schema-v8 constructor is currently a tested primitive, not a production runner integration. A dedicated controller-owned workspace lifecycle orchestrator is still required.

Not yet implemented:

- Dedicated workspace lifecycle orchestrator that owns schema-v8 prepare, image creation/format, loop attach, first mount, lease arm, and safe failure reconciliation.
- External candidate agent process launcher and vendor adapter; provider credential, tool execution, and network gates remain unresolved and must stay separate.
- Privileged live end-to-end recovery inspection/remount integration and crash injection at remount/journal boundaries.
- Freeze/snapshot/restore orchestration and generic runner prepare/finalize integration. Workspace quota remains disabled.

**Next step:** design the dedicated controller-owned workspace lifecycle orchestrator, separate from `agent_benchmark_generic.py`. First implement only the prepare path through schema-v8 journal creation, bounded image creation/format, exact loop attach, fd-pinned mount, and lease arm. Keep each side effect intent-first and independently verified; on ambiguous state preserve the image/journal and block. Do not start an external agent or enable quota in this stage.


### Intent-first image allocation/formatting checkpoint — 2026-12-06

**Verified code HEAD:** `49398b8b55ac59b32ee56956d41ec54bf0095034`. On this exact HEAD, Validate standard run #47635222698 and Linux sandbox probe run #47635222650 completed SUCCESS. The repository unit suite ran 396 tests successfully; documentation validation, Windows finalization-lock checks, and the full Ubuntu 24.04 privileged sandbox probe passed.

Implemented:

- Added `create_sparse_image()`: creates an exclusive bounded sparse image without formatting, verifies the created regular-file inode, and fsyncs both file and parent directory.
- Added `format_image()`: formats only the exact expected image inode through a no-follow fd and `/proc/self/fd/<fd>`, checks the recorded parent identity and path stability, and fsyncs image and parent.
- Formatting failure intentionally preserves the image; the durable `filesystem_format_intent` remains the reconciliation boundary. It does not silently delete a partially formatted image.
- Existing `create_image()` remains as a combined compatibility helper for older tests/probes. The new controller must use the split primitives to align each side effect with its own durable intent.
- Added five tests for sparse allocation, exact pinned-inode mkfs invocation, preserved image on format failure, parent identity mismatch, and existing destination refusal. Total repository unit tests: 396 passed.

Not yet implemented:

- Dedicated workspace lifecycle orchestrator.
- Production orchestration of image create/format, loop attach, first fd-pinned mount, and watchdog lease arm.
- Reconciliation actor for interrupted initial prepare stages.
- Privileged live end-to-end recovery-remount integration, freeze/snapshot/restore orchestration, and full crash-injection matrix. Workspace quota remains disabled.

**Next step:** implement the dedicated controller-owned prepare orchestrator. It must compose the existing constructor, split image primitives, loop attach, journal transitions, `mount_image_and_record()`, and `arm_systemd_lease()` with the correct intent-first ordering. Keep the global ownership lock across the full preparation, but do not nest a second per-run lock around helpers that acquire their own `LifecycleSession`. The orchestrator must not launch an external agent; it returns only after exact lease verification. Any ambiguous post-side-effect failure preserves the journal/image/mount and returns blocked for reconciliation.



### Recovery freeze and verified snapshot actor — design checkpoint (2026-12-06)

**Verified starting point:** PR #13 code HEAD `70f7abfed9dae45fb213b0f164c87434d5191190`. On this exact HEAD, Linux sandbox probe run #47639352460 and Validate standard run #47639352471 completed SUCCESS. The privileged Linux job passed the production preparation-controller live test; Validate standard passed repository tests, documentation validation, consumer-project tests, and Windows finalization-lock checks.

**Existing reusable pieces:**
- Schema-v8 already defines `recovery_mounted → recovery_freeze_intent → recovery_frozen → recovery_snapshot_copying → recovery_snapshot_verified → unmount_intent`.
- `workspace_snapshot.py` already provides descriptor-relative inventory, durable snapshot copying, and content verification for regular files, directories, and symlinks. It rejects hard links, special files, mount crossings, and path races.
- The journal already has a write-once `identity.snapshot` record containing the canonical snapshot path and device/inode.
- The recovery inspection and remount actors already use the global ownership lock before the per-run lifecycle lock.

**Next implementation scope:** add a separate schema-v8 recovery freeze/snapshot actor. Do not modify the generic benchmark runner, start candidate processes, detach the loop device, publish the restored workspace, or enable quotas in this stage.

**Required actor contract:**
1. Accept only schema-v8 journals at `recovery_mounted` or explicitly retryable `recovery_freeze_intent`, `recovery_frozen`, and `recovery_snapshot_copying` boundaries. Acquire the global ownership lock, then the per-run lifecycle lock, and retain both across all observations and side effects.
2. Revalidate cross-run ownership, workspace parent/target identity, backing-image parent/file identity, exact recorded loop binding, latest mount generation and namespace, watchdog timer/service quiescence, and candidate-scope emptiness. Never trust the prior inspection/remount result as current proof.
3. Open and pin the exact current ext4 mount root; verify mount ID, target, filesystem type, loop source and namespace immediately before the write barrier. Call `syncfs` on that descriptor, persist `recovery_freeze_intent`, then use the Linux filesystem-freeze ioctl. Do not shell out to an unqualified `fsfreeze` path.
4. Persist a source manifest in the protected state directory using an atomic, no-follow, fsynced sidecar whose name is deterministically bound to the run ID. The sidecar must be durable before snapshot copying starts. The snapshot destination must be a unique, absent sibling outside the mounted workspace and must not collide with another active journal reservation.
5. Persist `recovery_snapshot_copying` before creating the snapshot. Create the snapshot using the existing verified snapshot primitive, compare its full inventory to the durable source manifest, and independently verify the snapshot directory device/inode. Persist the existing write-once `identity.snapshot` and advance only after all content and durability checks pass.
6. Release the filesystem freeze on every normal and handled-error path. On retry after interruption, re-open and revalidate the exact mount, attempt a safe thaw of that same filesystem, and distinguish an already-thawed filesystem from an unknown ioctl/identity error. Never assume a process crash or reboot left the filesystem frozen or thawed.
7. A partial or conflicting snapshot must not be overwritten or recursively deleted. Preserve it and fail closed for explicit reconciliation. If a complete snapshot exists after interruption, verify it against the durable manifest before recording success. A successful `recovery_snapshot_verified` state must mean the snapshot is durable and the filesystem write barrier has been released.
8. Keep the loop attached and the current mount recorded after this actor returns. Exact-generation unmount, loop detach, atomic workspace displacement/publication, restored-tree verification, and terminal completion are later separate actors.

**Tests-first acceptance criteria:**
- Unit tests prove lock order/retention, schema and state gating, every identity revalidation, exact mount-generation binding, intent-before-ioctl ordering, manifest durability-before-copy, snapshot identity persistence, and no overwrite/delete on partial destination.
- Inject failure/crash after each boundary: sync, freeze intent, successful freeze, manifest publication, snapshot intent, destination creation, partial copy, completed copy, snapshot verification, thaw, and final journal transition. Retry may advance only when fresh live observations and durable manifest/snapshot identity prove one unambiguous state.
- Negative tests cover wrong mount ID/namespace/source, replaced workspace or image parent, loop reuse, active/pending watchdog, populated candidate descendants, cross-run snapshot collision, symlink/hardlink/special-file/mount-crossing content, corrupt manifest, changed snapshot, and failed/ambiguous thaw.
- A privileged Ubuntu 24.04 live test must exercise the production actor with real ext4 freeze/thaw and loop mount. Unit tests or the existing preparation-controller live test do not substitute for this recovery actor test.

**Known design boundary:** schema v8 permits only the existing snapshot identity fields (`path`, `device`, `inode`). The source manifest therefore belongs in a protected, deterministic state-directory sidecar; do not silently add journal keys or reinterpret schema v8. If implementation requires a journal-shape change, introduce an explicit new schema version and audit every consumer before proceeding.

**Still outside this implementation checkpoint:** displaced-directory/manifest/image cleanup, generic runner prepare/finalize integration, the complete crash-injection matrix across all lifecycle actors, production rollout, and workspace quota enablement.


### Recovery atomic workspace restore/publication actor — implementation checkpoint (2026-12-06)

**Verified code HEAD:** `4ac073da6d53a1d8cb9a7ac4ef7c2c6c0eaa689a`. On this exact HEAD, Validate standard run #47648061257 and Linux sandbox probe #47648061288 completed SUCCESS. Validate standard ran 442 tests with 10 expected skips; Windows finalization locking, documentation validation, and all privileged Linux probes passed.

**Implementation:** separate schema-v8 actor `scripts/recovery_restore_publish.py::restore_and_publish_recovery_workspace()`. It accepts only `loop_detached`, `restore_displace_intent`, `workspace_displaced`, `restore_publish_intent`, and idempotent `workspace_restored` states. It acquires the global workspace ownership lock before the per-run lifecycle lock and retains both across all checks and filesystem operations.

Before mutation, the actor revalidates the exact schema-v8 journal, immutable workspace parent and original target device/inode, latest append-only mount generation and namespace absence, image identity, detached journal-bound loop, stopped watchdog timer/service with no pending jobs, candidate-scope emptiness, durable source manifest, and snapshot content/device/inode.

The two publication operations are separately intent-first and no-replace:
1. Persist `restore_displace_intent` together with the write-once original mountpoint identity, then move the empty original mountpoint to the deterministic run-bound sibling path using `renameat2(RENAME_NOREPLACE)`; fsync the parent and persist `workspace_displaced`.
2. Persist `restore_publish_intent`, move the verified snapshot sibling to the workspace path with no-replace semantics, fsync the parent, verify the published directory retains the snapshot device/inode and full manifest contents, then persist `workspace_restored`.

Retry reconciliation distinguishes pre-rename and post-rename path arrangements by the durable intent and pinned inode. It never adopts a displaced directory without a durable intent, overwrites an existing destination, or recursively deletes ambiguous paths. The original empty mountpoint remains preserved at its displaced path; the backing image and source manifest are also retained. Re-entering `workspace_restored` performs read-only verification and does not advance the journal revision.

**Tests and live validation:**
- `tests/test_recovery_restore_publish.py`: 13 tests cover normal publication, both rename-before-journal crash windows, parent-fsync failures and retry, foreign/colliding paths, nonempty mountpoint, snapshot identity mismatch, mount presence, active watchdog, populated candidate scope, and idempotent terminal verification.
- `tests/test_recovery_restore_publish_process_crash.py`: 2 POSIX subprocess tests use real durable schema-v8 journals and abrupt `os._exit` after the first and second rename. The parent process reopens the journal and proves the actor reconciles each interrupted boundary without fake sessions.
- `tests/test_ext4_workspace_helper.py`: validates write-once displaced identity recording at the durable intent while retaining compatibility with the older `workspace_displaced` recording stage.
- `tests/test_ext4_workspace_controller_live.py`: Ubuntu 24.04 privileged live path now invokes the production actor after real ext4 freeze/snapshot/thaw and exact unmount/loop detach. It verifies the restored marker, empty displaced mountpoint, absent snapshot path, and preserved backing image.
- Exact CI runs: Validate standard #47648061257 — SUCCESS (442 tests, 10 skipped); Linux sandbox probe #47648061288 — SUCCESS, including the production ext4 recovery publication live test and remaining privileged probes.

**Boundary:** this proves the restore/publication actor and its current integration test, not the complete recovery lifecycle's crash matrix or production readiness. Cleanup of the displaced directory, manifest sidecar, and backing image is deliberately not performed here and requires a separate fail-closed cleanup actor. Generic runner prepare/finalize integration remains separate. Workspace quotas remain disabled; do not merge PR #13 or enable quotas without explicit authorization.


### Recovery unmount/detach process-crash coverage — implementation checkpoint (2026-12-06)

**Verified code HEAD:** `43f6d3cfa2ced625ccf54bb31bb706157b0f937f`. Validate standard #47649519426 and Linux sandbox probe #47649519352 both completed SUCCESS. Validate standard ran 444 tests with 10 expected skips.

**Added:** `tests/test_recovery_unmount_detach_process_crash.py` contains two POSIX subprocess tests built around real schema-v8 journals and the production unmount/detach actor:
- Abrupt child-process exit after the unmount side-effect marker is fsynced but before the journal advances. The parent reopens the durable `unmount_intent`, retries, and verifies progression to `loop_detached`.
- Abrupt child-process exit after the loop-detach side-effect marker is fsynced but before the final journal transition. The parent retries from `loop_detach_intent`, proves the detached state, and asserts that neither loop opening nor detach is repeated.

**Evidence boundary:** these tests exercise real process death, durable journal I/O, actor locks, and retry reconciliation. The unmount and loop-detach kernel effects are represented by injected callbacks plus fsync'd markers; they are not claimed as real kernel crash tests. The privileged Linux workflow separately passed the existing live ext4/loop/systemd recovery integration path.

**Remaining matrix:** freeze/snapshot process-death windows (including frozen filesystem recovery, manifest publication, partial snapshot, thaw and terminal journal transition) and any other uncovered lifecycle side-effect/journal boundaries remain open. Do not start cleanup actor or generic runner integration until the required crash matrix is sufficiently complete and its CI passes. Workspace quotas remain disabled; PR #13 remains Draft and unmerged.


### Recovery artifact cleanup actor — implementation checkpoint (2026-12-06)

**Verified code HEAD:** `7955b7e9af4fd9bbd20e7579cdcb14e921339e9a`. Validate standard #47653405315 and Linux sandbox probe #47653405308 both completed SUCCESS. Validate standard ran 470 tests with 10 expected skips; Windows finalization locking and documentation/consumer-project checks passed. The privileged Linux workflow passed the full production ext4 recovery path including the new cleanup actor.

**Implementation:** separate schema-v8 actor `scripts/recovery_cleanup.py::cleanup_recovery_artifacts()`. Schema v8 was not changed; its existing `workspace_restored → cleanup_intent → complete` transitions are used. The actor acquires the global ownership lock before the per-run lifecycle lock and retains both while it revalidates all resources and removes artifacts.

**Preconditions re-proved by the actor:** cross-run ownership; restored workspace identity and content against the durable manifest; exact latest mount generation absent in its recorded namespace; null current mount; journal-bound loop detached; exact watchdog pair stopped with no pending jobs; candidate scope inactive/dead/unpopulated if present; unchanged workspace/image parent identities; exact displaced directory, image, and manifest identities.

**Intent-first cleanup order:**
1. Persist and read back `cleanup_intent`.
2. Remove only the exact empty displaced directory and fsync its parent.
3. Unlink only the exact backing image regular file and fsync its parent.
4. Unlink the protected source manifest last and fsync the state directory.
5. Verify the restored workspace identity and absence of all three artifacts, then persist `complete`.

The manifest is retained until the displaced directory and backing image are gone, so retries after either earlier deletion can still verify restored contents. Missing artifacts are accepted only in the exact ordered state allowed by durable `cleanup_intent`; foreign paths, symlinks, inode mismatch, corrupt manifest, changed workspace, active resources, or ambiguous state fail closed. No recursive deletion is used; journal and lock files are retained.

**Tests:**
- `tests/test_recovery_cleanup.py`: 9 unit/failure-path tests.
- `tests/test_recovery_cleanup_process_crash.py`: 4 real POSIX process-death tests using durable schema-v8 journal/locks and real rmdir/unlink effects.
- `tests/test_ext4_workspace_controller_live.py`: privileged real ext4/loop/systemd recovery test now also invokes cleanup and confirms the restored marker survives while the three temporary artifacts are removed.

**Remaining work:** the broader lifecycle crash/race matrix remains open (initial prepare, service-exit/reconciliation, loop reuse, mount-generation replacement, disk-full/inode exhaustion, corruption, concurrent actors). Generic runner/controller orchestration, candidate launcher/security gates, production rollout, and workspace quota enablement remain separate and unapproved.


### Initial ext4 preparation process-crash matrix — implementation checkpoint (2026-12-06)

**Verified code HEAD:** `b24b52495301cff0055c308b4e66ca54aa5bb059`. Validate standard #47654255880 and Linux sandbox probe #47654255789 both completed SUCCESS. Validate standard ran 471 tests with 10 expected skips; Windows finalization locking, documentation validation, and consumer-project checks passed. Privileged Linux probes, including the production ext4 recovery/cleanup live path, passed.

**Added:** `tests/test_ext4_workspace_controller_process_crash.py` covers 14 process-death boundaries across initial preparation. A forked child runs `prepare_ext4_workspace()` against a real schema-v8 journal and actual lifecycle locks, then terminates with `os._exit`. The parent reopens and validates the durable journal and checks whether each injected side effect had occurred.

Covered points include sparse-image creation before identity journaling; image-created transition; format intent/effect/completion; loop-attach intent/effect/completion; mount intent/effect/completion; and lease-arm intent/systemd-pair effect/completion.

**Evidence boundary:** the sparse image and journal/lock/process-death behavior are real. Format, loop attach, mount and systemd unit creation are injected callbacks. The privileged Linux live test separately validates the normal production path using real ext4/loop/systemd. This matrix validates durable boundary preservation, not automated retry or recovery.

**Open recovery gap:** no prepare reconciler exists yet. The especially ambiguous `image_create_intent` crash window can leave an image file whose inode was not yet recorded in the journal. It must not be adopted or removed by path name alone. Loop attach, mount and systemd creation have analogous side-effect/journal windows and require independent exact identity observations before any retry. The next implementation should design this reconciliation contract first, with fail-closed handling for ambiguity.

**Still open:** service-exit/reconciliation, loop reuse, mount-generation replacement, disk-full/inode exhaustion, corruption, concurrent actors, controller/agent orchestration, production rollout and workspace quota enablement.

### Read-only inspection for unjournaled initial ext4 images — checkpoint (2026-12-06)

**Verified starting HEAD:** `c138f1308124f8ed7ffbb922a696b73cc0be7b07`. Validate standard #47678586293 and Linux sandbox probe #47678586154 both completed SUCCESS. The live Linux workflow completed the production ext4 controller, watchdog, loop/mount, and systemd probes; its separate full-repository-unit-test step was skipped. The standard workflow completed compile, documentation, benchmark/consumer, and Windows finalization checks.

**Implemented:** `scripts/initial_image_orphan_inspection.py::inspect_unrecorded_initial_image()` and `tests/test_initial_image_orphan_inspection.py`. The read-only actor holds global ownership then per-run lifecycle locks, validates the schema-v8 intent and pinned parent/workspace identities, and classifies an absent image as retryable or a present unjournaled object as requiring operator review. It reports metadata without following symlinks, traversing directories, adopting, deleting, formatting, or modifying the journal. Six focused tests cover absence, regular files, symlinks, directories, parent replacement, and path/limit mismatch.

**Important integration finding:** the production controller already refuses to retry when an unjournaled image exists (`resume_initial_image_creation()` fails closed), and the new inspector is currently a separate diagnostic actor. It is not yet called or surfaced by the controller. Do not weaken the existing refusal or silently auto-adopt the artifact.

**Next step:** add an explicit operator-facing diagnostic/report path that invokes the read-only inspector only for the matching `image_create_intent` failure, and test that the controller surfaces the classification while preserving the original exception/fail-closed outcome and leaving both journal and artifact unchanged. Then rerun the focused tests and full CI on the new HEAD. The loop-attachment recovery actor already exists and is integrated into the controller; do not reimplement it. Workspace quotas remain disabled; PR #13 remains Draft and unmerged.


### Controller orphan-image diagnostics — completed checkpoint (2026-12-06)

**Verified code HEAD before documentation update:** `40edfcbcc8ca5964bec637e94bcfbd483d6c4bb6`. Both CI workflows passed on that exact HEAD: Validate standard #47690084882 and Linux sandbox probe #47690084872. Validate standard executed the complete repository unittest suite (**508 tests passed**); the two controller integration regressions and six inspector tests are confirmed in the job log. Windows finalization-lock checks passed. The Linux probe's standalone full-suite step is intentionally skipped for pull-request events and enabled only for manual dispatch; all Linux live probes completed successfully.

**Completed implementation:** controller resume from `image_create_intent` now surfaces the separate read-only inspector's report on the original fail-closed resume exception. A diagnostic exception cannot replace the original failure. The controller does not retry or mutate the artifact/journal. Tests prove report propagation, single resume attempt, unchanged journal/image identity, and preservation of the original error when inspection fails.

**Next stage:** select the next uncovered crash/recovery boundary from the current implementation and tests. Do not revisit the completed loop-attachment recovery actor or this diagnostic integration without a newly identified defect. Keep workspace quotas disabled; do not merge PR #13 or modify `main` without explicit authorization.


### Initial mount-intent recovery — design gate (2026-12-06)

The next implementation is gated on a durable pre-mount namespace witness. Current schema-v8 `mount_intent` has no mount-namespace identity until `mounted` is recorded, so recovery cannot treat an absent mount in the new process's namespace as proof that the original mount did not occur. Do not retry or adopt this state automatically.

Implementation sequence:
1. Design and test a versioned, exact-key durable namespace-intent record bound to run ID/token, journal revision, workspace/image/loop identities. Persist and fsync it before the mount syscall while holding the existing lock order (ownership lock, then per-run lock).
2. Recover only in the exact recorded namespace. Revalidate workspace parent/target, image, unique loop attachment, and exact target mountinfo. One exact mount may be journaled; a vacant target may be retried only after the same namespace is proven. Ambiguous/mismatched evidence stays fail-closed.
3. Preserve compatibility: legacy schema-v8 `mount_intent` without the witness remains operator-review-only. Do not silently reinterpret old records.
4. Add process-crash tests before/after witness persistence, mount-intent persistence, mount syscall, mount observation, and journal generation write.
5. Only after verified `mounted`, wire the existing systemd lease arm/reconcile/inspect operations into controller resume. Require exact active timer + inactive service + no pending jobs before reporting `lease_armed`.

This is a design gate only; no mount, journal, or lease recovery code was changed in this checkpoint. Workspace quotas remain disabled; PR #13 remains Draft and unmerged.


### Initial mount namespace witness — protocol decision (2026-12-06)

**Selected contract: schema-v8-compatible versioned sidecar; no schema-v9 migration.** The sidecar is a hidden deterministic state-directory file named .RUN_ID.mount-namespace-witness, not a .json journal, so the existing workspace-owner inventory remains unchanged. Its exact-key record binds protocol version, run ID/token, the exact next mount_intent revision, mount namespace device/inode, and workspace/image/loop identities.

**Durability and ordering:** under workspace-ownership lock then per-run lifecycle lock, create a private mode-0600 temporary regular file through the pinned state-directory fd, write and fsync it, publish the final name atomically without replacement, remove the temporary name, and fsync the directory. Reopen and validate it. Only then persist/read back the matching mount_intent journal transition; only after both records agree may the mount syscall occur. Existing witnesses are immutable and reusable only after complete exact-match validation. If a crash leaves a witness while the journal is still loop_attached, retry may complete the intent transition only in the same namespace and with unchanged bound identities. If a crash leaves mount_intent without a witness, recovery must not manufacture one: operator review only.

**Compatibility:** existing schema-v8 mount_intent records without the sidecar remain fail-closed. Recovery must prove the current thread is in the recorded namespace before inspecting mountinfo or retrying. A foreign namespace, missing/duplicate/mismatched mount record, replaced workspace/image/loop identity, or invalid sidecar stops recovery without mutation.

**Required downstream work:** retain the witness until the final mount generation is journaled and lifecycle cleanup can verify the sidecar against mount generation 1 (the initial mount performed in the witnessed namespace). Extend the cleanup actor to validate it and remove it last, with ordered retry and process-death tests for both present and already-removed states. This sidecar adds a durable artifact; cleanup support is part of the feature, not deferred housekeeping.

**Completed next slice:** sidecar serialization/publication/validation, process-crash boundary tests, and normal controller publication before `mount_intent` are implemented. The controller validates the witness against the exact run/token, next journal revision, and workspace/image/loop identities. A witness failure stops before `mount_intent`, mount, or lease creation.

**Next implementation:** build the dedicated exact-namespace `mount_intent` reconciler. It must distinguish an exact already-mounted instance from a vacant target, validate the original workspace parent/target identity, backing image and unique loop binding, journalize an exact existing mount or retry only in the witnessed namespace, and fail closed on every mismatch. Legacy schema-v8 intents without a witness remain operator-review-only. Add process-death tests at witness/journal/mount/observation/journalization boundaries. Only after verified `mounted` may controller resume reconcile the systemd lease. Extend cleanup to validate the witness against mount generation 1 and remove it last. Do not enable workspace quotas or merge PR #13.


### Normal finalization freeze/snapshot — completed checkpoint (2026-12-08)

**Verified code HEAD:** `524d1dcbfdafb38e2a77400a07960711da3abd57`. Validate standard run `48067152858` completed SUCCESS: **631 repository tests passed, 14 skipped**, including the three new normal-finalization freeze/snapshot tests. Linux sandbox probe run `48067152797` completed SUCCESS; all privileged/live probes passed, including the production ext4 workspace controller, watchdog cleanup and bounded tmpfs scope. The Linux workflow's standalone repository-unit-test step is intentionally skipped for pull-request events; the full suite ran in Validate standard.

**Implemented:** `scripts/recovery_freeze_snapshot.py::freeze_and_snapshot_recovery_workspace()` now accepts both the existing recovery path and normal schema-v8 states `lease_stopped`, `freeze_intent`, `frozen`, and `snapshot_copying`. The normal path requires exactly the immutable initial mount generation (generation 1), verifies exact workspace/image/loop/mount/lease identity, independently proves any candidate scope inactive and empty, and preserves the existing durable manifest and snapshot retry rules. It records `freeze_intent` before the write barrier, records `frozen` and `snapshot_copying` in order, verifies snapshot and source while frozen, thaws successfully, and only then records `snapshot_verified`. The recovery state graph and retry path remain intact.

**Tests:** `tests/test_recovery_freeze_snapshot.py` adds normal-path success/order, interrupted-copy retry without overwrite, and candidate-scope non-empty rejection. Existing recovery regressions remain green. An intermediate CI run found two changed diagnostic-message expectations; the original recovery diagnostics were restored, with no behavior change.

**Next step:** extend `scripts/recovery_unmount_detach.py` to consume normal `snapshot_verified` while preserving the recovery path. Validate generation 1, normal snapshot identity/manifest, exact namespace mount-absence verification, and exact loop detach/re-entry. Add focused and process-crash tests before proceeding to normal restore/publication and cleanup integration.

Workspace quotas remain disabled; PR #13 remains Draft and unmerged. `main` was not changed.


### Normal finalization exact unmount/detach — completed checkpoint (2026-12-08)

**Verified code HEAD:** `59734ea63b56b4ab7207aba3f43d78c24c3283c8`. Validate standard run `48069933462` completed SUCCESS on this HEAD, including compileall, documentation validation, full repository unit tests, benchmark baseline/reference, consumer-project acceptance/unit tests, and Windows fail-closed checks. Linux sandbox probe run `48069933748` completed SUCCESS on the same HEAD; privileged/live Bubblewrap, systemd, ext4 workspace controller, watchdog cleanup and bounded tmpfs probes passed. The Linux workflow's standalone repository-unit-test step is intentionally skipped for pull-request events; the full suite ran in Validate standard.

**Implemented:** `scripts/recovery_unmount_detach.py::unmount_and_detach_recovery_workspace()` now accepts normal `snapshot_verified` only when the immutable initial mount history contains exactly generation 1, while retaining the recovery path. Before side effects it verifies exact workspace/image/loop/snapshot/manifest identity, snapshot contents, absence of snapshot reservation, stopped watchdog lease and quiescent candidate scope. It records `unmount_intent`, performs exact unmount and namespace mount-absence verification, records `loop_detach_intent`, detaches the pinned loop descriptor, and independently proves the exact loop device unbound. Re-entry from `loop_detach_intent` only verifies detached state; it never repeats `LOOP_CLR_FD` when attachment state is ambiguous.

**Tests:** focused unit tests cover normal generation-1 success/retry, rejection of recovery mount history, corrupt/truncated snapshot, loop/mount/lease mismatches, and concurrent ownership-lock contention. The process-crash suite runs four `fork` death boundaries for both normal finalization and recovery: before/after unmount side effect and before/after loop-detach side effect. Recovery regressions remain included.

**Next step:** extend `scripts/recovery_restore_publish.py` for normal `loop_detached`, preserving the existing recovery route. Verify exact snapshot manifest and workspace/image identity, atomic workspace displacement/publication, restored-tree identity/content, and crash/re-entry semantics. Then adapt cleanup and mount-namespace witness retention/removal. Do not enable workspace quotas or merge PR #13.

Workspace quotas remain disabled; PR #13 remains Draft and unmerged. `main` was not changed.


### Normal finalization restore/publication — completed checkpoint (2026-12-08)

**Verified code HEAD:** `9e62fdac8cc9c36858d26f2743ebff4a1059f31b`. Validate standard run `48084769678` completed SUCCESS: **642 repository tests passed, 14 skipped**, including the expanded restore/publication process-crash matrix. Linux sandbox probe run `48084769665` completed SUCCESS; all 22 privileged/live steps passed, including Bubblewrap, systemd, ext4 workspace controller, watchdog cleanup and bounded tmpfs probes.

**Implemented:** `scripts/recovery_restore_publish.py::restore_and_publish_recovery_workspace()` supports normal finalization from exactly the immutable initial mount generation 1 and the existing multi-generation recovery route. It reuses the no-follow, parent-pinned snapshot identity verification while the snapshot is at its sibling path; after publication, retries verify the same device/inode at the workspace path instead of incorrectly reopening the now-absent snapshot name. It validates the durable manifest and snapshot content, exact workspace/image/loop identities, mount absence, detached loop, stopped lease and quiescent candidate scope. The original empty mountpoint and verified snapshot are displaced/published through separate durable intents and `renameat2(RENAME_NOREPLACE)`; each rename is followed by parent-directory fsync and the restored tree is verified again against the manifest. The backing image and displaced directory remain intact for cleanup.

**Tests:** the existing unit suite covers snapshot mismatch, path ambiguity, fsync interruption/retry, active watchdog/candidate rejection and idempotent terminal retry. The process-crash test class now runs the same four real `fork` death boundaries for both recovery and normal generation 1: before and after each of the two renames. A first CI pass exposed that an already-published snapshot must be verified at the destination rather than the old sibling path; this retry handling was corrected and the final full CI passed.

**Next step:** extend `scripts/recovery_cleanup.py` for normal `workspace_restored`, preserving the ordered removal of displaced directory, backing image, manifest and initial mount-namespace witness (last). Add normal cleanup unit and process-crash/re-entry coverage. Do not enable workspace quotas or merge PR #13.

PR #13 remains Draft and unmerged; `main` was not changed. Workspace quotas remain disabled.

### Normal cleanup process-crash/re-entry — completed checkpoint (2026-12-08)

**Verified code HEAD:** `6dd75dc3d5ea8069d8e9cc75af37ba3343014507`. Validate standard run `48098635961` and Linux sandbox probe run `48098635642` both completed **SUCCESS** on this exact HEAD.

**Implemented/tested:** `tests/test_recovery_cleanup_process_crash.py` now executes the existing process-death/re-entry matrix for both recovery and normal finalization. The normal fixture has exactly the immutable initial mount generation 1; the recovery fixture retains its multi-generation mount history. The subclass reuses the same process-death boundaries and assertions, avoiding duplicated test logic. Production `scripts/recovery_cleanup.py` required no change because it already supports the normal schema-v8 cleanup state and its exact identity, lease, mount absence, displaced workspace, image, manifest and namespace-witness safeguards.

**CI evidence:** Validate standard completed all documentation, compile, benchmark/consumer acceptance, unit-test and Windows fail-closed checks successfully. Linux sandbox probe completed all active Bubblewrap/systemd/ext4/watchdog live probes successfully; its separate full repository unit-suite step is intentionally skipped for pull-request events, with the full suite covered by Validate standard.

**Next step:** integrate the ext4 workspace lifecycle into Generic runner `prepare`, keeping the workspace-image byte limit and inode limit optional and absent from shipped profiles. Perform a full contract/dependency review of prepare, fixture copy, candidate handoff, finalization and evidence publication before changing the runner. Require mount-before-fixture-copy and a verified watchdog lease before PREPARED; preserve fail-closed behavior for ambiguous states. Add focused integration tests and process-crash coverage, then run both CI workflows on the new HEAD. Workspace quotas remain disabled; PR #13 remains Draft and unmerged.
