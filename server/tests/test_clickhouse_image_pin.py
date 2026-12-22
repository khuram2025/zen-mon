"""scripts/pin-clickhouse-image.py freezes the running image and never changes it."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "pin-clickhouse-image.py"
DIGEST = "clickhouse/clickhouse-server@sha256:" + "a" * 64
OTHER = "clickhouse/clickhouse-server@sha256:" + "b" * 64


def fake_docker(tmp_path, *, container="sha256:img", digests=(DIGEST,), compose_ok=True):
    """A docker stub: container inspect, image inspect and compose config --images."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "docker.log"
    compose = ("cat \"$ZENPLUS_DIR/docker-compose.override.yml\" | sed -n 's/^    image: //p'"
               if compose_ok else "echo 'invalid compose' >&2; exit 1")
    container_cmd = f"echo {container}" if container else "echo 'No such object' >&2; exit 1"
    (bin_dir / "docker").write_text(f"""#!/bin/sh
echo "$@" >> {log}
case "$1" in
  inspect) {container_cmd} ;;
  image) echo '{json.dumps(list(digests))}' ;;
  compose) {compose} ;;
  pull|run|rm|stop|restart|up) echo forbidden >&2; exit 9 ;;
esac
""")
    (bin_dir / "docker").chmod(0o755)
    return bin_dir, log


def run(tmp_path, bin_dir, *args):
    zen = tmp_path / "opt"
    zen.mkdir(exist_ok=True)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "ZENPLUS_DIR": str(zen),
           "ZENPLUS_CLICKHOUSE_PIN_STATE": str(tmp_path / "state" / "clickhouse-image.json")}
    result = subprocess.run([sys.executable, str(SCRIPT), *args], env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr  # never fails an update
    state = json.loads((tmp_path / "state" / "clickhouse-image.json").read_text())
    override = zen / "docker-compose.override.yml"
    return state, override


def test_pins_the_running_image_digest_without_touching_the_container(tmp_path):
    bin_dir, log = fake_docker(tmp_path)
    state, override = run(tmp_path, bin_dir)
    assert state["status"] == "pinned" and state["image"] == DIGEST
    text = override.read_text()
    assert text.startswith("# Managed by scripts/pin-clickhouse-image.py")
    assert f"    image: {DIGEST}\n" in text and "  clickhouse:\n" in text
    assert oct(override.stat().st_mode & 0o777) == "0o644"
    calls = log.read_text()
    assert "pull" not in calls and " up" not in calls and "restart" not in calls


def test_rerun_is_idempotent_and_follows_the_running_image(tmp_path):
    bin_dir, _ = fake_docker(tmp_path)
    run(tmp_path, bin_dir)
    state, override = run(tmp_path, bin_dir)
    assert state["status"] == "pinned"
    bin_dir, _ = fake_docker(tmp_path, digests=(OTHER,))
    state, override = run(tmp_path, bin_dir)
    assert state["image"] == OTHER and OTHER in override.read_text()


def test_appliance_local_override_is_left_alone(tmp_path):
    bin_dir, _ = fake_docker(tmp_path)
    zen = tmp_path / "opt"
    zen.mkdir()
    local = "services:\n  clickhouse:\n    mem_limit: 4g\n"
    (zen / "docker-compose.override.yml").write_text(local)
    state, override = run(tmp_path, bin_dir)
    assert state["status"] == "local_override"
    assert override.read_text() == local


@pytest.mark.parametrize("kwargs,status", [
    ({"container": None}, "no_container"),
    ({"digests": ()}, "unpinnable"),
    ({"digests": ("someone/else@sha256:" + "c" * 64,)}, "unpinnable"),
])
def test_nothing_is_written_when_no_digest_can_be_pinned(tmp_path, kwargs, status):
    bin_dir, _ = fake_docker(tmp_path, **kwargs)
    state, override = run(tmp_path, bin_dir)
    assert state["status"] == status and not override.exists()


def test_a_compose_failure_restores_the_previous_state(tmp_path):
    bin_dir, _ = fake_docker(tmp_path)
    run(tmp_path, bin_dir)
    before = (tmp_path / "opt" / "docker-compose.override.yml").read_text()
    bin_dir, _ = fake_docker(tmp_path, digests=(OTHER,), compose_ok=False)
    state, override = run(tmp_path, bin_dir)
    assert state["status"] == "error" and override.read_text() == before

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    bin_dir, _ = fake_docker(fresh, compose_ok=False)
    state, override = run(fresh, bin_dir)
    assert state["status"] == "error" and not override.exists()


def test_image_build_can_pin_a_pulled_image_before_any_container(tmp_path):
    bin_dir, log = fake_docker(tmp_path, container=None)
    state, override = run(tmp_path, bin_dir, "--from-image", "clickhouse/clickhouse-server:26.8-alpine")
    assert state["status"] == "pinned" and DIGEST in override.read_text()
    assert "image inspect --format {{json .RepoDigests}} clickhouse/clickhouse-server:26.8-alpine" in log.read_text()


def test_every_release_pins_before_hooks_that_may_recreate_clickhouse():
    source = (ROOT / "scripts" / "build-release.py").read_text()
    pin = source.index('"script": "code/scripts/pin-clickhouse-image.py"')
    assert source.index('"script": "code/scripts/reconcile-code-payload.py"') < pin
    assert pin < source.index('"script": "code/scripts/setup-storage.sh"')
    assert os.access(SCRIPT, os.X_OK)
    assert SCRIPT.read_text().startswith("#!/usr/bin/python3\n")
    # The signed compose file keeps the tag; the pin lives only in the override.
    assert "image: clickhouse/clickhouse-server:26.8-alpine" in (ROOT / "docker-compose.yml").read_text()
    assert "sed -i" not in (ROOT / "appliance" / "vmware" / "provision.sh").read_text().split(
        "Pin the packaged ClickHouse image")[1].split("systemctl start postgresql")[0]
