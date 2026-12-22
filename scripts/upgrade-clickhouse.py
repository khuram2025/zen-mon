#!/usr/bin/python3
"""Upgrade the appliance's ClickHouse to the image this signed release carries.

Runs as an OTA hook (root) from the release payload, after the services are
stopped and before the schema gate (docs/clickhouse-upgrade-plan.md):

  1. preflight, before anything changes: the running version is one this step
     accepts, the compose override is ours, no damaged parts, no stuck
     mutations, room for the safety copy and the image; a readability
     baseline of every table and view on the running version (tables already
     unreadable are reported, never blamed on the upgrade);
  2. ``docker load`` of the image in the payload (``clickhouse-image/``,
     covered by the signed inventory) and a check that Docker holds exactly the
     pinned image;
  3. a rehearsal: the new version, in a throw-away container without network,
     recreates this appliance's own schema and attaches copies of its oldest
     and newest data parts per table, and must read them all; production is
     not touched and a failure refuses the step;
  4. the safety copy: a full ``BACKUP`` (small data) or a FREEZE snapshot;
  5. the compose override pins the loaded image (``pull_policy: never``) and
     only the ClickHouse container is recreated;
  6. checks against the baseline: healthy, ``version()`` is the step's series,
     the same tables, everything readable before is readable now, no rows lost
     (1 % allowance for TTL), nothing newly detached.

A failed check puts the previous image back on the same data and keeps it
whenever it starts, even if a check still complains; only when it cannot start
is the backup restored (small data) or, as a last resort, the new version
started again. The outcome is recorded in ``STATE`` (reported at check-in).

    upgrade-clickhouse.py                 # the OTA step
    upgrade-clickhouse.py --rollback      # rollback step: undo an upgrade this update made
    upgrade-clickhouse.py --restore-backup  # operator: previous image + the pre-upgrade backup

An appliance already on the step's series (or newer) is left alone, so a
release can be re-run. Exits non-zero when the update must not continue.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # keep the verified payload inventory unchanged

ZENPLUS_DIR = Path(os.environ.get("ZENPLUS_DIR", "/opt/zenplus"))
PACKAGE_DIR = Path(__file__).resolve().parents[2]
TARGET_FILE = PACKAGE_DIR / "clickhouse-image" / "target.json"
STATE = Path(os.environ.get("ZENPLUS_CLICKHOUSE_UPGRADE_STATE",
                            "/var/lib/zenplus-updater/clickhouse-upgrade.json"))
CONTAINER = "zenplus-clickhouse"
SERVICE = "clickhouse"
DATABASE = "zenplus"
HTTP = os.environ.get("ZENPLUS_CLICKHOUSE_HTTP", "http://127.0.0.1:8123/")
MARKER = "# Managed by scripts/pin-clickhouse-image.py"  # shared with pin-clickhouse-image.py
BACKUP_PREFIX = "clickhouse-upgrade"
BACKUP_BUDGET_S = int(os.environ.get("ZENPLUS_CLICKHOUSE_BACKUP_BUDGET_S", "600"))
RESTORE_BUDGET_S = int(os.environ.get("ZENPLUS_CLICKHOUSE_RESTORE_BUDGET_S", "900"))
START_WAIT_S = 420
REVERT_WAIT_S = 300
ROLLBACK_WINDOW_S = 6 * 3600
# Above this much data a full copy cannot finish inside the update window, so the
# safety copy is a FREEZE snapshot (hard links: instant, no extra space at first).
SNAPSHOT_ABOVE_BYTES = int(os.environ.get("ZENPLUS_CLICKHOUSE_SNAPSHOT_ABOVE_BYTES", str(20 * (1 << 30))))
SNAPSHOT_PREFIX = "chup_"
ROW_ALLOWANCE = 0.01  # TTL may drop expired rows while the server restarts
REHEARSAL = "zenplus-clickhouse-rehearsal"
REHEARSAL_WAIT_S = 180
SAMPLE_PART_MAX_BYTES = 256 << 20   # copy only small parts into the rehearsal
SAMPLE_TOTAL_BYTES = 2 << 30        # and at most this much in all
REHEARSED_ENGINES = ("MergeTree", "MaterializedView", "View")
STUCK_MUTATION_S = 3600
GIB = 1 << 30


class UpgradeError(RuntimeError):
    pass


def log(message: str) -> None:
    print(f"[clickhouse-upgrade] {message}", flush=True)


# ── ClickHouse over HTTP (password in a header, never on a command line) ──────

def _password() -> str:
    if "CLICKHOUSE_PASSWORD" in os.environ:
        return os.environ["CLICKHOUSE_PASSWORD"]
    try:
        for line in (ZENPLUS_DIR / ".env").read_text().splitlines():
            key, _, value = line.strip().partition("=")
            if key.strip() == "CLICKHOUSE_PASSWORD":
                return value.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def query(sql: str, *, timeout: int = 120, max_execution_time: int | None = None) -> str:
    """``max_execution_time`` is the server-side limit (default: ``timeout``).
    An ASYNC BACKUP/RESTORE inherits it, so those pass 0 (no limit) and are
    bounded by wait_operation's own budget instead."""
    limit = timeout if max_execution_time is None else max_execution_time
    request = urllib.request.Request(
        HTTP + f"?max_execution_time={limit}", data=sql.encode(), method="POST",
        headers={"X-ClickHouse-User": os.environ.get("CLICKHOUSE_USER", "default"),
                 "X-ClickHouse-Key": _password(), "X-ClickHouse-Format": "TSVRaw"})
    try:
        with urllib.request.urlopen(request, timeout=timeout + 15) as response:
            return response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace").strip().splitlines()
        raise UpgradeError(f"ClickHouse refused a query: {(detail or ['HTTP %d' % exc.code])[0][:300]}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise UpgradeError(f"ClickHouse is not reachable: {exc}") from None


def rows(sql: str, **kwargs) -> list[list[str]]:
    return [line.split("\t") for line in query(sql, **kwargs).splitlines() if line]


def server_version() -> str:
    return query("SELECT version()").strip()


def series_of(version: str) -> tuple[int, int]:
    major, minor = version.split(".")[:2]
    return int(major), int(minor)


# ── Docker and compose ───────────────────────────────────────────────────────

def run(cmd: list[str], *, timeout: int = 120, cwd: Path | None = None) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                            cwd=str(cwd) if cwd else None)
    if result.returncode != 0:
        raise UpgradeError(f"{' '.join(cmd[:3])} failed: {(result.stderr or result.stdout).strip()[-400:]}")
    return result.stdout.strip()


