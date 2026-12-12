"""SIEM forwarding (NemesIIS Phase 4; docs/siem-forwarding.md).

Unit tests for the configuration, the records (no command line, the message
text exclusions), the wire formats and the senders against localhost
listeners only (UDP, TCP, TLS syslog; an HTTPS collector with a throwaway
certificate), plus disposable-PostgreSQL tests (pg_fixture, never the
appliance database) for the admin-only, audit-required API, the outbox bound
and drop count, the queue hooks and the sender pass. Nothing is ever sent to
a host other than 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import socket
import socketserver
import ssl
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core import crypto
from app.services import file_integrity as fi
from app.services import notification_payload as np
from app.services import process_executions as pe
from app.services import siem_forwarding as sf

from inventory_fleet import api_client
from pg_fixture import pg_cluster, pg_db  # noqa: F401  (fixtures are used by name)

TOKEN = "11111111-2222-3333-4444-555555555555"
UID = "a" * 64


@pytest.fixture(autouse=True)
def _fresh_cache():
    sf.invalidate_cache()
    yield
    sf.invalidate_cache()


@pytest.fixture
def cipher(monkeypatch):
    monkeypatch.setattr(crypto, "_cipher", lambda: AESGCM(bytes(range(32))))


def syslog(**kw):
    base = {"name": "SOC syslog", "type": "syslog", "enabled": True, "streams": ["alerts"],
            "host": "siem.example.test", "transport": "tls"}
    base.update(kw)
    return base


def hec(**kw):
    base = {"name": "Splunk", "type": "splunk_hec", "enabled": True, "streams": ["alerts", "file_changes"],
            "url": "https://splunk.example.test:8088", "token": TOKEN}
    base.update(kw)
    return base


# ── Configuration ───────────────────────────────────────────────────

@pytest.mark.parametrize("host", ["siem.example.test", "siem", "10.0.0.5", "2001:db8::1", "siem-01.corp.local."])
def test_host_names_and_addresses_are_accepted(host):
    assert sf.host_error(host) is None


@pytest.mark.parametrize("host,words", [
    ("", "Enter the host"), ("https://siem.example.test", "not a URL"), ("siem.example.test:514", "not a URL"),
    ("user@siem", "not a URL"), ("siem/path", "not a URL"), ("-siem", "valid host"), ("si_em", "valid host"),
    ("a" * 254, "too long"), ("siem\x00x", "not a URL"),
])
def test_bad_host_names_are_refused(host, words):
    assert words in sf.host_error(host)


def test_off_by_default_and_defaults():
    [d] = sf.validated_destinations([{"name": "x", "type": "syslog", "host": "siem"}], {})
    assert d["enabled"] is False and d["streams"] == []
    assert (d["transport"], d["port"], d["facility"]) == ("tls", 6514, 16)
    [u] = sf.validated_destinations([syslog(transport="udp")], {})
    assert u["port"] == 514


@pytest.mark.parametrize("item,words", [
    (syslog(port=0), "1 to 65535"), (syslog(port=65536), "1 to 65535"), (syslog(port="514"), "1 to 65535"),
    (syslog(transport="http"), "udp, tcp or tls"), (syslog(host="tcp://siem:514"), "not a URL"),
    (syslog(streams=["alerts", "netflow"]), "streams must name"), (syslog(streams=[]), "at least one stream"),
    (syslog(facility=3), "local0-local7"), (syslog(token="x"), "no URL, index or token"),
    (hec(url="http://splunk:8088"), "https://"), (hec(url="https://admin:pw@splunk:8088"), "token field"),
    (hec(url="https://splunk:8088/services/collector?token=abc"), "query"),
    (hec(url="https://splunk:99999"), "1 to 65535"), (hec(url="https://spl unk"), "spaces"),
    (hec(token=None), "Enter the HTTP Event Collector token"), (hec(token="a b"), "without spaces"),
    (hec(index="Main"), "lower-case"), (hec(host="splunk"), "from the URL"),
    (hec(ca_pem="-----BEGIN PRIVATE KEY-----\nx\n-----END PRIVATE KEY-----"), "never a private key"),
    (hec(ca_pem="not a certificate"), "PEM form"),
    ({"name": "", "type": "syslog", "host": "siem"}, "1-64 characters"),
    ({"name": "x", "type": "kafka"}, "syslog or splunk_hec"),
    ({"name": "x", "type": "syslog", "host": "siem", "password": "p"}, "unknown setting"),
])
def test_validation_refuses(item, words):
    with pytest.raises(sf.SiemConfigError) as exc:
        sf.validated_destinations([item], {})
    assert words in str(exc.value)


def test_list_bounds_ids_and_names():
    with pytest.raises(sf.SiemConfigError, match="At most 4"):
        sf.validated_destinations([syslog(name=f"s{i}") for i in range(5)], {})
    with pytest.raises(sf.SiemConfigError, match="another destination"):
        sf.validated_destinations([syslog(), syslog(name="soc SYSLOG")], {})
    with pytest.raises(sf.SiemConfigError, match="unknown destination"):
        sf.validated_destinations([syslog(id="nope")], {})


def test_hec_url_defaults_to_the_event_endpoint_and_a_stored_token_is_kept():
    assert sf.parse_hec_url("https://splunk.example.test:8088") == {
        "host": "splunk.example.test", "port": 8088, "path": "/services/collector/event"}
    assert sf.parse_hec_url("https://10.0.0.9/services/collector/raw")["port"] == 443
    existing = {"d1": {"id": "d1", "kind": "splunk_hec", "token_set": True}}
    [d] = sf.validated_destinations([hec(id="d1", token=None)], existing)
    assert d["token"] is None and d["clear_token"] is False, "no token given: the stored one stays"
    [s] = sf.validated_destinations([syslog(id="d1")], existing)
    assert s["clear_token"] is True, "a destination turned into syslog forgets its token"


def test_public_view_never_carries_the_token():
    row = {"id": "d1", "name": "Splunk", "kind": "splunk_hec", "enabled": True, "streams": ["alerts"],
           "url": "https://splunk:8088", "token_enc": b"secret", "token_set": True, "ca_pem": None}
    view = sf.public_view(row)
    assert view["token_set"] is True and "token" not in view and "token_enc" not in view
    assert "secret" not in json.dumps(sf.audit_view(row))


# ── Records ─────────────────────────────────────────────────────────

def _proc(**kw):
    base = {"event_uid": UID, "event_time": "2026-12-12T10:00:00.123Z", "source": "security_4688",
            "action": "start", "pid": 4242, "parent_pid": 600, "image": r"C:\Windows\System32\cmd.exe",
            "parent_image": r"C:\Windows\explorer.exe", "command_line": "cmd.exe [OPTION] [ARG]",
            "command_line_mode": "shape", "user": r"CORP\alice", "user_sid": "S-1-5-21-1-2-3-1001",
            "sha256": "b" * 64, "hash_status": "ok", "signature": "signed"}
    base.update(kw)
    return base


def _all_keys(v):
    if isinstance(v, dict):
        for k, x in v.items():
            yield k
            yield from _all_keys(x)
    elif isinstance(v, list):
        for x in v:
            yield from _all_keys(x)


def test_process_records_never_carry_a_command_line():
    e = pe.normalize(_proc())
    assert e["command_line"], "the stored record has one: the forwarded one must not"
    rec = sf.process_record({"id": "s1", "name": "web-01"}, e)
    assert not any(re.search("command", k, re.I) for k in _all_keys(rec))
    assert "[OPTION]" not in json.dumps(rec)
    assert rec["image"].endswith("cmd.exe") and rec["parent_image"].endswith("explorer.exe")
    assert rec["user"] == r"CORP\alice" and rec["sha256"] == "b" * 64 and rec["signature"] == "signed"
    assert "command_line" not in sf.PROCESS_FIELDS and "command_line_mode" not in sf.PROCESS_FIELDS
    # The wire formats carry the record as built.
    assert b"[OPTION]" not in sf.syslog_message(rec, hostname="zp")
    assert "[OPTION]" not in json.dumps(sf.hec_event(rec, hostname="zp"))


def test_forbidden_keys_are_removed_at_any_depth():
    rec = sf._bounded({"a": 1, "CommandLine": "x", "nested": {"command_line": "y", "ScriptBlockText": "z",
                                                               "ok": [{"ParentCommandLine": "p", "v": 2}]}})
    assert rec == {"a": 1, "nested": {"ok": [{"v": 2}]}}


@pytest.mark.parametrize("log,eid,excluded", [
    ("Security", 4688, True), ("security", 4689, True), ("Microsoft-Windows-Sysmon/Operational", 1, True),
    ("Microsoft-Windows-PowerShell/Operational", 4103, True), ("Microsoft-Windows-PowerShell/Operational", 4104, True),
    ("Security", 4697, True), ("Security", 4698, True), ("SECURITY", 4702, True), ("System", 7045, True),
    ("system", 7045, True), ("microsoft-windows-sysmon/operational", 1, True), ("Windows PowerShell", 800, True),
    ("Security", 4624, False), ("Microsoft-Windows-Sysmon/Operational", 3, False), ("System", 4688, False),
    ("Security", 7045, False), ("System", 7036, False),
])
def test_message_text_exclusions(log, eid, excluded):
    assert sf.text_excluded(log, eid) is excluded
    m = {"event_uid": UID, "event_time": dt.datetime(2026, 12, 12, tzinfo=dt.timezone.utc), "log_name": log,
         "provider": "p", "event_id": eid, "level": "audit", "message": "Process started: secret-arg",
         "fields": json.dumps({"CommandLine": "evil.exe -enc AAAA", "TargetUserName": "alice"}), "extra_count": 0}
    rec = sf.event_match_record({"id": "s1", "name": "dc-01"}, {"id": "r1", "name": "Rule"}, m)
    assert "evil.exe" not in json.dumps(rec), "a command-line field is never forwarded"
    if excluded:
        assert rec["text_withheld"] is True and "message" not in rec and "fields" not in rec
        assert "secret-arg" not in json.dumps(rec)
    else:
        assert rec["message"] == "Process started: secret-arg" and "text_withheld" not in rec
        assert rec["fields"] == {"TargetUserName": "alice"}


@pytest.mark.parametrize("channel", ["System", "system"])
def test_a_service_install_match_is_forwarded_without_its_text(pg_db, channel):
    """7045 names the service's image path and arguments: only its metadata goes."""
    db = pg_db
    sid = _server(db, f"svc-{channel}")
    did = _destination(db, streams=["windows_event_matches", "alerts"])
    marker = "MARKER-7045-c0ffee"
    at = dt.datetime(2026, 12, 12, 10, 0, tzinfo=dt.timezone.utc)
    matches = [{"rid": "00000000-0000-0000-0000-0000000000bb", "uid": "7" * 64, "at": at, "log": channel,
                "provider": "Service Control Manager", "eid": 7045, "level": "information",
                "message": f"A service was installed. Service File Name: C:\\x\\{marker}.exe -k",
                "fields": json.dumps({"ImagePath": f"C:\\x\\{marker}.exe", "ServiceName": marker}), "extra": 2}]
    assert _run(db, lambda s: sf.enqueue_event_matches(s, sid, matches)) == 1
    raw = db.scalar("SELECT record::text FROM siem_outbox WHERE destination_id = $1", did)
    assert marker not in raw
    rec = json.loads(raw)
    assert rec["text_withheld"] is True and "message" not in rec and "fields" not in rec
    assert (rec["channel"], rec["event_id"], rec["provider"], rec["level"], rec["extra_count"]) == (
        channel, 7045, "Service Control Manager", "information", 2)
    assert rec["rule_id"] == "00000000-0000-0000-0000-0000000000bb" and rec["time"] == "2026-12-12T10:00:00.000Z"
    # A rule's page on the same event: the alerts record keeps no quoted text either.
    alert = sf.alert_record(_ctx(text_excluded=sf.text_excluded(channel, 7045),
                                 event_sentence=f"svc logged System event 7045: {marker}",
                                 subject=f"7045 {marker}", message=marker, body=marker))
    assert marker not in json.dumps(alert) and alert["text_withheld"] is True


