"""Exercise portal gates with a multi-step appliance and a real check-in shape."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from integrations.zentryc_ota.checkin_metadata import store_components
from integrations.zentryc_ota.upgrade_path import database_hold

NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)


def report(a, required, version=None):
    assert store_components(a.metadata, {
        "current_version": version or a.current_version,
        "components": {"reboot": {"required": required}},
    }, now=NOW)


@pytest.mark.parametrize("step", [75, 76, 77])
def test_hold_until_post_install_report(step):
    previous = f"1.25.{step-1}"
    a = SimpleNamespace(current_version=previous, metadata={})
    release = SimpleNamespace(version=f"1.25.{step}")
    assert database_hold(a, release, NOW)
    report(a, False, version="1.25.72")
    assert database_hold(a, release, NOW)
    report(a, True)
    assert "Restart manually" in database_hold(a, release, NOW)
    report(a, False)
    assert database_hold(a, release, NOW) is None
    assert database_hold(a, release, NOW + timedelta(days=1))
    assert database_hold(a, release, NOW - timedelta(seconds=1))
    assert not store_components(a.metadata, {})
    assert database_hold(a, release, NOW)


@pytest.mark.parametrize("bad", [None, 0, "false", [], {}])
def test_bad_restart_status_never_qualifies(bad):
    a = SimpleNamespace(current_version="1.25.74", metadata={})
    report(a, False)
    a.metadata["components"]["reboot"]["required"] = bad
    assert database_hold(a, SimpleNamespace(version="1.25.75"), NOW)
    assert database_hold(a, SimpleNamespace(version="1.25.74"), NOW) is None


def test_simulated_next_step_cannot_reuse_earlier_inventory():
    a = SimpleNamespace(current_version="1.25.72", metadata={})
    report(a, False)
    assert database_hold(a, SimpleNamespace(version="1.25.74"), NOW) is None
    a.current_version = "1.25.74"
    assert database_hold(a, SimpleNamespace(version="1.25.75"), NOW)
    report(a, False)
    assert database_hold(a, SimpleNamespace(version="1.25.75"), NOW) is None
    a.current_version = "1.25.75"
    assert database_hold(a, SimpleNamespace(version="1.25.76"), NOW)
