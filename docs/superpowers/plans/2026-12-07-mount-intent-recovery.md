# Exact mount-intent recovery implementation plan

**Date:** 2026-12-07  
**Branch:** `feat/linux-bwrap-runner-integration`  
**Design authority:** `docs/benchmark-runs/EXT4-WORKSPACE-RECOVERY-CONTRACT.md`, sections “Initial mount-intent recovery gate”, “Durable initial-mount namespace witness”, and the 2026-12-07 controller-witness checkpoint.

## Goal

Recover schema-v8 `mount_intent` only when the current process proves it is in the exact mount namespace durably witnessed before the mount side effect. Distinguish an exact mount left by a crashed process from a genuinely vacant target. Never infer that a target is vacant from another namespace. Never stack a mount or arm the watchdog on ambiguous evidence.

## Approaches considered

1. **Extend `mount_image_and_record` with a recovery mode.** Rejected: it currently assumes a vacant target and owns its own lifecycle lock; combining “observe existing mount” and “mount if vacant” there would make its contract broader and blur ordinary mount behavior.
2. **Add a dedicated `mount_intent_recovery` actor.** Selected: it can own the required ownership-lock → per-run-lock order, reuse existing exact loop/image/mount verification primitives, and keep normal mount behavior unchanged.
3. **Add mount namespace data to schema v9.** Rejected: the accepted design deliberately keeps schema v8 and uses the versioned sidecar witness; changing the journal schema would create an unnecessary migration surface.

## Required behavior

- Accept only a valid schema-v8 journal in `mount_intent`; legacy intents without a witness remain operator-review-only.
- Acquire the workspace ownership lock before the per-run lifecycle lock.
- Read and validate the existing witness against run ID/token, mount-intent revision, workspace/image/loop identities, and the current thread's namespace. Never create a missing witness during recovery.
- Revalidate the immutable image and the unique exact loop attachment, including major/minor and backing inode identity.
- Inspect only `/proc/thread-self/mountinfo` after proving the current namespace matches the witness.
- Exactly one matching ext4 mount at the exact target and from the exact loop device: independently observe it, revalidate the loop and namespace, then journal generation 1.
- No mount record at the target: prove the original workspace parent and target device/inode still match, prove the loop attachment is unique, recheck vacancy, then perform the existing fd-pinned mount and independently observe it before journaling generation 1.
- Missing, duplicate, malformed, or mismatched evidence: fail closed without mount, unmount, journal advancement, or lease creation.
- After verified `mounted`, controller resume may proceed through the existing exact systemd lease reconciler: `mounted` arms; `lease_arm_intent` reconciles the exact recorded unit pair; `lease_armed` is read-only and requires active timer, inactive service, and no pending jobs.
- Keep the witness for the lifecycle cleanup actor; do not remove it in this change. Cleanup must later validate it against mount generation 1 and remove it last.
- Keep workspace quotas disabled and PR #13 Draft/unmerged.

## Implementation tasks

1. **[x] RED — focused actor tests.** Add `tests/test_mount_intent_recovery.py` covering exact already-mounted adoption, vacant-target retry, namespace mismatch, missing/legacy witness, wrong source/filesystem/device numbers, duplicate target records, changed workspace/image/loop identity, and no side effects on every rejected case. Add process-death tests at witness validation, mount side effect, observation, and journalization boundaries using a real schema-v8 journal/sidecar and child-process termination.
2. **[x] RED verification.** Commit only the new tests and run the existing Validate standard workflow on this branch. Confirm the new tests fail because the actor/API is absent, not because of test setup errors.
3. **[x] GREEN — dedicated actor.** Add `scripts/mount_intent_recovery.py` with `reconcile_initial_mount_intent(state_dir, run_id, workspace, image, byte_limit, inode_limit, *, dev_root=Path("/dev"), sysfs_root=Path("/sys"), mountinfo_path=Path("/proc/thread-self/mountinfo"), namespace_path=Path("/proc/thread-self/ns/mnt")) -> dict`. Keep both locks for witness validation, evidence inspection, optional mount, independent observation, and one journal append. Close the loop descriptor in all paths.
4. **[x] GREEN — controller integration.** Route existing `mount_intent` through the new actor. Support resuming `mounted`, `lease_arm_intent`, and `lease_armed` using the existing systemd lease APIs and exact read-only inspection; do not recreate or rename lease identities. Keep the existing fresh-prepare path unchanged except for shared final lease handling.
5. **[x] Regression and documentation.** Run focused tests, the complete unittest suite, Linux live integration, and Windows finalization checks. Update the recovery contract and this plan only with behavior confirmed on the final HEAD. Preserve the explicit operator-review boundary for old intents and all fail-closed cases.

## Verification gates

- Every new behavior gets a test before production code; verify the test-only commit fails for the expected missing behavior.
- After implementation, inspect the complete diff and run focused tests plus the full standard CI.
- Linux live integration must complete successfully on the exact new HEAD; a still-running job is not a pass.
- Verify PR #13 head, `main`, all checks, and changed files after the final commit.
- Do not merge PR #13, modify `main`, enable quotas, or remove old branches.


## Confirmed implementation outcome — 2026-12-07

The actor, controller integration, adversarial tests, and documentation checkpoint are implemented. The focused tests now include process death after witness validation, after the mount side effect, after independent observation but before journalization, and after journalization. They also reject wrong filesystem/source/device numbers and duplicate target mounts.

The first live Linux run exposed an unrelated inventory edge case: unused loop devices can have incomplete optional sysfs attributes. The scanner was corrected to consult the kernel attachment status first and skip only devices for which the kernel returns `ENXIO`; attached devices still require complete matching sysfs evidence.

**Code verification at `e7db1b8fe302ff8a8e33a07095b5a426d6f5b34e`:** Validate standard passed (546 tests, 10 skipped); Windows finalization checks passed; the complete Linux sandbox probe passed, including live production ext4 controller/watchdog/recovery cleanup checks. The recovery contract now records these results in its 2026-12-07 checkpoint. A documentation-only follow-up commit is being validated separately.

## Follow-on cleanup witness lifecycle — completed 2026-12-07

- **[x]** Validate the immutable sidecar against `mount_history[0]` (generation 1), even when later recovery mount generations were created in other namespaces.
- **[x]** Preserve the existing latest-generation mount-absence check for the namespace in which the final recovery mount was observed.
- **[x]** Remove the witness only after the displaced directory, backing image, and recovery manifest have been removed and their parent directories fsynced.
- **[x]** Fail closed if the witness is missing while any earlier artifact remains; allow retry completion with an absent witness only after all earlier cleanup operations are absent and the state directory is fsynced.
- **[x]** Add process-death tests after cleanup intent, displaced-directory removal, image unlink, manifest unlink, witness unlink, and witness fsync before terminal journalization.

**Code verification at `dc18ea3914f5848eab51d9ff148efefb4bf5f464`:** Validate standard passed (552 tests, 10 skipped); Windows finalization checks passed; the complete Linux sandbox probe passed, including live ext4 controller/watchdog/recovery cleanup. The recovery contract now records the verified cleanup behavior. The documentation-only follow-up commit is being validated separately.

Quotas remain disabled. PR #13 remains Draft/unmerged, and `main` must not be modified.