def test_event_match_message_is_kept_for_other_events():
    m = {"event_uid": UID, "event_time": dt.datetime(2026, 12, 12, tzinfo=dt.timezone.utc), "log_name": "Security",
         "provider": "Microsoft-Windows-Eventlog", "event_id": 1102, "level": "audit",
         "message": "The audit log was cleared.", "fields": {"SubjectUserName": "bob"}, "extra_count": 3}
    rec = sf.event_match_record({"id": "s1", "name": "dc-01"}, {"id": "r1", "name": "Log cleared"}, m)
    assert rec["message"] == "The audit log was cleared." and rec["fields"] == {"SubjectUserName": "bob"}
    assert rec["extra_count"] == 3 and rec["channel"] == "Security" and rec["event_id"] == 1102


def test_file_change_records():
    e = fi.normalize({"event_uid": UID, "action": "modified", "kind": "file", "root": r"C:\inetpub\wwwroot",
                      "path": r"C:\inetpub\wwwroot\web.config", "sha256": "c" * 64, "old_sha256": "d" * 64,
                      "detected_at": "2026-12-12T10:00:05.5Z"})
    rec = sf.file_change_record({"id": "s1", "name": "web-01"}, e)
    assert rec["stream"] == "file_changes" and rec["id"] == UID and rec["time"] == "2026-12-12T10:00:05.500Z"
    assert (rec["sha256"], rec["old_sha256"], rec["transient"]) == ("c" * 64, "d" * 64, False)


