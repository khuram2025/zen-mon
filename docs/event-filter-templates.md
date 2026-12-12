# Event filter conditions and templates

NemesIIS response plan, Phase 1 part 3. Before this, an event filter in an
agent policy could name only a channel, levels and event IDs. Narrowing a busy
channel (one provider, one account, everything except a noisy ID) was not
possible, and the security events of the customer report's section 8 had to
be typed in by hand.

Code: `server/app/services/event_log_policy.py` (validation, merging, what
each agent receives), `event_templates.py` (catalogue, prerequisites),
`ZenPlus_Agent/internal/collectors/event_filter.go` (queries). Editor:
Servers › Agent Policies › Windows Event Log (`dashboard/src/lib/eventLogFilters.ts`).

## Conditions

One filter per line, as before, with optional conditions after a second `|`:

```
System: information, error | 19, 20 | provider: Microsoft-Windows-WindowsUpdateClient
Security: audit | 4625 | field: TargetUserName = Administrator
Application: error | not 1000, 1001 | message: access denied
```

| Condition | Stored as | How the agent applies it |
|---|---|---|
| `provider: Name` | `provider` (≤256 bytes) | `Provider[@Name='…']` in the query |
| `not 1, 2` in place of IDs | `exclude_ids` (≤20, never with `ids`) | `EventID!=…` in the query |
| `field: Name = value` | `field: {name, value}` (name: letters, digits, `_ . -`, ≤64; value ≤256) | `*[EventData[Data[@Name='…']='…']]`: an exact match on one EventData field (events that keep their data in UserData never match) |
| `message: text` | `message` (3–128 characters) | Contained, ignoring case, in the rendered message as collected (up to the policy's message limit). Detailed events only: summary counts skip the line |

Provider, field name and value go into single-quoted XPath literals, so quotes
and control characters are refused, by the appliance at save time and by the
agent, which rejects the whole list otherwise.

A line with a message condition reads events that then do not match: the
agent moves its position past them and sends nothing for them (the query's
collection status counts them as `filtered`). Such a line has its own
position, separate from the same query without the message.

## Which agents receive what

Conditions need Windows agent 1.16.0 (`event_filter_v2`). An older agent would
ignore them and collect more than the line asks for, so `/agents/config` leaves
lines with conditions out for older agents; if nothing is left it sends the
role preset, never an empty list. The policy editor's preview shows each list.
The capability is part of the config ETag, so an agent fetches again after the
upgrade.

Lines with conditions are never merged with plain lines. Identical ones share
their levels; a level a plain line takes whole on the same channel is left out
of a conditioned line (those events are collected already). Plain lines are
sent exactly as before, so agents keep their positions. Overlap between a
conditioned line and a plain line with event IDs is allowed: the appliance
drops events it already has by their identity, but agents that only count
events (event details off) may count such an event twice.

## Templates

**Add a security event template** in the editor adds one line. The catalogue
(`GET /agent-policies/event-templates`, `servers.view`):

| Template | Line | Volume | Needs |
|---|---|---|---|
| Security log cleared (1102) | `Security: information \| 1102` | low | |
| Failed sign-in (4625) | `Security: audit \| 4625` | moderate (bursts) | Logon failure auditing (default) |
| User account created (4720) | `Security: audit \| 4720` | low | User Account Management auditing |
| Service installed, security log (4697) | `Security: audit \| 4697` | low | Security System Extension auditing (off by default) |
| Service installed, System log (7045) | `System: information \| 7045 \| provider: Service Control Manager` | low | |
| Scheduled task created (4698) | `Security: audit \| 4698` | low | Other Object Access Events auditing (off by default) |
| PowerShell script block (4104) | `Microsoft-Windows-PowerShell/Operational: warning, verbose \| 4104` | moderate | Script block logging |
| Sysmon file created (11), registry value set (13) | `Microsoft-Windows-Sysmon/Operational: information \| 11` (13) | moderate | Sysmon |
| Windows Update installed or failed (19, 20) | `System: information, error \| 19, 20 \| provider: Microsoft-Windows-WindowsUpdateClient` | low | |

Listed but not offered: process created (4688) and Sysmon process (1),
network (3) and DNS (22). On a busy server they would use the whole event
budget (200 events and 256 KiB per collection by default, at most 1,000) and
System and Application errors would wait behind them; they belong to the
execution record stream of Phase 2 with its own budget.

## Prerequisites on Collection Coverage

`event_templates.needed_prerequisites` maps a server's effective filters to the
host prerequisites they depend on: Sysmon for the Sysmon channel, script block
logging for 4104, process creation auditing and the command line for 4688
(also when a whole Security audit level is collected). When the agent reports
one of those missing, the Event prerequisites cell on Collection Coverage is
an **Error**: the policy asks for events that can never arrive
(`docs/collection-coverage.md`). Audit subcategories other than process
creation are not checked by the agent; the template notes name them.

## Alert rules

The Windows event rule editor's coverage check (`docs/windows-event-alerts.md`)
reads the same lists: an event ID collected only through a line with a
provider, field or message the rule does not share is "Collected only when the
event also meets the policy filter's … condition"; an excluded ID is not
collected.
