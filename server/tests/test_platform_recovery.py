"""Recovery regressions using package names and versions only."""
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock
import json
import subprocess

import pytest

from scripts import platform_release as build
from updater import agent, checkin_status, platform_update as hook, unified_os

ROOT = Path(__file__).resolve().parents[2]
KERNEL = ["linux-generic", "linux-headers-generic", "linux-image-generic",
          "linux-libc-dev", "linux-tools-common"]


def compare(a, b):
    if subprocess.run(["dpkg", "--compare-versions", a, "lt", b]).returncode == 0:
        return -1
    return int(subprocess.run(["dpkg", "--compare-versions", a, "gt", b]).returncode == 0)


def installed(rows, version):
    return {(n, rows[n]["arch"]): (version, "install ok installed") for n in KERNEL}


def test_kernel_dependencies_and_replay():
    rows = build.policy()
    selected, blocked = hook.choose(rows, installed(rows, "6.8.0-151.151"), compare)
    assert not blocked and set(KERNEL) <= selected.keys()
    assert len(selected) == 10
    assert selected["linux-image-6.8.0-163-generic"] is None
    assert hook.choose(rows, installed(rows, "6.8.0-163.163"), compare) == ({}, [])
    assert hook.choose(rows, installed(rows, "6.8.0-170.170"), compare) == ({}, [])
    assert hook.choose(rows, installed(rows, "6.8.0-1.1"), compare)[1] == KERNEL
    held = installed(rows, "6.8.0-151.151")
    held["linux-generic", "amd64"] = ("6.8.0-151.151", "hold ok installed")
    assert hook.choose(rows, held, compare)[1] == ["linux-generic"]


def test_firmware_split_preserves_qualified_old_systems():
    rows = build.policy()
    for old in ("20240318.git3b128b60-0ubuntu2.26", "20240318.git3b128b60-0ubuntu2.27"):
        selected, blocked = hook.choose(rows, {("linux-firmware", "amd64"): (old, "install ok installed")}, compare)
        assert not blocked and len(selected) == 19
    assert rows["postgresql-16"]["version"].startswith("16.16")
    assert not any(n.startswith("postgresql-19") for n in rows)


def test_no_mutation_if_snapshot_is_unusable(tmp_path, monkeypatch):
    directory = tmp_path / "code/updater/noble"
    directory.mkdir(parents=True)
    (directory / "platform.json").write_bytes(build.POLICY.read_bytes())
    (tmp_path / "manifest.json").write_text(json.dumps({"version": build.VERSION, "platform": build.metadata(), "update_id": "test"}))
    monkeypatch.setitem(__import__("sys").modules, "unified_os", unified_os)
    monkeypatch.setattr(hook, "RECEIPT", tmp_path / "receipt")
    monkeypatch.setattr(hook, "PLAN", tmp_path / "plan")
    monkeypatch.setattr(hook, "REVIEW", tmp_path / "review")
    monkeypatch.setattr(unified_os, "facts", lambda _: ({}, {"state": "expired"}, {}))
    monkeypatch.setattr(hook, "simulate", Mock(side_effect=AssertionError("unexpected install")))
    with pytest.raises(RuntimeError, match="expired"):
        hook.execute(tmp_path, False)
    assert not hook.PLAN.exists() and not hook.RECEIPT.exists()
    hook.RECEIPT.write_text('{"state":"in_progress"}')
    with pytest.raises(RuntimeError, match="interrupted"):
        hook.execute(tmp_path, False)


def test_checkin_timer_is_inventory_only(monkeypatch):
    units = ROOT / "updater/systemd"
    unit = (units / "zenplus-inventory-refresh.service").read_text()
    assert " -m updater --check\n" in unit and "Restart=on-failure" in unit
    assert "OnActiveSec=90s" in (units / "zenplus-inventory-refresh.timer").read_text()
    monkeypatch.setenv("ZENPLUS_REFRESH_ONLY", "1")
    monkeypatch.setattr(agent, "load_config", lambda *a: NS(appliance=NS(id=True, api_key=True)))
    monkeypatch.setattr(agent, "setup_logging", lambda c: None)
    monkeypatch.setattr(agent, "UpdateLock", lambda: NS(acquire=lambda: None, release=lambda: None))
    monkeypatch.setattr(agent, "checkin", lambda c: {"version": "9.9.9"})
    monkeypatch.setattr(agent, "run_update", Mock(side_effect=AssertionError("no installation")))
    for result, expected in [({"state": "ok"}, 0), (None, 1), ({"state": "failed"}, 1)]:
        monkeypatch.setattr(checkin_status, "read", Mock(side_effect=[None, result]))
        assert agent.main(check_only=True) == expected


def test_kernel_rollback_is_not_a_successful_reboot():
    image = {("linux-image-6.8.0-163-generic", "amd64"): ("6.8.0-163.163", "install ok installed")}
    assert unified_os.old_boot_kernel(image, "6.8.0-151-generic")
    assert not unified_os.old_boot_kernel({}, "6.8.0-151-generic")
    assert not unified_os.old_boot_kernel(image, "6.8.0-163-generic")
    assert not unified_os.old_boot_kernel(image, "6.8.0-170-generic")
