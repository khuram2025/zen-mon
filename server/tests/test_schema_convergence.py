"""Tests for the schema-convergence machinery.

The bug these guard against: an appliance took a v1.6.0 stamp while its
ClickHouse ``zenplus.snmp_metrics`` table did not exist, because the previous
sync baselined a hardcoded list of legacy migrations — recording them as
applied without running them — whenever the ledger was empty. SNMP polling
succeeded and every write failed with "Table ... does not exist".
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sys.path.insert(0, str(SCRIPTS_DIR))
migration_order = _load("migration_order", "migration_order.py")
ch_migrate = _load("ch_migrate", "ch_migrate.py")


# ─── Ordering ─────────────────────────────────────────────────────────────────


def test_lockfile_line_order_beats_filename_sort(tmp_path):
    """Duplicate sequence numbers make filename sort meaningless."""
    for name in ("migrate-030-b.sql", "migrate-030-a.sql", "migrate-002-x.sql"):
        (tmp_path / name).write_text("SELECT 1;")
    (tmp_path / "migrations.lock").write_text(
        "aaa  migrate-030-b.sql\n"
        "bbb  migrate-002-x.sql\n"
        "ccc  migrate-030-a.sql\n"
    )

    ordered = [p.name for p in migration_order.ordered_migrations(tmp_path)]

    assert ordered == ["migrate-030-b.sql", "migrate-002-x.sql", "migrate-030-a.sql"]


def test_unlocked_migrations_sort_after_locked_ones(tmp_path):
    for name in ("migrate-001-a.sql", "migrate-999-wip.sql"):
        (tmp_path / name).write_text("SELECT 1;")
    (tmp_path / "migrations.lock").write_text("aaa  migrate-001-a.sql\n")

    ordered = [p.name for p in migration_order.ordered_migrations(tmp_path)]

    assert ordered == ["migrate-001-a.sql", "migrate-999-wip.sql"]


def test_engine_split_is_by_filename(tmp_path):
    for name in ("migrate-001-a.sql", "migrate-002-b-clickhouse.sql"):
        (tmp_path / name).write_text("SELECT 1;")

    pg = migration_order.ordered_migrations(tmp_path, engine="postgres")
    ch = migration_order.ordered_migrations(tmp_path, engine="clickhouse")

    assert [p.name for p in pg] == ["migrate-001-a.sql"]
    assert [p.name for p in ch] == ["migrate-002-b-clickhouse.sql"]


def test_write_lock_appends_without_reordering(tmp_path):
    lock = tmp_path / "migrations.lock"
    migration_order.write_lock(lock, [("migrate-030-b.sql", "aaa"), ("migrate-002-x.sql", "bbb")])

    entries = migration_order.load_lock(lock)

    assert entries == [("migrate-030-b.sql", "aaa"), ("migrate-002-x.sql", "bbb")]


# ─── Static analysis ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "sql, safe",
    [
        ("CREATE TABLE IF NOT EXISTS zenplus.t (a Int) ENGINE = Log;", True),
        ("CREATE TABLE zenplus.t (a Int) ENGINE = Log;", False),
        ("CREATE MATERIALIZED VIEW zenplus.mv TO zenplus.t AS SELECT 1;", False),
        ("CREATE MATERIALIZED VIEW IF NOT EXISTS zenplus.mv TO zenplus.t AS SELECT 1;", True),
        ("CREATE TABLE IF NOT EXISTS zenplus.t (a Int);\nINSERT INTO zenplus.t SELECT 1;", False),
        ("ALTER TABLE devices ADD COLUMN IF NOT EXISTS x TEXT;", True),
        ("ALTER TABLE devices ADD COLUMN x TEXT;", False),
        ("-- INSERT INTO nope\nCREATE TABLE IF NOT EXISTS zenplus.t (a Int);", True),
    ],
)
def test_replay_safety_detection(sql, safe):
    assert migration_order.is_replay_safe(sql) is safe


def test_created_objects_covers_tables_and_materialized_views():
    sql = (
        "CREATE TABLE IF NOT EXISTS zenplus.snmp_metrics (a Int);\n"
        "CREATE MATERIALIZED VIEW IF NOT EXISTS zenplus.snmp_metrics_5m_mv TO x AS SELECT 1;\n"
    )
    assert migration_order.created_objects(sql) == [
        "zenplus.snmp_metrics",
        "zenplus.snmp_metrics_5m_mv",
    ]


def test_added_columns_covers_every_clause_in_one_alter():
    sql = (
        "ALTER TABLE agents "
        "ADD COLUMN IF NOT EXISTS first_col TEXT, "
        "ADD COLUMN IF NOT EXISTS second_col INTEGER, "
        "ADD COLUMN third_col BOOLEAN;"
    )

    assert migration_order.added_columns(sql) == {
        "agents.first_col",
        "agents.second_col",
        "agents.third_col",
    }


def test_added_columns_normalizes_quoted_schema_and_table_names():
    sql = 'ALTER TABLE "zenplus"."agents" ADD COLUMN "new_field" TEXT;'

    assert migration_order.added_columns(sql) == {"agents.new_field"}


def test_agent_migrations_expose_every_added_column_to_the_schema_gate():
    expected = {
        "migrate-087-agent-registration-conflicts.sql": {
            "agents.pending_conflict_secret_hash",
            "agents.registration_conflict_revision",
            "agents.registration_conflict_at",
            "agents.registration_conflict_ip",
            "agents.registration_conflict_attempts",
            "agents.registration_conflict_install_id",
            "agents.registration_conflict_hostname",
            "agents.registration_conflict_version",
        },
        "migrate-089-agent-hardware-process-inventory.sql": {
            "servers.cpu_model",
            "servers.cpu_physical_cores",
            "servers.physical_disks",
            "server_process_inventory.state",
            "server_process_inventory.running",
            "server_process_inventory.watchlisted",
        },
    }

    for name, columns in expected.items():
        sql = (SCRIPTS_DIR / name).read_text(encoding="utf-8")
        assert migration_order.added_columns(sql) == columns


def test_every_shipped_clickhouse_migration_is_verifiable_or_replayable():
    """The invariant the ClickHouse sync depends on.

    For each shipped migration the sync must be able to either prove it ran (it
    creates objects it can probe for) or safely re-run it (guarded DDL, no
    backfill). A migration that is neither can drift undetected, which is
    exactly how snmp_metrics went missing while the ledger claimed otherwise.
    """
    unverifiable = []
    for path in migration_order.ordered_migrations(SCRIPTS_DIR, engine="clickhouse"):
        sql = path.read_text()
        if not migration_order.created_objects(sql) and not migration_order.is_replay_safe(sql):
            unverifiable.append(path.name)
    assert not unverifiable, unverifiable


# ─── ClickHouse convergence ───────────────────────────────────────────────────


class FakeClickHouse:
    """Minimal ClickHouse stand-in that tracks schema effects and its ledger."""

    def __init__(
        self,
        objects: set[str] | None = None,
        ledger: dict | None = None,
        *,
        columns: set[str] | None = None,
        settings: dict[tuple[str, str], str] | None = None,
        apply_columns: bool = True,
        apply_settings: bool = True,
    ):
        self.objects = {o.lower() for o in (objects or set())}
        self.ledger = dict(ledger or {})
        self.columns = {column.lower() for column in (columns or set())}
        self.settings = {
            (table.lower(), setting.lower()): str(value)
            for (table, setting), value in (settings or {}).items()
        }
        self.apply_columns = apply_columns
        self.apply_settings = apply_settings
        self.executed: list[str] = []
        self.records: list[str] = []

    def __call__(self, sql: str, timeout: int = 300) -> str:
        stripped = sql.strip()
        if stripped.upper().startswith("SELECT NAME FROM SYSTEM.TABLES"):
            return "\n".join(sorted(o.split(".", 1)[1] for o in self.objects)) + "\n"
        if stripped.upper().startswith("SELECT TABLE, NAME FROM SYSTEM.COLUMNS"):
            return "".join(
                f"{column.split('.', 1)[0]}\t{column.split('.', 1)[1]}\n"
                for column in sorted(self.columns)
            )
        if "CREATE_TABLE_QUERY FROM SYSTEM.TABLES" in stripped.upper():
            tables = {
                obj.split(".", 1)[1]
                for obj in self.objects
                if obj.startswith("zenplus.")
            }
            tables |= {table for table, _ in self.settings}
            rows = []
            for table in sorted(tables):
                table_settings = [
                    f"{setting} = {value}"
                    for (candidate, setting), value in sorted(self.settings.items())
                    if candidate == table
                ]
                create = f"CREATE TABLE zenplus.{table} (x UInt8) ENGINE = MergeTree ORDER BY tuple()"
                if table_settings:
                    create += " SETTINGS " + ", ".join(table_settings)
                rows.append(json.dumps({"name": table, "create_table_query": create}))
            return "\n".join(rows) + ("\n" if rows else "")
        if "FROM zenplus.schema_migrations" in stripped:
            return "".join(f"{k}\t{v}\n" for k, v in sorted(self.ledger.items()))
        if stripped.upper().startswith("INSERT INTO ZENPLUS.SCHEMA_MIGRATIONS"):
            name = stripped.split("VALUES ('", 1)[1].split("'", 1)[0]
            self.ledger[name] = "recorded"
            self.records.append(name)
            return ""
        if "CREATE DATABASE" in stripped or "schema_migrations" in stripped:
            return ""
        # A real migration body.
        self.executed.append(stripped)
        for obj in migration_order.created_objects(stripped):
            self.objects.add(obj.lower())
        if self.apply_columns:
            for column in migration_order.added_columns(stripped):
                self.columns.add(column.lower())
        if self.apply_settings:
            for match in re.finditer(
                r"ALTER\s+TABLE\s+(?:zenplus\.)?([A-Za-z0-9_]+)\s+"
                r"MODIFY\s+SETTING\s+([A-Za-z0-9_]+)\s*=\s*([^;\s]+)",
                stripped,
                re.IGNORECASE,
            ):
                self.settings[(match.group(1).lower(), match.group(2).lower())] = match.group(3)
        return ""


SNMP_SQL = (
    "CREATE TABLE IF NOT EXISTS zenplus.snmp_metrics (a Int) ENGINE = Log;\n"
    "CREATE TABLE IF NOT EXISTS zenplus.snmp_if_metrics (a Int) ENGINE = Log;\n"
)
ROLLUP_SQL = (
    "CREATE TABLE IF NOT EXISTS zenplus.ping_metrics_5m (a Int) ENGINE = Log;\n"
    "CREATE MATERIALIZED VIEW zenplus.ping_metrics_5m_mv TO zenplus.ping_metrics_5m AS SELECT 1;\n"
    "INSERT INTO zenplus.ping_metrics_5m SELECT 1;\n"
)
PROCESS_COLUMNS_SQL = (
    "ALTER TABLE zenplus.host_process_metrics "
    "ADD COLUMN IF NOT EXISTS cmdline String DEFAULT '';\n"
    "ALTER TABLE zenplus.host_process_metrics "
    "ADD COLUMN IF NOT EXISTS state LowCardinality(String) DEFAULT 'running';\n"
)
DEDUP_MIGRATION = "migrate-094-host-metric-insert-dedup-clickhouse.sql"
DEDUP_SQL = (SCRIPTS_DIR / DEDUP_MIGRATION).read_text(encoding="utf-8")
DEDUP_TABLES = tuple(
    str(table)
    for table in ch_migrate.TABLE_SETTING_INVARIANTS[DEDUP_MIGRATION]["tables"]
)
DEDUP_SETTING = str(ch_migrate.TABLE_SETTING_INVARIANTS[DEDUP_MIGRATION]["setting"])


def _scripts(tmp_path, files: dict[str, str]) -> Path:
    for name, sql in files.items():
        (tmp_path / name).write_text(sql)
    return tmp_path


def test_heals_a_migration_the_ledger_falsely_claims_was_applied(tmp_path):
    """The exact field failure: ledger says applied, snmp_metrics is missing."""
    scripts = _scripts(tmp_path, {"migrate-004-snmp-clickhouse.sql": SNMP_SQL})
    ch = FakeClickHouse(objects=set(), ledger={"migrate-004-snmp-clickhouse.sql": "stale"})

    summary = ch_migrate.sync(scripts, query=ch)

    assert summary["healed"] == ["migrate-004-snmp-clickhouse.sql"]
    assert "zenplus.snmp_metrics" in ch.objects
    assert "zenplus.snmp_if_metrics" in ch.objects


def test_applies_a_migration_that_was_never_delivered(tmp_path):
    scripts = _scripts(tmp_path, {"migrate-004-snmp-clickhouse.sql": SNMP_SQL})
    ch = FakeClickHouse()

    summary = ch_migrate.sync(scripts, query=ch)

    assert summary["applied"] == ["migrate-004-snmp-clickhouse.sql"]
    assert ch.ledger["migrate-004-snmp-clickhouse.sql"] == "recorded"


def test_baselines_only_when_the_objects_really_exist(tmp_path):
    """A pre-ledger appliance that genuinely ran the migration is recorded, not re-run."""
    scripts = _scripts(tmp_path, {"migrate-004-snmp-clickhouse.sql": SNMP_SQL})
    ch = FakeClickHouse(objects={"zenplus.snmp_metrics", "zenplus.snmp_if_metrics"})

    summary = ch_migrate.sync(scripts, query=ch)

    assert summary["baselined"] == ["migrate-004-snmp-clickhouse.sql"]
    assert ch.executed == []


def test_up_to_date_appliance_does_nothing(tmp_path):
    scripts = _scripts(tmp_path, {"migrate-004-snmp-clickhouse.sql": SNMP_SQL})
    ch = FakeClickHouse(
        objects={"zenplus.snmp_metrics", "zenplus.snmp_if_metrics"},
        ledger={"migrate-004-snmp-clickhouse.sql": "ok"},
    )

    summary = ch_migrate.sync(scripts, query=ch)

    assert ch.executed == []
    assert not any(summary[k] for k in ("applied", "healed", "baselined", "failed"))


def test_recorded_column_only_migration_heals_a_missing_column(tmp_path):
    name = "migrate-090-agent-process-enrichment-clickhouse.sql"
    scripts = _scripts(tmp_path, {name: PROCESS_COLUMNS_SQL})
    ch = FakeClickHouse(
        objects={"zenplus.host_process_metrics"},
        columns={"host_process_metrics.cmdline"},
        ledger={name: "recorded"},
    )

    summary = ch_migrate.sync(scripts, query=ch)

    assert summary["healed"] == [name]
    assert "host_process_metrics.state" in ch.columns


def test_recorded_column_only_migration_skips_when_all_columns_exist(tmp_path):
    name = "migrate-090-agent-process-enrichment-clickhouse.sql"
    scripts = _scripts(tmp_path, {name: PROCESS_COLUMNS_SQL})
    ch = FakeClickHouse(
        objects={"zenplus.host_process_metrics"},
        columns={"host_process_metrics.cmdline", "host_process_metrics.state"},
        ledger={name: "recorded"},
    )

    summary = ch_migrate.sync(scripts, query=ch)

    assert ch.executed == []
    assert not any(summary[key] for key in summary)


def test_column_postcondition_failure_is_not_recorded(tmp_path):
    name = "migrate-090-agent-process-enrichment-clickhouse.sql"
    scripts = _scripts(tmp_path, {name: PROCESS_COLUMNS_SQL})
    ch = FakeClickHouse(apply_columns=False)

    summary = ch_migrate.sync(scripts, query=ch)

    assert summary["failed"][0]["filename"] == name
    assert "column:host_process_metrics.cmdline" in summary["failed"][0]["error"]
    assert name not in ch.ledger
    assert ch.records == []


def test_recorded_table_setting_migration_heals_drift(tmp_path):
    scripts = _scripts(tmp_path, {DEDUP_MIGRATION: DEDUP_SQL})
    objects = {f"zenplus.{table}" for table in DEDUP_TABLES}
    settings = {
        (table, DEDUP_SETTING): "10000"
        for table in DEDUP_TABLES[1:]
    }
    ch = FakeClickHouse(
        objects=objects,
        ledger={DEDUP_MIGRATION: "recorded"},
        settings=settings,
    )

    summary = ch_migrate.sync(scripts, query=ch)

    assert summary["healed"] == [DEDUP_MIGRATION]
    assert all(ch.settings[(table, DEDUP_SETTING)] == "10000" for table in DEDUP_TABLES)


def test_up_to_date_table_setting_migration_is_skipped(tmp_path):
    scripts = _scripts(tmp_path, {DEDUP_MIGRATION: DEDUP_SQL})
    ch = FakeClickHouse(
        objects={f"zenplus.{table}" for table in DEDUP_TABLES},
        ledger={DEDUP_MIGRATION: "recorded"},
        settings={(table, DEDUP_SETTING): "10000" for table in DEDUP_TABLES},
    )

    summary = ch_migrate.sync(scripts, query=ch)

    assert ch.executed == []
    assert not any(summary[key] for key in summary)


def test_table_setting_value_requires_an_exact_match(tmp_path):
    scripts = _scripts(tmp_path, {DEDUP_MIGRATION: DEDUP_SQL})
    settings = {(table, DEDUP_SETTING): "10000" for table in DEDUP_TABLES}
    settings[(DEDUP_TABLES[0], DEDUP_SETTING)] = "100000"
    ch = FakeClickHouse(
        objects={f"zenplus.{table}" for table in DEDUP_TABLES},
        ledger={DEDUP_MIGRATION: "recorded"},
        settings=settings,
    )

    summary = ch_migrate.sync(scripts, query=ch, dry_run=True)

    assert summary["pending"] == [DEDUP_MIGRATION]


def test_table_setting_drift_is_pending_in_a_read_only_check(tmp_path):
    scripts = _scripts(tmp_path, {DEDUP_MIGRATION: DEDUP_SQL})
    ch = FakeClickHouse(
        objects={f"zenplus.{table}" for table in DEDUP_TABLES},
        ledger={DEDUP_MIGRATION: "recorded"},
    )

    summary = ch_migrate.sync(scripts, query=ch, dry_run=True)

    assert summary["pending"] == [DEDUP_MIGRATION]
    assert ch.executed == []
    assert ch.records == []


def test_table_setting_postcondition_failure_is_not_recorded(tmp_path):
    scripts = _scripts(tmp_path, {DEDUP_MIGRATION: DEDUP_SQL})
    ch = FakeClickHouse(
        objects={f"zenplus.{table}" for table in DEDUP_TABLES},
        apply_settings=False,
    )

    summary = ch_migrate.sync(scripts, query=ch)

    assert summary["failed"][0]["filename"] == DEDUP_MIGRATION
    assert "postcondition failed" in summary["failed"][0]["error"]
    assert DEDUP_MIGRATION not in ch.ledger
    assert ch.records == []


def test_non_replay_safe_migration_runs_on_a_clean_database(tmp_path):
    scripts = _scripts(tmp_path, {"migrate-012-ping-rollups-clickhouse.sql": ROLLUP_SQL})
    ch = FakeClickHouse()

    summary = ch_migrate.sync(scripts, query=ch)

    assert summary["applied"] == ["migrate-012-ping-rollups-clickhouse.sql"]


def test_partially_applied_backfill_is_reported_not_replayed(tmp_path):
    """Replaying a blind INSERT would duplicate rows — flag it for a human."""
    scripts = _scripts(tmp_path, {"migrate-012-ping-rollups-clickhouse.sql": ROLLUP_SQL})
    ch = FakeClickHouse(objects={"zenplus.ping_metrics_5m"})

    summary = ch_migrate.sync(scripts, query=ch)

    assert ch.executed == []
    assert len(summary["unresolved"]) == 1
    assert summary["unresolved"][0]["missing"] == ["zenplus.ping_metrics_5m_mv"]


def test_a_failing_migration_is_reported_and_left_unrecorded(tmp_path):
    scripts = _scripts(tmp_path, {"migrate-004-snmp-clickhouse.sql": SNMP_SQL})

    class Failing(FakeClickHouse):
        def __call__(self, sql, timeout=300):
            if "CREATE TABLE IF NOT EXISTS zenplus.snmp_metrics" in sql:
                raise ch_migrate.ClickHouseError("boom")
            return super().__call__(sql, timeout)

    ch = Failing()
    summary = ch_migrate.sync(scripts, query=ch)

    assert summary["failed"][0]["filename"] == "migrate-004-snmp-clickhouse.sql"
    assert "migrate-004-snmp-clickhouse.sql" not in ch.ledger


def test_dry_run_changes_nothing(tmp_path):
    scripts = _scripts(tmp_path, {"migrate-004-snmp-clickhouse.sql": SNMP_SQL})
    ch = FakeClickHouse()

    summary = ch_migrate.sync(scripts, query=ch, dry_run=True)

    assert summary["pending"] == ["migrate-004-snmp-clickhouse.sql"]
    assert ch.executed == []
    assert ch.ledger == {}


def test_migrations_apply_in_release_order(tmp_path):
    scripts = _scripts(tmp_path, {
        "migrate-030-b-clickhouse.sql": "CREATE TABLE IF NOT EXISTS zenplus.b (a Int);",
        "migrate-030-a-clickhouse.sql": "CREATE TABLE IF NOT EXISTS zenplus.a (a Int);",
    })
    (scripts / "migrations.lock").write_text(
        "x  migrate-030-b-clickhouse.sql\ny  migrate-030-a-clickhouse.sql\n"
    )
    ch = FakeClickHouse()

    summary = ch_migrate.sync(scripts, query=ch)

    assert summary["applied"] == ["migrate-030-b-clickhouse.sql", "migrate-030-a-clickhouse.sql"]


# ─── The gate's verdict ───────────────────────────────────────────────────────

sync_schema = _load("sync_schema", "sync-schema.py")


def test_clean_reports_produce_an_ok_verdict():
    status = sync_schema.summarize(
        {"applied": ["migrate-063-x.sql"], "skipped": [], "pending": [], "drift": [], "failed": []},
        {"applied": [], "baselined": [], "healed": [], "pending": [], "failed": [], "unresolved": []},
    )

    assert status["ok"] is True
    assert status["problems"] == []


def test_healing_alone_is_not_drift():
    """A migration the sync repaired is resolved, not a reason to roll back."""
    status = sync_schema.summarize(
        {"applied": [], "skipped": [], "pending": [], "drift": [], "failed": []},
        {"applied": [], "baselined": [], "healed": ["migrate-004-snmp-clickhouse.sql"],
         "pending": [], "failed": [], "unresolved": []},
    )

    assert status["ok"] is True


@pytest.mark.parametrize(
    "pg, ch",
    [
        ({"pending": ["migrate-063-x.sql"]}, {}),
        ({"drift": ["migrate-004-snmp.sql"]}, {}),
        ({"invariant_drift": ["constraint:agent_commands_command_check"]}, {}),
        ({"failed": [{"filename": "migrate-063-x.sql", "error": "syntax"}]}, {}),
        ({"error": "runner did not start"}, {}),
        ({}, {"pending": ["migrate-058-apm-synthetics-clickhouse.sql"]}),
        ({}, {"failed": [{"filename": "x-clickhouse.sql", "error": "boom"}]}),
        ({}, {"unresolved": [{"filename": "y-clickhouse.sql", "reason": "partial", "missing": ["zenplus.t"]}]}),
        ({}, {"error": "ClickHouse unreachable"}),
    ],
)
def test_any_unresolved_state_fails_the_gate(pg, ch):
    status = sync_schema.summarize(pg, ch)

    assert status["ok"] is False
    assert status["problems"]


def test_unreachable_database_is_never_reported_as_healthy():
    """"Cannot tell" must not read as "up to date" — that conflation is what
    let an appliance take a version stamp it could not support."""
    status = sync_schema.summarize({}, {"error": "ClickHouse unreachable: timeout"})

    assert status["ok"] is False
    assert any("unreachable" in p.lower() for p in status["problems"])


def test_postgres_report_is_read_from_the_json_marker(monkeypatch, tmp_path):
    payload = {"applied": ["migrate-063-x.sql"], "skipped": [], "pending": [],
               "drift": [], "failed": []}

    class Result:
        returncode = 0
        stdout = (
            "apply   migrate-063-x.sql\n"
            + sync_schema.JSON_MARKER + __import__("json").dumps(payload) + "\n"
        )
        stderr = ""

    monkeypatch.setattr(sync_schema.subprocess, "run", lambda *a, **k: Result())

    assert sync_schema.run_postgres(tmp_path, check_only=False) == payload


def test_a_runner_that_cannot_start_is_an_error_not_a_clean_run(monkeypatch, tmp_path):
    def boom(*args, **kwargs):
        raise OSError("sudo: command not found")

    monkeypatch.setattr(sync_schema.subprocess, "run", boom)
    report = sync_schema.run_postgres(tmp_path, check_only=False)

    assert "error" in report
    assert sync_schema.summarize(report, {})["ok"] is False


def test_dry_run_does_not_create_the_ledger_table(tmp_path):
    """--check must be read-only, including when the ledger does not exist yet."""
    scripts = _scripts(tmp_path, {"migrate-004-snmp-clickhouse.sql": SNMP_SQL})
    writes: list[str] = []

    def query(sql, timeout=300):
        stripped = sql.strip()
        if stripped.upper().startswith("SELECT NAME FROM SYSTEM.TABLES"):
            return ""
        if stripped.upper().startswith("SELECT TABLE, NAME FROM SYSTEM.COLUMNS"):
            return ""
        if "FROM zenplus.schema_migrations" in stripped:
            raise ch_migrate.ClickHouseError("Table zenplus.schema_migrations does not exist")
        writes.append(stripped)
        return ""

    summary = ch_migrate.sync(scripts, query=query, dry_run=True)

    assert writes == []
    assert summary["pending"] == ["migrate-004-snmp-clickhouse.sql"]


# ─── String literals must not break statement analysis ───────────────────────
#
# Regression for a shipped failure: migrate-063 seeds templates with INSERT …
# ON CONFLICT, but its JSON payload contained "only; empty". _INSERT_RE ends a
# statement at the first ';', so the ON CONFLICT fell outside the captured body,
# the INSERT read as unguarded, and the migration was refused as unverifiable —
# failing the update at step 9/24 on every appliance and rolling it back.

_SEED_WITH_SEMICOLON_IN_LITERAL = """
INSERT INTO device_profiles (name, oid_groups, builtin)
VALUES (
  'Juniper JunOS',
  $oidg$ [{"key":"srx_flow","description":"flow-mode SRX only; empty on EX/MX"}] $oidg$::jsonb,
  TRUE
)
ON CONFLICT (name, version) DO UPDATE SET oid_groups = EXCLUDED.oid_groups;
"""

_SEED_UNGUARDED = """
INSERT INTO device_profiles (name) VALUES ('no guard here; really');
"""

_DO_BLOCK_GUARDED = """
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'x_fkey') THEN
        ALTER TABLE devices ADD CONSTRAINT x_fkey FOREIGN KEY (p) REFERENCES q(id);
    END IF;
