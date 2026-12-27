CREATE TABLE IF NOT EXISTS zenplus.collector_batches (
    site_id UUID,
    sensor_id UUID,
    role LowCardinality(String),
    batch_id UUID,
    observed_at DateTime64(3,'UTC'),
    received_at DateTime64(3,'UTC') DEFAULT now64(3),
    sample_count UInt32,
    records String CODEC(ZSTD(3))
) ENGINE = ReplacingMergeTree(received_at)
PARTITION BY toYYYYMMDD(observed_at)
ORDER BY (site_id,role,sensor_id,batch_id)
TTL toDateTime(observed_at) + INTERVAL 14 DAY DELETE;
