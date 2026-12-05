# Linux benchmark sandbox: design and acceptance criteria

## Decision status

**Opt-in integration implemented; optional aggregate cgroup controls are available, while disk quota remains incomplete.** `agent_benchmark_generic.py` now supports `sandbox.mode: required` and wraps both baseline and final acceptance commands in Bubblewrap. Profiles can additionally set `sandbox.cgroup_mode: required` to enforce aggregate CPU, memory, and task ceilings through a transient systemd scope. The mode is opt-in; profiles without the setting retain the legacy unsandboxed behavior and must only be used with trusted code. A required-mode failure never falls back to unsandboxed execution. This is an OS namespace/filesystem boundary plus optional cgroup enforcement, not a VM or a complete resource-control policy.

The first target is GitHub Actions `ubuntu-24.04`. The probe installs Ubuntu's `bubblewrap` and `apparmor-profiles` packages, then tests a private user/PID/network namespace and a minimal filesystem. It must not disable `kernel.apparmor_restrict_unprivileged_userns`.

## Ubuntu 24.04 prerequisite

Ubuntu 24.04 can restrict unprivileged user namespaces through AppArmor. Installing `bubblewrap` alone is therefore not a sufficient readiness check. The distro package `apparmor-profiles` provides the optional `bwrap-userns-restrict` profile at:

```text
/usr/share/apparmor/extra-profiles/bwrap-userns-restrict
```

The CI probe first tries Bubblewrap as the unprivileged runner user. Only if that fails does it load this narrow profile. It must never set `kernel.apparmor_restrict_unprivileged_userns=0`, run candidate code with sudo, or install Bubblewrap setuid.

If the profile is absent or Bubblewrap still cannot create the required namespaces, the probe must fail closed. Do not silently run the candidate without a sandbox.

## Minimum filesystem contract

The intended candidate process should receive only:

- the copied benchmark workspace, mounted read/write at a fixed path;
- the required language runtime and explicitly declared runtime dependencies, mounted read-only;
- a private temporary filesystem, mounted read/write at `/tmp`, with an explicit byte-size ceiling (`sandbox.tmpfs_bytes`, default 64 MiB; allowed range 1 MiB–1 GiB);
- isolated `/proc` and a minimal `/dev` supplied by Bubblewrap.

The candidate must not receive mounts for the host home directory, repository checkout, Git credentials, Actions token, runner temporary directory, artifact directory, host `/run`, or host `/var`. Evidence files remain outside the candidate's mount namespace and are written by the trusted parent process.

The current Python runtime uses `/usr/bin/python3` and read-only `/usr`, `/lib`, and `/lib64` mounts. The runner entry-point is exposed as one read-only file at `/opt/benchmark/runner.py`; the candidate workspace is mounted read/write at `/workspace`. The checkout and evidence directory are not mounted. Do not bind the host root filesystem merely to make arbitrary runtimes work. Profiles requiring additional interpreters or dependencies need a separately reviewed runtime-mount design.

## Namespace and process contract

- Create private user, PID, network, IPC, UTS and (where supported) cgroup namespaces. The runner explicitly requests these namespaces and uses Bubblewrap `--disable-userns` to prevent candidate code from creating nested user namespaces.
- Do not share the host network namespace. A network-isolation failure is a hard failure, not a reason to retry with `--share-net`.
- Use `--die-with-parent` and a dedicated process group; retain parent-side timeout and descendant cleanup.
- The candidate runs as nonzero UID/GID 65534 inside the private user namespace, mapped to the invoking runner identity on the host. It is not host root; the runner drops capabilities before candidate execution.
- A successful namespace probe does not establish a syscall policy. Evaluate a seccomp policy separately before claiming syscall-level containment.

## Resource limits

