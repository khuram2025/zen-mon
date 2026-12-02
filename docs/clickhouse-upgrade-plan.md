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

**Hook** (`scripts/upgrade-clickhouse.py`, root, services already stopped):

1. Nothing to do when the release carries no image, there is no
   `zenplus-clickhouse` container (recorded `no_container`), or ClickHouse is
   already at or above the step (re-runs are safe).
2. Refuses, before any change, a version the step does not `accept`, an
   appliance-local compose override, damaged data (see "Damaged data"), or
   too little room (below), Docker's root needing 3 x the archive.
3. A safety copy, chosen by the database size (see "Large data"):
   - up to 20 GiB: `BACKUP DATABASE zenplus` to
     `Disk('backups', 'clickhouse-upgrade/<from>-to-<series>-<time>')`; the
     `backups` disk needs the size + 10 % + 1 GiB; budget 600 s, else
     cancelled, removed, refused. The backup runs without a server-side time
     limit (1.25.42 passed 120 s, which the async backup inherited and which
     cancelled it on oly-scan-app-ub);
   - above 20 GiB: `ALTER TABLE ... FREEZE WITH NAME 'chup_<from>_to_<series>_<time>'`
     for every MergeTree table; the data disk needs 20 % of the size + 2 GiB.
4. Checks the archive against `target.json`, `docker load`s it and checks that
   Docker holds the signed image (config digest, or the layer list on the
   containerd image store).
5. Writes the override (`image: zenplus-local/clickhouse-server:<tag>-<id12>`,
   `pull_policy: never`) and recreates only ClickHouse (wait up to 420 s).
6. Checks `version()` is the step's series, the same tables exist, every table
   is readable (views: `DESCRIBE`), no table lost more than 1 % of its rows
   (TTL may expire rows meanwhile), nothing newly detached.
7. Success: state `upgraded`, earlier pre-upgrade backups and snapshots
   removed (this one is kept), the pin hook records the new pin.

A failed check **reverts**: the previous override and image on the same data,
with the same checks against the pre-upgrade snapshot. If the previous version
cannot read the data, the data directory is renamed to
`/data/clickhouse.before-restore-<time>` (kept for review, never deleted), the
previous version starts on an empty directory and the backup is `RESTORE`d
(budget 900 s; never for a FREEZE snapshot, see "Large data"). If even that fails, the new version is started again so
ClickHouse keeps running, and the state says `revert_failed`. The hook then
exits non-zero, so the update rolls back.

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
`restored`, `revert_failed`, `current`, `no_container`, `refused_damaged_parts`), versions, the
safety copy (`backup_kind` `backup` or `freeze`, `backup` or `snapshot_name`)
and the row snapshot used by the checks. Check-ins report status, target,
versions, safety copy and reason as `components.clickhouse.upgrade`.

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
