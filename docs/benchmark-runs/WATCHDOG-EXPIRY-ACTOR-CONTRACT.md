# Production watchdog expiry actor contract

**Status:** the journal-bound watchdog expiry actor is implemented and passed privileged live integration on PR #13 at code HEAD `45d2770d6fb58248632643453e39d7190a8534d1`. The actor is not yet wired into the generic runner's complete prepare/finalize/recovery lifecycle. This does not enable workspace quota or claim end-to-end recovery.

## 1. Implemented building blocks

- `ext4_workspace_helper.lifecycle_session(...)` and `LifecycleSession` provide one shared per-run lock and durable compare-and-transition journal.
- Schema v7 persists the exact deterministic timer/service pair in `lease_arm_intent` before invoking systemd. The v7 graph permits the watchdog-expiry race from `lease_arm_intent`.
- `systemd_lease.arm_systemd_lease(...)` and `reconcile_systemd_lease_arm(...)` create/reconcile only the immutable journal-derived unit pair and independently verify the armed state.
- `candidate_process_scope.quiesce_candidate_scope(...)` requires durable candidate stop intent and independently verifies the exact candidate cgroup is empty.
- `ext4_workspace_helper._unmount_image_and_record_at(...)` accepts only `watchdog_unmount_intent`, verifies the exact latest mount generation in the recorded namespace, unmounts only that mount, verifies target vacancy, and records `watchdog_unmounted`.
- `watchdog_expiry._run_watchdog_expiry(...)` holds the same LifecycleSession lock through proof, timer-only stop, candidate quiescence, exact-generation unmount, and durable service-exit intent.
- The in-service actor ends at `watchdog_lease_stop_intent`. It never stops its own service and never claims `watchdog_lease_stopped` or `recovery_required` while it is still executing.

The general `quiesce_systemd_lease()` may stop the service and must not be used by the in-service actor.

## 2. Proof of the exact watchdog invocation

Before recording expiry intent or performing cleanup, `inspect_fired_watchdog_invocation()` independently inspects the exact journal-derived timer/service pair.

The required proof includes:

1. The timer and service IDs equal the immutable lease identity derived from the journal run ID/token.
2. The service is loaded and active; its `MainPID` equals the current watchdog process PID and its 32-hex `InvocationID` equals the systemd invocation identity in the process environment.
3. The service executable and complete argv match the expected watchdog command and exact run ID/token; User/Group are root; ControlGroup matches the exact service unit; `RefuseManualStart=yes`.
4. No pending start/stop job exists for either exact unit.
5. Any trigger environment values that systemd supplies must match the recorded timer and contain a valid positive monotonic timestamp. These environment values are best-effort, not mandatory.

### Transient timer observations

Do not require `RemainAfterElapse=yes`, a nonzero `LastTriggerUSecMonotonic`, or a permanently loaded transient timer. Ubuntu 24.04 / systemd 255 may report `RemainAfterElapse=no`, leave the last-trigger value at zero/unavailable, omit transient-unit relationship/fragment metadata after elapse, or garbage-collect the timer after it fires.

- If the exact timer remains loaded, its ID and runtime state are checked. Any non-empty trigger relationship must name the exact service; any exposed fragment path must be absolute. A positive numeric last-trigger value is corroborating evidence and, when a trigger timestamp is also supplied, must match it.
- If the timer has been garbage-collected, its exact derived unit ID must still be observed with `LoadState=not-found`, `ActiveState=inactive`, and `SubState=dead`. The exact active service invocation remains mandatory.
- Missing best-effort timer metadata is not proof of a mismatch. A non-empty contradictory relationship, unsupported load state, malformed supplied environment value, mismatched service identity, or pending job fails closed.

The primary ownership proof is the exact journal-derived service unit plus its protected active invocation, MainPID, InvocationID, command, root identity, ControlGroup and `RefuseManualStart=yes`. The unique run-bound unit cannot be manually started; the timer is its permitted indirect activation path. A direct invocation of the script is not sufficient proof.

## 3. Actor order

