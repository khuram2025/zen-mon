#!/usr/bin/python3 -I
"""Plan or apply Ubuntu security fixes using only a signed release's Zentryc snapshot."""
import argparse
import configparser
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

HOST = "zentryc.com"
KEYRING = "/usr/share/keyrings/ubuntu-archive-keyring.gpg"
COMPONENTS = ("main", "restricted", "universe", "multiverse")
ROOT = Path("/opt/zenplus")
RECEIPT = Path("/var/lib/zenplus-updater/ubuntu-security-report.json")


def run(*args):
    return subprocess.check_output(args, text=True, timeout=60).strip()


def supported(stamp):
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", stamp):
        raise ValueError("Invalid Ubuntu snapshot ID")
    taken = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - taken
    if not timedelta(0) <= age < timedelta(days=7):
        raise ValueError("Snapshot outside the seven-day approval window")
    osinfo = platform.freedesktop_os_release()
    suite = osinfo.get("VERSION_CODENAME")
    if osinfo.get("ID") != "ubuntu" or suite not in ("jammy", "noble", "resolute"):
        raise ValueError("Unsupported Ubuntu series")
    return suite


def configure(directory, stamp, suite, enrollment, key):
    if not re.fullmatch(r"[0-9a-f-]{36}", enrollment) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", key):
        raise ValueError("Invalid enrollment credentials")
    directory.chmod(0o711)
    for name in ("empty", "lists", "archives"):
        path = directory / name
        path.mkdir()
        path.chmod(0o755)  # Allow _apt to traverse these even under a private service umask.
    # python-apt does not create the download staging directory in a custom archive cache.
    partial = directory / "archives" / "partial"
    partial.mkdir(mode=0o700)
    shutil.chown(partial, user="_apt", group="root")
    url = f"https://{HOST}/api/v1/ubuntu-snapshots/{stamp}/"
    (directory / "ubuntu.list").write_text("".join(
        f"deb [signed-by={KEYRING}] {url} {pocket} {' '.join(COMPONENTS)}\n"
        for pocket in (suite, suite + "-security")))
    auth = directory / "auth.conf"
    with os.fdopen(os.open(auth, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "w") as f:
        f.write(f"machine https://{HOST}/api/v1/ubuntu-snapshots/ login {enrollment} password {key}\n")
    config = directory / "apt.conf"
    config.write_text(f'''Dir::Etc::main "/dev/null";
Dir::Etc::parts "{directory}/empty";
Dir::Etc::sourcelist "{directory}/ubuntu.list";
Dir::Etc::sourceparts "{directory}/empty";
Dir::Etc::netrc "{auth}";
Dir::Etc::netrcparts "{directory}/empty";
Dir::State::lists "{directory}/lists";
Dir::State::status "/var/lib/dpkg/status";
Dir::Cache::archives "{directory}/archives";
Dir::Cache::pkgcache "";
Dir::Cache::srcpkgcache "";
Acquire::https::AllowRedirect "false";
Acquire::http::AllowRedirect "false";
Acquire::https::Proxy "DIRECT";
Acquire::Languages "none";
Acquire::PDiffs "false";
APT::Update::Error-Mode "any";
APT::Install-Recommends "false";
Dpkg::Options {{ "--force-confdef"; "--force-confold"; }};
''')
    return config


def trusted(version, suites):
    return any(o.trusted and o.origin == "Ubuntu" and o.site == HOST and o.archive in suites
               for o in version.origins)


def transaction(cache, apt_pkg, suite, stamp):
    required = []
    blocked = []
    goals = []
    security = {suite + "-security"}
    # A missing index must never produce a clean bill of health.
    files = {(f.archive, f.component, f.architecture) for f in cache._cache.file_list if f.site == HOST}
    for arch in apt_pkg.get_architectures():
        for pocket in (suite, suite + "-security"):
            for component in COMPONENTS:
                if (pocket, component, arch) not in files:
                    raise ValueError(f"Missing signed {pocket}/{component} index for {arch}")
    for pkg in cache:
        old = pkg.installed
        if old is None:
            continue
        # python-apt's VersionList is in descending Debian version order.
        target = next((v for v in pkg.versions if trusted(v, security)), None)
        if target is None or apt_pkg.version_compare(old.version, target.version) >= 0:
            continue
        required.append({"name": pkg.shortname, "architecture": old.architecture,
                         "installed": old.version, "required": target.version})
        if (pkg._pkg.selected_state == apt_pkg.SELSTATE_HOLD or not pkg.candidate
                or pkg.candidate.version != target.version
                or old.source_name != target.source_name):
            blocked.append(pkg.fullname)
        else:
            goals.append((pkg, target, pkg.is_auto_installed))
    for pkg, target, _ in goals:
        pkg.candidate = target
    for pkg, _, was_auto in goals:
        pkg.mark_install(auto_fix=False, from_user=not was_auto)
        pkg.mark_auto(was_auto)
    if cache.broken_count:
        blocked.append("Unresolved dependencies")
    changes = []
    for pkg in cache.get_changes():
        v = pkg.candidate
        if (pkg.marked_delete or pkg.marked_downgrade or pkg.marked_reinstall or not v
                or pkg._pkg.selected_state == apt_pkg.SELSTATE_HOLD
                or not trusted(v, security | {suite})
                or not v.uris or any(urlsplit(uri).hostname != HOST or urlsplit(uri).scheme != "https" for uri in v.uris)):
            blocked.append(pkg.fullname)
            continue
        changes.append({"package": pkg.fullname, "name": pkg.shortname, "architecture": v.architecture,
                        "from": pkg.installed.version if pkg.installed else None,
                        "to": v.version, "sha256": v.record["SHA256"]})
    selected = {(x["package"], x["to"]) for x in changes}
    blocked.extend(pkg.fullname for pkg, v, _ in goals if (pkg.fullname, v.version) not in selected)
    return {"snapshot": stamp, "suite": suite, "blocked": sorted(set(blocked)),
            "required": sorted(required, key=lambda p: (p["name"], p["architecture"])),
            "transaction": sorted(changes, key=lambda p: p["package"])}


def digest(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def inventory():
    rows = run("dpkg-query", "-W", "-f=${Package}\t${Architecture}\t${db:Status-Status}\t${Version}\n")
    return {(name, arch): (state, version)
            for name, arch, state, version in (line.split("\t") for line in rows.splitlines())}


def save(record):
    RECEIPT.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=RECEIPT.parent, delete=False, mode="w") as f:
        json.dump(record, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, RECEIPT)


def write_receipt(plan):
    packages = plan["required"]
    status = "blocked" if plan["blocked"] else "updates_needed" if packages else "meets_baseline"
    reason = f"{len(packages)} Ubuntu security updates; plan {digest(plan)}"
    if plan["blocked"]:
        reason += f"; held or unresolved: {', '.join(plan['blocked'])}"
    if len(packages) > 100:
        reason = "Listing first 100. " + reason
    record = {"assessment": {"baseline": plan["suite"] + "-" + plan["snapshot"], "status": status,
                             "reason": reason[:256], "packages": packages[:100]},
              "plan": plan, "plan_sha256": digest(plan), "snapshot": plan["snapshot"],
              "dpkg_sha256": hashlib.sha256(Path("/var/lib/dpkg/status").read_bytes()).hexdigest()}
    save(record)


def worker(stamp, action, expected):
    import apt
    import apt_pkg
    suite = supported(stamp)
    if run("dpkg", "--audit"):
        raise ValueError("An incomplete dpkg transaction needs attention")
    subprocess.run(["apt-get", "-q", "update"], stdout=sys.stderr, check=True, timeout=600)
    # Refresh and compare under the same system lock held through native APT commit.
    with apt_pkg.SystemLock():
        cache = apt.Cache(memonly=True)
        plan = transaction(cache, apt_pkg, suite, stamp)
        write_receipt(plan)
        print(json.dumps({"plan_sha256": digest(plan), **plan}), flush=True)
        if action == "plan":
            return
        if plan["blocked"] or expected != digest(plan):
            raise ValueError("Blocked or changed transaction; review a fresh plan")
        if plan["transaction"]:
            expected_inventory = inventory()
            for row in plan["transaction"]:
                expected_inventory[row["name"], row["architecture"]] = ("installed", row["to"])
            if not cache.commit(allow_unauthenticated=False):
                raise RuntimeError("APT transaction did not complete")
            if inventory() != expected_inventory or run("dpkg", "--audit"):
                raise RuntimeError("Installed inventory differs from the approved Ubuntu transaction")
            cache.open()
            after = transaction(cache, apt_pkg, suite, stamp)
            write_receipt(after)
            if after["required"] or after["blocked"] or run("dpkg", "--audit"):
                raise RuntimeError("Post-install Ubuntu security verification failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "apply"))
    parser.add_argument("snapshot")
    parser.add_argument("--plan-sha256")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Run as root on the target appliance")
    if args.action == "apply" and not re.fullmatch("[0-9a-f]{64}", args.plan_sha256 or ""):
        parser.error("apply requires the hash of the reviewed plan")
    save({"snapshot": args.snapshot, "assessment": {"baseline": "ubuntu-snapshot",
          "status": "unknown", "reason": "Snapshot assessment incomplete", "packages": []}})
    suite = supported(args.snapshot)
    credentials = configparser.ConfigParser(interpolation=None)
    credentials.read(ROOT / "updater/config/agent.conf")
    with tempfile.TemporaryDirectory(prefix="zenplus-ubuntu-") as scratch:
        config = configure(Path(scratch), args.snapshot, suite, credentials["appliance"]["id"],
                           credentials["appliance"]["api_key"])
        # libapt reads APT_CONFIG at first import. This process has not imported apt.
        os.environ.update(APT_CONFIG=str(config), LC_ALL="C", DEBIAN_FRONTEND="noninteractive")
        worker(args.snapshot, args.action, args.plan_sha256)


if __name__ == "__main__":
    main()
