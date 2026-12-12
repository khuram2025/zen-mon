-- Migration 230: patch and scheduled-task inventory, required-update
-- baseline rules, registry/wildcard file checks and fleet search
-- (NemesIIS response plan, Phase 3; Windows agent 1.18.0,
-- capabilities patch_inventory_v1 and file_check_v2).
--
-- * server_installed_updates: the installed Windows updates of each server
--   (KB, title, description, install date, installed by), replaced by each
--   inventory that carries the list.
-- * server_update_status: per server, whether the list was complete, the
--   restart indicators (pending_restart NULL = could not be read), the Windows
--   Update client's last successful search and installation, and when the
--   list and the scheduled tasks were reported. A server with no row has never
--   reported them (agent older than 1.18.0 or not Windows): unknown, never
--   "missing".
-- * server_scheduled_tasks: the scheduled tasks (path, enabled, state,
--   author, run-as, hidden, executables of exec actions; never arguments).
-- * software_baseline_rules.rule_type adds 'required_kb' (package_match: one
--   or more KB numbers, any of which satisfies the rule).
-- * file_checks.registry / file_check_targets.registry: registry items asked
--   and answered (never value data).
-- * fleet_searches / fleet_search_results: searches of indicators across the
--   servers in the caller's scope, per server, indicator and source found /
--   not_found / unavailable (with the reason). Kept by the
--   "process_executions" retention days (14 by default), purged by the file
--   check sweeper.
--
-- Idempotent: every statement is guarded.

BEGIN;

CREATE TABLE IF NOT EXISTS server_installed_updates (
    server_id     UUID NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    kb            VARCHAR(64) NOT NULL,
    title         VARCHAR(256) NULL,
    description   VARCHAR(128) NULL,
    installed_on  DATE NULL,
    installed_by  VARCHAR(128) NULL,
    first_seen    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (server_id, kb)
);
CREATE INDEX IF NOT EXISTS idx_server_installed_updates_kb ON server_installed_updates (kb);

CREATE TABLE IF NOT EXISTS server_update_status (
    server_id             UUID PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
    updates_complete      BOOLEAN NULL,
    update_count          INTEGER NULL,
    pending_restart       BOOLEAN NULL,
    pending_reasons       JSONB NOT NULL DEFAULT '[]'::jsonb,
    last_search_success   TIMESTAMPTZ NULL,
    last_install_success  TIMESTAMPTZ NULL,
    updates_reported_at   TIMESTAMPTZ NULL,
    tasks_complete        BOOLEAN NULL,
    task_count            INTEGER NULL,
    tasks_reported_at     TIMESTAMPTZ NULL
);

CREATE TABLE IF NOT EXISTS server_scheduled_tasks (
    server_id   UUID NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    path        VARCHAR(512) NOT NULL,
    enabled     BOOLEAN NULL,
    state       VARCHAR(16) NULL,
    author      VARCHAR(256) NULL,
    run_as      VARCHAR(256) NULL,
    hidden      BOOLEAN NULL,
    images      JSONB NOT NULL DEFAULT '[]'::jsonb,
    last_run    TIMESTAMPTZ NULL,
    next_run    TIMESTAMPTZ NULL,
    first_seen  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (server_id, path)
);

ALTER TABLE software_baseline_rules DROP CONSTRAINT IF EXISTS sbr_rule_type_check;
ALTER TABLE software_baseline_rules ADD CONSTRAINT sbr_rule_type_check
    CHECK (rule_type IN ('required', 'prohibited', 'required_kb'));

ALTER TABLE file_checks ADD COLUMN IF NOT EXISTS registry JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE file_check_targets ADD COLUMN IF NOT EXISTS registry JSONB NULL;

CREATE TABLE IF NOT EXISTS fleet_searches (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    requested_by    UUID NULL REFERENCES users(id) ON DELETE SET NULL,
    requested_name  VARCHAR(255) NULL,
    name            VARCHAR(120) NULL,
    indicators      JSONB NOT NULL,
    selection       JSONB NOT NULL DEFAULT '{}'::jsonb,
    hours           INTEGER NOT NULL,
    reason          VARCHAR(500) NULL,
    server_count    INTEGER NOT NULL DEFAULT 0,
    file_check_id   UUID NULL REFERENCES file_checks(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_fleet_searches_created ON fleet_searches (created_at);

CREATE TABLE IF NOT EXISTS fleet_search_results (
    search_id   UUID NOT NULL REFERENCES fleet_searches(id) ON DELETE CASCADE,
    server_id   UUID NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    indicator   SMALLINT NOT NULL,
    source      VARCHAR(32) NOT NULL,
    state       VARCHAR(20) NOT NULL
        CONSTRAINT fleet_search_results_state_check CHECK (state IN ('found', 'not_found', 'unavailable')),
    reason      VARCHAR(200) NULL,
    hits        INTEGER NULL,
    first_seen  TIMESTAMPTZ NULL,
    last_seen   TIMESTAMPTZ NULL,
    sample      VARCHAR(512) NULL,
    PRIMARY KEY (search_id, server_id, indicator, source)
);

COMMIT;