def container_image_id() -> str | None:
    try:
        return run(["docker", "inspect", "--format", "{{.Image}}", CONTAINER])
    except UpgradeError:
        return None


def mount_source(destination: str) -> Path:
    mounts = json.loads(run(["docker", "inspect", "--format", "{{json .Mounts}}", CONTAINER]))
    for mount in mounts:
        if mount.get("Destination") == destination and mount.get("Type") == "bind":
            return Path(mount["Source"])
    raise UpgradeError(f"ClickHouse has no bind mount for {destination}")


def recreate() -> None:
    run(["docker", "compose", "up", "-d", "--no-deps", "--force-recreate", SERVICE],
        timeout=300, cwd=ZENPLUS_DIR)


def wait_healthy(limit_s: int) -> str:
    deadline = time.monotonic() + limit_s
    status = "unknown"
    while time.monotonic() < deadline:
        try:
            status = run(["docker", "inspect", "--format", "{{.State.Health.Status}}", CONTAINER])
        except UpgradeError:
            status = "missing"
        if status == "healthy":
            try:
                return server_version()
            except UpgradeError:
                pass
        time.sleep(5)
    raise UpgradeError(f"ClickHouse did not become healthy within {limit_s} s (status {status})")


# ── compose override (shared format with pin-clickhouse-image.py) ────────────

def override_path() -> Path:
    return ZENPLUS_DIR / "docker-compose.override.yml"


def override_text(ref: str) -> str:
    return (f"{MARKER}\n"
            "# Freezes the ClickHouse image this appliance runs. Do not edit; a\n"
            "# ClickHouse upgrade release replaces it.\n"
            "services:\n"
            f"  {SERVICE}:\n"
            f"    image: {ref}\n"
            "    pull_policy: never\n")


def write_root_file(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".chup-")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, mode)
        if os.geteuid() == 0:
            os.chown(tmp, 0, 0)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def restore_override(previous: str | None) -> None:
    if previous is None:
        override_path().unlink(missing_ok=True)
    else:
        write_root_file(override_path(), previous)


# ── state ────────────────────────────────────────────────────────────────────

def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state: dict, **changes) -> dict:
    state = {**state, **changes, "updated_at": now()}
    try:
        write_root_file(STATE, json.dumps(state, indent=2) + "\n", 0o600)
    except OSError as exc:
        log(f"could not record the state: {exc}")
    return state


def update_id() -> str | None:
    try:
        return json.loads((PACKAGE_DIR / "manifest.json").read_text()).get("update_id")
    except (OSError, ValueError):
        return None


# ── data checks ──────────────────────────────────────────────────────────────

def readability(tables: dict[str, str]) -> dict[str, str]:
    """Objects that cannot be read now, with ClickHouse's reason."""
    failures = {}
    for name, engine in sorted(tables.items()):
        try:
            # A view is analysed but not scanned (LIMIT 0); a table reads one row.
            limit = 0 if engine == "View" else 1
            query(f"SELECT * FROM {DATABASE}.`{name}` LIMIT {limit} FORMAT Null")
        except UpgradeError as exc:
            failures[name] = str(exc).removeprefix("ClickHouse refused a query: ")[:200]
        if "MergeTree" in engine:
            try:  # counts must include parts still loading in the background
                query(f"SYSTEM WAIT LOADING PARTS {DATABASE}.`{name}`")
            except UpgradeError:
                pass
    return failures


