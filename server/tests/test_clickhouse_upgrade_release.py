"""ClickHouse upgrade releases: the path file, the verified image fetch, the
appliance hook's guards and where the builder puts the steps.

The real upgrade (backup, docker load, recreate, verify, revert, restore) runs
against real images in CI: scripts/dev/clickhouse-upgrade/hook_test.py.
"""
import gzip
import hashlib
import http.server
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
HOOK = SCRIPTS / "upgrade-clickhouse.py"
ROLLBACK = SCRIPTS / "upgrade-clickhouse-rollback.py"
PIN = SCRIPTS / "pin-clickhouse-image.py"
PATH_FILE = SCRIPTS / "clickhouse-upgrade-path.json"
SHA = re.compile(r"^sha256:[0-9a-f]{64}$")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


clickhouse_image = load("clickhouse_image", SCRIPTS / "clickhouse_image.py")


# ── path file ────────────────────────────────────────────────────────────────

def test_path_steps_every_lts_in_order_and_each_accepts_only_the_previous_one():
    path = json.loads(PATH_FILE.read_text())
    assert path["image"] == "clickhouse/clickhouse-server"
    series = [path["from"]["series"]] + [s["series"] for s in path["steps"]]
    assert series == ["24.10", "25.3", "25.8", "26.3", "26.8"]
    assert path["steps"][0]["accepts"] == ["24."]
    releases = []
    for previous, step in zip(series, path["steps"]):
        assert step["tag"] == f"{step['series']}-alpine"
        if step is not path["steps"][0]:
            assert step["accepts"] == [previous + "."]
        pinned = [step["digest"], step["image_id"]]
        assert pinned == [None, None] or all(SHA.match(d) for d in pinned)
        if step["release"] is not None:
            assert all(pinned), "a step that ships must be pinned"
            assert re.match(r"^\d+\.\d+\.\d+$", step["release"])
            releases.append(tuple(int(p) for p in step["release"].split(".")))
    assert releases == sorted(set(releases)), "each step ships in its own, later release"


def test_build_for_release_is_a_no_op_for_a_version_that_ships_no_step(tmp_path):
    assert clickhouse_image.build_for_release("0.0.1", tmp_path) is None
    assert not (tmp_path / clickhouse_image.OUTPUT_DIR).exists()


# ── verified fetch (fake registry) ───────────────────────────────────────────

def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def fake_image():
    layers_plain = [b"layer-one" * 1000, b"layer-two" * 500]
    layers = [gzip.compress(p, mtime=0) for p in layers_plain]
    config = json.dumps({"os": "linux", "architecture": "amd64",
                         "rootfs": {"type": "layers", "diff_ids": [sha(p) for p in layers_plain]}}).encode()
    manifest = json.dumps({
        "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": sha(config), "size": len(config)},
        "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": sha(l), "size": len(l)}
                   for l in layers]}).encode()
    blobs = {sha(config): config, **{sha(l): l for l in layers}}
    return manifest, blobs, config, layers_plain


class FakeRegistry:
    def __init__(self, manifest, blobs, media="application/vnd.oci.image.manifest.v1+json"):
        self.manifest_body, self.blobs, self.media = manifest, blobs, media

    def __call__(self, repository):
        return self

    def manifest(self, ref):
        return self.manifest_body, self.media

    def open(self, kind, ref, accept=()):
        assert kind == "blobs"
        return io.BytesIO(self.blobs[ref])


def step_for(manifest, config):
    return {"series": "25.3", "tag": "25.3-alpine", "accepts": ["24."],
            "digest": sha(manifest), "image_id": sha(config), "release": "9.9.9"}


