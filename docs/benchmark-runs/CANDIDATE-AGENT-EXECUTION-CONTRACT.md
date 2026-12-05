# Candidate agent execution and process-scope contract

**Status:** architecture decision and implementation contract; not an implementation or production-readiness claim.  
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

For schema-v5-compatible identity derivation, the candidate scope unit name is deterministic:

    agent-candidate-{run_id}-{run_token}.scope

- run_id must pass the journal's existing strict run-ID validation.
- run_token must be the exact 64-character lowercase hexadecimal token already stored in the journal.
- The full unit name is derived by one shared helper; callers must not supply arbitrary unit names.
- The maximum name length under current validation is 167 characters, below systemd's 255-character unit-name limit.
- The random run token makes names unique across runs; an already-loaded unit with the derived name is a collision and must fail closed, never be adopted.
- The exact unit name and its expected cgroup path are derived independently by the controller and watchdog from the same journal identity. A PID, process name, workspace path, or generic runner scope name is not an acceptable substitute.

The candidate unit is derived from the run ID/token and stored as a checked immutable binding in the schema-v6 candidate identity. Schema v5 cannot represent launch intent, verified activation, or verified quiescence and remains a separate legacy format. See docs/benchmark-runs/CANDIDATE-JOURNAL-SCHEMA-V6.md for the exact v6 fields, transitions, watchdog gate, crash interpretation, and v5 compatibility policy.

## 3. Controller-owned adapter boundary

The adapter contract must:

1. Acquire/use the existing per-run lifecycle lock and validate the journal's run ID/token before launch.
2. Derive the exact candidate scope name from that journal; reject a pre-existing unit or pending job before launch.
3. Persist launch intent before the external side effect.
4. Launch the configured agent command inside that exact transient systemd scope, preserving only explicitly allowed environment and working-directory values.
5. Verify the live unit ID, expected scope type, ActiveState/SubState, ControlGroup, cgroup-v2 hierarchy, and run ownership before reporting that the agent started.
6. Keep the candidate workspace as the only intended writable project area. The agent must not receive the backing image, lifecycle state directory, journal, watchdog controls, or privileged helper access.
7. On normal exit, timeout, cancellation, or error, prevent further candidate work, quiesce the exact scope, and independently verify that its cgroup contains no processes or threads before allowing finalization.
8. Return a structured result to the controller; a zero exit code alone is not proof of safe completion.

The adapter is an execution boundary, not a vendor-specific SDK. Vendor-specific command construction belongs in a small replaceable adapter implementation and must not weaken scope ownership or journal rules.

## 4. Candidate-scope observer and quiescence

The existing scripts/process_scope.py observer covers the watchdog service ControlGroup only. Candidate-agent observation must be a separate call path using the same hardened no-follow, descriptor-relative cgroup-v2 reading primitives, but with candidate-specific identity checks.

The observer/quiescer must:

- query only the exact token-derived scope unit;
- verify exact Id, unit type, LoadState, ActiveState, SubState, and ControlGroup;
- reject a mismatched unit, malformed/noncanonical cgroup path, symlink, path traversal, missing ancestor, contradictory state, pending start/stop job, changing population, or unknown result;
- enumerate both processes and threads and recheck cgroup.events: populated after enumeration;
- never infer candidate-scope emptiness from the watchdog service's empty cgroup;
- terminate only the exact candidate scope after ownership is verified; do not use broad process-name, PID-tree, or global systemd cleanup;
- account for systemd garbage-collection of inactive transient scopes. A missing/unloaded scope may count as empty only when the exact derived identity is known, no matching unit/job is active or pending, and the cgroup hierarchy confirms that no candidate process can remain. Ambiguous observations block recovery/finalization.

Observation and mutation are separate operations. The read-only observer must not call systemctl stop/kill or write cgroup files.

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

Do not enable workspace quota or claim end-to-end recovery until these tests, actor integration, and the full crash-injection matrix pass on the exact candidate HEAD.

## 7. Implemented journal boundary (schema v6)

The journal now has an explicit v6 format for candidate-enabled runs. It adds a write-once candidate identity (derived scope unit, canonical argv digest, adapter ID, and launch-intent revision) and explicit launch/start/stop/quiescence states. The watchdog path has separate candidate-stop intent and verified-stopped states; an existing candidate identity blocks direct watchdog unmount.

Schema v5 remains strict and readable as a legacy format, but cannot enter candidate lifecycle states. New candidate-enabled runs must be created as schema v6. No automatic migration is performed. This journal implementation does not itself launch or stop a process: the controller adapter and independent candidate-scope observer must supply the external evidence before advancing these states.

