# Privileged workspace helper — design specification

**Date:** 2026-12-08  
**Status:** proposed; awaiting repository-owner approval  
**Target:** PR #13, `feat/linux-bwrap-runner-integration`  
**Design scope:** Gate A (trusted privileged boundary) and the interface required by Gate B

## 1. Intent

Provide the unprivileged Generic Runner with a narrow, auditable way to request ext4 workspace lifecycle operations without granting the runner or candidate agent general root access.

The existing schema-v8 ext4 controller and recovery actors remain the implementation of the storage lifecycle. This design adds a trusted installation and request boundary around them. It does not replace the journal, watchdog, mount-namespace witness, recovery actors, or their identity checks.

## 2. Goals

- Only root-owned, non-user-writable installed code may execute with effective UID 0.
- The runner may request only explicitly allowlisted workspace operations.
- The helper derives every privileged path from a fixed root-owned storage layout; callers cannot select arbitrary paths or executables.
- Requests are bounded, versioned, strictly parsed, and validated again by the privileged process.
- The helper never returns the journal run token or other private journal contents.
- The candidate process cannot invoke the helper or inherit its authorization.
- Ambiguous failures preserve the schema-v8 journal and recoverable resources; they are never converted into generic directory cleanup.
- Existing profiles and runs without ext4 workspace settings retain their current behavior.

## 3. Non-goals

- Do not give the orchestrator, candidate, or benchmark profile general sudo/root access.
- Do not provide a generic command runner, shell, arbitrary mount API, arbitrary file deletion, or arbitrary path operation.
- Do not enable ext4 workspace quotas in shipped profiles in this stage.
- Do not implement normal finalization/recovery merely as a side effect of this helper design. Those operations require their own end-to-end lifecycle contract and tests.
- Do not claim that Bubblewrap is a VM or protects against kernel vulnerabilities.

## 4. Approaches considered

### A. One-shot root-owned helper behind a fixed sudoers command — selected

The runner invokes one installed executable through `sudo -n`. The executable reads one small JSON request from stdin, validates it, performs one allowlisted operation, writes one bounded JSON response, and exits.

Advantages:
- no permanently running root daemon or listening socket;
- small attack surface and straightforward failure handling;
- easy to test in the existing Ubuntu 24.04 privileged probe;
- authorization can be limited to one exact executable invocation with no command-line arguments.

Trade-off: each operation starts a short-lived process, and an administrator must install the trusted package and explicitly authorize the runner account.

### B. Persistent systemd service with a Unix-domain socket — not selected

A root service would accept structured requests over a protected socket.

Advantages: persistent service identity, explicit socket permissions, and a natural place for future event handling.

Trade-offs: adds a daemon, socket protocol, service lifecycle, restart/recovery behavior, and another concurrency boundary. The current workflow needs request/response operations, not a continuously running privileged service. This complexity is not justified yet.

### C. Run the existing checkout controller through sudo — rejected

Running `sudo python <checkout>/scripts/...` or allowing a broad Python/shell command would execute user-writable source as root. The checkout, imports, and working directory are not a trusted root-owned code boundary. This approach is prohibited.

## 5. Selected architecture

### 5.1 Installed code boundary

Ship the helper and the Python modules it imports as a Debian package for the supported Ubuntu/Linux host. The package must contain no maintainer scripts and must not run arbitrary installation hooks.

Suggested installed layout:

- `/usr/libexec/ai-development-standard/workspace_helper.py` — root-owned entry point;
- `/usr/lib/ai-development-standard/scripts/` — root-owned copy of the trusted controller, helper, watchdog, and recovery modules;
- `/usr/share/doc/ai-development-standard/sudoers.example` — inactive example authorization rule.

All installed directories must be root-owned and not group/world writable. Installed source files must be root-owned and not group/world writable. The entry point is not writable by the orchestrator account.

Invoke the entry point with the absolute system interpreter in isolated mode, for example:

```text
/usr/bin/python3 -I -B /usr/libexec/ai-development-standard/workspace_helper.py
```

The entry point may add only the fixed root-owned library directory `/usr/lib/ai-development-standard` to `sys.path`. It must not honor `PYTHONPATH`, the current directory, the checkout, user-site packages, or caller-selected module paths. All imports used by privileged execution must resolve inside the installed root-owned tree or the system Python standard library.

The production helper must verify its own installed path and the relevant parent-directory ownership/modes before performing a privileged operation. A missing, replaced, symlinked, or writable installation path is a hard failure.

### 5.2 Authorization

An administrator creates a dedicated local group (suggested name: `ai-development-standard`) and adds only the trusted account that runs the Generic Runner.

