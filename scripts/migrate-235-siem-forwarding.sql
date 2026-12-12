-- Migration 235: SIEM forwarding (NemesIIS response plan, Phase 4;
-- docs/siem-forwarding.md, app.services.siem_forwarding).
--
-- Outbound only: alerts and chosen event streams are sent to syslog or a
-- Splunk HTTP Event Collector. Nothing is ingested from the SIEM. Off by
-- default: no destination exists until an administrator adds one, and a new
-- destination is disabled.
--
-- siem_destinations: at most a few (the API caps them). A Splunk token is
--   stored encrypted (token_enc, app.core.crypto) and never returned. The
--   delivery state (last success/error, failures, back-off, counters) lives
--   on the row; last_error is scrubbed of addresses and secrets.
-- siem_outbox: the durable, bounded queue, one row per record and
--   destination. The sender drops the oldest rows beyond the per-destination
--   bound or age and counts them in siem_destinations.dropped_count.
-- siem_alert_events: which alert events were already queued (an alert
--   trigger, repeat or end is forwarded once, however often it is
--   dispatched); kept 7 days.
--
-- Idempotent: every statement is guarded.

BEGIN;

CREATE TABLE IF NOT EXISTS siem_destinations (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    position         INTEGER NOT NULL DEFAULT 0,
    name             VARCHAR(64) NOT NULL,
    kind             VARCHAR(16) NOT NULL
                     CONSTRAINT siem_destinations_kind_check CHECK (kind IN ('syslog', 'splunk_hec')),
    enabled          BOOLEAN NOT NULL DEFAULT FALSE,
    streams          TEXT[] NOT NULL DEFAULT '{}',
    host             VARCHAR(253) NULL,
    port             INTEGER NULL
                     CONSTRAINT siem_destinations_port_check CHECK (port IS NULL OR port BETWEEN 1 AND 65535),
    transport        VARCHAR(8) NULL
                     CONSTRAINT siem_destinations_transport_check
                     CHECK (transport IS NULL OR transport IN ('udp', 'tcp', 'tls')),
    facility         SMALLINT NOT NULL DEFAULT 16
                     CONSTRAINT siem_destinations_facility_check CHECK (facility BETWEEN 16 AND 23),
    url              VARCHAR(512) NULL,
    hec_index        VARCHAR(80) NULL,
    token_enc        BYTEA NULL,
    ca_pem           TEXT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_success_at  TIMESTAMPTZ NULL,
    last_error       VARCHAR(300) NULL,
    last_error_at    TIMESTAMPTZ NULL,
    failures         INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  TIMESTAMPTZ NULL,
    sent_count       BIGINT NOT NULL DEFAULT 0,
    dropped_count    BIGINT NOT NULL DEFAULT 0
);

COMMENT ON TABLE siem_destinations IS
    'SIEM forwarding destinations (syslog or Splunk HEC), off by default; token_enc is encrypted and never returned (docs/siem-forwarding.md).';

CREATE TABLE IF NOT EXISTS siem_outbox (
    id              BIGSERIAL PRIMARY KEY,
    destination_id  UUID NOT NULL REFERENCES siem_destinations(id) ON DELETE CASCADE,
    stream          VARCHAR(32) NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    record          JSONB NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_siem_outbox_destination ON siem_outbox (destination_id, id);
CREATE INDEX IF NOT EXISTS idx_siem_outbox_created ON siem_outbox (created_at);

COMMENT ON TABLE siem_outbox IS
    'Records waiting for a SIEM destination; bounded per destination by count and age, drops counted (docs/siem-forwarding.md).';

CREATE TABLE IF NOT EXISTS siem_alert_events (
    alert_id    VARCHAR(64) NOT NULL,
    event       VARCHAR(64) NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (alert_id, event)
);

CREATE INDEX IF NOT EXISTS idx_siem_alert_events_created ON siem_alert_events (created_at);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zenplus') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON siem_destinations, siem_outbox, siem_alert_events TO zenplus;
        GRANT USAGE, SELECT ON SEQUENCE siem_outbox_id_seq TO zenplus;
    END IF;
END $$;

COMMIT;
