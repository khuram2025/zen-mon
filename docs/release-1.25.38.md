# ZenPlus 1.25.38

Check for Updates now syncs the appliance with Zentryc.

- Settings > Updates > Check for Updates first sends this appliance's status
  to Zentryc (versions, platform components, OS patch status, services, disk
  and licensed node count), then shows the available updates as before. The
  portal sees fresh details right away instead of at the next scheduled
  check-in, up to four hours later.
- Checking never installs anything, even when automatic installation is on.
  Repeated clicks within a minute reuse the last sync.
- The Update Server card shows when the appliance last synced, and whether
  that was scheduled or from Check for Updates. A failed sync is shown with
  its reason; the available updates are still listed.

Includes everything in 1.25.37. No migration. Appliance-only package;
minimum upgrade base 1.24.36; signed Windows agent catalog preserved.
Details: PR #231.