def snapshot() -> dict:
    tables = {name: engine for name, engine in rows(
        f"SELECT name, engine FROM system.tables WHERE database = '{DATABASE}' AND NOT is_temporary")}
    counts = {table: int(n) for table, n in rows(
        f"SELECT table, sum(rows) FROM system.parts WHERE database = '{DATABASE}' AND active GROUP BY table")}
    size = int(query(f"SELECT sum(bytes_on_disk) FROM system.parts "
                     f"WHERE database = '{DATABASE}' AND active").strip() or 0)
    detached = int(query(f"SELECT count() FROM system.detached_parts "
                         f"WHERE database = '{DATABASE}'").strip() or 0)
    return {"tables": tables, "rows": counts, "bytes": size, "detached": detached}


def verify(before: dict, label: str) -> None:
    tables = dict(rows(f"SELECT name, engine FROM system.tables "
                       f"WHERE database = '{DATABASE}' AND NOT is_temporary"))
    if set(tables) != set(before["tables"]):
        missing = sorted(set(before["tables"]) - set(tables))
        extra = sorted(set(tables) - set(before["tables"]))
        raise UpgradeError(f"{label}: tables differ (missing {missing[:5]}, new {extra[:5]})")
    known = before.get("unreadable") or {}
    broken = {n: e for n, e in readability(tables).items() if n not in known}
    if broken:
        name, error = next(iter(sorted(broken.items())))
        raise UpgradeError(f"{label}: {len(broken)} table(s) no longer readable, e.g. {name}: {error}")
    after = snapshot()
    for table, count in before["rows"].items():
        if table in known:
            continue
        floor = count - int(count * ROW_ALLOWANCE)
        if after["rows"].get(table, 0) < floor:
            raise UpgradeError(f"{label}: {table} has {after['rows'].get(table, 0)} rows, "
                               f"had {count} before")
    if after["detached"] > before["detached"]:
        raise UpgradeError(f"{label}: {after['detached'] - before['detached']} data parts were detached")
    note = f" ({len(known)} already unreadable before: {', '.join(sorted(known)[:3])})" if known else ""
    log(f"{label}: {len(tables) - len(known)} tables and views readable, row counts kept{note}")


# A data part is a directory named <partition>_<min>_<max>_<level>[_<mutation>].
PART_NAME = re.compile(r"^[0-9A-Za-z-]+_\d+_\d+_\d+(?:_\d+)?$")
CONTAINER_ROOT = "/var/lib/clickhouse/"


def damaged_parts() -> dict[str, list[str]]:
    """Entries named like data parts that are not directories, per table.

    ClickHouse 24.x ignores them; 25.3 refuses to load the table ("Cannot set
    modification time to file"), as on .221 (1.25.41 canary, 2026-12-02), so
    the step must refuse before anything changes. Every database is scanned:
    the server loads them all at start.
    """
    host_root = mount_source(CONTAINER_ROOT.rstrip("/"))
    found: dict[str, list[str]] = {}
    for database, table, path in rows(
            "SELECT database, name, arrayJoin(data_paths) FROM system.tables "
            "WHERE engine LIKE '%MergeTree%' AND NOT is_temporary"):
        if not path.startswith(CONTAINER_ROOT):
            continue
        directory = host_root / path[len(CONTAINER_ROOT):]
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        bad = sorted(e.name for e in entries
                     if PART_NAME.match(e.name) and not e.is_dir(follow_symlinks=False))
        if bad:
            found[f"{database}.{table}"] = bad
    return found


# ── backup and restore ───────────────────────────────────────────────────────

def wait_operation(op_id: str, done: str, budget_s: int, what: str) -> None:
    deadline = time.monotonic() + budget_s
    while time.monotonic() < deadline:
        found = rows(f"SELECT status, error FROM system.backups WHERE id = '{op_id}'")
        status, error = (found[0] + [""])[:2] if found else ("", "")
        if status == done:
            return
        if status.endswith(("_FAILED", "_CANCELLED")):
            raise UpgradeError(f"{what} {status.lower()}: {error[:300]}")
        time.sleep(3)
    try:
        query(f"KILL QUERY WHERE query_id = '{op_id}' ASYNC")
    except UpgradeError:
        pass
    raise UpgradeError(f"{what} did not finish within {budget_s} s")


def secondary_scope() -> dict:
    """Only qualify independent local MergeTree databases for full backup."""
    result = {}
    for database, table, engine in rows(
            "SELECT database, name, engine FROM system.tables WHERE NOT is_temporary "
            "AND database NOT IN ('system','information_schema','INFORMATION_SCHEMA','zenplus') "
            "ORDER BY database, name"):
        if (not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", database)
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table)
                or engine != "MergeTree"):
            raise UpgradeError("An additional database requires a separate recovery rehearsal")
        data = result.setdefault(database, {"tables": {}, "bytes": 0})
        count = int(query(f"SELECT count() FROM `{database}`.`{table}`").strip())
        data["tables"][table] = count
    for db, data in result.items():
        data["bytes"] = int(query("SELECT sum(bytes_on_disk) FROM system.parts WHERE active "
                                   f"AND database = '{db}'").strip() or 0)
    return result


