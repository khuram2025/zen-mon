#!/usr/bin/python3
"""Pin the ClickHouse container to the exact image this appliance already runs.

``docker-compose.yml`` names a moving tag (``clickhouse/clickhouse-server:26.8-alpine``),
so appliances installed on different days run different 24.x builds, and any
recreate after a local pull could change the database version silently. This
hook records the running container's registry digest in a root-owned
``docker-compose.override.yml`` next to the release's compose file (Compose
merges it automatically). It never pulls, recreates or restarts anything and
never changes which image runs: it only freezes the current one. ClickHouse
version changes are made by dedicated, reviewed upgrade releases
(``upgrade-clickhouse.py`` pins the image they load, which has no registry digest).

The override is outside the signed code tree, so OTA updates and rollbacks keep
it. An override that this tool did not write is an appliance-local edit and is
left alone. The outcome is recorded for the check-in component report; the hook
always exits 0 so it can never fail an update.

    pin-clickhouse-image.py                 # pin the running container's image
    pin-clickhouse-image.py --from-image REF  # image build: pin a pulled image, no container yet
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True  # keep the verified payload inventory unchanged

ZENPLUS_DIR = Path(os.environ.get("ZENPLUS_DIR", "/opt/zenplus"))
STATE = Path(os.environ.get("ZENPLUS_CLICKHOUSE_PIN_STATE",
                            "/var/lib/zenplus-updater/clickhouse-image.json"))
CONTAINER = "zenplus-clickhouse"
SERVICE = "clickhouse"
REPOSITORY = "clickhouse/clickhouse-server"
LOCAL_REPOSITORY = "zenplus-local/clickhouse-server"  # scripts/clickhouse_image.py
MARKER = "# Managed by scripts/pin-clickhouse-image.py"
DIGEST = re.compile(r"^(?:docker\.io/)?(?:library/)?clickhouse/clickhouse-server@sha256:[0-9a-f]{64}$")


def docker(*args):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip()[:300] or f"docker {args[0]} failed")
    return result.stdout.strip()


def running_image_id():
    try:
        return docker("inspect", "--format", "{{.Image}}", CONTAINER)
    except RuntimeError:
        return None


def registry_digest(image):
    digests = json.loads(docker("image", "inspect", "--format", "{{json .RepoDigests}}", image) or "[]")
    for ref in digests or []:
        if DIGEST.match(ref):
            return REPOSITORY + ref[ref.index("@"):]
    return None


def pinned_local_ref(override, image):
    """The image a ClickHouse upgrade release loaded (no registry digest: it was
    shipped inside the signed package), when our override pins it and it runs."""
    if not override or not override.startswith(MARKER):
        return None
    for line in override.splitlines():
        key, _, value = line.strip().partition(":")
        if key == "image" and value.strip().startswith(LOCAL_REPOSITORY + ":"):
            ref = value.strip()
            try:
                return ref if docker("image", "inspect", "--format", "{{.Id}}", ref) == image else None
            except RuntimeError:
                return None
    return None


def override_text(ref):
    return (f"{MARKER}\n"
            "# Freezes the ClickHouse image this appliance runs. Do not edit; a\n"
            "# ClickHouse upgrade release replaces it.\n"
            "services:\n"
            f"  {SERVICE}:\n"
            f"    image: {ref}\n")


def write_root_file(path, text):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".pin-")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o644)
        if os.geteuid() == 0:
            os.chown(tmp, 0, 0)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def compose_images():
    result = subprocess.run(["docker", "compose", "config", "--images"], cwd=ZENPLUS_DIR,
                            capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip()[:300] or "docker compose config failed")
    return result.stdout.split()


def record(status, image=None, reason=""):
    entry = {"status": status, "image": image, "reason": reason[:300],
             "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        write_root_file(STATE, json.dumps(entry) + "\n")
    except OSError as exc:
        print(f"Could not record the ClickHouse pin state: {exc}", file=sys.stderr)
    print(json.dumps(entry))
    return 0


def pin(from_image=None):
    override = ZENPLUS_DIR / "docker-compose.override.yml"
    if override.is_symlink() or (override.exists() and not override.is_file()):
        return record("local_override", reason="compose override is not a regular file")
    previous = override.read_text() if override.exists() else None
    if previous is not None and not previous.startswith(MARKER):
        return record("local_override", reason="appliance-local compose override left unchanged")

    image = from_image or running_image_id()
    if not image:
        return record("no_container", reason="ClickHouse container not found; nothing to pin")
    # An image a ClickHouse upgrade release loaded from its signed package stays
    # pinned by that local name (with pull_policy: never), even when the same
    # image was also pulled from a registry at some point.
    local = pinned_local_ref(previous, image)
    if local:
        return record("pinned", local)
    ref = registry_digest(image)
    if not ref:
        return record("unpinnable", reason="running image has no registry digest")

    wanted = override_text(ref)
    if previous == wanted:
        return record("pinned", ref)
    write_root_file(override, wanted)
    try:
        if ref not in compose_images():
            raise RuntimeError("compose did not resolve the pinned image")
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        # Leave the appliance exactly as it was.
        if previous is None:
            override.unlink(missing_ok=True)
        else:
            write_root_file(override, previous)
        return record("error", reason=f"pin not applied: {exc}")
    return record("pinned", ref)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--from-image", help="pin this locally present image (image builds)")
    args = parser.parse_args()
    if os.geteuid() != 0 and "ZENPLUS_CLICKHOUSE_PIN_STATE" not in os.environ:
        print("Run as root", file=sys.stderr)
        return 0
    try:
        return pin(args.from_image)
    except Exception as exc:  # never fail an update over the pin
        return record("error", reason=str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
