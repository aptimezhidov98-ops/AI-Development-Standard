# Controller-owned agent adapter protocol

**Status:** the vendor-neutral immutable launch-specification primitive and journal-locked candidate lifecycle actors (launch-intent preparation, start verification, stop/quiescence) are implemented. No external process launcher or vendor CLI adapter is implemented.
**Applies to:** schema-v6/v7/v8 candidate lifecycle on PR #13.
**Decision:** keep the controller interface vendor-neutral; admit a concrete CLI only after its execution, authentication, and tool-process boundaries pass the gates below.

## 1. Trust domains

The implementation must preserve three distinct trust domains:

1. **Controller / control plane**
   - Owns the lifecycle lock, journal, watchdog coordination, scope identity, resource limits, and cleanup.
   - May access the root-owned state directory, backing image, mount controls, and privileged helpers.
   - Must never execute candidate-authored code with controller privileges.

2. **Networked agent coordinator**
   - Runs the selected external CLI inside the exact journal-derived candidate systemd scope.
   - Receives only the minimum workspace view and a narrowly defined way to contact the model provider.
   - Does not receive the backing image, state directory, journal, watchdog socket/control, host credentials, or privileged helper paths.

3. **Candidate tool execution**
   - Every shell, script, build, test, and other tool process started at the agent's request is untrusted candidate execution.
   - It must be launched through a separately constrained tool-execution boundary.
   - It must not inherit provider credentials, controller environment, host home directories, or unrestricted network access merely because the parent CLI needs them.

The candidate scope is a process-containment boundary, not by itself a filesystem, credential, or network security boundary. All three must be enforced independently.

## 2. Vendor-neutral adapter interface

The controller-facing adapter should expose a narrow interface equivalent to:

- stable `adapter_id`;
- deterministic construction of a non-secret argv vector;
- explicit executable identity (absolute path plus verified installation/version metadata);
- explicit working directory, which must resolve inside the candidate workspace;
- explicit environment allowlist with values sourced from trusted controller configuration;
- declared network/authentication mode;
- bounded execution policy (deadline, output ceiling, and cancellation);
- structured result: started/finished status, exit outcome, bounded stdout/stderr references, and a reason when execution is blocked.

The adapter must not accept arbitrary systemd unit names, cgroup paths, journal paths, PIDs, or cleanup commands from callers. The controller derives scope identity from the schema-v6/v7/v8 journal and remains the only component allowed to create or stop that scope.

### Implemented foundation: `scripts/candidate_adapter.py`

The first implementation step is deliberately limited to pure validation and immutable data construction:

- `CandidateLaunchSpec` is a frozen dataclass; `build_candidate_launch_spec(...)` has no process, systemd, credential, or journal side effects.
- The executable must be an absolute, installed executable file. Its bounded contents are SHA-256 fingerprinted through a no-follow file descriptor; metadata is checked before and after reading to detect mutation during fingerprinting.
- The argv vector is immutable, bounded, starts with the exact verified executable path, and receives a deterministic SHA-256 digest over canonical JSON. Credential-like argument markers are rejected as a guardrail, not treated as a complete secret detector: callers remain responsible for never placing secrets in argv.
- The working directory must resolve to an existing directory inside the resolved candidate workspace; symlink escapes are rejected.
- Only environment variable **names** are recorded. Host identity and common credential-bearing names are rejected. No environment values are read or copied.
- Deadline and output ceilings are validated and bounded.

This foundation does not prove that the executable version string is truthful, that the binary remains unchanged after spec creation, or that a future launcher will enforce the recorded limits. A launcher must revalidate the executable fingerprint immediately before execution and obtain environment values only from a separately reviewed trusted configuration boundary. No CLI credentials or network access are handled here.

The journal's `argv_sha256` is calculated from a canonical serialization of the exact argv vector. Secrets must never appear in argv or in the digest input. The adapter ID is a stable implementation identifier, not an authorization grant.