def test_fetch_writes_a_deterministic_docker_load_archive(tmp_path, monkeypatch):
    manifest, blobs, config, plain = fake_image()
    monkeypatch.setattr(clickhouse_image, "Registry", FakeRegistry(manifest, blobs))
    step = step_for(manifest, config)
    target = clickhouse_image.fetch(step, "clickhouse/clickhouse-server", tmp_path / "a", from_series="24.10")
    again = clickhouse_image.fetch(step, "clickhouse/clickhouse-server", tmp_path / "b", from_series="24.10")
    assert target["archive_sha256"] == again["archive_sha256"]
    assert target["local_ref"] == f"zenplus-local/clickhouse-server:25.3-alpine-{sha(config)[7:19]}"
    assert target["diff_ids"] == [sha(p) for p in plain]
    assert json.loads((tmp_path / "a" / "target.json").read_text()) == target
    assert not (tmp_path / "a" / ".blobs").exists()
    with tarfile.open(tmp_path / "a" / "image.tar") as tar:
        load_manifest = json.loads(tar.extractfile("manifest.json").read())
        assert load_manifest == [{"Config": f"blobs/sha256/{sha(config)[7:]}",
                                  "RepoTags": [target["local_ref"]],
                                  "Layers": [f"blobs/sha256/{d[7:]}" for d in
                                             [json.loads(manifest)["layers"][0]["digest"],
                                              json.loads(manifest)["layers"][1]["digest"]]]}]
        assert all(m.mtime == 0 and m.uid == 0 for m in tar.getmembers())


@pytest.mark.parametrize("tamper", ["layer", "manifest", "config_pin", "diff_id", "platform", "index"])
def test_fetch_refuses_anything_but_the_pinned_image(tmp_path, monkeypatch, tamper):
    manifest, blobs, config, _ = fake_image()
    step = step_for(manifest, config)
    media = "application/vnd.oci.image.manifest.v1+json"
    if tamper == "layer":
        digest = json.loads(manifest)["layers"][0]["digest"]
        blobs = {**blobs, digest: blobs[digest][:-4] + b"evil"}
    elif tamper == "manifest":
        manifest = manifest.replace(b'"schemaVersion": 2', b'"schemaVersion":  2')
    elif tamper == "config_pin":
        step["image_id"] = "sha256:" + "0" * 64
    elif tamper in ("diff_id", "platform"):
        doc = json.loads(config)
        if tamper == "diff_id":
            doc["rootfs"]["diff_ids"][1] = "sha256:" + "1" * 64
        else:
            doc["architecture"] = "arm64"
        config = json.dumps(doc).encode()
        doc_m = json.loads(manifest)
        doc_m["config"]["digest"] = sha(config)
        manifest = json.dumps(doc_m).encode()
        blobs = {**blobs, sha(config): config}
        step = step_for(manifest, config)
    elif tamper == "index":
        media = "application/vnd.oci.image.index.v1+json"
    monkeypatch.setattr(clickhouse_image, "Registry", FakeRegistry(manifest, blobs, media))
    with pytest.raises(clickhouse_image.ImageError):
        clickhouse_image.fetch(step, "clickhouse/clickhouse-server", tmp_path / "out", from_series="24.10")
    assert not (tmp_path / "out" / "target.json").exists()


