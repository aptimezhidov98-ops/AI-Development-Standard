# Generation-aware ext4 workspace recovery contract

**Status:** staged implementation; not a production-readiness claim. Schema v8, initial mount-intent recovery, watchdog expiry, external watchdog-expiry reconciliation, timer-only quiescence, controller recovery routing, schema-v8 recovery inspection, recovery remount, freeze/snapshot, unmount/detach, restore/publication, cleanup actors, and a standalone state-driven recovery orchestrator are implemented and covered by unit/live CI. Automatic runner integration, privileged end-to-end recovery orchestration, and the complete lifecycle crash-injection matrix remain unfinished.
**Current journal contracts:** [schema v6](CANDIDATE-JOURNAL-SCHEMA-V6.md), [schema v7](CANDIDATE-JOURNAL-SCHEMA-V7.md), and [schema v8](CANDIDATE-JOURNAL-SCHEMA-V8.md). Older v4/v5 references in this document are retained as design history, not as the current journal specification.
**Scope:** Linux ext4 loop-backed benchmark workspace on the existing PR #13 branch. Windows backend, macOS, and production workspace quota enablement are outside this change.

## 1. Purpose and safety boundary

The current schema-v4 journal can validate an append-only-looking `mount_history`, but its write path records only generation one. Its singular `identity.mount` is write-once and is also treated as the initial mount. There is no actor that reconciles a crash, records a later mount generation, or proves that a workspace is safe to finalize after watchdog cleanup.

This design closes that gap as one coordinated lifecycle change. A later mount must never be treated as the original mount, and a mount ID alone must never authorize an unmount, remount, detach, or cleanup.

The recovery path is fail-closed. Any contradictory, incomplete, stale, or unavailable observation moves the run to `blocked` (or leaves it in a non-success recovery state); it must not guess, allocate a replacement loop device, detach an uncertain device, or publish a restored workspace.

No workspace quota may be enabled until implementation, actor integration, and the complete crash-injection matrix described here pass on the exact candidate HEAD.

## 2. Journal model and schema boundary

The implementation must introduce a new journal schema version (proposed schema v5). Schema v4 is not silently upgraded. Existing v4 journals are not eligible for automatic recovery by the new actor; they remain fail-closed and require a separately designed/manual recovery procedure. No in-place reinterpretation of v4 fields is permitted.

The v5 identity model must distinguish:

- **Immutable loop identity:** the exact loop path, major/minor, backing image device/inode, offset, and size limit. It is fixed once attached and remains the only loop device the run may use.
- **Append-only mount history:** one immutable record per successfully observed mount generation. Each record contains generation number, mount ID, target, filesystem, source, major/minor, and enough observation metadata to bind it to the host mount namespace and journal revision.
- **Current mount identity:** a nullable pointer/value representing the one mount currently proven active for this run. It is set only when a mount has been independently observed and validated; it is cleared only after independent evidence proves that exact current mount is absent.
- **Initial mount compatibility:** generation one remains preserved in history. No later generation may overwrite or masquerade as generation one.

All writes to mount history must be append-only and performed only by a dedicated lifecycle operation under the existing per-run lock. Generic identity patching must not be able to append, replace, reorder, truncate, or clear history. Current mount identity is mutable only through explicit mount/unmount transitions and must always refer to the latest history generation when non-null.

A mount ID is a kernel observation, not a durable global identity. The implementation must not rely on mount ID alone. Every live decision must also match mount namespace identity, target, ext4 filesystem, loop source, major/minor, and the pinned workspace parent/target identity. If the kernel reuses a mount ID after a previously verified unmount, the generation number and fresh before/after observations distinguish the new event; if those observations cannot distinguish it safely, recovery blocks.

## 3. State machine additions

The existing normal prepare/finalize path remains forward-only. Recovery is an explicit branch, not an unrestricted transition back to `mounted` or `lease_armed`.

The implementation must add explicit states/transitions for:

1. watchdog expiry intent;
2. watchdog unmount intent;
3. watchdog unmount independently verified;
4. watchdog lease-stop intent;
5. watchdog lease stop independently verified;
6. recovery inspection intent;
7. recovery inspection complete;
8. recovery remount intent;
9. recovery mount independently verified;
10. handoff to the existing freeze/snapshot/finalize path.

The exact state names may follow the codebase's naming conventions, but the transition graph must preserve these semantics:

- A watchdog state cannot be declared unmounted merely because `umount2` returned success. The exact recorded mount must be absent from a fresh host mountinfo observation.
- A watchdog lease is stopped only after the exact recorded service/timer relationship is inspected and inactivity/no pending execution is verified. Unit names or journal identity alone do not prove systemd runtime ownership.
- `recovery_required` is not a success state. It may enter recovery inspection only through an explicit transition under the same run lock.
- Recovery may proceed to a new mount generation only after the old generation is proven absent and the exact original loop attachment and backing image are proven unchanged.
- Recovery remount is recorded as generation N+1, never by rewriting generation one.
- After the recovery mount is verified, control passes to the existing freeze → snapshot → verified snapshot → unmount → loop detach → restore → cleanup path. No candidate process is restarted as part of recovery.
- No transition from an ambiguous state may reach `complete`, loop detach, workspace publication, or destructive cleanup.

If the final graph cannot represent these constraints without backward transitions or overloaded states, redesign the graph rather than adding permissive edges.

## 4. Recovery actor contract

The recovery actor must hold the same exclusive per-run flock for the entire inspect/reconcile/remount/journal critical section. It must use the held `LifecycleSession`; it must not reacquire the non-reentrant public lock from inside the session.

Before any mount operation, the actor must establish all of the following from independent live observations:

1. Journal is valid, supported, internally consistent, and belongs to the requested run/token.
2. No candidate process or descendant remains active in the run's enforced process/cgroup scope; the scope is empty and cannot accept further candidate work.
3. The exact watchdog service and timer are inactive, no timer-triggered service is pending/running, and their runtime properties match the journal's run token and expected unit relationship.
4. The previous recorded mount generation is absent from a fresh mountinfo snapshot in the expected host mount namespace. A different mount at the workspace target is a conflict, not permission to unmount it.
5. The original loop device is still attached to the same pinned image inode, with matching loop path, major/minor, backing device/inode, offset, and size limit. The actor must not allocate a new loop device or retarget an existing one.
6. The backing image and its parent directory still match the recorded device/inode/size and safe ownership/mode requirements.
7. The workspace parent and mountpoint are reopened without following symlinks and match the recorded device/inode identity. A replacement path is a hard failure.
8. No other run owns or mounts the same workspace target or backing image.

If any observation is missing, contradictory, times out, or cannot be tied to the same run, the actor records/retains a blocked recovery outcome and performs no remount, detach, restore, or cleanup.

Once inspection passes, the actor mounts only the recorded loop device at the pinned target using the existing fd-pinned new mount API. It independently verifies mountinfo and loop identity after attachment, then appends exactly one new generation and sets current mount identity in the same journal transition. If journal persistence fails after the kernel mount succeeds, the actor must not guess or silently retry; the next recovery pass must identify the unjournaled mount as an orphan/conflict and block pending explicit reconciliation.

### 4.0 Initial schema-v8 journal construction

`scripts/ext4_workspace_helper.py::create_initial_workspace_journal()` is the trusted constructor for a new ext4 workspace lifecycle record. The caller first creates the empty workspace directory and ensures the backing-image parent exists. The constructor captures the underlying unmounted workspace parent and target device/inode identity, pins and records the image-parent identity, rejects an existing image destination and workspace/image path nesting, generates or validates the exact 64-hex run token, then persists a strict schema-v8 `image_create_intent` journal through the shared ownership reservation path.

The constructor creates no backing image, filesystem, loop device, mount, watchdog lease, or candidate process. Its durable return is verified by reading the journal back and comparing the exact record. Subsequent image creation must use the recorded image path and parent identity; the first mount must use the recorded workspace target identity through the fd-pinned mount helper.

