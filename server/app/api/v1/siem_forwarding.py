"""SIEM forwarding settings (docs/siem-forwarding.md, app.services.siem_forwarding).

Administrator only, reading included: a destination receives alerts and
security events, and its token is a credential. Every change, and every test
send, is written to the audit log first; one whose audit entry cannot be
stored is refused. The token is never returned (``token_set``).
"""
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import require_admin_user
from app.models.user import User
from app.services import siem_forwarding as sf
from app.services.audit_service import AuditUnavailable, write_audit_log

router = APIRouter(prefix="/system/siem-forwarding", tags=["SIEM forwarding"])

_AUDIT_UNAVAILABLE = "The change was not saved because it could not be recorded in the audit log. Try again."


class SiemForwardingIn(BaseModel):
    destinations: list[dict[str, Any]] = Field(default_factory=list, max_length=sf.MAX_DESTINATIONS)


@router.get("")
async def get_siem_forwarding(db: AsyncSession = Depends(get_db), user: User = Depends(require_admin_user)):
    return await sf.state(db)


@router.put("")
async def put_siem_forwarding(data: SiemForwardingIn, db: AsyncSession = Depends(get_db),
                              user: User = Depends(require_admin_user)):
    await sf.lock_config(db)
    before = await sf.load_destinations(db)
    existing = {r["id"]: r for r in before}
    try:
        dests = sf.validated_destinations(data.destinations, existing)
        after = await sf.save_destinations(db, dests, existing)
    except sf.SiemConfigError as exc:
        await db.rollback()
        raise HTTPException(422, {"message": str(exc), "field": exc.field}) from None
    token_changed = sorted(d["name"] for d in dests if d["token"] is not None)
    try:
        await write_audit_log(db, actor=user, action="siem_forwarding.update", resource_type="siem_forwarding",
                              resource_id="destinations",
                              metadata={"before": [sf.audit_view(r) for r in before],
                                        "after": [sf.audit_view(r) for r in after],
                                        "token_changed": token_changed},
                              required=True)
    except AuditUnavailable:
        await db.rollback()
        sf.invalidate_cache()
        raise HTTPException(503, _AUDIT_UNAVAILABLE) from None
    await db.commit()
    sf.invalidate_cache()
    return await sf.state(db)


@router.post("/{destination_id}/test")
async def test_siem_destination(destination_id: str, db: AsyncSession = Depends(get_db),
                                user: User = Depends(require_admin_user)):
    """Sends one test record now (also to a disabled destination) and says
    whether the receiver took it; the error names no address or token."""
    row = next((r for r in await sf.load_destinations(db) if r["id"] == destination_id), None)
    if row is None:
        raise HTTPException(404, "Destination not found")
    try:
        await write_audit_log(db, actor=user, action="siem_forwarding.test", resource_type="siem_forwarding",
                              resource_id=destination_id, metadata={"name": row["name"], "type": row["kind"]},
                              required=True)
    except AuditUnavailable:
        await db.rollback()
        raise HTTPException(503, "The test was not sent because it could not be recorded in the audit log.") from None
    await db.commit()
    try:
        return await sf.send_test(db, destination_id)
    except LookupError:
        raise HTTPException(404, "Destination not found") from None
