"""Windows Event Log filters: an empty policy list must not silence agents.

The agent runs exactly the channel/level queries /agents/config lists, and a
list replaces its defaults. Every policy stored [] (the column default), so
agents counted events only until their first config fetch: on production all
155 Windows servers had no event-log rows after the day they enrolled.

* /agents/config sends the default filters for a policy without its own;
* the config ETag changes, so agents holding the old one fetch it again;
* the policy API refuses filters the agent would drop as a whole.

1.25.52 (NemesIIS response plan, defects D2 and D3): a policy's own filters
add to the role preset (``event_filter_mode`` ``add``) instead of silently
replacing it, legacy policies keep ``replace``, a channel may appear in
several filters, and overlapping filters are merged before they are sent.
"""

from __future__ import annotations

import pytest

from app.services import event_log_policy as elp
from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db_module  # noqa: F401  (fixtures)

DEFAULTS = [{"channel": "System", "levels": ["critical", "error", "warning"]},
            {"channel": "Application", "levels": ["critical", "error", "warning"]}]


# ── The policy module ────────────────────────────────────────────────

def test_empty_or_missing_filters_mean_the_defaults():
    assert elp.effective_filters([]) == DEFAULTS
    assert elp.effective_filters(None) == DEFAULTS
    # Each call returns a fresh copy: a caller mutating it cannot change the next agent's config.
    elp.effective_filters([])[0]["levels"].append("verbose")
    assert elp.effective_filters([]) == DEFAULTS


def test_own_filters_are_sent_normalised():
    got = elp.effective_filters([{"channel": " Security ", "levels": ["Information", "info"], "ids": ["4625", 4740, 4625]}])
    assert got == [{"channel": "Security", "levels": ["information"], "ids": [4625, 4740]}]


def test_a_stored_list_the_agent_would_reject_falls_back_to_the_defaults():
    assert elp.effective_filters([{"channel": "System", "levels": ["loud"]}]) == DEFAULTS


@pytest.mark.parametrize("bad, words", [
    ([{"channel": "", "levels": ["error"]}], "no channel"),
    ([{"channel": "System", "levels": []}], "no levels"),
    ([{"channel": "System", "levels": ["fatal"]}], "not one of"),
    ([{"channel": "System", "levels": ["error"], "ids": [0]}], "out of range"),
    ([{"channel": "System", "levels": ["error"], "ids": ["x"]}], "not a number"),
    ([{"channel": f"C{i}", "levels": ["error"]} for i in range(33)], "At most 32"),
    ([{"channel": "System", "levels": ["error"], "ids": list(range(1, 66))}], "more than 64"),
    (["System"], "must be an object"),
])
def test_validation_matches_the_agent_limits(bad, words):
    with pytest.raises(ValueError, match=words):
        elp.validated_filters(bad)


def test_a_channel_may_appear_in_several_filters():
    got = elp.validated_filters([{"channel": "Application", "levels": ["error"]},
                                 {"channel": "application", "levels": ["warning"], "ids": [825]}])
    assert len(got) == 2


def test_normalized_leaves_a_list_without_overlap_unchanged():
    # Bookmarks are keyed by channel + query: existing configs must come back byte for byte.
    for profile in (0, 1, 2, 3):
        preset = elp.role_filters(profile)
        assert elp.normalized(preset) == preset
    assert elp.normalized(DEFAULTS) == DEFAULTS
    own = [{"channel": "Security", "levels": ["audit"], "ids": [4740, 4625]},
           {"channel": "System", "levels": ["error", "critical"]}]
    assert elp.normalized(own) == own


def test_normalized_merges_overlap_so_nothing_is_queried_twice():
    got = elp.normalized([
        {"channel": "Application", "levels": ["warning"], "ids": [825, 17883]},
        {"channel": "application", "levels": ["warning", "error"], "ids": [17883, 1000]},
        {"channel": "Application", "levels": ["error"]},
        {"channel": "System", "levels": ["critical"]},
        {"channel": "System", "levels": ["critical"], "ids": [41]},
    ])
    assert got == [
        {"channel": "Application", "levels": ["warning"], "ids": [825, 17883, 1000]},
        {"channel": "Application", "levels": ["error"]},           # a whole level is never narrowed
        {"channel": "System", "levels": ["critical"]},
    ]


def test_normalized_splits_at_the_agent_limits():
    got = elp.normalized([{"channel": "App", "levels": ["warning"], "ids": list(range(1, 41))},
                          {"channel": "App", "levels": ["warning"], "ids": list(range(41, 81))}])
    assert [len(f["ids"]) for f in got] == [64, 16]
    every = elp.normalized([{"channel": "App", "levels": list(elp.LEVELS)[:5]},
                            {"channel": "App", "levels": ["audit"]}])
    assert [f["levels"] for f in every] == [list(elp.LEVELS)[:5], ["audit"]]


