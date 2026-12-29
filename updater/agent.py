"""ZenPlus Update Agent — main daemon logic.

Lifecycle:
1. Load config, acquire lock
2. Collect inventory, check in with server
3. If update available: download, verify, extract, apply, report
4. Release lock
"""

import json
import logging
import logging.handlers
import os
import re
import shutil
import sys
import tempfile
from base64 import b64decode, b64encode
from datetime import datetime, timezone
from pathlib import Path

import httpx

from . import __version__
from .version_policy import VersionPolicyError, validate_transition, validate_manifest_transition
from .config import AgentConfig, load_config, save_config, save_subscription
from .crypto import (
    SecurityError,
    sha256_file,
    verify_checksums,
    verify_manifest,
    verify_signature,
    load_public_key,
)
from .downloader import DownloadError, download_package
from .package_trust import verify_and_extract
from .trust import require_root_owned
from .health import HealthCheckError, check_http
from . import history
from .inventory import collect_inventory, get_current_version
from . import checkin_status
from .lockfile import LockError, UpdateLock
from .os_patch_check import collect_os_patch_check

logger = logging.getLogger("zenplus.updater")

ZENPLUS_DIR = Path("/opt/zenplus")
# Scratch space for downloaded and unpacked packages. It must be a directory
# only root can write to: /tmp is writable by every local account, so an
# attacker-owned /tmp/zenplus-updates could swap files between verification and
# installation. Readable by others on purpose (database migrations run as the
# postgres user from here).
TEMP_DIR = Path("/var/lib/zenplus-updater/work")


def _prepare_work_dir(work_dir: Path | None = None, **owner_checks) -> Path:
    """Create the scratch directory if needed and refuse to use an unsafe one."""
    work = Path(work_dir) if work_dir is not None else TEMP_DIR
    work.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    work.mkdir(mode=0o755, exist_ok=True)
    require_root_owned(work, what="updater work directory", **owner_checks)
    return work


def setup_logging(cfg: AgentConfig) -> None:
    """Configure rotating file + console logging."""
    log_path = Path(cfg.logging.log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger("zenplus.updater")
    root.setLevel(getattr(logging, cfg.logging.log_level.upper(), logging.INFO))

    # Rotating file handler
    fh = logging.handlers.RotatingFileHandler(
        log_path,
        maxBytes=cfg.logging.max_log_size_mb * 1024 * 1024,
        backupCount=cfg.logging.log_rotate_count,
    )
    fh.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    )
    root.addHandler(fh)

    # Console handler
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    root.addHandler(ch)


def _api_headers(cfg: AgentConfig) -> dict:
    """Build API request headers.

    Auth headers are only included when credentials exist. The registration
    endpoint runs *before* an api_key is issued, and httpx rejects an
    "Authorization: Bearer " header (empty value) as malformed before the
    request is even sent.
    """
    headers = {
        "User-Agent": f"zenplus-updater/{__version__}",
        "Content-Type": "application/json",
    }
    if cfg.appliance.api_key:
        headers["Authorization"] = f"Bearer {cfg.appliance.api_key}"
    if cfg.appliance.id:
        headers["X-Appliance-ID"] = cfg.appliance.id
    return headers


def _api_client(cfg: AgentConfig) -> httpx.Client:
    """Create an HTTP client for the update server."""
    return httpx.Client(
        base_url=cfg.server.url,
        headers=_api_headers(cfg),
        timeout=httpx.Timeout(30, connect=10),
        verify=cfg.security.verify_tls,
        follow_redirects=True,
    )


def register(cfg: AgentConfig, registration_token: str = "") -> AgentConfig:
    """Register this appliance with the central server.

    Called once during initial setup. Saves appliance_id and api_key.

    Args:
        cfg: Agent configuration.
        registration_token: License key from the Zentryc subscription page.
    """
    if not registration_token:
        raise ValueError("registration_token (license key) is required")

    inventory = collect_inventory()

    with _api_client(cfg) as client:
        resp = client.post(
            "/api/v1/appliances/register",
            json={
                "hostname": inventory["hostname"],
                "arch": inventory["arch"],
                "os_version": inventory["os_version"],
                "current_version": inventory["current_version"],
                "registration_token": registration_token,
            },
        )
        resp.raise_for_status()
        data = resp.json()

    cfg.appliance.id = data["appliance_id"]
    cfg.appliance.api_key = data["api_key"]
    save_config(cfg)

    # Persist subscription data from registration response
    if data.get("subscription"):
        save_subscription(data["subscription"])
        logger.info(
            "Subscription: %s (plan=%s, slots=%s/%s)",
            data["subscription"].get("name", ""),
            data["subscription"].get("plan", ""),
            data["subscription"].get("used_slots", "?"),
            data["subscription"].get("max_appliances", "?"),
        )

    logger.info("Registered appliance: id=%s", cfg.appliance.id)
    return cfg