This is a tested construction primitive, **not yet a production runner integration**. The existing `scripts/agent_benchmark_generic.py prepare/finalize` workflow is the baseline/final acceptance harness and remains a separate trust boundary; it has no ext4 lifecycle call sites and must not be modified to masquerade as the external candidate-agent controller. The candidate-agent contract explicitly keeps external agent execution separate from the generic runner's baseline/final acceptance scopes. A dedicated controller-owned workspace lifecycle orchestrator is still required.

### 4.0.1 Intent-first image allocation and formatting primitives

The previous `create_image()` convenience helper creates and formats the image in one call. A controller lifecycle must instead align each durable side effect with its journal intent. Two lower-level primitives now exist:

1. From `image_create_intent`, call `create_sparse_image()`. It creates an exclusive bounded sparse file, fsyncs the file and parent directory, and returns its exact device/inode/size identity. Persist that identity by transitioning to `image_created`.
2. Persist `filesystem_format_intent` before calling `format_image()`. It reopens the exact journal-bound image inode through a no-follow descriptor, checks the recorded parent identity, runs `mkfs.ext4` against `/proc/self/fd/<fd>`, verifies the pathname still names the same inode, and fsyncs the image and parent. It deliberately leaves the image in place on failure so the durable format intent can be reconciled.
3. Call `verify_formatted_image()` against the same recorded image identity and inode limit. Only after independent ext4/inode/reserved-block verification may the journal advance to `filesystem_formatted`.

The existing combined `create_image()` helper remains available for compatibility and focused lower-level probes; the future controller orchestrator must use the split intent-first functions.

### 4.1 Cross-run ownership reservation and inventory

Per-run lifecycle locks do not prevent two different run IDs from reserving the same workspace target or backing-image path. Before any recovery actor may rely on a global uniqueness claim, initial journal creation and recovery inventory must therefore share a state-directory-wide ownership lock.

The current implementation uses the stable private file `.workspace-ownership.lock` inside the protected state directory. Lock ordering is fixed: ownership lock first, then the per-run lifecycle lock. Initial journal creation acquires the ownership lock, inventories all existing `*.json` journals through descriptor-relative reads and the strict schema validators, rejects any workspace/image path collision, and only then creates the new journal. The workspace and image path fields are immutable after initial journal creation, so ordinary per-run lifecycle transitions cannot introduce a new path owner.

Inventory policy is deliberately conservative:

- Every valid journal whose state is not `complete` retains ownership of both its workspace path and backing-image path. In particular, `blocked` journals retain ownership because resources may still exist.
- A `complete` journal does not reserve either path; reaching `complete` is the lifecycle's durable cleanup terminal state.
- Any malformed journal filename, unreadable/corrupt journal, unsupported schema, or invalid identity makes the entire inventory unavailable. Callers must fail closed; they must not skip the record and infer that a path is free.
- Workspace and image paths are compared against both path fields of every active owner, including cross-category collisions.
- Recovery inspection must hold this ownership lock for the entire inventory and observation critical section. This prevents a concurrent initial journal from claiming the same paths while inspection is in progress. It must then acquire the requested run's lifecycle lock, preserving the global-before-per-run lock order.

The ownership lock is a reservation/inventory primitive, not a substitute for kernel mountinfo, loop-device, systemd, cgroup, or pinned-inode observations. It does not authorize remount or cleanup by itself.

### 4.2 Read-only schema-v8 recovery inspection actor

`scripts/recovery_inspection.py::inspect_recovery_workspace()` implements the first recovery actor. It accepts only a schema-v8 journal at `recovery_required` or a retryable `recovery_inspection_intent` boundary. It acquires the state-directory-wide ownership lock first and the requested run's lifecycle lock second, retaining both across the complete observation window.

The actor performs no mount, unmount, loop allocation/configuration/detach, systemd stop/start, candidate termination, workspace write, snapshot, or restore. It independently verifies:

- the schema-v8 workspace parent and underlying target device/inode identity, with the target unmounted;
- the backing image device/inode/size and its recorded parent identity;
- the exact already-attached loop device through a read-only reopen and kernel/sysfs identity check;
- absence of the previous mount target in the recorded mount namespace;
- exact watchdog timer/service post-exit quiescence and no pending jobs;
- candidate scope inactivity and empty cgroup, when a candidate identity is recorded;
- no other non-complete journal reserving the same workspace or image path, directory entry, or observed inode identity. Malformed inventory fails closed.

After all observations pass, it durably advances only the journal from `recovery_inspection_intent` to `recovery_inspected`. The return value explicitly sets `remount_authorized=false`: inspection is evidence for the next actor, not a capability or permission to mount. The eventual remount actor must repeat all live checks while holding the same global-before-per-run lock order immediately before its fd-pinned mount operation. A failed observation leaves the journal in the non-success inspection-intent state for safe retry; it never reports inspection success.

### 4.3 Recovery remount actor

`scripts/recovery_remount.py::remount_recovery_workspace()` implements the schema-v8 remount operation as a separate actor. It accepts only `recovery_inspected` or a retryable `recovery_mount_intent` journal. It acquires the global ownership lock before the per-run lifecycle lock and retains both across all checks, mount, observation, and journal persistence.

The actor does not trust the previous inspection result. Under the locks it repeats the full live prerequisite checks: workspace parent/target identity, backing-image parent/file identity, exact loop attachment, previous mount absence in the recorded namespace, watchdog timer/service quiescence, candidate-scope emptiness when applicable, and cross-run ownership inventory.

It then opens and pins the exact schema-v8 workspace target, verifies its recorded target device/inode, and persists `recovery_mount_intent` before invoking the existing fd-pinned `fsopen/fsconfig/fsmount/move_mount` path. The source is exclusively the journal-recorded loop device; the actor never allocates, configures, substitutes, or detaches a loop device. After the mount syscall it independently observes the exact ext4 mount in the calling thread's recorded namespace, re-verifies the held loop attachment, and records the next append-only mount generation through `LifecycleSession.record_recovery_mount()`.

Failure semantics are intentionally asymmetric:

- A failure before the mount side effect leaves the durable intent. A retry is permitted only after the actor repeats all checks and proves the target still unmounted.
- A failure after the kernel mount side effect (including observation or journal persistence failure) leaves `recovery_mount_intent` and does not attempt rollback or a second mount. A later pass sees the occupied target and fails closed pending explicit reconciliation.
- The actor closes the pinned target and loop descriptors on all exit paths, including descriptor-close errors.

Unit tests cover successful generation-two recording, conflict rejection before opening the loop device, candidate-scope rejection, and post-mount observation failure without rollback. The actor is **not yet exercised by a privileged live recovery-remount integration test**. Existing Linux live probes cover the lower-level fd-pinned mount, loop, systemd, and watchdog primitives separately; they are not evidence of end-to-end recovery.

Unit coverage includes successful inspection, active candidate rejection, mount-conflict rejection, and durable non-success state on failure. The ownership inventory also has a regression test for two different pathnames that are hard links to the same backing-image inode.

## 5. Crash reconciliation rules

The implementation must define and test each crash window, especially:

- before writing an intent;
- after intent is durable but before the kernel operation;
- after the kernel operation but before observation;
- after observation but before journal append;
- after journal append but before the actor returns;
- during lease stop and during mount/unmount;
- during snapshot copy, snapshot verification, displacement, publication, and cleanup.

For each window, recovery must compare the durable journal with fresh kernel/systemd/filesystem observations. It may advance only when one unique safe interpretation exists. It must not infer success from process exit status, an intent record, a stale mount ID, or the absence of an error message.

Specific rules:

- **Mount intent, no matching mount:** retry is allowed only if the exact loop/image/target identities remain valid and no conflicting mount exists.
- **Mount intent, matching mount exists but no journal generation:** do not append blindly. Treat as an orphaned side effect and block unless a separately tested reconciliation proof uniquely binds it to this run.
- **Unmount intent, exact mount still present:** a retry may target only the full recorded mount fingerprint while holding the lock; verify absence afterwards.
- **Unmount intent, exact mount absent:** record unmounted only after a fresh observation also proves no conflicting mount occupies the target.
- **Unexpected mount at target, changed loop identity, changed image inode, duplicate/conflicting owner, or unavailable mountinfo/systemd evidence:** block; never detach or remove anything.
- **Loop absent or reassigned:** block. Never allocate a replacement loop device during recovery.
- **Journal corrupt/unsupported or schema mismatch:** block without destructive actions.