@pytest.mark.parametrize("event,out", [
    ("trigger", ("trigger", "trigger", None)), ("trigger:repeat:3", ("trigger", "trigger:repeat:3", 3)),
    ("recovery", ("recovery", "end", None)), ("all_clear", ("recovery", "end", None)),
    ("closure", ("resolution", "end", None)), ("escalation:L2:r0", None), ("digest:abc", None),
    ("storm:abc", None), ("", None), ("trigger:other", None),
])
def test_alert_events(event, out):
    assert sf.alert_event(event) == out


def _ctx(**kw):
    base = {"alert_id": "7e0f8c6e-0000-4000-8000-000000000001", "delivery_event": "trigger",
            "subject": "[CRITICAL] CPU high", "message": "web-01 CPU 97%",
            "body": "web-01 CPU is 97%.\n\nMail body second paragraph",
            "html_body": "<p>html</p>", "severity": "critical", "priority": "P2", "status": "ALERT",
            "hostname": "web-01", "ip_address": "192.0.2.10", "rule_name": "CPU", "rule_id": "r1",
            "recipients": [{"kind": "email", "address": "ops@example.test"}],
            "triggered_at": "2026-12-12T10:00:00+00:00", "details": [("Value", "97%")]}
    base.update(kw)
    return base


def test_alert_records_use_webhook_fields_only():
    rec = sf.alert_record(_ctx())
    assert set(sf.ALERT_FIELDS) <= set(np.WEBHOOK_FIELDS)
    assert rec["event"] == "trigger" and rec["severity"] == "critical" and rec["hostname"] == "web-01"
    blob = json.dumps(rec)
    assert "ops@example.test" not in blob and "<p>html</p>" not in blob and "second paragraph" not in blob
    assert rec["title"] == "web-01 CPU is 97%." and "body" not in rec
    assert set(rec) - {"stream", "id", "time", "event", "repeat"} <= set(sf.ALERT_FIELDS)
    assert sf.alert_record(_ctx(delivery_event="escalation:L2:r0")) is None
    assert sf.alert_record(_ctx(alert_id=None)) is None
    assert sf.alert_record(_ctx(delivery_event="closure"))["event"] == "resolution"


