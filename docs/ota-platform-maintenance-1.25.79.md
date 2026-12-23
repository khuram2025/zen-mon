# ZenPlus 1.25.79 maintenance

## Upgrade route

The required checkpoint is 1.25.77. Both 1.25.77 and 1.25.78 can move directly to 1.25.79. Preserve the earlier ClickHouse checkpoints. Check for Updates after each older checkpoint so the portal has current restart information. The signed catalog uses the original December 22 Noble snapshot with its seven-day expiry. Back up the VM before an enabled maintenance window or manual installation. Platform package changes require a VM restore if application rollback is insufficient.

## Package selection

The qualifying Docker set starts at containerd.io 2.2.3, Docker Engine, CLI and Rootless Extras 29.4.3, Buildx 0.34.0, Compose 5.1.3 and Model 1.1.37. Compare full Debian versions, including the epoch and Ubuntu suffix. No target changed. A blocked member defers every pending member of this runtime group together. Remaining maintenance must independently pass the signed file checks and exact offline APT simulation. Ubuntu package blocks, additional running containers, unapproved dependencies, unavailable required services, unsupported drivers and unsafe system states still stop installation. Never remove holds or force dependencies to enable a release.

A successful application update may have a deferred Docker group. Review the release and package details under Settings → Updates. A restart alone cannot install deferred packages. Resolve the blocker and use a subsequent qualified signed maintenance release. Reboot manually only when requested, then confirm the booted kernel, inventory and pending counts.

## Portal deployment

Before publishing, stage integrations/zentryc_ota/install_patch_inventory.py against a copy of the portal serializer with its reviewed SHA-256. Validate the live Django serializer for legacy reports, 119 entries, the 1024 boundary, truncation and invalid count combinations. Apply the guarded patch, gracefully reload portal workers, and verify check-in and site health. The updater sends pending_total and truncated with at most 1024 validated rows. Earlier updaters continue sending their existing limited inventory. If a rollback is necessary, retain the extended serializer while larger clients can still check in.