END $$;
"""

_DO_BLOCK_UNGUARDED = """
DO $$
BEGIN
    ALTER TABLE devices ADD COLUMN surprise TEXT;
END $$;
"""


def test_semicolon_inside_literal_does_not_hide_on_conflict():
    """A guarded seed stays guarded even when its payload contains a semicolon."""
    assert migration_order.writes_rows(_SEED_WITH_SEMICOLON_IN_LITERAL) is False
    assert migration_order.is_replay_safe(_SEED_WITH_SEMICOLON_IN_LITERAL) is True


def test_unguarded_insert_still_detected():
    """The guard must not be so lenient that a bare INSERT slips through."""
    assert migration_order.writes_rows(_SEED_UNGUARDED) is True
    assert migration_order.is_replay_safe(_SEED_UNGUARDED) is False


def test_do_block_ddl_replay_safety():
    """DDL inside a DO block is judged on the block's own IF NOT EXISTS probe."""
    assert migration_order.is_replay_safe(_DO_BLOCK_GUARDED) is True
    assert migration_order.is_replay_safe(_DO_BLOCK_UNGUARDED) is False


_TEMP_TABLE_STAGING = """
CREATE TEMP TABLE _stub_migration (stub text, pack text) ON COMMIT DROP;
INSERT INTO _stub_migration (stub, pack) VALUES ('old', 'new');
UPDATE devices d SET profile_id = m.pack FROM _stub_migration m WHERE d.name = m.stub;
"""

