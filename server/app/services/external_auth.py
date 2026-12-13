"""External authentication: LDAP / Active Directory and RADIUS.

Configuration lives in the ``system_settings`` KV table under the keys
``auth.ldap`` and ``auth.radius`` (same pattern as ``security.tls``).
Both providers authenticate with the user's own credentials — LDAP via
service-account search + user bind, RADIUS via PAP Access-Request — and
map the result onto a ZenPlus role:

  LDAP    group_mappings: [{"group": <DN or CN>, "role": <role name>}]
          matched (first hit wins, case-insensitive) against the user's
          memberOf values; falls back to default_role.
  RADIUS  class_mappings: [{"value": <string>, "role": <role name>}]
          matched against the Class / Filter-Id reply attributes;
          falls back to default_role.

An empty default_role means "deny users that match no mapping".

ldap3 and pyrad are synchronous; callers run these via
``asyncio.to_thread``. Externally-authenticated users are provisioned as
rows in ``users`` with ``auth_source`` set and an unusable password hash,
so every other part of the app (audit, FKs, sessions) works unchanged.
"""

from __future__ import annotations

import logging
import re
import ssl
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Sentinel stored for external accounts; bcrypt will never verify it, so
# a local login against an external account always fails closed.
EXTERNAL_PASSWORD_HASH = "!external-auth!"

LDAP_SETTINGS_KEY = "auth.ldap"
RADIUS_SETTINGS_KEY = "auth.radius"

LDAP_DEFAULTS: dict = {
    "enabled": False,
    "server": "",
    "port": 389,
    "use_ssl": False,
    "use_starttls": True,
    "ca_certificate_pem": "",
    "bind_dn": "",
    "bind_password": "",
    "base_dn": "",
    "user_filter": "(sAMAccountName={username})",
    "email_attr": "mail",
    "name_attr": "displayName",
    "group_attr": "memberOf",
    "group_mappings": [],   # [{"group": "CN=NetAdmins,...", "role": "admin"}]
    "default_role": "",
    "auto_provision": False,
    # Server-managed metadata (not part of the editable form).
    "revision": 0,
    "updated_at": "",
    "updated_by": "",
}

RADIUS_DEFAULTS: dict = {
    "enabled": False,
    "server": "",
    "port": 1812,
    "secret": "",
    "timeout": 5,
    "retries": 3,
    "nas_identifier": "zenplus",
    "class_mappings": [],   # [{"value": "netadmins", "role": "admin"}]
    # Empty = deny users that match no mapping. A privilege must be chosen on
    # purpose, never inherited from a default.
    "default_role": "",
    "auto_provision": True,
    "revision": 0,
    "updated_at": "",
    "updated_by": "",
}

# Upper bound for timeout x retries: the browser request budget is 30 s and a
# synchronous provider attempt cannot be cancelled once started.
RADIUS_MAX_TOTAL_SECONDS = 30

_RADIUS_DICT_PATH = Path(__file__).with_name("radius_dictionary")


class ExternalAuthError(Exception):
    """Configuration or connectivity problem (not bad credentials)."""


def merge_config(defaults: dict, stored: Optional[dict]) -> dict:
    cfg = dict(defaults)
    if isinstance(stored, dict):
        cfg.update({k: v for k, v in stored.items() if k in defaults})
    return cfg


# ── LDAP ──────────────────────────────────────────────────────────────────────

_DN_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{2}|.)", re.S)


def _unescape_dn_value(value: str) -> str:
    """RFC 4514 un-escaping: ``\\,`` -> ``,`` and ``\\2C`` -> ``,``."""
    def repl(m: "re.Match[str]") -> str:
        g = m.group(1)
        return chr(int(g, 16)) if len(g) == 2 and all(c in "0123456789abcdefABCDEF" for c in g) else g
    return _DN_ESCAPE_RE.sub(repl, value)


def _ldap_cn(dn: str) -> str:
    """First RDN value of a DN, un-escaped and lower-cased:
    'CN=Net Admins,OU=...' -> 'net admins'; 'CN=Ops\\, East,OU=...' -> 'ops, east'."""
    try:
        from ldap3.utils.dn import parse_dn
        first = parse_dn(dn, escape=False, strip=True)[0]
        return _unescape_dn_value(first[1]).strip().lower()
    except Exception:
        head = dn.split(",", 1)[0]
        return (head.split("=", 1)[1] if "=" in head else head).strip().lower()


def ldap_username_rule(cfg: dict, username: str):
    """Only exact AD account names can admit a user in listed-accounts mode."""
    if username:
        for index, rule in enumerate(cfg.get("group_mappings") or []):
            if (rule.get("kind") == "username" and rule.get("role")
                    and rule.get("group", "").strip().lower() == username.lower()):
                return rule["role"], {"kind": "mapping", "index": index, "match": rule["group"]}
    return None, None


