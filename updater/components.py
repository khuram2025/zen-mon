"""Versions of the platform components an appliance actually runs.

Reported at check-in (``components``) so the fleet's spread of OS, kernel,
database, container and Python versions is visible before any OS or
component update is planned. Every reading is best effort and read only:
a value that cannot be taken is ``None`` (unknown), never a guess, and no
probe may delay or fail the check-in for long.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger("zenplus.updater")

ZENPLUS_DIR = Path("/opt/zenplus")
REQUIREMENTS = ZENPLUS_DIR / "server" / "requirements.txt"
CLICKHOUSE_CONTAINER = "zenplus-clickhouse"
CLICKHOUSE_PIN_STATE = Path("/var/lib/zenplus-updater/clickhouse-image.json")
CLICKHOUSE_UPGRADE_STATE = Path("/var/lib/zenplus-updater/clickhouse-upgrade.json")
REBOOT_REQUIRED = Path("/var/run/reboot-required")
PROBE_TIMEOUT = 5
MAX_LIST = 20

# Installed Debian packages worth tracking across the fleet. Patterns are
# dpkg-query globs; only rows whose name matches EXACT_PACKAGES are kept so a
# glob never reports an unrelated add-on package.
PACKAGE_PATTERNS = (
    "postgresql-[0-9]*", "redis-server", "nginx", "nginx-core",
    "docker-ce", "docker.io", "containerd", "containerd.io",
    "docker-compose-plugin", "docker-compose-v2", "openssl", "libssl3", "libssl3t64",
    "python3", "openssh-server", "systemd", "libc6", "nodejs", "nsolid", "libnode[0-9]*",
)
EXACT_PACKAGES = re.compile(
    r"^(postgresql-\d+|redis-server|nginx|nginx-core|docker-ce|docker\.io|containerd(\.io)?"
    r"|docker-compose-(plugin|v2)|openssl|libssl3(t64)?|python3|openssh-server|systemd|libc6"
    r"|nodejs|nsolid|libnode\d+|linux-image-.+)$"
)
_REQUIREMENT = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?==([^\s;#]+)\s*$")


def _run(args: list[str]) -> str | None:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=PROBE_TIMEOUT,
                                env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 and not result.stdout.strip():
        return None
    return result.stdout.strip()


def _safe(probe, *args):
    try:
        return probe(*args)
    except Exception as exc:  # a probe must never abort the check-in
        logger.debug("component probe %s failed: %s", getattr(probe, "__name__", probe), exc)
        return None


def os_info() -> dict:
    info = platform.freedesktop_os_release()
    return {"id": info.get("ID"), "version_id": info.get("VERSION_ID"),
            "codename": info.get("VERSION_CODENAME"), "pretty_name": info.get("PRETTY_NAME")}


def reboot_info() -> dict:
    required = REBOOT_REQUIRED.exists()
    packages: list[str] = []
    pkgs = REBOOT_REQUIRED.with_name("reboot-required.pkgs")
    if required and pkgs.is_file():
        packages = sorted(set(pkgs.read_text().split()))[:MAX_LIST]
    return {"required": required, "packages": packages}


def packages() -> dict | None:
    kernel_image = f"linux-image-{platform.release()}"
    out = _run(["dpkg-query", "-W", "-f=${Package}\t${Version}\t${db:Status-Status}\n",
                *PACKAGE_PATTERNS, kernel_image])
    if out is None:
        return None
    found = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[2] == "installed" and EXACT_PACKAGES.match(parts[0]):
            found[parts[0]] = parts[1]
    return found


def unattended_upgrades() -> bool | None:
    """Whether Ubuntu's own unattended-upgrades run is enabled (APT::Periodic)."""
    out = _run(["apt-config", "shell", "VALUE", "APT::Periodic::Unattended-Upgrade"])
    if out is None:
        return None
    match = re.search(r"VALUE='([^']*)'", out)
    if not match:
        return False  # not configured: apt's periodic job does not run it
    value = match.group(1).strip()
    return value not in ("", "0")


