# ZenPlus 1.25.41

> **Retired 2026-12-02.** The .221 canary failed safely (ClickHouse 25.3 refused
> .221's damaged data; the hook reverted to 24.10). Rollout ed95793e is paused, 1.25.41
> is no longer a checkpoint and is blocked as a prerequisite. The 25.3 step ships as
> 1.25.42 with a damaged-data preflight.

ClickHouse moves from 24.10 to 25.3 LTS: the first of four steps to 26.8 LTS
(docs/clickhouse-upgrade-plan.md).

- The release carries the ClickHouse 25.3 image (25.3-alpine, linux/amd64,
  image `sha256:1fbe965f1c24…`) inside the signed package; appliances need no
  Docker Hub access.
- During the update, after the services stop, the appliance backs up its
  ClickHouse database to the backups disk, loads the image, switches only the
  ClickHouse container to it and checks the version, every table, the row
  counts and readability. A failed check puts ClickHouse 24.10 back (or
  restores the backup) and the update rolls back. ClickHouse restarts once.
- The pre-upgrade backup stays under `/data/backups/clickhouse/clickhouse-upgrade/`
  until the next step replaces it.
- Check-ins report the outcome as `components.clickhouse.upgrade`.

**Required checkpoint.** Every appliance must install 1.25.41 before any
newer release (`scripts/release-policy.json`; minimum upgrade base raised to
1.25.41 for releases built after this one). Keep 1.25.41 published at 100 %
while any supported appliance is below it. Recovery if the step fails in the
field: leave the rollout paused and publish a corrected 1.25.4x that replaces
this checkpoint in the policy.

Requires appliances on 1.24.36 or later and ClickHouse 24.x (any other version
refuses before anything changes). The package is about 220 MB. Includes
everything in 1.25.40. No PostgreSQL migration. Appliance-only package; signed
Windows agent catalog preserved. Details: PR #237, PR #240.
