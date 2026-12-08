# Privileged Workspace Helper — Gate A Implementation Plan

> **For agentic workers:** Execute task-by-task with TDD and verify every task before marking it complete.

**Goal:** Add a narrowly authorized, root-owned one-shot helper for ext4 workspace preparation without granting the Generic Runner or candidate arbitrary root access.

**Architecture:** Keep request validation in a pure unprivileged protocol module. Install the privileged entry point and every imported project module under fixed root-owned paths, invoke only the exact isolated Python command through sudo, and expose only `prepare` and redacted `inspect`. Keep privileged live probes off pull-request and automatic-push paths; run them only through owner-confirmed manual dispatch on `main`.

**Tech Stack:** Python 3 standard library, pytest/unittest patterns already used in the repository, Debian package metadata, sudoers, GitHub Actions on Ubuntu 24.04.

**Spec:** `docs/superpowers/specs/2026-12-08-privileged-workspace-helper-design.md`

## Global Constraints

- Request JSON is limited to 8 KiB and protocol version 1.
- Reject duplicate keys, unknown/missing fields, malformed UTF-8/JSON, trailing data, bool-as-int, unsupported operations, and invalid run IDs.
- `run_id` matches `^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$`.
- Image size is an exact integer from 16 MiB through 16 GiB; inode limit is an exact integer from 128 through 1,000,000; both are required together.
- Only `prepare` and read-only `inspect` are available in protocol v1.
- No caller-controlled paths, commands, executable names, environment maps, cleanup targets, or module names.
- Root execution may use only root-owned, non-group/world-writable installed code and fixed absolute paths.
- Sudo authorization uses an anchored POSIX ERE to restrict the interpreter argument string to the exact isolated helper invocation; runner uses `sudo -n`.
- Never return a run token, full journal, credentials, or raw traceback.
- Ambiguous failures preserve journal and recoverable resources; never run generic recursive cleanup.
- Existing runs/profiles without ext4 limits retain their current behavior.
- Do not enable ext4 workspace limits in shipped profiles.
- Do not implement `finalize`, `recover`, or `cleanup` in protocol v1.
- No pull-request workflow may execute pull-request-controlled code with root privileges.

## Review Focus

- Duplicate JSON keys and trailing payload data must be rejected before any side effect.
- A boolean must never pass an integer limit check.
- A valid request with a path-like or command-like extra field must be rejected.
- A stale/replaced/symlinked installed helper or parent directory must fail closed.
- A helper timeout after a possible storage side effect must not trigger ordinary workspace deletion.
- Dispatching the privileged workflow from a non-default branch must not run the privileged job.

---

### Task 1: Separate privileged Linux probes from pull-request CI

**Files:**
- Modify: `.github/workflows/linux-sandbox-probe.yml`
- Test: existing `Validate standard` workflow on the PR head; inspect exact workflow runs for the new commit.

**Interfaces:**
- Pull requests continue to receive unprivileged validation through the standard validation workflow.
- The Linux privileged probe has no `pull_request` or `push` trigger; it runs only through `workflow_dispatch` with an explicit boolean confirmation.
- The privileged job requires `refs/heads/main`, the repository owner actor, and `confirm_privileged_probe == true`.

- [x] Remove `pull_request` and automatic `push` triggers; require owner-confirmed `workflow_dispatch` on `main`.
- [x] Add a job-level default-branch guard to every job that can perform privileged operations.
- [x] Keep workflow token permissions read-only.
- [x] Commit the workflow change.
- [x] Verify `Validate standard` succeeds on the exact PR head.
- [x] Verify no `Probe Linux benchmark sandbox` run is created for the PR event.
- [x] Verify the workflow definition still supports trusted main-branch push/manual execution; do not dispatch it from the feature branch.


