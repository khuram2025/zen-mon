"""Build and verify a signed offline subset of a frozen Ubuntu archive."""
import concurrent.futures
import hashlib
import json
from pathlib import Path
import re
import time
import urllib.request

RELEASE = (1, 25, 72)
ROOT = Path(__file__).resolve().parents[1] / "updater"
PLAN = {"type": "run_hook", "script": "hooks/os-plan.py", "timeout": 120}
APPLY = {"type": "run_hook", "script": "hooks/os-apply.py", "timeout": 420}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def baseline():
    raw = (ROOT / "noble/policy.json").read_bytes()
    policy = json.loads(raw)
    catalog = (ROOT / "noble/catalog.json").read_bytes()
    if digest(catalog) != policy["catalog_sha256"] or (policy["suite"], policy["arch"]) != ("noble", "amd64"):
        raise ValueError("Invalid Ubuntu catalog")
    versions = json.loads(catalog)
    for name, row in policy["packages"].items():
        if (not re.fullmatch(r"pool/main/[a-z0-9]+/[a-z0-9.+-]+/[a-z0-9.+~_-]+\.deb", row["path"])
                or row["arch"] not in ("amd64", "all")
                or not 0 < row["size"] <= 32 << 20
                or versions[name][["security", "updates"].index(row["pocket"])] != row["version"]):
            raise ValueError("Unqualified Ubuntu archive entry " + name)
    return dict(suite="noble", arch="amd64", security_at=policy["security"]["date"],
                updates_at=policy["updates"]["date"], policy_sha256=digest(raw),
                catalog_sha256=policy["catalog_sha256"], packages=policy["packages"],
                reboot="operator", mode="offline-upgrades-only")


def fetch(row):
    for host in ("archive", "security", "archive"):
        url = "https://" + host + ".ubuntu.com/ubuntu/" + row["path"]
        try:
            with urllib.request.urlopen(url, timeout=25) as response:
                data = response.read(row["size"] + 1)
                if response.url == url and len(data) == row["size"] and digest(data) == row["sha256"]:
                    return data
        except OSError:
            pass
        time.sleep(1)
    raise RuntimeError("Could not verify the approved Ubuntu package " + row["path"])


def stage(build_dir):
    spec = baseline()
    (build_dir / "hooks/ubuntu").mkdir(parents=True)
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for name, data in zip(spec["packages"], pool.map(fetch, spec["packages"].values())):
            (build_dir / "hooks/ubuntu" / (name + ".deb")).write_bytes(data)
    for step in (PLAN, APPLY):
        (build_dir / step["script"]).write_bytes((ROOT / "unified_os.py").read_bytes())
    return spec


def verify_release(manifest, inventory):
    spec = baseline()
    steps = manifest["steps"]
    expected = {"hooks/ubuntu/" + name + ".deb": p["sha256"] for name, p in spec["packages"].items()}
    files = {k: v for k, v in inventory.items() if k.startswith("hooks/ubuntu/")}
    hook = digest((ROOT / "unified_os.py").read_bytes())
    if (manifest.get("os_baseline") != spec or files != expected
            or inventory.get("code/updater/noble/catalog.json") != spec["catalog_sha256"]
            or inventory.get("code/updater/noble/policy.json") != spec["policy_sha256"]
            or any(inventory.get(k) != hook for k in ("code/updater/unified_os.py", PLAN["script"], APPLY["script"]))
            or [s for s in steps if s.get("script") in (PLAN["script"], APPLY["script"])] != [PLAN, APPLY]
            or steps[2] != PLAN or steps[steps.index(APPLY)-1].get("script") != "hooks/node-apply.py"
            or steps[steps.index(APPLY)-2].get("script") != "code/scripts/ota-create-backup.py"):
        raise ValueError("Unexpected unified OS payload or transaction order")
