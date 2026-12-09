# Generic Runner ext4 Prepare Integration — Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax.

**Goal:** Integrate the existing root-owned ext4 workspace helper into Generic Runner `prepare`, while preserving the fail-closed boundary and publishing PREPARED evidence only after the mount is independently re-verified.

**Architecture:** Reuse the installed helper's existing strict protocol v1 operations (`prepare` and read-only `inspect`). The unprivileged runner invokes only the fixed sudoers-authorized executable, derives the run ID from a canonical workspace path under the fixed storage root, compares prepare/inspect identities, and verifies the live mount device/inode before and after fixture copy and baseline execution. Any failure after helper invocation preserves the ext4 workspace and journal; only runner-owned artifacts may be removed.

**Tech Stack:** Python 3, stdlib `subprocess`/JSON/`pathlib`, existing ext4 controller/helper, Bubblewrap, GitHub Actions.

**Spec:** `docs/superpowers/plans/2026-12-08-generic-runner-ext4-integration.md` (Gate D, sections 1–3 and 5).

## Global Constraints

- Never execute checkout-controlled Python code as root.
- Only invoke `/usr/bin/python3 -I -B /usr/libexec/ai-development-standard/workspace_helper.py` through the exact sudoers rule.
- Helper request is strict protocol v1; no arbitrary paths, commands, shell fragments, tokens, or cleanup targets.
- Workspace paths must be canonical children of `/var/lib/ai-development-standard/workspaces`; run IDs must satisfy the helper's exact pattern.
- Verify `prepare_reused` is exactly false, schema version 8, `lease_armed`, mount generation 1, ext4 identity, journaled parent identity, and active timer/inactive service/no pending jobs.
- Keep the run token inside the root-owned journal. Never write it to runner artifacts.
- Keep existing behavior unchanged when ext4 settings are absent.
- On any failure after helper invocation may have begun, do not recursively delete, unmount, detach, or otherwise clean ext4 resources from Generic Runner.
- Do not implement normal finalization/recovery in Gate D; that is Gate E.
- Do not enable ext4 workspace quotas in shipped profiles or enable permanent quotas.

## Review Focus

- A path whose final component is valid but whose parent resolves outside the fixed storage root must be rejected before any side effect.
- A helper timeout or malformed response may occur after the mount exists; the runner must preserve the workspace and journal.
- The helper may return a valid prepare response while the mount is replaced or watchdog expires immediately afterward; live device/inode checks must catch this before evidence publication.
- A ready journal from an older mount generation must not be accepted as a fresh generation-one prepare.
- Two concurrent helper invocations can both observe no journal before one creates it; the controller's `created_by_this_call` result must identify the losing invocation so it cannot populate the same workspace.
- Fixture copy or baseline failure must never fall back to an ordinary directory or publish PREPARED evidence.

---

### Task 1: Strict runner adapter for the installed helper

**Files:**
- Modify: `scripts/agent_benchmark_generic.py`
- Test: `tests/test_generic_runner_ext4_prepare.py`

**Interfaces:**
- Add `_invoke_workspace_helper(request: dict) -> dict`.
- Add `_validate_workspace_helper_response(response: dict, operation: str, run_id: str, workspace: Path) -> dict`.
- Add `_prepare_ext4_workspace(config: dict, workspace: Path) -> dict`.
- The adapter returns a redacted status record only; it never returns or stores the journal run token.

- [x] Write tests proving exact fixed executable invocation, JSON stdin, no shell, timeout, nonzero exit rejection, malformed JSON rejection, and no secret-bearing response accepted.
- [x] Run the new tests and confirm they fail because the adapter functions do not exist.
- [x] Implement the minimal adapter using the exact fixed command and strict response checks.
- [x] Add tests for prepare followed by read-only inspect, exact matching mount identity, schema-v8, generation 1, and watchdog readiness.
- [x] Run the focused tests and the complete repository unit suite.

### Task 2: Integrate ext4 prepare ordering and evidence

**Files:**
- Modify: `scripts/agent_benchmark_generic.py`
- Test: `tests/test_generic_runner_ext4_prepare.py`

**Interfaces:**
- Ext4 run ID is the final path component of the canonical workspace path.
- Ext4 workspace must equal `/var/lib/ai-development-standard/workspaces/<run_id>`.
- Add `_verify_ext4_workspace_path(workspace: Path, status: dict) -> dict` to compare live device major/minor and inode against the verified helper response.
- Add a redacted `workspace_ext4` identity to `run.json` and include it in prepared-evidence identity hashing.

- [x] Test invalid workspace roots, path traversal, symlink paths, existing/non-empty workspace, and validation before side effects.
- [x] Test that helper invocation happens before fixture copy and that mount and parent identities are checked before and after copy and baseline.
- [x] Test that an existing ready journal and a concurrent initial-journal winner are marked reused and rejected before fixture population.
- [x] Test that an exception after helper invocation never removes the workspace or attempts generic recursive cleanup.
- [x] Test that PREPARED evidence is written last and contains the verified redacted ext4 identity, with no run token.
- [x] Implement the ext4 branch in `prepare()`; preserve the ordinary-directory branch unchanged when ext4 settings are absent.
- [x] Run focused tests and the complete repository unit suite.

### Task 3: Documentation and live acceptance preparation

**Files:**
- Modify: `docs/superpowers/plans/2026-12-08-generic-runner-ext4-integration.md`
- Modify: `PROJECT_STATUS.md`
- Modify: `docs/benchmark-runs/GENERIC-RUNNER.md`
- Review: `.github/workflows/linux-sandbox-probe.yml`

- [x] Record PR #16 merge commit `0a56b1a75badf09395db35302cd4726d61c5381a` and successful main CI run `48352498278`.
- [x] Document the fixed workspace path contract, helper invocation, verification points, and fail-closed recovery behavior.
- [x] Ensure shipped profiles remain unchanged and no ext4 quota is enabled.
- [x] Prepare (but do not automatically dispatch) a disposable-runner acceptance step that exercises Generic Runner prepare through the installed helper and checks candidate write access.
- [x] Run documentation validation and the complete repository CI on the final branch HEAD.

## Verified checkpoint (2026-12-09)

- PR #16 is merged as `0a56b1a75badf09395db35302cd4726d61c5381a`; main CI run `48352498278` passed.
- PR #17 current HEAD: `916efc268c9e11bc2e83db0b3832bff6ccfd8ed2`.
- Full CI run `48365813189` passed on that exact HEAD: 729 repository tests, 14 skipped; both jobs successful.
- The full PR diff was reviewed. PR #17 remains Draft and unmerged pending explicit owner approval.
- Disposable privileged acceptance has not been dispatched. It must run manually on `main` after merge and separate owner confirmation.
- Permanent ext4 quotas remain disabled; shipped profiles remain unchanged.

## Completion Contract

Gate D is complete only when focused tests, the complete repository suite, and the disposable privileged acceptance all pass on the final PR HEAD; the full diff has been reviewed; and PREPARED evidence is bound to the exact verified ext4 mount. Gate D does not imply finalization/recovery support and does not authorize enabling quotas.