_TEMP_TABLE_PLUS_REAL_SEED = """
CREATE TEMPORARY TABLE _scratch (a int);
INSERT INTO _scratch VALUES (1);
INSERT INTO device_profiles (name) VALUES ('seeded');
"""


def test_writing_to_a_temp_table_is_not_writing_rows():
    """migrate-064 staged its transform in two ON COMMIT DROP temp tables.

    Reading those as persistent seed writes made a fully idempotent migration
    look unverifiable, so the runner refused to run it and the schema gate
    failed the update on every appliance that had not already applied it.
    """
    assert migration_order.temp_tables(_TEMP_TABLE_STAGING) == {"_stub_migration"}
    assert migration_order.writes_rows(_TEMP_TABLE_STAGING) is False


def test_a_real_seed_alongside_a_temp_table_still_counts():
    """The exemption is per-target, not per-file."""
    assert migration_order.writes_rows(_TEMP_TABLE_PLUS_REAL_SEED) is True


def test_an_insert_into_an_undeclared_table_is_never_exempt():
    """Only tables this migration declares TEMP are scratch space."""
    assert migration_order.writes_rows("INSERT INTO _scratch VALUES (1);") is True


def test_every_shipped_postgres_migration_can_be_classified():
    """An appliance that skipped releases must be able to catch up in one pass.

    run-migrations.py refuses to run a migration that inserts rows and creates
    nothing to probe, and the gate turns that refusal into a failed update and a
    rollback. Any migration in that state strands every appliance that has not
    already applied it — with no way to ever converge.
    """
    unclassifiable = []
    for path in migration_order.ordered_migrations(SCRIPTS_DIR, engine="postgres"):
        sql = path.read_text()
        if migration_order.writes_rows(sql) and not migration_order.created_objects(sql):
            unclassifiable.append(path.name)

    assert unclassifiable == []


