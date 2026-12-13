-- NULL marks a legacy timestamp derived from poll time. Keep that history
-- intact until a verified entry span supplies the first exact timestamp.
ALTER TABLE apm_services ADD COLUMN IF NOT EXISTS registry_refreshed_at timestamptz;
