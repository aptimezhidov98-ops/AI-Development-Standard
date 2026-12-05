# Production watchdog expiry actor contract

**Status:** implementation contract; no production watchdog expiry actor is claimed by this document.
**Scope:** schema-v7 lease-arm race and schema-v6/v7 candidate lifecycle compatibility. This contract does not enable workspace quota or claim end-to-end recovery.

## 1. Existing implementation boundaries

The following primitives already exist and must be reused rather than duplicated:

- `ext4_workspace_helper.lifecycle_session(...)` and `LifecycleSession` provide the shared per-run lock and durable compare-and-transition journal.
- Schema v7 persists the exact deterministic lease pair in `lease_arm_intent` before invoking systemd. The v7 graph permits `lease_arm_intent → watchdog_expiry_intent`.
- The v6/v7 candidate graph already provides `watchdog_candidate_stop_intent → watchdog_candidate_stopped`. `quiesce_candidate_scope(...)` requires this durable intent and independently verifies the exact candidate cgroup is empty.
- `_unmount_image_and_record_at(...)` accepts only `watchdog_unmount_intent`, verifies the exact latest mount generation in the recorded namespace, unmounts only that mount, verifies target vacancy, and records `watchdog_unmounted`.
- The existing terminal watchdog tail is `watchdog_unmounted → watchdog_lease_stop_intent → watchdog_lease_stopped → recovery_required`.

The general `inspect_systemd_lease()` remains an ownership/configuration inspector, not proof of expiry, and the general `quiesce_systemd_lease()` may stop the service; the production actor must not use that general quiescer from inside its own service.

A first, independently testable proof layer now exists in `systemd_lease.py`:

- `inspect_fired_watchdog_invocation()` additionally requires nonzero `LastTriggerUSecMonotonic`, exact service `MainPID`, and exact 32-hex `InvocationID` matching the process environment, alongside the existing unit, command, root, cgroup, trigger, and pending-job checks.
- `stop_watchdog_timer_for_current_invocation()` revalidates that proof, stops only the exact timer, and independently confirms that the timer is inactive while the same service MainPID and InvocationID remain active.

These are reusable runtime primitives, not the production expiry actor. They do not yet persist journal transitions, quiesce the candidate scope, unmount ext4, or provide crash reconciliation.

## 2. Required proof that the timer fired

Before recording expiry intent or performing cleanup, the actor must independently inspect the exact journal-derived timer/service pair.

The inspection must establish all of the following:

1. The timer and service IDs equal the immutable lease identity derived from the journal run ID/token.
2. The reciprocal `Triggers` / `TriggeredBy` relationship, service executable, complete argv, root User/Group, and service ControlGroup match the journal-bound watchdog command. The service must also expose `RefuseManualStart=yes`; the v7 lease creator sets and independently reads back this property so the service cannot be started explicitly outside its timer-triggered activation path.
3. The timer is configured with `RemainAfterElapse=yes`, so systemd retains the elapsed transient timer unit and its properties while the service is running. The timer exposes a valid, non-zero `LastTriggerUSecMonotonic`; parse strictly and reject missing, malformed, zero, or ambiguous values. Do not infer a trigger from the service invocation if the timer unit has already been garbage-collected.
4. The service is active and its `MainPID` equals the watchdog process PID. The service invocation identity must also match the systemd-provided invocation identity where available; a direct invocation of the script is not sufficient proof.
5. No pending start/stop job exists for either exact unit.

An inactive timer alone, an active service alone, an argv match alone, or a successful `systemctl` exit is not proof that the recorded timer fired. A missing property, unit mismatch, unexpected process identity, or pending job is an ambiguous state and must fail closed without unmounting.

The timer's last-trigger observation must be captured before the timer is stopped. A later reconciliation may rely on the durable `watchdog_expiry_intent` plus fresh exact-unit observations; it must never infer that a timer fired merely because the service is currently running.

## 3. Normative actor order

The actor is schema-v7-only when entering from `lease_arm_intent`; the already-existing schema-v6/v7 candidate and watchdog states remain separately validated. It must acquire one `lifecycle_session` and hold that same lock through the complete operation.

1. Read and validate the journal under the lock. Accept only `lease_armed` or schema-v7 `lease_arm_intent`, plus explicitly supported watchdog-intent states used for crash reconciliation. Derive the lease and candidate identities from the immutable journal; do not accept caller-supplied unit names, PIDs, cgroup paths, mount IDs, or workspace paths.
2. Prove the exact timer fired and the current process is the MainPID of the exact watchdog service invocation. Reject pending jobs and all identity ambiguity.
3. Persist `watchdog_expiry_intent` and verify durable readback **before any cleanup side effect**. This transition is allowed from `lease_armed`, `lease_arm_intent`, and the existing candidate stop-intent/stopped race states. It must not be synthesized from an unverified invocation.
4. Stop only the exact recorded timer unit. Do not stop, kill, or otherwise terminate the service that is currently executing the actor. Independently re-read the exact timer runtime state and pending-job list. Require timer inactivity and no pending job while proving that the current service process is still the expected MainPID.
5. If immutable candidate identity exists, persist `watchdog_candidate_stop_intent`, verify readback, call the existing `quiesce_candidate_scope`, then persist `watchdog_candidate_stopped` only after its independent empty-cgroup proof. Re-run the proof even if an earlier normal path had recorded `candidate_stopped`; the candidate may have restarted or raced expiry. If no candidate identity exists, skip only this candidate-specific branch.
6. Persist `watchdog_unmount_intent` and verify readback. Call the existing `_unmount_image_and_record_at` with the workspace path taken from the journal and the same held session. Do not call a public wrapper that reacquires the lock. The helper must prove exact latest mount generation, recorded mount namespace, loop-backed source fingerprint, successful unmount, same-namespace absence, and target vacancy before recording `watchdog_unmounted`.
7. Persist `watchdog_lease_stop_intent` and verify readback. Return normally from the watchdog service. **Do not stop the service from inside itself.** The actor must not claim `watchdog_lease_stopped` or `recovery_required` while its own service is still active.
8. A separate controller/reconciliation operation, after the service process has exited, independently verifies the exact service inactive, timer inactive, and no pending jobs; only then may it record `watchdog_lease_stopped → recovery_required`. This is a separate recovery/reconciliation boundary, not part of the in-service actor.

