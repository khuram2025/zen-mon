-- Migration 226: the process execution record (NemesIIS response plan,
-- Phase 2, part 1; Windows agent 1.17.0, capability process_exec_v1).
--
-- One row per process start (Security 4688, Sysmon 1) and, when the policy
-- asks for them, exit (4689, Sysmon 5). Off by default: rows arrive only from
-- policies that turn the record on. command_line holds what the agent sent:
-- a shape (option names only) or an administrator-enabled masked line
-- (secrets and unknown values redacted on the agent); never raw text.
-- Retention: 14 days by default, changed on System status (category
-- "Process executions"). Replay-safe.

CREATE TABLE IF NOT EXISTS zenplus.host_process_executions
(
    server_id UUID,
    agent_id UUID,
    event_time DateTime64(3, 'UTC'),
    received_at DateTime64(3, 'UTC'),
    event_uid String,
    source LowCardinality(String),
    action LowCardinality(String),
    record_id UInt64,
    pid UInt32,
    parent_pid UInt32,
    process_guid String,
    parent_process_guid String,
    image String,
    image_name String,
    parent_image String,
    command_line String,
    command_line_mode LowCardinality(String),
    user String,
    user_sid String,
    logon_id String,
    elevation LowCardinality(String),
    integrity LowCardinality(String),
    sha256 String,
    hash_status LowCardinality(String),
    hash_source LowCardinality(String),
    signature LowCardinality(String),
    exit_status String,
    INDEX idx_sha256 sha256 TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX idx_image_name image_name TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(received_at)
PARTITION BY toYYYYMMDD(event_time)
ORDER BY (server_id, event_time, event_uid)
TTL toDateTime(event_time) + toIntervalDay(14)
SETTINGS non_replicated_deduplication_window = 10000;
