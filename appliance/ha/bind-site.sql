-- psql -X -v first_node=... -v second_node=... -v preferred=... -v site=... -v first=... -v second=... -f bind-site.sql
-- Requires pre-enrolled site-specific workers. Never move a live registration.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '3s';
LOCK TABLE ha_controllers, ha_sites IN SHARE ROW EXCLUSIVE MODE;
CREATE TEMP TABLE pairing_input ON COMMIT DROP AS
  SELECT :'first_node'::text AS n1, :'second_node'::text AS n2, :'preferred'::text AS preferred,
         :'site'::uuid AS site_id, :'first'::uuid AS s1, :'second'::uuid AS s2;
DO $bind$
DECLARE
  p pairing_input%ROWTYPE;
  policy_data jsonb;
BEGIN
  SELECT * INTO STRICT p FROM pairing_input;
  IF p.n1=p.n2 OR p.preferred NOT IN (p.n1,p.n2) OR p.s1=p.s2 THEN
    RAISE EXCEPTION 'Expected two controllers, a matching preference and two workers';
  END IF;
  INSERT INTO ha_controllers(node,slot) VALUES(p.n1,1),(p.n2,2)
    ON CONFLICT DO NOTHING;
  IF (SELECT count(*) FROM ha_controllers
      WHERE (node=p.n1 AND slot=1) OR (node=p.n2 AND slot=2))<>2 THEN
    RAISE EXCEPTION 'Existing pair differs';
  END IF;
  SELECT policy INTO STRICT policy_data FROM collector_policy WHERE site_id=p.site_id FOR SHARE;
  PERFORM id FROM sensors WHERE site_id=p.site_id AND id IN (p.s1,p.s2)
     AND status<>'disabled' AND api_key_hash IS NOT NULL ORDER BY id FOR SHARE;
  IF (SELECT count(*) FROM sensors WHERE site_id=p.site_id AND id IN (p.s1,p.s2)
      AND status<>'disabled' AND api_key_hash IS NOT NULL)<>2 OR
      (policy_data->'members' @> jsonb_build_array(p.s1,p.s2)) IS NOT TRUE OR
      jsonb_array_length(policy_data->'members')<>2 THEN
    RAISE EXCEPTION 'Verify both enrolled workers and the site policy';
  END IF;
  IF EXISTS (SELECT 1 FROM ha_sites WHERE site_id=p.site_id AND preferred=p.preferred
             AND first_sensor=p.s1 AND second_sensor=p.s2) THEN
    RETURN;
  END IF;
  IF EXISTS (SELECT 1 FROM collector_leases WHERE site_id=p.site_id AND until_at>clock_timestamp()) THEN
    RAISE EXCEPTION 'Stop workers and let all grants expire before first binding';
  END IF;
  INSERT INTO ha_sites(site_id,preferred,first_sensor,second_sensor)
    VALUES(p.site_id,p.preferred,p.s1,p.s2);
  INSERT INTO ha_events(site_id,node,event) VALUES(p.site_id,p.preferred,'site_bound');
END
$bind$;
COMMIT;
