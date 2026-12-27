-- Site membership stays with the existing authorized sensor registration.
CREATE TABLE IF NOT EXISTS collector_policy (
 site_id uuid PRIMARY KEY REFERENCES sites(id) ON DELETE CASCADE,
 policy jsonb NOT NULL,
 revision bigint NOT NULL DEFAULT 1,
 changed_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS collector_leases (
 site_id uuid NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
 role text NOT NULL,
 sensor_id uuid NOT NULL REFERENCES sensors(id) ON DELETE CASCADE,
 until_at timestamptz NOT NULL,
 epoch bigint NOT NULL DEFAULT 1,
 PRIMARY KEY (site_id, role)
);
CREATE TABLE IF NOT EXISTS collector_health (
 sensor_id uuid NOT NULL REFERENCES sensors(id) ON DELETE CASCADE,
 role text NOT NULL,
 reported_at timestamptz NOT NULL DEFAULT now(),
 stats jsonb NOT NULL,
 PRIMARY KEY (sensor_id,role)
);
CREATE TABLE IF NOT EXISTS collector_receipts (
 sensor_id uuid NOT NULL REFERENCES sensors(id) ON DELETE CASCADE,
 batch_id uuid NOT NULL,
 digest text NOT NULL,
 received_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(sensor_id,batch_id)
);
CREATE INDEX IF NOT EXISTS collector_receipt_time ON collector_receipts(received_at);
