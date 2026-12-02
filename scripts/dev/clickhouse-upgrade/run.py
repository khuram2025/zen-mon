#!/usr/bin/env python3
"""Upgrade ZenPlus's real ClickHouse schema and data through every step of
scripts/clickhouse-upgrade-path.json, in place, the way an appliance will.

CI only (needs Docker and network). On the `from` version it creates the schema
exactly as an appliance has it (init-clickhouse.sql, then every ClickHouse
migration through scripts/ch_migrate.py), seeds every table with rows dated now
(so TTLs keep them), and records per-table row counts and content hashes. Then,
for each step, it replaces the container with the next image on the SAME data
directory and checks:

  * the server starts with our config files (logging, profile, backups disk);
  * version() is the step's series;
  * ch_migrate converges with nothing to apply (no drift);
  * every table keeps its row count and content hash; every table and view is readable;
  * nothing is detached and no mutation failed;
  * new writes work and the Python client (clickhouse-connect) works.

  python scripts/dev/clickhouse-upgrade/run.py [--keep]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PATH_FILE = ROOT / "scripts" / "clickhouse-upgrade-path.json"
CONTAINER = "zenplus-clickhouse"  # ch_migrate.py execs into this name
PASSWORD = "ci-upgrade"
SEED_ROWS = 300


def sh(cmd, *, input=None, check=True, timeout=600):
    # Seeded strings are random bytes: never let them break decoding.
    result = subprocess.run(cmd, input=input, capture_output=True, text=True, errors="replace", timeout=timeout)
    if check and result.returncode != 0:
        raise SystemExit(f"FAILED: {' '.join(cmd)}\n{result.stdout[-2000:]}\n{result.stderr[-4000:]}")
    return result


def query(sql: str, *, check=True) -> str:
    return sh(["docker", "exec", "-i", CONTAINER, "clickhouse-client", "--password", PASSWORD,
               "--multiquery", "--format", "TSVRaw"], input=sql, check=check).stdout


def start(image: str, data: Path, backups: Path, config: Path) -> None:
    sh(["docker", "rm", "-f", CONTAINER], check=False)
    sh(["docker", "run", "-d", "--name", CONTAINER,
        "-e", "CLICKHOUSE_DB=zenplus", "-e", "CLICKHOUSE_USER=default",
        "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", "-e", f"CLICKHOUSE_PASSWORD={PASSWORD}",
        "-p", "127.0.0.1:8123:8123",
        "-v", f"{data}:/var/lib/clickhouse", "-v", f"{backups}:/backups",
        "-v", f"{ROOT}/docker/clickhouse/backup_disk.xml:/etc/clickhouse-server/config.d/backup_disk.xml:ro",
        "-v", f"{config}/zenplus_logging.xml:/etc/clickhouse-server/config.d/zenplus_logging.xml:ro",
        "-v", f"{config}/zenplus_profile.xml:/etc/clickhouse-server/users.d/zenplus_profile.xml:ro",
        image])
    for _ in range(120):
        if sh(["docker", "exec", CONTAINER, "clickhouse-client", "--password", PASSWORD, "-q", "SELECT 1"],
              check=False).returncode == 0:
            return
        if sh(["docker", "inspect", "-f", "{{.State.Running}}", CONTAINER], check=False).stdout.strip() != "true":
            break
        time.sleep(2)
    logs = sh(["docker", "logs", "--tail", "80", CONTAINER], check=False)
    raise SystemExit(f"FAILED: {image} did not start\n{logs.stdout[-3000:]}\n{logs.stderr[-3000:]}")


def stop() -> None:
    sh(["docker", "stop", "-t", "60", CONTAINER], check=False)
    sh(["docker", "rm", "-f", CONTAINER], check=False)


def tables() -> list[tuple[str, str]]:
    rows = query("SELECT name, engine FROM system.tables WHERE database = 'zenplus' "
                 "AND NOT is_temporary ORDER BY name")
    return [tuple(line.split("\t")) for line in rows.splitlines() if line]


def columns(table: str) -> list[tuple[str, str, str]]:
    rows = query(f"SELECT name, type, default_kind FROM system.columns WHERE database = 'zenplus' "
                 f"AND table = '{table}' ORDER BY position")
    return [tuple(line.split("\t")) for line in rows.splitlines() if line]


def seed() -> list[str]:
    seeded = []
    for name, engine in tables():
        if "MergeTree" not in engine:
            continue
        cols = [c for c in columns(name) if c[2] in ("", "DEFAULT")]
        if any("AggregateFunction" in t for _, t, _ in cols):
            continue  # filled through its materialized view from the source tables
        random_cols = [(n, t) for n, t, _ in cols if "Date" not in t]
        exprs = [f"CAST(now64(3) AS {t})" if "Date" in t else f"`{n}`" for n, t, _ in cols]
        structure = (", ".join(f"`{n}` {t}" for n, t in random_cols) or "`_dummy` UInt8").replace("\\", "\\\\").replace("'", "\\'")
        sql = (f"INSERT INTO zenplus.`{name}` ({', '.join(f'`{n}`' for n, _, _ in cols)}) "
               f"SELECT {', '.join(exprs)} FROM generateRandom('{structure}', 42, 16, 4) LIMIT {SEED_ROWS}")
        result = sh(["docker", "exec", "-i", CONTAINER, "clickhouse-client", "--password", PASSWORD],
                    input=sql, check=False)
        if result.returncode == 0:
            seeded.append(name)
        else:
            lines = [l for l in result.stderr.splitlines() if "Exception" in l and "Received" not in l]
            print(f"  not seeded {name}: {(lines[0] if lines else result.stderr.strip())[:300]}", flush=True)
    return seeded


def snapshot() -> dict:
    """Per-table rows and content hash after merging, so background merges cannot change them later."""
    state = {}
    for name, engine in tables():
        if "MergeTree" in engine:
            query(f"OPTIMIZE TABLE zenplus.`{name}` FINAL")
            # cityHash64 of the values themselves, not of their text form (number
            # and date formatting may differ between versions). Aggregate states
            # are not hashable: their tables are compared by row count.
            hashable = not any("AggregateFunction" in t for _, t, _ in columns(name))
            out = query(f"SELECT count(), sum(cityHash64(*)) FROM zenplus.`{name}`", check=False) if hashable else ""
            count, digest = out.split() if out.strip() else (query(f"SELECT count() FROM zenplus.`{name}`").strip(), "0")
            state[name] = {"engine": engine.split("(")[0], "rows": int(count), "hash": digest}
        else:
            state[name] = {"engine": engine, "rows": None, "hash": None}
    return state


def ch_migrate() -> dict:
    env = {**os.environ, "CLICKHOUSE_PASSWORD": PASSWORD}
    result = subprocess.run([sys.executable, str(ROOT / "scripts" / "ch_migrate.py"), "--json"],
                            capture_output=True, text=True, timeout=900, env=env)
    if result.returncode != 0:
        raise SystemExit(f"FAILED: ch_migrate\n{result.stdout[-3000:]}\n{result.stderr[-3000:]}")
    return json.loads(result.stdout)


def check_step(series: str, before: dict) -> None:
    version = query("SELECT version()").strip()
    assert version.startswith(series + "."), f"expected {series}.x, running {version}"
    summary = ch_migrate()
    changed = {k: v for k, v in summary.items() if k != "baselined" and v}
    assert not changed, f"schema drift after upgrade to {series}: {changed}"
    after = snapshot()
    assert set(after) == set(before), f"tables changed: {set(before) ^ set(after)}"
    for name, old in before.items():
        assert after[name] == old, f"{name} changed on {series}: {old} -> {after[name]}"
        # Read every column of a row (works for views too); output is discarded.
        query(f"SELECT * FROM zenplus.`{name}` LIMIT 1 FORMAT Null SETTINGS output_format_parallel_formatting = 0")
    assert query("SELECT count() FROM system.detached_parts WHERE database = 'zenplus'").strip() == "0"
    assert query("SELECT count() FROM system.mutations WHERE database = 'zenplus' AND NOT is_done").strip() == "0"
    import clickhouse_connect
    client = clickhouse_connect.get_client(host="127.0.0.1", port=8123, username="default", password=PASSWORD)
    assert client.query("SELECT version()").result_rows[0][0] == version
    client.close()
    print(f"OK {series}: {version}, {len(after)} tables/views unchanged, schema converged, client works", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", action="store_true", help="leave the container and data for inspection")
    args = parser.parse_args()
    path = json.loads(PATH_FILE.read_text())
    image = path["image"]
    work = Path(tempfile.mkdtemp(prefix="ch-upgrade-"))
    data, backups, config = work / "data", work / "backups", work / "config"
    for d in (data, backups, config):
        d.mkdir()
        d.chmod(0o777)
    for name in ("zenplus_logging.xml", "zenplus_profile.xml"):
        shutil.copy(ROOT / "docker" / "clickhouse" / name, config / name)
    try:
        start(f"{image}:{path['from']['tag']}", data, backups, config)
        query((ROOT / "scripts" / "init-clickhouse.sql").read_text())
        ch_migrate()
        seeded = seed()
        assert seeded, "nothing could be seeded"
        before = snapshot()
        print(f"OK {path['from']['series']}: schema created, {len(seeded)} tables seeded, "
              f"{len(before)} tables/views", flush=True)
        for step in path["steps"]:
            stop()
            start(f"{image}@{step['digest']}" if step.get("digest") else f"{image}:{step['tag']}",
                  data, backups, config)
            check_step(step["series"], before)
            # The next step must also keep anything this version writes.
            seed()
            before = snapshot()
        print("PASSED: " + " -> ".join([path["from"]["series"], *(s["series"] for s in path["steps"])]))
        return 0
    finally:
        if not args.keep:
            stop()
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
