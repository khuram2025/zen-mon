#!/usr/bin/env python3
"""Signed first-step version gate, including appliances running older updaters."""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # keep the verified payload inventory unchanged
PAYLOAD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PAYLOAD))
from updater.version_policy import validate_transition


def _pip_version(pip):
    out = subprocess.run([str(pip), "--version"], capture_output=True, text=True, timeout=30).stdout
    try:
        return tuple(int(x) for x in out.split()[1].split(".")[:2])
    except (IndexError, ValueError):
        return None


def check_python_packages(installed):
    """Dry-run the offline package install before anything changes.

    Updates install Python packages only from what is installed and the
    signed package's wheels. An appliance whose venv cannot be satisfied that
    way is refused here, with pip's reason, instead of failing mid-update.
    """
    requirements = PAYLOAD.parent / "requirements.txt"
    pip = installed / "venv" / "bin" / "pip"
    if not requirements.is_file() or not pip.exists():
        return True
    version = _pip_version(pip)
    if version is None or version < (22, 2):
        print("Python package dry run skipped: pip without --dry-run")
        return True
    args = [str(pip), "install", "--dry-run", "--quiet", "--disable-pip-version-check",
            "--no-cache-dir", "--no-index", "--only-binary", ":all:"]
    wheels = PAYLOAD.parent / "wheels"
    if wheels.is_dir():
        args += ["--find-links", str(wheels)]
    result = subprocess.run([*args, "-r", str(requirements)], capture_output=True, text=True,
                            timeout=90, cwd=str(PAYLOAD.parent))
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-800:]
        print("Python packages cannot be installed from the signed package: "
              f"{detail}", file=sys.stderr)
        return False
    print("Python packages verified installable offline")
    return True


def check_database_window(manifest, restart=Path("/run/reboot-required")):
    """Do not start a database outage during an unfinished platform update."""
    if not manifest.get("clickhouse_upgrade"):
        return True
    from updater import platform_update
    if restart.exists():
        print("Reboot manually after platform maintenance before installing ClickHouse.", file=sys.stderr)
        return False
    if platform_update.RECEIPT.exists():
        receipt = json.loads(platform_update.RECEIPT.read_bytes())
        if receipt.get("state") in ("in_progress", "repair_required"):
            print("Resolve incomplete platform maintenance before installing ClickHouse.", file=sys.stderr)
            return False
    if not platform_update.in_window():
        print("Install ClickHouse manually in Updates or configure a maintenance window.", file=sys.stderr)
        return False
    return True


def main():
    installed = Path(os.environ.get("ZENPLUS_DIR", "/opt/zenplus"))
    manifest = json.loads((PAYLOAD.parent / "manifest.json").read_text())
    current = (installed / ".version").read_text().splitlines()[0].strip()
    validate_transition(manifest, current)
    if (PAYLOAD / ".version").read_text().splitlines()[0].strip() != manifest["version"]:
        raise ValueError("Signed manifest and payload version mismatch")
    if not check_database_window(manifest):
        return 1
    if not check_python_packages(installed):
        return 1
    if manifest["version"] == "1.25.81":
        from updater.preflight_group import run
        if not manifest.get("platform") or not run(PAYLOAD.parent):
            return 1
    # The API of this release refuses placeholder secrets. Refuse an appliance
    # that still has a placeholder datastore password (nothing changed yet, so
    # no rollback is needed) and replace a weak JWT secret before any service
    # is restarted. See updater/secret_floor.py.
    from updater.secret_floor import SecretFloorError, enforce
    try:
        print(enforce(installed))
    except SecretFloorError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    from updater.backup_transaction import begin_transaction
    begin_transaction(manifest['update_id'])
    print(f"Prerequisite verified: {current} -> {manifest['version']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
