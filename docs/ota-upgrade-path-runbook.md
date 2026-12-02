# ZenPlus required upgrade paths and release checklist

Maintained with the release source. Introduced in v1.23.10 on 9 September 2026.

## Contract

From 1.24.46, the web Check for Updates action only reads the eligible path.
Review installation lets the operator select the final version of a path prefix;
Install now is a separate confirmation. Required intermediate versions cannot be
skipped. The selected identities and hashes are revalidated at queue time and
before each installation step. Catalog changes require a fresh review, and the
manual run never continues beyond the selected version. Scheduled runs honor
auto_update and the appliance-local maintenance window. Explicit operator CLI
installation (`zenplus update` or `updates apply`) installs the currently eligible
path immediately and remains subject to the same signature and eligibility gates.

A release's signed min_version names its minimum installed prerequisite. If an appliance is below it, Zentryc resolves that exact published bridge and recursively resolves its prerequisites. It offers only the first required step. After a successful update the appliance rechecks, then starts the newly installed updater in a fresh process before the next hop. A failed download, prerequisite, migration, schema check or health check stops progression.

Cumulative releases ship the full migration set. Installing every historic release is unnecessary: migration runners use scripts/migrations.lock in original release order and the PostgreSQL/ClickHouse ledgers to apply pending work. Required one-time OS, updater, data-transform or trust-key transitions must be represented by min_version and retained as a published, accessible bridge. Severity alone does not make a release a bridge. Future cumulative releases include earlier security fixes; never omit a required one-time operation without retaining its prerequisite.

For releases from 1.24.38, the required Windows installer catalog bridge is
**1.24.36**. The build policy defaults to this minimum and rejects lower values.
A 1.24.29 appliance follows **1.24.29 -> 1.24.36 -> 1.24.38**. The bridge
contains the signed Windows agent 1.14.4 core/full EXE and MSI installers;
subsequent appliance-only packages preserve that catalog. Do not promote
1.24.37 beyond its existing canary: its immutable minimum predates this bridge.
Raising the minimum in the portal alone is invalid because it must match the
signed manifest. Existing 1.24.37 canaries already provisioned with the catalog
can proceed to 1.24.38. Keep the bridge available and validate its eligibility,
signature, hash and age for supported older cohorts before promotion.
Do not use 1.24.37 as a future prerequisite: its legacy dependency skips the
catalog. The builder blocks that minimum and the portal checks that higher
prerequisite chains actually include 1.24.36.

Historical chain: **1.23.3 -> 1.23.7 -> 1.23.8 -> 1.23.9 -> 1.23.10**.
An appliance already at a later point begins after that point. v1.23.7 is the
cumulative entry for this chain; v1.23.8 and v1.23.9 keep their immutable signed
minimums. Unknown or corrupt version markers require operator repair, not a
guessed upgrade or downgrade.

## Required checkpoints

Releases stay cumulative. An appliance does **not** install every version in
between: it installs the next *required checkpoint* above its installed
version, then the next, then the newest eligible release. A checkpoint is a
release that carries a one-time transition later packages do not repeat
(installer catalog, updater or trust-key change, a data transform that needs
the previous code). Installing every release in order would not have prevented
a failure like 1.25.10's migration 189 (the same statement fails from 1.25.9),
and it multiplies restarts and the number of bridges that must stay published
and inside the 30-day manifest window.

`scripts/release-policy.json` lists the checkpoints, oldest first, each with
the reason it cannot be skipped:

```json
"minimum_supported_upgrade_base": "1.24.36",
"required_checkpoints": [
  {"version": "1.24.36", "reason": "Provisions the signed Windows agent 1.14.4 installer catalog ..."}
]
```

- `minimum_supported_upgrade_base` is always the newest checkpoint;
  `scripts/release_policy.py` refuses a list that is out of order, repeats a
  version, lacks a reason or names a blocked prerequisite.
- The builder signs each release with the newest checkpoint **below** it as its
  minimum (`release_policy.default_minimum`), so the checkpoint release itself
  is reached from the checkpoint before it and everything after must pass
  through it. A higher `--min-version` is still allowed; a lower one is refused.
