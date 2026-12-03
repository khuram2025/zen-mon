# ClickHouse upgrade: 24.10 → 26.8 LTS

Status: plan agreed with the owner on 2026-12-02; phase 1 done (PR #237);
phase 2 (builder + appliance hook) built (PR #240). Phase 3: 1.25.41 (25.3)
failed its .221 canary safely on damaged data and is retired (paused, blocked
as a prerequisite); the 25.3 step ships again as 1.25.42 with the damaged-data
preflight, canary on a clean appliance.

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
   Built as described in "How a step ships" below.
3. **Releases.** One release per step (25.3, 25.8, 26.3, 26.8), each a required
   checkpoint in `scripts/release-policy.json` so no appliance skips a step.
   Each goes: canary on .221 → a lab/reference appliance → full rollout, with
   the auto-pause on failures. `docker-compose.yml`'s default tag moves to the
   new series only with the last step (fresh installs).

## How a step ships (phase 2)

**Path file.** Each step in `scripts/clickhouse-upgrade-path.json` has
`series`, `tag`, `accepts` (version prefixes it upgrades from: `24.` for the
first step, then only the previous series), `digest` (linux/amd64 manifest),
`image_id` (config digest) and `release` (the ZenPlus version that ships it,
`null` until prepared). To prepare a step, in its marker PR:

```bash
python3 scripts/clickhouse_image.py resolve 25.3-alpine
```

and record `digest`, `image_id` and `release` for that step. Add the release
as a required checkpoint in `scripts/release-policy.json` (reason: ClickHouse
step) so no appliance skips it.

**Builder.** `build-release.py` calls `clickhouse_image.build_for_release`:
for the step whose `release` is the version being built it downloads the
image from the registry (no Docker on the build host), checks the manifest
against `digest`, the config against `image_id`, every layer against the
manifest and every layer's uncompressed content against the config's
`diff_ids`, and writes `clickhouse-image/image.tar` (a deterministic
`docker load` archive, layers kept compressed) and `target.json`. Both are in
the signed per-file inventory. The manifest gains `clickhouse_upgrade` and two
steps: `upgrade-clickhouse.py` after `setup-storage.sh` and before the schema
gate, and `upgrade-clickhouse-rollback.py` first in `rollback_steps` (before
anything that may recreate the container).

**Hook** (`scripts/upgrade-clickhouse.py`, root, services already stopped). Every
check that can refuse runs before anything changes; a refusal leaves the
appliance exactly as it was:

1. Nothing to do when the release carries no image, there is no
   `zenplus-clickhouse` container (recorded `no_container`), or ClickHouse is
   already at or above the step (re-runs are safe). Then it only records which
   tables cannot be read (`warnings`), so the portal shows them.
2. Refuses a version the step does not `accept`, an appliance-local compose
   override, damaged data (see "Damaged data"), mutations unfinished for over
   an hour (`refused_stuck_mutations`), or too little room (below).
3. **Baseline:** reads every table (one row) and view (analysed, `LIMIT 0`) on
   the running version. Objects that already fail are recorded as
   `unreadable` and reported, never blamed on the upgrade.
4. Checks the archive against `target.json`, `docker load`s it and checks that
   Docker holds the signed image (config digest, or the layer list on the
   containerd image store). Loading an image changes nothing that runs.
5. **Rehearsal** (see "Rehearsal"): the new version, in a throw-away container
   without network, must recreate this appliance's schema and read copies of
   its real data parts. A failure refuses the step (`refused_rehearsal`, the
   tables and reasons named).
6. A safety copy, chosen by the database size (see "Large data"):
   - up to 20 GiB: `BACKUP DATABASE zenplus` to
     `Disk('backups', 'clickhouse-upgrade/<from>-to-<series>-<time>')`; the
     `backups` disk needs the size + 10 % + 1 GiB; budget 600 s, else
     cancelled, removed, refused. The backup runs without a server-side time
     limit (1.25.42 passed 120 s, which the async backup inherited and which
     cancelled it on oly-scan-app-ub);
   - above 20 GiB: `ALTER TABLE ... FREEZE WITH NAME 'chup_<from>_to_<series>_<time>'`
     for every MergeTree table; the data disk needs 10 % of the size + 2 GiB.
7. Writes the override (`image: zenplus-local/clickhouse-server:<tag>-<id12>`,
   `pull_policy: never`) and recreates only ClickHouse (wait up to 420 s).
8. Checks against the baseline: `version()` is the step's series, the same
   tables exist, everything readable before is readable now, no table lost
   more than 1 % of its rows (TTL may expire rows meanwhile), nothing newly
   detached.
9. Success: state `upgraded`, earlier pre-upgrade backups and snapshots
   removed (this one is kept), the pin hook records the new pin.

A failed check **reverts**: the previous override and image on the same data,
with the same checks against the pre-upgrade baseline. Whenever the previous
version starts, it is **kept**, even if a check still complains (state
`reverted_with_warnings`): it is the version the running code was built for,
and switching back to the version that just failed is never right (1.25.43 on
oly-scan-app-ub did exactly that). Only if the previous version cannot start the data directory is renamed to
`/data/clickhouse.before-restore-<time>` (kept for review, never deleted), the
previous version starts on an empty directory and the backup is `RESTORE`d
(budget 900 s; never for a FREEZE snapshot, see "Large data"). If even that fails, the new version is started again so
ClickHouse keeps running, and the state says `revert_failed`. The hook then
exits non-zero, so the update rolls back.

**Why this order.** Each failure so far would now be caught before any
change: .221's damaged parts (preflight), oly's backup time limit (fixed;
large data uses FREEZE), oly's legacy table (the baseline reports it if 24.x
cannot read it either, the rehearsal refuses if only 25.3 cannot). What is
left after the rehearsal is a failure on parts that were not sampled, which
the revert handles on the same data.

When a *later* step of the same update fails, the rollback step undoes the
upgrade the same way, only for this update (`update_id`) and within 6 h; an
upgrade an earlier update completed is never touched.

Operators can restore the pre-upgrade backup on the previous version by hand:

```bash
sudo /opt/zenplus/scripts/upgrade-clickhouse.py --restore-backup
```

(installed with the release; any copy of the script works, since it reads
`/var/lib/zenplus-updater/clickhouse-upgrade.json`).
A `/data/clickhouse` that is itself a mount point is never renamed; the
restore then stops and says so.

**Rehearsal.** CI proves the upgrade on our clean schema; the field failures
came from what only real appliances hold (.221's damaged parts, oly's legacy
`service_metrics_5m`). So before anything changes, the hook starts the new
image as `zenplus-clickhouse-rehearsal` with `--network none`, the appliance's
own server configuration (read-only) and a scratch data directory next to
`/data/clickhouse`. In it, it recreates every MergeTree table, materialized
view and view of the `zenplus` database from the appliance's own definitions
(`system.tables.create_table_query`), copies (never hard-links) the oldest and
the newest active part of every table up to 256 MiB each and 2 GiB in all,
`ATTACH PART`s them and reads every object. Production files are only read;
the container and the scratch directory are removed afterwards (needs 3 GiB
free). Objects already unreadable in the baseline are not rehearsed.

**Large data.** Copying a large database cannot finish inside the update
window (oly-scan-app-ub: about 136 GB on disk; the whole update has 1800 s).
Above 20 GiB (`SNAPSHOT_ABOVE_BYTES`) the hook therefore takes a FREEZE
snapshot: ClickHouse hard-links every current data part of every MergeTree
table into `/data/clickhouse/shadow/<name>/`. It is instant and uses no
extra space at first; data parts never change in place, so the snapshot keeps
the pre-upgrade data while the new version merges and expires data (its disk
use grows towards the database size over time; it is removed when the next
step succeeds). The automatic undo is the previous version on the same data,
as for a backup (it worked on .221 and in CI). The snapshot is never restored
automatically: if the previous version cannot read the data, the state says
`revert_failed` and the snapshot is restored by hand, as a reviewed operation:
stop ClickHouse; set the data directory aside; start the previous version;
recreate the schema; copy each table's frozen parts (`shadow/<name>/store/<xxx>/<uuid>/`)
into its `detached/` and `ALTER TABLE ... ATTACH PART` each one.
`--restore-backup` refuses a snapshot.

**Damaged data.** A data part is a directory named
`<partition>_<min>_<max>_<level>[_<mutation>]`. A table directory that holds
a *file* (or symlink) with such a name is damaged: ClickHouse 24.x ignores it,
25.3 refuses to load the table ("Cannot set modification time to file"). This
is what stopped the 1.25.41 canary on .221 on 2026-12-02 (33 such entries in
10 tables, left by .221's deferred storage damage); the hook reverted safely,
but it now checks every MergeTree table of every database first and refuses
with state `refused_damaged_parts` and the tables named, before the backup or
any other change. Repairing such data is a separate, reviewed task per
appliance; the upgrade never moves or deletes it.

**State and report.** `/var/lib/zenplus-updater/clickhouse-upgrade.json`
(root, 0600) holds the status (`upgrading`, `upgraded`, `reverted`,
`reverted_with_warnings`, `restored`, `revert_failed`, `current`, `no_container`,
`refused_damaged_parts`, `refused_stuck_mutations`, `refused_rehearsal`), versions, the
safety copy (`backup_kind` `backup` or `freeze`, `backup` or `snapshot_name`)
and the row snapshot used by the checks. Check-ins report status, target,
versions, safety copy, reason and `warnings` (objects unreadable before the
upgrade) as `components.clickhouse.upgrade`.

**Time.** The updater unit allows 1800 s for a whole update; the hook step
has 1500 s. Backup 600 s (small data) or a FREEZE (seconds) + start 420 s +
a revert 300 s leaves room for the rest of the update.

**CI.** The `clickhouse-upgrade` job runs, after the phase 1 harness,
`scripts/dev/clickhouse-upgrade/hook_test.py` as root on an appliance-like
layout: upgrade from the archive (no registry pull), rollback, upgrade again,
operator backup restore, the FREEZE path (forced, with its rollback and the
operator restore refusing it), final upgrade and a no-op re-run, comparing every
table's content hash with the original after each phase.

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
- **Package size and time.** A step's package grows from ~50 MB to ~230-300 MB
  (the image is already compressed). The download runs inside the updater
  unit's 1800 s limit together with the update: at 2 Mbit/s 230 MB takes about
  15 minutes. The portal upload hit Cloudflare's 100 MB limit (413) on 2026-12-02;
  large packages now use the portal's chunked upload
  (docs/ota-upgrade-path-runbook.md, "Large packages"). Decide whether a
  normal release first raises the updater units' `TimeoutStartSec`.
- **Backup time.** The backup budget (600 s) is a guess until the canary shows
  real throughput; the size of each appliance's ClickHouse data is not in the
  component report yet.
