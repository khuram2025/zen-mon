# ZenPlus 1.25.61

## Dashboard response during agent uploads

This appliance-only update preserves unsigned Windows service exit codes and process IDs alongside historical signed values. It requires no Windows agent reinstall. ClickHouse migration 237 widens two columns in host_service_state to Int64. Allow room for the background column rewrite and check system.mutations after updating. Do not narrow these columns during rollback.

Invalid service numbers are rejected individually before grouping. The existing batch ledger records rejection counts and up to 25 sample errors. No raw invalid values are logged. Uploads waiting for storage can occupy at most 16 of 30 database connections per API worker. If all 16 remain busy for two seconds, the agent receives a retry response and keeps the batch. This preserves the existing claim, acknowledgment and replay protocol. The pre-existing cross-store crash window for unconfirmed combined writes remains.

Settings > General > Support now displays worker connection usage, retry and encoding counters, idle upload transactions and recently reported queue depth. Worker counters reset on restart and can differ between refreshes. Use the worker number to compare snapshots.

Session restoration overlaps the timezone request. Dashboard talker cards show ranks and traffic totals without the per-host service badge. Open NetFlow for service details. The network security protocol mix now requests totals directly. Full reports and the application breakdown keep service classification.

## Canary checks

Verify migration 237 and both column types. Check for failed mutations and confirm the agent upload backlog drains. Compare 503 responses, pool timeouts, duplicate acknowledgments and the latency of regional settings, list and confirmed uptime requests. Keep the signed upgrade floor and existing retention and permission policies.
