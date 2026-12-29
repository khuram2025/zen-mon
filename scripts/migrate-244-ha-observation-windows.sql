-- Telemetry only. An expired grant never authorizes a new collection.
CREATE TABLE IF NOT EXISTS ha_observation_windows (
    site_id uuid NOT NULL REFERENCES ha_sites(site_id) ON DELETE CASCADE,
    sensor_id uuid NOT NULL REFERENCES sensors(id) ON DELETE CASCADE,
    role text NOT NULL CHECK (role IN ('interfaces','discovery','syslog','netflow','traps','sflow')),
    epoch bigint NOT NULL CHECK (epoch > 0),
    revision bigint NOT NULL,
    started bigint NOT NULL,
    deadline bigint NOT NULL CHECK(deadline >= started),
    PRIMARY KEY (site_id,sensor_id,role,epoch,revision)
);
CREATE INDEX IF NOT EXISTS ha_window_end ON ha_observation_windows(deadline);
