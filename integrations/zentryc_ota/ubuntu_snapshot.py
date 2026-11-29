"""Serve an explicitly enabled Ubuntu snapshot to enrolled appliances over HTTPS."""
import base64
import binascii
import re
from types import SimpleNamespace

from django.conf import settings
from django.http import HttpResponse
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied

from ota.auth import authenticate_appliance


def archive_path(path):
    # No query strings, dot segments, arbitrary hosts or arbitrary upstream paths.
    if len(path) > 600 or any(part in ("", ".", "..") for part in path.split("/")):
        return False
    component = r"(?:main|restricted|universe|multiverse)"
    suite = r"(?:jammy|noble|resolute)(?:-security)?"
    index = (component + r"/binary-[a-z0-9]+/(?:Packages(?:\.(?:xz|gz|bz2|lz4|zst))?"
             r"|by-hash/SHA256/[a-f0-9]{64})")
    return bool(re.fullmatch(r"dists/" + suite + r"/(?:InRelease|Release(?:\.gpg)?|" + index + r")", path)
                or re.fullmatch(r"pool/" + component + r"/[a-z0-9]+/[a-z0-9.+-]+/[a-zA-Z0-9.+_~-]+\.deb", path))


def rollout_allowed(appliance, release, rollout):
    entry = getattr(settings, "UBUNTU_SNAPSHOT_RELEASES", {}).get(release.version)
    if entry is None:
        return False
    sub = appliance.subscription
    return bool(rollout and rollout.stage == "canary" and not rollout.auto_promote
                and rollout.completed_at is None and rollout.target_pct == 100
                and rollout.target_group == appliance.rollout_group == entry["group"]
                and appliance.is_active and sub and sub.is_active and not sub.is_expired
                and sub.subscription_type == "ota" and appliance.arch == release.arch
                and appliance.current_version == release.min_version
                and str(appliance.id) == entry["enrollment"]
                and entry["enrollment"] in settings.UBUNTU_SNAPSHOT_ENROLLMENTS.get(entry["snapshot"], ()))


@api_view(["GET", "HEAD"])
@authentication_classes([])
@permission_classes([])
def download(request, stamp, path):
    # Keys are UTC snapshot IDs. Each value explicitly lists eligible enrollments.
    members = getattr(settings, "UBUNTU_SNAPSHOT_ENROLLMENTS", {}).get(stamp, ())
    if not members or not re.fullmatch(r"\d{8}T\d{6}Z", stamp) or not archive_path(path):
        return HttpResponse(status=404)
    if not request.is_secure():
        return HttpResponse(status=403)
    try:
        scheme, token = request.headers.get("Authorization", "").split(" ", 1)
        if scheme.lower() != "basic":
            raise ValueError()
        device, secret = base64.b64decode(token, validate=True).decode("ascii").split(":", 1)
        if device not in members:
            return HttpResponse(status=404)
        principal = authenticate_appliance(SimpleNamespace(headers={
            "X-Appliance-ID": device, "Authorization": "Bearer " + secret}))
    except (ValueError, UnicodeError, binascii.Error, AuthenticationFailed, PermissionDenied):
        return HttpResponse(status=401, headers={"WWW-Authenticate": 'Basic realm="Zentryc Ubuntu snapshots"'})
    sub = principal.subscription
    if not sub or not sub.is_active or sub.is_expired or sub.subscription_type != "ota":
        return HttpResponse(status=404)
    # Nginx streams public Ubuntu content. Appliance credentials stay at Zentryc.
    return HttpResponse(headers={"X-Accel-Redirect": f"/_zentryc_ubuntu/{stamp}/{path}",
                                 "Cache-Control": "private, no-store"})
