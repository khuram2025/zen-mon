"""Install Python dependencies."""

import logging
import os
import subprocess

from ..executor import step_handler

logger = logging.getLogger("zenplus.updater")

VENV_PIP = "/opt/zenplus/venv/bin/pip"
WHEELS_DIR = "wheels"


def _run_pip(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [VENV_PIP, "install", *args, "--quiet"],
        capture_output=True,
        text=True,
        timeout=300,
        # The updater may protect its own backups with umask 077. Package
        # files must remain readable by the non-root API service account.
        **({"umask": 0o022} if os.name == "posix" else {}),
    )


@step_handler("pip_install")
def pip_install(step: dict, extract_dir: str, cfg) -> None:
    """Install from the signed package only: installed packages and bundled wheels.

    There is deliberately no fallback to a package index. Anything pip could
    fetch from the network is outside the package signature, and a source
    archive would run its build code as root. A venv that cannot be satisfied
    offline fails this step (and the update rolls back); the signed preflight
    normally refuses such an appliance before anything changes.
    """
    req_file = step.get("requirements", "requirements.txt")
    req_path = os.path.join(extract_dir, req_file)

    if not os.path.exists(req_path):
        raise FileNotFoundError(f"Requirements file not found: {req_path}")

    logger.info("Installing Python dependencies from %s (offline)", req_file)
    args = ["--no-index", "--only-binary", ":all:"]
    wheels = os.path.join(os.path.dirname(req_path), WHEELS_DIR)
    if os.path.isdir(wheels):
        args += ["--find-links", wheels]
    result = _run_pip([*args, "-r", req_path])

    if result.returncode != 0:
        raise RuntimeError(f"pip install failed (offline, signed wheels only): {result.stderr}")

    if result.stdout.strip():
        logger.info("pip output: %s", result.stdout.strip())
