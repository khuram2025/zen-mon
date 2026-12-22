"""Release and appliance contracts. All inventories and package operations are isolated."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from scripts import unified_release as build
from updater import unified_os as oslayer


def test_different_patch_levels():
    policy = {"packages": {"jq": {"version": "3", "arch": "amd64"},
                           "libjq1": {"version": "3", "arch": "amd64"}}}
    index = {"jq": ["3", "4"], "libjq1": ["3", None], "other": [None, "5"]}
    def compare(version, status="install ok installed", arch="amd64"):
        return oslayer.compare(policy, index, {("jq", arch): (version, status),
                               ("other", "all"): ("2", status)}, lambda a, b: int(a)-int(b))
    security, updates, selected, blocked = compare("2")
    assert selected == {"jq": "2"} and not blocked
    assert security[0]["required"] == "3" and updates[0]["name"] == "other"
    assert compare("2", "hold ok installed")[2:] == ({}, ["jq"])
    assert compare("2", arch="i386")[2:] == ({}, ["jq"])
    assert not compare("3")[2] and not compare("5")[2]


def test_catalog_and_platform_gate(tmp_path):
    policy, _ = oslayer.load(build.ROOT / "noble")
    now = max(datetime.fromisoformat(policy[p]["date"]) for p in ["security", "updates"])
    noble = {"ID": "ubuntu", "VERSION_CODENAME": "noble"}
    assert oslayer.eligibility(policy, noble, "x86_64", now) == "eligible"
    assert oslayer.eligibility(policy, noble, "x86_64", now + timedelta(days=8)) == "expired"
    assert oslayer.eligibility(policy, noble, "aarch64", now) == "unsupported"
    assert oslayer.eligibility(policy, {}, "x86_64", now) == "unsupported"
    (tmp_path / "policy.json").write_text(json.dumps(policy))
    (tmp_path / "catalog.json").write_bytes(b"{}")
    with pytest.raises(ValueError):
        oslayer.load(tmp_path)


def test_solver_must_match_exactly():
    plan = "Inst jq [1] (2 local-deb [amd64])\nConf jq (2 local-deb [amd64])\n"
    oslayer.verify_simulation(plan, {"jq": "2"})
    for bad in [plan*2, plan+"Remv curl", plan+"Purg curl", plan+"Inst curl (3)",
                plan+"Conf curl (3)", plan.replace("2", "3"), plan.splitlines()[0]]:
        with pytest.raises(ValueError):
            oslayer.verify_simulation(bad, {"jq": "2"})


def test_tampered_deb_rejected(tmp_path):
    row = {"size": 3, "sha256": build.digest(b"abc")}
    (tmp_path / "jq.deb").write_bytes(b"xyz")
    with patch.object(oslayer, "run", return_value=""), patch.object(
            oslayer.shutil, "disk_usage", return_value=SimpleNamespace(free=10**10)):
        with pytest.raises(ValueError, match="integrity"):
            oslayer.simulate(tmp_path, {"jq": row}, {"jq": "1"})


def test_signed_inventory_and_order():
    spec = build.baseline()
    steps = [{}, {}, build.PLAN, {"script": "code/scripts/ota-create-backup.py"},
             {"script": "hooks/node-apply.py"}, build.APPLY]
    manifest = {"steps": steps, "os_baseline": spec}
    inventory = {"hooks/ubuntu/" + name + ".deb": row["sha256"] for name, row in spec["packages"].items()}
    inventory["code/updater/noble/catalog.json"] = spec["catalog_sha256"]
    inventory["code/updater/noble/policy.json"] = spec["policy_sha256"]
    for script in ("code/updater/unified_os.py", build.PLAN["script"], build.APPLY["script"]):
        inventory[script] = build.digest((build.ROOT / "unified_os.py").read_bytes())
    build.verify_release(manifest, inventory)
    with pytest.raises(ValueError):
        build.verify_release(manifest, {**inventory, "hooks/ubuntu/unapproved.deb": "x"})
    with pytest.raises(ValueError):
        build.verify_release({**manifest, "steps": steps[::-1]}, inventory)


@pytest.mark.parametrize("reboot", [True, False])
def test_operator_reboot_reporting(reboot, monkeypatch, tmp_path):
    monkeypatch.setattr(oslayer, "RECEIPT", tmp_path / "absent")
    facts = dict(state="eligible", baseline="test", reboot_required=reboot, blocked=[],
                 security=[], updates=[], checked_at=datetime.now(timezone.utc).isoformat())
    monkeypatch.setattr(oslayer, "facts", lambda _: ({}, facts, {}))
    result = oslayer.report()
    assert result["state"] == ("reboot_required" if reboot else "meets_baseline")
    assert result["portal"]["status"] == ("updates_needed" if reboot else "meets_baseline")
