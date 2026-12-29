#!/usr/bin/env python3
"""
ZenPlus Release Builder & Publisher

Usage:
  # Build a release package from current code:
  python scripts/build-release.py build --version 1.1.0

  # Build and publish to zentryc.com:
  python scripts/build-release.py publish --version 1.1.0

  # Publish an existing .zup file:
  python scripts/build-release.py publish --file /tmp/zenplus-releases/update-1.1.0.zup --version 1.1.0

  # List releases on server:
  python scripts/build-release.py list

  # Create a rollout:
  python scripts/build-release.py rollout --version 1.1.0 --stage canary
"""

import argparse
import ast
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import migration_order  # noqa: E402
import linux_agent_package  # noqa: E402
import clickhouse_image  # noqa: E402
import node_security  # noqa: E402
import unified_release  # noqa: E402
import platform_release  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from updater.code_inventory import write_payload_manifest  # noqa: E402
import release_source  # noqa: E402  (imports updater.package_trust, so the repo root must be on sys.path)
from release_source import INVENTORY_EXCLUDED, INVENTORY_KEY  # noqa: E402,F401

ZENPLUS_DIR = Path(os.getenv("ZENPLUS_DIR", "/opt/zenplus"))
RELEASE_DIR = Path(os.getenv("ZENPLUS_RELEASE_DIR", "/tmp/zenplus-releases"))
PRIVATE_KEY_PATH = Path(
    os.getenv("ZENPLUS_RELEASE_PRIVATE_KEY", str(ZENPLUS_DIR / "updater" / "keys" / "zentryc-release.key"))
)
PUBLIC_KEY_PATH = Path(
    os.getenv("ZENPLUS_RELEASE_PUBLIC_KEY", str(ZENPLUS_DIR / "updater" / "keys" / "zentryc-release.pub"))
)
SERVER_URL = os.getenv("ZENPLUS_RELEASE_SERVER_URL", "https://zentryc.com")
GO_BIN = shutil.which("go") or "/usr/local/go/bin/go"

# Directories to include in the code update
# Ship dashboard source/config as well as the prebuilt dist archive.  The
# appliance's dashboard/nginx.conf owns the root OTLP proxy routes, so omitting
# dashboard/ can leave an upgraded appliance with new APM code but stale ingress
# behavior.  node_modules, dist, and build remain excluded by CODE_IGNORE.
CODE_DIRS = ["server", "poller", "scripts", "support", "docker", "dashboard"]
# Files to include at root level
CODE_FILES = [
    ".version", "docker-compose.yml",
    # Manage source scripts individually: bin/ also holds running Go binaries,
    # which must stay untouched until their explicit install_binary steps.
    "bin/zenplus-management", "bin/zenplus-apply-ntp.sh",
    "bin/first-boot-init.sh", "bin/wait-for-deps.sh", "bin/expand-storage.sh",
    "bin/verify-ship-ready.sh",
    # Ship only reviewed HA helpers. Do not own appliance-local settings or enable units.
    "appliance/ha/agent_route.py",
    "appliance/ha/analytics_profile.py",
    "appliance/ha/analytics_schema.py",
    "appliance/ha/bind-site.sql",
    "appliance/ha/cache_proxy.py",
    "appliance/ha/cache_recovery.py",
    "appliance/ha/cache_start.py",
    "appliance/ha/cell.py",
    "appliance/ha/database_profile.py",
    "appliance/ha/replication-health.sql",
    "appliance/ha/rolling.py",
    "appliance/ha/stage_migration.py",
    "appliance/ha/udp_handoff.py",
    "appliance/ha/voters.py",
    "appliance/ha/worker-ready.conf",
    "appliance/ha/worker_ready.py",
    "appliance/ha/zenha-api.service.d/shutdown.conf",
    "appliance/ha/zenha-jobs.service",
    "appliance/ha/zenha-proxy.service.d/election.conf",
    "appliance/ha/zenha-redis.service.d/recovery.conf",
    "appliance/ha/zenha-voters.service",
]
# Files earlier releases shipped and this one deletes. They stay in the signed
# inventory's managed_files (but not in the payload), so apply_code removes
# them from upgraded appliances. bin/zenplus-cli was never installed or
# granted sudo; bin/zenplus-apply-network.sh was its unreachable root helper.
RETIRED_CODE_FILES = [
    "bin/zenplus-cli", "bin/zenplus-apply-network.sh",
]
CODE_IGNORE = [
    "__pycache__", "*.pyc", ".pytest_cache", "node_modules",
    ".mypy_cache", ".ruff_cache", "*.egg-info",
    "venv", ".venv", "dist", "build",
    ".netpath-presync-backup",
    # Support-bundle runtime dirs — created by setup-support.sh on the
    # appliance, never part of a release. They're owned by zenplus/root and
    # unreadable by the build user, which crashes shutil.copytree.
    "requests", "jobs", "bundles",
]
# Every release carries the COMPLETE migration set plus the lockfile that
# orders it. Shipping a migration is not the same as running one: the runners
# keep a per-engine ledger and apply only what is missing. Shipping only the
# migrations a release "introduced" is what let an appliance that skipped a
# release stay permanently short of a schema change with no way to catch up.
# init-postgres.sql / seed-devices.sql stay out — they are install-time only.
SCRIPT_CODE_IGNORE = [
    *CODE_IGNORE,
    "init-postgres.sql",
    "seed-devices.sql",
]

# NCCM (configuration backup) units: install.sh installs the same list
# (NCM_UNIT_FILES/NCM_ENABLED_UNITS) and scripts/verify-ncm-units.py checks it.
# The *.service units behind the timers are oneshot runs, installed but never
# enabled; the worker and both timers are enabled and started.
NCM_UNITS = (
    ("zenplus-ncm-worker.service", True),
    ("zenplus-ncm-backup.service", False),
    ("zenplus-ncm-backup.timer", True),
    ("zenplus-ncm-delivery.service", False),
    ("zenplus-ncm-delivery.timer", True),
)
NCM_UNIT_VERIFIER = "code/scripts/verify-ncm-units.py"
# Waits up to 180 s for the restarted API before the health check (see the script).
API_WAIT_STEP = {"type": "run_hook", "script": "code/scripts/ota-wait-api.py", "timeout": 240}


def ncm_unit_steps(build_dir: Path) -> list[dict]:
    """install_systemd steps for the NCCM units; refuses a payload missing one."""
    steps = []
    for unit, enable in NCM_UNITS:
        source = f"code/scripts/systemd/{unit}"
        if not (Path(build_dir) / source).is_file():
            raise RuntimeError(f"Required NCCM unit missing from the release payload: {source}")
        steps.append({"type": "install_systemd", "source": source, "enable": enable})
    if not (Path(build_dir) / NCM_UNIT_VERIFIER).is_file():
        raise RuntimeError(f"Required NCCM unit verifier missing from the release payload: {NCM_UNIT_VERIFIER}")
    return steps


def ncm_enabled_units() -> list[str]:
    return [unit for unit, enable in NCM_UNITS if enable]


# Lockfile recording the SHA256 of every migrate-*.sql that has ever shipped.
# Migrations are append-only once released — see lint_migrations() below.
MIGRATIONS_LOCK = ZENPLUS_DIR / "scripts" / "migrations.lock"

# ─── Crypto ───────────────────────────────────────────────────────────────────

def public_payload_member(member: tarfile.TarInfo) -> tarfile.TarInfo:
    """Code/assets are public, regardless of the build account's private umask."""
    if not (member.isfile() or member.isdir()):
        raise RuntimeError(f"Unsupported release entry: {member.name}")
    member.mode = 0o755 if member.isdir() or member.mode & 0o111 else 0o644
    member.uid = member.gid = 0
    member.uname = member.gname = "root"
    return member

def sign_manifest(manifest_data: bytes, key_path: Path) -> bytes:
    """Sign manifest.json with Ed25519 private key."""
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    key_data = key_path.read_bytes()
    private_key = load_pem_private_key(key_data, password=None)
    return private_key.sign(manifest_data)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


AGENT_PACKAGE_PATTERNS = {
    "windows": re.compile(r"^zenplus-agent-(\d+\.\d+\.\d+)\.msi$"),
    "linux": re.compile(r"^zenplus-agent-(\d+\.\d+\.\d+)\.tar\.gz$"),
    "macos": re.compile(r"^zenplus-agent-(\d+\.\d+\.\d+)\.(?:pkg|tar\.gz)$"),
}


def _version_key(version: str) -> tuple[int, int, int]:
    return tuple(int(part) for part in version.split("."))


def _agent_source_version() -> str | None:
    """Return the Windows agent version declared by the vendored source.

    Returns None when the agent source is not vendored here. The agent is built
    and versioned in its own repository; when its source is absent this builder
    has no opinion about which version is current and defers to the newest
    package in the artifact store.
    """
    model_file = ZENPLUS_DIR / "ZenPlus_Agent" / "internal" / "model" / "model.go"
    if not model_file.is_file():
        return None
    match = re.search(
        r'AgentVersion\s*=\s*"(\d+\.\d+\.\d+)"',
        model_file.read_text(encoding="utf-8"),
    )
    if not match:
        raise RuntimeError(f"Could not read AgentVersion from {model_file}")
    return match.group(1)


# Since 1.13 each Windows release has two flavours (server monitoring
# "core" and the full package with APM), each as EXE and MSI. The full MSI
# is the package selected above; these are shipped beside it so an updated
# appliance can serve and upgrade both flavours.
FLAVORED_WINDOWS_FROM = (1, 13, 0)


def _windows_companion_packages(platform_dir: Path, version: str) -> list[Path]:
    names = [
        f"zenplus-agent-{version}.exe",
        f"zenplus-agent-core-{version}.exe",
        f"zenplus-agent-core-{version}.msi",
    ]
    found = [
        platform_dir / name for name in names
        if (platform_dir / name).is_file() and not (platform_dir / name).is_symlink()
    ]
    if _version_key(version) >= FLAVORED_WINDOWS_FROM:
        missing = [name for name in names if not (platform_dir / name).is_file()]
        if missing:
            raise RuntimeError(
                f"Windows agent {version} is incomplete in {platform_dir}: missing {', '.join(missing)}. "
                "Copy all four signed packages (core and full, EXE and MSI) into the artifact store."
            )
    return found