def test_alert_records_withhold_quoted_event_text():
    ctx = _ctx(text_excluded=True, event_sentence="web-01 logged Security event 4688: cmd.exe /c whoami",
               subject="Security 4688: cmd.exe /c whoami", message="cmd.exe /c whoami")
    rec = sf.alert_record(ctx)
    assert "whoami" not in json.dumps(rec) and rec["text_withheld"] is True
    assert rec["rule_name"] == "CPU" and rec["hostname"] == "web-01"


def test_windows_event_rule_pages_mark_excluded_text():
    src = (sf.__file__.rsplit("/", 1)[0] + "/windows_event_alerts.py")
    assert '"text_excluded": siem_forwarding.text_excluded(log_name, event_id)' in open(src).read()


def test_records_are_bounded():
    rec = sf._bounded({"stream": "alerts", "message": "x" * 50_000, "details": [{"v": "y" * 5000}] * 40})
    assert len(json.dumps(rec).encode()) <= sf.MAX_RECORD_BYTES and rec["truncated"] is True


# ── Wire formats and senders (localhost only) ───────────────────────

_RFC5424 = re.compile(rb"^<(\d{1,3})>1 (\S+) (\S+) zenplus - (\S+) - (\{.*\})$")


def test_syslog_message_is_rfc5424_with_a_json_body():
    rec = {"stream": "alerts", "time": "2026-12-12T10:00:00.000Z", "event": "trigger", "severity": "critical",
           "title": "Grüße"}
    m = _RFC5424.match(sf.syslog_message(rec, facility=17, hostname="zen plus\x01appliance"))
    assert m, sf.syslog_message(rec)
    assert int(m.group(1)) == 17 * 8 + 2 and m.group(2) == b"2026-12-12T10:00:00.000Z"
    assert m.group(3) == b"zenplusappliance" and m.group(4) == b"alert"
    assert json.loads(m.group(5)) == rec
    rec["event"] = "recovery"
    assert sf.syslog_message(rec, hostname="h").startswith(b"<133>1 ")   # local0.notice
    assert sf.octet_frame(b"abc") == b"3 abc"


def _records(n=3):
    return [{"stream": "file_changes", "id": f"{i}", "time": "2026-12-12T10:00:00.000Z", "path": f"C:\\x\\{i}"}
            for i in range(n)]


def test_udp_sender_to_a_local_listener():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.settimeout(5)
        sf.send_syslog({"host": "127.0.0.1", "port": srv.getsockname()[1], "transport": "udp"}, _records())
        got = [srv.recv(65535) for _ in range(3)]
    assert [json.loads(_RFC5424.match(g).group(5))["id"] for g in got] == ["0", "1", "2"]


def _read_framed(data: bytes) -> list[bytes]:
    out = []
    while data:
        size, _, rest = data.partition(b" ")
        out.append(rest[:int(size)])
        data = rest[int(size):]
    return out


class _Collector(socketserver.BaseRequestHandler):
    def handle(self):
        chunks = []
        while True:
            b = self.request.recv(65536)
            if not b:
                break
            chunks.append(b)
        self.server.received.append(b"".join(chunks))