The runner enforces and tests:
- wall-clock timeout and process-group cleanup;
- per-process CPU time via `RLIMIT_CPU` (default 60 seconds);
- per-process virtual address space via `RLIMIT_AS` (default 2 GiB);
- per-file size via `RLIMIT_FSIZE` (default 64 MiB);
- per-process open-file descriptors via `RLIMIT_NOFILE` (default 128);
- per-sandbox-UID process/thread count via `RLIMIT_NPROC` (default 128);
- private `/tmp` tmpfs byte size via Bubblewrap `--size` (default 64 MiB; configurable 1 MiB–1 GiB); this does not impose a separate inode ceiling.
- combined captured stdout/stderr via bounded incremental capture (default 8 MiB), terminating the sandbox process group on overflow.

### Optional aggregate cgroup controls

Profiles can set `sandbox.cgroup_mode: required` to run Bubblewrap inside a transient systemd scope. This requires a privileged system systemd manager and non-interactive `sudo`, plus `systemd-run`, `runuser`, and `systemctl`. The systemd scope is created by the trusted host wrapper, which drops to the invoking runner's ordinary UID/GID before launching Bubblewrap. Candidate code still runs as UID/GID 65534 inside the user namespace, with no Linux capabilities.

The scope applies:
- `MemoryMax=memory_bytes` for aggregate memory across the sandbox;
- `CPUQuota=cpu_quota_percent` for aggregate CPU (default 100%, i.e. one CPU);
- `TasksMax=processes + 8` for the whole scope, leaving a small allowance for trusted launch helpers while `RLIMIT_NPROC` caps candidate tasks.

Before Bubblewrap starts, a trusted host-side guard reads `memory.max`, `pids.max`, and `cpu.max` and verifies that the requested limits are actually active. On timeout or output overflow, the runner kills every process in the systemd scope, stops the unit, and verifies that `pids.current` is zero. If the required scope cannot be created or cleanup cannot be verified, the command fails; there is no fallback to weaker execution.

`cgroup_mode` defaults to `disabled`. Without it, the runner still enforces the per-process and per-sandbox-UID limits above, but does not claim aggregate CPU or memory containment. The private `/tmp` byte size is capped, but its inode count is not separately capped. Total writable workspace disk quota is not currently enforced; the current workspace remains a host bind mount. The CI probe demonstrates that a privileged host tmpfs with both byte and inode ceilings can be mounted and cleaned up, but the runner does not yet own that mount lifecycle across `prepare` and `finalize`. The hosted runner does not delegate a writable cgroup directory to the job; the privileged transient systemd scope is the tested alternative on Ubuntu 24.04.

## Acceptance tests and remaining gaps

The dedicated CI probe must demonstrate all of the following on the actual hosted `ubuntu-24.04` runner:

1. Bubblewrap starts as the unprivileged runner user.
2. AppArmor's global unprivileged-user-namespace restriction remains enabled.
3. The candidate can create and modify files in its workspace.
4. The candidate can write to its private temporary filesystem.
5. The candidate cannot write to the read-only runtime mounts.
6. A file created in the host runner's temporary directory is not visible inside the sandbox.
7. Outbound network connection attempts fail from the sandbox.
8. The candidate sees an isolated PID/proc view.
9. A timeout terminates the sandbox and its descendants.
10. A candidate cannot access or rewrite the evidence directory or the checked-out repository.
11. When `cgroup_mode: required` is enabled, the systemd scope applies the configured aggregate memory, CPU and task ceilings, and detached descendants are killed during timeout cleanup.