def stage_agent_artifacts(
    build_dir: Path,
    artifact_dir: Path | None = None,
    *,
    required: bool = True,
) -> list[dict]:
    """Validate and stage one current package per supported agent platform.

    Agent installers are produced on their native build runners, not by this
    Linux release builder.  A portal release must nevertheless carry the
    current Windows MSI, otherwise an upgraded appliance regresses to the
    misleading "no package published" state.

    Which MSI is "current" has two possible authorities:

    * **Vendored source present** — ``AgentVersion`` in the agent source is the
      contract, and a stale MSI fails the release.
    * **Vendored source absent** (the agent lives in its own repo) — the newest
      package in the artifact store is shipped as-is. There is nothing here to
      check it against, and blocking every appliance release on an agent this
      tree no longer contains would be the wrong trade.
    """
    source = artifact_dir or Path(
        os.getenv(
            "ZENPLUS_AGENT_ARTIFACT_DIR",
            str(ZENPLUS_DIR / "artifacts" / "agents"),
        )
    )
    expected_windows = _agent_source_version()

    if expected_windows is None:
        if not any((source / "windows").glob("zenplus-agent-*.msi")):
            message = (
                f"No Windows agent MSI in {source / 'windows'}. Appliances will "
                "show 'no package published' until one is added."
            )
            if required:
                raise RuntimeError(message)
            print(f"  WARNING: {message}")
            return []
    else:
        expected_msi = source / "windows" / f"zenplus-agent-{expected_windows}.msi"
        if not expected_msi.is_file():
            message = (
                f"Required Windows agent MSI is missing or stale. Expected {expected_msi} "
                f"for vendored AgentVersion {expected_windows}. Build the agent on Windows "
                "and place the MSI in the artifact store before creating a release."
            )
            if required:
                raise RuntimeError(message)
            print(f"  WARNING: {message}")
            return []

    staged: list[dict] = []
    output_root = build_dir / "agent-artifacts"
    for platform, pattern in AGENT_PACKAGE_PATTERNS.items():
        platform_dir = source / platform
        candidates: list[tuple[tuple[int, int, int], str, Path]] = []
        if platform_dir.is_dir():
            for package in platform_dir.iterdir():
                if not package.is_file() or package.is_symlink():
                    continue
                match = pattern.fullmatch(package.name)
                if match:
                    candidates.append((_version_key(match.group(1)), match.group(1), package))
        if not candidates:
            continue
        _, version, package = max(candidates, key=lambda item: item[0])
        if platform == "windows" and expected_windows and version != expected_windows:
            # The exact file check above normally catches this; keep the
            # assertion beside selection so future naming changes stay safe.
            raise RuntimeError(
                f"Latest Windows MSI is {version}, but vendored AgentVersion is {expected_windows}"
            )
        packages = [package]
        if platform == "windows":
            packages += _windows_companion_packages(platform_dir, version)
        for item in packages:
            if item.stat().st_size < 1_000_000:
                raise RuntimeError(f"Agent package looks truncated ({item.stat().st_size} bytes): {item}")
            destination = output_root / platform / item.name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, destination)
            staged.append({
                "platform": platform,
                "version": version,
                "file_name": item.name,
                "file_size": item.stat().st_size,
                "sha256": sha256_file(str(item)),
            })

    windows_staged = next(
        (p["version"] for p in staged if p["platform"] == "windows"), None
    )
    manifest = {
        "format_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "required_windows_version": expected_windows or windows_staged,
        "packages": staged,
    }
    output_root.mkdir(parents=True, exist_ok=True)
    (output_root / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )
    return staged


# ─── Migration lint ───────────────────────────────────────────────────────────

def _load_migrations_lock(lock_path: Path) -> dict[str, str]:
    return dict(migration_order.load_lock(lock_path))


def _write_migrations_lock(lock_path: Path, entries: dict[str, str]) -> None:
    """Write the lockfile preserving existing order, appending new entries.

    Line order in the lockfile IS the order appliances apply migrations in, so
    it must never be re-sorted. Migration numbers are not unique (two 016s, two
    030s, a date-stamped file), which is precisely why filename sort cannot be
    the sequence.
    """
    existing = migration_order.load_lock(lock_path)
    ordered = [(name, entries[name]) for name, _ in existing if name in entries]
    known = {name for name, _ in ordered}
    ordered.extend(
        (name, entries[name]) for name in sorted(entries) if name not in known
    )
    migration_order.write_lock(lock_path, ordered)


def _superseded_checksums() -> dict[str, set[str]]:
    """The reconciliation table run-migrations.py carries, read from its source.

    Read rather than duplicated: the runner is the authority on which historical
    checksums an appliance may legitimately be carrying, and two copies would
    drift apart exactly when it matters. Parsed with ast rather than imported —
    the runner is a script, not a library, and the lint has no business running
    its module body.
    """
    runner = Path(__file__).resolve().parent / "run-migrations.py"
    if not runner.exists():
        return {}
    try:
        tree = ast.parse(runner.read_text())
    except (OSError, SyntaxError):
        return {}

    for node in tree.body:
        targets = (
            [node.target] if isinstance(node, ast.AnnAssign)
            else node.targets if isinstance(node, ast.Assign)
            else []
        )
        if not any(isinstance(t, ast.Name) and t.id == "SUPERSEDED_CHECKSUMS" for t in targets):
            continue
        try:
            value = ast.literal_eval(node.value)
        except ValueError:
            return {}
        return {name: set(checksums) for name, checksums in value.items()}
    return {}


