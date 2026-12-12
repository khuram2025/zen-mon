-- Migration 234: alert rules on file integrity changes (NemesIIS response
-- plan, Phase 4; docs/file-integrity.md, app.services.file_change_alerts).
--
-- A server rule with metric host_file_change matches changes the agents'
-- file integrity record already reports (alert_rules.file_match). Results
-- ingest records matches in server_file_matches (at most a few per rule,
-- action and batch, the rest counted); the host rule evaluator turns them
-- into event alerts. Matches are kept 7 days. Replay-safe.

BEGIN;

ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS file_match JSONB NULL;

COMMENT ON COLUMN alert_rules.file_match IS
    'File change rules: {"actions": [..], "folder"?, "extensions"?, "names"?, "trusted_publishers"?} (app.services.file_change_alerts).';

CREATE TABLE IF NOT EXISTS server_file_matches (
    id            BIGSERIAL PRIMARY KEY,
    server_id     UUID NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    rule_id       UUID NOT NULL REFERENCES alert_rules(id) ON DELETE CASCADE,
    event_uid     VARCHAR(64) NOT NULL,
    event_time    TIMESTAMPTZ NOT NULL,
    received_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    action        VARCHAR(32) NOT NULL,
    path          TEXT NOT NULL,
    old_path      TEXT NOT NULL DEFAULT '',
    kind          VARCHAR(16) NOT NULL DEFAULT 'file',
    sha256        VARCHAR(64) NOT NULL DEFAULT '',
    signature     VARCHAR(32) NOT NULL DEFAULT '',
    publisher     VARCHAR(256) NOT NULL DEFAULT '',
    transient     BOOLEAN NOT NULL DEFAULT FALSE,
    extra_count   INTEGER NOT NULL DEFAULT 0,
    processed_at  TIMESTAMPTZ NULL,
    outcome       VARCHAR(16) NULL
        CONSTRAINT server_file_matches_outcome_check
        CHECK (outcome IS NULL OR outcome IN ('alerted', 'silenced', 'not_judged', 'stale')),
    alert_id      UUID NULL,
    CONSTRAINT server_file_matches_unique UNIQUE (rule_id, server_id, event_uid)
);

CREATE INDEX IF NOT EXISTS idx_server_file_matches_pending
    ON server_file_matches (rule_id, received_at) WHERE processed_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_server_file_matches_received
    ON server_file_matches (received_at);

COMMENT ON TABLE server_file_matches IS
    'File integrity changes that matched a host_file_change rule, until the evaluator turns them into event alerts (kept 7 days).';

DO $$
DECLARE old_check TEXT;
BEGIN
    SELECT pg_get_expr(conbin, conrelid) INTO old_check FROM pg_constraint
     WHERE conrelid = 'alert_rules'::regclass AND conname = 'alert_rules_metric_check';
    IF old_check IS NOT NULL AND position('host_file_change' IN old_check) = 0 THEN
        ALTER TABLE alert_rules DROP CONSTRAINT IF EXISTS alert_rules_metric_check;
        EXECUTE 'ALTER TABLE alert_rules ADD CONSTRAINT alert_rules_metric_check CHECK (('
             || old_check || ') OR metric IN (''host_file_change''))';
    END IF;
END $$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zenplus') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON server_file_matches TO zenplus;
        GRANT USAGE, SELECT ON SEQUENCE server_file_matches_id_seq TO zenplus;
    END IF;
END $$;

COMMIT;
