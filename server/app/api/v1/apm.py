"""Application Monitoring (APM) control plane.

Ingest-key lifecycle (zpi_ for SDK, zpr_ for RUM), enrollment tokens, and the
shared ingest-key authentication used by the OTLP receiver (apm_ingest.py).

Mounted under /api/v1 (prefix "/apm"). High-volume telemetry never touches these
endpoints — they manage Postgres config/registry rows only.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
import uuid
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client_ip import client_ip
from app.core.crypto import decrypt, encrypt
from app.core.database import get_db
from app.core.security import get_current_user, require_permission
from app.models.user import User
from app.services.audit_service import write_audit_log

router = APIRouter(prefix="/apm", tags=["APM control plane"])

SDK_KEY_PREFIX = "zpi_"   # zenplus APM ingest key (SDK/Collector)
RUM_KEY_PREFIX = "zpr_"   # zenplus RUM ingest key (browser)
KindT = Literal["sdk", "rum"]


# ── crypto helpers (forked from agents.py) ───────────────────────────────────

def _sha256(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _new_ingest_key(kind: KindT) -> tuple[str, str, str]:
    """Return (plaintext, sha256_hash, display_prefix)."""
    prefix = RUM_KEY_PREFIX if kind == "rum" else SDK_KEY_PREFIX
    raw = prefix + secrets.token_urlsafe(32)
    return raw, _sha256(raw), raw[:12]


def _strip_bearer(value: Optional[str]) -> str:
    if not value:
        return ""
    if value.lower().startswith("bearer "):
        return value[7:].strip()
    return value.strip()


def _client_ip(request: Request) -> Optional[str]:
    return client_ip(request)


# ── shared ingest-key authentication (read-through cache, 30s TTL) ───────────

_KEY_CACHE: dict[str, tuple[float, dict]] = {}
_KEY_CACHE_TTL = 30.0

# `last_used_at` is what tells an operator a key is live vs. abandoned, but the
# ingest path runs per batch — writing it on every call would put a Postgres
# UPDATE in front of the hot loop. Stamp it at most once per key per interval.
_LAST_USED_TTL = 60.0
_LAST_USED_SEEN: dict[str, float] = {}


def invalidate_ingest_key_cache() -> None:
    _KEY_CACHE.clear()
    _LAST_USED_SEEN.clear()


async def _touch_last_used(db: AsyncSession, key_id, key_hash: str) -> None:
    """Best-effort `last_used_at` stamp, throttled to one write per minute."""
    now = time.monotonic()
    if _LAST_USED_SEEN.get(key_hash, 0.0) > now:
        return
    _LAST_USED_SEEN[key_hash] = now + _LAST_USED_TTL
    try:
        await db.execute(
            text("UPDATE apm_ingest_keys SET last_used_at = NOW() WHERE id = :id"),
            {"id": key_id},
        )
        await db.commit()
    except Exception:  # never fail an ingest because bookkeeping failed
        await db.rollback()


async def authenticate_ingest_key(
    bearer: str, db: AsyncSession, *, kind: Optional[KindT] = None
) -> dict:
    """Validate an ingest key (constant-time hash compare) and return its row.

    Raises HTTPException(401) on any failure. Caches valid lookups for 30s so the
    hot ingest path does not hit Postgres on every batch.
    """
    token = _strip_bearer(bearer)
    if not token or not (token.startswith(SDK_KEY_PREFIX) or token.startswith(RUM_KEY_PREFIX)):
        raise HTTPException(401, "Missing or malformed APM ingest key")

    key_hash = _sha256(token)
    now = time.monotonic()
    cached = _KEY_CACHE.get(key_hash)
    if cached and cached[0] > now:
        row = cached[1]
    else:
        rec = (await db.execute(
            text(
                """
                SELECT k.id, k.kind, k.key_hash, k.enabled, k.revoked_at,
                       k.env_id, e.name AS env_name, k.origin_allowlist,
                       k.application_id, k.rum_options
                FROM apm_ingest_keys k
                LEFT JOIN apm_environments e ON e.id = k.env_id
                WHERE k.key_hash = :h
                """
            ),
            {"h": key_hash},
        )).mappings().first()
        if not rec:
            raise HTTPException(401, "Invalid APM ingest key")
        # constant-time confirm (defence-in-depth; the SELECT already matched)
        if not hmac.compare_digest(key_hash, str(rec["key_hash"])):
            raise HTTPException(401, "Invalid APM ingest key")
        if rec["revoked_at"] is not None or not rec["enabled"]:
            raise HTTPException(401, "APM ingest key revoked or disabled")
        row = dict(rec)
        _KEY_CACHE[key_hash] = (now + _KEY_CACHE_TTL, row)

    if kind is not None and row["kind"] != kind:
        raise HTTPException(401, f"Ingest key is not of kind '{kind}'")
    await _touch_last_used(db, row["id"], key_hash)
    return row


# ── schemas ──────────────────────────────────────────────────────────────────

class RumRouteRule(BaseModel):
    """One view-name grouping rule: a path glob and the route name it maps to.

    ``*`` matches one path segment, ``**`` the rest of the path. Rules run at
    intake after identifier scrubbing, first match wins.
    """
    match: str = Field(..., min_length=1, max_length=512, pattern=r"^/")
    name: str = Field(..., min_length=1, max_length=512, pattern=r"^/")


class RumSdkOptions(BaseModel):
    """Browser RUM snippet settings.

    Persisted alongside the key so the install tag can be regenerated exactly; without
    them a lost snippet could only be rebuilt by guessing the sampling and privacy
    settings it was originally issued with.
    """
    service_name: str = Field(..., min_length=1, max_length=255)
    version: str = Field(default="", max_length=64)
    sample_rate_percent: int = Field(default=100, ge=1, le=100)
    # Optional, coarse geometry only. The SDK requires separate runtime consent.
    replay_sample_rate_percent: int = Field(default=0, ge=0, le=100)
    track_actions: bool = True
    track_long_tasks: bool = True
    consent: Literal["granted", "pending"] = "granted"
    privacy: Literal["mask-user-input", "strict"] = "mask-user-input"
    # Per-application route grouping applied at intake (see services/rum_routes.py).
    route_rules: list[RumRouteRule] = Field(default_factory=list, max_length=50)


class IngestKeyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    kind: KindT = "sdk"
    env: Optional[str] = Field(default=None, max_length=64)
    origin_allowlist: list[str] = Field(default_factory=list)
    # Optional for backwards compatibility.  New browser keys should normally
    # bind to one application so a leaked public key cannot poison a different
    # application's data while presenting a forged Origin header.
    application_id: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
    )
    rum_options: Optional[RumSdkOptions] = None


class IngestKeyUpdate(BaseModel):
    """Editable fields. Kind is immutable — it determines the key's trust model."""
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    env: Optional[str] = Field(default=None, max_length=64)
    origin_allowlist: Optional[list[str]] = None
    application_id: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
    )
    rum_options: Optional[RumSdkOptions] = None


