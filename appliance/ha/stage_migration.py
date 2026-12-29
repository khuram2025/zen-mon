"""Offline copy into isolated staging namespaces. No cutover or in-place adoption.

Requires a private local volume, a trusted matching schema on the target,
a private PostgreSQL socket, and a local ClickHouse administration profile.
The web API cannot invoke this process. No network destinations from the plan
are ever dialed. The snapshot digest must arrive through a trusted channel.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys
import time
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analytics_schema
import database_profile

PG = "/usr/lib/postgresql/16/bin/"
IDENT = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")


def check(ok, message):
    if not ok:
        raise ValueError(message)


def name(value):
    check(IDENT.fullmatch(value), "Unsafe database identifier")
    return value


def load_plan(plan):
    check(plan["format"] == "zenplus-ha-stage-v1" and plan["cutover"] is False, "Not a staging plan")
    database_profile.validate(plan["inventory"])
    check(plan["inventory"]["nodes"][0]["data"] and plan["inventory"]["nodes"][1]["data"],
          "Expected the controller pair first")
    source = plan["source"]
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(plan["created"])).total_seconds()
    check(0 <= age <= 86400, "Expired plan. Run checks again")
    check(source["postgres_major"] == 16 and not any(source[k] for k in (
        "standby", "members", "bindings", "unsupported", "queued", "held")), "Source checks failed")
    uid = UUID(plan["plan_id"])
    check(uid.version == 4, "Invalid plan ID")
    return "zstage_" + uid.hex


def digest(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run(argv, *, data=None, incoming=None, outgoing=None):
    r = sp.run(argv, cwd="/", input=data, stdin=incoming, stdout=outgoing or sp.PIPE,
               stderr=sp.PIPE, timeout=7200, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
    if r.returncode:
        # Never print SQL, paths from a dump, data rows or credentials.
        code = re.search(rb"Code: ([0-9]+)", r.stderr)
        label = " code " + code[1].decode() if code else ""
        raise RuntimeError(Path(argv[0]).name + " failed" + label)
    return r.stdout.decode().strip() if r.stdout else ""


def pg(database, sql):
    return run(["/usr/sbin/runuser", "-u", "postgres", "--", PG+"psql", "-XqAt",
                "-v", "ON_ERROR_STOP=1", "-d", name(database)], data=sql.encode())


EXTENSIONS = {"plpgsql": "pg_catalog", "amcheck": "pg_catalog", "pgcrypto": "public"}


def pg_layout(database):
    rows = pg(database, """SELECT e.extname,n.nspname,e.extversion FROM pg_extension e
         JOIN pg_namespace n ON n.oid=e.extnamespace ORDER BY e.extname""")
    extensions = {}
    for row in rows.splitlines():
        ext, schema, version = row.split("|")
        check(EXTENSIONS.get(ext) == schema, "Review unsupported extension or namespace")
        extensions[ext] = version
    # The synthetic HA replication probe is local to the source infrastructure.
    check(pg(database, """SELECT count(*) FROM pg_namespace n WHERE nspname !~ '^pg_'
         AND nspname NOT IN ('public','information_schema','empty_template')
         AND NOT (nspname='zentryc_ha_validation' AND NOT EXISTS (
            SELECT FROM pg_class c WHERE c.relnamespace=n.oid
            AND c.relkind IN ('r','p','m','f','S','v') AND c.relname<>'replication_probe'))""") == "0",
          "Review additional application schemas")
    rows = pg(database, """SELECT sequencename,data_type,start_value,min_value,max_value,
          increment_by,cycle,cache_size FROM pg_sequences WHERE schemaname='public' ORDER BY 1""")
    sequences = {name(r.split("|")[0]):r.split("|")[1:] for r in rows.splitlines()}
    return dict(extensions=extensions, sequences=sequences)


def sequence_state(database, layout):
    sql = "".join(f"""SELECT '{n}',last_value,is_called FROM public."{name(n)}";"""
                  for n in sorted(layout["sequences"]))
    return pg(database, sql).splitlines() if sql else []


def pg_stats(database):
    tables = pg(database, "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1").splitlines()
    check({"agents", "users", "sites", "devices", "ha_controllers", "ha_sites"} <= set(tables),
          "Incomplete application schema")
    queries = ["SET TRANSACTION READ ONLY; SET LOCAL TIME ZONE 'UTC'; SET LOCAL search_path=pg_catalog;"]
    for t in tables:
        name(t)
        queries.append(f"""SELECT '{t}',count(*),coalesce(sum(hashtextextended(row_to_json(x)::text,0)::numeric),0)
                           FROM public."{t}" x;""")
    result = pg(database, "BEGIN ISOLATION LEVEL REPEATABLE READ;\n" + "\n".join(queries) + "\nCOMMIT;")
    return {row.split("|")[0]: row.split("|")[1:] for row in result.splitlines()}


def ch(profile, sql, **streams):
    binary = shutil.which("clickhouse", path="/usr/bin:/usr/local/bin")
    check(binary and os.stat(binary).st_uid == 0 and not os.stat(binary).st_mode & 0o022,
          "Install the trusted ClickHouse client")
    return run([binary, "client", "--config-file="+str(profile),
                "--host", "127.0.0.1", "--query", sql], **streams)


def inventory(profile, db):
    rows = ch(profile, f"SELECT name,engine FROM system.tables WHERE database='{name(db)}' ORDER BY 1")
    return dict(line.split("\t") for line in rows.splitlines())


def ch_stats(profile, db, tables):
    results = {}
    for start in range(0, len(tables), 8):
        union = " UNION ALL ".join(
            f"SELECT '{name(t)}',count(),sum(cityHash64(tuple(*))),groupBitXor(cityHash64(tuple(*))) "
            f"FROM {name(db)}.{t}" for t in tables[start:start+8])
        for row in ch(profile, union).splitlines():
            key, *stats = row.split("\t")
            results[key] = stats
    check(set(results) == set(tables), "Incomplete analytics scan")
    return results


def check_fence(stage):
    check(re.fullmatch(r"zstage_[a-f0-9]{32}", stage), "Only rehearsal namespaces are eligible")
    check(pg("postgres", f"""SELECT NOT pg_is_in_recovery() AND EXISTS (
            SELECT FROM pg_database d JOIN pg_roles r ON r.oid=d.datdba
            WHERE d.datname='{stage}' AND r.rolname=d.datname AND NOT r.rolcanlogin
              AND d.datconnlimit=0)
            AND NOT EXISTS (SELECT FROM pg_stat_activity WHERE datname='{stage}'
                AND backend_type='client backend')
            AND NOT EXISTS (SELECT FROM pg_prepared_xacts WHERE database='{stage}')""") == "t",
          "Require a fenced writer, drained clients and no prepared transactions")


def fence_return(plan, profile, stage):
    check(stage == load_plan(plan), "Wrong staging namespace")
    target(plan, profile)
    check(pg("postgres", f"""SELECT NOT pg_is_in_recovery() AND EXISTS (
          SELECT FROM pg_database d JOIN pg_roles r ON r.oid=d.datdba
          WHERE d.datname='{stage}' AND r.rolname=d.datname AND NOT r.rolcanlogin)""") == "t",
          "Use the writer and the matching isolated staging database")
    # Block new ordinary clients first. Do not terminate work in progress.
    # Administrative dump sessions are still possible. Keep writers stopped.
    pg("postgres", f"ALTER DATABASE {stage} CONNECTION LIMIT 0;")
    check_fence(stage)
    print("Staging login fence confirmed. Keep services stopped during return capture.")


def drained_pair(plan):
    """Only a stopped, strict rehearsal pair with disabled site workers."""
    load_plan(plan)
    nodes = plan["inventory"]["nodes"]
    check(len(nodes) == 3 and all(n["data"] for n in nodes), "Require three data voters")
    first, second = (n["name"] for n in nodes[:2])  # validated by load_plan
    return f"""(SELECT count(*) FROM ha_controllers)=2
        AND (SELECT count(*) FROM ha_controllers WHERE draining
          AND (seen IS NULL OR seen < clock_timestamp()-interval '60 seconds')
          AND ((slot=1 AND node='{first}') OR (slot=2 AND node='{second}')))=2
        AND EXISTS (SELECT FROM ha_sites)
        AND NOT EXISTS (SELECT FROM collector_leases WHERE until_at IS NULL OR
                        until_at >= clock_timestamp()-interval '60 seconds')
        AND NOT EXISTS (SELECT FROM ha_sites h
          LEFT JOIN sensors a ON a.id=h.first_sensor AND a.site_id=h.site_id
          LEFT JOIN sensors b ON b.id=h.second_sensor AND b.site_id=h.site_id
          WHERE a.status IS DISTINCT FROM 'disabled' OR b.status IS DISTINCT FROM 'disabled')
        AND NOT EXISTS (SELECT FROM collector_health WHERE
            (stats->>'queued')::bigint IS DISTINCT FROM 0 OR
            (stats->>'quarantined')::bigint IS DISTINCT FROM 0)"""


def detach_recovery(plan, db):
    """Discard only bindings in a verified standalone recovery copy."""
    check(db == recovery_name(plan), "Refuse to detach a source")
    condition = drained_pair(plan)
    pg(db, f"""BEGIN;
        SET LOCAL lock_timeout='3s';
        LOCK TABLE ha_controllers, ha_sites, collector_leases, collector_health, sensors
            IN ACCESS EXCLUSIVE MODE;
        DO $guard$ BEGIN
          IF NOT ({condition}) OR pg_is_in_recovery() OR EXISTS (
              SELECT FROM pg_stat_activity WHERE datname=current_database()
              AND backend_type='client backend' AND pid<>pg_backend_pid())
          THEN RAISE EXCEPTION 'Recovery copy must remain offline and drained'; END IF;
        END $guard$;
        INSERT INTO ha_events(site_id,node,event)
          SELECT site_id, preferred, 'standalone_rehearsal_detached' FROM ha_sites;
        DELETE FROM ha_sites;
        DELETE FROM ha_controllers;
        COMMIT;""")


def check_source_fence(db):
    """Ordinary logins must be blocked independently by the operator."""
    db = name(db)
    check(pg("postgres", f"""SELECT NOT pg_is_in_recovery() AND EXISTS (
        SELECT FROM pg_database WHERE datname='{db}' AND datconnlimit=0)
        AND NOT EXISTS (SELECT FROM pg_stat_activity WHERE datname='{db}'
            AND backend_type='client backend')
        AND NOT EXISTS (SELECT FROM pg_prepared_xacts WHERE database='{db}')""") == "t",
          "Stop source writers, fence ordinary logins and drain all clients before capture")


def snapshot(plan, folder, profile, db, *, returning=False, paired=False):
    check(not paired or returning, "Pair capture requires a fenced return source")
    source = plan["source"]
    if returning:
        check(db == load_plan(plan), "Unexpected recovery source")
        target(plan, profile)
        check_fence(db)
    else:
        check(not db.startswith("zstage_"), "Cannot capture a staging database")
        check_source_fence(db)
    topology = (drained_pair(plan) if paired else
                "NOT EXISTS(SELECT FROM ha_controllers) AND NOT EXISTS(SELECT FROM ha_sites)")
    check(pg(db, f"""SELECT NOT pg_is_in_recovery() AND ({topology})
             AND NOT EXISTS(SELECT FROM collector_health WHERE (stats->>'queued')::bigint>0
                 OR (stats->>'quarantined')::bigint>0)""") == "t",
          "Source topology, disabled workers, expired grants or queue checks failed")
    entries = inventory(profile, db)
    if returning:
        check(all(e == "MaterializedView" or e.removeprefix("Replicated") in analytics_schema.ENGINES
                  and e.startswith("Replicated") for e in entries.values()), "Non-replicated return source")
        entries = {k:v.removeprefix("Replicated") for k,v in entries.items()}
    tables = sorted(t for t, e in entries.items() if e in analytics_schema.ENGINES)
    check(len(tables) == source["tables"] and len(tables) > 0 and len(entries) == len(tables)+source["views"]
          and sum(v == "MaterializedView" for v in entries.values()) == source["views"],
          "Analytics inventory changed")
    check(shutil.disk_usage(folder.parent).free >
          2*(source["database_bytes"]+source["history_bytes"]) + 512*1024**2, "Insufficient staging space")
    folder.mkdir(mode=0o700)
    layout = pg_layout(db)
    counters = sequence_state(db, layout)
    before = pg_stats(db)
    for table in ("devices", "agents", "sensors", "sites"):
        if not returning:
            check(int(before[table][0]) == source[table], "Inventory changed. Refresh the plan")
    previous = ch_stats(profile, db, tables)
    if returning:
        check_history(profile, db, {"history":previous}, sum(n["data"] for n in plan["inventory"]["nodes"]))
    with (folder/"postgres.dump").open("xb") as stream:
        run(["/usr/sbin/runuser", "-u", "postgres", "--", PG+"pg_dump", "-Fc", "-n", "public",
             "--no-owner", "--no-privileges", "--lock-wait-timeout=10s", "-d", db], outgoing=stream)
    for t in tables:
        if int(previous[t][0]):
            with (folder/(t+".native")).open("xb") as stream:
                ch(profile, f"SELECT * FROM {db}.{t} FORMAT Native", outgoing=stream)
    check(before == pg_stats(db) and previous == ch_stats(profile, db, tables),
          "Source data changed. Keep writers paused, start a fresh snapshot")
    check(layout == pg_layout(db) and counters == sequence_state(db, layout),
          "Sequence or extension changes detected during capture")
    if returning:
        check_fence(db)
        check_history(profile, db, {"history":previous}, sum(n["data"] for n in plan["inventory"]["nodes"]))
    else:
        check_source_fence(db)
    data = dict(plan=plan, postgres=before, layout=layout, counters=counters, history=previous, engines=entries,
                drained_pair=paired,
                direction="return" if returning else "forward",
                files={f.name: digest(f) for f in folder.iterdir()})
    manifest = folder/"manifest.json"
    with manifest.open("x") as out:
        json.dump(data, out, sort_keys=True)
        out.flush()
        os.fsync(out.fileno())
    print("Snapshot complete", len(before), "PostgreSQL tables and", len(tables), "history tables")
    print("Manifest SHA-256", digest(manifest))


def verify_files(folder, expected, plan):
    check(not folder.is_symlink() and folder.is_dir() and folder.stat().st_uid == os.geteuid()
          and not folder.stat().st_mode & 0o077, "Use a private, owned snapshot directory")
    manifest = folder/"manifest.json"
    check(manifest.is_file() and not manifest.is_symlink() and digest(manifest) == expected,
          "Snapshot digest mismatch")
    data = json.loads(manifest.read_text())
    check(data["plan"] == plan, "Snapshot and plan differ")
    required = {"postgres.dump"} | {name(t)+".native" for t, s in data["history"].items() if int(s[0])}
    check(required == set(data["files"]), "Missing or unexpected snapshot entries")
    for f, expected_hash in data["files"].items():
        p = folder/f
        check(p.is_file() and not p.is_symlink() and p.stat().st_nlink == 1 and
              p.stat().st_uid == os.geteuid() and not p.stat().st_mode & 0o077 and
              digest(p) == expected_hash, "Snapshot file integrity check failed")
    return data

def target(plan, profile):
    conf = json.loads(Path("/etc/zenplus-ha/voters.json").read_text())
    hosts = plan["inventory"]["nodes"]
    check(set(conf["voters"]) == {"https://"+n["address"]+":2379" for n in hosts},
          "Target voters differ from plan")
    replica = ch(profile, "SELECT substitution FROM system.macros WHERE macro='replica'")
    check(any(n["data"] and n["name"] == replica and
              conf["own"] == "https://"+n["address"]+":2379" for n in hosts), "Wrong destination")
    return replica


def provision(plan, profile, stage):
    replica = target(plan, profile)
    check(not ch(profile, f"SELECT name FROM system.databases WHERE name='{stage}'"),
          "Staging database already exists")
    ch(profile, f"CREATE DATABASE {stage} ENGINE=Replicated('/zenplus-ha/migrations/{stage}', '1', '{replica}')")
    print("Empty namespace created on", replica)


def check_history(profile, stage, data, count):
    check(ch_stats(profile, stage, sorted(data["history"])) == data["history"],
          "Analytics verification failed")
    replicas = ch(profile, f"""SELECT count(),min(active_replicas),min(total_replicas),max(total_replicas),
        max(is_readonly),sum(queue_size) FROM system.replicas WHERE database='{stage}'""")
    check(replicas == f"{len(data['history'])}\t{count}\t{count}\t{count}\t0\t0",
          "Incomplete replica set. Wait for synchronization and verify again")


def restore(plan, folder, profile, stage, data, schema):
    check(data.get("direction","forward") == "forward", "Require a forward snapshot")
    target(plan, profile)
    count = sum(n["data"] for n in plan["inventory"]["nodes"])
    check(not inventory(profile, stage) and ch(profile,
          f"SELECT engine FROM system.databases WHERE name='{stage}'") == "Replicated",
          "Need a fresh replicated staging namespace")
    check(pg("postgres", f"""SELECT NOT pg_is_in_recovery()
             AND NOT EXISTS (SELECT FROM pg_database WHERE datname='{stage}')
             AND NOT EXISTS (SELECT FROM pg_roles WHERE rolname='{stage}')
             AND EXISTS (SELECT FROM pg_stat_replication WHERE state='streaming' AND sync_state IN ('sync','quorum'))""") == "t",
          "Need a synchronized PostgreSQL writer and unused staging names")
    check(schema.is_file() and not schema.is_symlink() and schema.stat().st_uid == 0
          and not schema.stat().st_mode & 0o022, "Use the trusted, root-owned release schema")
    rows = [json.loads(line) for line in schema.read_text().splitlines()]
    check({r["name"]: r["engine"] for r in rows} == data["engines"], "Release schema mismatch")
    ddl = analytics_schema.plan(rows, plan["inventory"]["cluster"])
    for item in ddl["tables"]:
        ch(profile, item["sql"].replace("zenplus.", stage+"."))
    deadline = time.monotonic()+90
    while True:
        try:
            check_history(profile, stage, {**data, "history":{t:["0","0","0"] for t in data["history"]}}, count)
            break
        except ValueError:
            check(time.monotonic() < deadline, "Empty replicas did not converge")
            time.sleep(2)
    restore_data(stage, folder, profile, data)
    check_history(profile, stage, data, count)
    for view in ddl["views_after_history_import"]:
        ch(profile, view["sql"].replace("zenplus.", stage+"."))
    print("Staged only. Verify on each data node. Cutover is disabled.")


def restore_data(stage, folder, profile, data):
    # Dedicated owner has no login, no role memberships and no cluster-wide privileges.
    pg("postgres", f"CREATE ROLE {stage} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;")
    pg("postgres", f"CREATE DATABASE {stage} OWNER {stage} TEMPLATE template0;")
    pg("postgres", f"REVOKE CONNECT ON DATABASE {stage} FROM PUBLIC;")
    # pg_dump -n public includes CREATE SCHEMA public. Preserve the empty
    # template schema under a private name. This new database has no clients.
    pg(stage, f"SET ROLE {stage}; ALTER SCHEMA public RENAME TO empty_template;")
    # Install only locally packaged, approved extensions before loading any user objects.
    extensions = data["layout"]["extensions"]
    if "amcheck" in extensions:
        pg(stage, "CREATE EXTENSION amcheck WITH SCHEMA pg_catalog;")
    if "pgcrypto" in extensions:
        pg(stage, "CREATE EXTENSION pgcrypto WITH SCHEMA empty_template;")
    with (folder/"postgres.dump").open("rb") as src:
        run(["/usr/sbin/runuser", "-u", "postgres", "--", PG+"pg_restore", "--no-owner",
             "--no-privileges", "--single-transaction", "--role="+stage, "-d", stage], incoming=src)
    if "pgcrypto" in extensions:
        pg(stage, "ALTER EXTENSION pgcrypto SET SCHEMA public;")
    check(pg_layout(stage) == data["layout"], "PostgreSQL extension or sequence definitions differ")
    # WAL can advance cached counters on failover. Check exact values on the initial writer.
    check(sequence_state(stage, data["layout"]) == data["counters"], "Sequence values differ")
    check(pg_stats(stage) == data["postgres"], "PostgreSQL verification failed")
    for t, stats in data["history"].items():
        if int(stats[0]):
            with (folder/(name(t)+".native")).open("rb") as f:
                ch(profile, f"INSERT INTO {stage}.{t} FORMAT Native", incoming=f)


def recovery_name(plan):
    return "zreturn_" + load_plan(plan).removeprefix("zstage_")


def restore_return(plan, folder, profile, data, schema, *, paired=False):
    """Rebuild the post-write image on a separate, clean standalone host."""
    stage = recovery_name(plan)
    check(data.get("direction") == "return", "Require a post-write return snapshot")
    check(data.get("drained_pair", False) is paired, "Explicit pair restore must match capture")
    if paired:
        drained_pair(plan)
    check(not Path("/etc/zenplus-ha/voters.json").exists(), "Use an independent recovery host")
    check(pg("postgres", f"""SELECT NOT pg_is_in_recovery()
        AND NOT EXISTS (SELECT FROM pg_stat_replication)
        AND NOT EXISTS (SELECT FROM pg_database WHERE datname IN ('zenplus','{stage}'))
        AND NOT EXISTS (SELECT FROM pg_roles WHERE rolname='{stage}')""") == "t",
        "Recovery requires an unused standalone PostgreSQL host")
    check(not ch(profile, f"SELECT name FROM system.databases WHERE name IN ('zenplus','{stage}')"),
          "Recovery requires unused standalone analytics")
    check(schema.is_file() and not schema.is_symlink() and schema.stat().st_uid == 0
          and not schema.stat().st_mode & 0o022, "Use trusted release schema")
    rows = [json.loads(line) for line in schema.read_text().splitlines()]
    check({r["name"]: r["engine"] for r in rows} == data["engines"], "Release schema mismatch")
    analytics_schema.plan(rows, plan["inventory"]["cluster"])
    ch(profile, f"CREATE DATABASE {stage} ENGINE=Atomic")
    for row in rows:
        if row["engine"] != "MaterializedView":
            ch(profile, row["create_table_query"].replace("zenplus.", stage+"."))
    restore_data(stage, folder, profile, data)
    for row in rows:
        if row["engine"] == "MaterializedView":
            ch(profile, row["create_table_query"].replace("zenplus.", stage+"."))
    check(inventory(profile, stage) == data["engines"], "Returned analytics schema differs")
    check(ch_stats(profile, stage, sorted(data["history"])) == data["history"], "Return history differs")
    if paired:
        detach_recovery(plan, stage)
    print(json.dumps(dict(recovered=stage, activated=False, detached=paired, tables=len(data["postgres"]),
                          samples=sum(int(r[0]) for r in data["history"].values()))))


def wait_local_postgres(timeout=30):
    """After a switchover, allow local recovery to finish before a read-only check."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            run(["/usr/sbin/runuser", "-u", "postgres", "--", PG+"pg_isready",
                 "-q", "-t", "2", "-d", "postgres"])
            return
        except RuntimeError:
            check(time.monotonic() < deadline, "Local PostgreSQL unavailable after switchover")
            time.sleep(1)


