# Candidate lifecycle journal schema v6

**Status:** frozen schema-v6 journal format and transition graph. Candidate lifecycle actors and scope observer/quiescer are implemented for v6/v7; no complete agent launcher, watchdog actor, or recovery actor is claimed.  
**Compatibility:** schema v5 remains a separately validated legacy format. No automatic migration is performed.

## 1. Why v6 exists

Schema v5 has a strict identity key set and a strict transition graph. It cannot represent the candidate agent's launch intent, verified activation, or independently verified quiescence. V6 adds only the durable candidate identity and explicit lifecycle states required for that boundary. Existing v5 fields and their validation rules are reused unchanged.

The journal is a durable state snapshot with a monotonically increasing revision, not an append-only event log. A state transition is evidence only when the responsible controller/observer has completed the corresponding external check before writing it.

## 2. Schema shape

The top-level keys remain exactly:

- `schema_version`: integer `6`;
- `run_id`, `run_token`, `created_at`;
- `state`;
- `revision`;
- `identity`.

Schema-v6 `identity` contains every schema-v5 identity field unchanged, plus exactly one new key:

- `candidate`: `null` before candidate launch intent, otherwise an immutable object with exactly:
  - `scope_unit`: exact deterministic name `agent-candidate-{run_id}-{run_token}.scope`;
  - `argv_sha256`: lowercase 64-character SHA-256 digest of the canonical serialized argv vector (never store credentials or secret environment values in argv);
  - `adapter_id`: stable lowercase identifier for the selected vendor-neutral/vendor-specific adapter implementation;
  - `launch_intent_revision`: journal revision that first persisted candidate launch intent.

The scope unit is derived from the exact run ID and 256-bit run token. The journal stores the derived value as an independently checked binding; the controller and watchdog must recompute it and compare it byte-for-byte. The candidate object is write-once. It remains present after the agent stops so a restarted controller/watchdog can rederive and inspect the same scope. Do not store PID, process name, arbitrary caller-supplied unit name, API keys, or mutable process lists as candidate identity.

The digest binds the journal to the requested argv without persisting command contents. The adapter ID selects the adapter contract, not a permission grant. The controller must still validate the configured executable, working directory, environment allowlist, and workspace boundary before launch.

## 3. Candidate state transitions

The existing schema-v5 states and their transitions remain unchanged except for the explicitly listed v6 edges below.

| Current state | Next state | Required meaning before writing next state |
|---|---|---|
| `lease_armed` | `candidate_launch_intent` | Persist candidate identity and argv digest before any systemd launch side effect |
| `candidate_launch_intent` | `candidate_started` | Exact transient scope is active, unit identity and ControlGroup match, and candidate is confirmed inside that scope |
| `candidate_launch_intent` | `candidate_stop_intent` | Launch failed or was cancelled; controller is beginning exact-scope reconciliation |
| `candidate_started` | `candidate_stop_intent` | Normal exit, timeout, cancellation, or operator stop requested; no new candidate work may be accepted |
| `candidate_stop_intent` | `candidate_stopped` | Exact scope has been independently inspected/quiesced and cgroup-v2 process/thread population is proven empty |
| `candidate_stopped` | `lease_stop_intent` | Candidate quiescence is complete; normal watchdog lease shutdown may begin |
| `lease_stop_intent` | `watchdog_expiry_intent` | Watchdog expiry raced with normal lease shutdown; candidate scope must be rechecked before unmount |

All candidate states may fail closed to `blocked` under the existing terminal safety rule. There is no transition from a candidate state back to `candidate_started`, and recovery never restarts the agent.

### Watchdog expiry while a candidate may exist

The watchdog branch must not unmount the workspace until it has independently quiesced the candidate scope. Expiry is also permitted to preempt the normal `lease_stop_intent` stage; this race takes the same watchdog candidate-stop path and does not trust the earlier normal-stop observation:

| Current state | Next state | Required meaning |
|---|---|---|
| `candidate_launch_intent`, `candidate_started`, `candidate_stop_intent`, or `candidate_stopped` | `watchdog_expiry_intent` | Watchdog expiry is durably recorded; candidate may still be alive |
| `watchdog_expiry_intent` | `watchdog_candidate_stop_intent` | Candidate identity exists; watchdog is reconciling the exact derived scope |
| `watchdog_candidate_stop_intent` | `watchdog_candidate_stopped` | Exact candidate scope is independently proven empty |
| `watchdog_candidate_stopped` | `watchdog_unmount_intent` | Candidate can no longer access the workspace; only now may watchdog unmount |
| `watchdog_expiry_intent` | `watchdog_unmount_intent` | Allowed only when candidate identity is null (agent was never launched) |

The schema validator enforces the conditional edge: a journal containing candidate identity cannot transition directly from `watchdog_expiry_intent` to `watchdog_unmount_intent`. It must pass through the watchdog candidate-stop states. The existing watchdog lease-stop and recovery branch then continues unchanged.

## 4. Crash interpretation

- Crash before the `candidate_launch_intent` journal write: no launch is authorized; no scope may be created.
- Crash after launch intent but before the external launch: scope may or may not exist. Reconciliation checks the exact derived name and fails closed on ambiguity.
- Crash during `systemd-run` or before `candidate_started`: do not assume launch failed. Inspect and quiesce the exact scope.
- Crash in `candidate_started`: agent may still be running; recovery must stop and independently prove scope emptiness.
- Crash in `candidate_stop_intent` or `watchdog_candidate_stop_intent`: stop may have partially completed; repeat exact-scope inspection and quiescence idempotently.
- Crash after `candidate_stopped` or `watchdog_candidate_stopped`: re-verify the exact derived scope and pending systemd jobs before destructive operations; the journal state alone is not a live process observation.
- Any unknown unit, conflicting unit identity, pending job, populated cgroup, unreadable cgroup state, or contradictory journal state blocks recovery and preserves the backing image.

## 5. Schema-v5 compatibility policy

- Schema v5 remains readable and validated by its original strict validator.
- Schema-v5 identity does not gain a `candidate` key, and its state enum/transition graph is not extended.
- Candidate lifecycle transitions on a v5 journal are rejected with an explicit schema-v6 requirement.
- No implicit v5-to-v6 conversion, field insertion, or state reinterpretation occurs.
- Existing v5-only lifecycle operations remain available for runs that never use a candidate agent. A candidate-enabled controller must require a newly created schema-v6 journal before launching an agent.
- A separate v5 migration is out of scope. If ever required, it must be designed and tested as a distinct operation with explicit operator authorization and crash-safe atomicity.

## 6. Implementation boundary

Implemented in this stage:

- strict schema-v6 validation layered over the unchanged schema-v5 identity validator;
- immutable candidate identity validation and deterministic scope-name binding;
- v6 transition graph and conditional watchdog gate;
- schema-v5 compatibility and schema-v5 candidate-launch rejection;
- unit tests for normal and watchdog candidate transitions, malformed identity, and legacy behavior.

Not implemented by this stage:

- adapter process launch inside the systemd scope;
- live proof that a real external agent and all detached descendants are inside the scope;
- watchdog/recovery actor wiring to the candidate states;
- schema-v6 full crash-injection matrix.

The candidate-scope observer/quiescer and journal-locked launch/start/stop actors were implemented in subsequent stages. Schema v7 adds the separate pre-side-effect lease-arm intent; see [schema v7](CANDIDATE-JOURNAL-SCHEMA-V7.md).

No workspace quota, full recovery, or production readiness is claimed until those remaining items pass CI and live Linux integration tests on the exact candidate HEAD.
