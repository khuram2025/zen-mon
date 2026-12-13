"""LDAP diagnostic boundaries. No test contacts a network directory."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import ldap3
import pytest
from fastapi import HTTPException

from app.api.v1 import auth_settings as settings
from app.services import external_auth as directory


def configuration(**patch):
    return {**directory.LDAP_DEFAULTS, "server": "dc.example.invalid", "base_dn": "dc=example,dc=invalid",
            "bind_dn": "reader@example.invalid", "bind_password": "fixture", "enabled": True, **patch}


@pytest.mark.parametrize("change", [
    {"server": "other.example.invalid"}, {"port": 636}, {"use_ssl": True},
    {"use_starttls": False}, {"bind_dn": "another@example.invalid"}, {"ca_certificate_pem": "changed"},
])
@pytest.mark.asyncio
async def test_secret_requires_reconfirmation_for_save_and_test(monkeypatch, change):
    stored = configuration()
    override = settings.LdapConfigIn(**{**stored, **change, "bind_password": ""})
    monkeypatch.setattr(settings, "_load", AsyncMock(return_value=stored))
    with pytest.raises(HTTPException, match="Re-enter"):
        settings._with_override(stored, override, "bind_password")
    with pytest.raises(HTTPException, match="Re-enter"):
        await settings._save(None, None, "ldap", override)
    override.bind_password = " replacement "
    assert settings._with_override(stored, override, "bind_password")["bind_password"] == " replacement "


@pytest.mark.asyncio
@pytest.mark.parametrize("username,password", [("user", ""), ("", "fixture"), ("  ", "fixture")])
async def test_partial_pair_never_connects(monkeypatch, username, password):
    monkeypatch.setattr(settings, "_load", AsyncMock(return_value=configuration()))
    run = AsyncMock()
    monkeypatch.setattr(settings, "_run_blocking", run)
    result = await settings.test_ldap(settings.TestCredentialsIn(username=username, password=password), None, None)
    assert not result["success"] and result["steps"] == [{"name": "configuration", "ok": False}]
    run.assert_not_called()


def fake_connection(ok=True, code="52e"):
    return SimpleNamespace(open=Mock(), closed=False, start_tls=Mock(return_value=True),
                           bind=Mock(return_value=ok), unbind=Mock(), search=Mock(),
                           result={"result": 0 if ok else 49, "message": "private diagnostic, data " + code + ", v1"})


@pytest.mark.parametrize("code,reason", [("52e", "Credentials rejected"), ("775", "locked"),
                                         ("533", "disabled"), ("532", "expired"), ("773", "change")])
def test_service_failure_redacted_before_lookup(monkeypatch, code, reason):
    conn = fake_connection(False, code)
    monkeypatch.setattr(ldap3, "Connection", Mock(return_value=conn))
    cfg = configuration(_ldap_steps=[])
    with pytest.raises(directory.ExternalAuthError) as error:
        directory.ldap_authenticate(cfg, "alice", "fixture")
    assert reason in str(error.value) and "private diagnostic" not in str(error.value)
    assert cfg["_ldap_steps"] == [{"name": "connection", "ok": True}, {"name": "tls", "ok": True},
                                  {"name": "service_bind", "ok": False}]
    conn.search.assert_not_called()
    conn.unbind.assert_called_once()


class Entry(dict):
    entry_dn = "cn=directory,dc=example,dc=invalid"


def test_upn_verified_against_short_name_and_user_denial(monkeypatch):
    entry = Entry(sAMAccountName=SimpleNamespace(values=["different"]),
                  userPrincipalName=SimpleNamespace(values=["alice@example.invalid"]))
    conn = fake_connection()
    conn.entries = [entry]
    reject = fake_connection(False, "775")
    connect = Mock(side_effect=[conn, reject])
    monkeypatch.setattr(ldap3, "Connection", connect)
    cfg = configuration(_ldap_steps=[])
    with pytest.raises(directory.ExternalAuthError, match="user bind failed.*locked"):
        directory.ldap_authenticate(cfg, "alice@example.invalid", "fixture")
    assert [c.args[1] for c in conn.search.call_args_list] == [
        "(userPrincipalName=alice@example.invalid)", "(sAMAccountName=different)"]
    assert cfg["_ldap_steps"][-2:] == [{"name": "lookup", "ok": True}, {"name": "credentials", "ok": False}]
    assert connect.call_args.kwargs["user"] == entry.entry_dn


def test_upn_rejects_ambiguous_short_name(monkeypatch):
    conn = fake_connection()
    entry = Entry(sAMAccountName=SimpleNamespace(values=["alice"]),
                  userPrincipalName=SimpleNamespace(values=["alice@example.invalid"]))
    def search(base, query, **kwargs):
        conn.entries = [entry] if "userPrincipalName" in query else [entry, entry]
    conn.search = search
    connect = Mock(return_value=conn)
    monkeypatch.setattr(ldap3, "Connection", connect)
    with pytest.raises(directory.ExternalAuthError, match="ambiguous"):
        directory.ldap_authenticate(configuration(), "alice@example.invalid", "fixture")
    assert connect.call_count == 1


@pytest.mark.asyncio
async def test_draft_does_not_publish_health_and_missing_group_kind_maps(monkeypatch):
    cfg = configuration(group_mappings=[{"group": "Operations", "role": "viewer"}])
    monkeypatch.setattr(settings, "_load", AsyncMock(return_value=cfg))
    remember = AsyncMock()
    monkeypatch.setattr(settings, "_remember_test", remember)
    monkeypatch.setattr(settings, "_existing_roles", AsyncMock(return_value={"viewer": set()}))
    monkeypatch.setattr(settings, "_admission", AsyncMock(return_value={"uses_listed_role": False, "would_sign_in": False}))
    monkeypatch.setattr(settings, "_run_blocking", AsyncMock(return_value={
        "dn": "cn=test", "groups": ["CN=Operations,DC=invalid"], "email": None, "full_name": None}))
    data = settings.TestCredentialsIn(username="alice", password="fixture",
        ldap={**cfg, "base_dn": "ou=people,dc=invalid", "bind_password": ""})
    result = await settings.test_ldap(data, None, None)
    assert result["success"] and not result["would_sign_in"] and not result["saved_configuration"]
    assert result["mapped_role"] == "viewer"
    remember.assert_not_called()
    data.ldap.base_dn = cfg["base_dn"]
    result = await settings.test_ldap(data, None, None)
    assert result["saved_configuration"] and remember.call_args.args[3] is False