def postgresql_server() -> str | None:
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url:
        return None
    url = db_url.replace("+asyncpg", "", 1)

    async def query() -> str:
        import asyncpg
        conn = await asyncpg.connect(url, timeout=PROBE_TIMEOUT)
        try:
            return str(await conn.fetchval("SHOW server_version"))
        finally:
            await conn.close()

    import asyncio
    return asyncio.run(asyncio.wait_for(query(), PROBE_TIMEOUT * 2))


def clickhouse_server() -> str | None:
    import httpx
    response = httpx.get(
        "http://127.0.0.1:8123/",
        params={"query": "SELECT version()",
                "user": os.environ.get("CLICKHOUSE_USER", "default"),
                "password": os.environ.get("CLICKHOUSE_PASSWORD", "")},
        timeout=PROBE_TIMEOUT,
    )
    if response.status_code != 200:
        return None
    return response.text.strip() or None


def clickhouse_image() -> dict | None:
    out = _run(["docker", "inspect", "--format", "{{.Image}}|{{.Config.Image}}", CLICKHOUSE_CONTAINER])
    if not out or "|" not in out:
        return None
    image_id, configured = out.split("|", 1)
    digests = _run(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image_id])
    try:
        repo_digests = json.loads(digests) if digests else []
    except ValueError:
        repo_digests = []
    return {"image_id": image_id, "configured": configured,
            "repo_digests": list(repo_digests or [])[:5]}


def clickhouse_pin() -> dict | None:
    try:
        record = json.loads(CLICKHOUSE_PIN_STATE.read_text())
    except FileNotFoundError:
        return {"status": "never_checked"}
    return {key: record.get(key) for key in ("status", "image", "checked_at", "reason")}


def clickhouse_upgrade() -> dict | None:
    """Outcome of the last ClickHouse upgrade step (scripts/upgrade-clickhouse.py)."""
    try:
        record = json.loads(CLICKHOUSE_UPGRADE_STATE.read_text())
    except FileNotFoundError:
        return None
    return {key: record.get(key) for key in
            ("status", "target", "from_version", "version", "backup_kind", "backup", "snapshot_name",
             "updated_at", "reason", "warnings")}


def docker_engine() -> str | None:
    return _run(["docker", "version", "--format", "{{.Server.Version}}"]) or None


def python_runtime() -> dict:
    """The appliance venv (the updater runs from it) and drift from requirements.

    ``requirements_unsatisfied`` lists pinned requirements the venv does not
    meet. Updates install Python packages only from the wheels inside the
    signed package, so a drifted venv is a predictable update failure.
    """
    from importlib import metadata

    names = sorted({f"{(d.metadata['Name'] or '').lower()}=={d.version}"
                    for d in metadata.distributions() if d.metadata["Name"]})
    unsatisfied = None
    if REQUIREMENTS.is_file():
        unsatisfied = []
        for raw in REQUIREMENTS.read_text().splitlines():
            line = raw.split("#", 1)[0].strip()
            match = _REQUIREMENT.match(line)
            if not match:
                continue
            name, wanted = match.group(1), match.group(3)
            try:
                have = metadata.version(name)
            except metadata.PackageNotFoundError:
                have = None
            if have != wanted:
                unsatisfied.append(f"{name}=={wanted} ({have or 'missing'})")
    pip = None
    try:
        pip = metadata.version("pip")
    except metadata.PackageNotFoundError:
        pass
    return {
        "version": platform.python_version(),
        "venv": os.path.realpath(sys.prefix),
        "pip": pip,
        "distributions": len(names),
        "fingerprint": hashlib.sha256("\n".join(names).encode()).hexdigest()[:16],
        "requirements_unsatisfied": None if unsatisfied is None else unsatisfied[:MAX_LIST],
    }


def collect_components() -> dict:
    """Best-effort component report for the check-in payload."""
    return {
        "os": _safe(os_info),
        "kernel": platform.release(),
        "reboot": _safe(reboot_info),
        "packages": _safe(packages),
        "unattended_upgrades": _safe(unattended_upgrades),
        "postgresql": {"server_version": _safe(postgresql_server)},
        "clickhouse": {"server_version": _safe(clickhouse_server),
                       "image": _safe(clickhouse_image),
                       "pin": _safe(clickhouse_pin),
                       "upgrade": _safe(clickhouse_upgrade)},
        "docker": {"server_version": _safe(docker_engine)},
        "python": _safe(python_runtime),
    }
