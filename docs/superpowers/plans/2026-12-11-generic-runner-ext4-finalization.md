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

1. **Trusted boundary:** all privileged lifecycle operations remain behind the installed root-owned helper. Never execute checkout-controlled Python as root. The helper derives storage paths from the validated run ID; requests must not accept caller-selected paths, commands, executable names, cleanup targets, tokens, or shell fragments.
2. **Exact identity:** every operation re-reads and validates the schema-v8 journal, immutable workspace/image/loop/mount/lease identities, and the exact mount generation. Public responses never expose the run token.
3. **Acceptance process ownership:** acceptance and its descendants must run in a deterministic, journal-bound process scope. A random PID-derived systemd scope that is not recorded in the journal is insufficient: watchdog/re-entry must be able to identify and quiesce the exact process tree before unmounting.
4. **No watchdog race:** candidate/acceptance scope emptiness must be independently verified. Watchdog timer cancellation must use the existing external-recovery contract: never stop an active watchdog service; release lifecycle locks and retry if the service is active. If the watchdog has taken over, switch to recovery orchestration and never report `HARNESS_PASS`.
5. **Exactly-once acceptance:** persist a durable acceptance-start intent before launching acceptance. A crash after that point must never cause acceptance to be launched again. If its result was not durably recorded, preserve the ambiguity, mark the run blocked, and continue only the safe resource-recovery path.
6. **Ordered normal finalization:** candidate scope stop/empty verification → watchdog lease stop and quiescence → freeze/write barrier and verified snapshot → exact unmount → loop detach → restore/publication and identity verification → ordered cleanup (namespace witness last).
7. **Evidence commit point:** evidence files and manifest must be durable and verified before terminal `run.json` is atomically published. `HARNESS_PASS` is unreachable before the entire resource lifecycle and evidence verification complete.
8. **Crash/re-entry:** every durable boundary must be retryable without repeating acceptance or destructive operations, and without inferring success from a missing/ambiguous artifact.
9. **Compatibility:** when ext4 settings are absent, preserve the existing ordinary-directory behavior. Keep shipped profiles unchanged and quotas disabled.

## Implementation sequence

### E1 — Contract and TDD coverage
- Add tests for a normal-finalization coordinator driven only by durable journal state.
- Cover exact actor order, state verification after each actor, no-progress/wrong-state responses, unknown states, and watchdog takeover.
- Add process-death/re-entry tests around every coordinator hand-off. Reuse existing actor-level process-crash suites.
- Add explicit tests proving acceptance intent prevents a second acceptance launch after a crash, including the ambiguous-result case.
- Test a deterministic finalizer scope distinct from the candidate-agent scope, bound to the exact run identity and visible to watchdog/re-entry. Reject unrelated, reused, missing, or ambiguous scopes. Retain all existing schema-v5 through v8 fixtures unchanged.
- Add protocol and dispatcher tests for each new allowlisted operation, exact request fields, redacted response fields, and fail-closed unsupported operations.

### E2 — Trusted helper lifecycle API
- Extend the strict helper protocol and dispatcher with only the minimum operations needed to derive/validate the finalizer scope and run normal finalization. Add a narrowly anchored systemd-scope launch authorization only if required; it must invoke a fixed wrapper and run the acceptance command strictly as the unprivileged caller, never as root. Do not authorize arbitrary root commands.
- Load only the required modules from the already verified root-owned installation tree.
- Extend the Debian package's trusted module allowlist and packaging tests for any new root-owned module.
- Keep the existing fixed sudo command; do not broaden sudoers to arbitrary executables or arguments.

### E3 — Normal finalization coordinator
- Implement a dedicated normal-finalization coordinator over the existing schema-v8 journal and actors.
- Reconcile the candidate-agent scope and the separate final-acceptance scope independently. Derive the finalizer scope from the journal identity, check that it is unused before launch, and ensure watchdog expiry quiesces it before unmount. Do not treat candidate-scope emptiness as proof that runner-owned acceptance subprocesses have stopped. Persist the one-way acceptance intent in protected runner evidence before launch; if the result is missing on re-entry, never rerun acceptance and never report `HARNESS_PASS`.
- Stop the watchdog timer only through the existing race-aware external-recovery operation. If the service is active, return a bounded deferred result with no lifecycle lock held; retry from a fresh journal read.
- Detect watchdog takeover and hand off to the existing recovery orchestrator.
- Resume only from supported durable states. Unknown or contradictory states remain blocked and preserve resources.

### E4 — Generic Runner integration
- Keep the one-way `FINALIZING` marker before candidate-controlled acceptance.
- Run acceptance in the journal-bound scope while the exact ext4 mount remains verified.
- Persist the acceptance outcome before requesting resource finalization.
- On re-entry, never launch acceptance again. If the outcome is missing or ambiguous, do not fabricate one and do not report `HARNESS_PASS`.
- Generate and verify terminal evidence only after the normal lifecycle coordinator reports durable `complete`.
- Preserve the existing non-ext4 finalization path and Windows fail-closed behavior.

### E5 — Verification and handoff
- Run focused tests, the full CI workflow, inspect the complete diff, and verify CI on the exact final PR HEAD.
- Update `PROJECT_STATUS.md` and this plan with exact PR/commit/run IDs and verified results.
- Prepare (but do not dispatch) privileged live acceptance. Stop before any new privileged live run until the owner gives separate explicit authorization.
- Do not merge the PR or enable quotas without separate authorization.

## Gate E completion contract

Gate E is complete only when the normal finalization path is integrated end-to-end, focused and process-crash/re-entry tests pass, full CI is green on the exact PR HEAD, the full diff is reviewed, and `HARNESS_PASS` is demonstrably unreachable before durable `complete` plus final evidence publication. Preparing a privileged workflow is not the same as running it. Gate F remains separate.
