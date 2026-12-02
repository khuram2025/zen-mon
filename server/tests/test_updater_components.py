"""updater.components: best-effort platform versions for the check-in."""
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from updater import components, inventory


def completed(stdout, code=0):
    return subprocess.CompletedProcess([], code, stdout, "")


def test_packages_keep_exact_names_and_installed_rows_only(monkeypatch):
    rows = "\n".join([
        "postgresql-16\t16.15-0ubuntu0.24.04.1\tinstalled",
        "postgresql-16-postgis-3\t3.4\tinstalled",
        "redis-server\t5:7.0.15-1\tinstalled",
        "nginx\t1.24.0\tconfig-files",
        "docker-ce\t5:29.5.2\tinstalled",
        "linux-image-6.8.0-151-generic\t6.8.0-151.151\tinstalled",
    ])
    monkeypatch.setattr(components.subprocess, "run", lambda *a, **k: completed(rows, 1))
    assert components.packages() == {
        "postgresql-16": "16.15-0ubuntu0.24.04.1", "redis-server": "5:7.0.15-1",
        "docker-ce": "5:29.5.2", "linux-image-6.8.0-151-generic": "6.8.0-151.151"}


def test_unattended_upgrades_reads_apt_periodic(monkeypatch):
    for out, expected in [("VALUE='1'\n", True), ("VALUE='0'\n", False), ("", None)]:
        monkeypatch.setattr(components.subprocess, "run",
                            lambda *a, out=out, **k: completed(out, 0 if out else 1))
        assert components.unattended_upgrades() is expected


def test_python_runtime_lists_requirements_the_venv_does_not_meet(tmp_path, monkeypatch):
    req = tmp_path / "requirements.txt"
    req.write_text("--no-index\n# c\npytest==0.0.1  # pinned\nuvicorn[standard]==0.0.2\n"
                   "certainly-not-installed==1.0\nrange>=1\n")
    monkeypatch.setattr(components, "REQUIREMENTS", req)
    report = components.python_runtime()
    assert report["distributions"] > 0 and len(report["fingerprint"]) == 16
    assert any(row.startswith("pytest==0.0.1 (") for row in report["requirements_unsatisfied"])
    assert "certainly-not-installed==1.0 (missing)" in report["requirements_unsatisfied"]
    assert not any(row.startswith("range") for row in report["requirements_unsatisfied"])


def test_clickhouse_pin_state_is_reported(tmp_path, monkeypatch):
    state = tmp_path / "pin.json"
    monkeypatch.setattr(components, "CLICKHOUSE_PIN_STATE", state)
    assert components.clickhouse_pin() == {"status": "never_checked"}
    state.write_text(json.dumps({"status": "pinned", "image": "x@sha256:1", "checked_at": "t",
                                 "reason": "", "extra": "dropped"}))
    assert components.clickhouse_pin() == {"status": "pinned", "image": "x@sha256:1",
                                           "checked_at": "t", "reason": ""}


def test_clickhouse_upgrade_outcome_is_reported_without_its_working_data(tmp_path, monkeypatch):
    state = tmp_path / "upgrade.json"
    monkeypatch.setattr(components, "CLICKHOUSE_UPGRADE_STATE", state)
    assert components.clickhouse_upgrade() is None
    state.write_text(json.dumps({"status": "upgraded", "target": "25.3", "from_version": "24.10.2.80",
                                 "version": "25.3.14.14", "backup": "clickhouse-upgrade/x",
                                 "updated_at": "t", "snapshot": {"tables": {"a": "MergeTree"}},
                                 "previous_override": "services: {}", "new_override": "services: {}"}))
    report = components.clickhouse_upgrade()
    assert report["status"] == "upgraded" and report["version"] == "25.3.14.14"
    assert not {"snapshot", "previous_override", "new_override"} & set(report)


def test_failing_probes_report_unknown_and_never_raise(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("no such binary")

    monkeypatch.setattr(components.subprocess, "run", boom)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(components.platform, "freedesktop_os_release",
                        lambda: (_ for _ in ()).throw(OSError()))
    report = components.collect_components()
    assert report["os"] is None and report["packages"] is None
    assert report["unattended_upgrades"] is None
    assert report["postgresql"] == {"server_version": None}
    assert report["docker"] == {"server_version": None}
    assert report["clickhouse"]["image"] is None
    json.dumps(report)


def test_check_in_inventory_carries_the_component_report(tmp_path, monkeypatch):
    monkeypatch.setattr(inventory, "ZENPLUS_DIR", tmp_path / "missing")
    monkeypatch.setattr(inventory, "collect_components", lambda: {"kernel": "k"})
    monkeypatch.setattr(inventory, "get_node_count", lambda: 0)
    # Stub every probe that reads the installed tree; CI has no /opt/zenplus.
    for probe in ("get_services_status", "get_disk_usage", "get_schema_status",
                  "get_dashboard_build", "get_current_version", "get_uptime"):
        monkeypatch.setattr(inventory, probe, lambda: {})
    assert inventory.collect_inventory()["components"] == {"kernel": "k"}
