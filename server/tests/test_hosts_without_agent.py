"""Hosts without an agent (NemesIIS response plan, Phase 1 part 4; app.services.hosts_without_agent).

Unit tests for name and address normalisation, merging sightings into hosts
and the verdicts, plus disposable-PostgreSQL tests (pg_fixture, never the
appliance database) for migrate-225: every source read from its own table,
the scope refusal, and reviews with their audit trail.
"""
from __future__ import annotations

from datetime import datetime, timezone

from app.services import hosts_without_agent as gaps

from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)


# ── Identity ─────────────────────────────────────────────────────────────────

def test_short_names_and_addresses():
    assert gaps.short_name("HQ-CRMFE01.corp.example") == "hq-crmfe01"
    assert gaps.short_name("CORP\\HQ-CRMFE01$") == "hq-crmfe01"
    assert gaps.short_name("HQ-CRMFE01 (CRM frontend)") == "hq-crmfe01"
    assert gaps.short_name("10.1.2.3") is None and gaps.short_name("fe80::1") is None
    assert gaps.short_name("") is None and gaps.short_name(None) is None
    assert gaps.short_name("bad/name") is None
    assert gaps.address("10.1.2.3/24") == "10.1.2.3"
    assert gaps.address("127.0.0.1") is None and gaps.address("fe80::1%eth0") is None
    assert gaps.address("not an ip") is None


def s(kind, name=None, names=(), ips=(), inventory=None, **kw):
    return gaps.sighting(kind, name=name, names=list(names), ips=list(ips), inventory=inventory, **kw)


AGENTS = [{"server_id": "a1", "server_name": "web-01", "hostname": "WEB-01", "display_name": "web-01",
           "fqdn": "web-01.corp.example", "primary_ip": "10.0.0.1", "agent_hostname": "WEB-01",
           "agent_ip": "10.0.0.1", "device_ip": None, "device_hostname": None}]


def test_merge_by_name_then_address():
    hosts = gaps.merge([
        s("vm", "HQ-CRMFE01", ["hq-crmfe01", "crm-frontend"], ["10.0.0.9"]),
        s("discovery", "crm-frontend", ["crm-frontend"], ["10.0.0.9"]),
        s("device_tracker", "10.0.0.9", [], ["10.0.0.9"]),            # nameless: joins by address
        s("discovery", "other", ["other"], ["10.0.0.9"]),             # named differently: its own host
        s("device_tracker", None, [], []),                            # nothing to compare: dropped
    ])
    assert [h["names"] for h in hosts] == [["hq-crmfe01", "crm-frontend"], ["other"]]
    assert len(hosts[0]["sightings"]) == 3


def test_verdicts():
    by_name, by_ip = gaps.agent_index(AGENTS)
    judge = lambda *sightings: gaps.judge(gaps.merge(sightings)[0], by_name, by_ip)[0]  # noqa: E731
    assert judge(s("vm", "web-01.corp.example", ["web-01"], ["10.9.9.9"])) == "covered"
    assert judge(s("device_tracker", "10.0.0.1", [], ["10.0.0.1"])) == "covered", "address only"
    assert judge(s("discovery", "imposter", ["imposter"], ["10.0.0.1"])) == "conflict"
    assert judge(s("inventory_server", "db-01", ["db-01"], [], inventory={"kind": "server", "id": "x"})) == "no_agent"
    assert judge(s("vm", "HQ-CRMFE01", ["hq-crmfe01"], ["10.0.0.9"])) == "not_in_inventory"


def test_build_counts_reviews_and_order():
    sightings = [
        s("vm", "zeta", ["zeta"], ["10.0.1.1"]),
        s("vm", "alpha", ["alpha"], ["10.0.1.2"]),
        s("inventory_server", "db-01", ["db-01"], ["10.0.1.3"], inventory={"kind": "server", "id": "x"}),
        s("discovery", "imposter", ["imposter"], ["10.0.0.1"]),
        s("vm", "web-01", ["web-01"], []),
        s("discovery", "printer-ish", ["reviewed-host"], ["10.0.1.4"]),
    ]
    reviews = {"ip:10.0.1.4": {"reason": "not_a_server", "reason_label": "Not a server"}}
    out = gaps.build(sightings, AGENTS, reviews)
    assert [i["name"] for i in out["items"]] == ["imposter", "alpha", "zeta", "db-01", "printer-ish"]
    assert out["counts"] == {"conflict": 1, "not_in_inventory": 2, "no_agent": 1, "reviewed": 1, "covered": 1}
    assert out["items"][0]["agent_server"] == {"id": "a1", "name": "web-01"}
    assert out["items"][-1]["review"]["key"] == "ip:10.0.1.4", "a review by address matches the host"


