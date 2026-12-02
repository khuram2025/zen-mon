# ClickHouse upgrade: 24.10 → 26.8 LTS

Status: plan agreed with the owner on 2026-12-02; phase 1 in progress.

## Why

The first fleet component reports (2026-12-02) show every reporting appliance
(net, .221, oly-scan-app-ub) on ClickHouse **24.10.2.80**, pinned by digest
since 1.25.35. 24.10 was a short-term release; it has had no upstream fixes
since early 2025. The current long-term-support (LTS) release is **26.8**
(supported until August 2027); 26.3 LTS is supported until March 2027.

## Decisions (owner, 2026-12-02)

| Question | Decision |
| --- | --- |
| Path | Every LTS in turn: **24.10 → 25.3 → 25.8 → 26.3 → 26.8** |
| Delivery | Each step is its own signed release; the image travels **inside the signed package** (no Docker Hub access needed on the appliance) |
| Restart option | Separate feature (appliance reboot on System status, PR #236) |

ClickHouse keeps compatibility within about one year / two LTS versions
(upstream upgrade guide); a step-by-step path keeps every step well inside
that window. A newer version may write data parts an older one cannot read,
so **downgrade is not a rollback**: every step backs the data up first, and
rollback restores that backup.

## Images (amd64, Alpine variant as today)

| Step | Tag | Compressed size |
| --- | --- | --- |
| from | 24.10-alpine (running) | 150 MB |
| 1 | 25.3-alpine | 175 MB |
| 2 | 25.8-alpine | 200 MB |
| 3 | 26.3-alpine | 241 MB |
| 4 | 26.8-alpine | 253 MB |

Each release pins its image by **digest** (`scripts/clickhouse-upgrade-path.json`),
recorded when the release is prepared; the builder fetches exactly that digest.

## Phases

1. **Prove it in CI (no appliance change).** A `clickhouse-upgrade` CI job runs
   the real images: our schema (`init-clickhouse.sql` + every ClickHouse
   migration through `ch_migrate.py`) and seeded rows on 24.10, then upgrades
   the *same data directory* through every step, checking at each one: the
   server starts with our config files, `version()`, schema convergence is a
   no-op, row counts and content hashes are unchanged, every table and view is
   readable, nothing is detached, writes still work, and the Python client
   (`clickhouse-connect`) works. Client upgrades (Python, Go) if any step needs them.
2. **Builder + appliance hook.** The builder downloads the pinned image from the
   registry by digest, verifies every layer, and packs it as a
   `docker load` archive in the signed package (covered by the signed per-file
   inventory). A new run_hook `upgrade-clickhouse.py`:
   - preflight before anything changes: running version is the expected step
     source, ClickHouse healthy, free space for a backup;
   - `BACKUP` of the `zenplus` database to the `backups` disk;
   - `docker load`, check the loaded image ID equals the signed config digest;
   - pin the new digest (`pin-clickhouse-image.py --from-image`), recreate only
     the ClickHouse container, wait for health, check `version()`, row counts
     and readability against the pre-upgrade snapshot;
   - rollback steps: pin the previous digest and recreate; if the older version
     cannot read the data, restore the backup.
   Monitoring stays a planned interruption while ClickHouse restarts.
3. **Releases.** One release per step (25.3, 25.8, 26.3, 26.8), each a required
   checkpoint in `scripts/release-policy.json` so no appliance skips a step.
   Each goes: canary on .221 → a lab/reference appliance → full rollout, with
   the auto-pause on failures. `docker-compose.yml`'s default tag moves to the
   new series only with the last step (fresh installs).

## Risks and open points

- **Checkpoint expiry.** Appliances refuse manifests older than 30 days; an
  appliance that misses a checkpoint for longer cannot take it any more
  (the same problem as the 1.24.36 bridge on 2026-12-01). Ship the four steps
  within a few weeks, or provide a refreshed catch-up path.
- **Disk.** The backup needs free space comparable to the ClickHouse data; the
  preflight refuses instead of filling the disk.
- **Downtime.** Each step restarts ClickHouse once (minutes); metrics collected
  meanwhile are buffered by the poller/host batcher as during any update.
- **Settings and queries.** Obsolete settings in our config files, changed SQL
  behaviour (analyzer) and client compatibility are what phase 1 is for.
- **.221** is the canary but not the last word: its storage repair is deferred.
