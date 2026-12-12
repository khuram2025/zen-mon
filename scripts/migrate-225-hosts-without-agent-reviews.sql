-- Migration 225: review decisions for "Hosts without an agent" (NemesIIS
-- response plan, Phase 1 part 4; docs/hosts-without-agent.md).
--
-- Servers > Collection Coverage > Hosts without an agent compares what other
-- sources already see (virtual machines from the virtualisation connectors,
-- server-like discovery results, Device Tracker server endpoints and domain
-- controllers, inventory servers and server devices) with the servers that
-- have an agent. Name matching is approximate, so the result is a review list:
-- nothing is created and no licence node is consumed.
--
-- agent_gap_reviews keeps an operator's decision that a listed host needs no
-- agent. `key` is the host's name key ('name:<short name>') or address key
-- ('ip:<address>'); a decision applies to every listed host that has that
-- name or address. Removing the row puts the host back on the list.
--
-- Idempotent: every statement is guarded.

BEGIN;

CREATE TABLE IF NOT EXISTS agent_gap_reviews (
    key         TEXT PRIMARY KEY,
    reason      TEXT NOT NULL,
    note        TEXT NULL,
    reviewed_by UUID NULL REFERENCES users(id) ON DELETE SET NULL,
    reviewed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT agent_gap_reviews_key_format
        CHECK (key ~ '^(name:[a-z0-9][a-z0-9_-]{0,62}|ip:[0-9a-f.:]{2,45})$'),
    CONSTRAINT agent_gap_reviews_reason
        CHECK (reason IN ('not_a_server', 'agent_not_possible', 'monitored_otherwise',
                          'decommissioned', 'other')),
    CONSTRAINT agent_gap_reviews_note_len CHECK (note IS NULL OR length(note) <= 500)
);

COMMENT ON TABLE agent_gap_reviews IS
    'Hosts without an agent that an operator reviewed as needing none (docs/hosts-without-agent.md).';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zenplus') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON agent_gap_reviews TO zenplus;
    END IF;
END $$;

COMMIT;
