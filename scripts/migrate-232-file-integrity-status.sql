-- Migration 232: file integrity status per agent (NemesIIS response plan,
-- Phase 4; docs/file-integrity.md).
--
-- agents.file_integrity_status / file_integrity_status_at: the
-- "file_integrity" block agents 1.19.0+ send with their file integrity
-- batches (each watched folder's state: ok, baselining, limit, refused,
-- error; files watched; changes waiting to be compared), stored as the
-- appliance validated it (bounded). The agent sends it with every change and
-- at least every 5 minutes while file integrity is on. NULL = never reported.
--
-- Idempotent: every statement is guarded.

BEGIN;

ALTER TABLE agents ADD COLUMN IF NOT EXISTS file_integrity_status JSONB NULL;
ALTER TABLE agents ADD COLUMN IF NOT EXISTS file_integrity_status_at TIMESTAMPTZ NULL;

COMMENT ON COLUMN agents.file_integrity_status IS
    'File integrity folder status as last reported by the agent (validated, bounded); NULL = never reported';

COMMIT;
