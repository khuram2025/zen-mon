"""Settings > System status > Restart appliance: product wording, refusals while
busy (API and root helper), and the planned monitoring interruption."""
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "scripts" / "zenplus-storage-helper"


# ── root helper ─────────────────────────────────────────────────────────────

def run_helper(tmp_path, *args, active=(), installing=False, dpkg_locked=False, scheduled=False):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    active = set(active) | ({"zenplus-appliance-reboot.timer"} if scheduled else set())
    (bin_dir / "systemctl").write_text(f"""#!/bin/bash
echo "systemctl $*" >> {log}
if [[ "$1" == is-active ]]; then
  for u in {' '.join(sorted(active)) or 'none'}; do [[ "${{@: -1}}" == "$u" ]] && exit 0; done; exit 3
fi
if [[ "$1" == list-units ]]; then {'echo "zenplus-updater-install@x-1.2.3.service loaded active running"' if installing else 'true'}; exit 0; fi
""")
    (bin_dir / "systemd-run").write_text(f'#!/bin/bash\necho "systemd-run $*" >> {log}\n')
    (bin_dir / "fuser").write_text(f"#!/bin/bash\nexit {0 if dpkg_locked else 1}\n")
    for name in ("systemctl", "systemd-run", "fuser"):
        (bin_dir / name).chmod(0o755)
    result = subprocess.run(["bash", str(HELPER), *args], capture_output=True, text=True, timeout=30,
                            env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"})
    calls = log.read_text() if log.exists() else ""
    return result, calls


def test_helper_schedules_the_reboot_in_five_seconds(tmp_path):
    result, calls = run_helper(tmp_path, "reboot")
    assert result.returncode == 0 and "reboot scheduled" in result.stdout
    assert ("systemd-run --quiet --unit=zenplus-appliance-reboot --on-active=5 "
            "--description=ZenPlus: appliance restart requested from the dashboard /bin/systemctl reboot") in calls


@pytest.mark.parametrize("kwargs,reason", [
    ({"active": ["zenplus-updater.service"]}, "update"),
    ({"active": ["zenplus-updater-checkin.service"]}, "update"),
    ({"installing": True}, "update"),
    ({"active": ["apt-daily-upgrade.service"]}, "package-manager"),
    ({"active": ["unattended-upgrades-run.service"]}, "package-manager"),
    ({"dpkg_locked": True}, "package-manager"),
    ({"scheduled": True}, "already-scheduled"),
])
def test_helper_refuses_while_busy(tmp_path, kwargs, reason):
    result, calls = run_helper(tmp_path, "reboot", **kwargs)
    assert result.returncode == 3 and result.stdout.strip() == f"busy: {reason}"
    assert "systemd-run" not in calls


def test_helper_rejects_arguments(tmp_path):
    result, calls = run_helper(tmp_path, "reboot", "now")
    assert result.returncode != 0 and "systemd-run" not in calls


def test_vmware_broker_allows_the_fixed_action_only():
    broker = (ROOT / "appliance/vmware/privileged.py").read_text()
    assert "'restart-app-services','reboot'}" in broker


# ── API ─────────────────────────────────────────────────────────────────────

@pytest.fixture
def api(monkeypatch, tmp_path):
    from app.api.v1 import appliance_restart as api
    from app.api.v1 import system_updates
    monkeypatch.setattr(api, "REBOOT_REQUIRED", tmp_path / "reboot-required")
    monkeypatch.setattr(api, "REBOOT_PACKAGES", tmp_path / "reboot-required.pkgs")
    monkeypatch.setattr(api, "PROC_UPTIME", tmp_path / "uptime")
    (tmp_path / "uptime").write_text("93784.21 1000.0\n")
    monkeypatch.setattr(api, "_scheduled", lambda: False)
    monkeypatch.setattr(system_updates, "_updater_service_is_running", lambda: False)
    monkeypatch.setattr(system_updates, "_checkin_is_running", lambda: False)
    monkeypatch.setattr(api.storage_service, "backup_operation_running", AsyncMock(return_value=None))
    monkeypatch.setattr(api, "write_audit_log", AsyncMock())
    monkeypatch.setattr(api.controller_recovery, "transition", AsyncMock())
    return api


def db():
    return NS(commit=AsyncMock(), rollback=AsyncMock())


def test_status_counts_waiting_updates_in_product_words(api, tmp_path):
    assert api.restart_status() == {"required": False, "pending_updates": 0, "scheduled": False, "uptime_s": 93784}
    (tmp_path / "reboot-required").write_text("*** System restart required ***\n")
    (tmp_path / "reboot-required.pkgs").write_text("libc6\nlinux-base\nlibc6\nlinux-image-6.8.0-151-generic\n")
    status = api.restart_status()
    assert status["required"] is True and status["pending_updates"] == 3
    assert "libc" not in str(status) and "linux" not in str(status)


@pytest.mark.asyncio
async def test_restart_needs_confirmation(api):
    with pytest.raises(api.HTTPException) as error:
        await api.restart_appliance(api.RestartRequest(), NS(), db())
    assert error.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", ["update", "checkin", "scheduled", "backup"])
async def test_restart_is_refused_while_busy(api, monkeypatch, busy):
    from app.api.v1 import system_updates
    if busy == "update":
        monkeypatch.setattr(system_updates, "_updater_service_is_running", lambda: True)
    elif busy == "checkin":
        monkeypatch.setattr(system_updates, "_checkin_is_running", lambda: True)
    elif busy == "scheduled":
        monkeypatch.setattr(api, "_scheduled", lambda: True)
    else:
        monkeypatch.setattr(api.storage_service, "backup_operation_running", AsyncMock(return_value="backup"))
    helper = Mock(side_effect=AssertionError("must not reach the helper"))
    monkeypatch.setattr(api.storage_service, "_run_helper", helper)
    with pytest.raises(api.HTTPException) as error:
        await api.restart_appliance(api.RestartRequest(confirm=True), NS(), db())
    assert error.value.status_code == 409
    api.controller_recovery.transition.assert_not_called()


@pytest.mark.asyncio
async def test_a_helper_refusal_opens_no_monitoring_interruption(api, monkeypatch):
    monkeypatch.setattr(api.storage_service, "_run_helper", Mock(return_value=NS(returncode=3, stdout="busy: package-manager\n")))
    with pytest.raises(api.HTTPException) as error:
        await api.restart_appliance(api.RestartRequest(confirm=True), NS(), db())
    assert error.value.status_code == 409 and "Ubuntu is installing" in error.value.detail
    api.controller_recovery.transition.assert_not_called()


@pytest.mark.asyncio
async def test_restart_is_audited_then_scheduled_then_held_as_planned(api, monkeypatch):
    order = []
    api.write_audit_log.side_effect = lambda *a, **k: order.append("audit")
    monkeypatch.setattr(api.storage_service, "_run_helper",
                        Mock(side_effect=lambda *a, **k: order.append(("helper", a)) or NS(returncode=0, stdout="reboot scheduled")))
    api.controller_recovery.transition.side_effect = lambda *a, **k: order.append(("planned", k["planned_reason"]))
    assert await api.restart_appliance(api.RestartRequest(confirm=True), NS(), db()) == {"status": "scheduled", "in_seconds": 5}
    assert order == ["audit", ("helper", ("reboot",)), ("planned", "planned restart")]
    assert api.write_audit_log.call_args.kwargs["required"] is True
    assert api.write_audit_log.call_args.kwargs["action"] == "system.appliance_restart"


@pytest.mark.asyncio
async def test_audit_actor_survives_until_commit_and_only_then_can_reboot(api, monkeypatch):
    session, actor = db(), NS(id=42)
    calls = []
    session.rollback.side_effect = lambda: delattr(actor, "id")
    session.commit.side_effect = lambda: calls.append("commit")
    api.write_audit_log.side_effect = lambda *a, **k: calls.append(k["actor"].id)
    monkeypatch.setattr(api.storage_service, "_run_helper",
                        lambda *a, **k: calls.append("helper") or NS(returncode=0))
    await api.restart_appliance(api.RestartRequest(confirm=True), actor, session)
    assert calls == [42, "commit", "helper"]
    session.rollback.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["backup_check", "audit", "commit"])
async def test_no_restart_on_database_or_audit_failure(api, monkeypatch, failure):
    session = db()
    if failure == "backup_check":
        api.storage_service.backup_operation_running.side_effect = api.SQLAlchemyError("check")
    elif failure == "audit":
        api.write_audit_log.side_effect = api.AuditUnavailable("audit")
    else:
        session.commit.side_effect = api.SQLAlchemyError("commit")
    helper = Mock()
    monkeypatch.setattr(api.storage_service, "_run_helper", helper)
    with pytest.raises(api.HTTPException) as error:
        await api.restart_appliance(api.RestartRequest(confirm=True), NS(), session)
    assert error.value.status_code == 503
    session.rollback.assert_awaited_once()
    helper.assert_not_called()
    api.controller_recovery.transition.assert_not_called()
