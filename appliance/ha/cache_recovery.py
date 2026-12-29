"""Opt-in zenha-redis ExecStopPost. Repair only a proven failed follower.

All work runs after redis-server has exited, inside its systemd unit. No
operator stop, unrelated failure or uncertain election can replace the cache.
"""
import ctypes
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
from urllib.parse import urlparse

ROOT = Path("/var/lib/zenplus-ha")
ETC = Path("/etc/zenplus-ha")


def require(ok):
    if not ok:
        raise RuntimeError("recovery precondition failed")


def topology(conf):
    def addr(url):
        u = urlparse(url)
        ip = str(ipaddress.IPv4Address(u.hostname))
        require(url == f"https://{ip}:2379")
        return ip
    nodes = {addr(v) for v in conf["voters"]}
    own, witness = addr(conf["own"]), addr(conf["witness"])
    require(len(nodes) == len(conf["voters"]) == 3 and own != witness
            and {own, witness} <= nodes)
    return own, (nodes - {own, witness}).pop(), sorted(nodes)


def fresh(report, now):
    return (report["quorum"] is True and report["witness"] is True
            and report["voters"] == 3 and 0 <= now - report["seen"] < 10)


def authority(votes, peer, info):
    require(len(votes) == 3 and info["role"] == "master"
            and info["loading"] == "0" and info["aof_enabled"] == "1"
            and info["aof_last_write_status"] == "ok"
            and re.fullmatch("[a-f0-9]{40}", info["run_id"]))
    for v in votes:
        require(v["ip"] == peer and v["port"] == "6379" and v["flags"] == "master"
                and v["role-reported"] == "master" and v["quorum"] == "2"
                and v["runid"] == info["run_id"] and v["num-other-sentinels"] == "2"
                and 0 <= int(v["last-ok-ping-reply"]) < 3000
                and v["config-epoch"] == votes[0]["config-epoch"])
    return info["run_id"], int(votes[0]["config-epoch"])


def resp(f, level=0):
    line = f.readline(1024)
    require(line.endswith(b"\r\n"))
    if line.startswith(b"+"):
        return line[1:-2].decode()
    n = int(line[1:-2])
    if line.startswith(b"*"):
        require(level == 0 and 0 < n <= 128)
        return [resp(f, 1) for _ in range(n)]
    require(line.startswith(b"$") and 0 <= n <= 262144)
    data = f.read(n)
    require(len(data) == n and f.read(2) == b"\r\n")
    return data.decode()


def ask(tls, password, ip, port, message, timeout=2):
    with socket.create_connection((ip, port), timeout=timeout) as sock:
        with tls.wrap_socket(sock, server_hostname=ip) as conn, conn.makefile("rb") as f:
            conn.sendall(b"AUTH " + password + b"\r\n")
            require(resp(f) == "OK")
            conn.sendall(message + b"\r\n")
            return resp(f)


def confirm(tls, password, nodes, peer):
    start = time.monotonic()
    votes = []
    for ip in nodes:
        rows = ask(tls, password, ip, 26379, b"SENTINEL master zenplus")
        require(isinstance(rows, list) and len(rows) % 2 == 0)
        votes.append(dict(zip(rows[::2], rows[1::2])))
    lines = ask(tls, password, peer, 6379, b"INFO").splitlines()
    info = dict(row.split(":", 1) for row in lines if ":" in row)
    snapshot = json.loads(Path("/run/zenha-voters/status").read_text())
    require(fresh(snapshot, time.monotonic()) and time.monotonic() - start < 5)
    require(shutil.disk_usage(ROOT).free > 2 * int(info["used_memory"]) + 512 * 1024**2)
    return authority(votes, peer, info)


def failed_aof():
    invocation = os.environ.get("INVOCATION_ID", "")
    if (os.environ.get("SERVICE_RESULT") != "exit-code" or os.environ.get("EXIT_STATUS") != "1"
            or not re.fullmatch("[0-9a-f]{32}", invocation)):
        return False
    # Restrict the match to the failed service invocation in this boot.
    for _ in range(4):
        # Journald can retain the Python launcher's stream name across execv.
        # Match the kernel-reported executable, including Debian's hard links.
        r = subprocess.run(["/usr/bin/journalctl", "-b", "_SYSTEMD_UNIT=zenha-redis.service",
                            "_SYSTEMD_INVOCATION_ID=" + invocation,
                            "_EXE=" + str(Path("/usr/bin/redis-server").resolve(strict=True)),
                            "--no-pager", "-o", "cat", "-n", "30"],
                           capture_output=True, timeout=3, check=True)
        if b"Bad file format reading the append only file" in r.stdout:
            break
        time.sleep(0.25)
    else:
        return False
    manifest = ROOT / "cache/appendonlydir/appendonly.aof.manifest"
    # Never use --fix or run the parser with root privileges.
    check = subprocess.run(["/usr/bin/redis-check-aof", str(manifest)], user="redis",
                           group="redis", extra_groups=[], capture_output=True, timeout=15)
    return check.returncode == 1 and b"not valid" in check.stdout


def replica(template, own, peer):
    lines = template.splitlines()
    require(f"bind {own}" in lines and f"dir {ROOT}/cache" in lines
            and "appendonly yes" in lines and own != peer)
    lines = [x for x in lines if not re.match(r"(?i)^\s*(replicaof|slaveof)\s", x)]
    return "\n".join(lines + [f"replicaof {peer} 6379", ""])


def exchange(old, new):
    # Same filesystem. A power cut leaves either the original directory or
    # a fully provisioned read-only follower, never an empty primary.
    call = ctypes.CDLL(None, use_errno=True).renameat2
    if call(-100, os.fsencode(old), -100, os.fsencode(new), 2) != 0:
        raise OSError(ctypes.get_errno(), "directory exchange failed")


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def recover():
    current = ROOT / "cache"
    require(ROOT.resolve() == ROOT and ROOT.stat().st_uid == 0
            and not ROOT.stat().st_mode & 0o022 and not current.is_symlink()
            and current.is_dir() and not any(ROOT.glob("quarantine-*")))
    own, peer, nodes = topology(json.loads((ETC / "voters.json").read_text()))
    template = (ETC / "redis.conf").read_text()
    config = replica(template, own, peer)
    password, = re.findall(r"(?m)^requirepass ([0-9a-f]{64})$", config)
    tls = ssl.create_default_context(cafile=ETC / "cache/ca.crt")
    tls.load_cert_chain(ETC / "cache/redis.crt", ETC / "cache/redis.key")
    def check():
        return confirm(tls, password.encode(), nodes, peer)
    original = check()
    # Private parent keeps the preserved data inaccessible to redis.
    backup = Path(tempfile.mkdtemp(prefix="quarantine-", dir=ROOT))
    replacement = backup / "cache"
    replacement.mkdir(mode=0o700)
    path = replacement / "redis.conf"
    with path.open("x") as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(config)
        out.flush()
        shutil.chown(path, "redis", "redis")
        os.fsync(out.fileno())
    shutil.chown(replacement, "redis", "redis")
    for item in (replacement, backup, ROOT):
        sync_dir(item)
    require(check() == original)
    exchange(current, replacement)
    sync_dir(backup)
    sync_dir(ROOT)
    print("Corrupt cache preserved in", backup.name, "starting confirmed follower", flush=True)


if __name__ == "__main__":
    try:
        if failed_aof():
            recover()
    except Exception as error:
        print("Cache recovery refused:", type(error).__name__, flush=True)
        raise SystemExit(1)
