# Unified appliance releases

Starting with 1.25.72 the normal signed application release includes an Ubuntu
catalog and a small, reviewed set of offline package upgrades. No extra customer
credentials, mirrors or automatic reboot are needed.

## Release procedure

1. On a trusted Ubuntu builder run `scripts/freeze-ubuntu-ota.py` with system
   Python from a clean staging directory. Verify the Ubuntu signatures and
   release dates in the build evidence. Review the two generated files before
   replacing `updater/noble/` together. Refresh at least weekly and before each
   new baseline. Keep the package lists in the generator and hook aligned.
2. Review package versions, phased deployment, supported architectures, service
   effects, dependencies, local modifications and available recovery points.
   Qualify changes against isolated installations with different patch levels.
   Exclude application dependencies requiring independent upgrade or recovery
   plans. Kernel, database, container, distro and third-party updates need
   separate qualification. The snapshot covers Ubuntu security and updates
   pockets for Noble amd64 and architecture-independent packages.
3. Build and verify the entire signed OTA. Verify on a disposable VM and .221
   before promotion. Check before/after package inventories, schema, running
   services, update history and portal check-in. Stop on unexpected changes.
   Existing application version gates and failure limits remain in force.

## Operations

The plan runs before services stop. An eligible system compares installed
versions using Debian rules. Absent, current and newer packages are left alone.
A hold or foreign architecture affecting an approved upgrade defers the group.
Unsupported systems, unavailable comparison support and snapshots seven days
old or more skip OS mutation. An application update can therefore succeed with
outstanding OS work. Inspect the OS panel independently on every appliance.

The updater checks free space, dpkg state, package file drift, hashes and control
fields, and simulates a precise upgrade with mirror indexes disabled. It repeats
the plan under the package frontend lock after the application backup. The
transaction uses only the listed files. Any removal, unexpected dependency,
wrong version, changed plan or inventory mismatch fails the update.

Review the signed snapshot date, outstanding versions and reboot indicator
under Updates. Portal check-ins include aggregate counts and up to 100 package
rows, security first. An expired or unreadable assessment needs a new signed
baseline or investigation. No reading proves compliance with newer advisories.
When prompted, schedule a manual reboot and recheck the kernel, reboot flag,
API, schema and check-in afterward.

Application rollback does not downgrade OS packages. Take a recoverable VM
backup before maintenance. For interrupted dpkg transactions pause deployment,
preserve updater and dpkg logs, compare the package inventory, run
`dpkg --audit` and recover from the approved backup if necessary. Do not
force the update through a broken package database.
