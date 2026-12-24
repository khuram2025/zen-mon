"""Builder contracts for the qualified Noble maintenance package."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil

VERSION = "1.25.80"
ROOT = Path(__file__).resolve().parents[1] / "updater"
POLICY = ROOT / "noble/platform.json"
PLAN = {"type": "run_hook", "script": "hooks/platform-plan.py", "timeout": 320}
APPLY = {"type": "run_hook", "script": "hooks/platform-apply.py", "timeout": 1050}
CHROME = "google-chrome-stable"


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def policy():
    rows = json.loads(POLICY.read_bytes())
    catalog = json.loads((ROOT / "noble/catalog.json").read_bytes())
    for n, v in rows.items():
        if (not re.fullmatch("[a-z0-9][a-z0-9+.-]+", n)
                or not re.fullmatch("[0-9a-f]{64}", v["sha256"])
                or not 0 < v["size"] < 350_000_000 or v["arch"] not in ("amd64", "all")):
            raise ValueError("Invalid metadata for " + n)
        if n == CHROME:
            if not v["url"].startswith("https://dl.google.com/linux/chrome-stable/deb/pool/main/g/google-chrome-stable/"):
                raise ValueError("Unapproved Chrome source")
        elif n.startswith("docker-") or n == "containerd.io":
            if not v["url"].startswith("https://download.docker.com/linux/ubuntu/dists/noble/pool/stable/amd64/"):
                raise ValueError("Unapproved Docker source")
        elif (not v["url"].startswith(("https://archive.ubuntu.com/ubuntu/pool/", "https://security.ubuntu.com/ubuntu/pool/"))
              or v["version"] not in catalog.get(n, [])):
            raise ValueError("Package outside the approved Ubuntu snapshot " + n)
    if (len(rows) != 319 or sum(v["old"] is None for v in rows.values()) != 23
            or set(rows).intersection(json.loads((ROOT / "noble/policy.json").read_bytes())["packages"])):
        raise ValueError("Unexpected maintenance scope")
    return rows


def metadata():
    return dict(policy_sha256=digest(POLICY), reboot="operator", suite="noble", arch="amd64",
                selection="manual-or-configured-window", version=VERSION, bundled=len(policy()) - 1)


def stage(directory):
    cache = Path(os.environ["ZENPLUS_PLATFORM_CACHE"])
    target = directory / "z-platform"
    target.mkdir()
    for n, v in policy().items():
        if n == CHROME:
            continue  # Fetch only on machines where Chrome is already installed.
        src = cache / (n + ".deb")
        if src.is_symlink() or src.stat().st_size != v["size"] or digest(src) != v["sha256"]:
            raise ValueError("Invalid maintenance payload " + n)
        shutil.copyfile(src, target / src.name)
    for step in (PLAN, APPLY):
        shutil.copyfile(ROOT / "platform_update.py", directory / step["script"])
    return metadata()


def prefix():
    from updater.preflight_group import CHECKS, FIRST
    return [dict(FIRST, timeout=120), *[dict(type="run_hook", script=s, timeout=t) for s, t in CHECKS]]


def bundle_preflight(steps):
    from updater.preflight_group import FIRST
    checks = prefix()
    if steps[:len(checks)] != checks:
        raise ValueError("Unexpected platform preflight sequence")
    return [FIRST.copy(), *steps[len(checks):]]


def checked_steps(steps, inventory):
    from updater.preflight_group import FIRST
    checks = prefix()
    names = {s["script"] for s in checks}
    for rel in ("scripts/ota-preflight.py", "updater/preflight_group.py", "scripts/ota-snapshot-units.py"):
        if inventory.get("code/" + rel) != digest(ROOT.parent / rel):
            raise ValueError("Preflight file missing or changed: " + rel)
    if (len(steps) < 3 or steps[0] != FIRST
            or steps[1] != dict(type="run_hook", script="code/scripts/ota-monitoring-maintenance.py", timeout=30)
            or steps[2].get("type") != "stop_services"
            or any(step.get("script") in names for step in steps[1:])):
        raise ValueError("Missing, reordered or repeated platform preflight")
    return checks + steps[1:]


def verify(manifest, inventory):
    steps = manifest["steps"]
    files = {"z-platform/" + n + ".deb": v["sha256"] for n, v in policy().items() if n != CHROME}
    scripts = [PLAN["script"], APPLY["script"], "code/updater/platform_update.py"]
    if (manifest.get("platform") != metadata()
            or inventory.get("code/updater/noble/platform.json") != digest(POLICY)
            or files != {k: v for k, v in inventory.items() if k.startswith("z-platform/")}
            or any(inventory.get(n) != digest(ROOT / "platform_update.py") for n in scripts)
            or [s for s in steps if s.get("script") in scripts] != [PLAN, APPLY]
            or steps[3] != PLAN or steps[steps.index(APPLY)-1].get("script") != "hooks/os-apply.py"):
        raise ValueError("Unexpected platform package or hook order")
