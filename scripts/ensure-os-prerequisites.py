#!/usr/bin/python3
"""OTA hook: make sure the OS packages every appliance needs are installed.

Replaces the manifest's ``apt_install`` step, which always ran
``apt-get update`` first: on an appliance that cannot reach the Ubuntu
mirrors (a customer firewall or proxy) that timed out after 180 s and failed
the whole update even though every package was already installed. Being a
hook, this runs from the signed package, so it also applies when an older
updater installs the release.

- All packages installed: nothing to do, no network access at all.
- A package missing: ``apt-get update`` (failure tolerated: the existing
  package index may still be enough) and ``apt-get install`` of the missing
  ones only. A REQUIRED package that still cannot be installed fails the
  update before any code changes; an OPTIONAL one is reported and skipped.

Keep the lists in step with install.sh's core ``apt-get install`` line.
Standard library only; runs as root under every updater version.
"""
import os
import subprocess
import sys

# Monitoring needs these: net-snmp tools and ICMP checks.
REQUIRED = ("snmp", "iputils-ping")
# Only needed to build remote-sensor VM images (cloud-localds); the sensor
# page already explains when it is missing.
OPTIONAL = ("cloud-image-utils",)
UPDATE_TIMEOUT = 180
INSTALL_TIMEOUT = 300
RETRY_TIMEOUT = 120  # per package; worst case 180 + 300 + 3 x 120 s, under the 900 s hook limit
APT_OPTIONS = ["-y", "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold"]


def installed(package):
    try:
        result = subprocess.run(["dpkg-query", "-W", "-f=${db:Status-Status}", package],
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip() == "installed"


def apt(args, timeout):
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive", "APT_LISTCHANGES_FRONTEND": "none",
           "NEEDRESTART_MODE": "a"}
    try:
        result = subprocess.run(["apt-get", *APT_OPTIONS, *args], capture_output=True, text=True,
                                timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout} s"
    except OSError as exc:
        return False, str(exc)
    detail = (result.stderr.strip() or result.stdout.strip())[-500:]
    return result.returncode == 0, detail


def main():
    missing = [p for p in REQUIRED + OPTIONAL if not installed(p)]
    if not missing:
        print("OS prerequisites already installed: " + ", ".join(REQUIRED + OPTIONAL))
        return 0
    print("Installing missing OS packages: " + ", ".join(missing))
    ok, detail = apt(["update"], UPDATE_TIMEOUT)
    if not ok:
        print(f"apt-get update failed ({detail}); trying the existing package index", file=sys.stderr)
    ok, detail = apt(["install", *missing], INSTALL_TIMEOUT)
    if not ok:
        # Try one at a time so an optional package cannot block a required one.
        for package in missing:
            apt(["install", package], RETRY_TIMEOUT)
    still = [p for p in missing if not installed(p)]
    required = [p for p in still if p in REQUIRED]
    if required:
        print("Required OS packages could not be installed: " + ", ".join(required)
              + ". The appliance needs access to the Ubuntu package mirrors (or a local mirror) once. "
              + f"Last apt error: {detail}", file=sys.stderr)
        return 1
    if still:
        print("Optional OS packages not installed (continuing): " + ", ".join(still), file=sys.stderr)
    print("OS prerequisites installed: " + ", ".join(p for p in missing if p not in still))
    return 0


if __name__ == "__main__":
    sys.exit(main())
