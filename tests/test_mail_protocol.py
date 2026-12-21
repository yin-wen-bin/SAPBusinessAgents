"""Real TLS and protocol transcripts against disposable local servers only."""
import datetime
import email.policy
import imaplib
import socket
import socketserver
import ssl
import threading
from contextlib import contextmanager
from email.parser import BytesParser

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from sap_business_agents_platform import mail_transport as wire
from sap_business_agents_platform.integrations import IntegrationError

LETTER = dict(to=["a@example.test"], cc=["b@example.test"], bcc=["c@example.test"],
              subject="采购确认", body="订单 4500000001")
RAW = wire.mime_message({"address": "mock@example.test"}, LETTER)


@pytest.fixture
def tls(tmp_path, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mail.example.test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now-datetime.timedelta(days=1))
            .not_valid_after(now+datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("mail.example.test")]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True).sign(key, hashes.SHA256()))
    crt, pem = tmp_path / "test.crt", tmp_path / "test.pem"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
    monkeypatch.setenv("SAPBA_MAIL_CA_FILE", str(crt))
    monkeypatch.setattr(wire, "network_target", lambda server: "127.0.0.1")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(crt, pem)
    return ctx


@contextmanager
def server(ctx, protocol, starttls=False, reject=False):
    logs = []

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            sock = self.request
            sock.settimeout(6)
            try:
                if not starttls:
                    sock = ctx.wrap_socket(sock, server_side=True)
                with sock:
                    stream = sock.makefile("rb")

                    def write(line):
                        sock.sendall(line+b"\r\n")

                    smtp = protocol == "smtp"
                    write(b"220 SMTP" if smtp else b"* OK IMAP")
                    while line := stream.readline():
                        logs.append(line)
                        parts = line.split()
                        if smtp:
                            command = parts[0].upper()
                            if command == b"EHLO":
                                write(b"250-test\r\n250-STARTTLS\r\n250 AUTH PLAIN")
                            elif command == b"STARTTLS":
                                write(b"220 Ready")
                                stream.close()
                                sock = ctx.wrap_socket(sock, server_side=True)
                                stream = sock.makefile("rb")
                            elif command == b"AUTH":
                                write(b"535 Bad auth" if reject else b"235 Authenticated")
                            elif command == b"DATA":
                                write(b"354 Data")
                                while (chunk := stream.readline()) and chunk != b".\r\n":
                                    logs.append(chunk)
                                write(b"250 OK")
                            elif command == b"QUIT":
                                write(b"221 Bye")
                                break
                            elif command == b"RCPT" and b"b@example" in line:
                                write(b"550 Rejected")
                            else:
                                write(b"250 OK")
                        else:
                            tag, command = parts[:2]
                            if command == b"CAPABILITY":
                                write(b"* CAPABILITY IMAP4rev1")
                            elif command == b"EXAMINE":
                                write(b"* 1 EXISTS")
                                write(b"* OK [UIDVALIDITY 123] Valid")
                            elif command == b"UID" and parts[2] == b"SEARCH":
                                write(b"+ Continue")
                                logs.append(stream.readline())
                                write(b"* SEARCH 42")
                            elif command == b"UID":
                                write(b"* 1 FETCH (BODY[] {" + str(len(RAW)).encode()+b"}")
                                write(RAW+b")")
                            elif command == b"LOGOUT":
                                write(b"* BYE Logout")
                                break
                            elif reject and command == b"LOGIN":
                                write(tag+b" NO bad credentials")
                                continue
                            write(tag+b" OK Done")
                    stream.close()
                sock.close()
            except (ssl.SSLError, ConnectionError):
                pass

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as local:
        thread = threading.Thread(target=local.serve_forever, kwargs={"poll_interval":0.05}, daemon=True)
        thread.start()
        try:
            yield local.server_address[1], logs
        finally:
            local.shutdown()
            thread.join(2)


def config(incoming, outgoing, starttls=False):
    account, secret = wire.configuration(dict(provider="imap", address="me@example.test",
        imap_host="mail.example.test", smtp_host="mail.example.test", imap_port=incoming, smtp_port=outgoing,
        smtp_security="starttls" if starttls else "tls", password="in-password", smtp_password="out-password",
        imap_username="in-user", smtp_username="out-user"))
    return {**account, "id":"a"}, secret