def test_analyzable_neutralises_literals_but_keeps_structure():
    out = migration_order.analyzable(_SEED_WITH_SEMICOLON_IN_LITERAL)
    assert "only; empty" not in out
    assert "ON CONFLICT" in out
    assert "INSERT INTO device_profiles" in out


def test_shipped_template_seeds_are_runnable():
    """The two real template migrations must be verifiable by the runner."""
    scripts = Path("/opt/zenplus/scripts")
    for name in ("migrate-062-monitoring-templates.sql",
                 "migrate-063-templates-juniper-aruba.sql"):
        path = scripts / name
        if not path.exists():
            pytest.skip(f"{name} not present")
        sql = path.read_text()
        assert migration_order.writes_rows(sql) is False, f"{name} reads as unguarded"
        assert migration_order.is_replay_safe(sql) is True, f"{name} reads as unsafe to replay"


def test_manual_map_webhook_runtime_columns_have_a_locked_migration():
    """The alert fan-out query must not outrun its PostgreSQL schema again."""
    import hashlib

    scripts = Path(__file__).resolve().parents[2] / "scripts"
    migration = scripts / "migrate-093-manual-map-webhooks.sql"
    sql = migration.read_text(encoding="utf-8")

    assert "ADD COLUMN IF NOT EXISTS webhook_enabled" in sql
    assert "ADD COLUMN IF NOT EXISTS webhook_url" in sql
    assert migration_order.added_columns(sql) == {
        "manual_maps.webhook_enabled",
        "manual_maps.webhook_url",
    }

    digest = hashlib.sha256(migration.read_bytes()).hexdigest()
    lock = (scripts / "migrations.lock").read_text(encoding="utf-8")
    assert f"{digest}  {migration.name}" in lock.splitlines()