The sudoers rule authorizes exactly the isolated Python invocation above, with an explicit empty argument string so additional command-line arguments are not accepted. The rule must:
- authorize only the dedicated group;
- run only as root;
- use `NOPASSWD` only for this exact helper invocation;
- disallow environment-setting overrides;
- contain no wildcard command, shell, arbitrary Python interpreter invocation, or general `systemctl`/mount/losetup permission.

The installed example is not enabled automatically. An administrator installs and validates the rule with `visudo -cf`. The runner invokes it with `sudo -n`; it never prompts for a password and fails closed if authorization is absent.

The candidate is not a member of the authorization group. The helper path is hidden from the candidate's Bubblewrap namespace, and a live regression must prove that a candidate cannot invoke it or use sudo to execute another command.

### 5.3 Request protocol

Transport is stdin/stdout, not command-line arguments and not a shell command.

Version 1 accepts one JSON object no larger than 8 KiB. Parsing must reject:
- invalid UTF-8 or malformed JSON;
- duplicate object keys;
- unknown or missing fields;
- trailing non-whitespace data;
- booleans where an integer is required;
- oversized values, invalid run IDs, and unsupported protocol versions.

The initial allowlist is deliberately small:

| Operation | Request fields | Effect |
|---|---|---|
| `prepare` | `protocol_version`, `operation`, `run_id`, `workspace_image_bytes`, `workspace_inode_limit` | Prepare/resume the exact schema-v8 ext4 workspace and watchdog lease |
| `inspect` | `protocol_version`, `operation`, `run_id` | Read-only redacted status inspection |

No request may contain a filesystem path, executable path, shell text, environment map, watchdog command, module name, or cleanup target.

Validation rules:
- `run_id` must match the existing journal identifier contract: `^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$`;
- `workspace_image_bytes` must be an exact integer (not bool) from 16 MiB through 16 GiB;
- `workspace_inode_limit` must be an exact integer (not bool) from 128 through 1,000,000;
- both workspace limits must be present together;
- `sandbox.mode` must be `required`;
- watchdog executable and script paths are fixed to the installed root-owned package; the caller cannot override them.

The privileged process repeats all validation. Validation in the unprivileged runner is not an authorization boundary.

Future operations such as `finalize`, `recover`, and `cleanup` are not part of protocol v1. They may be added only after their complete state transitions, authorization, idempotency, and crash behavior are specified and tested.

### 5.4 Fixed storage layout

The helper derives paths from a fixed storage root; the caller supplies only the validated `run_id`.

Suggested layout:

- `/var/lib/ai-development-standard/state/` — root-only journal and lock state;
- `/var/lib/ai-development-standard/images/` — root-only backing images;
- `/var/lib/ai-development-standard/workspaces/` — protected parent for workspace mountpoints;
- `/var/lib/ai-development-standard/public/` — read-only-to-runner redacted status records.

The state and image directories are root-owned and mode 0700. The workspace parent is root-owned and permits traversal but not listing/writing by the runner. The public directory is root-owned and readable but not writable by the runner. Exact modes are asserted by installer and helper tests.

The runner's requested `--workspace` path, when ext4 limits are enabled, must equal the canonical path derived from the fixed workspace root and its validated basename/run ID. The helper never accepts or acts on an arbitrary caller-supplied path. The artifacts directory remains unprivileged and outside the helper's storage root.

### 5.5 Caller identity and workspace access

The helper obtains the invoking account identity from sudo's sanitized `SUDO_UID` and `SUDO_GID` values, validates them as exact numeric IDs, and resolves them through the system account database. These values are not accepted from the JSON request.

The controller creates and verifies the root-owned mountpoint, image, loop device, mount, journal, and watchdog lease. After the controller returns, the helper independently re-reads and validates the schema-v8 journal and exact mount identity. It then pins the mounted workspace root by file descriptor and changes ownership/mode of that root directory only, to the invoking runner UID/GID with non-world-writable permissions. It must not recursively chown the workspace.

The initial access proposal is equivalent to the existing runner's writable workspace semantics: the host runner can populate the mounted filesystem, and the Bubblewrap candidate can write only inside `/workspace`. Gate B must prove this on Ubuntu 24.04. If the UID mapping does not permit the candidate write, do not use mode 0777; stop and design a narrowly scoped ACL/ownership contract with a failing regression test first.

The helper does not copy fixture files. Fixture population remains an unprivileged runner operation after the ext4 mount has been verified. This prevents a copy into the underlying mountpoint before the ext4 filesystem is mounted.

### 5.6 Redacted status and independent verification

The root-only journal remains authoritative and retains the opaque run token. The helper response and public status record may contain only the fields needed for safe orchestration, such as:
- protocol and journal schema versions;
- run ID and lifecycle state;
- journal revision;
- canonical workspace path;
- workspace device/inode identity;
- mount generation, mount ID, filesystem type, source and major/minor;
- mount-namespace device/inode witness;
- redacted watchdog timer/service state.

They must never contain the run token, full journal, credentials, or arbitrary exception tracebacks.