def test_add_mode_keeps_the_preset_and_replace_drops_it():
    own = [{"channel": "Security", "levels": ["audit"], "ids": [4688]}]
    iis = elp.role_filters(2)
    assert elp.effective_filters(own, 2, "add") == iis + own
    assert elp.effective_filters(own, 2, "replace") == own
    assert elp.effective_filters(own, 2) == own, "a policy without a mode keeps its old behaviour"
    assert elp.effective_filters(own, None, "add") == DEFAULTS + own


def test_mode_comes_from_the_limits():
    assert elp.filter_mode({}) == "replace"
    assert elp.filter_mode(None) == "replace"
    assert elp.filter_mode({"event_filter_mode": "add"}) == "add"
    assert elp.filter_mode({"event_filter_mode": "loud"}) == "replace"
    with pytest.raises(ValueError, match="event_filter_mode"):
        elp.validated_limits({"event_filter_mode": "merge"})


def test_config_filters_for_agents_without_detailed_events():
    own = [{"channel": "Security", "levels": ["audit"], "ids": [4625]},
           {"channel": "Application", "levels": ["warning", "audit"], "ids": [1000]}]
    limits = {"event_filter_mode": "add", "event_profile": 1}
    detailed = elp.config_filters(own, limits, detailed=True)
    assert detailed[0] == elp.role_filters(1)[0] and {"channel": "Security", "levels": ["audit", "information"], "ids": [4625, 4740, 4720, 4726, 4728, 4732, 4756, 1102]} in detailed
    summary = elp.config_filters(own, limits, detailed=False)
    # Older agents: the defaults as preset, no audit level, the audit-only line left out.
    assert summary == DEFAULTS


def test_domain_controller_preset_preserves_budget_and_audit_ids():
    # A six-filter domain controller preset plus 26 custom channels fills the agent budget.
    own = [{"channel": f"Custom-{i}", "levels": ["error"]} for i in range(26)]
    limits = {"event_filter_mode": "add", "event_profile": 1}
    assert elp.check_policy(own, limits) == own
    merged = elp.config_filters(own, limits, detailed=True)
    assert len(merged) == elp.MAX_FILTERS
    assert merged == elp.role_filters(1) + own
    security = next(f for f in merged if f["channel"] == "Security")
    assert security["levels"] == ["audit", "information"]
    assert security["ids"] == [4625, 4740, 4720, 4726, 4728, 4732, 4756, 1102]


def test_domain_controller_preset_over_the_limit_keeps_the_previous_preset():
    # An own Security audit line splits the preset's Security filter in two
    # (audit with the own IDs, information with the preset's): one filter
    # more. A policy that filled the 32 before falls back to the preset as
    # released before 1.25.54, never to its own filters alone.
    own = [{"channel": "Security", "levels": ["audit"], "ids": [4688]}] + \
          [{"channel": f"Custom-{i}", "levels": ["error"]} for i in range(26)]
    previous = elp.previous_preset(elp.role_filters(1))
    assert len(elp.validated_filters(elp.normalized(previous + own))) == elp.MAX_FILTERS
    with pytest.raises(ValueError):
        elp.validated_filters(elp.normalized(elp.role_filters(1) + own))
    merged = elp.config_filters(own, {"event_filter_mode": "add", "event_profile": 1}, detailed=True)
    assert merged == elp.normalized(previous + own)
    assert {"channel": "System", "levels": ["critical", "error"]} in merged
    security = [f for f in merged if f["channel"] == "Security"]
    assert security == [{"channel": "Security", "levels": ["audit"],
                         "ids": [4625, 4740, 4720, 4726, 4728, 4732, 4756, 1102, 4688]}]
    # Saving it is refused, so the operator learns about it on the next edit.
    with pytest.raises(ValueError, match="Added to the role preset"):
        elp.check_policy(own, {"event_filter_mode": "add", "event_profile": 1})
    # One filter fewer fits with the grown preset, and 1102 is collected.
    fits = own[:-1]
    merged = elp.config_filters(fits, {"event_filter_mode": "add", "event_profile": 1}, detailed=True)
    assert {"channel": "Security", "levels": ["information"],
            "ids": [4625, 4740, 4720, 4726, 4728, 4732, 4756, 1102]} in merged
    assert len(merged) == elp.MAX_FILTERS


