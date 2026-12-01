"""Portal hook that keeps the check-in `components` report (integrations/zentryc_ota)."""
import hashlib
import json
from datetime import datetime, timezone

import pytest

from integrations.zentryc_ota import checkin_metadata as portal
from integrations.zentryc_ota import install_checkin_metadata as installer
from updater import components

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
REPORT = {
    "os": {"id": "ubuntu", "version_id": "24.04", "codename": "noble", "pretty_name": "Ubuntu 24.04.2 LTS"},
    "kernel": "6.8.0-151-generic",
    "reboot": {"required": False, "packages": []},
    "packages": {"postgresql-16": "16.15-0ubuntu0.24.04.1", "docker-ce": "5:29.5.2"},
    "unattended_upgrades": True,
    "postgresql": {"server_version": "16.15"},
    "clickhouse": {"server_version": "24.8.14.39", "image": "clickhouse/clickhouse-server@sha256:" + "a" * 64,
                   "pin": {"status": "pinned", "image": "x", "checked_at": "t", "reason": ""}},
    "docker": {"server_version": None},
    "python": {"version": "3.12.3", "pip": "26.2.1", "distributions": 96, "fingerprint": "0123456789abcdef",
               "requirements_unsatisfied": ["x==1 (missing)"]},
}


def test_the_report_is_stored_as_sent_with_its_time():
    meta = {"disk": {"used": 1}}
    assert portal.store_components(meta, {"components": REPORT, "disk": {}}, now=NOW)
    assert meta == {"disk": {"used": 1}, "components": REPORT, "components_reported_at": NOW.isoformat()}
    json.dumps(meta)


def test_whatever_the_updater_really_collects_is_storable(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    report = components.collect_components()
    assert set(report) == set(portal.KNOWN_KEYS)  # a new reading needs the portal to know it
    assert portal.clean_components(report) == report


def test_unknown_top_level_keys_are_dropped():
    assert portal.clean_components({**REPORT, "secret": "x"}) == REPORT
    assert portal.clean_components({"secret": "x"}) is None


@pytest.mark.parametrize("bad", [
    {"kernel": "k" * (portal.MAX_TEXT + 1)},
    {"packages": {str(i): "1" for i in range(portal.MAX_ITEMS + 1)}},
    {"python": {"requirements_unsatisfied": ["x"] * (portal.MAX_ITEMS + 1)}},
    {"os": {"a": {"b": {"c": {"d": 1}}}}},
    {"python": {"distributions": float("nan")}},
    {"python": {"distributions": 2 ** 60}},
    {"packages": {"": "1"}},
    {"packages": {"k" * (portal.MAX_KEY + 1): "1"}},
    {"packages": {"pkg": object()}},
    {"packages": {str(i): "v" * 290 for i in range(60)}},  # over MAX_BYTES as a whole
])
def test_a_malformed_or_oversized_report_is_refused_and_the_previous_one_kept(bad):
    meta = {"components": REPORT, "components_reported_at": "earlier"}
    assert not portal.store_components(meta, {"components": {**REPORT, **bad}}, now=NOW)
    assert meta == {"components": REPORT, "components_reported_at": "earlier"}


@pytest.mark.parametrize("data", [None, [], "x", {}, {"components": None}, {"components": []},
                                  {"components": "x"}, {"components": {}}, {"components": {1: "x"}}])
def test_missing_or_odd_input_never_raises_and_changes_nothing(data):
    meta = {}
    assert portal.store_components(meta, data) is False
    assert meta == {}


VIEW = '''@api_view(["POST"])
def checkin(request):
    appliance = request.auth
    serializer = CheckinRequestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    update_fields = []
    meta = dict(appliance.metadata) if appliance.metadata else {}
    if data.get("disk"):
        meta["disk"] = data["disk"]
    appliance.metadata = meta
    update_fields.append("metadata")
'''


def stage(tmp_path, text=VIEW):
    ota = tmp_path / "ota"
    ota.mkdir()
    (ota / "views_appliance.py").write_text(text)
    return ota, hashlib.sha256(text.encode()).hexdigest()


def test_installer_adds_one_call_before_metadata_is_saved(tmp_path, capsys):
    ota, digest = stage(tmp_path)
    assert installer.main([str(ota), "--expected-views-sha256", digest, "--dry-run"]) == 0
    assert "+    store_components(meta, request.data)" in capsys.readouterr().out
    assert (ota / "views_appliance.py").read_text() == VIEW and not (ota / installer.MODULE).exists()

    assert installer.main([str(ota), "--expected-views-sha256", digest]) == 0
    text = (ota / "views_appliance.py").read_text()
    assert text.index("store_components(meta, request.data)") < text.index("appliance.metadata = meta")
    assert text.replace(installer.HOOK, "") == VIEW
    assert (ota / installer.BACKUP).read_text() == VIEW
    assert (ota / installer.MODULE).read_bytes() == (
        installer.Path(installer.__file__).with_name(installer.MODULE).read_bytes())
    compile(text, "views_appliance.py", "exec")


def test_installer_refuses_anything_but_the_reviewed_view(tmp_path):
    ota, digest = stage(tmp_path)
    with pytest.raises(SystemExit, match="changed since review"):
        installer.main([str(ota), "--expected-views-sha256", "0" * 64])
    installer.main([str(ota), "--expected-views-sha256", digest])
    patched = (ota / "views_appliance.py").read_text()
    with pytest.raises(SystemExit, match="already installed"):
        installer.main([str(ota), "--expected-views-sha256", hashlib.sha256(patched.encode()).hexdigest()])

    for name, text in [("ambiguous", VIEW + "    appliance.metadata = meta\n"),
                       ("missing", VIEW.replace("    appliance.metadata = meta\n", "")),
                       ("looks as reviewed", VIEW.replace("data=request.data", "data=payload"))]:
        (tmp_path / name).mkdir()
        ota, digest = stage(tmp_path / name, text)
        with pytest.raises(SystemExit, match=name):
            installer.main([str(ota), "--expected-views-sha256", digest])
        assert not (ota / installer.BACKUP).exists()


def test_installer_never_overwrites_an_earlier_backup(tmp_path):
    ota, digest = stage(tmp_path)
    (ota / installer.BACKUP).write_text("earlier")
    with pytest.raises(SystemExit, match="backup already exists"):
        installer.main([str(ota), "--expected-views-sha256", digest])
    assert (ota / "views_appliance.py").read_text() == VIEW
