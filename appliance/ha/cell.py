"""Render two collector controllers with a third Sentinel and optional third data node."""
import json
import re
import sys
from pathlib import Path

import analytics_profile
import database_profile

ETC = "/etc/zenplus-ha"
ROOT = "/var/lib/zenplus-ha"


def render(inventory, name, secrets, *, lab=False):
    database_profile.validate(inventory)
    if not all(n["data"] for n in inventory["nodes"][:2]):
        raise ValueError("The first two members must be data controllers")
    nodes = inventory["nodes"]
    me = next(n for n in nodes if n["name"] == name)
    controllers = nodes[:2]
    controller = me in controllers
    if (len(set(secrets.values())) != len(secrets)
            or any(not re.fullmatch("[a-f0-9]{64}", v) for v in secrets.values())):
        raise ValueError("Provide unique random 32-byte hex credentials")
    db = database_profile.render(inventory, name,
        {k: secrets[k] for k in ("superuser", "replication", "rewind")}, lab=lab)
    db["etcd.json"]["enable-grpc-gateway"] = True
    if me["data"]:
        pg = db["patroni.json"]
        pg["bootstrap"]["dcs"].update(ttl=20, loop_wait=3, retry_timeout=4)
        pg["postgresql"]["pg_hba"][-2:-2] = [
            f"hostssl zenplus zenha {node['address']}/32 scram-sha-256" for node in controllers]
        # Detect a lost synchronous peer before the 35-second collector grant expires.
        pg["bootstrap"]["dcs"]["postgresql"]["parameters"].update(
            max_connections=120, wal_sender_timeout="10s", wal_receiver_timeout="10s",
            wal_receiver_status_interval="2s", tcp_keepalives_idle=5,
            tcp_keepalives_interval=2, tcp_keepalives_count=3, tcp_user_timeout="10s")
    result = {key: json.dumps(value, indent=2) for key, value in db.items()}
    ch = analytics_profile.render(inventory, name, {
        "application": secrets["application"], "administration": secrets["administration"],
        "replication": secrets["repl_ch"], "keeper": secrets["keeper"]})
    result.update(ch)
    if me["data"]:
        result["voters.json"] = json.dumps(dict(
            own=f"https://{me['address']}:2379",
            voters=[f"https://{n['address']}:2379" for n in nodes],
            witness=f"https://{nodes[2]['address']}:2379"))
    ip, first, cache = me["address"], controllers[0]["address"], secrets["cache"]
    tls = f"""port 0
bind {ip}
protected-mode yes
tls-cert-file {ETC}/cache/redis.crt
tls-key-file {ETC}/cache/redis.key
tls-ca-cert-file {ETC}/cache/ca.crt
tls-auth-clients yes
tls-replication yes
requirepass {cache}
"""
    result["sentinel.conf"] = tls + f"""tls-port 26379
dir {ROOT}/sentinel
sentinel sentinel-pass {cache}
sentinel monitor zenplus {first} 6379 2
sentinel auth-pass zenplus {cache}
sentinel down-after-milliseconds zenplus 7000
sentinel failover-timeout zenplus 45000
sentinel parallel-syncs zenplus 1
"""
    if controller:
        result["redis.conf"] = tls + f"""tls-port 6379
dir {ROOT}/cache
appendonly yes
appendfsync everysec
masterauth {cache}
""" + ("" if ip == first else f"replicaof {first} 6379\n")
        backends = "\n".join(
            f"  server {d['name']} {d['address']}:6379 check ssl verify required "
            f"ca-file {ETC}/cache/ca.crt crt {ETC}/cache/client.pem inter 1s fall 2 rise 2"
            for d in controllers)
        result["proxy.cfg"] = f"""global
  maxconn 1024
defaults
  mode tcp
  timeout connect 2s
  timeout client 60s
  timeout server 60s
  timeout check 2s
listen writable-cache
  bind 127.0.0.1:6380
  option tcp-check
  tcp-check send AUTH\\ {cache}\\r\\n
  tcp-check expect string +OK
  tcp-check send info\\ replication\\r\\n
  tcp-check expect string role:master
  tcp-check send QUIT\\r\\n
  default-server on-marked-down shutdown-sessions
{backends}
"""
    return result


if __name__ == "__main__":
    import os
    inventory, name, secret, dest = sys.argv[1:]
    if os.name != "posix" or os.stat(secret).st_mode & 0o077:
        raise SystemExit("Use a private credentials file on the offline provisioning host")
    files = render(json.loads(Path(inventory).read_text()), name,
                   json.loads(Path(secret).read_text()))
    analytics_profile.write_new(dest, files)