class IngestKeyResponse(BaseModel):
    id: uuid.UUID
    name: str
    kind: KindT
    key_prefix: str
    env: Optional[str] = None
    origin_allowlist: list[str] = []
    application_id: Optional[str] = None
    enabled: bool
    last_used_at: Optional[datetime] = None
    collection: dict[str, str] | None = None
    revoked_at: Optional[datetime] = None
    created_at: datetime
    rum_options: Optional[RumSdkOptions] = None
    # Whether the plaintext can still be revealed (public RUM keys only).
    key_recoverable: bool = False


class IngestKeyCreated(IngestKeyResponse):
    key: str  # plaintext — for secret sdk keys this is the only time it is shown


class IngestKeyRevealed(BaseModel):
    id: uuid.UUID
    key: str


class EnrollmentTokenCreate(BaseModel):
    kind: KindT = "sdk"
    env: Optional[str] = None
    max_uses: int = Field(default=1, ge=1, le=100)
    expires_in_hours: Optional[int] = Field(default=720, ge=1, le=8760)


class EnrollmentTokenResponse(BaseModel):
    id: uuid.UUID
    token_prefix: str
    kind: KindT
    env: Optional[str] = None
    max_uses: int
    uses: int
    expires_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    created_at: datetime


class EnvironmentResponse(BaseModel):
    id: uuid.UUID
    name: str
    retention_days_raw: int
    sampling_target_tps: int


