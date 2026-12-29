"""A single supervised job runner per writable PostgreSQL timeline.

Run as a separate systemd service with KillMode=control-group on both nodes.
A session lock protects leadership. Neither the job process nor its ORM pool
can renew it. Never retry a failed notification from this supervisor.
"""
import asyncio
import logging
import os
import socket
import sys


from app.core.config import get_settings
from app.core.database import connect_writer
from app.core import secret_policy
from app.services.site_ha import local_node, voter_status

log = logging.getLogger(__name__)
LOCK = "zenplus.ha.background.v1"


async def leader_ok(connection):
    if not voter_status()["quorum"]:
        return False
    async with asyncio.timeout(2):
        return await connection.fetchval("""
            SELECT NOT pg_is_in_recovery() AND NOT draining
             AND seen > clock_timestamp()-interval '15 seconds'
             AND diagnostics->>'quorum'='true'
            FROM ha_controllers WHERE node=$1
        """,local_node())


async def run_worker():
    from app.main import app
    await app.state.start_ha_jobs()
    required = ["report_scheduler", "host_alert_evaluator", "discovery_scheduler",
                "controller_recovery", "sensor_health_sweeper"]
    while all(not getattr(app.state, name).done() for name in required):
        print("HA jobs running", flush=True)
        await asyncio.sleep(10)
    raise RuntimeError("Required background task stopped")


def notify(message=b"WATCHDOG=1"):
    # Only the supervising process can renew the unit watchdog.
    path = os.environ["NOTIFY_SOCKET"]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.settimeout(0.5)
        sock.sendto(message, "\0"+path[1:] if path.startswith("@") else path)


async def stable_authority(conn):
    # A lost DB session may release its lock while a former supervisor is
    # stalled. Hold the new lock past the unit's 12s watchdog + 2s abort.
    for _ in range(16):
        notify()
        await asyncio.sleep(1)
        if not await leader_ok(conn):
            return False
    return True


async def supervise():
    if (int(os.getenv("WATCHDOG_USEC", "0")) != 12_000_000
            or int(os.getenv("WATCHDOG_PID", "0")) != os.getpid()):
        raise RuntimeError("Require the paired job supervisor watchdog")
    notify(b"READY=1")
    dsn = get_settings().DATABASE_URL.replace("postgresql+asyncpg://","postgresql://",1)
    while True:
        conn = child = None
        notify()
        try:
            if voter_status()["quorum"]:
                conn = await connect_writer(dsn, server_settings={
                    "application_name":"ha-jobs-"+local_node()})
                if await leader_ok(conn) and await conn.fetchval(
                        "SELECT pg_try_advisory_lock(hashtextextended($1,0))", LOCK):
                    if not await stable_authority(conn):
                        continue
                    await conn.execute("""INSERT INTO ha_events(node,event)
                        VALUES($1,'job_leader')""",local_node())
                    if not await leader_ok(conn):
                        continue
                    child = await asyncio.create_subprocess_exec(
                        sys.executable, "-B", "-m", "app.services.ha_jobs", "worker",
                        env={k: v for k, v in os.environ.items()
                             if k not in {"WATCHDOG_PID", "WATCHDOG_USEC", "NOTIFY_SOCKET"}})
                    while child.returncode is None and await leader_ok(conn):
                        notify()
                        await asyncio.sleep(1)
        except Exception as exc:
            log.warning("Could not maintain job leadership (%s)",type(exc).__name__)
        finally:
            if child and child.returncode is None:
                try:
                    child.terminate()
                    await asyncio.wait_for(child.wait(),2)
                except asyncio.TimeoutError:
                    child.kill()
                    await child.wait()
                except ProcessLookupError:
                    pass
            if conn is not None:
                conn.terminate()
        notify()
        await asyncio.sleep(3)


if __name__ == "__main__":
    if not local_node():
        raise SystemExit("Commission the controller before enabling background HA")
    secret_policy.enforce(get_settings())
    asyncio.run(run_worker() if sys.argv[1:]==["worker"] else supervise())
