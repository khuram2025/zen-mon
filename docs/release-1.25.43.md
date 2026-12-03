# ZenPlus 1.25.43

> **Retired 2026-12-03.** The oly-scan-app-ub canary failed its check on
> service_metrics_5m and the undo restarted 25.3 (revert_failed); oly runs normally on
> 25.3. Rollout paused; 1.25.43 is blocked as a prerequisite. The step ships as 1.25.44
> with a rehearsal on real data and an undo that keeps the previous version.

ClickHouse moves from 24.x to 25.3 LTS: the first of four steps to 26.8 LTS
(docs/clickhouse-upgrade-plan.md). Replaces the retired 1.25.41 and 1.25.42.

- New since 1.25.42: the pre-upgrade safety copy fits large appliances.
  - Up to 20 GiB of ClickHouse data: a full backup to the backups disk (with
    automatic restore). It now runs without the server-side 120 s limit that
    cancelled 1.25.42's backup on oly-scan-app-ub.
  - Above 20 GiB: a FREEZE snapshot (hard links to the current data parts
    under /data/clickhouse/shadow/, instant, no extra space at first). The
    automatic undo is the previous ClickHouse version on the same data; the
    snapshot is restored only by hand.
- As in 1.25.42: damaged data is refused before any change; the ClickHouse
  25.3 image (`sha256:1fbe965f1c24…`) is inside the signed package; only the
  ClickHouse container restarts; the version, every table, the row counts and
  readability are checked, and a failed check puts ClickHouse 24.x back and
  rolls the update back.
- Appliances already on 25.3 (net, from 1.25.42) pass through with nothing
  to do. Check-ins report the outcome and the safety copy as
  `components.clickhouse.upgrade`.

**Required checkpoint.** Every appliance must install 1.25.43 before any newer
release (minimum upgrade base 1.25.43 for releases built after this one).
1.25.41 and 1.25.42 are retired and can never be prerequisites. Keep 1.25.43
published at 100 % while any supported appliance is below it. If the step fails
in the field: leave the rollout paused and publish a corrected 1.25.4x that
replaces this checkpoint in the policy.

Requires appliances on 1.24.36 or later and ClickHouse 24.x (or 25.3 already).
About 220 MB, published with the chunked upload. Includes everything in 1.25.40.
No PostgreSQL migration. Appliance-only package; signed Windows agent catalog
preserved. Details: PR #237, #240, #243, #245.
