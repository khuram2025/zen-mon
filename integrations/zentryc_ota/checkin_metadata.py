"""Portal side: keep an appliance's platform component report from its check-in.

The appliance updater (``updater/components.py``, ZenPlus 1.25.35+) sends
``components`` with every check-in. The portal's check-in view stores only a
fixed set of keys in ``appliances.metadata``; ``store_components`` is the one
call it makes (see ``install_checkin_metadata.py``) to keep this report too.

The report comes from an authenticated appliance but is still untrusted input:
only the report's known top-level keys are kept, values are plain JSON
scalars, short strings and small lists/objects, nesting is bounded, and a
report over ``MAX_BYTES`` is refused as a whole. A refused or missing report
leaves the previously stored one in place (older appliances never send it),
and nothing here can fail the check-in. Pure Python, no Django imports.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

# Top-level keys written by updater/components.py collect_components().
KNOWN_KEYS = ("os", "kernel", "reboot", "packages", "unattended_upgrades",
              "postgresql", "clickhouse", "docker", "python")
MAX_BYTES = 16 * 1024
MAX_DEPTH = 4
MAX_ITEMS = 64
MAX_KEY = 80
MAX_TEXT = 300


class _Invalid(ValueError):
    pass


def _clean(value, depth):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        if abs(value) > 2 ** 53:
            raise _Invalid("integer out of range")
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise _Invalid("non-finite number")
        return value
    if isinstance(value, str):
        if len(value) > MAX_TEXT:
            raise _Invalid("text too long")
        return value
    if depth >= MAX_DEPTH:
        raise _Invalid("nested too deeply")
    if isinstance(value, list):
        if len(value) > MAX_ITEMS:
            raise _Invalid("list too long")
        return [_clean(item, depth + 1) for item in value]
    if isinstance(value, dict):
        if len(value) > MAX_ITEMS:
            raise _Invalid("object too large")
        out = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key or len(key) > MAX_KEY:
                raise _Invalid("bad key")
            out[key] = _clean(item, depth + 1)
        return out
    raise _Invalid("unsupported value")


def clean_components(report):
    """The storable form of a check-in ``components`` report, or None if refused."""
    if not isinstance(report, dict):
        return None
    try:
        if len(json.dumps(report, allow_nan=False)) > MAX_BYTES:
            return None
        cleaned = {key: _clean(report[key], 1) for key in KNOWN_KEYS if key in report}
    except (_Invalid, TypeError, ValueError, RecursionError):
        return None
    return cleaned or None


def store_components(meta, data, now=None):
    """Copy a valid ``data["components"]`` into ``meta``; return whether it was stored.

    ``meta`` is the dict the check-in view is about to save as
    ``appliance.metadata``; ``data`` is the raw parsed check-in body
    (``request.data``: the view's serializer drops undeclared fields).
    """
    try:
        # Invalidate the eligibility marker even if this report is incomplete.
        meta.pop("components_version", None)
        report = clean_components(data.get("components") if hasattr(data, "get") else None)
        if report is None:
            return False
        version = data.get("current_version")
        if isinstance(version, str) and re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", version):
            meta["components_version"] = version
        meta["components"] = report
        meta["components_reported_at"] = (now or datetime.now(timezone.utc)).isoformat()
        return True
    except Exception:  # never fail a check-in over the optional report
        return False