## 6. Required tests

### Journal and state-machine unit tests

- Schema v4 is rejected by the v5 reader; no implicit migration.
- Initial mount remains generation one and immutable.
- A second verified mount appends generation two and updates current mount identity atomically.
- History cannot be edited, reordered, truncated, duplicated, or appended through generic identity updates.
- Current mount cannot point to an older generation or disagree with history.
- Current mount is cleared only by a verified unmount transition.
- Invalid, skipped, duplicate, malformed, stale, and mismatched generations are rejected.
- Mount records must match immutable loop identity, workspace target identity, and namespace binding.
- Recovery cannot bypass inspection, skip lease/process checks, or reach success from an ambiguous state.
- All terminal and blocked states reject unsafe transitions.

### Actor tests with injected observers

- Candidate process scope empty vs active vs unknown.
- Timer/service inactive vs active vs pending vs mismatched token.
- Exact prior mount present vs absent vs replaced by another filesystem/source.
- Exact loop attached vs detached vs reassigned vs backing-image mismatch.
- Image inode/size and parent path replacement.
- Workspace parent/mountpoint symlink and inode replacement.
- Concurrent actor lock contention and duplicate invocation.
- Mount succeeds but journal write fails.
- Journal write succeeds but actor crashes before returning.
- Mount ID reuse with a new generation and safe before/after observation.
- Conflicting mount at target and another run's ownership marker.

### Privileged Linux integration and crash-injection matrix

Run the real ext4/loop/mountinfo/systemd path on hosted Ubuntu 24.04 with fault injection at every durable boundary listed in section 5. Verify after every injected crash:

- no unrelated mount is unmounted;
- no loop device is detached unless its exact identity and absence of mount references are proven;
- candidate processes are not left running;
- the backing image and candidate data remain intact;
- the journal is either safely reconciled or remains blocked;
- workspace publication and cleanup never happen from an ambiguous state.

The full repository CI, focused ext4 helper tests, Linux privileged probe, documentation validation, benchmark acceptance, consumer tests, and Windows finalization fail-closed checks must pass on the exact new HEAD.

## 7. Implementation order and exit criteria

1. Finalize the v5 schema and transition graph with explicit current-mount semantics.
2. Add journal/state-machine tests first; no actor code yet.
3. Implement narrowly scoped journal operations for append-generation and verified clear-current-mount.
4. Implement independent read-only observers for mountinfo, loop attachment, systemd runtime state, process/cgroup emptiness, and pinned filesystem identities.
5. Implement watchdog/finalizer/recovery actors using one shared lock and explicit intent/observation/persistence ordering.
6. Add fault-injection tests for every crash window.
7. Run the full CI and inspect the final diff and exact HEAD.

The stage is complete only when all steps are verified. Until then:

- no production workspace quota is enabled or claimed;
- no automatic v4 migration is claimed;
- no remount/recovery actor is claimed;
- `recovery_required` cannot be treated as success;
- no merge, release, or change to `main` is authorized by this design.


## 8. Normative schema-v5 shape and transition table

This section resolves the data-model and transition details required before the first schema-v5 code change.

### 8.1 Identity fields

Schema v5 replaces the schema-v4 `identity.mount` field with:

- `mount_history`: append-only array. Each entry has exactly:
  - `generation`: positive contiguous integer, starting at 1;
  - `mount_id`: positive decimal kernel mount ID, stored as a string;
  - `mount_namespace_device` and `mount_namespace_inode`: non-negative integers from the observed mount namespace descriptor;
  - `observed_revision`: the journal revision that atomically records this generation;
  - `target`, `filesystem`, `source`, `major`, `minor`: the exact observed mount fingerprint.
- `current_mount`: nullable positive integer referring to a generation in `mount_history`. When non-null it MUST equal the latest generation number. It is a pointer, not a second copy of mutable mount identity.

The history is append-only even after unmount. Unmount clears `current_mount`; it never removes or edits a history entry. The first generation is not stored in a separate mutable field.

**Mount ID reuse is valid.** Kernel mount IDs are namespace-scoped observations and may be reused after an earlier mount is independently proven absent. Therefore schema v5 MUST NOT require mount IDs to be globally unique across the history. Generation number and `observed_revision` are unique; a repeated mount ID is accepted only as a later generation after a verified unmount transition cleared `current_mount`. An actor must additionally prove fresh before/after mountinfo observations in the same recorded mount namespace. If it cannot prove the prior generation absent before creating the next one, it must block.

The schema validator can validate the structural binding and revision sequence; it cannot itself prove kernel observations. Only the dedicated journal operation may append a generation, and only the actor may call it after independent live verification.

### 8.2 Required state invariants

- `mounted`, `lease_armed`, `lease_stop_intent`, `lease_stopped`, `freeze_intent`, `frozen`, `snapshot_copying`, `snapshot_verified`, `unmount_intent`, `watchdog_expiry_intent`, and `watchdog_unmount_intent` require `current_mount` to reference the latest history generation.
- `unmounted`, `watchdog_unmounted`, `watchdog_lease_stop_intent`, `watchdog_lease_stopped`, `recovery_required`, `recovery_inspection_intent`, `recovery_inspected`, and `recovery_mount_intent` require `current_mount = null`.
- `mount_intent` requires `current_mount = null`. It is only valid before generation one; later mounts use the recovery-specific intent.
- `recovery_mounted`, `recovery_freeze_intent`, `recovery_frozen`, `recovery_snapshot_copying`, and `recovery_snapshot_verified` require `current_mount` to reference the latest generation.
- `blocked` preserves whichever current-mount value was durably known when blocking occurred; it does not manufacture an observation.
- For every generation, `observed_revision` equals the journal revision in which it was appended. No two generations may share an observed revision. The history must be contiguous and ordered by generation and revision.

### 8.3 Normative transition graph

The implementation must encode this graph explicitly; no numeric ordering shortcut may authorize transitions.

**Initial prepare and normal finalization**

`image_create_intent → image_created → filesystem_format_intent → filesystem_formatted → loop_attach_intent → loop_attached → mount_intent → mounted → lease_armed → lease_stop_intent → lease_stopped → freeze_intent → frozen → snapshot_copying → snapshot_verified → unmount_intent → unmounted → loop_detach_intent → loop_detached → restore_displace_intent → workspace_displaced → restore_publish_intent → workspace_restored → cleanup_intent → complete`

**Watchdog branch**

`lease_armed → watchdog_expiry_intent → watchdog_unmount_intent → watchdog_unmounted → watchdog_lease_stop_intent → watchdog_lease_stopped → recovery_required`

The sole additional edge is `watchdog_expiry_intent → watchdog_unmounted`, and it is permitted only when a fresh independent observation proves the recorded current mount is already absent and no conflicting mount occupies the target.

**Recovery branch**

`recovery_required → recovery_inspection_intent → recovery_inspected → recovery_mount_intent → recovery_mounted → recovery_freeze_intent → recovery_frozen → recovery_snapshot_copying → recovery_snapshot_verified → unmount_intent`

From `unmount_intent`, the existing normal finalization tail continues. The transition `recovery_inspected → recovery_mount_intent` is allowed only after the inspection proves the previous generation absent, the exact original loop/image identity unchanged, the candidate process scope empty, and watchdog timer/service quiescent. No candidate process is restarted.

Any nonterminal state may transition to `blocked`. `blocked` and `complete` are terminal. No other transition is valid.

### 8.4 Journal API boundaries

The generic identity merge/update mechanism MUST reject `mount_history` and `current_mount` unconditionally. Schema v5 introduces dedicated locked operations:

- `record_initial_mount(...)`: valid only for `mount_intent → mounted`, requires empty history and null current pointer, appends generation 1 and sets current pointer to 1.
- `record_recovery_mount(...)`: valid only for `recovery_mount_intent → recovery_mounted`, requires null current pointer and a previously verified unmount state, appends exactly the next generation and points current to it.
- `record_verified_unmount(...)`: valid only for the corresponding normal/watchdog unmount observation edge, requires current pointer to identify the exact latest generation and clears it without changing history.