The public status record is written atomically by the helper, root-owned, and not writable by the runner. After `prepare`, the runner independently:
1. reads and validates the public record;
2. checks the current mount namespace against the recorded witness;
3. parses `/proc/self/mountinfo` and matches the exact mount ID, target, filesystem, source, and device identity;
4. verifies the watchdog lease state using the documented inspection contract;
5. refuses to copy fixtures or publish `PREPARED` if any field is absent, stale, or inconsistent.

A helper exit code alone is never sufficient evidence of a ready workspace.

### 5.7 Failure semantics

- Before any durable journal intent or kernel/storage side effect, a validation error may return a normal failure.
- Once the controller may have created an image, loop attachment, mount, namespace witness, or watchdog lease, the helper must preserve the journal and all potentially recoverable resources.
- It must not run generic recursive deletion as rollback.
- If the helper exits, times out, or loses its response after a possible side effect, the runner must not start a candidate and must not delete the workspace. It records a blocked/incomplete prepare and uses `inspect` to establish the actual state.
- Any ambiguous state is a non-success and requires the schema-v8 recovery path. No automatic retry may create a second mount or image.

## 6. CI trust boundary

The current Linux probe workflow is triggered by `pull_request` and contains steps that execute repository-controlled Python tests with `sudo`. That means a change to a test or script in a PR can execute code with root privileges on a hosted runner.

Before adding privileged helper execution:
- keep compile, static validation, and unprivileged unit tests on normal `pull_request` runs;
- move root-required ext4/systemd/helper live tests into a separate trusted workflow/job triggered only by an explicit trusted `workflow_dispatch` or a trusted push to the protected default branch;
- never use `pull_request_target` to check out and execute PR-controlled code with write or administrative privileges;
- keep workflow token permissions read-only unless a separately justified permission is required;
- verify the exact checked-out commit and installed package before running the privileged probe.

This is a prerequisite, not optional cleanup. The existing root-executing PR steps must be gated or moved as part of the implementation.

## 7. Compatibility and rollout

- With both ext4 workspace settings absent, Generic Runner behavior and CLI semantics remain unchanged.
- If either ext4 workspace setting is present, both must be valid and `sandbox.mode` must be `required`.
- Shipped profiles remain unchanged and do not opt into ext4 workspace limits.
- A missing helper, missing sudo authorization, unsupported host, invalid installation ownership, or failed live probe causes an explicit fail-closed error; never fall back to an ordinary unbounded workspace while claiming ext4 quota.
- Rollout is opt-in and requires a separate owner decision after all prepare, candidate, watchdog, finalization, restore, cleanup, and crash-injection tests pass.

## 8. Acceptance criteria

1. A user-writable checkout cannot be executed as root through the helper path.
2. The installed helper and every imported project module are root-owned and not group/world writable.
3. The sudoers authorization permits only the exact helper invocation with no extra arguments.
4. Malformed, duplicate-key, oversized, unknown-field, path-injection, and unsupported-operation requests are rejected before side effects.
5. The helper cannot be used to execute arbitrary commands, access arbitrary paths, delete arbitrary files, or change caller-selected ownership.
6. No run token or full journal appears in stdout, stderr, public status, or runner artifacts.
7. A normal runner can request preparation; an unauthorized user and the candidate cannot.
8. The helper prepares the schema-v8 workspace and lease; the runner independently verifies mount and namespace identity.
9. The host runner can populate the mounted filesystem and the candidate can write inside it without world-writable permissions.
10. Crashes at every helper/controller boundary preserve recoverable state and never produce `PREPARED` or `HARNESS_PASS` prematurely.
11. PR CI does not execute PR-controlled code with root privileges.
12. All existing profiles and runs without ext4 settings retain current behavior.

## 9. Implementation phases

- **A1 — privileged protocol and helper:** request parser, fixed paths, installed root-owned entry point, redacted response, strict unit tests.
- **A2 — package and authorization:** build no-maintainer-script Debian package, document administrator group/sudoers setup, test exact sudoers rule and installation ownership.
- **A3 — CI trust split:** separate unprivileged PR checks from trusted privileged live probes.
- **B — access contract:** real ext4 mount + host runner population + Bubblewrap candidate write tests; no 0777 fallback.
- **C — Generic Runner integration:** opt-in config, run ID/path binding, helper invocation, independent mount/lease verification, safe prepare failure behavior.
- **D — full lifecycle:** separately design and integrate normal finalization/recovery; helper operations expanded only after state-machine review.
- **E — full acceptance:** focused tests, crash injection, Linux privileged probe, complete repository CI on exact final HEAD, diff review, and status update.

## 10. Review notes

This is a proposed design. No production helper, package, sudoers rule, runner integration, or workspace quota is claimed as implemented. Code changes begin only after this design is approved.