def test_the_registry_token_never_follows_a_redirect_and_transient_errors_retry(monkeypatch):
    seen = []

    def urlopen(request, timeout):
        seen.append(request)
        if len(seen) == 1:
            raise clickhouse_image.urllib.error.HTTPError(request.full_url, 503, "busy", {}, None)
        return io.BytesIO(b"blob")

    registry = clickhouse_image.Registry("clickhouse/clickhouse-server")
    registry._token = "t0ken"
    monkeypatch.setattr(clickhouse_image.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(clickhouse_image.time, "sleep", lambda s: None)
    assert registry.open("blobs", "sha256:" + "a" * 64).read() == b"blob"
    assert len(seen) == 2
    request = seen[-1]
    assert request.unredirected_hdrs.get("Authorization") == "Bearer t0ken"
    assert "Authorization" not in request.headers  # urllib copies only these to a redirect

    def refuse(request, timeout):
        raise clickhouse_image.urllib.error.HTTPError(request.full_url, 400, "bad", {}, None)

    monkeypatch.setattr(clickhouse_image.urllib.request, "urlopen", refuse)
    with pytest.raises(clickhouse_image.ImageError, match="HTTP 400"):
        registry.open("blobs", "sha256:" + "a" * 64)


def test_fetch_refuses_an_unpinned_step(tmp_path):
    with pytest.raises(clickhouse_image.ImageError, match="not pinned"):
        clickhouse_image.fetch({"series": "25.3", "digest": None, "image_id": None},
                               "clickhouse/clickhouse-server", tmp_path, from_series="24.10")


# ── appliance hook guards ────────────────────────────────────────────────────

class Version(http.server.BaseHTTPRequestHandler):
    version = "24.10.2.80"

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        body = (self.version + "\n").encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def clickhouse_http():
    server = http.server.HTTPServer(("127.0.0.1", 0), Version)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()


def package(tmp_path, *, target=True, update_id="u-1"):
    pkg = tmp_path / "pkg"
    (pkg / "code" / "scripts").mkdir(parents=True)
    for script in (HOOK, ROLLBACK):
        shutil.copy2(script, pkg / "code" / "scripts" / script.name)
    (pkg / "manifest.json").write_text(json.dumps({"update_id": update_id}))
    if target:
        (pkg / "clickhouse-image").mkdir()
        (pkg / "clickhouse-image" / "target.json").write_text(json.dumps({
            "series": "25.3", "accepts": ["24."], "archive": "image.tar", "archive_sha256": "0" * 64,
            "archive_size": 1, "image_id": "sha256:" + "a" * 64, "diff_ids": [],
            "local_ref": "zenplus-local/clickhouse-server:25.3-alpine-aaaaaaaaaaaa"}))
    return pkg


def run_hook(tmp_path, pkg, *args, container=True, http=None, script=HOOK.name):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "docker.log"
    inspect = "echo sha256:running" if container else "echo 'No such object' >&2; exit 1"
    (bin_dir / "docker").write_text(f"""#!/bin/sh
echo "$@" >> {log}
case "$1" in
  inspect) {inspect} ;;
  *) echo "unexpected docker $1" >&2; exit 9 ;;
esac
""")
    (bin_dir / "docker").chmod(0o755)
    opt = tmp_path / "opt"
    opt.mkdir(exist_ok=True)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "ZENPLUS_DIR": str(opt),
           "ZENPLUS_CLICKHOUSE_UPGRADE_STATE": str(tmp_path / "state.json"),
           "CLICKHOUSE_PASSWORD": "test",
           "ZENPLUS_CLICKHOUSE_HTTP": f"http://127.0.0.1:{http.server_port}/" if http else "http://127.0.0.1:9/"}
    result = subprocess.run([sys.executable, str(pkg / "code" / "scripts" / script), *args],
                            env=env, capture_output=True, text=True, timeout=60)
    calls = log.read_text() if log.exists() else ""
    return result, calls


def test_a_release_without_an_image_does_nothing(tmp_path):
    result, calls = run_hook(tmp_path, package(tmp_path, target=False))
    assert result.returncode == 0 and "nothing to do" in result.stdout and calls == ""


def test_no_container_is_recorded_and_skipped(tmp_path):
    result, _ = run_hook(tmp_path, package(tmp_path), container=False)
    assert result.returncode == 0
    assert json.loads((tmp_path / "state.json").read_text())["status"] == "no_container"


@pytest.mark.parametrize("version,code,text", [
    ("23.8.16.40", 1, "cannot be upgraded to 25.3"),
    ("25.3.14.14", 0, "already at or above 25.3"),
    ("25.8.1.1", 0, "already at or above 25.3"),
])
def test_only_an_accepted_version_is_upgraded(tmp_path, clickhouse_http, version, code, text):
    Version.version = version
    result, calls = run_hook(tmp_path, package(tmp_path), http=clickhouse_http)
    assert result.returncode == code, result.stderr
    assert text in result.stdout + result.stderr
    assert "compose" not in calls and "load" not in calls
    assert not (tmp_path / "opt" / "docker-compose.override.yml").exists()


def test_an_appliance_local_override_stops_the_upgrade_before_any_change(tmp_path, clickhouse_http):
    Version.version = "24.10.2.80"
    (tmp_path / "opt").mkdir()
    local = "services:\n  clickhouse:\n    mem_limit: 4g\n"
    (tmp_path / "opt" / "docker-compose.override.yml").write_text(local)
    result, calls = run_hook(tmp_path, package(tmp_path), http=clickhouse_http)
    assert result.returncode == 1 and "appliance-local edit" in result.stderr
    assert (tmp_path / "opt" / "docker-compose.override.yml").read_text() == local
    assert "compose" not in calls and "load" not in calls


