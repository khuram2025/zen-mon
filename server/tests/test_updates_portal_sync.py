"""Check for Updates syncs with Zentryc: a root check-in through the bounded
helper that never installs, recorded for the dashboard without secrets."""
import asyncio
import importlib.machinery
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from updater import agent, checkin_status
from updater.config import AgentConfig

ROOT = Path(__file__).resolve().parents[2]
UNIT = ROOT / "updater" / "systemd" / "zenplus-updater-checkin.service"


def load_helper():
    loader = importlib.machinery.SourceFileLoader("install_helper_sync", str(ROOT / "scripts/zenplus-updater-install-helper"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    helper = importlib.util.module_from_spec(spec)
    loader.exec_module(helper)
    return helper


# ── helper, unit, privileges ────────────────────────────────────────────────

def test_helper_checkin_starts_only_the_fixed_unit():
    helper, run = load_helper(), Mock(return_value=NS(returncode=0))
    assert helper.main(["checkin"], require_root=False, run=run) == 0
    assert run.call_args.args[0] == ["/bin/systemctl", "--no-block", "start", "zenplus-updater-checkin.service"]
    run.reset_mock()
    for args in (["checkin", "now"], ["checkin\n"], ["checkin", "zenplus-updater.service"], ["CHECKIN"]):
        assert helper.main(args, require_root=False, run=run) == 1
    run.assert_not_called()
    assert helper.main(["checkin"], require_root=True, run=run) == 1 or __import__("os").geteuid() == 0


def test_checkin_unit_only_checks_in_and_never_installs():
    text = UNIT.read_text()
    exec_line = next(line for line in text.splitlines() if line.startswith("ExecStart="))
    assert exec_line == "ExecStart=/opt/zenplus/venv/bin/python -B -m updater --check"
    assert "User=root" in text and "Type=oneshot" in text
    assert "Environment=ZENPLUS_CHECKIN_TRIGGER=manual" in text
    assert "--install" not in text and "--continue-plan" not in text


def test_setup_installs_the_unit_without_a_new_sudo_grant():
    text = (ROOT / "scripts/setup-updater-privileges.sh").read_text()
    assert "updater/systemd/zenplus-updater-checkin.service\" /etc/systemd/system/zenplus-updater-checkin.service" in text
    sudoers = text[text.index("cat > \"${tmp}\" <<SUDOEOF"):text.index("SUDOEOF\n", text.index("<<SUDOEOF") + 10)]
    assert "checkin" not in sudoers  # the existing helper grant covers it
    broker = (ROOT / "appliance/vmware/privileged.py").read_text()
    assert "'/usr/local/sbin/zenplus-updater-install-helper':{'install','checkin'}" in broker


def test_check_only_never_installs_even_with_automatic_updates(monkeypatch):
    # The unit runs main(check_only=True): an offered release is reported, not applied.
    monkeypatch.setattr(agent, "load_config", lambda *a, **k: AgentConfig())
    cfg = AgentConfig()
    cfg.appliance.id, cfg.appliance.api_key = "a", "k"
    monkeypatch.setattr(agent, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(agent, "setup_logging", lambda c: None)
    monkeypatch.setattr(agent, "UpdateLock", lambda: NS(acquire=lambda: None, release=lambda: None))
    monkeypatch.setattr(agent, "checkin", lambda c: {"version": "9.9.9", "changelog": "", "severity": "normal"})
    monkeypatch.setattr(agent, "run_update", Mock(side_effect=AssertionError("must not install")))
    assert agent.main(check_only=True) == 0


# ── status record ───────────────────────────────────────────────────────────

def test_status_record_round_trip_and_trigger(tmp_path, monkeypatch):
    path = tmp_path / "logs" / "checkin-status.json"
    monkeypatch.setenv(checkin_status.TRIGGER_ENV, "manual")
    checkin_status.write("failed", "x" * 500, path=path)
    record = checkin_status.read(path)
    assert record["state"] == "failed" and record["trigger"] == "manual" and len(record["message"]) == 200
    assert oct(path.stat().st_mode & 0o777) == "0o644"
    monkeypatch.setenv(checkin_status.TRIGGER_ENV, "anything-else")
    checkin_status.write("ok", path=path)
    assert checkin_status.read(path)["trigger"] == "scheduled"
    path.write_text('{"state": "weird"}')
    assert checkin_status.read(path) is None


@pytest.mark.parametrize("respond,state,message", [
    (lambda r: httpx.Response(200, json={}), "ok", ""),
    (lambda r: httpx.Response(403, json={"detail": "secret detail"}), "failed", "Zentryc answered HTTP 403"),
    (lambda r: (_ for _ in ()).throw(httpx.ConnectError("boom https://zentryc.com/?key=abc")), "failed",
     "Could not reach the update server"),
])
def test_checkin_records_its_result_without_secrets(tmp_path, monkeypatch, respond, state, message):
    path = tmp_path / "checkin-status.json"
    monkeypatch.setattr(checkin_status, "CHECKIN_STATUS", path)
    monkeypatch.setattr(agent, "collect_inventory", lambda: {"current_version": "1.25.38", "components": {}})
    monkeypatch.setattr(agent, "collect_os_patch_check", lambda: {"status": "ok"})
    monkeypatch.setattr(agent, "_api_client", lambda cfg: httpx.Client(
        base_url="https://zentryc.example", transport=httpx.MockTransport(respond)))
    cfg = AgentConfig()
    cfg.appliance.api_key = "api-key-value"
    agent.checkin(cfg)
    record = json.loads(path.read_text())
    assert record["state"] == state and record["message"] == message
    text = path.read_text()
    assert "api-key-value" not in text and "zentryc" not in text and "secret detail" not in text


# ── API ─────────────────────────────────────────────────────────────────────

@pytest.fixture
def api(monkeypatch, tmp_path):
    from app.api.v1 import system_updates as api
    monkeypatch.setattr(api, "_registration_is_valid", lambda: True)
    monkeypatch.setattr(api, "_updater_service_is_running", lambda: False)
    monkeypatch.setattr(api, "_checkin_is_running", lambda: False)
    monkeypatch.setattr(api, "write_audit_log", AsyncMock())
    monkeypatch.setattr(api, "CHECKIN_STATUS_FILE", tmp_path / "checkin-status.json")
    monkeypatch.setattr(api, "CHECKIN_WAIT_S", 0.3)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(api.asyncio, "sleep", lambda s: real_sleep(0.01))
    monkeypatch.setattr(api, "_available_update_plan", AsyncMock(return_value={"plan_id": "a" * 64, "steps": []}))
    return api


def record(api, state="ok", at=None, message=""):
    at = at or datetime.now(timezone.utc) + timedelta(seconds=1)
    api.CHECKIN_STATUS_FILE.write_text(json.dumps({"state": state, "trigger": "manual", "message": message,
                                                   "at": at.isoformat()}))


@pytest.mark.asyncio
async def test_plain_check_previews_only(api, monkeypatch):
    run = Mock(side_effect=AssertionError("no helper without sync"))
    monkeypatch.setattr(api.subprocess, "run", run)
    for body in (None, api.CheckUpdateRequest()):
        result = await api.trigger_check(NS(), NS(commit=AsyncMock()), body)
        assert result["sync"] is None
    run.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["ok", "failed"])
async def test_sync_starts_the_helper_and_reports_the_new_checkin(api, monkeypatch, state):
    def helper(cmd, **kwargs):
        assert cmd == ["sudo", "-n", "/usr/local/sbin/zenplus-updater-install-helper", "checkin"]
        record(api, state, message="" if state == "ok" else "Could not reach the update server")
        return NS(returncode=0)
    monkeypatch.setattr(api.subprocess, "run", Mock(side_effect=helper))
    result = await api.trigger_check(NS(), NS(commit=AsyncMock()), api.CheckUpdateRequest(sync=True))
    assert result["sync"]["state"] == state and result["sync"]["last"]["state"] == state
    assert result["plan_id"] == "a" * 64
    assert api.write_audit_log.call_args.kwargs["metadata"]["sync"] == state


@pytest.mark.asyncio
async def test_a_recent_sync_is_reused_and_an_older_one_is_not_mistaken_for_new(api, monkeypatch):
    record(api, "ok", at=datetime.now(timezone.utc) - timedelta(seconds=10))
    monkeypatch.setattr(api.subprocess, "run", Mock(side_effect=AssertionError("reuse")))
    assert (await api._sync_with_portal())["state"] == "recent"
    record(api, "ok", at=datetime.now(timezone.utc) - timedelta(minutes=5))
    monkeypatch.setattr(api.subprocess, "run", Mock(return_value=NS(returncode=0)))
    assert (await api._sync_with_portal())["state"] == "running"  # the old record never counts


@pytest.mark.asyncio
async def test_sync_skips_while_installing_and_reports_a_missing_helper(api, monkeypatch):
    monkeypatch.setattr(api, "_updater_service_is_running", lambda: True)
    monkeypatch.setattr(api.subprocess, "run", Mock(side_effect=AssertionError("busy")))
    assert (await api._sync_with_portal())["state"] == "busy"
    monkeypatch.setattr(api, "_updater_service_is_running", lambda: False)
    monkeypatch.setattr(api.subprocess, "run", Mock(return_value=NS(returncode=1)))
    assert (await api._sync_with_portal())["state"] == "unavailable"


@pytest.mark.asyncio
async def test_a_running_checkin_is_awaited_not_started_twice(api, monkeypatch):
    monkeypatch.setattr(api, "_checkin_is_running", lambda: True)
    monkeypatch.setattr(api.subprocess, "run", Mock(side_effect=AssertionError("already running")))
    loop = asyncio.get_running_loop()
    loop.call_later(0.05, lambda: record(api, "ok"))
    assert (await api._sync_with_portal())["state"] == "ok"


@pytest.mark.asyncio
async def test_install_waits_for_a_running_checkin(api, monkeypatch):
    monkeypatch.setattr(api, "_checkin_is_running", lambda: True)
    monkeypatch.setattr(api.subprocess, "run", Mock(side_effect=AssertionError("must not queue")))
    with pytest.raises(api.HTTPException) as error:
        await api.install_update(api.InstallUpdateRequest(plan_id="a" * 64, target_version="1.25.38"),
                                 NS(), NS(commit=AsyncMock()))
    assert error.value.status_code == 409


def test_status_reader_rejects_malformed_records(api):
    for content in ("not json", '{"state": "ok", "at": "2026-12-02T12:00:00"}', '{"state": "maybe", "at": "x"}'):
        api.CHECKIN_STATUS_FILE.write_text(content)
        assert api._read_checkin_status() is None
    record(api, "ok")
    assert api._read_checkin_status()["state"] == "ok"