All three operations run through the held `LifecycleSession` lock and atomically persist state, revision, and identity in one fsynced journal replacement. Public convenience wrappers must acquire the same lock once and delegate to the already-locked implementation; actors must never reacquire it from inside a session.


### 8.5 Implemented finalization unmount boundary

The helper now exposes `finalize_workspace_unmount(...)` for the verified-snapshot → unmount portion of normal finalization. It acquires one `LifecycleSession`, accepts only `snapshot_verified` or an already-persisted `unmount_intent`, persists `snapshot_verified → unmount_intent` when needed, and calls the already-locked unmount implementation using that same session. The session remains held across exact-generation observation, unmount, same-namespace absence/target-vacancy verification, and the durable `unmounted` transition.

If an attempt fails after the intent is persisted, a later call may resume only from `unmount_intent`; it does not repeat the preceding snapshot stage or create a second intent transition. Other states are rejected. The lower-level `unmount_image_and_record(...)` remains available for watchdog/recovery paths that have already persisted their own unmount intent; it also delegates under one lock to the same already-locked implementation.

This is a bounded finalization integration step, not the complete lifecycle: lease/timer ownership inspection, freeze and snapshot creation/verification, loop detach, workspace restoration/publication, cleanup, watchdog orchestration, recovery actor, and the full crash-injection matrix remain unimplemented. No workspace quota is enabled or authorized by this step.

The integration test `test_finalizer_uses_real_journal_lock_observation_and_retry` creates and advances a real schema-v5 journal, uses the real `LifecycleSession`/filesystem lock and namespace observation/absence verifier, and verifies that lock contention is enforced during the low-level unmount call. It injects an unmount failure, checks that `unmount_intent` and `current_mount` survive, then retries and verifies durable terminal state. The low-level kernel unmount syscall itself is mocked in this test; privileged real loop/mount probes remain a separate CI layer. This distinction is intentional and must not be described as a real mounted-workspace finalization test.

No actor, helper, or caller may append history by passing it through a generic identity patch. A kernel mount that exists without a corresponding journal generation is an orphaned side effect and blocks by default; automatic adoption is explicitly out of scope until a separate proof and crash matrix exist.

### Real-kernel journal/finalizer integration boundary

The privileged Ubuntu test test_real_loop_mount_journal_finalizer_recovers_after_unmount_before_journal_write combines the real schema-v5 journal and lifecycle lock with a real loop-device attachment, fd-pinned ext4 mount, namespace observation, kernel unmount, same-namespace absence verification, and loop detach. It injects interruption after the real unmount and successful absence observation but before the terminal journal write. A retry must prove that the recorded namespace is unchanged and the target is vacant before it records the unmounted state; it must not issue a second unmount.

The test prepares the journal lease/freeze/snapshot states and a snapshot identity as fixtures so it can exercise the existing finalizer entry point. It does not implement or verify systemd timer/service ownership, timer cancellation, filesystem freeze, snapshot creation, restore, watchdog actors, or the complete crash matrix. The existing primitive-only real loop test remains useful and is not a substitute for this journal/finalizer integration test. Workspace quotas remain disabled.

## 9. Systemd lease inspection and quiescence helper boundary

The new scripts/systemd_lease.py module is a bounded helper layer, not a watchdog actor or a complete lease manager.

- inspect_systemd_lease(...) reads the system manager's exact timer and service properties and pending-job list. It requires the unit IDs and reciprocal Triggers/TriggeredBy relationship to match the journal; checks loaded/non-failed states; verifies the service's configured executable and complete argv contain the exact run ID and run token; and requires root/default-root User and Group.
- Pending start/stop jobs for either recorded unit are treated as a conflict. Malformed, duplicate, missing, oversized, or ambiguous command output fails closed.
- quiesce_systemd_lease(...) performs a full ownership/command inspection before stopping the timer. After stopping, it rechecks the exact timer/service IDs, their runtime states, the service ControlGroup, and pending jobs. It stops the service only if it remains active, then repeats the minimal runtime inspection. systemd may unload either inactive transient unit; the post-stop observation is accepted only because the full pair identity was verified before stop. Success requires both units inactive and no pending jobs.
- The systemctl runner is injectable, and unit tests use a fake runner to cover mismatched identity, malformed output, pending/re-activation jobs, and stop failures.

This checkpoint does **not** create production timer/service units, check unit-name collisions, persist observed ownership, wire the helpers into LifecycleSession, or implement a watchdog/finalizer actor. A privileged Ubuntu CI probe does create a transient timer/service pair through systemd-run, inspects it, quiesces it, and passes the post-stop observation to the cgroup-v2 observer, which must confirm an empty scope. This is a bounded integration probe: it does not execute the production watchdog actor, exercise timer expiry, or prove crash recovery. The helper also does not eliminate races against unrelated privileged root actors. Those remain separate required stages; no workspace quota is enabled.



## 10. Read-only cgroup-v2 process-scope observer

The next observer stage must independently prove that the exact systemd service scope is empty before a finalizer or recovery actor may proceed. A stopped service unit and an empty direct process list are not sufficient by themselves: descendants may remain in child cgroups.

The observer must be read-only and bound to the exact `ControlGroup` reported by the already-validated service unit. The systemd lease inspection must require and return this property; the control-group path must be canonical, absolute, non-root, and end in the exact recorded service-unit name. Reject traversal, duplicate separators, symlinks, and path replacement.

For an existing cgroup-v2 directory, inspect `cgroup.events`, `cgroup.procs`, and `cgroup.threads` through no-follow descriptor-relative opens. Require one valid `populated 0|1` event and strictly parse every PID/TID line. `populated=1` means the scope is not empty even when the direct process/thread files are empty, because descendants may be populated. `populated=0` combined with any listed PID/TID is contradictory evidence and must fail closed. Missing, malformed, oversized, unreadable, or contradictory files are UNKNOWN/BLOCKED, never empty.

A cgroup directory that systemd has already removed may be treated as empty only when the same fresh lease observation proves both timer and service inactive and no pending job exists for either unit. A missing path with an active/transitional unit or pending job is not an empty observation. The observer must not create, freeze, move, kill, or otherwise mutate cgroups.

Required tests: exact empty scope; direct process; direct thread; populated descendant with empty direct lists; malformed/duplicate/missing events; malformed PID/TID; contradictory populated/list data; path traversal and noncanonical paths; symlinked root/intermediate/final directories; missing cgroup with inactive/no-jobs versus active or pending lease; and proof that observation issues no write or systemctl mutation. The helper is an observer only: actor integration, process termination, cgroup creation, and crash recovery remain separate stages.


**Systemd empty-ControlGroup clarification:** systemd may report an empty `ControlGroup=` for a service that has not started yet or whose empty cgroup has already been removed. Lease inspection may accept that value only while the service is `inactive`; an active service with no ControlGroup identity is invalid. The process-scope observer may interpret an empty ControlGroup as a removed/empty scope only after the same validated observation proves both timer and service inactive and no pending jobs. It must not infer emptiness from an empty property while either unit is active or a job is pending.


**Transient timer/service unload during quiescence:** the complete timer/service identity, executable, argv, run token, and trigger relationship are validated before any stop. After stopping the timer, systemd may garbage-collect either inactive transient unit and discard its full properties. The quiescer therefore rechecks both exact unit IDs and their `ActiveState`/`SubState`, the service's `ControlGroup`, and the pending-job list. If the service is already inactive, it is not stopped again; if it remains active, only the previously verified exact service unit is stopped and then rechecked. The post-stop observation marks the full identity as verified before stop and does not claim that discarded `ExecStart` or trigger properties were re-read. Missing or ambiguous minimal properties remain a hard failure.


## 11. Implemented systemd quiescence and watchdog-service cgroup observer boundary

The following bounded implementation is now present and tested:

- `scripts/systemd_lease.py` performs a full pre-stop verification of the exact timer/service pair, run token, executable/argv, trigger relationship, unit identity, and service `ControlGroup`. Quiescence stops the timer first. After stop, it rechecks the exact unit IDs, runtime states, service ControlGroup, and pending jobs using minimal read-only properties because systemd may garbage-collect either inactive transient unit. It stops the service only if it remains active. The post-stop observation explicitly records that full identity was verified before stop; it does not pretend discarded unit configuration was re-read.
- `scripts/process_scope.py` is a read-only cgroup-v2 observer for that exact watchdog service ControlGroup. It opens directories and pseudo-files without following symlinks, checks `cgroup.controllers`, reads `cgroup.events`, `cgroup.procs`, and `cgroup.threads`, rechecks population after enumeration, and rejects malformed, contradictory, changing, or ambiguous observations. An absent/empty ControlGroup is accepted only with a validated post-stop observation proving both lease units inactive and no pending jobs.
- The observer currently proves emptiness of the **watchdog service's** cgroup. It does not yet prove that the separate candidate execution scope is empty. The generic runner creates a transient `agent-benchmark-…scope`; its exact unit identity is not yet durably bound into the ext4 lifecycle journal and watchdog lease. These are separate scopes and must not be conflated.
- Existing initial-mount, recovery-mount journal operations, mount actor, exact-generation unmount actor, normal finalizer, and watchdog unmount actor are present. The watchdog unmount actor covers the exact mount-removal boundary only; it is not the complete watchdog orchestration.
- `recover_image(...)` remains an operator-controlled identity-validation stub. There is no end-to-end recovery actor that performs recovery inspection, proves candidate-scope emptiness, coordinates lease quiescence, and safely appends the next mount generation.

Next implementation stage: define and test the durable candidate-scope identity contract from the generic runner through the lifecycle journal and watchdog lease; add an exact read-only observer/quiescence path for that candidate scope; then integrate those proofs into the recovery actor. Preserve the existing lock, generation, and crash-reconciliation invariants. The full crash-injection matrix remains mandatory. Workspace quota remains disabled.


## 12. Candidate-agent journal v6 overlay

The schema-v5 mount, loop, image, lease, and recovery invariants in this document remain the base lifecycle contract. Candidate-enabled runs use schema v6, which preserves those fields and invariants while adding the immutable candidate scope binding and explicit launch/start/stop/quiescence states defined in `CANDIDATE-JOURNAL-SCHEMA-V6.md`.

A candidate scope is a separate containment domain from the watchdog service ControlGroup. The watchdog must independently prove the candidate scope empty before unmounting the workspace. A schema-v5 journal remains a valid legacy journal for its existing non-candidate lifecycle, but it cannot be used to launch a candidate agent and is never silently upgraded. No recovery actor may infer candidate quiescence from the watchdog service cgroup or from a terminal-looking journal state alone.

Schema v6 journal validation and transitions are implemented, but candidate-specific systemd inspection/quiescence and controller-owned agent launch are not yet implemented. Until those components and the crash matrix pass, this document does not authorize workspace quota enablement or claim end-to-end recovery.


## 13. Dedicated schema-v8 ext4 workspace preparation controller

`scripts/ext4_workspace_controller.py` now provides a separate, intent-first preparation entry point. It is deliberately not wired into `agent_benchmark_generic.py` and does not launch a candidate. The generic runner's existing directory-based preparation path remains unchanged.

Before creating a journal or storage resource, the controller validates the watchdog interpreter and script paths (including single-token systemd argument constraints). It requires pre-existing root-owned, non-group/world-writable state, workspace-parent, workspace-mountpoint, and image-parent directories. The workspace target must be an existing unmounted directory accepted by the schema-v8 workspace identity capturer. The image destination must be absent. It creates the initial schema-v8 journal before storage side effects, then advances only through the existing validated transitions:

`image_create_intent → image_created → filesystem_format_intent → filesystem_formatted → loop_attach_intent → loop_attached → mount_intent → mounted → lease_arm_intent → lease_armed`.

The controller delegates image creation/format verification, loop attachment verification, and mount generation recording to the existing helpers. It arms the exact systemd watchdog lease through `arm_systemd_lease(...)` while holding the required per-run lifecycle session. The watchdog script path and state-directory argument are passed to the lease helper; the helper itself appends the journal-bound run ID and run token. The controller verifies the final schema-v8 `lease_armed` journal and closes its loop descriptor without detaching the journal-owned loop device.

Failure handling is fail-closed. It does not attempt broad cleanup or detach resources after an ambiguous side effect; the durable intent remains for explicit reconciliation. The controller returns only after the mount generation and exact watchdog lease are confirmed. It has no candidate-launch operation, no runner integration flag, and no quota behavior.

The unit tests inject the storage, mount, journal, and lease dependencies to verify ordering, watchdog argv construction, early rejection of unsafe watchdog paths, and fail-closed behavior before mount. A separate privileged live integration test has now been added: it invokes the production controller on Ubuntu 24.04, verifies the real ext4/loop/mount and armed systemd lease, waits for watchdog expiry, verifies the exact mount is absent, reconciles the service exit, and reads back a marker from the preserved ext4 image. The test is wired into the Linux sandbox workflow; its result must be confirmed on the exact new PR HEAD before this integration is considered validated.


## 14. Privileged live validation of the preparation controller

`tests/test_ext4_workspace_controller_live.py` exercises `prepare_ext4_workspace()` against real kernel and systemd resources. It uses a private root-owned temporary hierarchy, a 64 MiB ext4 image with a 1024-inode ceiling, an explicit loop attachment, the fd-pinned mount path, and the production watchdog lease with its minimum supported delay. It writes a marker through the mounted workspace, waits for the watchdog to reach its durable lease-stop boundary, independently verifies mount absence in the recorded namespace, confirms the service has exited, and uses `debugfs` to verify the marker remains in the original backing image. It then reconciles the service exit and detaches only the journal-bound loop device after the unmount proof.

The Linux Ubuntu 24.04 workflow now runs this test as a dedicated privileged step and is triggered by changes to the controller and its live/unit tests. A successful run on the exact PR HEAD is required; adding the test or seeing the older lower-level probes pass is not evidence that the controller integration itself passed. Failure paths intentionally preserve the temporary root and any ambiguous kernel resources for the disposable hosted runner rather than performing broad cleanup.


## 15. Recovery artifact cleanup actor

`scripts/recovery_cleanup.py::cleanup_recovery_artifacts()` is the separate schema-v8 cleanup actor. It does not alter schema v8 or generic runner behavior. The existing journal graph already permits only the terminal cleanup progression:

`workspace_restored → cleanup_intent → complete`.

The actor acquires the global workspace ownership lock before the per-run lifecycle lock and retains both across all observations and destructive operations. It accepts only `workspace_restored`, retryable `cleanup_intent`, or read-only terminal `complete`.

Before the first destructive action it independently revalidates:
- exact schema-v8 journal and immutable workspace/image/loop/snapshot/displaced identities;
- cross-run workspace/image ownership reservation;
- restored workspace directory device/inode equal to the published snapshot identity, and full contents against the protected source manifest;
- latest recorded mount generation absent in its exact mount namespace, null current mount, and exact journal-bound loop device detached;
- original pre-mount namespace witness validated against `mount_history[0]` (generation 1), including its run/token/revision/workspace/image/loop binding; this deliberately does not compare the witness to the latest recovery mount, which may have been created in another namespace;
- exact watchdog timer/service pair stopped with no pending jobs;
- candidate scope inactive/dead and unpopulated when a candidate identity exists;
- unchanged workspace/image parent directory identities and protected manifest/image file types and identities.

The actor persists and reads back `cleanup_intent` before deleting anything. Destructive operations are deliberately ordered:
1. Remove only the exact empty displaced mountpoint directory, then fsync its parent.
2. Unlink only the exact journal-bound backing image regular file, then fsync its parent.
3. Unlink the protected source manifest, then fsync the state directory.
4. Revalidate and unlink the original mount-namespace witness last, then fsync the state directory.

Keeping the manifest until the displaced directory and image are gone lets a retry re-verify the restored workspace contents after either earlier deletion. Keeping the namespace witness until the manifest is gone preserves the proof of the initial mount namespace throughout cleanup. If a process dies after witness unlink but before its directory fsync, a retry sees that all earlier artifacts are absent and fsyncs the state directory before recording `complete`. A missing witness while any earlier artifact remains is an error; a terminal `complete` journal also requires the witness to be absent. The journal, run lock, workspace, and recovered data are never deleted.

