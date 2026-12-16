# Installing the privileged workspace helper

**Status:** implementation package for the staged ext4 workspace work. This is not a production enablement instruction. Do not connect it to the Generic Runner or enable ext4 workspace settings until the privileged Ubuntu 24.04 live gate and the separate runner-integration gates have passed.

## Build the package

Build from a reviewed, trusted checkout. Do not build or install a package from an untrusted pull-request artifact.

```bash
python3 packaging/build_deb.py --output /tmp/ai-development-standard-workspace-helper.deb
dpkg-deb --info /tmp/ai-development-standard-workspace-helper.deb
dpkg-deb --contents /tmp/ai-development-standard-workspace-helper.deb
```

The build is unprivileged. It uses an explicit allowlist of controller, recovery, watchdog, and protocol modules. The helper entry point is installed separately under `/usr/libexec`; its imported modules are installed under `/usr/lib/ai-development-standard/scripts`.
The archive includes `BUILD-INFO` with the exact source commit and a clean-tracked-worktree assertion. The trusted live workflow compares this commit to its checked-out `HEAD` before installing the package with root privileges.

The package creates the fixed storage layout with these modes:

| Path | Owner | Mode | Purpose |
|---|---|---:|---|
| `/var/lib/ai-development-standard` | root:root | 0711 | Fixed storage root |
| `state/` | root:root | 0700 | Journals and locks |
| `images/` | root:root | 0700 | Ext4 backing images |
| `workspaces/` | root:root | 0711 | Workspace mountpoints |
| `public/` | root:root | 0755 | Redacted status records |

The archive is built with root ownership. It contains no `preinst`, `postinst`, `prerm`, `postrm`, `config`, or trigger scripts. Installing the package does not create a group, activate sudoers, start a daemon, mount a filesystem, or run project code as root.

Install only after reviewing the package contents:

```bash
sudo dpkg -i /tmp/ai-development-standard-workspace-helper.deb
```

## Authorize one trusted runner account

Create the dedicated local group and add only the host account that runs the Generic Runner:

```bash
sudo groupadd --system ai-development-standard
sudo usermod -aG ai-development-standard <runner-account>
```

The runner account must start a new login session before the group membership is effective. Do not add the Bubblewrap candidate identity or unrelated users to this group.

The package installs an **inactive example** at:

```text
/usr/share/doc/ai-development-standard-workspace-helper/sudoers.example
```

Only after confirming the runner account and package provenance, an administrator may install and validate that exact rule:

```bash
sudo install -o root -g root -m 0440 \
  /usr/share/doc/ai-development-standard-workspace-helper/sudoers.example \
  /etc/sudoers.d/ai-development-standard-workspace-helper
sudo visudo -cf /etc/sudoers.d/ai-development-standard-workspace-helper
```

The rule authorizes only this exact interpreter invocation and fixed helper path:

```text
/usr/bin/python3 ^-I -B /usr/libexec/ai-development-standard/workspace_helper[.]py$
```

The sudoers entry uses an anchored POSIX extended regular expression for the complete interpreter argument string. This requires sudo 1.9.10 or newer (Ubuntu 24.04 provides a newer version). The anchors and escaped literal dot restrict execution to `-I -B` and this exact helper path; `-c`, extra arguments, and alternate scripts do not match. Do not remove the argument pattern or replace it with an unrestricted rule. The runner invokes this exact command with `sudo -n`, sends the bounded JSON request over standard input, and never passes request data as command-line arguments or uses a shell. The helper independently verifies `SUDO_UID`/`SUDO_GID` and membership in the dedicated group. If authorization or the installed trust boundary is absent, it fails closed.

## Security and lifecycle boundaries

- No persistent root daemon or listening socket is installed.
- No arbitrary paths, commands, module names, environment maps, or cleanup targets are accepted in requests.
- The root-only journal and image remain inaccessible to the runner; only a redacted status record is readable.
- The `prepare` operation changes ownership and mode of the mounted workspace root only. It never recursively changes workspace contents and never uses mode 0777.
- The candidate process must not be a member of the helper group and must not be able to see the helper entry point or trusted module tree in its Bubblewrap namespace.
- Protocol v1 allowlists exactly four operations: `prepare`, read-only `inspect`, `finalizer_intent`, and `finalize`. `finalizer_intent` atomically creates a root-owned, one-way record bound to the schema-v8 run identity, token digest, deterministic finalizer scope, and invoking launcher PID/start-time/UID. It cannot overwrite an existing intent. `finalize` invokes only the trusted state-driven normal-finalization coordinator for that exact run and launcher; it accepts no caller-selected path, command, executable, cleanup target, or token. It is not a general-purpose `recover` or arbitrary `cleanup` API.
- Normal `finalize` stops the candidate and watchdog lease through their exact run-bound actors, then snapshots, unmounts/detaches, restores, and cleans recovery artifacts in the required order. Unknown, contradictory, deferred, or ambiguous states fail closed; no terminal pass evidence is published before durable lifecycle completion and independent evidence verification.
- Snapshot and unmount during normal finalization check the mounted root against the verified live launcher's UID and the exact prepare mode (0755). The hidden mountpoint still requires root. Recovery and watchdog callers do not inherit this exception. The UID is never a request parameter. A failed operation retains its stage during descriptor cleanup.
- A failed or ambiguous prepare/finalize must preserve the journal and recoverable resources. Do not delete the workspace, retry acceptance, or claim success after an uncertain result.
- This package does not enable workspace quotas or change shipped runner profiles.

## Normal snapshot ownership

For a verified mounted launcher, regular files and directories include UID/GID in the protected manifest. Only the mounted owner/group and root:root entries are supported. Set-ID bits are refused. Symlinks remain link text only. Existing recovery manifests retain their original format. Never upgrade with an active run.

The snapshot root remains root-owned and private (0700) through publication and cleanup. After confirmed normal cleanup the trusted helper verifies the recorded device and inode before restoring the root's original traversal mode (0755). It never grants wider permissions to entries. A crash between terminal commit and release leaves a sealed tree. Re-entering an already complete journal cannot open a sealed tree and requires trusted review. Do not retry acceptance.

## Finalizer record compatibility

New records use `finalizer-<run_id>.intent` and retain the same JSON payload, mode, owner and token binding. The two journal inventories still validate every potential run journal, including runs named `finalizer-…`. Never skip journals by prefix.

Upgrade the trusted helper and watchdog together on an idle host with no active runs. Do not mix versions. A legacy `finalizer-<run_id>.json` entry blocks creation. The reader can authenticate a single old record for the watchdog, but refuses ambiguous dual records. This does not migrate interrupted runs. Existing ambiguous inventories remain blocked for trusted review. Do not delete, rename or replay old records automatically.

The package control file currently uses the reserved `.invalid` maintainer address as a pre-release placeholder. Replace it with the project's designated maintainer contact before distributing a release package.
