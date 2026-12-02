"""Verify prerequisite artifacts and rollout reachability before promotion."""
import hashlib
import json
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives.serialization import load_pem_public_key
from ota.upgrade_path import plan_upgrade, version_key

# 1.24.37 omitted the Windows installer catalog. Subsequent releases must not
# repeat that path, including releases published with older build tooling.
CATALOG_BRIDGE = "1.24.36"
CATALOG_BRIDGE_ENTRY = "1.24.35"
FIRST_CATALOG_DEPENDENT = "1.24.38"


def validate_rollout_path(release, data, *, installed=None, valid_for_days=0):
    from django.conf import settings
    from ota.models import Release

    catalog = list(Release.objects.filter(product="ota", arch=release.arch, is_published=True))
    # Judge the path for the appliances this release supports: every appliance at or above its signed minimum
    # (scripts/release_policy.py forces that minimum to be at least the recorded bridge floor). Older bridge releases
    # are then not part of the promoted path, so their manifests ageing out of the 30-day window cannot block a
    # fresh release. Everything the promoted path contains is still fully verified below. Set
    # ZENPLUS_OTA_VALIDATE_FULL_CHAIN = True to verify the whole chain from 0.0.0 as before.
    start = "0.0.0" if getattr(settings, "ZENPLUS_OTA_VALIDATE_FULL_CHAIN", False) else (release.min_version or "0.0.0")
    requires_catalog = version_key(release.version) >= version_key(FIRST_CATALOG_DEPENDENT)
    if requires_catalog:
        if not release.min_version or version_key(release.min_version) < version_key(CATALOG_BRIDGE):
            raise ValueError(f"Release {release.version} must require catalog bridge {CATALOG_BRIDGE} or later")
        # Include the catalog bridge itself, not just releases after the
        # declared minimum. Retired, pre-catalog prerequisites remain outside
        # this scope; full-chain mode continues to verify those too.
        if not getattr(settings, "ZENPLUS_OTA_VALIDATE_FULL_CHAIN", False):
            start = CATALOG_BRIDGE_ENTRY
    if installed is not None:
        start = min((start, installed), key=version_key)
    path = plan_upgrade(start, release, catalog)
    if requires_catalog and not any(step.version == CATALOG_BRIDGE for step in path):
        raise ValueError(f"Required path bypasses catalog bridge {CATALOG_BRIDGE}")
    key_path = Path(getattr(settings, "ZENPLUS_RELEASE_PUBLIC_KEY", Path(settings.BASE_DIR) / "keys" / "zenplus-release.pub"))
    key = load_pem_public_key(key_path.read_bytes())
    for step in path:
        package = Path(settings.PACKAGE_STORAGE_PATH) / f"update-{step.version}.zup"
        with package.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        if digest != step.package_sha256:
            raise ValueError(f"Package hash mismatch for prerequisite {step.version}")
        with tarfile.open(package, "r:gz") as archive:
            raw = archive.extractfile("manifest.json").read()
            key.verify(archive.extractfile("manifest.json.sig").read(), raw)
            manifest = json.loads(raw)
        for field in ("version", "min_version", "arch"):
            if (manifest.get(field) or None) != (getattr(step, field) or None):
                raise ValueError(f"Signed {field} differs from catalog for {step.version}")
        released = datetime.fromisoformat(manifest["release_date"])
        if released.tzinfo is None:
            released = released.replace(tzinfo=timezone.utc)
        if released > datetime.now(timezone.utc) + timedelta(days=1):
            raise ValueError(f"Prerequisite {step.version} is outside the default manifest age window; publish a supported replacement path")
        # The 30-day window (which appliances enforce on every manifest) applies to the steps
        # the judged appliances install: above `installed` when a route from an installed
        # version is checked (check_required_bridges, from 1.24.29, so it still reports an
        # expiring bridge), otherwise above the release's signed minimum, plus the release
        # itself. On promotion the catalog bridge, at or below the minimum, is only taken by
        # appliances below the floor: it is still verified in full (hash, signature, signed
        # fields, publication, rollout coverage), but its age no longer blocks every release.
        # From 2026-12-01 17:52 UTC, 30 days after 1.24.36 was signed, no rollout of any
        # release could be created. Appliances below the floor need a freshly signed
        # replacement bridge.
        floor = installed if installed is not None else release.min_version
        installed_by_supported = (step.pk == release.pk or floor is None
                                  or version_key(step.version) > version_key(floor))
        if (installed_by_supported or getattr(settings, "ZENPLUS_OTA_VALIDATE_FULL_CHAIN", False)) \
                and released < datetime.now(timezone.utc) - timedelta(days=30):
            raise ValueError(f"Prerequisite {step.version} is outside the default manifest age window; publish a supported replacement path")
        if valid_for_days and installed_by_supported \
                and released + timedelta(days=30) <= datetime.now(timezone.utc) + timedelta(days=valid_for_days):
            expiry = (released + timedelta(days=30)).date()
            raise ValueError(f"Signed release {step.version} expires on {expiry}. Publish a supported replacement path.")
        if step.pk == release.pk:
            continue
        policy = step.rollout_policies.order_by("-created_at").first()
        if not policy or policy.stage not in ("full", "canary", "percentage") or policy.completed_at is not None:
            raise ValueError(f"Required bridge {step.version} has no active rollout")
        if policy.target_pct != 100:
            raise ValueError(f"Required bridge {step.version} must reach 100% before a dependent rollout")
        if policy.target_group and policy.target_group != data.get("target_group"):
            raise ValueError(f"Required bridge {step.version} does not cover the target group")
    return [step.version for step in path]
