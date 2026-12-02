# ZenPlus 1.25.42

> **Retired 2026-12-02.** Installed on net (canary, ClickHouse 25.3.14.14), but the
> full rollout failed on oly-scan-app-ub: the pre-upgrade backup inherited a 120 s
> server-side limit and was cancelled (nothing changed). Rollout paused; 1.25.42 is
> blocked as a prerequisite. The step ships as 1.25.43.

ClickHouse moves from 24.x to 25.3 LTS: the first of four steps to 26.8 LTS
(docs/clickhouse-upgrade-plan.md). Replaces the retired 1.25.41.

- The release carries the ClickHouse 25.3 image (25.3-alpine, linux/amd64,
  image `sha256:1fbe965f1c24…`, the same as 1.25.41) inside the signed
  package; appliances need no Docker Hub access.
- New since 1.25.41: before anything changes, the update checks the ClickHouse
  data for damaged parts (files named like data parts where a directory
  belongs). ClickHouse 25.3 refuses to load such tables, which stopped the
  1.25.41 canary on .221. A damaged appliance now refuses the step with the
  tables named and nothing changed; its data needs a separate repair.
- On a healthy appliance, after the services stop, the update backs up the
  ClickHouse database to the backups disk, loads the image, switches only the
  ClickHouse container to it and checks the version, every table, the row
  counts and readability. A failed check puts ClickHouse 24.x back (or
  restores the backup) and the update rolls back. ClickHouse restarts once.
- The pre-upgrade backup stays under `/data/backups/clickhouse/clickhouse-upgrade/`
  until the next step replaces it. Check-ins report the outcome as
  `components.clickhouse.upgrade`.

**Required checkpoint.** Every appliance must install 1.25.42 before any newer
release (`scripts/release-policy.json`; minimum upgrade base 1.25.42 for releases
built after this one). 1.25.41 is retired and can never be a prerequisite. Keep
1.25.42 published at 100 % while any supported appliance is below it. If the step
fails in the field: leave the rollout paused and publish a corrected 1.25.4x that
replaces this checkpoint in the policy.

Requires appliances on 1.24.36 or later and ClickHouse 24.x. The package is about
220 MB and is published with the chunked upload (PR #242). Includes everything in
1.25.40. No PostgreSQL migration. Appliance-only package; signed Windows agent
catalog preserved. Details: PR #237, #240, #243.