The actor is schema-v7-only when entering from `lease_arm_intent`; the already-existing schema-v6/v7 candidate and watchdog states remain separately validated. It acquires one `lifecycle_session` and holds that same lock through the complete operation.

1. Read and validate the journal under the lock. Derive lease, candidate, and workspace identities from the immutable journal; do not accept caller-supplied unit names, PIDs, cgroup paths, mount IDs, or workspace paths.
2. Prove the exact service invocation and compatible timer firing observation. Reject pending jobs and all identity ambiguity.
3. Persist `watchdog_expiry_intent` and verify durable readback before any cleanup side effect.
4. Stop only the exact recorded timer unit. Do not stop or kill the service that is executing the actor. Revalidate timer inactivity/no pending job and the still-active exact service invocation.
5. If candidate identity exists, persist `watchdog_candidate_stop_intent`, call the exact candidate quiescer, independently inspect the scope again, and persist `watchdog_candidate_stopped` only after proving the cgroup empty. Candidate scope is rechecked even if normal shutdown had already recorded `candidate_stopped`.
6. Persist `watchdog_unmount_intent`. Call the exact-generation unmount helper with the journal-bound workspace path and same held session. The helper verifies mount namespace, mount ID, loop-backed source fingerprint, successful unmount, same-namespace absence, and target vacancy before recording `watchdog_unmounted`.
7. Persist `watchdog_lease_stop_intent` and return normally. The actor does not stop its own service.

For a run without candidate identity, the legal graph permits `watchdog_expiry_intent → watchdog_unmount_intent`. With candidate identity, the actor must pass through `watchdog_candidate_stop_intent → watchdog_candidate_stopped → watchdog_unmount_intent`.

## 4. Retry and recovery boundary

The in-service actor preserves durable intent on interruption and may retry only after fresh exact observations. Candidate quiescence and exact-generation unmount are idempotent under the shared lock. Ambiguous timer/service state, pending jobs, candidate population, namespace change, replacement mount generation, or occupied target blocks cleanup.

The following external controller operation is **not implemented yet**:

- after the watchdog service process exits, independently verify exact service inactive, timer inactive, and no pending jobs;
- only then advance `watchdog_lease_stop_intent → watchdog_lease_stopped → recovery_required`;
- reconcile the exact preserved image/loop identity and mount generations;
- establish a write barrier, create/verify a durable snapshot, and continue the restore protocol.

A watchdog-unmounted workspace is not equivalent to a normally finalized workspace: no verified snapshot is implied. Never jump directly to loop detach, workspace restore, `complete`, or `HARNESS_PASS`. Never delete the only backing image or journal during watchdog cleanup.

## 5. Verification evidence

On exact code HEAD `45d2770d6fb58248632643453e39d7190a8534d1`:

- `tests/test_watchdog_expiry.py` covers lease-armed and lease-arm race entry, candidate quiescence/recheck ordering, no side effects on failed timer proof, durable unmount intent on failure, and the service-exit boundary.
- `tests/test_watchdog_expiry_live.py` passed on privileged Ubuntu 24.04 with a real transient systemd timer/service, real ext4 loop mount, and a real candidate scope containing a detached descendant. It verified timer-only stop, empty candidate cgroup, exact mount-generation unmount, normal watchdog service exit, and preservation of the backing image.
- Linux sandbox probe [#47627586169](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47627586169) — SUCCESS.
- Validate standard [#47627586163](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47627586163) — SUCCESS, including repository/consumer tests and Windows finalization lock.

Not covered by this actor checkpoint: full process-crash injection at every journal/side-effect boundary, external post-exit reconciliation, controller recovery, freeze/snapshot/restore orchestration, generic runner prepare/finalize wiring, end-to-end recovery, and production workspace quota.

## 6. Completion gate

The standalone watchdog expiry actor and its live integration are verified. The broader ext4 workspace lifecycle is not complete until the external controller recovery actor, snapshot/restore integration, and adversarial crash-injection matrix pass on the same exact PR HEAD. Shipped workspace quota remains disabled.

Implementation note: `RefuseManualStart=yes` denies explicit manual activation while allowing indirect activation through a dependency/trigger. See the [systemd.unit documentation](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html#RefuseManualStart=).
