# Qualified platform maintenance for 1.25.73

The release updates Ubuntu 24.04 amd64 within Noble and leaves reboots to the operator.
The signed source list contains package names, reviewed previous versions, targets,
architectures, archive URLs, SHA-256 hashes and sizes. The release carries 132 Ubuntu
files and seven Docker files. Only systems with an older qualified Chrome installation
fetch Chrome from Google's HTTPS repository, verified against the signed digest. The
browser package can also be prepositioned by root in the 0700 directory
`/var/lib/zenplus-updater/vendor/<sha256>.deb`. A vendor download failure is reported
separately and leaves other qualified changes available.

## Build and qualification

Use separate APT lists and cache directories, Noble release, security and updates
pockets and the vendor stable repositories with their individual signing keys. Require
successful signature verification, no stale-list fallback, no phased versions and zero
removals in a simulation without recommendations. Review the complete list and restrict
new installs to the exact kernel and firmware dependencies. Use the approved metadata
in `updater/noble/platform.json`. Set `ZENPLUS_PLATFORM_CACHE` to the verified download
directory with files named after the package and a .deb suffix. Do not include local
state or credentials in the archive. Verify the signed bundle and repeat the test on
an isolated appliance including a manual reboot.

## Operation

Take a restorable VM backup. Confirm sufficient free space on the root and boot
filesystems, out-of-band access, database health and a window long enough for the
download, service interruption and reboot. An operator can select this release in
Updates. A scheduled install needs automatic updates enabled and a specific local
maintenance interval. Outside that interval, or with unknown settings, the platform
group is deferred. A hold, unqualified older package, incompatible architecture,
third-party Docker workload or DKMS drivers also require review. Check the separate
platform result even when the application reports success. A deferred group requires
a freshly qualified maintenance release if the application has advanced.

The plan runs before services stop and again after the application backup. Package bytes
and embedded identities must match the signed inventory. APT only sees the approved
local files. Service restarts can affect ingestion. Compare the complete installed
inventory with the plan, verify boot files, ClickHouse, PostgreSQL, Docker, the API and
monitoring. Use the manual reboot control when prompted. Recheck the active kernel,
reboot flag and fresh check-in afterward. Installed newer packages are preserved.

Review `/var/lib/zenplus-updater/platform-result.json` and the private platform log
for incomplete work. App rollback does not roll the OS back. Pause distribution on
unexpected changes. Recover using the VM backup if package or boot recovery is needed.
ClickHouse upgrades have separate image and database backup requirements. PostgreSQL
major upgrades require a separate replacement VM and restore rehearsal.
