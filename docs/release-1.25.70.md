# ZenPlus 1.25.70 and Linux agent 1.19.4

Linux agents now include installed package names and versions in the first
inventory and subsequent scheduled snapshots. Enable Inventory in the host
policy. See [Linux agent installation and upgrades](linux-agent.md).

The appliance OTA publishes the new Linux package and updates the inventory
service, catalog and discovery guidance. It preserves the existing Windows
installers. Linux hosts already running older agents require the Linux
installer to be rerun from their appliance. Keep the current identity,
controller address and trusted CA. The appliance OTA does not restart agents
on other machines.

The collector reads dpkg, RPM, apk or pacman. The default interval is six
hours. One row per package name is stored. Lists over 5,000 rows or the
batch size limit are marked incomplete. A failed query leaves prior software
alone. Applications that bypass the package database are outside coverage.

This release also carries forward the signed NodeSource security package
from [1.25.69](release-1.25.69.md), including the same eligibility and
post-install checks. The minimum direct version remains 1.25.44.

## Canary checks

Verify a new Linux download from the appliance and confirm its digest against
the signed release. Back up the prior agent binary and local configuration.
After upgrade, compare the registration, heartbeat, inventory count, package
names and versions with the host database. Check that other metrics still
arrive. If the agent fails, stop the unit and restore the saved binary and
configuration before restarting. Appliance rollback and Linux host rollback
are independent.
