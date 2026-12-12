-- Migration 227: the process execution record's source health per agent
-- (NemesIIS response plan, Phase 2, part 1; docs/process-execution-record.md).
--
-- agents.process_execution_status / process_execution_status_at: the
-- "process_execution" block agents 1.17.0+ send with their execution-record
-- batches (each source's state: ok, absent, error; a wrapped log; counters),
-- stored as the appliance validated it (bounded). The agent sends it when a
-- source changes state and at least every 5 minutes while the record is on,
-- so an idle stream still proves its sources answer. NULL = never reported.
--
-- Idempotent: every statement is guarded.

BEGIN;

ALTER TABLE agents ADD COLUMN IF NOT EXISTS process_execution_status JSONB NULL;
ALTER TABLE agents ADD COLUMN IF NOT EXISTS process_execution_status_at TIMESTAMPTZ NULL;

COMMENT ON COLUMN agents.process_execution_status IS
    'Process execution record source health as last reported by the agent (validated, bounded); NULL = never reported';

COMMIT;
