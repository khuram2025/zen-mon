-- Discovered switchport mode per port (docs/interface-alert-targets.md).
-- Written by the Device Tracker collection (poller/internal/store/postgres_udt.go):
-- trunk = carries tagged VLANs, access = one VLAN untagged; NULL = unknown.
-- Interface alert rules may select ports by it (alert_rules.interface_scope.port_mode).
ALTER TABLE udt_port_state ADD COLUMN IF NOT EXISTS port_mode varchar(10);
ALTER TABLE udt_port_state ADD COLUMN IF NOT EXISTS port_mode_source varchar(16);
ALTER TABLE udt_port_state ADD COLUMN IF NOT EXISTS port_mode_at timestamptz;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'udt_port_state_port_mode_check') THEN
        ALTER TABLE udt_port_state ADD CONSTRAINT udt_port_state_port_mode_check
            CHECK (port_mode IS NULL OR port_mode IN ('trunk', 'access'));
    END IF;
END $$;