def verify(plan, profile, stage, data):
    wait_local_postgres()
    node = target(plan, profile)
    check(pg_layout(stage) == data["layout"], "PostgreSQL layout differs")
    check(pg_stats(stage) == data["postgres"], "PostgreSQL copy differs")
    expected = {n: ("Replicated"+e if e != "MaterializedView" else e) for n,e in data["engines"].items()}
    check(inventory(profile, stage) == expected, "Check the schema and materialized views")
    check_history(profile, stage, data, sum(n["data"] for n in plan["inventory"]["nodes"]))
    print(json.dumps(dict(node=node, stage=stage, plan_id=plan["plan_id"], cutover=False,
                          tables=len(data["postgres"]), analytics=len(data["history"]),
                          views=len(expected)-len(data["history"]),
                          samples=sum(int(s[0]) for s in data["history"].values()))))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["snapshot","provision","restore","verify",
                                           "fence-return","capture-return","restore-return"])
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--folder", type=Path)
    parser.add_argument("--source", default="zenplus")
    parser.add_argument("--schema", type=Path)
    parser.add_argument("--digest")
    parser.add_argument("--drained-pair", action="store_true",
                        help="Capture a stopped rehearsal pair or detach only its standalone restore")
    parser.add_argument("--profile", type=Path, default=Path("/etc/zenplus-ha/client.xml"))
    opts = parser.parse_args()
    check(not opts.drained_pair or opts.action in {"capture-return", "restore-return"},
          "Use --drained-pair only for an offline return")
    os.umask(0o077)
    check(os.geteuid() == 0, "Run from the restricted offline provisioning console")
    profile = opts.profile
    check(profile.is_absolute() and profile.is_file() and not profile.is_symlink()
          and profile.stat().st_uid == 0 and not profile.stat().st_mode & 0o077, "Private local profile required")
    plan = json.loads(opts.plan.read_text())
    stage = load_plan(plan)
    if opts.action == "fence-return":
        fence_return(plan, profile, stage)
        return
    if opts.action == "provision":
        provision(plan, profile, stage)
        return
    check(opts.folder and opts.folder.is_absolute(), "Use an absolute private directory")
    if opts.action == "snapshot":
        snapshot(plan, opts.folder, profile, name(opts.source))
        return
    if opts.action == "capture-return":
        snapshot(plan, opts.folder, profile, stage, returning=True, paired=opts.drained_pair)
        return
    data = verify_files(opts.folder, opts.digest, plan)
    if opts.action == "restore-return":
        check(opts.schema, "Supply the release schema")
        restore_return(plan, opts.folder, profile, data, opts.schema, paired=opts.drained_pair)
        return
    if opts.action == "restore":
        check(opts.schema, "Supply the release schema")
        restore(plan, opts.folder, profile, stage, data, opts.schema)
    else:
        verify(plan, profile, stage, data)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, RuntimeError, sp.TimeoutExpired) as exc:
        print("Staging stopped.", str(exc) if type(exc) in (RuntimeError, ValueError)
              else type(exc).__name__, file=sys.stderr)
        sys.exit(1)
