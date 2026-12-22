#!/usr/bin/python3
"""Freeze Ubuntu's signed amd64 security and updates metadata for release review."""
import concurrent.futures
import datetime
import email.utils
import hashlib
import json
import lzma
from pathlib import Path
import re
import subprocess
import urllib.request

import apt_pkg

apt_pkg.init()
APPROVE = {"security": {"libcaca0", "liberror-perl", "jq", "libjq1"},
           "updates": {"distro-info", "python3-distro-info", "dmidecode"}}
OUT = Path("noble")
OUT.mkdir(exist_ok=True)


def get(url):
    with urllib.request.urlopen(url, timeout=18) as r:
        if r.url != url:
            raise ValueError("Off-origin archive")
        return r.read(64 << 20)


def freeze(pocket):
    suite = "noble-" + pocket
    archive = "security" if pocket == "security" else "archive"
    base = f"https://{archive}.ubuntu.com/ubuntu/dists/{suite}/"
    release = get(base + "InRelease")
    subprocess.run(["gpgv", "--keyring", "/usr/share/keyrings/ubuntu-archive-keyring.gpg", "-"],
                   input=release, check=True)
    text = release.decode()
    if f"Suite: {suite}\n" not in text or "Codename: noble\n" not in text or "Origin: Ubuntu\n" not in text:
        raise ValueError("Unexpected archive")
    date = email.utils.parsedate_to_datetime(re.search(r"^Date: (.+)$", text, re.M)[1])
    if not 0 <= (datetime.datetime.now(datetime.timezone.utc)-date).total_seconds() < 172800:
        raise ValueError("Old index")

    def download(component):
        path = component + "/binary-amd64/"
        sha, size = re.search(r"^ ([0-9a-f]{64})\s+(\d+) " + path + r"Packages\.xz$", text, re.M).groups()
        for suffix in ("by-hash/SHA256/" + sha, "Packages.xz", "by-hash/SHA256/" + sha):
            try:
                data = get(base + path + suffix)
                if len(data) == int(size) and hashlib.sha256(data).hexdigest() == sha:
                    break
            except OSError:
                continue
        else:
            raise ValueError("Missing or changed " + path)
        rows = {}
        packages = {}
        for raw in lzma.decompress(data).split(b"\n\n"):
            if not raw.startswith(b"Package: "):
                continue
            fields = dict(re.findall(rb"^(Package|Architecture|Version|Filename|Size|SHA256|Phased-Update-Percentage): (\S+)$", raw, re.M))
            name, version = fields[b"Package"].decode(), fields[b"Version"].decode()
            if name in rows and apt_pkg.version_compare(rows[name], version) >= 0:
                continue
            rows[name] = version
            if name in APPROVE[pocket]:
                if component != "main" or int(fields.get(b"Phased-Update-Percentage", 100)) != 100:
                    raise ValueError("Unqualified package " + name)
                packages[name] = dict(version=version, pocket=pocket, arch=fields[b"Architecture"].decode(),
                                      path=fields[b"Filename"].decode(), size=int(fields[b"Size"]),
                                      sha256=fields[b"SHA256"].decode())
        return component, sha, rows, packages

    indexes, versions, approved = {}, {}, {}
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for component, sha, rows, packages in pool.map(download, ("main", "restricted", "universe", "multiverse")):
            indexes[component] = sha
            versions.update(rows)
            approved.update(packages)
    if approved.keys() != APPROVE[pocket]:
        raise ValueError("Missing approvals " + str(APPROVE[pocket] - approved.keys()))
    print(pocket, len(versions), {k: v['version'] for k, v in approved.items()},flush=True)
    return dict(date=date.isoformat(), indexes=indexes, release_sha256=hashlib.sha256(release).hexdigest()), versions, approved


if __name__ == "__main__":
    security, first, fixes = freeze("security")
    updates, second, regular = freeze("updates")
    data = json.dumps({k: [first.get(k), second.get(k)] for k in first.keys() | second.keys()},
                      sort_keys=True, separators=(",", ":")).encode()
    policy = dict(suite="noble", arch="amd64", security=security, updates=updates,
                  catalog_sha256=hashlib.sha256(data).hexdigest(), packages={**fixes, **regular})
    (OUT / "catalog.json").write_bytes(data)
    (OUT / "policy.json").write_text(json.dumps(policy, indent=2, sort_keys=True)+"\n")