@pytest.mark.parametrize("state,reason", [
    ({}, "no ClickHouse upgrade to undo"),
    ({"status": "reverted", "update_id": "u-1"}, "no ClickHouse upgrade to undo"),
    ({"status": "upgraded", "update_id": "u-0", "started_at": "2026-12-02T10:00:00Z"}, "another update"),
    ({"status": "upgraded", "update_id": "u-1", "started_at": "2020-01-01T00:00:00Z"}, "rollback window"),
])
def test_rollback_undoes_only_an_upgrade_of_this_update(tmp_path, state, reason):
    if state:
        (tmp_path / "state.json").write_text(json.dumps(state))
    result, calls = run_hook(tmp_path, package(tmp_path), script=ROLLBACK.name)
    assert result.returncode == 0 and reason in result.stdout
    assert calls == ""


def test_hook_and_pin_share_the_override_format():
    hook = load("upgrade_clickhouse", HOOK)
    pin = load("pin_clickhouse_image", PIN)
    assert hook.MARKER == pin.MARKER
    assert hook.override_text("x").startswith(pin.override_text("x"))
    assert hook.override_text("x").endswith("    pull_policy: never\n")
    assert pin.LOCAL_REPOSITORY == clickhouse_image.LOCAL_REPOSITORY
    for script in (HOOK, ROLLBACK):
        assert os.access(script, os.X_OK) and script.read_text().startswith("#!/usr/bin/python3\n")


def test_pin_keeps_a_loaded_image_pinned_even_if_it_was_also_pulled(tmp_path):
    ref = "zenplus-local/clickhouse-server:25.3-alpine-aaaaaaaaaaaa"
    opt = tmp_path / "opt"
    opt.mkdir()
    pin = load("pin_clickhouse_image", PIN)
    hook = load("upgrade_clickhouse", HOOK)
    (opt / "docker-compose.override.yml").write_text(hook.override_text(ref))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(f"""#!/bin/sh
case "$*" in
  "inspect --format {{{{.Image}}}} zenplus-clickhouse") echo sha256:loaded ;;
  "image inspect --format {{{{json .RepoDigests}}}} sha256:loaded") echo '["clickhouse/clickhouse-server@sha256:{"b" * 64}"]' ;;
  "image inspect --format {{{{.Id}}}} {ref}") echo sha256:loaded ;;
  *) echo "unexpected $*" >&2; exit 9 ;;
esac
""")
    (bin_dir / "docker").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "ZENPLUS_DIR": str(opt),
           "ZENPLUS_CLICKHOUSE_PIN_STATE": str(tmp_path / "pin.json")}
    result = subprocess.run([sys.executable, str(PIN)], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / "pin.json").read_text())["status"] == "pinned"
    assert json.loads((tmp_path / "pin.json").read_text())["image"] == ref
    assert (opt / "docker-compose.override.yml").read_text() == hook.override_text(ref)
    assert pin  # imported for the shared constants above


# ── builder ──────────────────────────────────────────────────────────────────

def test_builder_places_the_upgrade_after_storage_setup_and_before_the_schema_gate():
    source = (SCRIPTS / "build-release.py").read_text()
    upgrade = source.index('"script": "code/scripts/upgrade-clickhouse.py"')
    assert source.index('"script": "code/scripts/setup-storage.sh"') < upgrade
    assert upgrade < source.index('"script": "code/scripts/sync-schema.py"')
    rollback = source.index('"script": "code/scripts/upgrade-clickhouse-rollback.py"')
    assert source.index('"rollback_steps": [') < rollback
    assert rollback < source.index('"script": "code/scripts/ota-restore-backup.py"',
                                   source.index('"rollback_steps": ['))
    assert rollback < source.index('"script": "code/scripts/ota-reconcile-storage-rollback.sh"')
    assert "clickhouse_image.build_for_release(version, build_dir)" in source