def test_host_metric_retry_deduplication_has_a_locked_clickhouse_migration():
    """Every host table retried by one batch must retain deduplication tokens."""
    import hashlib

    scripts = Path(__file__).resolve().parents[2] / "scripts"
    migration = scripts / "migrate-094-host-metric-insert-dedup-clickhouse.sql"
    sql = migration.read_text(encoding="utf-8")
    tables = {
        "host_cpu_metrics", "host_memory_metrics", "host_filesystem_metrics",
        "host_disk_io_metrics", "host_network_metrics", "host_process_metrics",
        "host_service_state", "host_event_log_summary", "agent_health_metrics",
    }
    for table in tables:
        assert f"ALTER TABLE zenplus.{table}" in sql
    assert sql.count("non_replicated_deduplication_window = 10000") == len(tables)

    digest = hashlib.sha256(migration.read_bytes()).hexdigest()
    lock = (scripts / "migrations.lock").read_text(encoding="utf-8")
    assert f"{digest}  {migration.name}" in lock.splitlines()


# ─── View columns: service_metrics_5m_mv (migrate-216) ────────────────────────

VIEW_MIGRATION = "migrate-216-service-metrics-5m-mv-columns-clickhouse.sql"
VIEW_SQL = (SCRIPTS_DIR / VIEW_MIGRATION).read_text(encoding="utf-8")
ROLLUP_COLUMNS = (
    "service_check_id", "device_id", "timestamp", "check_type", "avg_response_ms",
    "min_response_ms", "max_response_ms", "uptime_pct", "sample_count",
)
TARGET = {f"service_metrics_5m.{c}" for c in ROLLUP_COLUMNS}
CANONICAL_VIEW = {f"service_metrics_5m_mv.{c}" for c in ROLLUP_COLUMNS}
# The April–August 2026 bootstrap aliased the bucket `ts`.
LEGACY_VIEW = {c.replace(".timestamp", ".ts") for c in CANONICAL_VIEW}
VIEW_OBJECTS = {"zenplus.service_metrics_5m", "zenplus.service_metrics_5m_mv",
                "zenplus.service_metrics"}


