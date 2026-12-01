import importlib.util
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
# Load by path: putting scripts/ on sys.path would shadow the tests package.
_spec = importlib.util.spec_from_file_location("offline_wheels", ROOT / "scripts" / "offline_wheels.py")
offline_wheels = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(offline_wheels)


def test_only_new_or_repinned_requirements_are_bundled():
    base = "fastapi==0.115.0\n# comment\npywinrm==0.5.0\n-r extra.txt\nPillow==12.2.0\n"
    current = "fastapi==0.115.0\npywinrm==0.5.0  # WinRM\nPillow==12.3.0\npyvmomi==8.0.3.0.1\npypsrp==0.8.1\n"
    assert offline_wheels.changed_requirements(base, current) == [
        "Pillow==12.3.0", "pyvmomi==8.0.3.0.1", "pypsrp==0.8.1"]


def test_project_names_compare_canonically():
    assert offline_wheels.changed_requirements("PyVmomi==1.0\n", "pyvmomi==1.0\n") == []


def test_supported_platforms_stop_at_ubuntu_2204_glibc():
    assert "manylinux_2_35_x86_64" in offline_wheels.PLATFORMS
    assert "manylinux_2_36_x86_64" not in offline_wheels.PLATFORMS
    assert offline_wheels.PYTHON_VERSIONS == ("3.10", "3.12")


OFFLINE_HEADER = ["--no-index", "--only-binary :all:"]


