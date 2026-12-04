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

The companion workflow verifies items 1-11 on the hosted runner and runs the actual runner integration tests. The focused integration suite covers hidden host/evidence paths, blocked host loopback, writable workspace, attempts to write to runtime/system paths, blocked nested user-namespace creation, unprivileged UID/GID mapping, zero candidate capabilities, process-count enforcement, systemd aggregate memory/CPU/task limits, detached-descendant cleanup under both normal and systemd-scope execution, host credential and runner-environment non-inheritance, fail-closed behavior, per-process resource ceilings, and a complete prepare/finalize/evidence-verification cycle. The latest confirmed hosted Ubuntu 24.04 run completed all 14 focused sandbox tests and all 113 repository unit tests successfully. It confirmed aggregate limits of 256 MiB memory, 32 tasks, and 50% of one CPU in the systemd-scope probe; the runner integration also verified the configured cgroup values before candidate execution. A separate attempt to use systemd's `TemporaryFileSystem` property on a transient scope was rejected by the hosted systemd manager, so no workspace disk quota is claimed. Total workspace disk quota, additional runtime compatibility, and broader hostile escape attempts remain follow-up work.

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
