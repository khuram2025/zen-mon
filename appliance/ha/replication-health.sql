-- Run as the database administrator once in a fresh HA cell.
-- The application gets a boolean only, without access to query text or WAL data.
BEGIN;
CREATE SCHEMA IF NOT EXISTS zenplus_infra AUTHORIZATION postgres;
REVOKE ALL ON SCHEMA zenplus_infra FROM PUBLIC;
CREATE OR REPLACE FUNCTION zenplus_infra.synchronous_peer() RETURNS boolean
LANGUAGE sql SECURITY DEFINER STABLE SET search_path = pg_catalog
AS $$
    SELECT NOT pg_is_in_recovery() AND EXISTS (
        SELECT FROM pg_catalog.pg_stat_replication
        WHERE sync_state='sync' AND state='streaming' AND replay_lsn IS NOT NULL
        AND pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) < 1048576
    )
$$;
REVOKE ALL ON FUNCTION zenplus_infra.synchronous_peer() FROM PUBLIC;
GRANT USAGE ON SCHEMA zenplus_infra TO zenha;
GRANT EXECUTE ON FUNCTION zenplus_infra.synchronous_peer() TO zenha;
CREATE OR REPLACE FUNCTION zenplus_infra.strict_ready() RETURNS boolean
LANGUAGE sql SECURITY DEFINER STABLE SET search_path = pg_catalog
AS $$
    SELECT zenplus_infra.synchronous_peer()
       AND current_setting('synchronous_commit') = 'on'
       AND count(DISTINCT client_addr) = 2
    FROM pg_catalog.pg_stat_replication
    WHERE state='streaming' AND replay_lsn IS NOT NULL
      AND pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) < 1048576
$$;
REVOKE ALL ON FUNCTION zenplus_infra.strict_ready() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION zenplus_infra.strict_ready() TO zenha;
COMMIT;
