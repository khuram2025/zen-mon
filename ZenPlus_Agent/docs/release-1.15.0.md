# ZenPlus Agent 1.15.0

Collection status (NemesIIS response plan, Phase 1 part 2;
`docs/collection-coverage.md`). Windows and Linux.

Heartbeat. A new `collection` block (capability `collection_status_v1`):
per collector the last run, last success, last error and duration; counters
of data lost before delivery; event channels that do not exist; on Windows the
prerequisites of the security events; the time source. The appliance shows it
on Servers › Collection Coverage.

Missing event channels. In summary mode a channel the policy names that does
not exist on the host was read as zero events with no error. It is now a
collection error ("event channel not found on this server") with no zero
reading, in both summary and detail mode.

Data loss. A collection over the payload limit or refused by the spool, a
queued batch deleted unsent by the spool's age or size limit, and a batch the
appliance refused for good were only written to the local log. Each is now
counted and dated, and reported with the heartbeat.

Prerequisites (Windows, read only, every 15 minutes in the background):
Process Creation auditing, the command line in process creation events
(4688), Sysmon, PowerShell script block logging. The agent never changes
audit policy or any other setting.

Time source. Windows: the W32Time type and server and `w32tm /query /status`.
Linux: `timedatectl`.

Health fields. The results batch's `health` fills `last_successful_upload`,
`last_config_time`, `upload_error` and `config_error`, which were declared and
never set.
