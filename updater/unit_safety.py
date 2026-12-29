"""Respect administrator masks and local unit links during an OTA."""
from pathlib import Path
import stat


def check_unit_targets(steps, directory=Path("/etc/systemd/system"),
                       runtime=Path("/run/systemd/system")):
    for step in steps:
        if step.get("type") != "install_systemd":
            continue
        name = Path(step["source"]).name
        if not name or name in (".", ".."):
            raise ValueError("Missing systemd unit name")
        for path in (directory / name, runtime / name):
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or not info.st_size:
                raise ValueError(
                    f"Review {path} before upgrading. The unit is masked, linked, "
                    "empty or not a regular file. Local settings were preserved."
                )