# ── helpers ──────────────────────────────────────────────────────────────────

async def _resolve_env_id(db: AsyncSession, env: Optional[str]) -> Optional[uuid.UUID]:
    if not env:
        return None
    row = (await db.execute(
        text("SELECT id FROM apm_environments WHERE name = :n"), {"n": env}
    )).first()
    if not row:
        raise HTTPException(400, f"Unknown APM environment '{env}'")
    return row[0]


def _validate_rum_origins(origins: list[str]) -> None:
    """Reject anything but an exact http(s) origin — a path or wildcard would widen the
    allowlist beyond what the browser actually sends in the Origin header."""
    from urllib.parse import urlsplit
    for origin in origins:
        try:
            parsed = urlsplit(origin)
            invalid = (parsed.scheme not in {"http", "https"} or not parsed.hostname
                       or parsed.username is not None or parsed.password is not None
                       or parsed.path not in {"", "/"} or parsed.query
                       or parsed.fragment or "*" in origin)
        except (TypeError, ValueError):
            invalid = True
        if invalid:
            raise HTTPException(400, f"Invalid RUM origin '{origin}'; use an exact http(s) origin without a path or wildcard")


def _key_row_to_response(r: dict) -> IngestKeyResponse:
    raw_options = r.get("rum_options")
    options: Optional[RumSdkOptions] = None
    if raw_options:
        try:
            options = RumSdkOptions(**raw_options)
        except Exception:
            # Settings written by an older build may not satisfy today's model; the key
            # itself is still valid, so degrade to "no stored snippet" rather than 500.
            options = None
    return IngestKeyResponse(
        id=r["id"], name=r["name"], kind=r["kind"], key_prefix=r["key_prefix"],
        env=r.get("env_name"), origin_allowlist=list(r.get("origin_allowlist") or []),
        application_id=r.get("application_id"),
        enabled=r["enabled"], last_used_at=r.get("last_used_at"),
        revoked_at=r.get("revoked_at"), created_at=r["created_at"],
        rum_options=options,
        key_recoverable=r["kind"] == "rum" and r.get("key_cipher") is not None,
    )


# ── environments ─────────────────────────────────────────────────────────────

@router.get("/environments", response_model=list[EnvironmentResponse])
async def list_environments(
    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
):
    rows = (await db.execute(text(
        "SELECT id, name, retention_days_raw, sampling_target_tps FROM apm_environments ORDER BY name"
    ))).mappings().all()
    return [EnvironmentResponse(**dict(r)) for r in rows]


# ── ingest keys ──────────────────────────────────────────────────────────────

@router.get("/ingest-keys", response_model=list[IngestKeyResponse])
async def list_ingest_keys(
    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
):
    rows = (await db.execute(text(
        """
        SELECT k.*, e.name AS env_name
        FROM apm_ingest_keys k LEFT JOIN apm_environments e ON e.id = k.env_id
        ORDER BY k.created_at DESC
        """
    ))).mappings().all()
    from app.api.v1.rum import collection_evidence
    keys = [_key_row_to_response(dict(r)) for r in rows]
    await collection_evidence(keys)
    return keys


