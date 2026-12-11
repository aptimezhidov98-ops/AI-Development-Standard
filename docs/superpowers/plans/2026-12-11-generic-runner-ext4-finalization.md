# Gate E — Generic Runner normal finalization and recovery integration

**Date:** 2026-12-11  
**Base:** `main` at `b1b2756d1e0c29bc1633e85079c5df1de7ae758a`  
**Implementation branch:** `feat/gate-e-normal-finalization`  
**Scope:** Gate E only. Gate F acceptance and any privileged live execution remain separate.

## Goal

Integrate the schema-v8 ext4 normal lifecycle with Generic Runner `finalize()` without weakening the existing trusted-helper boundary or the fail-closed behavior for ordinary workspaces. A run may report `HARNESS_PASS` only after acceptance succeeded, the exact workspace was snapshotted, unmounted and detached, restored, all recovery artifacts were cleaned in the required order, and the final evidence was independently verified and atomically published.

Permanent ext4 quotas remain disabled. Shipped profiles remain unchanged.

## Confirmed repository baseline

- `main` HEAD: `b1b2756d1e0c29bc1633e85079c5df1de7ae758a`.
- No open PRs at the start of Gate E.
- Gate D acceptance run `48752452706`: SUCCESS on the exact main HEAD.
- Main validation run `48747333117`: SUCCESS on the exact main HEAD.
- Existing normal lifecycle actors and their process-crash tests are present:
  - `recovery_freeze_snapshot.freeze_and_snapshot_recovery_workspace`
  - `recovery_unmount_detach.unmount_and_detach_recovery_workspace`
  - `recovery_restore_publish.restore_and_publish_recovery_workspace`
  - `recovery_cleanup.cleanup_recovery_artifacts`
- The actors already understand normal states (`lease_stopped`, `snapshot_verified`, `loop_detached`, `workspace_restored`, `cleanup_intent`, `complete`). Their existing crash/re-entry tests must be reused, not duplicated.
- The current `recovery_orchestrator` is recovery-only: it starts from recovery states and includes remount. Normal finalization needs a separate state-driven coordinator; it must not run recovery remount stages on a healthy normal mount.
- The current Generic Runner finalizer rejects ext4 settings, runs acceptance directly, and can publish terminal evidence without the ext4 normal lifecycle.
- The root-owned helper protocol currently accepts only `prepare` and `inspect`; the dispatcher and public response schema are similarly limited.

## Required invariants

1. **Trusted boundary:** all privileged lifecycle operations remain behind the installed root-owned helper. Never execute checkout-controlled Python as root. The helper derives storage paths from the validated run ID; requests must not accept caller-selected paths, commands, executable names, cleanup targets, tokens, or shell fragments. The unprivileged Generic Runner may start only the exact root-helper-derived scope unit around the fixed acceptance adapter; the adapter and all candidate-controlled commands execute as the invoking unprivileged user. The outer runner remains unprivileged and is tracked until all workspace reads and evidence work are finished.
2. **Exact identity:** every operation re-reads and validates the schema-v8 journal, immutable workspace/image/loop/mount/lease identities, and the exact mount generation. Public responses never expose the run token.
3. **Finalizer process ownership:** acceptance and its descendants run in one deterministic, run-bound systemd scope. The unprivileged outer Generic Runner process is recorded separately as the launcher and remains the owner of all subsequent workspace reads and evidence work. Watchdog must quiesce the exact acceptance scope and prove the outer launcher PID/start-time/UID identity has exited before unmounting. A random PID-derived scope is insufficient. Bind launch to a root-owned, run-token-authenticated intent record containing the exact scope unit and independently captured launcher identity. If the scope is not yet visible or the launcher is still alive, watchdog returns a deferred result, releases the lifecycle lock, and retries from a fresh journal read; it must never assume an absent scope means no launch is pending.
4. **No watchdog race:** candidate/acceptance scope emptiness must be independently verified. Watchdog timer cancellation must use the existing external-recovery contract: never stop an active watchdog service; release lifecycle locks and retry if the service is active. If the watchdog has taken over, switch to recovery orchestration and never report `HARNESS_PASS`.
5. **Exactly-once acceptance:** persist a durable root-owned finalization-launch intent before starting the scoped worker, and persist the one-way acceptance-start intent before running candidate-controlled acceptance. A crash after either intent must never cause acceptance to be launched again. If the result was not durably recorded, preserve the ambiguity, mark the run blocked, and continue only the safe resource-recovery path.
6. **Ordered normal finalization:** candidate scope stop/empty verification → watchdog lease stop and quiescence → freeze/write barrier and verified snapshot → exact unmount → loop detach → restore/publication and identity verification → ordered cleanup (namespace witness last).
7. **Evidence commit point:** evidence files and manifest must be durable and verified before terminal `run.json` is atomically published. `HARNESS_PASS` is unreachable before the entire resource lifecycle and evidence verification complete.
8. **Crash/re-entry:** every durable boundary must be retryable without repeating acceptance or destructive operations, and without inferring success from a missing/ambiguous artifact.
9. **Compatibility:** when ext4 settings are absent, preserve the existing ordinary-directory behavior. Keep shipped profiles unchanged and quotas disabled.