def database_list(extra: dict) -> str:
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", db) or db == DATABASE for db in extra):
        raise UpgradeError("Invalid database in backup record")
    return ", ".join([f"DATABASE {DATABASE}"] + [f"DATABASE `{db}`" for db in sorted(extra)])


def verify_secondary(before: dict) -> None:
    if not before:
        return
    after = secondary_scope()
    if ({db: data["tables"] for db, data in before.items()}
            != {db: data["tables"] for db, data in after.items()}):
        raise UpgradeError("Additional database tables or row counts changed")
    log(f"verified {len(after)} additional database(s) and their row counts")


def backup(name: str, extra: dict | None = None) -> None:
    # No server-side limit: the 1.25.42 hook passed 120 s, which the async
    # backup inherited and which cancelled it on a large appliance.
    found = rows(f"BACKUP {database_list(extra or {})} TO Disk('backups', '{name}') ASYNC", max_execution_time=0)
    if not found:
        raise UpgradeError("ClickHouse did not start the backup")
    wait_operation(found[0][0], "BACKUP_CREATED", BACKUP_BUDGET_S, "backup")


def remove_backup(backups_dir: Path, name: str) -> None:
    path = backups_dir / name
    if path.resolve().is_relative_to((backups_dir / BACKUP_PREFIX).resolve()):
        shutil.rmtree(path, ignore_errors=True)


def prune_backups(backups_dir: Path, keep: str) -> None:
    root = backups_dir / BACKUP_PREFIX
    if not root.is_dir():
        return
    for entry in root.iterdir():
        if f"{BACKUP_PREFIX}/{entry.name}" != keep:
            shutil.rmtree(entry, ignore_errors=True)
            log(f"removed the earlier pre-upgrade backup {entry.name}")


def shadow_dir() -> Path:
    return mount_source(CONTAINER_ROOT.rstrip("/")) / "shadow"


def freeze(name: str) -> int:
    """FREEZE every MergeTree table of the database under shadow/<name>: hard
    links to the current (immutable) parts, kept while the new version merges."""
    tables = rows(f"SELECT name FROM system.tables WHERE database = '{DATABASE}' "
                  "AND engine LIKE '%MergeTree%' AND NOT is_temporary")
    for (table,) in tables:
        query(f"ALTER TABLE {DATABASE}.`{table}` FREEZE WITH NAME '{name}'", timeout=900, max_execution_time=0)
    return len(tables)


def remove_snapshot(name: str) -> None:
    if name.startswith(SNAPSHOT_PREFIX) and "/" not in name:
        shutil.rmtree(shadow_dir() / name, ignore_errors=True)


def prune_snapshots(keep: str | None) -> None:
    root = shadow_dir()
    if not root.is_dir():
        return
    for entry in root.iterdir():
        if entry.name.startswith(SNAPSHOT_PREFIX) and entry.name != keep:
            shutil.rmtree(entry, ignore_errors=True)
            log(f"removed the earlier pre-upgrade snapshot {entry.name}")


def restore_backup(state: dict) -> dict:
    """Previous image on an empty data directory, then RESTORE the backup."""
    if state.get("backup_kind") == "freeze":
        raise UpgradeError(f"this upgrade kept a FREEZE snapshot (shadow/{state.get('snapshot_name')}), "
                           "not a backup; restore it by hand (docs/clickhouse-upgrade-plan.md, 'Large data')")
    name = state.get("backup")
    if not name:
        raise UpgradeError("no pre-upgrade backup is recorded")
    backups_dir = Path(state["backups_dir"])
    if not (backups_dir / name).is_dir():
        raise UpgradeError(f"the pre-upgrade backup {name} is missing")
    data = mount_source("/var/lib/clickhouse")
    if os.path.ismount(data):
        raise UpgradeError(f"{data} is a mount point; restore the backup by hand "
                           "(docs/clickhouse-upgrade-plan.md)")
    needed = sum(f.stat().st_size for f in (backups_dir / name).rglob("*") if f.is_file())
    free = shutil.disk_usage(data.parent).free
    if free < needed + GIB:
        raise UpgradeError(f"not enough free space to restore ({free // GIB} GiB free, "
                           f"{needed // GIB + 1} GiB needed)")
    restore_override(state.get("previous_override"))
    run(["docker", "stop", "-t", "120", CONTAINER], timeout=180)
    aside = data.with_name(f"{data.name}.before-restore-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}")
    info = data.stat()
    os.rename(data, aside)
    data.mkdir(mode=info.st_mode & 0o7777)
    os.chown(data, info.st_uid, info.st_gid)
    log(f"data directory set aside as {aside} (kept for review)")
    state = save_state(state, status="restoring", set_aside=str(aside))
    recreate()
    wait_healthy(REVERT_WAIT_S)
    query(f"DROP DATABASE IF EXISTS {DATABASE} SYNC")
    extra = state.get("secondary") or {}
    if extra:
        found = rows(f"RESTORE {database_list(extra)} FROM Disk('backups', '{name}') ASYNC", max_execution_time=0)
    else:
        found = rows(f"RESTORE DATABASE {DATABASE} FROM Disk('backups', '{name}') ASYNC", max_execution_time=0)
    if not found:
        raise UpgradeError("ClickHouse did not start the restore")
    wait_operation(found[0][0], "RESTORED", RESTORE_BUDGET_S, "restore")
    verify(state["snapshot"], "restored backup")
    verify_secondary(extra)
    return save_state(state, status="restored", version=server_version())


