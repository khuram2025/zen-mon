#!/usr/bin/python3 -I
"""Execute only the enrollment, base, snapshot and action approved by the signed OTA."""
import configparser
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = Path("/opt/zenplus")


def main():
    policy = json.loads((HERE / "policy.json").read_bytes())
    config = configparser.ConfigParser(interpolation=None)
    config.read(ROOT / "updater/config/agent.conf")
    if (config["appliance"]["id"] != policy["enrollment"]
            or (ROOT / ".version").read_text().splitlines()[0] != policy["base"]):
        raise ValueError("Snapshot OTA does not match this enrollment and firmware")
    reporter = ROOT / "updater/os_patch_check.py"
    updated = (HERE / "reporter.py").read_bytes()
    if (reporter.is_symlink() or reporter.parent.is_symlink() or
            hashlib.sha256(reporter.read_bytes()).hexdigest() not in
            (policy["reporter_sha256"], hashlib.sha256(updated).hexdigest())):
        raise ValueError("Unqualified OS reporter revision")
    args = ["/usr/bin/python3", "-I", str(HERE / "ubuntu-snapshot.py"), policy["action"], policy["snapshot"]]
    if policy["action"] == "apply":
        args.extend(["--plan-sha256", policy["plan_sha256"]])
    subprocess.run(args, check=True)
    # Preserve the new snapshot assessment on subsequent normal check-ins.
    with tempfile.NamedTemporaryFile(dir=reporter.parent, delete=False) as f:
        f.write(updated)
        f.flush()
        os.fchmod(f.fileno(), 0o644)
        os.fsync(f.fileno())
    os.replace(f.name, reporter)


if __name__ == "__main__":
    main()
