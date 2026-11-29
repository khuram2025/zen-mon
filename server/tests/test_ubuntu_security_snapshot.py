import importlib.util
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("snapshot", ROOT / "scripts/ubuntu-snapshot.py")
snapshot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snapshot)


class Package:
    def __init__(self, name, old, security_version, *, hold=False, site=snapshot.HOST):
        self.shortname = name
        self.fullname = name + ":amd64"
        self.installed = NS(version=old, architecture="amd64", source_name=name)
        self.candidate = NS(version=security_version, source_name=name, architecture="amd64", uris=["https://" + site + "/pool/p.deb"],
                            origins=[NS(trusted=True, origin="Ubuntu", site=site, archive="noble-security")],
                            record={"SHA256": "7" * 64})
        self.versions = [self.candidate]
        self._pkg = NS(selected_state=int(hold))
        self.changed = self.marked_delete = self.marked_downgrade = self.marked_reinstall = False
        self.is_auto_installed = False

    def mark_install(self, **kwargs):
        self.changed = True

    def mark_auto(self, value):
        assert value == self.is_auto_installed


class Cache(list):
    broken_count = 0
    _cache = NS(file_list=[NS(archive=pocket, component=c, architecture="amd64", site=snapshot.HOST)
                           for pocket in ("noble", "noble-security") for c in snapshot.COMPONENTS])

    def get_changes(self):
        return [p for p in self if p.changed]


APT = NS(SELSTATE_HOLD=1, get_architectures=lambda: ["amd64"],
         version_compare=lambda a, b: int(a) - int(b))


def test_private_cache_prepares_download_staging_for_apt(tmp_path, monkeypatch):
    ownership = []
    monkeypatch.setattr(snapshot.shutil, "chown", lambda path, user, group: ownership.append((path, user, group)))
    snapshot.configure(tmp_path, "20261129T080000Z", "noble", "a" * 36, "fixture")
    partial = tmp_path / "archives" / "partial"
    assert partial.is_dir()
    assert ownership == [(partial, "_apt", "root")]


@pytest.mark.parametrize("count", [0, 1, 8, 103])
def test_plan_uses_the_installed_inventory(count):
    cache = Cache(Package(f"pkg-{i}", "1", "2") for i in range(count))
    cache.extend([Package("ahead", "4", "2"), Package("foreign-origin", "1", "2", site="vendor.example")])
    plan = snapshot.transaction(cache, APT, "noble", "20261129T080000Z")
    assert len(plan["required"]) == len(plan["transaction"]) == count
    assert not plan["blocked"]


def test_holds_and_missing_indices_do_not_report_success():
    cache = Cache([Package("on-hold", "1", "2", hold=True)])
    plan = snapshot.transaction(cache, APT, "noble", "stamp")
    assert plan["blocked"] == ["on-hold:amd64"] and not plan["transaction"]
    cache._cache = NS(file_list=[])
    with pytest.raises(ValueError, match="Missing signed"):
        snapshot.transaction(cache, APT, "noble", "stamp")


def test_approved_hash_depends_on_every_version():
    plan = snapshot.transaction(Cache([Package("pkg", "1", "2")]), APT, "noble", "stamp")
    modified = snapshot.transaction(Cache([Package("pkg", "1", "3")]), APT, "noble", "stamp")
    assert snapshot.digest(plan) != snapshot.digest(modified)