## 3. Authentication and secret boundary — hard gate

A CLI is not eligible for integration merely because it can authenticate successfully.

Before enabling it, prove that:
- provider credentials are not present in the environment, filesystem, process arguments, or inherited descriptors visible to candidate tool processes;
- tool subprocesses cannot read the agent's credential store, host home, controller state, or environment;
- credentials cannot be exfiltrated by a candidate-controlled shell command;
- logs, errors, argv digests, and journal records do not contain secrets.

Preferred direction: a controller-owned credential broker or narrowly scoped provider proxy that keeps the credential outside the candidate workspace and outside tool-process visibility. The exact protocol must be selected and tested for the chosen CLI.

If the CLI requires a long-lived API key in its process environment or a readable credential file that its tool subprocesses can also access, and no proven isolation/broker mechanism exists, that CLI integration must remain blocked. Do not solve this by simply passing the key to the agent process and assuming child processes cannot read it.

## 4. Network boundary — hard gate

The current Bubblewrap acceptance runner uses `--unshare-net` and is not a suitable launcher for a networked agent coordinator.

The agent coordinator may require outbound provider access, but candidate shell/tool execution must not inherit unrestricted network access. The implementation must define and test:
- the exact network-enabled process boundary;
- an allowlisted egress path (preferably a controller-managed proxy);
- DNS and destination policy;
- a separate no-network or explicitly restricted network boundary for candidate tool processes;
- denial of access to loopback services, cloud metadata endpoints, host control sockets, and unrelated private networks.

Do not reuse the baseline/final acceptance scope or silently remove network isolation from the existing sandbox runner.

## 5. Workspace and host boundary

- The only writable project tree exposed to the agent/tool processes is the mounted candidate workspace.
- The backing image, root-owned lifecycle state, journal, watchdog controls, host temporary directories, and privileged helpers remain inaccessible.
- The adapter validates the resolved working directory and rejects symlink/path escape.
- Runtime and toolchain mounts are explicit and read-only unless a separately reviewed requirement proves otherwise.
- Candidate processes run unprivileged with explicit CPU, memory, task, file-size, descriptor, and output limits.
- Workspace disk quota remains a separate unfinished lifecycle feature; this protocol does not enable or imply one.

## 6. Lifecycle and failure semantics

The controller must use `with lifecycle_session(state_dir, run_id)` and hold the shared per-run lock across each actor critical section.

Required order:

1. Read and validate the schema-v6/v7/v8 journal; require `lease_armed`.
2. Derive candidate unit, cgroup path, Description fingerprint, and immutable candidate identity from journal data and trusted adapter configuration.
3. Run `assert_candidate_scope_available` before recording launch intent.
4. Persist `candidate_launch_intent` with the canonical argv digest, adapter ID, and exact launch-intent revision.
5. Start the agent under the exact derived systemd scope; never launch first and record intent later.
6. Verify exact unit ownership and live cgroup population using `inspect_candidate_scope`; only then persist `candidate_started`.
7. On normal exit, timeout, cancellation, launch error, or controller reconciliation, persist the appropriate stop intent before invoking `quiesce_candidate_scope`.
8. Independently verify the exact scope is empty; only then persist the corresponding stopped state.
9. Do not freeze, snapshot, unmount, restore, or finalize the workspace until candidate quiescence and watchdog/lease requirements are independently satisfied.

A zero exit code, parent-process exit, closed output pipe, or successful `systemctl stop` is not proof of quiescence. Detached descendants remain in scope and must be detected and stopped. Output capture must be bounded without pipe deadlock. Timeout and cancellation must target only the exact verified scope.

On ambiguous state, failed observation, lock contention, unexpected unit identity, pending job, populated cgroup, or failed cleanup, transition to a safe blocked outcome and preserve the backing image and journal. Never fall back to broad PID/name/global cleanup.

## 7. CLI admission checklist

A vendor-specific adapter may be implemented only after a short evidence-based review answers all of these:

