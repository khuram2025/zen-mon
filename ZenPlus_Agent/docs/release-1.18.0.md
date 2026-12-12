# ZenPlus Agent 1.18.0

Installed updates, scheduled tasks, wildcard and registry checks (NemesIIS
response plan, Phase 3; `docs/patch-inventory.md`, `docs/file-check.md`).
Windows; Linux carries the version only.

- `patch_inventory_v1`: `inventory.updates` (Win32_QuickFixEngineering KBs,
  restart indicators, the Windows Update client's last successful search and
  installation) and `inventory.scheduled_tasks` (Task Scheduler, hidden tasks
  included; programs of exec actions, never arguments). Each list only while
  the controller's `patch_inventory` block turns it on; without the block
  (older appliance or policy) neither is collected and the once-a-minute
  update-change check does not run.
- `file_check_v2`: a wildcard (`*`, `?`) in the last path part, listed through
  the guarded folder handle, reparse points skipped, at most 100 matches per
  pattern; read-only registry checks of HKLM/HKU keys (exists, last write,
  counts, a named value's type and size, never data) with a local
  `file_check.registry_allow` / `registry_deny` a controller can never change.
