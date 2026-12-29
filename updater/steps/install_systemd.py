"""Install or update systemd service units."""

import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from ..executor import step_handler
from ..unit_safety import check_unit_targets

logger = logging.getLogger("zenplus.updater")

SYSTEMD_DIR = "/etc/systemd/system"


@step_handler("install_systemd")
def install_systemd(step: dict, extract_dir: str, cfg) -> None:
    source = step.get("source", "")
    if not source:
        raise ValueError("install_systemd requires 'source'")

    src_path = os.path.join(extract_dir, source)
    if not os.path.exists(src_path):
        raise FileNotFoundError(f"Systemd unit not found: {src_path}")

    unit_name = os.path.basename(src_path)
    dest_path = os.path.join(SYSTEMD_DIR, unit_name)

    check_unit_targets([{**step, "type": "install_systemd"}], directory=Path(SYSTEMD_DIR))
    fd, temporary = tempfile.mkstemp(prefix=".zenplus-unit-", dir=SYSTEMD_DIR)
    try:
        with os.fdopen(fd, "wb") as dst, open(src_path, "rb") as src:
            shutil.copyfileobj(src, dst)
            os.fchmod(dst.fileno(), 0o644)
            os.fsync(dst.fileno())
        check_unit_targets([{**step, "type": "install_systemd"}], directory=Path(SYSTEMD_DIR))
        os.replace(temporary, dest_path)
    finally:
        Path(temporary).unlink(missing_ok=True)

    # Reload systemd to pick up changes
    subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=30)

    # Enable the service
    enable = step.get("enable", True)
    if enable:
        subprocess.run(
            ["systemctl", "enable", unit_name], check=True, timeout=30
        )

    logger.info("Installed systemd unit: %s", unit_name)