A retry from `cleanup_intent` treats missing names as completed side effects only in the permitted order. A foreign inode, symlink, changed image, non-empty or replaced displaced directory, invalid manifest or witness, changed restored workspace, active mount/loop/watchdog/candidate, or ambiguous path arrangement fails closed and preserves remaining artifacts. Every directory-entry removal is followed by fsync of the containing directory. The actor does not perform recursive deletion.

**Tests and validation on code HEAD `dc18ea3914f5848eab51d9ff148efefb4bf5f464`:**
- `tests/test_recovery_cleanup.py`: 13 unit/failure-path tests cover intent-before-delete, exact cleanup, generation-one witness validation when a later mount generation exists, witness mismatch/missing-file rejection, witness-last unlink ordering, retries after each artifact removal, foreign displaced directory, replaced backing image, active watchdog, and populated candidate scope.
- `tests/test_recovery_cleanup_process_crash.py`: 6 POSIX child-process death tests use a durable schema-v8 journal, a generation-one witness, and real filesystem effects. They terminate after cleanup intent before first deletion, after displaced-directory rmdir before parent fsync, after image unlink before parent fsync, after manifest unlink, after witness unlink before directory fsync, and after witness fsync before terminal journal transition. The parent process reopens the journal and proves safe retry.
- `tests/test_ext4_workspace_controller_live.py`: the privileged live test invokes this production cleanup actor after real ext4 recovery and publication; it verifies the restored marker survives and displaced directory, backing image, manifest, and namespace witness are removed.
- Validate standard: SUCCESS (552 tests, 10 skipped); Windows finalization locking/fail-closed check: SUCCESS; Linux sandbox probe: SUCCESS, including the production ext4 workspace controller, watchdog expiry, durable ext4 workspace cleanup, and bounded-tmpfs scope probes.

**Boundary:** this validates the cleanup actor and its current integration path, not the complete lifecycle crash/race matrix or production readiness. Initial prepare, service-exit reconciliation, loop reuse, mount-generation replacement, resource exhaustion, corruption, and concurrent actor cases remain open. Generic runner integration and workspace quota enablement remain out of scope; PR #13 stays Draft and unmerged.


## 16. Initial preparation process-crash matrix

`tests/test_ext4_workspace_controller_process_crash.py` now exercises 14 process-death boundaries in the initial `prepare_ext4_workspace()` path. Each case forks a child, runs the production controller against a real schema-v8 journal and real lifecycle locks, then terminates the child with `os._exit`. The parent reopens and validates the durable journal and verifies which side-effect marker exists.

Covered boundaries:
- sparse backing image creation before `image_created` is journaled;
- after durable `image_created`;
- after `filesystem_format_intent`, after the injected format side effect, and after `filesystem_formatted`;
- after `loop_attach_intent`, after injected loop attachment, and after `loop_attached`;
- after `mount_intent`, after injected mount side effect, and after `mounted`;
- after `lease_arm_intent`, after injected systemd timer/service creation, and after `lease_armed`.

The journal writes, lifecycle locks, process death, and sparse-image allocation are real. Formatting, loop attachment, mount, and transient systemd creation are injected effects in this crash matrix; this is not represented as a kernel/systemd crash test. The privileged Linux workflow separately verifies the successful production controller/recovery/cleanup path with real ext4, loop devices, and systemd.

**Critical recovery boundary:** these tests prove that an interrupted prepare leaves its exact durable state and does not proceed to later operations. They do not provide an automated prepare reconciler. In particular, a crash after sparse-image creation but before the `image_created` transition leaves an image pathname with no journaled file inode. That artifact must not be automatically adopted or deleted. Recovery needs an independent, fail-closed ownership proof or an explicit operator reconciliation path. The same rule applies to ambiguous loop, mount, and systemd effects.

Validate standard #47654255880 — SUCCESS (471 tests, 10 skipped); Linux sandbox probe #47654255789 — SUCCESS. The process-crash matrix passed in the full standard suite.

## 17. Read-only inspection of an unjournaled initial image

`scripts/initial_image_orphan_inspection.py::inspect_unrecorded_initial_image()` is a diagnostic-only actor for the crash window:

`image_create_intent → sparse image created → process exits before image identity is journaled`.

It acquires the global workspace-ownership lock before the per-run lifecycle lock and retains both while it validates the exact schema-v8 journal, immutable workspace/image paths and limits, workspace identity, image-parent identity, and cross-run ownership inventory. It then inspects the image directory entry relative to the pinned parent descriptor without following symlinks. A regular file is opened read-only with no-follow/nonblocking flags and its descriptor identity is compared with before/after directory-entry observations. Symlinks and non-regular objects are described without traversing or modifying them.

The actor returns one of two outcomes:

- `image_absent_retryable`: the exact image name is absent, so the existing intent-first creation path may safely be retried after the actor's checks. No file or journal mutation is performed by inspection.
- `unrecorded_artifact_requires_operator_review`: an object exists at the intended image path but its device/inode/size were never durably recorded. The actor returns descriptive metadata and `safe_to_retry_creation=false`; it never adopts, deletes, renames, formats, or overwrites the object.

Any changed parent identity, changed object during inspection, invalid request/journal, or unavailable ownership evidence fails closed. This inspection is deliberately separate from `resume_initial_image_creation()`, which already refuses a present unjournaled image. The diagnostic actor does not make that refusal permissive and is not yet wired into the production controller's error/reporting path; callers must invoke it explicitly when operator diagnostics are needed.

**Tests:** `tests/test_initial_image_orphan_inspection.py` covers absent-image retry classification, regular-file metadata, symlink non-following, directory non-traversal, replaced-parent rejection, and durable path/limit mismatch. The tests assert no journal or artifact mutation.

**Validation on code HEAD `c138f1308124f8ed7ffbb922a696b73cc0be7b07`:** Validate standard run #47678586293 — SUCCESS; Linux sandbox probe run #47678586154 — SUCCESS, including the live production ext4 workspace controller, watchdog expiry/recovery, loop/mount, and systemd probes. The Linux workflow's separate full-suite step was skipped; the standard workflow completed its compile, documentation, installer/benchmark, consumer acceptance/unit, and Windows finalization checks. These results validate the current head, not a future documentation or code change.

**Boundary and next step:** unjournaled initial-image inspection is now implemented and unit-tested, but automatic adoption/deletion remains prohibited. Next, expose this read-only report through an explicit controller/operator diagnostic path, preserving the existing fail-closed prepare behavior; add controller-level tests proving the report is surfaced without retrying creation or mutating state. Do not start a broader recovery actor or enable workspace quotas until the remaining crash/race matrix is closed.


### Controller diagnostics for unjournaled initial images — integration checkpoint (2026-12-06)

**Verified code HEAD:** `40edfcbcc8ca5964bec637e94bcfbd483d6c4bb6`. On this exact HEAD, Validate standard run #47690084882 and Linux sandbox probe run #47690084872 both completed SUCCESS. The Validate standard workflow ran the complete repository unittest discovery: **508 tests passed**, including both new controller diagnostic tests and all six read-only inspector tests. The Windows finalization-lock job passed. The Linux probe passed all privileged sandbox, systemd, loop/ext4, watchdog, and production-controller probes. Its separate full-suite step was skipped by design for pull-request events (it runs only on workflow_dispatch); this does not replace or contradict the full 508-test run in Validate standard.

**Controller integration:** `scripts/ext4_workspace_controller.py` now invokes the read-only orphan-image inspector only when resuming the matching `image_create_intent` fails with the existing fail-closed `ValueError`. A successful inspection report is attached to the original exception as `orphan_inspection` and summarized with an exception note when supported. The original exception is re-raised. If inspection itself fails, that failure does not mask the original resume error.

**Regression coverage:**
- `test_ambiguous_initial_image_surfaces_read_only_report_and_preserves_failure` verifies the report is surfaced, the resume path is attempted only once, and the journal/image identity remain unchanged.
- `test_inspection_failure_does_not_mask_original_resume_error` verifies diagnostic failure preserves the original error and leaves durable state unchanged.
- CI log confirms both tests passed in the full repository test run on this exact HEAD.

