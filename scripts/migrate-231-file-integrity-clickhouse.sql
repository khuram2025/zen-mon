-- Migration 231: file integrity changes (NemesIIS response plan, Phase 4;
-- Windows agent 1.19.0, capability file_integrity_v1; docs/file-integrity.md).
--
-- One row per change the agent found in a watched folder: created, modified
-- (old and new SHA-256), renamed (old path), deleted, permissions changed
-- (owner and DACL; old and new owner SID). Programs carry their embedded
-- signature state and publisher. Never file content. Off by default: rows
-- arrive only from policies that turn file integrity on. Retention: 14 days
-- by default, changed on System status (category "File changes").
-- Replay-safe.

CREATE TABLE IF NOT EXISTS zenplus.host_file_events
(
    server_id UUID,
    agent_id UUID,
    event_time DateTime64(3, 'UTC'),
    received_at DateTime64(3, 'UTC'),
    event_uid String,
    action LowCardinality(String),
    kind LowCardinality(String),
    root String,
    path String,
    old_path String,
    file_name String,
    sha256 String,
    old_sha256 String,
    size UInt64,
    old_size UInt64,
    hash_state LowCardinality(String),
    modified_at Nullable(DateTime64(3, 'UTC')),
    owner String,
    old_owner String,
    signature LowCardinality(String),
    publisher String,
    INDEX idx_sha256 sha256 TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX idx_file_name file_name TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(received_at)
PARTITION BY toYYYYMMDD(event_time)
ORDER BY (server_id, event_time, event_uid)
TTL toDateTime(event_time) + toIntervalDay(14)
SETTINGS non_replicated_deduplication_window = 10000;