@router.post("/ingest-keys", response_model=IngestKeyCreated, status_code=201)
async def create_ingest_key(
    body: IngestKeyCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("apm.manage")),
):
    if body.kind == "rum":
        if not body.application_id:
            raise HTTPException(400, "New browser RUM keys require an application_id binding")
        if not body.origin_allowlist:
            raise HTTPException(400, "Browser RUM keys require at least one allowed origin")
        _validate_rum_origins(body.origin_allowlist)
    elif body.origin_allowlist or body.application_id:
        raise HTTPException(400, "Origin allowlists and application binding are only valid for browser RUM keys")
    plaintext, key_hash, key_prefix = _new_ingest_key(body.kind)
    env_id = await _resolve_env_id(db, body.env)
    import json
    # A public browser key is recoverable so its snippet can be re-read; a secret
    # collector key is never stored in any reversible form.
    key_cipher = encrypt(plaintext) if body.kind == "rum" else None
    rum_options = (
        json.dumps(body.rum_options.model_dump()) if body.kind == "rum" and body.rum_options else None
    )
    row = (await db.execute(
        text(
            """
            INSERT INTO apm_ingest_keys (name, kind, key_hash, key_prefix, env_id,
                                         origin_allowlist, application_id, created_by,
                                         key_cipher, rum_options)
            VALUES (:name, :kind, :hash, :prefix, :env_id,
                    CAST(:origins AS jsonb), :application_id, :uid,
                    :key_cipher, CAST(:rum_options AS jsonb))
            RETURNING id, name, kind, key_prefix, enabled, last_used_at,
                      revoked_at, created_at, origin_allowlist, key_cipher, rum_options
            """
        ),
        {
            "name": body.name, "kind": body.kind, "hash": key_hash,
            "prefix": key_prefix, "env_id": env_id,
            "origins": json.dumps(body.origin_allowlist),
            "application_id": body.application_id,
            "uid": getattr(user, "id", None),
            "key_cipher": key_cipher,
            "rum_options": rum_options,
        },
    )).mappings().first()
    await db.commit()
    invalidate_ingest_key_cache()
    resp = _key_row_to_response({**dict(row), "env_name": body.env,
                                 "application_id": body.application_id})
    await write_audit_log(
        db, actor=user, action="apm.ingest_key.create",
        resource_type="apm_ingest_key", resource_id=str(row["id"]),
        metadata={"name": body.name, "kind": body.kind, "env": body.env,
                  "key_prefix": key_prefix, "application_id": body.application_id},
    )
    await db.commit()
    return IngestKeyCreated(**resp.model_dump(), key=plaintext)


@router.get("/ingest-keys/{key_id}/reveal", response_model=IngestKeyRevealed)
async def reveal_ingest_key(
    key_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("apm.manage")),
):
    """Return the plaintext of a public browser RUM key.

    Only RUM keys can be revealed. They are public by construction — served inside every
    page's HTML and readable by any visitor — so what protects the tenant is the exact
    origin allowlist and application binding, not the key's secrecy. Secret collector
    keys are stored as a hash alone and are genuinely unrecoverable.
    """
    row = (await db.execute(
        text("SELECT id, name, kind, key_cipher FROM apm_ingest_keys WHERE id = :id"),
        {"id": key_id},
    )).mappings().first()
    if not row:
        raise HTTPException(404, "Ingest key not found")
    if row["kind"] != "rum":
        raise HTTPException(
            400,
            "Secret collector keys are stored only as a hash and cannot be shown again. "
            "Create a replacement key and revoke this one.",
        )
    if row["key_cipher"] is None:
        raise HTTPException(
            400,
            "This key was issued before keys were stored recoverably. "
            "Create a replacement key and revoke this one.",
        )
    plaintext = decrypt(row["key_cipher"])
    if not plaintext:
        raise HTTPException(500, "Stored key could not be decrypted")
    await write_audit_log(
        db, actor=user, action="apm.ingest_key.reveal",
        resource_type="apm_ingest_key", resource_id=str(row["id"]),
        metadata={"name": row["name"], "kind": row["kind"]},
    )
    await db.commit()
    return IngestKeyRevealed(id=row["id"], key=plaintext)