def test_damaged_parts_finds_part_names_that_are_not_directories(tmp_path, monkeypatch):
    hook = load("upgrade_clickhouse", HOOK)
    table = tmp_path / "store" / "2cf" / "2cf06ba5"
    (table / "202612_141766_148208_1301").mkdir(parents=True)       # a real part
    (table / "detached").mkdir()
    (table / "format_version.txt").write_text("1")
    (table / "mutation_2.txt").write_text("")
    (table / "202610_24854_35082_3320").write_bytes(b"")             # damaged, as on .221
    (table / "20261006_943_943_0").write_bytes(b"x")                 # daily partition
    (table / "all_1_1_0").symlink_to(table / "202612_141766_148208_1301")
    monkeypatch.setattr(hook, "mount_source", lambda destination: tmp_path)
    monkeypatch.setattr(hook, "rows", lambda sql: [
        ["zenplus", "service_metrics", "/var/lib/clickhouse/store/2cf/2cf06ba5/"],
        ["zenplus", "gone", "/var/lib/clickhouse/store/xyz/missing/"],
        ["other", "elsewhere", "/mnt/other/store/"],
    ])
    assert hook.damaged_parts() == {"zenplus.service_metrics":
                                    ["20261006_943_943_0", "202610_24854_35082_3320", "all_1_1_0"]}


def test_damaged_data_is_refused_before_the_backup():
    source = HOOK.read_text()
    upgrade = source[source.index("def upgrade()"):]
    assert upgrade.index("damaged_parts()") < upgrade.index("before = snapshot()") < upgrade.index("backup(name)")


