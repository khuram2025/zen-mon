-- Migration 222: alert rules on collected Windows events (NemesIIS plan, Phase 1).
--
-- A server rule with metric 'host_windows_event' matches events the agents
-- already collect: a channel, one or more event IDs, optionally a provider
-- and one event field (alert_rules.event_match). Results ingest records each
-- matching event in server_event_matches; the host rule evaluator turns them
-- into event alerts (one open row per rule + server + channel + event ID,
-- app.services.windows_event_alerts) and marks them processed.
BEGIN;

ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS event_match JSONB NULL;

COMMENT ON COLUMN alert_rules.event_match IS
    'Windows event rules: {"channel", "event_ids": [..], "provider"?, "field"?: {"name", "value"}} (app.services.windows_event_alerts).';

CREATE TABLE IF NOT EXISTS server_event_matches (
    id            BIGSERIAL PRIMARY KEY,
    server_id     UUID NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    rule_id       UUID NOT NULL REFERENCES alert_rules(id) ON DELETE CASCADE,
    event_uid     VARCHAR(64) NOT NULL,
    event_time    TIMESTAMPTZ NOT NULL,
    received_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    log_name      VARCHAR(128) NOT NULL,
    provider      VARCHAR(256) NOT NULL,
    event_id      INTEGER NOT NULL,
    level         VARCHAR(16) NOT NULL,
    message       TEXT NOT NULL DEFAULT '',
    fields        JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- Further matching events of the same batch and condition left out of
    -- this table (the batch keeps at most a few rows per condition).
    extra_count   INTEGER NOT NULL DEFAULT 0,
    processed_at  TIMESTAMPTZ NULL,
    outcome       VARCHAR(16) NULL
        CONSTRAINT server_event_matches_outcome_check
        CHECK (outcome IS NULL OR outcome IN ('alerted', 'silenced', 'not_judged', 'stale')),
    alert_id      UUID NULL,
    CONSTRAINT server_event_matches_unique UNIQUE (rule_id, server_id, event_uid)
);

CREATE INDEX IF NOT EXISTS idx_server_event_matches_pending
    ON server_event_matches (rule_id, received_at) WHERE processed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_server_event_matches_received
    ON server_event_matches (received_at);

COMMENT ON TABLE server_event_matches IS
    'Collected Windows events that matched a host_windows_event rule, until the evaluator turns them into event alerts (kept 7 days).';

DO $$
DECLARE old_check TEXT;
BEGIN
    SELECT pg_get_expr(conbin, conrelid) INTO old_check FROM pg_constraint
     WHERE conrelid = 'alert_rules'::regclass AND conname = 'alert_rules_metric_check';
    IF old_check IS NOT NULL AND position('host_windows_event' IN old_check) = 0 THEN
        ALTER TABLE alert_rules DROP CONSTRAINT IF EXISTS alert_rules_metric_check;
        EXECUTE 'ALTER TABLE alert_rules ADD CONSTRAINT alert_rules_metric_check CHECK (('
             || old_check || ') OR metric IN (''host_windows_event''))';
    END IF;
END $$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zenplus') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON server_event_matches TO zenplus;
        GRANT USAGE, SELECT ON SEQUENCE server_event_matches_id_seq TO zenplus;
    END IF;
END $$;

COMMIT;