@router.patch("/ingest-keys/{key_id}", response_model=IngestKeyResponse)
async def update_ingest_key(
    key_id: uuid.UUID,
    body: IngestKeyUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("apm.manage")),
):
    """Edit a key's scope and snippet settings in place.

    Without this, widening an origin allowlist meant revoking the key and redeploying
    the snippet on every page.
    """
    import json
    row = (await db.execute(
        text("SELECT id, name, kind, revoked_at, application_id, origin_allowlist "
             "FROM apm_ingest_keys WHERE id = :id"),
        {"id": key_id},
    )).mappings().first()
    if not row:
        raise HTTPException(404, "Ingest key not found")
    if row["revoked_at"] is not None:
        raise HTTPException(400, "A revoked key cannot be edited")

    is_rum = row["kind"] == "rum"
    if not is_rum and (body.origin_allowlist is not None or body.application_id is not None
                       or body.rum_options is not None):
        raise HTTPException(400, "Origin allowlists, application binding and RUM options are only valid for browser RUM keys")

    if body.origin_allowlist is not None:
        if not body.origin_allowlist:
            raise HTTPException(400, "Browser RUM keys require at least one allowed origin")
        _validate_rum_origins(body.origin_allowlist)

    sets: list[str] = []
    params: dict = {"id": key_id}
    if body.name is not None:
        sets.append("name = :name")
        params["name"] = body.name
    if body.env is not None:
        sets.append("env_id = :env_id")
        params["env_id"] = await _resolve_env_id(db, body.env)
    if body.origin_allowlist is not None:
        sets.append("origin_allowlist = CAST(:origins AS jsonb)")
        params["origins"] = json.dumps(body.origin_allowlist)
    if body.application_id is not None:
        sets.append("application_id = :application_id")
        params["application_id"] = body.application_id
    if body.rum_options is not None:
        sets.append("rum_options = CAST(:rum_options AS jsonb)")
        params["rum_options"] = json.dumps(body.rum_options.model_dump())
    if not sets:
        raise HTTPException(400, "No changes supplied")

    updated = (await db.execute(
        text(f"UPDATE apm_ingest_keys SET {', '.join(sets)} WHERE id = :id RETURNING *"),
        params,
    )).mappings().first()
    await db.commit()
    # Origin and application binding are enforced from the cached key record.
    invalidate_ingest_key_cache()

    env_name = (await db.execute(
        text("SELECT name FROM apm_environments WHERE id = :e"),
        {"e": updated["env_id"]},
    )).scalar() if updated["env_id"] else None

    await write_audit_log(
        db, actor=user, action="apm.ingest_key.update",
        resource_type="apm_ingest_key", resource_id=str(key_id),
        metadata={"changed": sorted(body.model_dump(exclude_none=True).keys())},
    )
    await db.commit()
    return _key_row_to_response({**dict(updated), "env_name": env_name})


@router.delete("/ingest-keys/{key_id}", status_code=204)
async def revoke_ingest_key(
    key_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("apm.manage")),
):
    res = await db.execute(
        text("UPDATE apm_ingest_keys SET revoked_at = NOW(), enabled = FALSE "
             "WHERE id = :id AND revoked_at IS NULL"),
        {"id": key_id},
    )
    await db.commit()
    invalidate_ingest_key_cache()
    if res.rowcount == 0:
        raise HTTPException(404, "Ingest key not found or already revoked")
    await write_audit_log(
        db, actor=user, action="apm.ingest_key.revoke",
        resource_type="apm_ingest_key", resource_id=str(key_id),
    )
    await db.commit()
    return None


# ── enrollment tokens (mirror agent_enrollment_tokens) ───────────────────────

@router.get("/enrollment-tokens", response_model=list[EnrollmentTokenResponse])
async def list_enrollment_tokens(
    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
):
    rows = (await db.execute(text(
        """
        SELECT t.*, e.name AS env_name
        FROM apm_enrollment_tokens t LEFT JOIN apm_environments e ON e.id = t.env_id
        ORDER BY t.created_at DESC
        """
    ))).mappings().all()
    return [
        EnrollmentTokenResponse(
            id=r["id"], token_prefix=r["token_prefix"], kind=r["kind"],
            env=r.get("env_name"), max_uses=r["max_uses"], uses=r["uses"],
            expires_at=r["expires_at"], revoked_at=r["revoked_at"], created_at=r["created_at"],
        )
        for r in rows
    ]