## Implementation sequence

### E1 — Contract and TDD coverage
- Add tests for a normal-finalization coordinator driven only by durable journal state.
- Cover exact actor order, state verification after each actor, no-progress/wrong-state responses, unknown states, and watchdog takeover.
- Add coordinator-interruption/re-entry tests after each durable actor commit to prove already committed stages are skipped. Reuse the existing fork-based actor-level process-crash suites to verify true abrupt process death and watchdog recovery.
- Add explicit tests proving acceptance intent prevents a second acceptance launch after a crash, including the ambiguous-result case.
- Test a deterministic finalizer scope distinct from the candidate-agent scope, bound to the exact run identity and visible to watchdog/re-entry. Reject unrelated, reused, missing, or ambiguous scopes. Retain all existing schema-v5 through v8 fixtures unchanged.
- Add protocol and dispatcher tests for each new allowlisted operation, exact request fields, redacted response fields, and fail-closed unsupported operations.

### E2 — Trusted helper lifecycle API
- Extend the strict helper protocol and dispatcher with only the minimum operations needed to create/read/update the root-owned finalizer launch-intent record and run normal finalization. The record must bind run ID, token digest, exact derived scope unit, launcher PID/start-time/UID, and one-way state transitions. Add only a narrowly anchored authorization for the fixed finalizer scope launcher if required; the worker and acceptance command must run strictly as the unprivileged caller, never as root. Do not authorize arbitrary root commands.
- Load only the required modules from the already verified root-owned installation tree.
- Extend the Debian package's trusted module allowlist and packaging tests for any new root-owned module.
- Keep the existing fixed sudo command; do not broaden sudoers to arbitrary executables or arguments.

### E3 — Normal finalization coordinator
- Implement a dedicated normal-finalization coordinator over the existing schema-v8 journal and actors.
- Reconcile the candidate-agent scope and the separate finalizer scope independently. Derive the finalizer scope from the journal identity, check that it is unused before launch, and persist the root-owned launch intent atomically under the lifecycle lock. Run the entire finalization worker in that scope; do not create a detached nested acceptance scope. Watchdog expiry must quiesce the exact scope and prove the launcher identity is gone before unmount. Do not treat candidate-scope emptiness as proof that runner-owned finalization has stopped. Persist the one-way acceptance intent in protected runner evidence before acceptance; if the result is missing on re-entry, never rerun acceptance and never report `HARNESS_PASS`.
- Stop the watchdog timer only through the existing race-aware external-recovery operation. If the service is active, return a bounded deferred result with no lifecycle lock held; retry from a fresh journal read.
- Detect watchdog takeover and hand off to the existing recovery orchestrator.
- Resume only from supported durable states. Unknown or contradictory states remain blocked and preserve resources.

### E4 — Generic Runner integration
- Keep the one-way `FINALIZING` marker before candidate-controlled acceptance.
- Run acceptance and all of its descendants in the journal-bound scope while the exact ext4 mount remains verified. Keep the outer launcher PID recorded and alive while it performs post-acceptance workspace inspection, evidence construction, and the trusted-helper lifecycle handoff. Watchdog must not unmount until both the scope is empty and this launcher identity is gone.
- Persist the acceptance outcome before requesting resource finalization.
- On re-entry, never launch acceptance again. If the outcome is missing or ambiguous, do not fabricate one and do not report `HARNESS_PASS`.
- Generate and verify terminal evidence only after the normal lifecycle coordinator reports durable `complete`.
- Preserve the existing non-ext4 finalization path and Windows fail-closed behavior.