def report_os_patches(cfg: AgentConfig) -> dict:
    """Submit only the assessment. An update offer in the response is ignored."""
    if not cfg.appliance.id or not cfg.appliance.api_key:
        raise ValueError("Appliance is not registered")
    assessment = collect_os_patch_check()
    with _api_client(cfg) as client:
        response = client.post("/api/v1/appliances/checkin", json={
            "current_version": get_current_version(),
            "os_patch_check": assessment,
        })
        response.raise_for_status()
    return assessment


def checkin(cfg: AgentConfig) -> dict | None:
    """Check in with the server and get update instructions.

    Returns release info dict if an update is available, None otherwise.
    """
    inventory = collect_inventory()
    inventory["os_patch_check"] = collect_os_patch_check()

    try:
        with _api_client(cfg) as client:
            resp = client.post("/api/v1/appliances/checkin", json=inventory)
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPStatusError as e:
        logger.error("Check-in failed: %s", e)
        checkin_status.write("failed", f"Zentryc answered HTTP {e.response.status_code}")
        return None
    except httpx.HTTPError as e:
        logger.error("Check-in failed: %s", e)
        checkin_status.write("failed", "Could not reach the update server")
        return None
    checkin_status.write("ok")

    # Persist subscription data from check-in response, with the node count
    # it answers: the API splits the shared node pool into this appliance's
    # usage and the other appliances' with it (license capacity).
    # A count of 0 is also what a failed count query reports, so it is not
    # recorded (the API then treats the whole pool as this appliance's).
    if data.get("subscription"):
        sub = data["subscription"]
        reported = int(inventory.get("node_count") or 0)
        save_subscription({**sub, "reported_node_count": reported} if reported > 0 else sub)
        if not sub.get("is_active") or sub.get("is_expired"):
            logger.warning(
                "Subscription issue: active=%s, expired=%s, expires_at=%s",
                sub.get("is_active"), sub.get("is_expired"),
                sub.get("expires_at", ""),
            )

    if data.get("next_action") == "update" and data.get("release"):
        release = data["release"]
        logger.info(
            "Update available: %s → %s (severity: %s)",
            get_current_version(),
            release["version"],
            release.get("severity", "normal"),
        )
        return release

    logger.info("No updates available")
    return None


def query_subscription(cfg: AgentConfig) -> dict | None:
    """Query subscription info from the OTA server on demand.

    Returns subscription dict or None on failure.
    """
    try:
        with _api_client(cfg) as client:
            resp = client.get("/api/v1/appliances/subscription")
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as e:
        logger.error("Subscription query failed: %s", e)
        return None

    sub = data.get("subscription")
    if sub:
        save_subscription(sub)
    return sub


