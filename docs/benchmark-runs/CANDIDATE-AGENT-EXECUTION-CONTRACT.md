# Candidate agent execution and process-scope contract

**Status:** architecture decision and implementation contract. Candidate-scope observer/quiescer primitives, journal-locked launch-intent/start/stop actors, schema-v7 systemd lease-arm/reconciliation actor, and live Ubuntu systemd probes are implemented; external CLI process launcher, watchdog expiry/recovery wiring, and production readiness are not claimed.  
**Scope:** Linux systemd/cgroup-v2 candidate-agent execution for the ext4 workspace lifecycle on PR #13. Windows and macOS execution backends are separate work.

## 1. Decision

The AI agent remains an external, replaceable executable (for example, a CLI agent), but it must be launched through a controller-owned adapter. The controller owns the run lifecycle, process containment, resource limits, durable identity, and cleanup. The agent does not independently choose its process scope or launch outside the controller.

This is the preferred boundary over embedding a specific AI vendor/runtime in the controller:

- the agent implementation can be replaced without changing lifecycle/recovery logic;
- the controller can place the agent and all descendants in one exact systemd scope;
- the watchdog can independently inspect and terminate only the recorded candidate scope;
- agent execution remains separate from the generic runner's baseline/final acceptance-test scopes.

The adapter must execute the real agent command as a child of the systemd scope. Merely wrapping agent_benchmark_generic.run_command is insufficient: that runner currently creates scopes for baseline/final acceptance commands, not for the external agent that edits the workspace.

## 2. Durable scope identity

For schema-v6/v7/v8-compatible candidate identity derivation, the candidate scope unit name is deterministic:

    agent-candidate-{run_id}-{run_token}.scope

- run_id must pass the journal's existing strict run-ID validation.
- run_token must be the exact 64-character lowercase hexadecimal token already stored in the journal.
- The full unit name is derived by one shared helper; callers must not supply arbitrary unit names.
- The maximum name length under current validation is 167 characters, below systemd's 255-character unit-name limit.
- The random run token makes names unique across runs; an already-loaded unit with the derived name is a collision and must fail closed, never be adopted.
- The exact cgroup-v2 path is /system.slice/{unit}. The controller must create the scope with --slice=system.slice; callers may not supply an arbitrary cgroup path.
- The systemd Description is a second ownership marker derived from the run ID and a SHA-256 fingerprint of the run identity. It must not include the raw run token.
- The exact unit name and expected cgroup path are derived independently by the controller and watchdog from the same journal identity. A PID, process name, workspace path, or generic runner scope name is not an acceptable substitute.
- The .scope suffix and exact systemd Id establish the unit kind/identity; systemd does not expose a generic Type property for scope units.

The candidate unit is derived from the run ID/token and stored as a checked immutable binding in the schema-v6/v7/v8 candidate identity. Schema v5 cannot represent launch intent, verified activation, or verified quiescence and remains a separate legacy format. See docs/benchmark-runs/CANDIDATE-JOURNAL-SCHEMA-V6.md for the exact v6 fields, transitions, watchdog gate, crash interpretation, and v5 compatibility policy.

## 3. Controller-owned adapter boundary

The adapter contract must:

1. Acquire/use the existing per-run lifecycle lock and validate the journal's run ID/token before launch.
2. Derive the exact candidate unit and cgroup path from that journal; call the candidate-scope availability preflight before launch intent. Any loaded unit, pending job, or pre-existing cgroup directory is a collision and must fail closed.
3. Persist launch intent before the external side effect.
4. Launch the configured agent command inside that exact transient systemd scope, preserving only explicitly allowed environment and working-directory values.
5. Verify the exact live unit ID and .scope suffix, ActiveState/SubState, derived ControlGroup, run-bound Description, system.slice, KillMode=control-group, SendSIGKILL=yes, Delegate=no, and cgroup-v2 population before reporting that the agent started.
6. Keep the candidate workspace as the only intended writable project area. The agent must not receive the backing image, lifecycle state directory, journal, watchdog controls, or privileged helper access.
7. On normal exit, timeout, cancellation, or error, prevent further candidate work, quiesce the exact scope, and independently verify that its cgroup contains no processes or threads before allowing finalization.
8. Return a structured result to the controller; a zero exit code alone is not proof of safe completion.

The adapter is an execution boundary, not a vendor-specific SDK. Vendor-specific command construction belongs in a small replaceable adapter implementation and must not weaken scope ownership or journal rules.

## 4. Candidate-scope observer and quiescence

The existing scripts/process_scope.py observer originally covered only the watchdog service ControlGroup. A separate candidate call path now reuses its hardened descriptor-relative, no-follow cgroup-v2 reader through inspect_cgroup_v2_scope(...).

The implemented observer and quiescer enforce:

