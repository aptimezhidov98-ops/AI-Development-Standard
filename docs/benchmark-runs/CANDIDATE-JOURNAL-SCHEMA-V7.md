# Candidate lifecycle journal schema v7

**Status:** implemented journal-format and transition-graph contract; lease creation, watchdog actor wiring, and end-to-end recovery remain unimplemented.
**Compatibility:** schema v5 and v6 remain separately validated, unchanged formats. No automatic migration is performed.

## 1. Why v7 exists

Schema v6 records a lease only in `lease_armed`, after the external systemd timer/service creation is expected to have completed. That leaves a crash window: systemd may have created one or both units before the controller durably records their exact names and run binding.

Schema v7 closes the journal-ordering gap. It writes the exact immutable lease unit-pair identity in a durable `lease_arm_intent` state **before** any systemd creation side effect. Only after an independent runtime inspection confirms the exact timer/service relationship may the journal advance to `lease_armed`.

This is a journal contract, not a claim that the systemd lease creator or watchdog actor is already implemented.

## 2. Schema shape and compatibility

The top-level keys remain unchanged from v6:

- `schema_version`: integer `7`;
- `run_id`, `run_token`, `created_at`;
- `state`;
- `revision`;
- `identity`.

The identity keys remain exactly those of schema v6:

- `workspace`, `image`, `loop`, `mount_history`, `current_mount`;
- `lease`, `snapshot`, `displaced`, `candidate`.

The lease identity is write-once and contains exactly `timer_unit`, `service_unit`, `run_token`, and `timer_trigger`. In v7 it is persisted together with `mounted → lease_arm_intent`, before systemd is invoked. It is not proof that the units exist or are active.

Schema v5 and v6 validators and transition graphs are unchanged. Existing records are not rewritten or migrated. A v5/v6 journal cannot use the v7-only state.

## 3. Lease-arm state transitions

| Current state | Next state | Required meaning |
|---|---|---|
| `mounted` | `lease_arm_intent` | Persist the exact deterministic timer/service unit pair and run-token binding before any systemd side effect |
| `lease_arm_intent` | `lease_armed` | Independently inspect exact systemd units: timer active, service inactive as expected, no matching pending job, and properties/trigger relationship match the durable identity |
| `lease_arm_intent` | `watchdog_expiry_intent` | The timer may have fired during the arm/confirmation race; watchdog recovery must reconcile the exact recorded units and mount |
| Any nonterminal state | `blocked` | Preserve all evidence when observations are ambiguous or contradictory |

There is no direct `mounted → lease_armed` transition in v7. There is no transition from `lease_arm_intent` back to `mounted`, and no generic retry that silently changes the recorded unit pair.

## 4. Crash interpretation

A controller restart that finds `lease_arm_intent` must not infer success or failure from the journal alone:

- If the exact timer and service pair is present and all runtime properties match, a future lease actor may record `lease_armed`.
- If no matching units exist, a future controller may retry only after an exact collision/preflight check using the same immutable unit names.
- If only one unit exists, a conflicting unit/job exists, the token/trigger/properties differ, or runtime state cannot be inspected, remain blocked and preserve the workspace image and journal.
- If the watchdog service is already running because the timer fired in the race, it must reconcile the recorded run under the shared lock. It must not assume that `lease_armed` was persisted.
- Never delete, stop, or adopt an unrelated systemd unit based only on a name or partial match.

The v7 journal stores intent and identity. Independent systemd observations remain the only evidence that the lease is actually armed or quiescent.

## 5. Candidate lifecycle compatibility

Schema v7 preserves the v6 candidate identity shape and candidate state graph. The existing journal-first candidate launch actor, candidate-start actor, and candidate-stop actor accept both v6 and v7 journals. Candidate launch remains permitted only from `lease_armed`, never from `lease_arm_intent`.

The candidate identity remains immutable and derived from the exact run ID/token. The candidate scope must still be independently inspected and proven empty before workspace unmount or recovery.

## 6. Implementation boundary

Implemented in this stage:

- strict schema-v7 validation with the unchanged v6 identity shape;
- a v7-only `lease_arm_intent` state;
- exact lease identity persisted at the intent transition;
- no direct mounted-to-armed shortcut in v7;
- explicit watchdog-expiry race edge from lease-arm intent;
- v5/v6 compatibility tests and candidate actor acceptance for v7.

Not implemented by this stage:

- systemd timer/service creation actor;
- runtime lease-arm confirmation actor;
- watchdog actor invoking candidate quiescence and exact mount unmount;
- recovery actor, snapshot/restore orchestration, and crash-injection matrix;
- production workspace quota.

No automatic migration, end-to-end recovery, or production readiness is claimed.
