"""Regression tests for signed collector rollouts."""
import runpy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("conflict", ["", ".sig"])
def test_check_agent_store(tmp_path, monkeypatch, conflict):
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    guard = runpy.run_path(str(ROOT / "scripts/ota-preflight.py"))["check_agent_store"]
    name = "zenplus-agent-1.19.7.tar.gz"
    manifest = {"linux_agent_package": {"file_name": name}}
    source = tmp_path / "linux-agent"
    store = tmp_path / "artifacts/agents/linux"
    source.mkdir()
    store.mkdir(parents=True)
    for suffix in ("", ".sig"):
        (source / (name + suffix)).write_bytes(b"release")
    guard(tmp_path, tmp_path, manifest)
    for suffix in ("", ".sig"):
        (store / (name + suffix)).write_bytes(b"release")
    guard(tmp_path, tmp_path, manifest)
    target = store / (name + conflict)
    target.write_bytes(b"original")
    with pytest.raises(ValueError, match="conflict"):
        guard(tmp_path, tmp_path, manifest)
    assert target.read_bytes() == b"original"
    with pytest.raises(ValueError, match="Invalid"):
        guard(tmp_path, tmp_path, {"linux_agent_package": {"file_name": "../agent"}})


@pytest.mark.parametrize("existing", [True, False])
def test_sensor_release_rollback(tmp_path, monkeypatch, existing):
    monkeypatch.syspath_prepend(str(ROOT))
    from updater import rollback

    root = tmp_path / "app"
    store = root / "artifacts/sensors/bin/linux-amd64"
    store.mkdir(parents=True)
    monkeypatch.setattr(rollback, "ZENPLUS_DIR", root)
    backups = str(tmp_path / "backups")
    (root / ".version").write_text("1.25.81")
    files = [store / name for name in (
        "zenplus-sensor", "zenplus-sensor.sha256", "manifest.json", "manifest.json.sig",
    )]
    if existing:
        for path in files:
            path.write_bytes(b"previous")
    selected = Path(rollback.create_backup(backups, "1.25.81", include_db=False))
    for path in files:
        path.write_bytes(b"new")
    local = store / "local-file"
    local.write_bytes(b"unchanged")
    rollback.restore_backup(backups, selected_backup=selected)
    for path in files:
        if existing:
            assert path.read_bytes() == b"previous"
        else:
            assert not path.exists()
    assert local.read_bytes() == b"unchanged"