**Verification note:** The GitHub connection could not read repository branch-protection settings (HTTP 403). To avoid assuming protection, the workflow has no automatic trigger; it requires manual dispatch from `main`, the repository owner actor `aptimezhidov98-ops`, and the explicit confirmation input. Branch-protection settings remain unverified.

### Task 2: Implement strict request protocol with tests first

**Files:**
- Create: `scripts/workspace_helper_protocol.py`
- Create: `tests/test_workspace_helper_protocol.py`

**Interfaces:**
- `parse_request(payload: bytes) -> dict` decodes and validates one request.
- `validate_request(value: object) -> dict` validates an already-decoded request.
- `MAX_REQUEST_BYTES = 8192`.
- Supported exact request shapes:
  - prepare: `protocol_version`, `operation`, `run_id`, `workspace_image_bytes`, `workspace_inode_limit`
  - inspect: `protocol_version`, `operation`, `run_id`

- [x] Add tests for a valid prepare and inspect request.
- [x] Add tests for invalid UTF-8, malformed JSON, duplicate keys, trailing data, payload over 8 KiB, unknown/missing fields, unsupported version/operation, invalid run ID, bool-as-int, out-of-range values, and one-sided limit configuration.
- [x] Run the focused tests and confirm they fail because the protocol module/API is missing.
- [x] Implement the smallest strict parser using duplicate-key detection and exact type checks.
- [x] Run the focused tests and confirm all pass.
- [x] Run the full repository unit-test suite.

### Task 3: Add the root-owned one-shot helper entry point

**Files:**
- Create: `scripts/workspace_helper.py`
- Create: `tests/test_workspace_helper.py`
- Modify only if required: controller/status-inspection modules under `scripts/`

**Interfaces:**
- `main() -> int` reads one bounded request from stdin and writes one bounded JSON response.
- The helper supports only protocol `prepare` and `inspect`.
- Storage paths are derived only from fixed constants and validated `run_id`.
- Invoking UID/GID come only from validated sudo-provided identity, never request JSON.
- Controller calls are behind a narrow injectable boundary for unit tests; production imports resolve only from the installed trusted library tree.

- [x] Add tests proving malformed requests cause no controller calls.
- [x] Add tests proving no request field can select a path, executable, shell, module, or cleanup target.
- [x] Add tests proving responses omit run tokens, journal contents, and tracebacks.
- [x] Add tests for missing/invalid sudo identity and unsupported installation layout.
- [x] Run focused tests and confirm failure before implementation.
- [x] Implement strict dispatch, fixed path derivation, trusted-install verification, identity validation, redacted response, and fail-closed error handling.
- [x] Run focused and full unit tests.


**Task 3 verification:** The helper entry point, fixed path derivation, dedicated-group caller validation, root-owned install-tree verification, strict dispatch, redacted status, and fail-closed JSON responses are implemented. The helper's prepare/inspect verification now shares the schema-v8 lifecycle lock with watchdog expiry. The test-first sequence included expected failures for missing helper code, missing trusted package marker, and missing lifecycle serialization; the full repository suite passed with 688 tests on commit `e5bd4a4878b839d86ba60f23a2d0fa1488c56baf`.

### Task 4: Package the trusted code and provide exact sudoers authorization

**Files:**
- Create: Debian package metadata/files under `packaging/debian/`
- Create: `tests/test_workspace_helper_package.py`
- Create/update: administrator installation documentation.

**Interfaces:**
- Entry point: `/usr/libexec/ai-development-standard/workspace_helper.py`.
- Trusted modules: `/usr/lib/ai-development-standard/scripts/`.
- Interpreter: `/usr/bin/python3 -I -B`.
- Storage root: `/var/lib/ai-development-standard/`.
- Package contains no maintainer scripts and activates no sudoers rule automatically.
- Sudoers example allows only the exact helper invocation and no extra arguments.

