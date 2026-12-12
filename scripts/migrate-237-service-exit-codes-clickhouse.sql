-- Preserve signed history and the complete unsigned Windows DWORD range.
-- Existing rows and deduplication settings stay on the same MergeTree.
ALTER TABLE zenplus.host_service_state
    MODIFY COLUMN exit_code Int64,
    MODIFY COLUMN pid Int64;
