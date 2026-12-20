"""The Linux server agent ships inside appliance releases and is published once.

The appliance quarantines a package whose bytes change under a published
version, so the archive must be reproducible and the OTA hook must never
replace a file that is already published.
"""
import importlib.util
import shutil
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(SCRIPTS))
    return module


@pytest.fixture(scope="module")
def pkg():
    return _load("zenplus_linux_agent_package", SCRIPTS / "linux_agent_package.py")


@pytest.fixture(scope="module")
def hook():
    return _load("zenplus_ota_publish_linux_agent", SCRIPTS / "ota-publish-linux-agent.py")


def _fake_binary(tmp_path: Path) -> Path:
    binary = tmp_path / "zenplus-agent"
    binary.write_bytes(b"\x7fELF" + b"agent" * 1000)
    binary.chmod(0o700)  # the build account's umask must not leak into the archive
    return binary


def test_archive_is_reproducible_with_fixed_metadata(pkg, tmp_path):
    binary = _fake_binary(tmp_path)
    first, second = tmp_path / "a.tar.gz", tmp_path / "b.tar.gz"
    pkg.write_archive(binary, "1.14.4", first)
    pkg.write_archive(binary, "1.14.4", second)
    assert first.read_bytes() == second.read_bytes()
    assert first.stat().st_mode & 0o777 == 0o644

    with tarfile.open(first, "r:gz") as tar:
        members = {m.name: m for m in tar.getmembers()}
        assert set(members) == {"zenplus-agent", "README.txt"}
        assert members["zenplus-agent"].mode == 0o755
        assert members["README.txt"].mode == 0o644
        assert all(m.uid == 0 and m.gid == 0 and m.mtime == 0 for m in members.values())
        assert tar.extractfile("zenplus-agent").read() == binary.read_bytes()
        readme = tar.extractfile("README.txt").read().decode()
    assert "zenplus-agent-1.14.4.tar.gz" in readme
    assert "install-service" in readme and "--controller-url" in readme


def test_package_name_is_registered_by_the_appliance(pkg):
    from app.services.agent_package_names import FLAVOR_FULL, parse_package_name

    parsed = parse_package_name(pkg.package_name("1.14.4"))
    assert parsed == (FLAVOR_FULL, "1.14.4", "tar.gz")


@pytest.mark.skipif(shutil.which("go") is None and not Path("/usr/local/go/bin/go").exists(),
                    reason="Go toolchain not installed")
def test_real_build_produces_a_static_linux_binary(pkg, tmp_path):
    go = shutil.which("go") or "/usr/local/go/bin/go"
    info = pkg.build_package(ROOT / "ZenPlus_Agent", "0.0.1", tmp_path, go)
    archive = tmp_path / "linux-agent" / "zenplus-agent-0.0.1.tar.gz"
    assert info["file_name"] == archive.name and info["file_size"] == archive.stat().st_size
    assert info["platform"] == "linux" and info["arch"] == "amd64"
    with tarfile.open(archive, "r:gz") as tar:
        binary = tar.extractfile("zenplus-agent").read()
    assert binary[:4] == b"\x7fELF"
    # CGO off: no dynamic loader, so the binary runs on any glibc or musl host.
    assert b"/lib64/ld-linux" not in binary
    assert info["file_size"] > 1_000_000


def _release(tmp_path: Path, content: bytes = b"package-v1") -> Path:
    source = tmp_path / "release" / "linux-agent"
    source.mkdir(parents=True)
    (source / "zenplus-agent-1.14.4.tar.gz").write_bytes(content)
    (source / "notes.txt").write_text("ignored")
    return source


def test_hook_publishes_a_new_version(hook, tmp_path):
    source = _release(tmp_path)
    store = tmp_path / "store" / "linux"
    assert hook.publish(source, store) == ["zenplus-agent-1.14.4.tar.gz: published"]
    published = store / "zenplus-agent-1.14.4.tar.gz"
    assert published.read_bytes() == b"package-v1"
    assert published.stat().st_mode & 0o777 == 0o644
    assert sorted(p.name for p in store.iterdir()) == ["zenplus-agent-1.14.4.tar.gz"]


def test_hook_never_replaces_published_bytes(hook, tmp_path):
    source = _release(tmp_path, b"rebuilt")
    store = tmp_path / "store"
    store.mkdir()
    (store / "zenplus-agent-1.14.4.tar.gz").write_bytes(b"original")
    (store / "zenplus-agent-1.14.3.tar.gz").write_bytes(b"older")
    messages = hook.publish(source, store)
    assert "kept it" in messages[0]
    assert (store / "zenplus-agent-1.14.4.tar.gz").read_bytes() == b"original"
    assert (store / "zenplus-agent-1.14.3.tar.gz").read_bytes() == b"older"


def test_hook_is_idempotent_for_the_same_bytes(hook, tmp_path):
    source = _release(tmp_path)
    store = tmp_path / "store"
    hook.publish(source, store)
    assert hook.publish(source, store) == ["zenplus-agent-1.14.4.tar.gz: already published"]


def test_hook_without_package_is_a_no_op(hook, tmp_path):
    assert hook.publish(tmp_path / "missing", tmp_path / "store") == [
        "no Linux agent package in this release"]
    assert not (tmp_path / "store").exists()


def test_release_builder_ships_the_hook():
    source = (SCRIPTS / "build-release.py").read_text()
    assert "linux_agent_package.build_package(" in source
    assert '"code/scripts/ota-publish-linux-agent.py"' in source
    assert '"linux_agent_package": linux_agent' in source
    verifier = (SCRIPTS / "verify-ota-release.py").read_text()
    assert "Linux agent publish step is missing" in verifier


def test_signed_agent_hook_and_signature_contract(hook, tmp_path, monkeypatch):
    from app.services import linux_upgrades
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import hashlib

    builder = _load("signed_linux_package", SCRIPTS / "linux_agent_package.py")
    source = _release(tmp_path)
    archive = next(source.glob("*.tar.gz"))
    private = Ed25519PrivateKey.generate()
    monkeypatch.setattr(linux_upgrades, "KEY", private.public_key())
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    size = archive.stat().st_size
    metadata = dict(version="1.14.4", file_size=size, sha256=digest)
    sig = private.sign(builder.signature_message(metadata))
    (source / (archive.name + ".sig")).write_bytes(sig)
    store = tmp_path / "store"
    hook.publish(source, store)
    hook.publish(source, store)
    assert linux_upgrades.read_signature(store / archive.name, "1.14.4", size, digest)
    assert not linux_upgrades.read_signature(store / archive.name, "1.14.5", size, digest)
    assert not linux_upgrades.read_signature(store / archive.name, "1.14.4", size, "0"*64)