def test_unchanged_requirements_still_install_offline_only(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("fastapi==0.115.0\n")
    monkeypatch.setattr(offline_wheels, "base_requirements", lambda repo, v: "fastapi==0.115.0\n")
    assert offline_wheels.bundle_wheels(tmp_path, tmp_path, "1.24.36") == []
    lines = (tmp_path / "requirements.txt").read_text().splitlines()
    assert all(option in lines for option in OFFLINE_HEADER)
    assert "--find-links wheels" not in lines and lines[-1] == "fastapi==0.115.0"
    assert not (tmp_path / "wheels").exists()


def test_bundled_requirements_point_pip_at_package_wheels(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("pyvmomi==8.0.3.0.1\n")
    monkeypatch.setattr(offline_wheels, "base_requirements", lambda repo, v: "")
    monkeypatch.setattr(offline_wheels, "_build_pure_wheels", lambda reqs, built: None)
    calls = []

    def fake_pip(*args):
        calls.append(args)
        dest = Path(args[args.index("-d") + 1])
        (dest / "pyvmomi-8.0.3.0.1-py2.py3-none-any.whl").write_text("")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(offline_wheels, "_pip", fake_pip)
    assert offline_wheels.bundle_wheels(tmp_path, tmp_path, "1.24.36") == [
        "pyvmomi-8.0.3.0.1-py2.py3-none-any.whl"]
    assert [c[c.index("--python-version") + 1] for c in calls] == ["3.10", "3.12"]
    lines = (tmp_path / "requirements.txt").read_text().splitlines()
    assert "--find-links wheels" in lines and lines[-1] == "pyvmomi==8.0.3.0.1"
    assert all(option in lines for option in OFFLINE_HEADER)
    assert not (tmp_path / ".wheel-build").exists()


def test_requirements_changed_since_any_intermediate_release_are_bundled(tmp_path, monkeypatch):
    # 1.24.36 and the target pin p==1; 1.25.0 moved it to 2. An appliance on
    # 1.25.0 must get p==1 from the package, since it can no longer reach an index.
    bases = {"1.24.36": "p==1\nq==1\n", "1.25.0": "p==2\nq==1\n"}
    monkeypatch.setattr(offline_wheels, "release_tags", lambda repo, low, high: sorted(bases))
    monkeypatch.setattr(offline_wheels, "base_requirements", lambda repo, v: bases[v])
    assert offline_wheels.changed_since(tmp_path, "1.24.36", "1.25.1", "p==1\nq==1\n") == ["p==1"]


def test_release_tags_span_minimum_to_target_only(tmp_path):
    import subprocess
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    for tag in ("v1.24.35", "v1.24.36", "v1.25.2", "v1.25.10", "v1.25.9005", "zenplus-x-v1.0.0"):
        subprocess.run([*git, "tag", tag], check=True)
    assert offline_wheels.release_tags(tmp_path, "1.24.36", "1.25.11") == ["1.24.36", "1.25.2", "1.25.10"]
    assert offline_wheels.release_tags(tmp_path, "1.24.36", None) == ["1.24.36"]


def test_missing_base_tag_fails_the_build(tmp_path):
    import pytest
    with pytest.raises(RuntimeError, match="v0.0.1"):
        offline_wheels.base_requirements(tmp_path, "0.0.1")


def _record_pip(monkeypatch, returncodes):
    from updater.steps import pip_install
    calls = []

    def fake_run(args):
        calls.append(args)
        return SimpleNamespace(returncode=returncodes[len(calls) - 1], stdout="", stderr="index unreachable")

    monkeypatch.setattr(pip_install, "_run_pip", fake_run)
    return pip_install, calls


def test_updater_installs_from_bundled_wheels_without_index(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("--find-links wheels\npyvmomi==8.0.3.0.1\n")
    (tmp_path / "wheels").mkdir()
    pip_install, calls = _record_pip(monkeypatch, [0])
    pip_install.pip_install({}, str(tmp_path), None)
    assert calls == [["--no-index", "--only-binary", ":all:", "--find-links", str(tmp_path / "wheels"),
                      "-r", str(tmp_path / "requirements.txt")]]


def test_updater_never_falls_back_to_a_package_index(tmp_path, monkeypatch):
    import pytest
    (tmp_path / "requirements.txt").write_text("pyvmomi==8.0.3.0.1\n")
    (tmp_path / "wheels").mkdir()
    pip_install, calls = _record_pip(monkeypatch, [1, 0])
    with pytest.raises(RuntimeError, match="offline"):
        pip_install.pip_install({}, str(tmp_path), None)
    assert len(calls) == 1 and "--no-index" in calls[0]


def test_updater_without_wheels_is_still_offline(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("fastapi==0.115.0\n")
    pip_install, calls = _record_pip(monkeypatch, [0])
    pip_install.pip_install({}, str(tmp_path), None)
    assert calls == [["--no-index", "--only-binary", ":all:", "-r", str(tmp_path / "requirements.txt")]]


def _preflight(tmp_path, pip_body, *, wheels=False):
    import importlib.util as util
    payload = tmp_path / "pkg" / "code"
    (payload / "scripts").mkdir(parents=True)
    (tmp_path / "pkg" / "requirements.txt").write_text("--no-index\nfastapi==0.115.0\n")
    if wheels:
        (tmp_path / "pkg" / "wheels").mkdir()
    installed = tmp_path / "opt"
    pip = installed / "venv" / "bin" / "pip"
    pip.parent.mkdir(parents=True)
    log = tmp_path / "pip.log"
    pip.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\n{pip_body}\n")
    pip.chmod(0o755)
    spec = util.spec_from_file_location("preflight_under_test", ROOT / "scripts" / "ota-preflight.py")
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.PAYLOAD = payload
    return module, installed, log


def test_preflight_refuses_a_venv_that_cannot_install_offline(tmp_path, capsys):
    body = 'case "$1" in --version) echo "pip 24.0 from x";; *) echo "No matching distribution" >&2; exit 1;; esac'
    module, installed, log = _preflight(tmp_path, body, wheels=True)
    assert module.check_python_packages(installed) is False
    assert "No matching distribution" in capsys.readouterr().err
    dry = log.read_text().splitlines()[-1]
    assert "--dry-run" in dry and "--no-index" in dry and "--find-links" in dry


def test_preflight_accepts_an_installable_venv_and_skips_old_pip(tmp_path):
    ok = 'case "$1" in --version) echo "pip 24.0 from x";; *) exit 0;; esac'
    module, installed, _ = _preflight(tmp_path, ok)
    assert module.check_python_packages(installed) is True
    old = 'case "$1" in --version) echo "pip 22.0.2 from x";; *) exit 1;; esac'
    module, installed, log = _preflight(tmp_path / "old", old)
    assert module.check_python_packages(installed) is True
    assert "--dry-run" not in log.read_text()
