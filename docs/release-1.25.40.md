# ZenPlus 1.25.40

Linux server readings, and the appliance can be restarted from the dashboard.

- Linux agent 1.14.5. An enabled systemd unit that is inactive by design is
  no longer shown as an automatic service that stopped: a oneshot job that
  ended is "Not running (one-time job)" and a unit whose start conditions were
  not met (thermald on a virtual machine) is "Skipped (condition not met)". A
  stopped daemon is still flagged, and a "Service stopped" rule that names
  such a unit still fires. Re-run the Linux install command on a server to
  upgrade its agent.
- Linux volumes list real and network filesystems only; pseudo filesystems
  (sysfs, tmpfs, cgroup, overlay, snap images…) are left out.
- Settings > System status has a Restart appliance card for administrators.
  The restart is refused while an update or the package manager is running,
  is audit-logged, and is recorded as a planned restart, not an outage.
- The ClickHouse 24.10 -> 26.8 upgrade path is tested in CI (no change on
  appliances yet).

Includes everything in 1.25.39. No migration. Appliance-only package;
minimum upgrade base 1.24.36; signed Windows agent catalog preserved (Windows
agent stays 1.14.4). Details: PR #236, PR #238, docs/linux-agent.md.
