-- Split names by owning module. Keep network IDs used by interface alert selectors.
BEGIN;
ALTER TABLE tags ADD COLUMN IF NOT EXISTS module text NOT NULL DEFAULT 'network'
    CHECK (module IN ('network','servers','services','apm','access'));
DROP INDEX IF EXISTS uq_tags_name_ci;
CREATE UNIQUE INDEX IF NOT EXISTS uq_tags_module_name_ci ON tags(module, lower(name));
CREATE TEMP TABLE tag_usage_before_split ON COMMIT DROP AS
SELECT DISTINCT 'network' AS module, lower(btrim(el)) AS folded FROM devices t, jsonb_array_elements_text(t.tags) el WHERE btrim(el) <> ''
UNION
SELECT DISTINCT 'network' AS module, lower(btrim(el)) AS folded FROM device_interfaces t, jsonb_array_elements_text(t.tags) el WHERE btrim(el) <> ''
UNION
SELECT DISTINCT 'network' AS module, lower(btrim(el)) AS folded FROM netpath_probes t, unnest(t.tags) el WHERE btrim(el) <> ''
UNION
SELECT DISTINCT 'servers' AS module, lower(btrim(el)) AS folded FROM servers t, jsonb_array_elements_text(t.tags) el WHERE btrim(el) <> ''
UNION
SELECT DISTINCT 'services' AS module, lower(btrim(el)) AS folded FROM service_checks t, unnest(t.tags) el WHERE btrim(el) <> ''
UNION
SELECT DISTINCT 'services' AS module, lower(btrim(el)) AS folded FROM service_check_templates t, unnest(t.tags) el WHERE btrim(el) <> ''
UNION
SELECT DISTINCT 'apm' AS module, lower(btrim(el)) AS folded FROM apm_services t, jsonb_array_elements_text(t.tags) el WHERE btrim(el) <> '';
-- A name used exclusively outside Network moves with its existing identity.
UPDATE tags t SET module = (SELECT min(u.module) FROM tag_usage_before_split u WHERE u.folded=lower(t.name))
WHERE t.module='network' AND EXISTS (SELECT 1 FROM tag_usage_before_split u WHERE u.folded=lower(t.name))
AND NOT EXISTS (SELECT 1 FROM tag_usage_before_split u WHERE u.folded=lower(t.name) AND u.module='network')
AND NOT EXISTS (SELECT 1 FROM alert_rules r WHERE (r.interface_scope->'tag_ids') ? t.id::text)
AND NOT EXISTS (SELECT 1 FROM tags other WHERE other.id<>t.id AND lower(other.name)=lower(t.name));
INSERT INTO tags(module,name,color,description)
SELECT DISTINCT ON (u.module,u.folded) u.module,t.name,t.color,t.description
FROM tag_usage_before_split u JOIN tags t ON lower(t.name)=u.folded
ORDER BY u.module,u.folded,t.created_at,t.id
ON CONFLICT DO NOTHING;
COMMIT;
