-- Migration 220: agent collection coverage (NemesIIS response plan, Phase 0).
--
-- A server looked healthy while parts of its agent's collection had stopped,
-- and an agent stuck enrolling was never noticed (docs/agent-collection-health.md):
--
-- * agents.enrolling_since: when the agent last entered (or progressed in)
--   enrolment: set to NOW() by a trigger whenever status becomes 'enrolling',
--   and again when it is authorized or its key is issued while enrolling;
--   NULL in every other status. An authorized agent that stays enrolling past
--   the limit is "enrolment stalled" (Agent Fleet, agent_enrolment_stalled
--   rules). Every path that sets 'enrolling' (pending registration, admin
--   authorization, key issue, clone and conflict resolution, bulk enable) is
--   covered without touching it. Existing enrolling agents start from their
--   newest known step (created, authorized, key issued).
-- * agents.clock_skew_at: when agents.clock_skew_s was last measured (every
--   results upload). NULL = never measured, shown as "not measured" instead of
--   the column default 0 reading as "in sync". Backfilled from last_metric_at.
-- * agent_collector_state: per server and collector (metrics, processes,
--   services, events, inventory) when its data last arrived and the error the
--   agent reports for it, written at results ingest. Health reasons, Agent
--   Fleet and agent_collector_failing rules read it.
-- * alert_rules_metric_check gains agent_enrolment_stalled and
--   agent_collector_failing (widened in place, migrate-199 style).
--
-- alert_rules is owned by the postgres superuser, so this file is applied by a
-- superuser. Idempotent: every statement is guarded.

BEGIN;

ALTER TABLE agents ADD COLUMN IF NOT EXISTS enrolling_since TIMESTAMPTZ NULL;
ALTER TABLE agents ADD COLUMN IF NOT EXISTS clock_skew_at TIMESTAMPTZ NULL;

COMMENT ON COLUMN agents.enrolling_since IS
    'When the agent entered or last progressed in enrolment (migrate-220 trigger); NULL unless status is enrolling.';
COMMENT ON COLUMN agents.clock_skew_at IS
    'When clock_skew_s was last measured (a results upload); NULL = never measured.';

UPDATE agents
   SET enrolling_since = GREATEST(created_at, COALESCE(authorized_at, created_at),
                                  COALESCE(api_key_rotated_at, created_at))
 WHERE status = 'enrolling' AND enrolling_since IS NULL;

UPDATE agents
   SET clock_skew_at = COALESCE(last_metric_at, CASE WHEN clock_skew_s <> 0 THEN updated_at END)
 WHERE clock_skew_at IS NULL;

CREATE OR REPLACE FUNCTION agents_track_enrolling_since() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status = 'enrolling' THEN
        IF TG_OP = 'INSERT' OR OLD.status IS DISTINCT FROM 'enrolling'
           OR NEW.authorized_at IS DISTINCT FROM OLD.authorized_at
           OR NEW.api_key_rotated_at IS DISTINCT FROM OLD.api_key_rotated_at THEN
            NEW.enrolling_since := NOW();
        END IF;
    ELSE
        NEW.enrolling_since := NULL;
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS trg_agents_track_enrolling_since ON agents;
CREATE TRIGGER trg_agents_track_enrolling_since
    BEFORE INSERT OR UPDATE OF status, authorized_at, api_key_rotated_at ON agents
    FOR EACH ROW EXECUTE FUNCTION agents_track_enrolling_since();

CREATE INDEX IF NOT EXISTS idx_agents_enrolling_since
    ON agents (enrolling_since) WHERE enrolling_since IS NOT NULL;

CREATE TABLE IF NOT EXISTS agent_collector_state (
    server_id         UUID NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    collector         VARCHAR(16) NOT NULL
        CONSTRAINT agent_collector_state_collector_check
        CHECK (collector IN ('metrics', 'processes', 'services', 'events', 'inventory')),
    last_received_at  TIMESTAMPTZ NULL,
    error             TEXT NULL,
    error_since       TIMESTAMPTZ NULL,
    error_seen_at     TIMESTAMPTZ NULL,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (server_id, collector)
);

COMMENT ON TABLE agent_collector_state IS
    'Per server and collector: when its data last arrived and the error the agent reports for it (results ingest).';

DO $$
DECLARE old_check TEXT;
BEGIN
    SELECT pg_get_expr(conbin, conrelid) INTO old_check FROM pg_constraint
     WHERE conrelid = 'alert_rules'::regclass AND conname = 'alert_rules_metric_check';
    IF old_check IS NOT NULL AND position('agent_enrolment_stalled' IN old_check) = 0 THEN
        ALTER TABLE alert_rules DROP CONSTRAINT IF EXISTS alert_rules_metric_check;
        EXECUTE 'ALTER TABLE alert_rules ADD CONSTRAINT alert_rules_metric_check CHECK (('
             || old_check || ') OR metric IN (''agent_enrolment_stalled'', ''agent_collector_failing''))';
    END IF;
END $$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zenplus') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON agent_collector_state TO zenplus;
    END IF;
END $$;

COMMIT;