def explain_ldap_role(cfg: dict, groups: list[str], username: str = "") -> tuple[Optional[str], Optional[dict]]:
    """(role, matched rule). The rule is {'kind': 'mapping', 'index': i, 'match': text}
    for a mapping row, {'kind': 'default'} for the fallback, or None when nothing matched."""
    role, matched = ldap_username_rule(cfg, username)
    if matched:
        return role, matched
    lowered = [g.lower() for g in groups]
    cns = {_ldap_cn(g) for g in groups}
    for i, mapping in enumerate(cfg.get("group_mappings") or []):
        wanted = str(mapping.get("group", "")).strip().lower()
        role = mapping.get("role")
        if not wanted or not role:
            continue
        if mapping.get("kind", "group") == "group" and (wanted in lowered or wanted in cns):
            return role, {"kind": "mapping", "index": i, "match": mapping.get("group")}
    if cfg.get("default_role"):
        return cfg["default_role"], {"kind": "default"}
    return None, None


def map_ldap_role(cfg: dict, groups: list[str]) -> Optional[str]:
    return explain_ldap_role(cfg, groups)[0]



def _step(cfg, name, ok=False):
    # Only the admin test supplies this request-local list. No directory
    # response text, identifiers or passwords are placed in it.
    steps = cfg.get("_ldap_steps")
    if steps is not None:
        if steps and steps[-1]["name"] == name:
            steps[-1]["ok"] = ok
        else:
            steps.append({"name": name, "ok": ok})


def _bind_failure(result, *, service):
    """Translate only known AD status codes. Discard the server's raw diagnostic."""
    result = result or {}
    match = re.search(r"\bdata\s+([a-f0-9]{3,8})\b", str(result.get("message", "")), re.I)
    reasons = {
        "525": "Account not found. Check the account name.",
        "52e": "Credentials rejected. Check the account name and current password.",
        "52f": "An account restriction prevents sign-in.",
        "530": "Sign-in is outside permitted hours.",
        "531": "This workstation is not permitted.",
        "532": "The account password has expired.",
        "533": "The account is disabled.",
        "701": "The account has expired.",
        "773": "A password change is required.",
        "775": "The account is locked. Stop retries and contact the directory administrator.",
    }
    reason = "Directory rejected the bind. Check directory policy and server logs."
    if result.get("result") == 49 or result.get("description") == "invalidCredentials":
        reason = reasons.get(match[1].lower().lstrip("0") if match else "",
                             "Credentials rejected. Check the account name, password and account status.")
    if service:
        return "LDAP service bind failed. " + reason + " Check the service account under Connection. No user password was tested."
    return "LDAP user bind failed. " + reason


def default_ad_filter(cfg):
    return (cfg.get("user_filter") or LDAP_DEFAULTS["user_filter"]).strip().lower() == LDAP_DEFAULTS["user_filter"].lower()


def ldap_upn(cfg, username):
    return default_ad_filter(cfg) and "@" in username


def ldap_verified_name(cfg, username, info):
    sam = info.get("ad_username") or ""
    if ldap_upn(cfg, username):
        if sam and (info.get("upn") or "").lower() == username.lower():
            return sam
        return ""
    return sam if sam.lower() == username.lower() else ""


def ldap_open(cfg: dict, user: Optional[str], password: Optional[str], *, user_bind=False):
    """Verify directory identity and finish TLS before any credential bind."""
    import ldap3
    if not cfg.get('use_ssl') and not cfg.get('use_starttls'):
        raise ExternalAuthError('LDAP requires LDAPS or StartTLS with certificate verification')
    if bool((user or "").strip()) != bool(password):
        raise ExternalAuthError('Provide both the service account and its bind password, or leave both blank for anonymous search.')
    if not user_bind:
        _step(cfg, "connection")
    conn = None
    try:
        tls = ldap3.Tls(validate=ssl.CERT_REQUIRED, ca_certs_data=cfg.get('ca_certificate_pem') or None)
        server = ldap3.Server(cfg['server'].strip(), port=int(cfg.get('port') or (636 if cfg.get('use_ssl') else 389)),
                              use_ssl=bool(cfg.get('use_ssl')), tls=tls, connect_timeout=10)
        conn = ldap3.Connection(server, user=(user or "").strip() or None, password=password or None,
                               receive_timeout=10, auto_bind=False, raise_exceptions=False, auto_referrals=False)
        conn.open()
        if conn.closed:
            raise ExternalAuthError('LDAP connection could not be established')
        if not user_bind:
            _step(cfg, "connection", True)
            _step(cfg, "tls")
        if not cfg.get('use_ssl') and not conn.start_tls():
            raise ExternalAuthError('LDAP StartTLS failed. No credentials were sent.')
        if not user_bind:
            _step(cfg, "tls", True)
        return conn
    except Exception as exc:
        if conn is not None:
            conn.unbind()
        if isinstance(exc, ExternalAuthError):
            raise
        # ldap3 can wrap certificate errors inside a socket exception.
        if isinstance(exc, ssl.SSLError) or re.search(r"certificate|ssl|tls|hostname.*match", str(exc), re.I):
            if not user_bind:
                _step(cfg, "connection", True)
                _step(cfg, "tls")
            raise ExternalAuthError("LDAP TLS verification failed. Check the CA chain, hostname, expiry and appliance clock.") from None
        raise ExternalAuthError("Cannot connect to the LDAP server. Check DNS, port and connectivity.") from None


