# Generic Runner ↔ ext4 workspace integration plan

**Original design date:** 2026-12-08  
**Current status (2026-12-09):** Gate C merged; Gate D implementation in Draft PR #17; privileged acceptance pending  
**Current target:** PR #17, `feat/generic-runner-ext4-prepare` (Gate D prepare); Gate E finalization/recovery and Gate F full acceptance remain separate  
**Main baseline after Gate C merge:** `0a56b1a75badf09395db35302cd4726d61c5381a`  
**Latest documented PR #17 checkpoint:** `2573c8aeb4b7addba584d8c29278ea198bd75794`

## Goal

Integrate the existing schema-v8 ext4 workspace lifecycle with the Generic Runner's `prepare` path without weakening the current fail-closed behavior. Permanent user/project ext4 quotas remain disabled in every shipped profile; the image's fixed filesystem capacity and inode count are not quota accounting.

This document records the original design gate and its resolution. The current implementation task list is `docs/superpowers/plans/2026-12-09-generic-runner-ext4-prepare.md`. Gate D is not complete until disposable privileged acceptance passes on `main`; normal ext4 finalization/recovery remains fail closed until Gate E.

## Current implementation checkpoint

- PR #16 merged to `main` as `0a56b1a75badf09395db35302cd4726d61c5381a`; main CI run `48352498278` passed (704 tests, 14 skipped, both jobs successful).
- PR #17 is a Draft PR and is not merged. It integrates Generic Runner `prepare` with the installed root-owned helper; it does not integrate `finalize`.
- The runner accepts only a canonical workspace path under `/var/lib/ai-development-standard/workspaces/<run_id>`, invokes the fixed sudo-authorized installed helper, verifies prepare plus independent inspect, and binds redacted ext4 identity into `run.json` evidence.
- The controller returns `created_by_this_call`; the helper publishes `prepare_reused`. The runner rejects reused or concurrently prepared run IDs before fixture population.
- The runner checks the journaled workspace-parent device/inode and visible mount-root device/inode, and repeats mount/watchdog verification after fixture copy and baseline execution.
- If any failure occurs after helper invocation may have started, the runner preserves the ext4 workspace and journal. Only runner-owned artifacts may be removed; no runner-side unmount/detach/recursive ext4 cleanup is permitted.
- Latest code-only CI checkpoint `863073fbc006630db4b68ff44e6573da0af63ac2`: **SUCCESS**, 724 tests, 14 skipped, both workflow jobs successful. Later documentation/test commits are being revalidated on the current PR HEAD.
- The disposable privileged Generic Runner acceptance has not yet been dispatched. It must run only manually on `main` with the workflow's explicit owner confirmation input. No privileged workflow is run from PR-controlled code.
- Permanent ext4 quotas are not enabled. Shipped benchmark profiles remain unchanged.

## Original repository facts at the initial design checkpoint (historical)

1. On the reviewed main baseline, `scripts/agent_benchmark_generic.py::_validate_sandbox_settings()` rejects ext4 workspace keys. PR #16 adds the Gate C validator; it is not merged yet.
2. On main, `prepare()` still creates an ordinary directory. PR #16 adds a pre-side-effect fail-closed guard for ext4 keys; it does not yet integrate the helper or mount lifecycle.
3. The ext4 controller already exposes `prepare_ext4_workspace(state_dir, run_id, workspace, image, byte_limit, inode_limit, ...)`. It creates/resumes the schema-v8 journal, creates and formats the image, attaches and verifies an explicit loop device, mounts the exact workspace, and arms/verifies the watchdog lease before returning `lease_armed`. It deliberately does not copy fixtures or launch an agent.
4. Ext4 operations call `_require_root()`; the controller preflight and helper paths are privileged. The controller module currently has no narrow command-line entry point for the unprivileged Generic Runner.
5. The existing Bubblewrap candidate process runs as UID/GID 65534 and receives the workspace as its writable `/workspace` bind mount. The mounted ext4 root's ownership/mode and the host runner's ability to populate it therefore need an explicit, tested contract.
6. The controller's schema-v8 journal, exact mount namespace witness, loop/mount identities, watchdog lease, recovery actors, snapshot/restore actors, and cleanup actor are separate from the Generic Runner's schema-v1 `run.json` evidence record.
7. `recovery_cleanup.cleanup_recovery_artifacts()` already supports normal `workspace_restored` cleanup and removes the displaced directory, image, manifest, and original mount-namespace witness in that order, with the witness last. The latest code checkpoint added normal process-crash/re-entry coverage; the production cleanup actor did not need modification.
8. The Generic Runner's current prepare exception handler only removes directories created by that invocation after checking their inode. It does not own ext4 journal reconciliation and must not become an alternative mount/image cleanup mechanism.
9. Normal finalization is not yet integrated into the Generic Runner. Its current `finalize()` assumes an ordinary mounted workspace and has no schema-v8 candidate-stop, watchdog-stop, freeze/snapshot, unmount/detach, restore, or cleanup orchestration.