def test_backup_and_restore_run_without_the_server_side_time_limit(monkeypatch):
    # 1.25.42 sent max_execution_time=120 with BACKUP ... ASYNC; the backup
    # inherited it and ClickHouse cancelled it after 120 s on oly-scan-app-ub.
    hook = load("upgrade_clickhouse", HOOK)
    urls = []

    def urlopen(request, timeout):
        urls.append(request.full_url)
        return io.BytesIO(b"op-1\tCREATING_BACKUP\n")

    monkeypatch.setattr(hook.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(hook, "wait_operation", lambda *a: None)
    hook.query("SELECT 1")
    hook.backup("clickhouse-upgrade/x")
    assert urls[0].endswith("?max_execution_time=120")
    assert urls[1].endswith("?max_execution_time=0")
    source = HOOK.read_text()
    assert "RESTORE DATABASE {DATABASE} FROM Disk('backups', '{name}') ASYNC\", max_execution_time=0" in source


def test_freeze_snapshots_every_mergetree_table_without_a_time_limit(monkeypatch):
    hook = load("upgrade_clickhouse", HOOK)
    sent = []
    monkeypatch.setattr(hook, "rows", lambda sql, **kw: [["ping_metrics"], [".inner_id.1234"]])
    monkeypatch.setattr(hook, "query", lambda sql, **kw: sent.append((sql, kw)) or "")
    assert hook.freeze("chup_x") == 2
    assert sent == [("ALTER TABLE zenplus.`ping_metrics` FREEZE WITH NAME 'chup_x'", {"timeout": 900, "max_execution_time": 0}),
                    ("ALTER TABLE zenplus.`.inner_id.1234` FREEZE WITH NAME 'chup_x'", {"timeout": 900, "max_execution_time": 0})]


def test_a_freeze_snapshot_is_never_restored_automatically():
    hook = load("upgrade_clickhouse", HOOK)
    with pytest.raises(hook.UpgradeError, match="FREEZE snapshot .shadow/chup_x., not a backup"):
        hook.restore_backup({"backup_kind": "freeze", "snapshot_name": "chup_x"})


def test_large_data_gets_a_snapshot_small_data_a_backup():
    hook = load("upgrade_clickhouse", HOOK)
    assert hook.SNAPSHOT_ABOVE_BYTES == 20 * (1 << 30)
    source = HOOK.read_text()
    assert 'kind = "freeze" if before["bytes"] > SNAPSHOT_ABOVE_BYTES else "backup"' in source
    upgrade = source[source.index("def upgrade()"):]
    order = [upgrade.index(step) for step in ("damaged_parts()", "stuck_mutations()", "readability(before",
                                               "load_image(target)", "rehearse(target, before)",
                                               "backup(name)", "freeze(snapshot_name)", "recreate()")]
    assert order == sorted(order), "checks and the rehearsal come before any safety copy or change"


def test_tables_unreadable_before_the_upgrade_are_reported_not_blamed(monkeypatch):
    hook = load("upgrade_clickhouse", HOOK)
    tables = {"ping_metrics": "MergeTree", "service_metrics_5m": "MergeTree", "old_view": "View"}
    broken_now = {"service_metrics_5m": "Column `ts` not found"}
    sent = []

    def query(sql, **kw):
        sent.append(sql)
        for name, error in broken_now.items():
            if f"`{name}`" in sql and sql.startswith("SELECT"):
                raise hook.UpgradeError("ClickHouse refused a query: " + error)
        return ""

    monkeypatch.setattr(hook, "query", query)
    monkeypatch.setattr(hook, "rows", lambda sql, **kw: [[n, e] for n, e in tables.items()])
    monkeypatch.setattr(hook, "snapshot", lambda: {"tables": tables, "rows": {"ping_metrics": 10}, "detached": 0})
    assert hook.readability(tables) == {"service_metrics_5m": "Column `ts` not found"}
    assert "SELECT * FROM zenplus.`old_view` LIMIT 0 FORMAT Null" in sent  # analysed, not scanned
    before = {"tables": tables, "rows": {"ping_metrics": 10, "service_metrics_5m": 99}, "detached": 0,
              "unreadable": {"service_metrics_5m": "Column `ts` not found"}}
    hook.verify(before, "ClickHouse 25.3")  # the known failure and its row count are not held against it
    broken_now["ping_metrics"] = "new failure"
    with pytest.raises(hook.UpgradeError, match="no longer readable, e.g. ping_metrics: new failure"):
        hook.verify(before, "ClickHouse 25.3")


def test_revert_keeps_the_previous_version_whenever_it_starts(monkeypatch):
    hook = load("upgrade_clickhouse", HOOK)
    saved, overrides = [], []
    monkeypatch.setattr(hook, "restore_override", lambda text: overrides.append(("restore", text)))
    monkeypatch.setattr(hook, "write_root_file", lambda path, text, mode=0o644: overrides.append(("write", text)))
    monkeypatch.setattr(hook, "recreate", lambda: None)
    monkeypatch.setattr(hook, "wait_healthy", lambda limit: "24.10.2.80")
    monkeypatch.setattr(hook, "verify", lambda before, label: (_ for _ in ()).throw(hook.UpgradeError("still unreadable")))
    monkeypatch.setattr(hook, "save_state", lambda state, **changes: saved.append(changes) or {**state, **changes})
    monkeypatch.setattr(hook, "restore_backup", lambda state: pytest.fail("no restore while the old version runs"))
    state = {"from_version": "24.10.2.80", "previous_override": "old", "new_override": "new",
             "snapshot": {}, "backup_kind": "freeze"}
    result = hook.revert(state, "check failed on 25.3")
    assert result["status"] == "reverted_with_warnings" and "still unreadable" in result["reason"]
    assert ("write", "new") not in overrides, "never switches back to the version that just failed"


def _upgrade_harness(monkeypatch, tmp_path, hook, **overrides):
    """upgrade() with every outside call faked; records what it would change."""
    target = tmp_path / "target.json"
    target.write_text(json.dumps({"series": "25.3", "accepts": ["24."], "archive_size": 1,
                                  "local_ref": "zenplus-local/clickhouse-server:25.3-alpine-x"}))
    changed = []
    fakes = {
        "secondary_scope": lambda: {},
        "TARGET_FILE": target, "container_image_id": lambda: "sha256:old",
        "server_version": lambda: "24.10.2.80", "override_path": lambda: tmp_path / "override.yml",
        "damaged_parts": lambda: {}, "stuck_mutations": lambda: [],
        "snapshot": lambda: {"tables": {"t": "MergeTree"}, "rows": {"t": 1}, "bytes": 1, "detached": 0},
        "readability": lambda tables: {}, "mount_source": lambda dest: tmp_path,
        "run": lambda cmd, **kw: str(tmp_path), "load_image": lambda target: "sha256:new",
        "rehearse": lambda target, before: {"ok": True, "version": "25.3.14.14", "objects": 1, "parts": 2,
                                            "bytes": 1, "skipped": [], "failed": {}},
        "backup": lambda name: changed.append("backup"), "freeze": lambda name: changed.append("freeze") or 1,
        "recreate": lambda: changed.append("recreate"), "write_root_file": lambda *a, **k: changed.append("override"),
        "save_state": lambda state, **c: {**state, **c},
    }
    fakes.update(overrides)
    for name, value in fakes.items():
        monkeypatch.setattr(hook, name, value)
    return changed


def test_a_failed_rehearsal_refuses_before_any_change(monkeypatch, tmp_path):
    hook = load("upgrade_clickhouse", HOOK)
    states = []
    changed = _upgrade_harness(monkeypatch, tmp_path, hook,
        rehearse=lambda target, before: {"ok": False, "version": "25.3.14.14", "failed":
                                         {"service_metrics_5m": "read: Column `ts` not found"}},
        save_state=lambda state, **c: states.append(c) or {**state, **c})
    with pytest.raises(hook.UpgradeError, match="could not use this appliance's data in the rehearsal .*ts.* Nothing was changed"):
        hook.upgrade()
    assert changed == [] and states[-1]["status"] == "refused_rehearsal"


def test_stuck_mutations_refuse_before_any_change(monkeypatch, tmp_path):
    hook = load("upgrade_clickhouse", HOOK)
    changed = _upgrade_harness(monkeypatch, tmp_path, hook,
        stuck_mutations=lambda: ["service_metrics_5m: RENAME COLUMN ts TO timestamp (not done)"],
        rehearse=lambda *a: pytest.fail("no rehearsal after a refusal"))
    with pytest.raises(hook.UpgradeError, match="mutation.*Nothing was changed"):
        hook.upgrade()
    assert changed == []


def test_secondary_backup_scope_and_counts(monkeypatch):
    hook = load("upgrade_clickhouse", HOOK)
    monkeypatch.setattr(hook, "rows", lambda sql: [("northstar", "requests", "MergeTree")])
    monkeypatch.setattr(hook, "query", lambda sql: "4" if "count()" in sql else "28")
    before = hook.secondary_scope()
    assert before == {"northstar": {"tables": {"requests": 4}, "bytes": 28}}
    assert hook.database_list(before) == "DATABASE zenplus, DATABASE `northstar`"
    hook.verify_secondary(before)
    monkeypatch.setattr(hook, "query", lambda sql: "3")
    with pytest.raises(hook.UpgradeError, match="row counts changed"):
        hook.verify_secondary(before)
    monkeypatch.setattr(hook, "rows", lambda sql: [("other", "object", "View")])
    with pytest.raises(hook.UpgradeError, match="rehearsal"):
        hook.secondary_scope()
    with pytest.raises(hook.UpgradeError, match="Invalid"):
        hook.database_list({"invalid-name": {}})


def test_database_window_before_services_stop(monkeypatch, tmp_path):
    from updater import platform_update
    gate = load("ota_maintenance_preflight", SCRIPTS / "ota-preflight.py")
    manifest = {"clickhouse_upgrade": {"series": "25.8"}}
    restart, receipt = tmp_path / "restart", tmp_path / "receipt"
    monkeypatch.setattr(platform_update, "RECEIPT", receipt)
    monkeypatch.setattr(platform_update, "in_window", lambda: False)
    assert gate.check_database_window({}, restart)
    assert not gate.check_database_window(manifest, restart)
    monkeypatch.setattr(platform_update, "in_window", lambda: True)
    assert gate.check_database_window(manifest, restart)
    restart.touch()
    assert not gate.check_database_window(manifest, restart)
    restart.unlink()
    for state in ("in_progress", "repair_required", "verified"):
        receipt.write_text(json.dumps({"state": state}))
        assert gate.check_database_window(manifest, restart) == (state == "verified")
