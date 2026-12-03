#!/usr/bin/env python3
"""Run the real OTA hook (scripts/upgrade-clickhouse.py) against real images,
laid out the way an appliance is: compose file, override, /data bind mounts,
backups disk, the ``docker load`` archive built by scripts/clickhouse_image.py.

CI only, as root (sudo -E): it writes /data, /etc/zenplus and /var/lib/zenplus-updater.

  0. a file named like a data part (damaged data, as on .221) is refused before
     anything changes; an object already unreadable on the running version (as
     on oly) is reported and does not fail the upgrade or the revert;
  1. 24.10 with the real schema and seeded rows; the hook upgrades it to the
     first path step from the loaded archive (no registry pull);
  2. the rollback step puts 24.10 back (on the same data, or from the backup);
  3. the hook upgrades again, then the operator restore (--restore-backup)
     brings back 24.10 from the pre-upgrade backup;
  4. large data: a FREEZE snapshot instead of a backup, rollback keeps it,
     the operator restore refuses it;
  5. a final upgrade, and a re-run that changes nothing.

After every phase the content hash of every table must equal the original.

  sudo -E python scripts/dev/clickhouse-upgrade/hook_test.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
WORK = Path("/tmp/chup")
ZENPLUS = WORK / "zenplus"
PACKAGE = WORK / "pkg"
STATE = Path("/var/lib/zenplus-updater/clickhouse-upgrade.json")


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


harness = load("harness", Path(__file__).with_name("run.py"))  # seed/snapshot/query helpers
image = load("clickhouse_image", ROOT / "scripts" / "clickhouse_image.py")
hook_module = load("upgrade_clickhouse", ROOT / "scripts" / "upgrade-clickhouse.py")


def version() -> str:
    return harness.query("SELECT version()").strip()


def hook(*args: str, expect: int = 0, env_extra: dict | None = None) -> str:
    env = {**os.environ, "ZENPLUS_DIR": str(ZENPLUS), **(env_extra or {})}
    env.pop("CLICKHOUSE_PASSWORD", None)  # the hook reads .env like on an appliance
    script = PACKAGE / "code" / "scripts" / ("upgrade-clickhouse-rollback.py" if args == ("rollback",)
                                             else "upgrade-clickhouse.py")
    argv = [] if args == ("rollback",) else list(args)
    result = subprocess.run([sys.executable, str(script), *argv], env=env, capture_output=True,
                            text=True, timeout=1500, cwd=ZENPLUS)
    print(result.stdout + result.stderr, flush=True)
    assert result.returncode == expect, f"hook {args} exited {result.returncode}, expected {expect}"
    return result.stdout + result.stderr


def state() -> dict:
    return json.loads(STATE.read_text())


def same_data(expected: dict, label: str) -> None:
    after = harness.snapshot()
    assert set(after) == set(expected), f"{label}: tables changed {set(after) ^ set(expected)}"
    for name, old in expected.items():
        assert after[name] == old, f"{label}: {name} changed {old} -> {after[name]}"
    print(f"OK {label}: {version()}, {len(after)} tables/views identical", flush=True)


def setup(path: dict) -> None:
    shutil.rmtree(WORK, ignore_errors=True)
    for directory in ("/data/clickhouse", "/data/backups/clickhouse",
                      "/etc/zenplus/clickhouse/config.d", "/etc/zenplus/clickhouse/users.d"):
        Path(directory).mkdir(parents=True, exist_ok=True)
    os.chown("/data/backups/clickhouse", 101, 101)  # as scripts/setup-storage.sh does
    shutil.copy(ROOT / "docker/clickhouse/zenplus_logging.xml", "/etc/zenplus/clickhouse/config.d/")
    shutil.copy(ROOT / "docker/clickhouse/zenplus_profile.xml", "/etc/zenplus/clickhouse/users.d/")
    (ZENPLUS / "docker" / "clickhouse").mkdir(parents=True)
    (ZENPLUS / "scripts").mkdir()
    shutil.copy(ROOT / "docker-compose.yml", ZENPLUS)
    shutil.copy(ROOT / "docker/clickhouse/backup_disk.xml", ZENPLUS / "docker" / "clickhouse")
    shutil.copy(ROOT / "scripts/init-clickhouse.sql", ZENPLUS / "scripts")
    (ZENPLUS / ".env").write_text(f"CLICKHOUSE_PASSWORD={harness.PASSWORD}\n")
    # The appliance's pin (pin-clickhouse-image.py) names the running 24.10 image.
    from_ref = f"{path['image']}:{path['from']['tag']}"
    harness.sh(["docker", "pull", "-q", from_ref], timeout=900)
    (ZENPLUS / "docker-compose.override.yml").write_text(hook_module.override_text(from_ref)
                                                         .replace("    pull_policy: never\n", ""))
    subprocess.run(["docker", "compose", "up", "-d", "clickhouse"], cwd=ZENPLUS, check=True)
    hook_module.ZENPLUS_DIR = ZENPLUS
    hook_module.wait_healthy(300)

    # The package: the hook scripts and the verified image archive of step 1.
    scripts = PACKAGE / "code" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("upgrade-clickhouse.py", "upgrade-clickhouse-rollback.py", "pin-clickhouse-image.py"):
        shutil.copy2(ROOT / "scripts" / name, scripts / name)
    (PACKAGE / "manifest.json").write_text(json.dumps({"update_id": str(uuid.uuid4())}))
    step = path["steps"][0]
    if not step.get("digest"):
        step = {**step, **image.resolve(step["tag"], path["image"])}
    target = image.fetch(step, path["image"], PACKAGE / image.OUTPUT_DIR,
                         from_series=path["from"]["series"])
    # The phase 1 harness pulled the same image by tag: remove it, so the
    # upgrade can only use what the archive loads.
    subprocess.run(["docker", "image", "rm", "-f", target["image_id"]], capture_output=True)
    present = subprocess.run(["docker", "image", "inspect", target["image_id"]], capture_output=True)
    assert present.returncode != 0, "the step's image must come from the archive, not be present already"
    print(f"package: {target['local_ref']} ({target['archive_size'] // 2**20} MB)", flush=True)


def main() -> int:
    if os.geteuid() != 0:
        raise SystemExit("run as root (sudo -E)")
    path = json.loads(image.PATH_FILE.read_text())
    first = path["steps"][0]["series"]
    from_series = path["from"]["series"]
    setup(path)
    harness.query((ZENPLUS / "scripts" / "init-clickhouse.sql").read_text())
    harness.ch_migrate()
    assert harness.seed(), "nothing could be seeded"
    original = harness.snapshot()
    print(f"OK {version()}: {len(original)} tables/views seeded", flush=True)

    # 0. damaged data (a file named like a part, as on .221) is refused before any change
    path = harness.query("SELECT arrayJoin(data_paths) FROM system.tables "
                         "WHERE database = 'zenplus' AND name = 'ping_metrics'").strip()
    stray = Path("/data/clickhouse") / path.removeprefix("/var/lib/clickhouse/") / "202610_24854_35082_3320"
    stray.write_bytes(b"")
    override_before = (ZENPLUS / "docker-compose.override.yml").read_text()
    out = hook(expect=1)
    assert "named like data parts that are not directories" in out and "zenplus.ping_metrics (1)" in out, out
    assert version().startswith(from_series + "."), version()
    assert (ZENPLUS / "docker-compose.override.yml").read_text() == override_before
    assert not (Path("/data/backups/clickhouse") / "clickhouse-upgrade").exists(), "no backup was started"
    assert state()["status"] == "refused_damaged_parts"
    stray.unlink()
    print("OK damaged data refused, nothing changed", flush=True)

    # 0b. an object already unreadable on the running version (as oly's
    # service_metrics_5m) is reported, never blamed on the upgrade
    harness.query("CREATE TABLE zenplus.chup_ci_t (a UInt8) ENGINE = MergeTree ORDER BY tuple(); "
                  "CREATE VIEW zenplus.chup_ci_v AS SELECT a FROM zenplus.chup_ci_t; "
                  "DROP TABLE zenplus.chup_ci_t SYNC SETTINGS check_table_dependencies = 0")
    broken = harness.sh(["docker", "exec", "-i", harness.CONTAINER, "clickhouse-client", "--password",
                         harness.PASSWORD, "-q", "SELECT * FROM zenplus.chup_ci_v LIMIT 0"], check=False)
    assert broken.returncode != 0, "the view must already be unreadable on the running version"
    out = hook()
    assert "already unreadable" in out and "chup_ci_v" in out and "rehearsal on " + first in out, out
    assert state()["status"] == "upgraded" and "chup_ci_v" in (state().get("warnings") or "")
    hook("rollback")
    assert state()["status"] == "reverted", state()
    harness.query("DROP VIEW zenplus.chup_ci_v")
    print("OK already-unreadable view reported, upgrade and revert unaffected", flush=True)

    # 1. upgrade from the archive (the rehearsal runs first, on copies of real parts)
    out = hook()
    assert "rehearsal on " + first in out and "real data parts" in out, out
    assert version().startswith(first + "."), version()
    assert state()["status"] == "upgraded"
    override = (ZENPLUS / "docker-compose.override.yml").read_text()
    assert "zenplus-local/clickhouse-server:" in override and "pull_policy: never" in override
    assert (Path("/data/backups/clickhouse") / state()["backup"]).is_dir()
    pin = json.loads(Path("/var/lib/zenplus-updater/clickhouse-image.json").read_text())
    assert pin["status"] == "pinned" and pin["image"].startswith("zenplus-local/"), pin
    same_data(original, f"upgraded to {first}")  # also merges every table on the new version

    # 2. the update rolls back
    hook("rollback")
    assert state()["status"] in ("reverted", "restored"), state()["status"]
    assert version().startswith(from_series + "."), version()
    print(f"rollback outcome: {state()['status']}", flush=True)
    same_data(original, f"rolled back to {from_series}")
    hook("rollback")  # nothing left to undo
    assert state()["status"] in ("reverted", "restored")

    # 3. upgrade again, then the operator restores the pre-upgrade backup
    hook()
    assert version().startswith(first + ".") and state()["status"] == "upgraded"
    backups = list((Path("/data/backups/clickhouse") / "clickhouse-upgrade").iterdir())
    assert len(backups) == 1, f"earlier pre-upgrade backups are pruned: {backups}"
    harness.seed()  # rows written on the new version are not in the backup
    hook("--restore-backup")
    assert state()["status"] == "restored" and version().startswith(from_series + ".")
    assert Path(state()["set_aside"]).is_dir(), "the replaced data directory is kept"
    same_data(original, f"restored backup on {from_series}")

    # 4. large data: a FREEZE snapshot instead of a backup (threshold forced to 0)
    large = {"ZENPLUS_CLICKHOUSE_SNAPSHOT_ABOVE_BYTES": "0"}
    shadow = Path("/data/clickhouse/shadow")
    out = hook(env_extra=large)
    assert "safety copy: freeze" in out and version().startswith(first + "."), out
    assert state()["status"] == "upgraded" and state()["backup_kind"] == "freeze" and state()["backup"] is None
    snap = state()["snapshot_name"]
    assert (shadow / snap).is_dir() and any((shadow / snap).rglob("checksums.txt")), "frozen parts exist"
    assert not list((Path("/data/backups/clickhouse") / "clickhouse-upgrade").iterdir()), "earlier backups pruned"
    same_data(original, f"upgraded to {first} with a snapshot")
    hook("rollback")  # undo on the same data; a snapshot is never restored automatically
    assert state()["status"] == "reverted" and version().startswith(from_series + "."), state()["status"]
    same_data(original, f"rolled back to {from_series} (snapshot kept)")
    assert (shadow / snap).is_dir()
    hook("--restore-backup", expect=1)  # refused: a snapshot is restored by hand

    # 5. upgrade once more (snapshot); a re-run changes nothing
    hook(env_extra=large)
    assert version().startswith(first + ".") and state()["status"] == "upgraded"
    newer = state()["snapshot_name"]
    assert [p.name for p in shadow.iterdir() if p.name.startswith("chup_")] == [newer], "earlier snapshot pruned"
    out = hook(env_extra=large)
    assert "already at or above" in out
    same_data(original, f"final {first}")
    print(f"PASSED: hook upgrade {from_series} -> {first}, rollback, backup restore, snapshot path, re-run")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        subprocess.run(["docker", "compose", "down"], cwd=ZENPLUS, capture_output=True)
