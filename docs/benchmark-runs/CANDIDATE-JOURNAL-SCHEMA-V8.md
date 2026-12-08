# Candidate journal schema v8

**Status:** implementation in progress; this document defines the schema boundary, not a claim that workspace recovery is production-ready.

## Purpose

Schema v8 closes a recovery identity gap in schema v7. Earlier schemas record the workspace path and the device/inode of its parent directory, but not the device/inode of the underlying mountpoint directory. After watchdog unmount, a replacement directory could occupy the same path under the same parent and pass the older path/parent checks.

Schema v8 records the underlying mountpoint identity before the first ext4 mount.

## Workspace identity

The schema-v8 `identity.workspace` object has exactly these fields:

- `path`: canonical absolute workspace mountpoint path;
- `parent_device`, `parent_inode`: device/inode of the pinned parent directory;
- `target_device`, `target_inode`: device/inode of the underlying, unmounted mountpoint directory.

All four numeric identity fields are nonnegative integers (booleans are rejected). The target fields are mandatory from the initial `image_create_intent` record onward. They are write-once and remain unchanged through the lifecycle.

Capture the identity before the first mount with `capture_workspace_identity()`. The helper opens the parent and target without following symlinks, verifies the target is a root-controlled directory when running as root, and returns the canonical identity object. `_open_workspace_target()` compares the live target device/inode whenever the v8 fields are present. `verify_workspace_identity()` performs an explicit reopen-and-compare check.

The ext4 mount operation continues to use the fd-pinned target. It must not infer the original target identity from a mounted ext4 root; the recorded values describe the underlying directory that becomes visible again only after unmount.

## Compatibility

- Schema-v5, schema-v6, and schema-v7 validators remain strict and unchanged. They do not accept v8-only target fields.
- Schema-v5/v6 transition graphs remain unchanged. Schema-v7 retains its watchdog expiry and post-exit path through `recovery_required`, but transitions into recovery inspection/remount states are now rejected unless the journal is schema v8. This is a deliberate fail-closed restriction because v7 cannot prove the original mountpoint identity.
- Schema-v8 uses the same lifecycle states and transition graph as v7, including recovery inspection/remount transitions. Its other identity fields and invariants are validated by projecting only the two v8 workspace fields out and invoking the strict v7 validator.
- There is no in-place migration. An existing v5/v6/v7 journal cannot be assigned a target inode by inference.
- Schema-v7 journals may continue through their existing watchdog expiry and post-exit lease reconciliation paths, but they are not eligible for automatic workspace recovery because the original mountpoint identity is unavailable.
- Schema-v8 is accepted by the systemd lease, watchdog expiry/reconciliation, and candidate-scope lifecycle gates.
- The journal-first candidate launch, start-confirmation, and stop/quiescence actors also accept schema v8. They reuse the unchanged v7 candidate identity and transition contract while preserving the additional v8 workspace target identity; v5/v6/v7 validators remain strict and unchanged.

## Recovery gate

Before a schema-v8 recovery actor may mount the recorded loop device, it must independently verify:

1. the recorded parent directory device/inode;
2. the underlying mountpoint device/inode;
3. the exact original image and loop attachment;
4. absence of the prior mount generation in the recorded mount namespace;
5. exact watchdog timer/service quiescence;
6. an empty candidate process scope, when candidate identity exists;
7. absence of another run claiming the same workspace or image.

Any missing or conflicting observation must fail closed. No new loop device may be allocated during recovery. The recovery actor, freeze/snapshot/restore path, and crash-injection matrix remain unfinished; workspace quota remains disabled.