def _service_connection(cfg):
    conn = ldap_open(cfg, cfg.get("bind_dn"), cfg.get("bind_password"))
    _step(cfg, "service_bind")
    try:
        if not conn.bind():
            raise ExternalAuthError(_bind_failure(conn.result, service=True))
        _step(cfg, "service_bind", True)
        return conn
    except Exception:
        conn.unbind()
        raise


def ldap_test_bind(cfg: dict):
    _service_connection(cfg).unbind()


def ldap_lookup_user(cfg: dict, username: str) -> Optional[dict]:
    """Resolve one object. An AD UPN must uniquely identify the same object as its short name."""
    import ldap3
    from ldap3.core.exceptions import LDAPException
    from ldap3.utils.conv import escape_filter_chars

    if not cfg.get("server") or not cfg.get("base_dn"):
        raise ExternalAuthError("LDAP server and base DN are required")
    username = username.strip()
    is_upn = ldap_upn(cfg, username)
    template = cfg.get("user_filter") or LDAP_DEFAULTS["user_filter"]
    if "{username}" not in template:
        raise ExternalAuthError("The LDAP search filter must include {username}.")
    if is_upn:
        template = "(userPrincipalName={username})"

    try:
        search_conn = _service_connection(cfg)
        try:
            _step(cfg, "lookup")
            attrs = [a for a in (cfg.get("email_attr"), cfg.get("name_attr"), cfg.get("group_attr")) if a]
            if default_ad_filter(cfg) or any(m.get("kind") == "username" for m in cfg.get("group_mappings") or []):
                if "sAMAccountName" not in attrs:
                    attrs.append("sAMAccountName")
            if is_upn and "userPrincipalName" not in attrs:
                attrs.append("userPrincipalName")

            def unique_entry(pattern, value):
                flt = pattern.replace("{username}", escape_filter_chars(value))
                search_conn.search(cfg["base_dn"], flt, search_scope=ldap3.SUBTREE, attributes=attrs, size_limit=2)
                code = (search_conn.result or {}).get("result")
                if code == 4 or len(search_conn.entries) > 1:
                    raise ExternalAuthError("Directory lookup is ambiguous. Narrow the Base DN or search filter.")
                if code != 0:
                    raise ExternalAuthError("Directory search failed. Check the Base DN, user filter and search permissions.")
                if not search_conn.entries:
                    if "_ldap_steps" in cfg:
                        raise ExternalAuthError("No matching directory user. Check the login name, Base DN and user filter.")
                    return None
                return search_conn.entries[0]

            entry = unique_entry(template, username)
            if entry is None:
                return None

            def _attr_values(name: str) -> list[str]:
                try:
                    return [str(v) for v in entry[name].values] if name in entry else []
                except (KeyError, LDAPException):
                    return []

            sam = next(iter(_attr_values("sAMAccountName")), "")
            upn = next(iter(_attr_values("userPrincipalName")), "")
            if is_upn:
                short = unique_entry(LDAP_DEFAULTS["user_filter"], sam) if sam and len(sam) <= 100 else None
                if short is None or short.entry_dn != entry.entry_dn or upn.lower() != username.lower():
                    raise ExternalAuthError("The UPN does not resolve to a unique AD short account in this search base.")
            email_vals = _attr_values(cfg.get("email_attr") or "mail")
            name_vals = _attr_values(cfg.get("name_attr") or "displayName")
            _step(cfg, "lookup", True)
            return {
                "dn": entry.entry_dn, "ad_username": sam, "upn": upn,
                "email": email_vals[0] if email_vals else None,
                "full_name": name_vals[0] if name_vals else None,
                "groups": _attr_values(cfg.get("group_attr") or "memberOf"),
            }
        finally:
            search_conn.unbind()
    except (LDAPException, OSError):
        raise ExternalAuthError("LDAP service bind or lookup interrupted. Check connectivity, search permissions and filter syntax.") from None


def ldap_authenticate(cfg: dict, username: str, password: str) -> Optional[dict]:
    """Find a user, then verify their password with a separate directory bind."""
    if not password or not username.strip():
        return None
    info = ldap_lookup_user(cfg, username)
    if info is None:
        return None
    return ldap_verify_user(cfg, info, password)


