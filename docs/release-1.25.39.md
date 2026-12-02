# ZenPlus 1.25.39

Linux servers can be monitored with the ZenPlus agent, installed from the
appliance.

- Servers > All Servers > Download agent has a Windows and a Linux tab. The
  Linux tab gives one command that downloads the agent from this appliance,
  checks it and installs the zenplus-agent service. Only the appliance address
  goes to the server; the server appears in Agent Fleet as Pending
  authorization, as on Windows. Running the command again upgrades it.
- For an appliance certificate from a private or self-signed CA, a switch adds
  the CA file to the command. TLS verification is never turned off.
- The Linux agent (64-bit x86, systemd) reports CPU, memory, disks, network,
  processes and systemd services. APM and event logs remain Windows only.
- This release carries the Linux agent package (agent 1.14.4) and publishes it
  on the appliance. A package already published under that version is kept.
- Agent Fleet Upgrade skips Linux agents and says why: they are upgraded by
  running the install command again.

Includes everything in 1.25.38. No migration. Appliance-only package;
minimum upgrade base 1.24.36; signed Windows agent catalog preserved.
Details: PR #234, docs/linux-agent.md.