def test_vm_power_and_sighting():
    assert gaps.vm_powered_off({"power_state": "poweredOff"}) and gaps.vm_powered_off({"power_state": "OFF"})
    assert not gaps.vm_powered_off({"power_state": "poweredOn"}) and not gaps.vm_powered_off({})
    vm = gaps.vm_sighting({"name": "CRM Frontend", "attributes": {"hostname": "HQ-CRMFE01.corp.example",
                                                                   "ip_addresses": ["10.0.0.9", "fe80::2"],
                                                                   "guest_os": "Windows Server 2019"}},
                          "vcenter", "c1", NOW)
    assert vm["names"] == ["hq-crmfe01", "crm"] and vm["ips"] == ["10.0.0.9"]
    assert vm["detail"] == "VM CRM Frontend" and vm["os"] == "Windows Server 2019"


def test_review_validation():
    assert gaps.validate_review("NAME:HQ-CRMFE01", "not_a_server", "") == ("name:hq-crmfe01", "not_a_server", None)
    assert gaps.validate_review("ip:10.0.0.9", "decommissioned", " gone ")[2] == "gone"
    for key, reason, note in (("hq-crmfe01", "not_a_server", None), ("name:a b", "not_a_server", None),
                              ("ip:nope", "not_a_server", None), ("name:x", "because", None),
                              ("name:x", "other", None), ("name:x", "other", "n" * 501)):
        try:
            gaps.validate_review(key, reason, note)
        except ValueError:
            continue
        raise AssertionError(f"accepted {key!r} {reason!r} {note!r}")


# ── PostgreSQL ───────────────────────────────────────────────────────────────

def clean(db):
    db.execute("DELETE FROM devices")       # the migrations' demo devices include seven servers


def seed(db):
    clean(db)
    web = db.scalar("INSERT INTO servers (display_name, hostname, primary_ip, collection_mode) "
                    "VALUES ('web-01', 'WEB-01', '10.0.0.1', 'agent') RETURNING id")
    db.execute("INSERT INTO agents (agent_uid, server_id, hostname, platform, version, status, authorized_at, "
               "api_key_hash, last_heartbeat_at) VALUES ('uid-web', $1, 'WEB-01', 'windows', '1.16.0', 'online', "
               "now(), repeat('a', 64), now())", web)
    # A server whose agent was revoked, and one monitored over WMI: both without an agent.
    old = db.scalar("INSERT INTO servers (display_name, hostname, primary_ip, collection_mode) "
                    "VALUES ('old-01', 'old-01', '10.0.0.2', 'agent') RETURNING id")
    db.execute("INSERT INTO agents (agent_uid, server_id, hostname, platform, version, status, api_key_hash, "
               "revoked_at) VALUES ('uid-old', $1, 'old-01', 'windows', '1.14.4', 'disabled', repeat('b', 64), "
               "now())", old)
    db.execute("INSERT INTO servers (display_name, hostname, primary_ip, collection_mode) "
               "VALUES ('wmi-01', 'wmi-01', '10.0.0.3', 'agentless_wmi')")
    # A server-category device no server links to.
    db.execute("INSERT INTO devices (hostname, ip_address, device_type) VALUES ('ESX-07', '10.0.0.7', 'server')")
    resources = [
        {"id": "vm:1", "kind": "vm", "name": "CRM Frontend", "power_state": "poweredOn",
         "attributes": {"hostname": "HQ-CRMFE01.corp.example", "ip_addresses": ["10.0.0.9"]}},
        {"id": "vm:2", "kind": "vm", "name": "web-01", "power_state": "poweredOn", "attributes": {}},
        {"id": "vm:3", "kind": "vm", "name": "old-template", "power_state": "poweredOff", "attributes": {}},
        {"id": "host:1", "kind": "host", "name": "esx-01", "attributes": {}},
    ]
    db.execute("INSERT INTO virtualization_connectors (id, name, provider, endpoint, config, last_success_at, snapshot) "
               "VALUES (gen_random_uuid(), 'vcenter', 'vmware', 'https://vc.example', '{}'::jsonb, now(), $1::jsonb)",
               {"resources": resources, "alerts": []})
    profile = db.scalar("INSERT INTO discovery_profiles (name) VALUES ('Server VLAN') RETURNING id")
    run = db.scalar("INSERT INTO discovery_runs (profile_id, trigger_type) VALUES ($1, 'manual') RETURNING id", profile)
    for ip, host, dtype, os_name in (("10.0.0.10", "OLY-CUSTPORT-01", None, "Windows Server 2022"),
                                     ("10.0.0.11", "core-sw", "switch", "Cisco IOS"),
                                     ("10.0.0.1", "imposter", "server", None)):
        db.execute("INSERT INTO discovery_results_v2 (run_id, profile_id, ip_address, hostname, device_type, os, status) "
                   "VALUES ($1, $2, $3, $4, $5, $6, 'new')", run, profile, ip, host, dtype, os_name)
    db.execute("INSERT INTO udt_endpoints (mac, hostname, ip_address, endpoint_type, last_seen) "
               "VALUES ('00:11:22:33:44:55', 'files-02', '10.0.0.12', 'server', now())")
    db.execute("INSERT INTO udt_endpoints (mac, hostname, ip_address, endpoint_type, last_seen) "
               "VALUES ('00:11:22:33:44:56', 'laptop-9', '10.0.0.13', 'workstation', now())")
    db.execute("INSERT INTO udt_domain_controllers (name, host) VALUES ('DC01', 'dc01.corp.example')")


