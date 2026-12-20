#!/usr/bin/python3 -I
"""CVE-2026-143945. Stage a pinned vendor deb and run from signed OTA hooks."""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

RELEASE = "1.25.69"
TARGET = "26.15.1-1nodesource1"
DEB = f"nodejs_{TARGET}_amd64.deb"
URL = f"https://deb.nodesource.com/node_26.x/pool/main/n/nodejs/{DEB}"
# NodeSource nodistro/main amd64 index, signed 2026-12-18 by
# 6F71F525282841EEDAF851B42F59B5F99B1BE0B4.
SHA256 = "0fea079885dd4edae59a5e22bd6e1d881e89b6570a5d51820e5c4e900d8ad157"
SIZE = 43580844
CHECK = {"type": "run_hook", "script": "hooks/node-check.py", "timeout": 90}
APPLY = {"type": "run_hook", "script": "hooks/node-apply.py", "timeout": 300}
NODE = Path("/usr/bin/node")


def verify_deb(data):
    if len(data) != SIZE or hashlib.sha256(data).hexdigest() != SHA256:
        raise RuntimeError("NodeSource package failed size/SHA-256 verification")


def stage(build_dir):
    from urllib.request import urlopen

    with urlopen(URL, timeout=180) as response:
        data = response.read(SIZE + 1)
    verify_deb(data)
    (build_dir / "hooks").mkdir(exist_ok=True)
    (build_dir / "hooks" / DEB).write_bytes(data)
    for step in (CHECK, APPLY):
        (build_dir / step["script"]).write_bytes(Path(__file__).read_bytes())


def verify_release(steps, inventory):
    hook_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    hooks = [s for s in steps if s.get("script") in (CHECK["script"], APPLY["script"])]
    if (not inventory or inventory.get("hooks/" + DEB) != SHA256
            or any(inventory.get(s["script"]) != hook_hash for s in (CHECK, APPLY))
            or hooks != [CHECK, APPLY] or steps[1] != CHECK
            or steps[steps.index(APPLY) - 1].get("script") != "code/scripts/ota-create-backup.py"):
        raise RuntimeError("Missing or unexpected Node security payload or hook order")


def check_builder(version):
    match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", version)
    if not match or (int(match[1]) == 26 and (int(match[2]), int(match[3])) < (15, 1)):
        raise RuntimeError("Use a stable Node.js build without CVE-2026-143945 (26.x requires >=26.15.1)")


def run(*args):
    env = {"LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "DEBIAN_FRONTEND": "noninteractive"}
    if args[0] == "/usr/bin/dpkg" and "--install" in args:
        env["DPKG_FRONTEND_LOCKED"] = "true"  # held by patch()
    return subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE, env=env).stdout.strip()


def packages():
    # Enumerate to distinguish an absent package from a failed query.
    rows = run("/usr/bin/dpkg-query", "-W", "-f=" + r"${Package}\t${Version}\t${Architecture}\t${Status}\n")
    if not rows:
        raise RuntimeError("No package inventory")
    result = {}
    for row in rows.splitlines():
        name, version, arch, status = row.split("\t")
        if name not in ("nodejs", "nsolid") and not re.fullmatch(r"libnode\d+", name):
            continue
        if status.split()[-1] in ("not-installed", "config-files"):
            continue
        if name in result:
            raise RuntimeError("Ambiguous Node package architecture")
        result[name] = (version, arch, status)
    return result


def candidate(installed):
    update = False
    for name, (version, arch, status) in installed.items():
        upstream = version.split(":")[-1]
        if re.match(r"27\.0\.0[-~]alpha", upstream):
            alpha = re.fullmatch(r"27\.0\.0[-~]alpha\.0\.(\d+)\.(\d+)(?:-\d.*)?", upstream)
            if alpha and int(alpha[1]) >= 4:
                continue
            raise RuntimeError("Node 27 alpha needs separate vendor review (fixed in alpha.0.4.0)")
        if not upstream.startswith("26."):
            continue
        match = re.fullmatch(r"26\.(\d+)\.(\d+)(?:-.*)?", upstream)
        if not match:
            raise RuntimeError("Unknown Node 26 build")
        if (int(match[1]), int(match[2])) >= (15, 1):
            continue
        if (name != "nodejs" or arch != "amd64" or status != "install ok installed"
                or not re.fullmatch(r"26\.\d+\.\d+-1nodesource1", version)):
            raise RuntimeError("Affected Node package held, incomplete or outside qualified NodeSource amd64 scope")
        update = True
    return update


def check_idle():
    for exe in Path("/proc").glob("[0-9]*/exe"):
        try:
            path = os.readlink(exe)
        except (FileNotFoundError, ProcessLookupError):
            continue
        if path in (str(NODE), str(NODE) + " (deleted)"):
            raise RuntimeError("Stop workloads using the affected system Node before applying this update")


def check_npm(directory=Path("/usr/lib/node_modules/npm")):
    # The NodeSource preinst clears npm. Never discard locally added files.
    owned = set(run("/usr/bin/dpkg-query", "-L", "nodejs").splitlines())
    if (directory.is_symlink() or directory.parent.is_symlink()
            or any(str(p) not in owned for p in directory.rglob("*"))):
        raise RuntimeError("Unmanaged npm files or symlinks need review")


def verify_files():
    # Ubuntu minimal images can exclude documentation through dpkg path-exclude.
    # Do not exempt changed files or any runtime path.
    for line in run("/usr/bin/dpkg", "--verify", "nodejs").splitlines():
        if not re.fullmatch(r"missing\s+/usr/share/(?:doc|man)/.+", line):
            raise RuntimeError("Node package files differ from the distribution")


def patch(deb, apply):
    if not candidate(packages()):
        print("No in-scope NodeSource 26 upgrade required")
        return
    verify_deb(deb.read_bytes())
    if (not NODE.is_file() or NODE.is_symlink() or run("/usr/bin/dpkg-divert", "--list", str(NODE))
            or run("/usr/bin/dpkg", "--audit")):
        raise RuntimeError("Package drift or incomplete transaction. Inspect before retrying")
    verify_files()
    check_npm()
    check_idle()
    plan = run("/usr/bin/apt-get", "-s", "--no-download", "--no-remove", "--only-upgrade",
               "install", str(deb))
    actions = [line.split()[:2] for line in plan.splitlines() if line.startswith(("Inst ", "Conf ", "Remv "))]
    if actions != [["Inst", "nodejs"], ["Conf", "nodejs"]] or f"({TARGET} " not in plan:
        raise RuntimeError("Expected exactly one offline Node upgrade")
    if apply:
        # Prevent APT from changing the selection between final check and install.
        import fcntl
        with open("/var/lib/dpkg/lock-frontend", "a") as lock:
            fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not candidate(packages()):
                raise RuntimeError("Node package changed during update")
            check_idle()
            run("/usr/bin/dpkg", "--refuse-downgrade", "--install", str(deb))
        if (packages().get("nodejs") != (TARGET, "amd64", "install ok installed")
                or run(str(NODE), "--version") != "v26.15.1"):
            raise RuntimeError("Node post-install verification failed")
        check_idle()
        verify_files()
        print("Verified NodeSource Node.js 26.15.1")


if __name__ == "__main__":
    hook = Path(__file__).resolve()
    if hook.name not in ("node-check.py", "node-apply.py"):
        raise SystemExit("Run only as a signed OTA hook")
    patch(hook.with_name(DEB), hook.name == "node-apply.py")
