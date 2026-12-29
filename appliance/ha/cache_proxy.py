"""Keep the loopback Redis proxy open only for a currently elected primary."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cache_recovery as guard


def election(votes, peers, report, now):
    guard.require(report["quorum"] is True and report["voters"] in (2, 3)
                  and 0 <= now - report["seen"] < 14)
    terms = Counter()
    for vote in votes.values():
        if not vote:
            continue
        if (vote["ip"] in peers and vote["port"] == "6379" and vote["quorum"] == "2"
                and vote["flags"] == "master" and 0 <= int(vote["last-ok-ping-reply"]) < 3000
                and re.fullmatch("[0-9a-f]{40}", vote["runid"])):
            terms[vote["ip"], int(vote["config-epoch"]), vote["runid"]] += 1
    winners = [term for term, count in terms.items() if count >= 2]
    guard.require(len(winners) == 1)
    return winners[0]


def pinned(template, ip):
    lines = template.splitlines()
    backends = [s for s in lines if s.lstrip().startswith("server ")]
    chosen = [s for s in backends if s.split()[2] == ip + ":6379"]
    guard.require(len(backends) == 2 and len(chosen) == 1)
    return "\n".join(s for s in lines if s not in backends or s in chosen) + "\n"


def notify(message):
    path = os.environ["NOTIFY_SOCKET"]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(message, "\0"+path[1:] if path.startswith("@") else path)


def main():
    cred = Path(os.environ["CREDENTIALS_DIRECTORY"])
    own, peer, nodes = guard.topology(json.loads((cred/"inventory").read_text()))
    password, = re.findall(r"(?m)^requirepass ([0-9a-f]{64})$", (cred/"template").read_text())
    tls = ssl.create_default_context(cafile=guard.ETC/"cache/ca.crt")
    tls.load_cert_chain(guard.ETC/"cache/redis.crt", guard.ETC/"cache/redis.key")
    template = (guard.ETC/"proxy.cfg").read_text()
    cfg = Path(os.environ["RUNTIME_DIRECTORY"])/"active.cfg"

    def vote(ip):
        try:
            rows = guard.ask(tls, password.encode(), ip, 26379, b"SENTINEL master zenplus", timeout=0.6)
            guard.require(isinstance(rows, list) and len(rows) % 2 == 0)
            return dict(zip(rows[::2], rows[1::2]))
        except (OSError, ValueError, RuntimeError):
            return None

    proxy = current = None
    notify(b"READY=1")
    with ThreadPoolExecutor(3) as pool:
        while True:
            chosen = None
            started = time.monotonic()
            try:
                votes = dict(zip(nodes, pool.map(vote, nodes)))
                report = json.loads(Path("/run/zenha-voters/status").read_text())
                term = election(votes, (own, peer), report, time.monotonic())
                info = guard.ask(tls, password.encode(), term[0], 6379, b"INFO", timeout=0.6)
                fields = dict(line.split(":", 1) for line in info.splitlines() if ":" in line)
                if (fields["role"] == "master" and fields["run_id"] == term[2]
                        and time.monotonic() - started < 2):
                    chosen = term
            except (OSError, ValueError, KeyError, RuntimeError, TypeError):
                pass
            if proxy and (chosen != current or proxy.poll() is not None):
                proxy.kill()
                proxy.wait(timeout=1)
                proxy = current = None
                cfg.unlink(missing_ok=True)
                print("Cache route closed", flush=True)
            if not proxy and chosen:
                cfg.write_text(pinned(template, chosen[0]))
                proxy = subprocess.Popen(["/usr/sbin/haproxy","-db","-f",str(cfg)],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                current = chosen
                print("Confirmed cache election", chosen[1], flush=True)
            notify(b"WATCHDOG=1")
            time.sleep(0.5)


if __name__ == "__main__":
    main()
