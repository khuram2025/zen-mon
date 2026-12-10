-- Migration 223: the agent's own collection status (NemesIIS response plan,
-- Phase 1 part 2; docs/collection-coverage.md).
--
-- * agents.collection_status / collection_status_at: the heartbeat's
--   "collection" block from agents 1.15.0+ (capability collection_status_v1):
--   per collector last run, success, error and duration; data loss counters;
--   event channels that do not exist; Windows prerequisites; time source.
--   Stored as the appliance validated it (bounded). NULL = an older agent.
-- * agents.config_fetched_at / config_fetched_policy_id /
--   config_fetched_policy_at: when the agent last fetched its configuration
--   (GET /agents/config, 200 or 304) and which policy revision it got
--   (agent_policies.updated_at), so "policy applied" is a fact, not a guess.
-- * agent_data_losses: one row per heartbeat in which an agent's loss
--   counters grew (payload too large, spool full, pruned unsent,
--   quarantined). Before this the agent only logged them locally (D9).
--   Kept 30 days. The agent_data_lost rule reads the last hour.
-- * alert_rules_metric_check gains agent_data_lost (migrate-199 style).
--
-- alert_rules is owned by the postgres superuser, so this file is applied by a
-- superuser. Idempotent: every statement is guarded.

BEGIN;

ALTER TABLE agents ADD COLUMN IF NOT EXISTS collection_status JSONB NULL;
ALTER TABLE agents ADD COLUMN IF NOT EXISTS collection_status_at TIMESTAMPTZ NULL;
ALTER TABLE agents ADD COLUMN IF NOT EXISTS config_fetched_at TIMESTAMPTZ NULL;
ALTER TABLE agents ADD COLUMN IF NOT EXISTS config_fetched_policy_id UUID NULL;
ALTER TABLE agents ADD COLUMN IF NOT EXISTS config_fetched_policy_at TIMESTAMPTZ NULL;

COMMENT ON COLUMN agents.collection_status IS
    'The heartbeat collection block (agents 1.15.0+, collection_status_v1), validated and bounded; NULL = not reported.';
COMMENT ON COLUMN agents.config_fetched_at IS
    'When the agent last fetched its configuration (200 or 304).';
COMMENT ON COLUMN agents.config_fetched_policy_at IS
    'agent_policies.updated_at of the policy revision the agent last fetched.';

CREATE TABLE IF NOT EXISTS agent_data_losses (
    id           BIGSERIAL PRIMARY KEY,
    agent_id     UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    server_id    UUID NULL REFERENCES servers(id) ON DELETE CASCADE,
    recorded_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    kind         VARCHAR(24) NOT NULL
        CONSTRAINT agent_data_losses_kind_check
        CHECK (kind IN ('payload_too_large', 'spool_full', 'pruned', 'quarantined')),
    batches      INTEGER NOT NULL CHECK (batches > 0)
);

COMMENT ON TABLE agent_data_losses IS
    'Collections an agent dropped before delivery, one row per heartbeat and kind in which the count grew (30 days).';

CREATE INDEX IF NOT EXISTS idx_agent_data_losses_server
    ON agent_data_losses (server_id, recorded_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_data_losses_recorded
    ON agent_data_losses (recorded_at);

DO $$
DECLARE old_check TEXT;
BEGIN
    SELECT pg_get_expr(conbin, conrelid) INTO old_check FROM pg_constraint
     WHERE conrelid = 'alert_rules'::regclass AND conname = 'alert_rules_metric_check';
    IF old_check IS NOT NULL AND position('agent_data_lost' IN old_check) = 0 THEN
        ALTER TABLE alert_rules DROP CONSTRAINT IF EXISTS alert_rules_metric_check;
        EXECUTE 'ALTER TABLE alert_rules ADD CONSTRAINT alert_rules_metric_check CHECK (('
             || old_check || ') OR metric IN (''agent_data_lost''))';
    END IF;
END $$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zenplus') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON agent_data_losses TO zenplus;
        GRANT USAGE, SELECT ON SEQUENCE agent_data_losses_id_seq TO zenplus;
    END IF;
END $$;

COMMIT;
