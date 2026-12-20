# Linux server agent

Servers › All Servers › **Download agent** has a Windows and a Linux tab. The
Linux tab gives one command that installs the agent from this appliance:

```bash
curl -fsSL 'https://<appliance>/api/v1/agents/install.sh' | sudo env ZENPLUS_CONTROLLER_URL='https://<appliance>' bash
```

Like Windows, only the appliance address goes to the host: no enrollment
token, site or key. The host registers as **Pending authorization** in Agent
Fleet and receives its credential when an operator authorizes it.

## What it monitors

CPU, memory, disks, disk I/O, network, processes and systemd services (shown
in Inventory › Services). Event logs and APM are Windows only. Packages are
built for 64-bit x86 (amd64) hosts with systemd.

Services use the Windows state words (`running`, `stopped`, `failed`, …) plus
two of their own (1.14.5+): `exited` for an enabled oneshot job that ended
successfully or was not asked to run this boot, and `skipped` for a unit
systemd did not start because its start conditions were not met. Neither is
an automatic service that stopped; a daemon an operator stopped, one that
never started, and a RemainAfterExit oneshot stopped after it was active stay
`stopped` (`internal/collectors/systemd.go` `systemdIdleState`).

Volumes are real and network filesystems only: pseudo filesystem types
(sysfs, proc, tmpfs, cgroup, nsfs, overlay, squashfs…), mounts below kernel
and container trees (/proc, /sys, /dev, /run/docker, /var/lib/docker, /snap…)
and mounts without capacity are left out (`internal/collectors/filesystems.go`).

### Software inventory from 1.19.4

Enable Inventory in the agent policy. On the first collection and every six
hours by default, the agent reads installed package names, versions and
available architectures from dpkg, RPM, pacman or the apk database. No
repositories are contacted. The catalog keeps one entry per package name.
A truncated list (5,000 entries or the upload limit) preserves prior rows.
A failed query, unsupported database or empty result sends a collector error
and leaves previous inventory intact. Applications outside these databases,
such as manually extracted runtimes and container contents, need separate checks.

Existing Linux hosts need the installer rerun from their upgraded appliance.
Check the agent version and the Software list in server details after the
first inventory. An appliance upgrade alone publishes the installer.

## Build and delivery

- The package is `zenplus-agent-<AgentVersion>.tar.gz` (the `zenplus-agent`
  binary and a README). `scripts/linux_agent_package.py` cross-builds it
  statically (`CGO_ENABLED=0`) from `ZenPlus_Agent` with fixed archive metadata,
  so the same source and Go version give the same bytes.
- `scripts/build-release.py` builds it with the Go binaries of every appliance
  release (including appliance-only releases) and records it as
  `linux_agent_package` in the signed manifest; `scripts/verify-ota-release.py`
  checks it against its bytes.
- On the appliance the hook `scripts/ota-publish-linux-agent.py` copies it to
  `/opt/zenplus/artifacts/agents/linux/`. A file already published under that
  name is **never replaced**: the appliance quarantines a package whose bytes
  change under a published version. Bump `AgentVersion` in
  `ZenPlus_Agent/internal/model/model.go` to ship changed agent code.

## Installation on the host

`/api/v1/agents/install.sh` reads the manifest, downloads that exact version,
checks its SHA-256, puts the binary in `/opt/zenplus-agent` (by rename, so a
running agent keeps its file until restart) and runs
`zenplus-agent install-service --controller-url …`, which writes
`/etc/zenplus-agent/agent.yaml` (0600), creates `/var/lib/zenplus-agent`,
installs the `zenplus-agent` systemd unit and restarts it.

- **Private or self-signed appliance certificate**: copy the CA (for a
  self-signed appliance, its own certificate) to the host in PEM form and add
  `ZENPLUS_CONTROLLER_CA_FILE=<path>` (the dialog's switch adds it and
  `curl --cacert`). The CA is copied to `/etc/zenplus-agent/controller-ca.pem`.
  TLS verification is never turned off.
- **Upgrade**: run the same command again. The configuration and the agent's
  identity are kept. Agent Fleet's *Upgrade* skips Linux agents (they do not
  update themselves yet) and says so.
- **Remove**: `sudo /opt/zenplus-agent/zenplus-agent uninstall-service`.