- To make a release a checkpoint: add it to `required_checkpoints` and raise
  `minimum_supported_upgrade_base` in the same commit that prepares that
  version, with the reason and recovery plan in `docs/release-VERSION.md`. Keep
  the package published at 100 % for as long as any supported appliance is
  below it. Published packages are immutable: a release that is already out
  cannot be turned into a checkpoint for releases that are already out.
- Settings -> General -> Updates shows the whole path: every required stop, the
  release that requires it, how many restarts the path means, and the newest
  eligible version. Automatic installation follows the same path in order.

## Automatic rollout stop

A release that fails in the field stops for everyone, not only for the
appliance that failed. Each time the portal selects an offer
(`upgrade_path.get_zenplus_update`), `halt_failing_rollouts` counts, per
release with an active rollout, the appliances whose install failed or rolled
back and has not since succeeded. When that share of the appliances with a
final result is above the rollout's `max_failure_pct` (default 5), the rollout
policy is set to `paused` and the release is no longer offered. With the
default, one unresolved failure pauses the rollout until at least nineteen
other appliances have succeeded.

- Only rollouts created on or after `AUTO_STOP_FROM` (17 November 2026) are
  judged. Older rollouts, the 1.24.36 bridge among them, are never paused
  retroactively: their old failures belong to appliances that have moved on,
  and pausing a checkpoint blocks every appliance behind it. A release from
  before that date is judged, with its whole failure history, once it gets a
  new rollout.
- Unfinished installs are not results. A retry that succeeds clears that
  appliance. A paused rollout never resumes by itself.
- Offering the release again takes a new rollout. If the failures are
  understood and accepted (for example one appliance out of disk), create it
  with a higher limit: `zentryc-release ... rollout --version V --stage full
  --max-failure-pct 50`. `100` turns the stop off for that rollout. If the
  release itself is wrong, publish a corrected version instead and leave the
  failed one paused.
- A paused rollout blocks every release that requires it, as before. A
  failed checkpoint therefore holds the fleet at the versions it has; that is
  intended.
- The appliance explains the result: after failed installs the Updates tab
  says which version failed, how many of the three attempts are used, and that
  the update server is holding the release, instead of "No eligible updates".
- The three-failures-per-appliance block is unchanged.

Deploying: copy `integrations/zentryc_ota/upgrade_path.py` and
`test_upgrade_path.py` over `ota/` on the site, run
`manage.py test ota.test_upgrade_path` against a disposable database, then
restart the Django workers. Until that is done the portal keeps offering a
failing release and the rollout has to be paused by hand
(`PATCH /api/v1/admin/rollouts/<id>` with `{"action": "pause"}`).

## Required safeguards

- Server selects within the appliance's product and architecture. Every bridge must be published and eligible under its latest rollout. Paused, aborted, completed, wrong-group, zero-percent and missing prerequisites block the entire path. Three failed attempts block further automatic attempts; investigate instead of routing around the bridge.
- The common appliance run_update function checks forward direction and minimum source version before download. After signature verification it compares the offered and signed version/minimum with code/.version before execution.
- The signed first-step ota-preflight.py checks prerequisites before stopping services, including when an older updater executes the new recipe. v1.23.10 updater leaves the installed version marker unchanged during code replacement and commits it only after verification. On older updaters, existing rollback behavior still applies; do not bypass the central offer or minimum-version check for manual installations.
- Every build must ship the complete append-only migration ledger and tools. The package verifier checks every locked migration's hash, rejects extra/unlocked SQL, and requires schema convergence before restarting services.
- Both database verifiers must return an explicit successful verdict. Missing tooling, unavailable databases, invalid output, nonzero exits or remaining drift fail the update. A successful HTTP response alone does not establish migration success.
- Keep database/code backups and tested restore procedures. ClickHouse nontransactional changes and external OS effects are not universally reversible; new destructive migrations need an explicit recovery plan and prior-version data testing.

## Future release procedure

