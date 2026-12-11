-- Migration 224: a silent agent is Agent offline, never Device Down.
--
-- Up to 1.25.51 an unscoped Device Down rule (ping_status triggered on down)
-- also paged an agent server whose heartbeat was silent and that ping could
-- not vouch for. A field report counted 1,094 such alerts in a day on 248
-- servers that kept delivering metrics: heartbeat silence was taken as proof
-- of an outage nobody measured. Now (server_availability.py) the Agent
-- offline rule owns a silent agent, saying whether the server still answers
-- ping or its reachability is unknown, and Device Down pages only on the
-- linked ping device's confirmed Down.
--
-- The schema does not change. Only the seeded descriptions that promised
-- the old split are reworded, and only while they are still untouched seed
-- text (an operator's own wording is kept). Idempotent; one transaction.

BEGIN;

UPDATE alert_rules
   SET description = 'The agent stopped sending heartbeats. The alert says whether the server still '
                     'answers ping or its reachability is unknown (no ping check). A late heartbeat '
                     'never makes a server Down: Device Down needs its ping device confirmed down.',
       updated_at = NOW()
 WHERE name = 'Agent offline' AND metric = 'host_agent_offline'
   AND (description LIKE 'Agent unresponsive while the server still answers ping%'
        OR description LIKE 'The agent stopped reporting but the server still answers ping%');

UPDATE alert_rules
   SET description = 'Alert when any device goes down', updated_at = NOW()
 WHERE name = 'Device Down' AND metric = 'ping_status'
   AND description = 'Alert when any device or server goes down';

COMMIT;
