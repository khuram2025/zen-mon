-- Additive. A standalone deployment never registers a pair.
CREATE TABLE IF NOT EXISTS ha_controllers (
    node text PRIMARY KEY CHECK (node ~ '^[a-z][a-z0-9-]{0,47}$'),
    slot smallint UNIQUE NOT NULL CHECK (slot IN (1,2)),
    draining boolean NOT NULL DEFAULT false,
    seen timestamptz,
    version text NOT NULL DEFAULT '',
    diagnostics jsonb NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS ha_sites (
    site_id uuid PRIMARY KEY REFERENCES sites(id) ON DELETE CASCADE,
    preferred text NOT NULL REFERENCES ha_controllers(node),
    first_sensor uuid UNIQUE NOT NULL REFERENCES sensors(id),
    second_sensor uuid UNIQUE NOT NULL REFERENCES sensors(id),
    revision bigint NOT NULL DEFAULT 1,
    return_until timestamptz,
    created timestamptz NOT NULL DEFAULT now(),
    CHECK(first_sensor <> second_sensor)
);
CREATE TABLE IF NOT EXISTS ha_events (
    id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT clock_timestamp(),
    site_id uuid, role text, node text NOT NULL, event text NOT NULL, epoch bigint
);
CREATE INDEX IF NOT EXISTS ha_events_at ON ha_events(at DESC);