1. Use a clean, synchronized main checkout. Preserve unrelated development work outside the release checkout.
2. Review scripts/release-policy.json. Its minimum_supported_upgrade_base is the default and enforced floor. Raise it when introducing a new required bridge. Lowering it requires reviewed evidence that a cumulative replacement preserves all required transitions.
3. Add new migration files; never edit, remove or reorder a shipped lock entry. Update migrations.lock deliberately and run migration lint and migration-runner tests.
4. Document the minimum version, bridge rationale, source commit, schema changes, recovery plan and test evidence in docs/release-VERSION.md. Keep packages immutable; rebuilds require a new version.
5. Build and publish initially without rollout: bash scripts/release.sh VERSION "Release notes" normal none MIN_VERSION appliance-only. Appliance-only preserves installed agent packages; choose bundled only when agent artifacts were intentionally rebuilt and tested.
6. Verify the catalog's exact immutable ID, version, signed minimum, SHA256, signature and published state. Check the complete prerequisite path, including package downloads, dates, architecture and rollout coverage. The default appliance manifest age window is 30 days: an expired bridge must be replaced through a reviewed, freshly signed supported path; never disable verification or silently skip (see Promotion guard scope below: the guard no longer measures bridges older than the signed minimum) it.
7. Upgrade a genuine prior-version canary through the normal updater. Verify backup, all migration steps, schema verdict, API/poller/collector health, version and history. Exercise chain selection and failure-stop tests. Do not call a mocked version marker a real migration test.
8. Promote required bridges first, then the target. Each prerequisite must cover the target audience at 100% before a dependent rollout. Use immutable release IDs and product=ota. New, manual and automatic rollout promotion is guarded on Zentryc by signed artifact and prerequisite checks. Do not enable automatic promotion for a new path without independent canary evidence.
9. Verify real check-in and GET update-check responses at each starting version, plus current-version no-offer behavior. Full rollout means eligible appliances can receive the update; it does not prove every offline or blocked appliance has installed it.
10. Record release/rollout IDs, source commit, package hash, canary from/to versions, test totals and any blocked fleet cohorts in the release evidence. Check failures before expanding or retrying. Pause the latest rollout to stop offers; never delete a required bridge still used by supported versions.

## Promotion guard scope (changed 2026-10-10)

The promotion guard (`integrations/zentryc_ota/rollout_guard.py`) verifies the hash, the signature, the signed version, minimum and architecture, and the 30-day manifest age of **the path that the promoted release's supported appliances take**. By default that path starts at the release's own signed `min_version` (the builder forces it to be at least `minimum_supported_upgrade_base`), so for a release whose minimum is the floor the path is the release alone. Bridge releases older than the floor are not part of it: before this change the guard planned from `0.0.0`, which made the oldest bridge's signing date the limit for every rollout, and from 2026-10-09 (30 days after 1.23.7 to 1.23.9 were signed) no rollout of any release could be created.

From 1.24.38, promotion requires a minimum of 1.24.36 or higher and the guard
plans from 1.24.35 so it verifies the 1.24.36 catalog bridge itself, including
publication and full audience coverage. The older 1.23.9 prerequisite remains
outside this scope. A missing, expired, modified or ineligible catalog bridge
blocks promotion as well as appliance selection. Keep the deployed portal guard
synchronized with this source; increasing a future bridge floor requires review
of both the builder policy and portal guard.

**Bridge age on promotion (changed 2026-12-02).** The 30-day manifest age
window, which appliances enforce on every manifest they install, is applied
only to the steps the judged appliances install: on promotion, the steps above
the release's signed minimum and the release itself; for a route from an
installed version (`installed=`, as `check_required_bridges` checks from
1.24.29), the steps above that version. The 1.24.36 catalog bridge is still
planned and verified in full on promotion (hash, signature, signed fields,
publication, active 100 % rollout, audience coverage, and the rule that no
release may require less than 1.24.36 or route around it); its age alone no
longer refuses the rollout. Before this change every rollout failed from
2026-12-01 17:52 UTC, 30 days after 1.24.36 was signed. An appliance below
1.24.36 cannot install the expired bridge (its updater refuses manifests older
than 30 days), so `check_required_bridges` keeps failing for the 1.24.29 route
until a freshly signed replacement bridge is published; that is expected and
is the signal to publish one if such appliances must return.
`ZENPLUS_OTA_VALIDATE_FULL_CHAIN = True` still applies the window to every step.

