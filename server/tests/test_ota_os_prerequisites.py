"""OS prerequisites hook: no package-mirror access unless a package is missing.

An update failed on an appliance that could not reach the Ubuntu mirrors:
the manifest's apt_install step always ran ``apt-get update`` (180 s
timeout) although every package was installed.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ensure-os-prerequisites.py"
ALL = ("snmp", "iputils-ping", "cloud-image-utils")


def run(tmp_path, installed, *, update_ok=True, installable=ALL):
    """Run the hook with fake dpkg-query/apt-get; returns (rc, stdout, stderr, apt calls)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "installed"
    state.write_text("\n".join(installed) + "\n")
    log = tmp_path / "apt.log"
    (bin_dir / "dpkg-query").write_text(f"""#!/bin/sh
for last; do :; done
grep -qx "$last" {state} && printf installed || exit 1
""")
    (bin_dir / "apt-get").write_text(f"""#!/bin/sh
echo "$@" >> {log}
for last; do :; done
case " $* " in
  *" update "*) {"exit 0" if update_ok else "echo 'Temporary failure resolving archive.ubuntu.com' >&2; exit 100"} ;;
esac
for p in "$@"; do case "$p" in -*|install|Dpkg*) ;; *)
  case " {' '.join(installable)} " in *" $p "*) echo "$p" >> {state} ;; *) echo "E: Unable to locate package $p" >&2; exit 100 ;; esac ;;
esac; done
""")
    for name in ("dpkg-query", "apt-get"):
        (bin_dir / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    result = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
    calls = log.read_text().splitlines() if log.exists() else []
    return result.returncode, result.stdout, result.stderr, calls


def test_all_installed_never_touches_apt_or_the_network(tmp_path):
    rc, out, _, calls = run(tmp_path, ALL)
    assert rc == 0 and calls == []
    assert "already installed" in out


def test_only_the_missing_package_is_installed_even_when_the_mirror_index_fails(tmp_path):
    rc, out, err, calls = run(tmp_path, ("snmp", "cloud-image-utils"), update_ok=False)
    assert rc == 0, err
    assert "apt-get update failed" in err
    installs = [c for c in calls if " install " in f" {c} "]
    assert installs and installs[0].endswith("install iputils-ping")
    assert "iputils-ping" in out


def test_a_required_package_that_cannot_be_installed_fails_the_update(tmp_path):
    rc, _, err, _ = run(tmp_path, ("cloud-image-utils",), update_ok=False, installable=())
    assert rc == 1
    assert "Required OS packages could not be installed: snmp, iputils-ping" in err


def test_an_optional_package_never_blocks_the_update(tmp_path):
    rc, out, err, calls = run(tmp_path, ("snmp",), installable=("snmp", "iputils-ping"))
    assert rc == 0, err
    assert "Optional OS packages not installed (continuing): cloud-image-utils" in err
    assert "OS prerequisites installed: iputils-ping" in out
    # The combined install failed on the optional package; each was retried alone.
    assert any(c.endswith("install iputils-ping") for c in calls)


def test_every_release_runs_the_hook_instead_of_apt_install():
    src = (ROOT / "scripts" / "build-release.py").read_text()
    body = src[src.index('    steps = [{"type": "run_hook", "script": "code/scripts/ota-preflight.py"'):
               src.index('"rollback_steps": [')]
    assert '"type": "apt_install"' not in body
    hook = body.index('"code/scripts/ensure-os-prerequisites.py"')
    assert body.index('"code/scripts/ota-create-backup.py"') < hook < body.index('"type": "apply_code"')
    assert os.access(SCRIPT, os.X_OK) and SCRIPT.read_text().startswith("#!/usr/bin/python3\n")


def test_hook_packages_match_the_installer():
    text = SCRIPT.read_text()
    packages = re.findall(r'"([a-z0-9.+-]+)"', text[text.index("REQUIRED ="):text.index("UPDATE_TIMEOUT")])
    assert sorted(packages) == sorted(ALL)
    install = (ROOT / "install.sh").read_text()
    for package in packages:
        assert re.search(rf"\b{re.escape(package)}\b", install), package


def test_apt_install_step_skips_apt_when_everything_is_installed(monkeypatch):
    from updater.steps import os_package
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "dpkg-query":
            return subprocess.CompletedProcess(cmd, 0, "installed" if cmd[-1] != "new-pkg" else "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(os_package.os, "geteuid", lambda: 0)
    monkeypatch.setattr(os_package.subprocess, "run", fake_run)
    os_package.apt_install({"packages": ["snmp", "iputils-ping"]}, "", None)
    assert all(c[0] == "dpkg-query" for c in calls)

    calls.clear()
    os_package.apt_install({"packages": ["snmp", "new-pkg"]}, "", None)
    apt = [c for c in calls if c[0] == "apt-get"]
    assert [c[-1] for c in apt] == ["update", "new-pkg"]