class EnrollmentTokenCreated(EnrollmentTokenResponse):
    token: str  # plaintext — shown ONCE


@router.post("/enrollment-tokens", response_model=EnrollmentTokenCreated, status_code=201)
async def create_enrollment_token(
    body: EnrollmentTokenCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("apm.manage")),
):
    prefix = RUM_KEY_PREFIX if body.kind == "rum" else SDK_KEY_PREFIX
    raw = prefix + "enroll_" + secrets.token_urlsafe(24)
    token_hash, token_prefix = _sha256(raw), raw[:12]
    env_id = await _resolve_env_id(db, body.env)
    expires = (
        text("NOW() + (:h || ' hours')::interval") if body.expires_in_hours else None
    )
    row = (await db.execute(
        text(
            f"""
            INSERT INTO apm_enrollment_tokens (token_hash, token_prefix, kind, env_id,
                                               max_uses, expires_at)
            VALUES (:hash, :prefix, :kind, :env_id, :max_uses,
                    {"NOW() + (:eh || ' hours')::interval" if body.expires_in_hours else "NULL"})
            RETURNING id, token_prefix, kind, max_uses, uses, expires_at, revoked_at, created_at
            """
        ),
        {
            "hash": token_hash, "prefix": token_prefix, "kind": body.kind,
            "env_id": env_id, "max_uses": body.max_uses,
            **({"eh": str(body.expires_in_hours)} if body.expires_in_hours else {}),
        },
    )).mappings().first()
    await db.commit()
    await write_audit_log(
        db, actor=user, action="apm.enrollment_token.create",
        resource_type="apm_enrollment_token", resource_id=str(row["id"]),
        metadata={"kind": body.kind, "env": body.env,
                  "max_uses": body.max_uses, "expires_in_hours": body.expires_in_hours},
    )
    await db.commit()
    return EnrollmentTokenCreated(
        id=row["id"], token_prefix=row["token_prefix"], kind=row["kind"], env=body.env,
        max_uses=row["max_uses"], uses=row["uses"], expires_at=row["expires_at"],
        revoked_at=row["revoked_at"], created_at=row["created_at"], token=raw,
    )


@router.delete("/enrollment-tokens/{token_id}", status_code=204)
async def revoke_enrollment_token(
    token_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission("apm.manage")),
):
    res = await db.execute(
        text("UPDATE apm_enrollment_tokens SET revoked_at = NOW() "
             "WHERE id = :id AND revoked_at IS NULL"),
        {"id": token_id},
    )
    await db.commit()
    if res.rowcount == 0:
        raise HTTPException(404, "Enrollment token not found or already revoked")
    await write_audit_log(
        db, actor=user, action="apm.enrollment_token.revoke",
        resource_type="apm_enrollment_token", resource_id=str(token_id),
    )
    await db.commit()
    return None


# ── Data quality (ingest health, service freshness, agent forwarders) ────────

def supporting_runtime(row: dict) -> bool:
    for field in ("windows_service", "service_name_guess", "configured_service_name"):
        name = str(row.get(field) or "").strip().lower()
        if name in {"azure devops agent", "azure pipelines agent", "agent.listener.exe", "agent.worker.exe",
                    "msiserver", "msiexec", "msiexec.exe", "windows installer", "agent.listener",
                    "agent.worker", "agentservice"} or name.startswith(("vstsagent.", "vsoagent.")):
            return True
    return False