def test_domain_controller_preset_over_the_id_limit_keeps_the_previous_preset():
    # The information level adds the preset's 8 IDs to the total.
    own = [{"channel": "Security", "levels": ["audit"], "ids": list(range(5000, 5064))}] + \
          [{"channel": f"Custom-{i}", "levels": ["error"], "ids": list(range(10_000 + 64 * i, 10_064 + 64 * i))}
           for i in range(6)] + [{"channel": "Custom-x", "levels": ["error"], "ids": list(range(20_000, 20_000 + 50))}]
    previous = elp.normalized(elp.previous_preset(elp.role_filters(1)) + own)
    assert sum(len(f.get("ids") or []) for f in previous) <= elp.MAX_TOTAL_IDS
    with pytest.raises(ValueError):
        elp.validated_filters(elp.normalized(elp.role_filters(1) + own))
    merged = elp.config_filters(own, {"event_filter_mode": "add", "event_profile": 1}, detailed=True)
    assert merged == previous
    assert {"channel": "System", "levels": ["critical", "error"]} in merged


def test_previous_preset_changes_only_the_domain_controller_security_line():
    for profile in (0, 2, 3):
        assert elp.previous_preset(elp.role_filters(profile)) == elp.role_filters(profile)
    assert elp.previous_preset(elp.base_filters(None)) == elp.base_filters(None)
    dc = elp.role_filters(1)
    assert [f for f in elp.previous_preset(dc) if f["channel"] != "Security"] == \
           [f for f in dc if f["channel"] != "Security"]
    # A policy's own Security information line is never touched.
    own = {"channel": "Security", "levels": ["information"], "ids": [1102]}
    assert elp.previous_preset([own]) == [own]


def test_security_log_cleared_template_on_a_domain_controller_adds_no_filter():
    own = [{"channel": "Security", "levels": ["information"], "ids": [1102]}]
    merged = elp.config_filters(own, {"event_filter_mode": "add", "event_profile": 1}, detailed=True)
    assert merged == elp.config_filters([], {"event_profile": 1}, detailed=True)
    assert len(merged) == len(elp.role_filters(1))


def test_check_policy_refuses_a_preset_plus_own_list_over_the_agent_limits():
    many = [{"channel": f"Custom-{i}", "levels": ["error"]} for i in range(30)]
    assert elp.check_policy(many, {"event_filter_mode": "replace"}) == many
    with pytest.raises(ValueError, match="Added to the role preset: At most 32"):
        elp.check_policy(many, {"event_filter_mode": "add", "event_profile": 1})


# ── Through the routes ───────────────────────────────────────────────

@pytest.fixture(scope="module")
def world(pg_db_module):
    db = pg_db_module
    pid = str(db.scalar("SELECT id FROM agent_policies WHERE name = 'Windows Baseline'"))
    db.execute("UPDATE agent_policies SET event_log_filters = '[]'::jsonb WHERE id = $1", pid)
    return {"db": db, "policy": pid}


def admin(db):
    return api_client(db, role="admin", username="policy-admin", persist_user=True)


@pytest.fixture
def as_agent(world, monkeypatch):
    """/agents/config as an agent on the Windows Baseline policy (agent authentication itself is not under test)."""
    from app.api.v1 import agents

    async def _auth(agent_id, token, db):
        return {"id": "00000000-0000-0000-0000-000000000001", "policy_id": world["policy"],
                "platform": "windows", "update_ring": "stable"}

    monkeypatch.setattr(agents, "_authenticate", _auth)
    return world


def test_agent_config_sends_the_defaults_for_an_empty_policy(as_agent):
    with admin(as_agent["db"]) as c:
        r = c.get("/api/v1/agents/config", headers={"X-Agent-Id": "a", "Authorization": "Bearer t"})
        assert r.status_code == 200, r.text
        assert r.json()["event_log_filters"] == DEFAULTS, "never [] (the agent would query no channel)"
        etag = r.json()["etag"]
        # An agent that fetched before this fix holds the pre-fix ETag; the new one differs, so it fetches again.
        assert c.get("/api/v1/agents/config", headers={"X-Agent-Id": "a", "Authorization": "Bearer t",
                                                       "If-None-Match": f'"{etag}"'}).status_code == 304


def test_config_etag_carries_the_revision(as_agent, monkeypatch):
    from app.api.v1 import agents
    with admin(as_agent["db"]) as c:
        before = c.get("/api/v1/agents/config", headers={"X-Agent-Id": "a", "Authorization": "Bearer t"}).json()["etag"]
        monkeypatch.setattr(agents.event_log_policy, "CONFIG_REVISION", "pre-fix")
        after = c.get("/api/v1/agents/config", headers={"X-Agent-Id": "a", "Authorization": "Bearer t"}).json()["etag"]
        assert before != after


