"""Exact payload contract for the single-enrollment Ubuntu security update trial."""
import json

from reference_bridge_profile import verify_scope

PROFILE = "lab-os8-snapshot-patch"
VERSION = "1.25.9003"
BASE = "1.25.1"
TAG = f"zenplus-{PROFILE}-v{VERSION}"
REFERENCE = "00a1f3a6-a93f-4143-abe3-f63f5d05fdf1"
STEPS = [{"type": "run_hook", "script": "hooks/check.py", "timeout": 60},
         {"type": "run_hook", "script": "hooks/install.py", "timeout": 600}]
# Recovery for the OS, application data and package scripts uses the pre-patch VM snapshot.
ROLLBACK_STEPS = []


def payload(repo):
    manifest = (repo / "scripts/lab-os8-targets.json").read_bytes()
    rows = json.loads(manifest)
    if len({r["name"] for r in rows}) != len(rows) or len(rows) != 8:
        raise ValueError("Expected exactly eight distinct lab packages")
    hook = (repo / "scripts/lab-os8-patch.py").read_bytes()
    if REFERENCE.encode() not in hook:
        raise ValueError("Enrollment mismatch in OS hook")
    return {"code/.version": (VERSION + "\n").encode(), "hooks/targets.json": manifest,
            **{s["script"]: hook for s in STEPS}}


def verify(repo, manifest, archive):
    verify_scope(manifest, archive, payload(repo), TAG, PROFILE, VERSION, BASE, STEPS, ROLLBACK_STEPS,
                 reference=REFERENCE)
