# ZenPlus 1.25.52

A server whose agent stops sending heartbeats is now reported as **Agent offline**, never **Device Down**. A late heartbeat shows that the agent is not reporting. It does not show that the server is unreachable. The alert says either that the server still answers ping or that its reachability is unknown, when no ping check is configured. Device Down now fires only when the server's ping-monitored device is confirmed down, and clears when that device answers again. Agent offline clears when heartbeats resume.

Before this release, an unscoped Device Down rule paged for any agent server whose heartbeat was late and that ping could not vouch for. One appliance recorded 1,094 such alerts in a day on servers that kept sending metrics.

- Device Down server alerts opened by earlier versions close when the server reports again or answers ping.
- An agent-only server with no ping monitoring that really goes down now raises Agent offline (warning, P3). To have it paged as Down, monitor it by ping as well: add a device with the same IP, or link a device to the server.
- Rule screens no longer say Device Down covers servers, and it can no longer be turned off for a single server.

Hotfix built from 1.25.51. No schema change. See `docs/server-availability.md`.