def _forwarder_issues(forwarders: list[dict]) -> list[str]:
    active = [f for f in forwarders if f.get("enabled") and f.get("agent_status") != "disabled"]
    current = [f for f in active if f.get("fresh")]
    issues = []
    for label, affected in (
        ("Agent heartbeat stale or offline", [f for f in active if not f.get("fresh")]),
        ("Gateway unhealthy", [f for f in current if f.get("gateway_healthy") is False]),
        ("Gateway health unknown", [f for f in current if f.get("gateway_healthy") is None]),
        ("Telemetry export failure", [f for f in current if f.get("export_errors_1m")]),
        ("Application instrumentation failure", [f for f in current if f.get("failed")]),
        ("No verified incoming application transactions in 15 minutes",
         [f for f in active if not f.get("receiving_apps")]),
    ):
        if affected:
            names = ", ".join(f.get("hostname") or "Unnamed agent" for f in affected[:5])
            more = f" and {len(affected) - 5} more" if len(affected) > 5 else ""
            issues.append(f"{label} — {names}{more}")
    return issues


@router.get("/data-quality")
async def data_quality(
    hours: int = 24,
    include_disabled: bool = False,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Monitor the *quality* of ingested APM data: cluster-wide ingest
    counters (accepted / rejected / clock-skewed / dropped, persisted across
    restarts), per-service reporting freshness, and the health of agent-side
    APM forwarders. This is how operators catch unacceptable data — skewed
    clocks, silently dying producers, flush failures — before it corrupts
    dashboards."""
    import asyncio as _asyncio
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz

    hours = max(1, min(hours, 720))

    def _ingest() -> dict:
        from app.core.database import get_ch_client
        since = (_dt.now(_tz.utc) - _td(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
        client = get_ch_client()
        totals = client.query(
            "SELECT sum(accepted), sum(rejected), sum(dropped), sum(skewed), sum(flushes) "
            "FROM zenplus.apm_ingest_stats WHERE timestamp >= %(s)s",
            parameters={"s": since},
        ).result_rows[0]
        series = client.query(
            "SELECT toStartOfInterval(timestamp, INTERVAL 300 SECOND) AS t, "
            "       sum(accepted), sum(rejected) + sum(skewed), sum(dropped) "
            "FROM zenplus.apm_ingest_stats WHERE timestamp >= %(s)s "
            "GROUP BY t ORDER BY t",
            parameters={"s": since},
        ).result_rows
        accepted = int(totals[0] or 0)
        rejected = int(totals[1] or 0)
        return {
            "accepted": accepted, "rejected": rejected,
            "dropped": int(totals[2] or 0), "skewed": int(totals[3] or 0),
            "flushes": int(totals[4] or 0),
            "reject_rate": round(rejected / (accepted + rejected), 5)
                           if (accepted + rejected) else 0.0,
            "series": [{"t": r[0].isoformat(), "accepted": int(r[1]),
                        "rejected": int(r[2]), "dropped": int(r[3])} for r in series],
        }

    ingest = await _asyncio.to_thread(_ingest)

    # Live queue depth for THIS worker (indicative; counters above are global).
    from app.api.v1 import apm_ingest as _ingest_mod
    ingest["queue_depth"] = _ingest_mod._queue.qsize() if _ingest_mod._queue else None

    def recent_storage():
        from app.core.database import get_ch_client
        return get_ch_client().query("""
            SELECT service_name, env, count(), countIf(span_kind_str IN ('SERVER', 'CONSUMER')),
                   max(timestamp), maxIfOrNull(timestamp, span_kind_str IN ('SERVER','CONSUMER'))
            FROM zenplus.apm_spans
            WHERE timestamp >= now() - INTERVAL 15 MINUTE AND timestamp <= now64(9)
            GROUP BY service_name, env ORDER BY count() DESC LIMIT 10000
        """).result_rows

    stored = await _asyncio.to_thread(recent_storage)
    counts = {(name, env): (n, incoming) for name, env, n, incoming, *_ in stored}
    recent = {(name, env): last_incoming.replace(tzinfo=_tz.utc) for name, env, _, _, _, last_incoming in stored
              if last_incoming}
    services = [
        {
            "name": r["name"], "env": r["env"], "health": r["health"],
            "spans_15m": counts.get((r["name"], r["env"]), (0, 0))[0],
            "transactions_15m": counts.get((r["name"], r["env"]), (0, 0))[1],
            "last_seen_at": recent.get((r["name"], r["env"]), r["last_seen_at"]),
            "registry_refreshed_at": r["registry_refreshed_at"],
            "silent_for_s": int((_dt.now(_tz.utc) - recent[(r["name"], r["env"])]).total_seconds())
                            if (r["name"], r["env"]) in recent else
                            int(r["silent_s"]) if r["silent_s"] is not None else None,
            "reporting": counts.get((r["name"], r["env"]), (0, 0))[1] > 0,
        }
        for r in (await db.execute(text("""
            SELECT s.name, e.name AS env, s.health, s.registry_refreshed_at,
                   CASE WHEN registry_refreshed_at IS NOT NULL THEN s.last_seen_at END AS last_seen_at,
                   CASE WHEN registry_refreshed_at IS NOT NULL THEN EXTRACT(EPOCH FROM (NOW() - s.last_seen_at)) END AS silent_s
            FROM apm_services s LEFT JOIN apm_environments e ON s.env_id = e.id ORDER BY last_seen_at DESC NULLS LAST
        """))).mappings().all()
    ]

    forwarders = [
        {
            "agent_id": str(r["id"]), "hostname": r["hostname"],
            "gateway_healthy": ((r["apm_status"] or {}).get("gateway") or {}).get("healthy")
                               if r["fresh"] else None,
            "fresh": bool(r["fresh"]),
            "agent_status": r["status"], "clock_skew_s": r["clock_skew_s"],
            **{k: (r["apm_status"] or {}).get(k) for k in
               ("enabled", "failed", "discovered", "instrumented", "spans_forwarded_1m", "export_errors_1m",
                "spool_depth_spans", "dropped_spans_total", "last_error")},
        }
        for r in (await db.execute(text("""
            SELECT id, hostname, status, clock_skew_s, apm_status,
                   status = 'online' AND last_heartbeat_at >= NOW() - INTERVAL '5 minutes' AS fresh
            FROM agents WHERE apm_status IS NOT NULL
              AND (:all_agents OR (status <> 'disabled' AND apm_status->>'enabled' = 'true'))
            ORDER BY hostname
        """), {"all_agents": include_disabled})).mappings().all()
    ]

    # Attribute requests only to a credential-bound, mapped runtime.
    from app.api.v1.apm_agents import list_agent_processes
    inventory = await list_agent_processes(server_id=None, active_hours=24, db=db, user=user)
    verified = {}
    for process in inventory:
        if process["telemetry_status"] != "receiving" or not process["transactions_15m"]:
            continue
        if supporting_runtime(process):
            continue
        verified.setdefault(str(process["agent_id"]), set()).add(
            (process["configured_service_name"], process["configured_environment"]))
    for agent in forwarders:
        agent["receiving_apps"] = len(verified.get(agent["agent_id"], ()))

    silent = sum(1 for s in services if not s["reporting"])
    issues = []
    if not stored:
        issues.append("No spans stored in the last 15 minutes")
    elif not any(row[3] for row in stored):
        issues.append("No incoming requests or consumer transactions in the last 15 minutes")
    issues.extend(_forwarder_issues(forwarders))
    if ingest["dropped"]:
        issues.append(f"{ingest['dropped']} span(s) dropped on ClickHouse flush failures")
    if ingest["skewed"]:
        issues.append(f"{ingest['skewed']} span(s) rejected for clock skew")
    if silent:
        issues.append(f"{silent} registered service(s) with no incoming transactions in 15 minutes")
    return {
        "ingest": ingest,
        "services": services,
        "agent_forwarders": forwarders,
        "stored": [{"service": name, "env": env, "spans": n, "transactions": incoming,
                    "last_stored": last.isoformat()} for name, env, n, incoming, last, _ in stored],
        "health": "issues" if issues else "ok",
        "issues": issues,
    }
