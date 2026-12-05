# Linux benchmark sandbox: design and acceptance criteria

## Decision status

**Feasibility probe only.** This document and the companion workflow do not yet enable sandboxing in `agent_benchmark_generic.py`. The current runner continues to execute benchmark commands with the current user's permissions. Do not treat a successful probe as proof that the runner is sandboxed.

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
- a private temporary filesystem, mounted read/write;
- isolated `/proc` and a minimal `/dev` supplied by Bubblewrap.

The candidate must not receive mounts for the host home directory, repository checkout, Git credentials, Actions token, runner temporary directory, artifact directory, host `/run`, or host `/var`. Evidence files remain outside the candidate's mount namespace and are written by the trusted parent process.

The first Python profile should use a known runtime path and a deliberately small read-only runtime mount set. Do not bind the host root filesystem merely to make arbitrary runtimes work. Profiles requiring additional interpreters or dependencies must declare and validate those runtime mounts explicitly.

## Namespace and process contract

- Create private user, PID, network, IPC, UTS and (where supported) cgroup namespaces.
- Do not share the host network namespace. A network-isolation failure is a hard failure, not a reason to retry with `--share-net`.
- Use `--die-with-parent` and a dedicated process group; retain parent-side timeout and descendant cleanup.
- The process must run as the ordinary runner identity mapped inside the user namespace, not as host root.
- A successful namespace probe does not establish a syscall policy. Evaluate a seccomp policy separately before claiming syscall-level containment.

## Resource limits

Bubblewrap is not a resource limiter. Before enabling the feature, the runner must independently enforce and test:
- wall-clock timeout;
- CPU time;
- address-space or memory ceiling;
- process-count ceiling;
- open-file ceiling;
- output-size ceiling.

Prefer cgroup v2 limits for memory, CPU and process count when the CI environment exposes a delegated writable cgroup. Otherwise use supported per-process resource limits where they provide a meaningful bound, and document the weaker guarantees. If required limits cannot be enforced, do not claim that the benchmark is fully resource-contained.

## Required acceptance tests before integration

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

The companion workflow probes items 1-10 on the hosted runner, including a timed descendant-cleanup check and explicit checks that checkout and evidence sentinel files are not mounted into the candidate namespace. Runtime compatibility, resource limits, and broader hostile escape attempts remain follow-up work. Passing the probe is a prerequisite for implementation, not a security certification.

## Rollout rules

- Keep sandbox execution opt-in until the integration tests pass.
- Add an explicit mode such as `required`; if the sandbox is unavailable, return a clear non-zero error and never fall back to unsandboxed execution.
- Preserve a separately named trusted/local mode only if its weaker guarantees are unmistakable.
- Keep the trusted harness and evidence writer outside the candidate namespace.
- Test malicious fixtures for host-file reads, workspace escape, network access, background descendants, and evidence tampering.
- Update the runner documentation to distinguish filesystem integrity checks from OS-level isolation.

## References

- [Ubuntu Noble package file list for apparmor-profiles](https://packages.ubuntu.com/noble-updates/all/apparmor-profiles/filelist)
- [Bubblewrap project](https://github.com/containers/bubblewrap)
- [Ubuntu 24.04 Bubblewrap/AppArmor compatibility notes](https://github.com/dfaerch/bubblewrap-on-ubuntu)
