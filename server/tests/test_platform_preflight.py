"""Production baseline replay, legacy rollback boundary and fail-closed simulation."""
import json
import subprocess
from unittest.mock import Mock

import pytest

from scripts import platform_release as build
from updater import executor, platform_update as hook, preflight_group, unified_os


def compare(a, b):
    if a == b:
        return 0
    return -1 if subprocess.run(["dpkg", "--compare-versions", a, "lt", b]).returncode == 0 else 1


def test_legacy_inventory_and_held_utility():
    rows = build.policy()
    legacy = {"tmux": "3.4-1ubuntu0.1", "libsqlite3-0": "3.45.1-1ubuntu2.8",
              "google-chrome-stable": "141.0.7390.122-1", "libheif-plugin-libde265": "1.17.6-1ubuntu4.10"}
    installed = {(n, "amd64"): (v, "install ok installed") for n, v in legacy.items()}
    assert hook.choose(rows, installed, compare) == (legacy, [])
    installed["tmux", "amd64"] = ("3.4-1ubuntu0.1", "hold ok installed")
    selected, blocked = hook.choose(rows, installed, compare)
    assert hook.partition(selected, blocked) == ({k: v for k, v in legacy.items() if k != "tmux"}, [], ["tmux"])
    assert hook.partition({}, ["tmux", "libsqlite3-0"]) == ({}, ["libsqlite3-0"], ["tmux"])
    assert hook.partition({"tmux": "1"}, ["tmux"]) == ({}, [], ["tmux"])


def test_complete_review(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "REVIEW", tmp_path / "review.json")
    names = ["linux-test-" + str(n) for n in range(90)]
    details = [dict(name=n, reason="Below minimum", installed="1", minimum="2", required="3") for n in names]
    with pytest.raises(hook.ReviewRequired, match="90 blocked") as exc:
        hook.refuse(unified_os.save, {"version": build.VERSION, "update_id": "test"}, "blocked", names, details)
    assert len(str(exc.value)) < 450
    assert json.loads(hook.REVIEW.read_bytes())["details"] == details


def test_dependency_retry_is_exact_and_limited(monkeypatch, tmp_path):
    monkeypatch.setattr(hook, "validate_file", Mock())
    fail = subprocess.CalledProcessError(100, ["apt-get"], " tmux : Depends: unavailable")
    solver = Mock(side_effect=[fail, "Inst libsqlite3-0 (2 local)\nConf libsqlite3-0 (2 local)"])
    monkeypatch.setattr(hook, "command", solver)
    rows = {n: dict(version="2") for n in ["tmux", "libsqlite3-0"]}

    def simulate():
        return hook.simulate(tmp_path, rows, rows, False, unified_os.verify_simulation)

    assert simulate() == ([str(tmp_path / "z-platform/libsqlite3-0.deb")], {"tmux"})
    solver.side_effect = [fail, "Remv libsqlite3-0"]
    with pytest.raises(ValueError, match="Removal"):
        simulate()
    solver.side_effect = [subprocess.CalledProcessError(100, ["apt-get"], " libsqlite3-0 : Depends: missing")]
    with pytest.raises(subprocess.CalledProcessError):
        simulate()
    monkeypatch.setattr(hook, "validate_file", Mock(side_effect=ValueError("integrity")))
    with pytest.raises(ValueError, match="integrity"):
        simulate()


def test_signed_prefix_and_rollback_boundary(monkeypatch, tmp_path):
    logical = build.prefix() + [dict(type="run_hook", script="code/scripts/ota-monitoring-maintenance.py", timeout=30),
                                dict(type="stop_services")]
    steps = build.bundle_preflight(logical)
    files = {"code/" + rel: build.digest(build.ROOT.parent / rel) for rel in (
        "scripts/ota-preflight.py", "updater/preflight_group.py", "scripts/ota-snapshot-units.py")}
    assert build.checked_steps(steps, files) == logical
    for invalid in [steps[::-1], steps + [build.PLAN], logical]:
        with pytest.raises(ValueError):
            build.checked_steps(invalid, files)
    with pytest.raises(ValueError):
        build.checked_steps(steps, {})
    monkeypatch.setattr(executor, "_load_step_handlers", Mock())
    rollback = Mock(return_value=[])
    monkeypatch.setattr(executor, "_execute_rollback", rollback)
    for prior in [0, 2]:
        monkeypatch.setattr(executor, "execute_step", Mock(side_effect=[None]*prior + [executor.ExecutionError("stop")]))
        with pytest.raises(executor.ExecutionError):
            executor.execute_manifest(dict(steps=steps, rollback_steps=[{}]), str(tmp_path), None)
        assert rollback.call_count == int(prior > 0)