def revert(state: dict, reason: str) -> dict:
    """Put the previous image back; restore the backup if it cannot read the data."""
    log(f"reverting to {state.get('from_version')}: {reason}")
    restore_override(state.get("previous_override"))
    try:
        recreate()
        version = wait_healthy(REVERT_WAIT_S)
        if series_of(version) != series_of(state["from_version"]):
            raise UpgradeError(f"running {version} after the revert")
    except UpgradeError as exc:
        log(f"the previous version does not start on the data ({exc}); restoring the backup")
    else:
        # The previous version runs: keep it, it is what the code was built
        # against. A check that still complains is reported, never a reason to
        # switch back to the version that just failed (1.25.43 on oly did).
        try:
            verify(state["snapshot"], "previous version")
            return save_state(state, status="reverted", reason=reason[:300], version=version)
        except UpgradeError as exc:
            log(f"kept the previous version; a check still reports: {exc}")
            return save_state(state, status="reverted_with_warnings", version=version,
                              reason=f"{reason[:150]}; after revert: {exc}"[:300])
        if state.get("backup_kind") == "freeze":
            log(f"no automatic restore for a FREEZE snapshot; shadow/{state.get('snapshot_name')} is kept")
    try:
        return restore_backup({**state, "reason": reason[:300]})
    except (UpgradeError, OSError, subprocess.SubprocessError) as exc:
        # Last resort: keep a working server on the new image and say so.
        log(f"restore failed: {exc}; starting the new version again")
        if state.get("new_override"):
            write_root_file(override_path(), state["new_override"])
            try:
                recreate()
                wait_healthy(START_WAIT_S)
            except UpgradeError as again:
                log(f"the new version did not start either: {again}")
        return save_state(state, status="revert_failed", reason=f"{reason[:150]}; {exc}"[:300])


# ── rehearsal: the new version on this appliance's schema and sample data ─────

def json_rows(sql: str) -> list[dict]:
    return [json.loads(line) for line in query(sql + " FORMAT JSONEachRow").splitlines() if line]


def r_query(sql: str, timeout: int = 300) -> str:
    """A query in the rehearsal container (no network, no password needed)."""
    result = subprocess.run(["docker", "exec", "-i", REHEARSAL, "clickhouse-client", "--multiquery",
                             "--format", "TSVRaw"], input=sql, capture_output=True, text=True,
                            errors="replace", timeout=timeout)
    if result.returncode != 0:
        lines = [l for l in result.stderr.splitlines() if l.strip()]
        reason = next((l for l in lines if "Exception" in l or "Code:" in l), lines[0] if lines else "failed")
        raise UpgradeError(reason.strip()[:200])
    return result.stdout


def stuck_mutations() -> list[str]:
    return [f"{table}: {command[:60]} ({reason[:80] or 'not done'})" for table, command, reason in rows(
        f"SELECT table, command, latest_fail_reason FROM system.mutations WHERE database = '{DATABASE}' "
        f"AND NOT is_done AND create_time < now() - INTERVAL {STUCK_MUTATION_S} SECOND")]


