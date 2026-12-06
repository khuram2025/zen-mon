-- Optional inventory selectors. Existing interface rules keep their scope.
ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS interface_scope jsonb;
