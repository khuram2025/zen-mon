-- Migration 236: alert rules on the process execution record (NemesIIS
-- response plan, Phase 4; docs/process-execution-record.md,
-- app.services.process_exec_alerts).
--
-- A server rule with metric host_process_exec matches process starts the
-- agents' execution record already reports (alert_rules.exec_match). Results
-- ingest records matches in server_exec_matches (at most a few per rule,
-- image name and batch, the rest counted); the host rule evaluator turns them
-- into event alerts. The table never holds a command line: image path and
-- name, parent image name, account, SHA-256, signature and publisher only.
-- Matches are kept 7 days. Replay-safe.

BEGIN;

ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS exec_match JSONB NULL;

COMMENT ON COLUMN alert_rules.exec_match IS
    'Process execution rules: {"image_names"?, "parent_names"?, "path_contains"?, "trusted_publishers"?, "unsigned_only"?} (app.services.process_exec_alerts).';

CREATE TABLE IF NOT EXISTS server_exec_matches (
    id            BIGSERIAL PRIMARY KEY,
    server_id     UUID NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    rule_id       UUID NOT NULL REFERENCES alert_rules(id) ON DELETE CASCADE,
    event_uid     VARCHAR(64) NOT NULL,
    event_time    TIMESTAMPTZ NOT NULL,
    received_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    image         TEXT NOT NULL DEFAULT '',
    image_name    VARCHAR(255) NOT NULL DEFAULT '',
    parent_name   VARCHAR(255) NOT NULL DEFAULT '',
    account       VARCHAR(256) NOT NULL DEFAULT '',
    sha256        VARCHAR(64) NOT NULL DEFAULT '',
    signature     VARCHAR(32) NOT NULL DEFAULT '',
    publisher     VARCHAR(256) NOT NULL DEFAULT '',
    extra_count   INTEGER NOT NULL DEFAULT 0,
    processed_at  TIMESTAMPTZ NULL,
    outcome       VARCHAR(16) NULL
        CONSTRAINT server_exec_matches_outcome_check
        CHECK (outcome IS NULL OR outcome IN ('alerted', 'silenced', 'not_judged', 'stale')),
    alert_id      UUID NULL,
    CONSTRAINT server_exec_matches_unique UNIQUE (rule_id, server_id, event_uid)
);

CREATE INDEX IF NOT EXISTS idx_server_exec_matches_pending
    ON server_exec_matches (rule_id, received_at) WHERE processed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_server_exec_matches_received
    ON server_exec_matches (received_at);

COMMENT ON TABLE server_exec_matches IS
    'Process starts that matched a host_process_exec rule, until the evaluator turns them into event alerts (kept 7 days; never a command line).';

DO $$
DECLARE old_check TEXT;
BEGIN
    SELECT pg_get_expr(conbin, conrelid) INTO old_check FROM pg_constraint
     WHERE conrelid = 'alert_rules'::regclass AND conname = 'alert_rules_metric_check';
    IF old_check IS NOT NULL AND position('host_process_exec' IN old_check) = 0 THEN
        ALTER TABLE alert_rules DROP CONSTRAINT IF EXISTS alert_rules_metric_check;
        EXECUTE 'ALTER TABLE alert_rules ADD CONSTRAINT alert_rules_metric_check CHECK (('
             || old_check || ') OR metric IN (''host_process_exec''))';
    END IF;
END $$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zenplus') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON server_exec_matches TO zenplus;
        GRANT USAGE, SELECT ON SEQUENCE server_exec_matches_id_seq TO zenplus;
    END IF;
END $$;

COMMIT;