- [x] Test package file manifest, root-owned archive ownership/modes, and absence of maintainer scripts.
- [ ] Test sudoers example syntax and exact command/empty-argument restriction in the manual privileged probe.
- [x] Build package and inspect its contents before installation.
- [x] Import every packaged trusted module under isolated Python and verify it resolves beneath the fixed trusted library root.
- [ ] Verify missing authorization fails closed without prompting in the manual privileged probe.

**Task 4 verification:** Unprivileged package build and archive inspection passed. The package uses an explicit 22-module allowlist, root ownership, protected storage-directory modes, no maintainer scripts, and an inactive exact-command sudoers example. `BUILD-INFO` binds the package to the exact clean tracked source commit; the package tests verify all imports remain beneath the trusted library root. The live `visudo` and no-authorization checks are implemented in the owner-confirmed main workflow but have not yet been run.

### Task 5: Validate the privileged boundary on trusted CI

**Files:**
- Modify: owner-confirmed manual `workflow_dispatch` Linux probe workflow on `main`.
- Create: focused live tests for helper install, sudo restriction, and candidate denial.

**Interfaces:**
- Privileged live probe can execute only through manual dispatch on `main` by the repository owner with explicit confirmation.
- PR workflows execute only the unprivileged standard validation workflow.
- Candidate process cannot see or invoke the helper and is not authorized by sudoers.

- [x] Add live tests for installed ownership/modes, exact sudo invocation, candidate denial, and a real prepare/inspect request.
- [x] Verify exact commit/package identity before any privileged test using package `BUILD-INFO` and the checked-out `HEAD`.
- [x] Restrict execution to owner-confirmed manual dispatch on `main`; automatic push and PR execution are disabled.
- [ ] Run the privileged workflow and complete its live checks; it has not been dispatched from `main`.
- [x] Review benchmark-profile additions and confirm no `workspace_image_bytes` or `workspace_inode_limit` quota keys are enabled.


**Profile review:** The PR adds five benchmark profile files, but none contains `workspace_image_bytes` or `workspace_inode_limit`. Existing ext4 workspace quota settings remain disabled; the profile additions only define the previously established sandbox/cgroup benchmark settings.

**Task 5 verification status:** The trusted live-probe steps are authored and the workflow definition passes PR validation, but no root-required live probe has been executed. The PR remains Draft; do not integrate ext4 into Generic Runner until the owner manually dispatches the workflow on `main` and the live gate passes.



## Gate B live-probe follow-up — 2026-12-08

- [x] Confirmed the owner-triggered run executed on `main` at `10961784b267232108526ac67d45c8104085fefb`.
- [x] Confirmed the complete unit-test suite and live sandbox/systemd/ext4/watchdog checks passed before the installed-helper probe.
- [x] Located the failure: the sudoers example used the special `""` no-arguments marker, while the helper is invoked with fixed Python arguments `-I -B` and its fixed script path. The syntax passed `visudo`, but sudo authorization did not match the real invocation.
- [x] Corrected the sudoers rule to pin the exact fixed interpreter arguments and helper path; updated package test and installation documentation.
- [ ] Run focused package tests and full validation CI on the fix branch.
- [ ] Re-run owner-confirmed privileged Gate B on the merged `main` commit; do not mark Gate B complete before the installed-helper and candidate-boundary checks pass.
- [x] No ext4 workspace quotas were enabled or added.


### Gate B sudoers correction follow-up

- [x] Confirmed Graphify P1: omitting the sudoers argument pattern permits arbitrary Python options such as `-c`.
- [x] Confirmed the original `""` marker means no arguments and does not match the fixed Python flags/helper invocation.
- [x] Replaced the ambiguous rule with an anchored sudo 1.9.10+ POSIX ERE that matches only `-I -B /usr/libexec/ai-development-standard/workspace_helper.py`.
- [x] Updated the package test and installation guide to assert/document the anchored exact argument pattern.
- [ ] Verify sudoers syntax and negative/positive authorization cases on Ubuntu 24.04 in CI and privileged Gate B.
