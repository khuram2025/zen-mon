# Installed updates and scheduled tasks

NemesIIS response plan, Phase 3. Windows agent 1.18.0 (`patch_inventory_v1`),
appliance 1.25.56, migration 230. Code: `app.services.patch_inventory`, agent
`internal/collectors/patches*.go`.

## Off by default

A policy turns each list on in `cardinality_limits.patch_inventory`
(`{"updates": bool, "scheduled_tasks": bool}`, Agent Policies › *Updates and
scheduled tasks*; `servers.manage`, every change audit-logged
`agent_policy.patch_inventory`, refused when the entry cannot be stored).
`GET /agents/config` sends the block only to Windows agents announcing
`patch_inventory_v1`. Without it the agent collects neither list and does not
run the once-a-minute update check: every policy saved before 1.25.56 stays off,
and *inventory on* alone never turns them on.

## What the agent sends (inventory, every 6 hours and at start)

- `updates`: installed updates from `Win32_QuickFixEngineering` (KB, description,
  install date, installed by; at most 2,000, `complete` false when cut). A title
  is sent only when an update entry in Programs and Features names it; most
  servers report none, so the page shows the description and says the title was
  not reported. Restart indicators: component servicing `RebootPending`, Windows
  Update `RebootRequired`, `PendingFileRenameOperations`; `pending_restart` is
  null when none can be read. The Windows Update client's last successful search
  and installation (`Microsoft.Update.AutoUpdate`, else the legacy registry
  values; null when neither answers).
- `scheduled_tasks`: every Task Scheduler folder, hidden tasks included (path,
  enabled, state, author, run-as, hidden, last/next run) and the programs of its
  exec actions, never their arguments. At most 2,000.
- With updates on, the agent reads a cheap signal once a minute (servicing
  package key time, the two restart keys, the last install time) and sends a new
  inventory when it moves, so a new KB or a due restart shows within minutes.

## Appliance

Each list replaces the server's previous one (`server_installed_updates`,
`server_scheduled_tasks`); `server_update_status` keeps completeness, restart
state, client dates and when each list was reported. A server that never
reported a list, or whose list is older than 24 hours, is **unknown**: never
"missing an update".

- Inventory › Patches (`inventory.view`, caller's scope): updates by KB, and for
  one or more KBs (any counts) each Windows server's *Installed* / *Not
  installed* (a current, complete list without it) / *Unknown* with the reason.
- Server page › Compliance: the server's updates, restart state and tasks.
- Baselines: rule type `required_kb` ("Update installed: KB… or KB…"). No
  current list, or a cut list without the KB, leaves the rule not evaluated.
- Collection Coverage: the *Updates and tasks* module.
- Fleet search reads both lists (`docs/fleet-search.md`).