def _tcp_server(tls_ctx=None):
    class S(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

        def get_request(self):
            sock, addr = super().get_request()
            return (tls_ctx.wrap_socket(sock, server_side=True) if tls_ctx else sock), addr

    srv = S(("127.0.0.1", 0), _Collector)
    srv.received = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _wait(cond, timeout=5.0):
    import time
    end = time.monotonic() + timeout
    while time.monotonic() < end and not cond():
        time.sleep(0.02)
    return cond()


def test_tcp_sender_uses_octet_counting():
    srv = _tcp_server()
    try:
        sf.send_syslog({"host": "127.0.0.1", "port": srv.server_address[1], "transport": "tcp"}, _records())
        assert _wait(lambda: srv.received)
        msgs = _read_framed(srv.received[0])
        assert [json.loads(_RFC5424.match(m).group(5))["id"] for m in msgs] == ["0", "1", "2"]
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture(scope="module")
def localhost_cert(tmp_path_factory):
    """A throwaway self-signed certificate for localhost / 127.0.0.1."""
    import ipaddress
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"),
                                                        x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                           critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    d = tmp_path_factory.mktemp("siem-cert")
    pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    (d / "cert.pem").write_text(pem)
    (d / "key.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(d / "cert.pem", d / "key.pem")
    return {"pem": pem, "ctx": ctx}


def test_tls_sender_verifies_the_certificate(localhost_cert):
    srv = _tcp_server(localhost_cert["ctx"])
    dest = {"host": "127.0.0.1", "port": srv.server_address[1], "transport": "tls"}
    try:
        with pytest.raises(ssl.SSLCertVerificationError) as exc:
            sf.send_syslog(dest, _records(1))
        assert "127.0.0.1" not in sf.scrubbed_error(exc.value, dest)
        assert "certificate verification failed" in sf.scrubbed_error(exc.value, dest)
        sf.send_syslog({**dest, "ca_pem": localhost_cert["pem"]}, _records(2))
        assert _wait(lambda: any(srv.received))
        msgs = _read_framed(next(r for r in srv.received if r))
        assert len(msgs) == 2 and _RFC5424.match(msgs[0])
    finally:
        srv.shutdown()
        srv.server_close()


def _hec_server(cert, status=200):
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, dict(self.headers), body))
            out = json.dumps({"text": "Success" if status == 200 else "Invalid token", "code": 0}).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    srv.socket = cert["ctx"].wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


def test_hec_sender_posts_events_with_the_token_header(localhost_cert):
    srv, seen = _hec_server(localhost_cert)
    port = srv.server_address[1]
    dest = {"url": f"https://localhost:{port}", "hec_index": "zenplus", "ca_pem": localhost_cert["pem"]}
    try:
        sf.send_hec(dest, _records(2), TOKEN)
        path, headers, body = seen[0]
        assert path == "/services/collector/event" and headers["Authorization"] == f"Splunk {TOKEN}"
        events = [json.loads(line) for line in body.decode().splitlines()]
        assert [e["event"]["id"] for e in events] == ["0", "1"]
        assert events[0]["sourcetype"] == "zenplus:file_changes" and events[0]["index"] == "zenplus"
        with pytest.raises(ssl.SSLCertVerificationError):
            sf.send_hec({**dest, "ca_pem": None}, _records(1), TOKEN)
    finally:
        srv.shutdown()
        srv.server_close()


def test_hec_rejection_is_an_error_without_the_token(localhost_cert):
    srv, _seen = _hec_server(localhost_cert, status=403)
    dest = {"url": f"https://localhost:{srv.server_address[1]}", "ca_pem": localhost_cert["pem"]}
    try:
        with pytest.raises(sf.SendError) as exc:
            sf.send_hec(dest, _records(1), TOKEN)
        msg = sf.scrubbed_error(exc.value, dest, TOKEN)
        assert msg == "HTTP 403: Invalid token" and TOKEN not in msg
    finally:
        srv.shutdown()
        srv.server_close()


def test_errors_are_scrubbed():
    dest = {"host": "siem-core", "url": None}
    assert sf.scrubbed_error(ConnectionRefusedError("[Errno 111] refused to siem-core"), dest) == "connection refused"
    msg = sf.scrubbed_error(OSError(f"siem-core 10.1.2.3:6514 token={TOKEN} https://x.example.test/a"), dest, TOKEN)
    assert "siem-core" not in msg and "10.1.2.3" not in msg and TOKEN not in msg and "example.test" not in msg


def test_backoff_grows_and_is_capped():
    assert [sf.backoff_s(n) for n in (1, 2, 3, 4)] == [10, 20, 40, 80]
    assert sf.backoff_s(50) == sf.BACKOFF_MAX_S


# ── Disposable PostgreSQL ───────────────────────────────────────────

def _run(db, work):
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    async def go():
        engine = create_async_engine(db.url, poolclass=NullPool)
        try:
            async with AsyncSession(engine, expire_on_commit=False) as s:
                out = await work(s)
                await s.commit()
                return out
        finally:
            await engine.dispose()

    return asyncio.run(go())


