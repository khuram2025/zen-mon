#!/usr/bin/python3 -I
"""Signed 1.25.81 offline maintenance hooks. Never reboot the host."""
import configparser
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

STATE = Path("/var/lib/zenplus-updater")
PLAN = STATE / "platform-plan.json"
RECEIPT = STATE / "platform-result.json"
CHROME = "google-chrome-stable"
REVIEW = STATE / "platform-review.json"
# Independent utilities only. No kernel, storage, database or shared library.
OPTIONAL = frozenset({CHROME, "tmux", "byobu", "lshw", "pci.ids", "xxd", "patch", "wget", "eject"})
CACHE = STATE / "vendor"
SAFE_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/root",
            "DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "l"}
APT = ["/usr/bin/apt-get", "-o", "Dir::Etc::sourcelist=/dev/null", "-o", "Dir::Etc::sourceparts=-",
       "-o", "Dir::Cache::pkgcache=", "-o", "Dir::Cache::srcpkgcache=",
       "-o", "Dpkg::Options::=--force-confold", "-o", "Acquire::Retries=0",
       "--no-remove", "--no-install-recommends"]


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def allowed(cgroup, enabled, start, end, clock):
    if re.search(r"/zenplus-updater-install@[a-f0-9]{64}-[0-9.]+\.service(?:\n|$)", cgroup):
        return True
    if not enabled or not re.search(r"/zenplus-updater\.service(?:\n|$)", cgroup):
        return False
    if start == end or not all(re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", s) for s in (start, end)):
        return False
    return start <= clock < end if start < end else clock >= start or clock < end


def in_window():
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read("/opt/zenplus/updater/config/agent.conf")
    return allowed(Path("/proc/self/cgroup").read_text(), cfg.getboolean("update", "auto_update", fallback=False),
                   cfg.get("update", "maintenance_window_start", fallback=""),
                   cfg.get("update", "maintenance_window_end", fallback=""),
                   datetime.now().strftime("%H:%M"))


def choose(rows, installed, compare):
    selected, blocked = {}, []
    for (n, arch), (old, status) in installed.items():
        if n not in rows:
            continue
        row = rows[n]
        if compare(old, row["version"]) >= 0:
            continue
        # Noble splits the native firmware package into an all-architecture
        # metapackage and 18 data packages. Only this tested transition is valid.
        firmware_split = ((n, arch, row["arch"]) == ("linux-firmware", "amd64", "all")
                          and old in (row["old"], "20240318.git3b128b60-0ubuntu2.27"))
        if ((arch != row["arch"] and not firmware_split) or status != "install ok installed"
                or (row["old"] and compare(old, row["old"]) < 0)):
            blocked.append(n)
        else:
            selected[n] = old
    for name, row in rows.items():
        if row["old"] is not None or any(n == name for n, _ in installed):
            continue
        if name in ("libfwupd3", "libdrm-amdgpu1"):
            parent = "fwupd"
        elif name.startswith("linux-firmware-"):
            parent = "linux-firmware"
        elif name.startswith("linux-headers-"):
            parent = "linux-headers-generic"
        elif name.startswith(("linux-modules-", "linux-image-")):
            parent = "linux-image-generic"
        else:
            raise ValueError("New package outside the approved dependency set")
        if parent in selected:
            selected[name] = None
    return dict(sorted(selected.items())), sorted(set(blocked))


def docker_package(name):
    return name == "containerd.io" or name.startswith("docker-")


def partition(selected, blocked):
    """A held or unsupported member leaves the whole container runtime unchanged."""
    deferred = OPTIONAL.intersection(blocked)
    if any(docker_package(n) for n in blocked):
        deferred = deferred.union(n for n in [*selected, *blocked] if docker_package(n))
    return ({n: v for n, v in selected.items() if n not in deferred},
            sorted(set(blocked) - deferred), sorted(deferred))


def describe(rows, installed, names, compare, blocked):
    details = []
    for (n, arch), (old, status) in sorted(installed.items()):
        if n not in names or n not in rows:
            continue
        r = rows[n]
        if compare(old, r["version"]) >= 0:
            continue
        if n not in blocked:
            reason = "Deferred with Docker group"
        elif status != "install ok installed":
            reason = "Package held or not ready"
        elif arch != r["arch"] and n != "linux-firmware":
            reason = "Architecture mismatch"
        elif r["old"] and compare(old, r["old"]) < 0:
            reason = "Below minimum"
        else:
            reason = "Unsupported package transition"
        details.append(dict(name=n, architecture=arch, installed=old, minimum=r["old"],
                            required=r["version"], reason=reason))
    return details


def command(*args, timeout=90):
    return subprocess.run(args, check=True, capture_output=True, env=SAFE_ENV, timeout=timeout,
                          text=True, errors="replace").stdout


def validate_file(path, name, row):
    if path.is_symlink() or path.stat().st_size != row["size"] or digest(path) != row["sha256"]:
        raise ValueError("Package integrity mismatch: " + name)
    control = command("/usr/bin/dpkg-deb", "-f", str(path), "Package", "Architecture", "Version")
    if dict(l.split(": ", 1) for l in control.splitlines()) != {
            "Package": name, "Architecture": row["arch"], "Version": row["version"]}:
        raise ValueError("Wrong package identity: " + name)


def chrome_file(row, fetch):
    # Only an already installed browser qualifies. Do not republish Google's binary.
    if not row["url"].startswith("https://dl.google.com/linux/chrome-stable/deb/pool/main/g/google-chrome-stable/"):
        raise ValueError("Unexpected Chrome URL")
    CACHE.mkdir(mode=0o700, exist_ok=True)
    if CACHE.is_symlink() or CACHE.stat().st_uid or CACHE.stat().st_mode & 0o077:
        raise ValueError("Unsafe vendor cache")
    target = CACHE / (row["sha256"] + ".deb")
    if fetch and not target.exists():
        with tempfile.NamedTemporaryFile(dir=CACHE) as tmp:
            command("/usr/bin/curl", "-q", "--proto", "=https", "--fail", "--silent",
                    "--max-time", "180", "--connect-timeout", "15", "--max-filesize", str(row["size"]),
                    "-o", tmp.name, row["url"], timeout=190)
            validate_file(Path(tmp.name), CHROME, row)
            os.link(tmp.name, target)
    return target


def check_services():
    command("/usr/bin/systemctl", "is-active", "--quiet", "docker")
    command("/usr/bin/pg_isready", "-q")
    for _ in range(36):
        try:
            if command("/usr/bin/docker", "exec", "zenplus-clickhouse", "clickhouse-client",
                       "--query", "SELECT 1", timeout=5).strip() == "1":
                return
        except subprocess.SubprocessError:
            pass
        time.sleep(2)
    raise RuntimeError("ClickHouse health check failed")


class ReviewRequired(RuntimeError):
    pass


def storage_shortage(selected):
    # These signed payloads have no boot files, boot triggers or maintainer
    # scripts. libheif1 activates ldconfig only. All other plans keep 512 MiB.
    userspace = {"libheif1", "libheif-plugin-aomdec", "libheif-plugin-aomenc",
                 "libheif-plugin-libde265", "tmux", "lshw", "pci.ids", "xxd", "patch", "wget", "eject"}
    boot = 256 if selected.keys() <= userspace else 512
    shortages = []
    for path, required in (("/", 8192), ("/boot", boot), ("/var", 2048)):
        free = shutil.disk_usage(path).free // 1024**2
        if free < required:
            shortages.append(f"{path} has {free} MiB free, needs {required} MiB")
    return ". ".join(shortages)


def refuse(save, manifest, state, blocked, details, shortage=""):
    save(REVIEW, dict(release=manifest["version"], update_id=manifest["update_id"],
                      state=state, blocked=blocked, details=details, shortage=shortage), 0o644)
    summary = ", ".join(blocked)
    if len(summary) > 165:
        summary = summary[:162].rsplit(", ", 1)[0] + "..."
    first = next((d for d in details if d["name"] in blocked), None)
    why = (f" {first['name']} {first['installed']} ({first['reason']}, minimum {first['minimum']}, "
           f"target {first['required']})") if first else ""
    message = f"{len(blocked)} blocked: {summary}.{why}" if blocked else shortage
    if state == "dependency_review" and not blocked:
        message = "APT could not resolve the offline package set. Check dpkg status and holds."
    elif state == "dependency_review":
        message = f"{blocked[0]} {first['reason']}. {len(blocked)} affected"
    raise ReviewRequired(f"Platform review ({state}) {message} Full report {REVIEW}")


def solver_review(exc, rows, selected):
    """Return one bounded reason per signed target. Never forward APT text."""
    issues = {}
    for line in ((exc.stdout or "") + "\n" + (exc.stderr or "")).splitlines():
        match = re.match(
            r"^ +([a-z0-9+.-]+)(?::amd64)? : (PreDepends|Depends|Breaks|Conflicts): "
            r"([a-z0-9][a-z0-9+.-]{1,79})(?::(?:amd64|any))?(?= |$)"
            r"(?: \(((?:>=|<=|=|>>|<<) [0-9][0-9A-Za-z.+:~-]{0,63})\))?", line)
        if not match:
            continue
        name, relation, dependency, version = match.groups()
        if name not in selected or name in issues:
            continue
        row = rows[name]
        reason = f"APT {relation}: {dependency}" + (f" ({version})" if version else "")
        issues[name] = dict(name=name, architecture=row["arch"], installed=selected[name] or "absent",
                            minimum=row["old"], required=row["version"], reason=reason)
    return list(issues.values())


def solve(paths, rows, verify):
    if not paths:
        return []
    result = command(*APT, "-s", "install", *paths.values())
    verify(result, {n: rows[n]["version"] for n in paths})
    return list(paths.values())


def simulate(root, rows, selected, fetch, verify):
    paths = {}
    for name in sorted(selected):
        row = rows[name]
        file = chrome_file(row, fetch) if name == CHROME else root / "z-platform" / (name + ".deb")
        validate_file(file, name, row)
        paths[name] = str(file)
    try:
        return solve(paths, rows, verify), set()
    except subprocess.CalledProcessError as exc:
        # Retry once for named, independent dependency failures. Never suppress
        # integrity errors, a changed action list, or a failed second simulation.
        if exc.returncode != 100:
            raise
        failed = set(re.findall(r"^ +([a-z0-9+.-]+)(?::amd64)? : (?:Pre)?Depends:",
                                exc.stdout or "", re.M))
        if not failed or not failed <= (OPTIONAL & paths.keys()):
            raise
        kept = {n: p for n, p in paths.items() if n not in failed}
        return solve(kept, rows, verify), failed


def execute(root, apply):
    # apply_code rechecks the exact signed inventory after both hooks.
    # The hook runs in a separate Python process without the updater's -B.
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(root / "code/updater"))
    import unified_os as oslayer
    manifest = json.loads((root / "manifest.json").read_bytes())
    directory = root / "code/updater/noble"
    if (manifest["version"] != "1.25.81"
            or digest(directory / "platform.json") != manifest["platform"]["policy_sha256"]):
        raise ValueError("Unexpected platform policy")
    rows = json.loads((directory / "platform.json").read_bytes())
    baseline, info, installed = oslayer.facts(directory)
    state = info["state"]
    shortage = ""
    selected, blocked, deferred, details = {}, [], [], []
    if RECEIPT.exists() and json.loads(RECEIPT.read_bytes()).get("state") in ("repair_required", "in_progress"):
        raise RuntimeError("An interrupted platform transaction needs review before retrying")
    if state == "eligible":
        import apt_pkg
        selected, blocked = choose(rows, installed, apt_pkg.version_compare)
        selected, hard, deferred = partition(selected, blocked)
        details = describe(rows, installed, deferred + hard, apt_pkg.version_compare, blocked)
        blocked = hard
        if info["blocked"]:
            blocked = sorted(set(blocked + info["blocked"]))
            details.extend(oslayer.package_review(baseline["packages"], installed,
                                                  info["security"] + info["updates"], apt_pkg.version_compare))
        if blocked:
            state = "blocked"
        elif not selected:
            state = "deferred" if deferred else "current"
        elif not in_window():
            state = "maintenance_required"
        elif (shortage := storage_shortage(selected)):
            state = "storage_required"
        elif not Path("/boot/vmlinuz-" + os.uname().release).exists():
            state = "unverified_boot"
        elif Path("/var/lib/dkms").is_dir() and any(Path("/var/lib/dkms").iterdir()):
            state = "driver_review"
        elif command("/usr/bin/dpkg", "--audit").strip():
            state = "repair_required"
        elif set(command("/usr/bin/docker", "ps", "--format", "{{.Names}}").split()) - {
                "zenplus-clickhouse", "zenplus-keeper"}:
            state = "workload_review"
    if state not in ("eligible", "current", "deferred"):
        # Fail at planning time, while services are still running. Do not
        # acknowledge a skipped platform transaction as an installation.
        refuse(oslayer.save, manifest, state, blocked, details, shortage)
    paths = []
    prior = json.loads(PLAN.read_bytes()) if apply else {}
    chrome_pending = False
    if state == "eligible":
        check_services()
        if CHROME in selected:
            if not apply:
                try:
                    chrome_file(rows[CHROME], True)
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                    if exc.cmd[0] != "/usr/bin/curl":
                        raise
                    chrome_pending = True
            else:
                chrome_pending = prior.get("chrome_pending", False)
            if chrome_pending:
                del selected[CHROME]
        try:
            paths, skipped = simulate(root, rows, selected, False, oslayer.verify_simulation)
        except subprocess.CalledProcessError as exc:
            if exc.cmd[0] != APT[0] or exc.returncode != 100:
                raise
            issues = solver_review(exc, rows, selected)
            # Put the actionable reason first for executors with short error fields.
            names = [item["name"] for item in issues]
            refuse(oslayer.save, manifest, "dependency_review", names, issues + details)
        for name in sorted(skipped | ({CHROME} if chrome_pending else set())):
            selected.pop(name, None)
            deferred.append(name)
            row = describe(rows, installed, [name], apt_pkg.version_compare, [name])[0]
            row["reason"] = "Vendor download unavailable" if chrome_pending and name == CHROME else "Unmet dependency"
            details.append(row)
        if not selected:
            state = "deferred"
    record = dict(release=manifest["version"], update_id=manifest["update_id"],
                  state=state, selected=selected, blocked=deferred, details=details, chrome_pending=chrome_pending)
    if deferred:
        print("Packages deferred for review:", ", ".join(deferred))
    if not apply:
        oslayer.save(PLAN, record, 0o600)
        REVIEW.unlink(missing_ok=True)
        print("Platform plan", state, len(selected), "packages")
        return
    if prior != record:
        raise ValueError("Platform eligibility or inventory changed since simulation")
    if not paths:
        oslayer.save(RECEIPT, dict(record, applied=[]), 0o644)
        PLAN.unlink()
        print("Platform maintenance", state)
        return
    expected = dict(installed)
    for name in selected:
        row = rows[name]
        if name == "linux-firmware" and row["arch"] == "all":
            expected.pop((name, "amd64"), None)
        expected[name, row["arch"]] = row["version"], "install ok installed"
    oslayer.save(RECEIPT, dict(record, state="in_progress", applied=[]), 0o644)
    try:
        # No repository candidates are visible. APT orders pre-dependencies
        # and enforces its native locks, removal, downgrade and hold guards.
        with tempfile.NamedTemporaryFile(dir=STATE, delete=False, prefix="platform-", suffix=".log") as log:
            subprocess.run([*APT, "-y", "install", *paths], stdout=log, stderr=subprocess.STDOUT,
                           env=SAFE_ENV, check=True, timeout=850)
        if command("/usr/bin/dpkg", "--audit").strip() or oslayer.inventory() != expected:
            raise RuntimeError("Platform inventory verification failed")
        if "linux-image-generic" in selected:
            for label in ("vmlinuz", "initrd.img"):
                if not Path("/boot/" + label + "-6.8.0-163-generic").is_file():
                    raise RuntimeError("Kernel boot files incomplete")
            if "6.8.0-163-generic" not in Path("/boot/grub/grub.cfg").read_text():
                raise RuntimeError("Kernel missing from boot menu")
        check_services()
    except Exception:
        oslayer.save(RECEIPT, dict(record, state="repair_required", applied=[]), 0o644)
        raise
    oslayer.save(RECEIPT, dict(record, state="deferred" if deferred else "verified", applied=sorted(selected)), 0o644)
    PLAN.unlink()
    print("Verified", len(selected), "maintenance packages. Reboot remains manual")


if __name__ == "__main__":
    path = Path(__file__).resolve()
    if os.geteuid() or len(sys.argv) != 1 or path.name not in ("platform-plan.py", "platform-apply.py"):
        raise SystemExit("Requires the signed platform release")
    try:
        execute(path.parents[1], path.name == "platform-apply.py")
    except (RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
    except subprocess.SubprocessError as exc:
        raise SystemExit(f"Platform check failed in {Path(exc.cmd[0]).name}. Review package and service health.") from None
