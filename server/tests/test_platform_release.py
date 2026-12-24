"""Platform release selection, gates and publication invariants."""
import pytest
from scripts import platform_release as build
from updater import platform_update as hook


def test_window_is_opt_in_and_bounded():
    job = "0::/system.slice/zenplus-updater.service"
    for start, end, clock, allowed in (
        ("", "", "00:00", False), ("01:00", "01:00", "01:00", False),
        ("01:00", "03:00", "01:00", True), ("01:00", "03:00", "03:00", False),
        ("23:00", "01:00", "00:10", True), ("23:00", "01:00", "20:00", False),
        ("35:00", "01:00", "00:10", False),
    ):
        assert hook.allowed(job, True, start, end, clock) is allowed
        assert not hook.allowed(job, False, start, end, clock)
        assert not hook.allowed("0::/other", True, start, end, clock)
    operator = "0::/system.slice/zenplus-updater-install@" + "f"*64 + "-1.25.74.service\n"
    assert hook.allowed(operator, False, "", "", "12:00")
    assert not hook.allowed(operator.replace("f"*64, "invalid"), True, "10:00", "20:00", "12:00")


def test_only_qualified_upgrades_and_matching_kernel_dependencies():
    policy = build.policy()
    assert len(policy) == 326
    assert sum(v["old"] is not None for v in policy.values()) == 301
    assert build.CHROME in policy
    # Use monotone synthetic versions. Real installs compare using apt_pkg.
    rows = {k: dict(v, old="1" if v["old"] else None, version="2") for k, v in policy.items()}
    installed = {(k, r["arch"]): ("1", "install ok installed") for k, r in rows.items() if r["old"]}
    def cmp(a, b):
        return int(a)-int(b)
    installed["linux-firmware", "amd64"] = installed.pop(("linux-firmware", "all"))
    selected, blocked = hook.choose(rows, installed, cmp)
    assert selected.keys() == rows.keys() and not blocked
    installed["linux-firmware", "all"] = installed.pop(("linux-firmware", "amd64"))
    for k in ("linux-firmware", "linux-image-generic", "linux-headers-generic", build.CHROME):
        del installed[k, rows[k]["arch"]]
    installed["docker-ce", "amd64"] = ("3", "install ok installed")
    installed["containerd.io", "amd64"] = ("2", "install ok installed")
    installed["docker-ce-cli", "amd64"] = ("1", "hold ok installed")
    installed["docker-compose-plugin", "amd64"] = ("0", "install ok installed")
    selected, blocked = hook.choose(rows, installed, cmp)
    assert sorted(blocked) == ["docker-ce-cli", "docker-compose-plugin"]
    assert {n for n, v in selected.items() if v is None} == {"libfwupd3", "libdrm-amdgpu1"}
    assert not {"containerd.io", "docker-ce", build.CHROME}.intersection(selected)


def test_release_integrity_scope_and_order():
    rows = build.policy()
    inventory = {"z-platform/"+n+".deb": v["sha256"] for n, v in rows.items() if n != build.CHROME}
    inventory["code/updater/noble/platform.json"] = build.digest(build.POLICY)
    for p in (build.PLAN["script"], build.APPLY["script"], "code/updater/platform_update.py"):
        inventory[p] = build.digest(build.ROOT / "platform_update.py")
    steps = [{}, {}, {}, build.PLAN, {"script": "hooks/os-apply.py"}, build.APPLY]
    manifest = {"platform": build.metadata(), "steps": steps}
    build.verify(manifest, inventory)
    with pytest.raises(ValueError):
        build.verify(manifest, {**inventory, "z-platform/google-chrome-stable.deb": "unapproved"})
    with pytest.raises(ValueError):
        build.verify({**manifest, "steps": steps[::-1]}, inventory)
    with pytest.raises(ValueError):
        build.verify(manifest, {**inventory, "z-platform/systemd.deb": "bad"})


def test_fail_closed_on_bad_vendor_source_or_file(tmp_path):
    with pytest.raises(ValueError):
        hook.chrome_file({"url": "http://unapproved.invalid/path"}, True)
    path = tmp_path / "file.deb"
    path.write_bytes(b"bad")
    with pytest.raises(ValueError):
        hook.validate_file(path, "systemd", build.policy()["systemd"])


def test_hook_import_leaves_signed_payload_unchanged(tmp_path):
    import subprocess
    import sys

    # Run in a fresh process with bytecode enabled, even on CI with -B.
    code = tmp_path / "code/updater"
    code.mkdir(parents=True)
    (code / "unified_os.py").write_text("print('imported')", encoding="utf8")
    (tmp_path / "manifest.json").write_text('{"version": "invalid"}', encoding="utf8")
    before = sorted(code.rglob("*"))
    for apply in (False, True):
        run = subprocess.run([sys.executable, "-I", "-c", (
            "import runpy,sys,pathlib; sys.dont_write_bytecode=False; "
            "hook=runpy.run_path(sys.argv[1]); "
            f"hook['execute'](pathlib.Path(sys.argv[2]), {apply})"
        ), str(build.ROOT / "platform_update.py"), str(tmp_path)], capture_output=True, text=True)
        assert run.returncode != 0 and "Unexpected platform policy" in run.stderr
        assert "imported" in run.stdout
        assert sorted(code.rglob("*")) == before
