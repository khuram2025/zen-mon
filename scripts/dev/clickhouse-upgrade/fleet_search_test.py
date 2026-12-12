#!/usr/bin/env python3
"""Fleet search's ClickHouse queries (fleet_search.ch_sql / present_sql) on real ClickHouse.

CI only (needs Docker). Regression for the Windows validator's Phase 3 finding:
`toString(server_id) AS server_id` let the alias replace the UUID column in
WHERE, so every positive control returned no rows. On the fleet's oldest image
and the 25.3 step this seeds process executions and event details for two
servers and requires each indicator to be found on exactly the server asked
for (one hit, the server's id returned), a lookalike to be not found, and the
Sysmon/connection-audit presence check to see the server.

  python scripts/dev/clickhouse-upgrade/fleet_search_test.py
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "server"))

from app.services import fleet_search as fs  # noqa: E402
from app.services import process_executions as px  # noqa: E402

CH_MIGRATIONS = ("migrate-170-server-event-details-clickhouse.sql",
                 "migrate-221-event-details-clock-skew-clickhouse.sql",
                 "migrate-226-process-executions-clickhouse.sql")

FOUND = [
    ("executions", "file", "sample.exe"), ("executions", "file", r"C:\Lab\sample.exe"),
    ("executions", "file", r"C:\Lab\*.exe"), ("executions", "file", "sam?le.*"),
    ("executions", "sha256", "a" * 64), ("executions", "process", "parent.exe"),
    ("executions", "account", "S-1-5-18"),
    ("events", "event_id", "42"), ("events", "event_text", "unrelated"),
    ("network_events", "ip", "192.0.2.15"), ("network_events", "domain", "example.invalid"),
    ("network_events", "url", "https://www.example.invalid/"),
]
NOT_FOUND = [
    ("executions", "file", "other.exe"), ("executions", "sha256", "b" * 64),
    ("events", "event_id", "43"), ("network_events", "ip", "192.0.2.16"),
    # Command-line text is never searched: 4688 carries the marker and must not match.
    ("events", "event_text", "LABMARKER"),
]


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


harness = load("harness", Path(__file__).with_name("run.py"))


def apply_migrations(client) -> None:
    for name in CH_MIGRATIONS:
        sql = (ROOT / "scripts" / name).read_text()
        sql = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
        for stmt in (s.strip() for s in sql.split(";")):
            if stmt:
                client.command(stmt)


def seed(client, now) -> tuple[str, str]:
    agent, asked, other = (str(uuid.uuid4()) for _ in range(3))
    for k, image in ((asked, r"C:\Lab\sample.exe"), (other, r"C:\Other\different.exe")):
        px.insert(client, agent, k, [dict(
            event_uid=("a" if k == asked else "c") * 64, source="security_4688", action="start", pid=700,
            parent_pid=5, event_time=now.isoformat().replace("+00:00", "Z"), image=image,
            parent_image=r"C:\Lab\parent.exe" if k == asked else r"C:\Other\p.exe",
            user_sid="S-1-5-18" if k == asked else "S-1-5-20", command_line_mode="absent",
            sha256=("a" if k == asked else "d") * 64, hash_status="ok")])
    cols = ["server_id", "agent_id", "timestamp", "received_at", "event_uid", "log_name", "event_id",
            "message", "fields", "provider"]
    rows = []
    for i, log, msg, data in [(3, fs.SYSMON, "test", {"DestinationIp": "192.0.2.15"}),
                              (22, fs.SYSMON, "test", {"QueryName": "www.example.invalid"}),
                              (42, "System", "lab unrelated", {}),
                              (4688, "Security", "lab LABMARKER", {})]:
        rows.append([uuid.UUID(asked), uuid.UUID(agent), now, now, f"{asked}-{i}", log, i, msg,
                     json.dumps(data), "lab"])
    rows.append([uuid.UUID(other), uuid.UUID(agent), now, now, f"{other}-1", "System", 1, "other", "{}", "lab"])
    client.insert("host_event_details", rows, column_names=cols)
    return asked, other


def check(client, asked: str, other: str, now) -> None:
    base = {"ids": [asked, other], "since": (now - timedelta(minutes=5)).replace(tzinfo=None)}
    for kind in ("ip", "domain"):
        seen = client.query(fs.present_sql(kind), parameters=base).result_rows
        assert [r[0] for r in seen] == [asked], (kind, seen)
    for source, kind, value in FOUND + NOT_FOUND:
        q = fs._ch_query(source, {"type": kind, "value": value})
        assert q, (source, kind, value)
        table, cond, params = q
        rows = client.query(fs.ch_sql(table, cond), parameters={**base, **params}).result_rows
        if (source, kind, value) in FOUND:
            assert len(rows) == 1 and rows[0][0] == asked and rows[0][1] == 1, (source, kind, value, rows)
        else:
            assert rows == [], (source, kind, value, rows)


def scenario(image: str, label: str) -> None:
    import clickhouse_connect
    work = Path(tempfile.mkdtemp(prefix="ch-fleet-search-"))
    data, backups, config = work / "data", work / "backups", work / "config"
    for d in (data, backups, config):
        d.mkdir()
        d.chmod(0o777)
    for name in ("zenplus_logging.xml", "zenplus_profile.xml"):
        shutil.copy(ROOT / "docker" / "clickhouse" / name, config / name)
    try:
        harness.start(image, data, backups, config)
        harness.query((ROOT / "scripts" / "init-clickhouse.sql").read_text())
        client = clickhouse_connect.get_client(host="127.0.0.1", port=8123, username="default",
                                               password=harness.PASSWORD, database="zenplus")
        apply_migrations(client)
        version = client.query("SELECT version()").result_rows[0][0]
        now = datetime.now(timezone.utc).replace(microsecond=0)
        asked, other = seed(client, now)
        check(client, asked, other, now)
        client.close()
        print(f"OK {label}: {version}: {len(FOUND)} found on the asked server only, "
              f"{len(NOT_FOUND)} not found, presence checks see the server", flush=True)
    finally:
        harness.stop()
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    path = json.loads((ROOT / "scripts" / "clickhouse-upgrade-path.json").read_text())
    image = path["image"]
    step = next(s for s in path["steps"] if s["series"] == "25.3")
    scenario(f"{image}:{path['from']['tag']}", path["from"]["series"])
    scenario(f"{image}@{step['digest']}", step["series"])
    print("PASSED: fleet search queries on " + ", ".join([path["from"]["series"], step["series"]]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
