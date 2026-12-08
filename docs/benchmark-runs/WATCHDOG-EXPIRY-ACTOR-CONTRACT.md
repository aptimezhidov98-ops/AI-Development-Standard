# Production watchdog expiry actor contract

**Status:** the in-service watchdog expiry actor, external interrupted-expiry reconciler, exact timer-only quiescence, controller recovery routing, and schema-v8 recovery inspection are implemented and passed unit/live validation on PR #13 at code HEAD `f07475d73be11ae2e0ee469da3f3b1498b9a85c7`. Recovery remount and snapshot/finalization remain staged; workspace quota is not enabled.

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

The external controller reconciliation path is implemented:

- `watchdog_recovery.reconcile_interrupted_watchdog_expiry()` validates the exact journal identity and resumes durable candidate/unmount intents;
- `systemd_lease.stop_watchdog_timer_for_external_recovery()` verifies the exact run-bound command and timer/service relationship;
- if the service is active, recovery defers and does not stop it;
- if the timer is active while its service is inactive, recovery stops only that exact timer and rechecks service state and pending jobs;
- if the service races into active state during timer stop, recovery defers without stopping the service;
- `ext4_workspace_controller.recover_interrupted_watchdog_expiry()` invokes this under global ownership-lock → per-run-lock order and supplies the exact watchdog command identity.

After watchdog cleanup reaches `recovery_required`, the controller releases both locks before invoking the schema-v8 recovery-inspection actor. Successful inspection records `recovery_inspected` and keeps `remount_authorized=false`. Schema-v7 journals remain at `recovery_required` because the inspection actor requires schema v8.

`prepare_ext4_workspace()` automatically routes watchdog states through recovery. It raises `WorkspaceRecoveryDeferred` while the service is active and `WorkspaceRecoveryRequired` after cleanup/inspection. It retries an interrupted `recovery_inspection_intent` and refuses to treat `recovery_inspected`, `recovery_mount_intent`, or `recovery_mounted` as a prepared workspace. The recovery-remount actor is not automatically invoked until write-freeze, snapshot, and finalization orchestration can follow it safely.

A watchdog-unmounted workspace is not equivalent to a normally finalized workspace: no verified snapshot is implied. Never jump directly to loop detach, workspace restore, `complete`, or `HARNESS_PASS`. Never delete the only backing image or journal during watchdog cleanup.

## 5. Verification evidence

On exact code HEAD `f07475d73be11ae2e0ee469da3f3b1498b9a85c7`:

- `tests/test_watchdog_expiry.py` covers in-service expiry, external timer-only quiescence handoff, deferred behavior while the service is active, and fail-closed behavior for invalid command identity.
- `tests/test_systemd_lease.py` covers exact timer-only stop, service-active deferral, service-start race during timer stop, already-inactive and garbage-collected unit pairs, pending jobs, wrong service command, and timer-stop failure.
- `tests/test_watchdog_interrupted_expiry_crash.py` kills child processes at ten durable/side-effect boundaries and verifies safe retry using the real journal and lifecycle lock.
- `tests/test_ext4_workspace_controller.py` verifies lock release before recovery inspection, schema-v8 inspection handoff, retry of interrupted inspection, and non-ready behavior for every recovery handoff state.
- `tests/test_watchdog_expiry_live.py` and the Linux workflow exercise the production watchdog with real transient systemd units, an ext4 loop mount, and candidate-scope cleanup.
- Validate standard [#47795740001](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47795740001) — SUCCESS; **600 tests passed, 10 skipped**.
- Windows finalization fail-closed job — SUCCESS.
- Linux sandbox probe [#47795739892](https://github.com/aptimezhidov98-ops/AI-Development-Standard/actions/runs/47795739892) — SUCCESS, including live systemd/ext4 controller and watchdog cleanup integration.

## 6. Completion gate

The in-service watchdog expiry actor, external interrupted-expiry reconciler, timer-only quiescence, automatic controller recovery routing, schema-v8 recovery inspection, focused process-crash matrix, and privileged live probes are verified on the stated HEAD. The broader ext4 workspace lifecycle is not complete until recovery remount, write freeze, durable snapshot/restore/publication, and the full lifecycle crash matrix pass on the same exact PR HEAD. Shipped workspace quota remains disabled.

Implementation note: `RefuseManualStart=yes` denies explicit manual activation while allowing indirect activation through a dependency/trigger. See the [systemd.unit documentation](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html#RefuseManualStart=).
