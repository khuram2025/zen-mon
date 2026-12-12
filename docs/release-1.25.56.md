# ZenPlus 1.25.56

Fleet search across Windows servers, installed updates and scheduled tasks, and wider file checks. Every new list is off until an agent policy turns it on. This release carries Windows agent 1.18.0; the Linux agent 1.18.0 carries the version only.

**Installed updates and scheduled tasks** (PR #272)
- Windows agents can report installed updates (KB, title, install date, who installed it), restart-pending indicators and the Windows Update client's last successful search and installation. They can also report scheduled tasks with their programs, never arguments. Each list is off by default and turned on per agent policy (`servers.manage`, audit-logged).
- Inventory › Patches lists the updates reported across the estate and which servers have, lack or cannot answer for given KBs. A server lacks an update only when its current list is complete; a list never reported, older than 24 hours or cut at 2,000 entries is *unknown*. A title the server did not report is shown as not reported.
- Software baselines gain *Update installed (KB)* rules: any one of the listed KBs satisfies the rule. Such a rule is not evaluated while the server's list is unknown.
- The server page's Compliance tab shows the server's updates, restart state and scheduled tasks. Collection Coverage has an *Updates and tasks* module.

**Fleet search** (Servers › Fleet search, PR #272)
- Search up to 10 indicators (SHA-256, file name, path, KB, program, scheduled task, Windows event ID or text) on up to 2,000 servers in your scope, within the *Process executions* retention window. Every search is audit-logged.
- Every server, indicator and source answers *found*, *not found* or *unavailable* with its reason: off in the policy, an old agent, nothing reported, a stale or cut list, a source not collecting, or the store unreadable. *Not found* is given only while a source is demonstrably collecting. A find recorded earlier stays *found* with the current reason.
- Command-line text is never searched. Event text search skips 4688/4689, Sysmon 1 and PowerShell 4103/4104. NetFlow data and stored file check answers are not searched (see `docs/fleet-search.md`).
- Live answers (paths, registry items, SHA-1/MD5) come from an administrator's file check started with the search.

**File check, version 2**
- A `*` or `?` in the last part of a path lists the matching files through the guarded folder handle, at most 100 per pattern.
- Read-only HKLM/HKU registry checks report whether a key exists, its last write time and counts, and a named value's type and size, never its data. The agent's own local `registry_allow`/`registry_deny` lists apply. Older agents answer the exact paths; the rest is *unavailable*.

Migration 230. See `docs/patch-inventory.md`, `docs/fleet-search.md` and `docs/file-check.md`.