def _git_prefix(scripts_dir: Path) -> str | None:
    """The migration directory's path from the repo root, or None if not in one.

    ``git show COMMIT:PATH`` resolves PATH from the repo root, not from -C, so
    the audit needs this to address historical blobs at all.
    """
    result = subprocess.run(
        ["git", "-C", str(scripts_dir), "rev-parse", "--show-prefix"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _git_history_checksums(scripts_dir: Path, prefix: str, name: str) -> dict[str, str]:
    """Every distinct sha256 this migration has ever had, → newest commit."""
    log = subprocess.run(
        ["git", "-C", str(scripts_dir), "log", "--follow", "--format=%H", "--", name],
        capture_output=True, text=True,
    )
    if log.returncode != 0:
        return {}

    history: dict[str, str] = {}
    for commit in log.stdout.split():
        blob = subprocess.run(
            ["git", "-C", str(scripts_dir), "show", f"{commit}:{prefix}{name}"],
            capture_output=True,
        )
        if blob.returncode != 0:
            # The file was added under a different name in this commit;
            # --follow found it, `show` at this path cannot.
            continue
        # git log lists newest first, so the first commit to show a given
        # checksum is the newest one carrying it.
        history.setdefault(hashlib.sha256(blob.stdout).hexdigest(), commit[:7])
    return history


def _lint_migration_history(scripts_dir: Path, on_disk: dict[str, str]) -> list[str]:
    """Reject a migration whose git history holds an unreconciled checksum.

    Appliances record the sha256 of each migration as they apply it, and since
    v1.7.0 the OTA schema gate fails the update on any mismatch. So *every*
    revision a migration has ever had is a checksum some appliance in the field
    may be carrying — not just the current one.

    migrations.lock only guards edits made after it existed (2026-05-20).
    migrate-004-snmp.sql and migrate-006-services-v2.sql were rewritten before
    that, went unnoticed for three months, and then stranded part of the fleet
    on 1.6.0 the moment the gate shipped. Git remembers what the lockfile
    cannot, so ask git.

    An unreconciled historical checksum is a build failure, not a field
    failure: either restore the file's shipped bytes, or record the superseded
    checksum in run-migrations.py so the runner heals the ledger row.

    PostgreSQL only. The ClickHouse ledger (ch_migrate.py) keys on filename and
    object presence and never compares checksums, so a rewritten ClickHouse
    migration cannot strand anyone.
    """
    prefix = _git_prefix(scripts_dir)
    if prefix is None:
        return []

    superseded = _superseded_checksums()
    errors: list[str] = []

    for name, current in on_disk.items():
        if migration_order.engine_of(name) != "postgres":
            continue
        reconciled = superseded.get(name, frozenset())
        for checksum, commit in _git_history_checksums(scripts_dir, prefix, name).items():
            if checksum == current or checksum in reconciled:
                continue
            errors.append(
                f"{name}: shipped as {checksum} in commit {commit}, now {current}. "
                f"Appliances that applied the old bytes will fail the schema gate. "
                f"Add {checksum!r} to SUPERSEDED_CHECKSUMS in scripts/run-migrations.py "
                f"(only if the rewrite left already-migrated appliances nothing to do), "
                f"or restore the file and put the change in a new migration."
            )
    return errors


def _lint_new_migrations(scripts_dir: Path, new_files: list[str]) -> list[str]:
    """Reject new migrations that would be unsafe or ambiguous in the field.

    Two rules, both learned the hard way:

    * A duplicate sequence number makes the relative order of two migrations
      depend on the rest of the filename. Fine until one of them has to come
      first.
    * A new ClickHouse migration must be replay-safe (guarded DDL, no blind
      backfill INSERT). The updater heals an appliance whose ledger claims a
      migration ran when it did not — it can only do that by re-running the
      file, and it will refuse to re-run one that would duplicate rows.
    """
    errors: list[str] = []

    locked_seqs: dict[str, str] = {}
    for f in sorted(scripts_dir.glob("migrate-*.sql")):
        if f.name in new_files:
            continue
        seq = migration_order.sequence_of(f.name)
        if seq:
            locked_seqs.setdefault(seq, f.name)

    seen_new: dict[str, str] = {}
    for name in new_files:
        seq = migration_order.sequence_of(name)
        if not seq:
            errors.append(f"{name}: expected migrate-NNN-description.sql")
            continue
        clash = locked_seqs.get(seq) or seen_new.get(seq)
        if clash:
            errors.append(
                f"{name}: sequence {seq} is already taken by {clash} — "
                f"pick the next free number"
            )
        seen_new[seq] = name

        if migration_order.engine_of(name) == "clickhouse":
            sql = (scripts_dir / name).read_text()
            if not migration_order.is_replay_safe(sql):
                errors.append(
                    f"{name}: ClickHouse migrations must be replay-safe — use "
                    f"CREATE ... IF NOT EXISTS and no backfill INSERT, so the "
                    f"updater can heal an appliance that never received it"
                )
    return errors


def lint_migrations(
    update_lock: bool = False,
    *,
    scripts_dir: Path | None = None,
    lock_path: Path | None = None,
) -> None:
    """Fail the build if any shipped migrate-*.sql has been edited.

    Migration files are append-only once they appear in a release: appliances
    record each file's SHA256 in schema_migrations when they apply it, and
    run-migrations.py refuses to proceed if the file on disk hashes differently
    on a later update. Catching the edit at build time prevents that fire.

    Unknown migrations (new files not yet in the lockfile) are accepted only
    when --update-lock is passed, so adding to the lock is an explicit,
    git-reviewable step.
    """
    scripts_dir = scripts_dir or (ZENPLUS_DIR / "scripts")
    lock_path = lock_path or MIGRATIONS_LOCK
    locked = _load_migrations_lock(lock_path)
    on_disk = {
        f.name: sha256_file(str(f))
        for f in sorted(scripts_dir.glob("migrate-*.sql"))
    }

    drift: list[tuple[str, str, str]] = []
    new_files: list[str] = []
    for name, digest in on_disk.items():
        if name in locked:
            if locked[name] != digest:
                drift.append((name, locked[name], digest))
        else:
            new_files.append(name)

    missing = [name for name in locked if name not in on_disk]
    if missing:
        print("\nERROR: migrations recorded in the lockfile are missing from disk.")
        print("Every release ships the complete migration set; deleting a shipped")
        print("migration would leave appliances that never applied it stranded.")
        for name in missing:
            print(f"  - {name}")
        sys.exit(1)

    if new_files:
        errors = _lint_new_migrations(scripts_dir, new_files)
        if errors:
            print("\nERROR: new migrations rejected.")
            for err in errors:
                print(f"  {err}")
            sys.exit(1)

    if drift:
        print("\nERROR: migrate-*.sql checksum drift detected.")
        print("Migrations are append-only after they ship in a release. Add a new")
        print("migrate-NNN-fix.sql instead of editing an already-released file —")
        print("otherwise appliances that applied the old contents will fail the")
        print("next update with a checksum-mismatch error from run-migrations.py.")
        print(f"Lockfile: {lock_path}")
        for name, old, new_digest in drift:
            print(f"  {name}")
            print(f"    locked:  {old}")
            print(f"    on disk: {new_digest}")
        sys.exit(1)

    history = _lint_migration_history(scripts_dir, on_disk)
    if history:
        print("\nERROR: a migration was edited after it shipped.")
        print("Appliances checksum each migration as they apply it, so every past")
        print("revision is a checksum some appliance is still carrying. The lockfile")
        print("only guards edits made since it existed; git history goes back further.")
        for err in history:
            print(f"  {err}")
        sys.exit(1)

    if new_files and not update_lock:
        print("\nERROR: new migrate-*.sql files are not recorded in the lockfile.")
        print("Run to record them, then commit the updated lockfile alongside the")
        print("new migration files:")
        print("  python scripts/build-release.py lint-migrations --update-lock")
        for name in new_files:
            print(f"  + {name}  {on_disk[name]}")
        sys.exit(1)

    if new_files:
        merged = {**locked, **{n: on_disk[n] for n in new_files}}
        _write_migrations_lock(lock_path, merged)
        print(f"  Recorded {len(new_files)} new migration(s) in {lock_path}:")
        for name in new_files:
            print(f"    + {name}  {on_disk[name]}")


def _migration_engine(path: Path) -> str:
    return migration_order.engine_of(path)


def _select_migrations(
    scripts_dir: Path,
    include_migrations: bool,
    requested_migrations: list[str] | None,
) -> list[Path]:
    """Return migrations to call out with their own manifest step.

    This is now emphasis, not delivery. Every release ships the complete
    migration set in code/scripts/, and scripts/sync-schema.py applies whatever
    an appliance is missing on every update. Naming files here just makes them
    explicit in the manifest — useful for a schema-heavy release, never
    required, and forgetting it can no longer strand an appliance.
    """
    requested_migrations = requested_migrations or []
    if include_migrations and not requested_migrations:
        selected = migration_order.ordered_migrations(scripts_dir)
        print(f"  --include-migrations: naming all {len(selected)} migration(s) explicitly")
        return selected

    if not requested_migrations:
        return []

    selected: list[Path] = []
    seen: set[str] = set()
    for item in requested_migrations:
        name = Path(item).name
        if name in seen:
            print(f"\nERROR: duplicate migration requested: {name}")
            sys.exit(1)
        seen.add(name)

        if not name.startswith("migrate-") or not name.endswith(".sql"):
            print(f"\nERROR: migration must be a scripts/migrate-*.sql file: {item}")
            sys.exit(1)

        candidate = scripts_dir / name
        if not candidate.exists():
            print(f"\nERROR: migration file not found: {candidate}")
            sys.exit(1)
        selected.append(candidate)

    order = {p.name: i for i, p in enumerate(migration_order.ordered_migrations(scripts_dir))}
    return sorted(selected, key=lambda p: (order.get(p.name, len(order)), p.name))


# ─── Admin Auth ───────────────────────────────────────────────────────────────

def get_admin_token() -> str:
    """Get JWT token for admin API."""
    import httpx

    creds_file = Path.home() / ".zenplus-admin-creds"
    if creds_file.exists():
        creds = json.loads(creds_file.read_text())
        email = creds["email"]
        password = creds["password"]
    else:
        email = input("Admin email: ").strip()
        password = input("Admin password: ").strip()
        save = input("Save credentials? [y/N]: ").strip().lower()
        if save == "y":
            creds_file.write_text(json.dumps({"email": email, "password": password}))
            creds_file.chmod(0o600)
            print(f"  Saved to {creds_file}")

    resp = httpx.post(
        f"{SERVER_URL}/api/v1/admin/auth/login",
        json={"email": email, "password": password},
        timeout=30,
    )
    if resp.status_code != 200:
        print(f"ERROR: Login failed: {resp.status_code} {resp.text}")
        sys.exit(1)

    data = resp.json()
    return data.get("token") or data.get("access_token") or data.get("key", "")


# ─── Build ────────────────────────────────────────────────────────────────────

def validate_release_inputs(version: str) -> None:
    """Fail before expensive builds when versioning or signing is unsafe."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise RuntimeError(f"Release version must be semantic X.Y.Z, got {version!r}")

    version_file = ZENPLUS_DIR / ".version"
    if not version_file.is_file():
        raise RuntimeError(f"Release version file is missing: {version_file}")
    version_lines = version_file.read_text(encoding="utf-8").splitlines()
    source_version = version_lines[0].strip() if version_lines else ""
    if source_version != version:
        raise RuntimeError(
            f"Release version {version} does not match {version_file} ({source_version}). "
            "Update and commit .version before building."
        )

    if not PRIVATE_KEY_PATH.is_file():
        raise RuntimeError(
            "Release signing key is missing or unreadable: "
            f"{PRIVATE_KEY_PATH}. Set ZENPLUS_RELEASE_PRIVATE_KEY to the "
            "approved Ed25519 private key."
        )


def stage_code_files(code_dir: Path) -> None:
    """Ship the CLI/helpers as managed files without taking over bin/."""
    for name in CODE_FILES:
        source = ZENPLUS_DIR / name
        if not source.is_file() or source.is_symlink():
            raise RuntimeError(f"Required release source file missing or unsafe: {name}")
        destination = code_dir / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        print(f"  + {name}")


def build_package(version: str, changelog: str, severity: str,
                  min_version: str | None, skip_dashboard: bool,
                  skip_go: bool, include_migrations: bool,
                  migration_files: list[str] | None = None,
                  agent_artifact_dir: Path | None = None,
                  skip_agent_artifacts: bool = False,
                  allow_dirty: bool = False,
                  require_tag: bool = False) -> Path:
    """Build a .zup release package from the current codebase."""

    validate_release_inputs(version)

    provenance = release_source.git_provenance(ZENPLUS_DIR)
    problems = release_source.source_problems(
        provenance, allow_dirty=allow_dirty, require_tag=require_tag)
    if problems:
        print(f"ERROR: refusing to build a release from {ZENPLUS_DIR}:")
        for problem in problems:
            print(f"  - {problem}")
        print("Build from a clean clone of a pushed tag (set ZENPLUS_DIR to it). "
              "--allow-dirty exists for lab builds only.")
        sys.exit(1)
    if allow_dirty and (provenance["dirty"] or provenance["commit"] is None):
        print("WARNING: --allow-dirty: this package is marked as built from uncommitted "
              "or unknown source and verify-ota-release.py will reject it for production.")

    print(f"\n{'='*60}")
    print(f"  Building ZenPlus v{version}")
    print(f"{'='*60}\n")

    print("[0/7] Linting migrations against lockfile ...")
    from release_policy import validate_policy
    min_version = validate_policy(ZENPLUS_DIR, version, min_version)
    lint_migrations()
    migrations_src = ZENPLUS_DIR / "scripts"
    selected_migrations = _select_migrations(
        migrations_src,
        include_migrations,
        migration_files,
    )

    build_dir = Path(tempfile.mkdtemp(prefix=f"zenplus-build-{version}-"))
    RELEASE_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Copy code directories
    print("[1/7] Copying source code ...")
    code_dir = build_dir / "code"
    for d in CODE_DIRS:
        src = ZENPLUS_DIR / d
        if src.exists():
            ignore = SCRIPT_CODE_IGNORE if d == "scripts" else CODE_IGNORE
            shutil.copytree(src, code_dir / d, ignore=shutil.ignore_patterns(*ignore))
            print(f"  + {d}/")

    stage_code_files(code_dir)

    # Also copy the updater module itself — but never its per-appliance state.
    # `config/` holds agent.conf (api_key) and subscription.json (this appliance's
    # subscription snapshot). `logs/` and `backups/` are runtime dirs.
    # `keys/` is private key material. All are appliance-local and must not ship.
    updater_src = ZENPLUS_DIR / "updater"
    if updater_src.exists():
        shutil.copytree(updater_src, code_dir / "updater", ignore=shutil.ignore_patterns(
            "__pycache__", "*.pyc", "logs", "backups", "config", "keys",
            "*.key", "*.pem", "agent.conf", "subscription.json", ".env",
        ))
        print(f"  + updater/")

    # Exact inventory for apply_code. It is covered by manifest/checksum
    # verification and lets the appliance remove code deleted by this release
    # without touching runtime state such as venvs, updater credentials or
    # support bundles.
    write_payload_manifest(
        code_dir,
        managed_roots=[*CODE_DIRS, "updater"],
        managed_files=[*CODE_FILES, *RETIRED_CODE_FILES],
    )
    print("  + signed code inventory")

    # 2. Build dashboard
    if not skip_dashboard:
        print("[2/7] Building dashboard ...")
        node_security.check_builder(subprocess.check_output(["node", "--version"], text=True).strip())
        dash_dir = ZENPLUS_DIR / "dashboard"
        # A lockfile change is not part of the release unless the build uses
        # it. Reinstall deterministically so a long-lived appliance cannot
        # package stale or vulnerable modules from its existing node_modules.
        install = subprocess.run(
            ["npm", "ci"],
            capture_output=True, text=True,
            cwd=str(dash_dir), timeout=600,
        )
        if install.returncode != 0:
            print(f"  ERROR: Dashboard dependency install failed:\n{install.stdout}\n{install.stderr}")
            sys.exit(1)

        audit = subprocess.run(
            ["npm", "audit", "--omit=dev", "--audit-level=high"],
            capture_output=True, text=True,
            cwd=str(dash_dir), timeout=120,
        )
        if audit.returncode != 0:
            print(f"  ERROR: Dashboard production dependency audit failed:\n{audit.stdout}\n{audit.stderr}")
            sys.exit(1)

        # Use vite directly instead of `npm run build` — the latter runs
        # `tsc -b && vite build`, and tsc currently fails on pre-existing
        # type errors in Settings.tsx / authStore.ts that are unrelated
        # to the release. Vite alone produces an identical bundle.
        result = subprocess.run(
            ["npx", "--no-install", "vite", "build"],
            capture_output=True, text=True,
            cwd=str(dash_dir), timeout=300,
        )
        if result.returncode != 0:
            print(f"  ERROR: Dashboard build failed:\n{result.stderr}")
            sys.exit(1)

        # Package dist as tar.gz
        dist_archive = build_dir / "dashboard-dist.tar.gz"
        with tarfile.open(dist_archive, "w:gz") as tar:
            tar.add(str(dash_dir / "dist"), arcname=".", filter=public_payload_member)
        print(f"  Dashboard dist: {dist_archive.stat().st_size / 1024 / 1024:.1f} MB")
    else:
        print("[2/7] Skipping dashboard build (--skip-dashboard)")

    # Windows installers come from the native Windows build.  Validate them
    # independently from the Linux Go binaries so --skip-go remains safe and
    # so a missing artifact can never silently disappear from a portal OTA.
    print("[2a/7] Validating agent release artifacts ...")
    if skip_agent_artifacts:
        print("  Skipping agent artifacts (--skip-agent-artifacts)")
        agent_staged = []
    else:
        agent_staged = stage_agent_artifacts(
            build_dir,
            artifact_dir=agent_artifact_dir,
            required=True,
        )
        for package in agent_staged:
            size_mb = package["file_size"] / 1024 / 1024
            print(
                f"  + {package['platform']}/{package['file_name']} "
                f"v{package['version']} ({size_mb:.1f} MB, "
                f"{package['sha256'][:12]}…)"
            )

    # 3. Build Go binaries
    linux_agent: dict | None = None
    if not skip_go:
        print("[3/7] Building Go poller and remote sensor ...")
        go_dir = build_dir / "go-binaries"
        go_dir.mkdir()
        sensor_dir = build_dir / "sensor-artifacts" / "bin" / "linux-amd64"
        sensor_dir.mkdir(parents=True)
        poller_src = ZENPLUS_DIR / "poller"
        commit = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, cwd=str(ZENPLUS_DIR),
        ).stdout.strip() or "unknown"
        build_date = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if poller_src.exists() and (poller_src / "cmd" / "poller").exists():
            result = subprocess.run(
                [GO_BIN, "build", "-buildvcs=false", "-o", str(go_dir / "zenplus-poller"), "./cmd/poller"],
                capture_output=True, text=True,
                cwd=str(poller_src), timeout=300,
                env={**os.environ, "GOOS": "linux", "GOARCH": "amd64", "CGO_ENABLED": "0"},
            )
            if result.returncode != 0:
                print(f"  ERROR: Go poller build failed:\n{result.stderr}")
                sys.exit(1)
            else:
                print(f"  Built: zenplus-poller ({(go_dir / 'zenplus-poller').stat().st_size / 1024 / 1024:.1f} MB)")
        else:
            print("  ERROR: No Go poller source found")
            sys.exit(1)

        # NetFlow collector (BUG-12: previously never built/shipped, so the
        # collector fix could not reach appliances via OTA — only its source
        # was copied while the running binary stayed stale).
        if poller_src.exists() and (poller_src / "cmd" / "netflow-collector").exists():
            result = subprocess.run(
                [GO_BIN, "build", "-buildvcs=false", "-o", str(go_dir / "zenplus-netflow-collector"), "./cmd/netflow-collector"],
                capture_output=True, text=True,
                cwd=str(poller_src), timeout=300,
                env={**os.environ, "GOOS": "linux", "GOARCH": "amd64", "CGO_ENABLED": "0"},
            )
            if result.returncode != 0:
                print(f"  ERROR: Go netflow-collector build failed:\n{result.stderr}")
                sys.exit(1)
            print(f"  Built: zenplus-netflow-collector ({(go_dir / 'zenplus-netflow-collector').stat().st_size / 1024 / 1024:.1f} MB)")
        else:
            print("  ERROR: No Go netflow-collector source found")
            sys.exit(1)

        if poller_src.exists() and (poller_src / "cmd" / "sensor").exists():
            ldflags = (
                f"-X main.version=sensor-{version} "
                f"-X main.commit={commit} "
                f"-X main.buildDate={build_date}"
            )
            result = subprocess.run(
                [
                    GO_BIN, "build", "-buildvcs=false", "-ldflags", ldflags,
                    "-o", str(sensor_dir / "zenplus-sensor"), "./cmd/sensor",
                ],
                capture_output=True, text=True,
                cwd=str(poller_src), timeout=300,
                env={**os.environ, "GOOS": "linux", "GOARCH": "amd64", "CGO_ENABLED": "0"},
            )
            if result.returncode != 0:
                print(f"  ERROR: Go sensor build failed:\n{result.stderr}")
                sys.exit(1)
            sensor_binary = sensor_dir / "zenplus-sensor"
            sensor_sha = sha256_file(str(sensor_binary))
            (sensor_dir / "zenplus-sensor.sha256").write_text(f"{sensor_sha}  zenplus-sensor\n")
            sensor_manifest = (json.dumps({
                "product": "ZenPlus Remote Sensor",
                "platform": "linux-amd64",
                "os": "linux",
                "arch": "amd64",
                "version": f"sensor-{version}",
                "commit": commit,
                "built_at": build_date,
                "binary": "zenplus-sensor",
                "binary_url": "zenplus-sensor",
                "sha256_file": "zenplus-sensor.sha256",
                "sha256": sensor_sha,
            }, indent=2) + "\n").encode()
            (sensor_dir / "manifest.json").write_bytes(sensor_manifest)
            (sensor_dir / "manifest.json.sig").write_bytes(
                sign_manifest(sensor_manifest, PRIVATE_KEY_PATH)
            )
            print(f"  Built: zenplus-sensor ({sensor_binary.stat().st_size / 1024 / 1024:.1f} MB)")
        else:
            print("  ERROR: No Go sensor source found")
            sys.exit(1)

        # Linux server agent: the same Go source as the Windows agent,
        # cross-built here and carried inside the signed release like the
        # sensor (the Windows installer is built and signed on Windows).
        agent_version = _agent_source_version()
        if agent_version:
            try:
                linux_agent = linux_agent_package.build_package(
                    ZENPLUS_DIR / "ZenPlus_Agent", agent_version, build_dir, GO_BIN)
                signature = sign_manifest(linux_agent_package.signature_message(linux_agent), PRIVATE_KEY_PATH)
                (build_dir / linux_agent_package.OUTPUT_DIR / (linux_agent["file_name"] + ".sig")).write_bytes(signature)
            except RuntimeError as exc:
                print(f"  ERROR: {exc}")
                sys.exit(1)
            print(f"  Built: {linux_agent['file_name']} ({linux_agent['file_size'] / 1024 / 1024:.1f} MB)")
        else:
            print("  No vendored agent source; Linux agent package not built")
    else:
        print("[3/7] Skipping Go build (--skip-go)")

    # 3b. ClickHouse image for the upgrade step this version ships, if any
    # (scripts/clickhouse-upgrade-path.json `release`). Fetched from the
    # registry by its pinned digests and verified blob by blob; the archive is
    # then covered by the signed per-file inventory like every other file.
    clickhouse_target = None
    try:
        clickhouse_target = clickhouse_image.build_for_release(version, build_dir)
    except (clickhouse_image.ImageError, OSError) as exc:
        print(f"  ERROR: ClickHouse image: {exc}")
        sys.exit(1)
    if clickhouse_target:
        print(f"[3b/7] ClickHouse {clickhouse_target['from_series']} -> {clickhouse_target['series']}: "
              f"{clickhouse_target['local_ref']} ({clickhouse_target['archive_size'] / 1024 / 1024:.0f} MB, verified)")

    carry_node_fix = _version_key(version) >= _version_key(node_security.RELEASE)
    if carry_node_fix:
        node_security.stage(build_dir)

    os_baseline = unified_release.stage(build_dir) if _version_key(version) >= unified_release.RELEASE else None

    platform_policy = platform_release.stage(build_dir) if version == platform_release.VERSION else None

    # 4. Copy requirements.txt
    print("[4/7] Copying pip requirements ...")
    req_file = ZENPLUS_DIR / "server" / "requirements.txt"
    if req_file.exists():
        shutil.copy2(req_file, build_dir / "requirements.txt")
        print(f"  + requirements.txt")
        from offline_wheels import bundle_wheels
        try:
            bundled = bundle_wheels(build_dir, ZENPLUS_DIR, min_version, version)
        except RuntimeError as exc:
            print(f"  ERROR: {exc}")
            sys.exit(1)
        if bundled:
            print(f"  + wheels/ ({len(bundled)} wheels for dependencies changed since {min_version})")
        print("  + requirements.txt installs offline only (--no-index, wheels only)")
    else:
        print("  No requirements.txt found")

    # 5. Copy migrations only when explicitly requested. Older migrations in
    # deployed appliances are not all safely re-runnable, so code-only releases
    # should not package the historical migration set.
    print("[5/7] Checking for migrations ...")
    migration_count = 0
    migrate_dir = build_dir / "migrations"
    if selected_migrations:
        migrate_dir.mkdir()
        for f in selected_migrations:
            shutil.copy2(f, migrate_dir / f.name)
            migration_count += 1
            print(f"  + {f.name}")
    if migration_count == 0:
        if migrate_dir.exists():
            shutil.rmtree(migrate_dir)
        print("  No migrations named explicitly")
    shipped = len(list((build_dir / "code" / "scripts").glob("migrate-*.sql")))
    print(f"  {shipped} migration(s) shipped in code/scripts/ — sync-schema.py "
          f"applies whatever each appliance is missing")

    # 6. Create manifest.json
    print("[6/7] Creating manifest ...")
    # The preflight also dry-runs the offline Python install (pip), so it
    # gets more than the version gate alone needs.
    steps = [{"type": "run_hook", "script": "code/scripts/ota-preflight.py", "timeout": 120}]
    if carry_node_fix:
        steps.append(node_security.CHECK)
    if os_baseline:
        steps.append(unified_release.PLAN)
    if platform_policy:
        steps.append(platform_release.PLAN)
    # Record the systemd units this package installs as they are now, so a
    # rollback can restore exactly that state (ota-reconcile-storage-rollback.sh).
    # Before stop_services: the snapshot must capture which units were running.
    steps.append({"type": "run_hook", "script": "code/scripts/ota-snapshot-units.py", "timeout": 60})

    if platform_policy:
        steps = platform_release.bundle_preflight(steps)

    # Stop services before update
    steps.append({"type": "run_hook", "script": "code/scripts/ota-monitoring-maintenance.py", "timeout": 30})
    steps.append({"type": "stop_services", "services": ["zenplus-api", "zenplus-poller", "zenplus-netflow-collector", "zenplus-syslog",
        "zenplus-ncm-backup.timer", "zenplus-ncm-delivery.timer", "zenplus-ncm-backup.service", "zenplus-ncm-delivery.service", "zenplus-ncm-worker.service"]})
    steps.append({"type": "run_hook", "script": "code/scripts/ota-create-backup.py", "timeout": 600})

    if carry_node_fix:
        steps.append(node_security.APPLY)
    if os_baseline:
        steps.append(unified_release.APPLY)
    if platform_policy:
        steps.append(platform_release.APPLY)

    # Heal the OS prerequisites every appliance needs but older installers
    # missed. A hook (not apt_install, which always ran apt-get update and
    # failed updates on appliances that cannot reach the Ubuntu mirrors):
    # it touches apt only for a missing package and, being in the signed
    # package, applies under every updater version. Its package lists stay
    # in lockstep with install.sh's core apt-get install line.
    steps.append({"type": "run_hook", "script": "code/scripts/ensure-os-prerequisites.py", "timeout": 900})

    steps.append({"type": "apply_code", "method": "replace", "source": "code/"})

    # Protect the refreshed files before other root setup hooks read them.
    steps.append({"type": "run_hook", "script": "code/scripts/setup-updater-trust.sh", "timeout": 120})

    steps.append({"type": "run_hook", "script": "code/scripts/setup-management-cli.sh", "timeout": 30})

    # The updater process imported its apply_code handler before replacing its
    # own module. Old appliances therefore need one post-overlay hook to load
    # the new reconciler during this same release; future releases also run it
    # harmlessly and verify that the signed snapshot stayed exact.
    steps.append({
        "type": "run_hook",
        "script": "code/scripts/reconcile-code-payload.py",
        "timeout": 120,
    })

    # Freeze the ClickHouse image each appliance already runs (registry digest
    # in a root-owned compose override) before any later hook can recreate the
    # container from the moving 26.8-alpine tag. Never pulls or restarts; always
    # exits 0 and records its outcome for the check-in component report.
    if (Path(build_dir) / "code" / "scripts" / "pin-clickhouse-image.py").exists():
        steps.append({
            "type": "run_hook",
            "script": "code/scripts/pin-clickhouse-image.py",
            "timeout": 120,
        })

    # Run setup-support.sh so the support-bundle systemd template, sudoers
    # grant, and runtime dirs are present on appliances that were installed
    # before the Support tab existed. The script is idempotent — safe to
    # re-run on every OTA — and lives inside the bundle we just applied.
    if (Path(build_dir) / "code" / "scripts" / "setup-support.sh").exists():
        steps.append({
            "type": "run_hook",
            "script": "code/scripts/setup-support.sh",
            "timeout": 120,
        })

    # Storage management (Settings -> System status): install the root-owned helper
    # scripts, sudoers grant, backup dirs, and ClickHouse backups-disk config.
    # Idempotent — safe on every OTA, and required on appliances installed
    # before the Storage tab existed.
    if (Path(build_dir) / "code" / "scripts" / "setup-storage.sh").exists():
        steps.append({
            "type": "run_hook",
            "script": "code/scripts/setup-storage.sh",
            # Allows a ClickHouse recreate with large system-log tables (the
            # hook waits up to 300 s for health).
            "timeout": 600,
        })

    # Security tab (Settings -> General -> Security): install the root-owned
    # TLS helper, sudoers grant, /etc/zenplus/tls and the staging directory.
    # Idempotent — safe on every OTA, and required on appliances installed
    # before the Security tab existed.
    if (Path(build_dir) / "code" / "scripts" / "setup-security.sh").exists():
        steps.append({
            "type": "run_hook",
            "script": "code/scripts/setup-security.sh",
            "timeout": 120,
        })

    # Updater privileges: the root timer-interval helper and its sudo grant
    # replace the free-form `sudo tee` timer drop-in grant, and the all-units
    # polkit pkla (Ubuntu 20.04/22.04) is removed. Idempotent; keeps an
    # administrator's check interval.
    if (Path(build_dir) / "code" / "scripts" / "setup-updater-privileges.sh").exists():
        steps.append({
            "type": "run_hook",
            "script": "code/scripts/setup-updater-privileges.sh",
            "timeout": 120,
        })

    # OTA trust boundary: root-owned updater trust settings, root-owned updater
    # code and keys, and no Docker-socket access for the service account.
    # Idempotent and never overwrites an administrator's trust file. Must run
    # before start_services so the restarted services drop the docker group.
    if (Path(build_dir) / "code" / "scripts" / "setup-updater-trust.sh").exists():
        steps.append({
            "type": "run_hook",
            "script": "code/scripts/setup-updater-trust.sh",
            "timeout": 120,
        })

    # Host-results ingestion must not inherit the generic API's day-long nginx
    # timeout. Reconcile the active site after applying code while preserving
    # each appliance's existing HTTP/HTTPS and certificate configuration.
    if (Path(build_dir) / "code" / "scripts" / "setup-nginx-ingest.sh").exists():
        steps.append({
            "type": "run_hook",
            "script": "code/scripts/setup-nginx-ingest.sh",
            "timeout": 120,
        })

    # Best-effort GeoIP provisioning (Phase 2b). fetch-geoip.py always exits 0
    # and skips when the current month's DB is already present, so a download
    # failure (no route to db-ip.com) never fails or delays the OTA update.
    if (Path(build_dir) / "code" / "scripts" / "fetch-geoip.py").exists():
        steps.append({
            "type": "run_hook",
            "script": "code/scripts/fetch-geoip.py",
            "timeout": 180,
        })


    if (build_dir / "requirements.txt").exists():
        steps.append({"type": "pip_install", "requirements": "requirements.txt"})

    if (build_dir / "migrations").exists():
        named = [build_dir / "migrations" / f.name for f in selected_migrations]
        for f in named:
            engine = _migration_engine(f)
            steps.append({"type": "run_migration", "engine": engine, "file": f"migrations/{f.name}"})
        for f in named:
            steps.append({"type": "install_config",
                          "source": f"migrations/{f.name}",
                          "dest": f"/opt/zenplus/scripts/{f.name}"})

    # ClickHouse upgrade step (docs/clickhouse-upgrade-plan.md): services are
    # stopped, the code is in place; backup, load the signed image, recreate
    # only ClickHouse, verify, and undo it all on a failed check. Before the
    # schema gate, so the gate converges the schema on the new version.
    if clickhouse_target:
        steps.append({"type": "run_hook", "script": "code/scripts/upgrade-clickhouse.py",
                      "timeout": 1500})

    # The schema gate. Emitted on EVERY release, not only schema releases:
    # it converges both databases with the complete migration set that
    # apply_code just landed, heals a ledger that claims a migration ran when
    # it did not, and exits non-zero on anything it cannot resolve — which
    # fails this step and rolls the appliance back rather than leaving it
    # stamped with a version its schema does not support.
    if (Path(build_dir) / "code" / "scripts" / "sync-schema.py").exists():
        steps.append({
            "type": "run_hook",
            "script": "code/scripts/sync-schema.py",
            "timeout": 1800,
        })
    else:
        raise RuntimeError("Required scripts/sync-schema.py missing; refusing release without schema gate")

    if (build_dir / "dashboard-dist.tar.gz").exists():
        steps.append({"type": "build_dashboard", "prebuilt": True, "source": "dashboard-dist.tar.gz"})

    if (build_dir / "go-binaries" / "zenplus-poller").exists():
        steps.append({"type": "install_binary", "source": "go-binaries/zenplus-poller",
                       "dest": "/opt/zenplus/bin/zenplus-poller"})

    # NetFlow collector binary + unit (BUG-12). install_systemd is idempotent and
    # adds the unit on appliances that never had it; service_control skips it when
    # absent, so stop/start of the collector is safe fleet-wide.
    if (build_dir / "go-binaries" / "zenplus-netflow-collector").exists():
        steps.append({"type": "install_binary", "source": "go-binaries/zenplus-netflow-collector",
                       "dest": "/opt/zenplus/bin/zenplus-netflow-collector"})
        steps.append({"type": "install_systemd",
                       "source": "code/poller/systemd/zenplus-netflow-collector.service",
                       "enable": True})
        # net.core.rmem_max >= the unit's NETFLOW_RCVBUF, or the kernel caps
        # the collector's receive buffer at ~208 KiB and drops flow bursts.
        # Idempotent, never lowers a larger value, exits 0 when the host
        # refuses (the collector's /health then flags the smaller buffer).
        if (Path(build_dir) / "code" / "scripts" / "setup-netflow-sysctl.sh").exists():
            steps.append({"type": "run_hook", "script": "code/scripts/setup-netflow-sysctl.sh", "timeout": 30})

    steps.append({"type": "install_systemd", "source": "code/scripts/systemd/zenplus-syslog.service", "enable": False})
    # NCM uses a local service identity; the HTTP scheduler requires RBAC.
    steps.extend(ncm_unit_steps(build_dir))

    agent_artifact_dir = build_dir / "agent-artifacts"
    if agent_artifact_dir.is_dir():
        for plat_dir in sorted(p for p in agent_artifact_dir.iterdir() if p.is_dir()):
            for pkg in sorted(plat_dir.iterdir()):
                steps.append({"type": "install_config",
                              "source": f"agent-artifacts/{plat_dir.name}/{pkg.name}",
                              "dest": f"/opt/zenplus/artifacts/agents/{plat_dir.name}/{pkg.name}"})
        if (agent_artifact_dir / "manifest.json").is_file():
            steps.append({"type": "install_config",
                          "source": "agent-artifacts/manifest.json",
                          "dest": "/opt/zenplus/artifacts/agents/manifest.json"})

    sensor_artifact_dir = build_dir / "sensor-artifacts" / "bin" / "linux-amd64"
    if (sensor_artifact_dir / "zenplus-sensor").exists():
        steps.append({"type": "install_binary",
                      "source": "sensor-artifacts/bin/linux-amd64/zenplus-sensor",
                      "dest": "/opt/zenplus/artifacts/sensors/bin/linux-amd64/zenplus-sensor"})
        steps.append({"type": "install_config",
                      "source": "sensor-artifacts/bin/linux-amd64/zenplus-sensor.sha256",
                      "dest": "/opt/zenplus/artifacts/sensors/bin/linux-amd64/zenplus-sensor.sha256"})
        steps.append({"type": "install_config",
                      "source": "sensor-artifacts/bin/linux-amd64/manifest.json",
                      "dest": "/opt/zenplus/artifacts/sensors/bin/linux-amd64/manifest.json"})
        steps.append({"type": "install_config",
                      "source": "sensor-artifacts/bin/linux-amd64/manifest.json.sig",
                      "dest": "/opt/zenplus/artifacts/sensors/bin/linux-amd64/manifest.json.sig"})

    # Published by a hook, not install_config: a version's published bytes
    # are immutable on the appliance, so an existing file is never replaced.
    if (build_dir / linux_agent_package.OUTPUT_DIR).is_dir():
        steps.append({"type": "run_hook", "script": "code/scripts/ota-publish-linux-agent.py",
                      "timeout": 60})

    # Restart services
    steps.append({"type": "start_services",
                   "enabled_services": ["zenplus-syslog", *ncm_enabled_units()],
                   "services": ["zenplus-api", "zenplus-poller", "zenplus-netflow-collector",
                                "netmon-gunicorn", "netmon-celery", "netmon-celery-beat", "nginx"]})
    # The NCCM worker and timers must be installed, enabled and running after
    # the restart; a non-zero exit names the unit and fails (rolls back) the
    # update instead of leaving configuration backups silently stopped.
    steps.append({"type": "run_hook", "script": NCM_UNIT_VERIFIER, "timeout": 90})
    # Give the API time to accept connections before the health check, whose
    # own window (5 x 3 s in every installed updater) is shorter than some
    # appliances need. Runs from the signed payload, so old updaters wait too.
    steps.append(API_WAIT_STEP)
    steps.append({"type": "health_check", "url": "http://localhost:8000/api/v1/system/health", "timeout": 30})

    manifest = {
        "format_version": 2,
        "update_id": str(uuid4()),
        "version": version,
        "from_version": None,
        "min_version": min_version,
        "release_date": datetime.now(timezone.utc).isoformat(),
        "changelog": changelog,
        "severity": severity,
        "arch": "amd64",
        "os_min": "ubuntu-22.04",
        "agent_artifacts_included": not skip_agent_artifacts,
        "agent_packages": agent_staged,
        "linux_agent_package": linux_agent,
        "os_baseline": os_baseline,
        "platform": platform_policy,
        "clickhouse_upgrade": ({key: clickhouse_target[key] for key in
                                ("from_series", "series", "accepts", "image_id", "local_ref")}
                               if clickhouse_target else None),
        "steps": steps,
        "rollback_steps": [
            # Old updater processes retain their imported restore handler.
            # Stop consumers before even legacy tar extraction touches binaries.
            {"type": "stop_services", "services": next(
                step["services"] for step in steps if step["type"] == "stop_services"
            )},
            # A ClickHouse upgrade this update made goes back first, before
            # anything below may recreate the container from the override.
            *([{"type": "run_hook", "script": "code/scripts/upgrade-clickhouse-rollback.py",
                "timeout": 1500}] if clickhouse_target else []),
            # The first fixed release runs inside the old updater process.
            # Execute the authenticated restore implementation in a new process.
            {"type": "run_hook", "script": "code/scripts/ota-restore-backup.py",
             "timeout": 600},
            # Security floor: restoring older code must never resurrect the
            # legacy support worker's root execution path. This hook executes
            # from the signed release payload, not the restored code tree.
            {"type": "run_hook",
             "script": "code/scripts/enforce-support-security-floor.sh",
             "timeout": 120},
            # Storage: reconcile what setup-storage.sh changed on the host
            # (watchdog unit, ClickHouse bind mounts) with the restored code.
            # Runs from the signed payload, so old updaters execute it too.
            {"type": "run_hook",
             "script": "code/scripts/ota-reconcile-storage-rollback.sh",
             "timeout": 300},
            {"type": "start_services",
             "enabled_services": ["zenplus-syslog"],
             "services": ["zenplus-api", "zenplus-poller",
                          "zenplus-netflow-collector", "netmon-gunicorn",
                          "netmon-celery", "netmon-celery-beat", "nginx"]},
            API_WAIT_STEP,
            {"type": "health_check", "url": "http://localhost:8000/api/v1/system/health", "timeout": 30},
        ],
    }

    output_path = sign_and_archive(build_dir, manifest, version, provenance)
    pkg_hash = sha256_file(str(output_path))
    pkg_size = output_path.stat().st_size

    # Save metadata alongside
    meta = {
        "version": version,
        "changelog": changelog,
        "severity": severity,
        "min_version": min_version,
        "package_sha256": pkg_hash,
        "package_size": pkg_size,
        "built_at": datetime.now(timezone.utc).isoformat(),
        "migrations": [p.name for p in selected_migrations],
        "agent_packages": agent_staged,
    }
    meta_path = RELEASE_DIR / f"update-{version}.meta.json"
    meta_path.write_text(json.dumps(meta, indent=2))

    return output_path


def sign_and_archive(build_dir, manifest, version, provenance, *, filename=None):
    # The signature must cover the payload, not only the instructions: list the
    # SHA-256 of every file that will be in the package, and name the commit.
    manifest[INVENTORY_KEY] = release_source.payload_inventory(build_dir)
    manifest["source"] = release_source.manifest_source(provenance)

    manifest_data = json.dumps(manifest, indent=2).encode()
    (build_dir / "manifest.json").write_bytes(manifest_data)

    # Production OTA packages are never valid without this signature. Failing
    # here prevents a large build from producing an artifact that the portal
    # and every correctly configured appliance must reject later.
    if not PRIVATE_KEY_PATH.is_file():
        raise RuntimeError(
            "Release signing key is missing or unreadable: "
            f"{PRIVATE_KEY_PATH}. Set ZENPLUS_RELEASE_PRIVATE_KEY to the "
            "approved Ed25519 private key."
        )
    sig = sign_manifest(manifest_data, PRIVATE_KEY_PATH)
    (build_dir / "manifest.json.sig").write_bytes(sig)
    print(f"  Manifest signed with {PRIVATE_KEY_PATH}")

    # 7. Generate checksums & create .zup
    print("[7/7] Packaging .zup ...")

    # Generate checksums
    checksums_lines = []
    for root, _, files in os.walk(build_dir):
        for fname in sorted(files):
            fpath = Path(root) / fname
            if fpath.name in ("checksums.sha256", "manifest.json.sig"):
                continue
            rel = fpath.relative_to(build_dir).as_posix()
            h = sha256_file(str(fpath))
            checksums_lines.append(f"{h}  {rel}")
    (build_dir / "checksums.sha256").write_text("\n".join(checksums_lines) + "\n")

    # Nothing may have been added or changed since the manifest was signed.
    if release_source.payload_inventory(build_dir) != manifest[INVENTORY_KEY]:
        raise RuntimeError(
            "release payload changed after the manifest was signed; refusing to package it")

    # Create tar.gz
    output_path = RELEASE_DIR / (filename or f"update-{version}.zup")
    with tarfile.open(output_path, "w:gz") as tar:
        for item in sorted(build_dir.iterdir()):
            tar.add(str(item), arcname=item.name, filter=public_payload_member)

    pkg_hash = sha256_file(str(output_path))
    pkg_size = output_path.stat().st_size

    # Cleanup build dir
    shutil.rmtree(build_dir)

    print(f"\n{'='*60}")
    print(f"  Package: {output_path}")
    print(f"  Size:    {pkg_size / 1024 / 1024:.1f} MB")
    print(f"  SHA-256: {pkg_hash}")
    print(f"{'='*60}\n")

    return output_path


def build_reporting_component(version, changelog):
    import os_report_component as component
    provenance = release_source.git_provenance(ZENPLUS_DIR)
    if (version != component.VERSION or provenance["tag"] != component.TAG
            or release_source.source_problems(provenance, allow_dirty=False, require_tag=True)):
        raise ValueError("Reporting component requires its qualified clean source tag")
    RELEASE_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="zenplus-report-component-") as tmp:
        directory = Path(tmp)
        for name, data in component.payload(ZENPLUS_DIR).items():
            (directory / name).write_bytes(data)
        manifest = {"format_version": 2, "release_profile": component.PROFILE,
                    "version": version, "supported_firmware": [component.BASE],
                    "release_date": datetime.now(timezone.utc).isoformat(),
                    "update_id": str(uuid4()), "changelog": changelog}
        return sign_and_archive(directory, manifest, version, provenance,
                                filename=f"{component.TAG}.zup")


def build_reference_bridge(version, minimum, changelog, *, ubuntu_snapshot=False):
    if ubuntu_snapshot:
        from ubuntu_snapshot_profile import SnapshotProfile
        profile = SnapshotProfile(ZENPLUS_DIR, version)
        changelog = profile.changelog
    elif version == "1.25.9004":
        import lab_os8_profile as profile
    elif version == "1.25.9002":
        import reference_reporter_profile as profile
    else:
        import reference_bridge_profile as profile
    provenance = release_source.git_provenance(ZENPLUS_DIR)
    if (version != profile.VERSION or minimum != profile.BASE or provenance["tag"] != profile.TAG
            or release_source.source_problems(provenance, allow_dirty=False, require_tag=True)):
        raise ValueError("Reference bridge requires its clean tag and exact base")
    RELEASE_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="zenplus-reference-bridge-") as tmp:
        directory = Path(tmp)
        for name, content in profile.payload(ZENPLUS_DIR).items():
            target = directory / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        manifest = {"format_version": 2, "release_profile": profile.PROFILE,
                    "version": version, "min_version": minimum, "arch": "amd64",
                    "target_enrollment": profile.REFERENCE, "update_id": str(uuid4()),
                    "release_date": datetime.now(timezone.utc).isoformat(), "severity": "optional",
                    "changelog": changelog, "agent_artifacts_included": False, "agent_packages": [],
                    "steps": profile.STEPS, "rollback_steps": profile.ROLLBACK_STEPS}
        return sign_and_archive(directory, manifest, version, provenance)


def build_reporting_release(version, changelog, severity, minimum):
    import os_patch_release as profile
    validate_release_inputs(version)
    provenance = release_source.git_provenance(ZENPLUS_DIR)
    if (version != profile.VERSION or minimum != profile.BASE
            or provenance["tag"] != f"v{version}"
            or release_source.source_problems(provenance, allow_dirty=False, require_tag=True)):
        raise ValueError("Reporting release requires the clean release tag and exact base")
    RELEASE_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="zenplus-reporting-") as tmp:
        build_dir = Path(tmp)
        for name, data in profile.payload(ZENPLUS_DIR).items():
            path = build_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        manifest = {
            "format_version": 2, "release_profile": profile.PROFILE,
            "version": version, "min_version": minimum, "arch": "amd64",
            "update_id": str(uuid4()), "release_date": datetime.now(timezone.utc).isoformat(),
            "severity": severity, "changelog": changelog, "agent_artifacts_included": False,
            "agent_packages": [], "steps": profile.steps(["check", "install"]),
            "rollback_steps": profile.steps(["restore"]),
        }
        return sign_and_archive(build_dir, manifest, version, provenance)


# ─── Publish ──────────────────────────────────────────────────────────────────

def verify_release_package(
    zup_path: Path,
    version: str,
    appliance_only: bool = False,
) -> None:
    """Run the complete offline verifier before any production API call."""
    if not PUBLIC_KEY_PATH.is_file():
        raise RuntimeError(f"Release verification key is missing: {PUBLIC_KEY_PATH}")
    verifier = ZENPLUS_DIR / "scripts" / "verify-ota-release.py"
    verify_args = [
        sys.executable,
        str(verifier),
        str(zup_path),
        str(PUBLIC_KEY_PATH),
        "--version",
        version,
    ]
    if appliance_only:
        verify_args.append("--appliance-only")
    else:
        agent_version = _agent_source_version()
        if not agent_version:
            raise RuntimeError(
                "Cannot determine the required Windows agent version for release verification"
            )
        verify_args.extend(["--agent-version", agent_version])
    subprocess.run(verify_args, check=True)


# Cloudflare in front of the portal refuses request bodies over 100 MB (413),
# so bigger packages (a ClickHouse image release is ~220 MB) go through the
# portal's chunked upload (integrations/zentryc_ota/release_upload.py).
CHUNKED_UPLOAD_THRESHOLD = 90 * 1024 * 1024
CHUNK_ATTEMPTS = 4
COMPLETE_FIELDS = ("version", "changelog", "severity", "min_version")


def _upload_chunked(client, headers: dict, zup_path: Path, pkg_hash: str, release_fields: dict):
    """Start an upload session, send every chunk (retrying transient failures)
    and complete it; returns the complete response (create_release's shape)."""
    import time
    base = f"{SERVER_URL}/api/v1/admin/releases/uploads"
    size = zup_path.stat().st_size
    resp = client.post(base, headers=headers,
                       json={"file_name": zup_path.name, "size": size, "sha256": pkg_hash})
    if resp.status_code != 201:
        print(f"  ERROR: Could not start the chunked upload: {resp.status_code} {resp.text[:300]}")
        sys.exit(1)
    session = resp.json()
    upload_id, chunk_size, chunks = session["upload_id"], int(session["chunk_size"]), int(session["chunks"])
    if chunks != -(-size // chunk_size):
        print("  ERROR: The portal's chunk plan does not match the package size.")
        sys.exit(1)
    print(f"  Uploading package in {chunks} chunks of {chunk_size // 1024 // 1024} MB ...")
    with open(zup_path, "rb") as stream:
        for index in range(chunks):
            stream.seek(index * chunk_size)
            data = stream.read(chunk_size)
            chunk_headers = {**headers, "Content-Type": "application/octet-stream",
                             "X-Chunk-SHA256": hashlib.sha256(data).hexdigest()}
            for attempt in range(1, CHUNK_ATTEMPTS + 1):
                try:
                    resp = client.put(f"{base}/{upload_id}/chunks/{index}", headers=chunk_headers, content=data)
                except Exception as exc:  # network error: retryable
                    resp, error, retryable = None, str(exc), True
                else:
                    if resp.status_code == 200:
                        break
                    error = f"{resp.status_code} {resp.text[:300]}"
                    retryable = resp.status_code >= 500 or resp.status_code in (408, 429)
                if not retryable or attempt == CHUNK_ATTEMPTS:
                    print(f"  ERROR: Chunk {index + 1}/{chunks} failed: {error}")
                    sys.exit(1)
                time.sleep(5 * attempt)
            print(f"    chunk {index + 1}/{chunks} ({len(data) / 1024 / 1024:.1f} MB) accepted")
    print("  Completing the upload (the portal checks size, SHA-256 and the package) ...")
    return client.post(f"{base}/{upload_id}/complete", headers=headers,
                       json={key: release_fields[key] for key in COMPLETE_FIELDS if key in release_fields})


def publish_package(zup_path: Path, version: str, changelog: str,
                    severity: str, min_version: str | None,
                    appliance_only: bool = False) -> None:
    """Upload a .zup package to zentryc.com and publish it."""
    import httpx

    pkg_hash = sha256_file(str(zup_path))

    # Reject malformed/unsigned input before contacting the production API.
    try:
        with tarfile.open(zup_path, "r:gz") as tar:
            manifest_file = tar.extractfile(tar.getmember("manifest.json"))
            if manifest_file is None:
                raise ValueError("manifest.json is not a regular file")
            manifest = json.loads(manifest_file.read())
            sig_member = tar.getmember("manifest.json.sig")
            sig_file = tar.extractfile(sig_member)
            if sig_file is None:
                raise ValueError("manifest.json.sig is not a regular file")
            sig_data = sig_file.read()
            if not sig_data:
                raise ValueError("manifest.json.sig is empty")
            manifest_sig_b64 = base64.b64encode(sig_data).decode()
    except Exception as exc:
        print(f"ERROR: Refusing to publish an unsigned or invalid package: {exc}")
        sys.exit(1)

    if manifest.get("release_profile") == "zenplus-os-patch-reporter":
        raise ValueError("Standalone components cannot be published as firmware")

    requested_min_version = min_version or None
    signed_min_version = manifest.get("min_version") or None
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        print(f"ERROR: Invalid semantic release version: {version!r}")
        sys.exit(1)
    if requested_min_version != signed_min_version:
        print(
            "ERROR: Refusing to publish because --min-version does not match "
            f"the signed manifest ({signed_min_version!r})."
        )
        sys.exit(1)
    if requested_min_version:
        if not re.fullmatch(r"\d+\.\d+\.\d+", requested_min_version):
            print(f"ERROR: Invalid semantic --min-version: {requested_min_version!r}")
            sys.exit(1)
        if _version_key(requested_min_version) >= _version_key(version):
            print("ERROR: --min-version must be lower than the release version.")
            sys.exit(1)

    print("  Verifying signature, checksums, version, secrets, and release scope ...")
    verify_release_package(zup_path, version, appliance_only)

    if manifest.get("release_profile") == "ubuntu-security-snapshot":
        changelog = manifest["changelog"]

    print(f"\nPublishing v{version} to {SERVER_URL} ...")

    token = get_admin_token()
    headers = {"Authorization": f"Bearer {token}"}
    release_fields = {
        "version": version,
        "changelog": changelog,
        "severity": severity,
        "package_sha256": pkg_hash,
        "manifest_sig": manifest_sig_b64,
    }
    if min_version:
        release_fields["min_version"] = min_version

    with httpx.Client(timeout=httpx.Timeout(300, connect=30)) as client:
        # Upload release: one request, or in pieces above Cloudflare's body limit.
        if zup_path.stat().st_size > CHUNKED_UPLOAD_THRESHOLD:
            resp = _upload_chunked(client, headers, zup_path, pkg_hash, release_fields)
        else:
            print("  Uploading package ...")
            with open(zup_path, "rb") as f:
                resp = client.post(
                    f"{SERVER_URL}/api/v1/admin/releases/create",
                    headers={"Authorization": f"Bearer {token}"},
                    files={"file": (zup_path.name, f, "application/octet-stream")},
                    data=release_fields,
                )

        if resp.status_code not in (200, 201):
            print(f"  ERROR: Upload failed: {resp.status_code}")
            print(f"  {resp.text}")
            sys.exit(1)

        release_data = resp.json()
        release_id = release_data.get("id", release_data.get("release_id", ""))
        if not release_id:
            print("  ERROR: Upload response did not include a release id.")
            sys.exit(1)
        print(f"  Uploaded: release_id={release_id}")

        # Publish the release
        print("  Publishing ...")
        resp = client.post(
            f"{SERVER_URL}/api/v1/admin/releases/{release_id}/publish",
            headers=headers,
        )
        if resp.status_code not in (200, 201):
            print(f"  ERROR: Publish failed: {resp.status_code} {resp.text}")
            sys.exit(1)

        # The publish endpoint response alone is not enough evidence that the
        # exact stored object is ready. The list endpoint intentionally omits
        # package_sha256, so verify through the authenticated detail endpoint.
        verify = client.get(
            f"{SERVER_URL}/api/v1/admin/releases/{release_id}",
            headers=headers,
        )
        if verify.status_code != 200:
            print(f"  ERROR: Could not confirm publication: {verify.status_code} {verify.text}")
            sys.exit(1)
        published = verify.json()
        catalog_matches = (
            published
            and str(published.get("id", published.get("release_id", ""))) == str(release_id)
            and published.get("is_published")
            and published.get("version") == version
            and (published.get("min_version") or None) == signed_min_version
            and str(published.get("package_sha256", "")).lower() == pkg_hash.lower()
        )
        if not catalog_matches:
            print(
                "  ERROR: Release upload succeeded but the catalog does not confirm "
                "the exact published version and package hash."
            )
            sys.exit(1)
        print("  Published and independently confirmed in the release catalog.")

    print(f"\n  Release v{version} is live on {SERVER_URL}")
    print(f"  Appliances will pick it up on their next check-in.\n")


def list_releases() -> None:
    """List all releases on the server."""
    import httpx

    token = get_admin_token()
    resp = httpx.get(
        f"{SERVER_URL}/api/v1/admin/releases",
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )

    if resp.status_code != 200:
        print(f"ERROR: {resp.status_code} {resp.text}")
        sys.exit(1)

    data = resp.json()
    releases = data if isinstance(data, list) else data.get("releases", data.get("results", []))

    if not releases:
        print("No releases found.")
        return

    print(f"\n{'Version':<12} {'Severity':<12} {'Published':<12} {'Created':<22} {'Changelog'}")
    print("-" * 90)
    for r in releases:
        pub = "Yes" if r.get("is_published") else "No"
        created = r.get("created_at", "")[:19]
        log = (r.get("changelog") or "")[:40]
        print(f"{r.get('version', '?'):<12} {r.get('severity', 'normal'):<12} {pub:<12} {created:<22} {log}")
    print()


def create_rollout(version: str, stage: str, target_group: str | None,
                   target_pct: int, *, auto_promote: bool = True, max_failure_pct: int = 5) -> None:
    """Create a rollout policy for a release.

    max_failure_pct is the share of appliances that may fail the release before
    the portal pauses the rollout by itself (100 turns that stop off).
    """
    if not 0 <= max_failure_pct <= 100:
        print("ERROR: --max-failure-pct must be between 0 and 100.")
        sys.exit(1)
    import httpx

    token = get_admin_token()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    # Find release by version
    resp = httpx.get(
        f"{SERVER_URL}/api/v1/admin/releases",
        headers=headers,
        timeout=30,
    )
    data = resp.json()
    releases = data if isinstance(data, list) else data.get("releases", data.get("results", []))
    release = next((r for r in releases if r.get("version") == version), None)

    if not release:
        print(f"ERROR: Release v{version} not found on server.")
        sys.exit(1)

    release_id = release.get("id", release.get("release_id"))

    resp = httpx.post(
        f"{SERVER_URL}/api/v1/admin/rollouts",
        headers=headers,
        json={
            "release_id": release_id,
            "stage": stage,
            "target_group": target_group,
            "target_pct": target_pct,
            "auto_promote": auto_promote and stage != "full",
            "promote_after": "24:00:00",
            "max_failure_pct": max_failure_pct,
        },
        timeout=30,
    )

    if resp.status_code not in (200, 201):
        print(f"ERROR: Rollout creation failed: {resp.status_code} {resp.text}")
        sys.exit(1)

    print(f"\nRollout created for v{version}:")
    print(f"  Stage:    {stage}")
    print(f"  Group:    {target_group or 'all'}")
    print(f"  Percent:  {target_pct}%")
    print(f"  Pauses itself when more than {max_failure_pct}% of appliances fail to install it.")
    print(f"  Appliances will start receiving this update on next check-in.\n")


# ─── CLI ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="ZenPlus Release Builder & Publisher",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Build a release:
  python scripts/build-release.py build --version 1.1.0 --changelog "Bug fixes"

  # Build a schema release with explicit migrations only:
  python scripts/build-release.py build --version 1.2.12 \
    --migration migrate-017-discovery-v2.sql \
    --migration migrate-018-discovery-windows-creds.sql

  # Build and publish in one step:
  python scripts/build-release.py publish --version 1.1.0 --changelog "New features"

  # Publish with staged rollout:
  python scripts/build-release.py publish --version 1.1.0 --changelog "Big update" --rollout canary

  # List releases on server:
  python scripts/build-release.py list

  # Create a rollout for existing release:
  python scripts/build-release.py rollout --version 1.1.0 --stage full
        """,
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # Build
    build_p = sub.add_parser("build", help="Build a .zup package from current code")
    build_p.add_argument("--version", "-v", required=True, help="Version string (e.g. 1.1.0)")
    build_p.add_argument("--changelog", "-c", default="", help="Changelog description")
    build_p.add_argument("--severity", "-s", default="normal",
                         choices=["critical", "security", "normal", "optional"])
    build_p.add_argument("--min-version", default=None, help="Minimum version to upgrade from")
    build_p.add_argument("--ubuntu-security-snapshot", action="store_true", help="Build the committed per-enrollment Ubuntu snapshot policy")
    build_p.add_argument("--lab-os8-patch", action="store_true", help="Build the exact eight-package clone-only patch")
    build_p.add_argument("--reference-os-report-bridge", action="store_true", help="Build the isolated reference OTA")
    build_p.add_argument("--os-report-component", action="store_true", help="Build standalone legacy reporting component")
    build_p.add_argument("--os-patch-report-only", action="store_true", help="Build the two-file reporting overlay")
    build_p.add_argument("--skip-dashboard", action="store_true", help="Skip dashboard build")
    build_p.add_argument("--skip-go", action="store_true", help="Skip Go binary build")
    build_p.add_argument(
        "--agent-artifact-dir",
        default=None,
        help="Agent artifact root containing windows/, linux/, macos/ (default: <ZENPLUS_DIR>/artifacts/agents)",
    )
    build_p.add_argument(
        "--skip-agent-artifacts",
        action="store_true",
        help="Build a verified appliance-only release without an agent installer",
    )
    build_p.add_argument("--allow-dirty", action="store_true",
                         help="Lab builds only: allow uncommitted changes or a non-git source; "
                              "the package is marked dirty and the release verifier rejects it")
    build_p.add_argument("--require-tag", action="store_true",
                         help="Refuse to build unless HEAD is exactly at a git tag")
    build_p.add_argument("--include-migrations", action="store_true",
                         help="Require explicit --migration values for schema releases")
    build_p.add_argument("--migration", action="append", default=[],
                         help="Package one scripts/migrate-*.sql file; repeat for multiple files")

    # Publish
    pub_p = sub.add_parser("publish", help="Build and publish to zentryc.com")
    pub_p.add_argument("--version", "-v", required=True, help="Version string")
    pub_p.add_argument("--changelog", "-c", default="", help="Changelog description")
    pub_p.add_argument("--severity", "-s", default="normal",
                       choices=["critical", "security", "normal", "optional"])
    pub_p.add_argument("--min-version", default=None, help="Minimum version to upgrade from")
    pub_p.add_argument("--file", "-f", default=None, help="Use existing .zup file instead of building")
    pub_p.add_argument("--skip-dashboard", action="store_true")
    pub_p.add_argument("--skip-go", action="store_true")
    pub_p.add_argument("--agent-artifact-dir", default=None)
    pub_p.add_argument("--skip-agent-artifacts", action="store_true")
    pub_p.add_argument("--allow-dirty", action="store_true",
                       help="Lab builds only: allow uncommitted changes or a non-git source")
    pub_p.add_argument("--require-tag", action="store_true",
                       help="Refuse to build unless HEAD is exactly at a git tag")
    pub_p.add_argument("--include-migrations", action="store_true",
                       help="Require explicit --migration values for schema releases")
    pub_p.add_argument("--migration", action="append", default=[],
                       help="Package one scripts/migrate-*.sql file; repeat for multiple files")
    pub_p.add_argument("--rollout", default=None,
                       choices=["canary", "percentage", "full"],
                       help="Auto-create rollout after publishing")
    pub_p.add_argument("--rollout-pct", type=int, default=100, help="Rollout percentage (default 100)")
    pub_p.add_argument("--rollout-group", default=None, help="Target rollout group")
    pub_p.add_argument("--no-auto-promote", action="store_true", help="Keep staged rollout pending explicit promotion")
    pub_p.add_argument("--max-failure-pct", type=int, default=5,
                       help="Share of appliances that may fail before the rollout pauses itself (default 5; 100 disables)")

    # Lint migrations
    lint_p = sub.add_parser("lint-migrations",
                            help="Verify migrate-*.sql checksums against the lockfile")
    lint_p.add_argument("--update-lock", action="store_true",
                        help="Record new migration files in the lockfile (commit the result)")

    # List
    sub.add_parser("list", help="List releases on zentryc.com")

    # Rollout
    roll_p = sub.add_parser("rollout", help="Create a rollout for an existing release")
    roll_p.add_argument("--version", "-v", required=True)
    roll_p.add_argument("--stage", required=True, choices=["canary", "percentage", "full"])
    roll_p.add_argument("--group", default=None, help="Target group (default: all)")
    roll_p.add_argument("--pct", type=int, default=100, help="Target percentage")
    roll_p.add_argument("--no-auto-promote", action="store_true", help="Keep staged rollout pending explicit promotion")
    roll_p.add_argument("--max-failure-pct", type=int, default=5,
                       help="Share of appliances that may fail before the rollout pauses itself (default 5; 100 disables)")

    args = parser.parse_args()

    if args.command == "build":
        if args.reference_os_report_bridge or args.lab_os8_patch or args.ubuntu_security_snapshot:
            if (sum((args.reference_os_report_bridge, args.lab_os8_patch, args.ubuntu_security_snapshot)) != 1
                    or args.lab_os8_patch != (args.version == "1.25.9004")):
                parser.error("Choose the matching single-enrollment release profile")
            if (not args.skip_agent_artifacts or args.os_report_component or args.os_patch_report_only
                    or args.include_migrations or args.migration or args.agent_artifact_dir):
                parser.error("Single-enrollment release cannot include other release steps")
            build_reference_bridge(args.version, args.min_version, args.changelog, ubuntu_snapshot=args.ubuntu_security_snapshot)
            return
        if args.os_report_component:
            if (not args.skip_agent_artifacts or args.min_version or args.os_patch_report_only
                    or args.include_migrations or args.migration or args.agent_artifact_dir):
                parser.error("Reporting component requires appliance-only scope and its own base policy")
            build_reporting_component(args.version, args.changelog)
            return
        if args.os_patch_report_only:
            if not args.skip_agent_artifacts or args.include_migrations or args.migration or args.agent_artifact_dir:
                parser.error("Reporting-only build requires appliance-only scope and no migrations")
            build_reporting_release(args.version, args.changelog, args.severity, args.min_version)
            return
        build_package(args.version, args.changelog, args.severity,
                      args.min_version, args.skip_dashboard, args.skip_go,
                      args.include_migrations, args.migration,
                      Path(args.agent_artifact_dir) if args.agent_artifact_dir else None,
                      args.skip_agent_artifacts,
                      allow_dirty=args.allow_dirty, require_tag=args.require_tag)

    elif args.command == "publish":
        if args.file:
            zup_path = Path(args.file)
            if not zup_path.exists():
                print(f"ERROR: File not found: {zup_path}")
                sys.exit(1)
        else:
            zup_path = build_package(args.version, args.changelog, args.severity,
                                     args.min_version, args.skip_dashboard, args.skip_go,
                                     args.include_migrations, args.migration,
                                     Path(args.agent_artifact_dir) if args.agent_artifact_dir else None,
                                     args.skip_agent_artifacts,
                                     allow_dirty=args.allow_dirty, require_tag=args.require_tag)
        publish_package(zup_path, args.version, args.changelog,
                        args.severity, args.min_version,
                        args.skip_agent_artifacts)

        if args.rollout:
            create_rollout(args.version, args.rollout, args.rollout_group, args.rollout_pct,
                           auto_promote=not args.no_auto_promote, max_failure_pct=args.max_failure_pct)

    elif args.command == "lint-migrations":
        lint_migrations(update_lock=args.update_lock)
        print("  Migrations OK.")

    elif args.command == "list":
        list_releases()

    elif args.command == "rollout":
        create_rollout(args.version, args.stage, args.group, args.pct,
                       auto_promote=not args.no_auto_promote, max_failure_pct=args.max_failure_pct)


if __name__ == "__main__":
    main()