class ViewClickHouse(FakeClickHouse):
    """Models the view's columns being replaced by CREATE, and the backfill."""

    def __init__(self, view_columns, *, fix_view=True, backfill_error=None, **kwargs):
        super().__init__(objects=set(VIEW_OBJECTS), columns=TARGET | set(view_columns), **kwargs)
        self.fix_view = fix_view
        self.backfill_error = backfill_error
        self.rollup_rows = 10
        self.backfills = 0

    def __call__(self, sql: str, timeout: int = 300) -> str:
        stripped = sql.strip()
        if stripped.startswith("SELECT count() FROM zenplus.service_metrics_5m"):
            return f"{self.rollup_rows}\n"
        if stripped.startswith("INSERT INTO zenplus.service_metrics_5m"):
            if self.backfill_error:
                raise ch_migrate.ClickHouseError(self.backfill_error)
            assert "NOT IN" in stripped and "toStartOfFiveMinutes(now())" in stripped
            self.backfills += 1
            self.rollup_rows += 7
            return ""
        out = super().__call__(sql, timeout)
        if "CREATE MATERIALIZED VIEW" in stripped and self.fix_view:
            self.columns = {c for c in self.columns if not c.startswith("service_metrics_5m_mv.")}
            self.columns |= CANONICAL_VIEW
        return out