def test_api_reads_every_source(pg_db):
    db = pg_db
    seed(db)
    with api_client(db, role="admin") as c:
        r = c.get("/api/v1/agent-fleet/hosts-without-agent")
    assert r.status_code == 200, r.text
    body = r.json()
    items = {i["name"]: i for i in body["items"]}
    assert set(items) == {"imposter", "HQ-CRMFE01.corp.example", "OLY-CUSTPORT-01", "files-02",
                          "dc01.corp.example", "old-01", "wmi-01", "ESX-07"}
    assert items["imposter"]["verdict"] == "conflict" and items["imposter"]["agent_server"]["name"] == "web-01"
    assert items["HQ-CRMFE01.corp.example"]["verdict"] == "not_in_inventory"
    assert items["HQ-CRMFE01.corp.example"]["sources"] == ["vm"]
    assert items["old-01"]["verdict"] == "no_agent"
    assert items["old-01"]["sightings"][0]["detail"] == "Its agent was revoked"
    assert items["wmi-01"]["sightings"][0]["detail"] == "Collection mode: agentless_wmi"
    assert items["ESX-07"]["inventory"]["kind"] == "device"
    assert body["counts"]["covered"] == 1, "the web-01 VM matches the agent server by name"
    assert body["skipped"] == {"powered_off_vms": 1, "not_server_like": 1}
    sources = {x["key"]: x for x in body["sources"]}
    assert sources["vm"]["state"] == "ok" and sources["vm"]["count"] == 2
    assert sources["discovery"]["count"] == 2 and sources["device_tracker"]["count"] == 2
    assert db.scalar("SELECT count(*) FROM servers") == 3 and db.scalar("SELECT count(*) FROM devices") == 1, \
        "the list never creates anything"


def test_empty_appliance_reports_sources_not_configured(pg_db):
    clean(pg_db)
    with api_client(pg_db, role="admin") as c:
        body = c.get("/api/v1/agent-fleet/hosts-without-agent").json()
    assert body["total"] == 0 and body["items"] == []
    states = {x["key"]: x["state"] for x in body["sources"]}
    assert states == {"inventory": "ok", "vm": "not_configured", "discovery": "not_configured",
                      "device_tracker": "not_configured"}


def test_scoped_users_are_refused(pg_db):
    with api_client(pg_db, role="viewer", scope_tags=("web",), username="web-team") as c:
        r = c.get("/api/v1/agent-fleet/hosts-without-agent")
    assert r.status_code == 403


def test_reviews_hide_hosts_and_are_audited(pg_db):
    db = pg_db
    seed(db)
    with api_client(db, role="viewer") as c:
        assert c.put("/api/v1/agent-fleet/hosts-without-agent/reviews",
                     json={"key": "name:esx-07", "reason": "agent_not_possible"}).status_code == 403
    with api_client(db, role="admin", username="reviewer", persist_user=True) as c:
        r = c.put("/api/v1/agent-fleet/hosts-without-agent/reviews",
                  json={"key": "name:ESX-07", "reason": "agent_not_possible", "note": "ESXi host"})
        assert r.status_code == 200, r.text
        assert c.put("/api/v1/agent-fleet/hosts-without-agent/reviews",
                     json={"key": "name:x", "reason": "other"}).status_code == 422
        body = c.get("/api/v1/agent-fleet/hosts-without-agent").json()
        esx = next(i for i in body["items"] if i["name"] == "ESX-07")
        assert esx["review"]["reason"] == "agent_not_possible" and esx["review"]["reviewed_by"] == "reviewer"
        assert body["items"][-1]["name"] == "ESX-07", "reviewed hosts sort last"
        assert body["counts"]["reviewed"] == 1 and body["counts"]["no_agent"] == 2
        assert c.delete("/api/v1/agent-fleet/hosts-without-agent/reviews",
                        params={"key": "name:esx-07"}).status_code == 200
        assert c.delete("/api/v1/agent-fleet/hosts-without-agent/reviews",
                        params={"key": "name:esx-07"}).status_code == 404
    audit = db.query("SELECT action, resource_id FROM audit_logs WHERE resource_type = 'agent_gap_review' "
                     "ORDER BY created_at, action")
    assert audit == [("agent_gap.reviewed", "name:esx-07"), ("agent_gap.review_removed", "name:esx-07")]
    assert db.scalar("SELECT count(*) FROM agent_gap_reviews") == 0
