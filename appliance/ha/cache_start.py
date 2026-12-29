"""Start Redis under the redis account only after confirming the elected role."""
import importlib.util
import json
import os
from pathlib import Path
import re
import ssl
import time

spec = importlib.util.spec_from_file_location(
    "cache_recovery", Path(__file__).with_name("cache_recovery.py"))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def role(own, peer, votes, report, now, config):
    guard.require(report["quorum"] is True and report["voters"] in (2, 3)
                  and 0 <= now - report["seen"] < 10 and len(votes) >= 2)
    terms = set()
    for vote in votes:
        guard.require(vote["ip"] in (own, peer) and vote["port"] == "6379"
                      and vote["quorum"] == "2" and "master" in vote["flags"].split(",")
                      and "failover" not in vote["flags"])
        terms.add((vote["ip"], int(vote["config-epoch"])))
    guard.require(len(terms) == 1)
    if terms.pop()[0] == peer:
        return ["--replicaof", peer, "6379"]
    # Never turn an uninitialized or recovering replica into a writer.
    guard.require(f"bind {own}" in config.splitlines()
                  and not re.search(r"(?im)^\s*(slaveof|replicaof)\s", config))
    return []


def main():
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    own, peer, nodes = guard.topology(json.loads((credentials / "inventory").read_text()))
    password, = re.findall(r"(?m)^requirepass ([0-9a-f]{64})$", (credentials / "template").read_text())
    tls = ssl.create_default_context(cafile=guard.ETC / "cache/ca.crt")
    tls.load_cert_chain(guard.ETC / "cache/redis.crt", guard.ETC / "cache/redis.key")
    votes = []
    start = time.monotonic()
    for ip in nodes:
        try:
            data = guard.ask(tls, password.encode(), ip, 26379, b"SENTINEL master zenplus")
        except OSError:
            continue
        guard.require(isinstance(data, list) and len(data) % 2 == 0)
        votes.append(dict(zip(data[::2], data[1::2])))
    config = guard.ROOT / "cache/redis.conf"
    report = json.loads(Path("/run/zenha-voters/status").read_text())
    guard.require(time.monotonic() - start < 5)
    args = role(own, peer, votes, report, time.monotonic(), config.read_text())
    print("Redis election verified. Starting", "follower" if args else "primary", flush=True)
    binary = "/usr/bin/redis-server"
    os.execv(binary, [binary, str(config), *args])


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("Redis startup waiting for confirmed election:", type(error).__name__, flush=True)
        raise SystemExit(75)