ADMIN = dict(role="admin", username="siem-admin", persist_user=True)


def test_routes_are_admin_only_and_the_token_is_never_returned(pg_db, cipher):
    db = pg_db
    for who in (dict(role="viewer", username="siem-viewer"), dict(role="operator", username="siem-op"),
                dict(role="siem-mgr", permissions=["settings.manage", "alerts.manage"], username="siem-mgr")):
        with api_client(db, **who) as c:
            assert c.get("/api/v1/system/siem-forwarding").status_code == 403
            assert c.put("/api/v1/system/siem-forwarding", json={"destinations": []}).status_code == 403
            assert c.post("/api/v1/system/siem-forwarding/x/test").status_code == 403
    with api_client(db, **ADMIN) as c:
        body = c.get("/api/v1/system/siem-forwarding").json()
        assert body["destinations"] == [] and body["queue"] == {"queued": 0, "dropped": 0}
        r = c.put("/api/v1/system/siem-forwarding", json={"destinations": [hec(), syslog()]})
        assert r.status_code == 200, r.text
        assert TOKEN not in r.text
        [h, s] = r.json()["destinations"]
        assert h["token_set"] is True and "token" not in h and s["token_set"] is False
        assert TOKEN not in c.get("/api/v1/system/siem-forwarding").text
        # Saved again without the token: kept.
        r = c.put("/api/v1/system/siem-forwarding", json={"destinations": [
            {**hec(), "id": h["id"], "token": None, "name": "Splunk prod"}, {**syslog(), "id": s["id"]}]})
        assert r.status_code == 200 and r.json()["destinations"][0]["token_set"] is True
        bad = c.put("/api/v1/system/siem-forwarding", json={"destinations": [syslog(host="https://siem")]})
        assert bad.status_code == 422 and bad.json()["detail"]["field"] == "host"
        assert c.post("/api/v1/system/siem-forwarding/00000000-0000-0000-0000-000000000000/test").status_code == 404
    stored = db.scalar("SELECT token_enc FROM siem_destinations WHERE kind = 'splunk_hec'")
    assert stored and TOKEN.encode() not in bytes(stored)
    assert crypto.decrypt(stored) == TOKEN
    audits = db.query("SELECT action, actor_username, metadata::text FROM audit_logs "
                      "WHERE action LIKE 'siem_forwarding.%' ORDER BY created_at")
    assert [(a[0], a[1]) for a in audits] == [("siem_forwarding.update", "siem-admin")] * 2
    assert all(TOKEN not in a[2] for a in audits)
    assert json.loads(audits[0][2])["token_changed"] == ["Splunk"]


def test_a_change_whose_audit_entry_cannot_be_stored_is_refused(pg_db, cipher, monkeypatch):
    from app.api.v1 import siem_forwarding as api
    from app.services.audit_service import AuditUnavailable

    async def refuse(*a, **kw):
        raise AuditUnavailable("audit table unavailable")

    monkeypatch.setattr(api, "write_audit_log", refuse)
    with api_client(pg_db, **ADMIN) as c:
        r = c.put("/api/v1/system/siem-forwarding", json={"destinations": [syslog()]})
        assert r.status_code == 503 and "audit log" in r.text
    assert pg_db.scalar("SELECT COUNT(*) FROM siem_destinations") == 0


def test_test_send_reaches_a_local_listener_and_scrubs_errors(pg_db, cipher):
    srv = _tcp_server()
    port = srv.server_address[1]
    try:
        with api_client(pg_db, **ADMIN) as c:
            r = c.put("/api/v1/system/siem-forwarding", json={"destinations": [
                syslog(host="127.0.0.1", port=port, transport="tcp", enabled=False, streams=[])]})
            did = r.json()["destinations"][0]["id"]
            ok = c.post(f"/api/v1/system/siem-forwarding/{did}/test").json()
            assert ok == {"ok": True, "error": None}
            assert _wait(lambda: srv.received)
            msg = _read_framed(srv.received[0])[0]
            assert json.loads(_RFC5424.match(msg).group(5))["stream"] == "test"
            srv.shutdown()
            srv.server_close()
            with socket.socket() as probe:          # a local port nobody listens on
                probe.bind(("127.0.0.1", 0))
                closed = probe.getsockname()[1]
            c.put("/api/v1/system/siem-forwarding", json={"destinations": [
                syslog(id=did, host="127.0.0.1", port=closed, transport="tcp", enabled=False, streams=[])]})
            bad = c.post(f"/api/v1/system/siem-forwarding/{did}/test").json()
            assert bad["ok"] is False and "127.0.0.1" not in bad["error"] and str(closed) not in bad["error"]
    finally:
        srv.server_close()
    actions = [a[0] for a in pg_db.query("SELECT action FROM audit_logs WHERE action LIKE 'siem_forwarding.%'")]
    assert actions.count("siem_forwarding.test") == 2


