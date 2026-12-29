"""Safety boundaries for opt-in failed replica recovery."""
import importlib.util
from io import BytesIO
from pathlib import Path
import sys

import pytest

spec = importlib.util.spec_from_file_location(
    "cache_recovery", Path(__file__).resolve().parents[2] / "appliance/ha/cache_recovery.py")
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


start_spec = importlib.util.spec_from_file_location(
    "cache_start", Path(guard.__file__).with_name("cache_start.py"))
boot = importlib.util.module_from_spec(start_spec)
start_spec.loader.exec_module(boot)


def test_former_primary_boots_as_follower_and_never_promotes_a_copy():
    rows, _ = sample()
    own, peer = "192.0.2.1", "192.0.2.2"
    report = dict(quorum=True, voters=3, seen=1)
    assert boot.role(own, peer, rows, report, 2, f"bind {own}") == ["--replicaof", peer, "6379"]
    assert boot.role(peer, own, rows[:2], report, 2, f"bind {peer}") == []
    with pytest.raises(RuntimeError):
        boot.role(peer, own, rows, report, 2, f"bind {peer}\nreplicaof {own} 6379")
    with pytest.raises(RuntimeError):
        boot.role(peer, own, rows[:1], report, 2, f"bind {peer}")
    with pytest.raises(RuntimeError):
        boot.role(peer, own, rows, report, 11, f"bind {peer}")
    rows[0]["ip"] = own
    with pytest.raises(RuntimeError):
        boot.role(peer, own, rows, report, 2, f"bind {peer}")


def sample():
    vote = {"ip": "192.0.2.2", "port": "6379", "flags": "master", "role-reported": "master",
            "quorum": "2", "num-other-sentinels": "2", "last-ok-ping-reply": "100",
            "config-epoch": "8", "runid": "a" * 40}
    info = dict(role="master", loading="0", aof_enabled="1",
                aof_last_write_status="ok", run_id=vote["runid"])
    return [vote.copy() for _ in range(3)], info


@pytest.mark.parametrize("changed", [
    {"flags": "master,s_down"}, {"ip": "192.0.2.1"}, {"config-epoch": "7"},
    {"runid": "b" * 40}, {"last-ok-ping-reply": "3000"}, {"quorum": "1"},
    {"port": "1"}, {"num-other-sentinels": "1"}, {"role-reported": "slave"}])
def test_any_bad_vote_prevents_recovery(changed):
    votes, info = sample()
    assert guard.authority(votes, "192.0.2.2", info) == (info["run_id"], 8)
    votes[2].update(changed)
    with pytest.raises(RuntimeError):
        guard.authority(votes, "192.0.2.2", info)


@pytest.mark.parametrize("changed", [
    {"role": "slave"}, {"loading": "1"}, {"aof_enabled": "0"}, {"aof_last_write_status": "err"}])
def test_bad_peer_prevents_recovery(changed):
    votes, info = sample()
    with pytest.raises(RuntimeError):
        guard.authority(votes, "192.0.2.2", info | changed)


def test_missing_voter_or_expired_snapshot():
    votes, info = sample()
    with pytest.raises(RuntimeError):
        guard.authority(votes[:2], "192.0.2.2", info)
    good = dict(quorum=True, voters=3, witness=True, seen=10)
    assert guard.fresh(good, 11)
    for change in ({"seen": 0}, {"seen": 12}, {"quorum": False}, {"voters": 2}, {"witness": False}):
        assert not guard.fresh(good | change, 11)


def test_never_choose_self_or_witness():
    urls = [f"https://192.0.2.{n}:2379" for n in (1, 2, 3)]
    cfg = dict(own=urls[0], voters=urls, witness=urls[2])
    assert guard.topology(cfg)[:2] == ("192.0.2.1", "192.0.2.2")
    with pytest.raises(RuntimeError):
        guard.topology(cfg | {"witness": urls[0]})
    template = f"bind 192.0.2.1\ndir {guard.ROOT}/cache\nappendonly yes\n"
    for original in ("", "slaveof 192.0.2.1 6379", "replicaof 192.0.2.2 6379"):
        assert guard.replica(template + original, "192.0.2.1", "192.0.2.2") == (
            template + "replicaof 192.0.2.2 6379\n")
    with pytest.raises(RuntimeError):
        guard.replica(template, "192.0.2.1", "192.0.2.1")


def test_manual_stop_never_runs_checker(monkeypatch):
    monkeypatch.setenv("SERVICE_RESULT", "success")
    assert not guard.failed_aof()


def test_failure_must_match_executable_invocation_and_read_only_checker(monkeypatch):
    from types import SimpleNamespace
    invocation = "a" * 32
    monkeypatch.setenv("INVOCATION_ID", invocation)
    monkeypatch.setenv("SERVICE_RESULT", "exit-code")
    monkeypatch.setenv("EXIT_STATUS", "1")
    monkeypatch.setattr(guard.time, "sleep", lambda _: None)
    monkeypatch.setattr(guard.Path, "resolve", lambda path, strict: Path("/usr/bin/redis-check-rdb"))
    logs = SimpleNamespace(stdout=b"Bad file format reading the append only file")
    checker = SimpleNamespace(returncode=1, stdout=b"AOF is not valid")

    def run(args, **kwargs):
        if args[0].endswith("journalctl"):
            assert "_EXE=/usr/bin/redis-check-rdb" in args
            assert "_SYSTEMD_INVOCATION_ID=" + invocation in args
            assert "_SYSTEMD_UNIT=zenha-redis.service" in args
            assert not any(a.startswith("_COMM=") for a in args)
            return logs
        assert args[0].endswith("redis-check-aof") and "--fix" not in args
        assert kwargs["user"] == "redis" and not kwargs["extra_groups"]
        return checker
    monkeypatch.setattr(guard.subprocess, "run", run)
    assert guard.failed_aof()
    checker.returncode = 0
    assert not guard.failed_aof()
    checker.returncode = 1
    logs.stdout = b"unrelated failure"
    assert not guard.failed_aof()


def test_protocol_refuses_truncated_and_oversized_data():
    assert guard.resp(BytesIO(b"*2\r\n$2\r\nip\r\n$1\r\na\r\n")) == ["ip", "a"]
    for data in (b"$9999999\r\n", b"*1000\r\n", b"$3\r\nhi", b"-ERR\r\n"):
        with pytest.raises((RuntimeError, ValueError)):
            guard.resp(BytesIO(data))


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd profile")
def test_atomic_directory_exchange_keeps_evidence(tmp_path):
    cache = tmp_path / "cache"
    saved = tmp_path / "quarantine" / "cache"
    cache.mkdir()
    saved.mkdir(parents=True)
    (cache / "original").write_text("evidence")
    (saved / "redis.conf").write_text("replicaof 192.0.2.2 6379")
    guard.exchange(cache, saved)
    assert (saved / "original").read_text() == "evidence"
    assert (cache / "redis.conf").read_text().startswith("replicaof ")
