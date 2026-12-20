# ZenPlus 1.25.69 — Node.js security update

[Node.js advisory for CVE-2026-143945](https://nodejs.org/en/blog/vulnerability/december-2026-json-parse-vulnerability)

ZenPlus serves prebuilt dashboard files. Some source installations retain Node.js as a build tool.
This appliance-only release carries the NodeSource amd64 package 26.15.1-1nodesource1.
The builder pins the SHA-256 from NodeSource's signed nodistro index on 18 December 2026.
Both hooks and the deb are covered by the OTA signature. The appliance fetches no Node packages.
A system without this package needs no new Node installation. Node 20 is outside this advisory
and needs separate lifecycle planning. The builder and source installer reject vulnerable
26.x releases and prerelease build tools.

## Deployment

- Use the release runbook with the unchanged minimum of 1.25.44. Build from the reviewed tag,
  verify the signed appliance-only archive and offer to the dev canary with auto-promotion off.
  Confirm firmware, API health, backup status and a new component check-in before expanding.
- Retain a VM recovery point. On an idle affected NodeSource 26.x host the first hook checks
  package state and simulates one offline upgrade before service shutdown. After the application
  backup the second hook repeats the checks and installs only the pinned deb. Confirm the
  package version and binary version, then restart any dependent workloads and check their health.
  Firmware rollback does not downgrade Node. If dpkg is interrupted, stop rollout and inspect
  package state before recovery. Restore the VM recovery point only in isolation.
- Review holds, drift, active workloads and unqualified packages before retrying.
  Affected Node 27 alphas require an upstream update to 27.0.0-alpha.0.4.0 or later
  through the original distribution. Never replace these with the 26.x deb.
- Check the latest components.packages entries for nodejs, nsolid and libnode packages.
  Older check-ins, missing readings, container images, user installations and bundled runtimes
  require separate verification. Do not infer fleet compliance from missing data.
- This vendor package is scoped to 1.25.69. Review the pin and carry the fix forward before
  superseding the offer for hosts that skip this release. No Windows agent or Ubuntu series change.

Run `bash scripts/dev/test-node-security.sh` on an isolated Ubuntu Docker runner to verify
the real 26.15.0 upgrade, active-workload refusal, absent runtime and repeat installation.