def test_gate_stops_on_rejection(monkeypatch, tmp_path, capsys):
    ok = subprocess.CompletedProcess([], 0, stdout="")
    failure = subprocess.CompletedProcess([], 1, stderr="traceback\nPlatform review (blocked), tmux")
    run = Mock(side_effect=[ok, ok, failure])
    monkeypatch.setattr(preflight_group.subprocess, "run", run)
    assert not preflight_group.run(tmp_path)
    assert run.call_count == 3
    err = capsys.readouterr().err
    assert "tmux" in err and "traceback" not in err


def test_boot_reserve_for_userspace_only(monkeypatch):
    usage = {"/": 12000, "/var": 12000, "/boot": 444}
    monkeypatch.setattr(hook.shutil, "disk_usage", lambda p: Mock(free=usage[p] * 1024**2))
    heif = {n: "old" for n in build.policy() if n.startswith("libheif")}
    assert len(heif) == 4 and not hook.storage_shortage(heif)
    for n in ["linux-image-generic", "initramfs-tools", "docker-ce", "unrecognized"]:
        assert "/boot has 444 MiB free, needs 512 MiB" in hook.storage_shortage({**heif, n: "old"})
    usage["/boot"] = 244
    assert "needs 256 MiB" in hook.storage_shortage(heif)
    usage["/"] = 2000
    assert "needs 8192 MiB" in hook.storage_shortage(heif)


def test_older_fwupd_and_version_locked_update_manager():
    policy = build.policy()
    installed = {("fwupd", "amd64"): ("1.9.27-0ubuntu1~24.04.1", "install ok installed"),
                 ("libfwupd2", "amd64"): ("1.9.27-0ubuntu1~24.04.1", "install ok installed"),
                 ("update-manager-core", "all"): ("1:24.04.9", "install ok installed"),
                 ("python3-update-manager", "all"): ("1:24.04.9", "install ok installed")}
    selected, blocked = hook.choose(policy, installed, compare)
    assert not blocked and len(selected) == 6
    assert selected["libfwupd3"] is selected["libdrm-amdgpu1"] is None
    assert policy["fwupd"]["version"] == policy["libfwupd3"]["version"]
    assert policy["update-manager-core"]["version"] == policy["python3-update-manager"]["version"]
    del installed["fwupd", "amd64"]
    assert "libfwupd3" not in hook.choose(policy, installed, compare)[0]


def test_headless_targets_and_holds():
    policy = build.policy()
    versions = {"tcpdump": "4.99.4-3ubuntu4", "ubuntu-pro-client": "37.2ubuntu~24.04.1",
                "ubuntu-pro-client-l10n": "37.2ubuntu~24.04.1",
                "update-notifier-common": "3.192.68build3"}
    inventory = {(n, policy[n]["arch"]): (v, "install ok installed") for n, v in versions.items()}
    assert hook.choose(policy, inventory, compare) == (versions, [])
    name = "libdrm-amdgpu1"
    inventory["fwupd", "amd64"] = ("1.9.27-0ubuntu1~24.04.1", "install ok installed")
    inventory[name, "amd64"] = (policy[name]["version"], "install ok installed")
    assert name not in hook.choose(policy, inventory, compare)[0]
    inventory[name, "amd64"] = ("2.4.120-2build1", "hold ok installed")
    selected, blocked = hook.choose(policy, inventory, compare)
    assert blocked == [name] and name not in selected


def test_solver_error_discloses_only_bounded_package_fields(tmp_path, monkeypatch):
    rows = build.policy()
    selected = {"fwupd": rows["fwupd"]["old"], "libfwupd3": None}
    failure = subprocess.CalledProcessError(100, ["apt-get"],
        " fwupd : Depends: libdrm-amdgpu1 (>= 2.4.73) but it is not installable\n"
        " fwupd : Depends: https://sensitive.invalid/\n"
        " other : Depends: never-log\n", " libfwupd3 : Breaks: foo:amd64 secret-text\n")
    issues = hook.solver_review(failure, rows, selected)
    assert [d["reason"] for d in issues] == ["APT Depends: libdrm-amdgpu1 (>= 2.4.73)", "APT Breaks: foo"]
    assert issues[1]["installed"] == "absent"
    monkeypatch.setattr(hook, "REVIEW", tmp_path / "review.json")
    with pytest.raises(hook.ReviewRequired) as err:
        hook.refuse(unified_os.save, {"version": build.VERSION, "update_id": "qa"},
                    "dependency_review", list(selected), issues)
    assert "fwupd APT Depends: libdrm-amdgpu1" in str(err.value)[:120]
    assert json.loads(hook.REVIEW.read_bytes())["details"] == issues
    assert "secret" not in hook.REVIEW.read_text()
    assert not hook.solver_review(subprocess.CalledProcessError(100, [], " fwupd : Depends: https://x"),
                                  rows, selected)