For a run without candidate identity, the existing legal graph permits `watchdog_expiry_intent → watchdog_unmount_intent`. For a run with candidate identity, the actor must pass through `watchdog_candidate_stop_intent → watchdog_candidate_stopped → watchdog_unmount_intent`. Do not bypass these edges or alter v5/v6 validation to make the actor easier to implement.

## 4. Crash and retry rules

| Interruption point | Durable state expected | Safe retry rule |
|---|---|---|
| Before expiry intent | `lease_armed` / `lease_arm_intent` | Re-prove timer firing and service invocation from fresh systemd observations; do not infer expiry |
| After expiry intent, before timer stop | `watchdog_expiry_intent` | Revalidate exact pair and fired-timer evidence; stop only the exact timer |
| After timer stop, before candidate intent | `watchdog_expiry_intent` | Confirm exact timer inactive/no jobs and current watchdog service identity; continue |
| During candidate quiescence | `watchdog_candidate_stop_intent` | Re-run exact candidate observer/quiescer; preserve intent on failure |
| After candidate stop, before unmount intent | `watchdog_candidate_stopped` | Re-prove candidate scope empty, then persist unmount intent |
| After unmount intent, before/during unmount | `watchdog_unmount_intent` | Reuse the existing exact-generation unmount helper; its absence/vacancy reconciliation must not unmount a different generation |
| After unmount, before lease-stop intent | `watchdog_unmounted` | Confirm mount pointer is null and exact mount remains absent; persist lease-stop intent |
| After lease-stop intent, before service exit | `watchdog_lease_stop_intent` | Service exits normally; an external reconciler verifies inactivity before advancing |
| After service exit, before terminal journal transition | `watchdog_lease_stop_intent` | External reconciler verifies exact units and no jobs, then advances to `watchdog_lease_stopped` and `recovery_required` |

At every stage, unexpected pending jobs, partial unit pairs, changed invocation identity, candidate scope uncertainty, changed mount namespace, a different mount generation, or a non-vacant target must block. No broad process cleanup, PID matching, unit-name globbing, automatic adoption of orphan mounts, or workspace deletion is permitted.

## 5. Required tests before implementation is considered complete

### Unit tests

- Timer `RemainAfterElapse` absent/no/yes, and last-trigger property absent, zero, malformed, duplicate, or valid.
- Service `RefuseManualStart` absent/false; explicit `systemctl start` of the service must be rejected while timer activation remains valid.
- Exact timer/service IDs, reciprocal trigger relationship, ExecStart argv, root identity, MainPID, invocation identity, and ControlGroup mismatch.
- Service active but timer never fired; timer inactive with no trigger proof; stale/ambiguous trigger; pending start/stop jobs.
- Actor refuses direct script invocation when MainPID/invocation identity does not match.
- Actor persists expiry intent before the first systemctl stop or filesystem side effect.
- Actor stops only the exact timer and never issues a stop for its own service.
- Candidate absent, candidate running, candidate already stopped, candidate stop intent retry, detached descendant, and failed/ambiguous cgroup observation.
- Exact unmount intent/readback, exact mount generation, already-absent crash retry, occupied target, replaced mount, changed namespace, and journal-write failure.
- Service exit boundary: actor ends at `watchdog_lease_stop_intent`; only an external reconciler may record service-stopped/recovery-required.
- Repeated actor/reconciler calls are idempotent and do not duplicate transitions or cleanup effects.
- Schema v5 rejects all v6/v7-only states; schema v6 rejects `lease_arm_intent`; existing v5/v6 tests remain unchanged.

### Privileged Ubuntu 24.04 integration

Use a real transient systemd timer/service pair and a real ext4 loop mount. Prove timer trigger observation, service MainPID/invocation binding, timer-only stop, candidate descendant quiescence, exact-generation unmount, normal watchdog service exit, and independent post-exit reconciliation. Inject process termination at every durable-intent/side-effect boundary. The test must not use a shell-only watchdog cleanup as evidence that the production actor works.

## 6. Completion gate

The actor is not complete until focused tests, the full repository suite, the privileged live integration, and both PR workflows pass on the same exact new HEAD. Until then, controller recovery, crash-safe snapshot/restore, end-to-end recovery, and workspace quota remain unimplemented/disabled.


Implementation note: `RefuseManualStart=yes` is a systemd unit safety property. It denies explicit manual activation while allowing indirect activation through a dependency/trigger. See the [systemd.unit documentation](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html#RefuseManualStart=).
