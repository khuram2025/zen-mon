"""The Linux agent install script served at /api/v1/agents/install.sh.

The script used to demand an enrollment token the dashboard never passed and
started the agent without its service command, so no Linux host could be
installed from the appliance. It now installs with the controller address
only, like Windows, and hands configuration to ``zenplus-agent
install-service``. Run here with stub commands; nothing touches the host.
"""
import hashlib
import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from app.api.v1.agents import _INSTALL_SH

pytestmark = pytest.mark.skipif(
    not Path("/run/systemd/system").is_dir(), reason="script requires a systemd host")

AGENT_STUB = """#!/bin/sh
printf '%s\\n' "$@" > "$STUB_LOG/agent-args"
"""

CURL_STUB = """#!/usr/bin/env bash
out=""; url=""; prev=""
for a in "$@"; do
  [ "$prev" = "-o" ] && out="$a"
  case "$a" in http*) url="$a";; esac
  prev="$a"
done
printf '%s\\n' "$*" >> "$STUB_LOG/curl"
case "$url" in
  *"/api/v1/agents/packages/manifest?platform=linux"*) cat "$STUB_DIR/manifest.json";;
  *"/api/v1/agents/packages/linux/versions/1.14.4?arch=amd64") cp "$STUB_DIR/pkg.tar.gz" "$out";;
  *) exit 22;;
esac
"""


def _package() -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for name, data, mode in (("zenplus-agent", AGENT_STUB.encode(), 0o755),
                                 ("README.txt", b"readme", 0o644)):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), mode
            tar.addfile(info, io.BytesIO(data))
    return raw.getvalue()


@pytest.fixture
def host(tmp_path):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in {
        "curl": CURL_STUB,
        "id": "#!/bin/sh\necho 0\n",
        "uname": "#!/bin/sh\necho x86_64\n",
        "systemctl": "#!/bin/sh\nexit 0\n",
    }.items():
        (stubs / name).write_text(body)
        (stubs / name).chmod(0o755)
    data = tmp_path / "data"
    data.mkdir()
    pkg = _package()
    (data / "pkg.tar.gz").write_bytes(pkg)
    (data / "manifest.json").write_text(json.dumps({
        "platform": "linux", "latest_version": "1.14.4",
        "sha256": hashlib.sha256(pkg).hexdigest().upper(),
        "file_name": "zenplus-agent-1.14.4.tar.gz",
    }))
    logs = tmp_path / "logs"
    logs.mkdir()
    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "agent.env").write_text("ZENPLUS_ENROLLMENT_TOKEN=old\n")
    script = tmp_path / "install.sh"
    script.write_text(_INSTALL_SH)

    def run(**env):
        full = {
            "PATH": f"{stubs}:{os.environ['PATH']}",
            "STUB_DIR": str(data), "STUB_LOG": str(logs),
            "ZENPLUS_AGENT_PREFIX": str(tmp_path / "opt"),
            "ZENPLUS_AGENT_CONFIG": str(etc / "agent.yaml"),
            **env,
        }
        return subprocess.run(["bash", str(script)], env=full, capture_output=True, text=True, timeout=60)

    return run, tmp_path, data, logs


def test_installs_with_the_controller_address_only(host):
    run, root, _, logs = host
    result = run(ZENPLUS_CONTROLLER_URL="https://zenplus.example.com/")
    assert result.returncode == 0, result.stderr
    binary = root / "opt" / "zenplus-agent"
    assert binary.is_file() and os.access(binary, os.X_OK)
    assert not (root / "opt" / "zenplus-agent.new").exists()
    args = (logs / "agent-args").read_text().split()
    assert args == ["install-service", "--config", str(root / "etc" / "agent.yaml"),
                    "--controller-url", "https://zenplus.example.com"]
    # The stale token file from the old script is removed.
    assert not (root / "etc" / "agent.env").exists()
    assert "Pending authorization" in result.stdout
    # The pinned version from the manifest is downloaded, not "latest".
    assert "/packages/linux/versions/1.14.4" in (logs / "curl").read_text()


def test_private_ca_is_used_for_downloads_and_passed_to_the_agent(host):
    run, root, _, logs = host
    ca = root / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\n")
    result = run(ZENPLUS_CONTROLLER_URL="https://zenplus.example.com",
                 ZENPLUS_CONTROLLER_CA_FILE=str(ca))
    assert result.returncode == 0, result.stderr
    for line in (logs / "curl").read_text().splitlines():
        assert f"--cacert {ca}" in line
    assert (logs / "agent-args").read_text().split()[-2:] == ["--controller-ca-file", str(ca)]


def test_checksum_mismatch_installs_nothing(host):
    run, root, data, logs = host
    manifest = json.loads((data / "manifest.json").read_text())
    manifest["sha256"] = "0" * 64
    (data / "manifest.json").write_text(json.dumps(manifest))
    result = run(ZENPLUS_CONTROLLER_URL="https://zenplus.example.com")
    assert result.returncode != 0
    assert "SHA-256 mismatch" in result.stderr
    assert not (root / "opt").exists()
    assert not (logs / "agent-args").exists()


def test_controller_address_is_required(host):
    run, *_ = host
    result = run()
    assert result.returncode != 0
    assert "ZENPLUS_CONTROLLER_URL is required" in result.stderr


def test_legacy_token_is_ignored_not_required(host):
    run, *_ = host
    result = run(ZENPLUS_CONTROLLER_URL="https://zenplus.example.com",
                 ZENPLUS_ENROLLMENT_TOKEN="zp_legacy")
    assert result.returncode == 0, result.stderr
    assert "no longer used" in result.stdout
