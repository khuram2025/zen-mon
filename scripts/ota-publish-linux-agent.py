#!/usr/bin/env python3
"""OTA hook: publish the Linux agent package carried by this release.

Copies ``linux-agent/zenplus-agent-<version>.tar.gz`` from the extracted,
signature-verified release into the appliance artifact store, where the API
registers it on the next package listing (``sync_agent_packages``).

Published bytes for a version are immutable: when the store already holds a
file under that name it is kept, whatever this release carries, because a
replaced file would be quarantined and the package withdrawn. Older versions
stay published. Never fails the update for a package problem; the appliance
works without it and the Linux install script reports the missing package.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

NAME_RE = re.compile(r"^zenplus-agent-\d+\.\d+\.\d+\.tar\.gz$")
DEFAULT_STORE = Path("/opt/zenplus/artifacts/agents/linux")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def publish(source_dir: Path, store: Path) -> list[str]:
    messages: list[str] = []
    if not source_dir.is_dir():
        return ["no Linux agent package in this release"]
    for pkg in sorted(source_dir.iterdir()):
        if not pkg.is_file() or pkg.is_symlink() or not NAME_RE.fullmatch(pkg.name):
            continue
        dest = store / pkg.name
        signature = source_dir / (pkg.name + ".sig")
        if signature.is_file():
            if signature.is_symlink() or signature.stat().st_size != 64:
                raise OSError("invalid Linux agent signature file")
            if dest.exists() and _sha256(dest) != _sha256(pkg):
                raise OSError("refusing to replace a different signed agent build")
            store.mkdir(mode=0o755, parents=True, exist_ok=True)
            sig_dest = store / signature.name
            if sig_dest.exists() and sig_dest.read_bytes() != signature.read_bytes():
                raise OSError("different Linux agent signature already published")
            if not sig_dest.exists():
                fd, tmp = tempfile.mkstemp(prefix=".signature-", dir=store)
                try:
                    with os.fdopen(fd, "wb") as out:
                        out.write(signature.read_bytes())
                    os.chmod(tmp, 0o644)
                    os.replace(tmp, sig_dest)
                finally:
                    Path(tmp).unlink(missing_ok=True)
        if dest.exists():
            if _sha256(dest) == _sha256(pkg):
                messages.append(f"{pkg.name}: already published")
            else:
                messages.append(f"{pkg.name}: a different build is already published under this version; kept it")
            continue
        if not store.exists():
            store.mkdir(mode=0o755, parents=True)
        fd, tmp = tempfile.mkstemp(prefix=".publish-", dir=store)
        os.close(fd)
        try:
            shutil.copyfile(pkg, tmp)
            os.chmod(tmp, 0o644)
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        messages.append(f"{pkg.name}: published")
    return messages or ["no Linux agent package in this release"]


def main() -> int:
    # This hook runs from <extract>/code/scripts/; the package sits beside code/.
    release_root = Path(__file__).resolve().parents[2]
    store = Path(os.environ.get("ZENPLUS_LINUX_AGENT_STORE", str(DEFAULT_STORE)))
    try:
        for line in publish(release_root / "linux-agent", store):
            print(f"[linux-agent] {line}")
    except OSError as exc:
        print(f"[linux-agent] not published: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
