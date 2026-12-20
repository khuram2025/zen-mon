"""Regression coverage for the qualified offline NodeSource update."""
import hashlib
from pathlib import Path

import pytest

from scripts import node_security as node
from updater import components


def package(version, arch="amd64", status="install ok installed", name="nodejs"):
    return {name: (version, arch, status)}


@pytest.mark.parametrize("version", ["26.0.0", "26.9.1", "26.14.0", "26.15.0"])
def test_affected(version):
    assert node.candidate(package(version + "-1nodesource1"))
    with pytest.raises(RuntimeError):
        node.check_builder("v" + version)


@pytest.mark.parametrize("version", ["20.20.2", "22.1.0", "24.5.0", "26.15.1", "26.16.0", "27.0.0"])
def test_unaffected(version):
    assert not node.candidate(package(version + "-1nodesource1"))
    node.check_builder("v" + version)


@pytest.mark.parametrize("installed", [
    package("26.15.0-1nodesource1", arch="arm64"),
    package("26.15.0-1nodesource1", status="hold ok installed"),
    package("26.15.0-1nodesource1", status="install ok unpacked"),
    package("26.14.0-1ubuntu1"), package("26.15.0-ns6.3.11", name="nsolid"),
    package("1:26.15.0-1", name="libnode145"),
    package("27.0.0-alpha.0.3.0"), package("27.0.0~alpha.0.0"),
])
def test_outside_qualified_scope(installed):
    with pytest.raises(RuntimeError):
        node.candidate(installed)


def test_alpha():
    assert not node.candidate(package("27.0.0-alpha.0.4.0"))
    with pytest.raises(RuntimeError):
        node.check_builder("v27.0.0-alpha.0.3.0")


def test_absent_no_install(monkeypatch, tmp_path):
    monkeypatch.setattr(node, "packages", lambda: {})
    node.patch(tmp_path / "absent", True)


def test_untrusted_deb(monkeypatch, tmp_path):
    monkeypatch.setattr(node, "packages", lambda: package("26.15.0-1nodesource1"))
    f = tmp_path / "tampered"
    f.write_bytes(b"x")
    monkeypatch.setattr(node, "SIZE", 1)
    with pytest.raises(RuntimeError, match="SHA-256"):
        node.patch(f, True)


def test_hook_order_and_signed_payload():
    digest = hashlib.sha256(Path(node.__file__).read_bytes()).hexdigest()
    inv = {node.CHECK["script"]: digest, node.APPLY["script"]: digest, "hooks/" + node.DEB: node.SHA256}
    steps = [{}, node.CHECK, {"script": "code/scripts/ota-create-backup.py"}, node.APPLY]
    node.verify_release(steps, inv)
    for invalid in (steps[:-1], steps[::-1], steps + [node.APPLY]):
        with pytest.raises(RuntimeError):
            node.verify_release(invalid, inv)
    for key in inv:
        with pytest.raises(RuntimeError):
            node.verify_release(steps, {**inv, key: "0" * 64})


def test_dpkg_inventory(monkeypatch):
    monkeypatch.setattr(node, "run", lambda *_: "nodejs\t26.14.0-1nodesource1\tamd64\tinstall ok installed")
    assert node.candidate(node.packages())
    rows = "nodejs\t26.15.1-1nodesource1\tinstalled\nlibnode145\t26.15.1\tinstalled\nnodejs-doc\t1\tinstalled"
    monkeypatch.setattr(components, "_run", lambda _: rows)
    assert components.packages() == {"nodejs": node.TARGET, "libnode145": "26.15.1"}


def test_local_npm_changes(monkeypatch, tmp_path):
    monkeypatch.setattr(node, "run", lambda *_: "")
    (tmp_path / "local").touch()
    with pytest.raises(RuntimeError, match="Unmanaged"):
        node.check_npm(tmp_path)
