-- Migration 233: transient file changes (NemesIIS response plan, Phase 4;
-- docs/file-integrity.md).
--
-- A path created and deleted before the agent could compare it is reported
-- as a created + deleted pair with transient = 1 (kind 'unknown', no hash),
-- because the folder's change notifications said it was added. Rows before
-- this migration read 0. Replay-safe.

ALTER TABLE zenplus.host_file_events ADD COLUMN IF NOT EXISTS transient UInt8 DEFAULT 0;
