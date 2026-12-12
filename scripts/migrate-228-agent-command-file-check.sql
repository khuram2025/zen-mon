-- Migration 228: allow the file_check agent command (NemesIIS response plan,
-- Phase 2 part 2; Windows agent 1.17.0, capability file_check_v1;
-- docs/file-check.md).
--
-- Constraint-only and idempotent, like 092 and 125, so the migration runner
-- can replay it to heal definition drift. It replaces 125 as the canonical
-- definition in scripts/run-migrations.py.

BEGIN;

ALTER TABLE agent_commands
    DROP CONSTRAINT IF EXISTS agent_commands_command_check;

ALTER TABLE agent_commands
    ADD CONSTRAINT agent_commands_command_check
    CHECK (command IN (
        'status',
        'collect_now',
        'refresh_config',
        'upload_diagnostics',
        'rotate_certificate',
        'restart_agent',
        'upgrade_agent',
        'start_network_capture',
        'stop_network_capture',
        'apm_instrument',
        'apm_uninstrument',
        'apm_restart_target',
        'apm_set_config',
        'set_monitoring_profile',
        'file_check'
    ));

COMMIT;