The companion workflow verifies items 1-11 on the hosted runner and runs the actual runner integration tests. The focused integration suite covers hidden host/evidence paths, blocked host loopback, writable workspace, attempts to write to runtime/system paths, blocked nested user-namespace creation, unprivileged UID/GID mapping, zero candidate capabilities, process-count enforcement, systemd aggregate memory/CPU/task limits, detached-descendant cleanup under both normal and systemd-scope execution, host credential and runner-environment non-inheritance, fail-closed behavior, per-process resource ceilings, and a complete prepare/finalize/evidence-verification cycle. The latest confirmed hosted Ubuntu 24.04 run (commit `22f9b7f11b17f5bb28bbbddde665b5b5c1f61d9f`) completed all 26 focused sandbox tests and all 125 repository unit tests successfully. It also verified that candidate stdin is disconnected from the runner and that Linux finalization remains pinned to the locked artifacts-directory inode when the pathname is renamed and replaced. It confirmed aggregate limits of 256 MiB memory, 32 tasks, and 50% of one CPU in the systemd-scope probe; the runner integration also verified the configured cgroup values before candidate execution. A separate attempt to use systemd's `TemporaryFileSystem` property on a transient scope was rejected by the hosted systemd manager, so no workspace disk quota is claimed. Total workspace disk quota, additional runtime compatibility, and broader hostile escape attempts remain follow-up work.

## Workspace quota lifecycle investigation

The CI workflow now verifies a safe cleanup primitive for a bounded host tmpfs that outlives the process which created it:

- Mount a dedicated tmpfs with both byte and inode ceilings.
- Record the kernel mount ID in a root-owned marker outside the mount.
- Schedule cleanup through a transient systemd timer, independently of the creating shell.
- Before unmounting, the cleanup helper verifies the exact mount ID, target, filesystem type, and source. If the mount identity differs, it refuses to unmount anything.
- The CI probe deliberately has no shell EXIT trap; it passes only when the systemd timer removes the mount and marker.

This watchdog probe passed on the hosted Ubuntu 24.04 runner. It establishes that an independent timer can clean up an orphaned workspace mount on this runner. It does **not** mean the generic runner currently creates or manages such mounts. Integration across the separate `prepare` and `finalize` commands still requires a trusted mount-ownership record, bounded lease/expiry policy, cleanup on successful finalization, and conservative recovery after crashes or stale state. Until that lifecycle is implemented and tested end-to-end, workspace disk usage remains unbounded by the runner.

A further compatibility requirement is that `finalize` currently leaves the workspace at the caller-supplied path. A tmpfs integration must not silently make that path disappear or empty after finalization. The proposed lifecycle therefore needs to snapshot the bounded workspace to a durable sibling path, verify the snapshot, unmount only the recorded tmpfs, and atomically restore the durable workspace at the original path. If snapshot or verification fails, the run must not be reported as a successful completed run; the watchdog remains the bounded fallback for abandoned mounts. This preservation path needs explicit tests for regular files, symlinks, and special filesystem objects before the quota can be enabled by shipped profiles.

## Rollout rules

- Keep sandbox execution opt-in. Use `sandbox.cgroup_mode: required` when aggregate CPU/memory/task limits are required; do not claim a total workspace disk quota.
- Preserve the explicit `required` mode; if the sandbox is unavailable, return a clear non-zero error and never fall back to unsandboxed execution.
- Preserve a separately named trusted/local mode only if its weaker guarantees are unmistakable.
- Keep the trusted harness and evidence writer outside the candidate namespace.
- Test malicious fixtures for host-file reads, workspace escape, network access, background descendants, and evidence tampering.
- Update the runner documentation to distinguish filesystem integrity checks from OS-level isolation.

## References