**Safety boundary:** this is diagnostic surfacing only. It does not retry, adopt, delete, rename, format, or otherwise mutate an unjournaled artifact. Ambiguity remains fail-closed and requires operator review. Existing loop-attachment recovery remains unchanged and is not reimplemented. Workspace quotas remain disabled; PR #13 remains Draft and unmerged.


### Initial mount-intent recovery gate — design checkpoint (2026-12-06)

**Verified gap:** the initial controller persists `mount_intent` before calling `mount_image_and_record`, but schema v8 records the mount namespace only in the completed `mount_history` generation. A process can die after the kernel mount succeeds and before that generation is written. On restart, the controller does not support `mount_intent`; more importantly, absence of the target in the recovery process's current `/proc/thread-self/mountinfo` is not proof of absence in the original mount namespace. Automatically retrying the mount could stack a second mount or leave an orphan in another namespace.

**Recovery must not infer namespace continuity.** A safe implementation must persist the intended mount namespace identity (device and inode) durably *before* the mount side effect. Recovery may inspect/retry only when the current thread is demonstrably in that recorded namespace. If the namespace identity is unavailable (legacy schema-v8 `mount_intent`), differs, or the mountinfo evidence is missing, duplicate, or inconsistent, recovery remains fail-closed and preserves the image, loop device, and journal for operator review.

**Required ordering for a new initial-mount protocol:**
1. Hold the existing workspace-ownership lock, then the per-run lifecycle lock.
2. Verify the journal is `loop_attached`; verify the immutable image and loop identities and workspace parent/target identity.
3. Capture the calling thread's mount-namespace device/inode and durably bind it to the next mount intent before any mount syscall. The binding must be crash-safe and unambiguously associated with run ID, run token, journal revision, workspace, image, and loop identity.
4. Persist `mount_intent`; re-read and verify the durable binding and journal revision.
5. Before mounting or reconciling, require the current thread's namespace to equal the durable intent namespace. Inspect the exact target in that namespace. Advance only for one exact ext4 mount whose source and major/minor match the recorded loop device; retry only when the same namespace is proven, the target is vacant, and the original workspace target identity still matches. All other outcomes fail closed.
6. Re-verify the loop attachment and namespace after mount observation, then append exactly one mount generation to the journal. If observation or journal persistence fails after the mount, leave the mount untouched and preserve evidence.
7. Only after a verified `mounted` generation may the controller arm/reconcile the systemd lease. For `lease_arm_intent`, use the existing exact-unit reconciler; for `lease_armed`, perform read-only exact-unit inspection and require an active timer, inactive service, and no pending jobs.

**Compatibility rule:** old schema-v8 `mount_intent` records have no pre-mount namespace identity. They must not be auto-adopted or retried. They remain operator-review cases. Any new journal-contract field or sidecar witness must be versioned, exact-key validated, fsynced before the mount side effect, protected by the same per-run lock, and covered by crash tests at every write boundary. No schema change is approved by this checkpoint.

**Not implemented by this checkpoint:** no controller recovery behavior changed; no mount is retried or adopted; no systemd lease is armed from an unverified mount. The next implementation must first deliver the durable namespace-intent contract and its crash tests, then integrate controller recovery and lease reconciliation.


### Durable initial-mount namespace witness — protocol decision (2026-12-06)

**Decision: retain schema v8 and use one versioned, run-bound state-directory sidecar.** Do not introduce schema v9 for this boundary. Schema v8 deliberately has strict exact-key validation and is consumed by multiple recovery actors; a schema bump would require a broad migration/compatibility audit without improving the ordering guarantee. The repository already has a protected, versioned sidecar pattern for recovery snapshot manifests. The namespace witness will use that pattern but remain a distinct artifact and contract.

**Sidecar contract:**
- Deterministic hidden name .RUN_ID.mount-namespace-witness (not a .json journal filename, so workspace-owner inventory cannot mistake it for a run journal).
- Versioned exact-key record containing protocol version, run ID, run token, the target mount_intent journal revision, mount-namespace device/inode, and exact workspace, image, and loop identities. Reject unknown/missing keys, booleans in integer fields, malformed IDs/tokens, and any mismatch with the live journal.
- Create only under the existing lock order: workspace-ownership lock, then per-run lifecycle lock. Pin the state directory and use no-follow, descriptor-relative operations.
- Publish once, without replacement: write a unique mode-0600 temporary regular file, fsync it, atomically link it to the deterministic final name, unlink the temporary name, and fsync the state directory. Reopen and validate the published record before proceeding. Require root ownership when running as root, a single link, and no group/world permissions.
- Publish the witness before the loop_attached → mount_intent journal transition, with the exact next revision recorded in the witness. Then persist/read back mount_intent. Only after both durable records agree may the mount syscall run. A crash between witness publication and journal transition leaves no mount side effect; retry may complete the transition only after revalidating the same namespace and all bound identities.
- Never overwrite or silently replace a witness. A pre-existing witness is reusable only when its complete record exactly matches the current run, expected next revision, and current namespace. A mismatch is operator-review-only.
- Recovery requires the current thread's mount namespace device/inode to equal the witness. A missing witness on an existing mount_intent (including every legacy schema-v8 record) is not recreated during recovery and is operator-review-only. A different namespace is never treated as evidence that the original target is vacant.
- Keep the witness until the verified mount generation and the rest of the lifecycle have been reconciled. The cleanup actor must verify that the witness matches mount generation 1 (the initial mount performed in the witnessed namespace), then remove it as the last protected sidecar operation under the existing cleanup intent and fsync the state directory. Crash-safe ordered retry must explicitly cover the witness-present and witness-already-removed cases.

**Why not schema v9:** the witness is an intent artifact, not a new long-lived journal identity category. A sidecar allows old schema-v8 journals to remain byte-for-byte compatible and makes the legacy/no-witness boundary explicit. The trade-off is an additional durable artifact, so cleanup and its process-crash matrix are mandatory parts of this implementation—not optional follow-up work.

**Implementation gate:** first implement the sidecar writer/reader and crash tests for temp-write, file-fsync, no-replace publication, directory-fsync, and journal-transition boundaries. Then add exact-namespace mount reconciliation and controller resume. Only after that, integrate systemd lease reconciliation and extend cleanup. No automatic retry/adoption is allowed until those checks pass. Workspace quotas remain disabled; PR #13 remains Draft and unmerged.


### Controller publishes the initial-mount namespace witness — implementation checkpoint (2026-12-07)

**Implementation:** `scripts/ext4_workspace_controller.py` now invokes `mount_namespace_witness.prepare_mount_namespace_witness()` after independently verifying the loop attachment and before persisting `loop_attached → mount_intent`. The controller validates the returned protocol version, run ID/token, exact next journal revision, and workspace/image/loop identities before allowing the journal transition. The witness helper retains ownership-lock then per-run-lock ordering, publishes/fsyncs/read-backs the sidecar, and performs no mount operation.

**Tests:** `tests/test_ext4_workspace_controller.py` now asserts the witness is published before `mount_intent` and adds a failure-path test proving a witness publication failure leaves the journal at `loop_attached`, closes the loop descriptor, and never mounts or arms the watchdog.

**Boundary:** this connects the already-tested witness protocol to the normal controller path. It does **not** yet implement resume from an existing `mount_intent`, exact mount adoption/retry, or lease reconciliation after a mount crash. Those remain blocked until the dedicated exact-namespace reconciliation actor and its crash tests are implemented. Legacy `mount_intent` records without a witness remain operator-review-only. The cleanup actor must still validate the sidecar against mount generation 1 and remove it last. Workspace quotas remain disabled; PR #13 remains Draft and unmerged.


## Exact initial mount-intent reconciliation and watchdog continuation — implementation checkpoint (2026-12-07)

**Implementation:** `scripts/mount_intent_recovery.py` now owns schema-v8 `mount_intent` reconciliation. It acquires the workspace ownership lock before the per-run lifecycle lock, validates the existing durable namespace witness against the exact run/token/revision/workspace/image/loop identities and the current thread's mount namespace, then verifies the immutable image, original workspace parent, and unique exact loop attachment.

