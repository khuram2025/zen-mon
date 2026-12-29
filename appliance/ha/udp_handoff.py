"""Optional sender-local UDP handoff for a single site. Preserve the host source IP.

Run one instance on each exporting host. The application sends to loopback.
Only verified active routes receive traffic. UDP delivery has no remote ACK.
"""
import asyncio
from collections import Counter
import ipaddress
import json
import os
from pathlib import Path
import socket
import sqlite3
import ssl
import sys
import time
import uuid

from cryptography.fernet import Fernet, InvalidToken

PORTS = {"syslog": 514, "traps": 162, "netflow": 2055, "sflow": 6343}


def owner(probes):
    return probes.index(True) if probes.count(True) == 1 else None


class Spool:
    def __init__(self, folder, site, limit, ttl):
        self.limit, self.ttl = limit, ttl
        if folder.is_symlink() or folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
            raise ValueError("Require a private spool directory")
        key = folder / "spool.key"
        db = folder / "queue.sqlite"
        if db.is_symlink() or key.is_symlink():
            raise ValueError("Refuse redirected spool paths")
        if not key.exists() and not db.exists():
            with os.fdopen(os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                stream.write(Fernet.generate_key())
                stream.flush()
                os.fsync(stream.fileno())
        if key.stat().st_mode & 0o077 or key.stat().st_uid != os.getuid():
            raise ValueError("Require a private spool key")
        self.box = Fernet(key.read_bytes())
        self.sql = sqlite3.connect(db)
        self.sql.execute("PRAGMA synchronous=FULL")
        self.sql.execute("CREATE TABLE IF NOT EXISTS packets(id INTEGER PRIMARY KEY,role TEXT,stamp REAL,body BLOB)")
        self.sql.execute("CREATE INDEX IF NOT EXISTS by_role ON packets(role,id)")
        self.sql.execute("CREATE TABLE IF NOT EXISTS binding(site TEXT PRIMARY KEY)")
        try:
            with self.sql:
                self.sql.execute("INSERT INTO binding SELECT ? WHERE NOT EXISTS(SELECT 1 FROM binding)", (site,))
                if self.sql.execute("SELECT site FROM binding").fetchall() != [(site,)]:
                    raise ValueError("Spool belongs to another site")
        except BaseException:
            self.sql.close()
            raise
        self.used = self.sql.execute("SELECT coalesce(sum(length(body)),0) FROM packets").fetchone()[0]
        self.stats = Counter()

    def add(self, role, data):
        body = self.box.encrypt(role.encode() + b"\0" + data)
        if self.used + len(body) > self.limit:
            self.stats["overflow"] += 1
            return
        with self.sql:
            self.sql.execute("INSERT INTO packets(role,stamp,body) VALUES (?,?,?)",(role,time.time(),body))
        self.used += len(body)
        self.stats["received"] += 1

    def flush(self, role, endpoint, send):
        rows = self.sql.execute("SELECT id,stamp,body FROM packets WHERE role=? ORDER BY id LIMIT 64", (role,)).fetchall()
        for row, stamp, body in rows:
            if not 0 <= time.time()-stamp <= self.ttl:
                self.stats["expired"] += 1
            elif not endpoint:
                break
            else:
                try:
                    plain = self.box.decrypt(body, ttl=self.ttl)
                    prefix = role.encode() + b"\0"
                    if not plain.startswith(prefix):
                        raise InvalidToken
                    send(plain[len(prefix):], (endpoint, PORTS[role]))
                    self.stats["forwarded"] += 1
                except InvalidToken:
                    self.stats["invalid"] += 1
                except OSError:
                    self.stats["send_errors"] += 1
                    break
            with self.sql:
                self.sql.execute("DELETE FROM packets WHERE id=?", (row,))
            self.used -= len(body)


async def probe(host, site, role, ctx):
    writer = None
    try:
        async with asyncio.timeout(1.5):
            reader, writer = await asyncio.open_connection(host, 443, ssl=ctx, server_hostname=host)
            writer.write(f"GET /api/v1/ha/route/{site}/{role} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
            await writer.drain()
            return (await reader.readline()).split()[1:2] == [b"204"]
    except (OSError, ValueError, TimeoutError):
        return False
    finally:
        if writer:
            writer.close()


async def serve(cfg):
    import fcntl
    os.umask(0o077)
    site = str(uuid.UUID(cfg["site"]))
    controllers, endpoints = [[str(ipaddress.IPv4Address(x)) for x in cfg[k]]
                              for k in ("controllers", "endpoints")]
    if len(controllers) != 2 or len(endpoints) != 2 or len(set(controllers+endpoints)) != 4:
        raise ValueError("Require a single controller pair and its two site endpoints")
    folder = Path(cfg["spool"])
    lock = os.open(folder,os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fcntl.flock(lock,fcntl.LOCK_NB | fcntl.LOCK_EX)
    spool = Spool(folder,site,64*1024*1024,300)
    ctx = ssl.create_default_context(cafile=cfg["ca"])
    uplink = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    uplink.setblocking(False)
    loop = asyncio.get_running_loop()

    async def lane(role, port):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4*1024*1024)
        sock.bind(("127.0.0.1", port))
        sock.setblocking(False)

        async def collect():
            while True:
                data, _addr = await loop.sock_recvfrom(sock,65535)
                spool.add(role,data)
                await asyncio.sleep(0)

        async def forward():
            while True:
                # A scheduled drain can hold ingress locally while the old
                # owner finishes sending acknowledged batches to the API.
                results = await asyncio.gather(*(probe(c,site,role,ctx) for c in controllers))
                selected = None if (folder / "pause").exists() else owner(results)
                if selected is None:
                    spool.stats["paused_"+role] += 1
                spool.flush(role, endpoints[selected] if selected is not None else None, uplink.sendto)
                await asyncio.sleep(0.5)
        await asyncio.gather(collect(),forward())

    async def monitor():
        while True:
            count = spool.sql.execute("SELECT count(*) FROM packets").fetchone()[0]
            print(json.dumps(dict(site=site,queued=count,bytes=spool.used,**spool.stats)),flush=True)
            await asyncio.sleep(5)
    await asyncio.gather(monitor(),*(lane(role,cfg["ports"][role]) for role in PORTS))


if __name__ == "__main__":
    asyncio.run(serve(json.loads(Path(sys.argv[1]).read_text())))