def test_agent_limits_and_flags_carry_only_values_agents_decode():
    from app.api.v1 import agents
    assert agents.agent_int_limits({"event_filter_mode": "add", "event_profile": 1, "x": True, "y": 1.5,
                                    "z": {"a": 1}, "max_processes": 40}) == {"event_profile": 1, "max_processes": 40}
    assert agents.agent_bool_flags({"event_details": True, "cpu": 1, "note": "x", "memory": False}) == \
        {"event_details": True, "memory": False}


def test_policy_api_validates_and_stores_filters(world):
    db, pid = world["db"], world["policy"]
    with admin(db) as c:
        r = c.patch(f"/api/v1/agent-policies/{pid}", json={"event_log_filters": [{"channel": "System", "levels": ["fatal"]}]})
        assert r.status_code == 422 and "not one of" in r.json()["detail"]
        r = c.patch(f"/api/v1/agent-policies/{pid}", json={
            "event_log_filters": [{"channel": "Security", "levels": ["Information"], "ids": [4625]}],
            "feature_flags": {"event_log": True}})
        assert r.status_code == 200, r.text
        assert r.json()["event_log_filters"] == [{"channel": "Security", "levels": ["information"], "ids": [4625]}]
        r = c.post("/api/v1/agent-policies", json={"name": "Bad", "event_log_filters": [{"channel": "", "levels": ["error"]}]})
        assert r.status_code == 422
        r = c.post("/api/v1/agent-policies", json={"name": "Quiet SQL", "event_log_filters": [], "feature_flags": {"event_log": False}})
        assert r.status_code == 200, r.text
        assert (r.json()["event_log_filters"], r.json()["feature_flags"]) == ([], {"event_log": False})
        db.execute("UPDATE agent_policies SET event_log_filters = '[]'::jsonb WHERE id = $1", pid)


def test_policy_api_add_mode_reaches_the_agent(as_agent):
    db, pid = as_agent["db"], as_agent["policy"]
    own = [{"channel": "Security", "levels": ["audit"], "ids": [4688]}]
    try:
        with admin(db) as c:
            r = c.patch(f"/api/v1/agent-policies/{pid}", json={
                "event_log_filters": own,
                "cardinality_limits": {"event_filter_mode": "add", "event_profile": 2}})
            assert r.status_code == 200, r.text
            sent = c.get("/api/v1/agents/config", headers={"X-Agent-Id": "a", "Authorization": "Bearer t"}).json()
            # The agent here has no detailed-events capability: defaults as preset, the audit line left out.
            assert sent["event_log_filters"] == DEFAULTS
            # Agents decode limits as {str: int} and flags as {str: bool}; the
            # mode string made every agent up to 1.16.0 drop the whole policy.
            assert sent["cardinality_limits"] == {"event_profile": 2}
            assert all(isinstance(v, bool) for v in sent["feature_flags"].values())
            r = c.patch(f"/api/v1/agent-policies/{pid}", json={"cardinality_limits": {"event_filter_mode": "merge"}})
            assert r.status_code == 422
            many = [{"channel": f"Custom-{i}", "levels": ["error"]} for i in range(31)]
            # Only the limits change, but they are judged with the stored filters.
            assert c.patch(f"/api/v1/agent-policies/{pid}", json={"event_log_filters": many,
                           "cardinality_limits": {"event_filter_mode": "replace"}}).status_code == 200
            r = c.patch(f"/api/v1/agent-policies/{pid}", json={"cardinality_limits": {"event_filter_mode": "add"}})
            assert r.status_code == 422 and "Added to the role preset" in r.json()["detail"]
    finally:
        db.execute("UPDATE agent_policies SET event_log_filters = '[]'::jsonb, cardinality_limits = '{}'::jsonb WHERE id = $1", pid)


def test_preview_shows_what_each_kind_of_agent_gets(world):
    with admin(world["db"]) as c:
        r = c.post("/api/v1/agent-policies/event-log-preview", json={
            "event_log_filters": [{"channel": "Security", "levels": ["audit"], "ids": [4688]},
                                  {"channel": "Application", "levels": ["warning"], "ids": [1000]}],
            "cardinality_limits": {"event_filter_mode": "add", "event_profile": 0}})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["mode"] == "add"
        # Grouped by channel in order of first appearance; the preset comes first.
        assert body["detailed"] == elp.role_filters(0) + [
            {"channel": "Application", "levels": ["warning"], "ids": [1000]},
            {"channel": "Security", "levels": ["audit"], "ids": [4688]}]
        assert all("audit" not in f["levels"] for f in body["summary"])
        bad = c.post("/api/v1/agent-policies/event-log-preview", json={
            "event_log_filters": [{"channel": "System", "levels": ["loud"]}]})
        assert bad.status_code == 422