def _destination(db, *, streams, enabled=True, name="d"):
    did = str(db.scalar("INSERT INTO siem_destinations (name, kind, enabled, streams, host, port, transport) "
                        "VALUES ($1, 'syslog', $2, $3::text[], '127.0.0.1', 514, 'udp') RETURNING id",
                        name, enabled, streams))
    sf.invalidate_cache()
    return did


def _server(db, name="web-01"):
    return str(db.scalar("INSERT INTO servers (display_name, hostname, collection_mode) VALUES ($1, $1, 'agent') "
                         "RETURNING id", name))


def test_ingest_hooks_queue_only_chosen_streams_without_command_lines(pg_db):
    db = pg_db
    sid = _server(db)
    files = _destination(db, streams=["file_changes"], name="files")
    procs = _destination(db, streams=["process_executions", "windows_event_matches"], name="procs")
    _destination(db, streams=["file_changes", "process_executions"], enabled=False, name="off")
    by_kind = {
        "file_event": [{"event_uid": "f" * 64, "action": "created", "path": r"C:\inetpub\a.aspx",
                        "detected_at": "2026-12-12T10:00:00Z"}, {"event_uid": "bad"}],
        "process_exec": [_proc(), _proc(
            event_uid="e" * 64, image=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            command_line="powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden "
                         "-EncodedCommand [REDACTED]", command_line_mode="masked")],
    }
    assert _run(db, lambda s: sf.enqueue_results(s, sid, by_kind)) == 3
    rows = db.query("SELECT destination_id::text, stream, record::text FROM siem_outbox ORDER BY id")
    assert [(r[0], r[1]) for r in rows] == [(files, "file_changes"), (procs, "process_executions"),
                                            (procs, "process_executions")]
    assert all("[OPTION]" not in r[2] and "EncodedCommand" not in r[2] and "command" not in r[2].lower()
               for r in rows)
    assert json.loads(rows[1][2])["hostname"] == "web-01"

    matches = [{"rid": "00000000-0000-0000-0000-0000000000aa", "uid": UID, "at": dt.datetime.now(dt.timezone.utc),
                "log": "Security", "provider": "Microsoft-Windows-Security-Auditing", "eid": 4688, "level": "audit",
                "message": "New Process: cmd.exe /c whoami", "fields": json.dumps({"CommandLine": "whoami"}),
                "extra": 0}]
    assert _run(db, lambda s: sf.enqueue_event_matches(s, sid, matches)) == 1
    rec = json.loads(db.scalar("SELECT record::text FROM siem_outbox WHERE stream = 'windows_event_matches'"))
    assert rec["text_withheld"] is True and "whoami" not in json.dumps(rec)


def test_nothing_is_queued_while_forwarding_is_off(pg_db):
    db = pg_db
    sid = _server(db)
    assert _run(db, lambda s: sf.enqueue_results(s, sid, {"process_exec": [_proc()]})) == 0
    assert _run(db, lambda s: sf.enqueue_alert(s, _ctx())) == 0
    assert db.scalar("SELECT COUNT(*) FROM siem_outbox") == 0


def test_alerts_are_queued_once_per_incident_event_through_the_dispatcher(pg_db):
    from app.services import host_alert_service as has

    db = pg_db
    did = _destination(db, streams=["alerts"])

    async def dispatch(s, **kw):
        return await has.dispatch_to_channels(s, [], _ctx(**kw))

    for event in ("trigger", "trigger", "escalation:L2:r0", "trigger:repeat:2", "recovery", "closure"):
        _run(db, lambda s, e=event: dispatch(s, delivery_event=e))
    rows = [json.loads(r[0]) for r in db.query("SELECT record::text FROM siem_outbox WHERE destination_id = $1 "
                                               "ORDER BY id", did)]
    assert [(r["event"], r.get("repeat")) for r in rows] == [("trigger", None), ("trigger", 2), ("recovery", None)]
    assert all("ops@example.test" not in json.dumps(r) for r in rows)


def test_outbox_is_bounded_and_counts_drops(pg_db, monkeypatch):
    db = pg_db
    did = _destination(db, streams=["file_changes"])
    db.execute("INSERT INTO siem_outbox (destination_id, stream, record) "
               "SELECT $1::uuid, 'file_changes', jsonb_build_object('id', g::text) FROM generate_series(1, 25) g", did)
    db.execute("UPDATE siem_outbox SET created_at = now() - interval '25 hours' "
               "WHERE (record->>'id')::int <= 2")
    monkeypatch.setattr(sf, "MAX_QUEUE", 20)
    dropped = _run(db, lambda s: sf.prune(s))
    assert dropped == {did: 5}
    left = [int(r[0]) for r in db.query("SELECT record->>'id' FROM siem_outbox ORDER BY id")]
    assert left == list(range(6, 26)), "the oldest rows go first"
    assert db.scalar("SELECT dropped_count FROM siem_destinations WHERE id = $1", did) == 5


