"""Build the Linux server agent package shipped inside every appliance release.

The Windows agent is built and Authenticode-signed on Windows and copied into
the artifact store by hand. The Linux agent is the same Go source cross-built
here, so each appliance release carries it the way it carries the remote
sensor, inside the signed OTA package.

The appliance serves it from ``/opt/zenplus/artifacts/agents/linux`` as
``zenplus-agent-<AgentVersion>.tar.gz``. Published bytes for a version are
immutable there (a different file under a published name is quarantined), so
the package is reproducible: a fixed Go build, fixed archive metadata and no
gzip timestamp. ``ota-publish-linux-agent.py`` installs it on the appliance and
never replaces a file already published under that name.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import subprocess
import tarfile
import tempfile
from pathlib import Path

PLATFORM = "linux"
ARCH = "amd64"
OUTPUT_DIR = "linux-agent"
APPLIANCE_DIR = "/opt/zenplus/artifacts/agents/linux"

README = """ZenPlus Agent for Linux (server monitoring)
==========================================

Install from the appliance (recommended; downloads, verifies and installs):

    curl -fsSL https://<appliance>/api/v1/agents/install.sh \\
      | sudo env ZENPLUS_CONTROLLER_URL=https://<appliance> bash

Install this archive by hand:

    sudo mkdir -p /opt/zenplus-agent
    sudo tar -xzf zenplus-agent-{version}.tar.gz -C /opt/zenplus-agent
    sudo /opt/zenplus-agent/zenplus-agent install-service \\
      --controller-url https://<appliance>

If the appliance certificate is issued by a private or self-signed CA, add
--controller-ca-file /path/to/ca.pem. TLS verification is never turned off.

The host then appears in Agent Fleet as Pending authorization. The stable
ring automatically follows signed appliance releases. Use pinned for manual
upgrades. Rerun the installer once on pre-updater hosts to keep their identity.
Remove with: sudo /opt/zenplus-agent/zenplus-agent uninstall-service
"""


def signature_message(package: dict) -> bytes:
    """Versioned, domain-separated contract with the Linux self-updater."""
    return (f"zenplus-linux-amd64-v1\n{package['version']}\n"
            f"{package['file_size']}\n{package['sha256']}\n").encode("ascii")


def package_name(version: str) -> str:
    return f"zenplus-agent-{version}.tar.gz"


def build_binary(agent_src: Path, out: Path, go_bin: str) -> None:
    """Static, reproducible Linux build of the agent service binary."""
    env = {
        **os.environ,
        "GOOS": PLATFORM,
        "GOARCH": ARCH,
        "CGO_ENABLED": "0",
        "GOFLAGS": "-mod=readonly",
    }
    result = subprocess.run(
        [go_bin, "build", "-trimpath", "-buildvcs=false", "-ldflags", "-s -w -buildid=",
         "-o", str(out), "./cmd/zenplus-agent"],
        capture_output=True, text=True, cwd=str(agent_src), timeout=600, env=env,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Linux agent build failed:\n{result.stderr}")


def write_archive(binary: Path, version: str, dest: Path) -> None:
    """A tar.gz with fixed ownership, modes and times, so equal input gives
    equal bytes."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, data, mode in (
            ("zenplus-agent", binary.read_bytes(), 0o755),
            ("README.txt", README.format(version=version).encode(), 0o644),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            tar.addfile(info, io.BytesIO(data))
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest, "wb") as fh:
        with gzip.GzipFile(filename="", mode="wb", fileobj=fh, mtime=0, compresslevel=9) as gz:
            gz.write(raw.getvalue())
    os.chmod(dest, 0o644)


def build_package(agent_src: Path, version: str, build_dir: Path, go_bin: str) -> dict:
    """Build the package into ``build_dir/linux-agent`` and describe it."""
    out_dir = build_dir / OUTPUT_DIR
    dest = out_dir / package_name(version)
    with tempfile.TemporaryDirectory() as tmp:
        binary = Path(tmp) / "zenplus-agent"
        build_binary(agent_src, binary, go_bin)
        write_archive(binary, version, dest)
    digest = hashlib.sha256(dest.read_bytes()).hexdigest()
    return {
        "platform": PLATFORM,
        "arch": ARCH,
        "version": version,
        "file_name": dest.name,
        "file_size": dest.stat().st_size,
        "sha256": digest,
    }