- [Ubuntu Noble package file list for apparmor-profiles](https://packages.ubuntu.com/noble-updates/all/apparmor-profiles/filelist)
- [Bubblewrap project](https://github.com/containers/bubblewrap)
- [systemd-run manual](https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html)
- [systemd resource-control manual](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html)
- [Ubuntu 24.04 Bubblewrap/AppArmor compatibility notes](https://github.com/dfaerch/bubblewrap-on-ubuntu)


## Historical tmpfs workspace-quota protocol (superseded by the ext4 design below)

The following protocol records the earlier tmpfs proposal. Its generic safety requirements (shared locking, freeze, verified snapshot/restore, crash recovery, and fail-closed behavior) remain relevant, but tmpfs-specific ownership and reboot semantics are not the implementation target. The current workspace-quota backend must follow the disk-backed ext4 protocol below.


The watchdog experiment is a primitive, not yet a safe run lifecycle. The implementation must follow the protocol below; a best-effort mount/unmount pair is not acceptable.

### State and ownership

Each quota-enabled run has a cryptographically random run token and a root-owned state directory outside both the workspace and artifacts. The state record binds the token to the canonical workspace path, its parent directory identity, the tmpfs mount ID, mount target, filesystem type/source, byte and inode ceilings, systemd timer/unit identity, and lifecycle state. State files and helper executables must be created without following symlinks, with restrictive permissions, and updated atomically with file and parent-directory fsync.

The lifecycle is serialized by one root-owned lock per run. Both the finalizer and watchdog must acquire the same lock before inspecting or changing the mount. A watchdog that cannot acquire the lock must retry or exit without touching the mount; it must never race a snapshot or restore. The timer is a bounded lease, not an unconditional delayed unmount. Finalization must cancel/stop the timer while holding the lock and verify that it cannot run again before beginning preservation. A refreshed lease may only be issued by the trusted helper after validating the existing ownership record and mount identity.

### Prepare and handoff

1. Validate that the requested workspace path is absent, its parent is a real directory, and neither the workspace nor its parent resolves through a symlink. Pin the parent directory identity for subsequent operations.
2. Create the mountpoint and mount a dedicated tmpfs with both byte and inode ceilings. Do not mount over an existing user directory or an unverified path.
3. Record and verify the exact mount identity before copying the fixture. The mount must be writable by the candidate's unprivileged UID/GID, while the ownership record and cleanup controls remain inaccessible to the candidate.
4. Copy the fixture into the mounted workspace, run baseline checks there, and only then return PREPARED. The independent lease must already be armed before the runner hands control to the external agent.
5. If any prepare step fails, the helper may unmount only the exact mount it created. If identity checks fail, leave it mounted for the watchdog and report failure; never guess which mount to remove.

### Finalize and durable restoration

1. Acquire the per-run lock, validate the state record and mount identity, and stop the watchdog timer. Verify that no watchdog cleanup job is pending or executing.
2. Freeze the workspace against further writes before snapshotting. A read-only remount (or an equivalently strong, verified write barrier) must be established before copying; merely asking the external agent to stop is not a sufficient boundary.
3. Create a private staging directory beside the original workspace on the same durable filesystem as its parent. Copy without following symlinks. Preserve regular-file contents, modes, timestamps where supported, directory structure, and symlink text. Reject sockets, device nodes, FIFOs, unexpected hard-link semantics, and any object type the implementation cannot preserve safely. Never traverse a symlink target.
4. Verify the staging tree against a source inventory captured from the frozen mount. The inventory must include relative path, object type, mode, size/content digest for regular files, and link text for symlinks. Reject path traversal, duplicate normalized paths, unexpected mount crossings, and changes between inventory and copy.
5. Persist a journal transition indicating that the verified snapshot is durable. Unmount only after revalidating the exact recorded mount ID, target, type, and source. If unmount fails or identity differs, do not replace the original path and do not report success.
6. Restore by atomically renaming the now-unmounted mountpoint directory aside and renaming the verified staging directory into the original path, using directory-relative operations and fsync on the parent. Remove the displaced empty directory only after verifying the restored tree. The final path must contain the complete candidate workspace.
7. Mark the lifecycle complete, remove the ownership record, and stop/disable the lease only after restoration is verified. Evidence generation and the final run status must treat any failed preservation or cleanup step as BLOCKED, never HARNESS_PASS.

### Crash recovery and failure semantics

The durable journal must make every transition recoverable: mount created, fixture copied, lease armed, workspace frozen, snapshot copying, snapshot verified, mount removed, workspace restored, and cleanup complete. Recovery is idempotent and must inspect the journal, parent-directory identity, and current mount identity before acting. It must not infer ownership from a path name alone.

If the process crashes before a verified snapshot exists, keep the mount until the watchdog expires; do not silently discard the candidate files during eager cleanup. If it crashes after snapshot verification, recovery may complete the unmount/restore sequence from the durable staging directory after re-verifying its inventory. If it crashes during the two-rename restore window, recovery must reconcile the original path, displaced directory, and staging directory using the journal and inode identities; ambiguous states require manual recovery and a non-success status.

A reboot destroys tmpfs contents. The system must therefore report an interrupted run as incomplete and must not claim that candidate workspace data survived reboot. A lease cannot protect against power loss or reboot; this limitation must be explicit in user-facing documentation.

### Required test matrix before enabling quota profiles

- Full prepare → external writes → finalize → durable restore, including empty and deeply nested trees.
- Regular files, executable bits, timestamps, relative and absolute symlinks, dangling symlinks, and symlinks whose targets point outside the workspace.
- Explicit rejection of sockets, FIFOs, device nodes, unsupported hard links, mount points, and path components that change during traversal.
- Snapshot corruption, disk-full, inode exhaustion, read-only remount failure, unmount failure, and restore rename/fsync failure; none may produce a success status.
- Watchdog expiry before finalize, watchdog/finalize lock contention, timer cancellation race, duplicate finalize, duplicate watchdog execution, stale ownership record, replaced mount ID, changed mount type/source, and reused workspace path.
- Crash injection after every journal transition, including each rename in the restore sequence; recovery must be idempotent and must never remove an unowned mount or overwrite an unrelated directory.
- Verify that artifacts remain outside the candidate mount and that evidence is generated only after the durable workspace path has been restored.

Do not expose a workspace quota setting in shipped profiles until this protocol is implemented and the complete matrix passes on the supported Linux/systemd environment.


## Finalization artifact-path integrity

On Linux, finalization acquires an exclusive lock on the artifacts directory descriptor and retains that descriptor through the complete finalization lifecycle. Protected artifact reads traverse path components relative to the pinned descriptor with no-follow semantics; artifact validation, hashing, and atomic evidence writes are also descriptor-relative. This prevents a same-user process from redirecting finalization to a replacement directory merely by renaming the original artifacts path after the lock is acquired. The regression test `test_artifact_io_remains_pinned_after_directory_path_replacement` exercises both reads and writes after path replacement.\n\nThe Windows fallback uses a sibling lock file and pathname-based artifact operations because the current implementation does not have a native handle-relative file-I/O layer. Its static symlink checks and post-open directory identity check do not close the race between checking a path and opening it, and they do not pin subsequent artifact reads/writes to the original directory. This limitation affects both `finalize` and `verify-evidence`: internal SHA-256 consistency checks detect mismatched contents, but do not prevent a concurrent process from replacing paths or files during verification. Do not treat the Windows fallback as equivalent to the Linux descriptor-relative guarantee when artifacts may be modified concurrently by an untrusted process. A native Windows implementation must use directory/file handles, reject reparse points at each open, and perform operations against validated handles before this stronger guarantee can be claimed.


## Hosted CI verification of workspace quota primitives — 2026-12-05

On consolidated commit `e4d6fa3a2068ebf33ddda540f71cece8301ec223`, hosted Ubuntu 24.04 CI completed 26 focused Bubblewrap integration tests and 134 full repository unit tests successfully. The Linux probe also verified a privileged host tmpfs with a 64 MiB byte ceiling and 1024-inode ceiling, plus an independent systemd-timer watchdog that cleaned an orphaned tmpfs mount. Negative controls rejected a replaced mount ID, an ownership record with unsafe permissions, and a symlink substitution.

The optional probe for systemd's `TemporaryFileSystem` scope property failed with `Unknown assignment` on the hosted manager. This is a capability-probe result, not a workflow failure. Direct privileged tmpfs mounting and watchdog cleanup are available on the runner, but the generic runner does not yet create, own, preserve, restore, or recover a quota-backed workspace. The candidate workspace remains unbounded. Do not interpret the successful CI workflow as workspace-quota enforcement, and do not enable a workspace quota in shipped profiles until the required lifecycle and adversarial matrix above pass.


## Design decision: disk-backed ext4 image for workspace quotas — 2026-12-05

The earlier tmpfs-only workspace quota protocol is superseded as the preferred implementation direction by a fixed-size, disk-backed ext4 filesystem image mounted through a loop device. A tmpfs workspace is not preferred because its contents disappear when the host reboots and may be lost when an orphaned mount is cleaned up. The private `/tmp` inside Bubblewrap remains a separate bounded tmpfs and is not affected by this decision.

### Verified host capability

Hosted Ubuntu 24.04 CI verified that a 64 MiB ext4 image can be created with `mkfs.ext4 -N 1024 -m 0`, mounted through `mount -o loop,nodev,nosuid`, and used by the unprivileged runner account. The filesystem reported 1024 inodes, rejected additional inode and data allocations with `ENOSPC`, and retained a marker file after unmount/remount. The measured filesystem capacity was 62,607,360 bytes and the data-fill test wrote 60,817,408 bytes before the byte limit. This was a capability probe, not a production runner integration or a reboot test.

### Required production lifecycle

- Store the fixed-size image and ownership journal in a root-owned state directory outside both the candidate workspace and evidence directory. The image must never be mounted or writable through the candidate namespace except via the intended workspace mount.
- Format the image with an explicit inode count and zero reserved blocks; mount the loop filesystem with `nodev,nosuid`. Verify the exact loop backing-file identity, filesystem type, mount ID, mount target, image inode/device identity, byte limit and inode limit before returning `PREPARED`.
- The configured `workspace_image_bytes` is the maximum backing-image size, not the usable ext4 data capacity. Record and report both values. An inode limit is independently required.
- The root-owned state record binds a cryptographically random run token to the workspace path and parent identity, image path and inode identity, loop device, mount ID, filesystem type/source, limits, timer/unit identity and lifecycle state. State updates are atomic and fsynced.
- A single root-owned per-run lock is shared by the finalizer and watchdog. The watchdog may unmount only the exact recorded loop mount. It must preserve the backing image and journal for recovery; it must not delete candidate data on lease expiry.
- Before snapshotting, finalization stops the lease under the shared lock and establishes a verified read-only/write-freeze barrier. It creates a sibling staging tree without following symlinks, inventories and hashes supported objects, verifies the snapshot, and fsyncs it before unmounting.
- After verifying the exact mount and loop backing image, finalization unmounts the loop filesystem, atomically restores the verified staging tree at the requested workspace path, fsyncs the parent, and verifies the restored tree. Only then may it mark the run terminal and remove the backing image/state according to a documented retention policy.
- If the runner crashes before a verified snapshot exists, the watchdog unmounts the exact filesystem but preserves the image. A recovery operation must be able to remount that image and restore candidate data. If a crash occurs after snapshot verification, recovery must reconcile the journal and staging tree idempotently. Ambiguous states must remain BLOCKED and must never overwrite an unrelated path.

### Loop-device and kernel mount identity protocol

The mount operation must not delegate loop-device selection to `mount -o loop`. The privileged helper owns the complete image → loop device → mount relationship.

1. Open the backing image without following symlinks, relative to a pinned root-controlled parent directory. Keep the image file descriptor open while configuring and verifying the loop device. Compare its device, inode, and size with the durable journal identity.
2. Allocate a loop device explicitly through `/dev/loop-control`. Configure it against the already-open image descriptor with the Linux loop-device API, preferring atomic `LOOP_CONFIGURE` and requesting exclusive use where supported. Do not mount the image pathname directly and do not pass `-o loop`.
3. Read back loop status and verify the loop device major/minor, backing image device/inode, offset, and size limit. Cross-check the kernel's sysfs backing-file identity where available. Keep the loop device descriptor open for the entire mounted lifetime. A loop number or `/dev/loopN` pathname alone is never an ownership proof.
4. Persist and fsync a loop-attachment intent before attaching; after verifying the kernel binding, persist the exact loop identity. Persist a mount intent before invoking mount. These intent/confirmation stages must be represented explicitly in the journal state machine. Because schema version 1 has no such stages, implementation must introduce a new schema version and reject unsupported/ambiguous old records rather than silently reinterpret them.
5. Mount the explicit `/dev/loopN` device at the pinned workspace target with `nodev,nosuid`. Parse `/proc/self/mountinfo` after the operation and require exactly one entry for the target, filesystem `ext4`, and the major/minor matching the pinned loop device. Capture the kernel-assigned mount ID and source from this observed entry; never accept caller-supplied values as evidence of the kernel's assignment.
6. Before PREPARED handoff, revalidate the image descriptor/path identity, loop status and backing identity, target parent identity, unique mountinfo entry, mount ID, filesystem, source major/minor, and measured ext4 byte/inode limits. Store all observed identities in the journal.
7. Recovery reconciles each durable intent with mountinfo, loop status, sysfs, and the original image identity. A unique exact match can be advanced safely. A missing, reused, duplicate, or conflicting identity is BLOCKED. In particular, a crash after a successful mount but before the journal confirmation must not cause the watchdog to unmount by target path alone.
8. The watchdog and finalizer must acquire the same per-run lock before inspecting or changing loop/mount state. Both use the same exact-identity verifier. The watchdog preserves the image and journal; it never deletes candidate data on lease expiry.

The state machine must distinguish at least: image created, filesystem formatted, loop-attach intent, loop attached and verified, mount intent, mount observed and verified, lease armed, frozen, snapshot copying, snapshot verified, unmounted, workspace restored, complete, and blocked. Each external side effect has a durable intent before execution and a durable observation after successful verification. The exact transition table and schema validation belong in the helper and must be tested for every allowed, skipped, terminal, and blocked transition.

The test strategy must inject failure after loop allocation, after attach but before journal confirmation, after mount but before mount confirmation, and during detach/unmount. Parser unit tests must cover malformed and duplicate mountinfo records and loop-status mismatches. Privileged Ubuntu 24.04 probes must cover exclusive attachment, duplicate attachment detection, loop-device reuse, source/major-minor mismatch, mount-ID replacement, and recovery while preserving the backing image.

### Additional adversarial tests

In addition to the existing snapshot/restore and crash-injection matrix, test loop-device reuse, a replaced backing-image path, image inode/device substitution, changed mount source, duplicate loop attachments, concurrent mount/unmount, filesystem corruption, image truncation, host disk-full during image allocation, and watchdog cleanup while finalization holds the shared lock. Verify that watchdog cleanup never deletes the image and that only successful verified restoration permits image deletion.

Do not enable a workspace quota in shipped profiles until the complete lifecycle and test matrix pass on the supported Ubuntu 24.04 Linux environment. Windows remains a separate backend effort; macOS is not in scope.


## Ext4 watchdog cleanup and recovery probe — 2026-12-05

A second hosted Ubuntu 24.04 CI probe exercised an independent systemd-timer cleanup for an ext4 loopback workspace. The root-owned helper verified the ownership record, exact mount ID, ext4 type/source, loop-device backing-file path, and backing-image device/inode identity before unmounting. It preserved both the image and state record; after watchdog cleanup, CI remounted the same image and recovered the candidate marker file.

Negative controls rejected a stale mount ID, an ownership record with broad permissions, a symlink ownership record, and a replaced backing-image inode. The helper refused each unsafe cleanup attempt without unmounting the live workspace. This verifies a cleanup/recovery primitive only; the benchmark runner does not yet manage ext4 workspace images, and the complete prepare/finalize lifecycle remains unimplemented.