@pytest.mark.parametrize("starttls", [False, True], ids=["IMAP-001-002-007-011-012-013-014-016","IMAP-003"])
def test_encrypted_protocols(tls, starttls):
    with server(tls, "imap") as (imap, incoming), server(tls, "smtp", starttls) as (smtp, outgoing):
        account, secret = config(imap, smtp, starttls)
        assert wire.protocol_call(account, secret, "test", {})["smtp"] == "ok"
        assert any(b"in-user" in x and b"in-password" in x for x in incoming)
        import base64
        assert b"\x00out-user\x00out-password" == base64.b64decode(next(x.split()[-1] for x in outgoing if b"PLAIN" in x))
        assert any(b"STARTTLS" in x.upper() for x in outgoing) is starttls
        assert all(b"DATA" not in x.upper() for x in outgoing)
        hit = wire.protocol_call(account, secret, "search", {"query":"采购"})["messages"][0]
        assert hit["subject"] == LETTER["subject"] and "采购".encode()+b"\r\n" in incoming
        read = wire.protocol_call(account, secret, "read", {"message_id":hit["message_id"]})
        assert read["body"].strip() == LETTER["body"]
        for key in (wire.message_key(account,"INBOX:456:42"), wire.message_key({"id":"b"},"INBOX:123:42")):
            with pytest.raises(IntegrationError) as exc:
                wire.protocol_call(account, secret, "read", {"message_id":key})
            assert exc.value.code == "mail_message_mismatch"
        assert any(b"EXAMINE INBOX" in x for x in incoming)
        assert any(b"BODY.PEEK[]" in x for x in incoming)
        assert not any(b" STORE " in x or b" SELECT " in x for x in incoming)
        result = wire.protocol_call(account, secret, "send", LETTER)
        assert result == {"delivery":"partial", "refused_count":1}
        assert any(b"c@example.test" in x for x in outgoing) and not any(x.startswith(b"Bcc:") for x in outgoing)


@pytest.mark.parametrize("case",["IMAP-004","IMAP-005","CN-005"])
def test_reject_bad_server(tls, monkeypatch, case):
    with server(tls, "imap", reject=True) as (imap, incoming):
        config_, secret = config(imap, 465)
        if case == "IMAP-004":
            monkeypatch.delenv("SAPBA_MAIL_CA_FILE")
        if case == "IMAP-005":
            config_["imap"]["host"] = "wrong.example.test"
        with pytest.raises(IntegrationError) as exc:
            wire.protocol_call(config_, secret, "test", {})
        assert exc.value.code == ("mail_authentication_failed" if case == "CN-005" else "mail_certificate_error")
        if case != "CN-005":
            assert not incoming


@pytest.mark.parametrize("provider", ["qq","163","126","yeah"], ids=["CN-001","CN-002","CN-003","CN-004"])
def test_presets(provider):
    domain = wire.TEMPLATES[provider]
    data = dict(provider=provider,address="a@"+domain,password="test",imap_host="ignored.test",smtp_security="plain")
    account, _ = wire.configuration(data)
    for proto, port in (("imap",993), ("smtp",465)):
        assert account[proto] == {"username":data["address"],"host":proto+"."+domain,"port":port,"security":"tls"}
    with pytest.raises(IntegrationError):
        wire.configuration({**data, "address":"test@example.test"})


@pytest.mark.parametrize("key,value", [("smtp_port",587),("imap_port",0),("smtp_security","none"),("imap_security","plain"),
                                       ("imap_port",65536),("imap_host","x@example.test")])
def test_no_downgrade_or_invalid_server(key,value):
    with pytest.raises(IntegrationError):
        wire.configuration(dict(provider="imap",address="me@example.test",password="test",imap_host="in.test",
                                smtp_host="out.test",**{}) | {key:value})


@pytest.mark.parametrize("case", ["IMAP-006","IMAP-007","IMAP-008","IMAP-009"])
def test_restricted_network_targets(case,monkeypatch):
    config = {"host":"mail.example.test","port":993}
    allowed = "mail.example.test:993=10.0.0.2"
    monkeypatch.setenv("SAPBA_MAIL_INTERNAL_TARGETS",allowed if case!="IMAP-006" else "")
    ips = {"IMAP-008":["8.8.8.8","10.0.0.3"],"IMAP-009":["127.0.0.1"]}.get(case,["10.0.0.2"])
    monkeypatch.setattr(socket,"getaddrinfo",lambda *a,**k: [(0,0,0,0,(ip,993)) for ip in ips])
    if case == "IMAP-007":
        assert wire.network_target(config) == ips[0]
    else:
        with pytest.raises(IntegrationError) as exc:
            wire.network_target(config)
        assert exc.value.code=="mail_host_denied"


def test_cn_mime_and_safe_html():
    message=BytesParser(policy=email.policy.default).parsebytes(RAW)
    assert "采购确认" == message["subject"]
    assert message.get_content().strip()=="订单 4500000001"
    assert "Bcc" not in message
    assert wire.plain("<html><script>BAD</script><p>订单</p></html>")=="订单"