def check_for_update(cfg: AgentConfig) -> dict | None:
    """Explicitly check for updates without full check-in."""
    try:
        with _api_client(cfg) as client:
            resp = client.get(
                "/api/v1/updates/check",
                params={
                    "current_version": get_current_version(),
                    "arch": collect_inventory()["arch"],
                },
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as e:
        logger.error("Update check failed: %s", e)
        return None

    if data.get("available") and data.get("release"):
        return data["release"]
    return None


def report_status(
    cfg: AgentConfig,
    release_id: str,
    status: str,
    from_version: str,
    to_version: str,
    error_message: str = "",
    log_data: str = "",
    changelog: str = "",
    severity: str = "normal",
) -> None:
    """Report update status to both the local history file and the server.

    The local history file powers the dashboard Updates tab. We write it
    first (best effort) so the UI still shows state even if the server
    report fails.
    """
    # 1. Local history — drives the Updates tab banners and history list
    try:
        history.add_record(
            version=to_version,
            from_version=from_version,
            status=status,
            error=error_message,
            changelog=changelog,
            severity=severity,
        )
    except Exception as e:
        logger.warning("Could not persist local history: %s", e)

    # 2. Remote OTA server
    try:
        with _api_client(cfg) as client:
            resp = client.post(
                "/api/v1/updates/report",
                json={
                    "release_id": release_id,
                    "status": status,
                    "from_version": from_version,
                    "to_version": to_version,
                    "error_message": error_message,
                    "log_data": log_data,
                },
            )
            resp.raise_for_status()
    except httpx.HTTPError as e:
        logger.error("Failed to report status: %s", e)


def download_and_extract(
    cfg: AgentConfig, release: dict
) -> tuple[str, dict]:
    """Download, verify, and extract an update package.

    The package is authenticated (signature and signed file inventory) before
    any of it is written to disk; see updater/package_trust.py.

    Returns (extract_dir, manifest_dict).
    """
    version = release["version"]
    package_url = release["package_url"]
    package_sha256 = release["package_sha256"]
    manifest_sig_b64 = release.get("manifest_sig", "")

    work_dir = _prepare_work_dir()
    package_path = str(work_dir / f"update-{version}.zup")
    extract_dir = str(work_dir / f"update-{version}")

    # Download
    logger.info("Downloading update package v%s ...", version)
    download_package(
        url=package_url,
        dest_path=package_path,
        expected_sha256=package_sha256,
        headers=_api_headers(cfg),
        timeout=cfg.server.download_timeout_seconds,
        verify_tls=cfg.security.verify_tls,
    )

    # Verify, then extract
    logger.info("Verifying and extracting package ...")
    if os.path.islink(extract_dir):
        os.unlink(extract_dir)
    elif os.path.exists(extract_dir):
        shutil.rmtree(extract_dir)

    manifest = verify_and_extract(
        package_path,
        extract_dir,
        public_key_paths=cfg.security.public_key_paths,
        max_age_days=cfg.security.max_manifest_age_days,
        revoked_fingerprints=cfg.security.revoked_key_fingerprints,
        allow_legacy=cfg.security.allow_legacy_packages,
        fallback_signature=b64decode(manifest_sig_b64) if manifest_sig_b64 else b"",
        expected_version=version,
    )

    # Secondary check: checksums.sha256 is written after signing, so it is not
    # authoritative (the signed inventory is), but a mismatch means a bad build.
    checksums_path = os.path.join(extract_dir, "checksums.sha256")
    if os.path.exists(checksums_path):
        failures = verify_checksums(checksums_path, extract_dir)
        if failures:
            shutil.rmtree(extract_dir, ignore_errors=True)
            raise SecurityError(
                f"Checksum verification failed: {', '.join(failures)}"
            )
        logger.info("All file checksums verified")

    return extract_dir, manifest


def _version_key(v: str) -> tuple:
    """Sortable key for a semantic version, tolerant of junk.

    A fresh install used to stamp a git SHA here, and old appliances may still
    carry one, so anything unparseable sorts lowest rather than raising.
    """
    chunks = str(v or "").strip().split(".")
    # Anything that is not purely numeric sorts lowest, so it reads as "older
    # than every release" and the appliance updates. Extracting digits instead
    # would turn the git SHA a pre-1.11 install stamped here (e.g. "1148ffa")
    # into version 1148 — newer than anything we will ever publish, and the
    # appliance would never update again.
    if not chunks or not all(c.isdigit() for c in chunks if c != ""):
        return (0, 0, 0)
    parts = [int(c) for c in chunks if c != ""]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def _is_newer(candidate: str, current: str) -> bool:
    return _version_key(candidate) > _version_key(current)


def check_min_version(release: dict, current: str) -> str:
    """Return an error string when this release may not be applied yet.

    Releases can declare `min_version` — the version an appliance must already
    be on before this one is safe to apply, because something in between does
    work that this package no longer carries. Nothing enforced it, so an
    appliance could jump over a release that was a required stepping stone and
    silently skip its one-off work. Refusing here is what makes such a release
    a real gate rather than a note in the changelog.
    """
    min_v = (release.get("min_version") or "").strip()
    if not min_v:
        return ""
    if _version_key(current) >= _version_key(min_v):
        return ""
    return (
        f"release {release.get('version')} requires the appliance to be on "
        f"{min_v} or later (currently {current}); apply the intermediate "
        f"release first"
    )


def run_update(cfg: AgentConfig, release: dict) -> bool:
    """Execute the full update lifecycle.

    Returns True on success, False on failure (with rollback).
    """
    from .executor import execute_manifest, rollback_manifest, ExecutionError

    version = release["version"]
    release_id = release.get("id", release.get("update_id", ""))
    from_version = get_current_version()
    changelog = release.get("changelog", "")
    severity = release.get("severity", "normal")

    logger.info("=" * 60)
    logger.info("Starting update: %s → %s", from_version, version)
    logger.info("=" * 60)

    if Path("/etc/zenplus-ha/profile.json").exists() or os.environ.get("ZENPLUS_HA_NODE"):
        logger.error("The standalone updater cannot service commissioned HA members")
        return False

    # Enforce prerequisites for every caller, including direct/API execution.
    try:
        validate_transition(release, from_version)
    except VersionPolicyError as exc:
        report_status(cfg, release_id, "failed", from_version, version,
                      error_message=str(exc), changelog=changelog, severity=severity)
        return False

    # Report: downloading
    report_status(
        cfg, release_id, "downloading", from_version, version,
        changelog=changelog, severity=severity,
    )

    try:
        extract_dir, manifest = download_and_extract(cfg, release)
        payload_version = (Path(extract_dir) / "code" / ".version").read_text().splitlines()[0].strip()
        validate_manifest_transition(manifest, release, from_version, payload_version)
    except (DownloadError, SecurityError, VersionPolicyError, OSError, ValueError, IndexError) as e:
        logger.error("Download/verification failed: %s", e)
        report_status(
            cfg, release_id, "failed", from_version, version,
            error_message=str(e), changelog=changelog, severity=severity,
        )
        return False

    # Report: applying
    report_status(
        cfg, release_id, "applying", from_version, version,
        changelog=changelog, severity=severity,
    )

    try:
        execute_manifest(manifest, extract_dir, cfg)
    except ExecutionError as e:
        logger.error("Update failed: %s", e)
        report_status(
            cfg, release_id, "failed", from_version, version,
            error_message=str(e), changelog=changelog, severity=severity,
        )
        return False

    # Schema gate. Every migrate-*.sql on disk has just been refreshed by
    # apply_code; converge both databases with it and refuse to stamp the new
    # version unless the result is clean. A passing HTTP health check is not
    # evidence that the schema matches the code — an appliance once ran a whole
    # release with its ClickHouse SNMP tables missing and reported healthy.
    try:
        from .schema_gate import sync_and_verify
        schema_status = sync_and_verify()
    except Exception as e:
        logger.exception("Schema gate raised: %s", e)
        schema_status = {"ok": False, "problems": [f"schema gate error: {e}"]}

    if not schema_status.get("ok"):
        problems = schema_status.get("problems", [])
        detail = "; ".join(problems[:10]) or "unknown schema drift"
        logger.error(
            "Schema does not match the installed code after update — rolling back. %s",
            detail,
        )
        rollback_errors = rollback_manifest(manifest, extract_dir, cfg)
        if rollback_errors:
            detail += "; rollback incomplete: " + "; ".join(rollback_errors)
        report_status(
            cfg, release_id, "failed", from_version, version,
            error_message=f"Schema verification failed: {detail}",
            changelog=changelog, severity=severity,
        )
        return False

    # Update version file — only now, with code and schema proven consistent.
    version_file = ZENPLUS_DIR / ".version"
    version_file.write_text(
        f"{version}\n{datetime.now(timezone.utc).isoformat()}\n"
    )

    # Report: success
    report_status(
        cfg, release_id, "success", from_version, version,
        changelog=changelog, severity=severity,
    )
    logger.info("Update completed successfully: %s → %s", from_version, version)

    # Cleanup
    try:
        shutil.rmtree(str(TEMP_DIR / f"update-{version}"), ignore_errors=True)
        Path(str(TEMP_DIR / f"update-{version}.zup")).unlink(missing_ok=True)
    except OSError:
        pass

    return True


def main(config_path: str | None = None, check_only: bool = False,
         install_plan: str | None = None, remaining_path: list | None = None) -> int:
    """Main agent entry point.

    Args:
        config_path: Override path to agent.conf
        check_only: If True, only check for updates, don't apply

    Returns:
        0 on success/no-update, 1 on failure
    """
    try:
        cfg = load_config(config_path)
    except SecurityError as exc:
        # Trust files that the app account could modify: do not update at all.
        print(f"zenplus-updater: refusing to run, unsafe trust configuration: {exc}",
              file=sys.stderr)
        return 1
    setup_logging(cfg)

    logger.info("ZenPlus Update Agent v%s starting", __version__)

    if not cfg.appliance.id or not cfg.appliance.api_key:
        logger.error(
            "Appliance not registered. Run 'zenplus-updater --register' first."
        )
        return 1

    lock = UpdateLock()
    try:
        lock.acquire()
    except LockError as e:
        logger.warning("Cannot acquire lock: %s", e)
        return 1

    try:
        from .plan import (automatic_install_allowed, get_plan, release_identity,
                           selected_path, validate_remaining, write_manual_status)
        manual_target = ''
        if install_plan or remaining_path is not None:
            if check_only:
                raise ValueError('Checking and installing are separate operations')
            if install_plan:
                match = re.fullmatch(r'([0-9a-f]{64})-([0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6})', install_plan)
                if not match:
                    raise ValueError('Invalid install selection')
                manual_target = match[2]
                write_manual_status('checking', manual_target, 'Rechecking the selected upgrade path')
                plan = get_plan(cfg)
                if plan['plan_id'] != match[1]:
                    raise ValueError('Available upgrade path changed; check again before installing')
                remaining_path = selected_path(plan, match[2])
            validate_remaining(remaining_path, get_current_version())
            manual_target = remaining_path[-1]['version']
            write_manual_status('checking', manual_target, 'Rechecking the next approved release')
            # Revalidate the immediate offer even after a bridge reload. Never
            # replace an approved package with a later release or another hash.
            release = check_for_update(cfg)
            if not release or release_identity(release) != remaining_path[0]:
                raise ValueError('Approved release is no longer offered; check again before installing')
            if not run_update(cfg, release):
                write_manual_status('failed', manual_target, 'Installation stopped because a step failed. Review update history before retrying.')
                return 1
            if get_current_version() != remaining_path[0]['version']:
                raise ValueError('Installed version does not match the approved step')
            if len(remaining_path) > 1:
                lock.release()
                args = [sys.executable, '-B', '-m', 'updater', '--continue-plan',
                        json.dumps(remaining_path[1:], separators=(',', ':'))]
                if config_path:
                    args.extend(['--config', str(Path(config_path).resolve())])
                os.execv(sys.executable, args)
            write_manual_status('success', manual_target, 'The selected upgrade path completed successfully')
            return 0

        # Check in and look for updates
        refreshing = check_only and os.environ.get("ZENPLUS_REFRESH_ONLY") == "1"
        previous = checkin_status.read() if refreshing else None
        release = checkin(cfg)
        if refreshing:
            # A network error and a successful no-offer response both return
            # None. Let systemd retry only an unsuccessful inventory refresh.
            record = checkin_status.read()
            return 0 if record and record != previous and record["state"] == "ok" else 1

        if not release:
            return 0

        if check_only or not automatic_install_allowed(load_config(config_path).update):
            print(
                f"Update available: {get_current_version()} → {release['version']}"
            )
            print(f"  Changelog: {release.get('changelog', 'N/A')}")
            print(f"  Severity: {release.get('severity', 'normal')}")
            return 0

        # Apply updates one release at a time, re-checking after each so an
        # appliance that is several versions behind walks forward instead of
        # taking a single leap. The server decides what to offer next; this
        # loop is what lets it hand back an intermediate release and have the
        # appliance keep going rather than stopping one step short.
        applied = []
        while True:
            current = get_current_version()

            gate = check_min_version(release, current)
            if gate:
                logger.error("Refusing update: %s", gate)
                print(f"Update blocked: {gate}")
                return 1

            if not run_update(cfg, release):
                return 1
            applied.append(release["version"])

            after = get_current_version()
            if not _is_newer(after, current):
                # The version marker did not move — stop rather than loop.
                logger.warning("Version did not advance past %s; stopping", current)
                break

            release = check_for_update(cfg)
            if not release:
                break
            if not _is_newer(release["version"], after):
                break
            logger.info("Continuing with fresh updater code: %s → %s", after, release["version"])
            # Each bridge may replace this process's imported handlers. Reload
            # the installed updater before the next hop; never reuse old code.
            lock.release()
            args = [sys.executable, "-m", "updater"]
            if config_path:
                args.extend(["--config", str(Path(config_path).resolve())])
            os.execv(sys.executable, args)

        if len(applied) > 1:
            print(f"Applied {len(applied)} releases in order: {' → '.join(applied)}")
        return 0

    except Exception as e:
        if install_plan or remaining_path is not None:
            try:
                from .plan import write_manual_status
                write_manual_status('failed', manual_target, 'Installation stopped. Check the upgrade path again and review the updater log before retrying.')
            except OSError:
                logger.warning('Could not save the manual installation result')
        logger.exception("Unexpected error: %s", e)
        return 1
    finally:
        lock.release()


def cli() -> None:
    """CLI entry point with argument parsing."""
    import argparse

    parser = argparse.ArgumentParser(
        description="ZenPlus OTA Update Agent",
        prog="zenplus-updater",
    )
    parser.add_argument(
        "--config", "-c",
        help="Path to agent.conf",
        default=None,
    )
    parser.add_argument(
        "--register",
        metavar="LICENSE_KEY",
        help="Register this appliance with the central server using the given license key",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check for updates without applying",
    )
    parser.add_argument("--report-os-patches", action="store_true",
                        help="Report the OS patch assessment without applying updates")
    parser.add_argument('--plan', action='store_true', help='Print a read-only upgrade-path preview as JSON')
    parser.add_argument('--install-plan', help='Install an explicitly approved plan ID and target version')
    parser.add_argument('--install-latest', action='store_true', help='Explicitly install the currently eligible required upgrade path')
    parser.add_argument('--continue-plan', help=argparse.SUPPRESS)
    parser.add_argument(
        "--version",
        action="version",
        version=f"zenplus-updater {__version__}",
    )

    args = parser.parse_args()

    if sum(bool(x) for x in (args.check, args.report_os_patches, args.plan, args.install_plan, args.continue_plan, args.install_latest, args.register)) > 1:
        parser.error('Choose one updater operation at a time')
    if args.report_os_patches:
        try:
            print(json.dumps(report_os_patches(load_config(args.config))))
        except (OSError, ValueError, SecurityError, httpx.HTTPError):
            print("OS patch report could not be submitted. Check registration and connectivity.", file=sys.stderr)
            sys.exit(1)
        return
    if args.plan:
        try:
            from .plan import get_plan
            cfg = load_config(args.config)
            if not cfg.appliance.id or not cfg.appliance.api_key:
                raise ValueError('Appliance is not registered')
            print(json.dumps(get_plan(cfg)))
        except Exception:
            print('Could not check the update catalog. Verify registration and update-server connectivity.', file=sys.stderr)
            sys.exit(1)
        return

    if args.register:
        try:
            cfg = load_config(args.config)
        except SecurityError as exc:
            print(f"Registration refused, unsafe trust configuration: {exc}", file=sys.stderr)
            sys.exit(1)
        setup_logging(cfg)
        try:
            register(cfg, registration_token=args.register)
            print(f"Registered successfully. Appliance ID: {cfg.appliance.id}")
        except Exception as e:
            print(f"Registration failed: {e}", file=sys.stderr)
            sys.exit(1)
        return

    if args.install_latest:
        try:
            from .plan import get_plan
            plan = get_plan(load_config(args.config))
            if not plan['steps']:
                print('No eligible updates available')
                return
            args.install_plan = plan['plan_id'] + '-' + plan['steps'][-1]['version']
        except Exception:
            print('Could not prepare the eligible upgrade path; no installation started.', file=sys.stderr)
            sys.exit(1)
    remaining = None
    if args.continue_plan:
        try:
            if len(args.continue_plan) > 24000:
                raise ValueError('Path too large')
            remaining = json.loads(args.continue_plan)
        except ValueError:
            parser.error('Invalid approved path')
    sys.exit(main(config_path=args.config, check_only=args.check,
                  install_plan=args.install_plan, remaining_path=remaining))