def rehearse(target: dict, before: dict) -> dict:
    """Start the new image in a throw-away container on a scratch directory,
    recreate this appliance's schema from its own definitions, attach copies
    of the oldest and newest small parts of every table and read everything.
    Production files are only read (parts are copied, never linked)."""
    data_root = mount_source(CONTAINER_ROOT.rstrip("/"))
    scratch = data_root.with_name(f".{data_root.name}-rehearsal")
    owner = data_root.stat()
    known = before.get("unreadable") or {}
    objects = [o for o in json_rows(
        f"SELECT name, engine, create_table_query FROM system.tables WHERE database = '{DATABASE}' "
        "AND NOT is_temporary AND name NOT LIKE '.inner%'")]
    skipped = sorted(o["name"] for o in objects
                     if o["name"] in known or not any(e in o["engine"] for e in REHEARSED_ENGINES))
    order = {"MaterializedView": 1, "View": 2}
    todo = sorted((o for o in objects if o["name"] not in skipped), key=lambda o: order.get(o["engine"], 0))
    failed: dict[str, str] = {}
    sampled = sampled_bytes = 0
    subprocess.run(["docker", "rm", "-f", REHEARSAL], capture_output=True, timeout=60)
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(mode=0o750)
    os.chown(scratch, owner.st_uid, owner.st_gid)
    try:
        mounts = json.loads(run(["docker", "inspect", "--format", "{{json .Mounts}}", CONTAINER]))
        cmd = ["docker", "run", "-d", "--name", REHEARSAL, "--network", "none",
               "-v", f"{scratch}:/var/lib/clickhouse",
               "--tmpfs", "/backups:size=64m"]  # the backups disk the configuration names
        for m in mounts:  # the appliance's own server configuration, read-only
            if m.get("Type") == "bind" and str(m.get("Destination", "")).startswith("/etc/clickhouse-server/"):
                cmd += ["-v", f"{m['Source']}:{m['Destination']}:ro"]
        run(cmd + [target["local_ref"]], timeout=120)
        deadline = time.monotonic() + REHEARSAL_WAIT_S
        while True:
            try:
                version = r_query("SELECT version()").strip()
                break
            except UpgradeError:
                if time.monotonic() > deadline:
                    raise UpgradeError("the new version did not start in the rehearsal")
                time.sleep(3)
        if series_of(version) != series_of(target["series"] + ".0"):
            raise UpgradeError(f"rehearsal runs {version}, expected {target['series']}")
        r_query(f"CREATE DATABASE IF NOT EXISTS {DATABASE}")
        for o in todo:
            try:
                r_query(o["create_table_query"])
            except UpgradeError as exc:
                failed[o["name"]] = f"create: {exc}"
        budget = SAMPLE_TOTAL_BYTES
        for o in todo:
            if "MergeTree" not in o["engine"] or o["name"] in failed:
                continue
            parts = json_rows(f"SELECT name, path, bytes_on_disk FROM system.parts WHERE database = '{DATABASE}' "
                              f"AND table = '{o['name']}' AND active AND bytes_on_disk <= {SAMPLE_PART_MAX_BYTES} "
                              "ORDER BY modification_time")
            picks = {p["name"]: p for p in (parts[:1] + parts[-1:])}.values()
            if not picks:
                continue
            target_path = r_query(f"SELECT arrayJoin(data_paths) FROM system.tables WHERE database = "
                                  f"'{DATABASE}' AND name = '{o['name']}'").strip()
            for part in picks:
                size = int(part["bytes_on_disk"])
                if size > budget or not part["path"].startswith(CONTAINER_ROOT):
                    continue
                source = data_root / part["path"][len(CONTAINER_ROOT):]
                dest = scratch / target_path[len(CONTAINER_ROOT):] / "detached" / part["name"]
                shutil.copytree(source, dest, symlinks=True)
                for path in [dest, *dest.rglob("*")]:
                    os.chown(path, owner.st_uid, owner.st_gid, follow_symlinks=False)
                budget -= size
                try:
                    r_query(f"ALTER TABLE {DATABASE}.`{o['name']}` ATTACH PART '{part['name']}'")
                    sampled += 1
                    sampled_bytes += size
                except UpgradeError as exc:
                    failed[o["name"]] = f"attach {part['name']}: {exc}"
                    break
        for o in todo:
            if o["name"] in failed:
                continue
            try:
                limit = 0 if o["engine"] == "View" else 1
                r_query(f"SELECT * FROM {DATABASE}.`{o['name']}` LIMIT {limit} FORMAT Null")
            except UpgradeError as exc:
                failed[o["name"]] = f"read: {exc}"
        return {"ok": not failed, "version": version, "objects": len(todo), "parts": sampled,
                "bytes": sampled_bytes, "skipped": skipped, "failed": failed}
    finally:
        subprocess.run(["docker", "rm", "-f", REHEARSAL], capture_output=True, timeout=120)
        shutil.rmtree(scratch, ignore_errors=True)


def summary(items: dict[str, str], limit: int = 280) -> str:
    return "; ".join(f"{k}: {v}" for k, v in sorted(items.items()))[:limit]


# ── the step ─────────────────────────────────────────────────────────────────

def load_image(target: dict) -> str:
    archive = TARGET_FILE.parent / target["archive"]
    digest = hashlib.sha256()
    with archive.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    if digest.hexdigest() != target["archive_sha256"]:
        raise UpgradeError("the image archive does not match target.json")
    run(["docker", "load", "-i", str(archive)], timeout=600)
    image_id, layers = run(["docker", "image", "inspect", "--format",
                            "{{.Id}}|{{json .RootFS.Layers}}", target["local_ref"]]).split("|", 1)
    # The classic image store names an image by its config digest; the
    # containerd store by a manifest it writes, so compare the content too.
    if image_id != target["image_id"] and json.loads(layers) != target["diff_ids"]:
        raise UpgradeError(f"Docker loaded {image_id}, not the signed image {target['image_id']}")
    return image_id


