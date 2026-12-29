"""Release-scoped HA rollback and safe unit installation."""
from pathlib import Path
from unittest.mock import Mock

import pytest
from updater import rollback
from updater.code_inventory import HA_RELEASE_FILES
from updater.unit_safety import check_unit_targets


def test_restore_ha_allowlist_without_owning_operator_state(tmp_path, monkeypatch):
    target = tmp_path / "installed"
    local = target / "appliance/ha/local.json"
    local.parent.mkdir(parents=True)
    local.write_text("old")
    existing = target / HA_RELEASE_FILES[0]
    existing.write_text("previous")
    monkeypatch.setattr(rollback, "ZENPLUS_DIR", target)
    backups = tmp_path / "snapshots"
    chosen = Path(rollback.create_backup(str(backups), "current", include_db=False))
    for name in HA_RELEASE_FILES:
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("new")
    local.write_text("retained")
    rollback.restore_backup(str(backups), selected_backup=chosen)
    assert existing.read_text() == "previous"
    assert local.read_text() == "retained"
    assert all(not (target / name).exists() for name in HA_RELEASE_FILES[1:])


def _unit(tmp_path):
    name = "zenplus-ncm-backup.timer"
    for d in ("etc", "run", "code"):
        (tmp_path / d).mkdir()
    (tmp_path / "code" / name).write_text("[Timer]\nOnBootSec=60\n")
    return {"source": "code/" + name, "type": "install_systemd", "enable": True}


@pytest.mark.parametrize("layer", ["etc", "run"])
@pytest.mark.parametrize("mask", ["empty", "link", "dangling"])
def test_preflight_respects_local_unit_masks(tmp_path, layer, mask):
    step = _unit(tmp_path)
    unit = tmp_path / layer / Path(step["source"]).name
    dst = tmp_path / "local"
    if mask == "empty":
        unit.touch()
    else:
        if mask == "link":
            dst.write_text("operator")
        unit.symlink_to(dst)
    with pytest.raises(ValueError, match="masked"):
        check_unit_targets([step], tmp_path / "etc", tmp_path / "run")
    if mask == "link":
        assert dst.read_text() == "operator"


def test_unit_install_keeps_local_link_and_replaces_regular_file(tmp_path, monkeypatch):
    import importlib
    installer = importlib.import_module("updater.steps.install_systemd")
    step = _unit(tmp_path)
    name = Path(step["source"]).name
    mock = Mock()
    monkeypatch.setattr(installer, "SYSTEMD_DIR", str(tmp_path / "etc"))
    monkeypatch.setattr(installer.subprocess, "run", mock)
    original = tmp_path / "original"
    original.write_text("keep")
    original.chmod(0o600)
    dst = tmp_path / "etc" / name
    dst.symlink_to(original)
    with pytest.raises(ValueError, match="masked"):
        installer.install_systemd(step, str(tmp_path), None)
    mock.assert_not_called()
    assert dst.is_symlink() and original.read_text() == "keep"
    assert original.stat().st_mode & 0o777 == 0o600
    dst.unlink()
    dst.write_text("old")
    inode = dst.stat().st_ino
    installer.install_systemd(step, str(tmp_path), None)
    assert dst.read_bytes() == (tmp_path / step["source"]).read_bytes()
    assert dst.stat().st_ino != inode and dst.stat().st_mode & 0o777 == 0o644
    assert mock.call_count == 2


@pytest.mark.parametrize("already_present", [False, True])
def test_restore_linux_package_selection_without_changing_history(tmp_path, monkeypatch, already_present):
    installed = tmp_path / "appliance"
    store = installed / "artifacts/agents/linux"
    store.mkdir(parents=True)
    old = store / "zenplus-agent-1.19.7.tar.gz"
    old.write_bytes(b"existing")
    incoming = "zenplus-agent-1.19.8.tar.gz"
    files = (store / incoming, store / (incoming + ".sig"))
    if already_present:
        for path in files:
            path.write_bytes(b"original")
    monkeypatch.setattr(rollback, "ZENPLUS_DIR", installed)
    backups = tmp_path / "backups"
    chosen = Path(rollback.create_backup(
        str(backups), "current", include_db=False, linux_package=incoming))
    for path in files:
        path.write_bytes(b"new")
    rollback.restore_backup(str(backups), selected_backup=chosen)
    assert old.read_bytes() == b"existing"
    for path in files:
        if already_present:
            assert path.read_bytes() == b"original"
        else:
            assert not path.exists()