## Original design gates and current resolution

### 1. Privileged controller boundary

**Current status:** Resolved by PRs #14 and #15. The installed root-owned helper, strict protocol v1, and exact sudoers command are the only privileged entry point; the Generic Runner does not execute checkout-controlled code as root.

Do not invoke `sudo python <checkout>/scripts/...` or `sudo -m scripts.ext4_workspace_controller` from the runner. The checkout and its Python source may be writable by the unprivileged caller; executing that code as root would turn a workspace feature into arbitrary root-code execution.

Before implementation, define a narrowly scoped privileged helper boundary:
- the executable and all code it imports must be installed in a root-owned, non-user-writable location (or be an equivalently verified immutable artifact);
- the helper accepts a strict, versioned request schema and a small allowlist of lifecycle operations;
- it validates canonical paths, allowed parent roots, ownership/mode, run ID, numeric limits, and journal identity itself;
- it never accepts arbitrary commands, Python module names, executable paths, shell fragments, or caller-selected cleanup targets;
- its response is bounded, structured, and contains no run token or credential material;
- unsupported hosts, missing privilege, malformed requests, and ambiguous state fail closed.

The exact installation/authorization model (for example a fixed sudoers command or a root-owned service) must be settled before writing the adapter. Do not silently assume that hosted CI's sudo configuration is available on developer machines.

### 2. Workspace ownership and fixture population

**Current status:** Implemented in the PR #17 Gate D branch. The helper assigns the mounted root to the invoking host user with mode 0755; Bubblewrap maps that host identity to UID/GID 65534 inside the candidate namespace. The live Generic Runner acceptance remains pending.

The ext4 controller mounts an ext4 root before returning. The runner must not copy fixture files before the mount, because that would populate the hidden mountpoint rather than the mounted filesystem.

Define and test the ownership/mode contract for:
- the unprivileged host runner copying fixture files;
- the candidate running as UID/GID 65534;
- protected files and directories whose integrity is checked by the runner;
- created files/directories and their group/mode inheritance;
- cleanup and snapshot inventory.

Do not solve this with a world-writable workspace. The privileged helper may need a narrowly defined post-mount permission/ownership operation or a safe population operation. It must not grant the candidate access to checkout, artifacts, journal, image, or host paths.

### 3. Prepare ordering and failure semantics

**Current status:** Implemented in the PR #17 Gate D branch with strict helper prepare/inspect checks, mount and parent identity checks, post-copy/post-baseline verification, evidence binding, and preservation of ambiguous ext4 resources. Full privileged acceptance remains pending.

Required successful order:

1. Validate config and all paths/limits without side effects.
2. Create and record the ordinary mountpoint and artifacts directory identities.
3. Invoke the trusted privileged controller to prepare/resume the exact ext4 workspace.
4. Independently verify the returned schema-v8 journal identity, mount generation 1, exact mount namespace witness, and `lease_armed` state. Never trust a helper's success exit code alone.
5. Populate the mounted filesystem from the validated fixture using the agreed ownership contract.
6. Generate the before-manifest and plan/config evidence; run and validate the baseline against the mounted workspace.
7. Publish the runner's `PREPARED` record last, binding it to the exact workspace journal/run identity without publishing the run token.

If a privileged operation may have created an image, loop attachment, mount, or watchdog lease, generic `shutil.rmtree()` cleanup is not an acceptable rollback. Preserve the journal and recoverable resources; use the schema-v8 recovery entry point. Remove only an ordinary mountpoint when independent evidence proves no ext4 side effect occurred. Ambiguous states must remain blocked and diagnosable.