- Appliances below the floor are unsupported for direct updates. Take them to the floor first. The owner confirmed on 2026-10-10 that no appliance is below 1.23.9.
- Every step the guard does plan is still fully verified, including the bridge checks (active rollout, 100%, group coverage) if a release ever names a minimum above the planning start.
- Setting `ZENPLUS_OTA_VALIDATE_FULL_CHAIN = True` in the Django settings restores the previous behaviour (whole chain from `0.0.0`).
- Deploying a changed guard: copy `rollout_guard.py` (and `test_upgrade_path.py`) over `ota/` on the site (`install.py` installs the hooks once and refuses to run again when its backups exist), run the staged Django tests against a disposable database, then restart or reload the Django workers.

## Zentryc integration source

integrations/zentryc_ota contains the deployed ZenPlus-only selector, artifact promotion guard, regression tests and hash-guarded installer. The website runs a separate Django deployment; these modules are versioned here for reproducibility and must also be deployed there. The installer preserves prior files and refuses changed baselines. ZenAI/ZenShield offer selection stays independent. Run staged Django tests against a disposable database, including the existing ZenShield contract tests, before deployment. Restart/reload the actual Django workers after installing code; a file copy alone is not deployment.

If a bridge is paused, unpublished, missing, expired or repeatedly failing, leave the chain blocked. Repair or publish a reviewed replacement and restore its rollout before offering dependents. Never fake migration-ledger entries or a successful installed-version marker to force advancement.

## Scheduled updates from 1.25.23

The update timer also fires at the opening of a configured appliance-local
window. The settings watcher recalculates that calendar when the window
changes and preserves a stopped timer. A scheduled run checks the installed
version, signed prerequisite and health at every hop, then evaluates the
window again before starting the next hop. The Updates page reserves Review
installation for manual mode.

Older updaters predating 1.24.46 lack the window gate. For unattended legacy
catch-up across windows, first verify the entire signed 1.25.23 package with
the appliance's trusted verifier and extract it to a root-owned temporary
directory. As root run `bash code/scripts/setup-updater-window.sh` from the
verified extraction. This installs the scheduler independently of application
code so a legacy checkpoint cannot overwrite it. Confirm the intended timer
state before returning the appliance to service.

On the portal run `manage.py check_required_bridges` daily. It verifies the
signed production route from 1.24.29 (or ZENPLUS_OTA_OLDEST_SUPPORTED) and
reports the release requiring attention seven days before its manifest expires.
Publish and validate a supported replacement while the original route is valid.

The 1.25.24 scheduler coordinates scheduled OTA runs with Ubuntu package
maintenance. An active apt service defers the installation. An apt service
queued during OTA waits until the updater finishes. The updater's apt client
also waits briefly for the dpkg lock, and needrestart leaves the running
update transaction to finish. Use the verified **1.25.24 or newer** scheduler
for a legacy appliance.

## Large packages: chunked upload

Cloudflare in front of zentryc.com refuses request bodies over 100 MB with
413 (seen 2026-12-02 for the 216.5 MB 1.25.41 ClickHouse step). Packages above
90 MB (`CHUNKED_UPLOAD_THRESHOLD` in `scripts/build-release.py`) are therefore
uploaded through the portal's chunked upload
(`integrations/zentryc_ota/release_upload.py`):

1. `POST /api/v1/admin/releases/uploads` with file name, size and SHA-256;
2. `PUT .../uploads/<id>/chunks/<n>`: 64 MB pieces, each with
   `X-Chunk-SHA256`, streamed to disk; transient failures (5xx, 408, 429,
   network) are retried up to 4 times, a refusal stops the publish;
3. `POST .../uploads/<id>/complete` with version, changelog, severity and
   min_version: the portal checks the whole file's size and SHA-256 and runs
   the same package checks as `releases/create`, stores
   `update-<version>.zup` and creates the unpublished release (audit
   `release_created`, details `upload: chunked`).

Publishing, the catalog check and rollouts are unchanged; `publish` re-hashes
the stored file as before. Viewers cannot upload; sessions expire after 24 h.
Smaller packages keep the single `releases/create` upload.

Portal deployment (Codex, per the portal handoff): on a staged copy run
`python integrations/zentryc_ota/install_release_upload.py <portal>/ota
--expected-urls-sha256 <reviewed sha256 of ota/urls.py>` (it copies
`release_upload.py` and `test_release_upload.py`, adds the three routes and
keeps `urls.py.pre-chunked-upload`), run `python -m django test
ota.test_release_upload` with the portal tests, then deploy and restart
`zentryc.service`. `views_admin.py` is not changed.

