"""Project a small, non-secret etcd health snapshot for the dashboard."""
import json
import os
from pathlib import Path
import subprocess
import time


def measure(own, voters, witness):
    flags = ["/usr/bin/etcdctl", "--cert=/etc/zenplus-ha/tls/etcd.crt",
             "--key=/etc/zenplus-ha/tls/etcd.key", "--cacert=/etc/zenplus-ha/tls/ca.crt",
             "--endpoints="+own, "--command-timeout=3s", "--dial-timeout=1s"]
    def cli(*args):
        return subprocess.run(flags+list(args), capture_output=True,
                              timeout=6, env={"ETCDCTL_API":"3"})
    # A linearizable read must succeed even when a member still answers status.
    ok = cli("get", "/zenplus/ha-readiness", "--consistency=l", "--keys-only").returncode == 0
    report = json.loads(cli("endpoint","status","--cluster","-w","json").stdout)
    local = next(r["Status"]["header"] for r in report if r["Endpoint"] == own)
    seen = {r["Endpoint"] for r in report if r["Endpoint"] in voters
            and r["Status"]["header"]["cluster_id"] == local["cluster_id"]
            and r["Status"].get("leader")}
    return dict(quorum=ok and len(seen)>=2, voters=len(seen), witness=witness in seen)


def main():
    root = Path("/run/zenha-voters")
    conf = json.loads(Path("/etc/zenplus-ha/voters.json").read_text())
    while True:
        result = dict(quorum=False, voters=0, witness=False)
        try:
            result = measure(**conf)
        except (ValueError, OSError, KeyError, StopIteration, subprocess.TimeoutExpired):
            pass
        result["seen"] = time.monotonic()
        snapshot = root/"new"
        snapshot.write_text(json.dumps(result))
        os.replace(snapshot, root/"status")
        time.sleep(3)


if __name__ == "__main__":
    main()
