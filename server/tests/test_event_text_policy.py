"""The one list of Windows events whose message text is never searched,
shown or forwarded (app.services.event_text_policy), and its use by fleet
search and the server timeline.

The ClickHouse conditions are run against SQLite (same lower/IN/NOT
semantics; positionCaseInsensitive registered as a function), so the test
proves which stored rows they match, not only which text they contain.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone

import pytest

from app.services import event_text_policy as etp
from app.services import fleet_search as fs
from app.services import server_timeline as tl
from app.services.server_event_service import normalize

MARKER = "ZZ-MARKER-cmd.exe /c whoami-ZZ"
# (channel as the agent sends it, event ID): every listed event, stored the way ingest stores it.
LISTED = [("Security", 4688), ("Security", 4689), ("Security", 4697), ("Security", 4698), ("Security", 4702),
          ("System", 7045), ("Microsoft-Windows-Sysmon/Operational", 1),
          ("Microsoft-Windows-PowerShell/Operational", 4103), ("Microsoft-Windows-PowerShell/Operational", 4104),
          ("Windows PowerShell", 800)]


def _stored(channel: str, eid: int) -> str:
    return normalize({"event_time": "2026-12-12T10:00:00Z", "record_id": 1, "event_id": eid, "provider": "p",
                      "log_name": channel})["log_name"]


def _db(rows: list[tuple[str, int, str]]) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.create_function("positionCaseInsensitive", 2,
                       lambda h, n: (str(h).lower().find(str(n).lower()) + 1) if h is not None else 0)
    db.execute("CREATE TABLE host_event_details (log_name TEXT, event_id INTEGER, message TEXT)")
    db.executemany("INSERT INTO host_event_details VALUES (?, ?, ?)", rows)
    return db


def _matches(db: sqlite3.Connection, cond: str, params: dict) -> list[tuple]:
    sql = re.sub(r"\{(\w+):\w+(\(\d+\))?\}", r":\1", cond)
    return db.execute(f"SELECT log_name, event_id FROM host_event_details WHERE {sql}", params).fetchall()


def test_the_list():
    assert dict(etp.TEXT_EXCLUDED)["security"] == (4688, 4689, 4697, 4698, 4702)
    assert dict(etp.TEXT_EXCLUDED)["system"] == (7045,)
    assert dict(etp.TEXT_EXCLUDED)[etp.SYSMON] == (1,)
    assert dict(etp.TEXT_EXCLUDED)[etp.POWERSHELL] == (4103, 4104)
    for channel, eid in LISTED:
        assert etp.text_excluded(channel, eid) and etp.text_excluded(channel.lower(), eid)
        assert etp.text_excluded(_stored(channel, eid), eid)
    for channel, eid in (("Security", 4624), ("System", 7036), ("Application", 1000), ("Security", "x")):
        assert not etp.text_excluded(channel, eid)


@pytest.mark.parametrize("channel,eid", LISTED)
def test_event_text_never_matches_a_listed_event_but_its_id_still_finds_it(channel, eid):
    rows = [(_stored(channel, eid), eid, f"A listed event. {MARKER}"),
            (channel.lower(), eid, f"Lower-case channel. {MARKER}"),
            ("Application", 1000, f"Faulting application {MARKER}")]
    db = _db(rows)
    _, cond, params = fs._ch_query("events", {"type": "event_text", "value": MARKER})
    assert _matches(db, cond, params) == [("Application", 1000)], "only the event whose text may be searched"
    _, cond, params = fs._ch_query("events", {"type": "event_id", "value": f"{channel}:{eid}"})
    assert len(_matches(db, cond, params)) == 2, "event ID indicators (metadata) still find the listed events"
    _, cond, params = fs._ch_query("events", {"type": "event_id", "value": str(eid)})
    assert len(_matches(db, cond, params)) >= 2


@pytest.mark.parametrize("channel,eid", LISTED)
def test_the_timeline_keeps_the_row_and_drops_only_the_text(channel, eid):
    db = _db([(_stored(channel, eid), eid, MARKER), (channel.lower(), eid, MARKER), ("Application", 1000, MARKER)])
    excluded = db.execute(f"SELECT log_name, event_id FROM host_event_details WHERE {etp.excluded_sql()}").fetchall()
    assert len(excluded) == 2 and ("Application", 1000) not in excluded
    assert f"if({etp.excluded_sql()}, ''," in tl.events_sql("events"), "the text never leaves ClickHouse"
    now = datetime(2026, 12, 12, 10, tzinfo=timezone.utc)
    row = tl.event_row({"timestamp": now, "received_at": now, "event_uid": "a" * 64, "log_name": _stored(channel, eid),
                        "provider": "Microsoft-Windows-Security-Auditing", "event_id": eid, "level": "audit",
                        "excerpt": MARKER, "clock_skew_s": 0})
    assert MARKER not in str(row) and "excerpt" not in row["detail"]
    assert row["detail"]["event_id"] == eid and row["detail"]["level"] == "audit" and row["time"]
