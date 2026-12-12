# ZenPlus 1.25.54

Server agents now show what they collect, what they cannot collect and what they lost. Rules can alert on specific Windows events. This release carries Windows agent 1.16.0 and the Linux agent 1.16.0. It includes the 1.25.52 and 1.25.53 hotfixes.

**Agent collection health** (PR #260)
- Each server records when each collector (metrics, processes, services, events, inventory) last delivered and the error its agent reported. A failing or silent collector is a health reason and the *Collector failing* gap metric.
- An agent stuck enrolling for 15 minutes after authorization is shown as stalled. An agent older than the newest stable package for its platform is shown as outdated.
- The clock offset is measured per agent and stored with every Windows event detail. Event times are never corrected. An unmeasured clock is shown as unknown, never as in sync.
- A policy's own event filters can add to its role preset instead of replacing it.

**Windows event rules** (PR #261)
- A server rule can match Windows events the agents already collect: channel, up to 20 event IDs, an optional provider and one exact field. Matches become event alerts, one per rule, server, channel and event ID. Repeats are counted and paged again after the cooldown. The rule editor checks whether the agents' filters collect the events.

**Collection Coverage** (Servers › Collection Coverage, PR #262, #266)
- One row per agent server and one state per module: heartbeat, enrolment, version, policy applied, metrics, processes, events, services, inventory, clock, event prerequisites and data loss. A state that cannot be established is Unknown, never OK.
- Agents 1.15.0 and later report their collector runs, loss counters (payload too large, spool full, deleted unsent, refused), missing event channels, audit prerequisites and time source. They only read settings and never change them.
- *Hosts without an agent* (second tab) compares virtual machines, discovery results, Device Tracker server endpoints, domain controllers and inventory against agent servers. It is a review list only: nothing is installed, created or licensed.

**Event filter conditions and templates** (PR #263)
- A filter line can add a provider, excluded IDs, one exact EventData field and message text. These conditions are sent only to agents 1.16.0 and later. Security templates cover common detections. High-volume events (4688, Sysmon 1/3/22) are listed and never offered through the event budget.

**Fixes found in Windows validation** (PR #267)
- Agents up to 1.16.0 dropped their whole policy when it held a text limit (the additive filter mode). The appliance now sends agents only whole-number limits and true/false flags, and the 1.16.0 agent ignores any other value.
- The domain controller preset collects Security 1102 (audit log cleared), which Windows logs at Level 4. A policy that would exceed 32 filters keeps the previous preset instead of losing it.
- Exclusions in a filter line are grouped in the query, so they apply to every listed level.

Migrations 220–225. All new collection is off or unchanged by default. See `docs/agent-collection-health.md`, `docs/windows-event-alerts.md`, `docs/collection-coverage.md`, `docs/event-filter-templates.md` and `docs/hosts-without-agent.md`.