The actor reads `/proc/thread-self/mountinfo` only after proving the current namespace matches the witness. It adopts exactly one already-mounted ext4 instance only when target, loop source, major/minor, and independent namespace observation all agree. If the target is vacant, it revalidates the pinned workspace target and vacancy, mounts through the pinned directory descriptor, independently observes the result, and only then journals mount generation 1. Duplicate, missing, malformed, or mismatched evidence fails closed. Legacy schema-v8 `mount_intent` records without a witness remain operator-review-only.

**Watchdog boundary:** `verify_recorded_initial_mount_at()` now performs read-only verification of generation 1 and its original witness before the controller arms, reconciles, or inspects a watchdog lease. Controller resume supports `mounted`, `lease_arm_intent`, and `lease_armed`; lease recovery remains bound to the exact run-specific systemd unit pair, and an already-armed lease is read-only verified as active timer, inactive service, and no pending jobs.

**Crash and adversarial tests:** `tests/test_mount_intent_recovery.py` covers exact existing-mount adoption, vacant-target retry, namespace mismatch, missing witness, changed workspace/image/loop identity, wrong source/filesystem/major/minor, duplicate target mounts, and process death after witness validation, after the mount side effect, after observation but before journalization, and after journalization. The retry path either safely retries a proven-vacant target or adopts the exact existing mount; it never stacks a mount.

**Loop inventory correction:** live verification exposed that an unused loop block node may have an incomplete optional sysfs `loop/` directory. The inventory scanner now asks the kernel `LOOP_GET_STATUS64` first; `ENXIO` means the loop device is unattached and may be skipped. Sysfs identity remains mandatory for an attached device, and mismatches still fail closed.

**Verification on commit `e7db1b8fe302ff8a8e33a07095b5a426d6f5b34e`:**
- `Validate standard`: 546 tests passed, 10 skipped.
- Windows finalization locking/fail-closed check: passed.
- `Probe Linux benchmark sandbox`: passed, including the production ext4 workspace controller with live systemd and loop devices, watchdog expiry, durable ext4 workspace cleanup, and the bounded-tmpfs scope probe.

**Remaining cleanup boundary:** the cleanup actor still needs to validate the durable witness specifically against `mount_history[0]` (generation 1), even when later recovery mount generations exist, and remove the witness only after the displaced directory, backing image, and recovery manifest have been durably removed. The current cleanup actor's latest-generation mount-absence check remains separate from this generation-one witness check. Do not remove the witness in any earlier recovery stage.

Workspace quotas remain disabled. PR #13 remains Draft and unmerged; `main` is unchanged.


### External watchdog-expiry, controller routing, and inspection checkpoint — 2026-12-07

**Implementation:** `scripts/watchdog_recovery.py::reconcile_interrupted_watchdog_expiry()` resumes interrupted watchdog cleanup from its durable journal boundary. It validates the exact run-derived systemd lease identity and schema-v7/v8 journal before cleanup. The controller supplies the exact executable and argv derived from its validated watchdog configuration and journal run token.

`systemd_lease.stop_watchdog_timer_for_external_recovery()` handles the orphaned timer safely:
- if the exact service is active, it defers without stopping either unit;
- if the exact timer is active and its service is inactive, it stops only that timer, then rechecks both units and pending jobs;
- if the service starts during that stop, it defers and never stops the service;
- if systemd has already garbage-collected an inactive pair, it uses read-only post-exit verification;
- ambiguous unit identity/load state or pending jobs fail closed.

The external reconciler resumes candidate-scope quiescence, exact-generation unmount, lease-stop intent, and the existing post-exit reconciler. It never treats `recovery_required` as workspace-ready.

**Controller handoff:** `recover_interrupted_watchdog_expiry()` acquires the global workspace-ownership lock before the per-run lifecycle lock. After the watchdog actor reaches `recovery_required`, it releases both locks before invoking the schema-v8 recovery-inspection actor, which acquires its own locks. Successful inspection records `recovery_inspected` and explicitly leaves `remount_authorized=false`. Schema-v7 journals remain at `recovery_required` because the inspection actor requires schema v8.

`prepare_ext4_workspace()` routes watchdog states through this recovery path. It raises `WorkspaceRecoveryDeferred` while the service is active and `WorkspaceRecoveryRequired` after cleanup/inspection. It also retries `recovery_inspection_intent` after a crash and refuses to treat `recovery_inspected`, `recovery_mount_intent`, or `recovery_mounted` as a prepared workspace. The recovery-remount actor is **not automatically invoked**: remount is held until write-freeze, snapshot, and finalization orchestration can follow it safely.

**Process-crash coverage:** `tests/test_watchdog_interrupted_expiry_crash.py` kills child processes with `os._exit()` while using the real journal and lifecycle lock. It covers the first systemd proof, candidate-stop intent, candidate quiescence side effect, candidate-stopped transition, unmount intent, unmount side effect before journalization, unmount journalization, lease-stop intent, lease-stopped transition, and the final `recovery_required` transition. Retry assertions verify durable state, idempotent continuation, and preservation of the non-success boundary. Systemd/candidate/unmount effects in this matrix are injected; the Linux workflow separately verifies the real successful integration path.

**Verification on exact code HEAD `f07475d73be11ae2e0ee469da3f3b1498b9a85c7`:**
- Validate standard [#47795740001](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47795740001) — SUCCESS; **600 tests passed, 10 skipped**.
- Windows finalization fail-closed job — SUCCESS.
- Linux sandbox probe [#47795739892](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47795739892) — SUCCESS, including live systemd, loop-device, ext4 workspace controller, watchdog expiry, and durable workspace cleanup probes.

**Still unfinished:** recovery-remount integration; write freeze, durable snapshot, restore/publication, and complete cleanup integration; full lifecycle crash matrix. Workspace quotas remain disabled. PR #13 remains Draft/unmerged; `main` is unchanged.


### State-driven recovery orchestration checkpoint — 2026-12-07

**Implementation:** `scripts/recovery_orchestrator.py::recover_workspace_to_completion()` now coordinates the existing schema-v8 recovery actors without taking an outer lifecycle lock. Before every dispatch it reads the durable journal; after the actor returns it requires both the actor result and a fresh journal read to report the exact expected next state. It routes all documented inspection, remount, freeze/snapshot, unmount/detach, restore/publication, and cleanup intent boundaries to their owning actor. The terminal `complete` state invokes cleanup's read-only verification path.

**Failure and resume behavior:** actor exceptions propagate and stop the sequence; mismatched results, missing durable progress, malformed/wrong-run journals, and unknown states fail closed. The orchestrator resumes from the current durable stage rather than replaying earlier actors. It reports recovery completion only at `complete`, explicitly returns `workspace_ready=false` and `quota_enabled=false`, and does not change the generic runner's prepare/finalize path.

**Tests:** `tests/test_recovery_orchestrator.py` adds eight tests covering the complete actor order, resume without repeating completed stages, actor failure propagation, no-progress rejection, wrong actor result, unknown state, invalid schema/run journal, and missing durable journal progress.

**Verification on exact code HEAD `bf8a80faad4a743fb0540c802a8dfb6e8489fbc1`:**
- Validate standard [#47799483797](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47799483797) — SUCCESS; **608 tests passed, 10 skipped**. Python compilation, documentation validation, installer/benchmark checks, consumer acceptance tests, and consumer-project unit tests passed.
- Windows finalization locking/fail-closed job — SUCCESS.
- Linux sandbox probe [#47799483613](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47799483613) — SUCCESS, including live systemd, loop/ext4, watchdog, production controller, durable workspace cleanup, and bounded-tmpfs probes. Its separate full-suite step was skipped by PR configuration; the complete 608-test run is from Validate standard.

**Remaining boundary:** this is an explicit orchestration entry point, not yet wired into `prepare_ext4_workspace()` or the generic benchmark runner. The full privileged recovery sequence and process-crash/re-entry matrix across every actor boundary remain unverified. No workspace quota is enabled; PR #13 remains Draft and unmerged; `main` is unchanged.
