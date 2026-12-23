"""Exercise the maintenance split without starting any services or changing the host."""
import subprocess

import pytest

from integrations.zentryc_ota import install_patch_inventory as portal
from scripts import platform_release
from updater import platform_update, unified_os

VENDOR = {
    "containerd.io": "2.2.3-1~ubuntu.24.04~noble",
    "docker-buildx-plugin": "0.34.0-1~ubuntu.24.04~noble",
    "docker-ce": "5:29.4.3-1~ubuntu.24.04~noble",
    "docker-ce-cli": "5:29.4.3-1~ubuntu.24.04~noble",
    "docker-ce-rootless-extras": "5:29.4.3-1~ubuntu.24.04~noble",
    "docker-compose-plugin": "5.1.3-1~ubuntu.24.04~noble",
    "docker-model-plugin": "1.1.37-1~ubuntu.24.04~noble"
}


def compare(a, b):
    if a == b:
        return 0
    return -1 if subprocess.run(["dpkg", "--compare-versions", a, "lt", b]).returncode == 0 else 1


def test_older_docker_set_and_prerequisite():
    source = (platform_release.ROOT.parent / ".version").read_text().splitlines()[0]
    assert tuple(map(int, source.split("."))) >= tuple(map(int, platform_release.VERSION.split(".")))
    assert platform_release.VERSION == "1.25.79"
    rows = platform_release.policy()
    installed = {(n, "amd64"): (v, "install ok installed") for n, v in VENDOR.items()}
    installed["nftables", "amd64"] = ("1.0.9-1build1", "install ok installed")
    installed["libnftables1", "amd64"] = ("1.0.9-1build1", "install ok installed")
    installed["open-vm-tools", "amd64"] = ("2:12.5.0-1~ubuntu0.24.04.2", "install ok installed")
    selected, blocked = platform_update.choose(rows, installed, compare)
    assert not blocked and len(selected) == 10
    assert platform_update.partition(selected, blocked) == (selected, [], [])


@pytest.mark.parametrize("old,status,reason", [
    ("5:29.4.2-1~ubuntu.24.04~noble", "install ok installed", "Below minimum"),
    (VENDOR["docker-ce"], "hold ok installed", "Package held or not ready"),
])
def test_vendor_deferral_preserves_independent_ubuntu(old, status, reason):
    rows = platform_release.policy()
    installed = {(n, "amd64"): (v, "install ok installed") for n, v in VENDOR.items()}
    installed["docker-ce", "amd64"] = (old, status)
    installed["nftables", "amd64"] = ("1.0.9-1build1", "install ok installed")
    selected, blocked = platform_update.choose(rows, installed, compare)
    kept, hard, deferred = platform_update.partition(selected, blocked)
    assert set(kept) == {"nftables"} and not hard and set(deferred) == set(VENDOR)
    pending = [{"name": n, "architecture": a, "installed": v[0]} for (n, a), v in installed.items()]
    review = unified_os.package_review(rows, installed, pending, compare)
    assert review == [dict(name="docker-ce", architecture="amd64", installed=old,
                           minimum=VENDOR["docker-ce"], required=rows["docker-ce"]["version"], reason=reason)]
    details = platform_update.describe(rows, installed, deferred, compare, blocked)
    assert len(details) == 7 and review[0] in details
    assert platform_update.partition(selected, blocked + ["linux-generic"])[1] == ["linux-generic"]


@pytest.mark.parametrize("n", [0, 100, 119, 1024, 1025])
def test_inventory_limit_is_explicit(n):
    info = dict(baseline="noble", security=[], vendor=[], updates=[{}] * n)
    data = unified_os.portal_report(info, "updates_needed", "test")
    assert len(data["packages"]) == min(1024, n)
    assert data["pending_total"] == n and data["truncated"] == (n > 1024)


def test_reject_portal_drift_and_reapplication(tmp_path):
    src = b"class OSPatchCheckSerializer(object):\n" + portal.BEFORE.encode()
    out = portal.patched(src)
    assert b"max_length=1024" in out
    for bad in (b"", src + src, out):
        with pytest.raises(ValueError):
            portal.patched(bad)
    target = tmp_path / "serializers.py"
    target.write_bytes(src)
    with pytest.raises(ValueError):
        portal.install(target, "unexpected")
    assert target.read_bytes() == src
