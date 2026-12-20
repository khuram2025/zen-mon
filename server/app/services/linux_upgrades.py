"""Signed, appliance-local Linux updates. No Internet fallback."""
import base64
import re
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

CAPABILITY = "linux_self_update_v1"
KEY = Ed25519PublicKey.from_public_bytes(base64.b64decode("hwZpk2+cPN57lhIbcsPAI3Xtx9MyfMPM5m3Ny81swF8="))
VERSION = re.compile(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}")


def read_signature(archive: Path, version: str, size: int, digest: str) -> str | None:
    path = archive.with_name(archive.name + ".sig")
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size != 64:
            return None
        signature = path.read_bytes()
        message = f"zenplus-linux-amd64-v1\n{version}\n{size}\n{digest}\n"
        KEY.verify(signature, message.encode("ascii"))
        return base64.b64encode(signature).decode("ascii")
    except (OSError, ValueError, InvalidSignature):
        return None


def newer(target, current) -> bool:
    if not (VERSION.fullmatch(target or "") and VERSION.fullmatch(current or "")):
        return False
    return tuple(map(int, target.split("."))) > tuple(map(int, current.split(".")))


def capable(agent) -> bool:
    return (agent.get("platform") == "linux"
            and agent.get("status") != "disabled"
            and agent.get("authorized_at") is not None and not agent.get("revoked_at")
            and CAPABILITY in (agent.get("capabilities") or []))


def automatic(agent) -> bool:
    return capable(agent) and agent.get("update_ring") == "stable"


def skip_reason(agent, packages) -> str | None:
    platform = agent.get("platform") or "windows"
    if platform == "linux":
        if not capable(agent):
            return "Install the Linux agent once from this appliance and verify authorization and systemd"
        signed = [p for p in packages if p["platform"] == "linux" and p["flavor"] == "full" and p["signed"]]
        if not signed:
            return "No signed Linux package for this version on the appliance"
        if not any(newer(p["version"], agent.get("current_version") or agent.get("version")) for p in signed):
            return "Linux upgrade requires a newer version"
        return None
    if platform != "windows":
        return "Unsupported upgrade platform"
    flavor = agent.get("package_flavor") or "full"
    if not any(p["platform"] == platform and p["flavor"] == flavor for p in packages):
        return "No matching Windows package for the installed flavor"
    return None