### 4. Finalization is a dependent lifecycle, not an optional cleanup

Before enabling the feature for real benchmark runs, specify one end-to-end ordering that accounts for:
- candidate stop intent and independently verified empty candidate scope;
- acceptance execution and any runner-owned subprocesses while the workspace is still mounted;
- watchdog lease cancellation without racing an active watchdog service;
- freeze/write barrier and verified snapshot;
- exact unmount and loop detach;
- restore/publication and identity verification;
- ordered cleanup with namespace witness removed last;
- evidence publication as the final commit point.

The existing Generic Runner runs acceptance during `finalize()`; the schema-v8 normal finalization actors expect a stopped candidate and a lease-stop/freeze sequence. The design must explicitly account for acceptance subprocesses so a watchdog cannot unmount the workspace while acceptance is still reading it. Do not merely call the cleanup actor from `finally`.

### 5. Configuration and compatibility

- Add `sandbox.workspace_image_bytes` and `sandbox.workspace_inode_limit` only with documented integer bounds and exact-type validation (`bool` must not pass as `int`).
- Require `sandbox.mode: required` when ext4 workspace limits are supplied.
- Preserve current behavior byte-for-byte when both new settings are absent.
- Do not add these settings to shipped profiles.
- Bind configuration digest, workspace path, run ID, schema version, and verified mount generation into prepared evidence. Keep the opaque run token in the protected root-owned journal only.
- Decide how state directory and image paths are derived/authorized; do not accept arbitrary caller paths for privileged storage.

## Implementation sequence

- [x] **Gate A — privileged boundary:** root-owned helper installation, strict request protocol, fixed path allowlist and exact sudoers authorization are implemented and merged (PR #14 / main). Gate B's installed-helper probe also confirmed the boundary.
- [x] **Gate B — access contract:** real Ubuntu 24.04 privileged probe passed on run `48336007703`; all 21 steps succeeded, including installed helper, ext4 preparation, candidate UID/GID 65534 writes, protected-path isolation and denial of unrelated sudo commands.
- [x] **Gate C — config contract:** PR #16 implements schema tests for absent/default settings, valid bounds, bool rejection, paired limits, non-Linux behavior, and the requirement for `sandbox.mode: required`. `prepare` and `_finalize_locked()` both fail closed before workspace/evidence processing until Gate D. A dedicated regression test covers finalization. Validate standard run `48347326558` passed on HEAD `199aa1aa425a8fcc1aaaca9bce6f1fc4df707f0b` (704 tests, 14 skipped; Windows job passed).
- [ ] **Gate D — prepare integration:** mount and arm the watchdog before fixture copy; bind the exact schema-v8 journal identity into prepared evidence; prove all error paths preserve ambiguous state and never run an unsandboxed baseline.
- [ ] **Gate E — normal finalization integration:** implement the complete ordering in section 4 with unit, process-crash/re-entry, and privileged live tests. Keep `HARNESS_PASS` unreachable until restore, cleanup, and evidence verification complete.
- [ ] **Gate F — full acceptance:** run the complete repository validation and Linux privileged workflow on the final PR HEAD; inspect the full diff and update `PROJECT_STATUS.md`. Keep quotas disabled in shipped profiles until separate owner authorization.

## Separate retained follow-ups

These are not silently closed by this integration plan:
- Decide whether Python 3.9 remains a supported validation target; PR #9 previously had a Python 3.9/latest matrix, while current validation uses the runner default Python.
- Confirm equivalent coverage exists for the two historical profile-accounting regressions:
  - `test_robustness_profile_accounts_for_all_eight_baseline_test_outcomes`
  - `test_every_example_profile_accounts_for_each_baseline_test_outcome`
- Continue to treat seccomp and additional kernel trust-boundary controls as separate security gates; Bubblewrap namespaces are not a VM or a separate seccomp layer.

## Review result

The existing schema-v8 controller/recovery work is reusable, and the latest CI is green. However, the current Generic Runner cannot safely invoke the privileged controller, populate the mounted filesystem, or complete normal finalization. The next code change must therefore begin with Gate A and Gate B, not by inserting a direct call to `prepare_ext4_workspace()` into the existing `prepare()` function.
