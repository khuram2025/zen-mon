#!/usr/bin/python3 -I
"""Offline, upgrade-only Ubuntu layer of a signed ZenPlus release.

Run plan and apply as separate signed hooks. Only the report mode reads the
installed catalog. No apt source change, network fetch, service stop or reboot.
"""
from datetime import datetime, timezone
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

STATE = Path("/var/lib/zenplus-updater")
RECEIPT = STATE / "os-release.json"
PLAN = STATE / "os-release.plan"
ALLOWED = {"libcaca0", "liberror-perl", "distro-info", "python3-distro-info", "dmidecode", "jq", "libjq1"}
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C",
       "DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "l"}


def run(*args, locked=False):
    env = dict(ENV, DPKG_FRONTEND_LOCKED="true") if locked else ENV
    return subprocess.run(args, check=True, env=env, text=True, capture_output=True, timeout=120).stdout


def sha(data):
    return hashlib.sha256(data).hexdigest()


def save(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as out:
        json.dump(data, out, sort_keys=True)
        out.flush()
        os.fsync(out.fileno())
        os.fchmod(out.fileno(), mode)
    os.replace(out.name, path)


def load(directory):
    policy = json.loads((directory / "policy.json").read_bytes())
    raw = (directory / "catalog.json").read_bytes()
    if sha(raw) != policy["catalog_sha256"] or policy["suite"] != "noble" or policy["arch"] != "amd64":
        raise ValueError("Invalid Ubuntu catalog")
    catalog = json.loads(raw)
    if not policy["packages"] or not policy["packages"].keys() <= ALLOWED:
        raise ValueError("Package outside approved scope")
    for n, row in policy["packages"].items():
        if row["version"] != catalog[n][["security", "updates"].index(row["pocket"])]:
            raise ValueError("Package does not match the frozen index")
    return policy, catalog


def eligibility(policy, system, machine, now):
    if (system.get("ID"), system.get("VERSION_CODENAME"), machine) != ("ubuntu", "noble", "x86_64"):
        return "unsupported"
    for pocket in ("security", "updates"):
        delta = now - datetime.fromisoformat(policy[pocket]["date"])
        if not 0 <= delta.total_seconds() < 7*86400:
            return "expired"
    return "eligible"


def inventory():
    result = {}
    for line in run("/usr/bin/dpkg-query", "-W", "-f=" + r"${Package}\t${Architecture}\t${Version}\t${Status}\n").splitlines():
        name, arch, version, status = line.split("\t")
        if status.endswith(" installed"):
            result[name, arch] = version, status
    if ("dpkg", "amd64") not in result:
        raise ValueError("Missing native dpkg package")
    return result


def compare(policy, catalog, installed, compare_versions):
    security, updates, selected, blocked = [], [], {}, []
    for (name, arch), (old, status) in sorted(installed.items()):
        sec, upd = catalog.get(name, (None, None))
        required = sec if sec and compare_versions(sec, old) > 0 else None
        target = required or (upd if upd and compare_versions(upd, old) > 0 else None)
        if not target:
            continue
        item = dict(name=name, architecture=arch, installed=old, required=target)
        (security if required else updates).append(item)
        row = policy["packages"].get(name)
        if not row or row["version"] != target:
            continue
        if status != "install ok installed" or arch != row["arch"] or arch not in ("amd64", "all"):
            blocked.append(name)
        else:
            selected[name] = old
    return security, updates, selected, blocked


def facts(directory):
    policy, catalog = load(directory)
    now = datetime.now(timezone.utc)
    state = eligibility(policy, platform.freedesktop_os_release(), platform.machine(), now)
    info = dict(baseline="noble-" + policy["security"]["date"][:10], state=state,
                catalog=policy["catalog_sha256"], kernel=platform.release(), checked_at=now.isoformat(),
                reboot_required=Path("/run/reboot-required").exists(), security=[], updates=[],
                blocked=[], selected={}, installed_count=0)
    if state != "eligible":
        return policy, info, {}
    try:
        import apt_pkg
    except ImportError:
        info["state"] = "unknown"
        return policy, info, {}
    apt_pkg.init()
    installed = inventory()
    security, updates, selected, blocked = compare(policy, catalog, installed, apt_pkg.version_compare)
    info.update(security=security, updates=updates, selected=selected, blocked=blocked,
                installed_count=len(installed))
    return policy, info, installed


def old_boot_kernel(installed, running):
    """Detect a fallback boot after the updater installed the Noble GA kernel."""
    match = re.fullmatch(r"6\.8\.0-(\d+)-generic", running or "")
    return (bool(match) and int(match[1]) < 163
            and ("linux-image-6.8.0-163-generic", "amd64") in installed)


def portal_report(info, status, reason):
    pending = info["security"] + info["vendor"] + info["updates"]
    limit = 1024
    if len(pending) > limit:
        reason = f"Showing first {limit} of {len(pending)} pending packages. " + reason
    return dict(status=status, baseline=info["baseline"], reason=reason[:256],
                packages=pending[:limit], pending_total=len(pending),
                truncated=len(pending) > limit)


def package_review(rows, installed, pending, compare):
    """Use the installed signed policy, without trusting old reasons after a policy change."""
    result = []
    for p in pending:
        n, a, old = p["name"], p["architecture"], p["installed"]
        row = rows.get(n)
        if not row:
            continue
        reason = None
        if installed[n, a][1] != "install ok installed":
            reason = "Package held or not ready"
        elif a != row["arch"] and not (n == "linux-firmware" and a == "amd64" and
                old in (row["old"], "20240318.git3b128b60-0ubuntu2.27")):
            reason = "Unsupported architecture or package transition"
        elif row.get("old") and compare(old, row["old"]) < 0:
            reason = "Below minimum"
        if reason:
            result.append({**p, "minimum": row.get("old"), "required": row["version"], "reason": reason})
    return result


def report():
    directory = Path(__file__).resolve().parent / "noble"
    policy, info, installed = facts(directory)
    info["applied"] = []
    if RECEIPT.is_file():
        receipt = json.loads(RECEIPT.read_bytes())
        if receipt.get("catalog") == info["catalog"]:
            info["applied"] = receipt["applied"]
            info["release"] = receipt["release"]
    platform_result = STATE / "platform-result.json"
    if platform_result.is_file():
        result = json.loads(platform_result.read_bytes())
        info["maintenance"] = {k: result[k] for k in ("release", "state", "blocked", "applied")}
        info["maintenance"]["details"] = result.get("details", [])
    review_file = STATE / "platform-review.json"
    if review_file.is_file():
        failure = json.loads(review_file.read_bytes())
        info["preflight"] = {k: failure[k] for k in ("release", "state", "blocked", "details")}
        info["preflight"]["shortage"] = failure.get("shortage", "")
    vendor = []
    info["review"] = []
    if installed and (directory / "platform.json").is_file():
        import apt_pkg
        packages = json.loads((directory / "platform.json").read_bytes())
        for (name, arch), (old, _) in installed.items():
            if name not in packages or not (name.startswith("docker-") or name in ("containerd.io", "google-chrome-stable")):
                continue
            target = packages[name]["version"]
            if apt_pkg.version_compare(old, target) < 0:
                vendor.append(dict(name=name, architecture=arch, installed=old, required=target))
        info["review"] = package_review({**policy["packages"], **packages}, installed,
                                         info["security"] + info["updates"] + vendor,
                                         apt_pkg.version_compare)
    info["vendor"] = vendor
    info["kernel_review"] = old_boot_kernel(installed, info.get("kernel")) and not info["reboot_required"]
    security, updates = info["security"], info["updates"]
    info.update(security_count=len(security), updates_count=len(updates))
    if info["state"] == "eligible":
        maintenance = info.get("maintenance", {})
        if info["kernel_review"]:
            info["state"] = "kernel_review"
        elif maintenance.get("state") in ("in_progress", "repair_required"):
            info["state"] = "repair_required"
        elif info["blocked"]:
            info["state"] = "blocked"
        elif security or updates or vendor:
            info["state"] = "updates_needed"
        elif info["reboot_required"]:
            info["state"] = "reboot_required"
        else:
            info["state"] = "meets_baseline"
    status = {"expired": "unknown", "repair_required": "unknown", "reboot_required": "updates_needed"}.get(info["state"], info["state"])
    reason = (f"Snapshot: {len(security)} security, {len(updates)} routine, {len(vendor)} vendor pending, "
              f"reboot {'required' if info['reboot_required'] else 'not requested'}")
    if info["kernel_review"]:
        status = "updates_needed"
        reason = "An older kernel is running after the target kernel was installed. Check the boot selection."
    if info["state"] == "repair_required":
        reason = "Platform transaction incomplete. Verify package health before retrying."
    if info["state"] == "unknown":
        reason = "Ubuntu package comparison unavailable"
    if info["state"] in ("unsupported", "expired"):
        reason = "OS baseline " + info["state"] + ". A fresh matching signed catalog is required"
    info["portal"] = portal_report(info, status, reason)
    return info


def verify_simulation(output, expected):
    found = {"Inst": {}, "Conf": {}}
    for line in output.splitlines():
        if line.startswith(("Remv ", "Purg ")):
            raise ValueError("Removal refused")
        if line.startswith(("Inst ", "Conf ")):
            m = re.match(r"^(Inst|Conf) (\S+)(?: \[[^]]+\])? \(([^ )]+)", line)
            if not m or m[2].removesuffix(":amd64") in found[m[1]]:
                raise ValueError("Ambiguous package plan")
            found[m[1]][m[2].removesuffix(":amd64")] = m[3]
    if not expected or found != {"Inst": expected, "Conf": expected}:
        raise ValueError("Unexpected dependencies or package versions")


def simulate(directory, packages, selected):
    if not selected:
        return []
    if shutil.disk_usage("/").free < 2 * 1024**3 or run("/usr/bin/dpkg", "--audit").strip():
        raise ValueError("Storage or package health precondition failed")
    paths = []
    for name in sorted(selected):
        row = packages[name]
        deb = directory / (name + ".deb")
        if deb.is_symlink() or deb.stat().st_size != row["size"] or sha(deb.read_bytes()) != row["sha256"]:
            raise ValueError("Ubuntu payload integrity check failed")
        control = run("/usr/bin/dpkg-deb", "-f", str(deb), "Package", "Architecture", "Version")
        fields = dict(line.split(": ", 1) for line in control.splitlines())
        if fields != {"Package": name, "Architecture": row["arch"], "Version": row["version"]}:
            raise ValueError("Unexpected Debian control metadata")
        for line in run("/usr/bin/dpkg", "--verify", name).splitlines():
            if not re.fullmatch(r"missing\s+/usr/share/(?:doc|man)/.+", line):
                raise ValueError("Local package file drift: " + name)
        paths.append(str(deb))
    # Simulation only. Ignore all mirror indexes so newer local candidates
    # cannot override the offline .debs. The transaction itself uses dpkg.
    simulation = run("/usr/bin/apt-get", "-s", "-o", "Dir::Etc::sourcelist=/dev/null",
                     "-o", "Dir::Etc::sourceparts=-", "-o", "Dir::Cache::pkgcache=",
                     "-o", "Dir::Cache::srcpkgcache=", "--no-remove",
                     "--only-upgrade", "--no-install-recommends", "install", *paths)
    verify_simulation(simulation, {k: packages[k]["version"] for k in selected})
    return paths


def execute(root, apply):
    import fcntl
    manifest = json.loads((root / "manifest.json").read_bytes())
    base = root / "code/updater/noble"
    if sha((base / "policy.json").read_bytes()) != manifest["os_baseline"]["policy_sha256"]:
        raise ValueError("OS policy differs from the signed release")
    with open("/var/lib/dpkg/lock-frontend", "a") as lock:
        fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        policy, info, installed = facts(base)
        # A hold on one member defers the entire approved group.
        selected = {} if info["blocked"] else info["selected"]
        record = dict(release=manifest["version"], update_id=manifest["update_id"],
                      catalog=info["catalog"], state=info["state"], blocked=info["blocked"],
                      selected=selected)
        paths = simulate(root / "hooks/ubuntu", policy["packages"], selected)
        if not apply:
            save(PLAN, record, 0o600)
            print("OS preflight", info["state"], len(selected), "approved upgrades", len(info["blocked"]), "blocked")
            return
        if json.loads(PLAN.read_bytes()) != record:
            raise ValueError("OS plan changed after preflight")
        if paths:
            expected = dict(installed)
            for name in selected:
                row = policy["packages"][name]
                expected[name, row["arch"]] = row["version"], "install ok installed"
            run("/usr/bin/dpkg", "--refuse-downgrade", "--force-confold", "--install", *paths, locked=True)
            if inventory() != expected or run("/usr/bin/dpkg", "--audit").strip():
                raise RuntimeError("OS transaction differs from approved result. Inspect dpkg before retrying")
        save(RECEIPT, dict(release=manifest["version"], catalog=info["catalog"],
                           applied=sorted(selected)), 0o644)
        PLAN.unlink()
        print("OS applied", len(selected), "verified upgrades. Reboot is operator controlled")


if __name__ == "__main__":
    hook = Path(__file__).resolve()
    if hook.name in ("os-plan.py", "os-apply.py") and len(sys.argv) == 1:
        execute(hook.parents[1], hook.name == "os-apply.py")
    elif sys.argv[1:] == ["--report"]:
        print(json.dumps(report()))
    else:
        raise SystemExit("Use --report or run from the signed OTA")
