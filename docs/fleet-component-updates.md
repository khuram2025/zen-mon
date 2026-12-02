# Fleet component and OS updates

Appliances run different OS package, ClickHouse and Python versions depending
on when they were installed. Updates to those components follow three tracks,
all through signed OTA packages; nobody upgrades a customer appliance by hand
over SSH.

| Track | What | How |
| --- | --- | --- |
| A | Ubuntu packages within the installed series (security pocket, kernel, PostgreSQL/Redis minor, Docker engine) | Signed Ubuntu snapshot OTA (`scripts/ubuntu-snapshot.py`): a frozen Zentryc snapshot, a per-appliance plan approved by hash, in the maintenance window, rings with auto-stop |
| B | Components shipped by the product (Python packages, Go binaries, dashboard, ClickHouse image) | Normal signed releases; ClickHouse changes only through a dedicated upgrade release (backup, one long-term-support step at a time, health gate) |
| C | New Ubuntu series or PostgreSQL major (24.04 → 26.04, PostgreSQL 16 → 18) | A new appliance VM from the signed image, data and identity migrated, old VM kept powered off for rollback. Never an in-place release upgrade over OTA |

## Phase 0 (in place)

- **Component report.** Every check-in carries `components`
  (`updater/components.py`): OS release, kernel and reboot-required, tracked
  Debian package versions, whether Ubuntu's own unattended upgrades run, the
  running PostgreSQL and ClickHouse server versions, the ClickHouse container
  image and its pin, the Docker engine, and the Python venv (version, pip,
  distribution fingerprint, pinned requirements it does not meet). A reading
  that cannot be taken is `null`, never a guess. Shipped in 1.25.35.
- **Portal storage.** The zentryc.com check-in view keeps only the fields its
  serializer declares (`disk`, `services_status`, `uptime`, `node_count`,
  `os_patch_check`) in `appliances.metadata` and drops everything else, so
  `components` arrives but is not stored until the portal hook is deployed:
  `integrations/zentryc_ota/checkin_metadata.py` validates and size-bounds the
  report (known keys only, ≤ 16 KB; a refused or missing report keeps the
  previous one) and stores it as `components` plus `components_reported_at`.
  `install_checkin_metadata.py` adds the one call to the reviewed
  `ota/views_appliance.py` (hash-checked, `--dry-run` first, backup kept) on a
  staged portal before production; restart the portal workers afterwards.
- **Sync on demand.** Settings › Updates › Check for Updates first sends the
  full check-in (inventory, `components`, OS patch assessment) as root through
  the bounded `zenplus-updater-install-helper checkin` action, which starts
  `zenplus-updater-checkin.service` (`updater --check`: never installs, even
  with automatic installation on), waits up to 45 s for it, then previews the
  offers unprivileged as before. A successful sync under a minute old is
  reused. Every check-in, scheduled or manual, is recorded in
  `/opt/zenplus/updater/logs/checkin-status.json` (time, ok/failed, trigger; no
  credentials or URLs) and shown as "Last synced". The page's automatic
  refresh after an install only previews. Before this (1.25.38) a report
  reached the portal only at the 4-hourly timer check-in.
- **ClickHouse image pin.** `docker-compose.yml` keeps the moving
  `24-alpine` tag; every release runs `scripts/pin-clickhouse-image.py`, which
  writes the registry digest of the image the container already runs to a
  root-owned `/opt/zenplus/docker-compose.override.yml` (Compose merges it).
  It never pulls, recreates or restarts, so it never changes the running
  version; it leaves an override it did not write alone and always exits 0,
  recording `pinned`, `no_container`, `unpinnable`, `local_override` or
  `error` in `/var/lib/zenplus-updater/clickhouse-image.json`. The override is
  outside the signed code tree, so updates and rollbacks keep it. The image
  build (`appliance/vmware/provision.sh`) and `install.sh` pin the same way.
  A ClickHouse upgrade release (`scripts/upgrade-clickhouse.py`,
  docs/clickhouse-upgrade-plan.md) replaces the pin with the image it loaded
  from the signed package (`zenplus-local/clickhouse-server:<tag>-<id>`,
  `pull_policy: never`); the pin hook keeps such an image `pinned`, and the
  component report carries the upgrade outcome under `clickhouse.upgrade`.
- **Python packages offline only.** The packaged `requirements.txt` carries
  `--no-index` and `--only-binary :all:` (honoured by every updater version),
  and `pip_install` has no index fallback: pip installs only what is already
  installed plus wheels covered by the package's signed per-file inventory,
  and no source archive runs build code as root. The builder bundles wheels
  for every requirement that differs from the minimum upgrade base or any
  release after it. The signed preflight dry-runs that install
  (`pip install --dry-run`, pip 22.2+) and refuses a drifted venv before
  anything changes; `verify-ota-release.py` refuses a package built this way
  whose requirements lack the offline options.

## Before Track A goes fleet-wide

- Deploy the portal hook, then read the component reports and list appliances
  by Ubuntu series. 22.04 appliances leave standard support in April 2027 and
  go first in Track C.
- Generalise the snapshot OTA from its single lab enrollment to rollout rings
  (lab clone → reference appliance → one customer → 10 % → all) with
  automatic approval only for plans contained in the reference-tested
  transaction, and add a post-reboot health step for kernel/libc updates.
- Turn off direct Ubuntu unattended upgrades only once the snapshot channel
  runs on a committed cadence (every 2–4 weeks; critical CVEs within 72 h).
- Do not use .221 as the OS canary while its storage repair is deferred.
