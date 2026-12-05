# Candidate lifecycle journal schema v7

**Status:** implemented journal format, transition graph, and controller-owned systemd lease creation/reconciliation actor. Watchdog expiry handling, controller recovery orchestration, and end-to-end crash recovery remain unimplemented.
**Compatibility:** schema v5 and v6 remain separately validated, unchanged formats. No automatic migration is performed.

## 1. Why v7 exists

Schema v6 records a lease only in `lease_armed`, after the external systemd timer/service creation is expected to have completed. That leaves a crash window: systemd may have created one or both units before the controller durably records their exact names and run binding.

Schema v7 closes the journal-ordering gap. It writes the exact immutable lease unit-pair identity in a durable `lease_arm_intent` state **before** any systemd creation side effect. Only after an independent runtime inspection confirms the exact timer/service relationship may the journal advance to `lease_armed`.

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
| `lease_arm_intent` | `watchdog_expiry_intent` | The timer may have fired during the arm/confirmation race; watchdog handling must reconcile the exact recorded units and mount |
| Any nonterminal state | `blocked` | Preserve all evidence when observations are ambiguous or contradictory |

There is no direct `mounted → lease_armed` transition in v7. There is no transition from `lease_arm_intent` back to `mounted`, and no generic retry that silently changes the recorded unit pair.

## 4. Crash interpretation

A controller restart that finds `lease_arm_intent` must not infer success or failure from the journal alone:

- If the exact timer and service pair is present and all runtime properties match, `reconcile_systemd_lease_arm` records `lease_armed`.
- If no matching units exist, `reconcile_systemd_lease_arm` may create only the same immutable pair after exact collision/preflight checks.
- If only one unit exists, a conflicting unit/job exists, the token/trigger/properties differ, or runtime state cannot be inspected, remain in the durable intent state and fail closed; preserve the workspace image and journal.
- If the watchdog service is already running because the timer fired in the race, it must handle the recorded run under the shared lock. It must not assume that `lease_armed` was persisted.
- Never delete, stop, or adopt an unrelated systemd unit based only on a name or partial match.

The v7 journal stores intent and identity. Independent systemd observations remain the only evidence that the lease is actually armed or quiescent.

## 5. Candidate lifecycle compatibility

Schema v7 preserves the v6 candidate identity shape and candidate state graph. The existing journal-first candidate launch actor, candidate-start actor, and candidate-stop actor accept both v6 and v7 journals. Candidate launch remains permitted only from `lease_armed`, never from `lease_arm_intent`.

The candidate identity remains immutable and derived from the exact run ID/token. The candidate scope must still be independently inspected and proven empty before workspace unmount or recovery.

## 6. Implementation boundary

Implemented:

- strict schema-v7 validation with the unchanged v6 identity shape;
- v7-only `lease_arm_intent` state and exact lease identity persisted before side effects;
- no direct mounted-to-armed shortcut; explicit watchdog-expiry race edge from arm intent;
- deterministic `systemd_lease_identity`, exact unit collision/pending-job preflight;
- `arm_systemd_lease`: durable intent/readback → systemd-run → independent exact runtime inspection → `lease_armed`;
- `reconcile_systemd_lease_arm`: safe continuation from durable intent, reusing only the exact recorded unit pair; partial/ambiguous states fail closed;
- v5/v6 compatibility and v6/v7 candidate actor tests;
- real Ubuntu 24.04 systemd integration proving timer/service creation, readback and exact-pair quiescence.

Not implemented:

- watchdog expiry handler that independently proves the timer fired, stops only the exact timer, quiesces the exact candidate scope, and unmounts the exact workspace while allowing its own service process to exit normally;
- controller recovery actor, snapshot/restore orchestration, and complete crash-injection matrix;
- production workspace quota.

Verification on exact code HEAD `06c7f2933b7911e1c4a1cfdbe243748df0800d48`: 337 tests, 8 skipped; Validate standard #47577708347 and Linux sandbox probe #47577708319 SUCCESS. The subsequent documentation-only PR head is `f4960a319341f3bb0d67650874f04f2f2d32b462`; its Validate standard and Linux sandbox probe runs also succeeded.

No automatic migration, end-to-end recovery, or production readiness is claimed.