- assert_candidate_scope_available(...) runs before launch intent. It requires the exact derived unit to be not-found, no matching systemd job, and the exact derived cgroup directory to be absent. Existing units or cgroup paths are collisions, never candidates to adopt.
- inspect_candidate_scope(...) accepts only the complete immutable schema-v6/v7/v8 candidate identity. It queries only the derived unit and verifies exact Id, .scope identity, LoadState, ActiveState/SubState, run-bound Description, Slice=system.slice, exact derived ControlGroup, KillMode=control-group, SendSIGKILL=yes, and Delegate=no.
- The observer samples systemd properties and pending jobs before and after the cgroup read. It rejects state changes, matching pending jobs, malformed/noncanonical paths, symlinks, path traversal, missing ancestors, contradictory state, malformed process/thread IDs, and changing cgroup.events: populated.
- It checks both cgroup.procs and cgroup.threads; cgroup.events: populated also covers nested descendants that are not listed directly in the scope's files.
- An inactive or garbage-collected unit may count as empty only when no matching job is pending and the exact token-derived cgroup path is independently observed empty or its final directory is absent while all ancestors remain present.
- quiesce_candidate_scope(...) requires a schema-v6/v7/v8 LifecycleSession whose journal already contains the immutable candidate identity and a durable candidate_stop_intent or watchdog_candidate_stop_intent state. The caller must hold the shared per-run lifecycle_session lock for the entire operation.
- The quiescer invokes systemctl stop only for the exact verified candidate unit, then repeats the systemd/job/cgroup observation. A successful stop command alone never proves quiescence.

The read-only observer never calls systemctl stop/kill or writes cgroup files. The quiescer is the separate mutation path; it does not use broad process-name, PID-tree, or global systemd cleanup.

## 5. Lifecycle ordering and recovery gate

Required ordering:

1. Validate journal and hold the shared per-run lock.
2. Persist candidate launch intent.
3. Create and verify the exact candidate scope.
4. Run the external agent inside the scope.
5. Block new candidate work and quiesce the exact scope.
6. Independently prove candidate-scope emptiness.
7. Quiesce and independently verify the watchdog timer/service lease.
8. Only then allow the existing freeze/snapshot/unmount/restore/finalize sequence.

After a controller crash, recovery must rederive the exact scope from the journal, inspect it, and quiesce it before any remount or destructive lifecycle operation. Recovery must not restart the candidate agent. If scope identity, launch state, unit state, cgroup population, or pending jobs are ambiguous, remain BLOCKED and preserve the image and journal.

The watchdog's own service scope and the candidate agent scope are two distinct containment domains. Both must be checked independently.

## 6. Required tests before recovery integration

- deterministic unit naming for minimum/maximum valid run IDs and valid 64-hex tokens;
- rejection of malformed run IDs/tokens and overlong/invalid unit names;
- collision with an existing exact-name unit and wrong unit identity;
- launch-intent crash before invocation, during systemd-run, after scope creation, and before activation confirmation;
- active, inactive, unloaded, and garbage-collected transient scope observations;
- pending start/stop jobs and races between inspection and quiescence;
- populated cgroup with direct child, detached descendant, process, and thread cases;
- malformed/missing cgroup files, symlinks, path traversal, missing ancestors, and changing population;
- proof that observer is read-only and quiescer mutates only the exact candidate scope;
- normal exit, timeout, cancellation, parent-controller crash, and watchdog/finalizer lock contention;
- a live Ubuntu 24.04 systemd integration probe proving the external child and detached descendants are contained and the exact scope can be quiesced.

Implemented observer/quiescer coverage includes identity and collision preflight, exact unit/Description/Slice/ControlGroup/kill policy, pending jobs, unloaded/garbage-collected scopes, symlink and missing-ancestor rejection, systemd-state and cgroup-population races, durable journal stop-state requirements, stop failures, and post-stop reactivation checks. A privileged Ubuntu 24.04 live probe launches a detached setsid() descendant, proves it remains in the exact cgroup after its parent exits, and verifies that the exact scope can be quiesced.

Still required before recovery integration: launch-intent crash windows, controller adapter wiring, watchdog actor wiring, actual lock-contention integration, timeout/cancellation/crash matrix, and recovery/finalizer integration.

Do not enable workspace quota or claim end-to-end recovery until those remaining stages and the full crash-injection matrix pass on the exact candidate HEAD.

## 7. Implemented journal boundary (schema v6/v7)

The journal now has an explicit v6 format for candidate-enabled runs. It adds a write-once candidate identity (derived scope unit, canonical argv digest, adapter ID, and launch-intent revision) and explicit launch/start/stop/quiescence states. The watchdog path has separate candidate-stop intent and verified-stopped states; an existing candidate identity blocks direct watchdog unmount.

Schema v5 remains strict and readable as a legacy format, but cannot enter candidate lifecycle states. New candidate-enabled runs must be created as schema v6/v7. No automatic migration is performed. This journal implementation does not itself launch or stop a process: the controller adapter and independent candidate-scope observer must supply the external evidence before advancing these states.



## 8. Candidate-scope observer/quiescer implementation checkpoint — 2026-12-05

Implemented on PR #13 at code HEAD 52e75e1779cb6fb2451ab0e64b6f15465beed6ef:

- scripts/candidate_process_scope.py provides collision preflight, read-only exact-unit observation, and lock-session-gated quiescence.
- scripts/process_scope.py exposes a generic hardened cgroup-v2 scope reader; the watchdog observer continues to use the same primitives.
- scripts/candidate_scope.py derives the exact scope unit, cgroup path, and non-secret Description fingerprint from the journal run identity.
- Unit coverage and the privileged live systemd detached-descendant probe pass.
- Exact code HEAD CI: Validate standard 47568796568 and Linux sandbox probe 47568796608 both SUCCESS. Validate standard ran 287 tests (7 skipped); the candidate live systemd probe passed.

Not implemented by this checkpoint: controller-owned agent adapter/launcher, wiring into watchdog/recovery actors, durable lifecycle orchestration around launch/stop, full crash-injection matrix, end-to-end recovery, and workspace quota rollout.