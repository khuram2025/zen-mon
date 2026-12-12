-- Migration 229: on-demand file checks (NemesIIS response plan, Phase 2
-- part 2; docs/file-check.md).
--
-- * file_checks: one row per request: up to 10 exact local Windows paths
--   asked of up to 500 servers (chosen by server, tag or group) by an
--   administrator (audit-logged), optional SHA-1/MD5 for matching the
--   indicator hashes given (match_hashes). Never file content.
-- * file_check_targets: one row per request and server. state: pending until
--   the agent answers, then answered (files: one normalised result per path:
--   found / not_found / could_not_check), could_not_check (the agent ran the
--   command and failed), or unavailable (no agent, not Windows, agent older
--   than 1.17.0, offline, expired). A server that did not answer is never
--   "not found".
-- The agent's answer is stored only here (agent_command_results keeps a
-- marker, agent_commands keeps the paths only while the command is open).
-- Kept by the "process_executions" retention days (14 by default), purged by
-- the file check sweeper together with their agent_commands rows.
--
-- Idempotent: every statement is guarded.

BEGIN;

CREATE TABLE IF NOT EXISTS file_checks (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    requested_by     UUID NULL REFERENCES users(id) ON DELETE SET NULL,
    requested_name   VARCHAR(255) NULL,
    paths            JSONB NOT NULL,
    hash_algorithms  JSONB NOT NULL DEFAULT '[]'::jsonb,
    match_hashes     JSONB NOT NULL DEFAULT '[]'::jsonb,
    selection        JSONB NOT NULL DEFAULT '{}'::jsonb,
    reason           VARCHAR(500) NULL,
    server_count     INTEGER NOT NULL DEFAULT 0,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at       TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_file_checks_created ON file_checks (created_at DESC);

CREATE TABLE IF NOT EXISTS file_check_targets (
    check_id        UUID NOT NULL REFERENCES file_checks(id) ON DELETE CASCADE,
    server_id       UUID NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    agent_id        UUID NULL REFERENCES agents(id) ON DELETE SET NULL,
    command_id      UUID NULL REFERENCES agent_commands(id) ON DELETE SET NULL,
    state           VARCHAR(16) NOT NULL DEFAULT 'pending'
                    CHECK (state IN ('pending', 'answered', 'could_not_check', 'unavailable')),
    reason          VARCHAR(300) NULL,
    files           JSONB NOT NULL DEFAULT '[]'::jsonb,
    completed_at    TIMESTAMPTZ NULL,
    PRIMARY KEY (check_id, server_id)
);
CREATE INDEX IF NOT EXISTS idx_file_check_targets_command ON file_check_targets (command_id);
CREATE INDEX IF NOT EXISTS idx_agent_commands_file_check ON agent_commands (created_at) WHERE command = 'file_check';

COMMIT;
