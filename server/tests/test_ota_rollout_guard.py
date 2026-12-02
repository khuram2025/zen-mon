"""The portal's rollout promotion guard (integrations/zentryc_ota/rollout_guard.py), run without Django.

The guard verifies real signed packages, so these tests build real Ed25519-signed archives and stand in only for the
Django pieces it imports (settings, the Release model's query and the rollout-policy relation).
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import tarfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# Chain of the real portal: 1.23.7 is the entry, every later release names its predecessor as its minimum.
CHAIN = [("1.23.7", None), ("1.23.8", "1.23.7"), ("1.23.9", "1.23.8"), ("1.24.0", "1.23.9")]


class Policies:
    def __init__(self, items):
        self.items = items

    def order_by(self, *_):
        return self

    def first(self):
        return self.items[-1] if self.items else None


@pytest.fixture
def guard(monkeypatch, tmp_path):
    """Import the guard with a stand-in for Django and the `ota` package; return (module, settings, releases, helpers)."""
    from integrations.zentryc_ota import upgrade_path

    settings = NS(BASE_DIR=tmp_path, PACKAGE_STORAGE_PATH=tmp_path, ZENPLUS_RELEASE_PUBLIC_KEY=tmp_path / "release.pub")
    releases: list = []

    class Release:
        class objects:  # noqa: N801 - mirrors the Django manager access
            @staticmethod
            def filter(**kwargs):
                return [r for r in releases if r.product == kwargs["product"] and r.arch == kwargs["arch"] and r.is_published]

    django = types.ModuleType("django")
    conf = types.ModuleType("django.conf")
    conf.settings = settings
    ota = types.ModuleType("ota")
    models = types.ModuleType("ota.models")
    models.Release = Release
    ota_path = types.ModuleType("ota.upgrade_path")
    ota_path.plan_upgrade = upgrade_path.plan_upgrade
    ota_path.version_key = upgrade_path.version_key
    for name, module in (("django", django), ("django.conf", conf), ("ota", ota), ("ota.models", models),
                         ("ota.upgrade_path", ota_path)):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.delitem(sys.modules, "integrations.zentryc_ota.rollout_guard", raising=False)
    from integrations.zentryc_ota import rollout_guard

    key = Ed25519PrivateKey.generate()
    (tmp_path / "release.pub").write_bytes(key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))

    def build(*, old_age_days=0, target_age_days=0, chain=CHAIN):
        """Sign and store one package per release; the target is the last one."""
        releases.clear()
        for index, (version, minimum) in enumerate(chain):
            target = index == len(chain) - 1
            age = target_age_days if target else old_age_days
            manifest = json.dumps(dict(version=version, min_version=minimum, arch="amd64",
                                       release_date=(datetime.now(timezone.utc) - timedelta(days=age)).isoformat())).encode()
            package = tmp_path / f"update-{version}.zup"
            with tarfile.open(package, "w:gz") as archive:
                for name, data in (("manifest.json", manifest), ("manifest.json.sig", key.sign(manifest))):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            releases.append(NS(pk=version, version=version, min_version=minimum, arch="amd64", product="ota", is_published=True,
                               package_sha256=hashlib.sha256(package.read_bytes()).hexdigest(),
                               rollout_policies=Policies([NS(stage="full", target_pct=100, target_group=None, completed_at=None)])))
        return releases[-1]

    return NS(module=rollout_guard, settings=settings, releases=releases, build=build, dir=tmp_path, key=key)


def test_ageing_old_bridges_do_not_block_a_fresh_release(guard):
    target = guard.build(old_age_days=31)          # 1.23.7 to 1.23.9 are all past the 30-day window, 1.24.0 is fresh
    assert guard.module.validate_rollout_path(target, {}) == ["1.24.0"]


def test_the_whole_chain_can_still_be_demanded(guard):
    target = guard.build(old_age_days=31)
    guard.settings.ZENPLUS_OTA_VALIDATE_FULL_CHAIN = True
    with pytest.raises(ValueError, match="age window"):
        guard.module.validate_rollout_path(target, {})
    guard.build(old_age_days=0)                    # a fresh chain passes in full-chain mode, in install order
    assert guard.module.validate_rollout_path(guard.releases[-1], {}) == ["1.23.7", "1.23.8", "1.23.9", "1.24.0"]


def test_the_promoted_release_must_itself_be_inside_the_window(guard):
    target = guard.build(old_age_days=0, target_age_days=31)
    with pytest.raises(ValueError, match="age window"):
        guard.module.validate_rollout_path(target, {})


def test_a_future_dated_release_is_refused(guard):
    target = guard.build(target_age_days=-3)
    with pytest.raises(ValueError, match="age window"):
        guard.module.validate_rollout_path(target, {})


def test_a_modified_package_is_refused(guard):
    target = guard.build()
    (guard.dir / "update-1.24.0.zup").write_bytes(b"modified")
    with pytest.raises(ValueError, match="hash mismatch"):
        guard.module.validate_rollout_path(target, {})


def test_a_package_signed_by_another_key_is_refused(guard):
    target = guard.build()
    other = Ed25519PrivateKey.generate()
    (guard.dir / "release.pub").write_bytes(other.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    with pytest.raises(Exception):                  # cryptography.exceptions.InvalidSignature
        guard.module.validate_rollout_path(target, {})


def test_a_catalog_minimum_that_differs_from_the_signed_one_is_refused(guard):
    target = guard.build()
    target.min_version = "1.23.8"
    with pytest.raises(ValueError, match="min_version differs"):
        guard.module.validate_rollout_path(target, {})


def test_a_release_without_a_minimum_is_checked_on_its_own(guard):
    target = guard.build(chain=[("1.23.7", None)])
    assert guard.module.validate_rollout_path(target, {}) == ["1.23.7"]


def test_full_chain_mode_still_requires_every_bridge_to_be_rolled_out_at_one_hundred_percent(guard):
    target = guard.build()
    guard.settings.ZENPLUS_OTA_VALIDATE_FULL_CHAIN = True
    guard.releases[1].rollout_policies = Policies([NS(stage="paused", target_pct=100, target_group=None, completed_at=None)])
    with pytest.raises(ValueError, match="no active rollout"):
        guard.module.validate_rollout_path(target, {})
    guard.releases[1].rollout_policies = Policies([NS(stage="full", target_pct=50, target_group=None, completed_at=None)])
    with pytest.raises(ValueError, match="100%"):
        guard.module.validate_rollout_path(target, {})


def test_an_unpublished_minimum_is_still_an_error_in_full_chain_mode_only(guard):
    target = guard.build()
    guard.releases[2].is_published = False         # 1.23.9, the signed minimum of 1.24.0
    assert guard.module.validate_rollout_path(target, {}) == ["1.24.0"]   # appliances at 1.23.9 need no bridge
    guard.settings.ZENPLUS_OTA_VALIDATE_FULL_CHAIN = True
    with pytest.raises(Exception, match="missing or unpublished"):
        guard.module.validate_rollout_path(target, {})


CATALOG_CHAIN = [("1.24.36", "1.23.9"), ("1.24.38", "1.24.36")]


def test_catalog_bridge_is_verified_without_requiring_retired_bridges(guard):
    target = guard.build(chain=CATALOG_CHAIN)
    assert guard.module.validate_rollout_path(target, {}) == ["1.24.36", "1.24.38"]


@pytest.mark.parametrize("minimum", [None, "1.23.9", "1.24.29", "1.24.35"])
@pytest.mark.parametrize("version", ["1.24.38", "1.25.0", "2.0.0"])
def test_future_promotion_cannot_bypass_catalog_floor(guard, minimum, version):
    target = guard.build(chain=[("1.24.36", "1.23.9"), (version, minimum)])
    with pytest.raises(ValueError, match="must require catalog bridge 1.24.36"):
        guard.module.validate_rollout_path(target, {})


@pytest.mark.parametrize("bridge_age", [0, 31])
@pytest.mark.parametrize("problem", ["missing", "unpublished", "tampered", "paused", "partial", "wrong_group"])
def test_catalog_bridge_must_be_available_valid_and_cover_the_audience(guard, problem, bridge_age):
    # An expired bridge is still verified in full; only its age stops counting on promotion.
    target = guard.build(chain=CATALOG_CHAIN, old_age_days=bridge_age)
    bridge = guard.releases[0]
    if problem == "missing":
        guard.releases.remove(bridge)
    elif problem == "unpublished":
        bridge.is_published = False
    elif problem == "tampered":
        (guard.dir / "update-1.24.36.zup").write_bytes(b"modified")
    elif problem in ("paused", "partial", "wrong_group"):
        bridge.rollout_policies = Policies([NS(stage="paused" if problem == "paused" else "full",
            target_pct=50 if problem == "partial" else 100,
            target_group="other" if problem == "wrong_group" else None, completed_at=None)])
    with pytest.raises(ValueError):
        guard.module.validate_rollout_path(target, {})


def test_higher_future_minimum_preserves_required_catalog_chain(guard):
    target = guard.build(chain=[*CATALOG_CHAIN, ("1.25.0", "1.24.38")])
    assert guard.module.validate_rollout_path(target, {}) == ["1.24.36", "1.24.38", "1.25.0"]


def test_higher_minimum_cannot_route_through_legacy_37_and_skip_catalog_bridge(guard):
    target = guard.build(chain=[("1.24.36", "1.23.9"), ("1.24.37", "1.23.9"),
                               ("1.24.39", "1.24.37")])
    with pytest.raises(ValueError, match="path bypasses catalog bridge 1.24.36"):
        guard.module.validate_rollout_path(target, {})


def test_an_expired_catalog_bridge_no_longer_blocks_promoting_a_fresh_release(guard):
    # 2026-12-02: 1.24.36 (signed 2026-11-01) left the 30-day window and the portal refused every rollout.
    target = guard.build(chain=CATALOG_CHAIN, old_age_days=31)
    assert guard.module.validate_rollout_path(target, {}) == ["1.24.36", "1.24.38"]
    target = guard.build(chain=[*CATALOG_CHAIN, ("1.25.0", "1.24.38")], old_age_days=45)
    assert guard.module.validate_rollout_path(target, {}) == ["1.24.36", "1.24.38", "1.25.0"]


def test_the_promoted_release_itself_still_has_to_be_fresh_with_an_expired_bridge(guard):
    target = guard.build(chain=CATALOG_CHAIN, old_age_days=31, target_age_days=31)
    with pytest.raises(ValueError, match="1.24.38 is outside the default manifest age window"):
        guard.module.validate_rollout_path(target, {})


def test_the_daily_route_check_from_an_old_install_still_reports_the_expired_bridge(guard):
    # check_required_bridges judges the route a returning 1.24.29 appliance installs: the bridge is on it.
    target = guard.build(chain=CATALOG_CHAIN, old_age_days=31)
    with pytest.raises(ValueError, match="1.24.36 is outside the default manifest age window"):
        guard.module.validate_rollout_path(target, {}, installed="1.24.29", valid_for_days=7)
    target = guard.build(chain=CATALOG_CHAIN, old_age_days=25)
    with pytest.raises(ValueError, match="Signed release 1.24.36 expires on"):
        guard.module.validate_rollout_path(target, {}, installed="1.24.29", valid_for_days=7)
    # Promotion of the same release is not held by the bridge's coming expiry.
    assert guard.module.validate_rollout_path(target, {}, valid_for_days=7) == ["1.24.36", "1.24.38"]


def test_full_chain_mode_still_refuses_an_expired_catalog_bridge(guard):
    target = guard.build(chain=[*CHAIN[:3], *CATALOG_CHAIN], old_age_days=31)
    guard.settings.ZENPLUS_OTA_VALIDATE_FULL_CHAIN = True
    try:
        with pytest.raises(ValueError, match="age window"):
            guard.module.validate_rollout_path(target, {})
    finally:
        del guard.settings.ZENPLUS_OTA_VALIDATE_FULL_CHAIN


def test_a_future_dated_bridge_is_still_refused(guard):
    target = guard.build(chain=CATALOG_CHAIN, old_age_days=-3)
    with pytest.raises(ValueError, match="1.24.36 is outside the default manifest age window"):
        guard.module.validate_rollout_path(target, {})
