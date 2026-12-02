"""The result of the most recent check-in with Zentryc, for the dashboard.

Written by ``agent.checkin`` (scheduled or manual) to a small public record
next to the manual-install status: when, whether it reached the portal, and
what started it. Never credentials, URLs, request bodies or server replies.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

CHECKIN_STATUS = Path("/opt/zenplus/updater/logs/checkin-status.json")
# Set by zenplus-updater-checkin.service (the dashboard's Check for Updates).
TRIGGER_ENV = "ZENPLUS_CHECKIN_TRIGGER"
TRIGGERS = ("scheduled", "manual")


def trigger() -> str:
    value = os.environ.get(TRIGGER_ENV, "scheduled")
    return value if value in TRIGGERS else "scheduled"


def write(state: str, message: str = "", path: Path | None = None) -> None:
    """Record ``ok`` or ``failed``; a failure to record never fails the check-in."""
    path = path or CHECKIN_STATUS
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".checkin-", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump({"state": state, "trigger": trigger(), "message": message[:200],
                           "at": datetime.now(timezone.utc).isoformat()}, stream)
                os.fchmod(stream.fileno(), 0o644)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    except OSError:
        pass


def read(path: Path | None = None) -> dict | None:
    try:
        data = json.loads((path or CHECKIN_STATUS).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("state") not in ("ok", "failed"):
        return None
    return {key: data.get(key) for key in ("state", "trigger", "message", "at")}
