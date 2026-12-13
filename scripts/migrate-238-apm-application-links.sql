-- Extend the existing (name, environment) service identity. Never infer
-- ownership from a matching display name, guessed process or browser key.
ALTER TABLE apm_services ADD COLUMN IF NOT EXISTS rum_application_id varchar(128);
CREATE UNIQUE INDEX IF NOT EXISTS apm_one_browser_owner
    ON apm_services(env_id, rum_application_id) WHERE rum_application_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS apm_application_checks (
    service_id uuid NOT NULL REFERENCES apm_services(id) ON DELETE CASCADE,
    check_id uuid NOT NULL REFERENCES service_checks(id) ON DELETE CASCADE,
    PRIMARY KEY (service_id, check_id)
);
CREATE TABLE IF NOT EXISTS apm_application_servers (
    service_id uuid NOT NULL REFERENCES apm_services(id) ON DELETE CASCADE,
    server_id uuid NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    PRIMARY KEY (service_id, server_id)
);
CREATE TABLE IF NOT EXISTS apm_runtime_mappings (
    agent_id uuid NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    server_id uuid NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
    process_key varchar(128) NOT NULL,
    service_id uuid NOT NULL REFERENCES apm_services(id) ON DELETE CASCADE,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (agent_id, server_id, process_key)
);
CREATE INDEX IF NOT EXISTS apm_runtime_mappings_service ON apm_runtime_mappings(service_id);
