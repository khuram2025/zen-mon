# Server availability: Agent offline and Device Down

`server/app/services/server_availability.py`, evaluated by
`host_alert_service.evaluate_host_rules`; the staleness sweep
(`server_health_service.sweep_stale`) uses the same functions for its
fallback alert.

## Why

A heartbeat proves that the agent runs and can reach the appliance. It says
nothing on its own about whether the server is reachable: an agent can stall,
queue behind other uploads or lose its connection while the server serves
traffic normally. Only an independent check (ping of the server's linked
device) can establish reachability.

Up to 1.25.51 an unscoped Device Down rule also paged any agent server whose
heartbeat was silent and that ping could not vouch for. On 2026-12-11 a
1.25.50 appliance showed 1,094 resolved Device Down alerts across 248 servers
in 24 hours, every one "agent silent; ping not monitored" with no reachability
result (`trigger_value` null). One server had an alert open for 2.5 minutes
while ZenPlus stored three of its CPU samples. The classification is fixed
here; the cause of the heartbeat gaps is a separate question.

## States

| Heartbeat | Linked ping device | State | Reachability | Who pages |
| --- | --- | --- | --- | --- |
| current | any | `up` | — | nobody; Agent offline resolves |
| silent | up / degraded | `agent_offline` | `answers_ping` | Agent offline |
| silent | none, or status unknown | `reachability_unknown` | `unknown` | Agent offline |
| silent | down (confirmed) | `device_down` | `down` | the device path's Device Down, for the device |
| silent | maintenance, or the server in a maintenance window | `maintenance` | — | nobody |
| silent | none / unknown, unhealthy parent dependency | `upstream_down` | — | nobody (the parent's alert is the root cause) |
| never seen | any | `unknown` | — | nobody |

A heartbeat is silent once it is older than the rule's `min_duration`, else
180 s, never less than 90 s. The incident's metadata keeps `availability`
(the state) and `reachability`; the alert sentence says either "server still
answers ping" or "reachability unknown: no ping check is configured for this
server" (or "its ping check has no current result").

## Rules

* **Agent offline** (`host_agent_offline`, seeded warning/P3, routed by the P3
  default escalation policy) owns both silent states. It resolves only when
  heartbeats resume; ping going down or coming back neither opens nor closes
  it.
* **Device Down** (`ping_status` triggered on down) is a device rule. It pages
  when the linked ping device's confirmed status (retries and holds from
  `docs/device-status-policy.md`) becomes Down, and resolves when that device
  answers again. It never opens a server incident on heartbeat silence and
  cannot be excluded per server.
* Server Device Down incidents opened by earlier versions are closed by the
  server evaluator once the server reports again or its ping device answers;
  while reachability is unknown they are left open (unknown neither raises nor
  clears).
* The sweep's built-in, unrouted *agent offline* alert is raised only for a
  server no Agent offline rule covers.

To have an agent server paged as Down, monitor it by ping as well: add it as a
device with the same IP, or link the device to the server.

## Verifying on an appliance

1. Keep a test server reachable and stop its agent past the silence allowance:
   only Agent offline opens, once with a ping device that is up
   (reachability `answers_ping`) and once with no ping device (reachability
   `unknown`).
2. Make the ping device fail long enough for the device status policy to
   confirm Down: Device Down opens for the device.
3. Restore ping and heartbeat separately: Device Down clears when ping
   answers, Agent offline when heartbeats resume.