def upgrade() -> int:
    if not TARGET_FILE.exists():
        log("this release carries no ClickHouse image; nothing to do")
        return 0
    target = json.loads(TARGET_FILE.read_text())
    series = target["series"]
    if container_image_id() is None:
        save_state(read_state(), status="no_container", target=series)
        log(f"no {CONTAINER} container; ClickHouse not upgraded")
        return 0
    running = server_version()
    if series_of(running) >= series_of(series + ".0"):
        # Nothing to change; record what cannot be read so the portal shows it.
        try:
            tables = dict(rows(f"SELECT name, engine FROM system.tables "
                               f"WHERE database = '{DATABASE}' AND NOT is_temporary"))
            unreadable = readability(tables)
        except (UpgradeError, ValueError) as exc:  # a diagnosis never fails the step
            log(f"could not check readability: {exc}")
            unreadable = {}
        state = read_state()
        if state.get("target") != series or state.get("status") not in ("upgraded", "current") or unreadable:
            save_state(state, status="current", target=series, version=running,
                       warnings=summary({f"unreadable {k}": v for k, v in unreadable.items()}) or None)
        log(f"ClickHouse {running} is already at or above {series}; nothing to do"
            + (f" ({len(unreadable)} table(s) unreadable: {', '.join(sorted(unreadable)[:3])})" if unreadable else ""))
        return 0
    if not any(running.startswith(prefix) for prefix in target["accepts"]):
        raise UpgradeError(f"ClickHouse {running} cannot be upgraded to {series} by this release "
                           f"(accepts {', '.join(target['accepts'])}); install the earlier step first")

    override = override_path()
    previous = override.read_text() if override.is_file() and not override.is_symlink() else None
    if override.exists() and (previous is None or not previous.startswith(MARKER)):
        raise UpgradeError("docker-compose.override.yml is an appliance-local edit; review it before upgrading")

    damaged = damaged_parts()
    if damaged:
        total = sum(len(v) for v in damaged.values())
        tables = ", ".join(f"{t} ({len(v)})" for t, v in sorted(damaged.items())[:6])
        save_state(read_state(), status="refused_damaged_parts", target=series, version=running,
                   reason=f"{total} entries named like data parts are not directories: {tables}"[:300])
        raise UpgradeError(
            f"ClickHouse data has {total} entries named like data parts that are not directories "
            f"({tables}; e.g. {next(iter(sorted(damaged.items())))[1][0]}). ClickHouse {series} refuses to "
            "load such tables. Nothing was changed; repair the data directory first "
            "(docs/clickhouse-upgrade-plan.md, 'Damaged data').")

    stuck = stuck_mutations()
    if stuck:
        save_state(read_state(), status="refused_stuck_mutations", target=series, version=running,
                   reason="; ".join(stuck)[:300])
        raise UpgradeError(f"{len(stuck)} ClickHouse mutation(s) have not finished for over an hour "
                           f"({'; '.join(stuck[:2])}). Nothing was changed; finish or kill them first.")

    # Preflight: room for the safety copy and the image. Small data gets a full
    # BACKUP (restorable automatically); large data a FREEZE snapshot, because
    # copying it cannot finish inside the update window.
    secondary = secondary_scope()
    before = snapshot()
    before["bytes"] += sum(data["bytes"] for data in secondary.values())
    if secondary and before["bytes"] > SNAPSHOT_ABOVE_BYTES:
        raise UpgradeError("Additional databases require full backup, not a single-database FREEZE")
    before["unreadable"] = readability(before["tables"])
    if before["unreadable"]:
        log(f"already unreadable on {running} (reported, not blamed on the upgrade): "
            + summary(before["unreadable"]))
    backups_dir = mount_source("/backups")
    kind = "freeze" if before["bytes"] > SNAPSHOT_ABOVE_BYTES else "backup"
    if kind == "backup":
        copy_dir, copy_needed = backups_dir, int(before["bytes"] * 1.1) + GIB
    else:
        # Frozen parts stay on disk while the new version merges and expires
        # data, so keep headroom on the data disk.
        copy_dir, copy_needed = mount_source(CONTAINER_ROOT.rstrip("/")), int(before["bytes"] * 0.1) + 2 * GIB
    copy_free = shutil.disk_usage(copy_dir).free
    if copy_free < copy_needed:
        raise UpgradeError(f"not enough free space for the pre-upgrade {kind} "
                           f"({copy_free // GIB} GiB free, {copy_needed // GIB + 1} GiB needed)")
    rehearsal_free = shutil.disk_usage(mount_source(CONTAINER_ROOT.rstrip("/")).parent).free
    if rehearsal_free < SAMPLE_TOTAL_BYTES + GIB:
        raise UpgradeError(f"not enough free space for the rehearsal ({rehearsal_free // GIB} GiB free)")
    docker_root = Path(run(["docker", "info", "--format", "{{.DockerRootDir}}"]))
    image_needed = target["archive_size"] * 3 + GIB
    if shutil.disk_usage(docker_root).free < image_needed:
        raise UpgradeError(f"not enough free space in {docker_root} for the image "
                           f"({image_needed // GIB + 1} GiB needed)")
    log(f"upgrading ClickHouse {running} -> {series}: {len(before['tables'])} tables, "
        f"{before['bytes'] / GIB:.1f} GiB; safety copy: {kind}")

    image_id = load_image(target)
    log(f"loaded {target['local_ref']} ({image_id[:19]})")

    started = time.monotonic()
    result = rehearse(target, before)
    if not result["ok"]:
        save_state(read_state(), status="refused_rehearsal", target=series, version=running,
                   reason=summary(result["failed"]))
        raise UpgradeError(f"ClickHouse {result.get('version', series)} could not use this appliance's data in "
                           f"the rehearsal ({summary(result['failed'], 400)}). Nothing was changed.")
    log(f"rehearsal on {result['version']}: {result['objects']} tables and views recreated, "
        f"{result['parts']} real data parts ({result['bytes'] / (1 << 20):.0f} MiB) attached and read "
        f"in {time.monotonic() - started:.0f} s"
        + (f"; not rehearsed: {', '.join(result['skipped'][:5])}" if result["skipped"] else ""))

    stamp = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    started = time.monotonic()
    name, snapshot_name = None, None
    if kind == "backup":
        name = f"{BACKUP_PREFIX}/{running}-to-{series}-{stamp}"
        try:
            if secondary:
                backup(name, secondary)
            else:
                backup(name)
        except UpgradeError:
            remove_backup(backups_dir, name)
            raise
        log(f"backup {name} created in {time.monotonic() - started:.0f} s")
    else:
        snapshot_name = f"{SNAPSHOT_PREFIX}{running.replace('.', '_')}_to_{series.replace('.', '_')}_{stamp}"
        try:
            frozen = freeze(snapshot_name)
        except UpgradeError:
            remove_snapshot(snapshot_name)
            raise
        log(f"snapshot shadow/{snapshot_name}: {frozen} tables frozen in {time.monotonic() - started:.0f} s "
            f"({before['bytes'] / GIB:.1f} GiB, hard links)")

    new_override = override_text(target["local_ref"])
    state = save_state({}, status="upgrading", update_id=update_id(), target=series,
                       from_version=running, from_image=container_image_id(),
                       previous_override=previous, new_override=new_override,
                       backup_kind=kind, backup=name, snapshot_name=snapshot_name, secondary=secondary,
                       backups_dir=str(backups_dir), snapshot=before, started_at=now(),
                       warnings=summary({f"unreadable {k}": v for k, v in before["unreadable"].items()}) or None)
    write_root_file(override, new_override)
    try:
        recreate()
        version = wait_healthy(START_WAIT_S)
        if series_of(version) != series_of(series + ".0"):
            raise UpgradeError(f"running {version}, expected {series}")
        verify(before, f"ClickHouse {version}")
        verify_secondary(secondary)
    except (UpgradeError, subprocess.SubprocessError, OSError) as exc:
        state = revert(state, str(exc))
        raise UpgradeError(f"upgrade to {series} failed and was undone ({state['status']}): {exc}")

    save_state(state, status="upgraded", version=version, upgraded_at=now())
    prune_backups(backups_dir, keep=name)
    prune_snapshots(keep=snapshot_name)
    pin = Path(__file__).with_name("pin-clickhouse-image.py")
    if pin.exists():  # records the new pin for the check-in report
        subprocess.run([sys.executable, "-I", str(pin)], capture_output=True, timeout=120)
    kept = f"backup {name}" if name else f"snapshot shadow/{snapshot_name}"
    log(f"ClickHouse {running} -> {version}; pre-upgrade {kept} kept")
    return 0