- Can the CLI run non-interactively with a deterministic command and working directory?
- Can all tool/shell execution be redirected through a controller-owned restricted executor?
- Can provider authentication be kept inaccessible to those tool processes?
- Can coordinator network access be constrained without granting the same access to candidate code?
- Can the CLI run without mounting the host user's home or importing ambient credentials?
- Are child processes, detached descendants, cancellation, and shutdown behavior observable and contained?
- Can output, execution time, resource use, and tool permissions be bounded?
- Are supported CLI version and configuration pinned and covered by tests?

A negative or unknown answer to any security-boundary question blocks production integration. Record the exact CLI version, configuration, tested assumptions, and limitations in its adapter-specific contract.

## 8. Implementation sequence

1. Implement and test the vendor-neutral immutable launch specification; completed in `scripts/candidate_adapter.py`.
2. Implement the journal-first controller preparation step; now present in `scripts/candidate_lifecycle.py`.
3. Select one CLI and document its supported non-interactive mode, tool execution mechanism, authentication model, and network requirements from current primary documentation.
4. Implement its adapter only if the credential, tool-execution, network, and workspace gates can be proven.
5. Implement the external CLI process launcher only after credential, tool-execution, network and workspace gates can be proven; candidate lifecycle and systemd lease-arm/reconciliation actors are already implemented.
6. Add the watchdog expiry/recovery actor, snapshot/restore integration, and crash-window tests around every journal write and systemd/filesystem side effect.
7. Run live Ubuntu systemd/ext4 integration and the complete crash-injection matrix on the exact candidate HEAD.

### Journal-first preparation implementation

`record_candidate_launch_intent(session, spec)` performs only the pre-launch control-plane step:

- requires an active per-run session interface and a schema-v6/v7/v8 journal in `lease_armed`;
- requires the immutable spec workspace to match the journal's recorded workspace;
- rebuilds the launch spec, rechecking executable fingerprint, argv digest, paths and bounds;
- derives the exact scope unit from journal run identity;
- calls candidate-scope availability preflight before writing intent;
- rereads the journal after preflight and refuses to proceed if its state, revision, or identity changed;
- writes `candidate_launch_intent` with the exact argv digest, adapter ID and next journal revision;
- reads the journal back and verifies the durable state and identity.

This function does not launch a process or call `systemd-run`. A post-write verification failure is an ambiguous durable state and must be reconciled from the journal; it must never be treated as permission to launch or blindly retried. The caller must hold `lifecycle_session(state_dir, run_id)` for the whole critical section.

The same module now contains two additional journal-locked candidate actors:

- `mark_candidate_started(session)` observes the exact candidate scope from the immutable journal identity and persists `candidate_started` only when systemd reports it active and its cgroup is populated.
- `stop_candidate(session)` persists `candidate_stop_intent` before invoking the existing exact-scope quiescer. It persists `candidate_stopped` only after independent empty-cgroup verification. If quiescence fails, the durable stop intent remains for reconciliation.

Neither actor launches a process. They accept no caller-supplied unit names or PIDs and do not perform broad cleanup.

Verification on exact HEAD `a6fbfb737f0ac2aec25218e1d439f95c5542cef1`: Validate standard SUCCESS (321 tests, 7 skipped; Windows finalization lock SUCCESS) and Linux sandbox probe SUCCESS, including live candidate-scope containment/quiescence. The focused suite covers real `LifecycleSession` launch-intent persistence and the start/stop transition ordering. These actors verify lifecycle control only; they do not implement an agent launcher.

The schema-v7 systemd lease-arm actor is implemented separately in `scripts/systemd_lease.py`: it persists the exact lease identity before `systemd-run`, verifies the live timer/service pair, and can reconcile an existing durable arm intent. No CLI has been selected. No external agent launcher, provider credential handling, unrestricted egress, watchdog expiry/recovery actor, workspace quota, or production readiness is claimed.