def ldap_verify_user(cfg, info, password):
    """Verify the exact DN just resolved by the server, never a submitted DN."""
    from ldap3.core.exceptions import LDAPException
    if not password or not info.get("dn"):
        return None
    _step(cfg, "credentials")
    try:
        user_conn = ldap_open(cfg, info["dn"], password, user_bind=True)
        try:
            if not user_conn.bind():
                if "_ldap_steps" in cfg:
                    raise ExternalAuthError(_bind_failure(user_conn.result, service=False))
                return None
            _step(cfg, "credentials", True)
            return info
        finally:
            user_conn.unbind()
    except (LDAPException, OSError):
        raise ExternalAuthError("LDAP user bind interrupted. Check the secure connection.") from None


# ── RADIUS ────────────────────────────────────────────────────────────────────

RADIUS_ATTRIBUTES = ("Class", "Filter-Id", "Reply-Message")


def explain_radius_role(cfg: dict, reply_values: list[str],
                        attributes: Optional[list[tuple[str, str]]] = None) -> tuple[Optional[str], Optional[dict]]:
    """Match mapping rows against the reply. A row may name the attribute it
    applies to ('Class', 'Filter-Id', 'Reply-Message'); without one it matches
    any returned value (the original behaviour). ``attributes`` carries
    (attribute, value) pairs so named rows can be honoured."""
    lowered = [v.lower() for v in reply_values]
    for i, mapping in enumerate(cfg.get("class_mappings") or []):
        wanted = str(mapping.get("value", "")).strip().lower()
        role = mapping.get("role")
        if not wanted or not role:
            continue
        attr = (mapping.get("attribute") or "").strip()
        if attr and attributes is not None:
            pool = [v.lower() for a, v in attributes if a.lower() == attr.lower()]
        else:
            pool = lowered
        if wanted in pool:
            return role, {"kind": "mapping", "index": i, "match": mapping.get("value"),
                          "attribute": attr or None}
    if cfg.get("default_role"):
        return cfg["default_role"], {"kind": "default"}
    return None, None


def map_radius_role(cfg: dict, reply_values: list[str],
                    attributes: Optional[list[tuple[str, str]]] = None) -> Optional[str]:
    return explain_radius_role(cfg, reply_values, attributes)[0]


def radius_authenticate(cfg: dict, username: str, password: str) -> Optional[dict]:
    """Verify credentials via RADIUS PAP.

    Returns {"reply_values": [...]} on Access-Accept, None on
    Access-Reject. Raises ExternalAuthError on timeouts or bad config.
    """
    from pyrad import packet
    from pyrad.client import Client, Timeout
    from pyrad.dictionary import Dictionary

    if not password:
        return None
    if not cfg.get("server") or not cfg.get("secret"):
        raise ExternalAuthError("RADIUS server and shared secret are required")

    try:
        client = Client(
            server=cfg["server"],
            authport=int(cfg.get("port") or 1812),
            secret=str(cfg["secret"]).encode(),
            dict=Dictionary(str(_RADIUS_DICT_PATH)),
        )
        timeout = float(cfg.get("timeout") or 5)
        retries = int(cfg.get("retries") or 3)
        # Never exceed the total budget even if an older stored config does.
        while timeout * retries > RADIUS_MAX_TOTAL_SECONDS and retries > 1:
            retries -= 1
        client.timeout = min(timeout, float(RADIUS_MAX_TOTAL_SECONDS))
        client.retries = retries

        req = client.CreateAuthPacket(code=packet.AccessRequest, User_Name=username)
        req["User-Password"] = req.PwCrypt(password)
        if cfg.get("nas_identifier"):
            req["NAS-Identifier"] = str(cfg["nas_identifier"])

        req.add_message_authenticator()
        reply = client.SendPacket(req)
        try:
            verified = reply.verify_message_authenticator(secret=client.secret, original_authenticator=req.authenticator)
        except Exception:
            verified = False
        if not verified:
            raise ExternalAuthError("RADIUS response is missing a valid Message-Authenticator")
    except Timeout as exc:
        raise ExternalAuthError(
            f"RADIUS server {cfg['server']} did not respond (check server, port, and shared secret)"
        ) from exc
    except OSError as exc:
        raise ExternalAuthError(f"Cannot reach RADIUS server {cfg['server']}: {exc}") from exc

    if reply.code != packet.AccessAccept:
        return None

    values: list[str] = []
    attributes: list[tuple[str, str]] = []
    for attr in RADIUS_ATTRIBUTES:
        try:
            for v in reply[attr]:
                text_value = (v.decode("utf-8", errors="replace") if isinstance(v, (bytes, bytearray)) else str(v))
                values.append(text_value)
                attributes.append((attr, text_value))
        except KeyError:
            continue
    return {"reply_values": values, "reply_attributes": attributes}
