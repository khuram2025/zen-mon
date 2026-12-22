"""Settings -> System status: restart (reboot) the appliance.

``GET  /api/v1/system/restart``  whether a restart is required and possible
``POST /api/v1/system/restart``  restart the appliance about 5 seconds later

Ubuntu's own updates (kernel, C library) only take effect after a restart;
the page says when one is waiting. The restart itself goes through the root
storage helper's fixed ``reboot`` action (scripts/zenplus-storage-helper),
which re-checks as root that no update, check-in or package-manager run is in
progress. Before the restart a planned monitoring interruption is recorded
(``controller_recovery``), so the gap is held as a planned restart, not paged
as outages.

Product wording like the rest of the tab: a count of waiting updates, never
package names, versions or paths.
"""

from __future__ import annotations

import asyncio
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import require_admin_user
from app.models.user import User
from app.services import controller_recovery, storage_service
from app.services.audit_service import AuditUnavailable, write_audit_log

router = APIRouter(prefix="/system/restart", tags=["System"])

REBOOT_REQUIRED = Path("/var/run/reboot-required")
REBOOT_PACKAGES = Path("/var/run/reboot-required.pkgs")
PROC_UPTIME = Path("/proc/uptime")
REBOOT_TIMER = "zenplus-appliance-reboot.timer"
DELAY_S = 5

BUSY = {
    "update": "An update or a check-in with Zentryc is running. Restart when it has finished.",
    "package-manager": "Ubuntu is installing system updates. Restart when it has finished.",
    "already-scheduled": "A restart is already scheduled.",
    "backup": "A backup or restore is running. Restart when it has finished.",
}


class RestartRequest(BaseModel):
    confirm: bool = False


def _pending_updates() -> int:
    try:
        return len({line.strip() for line in REBOOT_PACKAGES.read_text().splitlines() if line.strip()})
    except OSError:
        return 0


def _uptime_s() -> int | None:
    try:
        return int(float(PROC_UPTIME.read_text().split()[0]))
    except (OSError, ValueError, IndexError):
        return None


def _scheduled() -> bool:
    try:
        result = subprocess.run(["systemctl", "is-active", REBOOT_TIMER], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip() in ("active", "activating")


def restart_status() -> dict:
    required = REBOOT_REQUIRED.exists()
    return {
        "required": required,
        "pending_updates": _pending_updates() if required else 0,
        "scheduled": _scheduled(),
        "uptime_s": _uptime_s(),
    }


@router.get("")
async def get_restart_status(user: User = Depends(require_admin_user)):
    return await asyncio.to_thread(restart_status)


@router.post("")
async def restart_appliance(
    body: RestartRequest,
    user: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
):
    if not body.confirm:
        raise HTTPException(400, "Confirm the restart.")
    from app.api.v1.system_updates import _checkin_is_running, _updater_service_is_running
    if await asyncio.to_thread(_updater_service_is_running) or await asyncio.to_thread(_checkin_is_running):
        raise HTTPException(409, BUSY["update"])
    status = await asyncio.to_thread(restart_status)
    if status["scheduled"]:
        raise HTTPException(409, BUSY["already-scheduled"])

    # Rollback expires the authenticated ORM actor even with expire_on_commit=False.
    # Commit the mandatory audit and release the backup lock in one transaction.
    try:
        if await storage_service.backup_operation_running(db):
            raise HTTPException(409, BUSY["backup"])
        await write_audit_log(db, actor=user, action="system.appliance_restart", resource_type="appliance",
                              resource_id="restart", required=True,
                              metadata={"reboot_required": status["required"],
                                        "pending_updates": status["pending_updates"]})
        await db.commit()
    except (AuditUnavailable, SQLAlchemyError):
        await db.rollback()
        raise HTTPException(503, "Restart cancelled. Check database connectivity and audit logging.") from None

    try:
        result = await asyncio.to_thread(storage_service._run_helper, "reboot", timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise HTTPException(503, "The restart could not be started. Check the appliance helper.") from None
    if result.returncode == 3:
        reason = (result.stdout or "").strip().removeprefix("busy: ")
        raise HTTPException(409, BUSY.get(reason, "The appliance is busy. Try again in a moment."))
    if result.returncode != 0:
        raise HTTPException(503, "The restart could not be started. Check the appliance helper.")
    # Only now (the helper accepted; the restart is DELAY_S away) hold monitoring
    # as a planned interruption. The API's own startup after the restart continues
    # the same recovery epoch until devices report again; a failure here never
    # stops the restart that is already scheduled.
    try:
        await controller_recovery.transition(db, token="appliance-restart",
                                             now=datetime.now(timezone.utc).timestamp(),
                                             planned=True, planned_reason="planned restart")
    except Exception:
        await db.rollback()
    return {"status": "scheduled", "in_seconds": DELAY_S}