### E5 — Verification and handoff
- Run focused tests, the full CI workflow, inspect the complete diff, and verify CI on the exact final PR HEAD.
- Update `PROJECT_STATUS.md` and this plan with exact PR/commit/run IDs and verified results.
- Prepare (but do not dispatch) privileged live acceptance. Stop before any new privileged live run until the owner gives separate explicit authorization.
- Do not merge the PR or enable quotas without separate authorization.

## Implementation checkpoint — 2026-12-11 (updated)

- PR #27 remains Draft/open and unmerged; branch `feat/gate-e-normal-finalization`; base `main` at `b1b2756d1e0c29bc1633e85079c5df1de7ae758a`.
- Latest verified PR HEAD before this documentation sync: `b4b19c90fef43b6c354fbb523454a8cd0b64f6a6`.
- Required CI run `48792571658` (#1561): **SUCCESS** on that exact HEAD. Linux validation and Windows finalization-lock jobs both completed successfully.
- Security review found that an `O_EXCL` failure during duplicate launch-intent creation could unlink the pre-existing one-way intent. The exception cleanup now removes only the same inode created by the current invocation; a regression test verifies the existing file's exact bytes survive duplicate creation.
- Removed the 30-second caller timeout from the normal-finalization lifecycle budget: the trusted `finalize` helper request now has a separate 6-hour ceiling so large ext4 snapshot/restore operations are not killed by the short request timeout used for inspect/intent operations. Added a regression test for the exact timeout.
- Hardened watchdog quiescence of the untrusted finalizer scope: send `SIGKILL` to all processes in the exact run-bound scope before stopping the unit, then independently verify empty/inactive state. The regression test asserts the exact-scope `kill` precedes `stop`.
- Fixed coordinator re-entry when no candidate exists and the durable journal is already `lease_stopped`. Coordinator tests simulate an interruption after lease stop and after each normal actor commit (snapshot, unmount, restore, cleanup), then verify that a subsequent call skips committed stages and resumes only the remaining stages. Abrupt process-death behavior is covered separately by the fork-based watchdog recovery suite.
- Updated `docs/benchmark-runs/PRIVILEGED-WORKSPACE-HELPER-INSTALL.md` to reflect the actual protocol-v1 allowlist (`prepare`, `inspect`, `finalizer_intent`, `finalize`) and document the narrow run-bound finalization contract; the previous text incorrectly claimed that `finalize` was not exposed.
- CI success does not close Gate E: full diff/security sign-off and privileged Gate E acceptance remain outstanding.
- Integrated the schema-v8 normal-finalization path into Generic Runner and the trusted helper protocol: durable root-owned finalizer launch intent, run-bound deterministic systemd scope, acceptance execution inside that scope, one-way FINALIZING/re-entry protection, coordinator-driven lifecycle handoff, deferred/watchdog recovery handling, and terminal evidence publication only after lifecycle completion.
- Acceptance outcome is persisted before lifecycle handoff; prepared evidence is re-hashed after acceptance to detect mutation. Ambiguous acceptance/re-entry fails closed and cannot be promoted to HARNESS_PASS.
- PR diff at this checkpoint: 23 files. Reviewed the critical Generic Runner, trusted helper/protocol, coordinator, watchdog, finalizer scope/launch-intent, packaging and regression-test changes. This is a focused security review, not yet the final complete diff sign-off.
- Gate E remains **incomplete**: finish the full diff/security review and prepare the separate privileged acceptance handoff. No privileged live acceptance was dispatched, no PR merge was performed, no persistent ext4 quotas were enabled, and shipped profiles remain unchanged.
- Next: complete the remaining diff review, prepare the privileged acceptance workflow, then stop for explicit owner authorization before dispatch. No privileged live acceptance, merge, or persistent quota change has occurred.

## Gate E completion contract

Gate E is complete only when the normal finalization path is integrated end-to-end, focused and coordinator-interruption/re-entry tests and fork-based watchdog process-crash tests pass, full CI is green on the exact PR HEAD, the full diff is reviewed, and `HARNESS_PASS` is demonstrably unreachable before durable `complete` plus final evidence publication. Preparing a privileged workflow is not the same as running it. Gate F remains separate.