def test_view_migration_is_replay_safe_and_probes_the_view():
    assert migration_order.is_replay_safe(VIEW_SQL)
    assert migration_order.created_objects(VIEW_SQL) == ["zenplus.service_metrics_5m_mv"]
    assert VIEW_MIGRATION in ch_migrate.VIEW_COLUMN_INVARIANTS
    assert VIEW_MIGRATION in ch_migrate.POST_APPLY_REPAIRS


def test_legacy_ts_view_is_recreated_and_rollups_backfilled(tmp_path):
    """The oly/DJSPR field state: the view exists but writes `ts`."""
    scripts = _scripts(tmp_path, {VIEW_MIGRATION: VIEW_SQL})
    ch = ViewClickHouse(LEGACY_VIEW)

    summary = ch_migrate.sync(scripts, query=ch)

    assert summary["applied"] == [VIEW_MIGRATION]
    assert ch.records == [VIEW_MIGRATION]
    assert "service_metrics_5m_mv.ts" not in ch.columns
    assert summary["repairs"] == [{"filename": VIEW_MIGRATION, "status": "done", "rows_added": 7}]
    assert ch.backfills == 1

    again = ch_migrate.sync(scripts, query=ch)
    assert not any(again[k] for k in again), again
    assert ch.backfills == 1


