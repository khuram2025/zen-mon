#!/usr/bin/python3 -I
"""Apply the exact, Ubuntu-authenticated eight-package transaction on the lab clone."""
import configparser
import hashlib
import json
import os
from pathlib import Path
import platform
import pwd
import shutil
import stat
import subprocess
import tempfile

import apt
import apt_pkg

ROOT = Path("/opt/zenplus")
HERE = Path(__file__).resolve().parent
ROOT_ID = "00a1f3a6-a93f-4143-abe3-f63f5d05fdf1"
BASE = "1.25.1"


def call(args, **kwargs):
    return subprocess.check_output(args, text=True, timeout=180, **kwargs)


def inventory():
    lines = call(["/usr/bin/dpkg-query", "-W", "-f=${binary:Package}\\t${db:Status-Status}\\t${Version}\\n"])
    return {k: (state, ver) for k, state, ver in (line.split("\t") for line in lines.splitlines())}


def patch(action):
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(ROOT / "updater/config/agent.conf")
    if cfg["appliance"]["id"] != ROOT_ID or (ROOT / ".version").read_text().splitlines()[0] != BASE:
        raise ValueError("Wrong appliance enrollment or firmware")
    os_info = platform.freedesktop_os_release()
    if os_info.get("VERSION_CODENAME") != "noble" or call(["dpkg", "--print-architecture"]).strip() != "amd64":
        raise ValueError("Unqualified OS or architecture")
    if call(["dpkg", "--audit"]).strip():
        raise ValueError("Unfinished dpkg transaction")
    targets = json.loads((HERE / "targets.json").read_text())
    cache = apt.Cache(memonly=True)
    before = inventory()
    expected = before.copy()
    pins = []
    hashes = {}
    for row in targets:
        name, arch, old, new = (row[k] for k in ("name", "architecture", "installed", "required"))
        pkg = cache[name]
        if not pkg.is_installed or pkg.installed.architecture != arch or pkg.installed.version not in (old, new):
            raise ValueError(f"Unexpected baseline for {name}")
        if pkg._pkg.selected_state == apt_pkg.SELSTATE_HOLD:
            raise ValueError(f"Held package {name}")
        binary = name if name in before else name + ":" + arch
        if before.get(binary) != ("installed", pkg.installed.version):
            raise ValueError(f"Unexpected dpkg state for {name}")
        if pkg.installed.version == new:
            continue
        qualified = next((v for v in pkg.versions if v.version == new and v.architecture == arch
                          and any(o.trusted and o.origin == "Ubuntu" and o.archive == "noble-security"
                                  for o in v.origins)), None)
        if qualified is None:
            raise ValueError(f"Missing trusted version for {name}")
        sha = qualified.record["SHA256"]
        if len(sha) != 64:
            raise ValueError(f"Missing archive digest for {name}")
        pins.append(name + "=" + new)
        hashes[(name, new, arch)] = sha
        expected[binary] = ("installed", new)
    if not pins:
        return
    sim = call(["apt-get", "--simulate", "--only-upgrade", "--no-install-recommends", "install", *pins])
    planned = set()
    for line in sim.splitlines():
        if line.startswith(("Remv ", "Purg ")):
            raise ValueError("Unexpected package removal")
        if line.startswith("Inst "):
            pkg = line.split()[1].removesuffix(":amd64")
            planned.add(pkg + "=" + line.split("(", 1)[1].split()[0])
        if line.startswith("Conf ") and line.split()[1].removesuffix(":amd64") not in {p.split("=")[0] for p in pins}:
            raise ValueError("Unexpected package configuration")
    if planned != set(pins):
        raise ValueError("APT plan differs from the qualified transaction")
    if action == "check":
        return
    if action != "install":
        raise ValueError(action)
    with tempfile.TemporaryDirectory(prefix="os8-archives-") as tmp:
        root = Path(tmp)
        incoming = root / "incoming"
        sealed = root / "verified"
        sealed.mkdir(mode=0o700)
        incoming.mkdir(mode=0o700)
        downloader = pwd.getpwnam("_apt")
        if not downloader.pw_uid or not downloader.pw_gid:
            raise ValueError("Expected an unprivileged APT account")
        os.chown(incoming, downloader.pw_uid, downloader.pw_gid)
        root.chmod(0o711)
        call(["/usr/bin/apt-get", "download", *pins], cwd=incoming,
             user=downloader.pw_uid, group=downloader.pw_gid, extra_groups=())
        archives = []
        found = {}
        for source in sorted(incoming.glob("*.deb")):
            deb = sealed / source.name
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as src, deb.open("xb") as dst:
                if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                    raise ValueError("Expected a regular package archive")
                shutil.copyfileobj(src, dst)
            digest = hashlib.sha256(deb.read_bytes()).hexdigest()
            if digest not in hashes.values():
                raise ValueError("Unexpected package archive digest")
            info = tuple(call(["dpkg-deb", "-f", str(deb), k]).strip() for k in ("Package", "Version", "Architecture"))
            if info in found:
                raise ValueError("Duplicate archive")
            found[info] = digest
            archives.append(deb)
        if found != hashes or inventory() != before:
            raise ValueError("Archive or package inventory mismatch")
        print(f"Verified {len(archives)} Ubuntu archives downloaded as _apt (uid {downloader.pw_uid})", flush=True)
        # dpkg receives only the validated archives and does not resolve additional packages.
        call(["dpkg", "--force-confdef", "--force-confold", "--install", *map(str, archives)])
    if inventory() != expected or call(["dpkg", "--audit"]).strip():
        raise ValueError("Installed package inventory differs from the approved plan")
    print("Verified exact dpkg inventory changes: " + ", ".join(sorted(pins)), flush=True)


if __name__ == "__main__":
    os.environ.update(LC_ALL="C", DEBIAN_FRONTEND="noninteractive", NEEDRESTART_MODE="l")
    patch(Path(__file__).stem)