def test_sender_pass_sends_in_order_records_success_and_backs_off(pg_db, monkeypatch):
    db = pg_db
    did = _destination(db, streams=["file_changes"])
    db.execute("INSERT INTO siem_outbox (destination_id, stream, record) "
               "SELECT $1::uuid, 'file_changes', jsonb_build_object('id', g::text) FROM generate_series(1, 7) g", did)
    monkeypatch.setattr(sf, "BATCH", 3)
    sent = []

    async def ok(dest, records, token):
        sent.append([r["id"] for r in records])

    out = _run(db, lambda s: sf.forward_pass(s, sender=ok))
    assert sent == [["1", "2", "3"], ["4", "5", "6"], ["7"]] and out["sent"] == {did: 7}
    assert db.scalar("SELECT COUNT(*) FROM siem_outbox") == 0
    row = db.query("SELECT sent_count, failures, last_success_at IS NOT NULL FROM siem_destinations")[0]
    assert row == (7, 0, True)

    db.execute("INSERT INTO siem_outbox (destination_id, stream, record) VALUES ($1::uuid, 'file_changes', '{}')", did)

    async def down(dest, records, token):
        raise ConnectionRefusedError("[Errno 111] Connection refused by 127.0.0.1:514")

    out = _run(db, lambda s: sf.forward_pass(s, sender=down))
    assert out["failed"] == {did: "connection refused"}
    err, failures, waiting = db.query("SELECT last_error, failures, next_attempt_at > now() FROM siem_destinations")[0]
    assert (err, failures, waiting) == ("connection refused", 1, True)
    assert db.scalar("SELECT COUNT(*) FROM siem_outbox") == 1, "a failed batch stays queued"
    calls = []

    async def spy(dest, records, token):
        calls.append(records)

    _run(db, lambda s: sf.forward_pass(s, sender=spy))
    assert calls == [], "backing off: not tried again before next_attempt_at"


def test_disabling_a_destination_drops_its_queue(pg_db, cipher):
    db = pg_db
    with api_client(db, **ADMIN) as c:
        d = c.put("/api/v1/system/siem-forwarding",
                  json={"destinations": [syslog(streams=["alerts", "file_changes"])]}).json()["destinations"][0]
        db.execute("INSERT INTO siem_outbox (destination_id, stream, record) VALUES "
                   "($1::uuid, 'alerts', '{}'), ($1::uuid, 'file_changes', '{}')", d["id"])
        c.put("/api/v1/system/siem-forwarding", json={"destinations": [syslog(id=d["id"], streams=["alerts"])]})
        assert [r[0] for r in db.query("SELECT stream FROM siem_outbox")] == ["alerts"]
        status = c.get("/api/v1/system/siem-forwarding").json()
        assert status["destinations"][0]["status"]["queued"] == 1 and status["queue"]["queued"] == 1
        c.put("/api/v1/system/siem-forwarding", json={"destinations": [syslog(id=d["id"], enabled=False)]})
        assert db.scalar("SELECT COUNT(*) FROM siem_outbox") == 0


def test_migration_and_wiring():
    root = __import__("pathlib").Path(__file__).resolve().parents[2]
    sql = (root / "scripts" / "migrate-235-siem-forwarding.sql").read_text()
    assert "enabled          BOOLEAN NOT NULL DEFAULT FALSE" in sql
    main = (root / "server" / "app" / "main.py").read_text()
    assert "siem_sender_loop()" in main and '"siem_sender"' in main
    has = (root / "server" / "app" / "services" / "host_alert_service.py").read_text()
    assert "await siem_forwarding.enqueue_alert(db, ctx)" in has


def test_syslog_tls_finishes_the_frame_with_close_notify(localhost_cert):
    # Requiring a clean TLS EOF makes the former send-and-close race deterministic.
    outcome = []

    def receive():
        try:
            raw, _ = listener.accept()
            raw.settimeout(3)
            with localhost_cert["ctx"].wrap_socket(raw, server_side=True, suppress_ragged_eofs=False) as peer:
                chunks = []
                while data := peer.recv(16384):
                    chunks.append(data)
                peer.unwrap().close()
                outcome.append(len(_read_framed(b"".join(chunks))))
        except OSError as exc:
            outcome.append(type(exc).__name__)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(4)
        thread = threading.Thread(target=receive, daemon=True)
        thread.start()
        dest = {"host": "127.0.0.1", "port": listener.getsockname()[1],
                "transport": "tls", "ca_pem": localhost_cert["pem"]}
        sf.send_syslog(dest, _records(2), timeout=3)
        thread.join(5)
    assert outcome == [2]