def rollback() -> int:
    state = read_state()
    if state.get("status") not in ("upgrading", "upgraded"):
        log("no ClickHouse upgrade to undo")
        return 0
    if state.get("update_id") != update_id():
        log("the ClickHouse upgrade belongs to another update; left as is")
        return 0
    started = datetime.strptime(state["started_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    if (datetime.now(timezone.utc) - started).total_seconds() > ROLLBACK_WINDOW_S:
        log("the ClickHouse upgrade is older than the rollback window; left as is")
        return 0
    state = revert(state, "the update was rolled back")
    return 0 if state["status"] in ("reverted", "reverted_with_warnings", "restored") else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--rollback", action="store_true")
    mode.add_argument("--restore-backup", action="store_true")
    args = parser.parse_args()
    if os.geteuid() != 0 and "ZENPLUS_CLICKHOUSE_UPGRADE_STATE" not in os.environ:
        print("Run as root", file=sys.stderr)
        return 1
    try:
        if args.rollback:
            return rollback()
        if args.restore_backup:
            state = restore_backup(read_state())
            log(f"restored {state.get('backup')} on ClickHouse {state.get('version')}")
            return 0
        return upgrade()
    except (UpgradeError, OSError, subprocess.SubprocessError, KeyError, ValueError) as exc:
        print(f"[clickhouse-upgrade] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