def test_canonical_view_is_baselined_without_running_or_backfilling(tmp_path):
    scripts = _scripts(tmp_path, {VIEW_MIGRATION: VIEW_SQL})
    ch = ViewClickHouse(CANONICAL_VIEW)

    summary = ch_migrate.sync(scripts, query=ch)

    assert summary["baselined"] == [VIEW_MIGRATION]
    assert ch.executed == [] and ch.backfills == 0 and summary["repairs"] == []


def test_legacy_view_is_pending_in_a_read_only_check(tmp_path):
    scripts = _scripts(tmp_path, {VIEW_MIGRATION: VIEW_SQL})
    ch = ViewClickHouse(LEGACY_VIEW)

    summary = ch_migrate.sync(scripts, query=ch, dry_run=True)

    assert summary["pending"] == [VIEW_MIGRATION]
    assert ch.executed == [] and ch.backfills == 0 and ch.records == []


def test_a_view_still_writing_a_foreign_column_is_not_recorded(tmp_path):
    scripts = _scripts(tmp_path, {VIEW_MIGRATION: VIEW_SQL})
    ch = ViewClickHouse(LEGACY_VIEW, fix_view=False)

    summary = ch_migrate.sync(scripts, query=ch)

    assert summary["failed"][0]["filename"] == VIEW_MIGRATION
    assert "service_metrics_5m_mv.ts" in summary["failed"][0]["error"]
    assert ch.records == [] and ch.backfills == 0


def test_a_failed_backfill_is_a_warning_not_a_failed_update(tmp_path):
    scripts = _scripts(tmp_path, {VIEW_MIGRATION: VIEW_SQL})
    ch = ViewClickHouse(LEGACY_VIEW, backfill_error="TIMEOUT_EXCEEDED")

    summary = ch_migrate.sync(scripts, query=ch)

    assert summary["applied"] == [VIEW_MIGRATION] and summary["failed"] == []
    assert summary["repairs"][0]["status"] == "failed"
    status = sync_schema.summarize({}, summary)
    assert status["ok"] is True
    assert status["warnings"] and "data repair failed" in status["warnings"][0]


def test_view_column_drift_ignores_an_absent_view():
    assert ch_migrate.view_column_drift(VIEW_MIGRATION, TARGET) == []
    assert ch_migrate.view_column_drift("migrate-001-other-clickhouse.sql", LEGACY_VIEW) == []
