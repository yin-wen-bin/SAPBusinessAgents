"""Bounded, provider-specific transports. Only the integration gateway invokes mail operations."""
from __future__ import annotations

import base64
import email.policy
import hashlib
import imaplib
import ipaddress
import json
import os
import re
import smtplib
import socket
import ssl
import time
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses
from html.parser import HTMLParser
from urllib.parse import quote, urlencode

import httpx

from .integrations import IntegrationError

TEMPLATES = {"qq": "qq.com", "163": "163.com", "126": "126.com", "yeah": "yeah.net"}
PROVIDERS = ("gmail", "outlook", *TEMPLATES, "imap")
CLOUD = {
    "gmail": ("https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token",
              "https://gmail.googleapis.com/gmail/v1/users/me", "https://www.googleapis.com/auth/gmail.readonly",
              "https://www.googleapis.com/auth/gmail.send"),
    "outlook": ("https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
                "https://login.microsoftonline.com/common/oauth2/v2.0/token",
                "https://graph.microsoft.com/v1.0/me", "Mail.Read", "Mail.Send"),
}
MAX_MESSAGE = 5 * 1024 * 1024


def fail(code="mail_configuration_invalid"):
    raise IntegrationError("Mail service request could not be completed.", code=code)


def text(value, limit=256):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or re.search(r"[\x00-\x1f\x7f]", value):
        fail()
    return value.strip()


def address(value):
    value = text(value, 254).lower()
    if not re.fullmatch(r"[^@,;:\s<>\"]+@[\w.-]+\.[\w-]+", value):
        fail()
    return value


def configuration(data):
    provider = data.get("provider")
    if provider not in (*TEMPLATES, "imap"):
        fail()
    addr = address(data.get("address"))
    config = {"provider": provider, "address": addr}
    domain = TEMPLATES.get(provider)
    if domain and addr.split("@")[1] != domain:
        fail("mail_address_mismatch")
    for protocol, port in (("imap", 993), ("smtp", 465)):
        key = protocol + "_"
        if domain:
            host = protocol + "." + domain
            mode = "tls"
            username = addr
        else:
            host = text(data.get(key + "host")).lower()
            if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]", host) or ".." in host:
                fail()
            port = data.get(key + "port", port)
            mode = data.get(key + "security", "tls")
            if type(port) is not int or not 1 <= port <= 65535 or mode not in ("tls", "starttls"):
                fail()
            if protocol == "smtp" and port == 587 and mode != "starttls":
                fail()
            username = text(data.get(key + "username") or addr)
        config[protocol] = {"host": host, "port": port, "security": mode, "username": username}
    password = text(data.get("password"), 2048)
    return config, {"imap": password, "smtp": text(data.get("smtp_password") or password, 2048)}


def network_target(server):
    host, port = server["host"], server["port"]
    # Exact host, port and address, set by the local operator, never by an API request.
    allowed = os.environ.get("SAPBA_MAIL_INTERNAL_TARGETS", "").lower().split(",")
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not answers:
        fail("mail_server_unavailable")
    for entry in answers:
        ip = ipaddress.ip_address(entry[4][0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast or ip.is_reserved:
            fail("mail_host_denied")
        if not ip.is_global and f"{host}:{port}={ip}" not in allowed:
            fail("mail_host_denied")
    return answers[0][4][0]


def tls_context():
    context = ssl.create_default_context()
    ca = os.environ.get("SAPBA_MAIL_CA_FILE")
    if ca:
        context.load_verify_locations(cafile=ca)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def connect(server, protocol, password):
    host, port = server["host"], server["port"]
    target, context = network_target(server), tls_context()
    implicit = server["security"] == "tls"
    # Pin the validated address, but verify TLS against the configured DNS name.
    def dial(timeout):
        sock = socket.create_connection((target, port), timeout=timeout)
        return context.wrap_socket(sock, server_hostname=host) if implicit else sock

    class Inbox(imaplib.IMAP4):
        def _create_socket(self, timeout):
            return dial(timeout)

    class Outbox(smtplib.SMTP):
        def _get_socket(self, host, port, timeout):
            return dial(timeout)

    client = Inbox(host, port, timeout=5) if protocol == "imap" else Outbox(host, port, timeout=5)
    try:
        if not implicit:
            if protocol == "imap":
                client.starttls(context)
            else:
                client.starttls(context=context)
        if protocol == "imap" and "ID" in client.capabilities and host in {"imap.163.com", "imap.126.com", "imap.yeah.net"}:
            client.xatom("ID", '("name" "SAPBusinessAgents" "version" "1")')
        client.login(server["username"], password)
        return client
    except BaseException:
        close(client, protocol)
        raise


def close(client, protocol):
    try:
        if protocol == "imap":
            client.logout()
        else:
            client.close()
    except Exception:
        pass


def mime_message(account, args, *, bcc=False):
    msg = EmailMessage(policy=email.policy.SMTP)
    msg["From"] = account["address"]
    for field in ("to", "cc", "bcc"):
        if args.get(field) and (field != "bcc" or bcc):
            msg[field.title()] = ", ".join(args[field])
    msg["Subject"] = text(args["subject"], 998)
    if args.get("reply_to_message_id"):
        msg["In-Reply-To"] = text(args["reply_to_message_id"], 998)
    msg.set_content(args["body"])
    return msg.as_bytes()


def parse_message(raw):
    if len(raw) > MAX_MESSAGE:
        fail("mail_message_too_large")
    message = BytesParser(policy=email.policy.default).parsebytes(raw)
    body = message.get_body(preferencelist=("plain", "html"))
    content = ""
    if body and not body.get_filename():
        content = body.get_content()
        if body.get_content_subtype() == "html":
            content = plain(content)
    return {"subject": str(message.get("Subject", "")), "sender": str(message.get("From", "")),
            "recipients": [addr for _, addr in getaddresses(message.get_all("To", []))],
            "received_at": str(message.get("Date", "")), "body": content}


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.chunks = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.chunks.append(data.strip())


def plain(value):
    parser = _Text()
    parser.feed(value)
    return " ".join(filter(None, parser.chunks))


def encode(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def message_key(account, uid):
    return encode(json.dumps([account["id"], uid], separators=(",", ":")).encode())


def message_uid(account, key):
    try:
        owner, uid = json.loads(base64.urlsafe_b64decode(key + "=" * (-len(key) % 4)))
        if owner == account["id"] and isinstance(uid, str) and uid:
            return text(uid, 2048)
    except (ValueError, TypeError, KeyError):
        pass
    fail("mail_message_mismatch")


def inbox_command(client, account, op, args):
    if client.select("INBOX", readonly=True)[0] != "OK":
        fail("mail_inbox_unavailable")
    validity = (client.response("UIDVALIDITY")[1] or [None])[0]
    if not validity or not validity.isdigit():
        fail("mail_message_mismatch")
    prefix = "INBOX:" + validity.decode() + ":"

    def fetch(uid, full):
        selector = "(BODY.PEEK[]<0.5242881>)" if full else "(BODY.PEEK[HEADER.FIELDS (DATE FROM TO SUBJECT)])"
        status, rows = client.uid("fetch", uid, selector)
        raw = next((row[1] for row in rows if isinstance(row, tuple)), None)
        if status != "OK" or not raw:
            fail("mail_message_unavailable")
        return {**parse_message(raw), "message_id": message_key(account, prefix + uid)}

    if op == "read":
        uid = message_uid(account, args["message_id"])
        if not uid.startswith(prefix) or not uid[len(prefix):].isdigit():
            fail("mail_message_mismatch")
        return fetch(uid[len(prefix):], True)
    # Use a literal rather than interpolating search syntax or non-ASCII business text.
    client.literal = text(args["query"], 512).encode("utf-8")
    status, rows = client.uid("search", "CHARSET", "UTF-8", "TEXT")
    if status != "OK":
        fail("mail_search_failed")
    ids = (rows[0] or b"").split()
    return {"messages": [fetch(uid.decode(), False) for uid in reversed(ids[-args.get("limit", 20):])]}


def protocol_call(account, secret, op, args):
    targets = ("imap", "smtp") if op == "test" else ("smtp",) if op == "send" else ("imap",)
    if op == "test" and args.get("protocol") in targets:
        targets = (args["protocol"],)
    for protocol in targets:
        try:
            client = connect(account[protocol], protocol, secret[protocol])
        except (smtplib.SMTPAuthenticationError, imaplib.IMAP4.error):
            fail("mail_authentication_failed")
        except ssl.SSLError:
            fail("mail_certificate_error")
        except (OSError, smtplib.SMTPException):
            fail("mail_server_unavailable")
        try:
            if op == "test":
                continue
            if op == "send":
                recipients = args["to"] + args["cc"] + args["bcc"]
                try:
                    refused = client.sendmail(account["address"], recipients, mime_message(account, args))
                except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError):
                    return {"delivery": "failed"}
                return {"delivery": "partial" if refused else "accepted", "refused_count": len(refused)}
            return inbox_command(client, account, op, args)
        finally:
            close(client, protocol)
    return {"status": "ready", **dict.fromkeys(targets, "ok")}


def authorization_url(provider, client, redirect, state, verifier, send):
    auth, _, _, read_scope, send_scope = CLOUD[provider]
    scopes = ["openid", "email", read_scope]
    if send:
        scopes.append(send_scope)
    params = dict(response_type="code", client_id=client["client_id"], redirect_uri=redirect,
                  state=state, code_challenge=encode(hashlib.sha256(verifier.encode()).digest()),
                  code_challenge_method="S256")
    if provider == "gmail":
        params.update(access_type="offline", prompt="consent")
    else:
        scopes.extend(["offline_access", "User.Read"])
        params.update(prompt="select_account")
    return auth + "?" + urlencode({**params, "scope": " ".join(scopes)})


async def http(method, url, **kwargs):
    async with httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False) as client:
        return await client.request(method, url, **kwargs)


async def token(provider, client, *, refresh=None, **exchange):
    data = {"client_id": client["client_id"]}
    if provider == "gmail" and client.get("client_secret"):
        data["client_secret"] = client["client_secret"]
    if refresh:
        data.update(grant_type="refresh_token", refresh_token=refresh)
    else:
        data.update(grant_type="authorization_code", **exchange)
    response = await http("POST", CLOUD[provider][1], data=data)
    if not response.is_success:
        if response.status_code == 429:
            fail("mail_rate_limited")
        if provider == "outlook" and any(k in response.text for k in ("AADSTS65001", "AADSTS53003", "AADSTS90094")):
            fail("mail_organization_denied")
        fail("mail_reauthorization_required" if response.status_code < 500 else "mail_server_unavailable")
    body = response.json()
    if not body.get("access_token") or not (body.get("refresh_token") or refresh):
        fail("mail_reauthorization_required")
    return {"access_token": body["access_token"], "refresh_token": body.get("refresh_token") or refresh,
            "expires": time.time() + int(body.get("expires_in", 3600)), "scope": body.get("scope", "")}


def grants(provider, credential):
    scopes = {word.lower() for word in credential["scope"].split()}
    required = CLOUD[provider][3].lower()
    if required not in scopes:
        fail("mail_scope_missing")
    return ["search", "read"] + (["send"] if CLOUD[provider][4].lower() in scopes else [])


async def api(account, credential, path, *, payload=None, params=None, headers=None):
    url = CLOUD[account["provider"]][2] + path
    response = await http("POST" if payload else "GET", url, params=params, json=payload,
                          headers={"Authorization": "Bearer " + credential["access_token"], **(headers or {})})
    if response.status_code == 401:
        fail("mail_reauthorization_required")
    if response.status_code == 403:
        fail("mail_scope_missing")
    if not response.is_success:
        if payload and (response.status_code >= 500 or response.status_code == 408):
            raise OSError("Provider outcome unknown")
        fail("mail_rate_limited" if response.status_code == 429 else "mail_provider_rejected")
    if payload:
        return {"delivery": "accepted"}
    return response.json()


async def identity(provider, credential):
    if provider == "gmail":
        response = await http("GET", "https://openidconnect.googleapis.com/v1/userinfo",
                              headers={"Authorization": "Bearer " + credential["access_token"]})
        if response.status_code != 200:
            if response.status_code == 429:
                fail("mail_rate_limited")
            fail("mail_reauthorization_required" if response.status_code in (401, 403) else "mail_provider_rejected")
        data = response.json()
        if not data.get("email_verified"):
            fail("mail_identity_mismatch")
        return text(data.get("sub")), address(data.get("email"))
    data = await api({"provider": provider}, credential, "", params={"$select": "id,mail,userPrincipalName"})
    return text(data.get("id")), address(data.get("mail") or data.get("userPrincipalName"))


async def cloud_call(account, credential, op, args):
    gmail = account["provider"] == "gmail"
    if op == "test" or op == "send":
        owner, addr = await identity(account["provider"], credential)
        if (owner, addr) != (account["owner"], account["address"]):
            fail("mail_identity_mismatch")
        if op == "test":
            return {"status": "ready"}
        if gmail:
            return await api(account, credential, "/messages/send",
                             payload={"raw": encode(mime_message(account, args, bcc=True))})
        message = {"subject": text(args["subject"], 998), "body": {"contentType": "Text", "content": args["body"]}}
        for key in ("to", "cc", "bcc"):
            message[key + "Recipients"] = [{"emailAddress": {"address": addr}} for addr in args[key]]
        return await api(account, credential, "/sendMail", payload={"message": message})
    if op == "read":
        uid = message_uid(account, args["message_id"])
        if not re.fullmatch(r"[a-zA-Z0-9_+=/-]+", uid):
            fail("mail_message_mismatch")
        path = "/messages/" + quote(uid, safe="")
        if gmail:
            item = await api(account, credential, path, params={"format": "raw"})
            if item.get("sizeEstimate", 0) > MAX_MESSAGE:
                fail("mail_message_too_large")
            raw = item["raw"]
            return {**parse_message(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))),
                    "message_id": args["message_id"], "thread_id": item.get("threadId")}
        item = await api(account, credential, path, headers={"Prefer": 'outlook.body-content-type="text"'})
        item["message_id"] = args["message_id"]
        return item
    q, limit = text(args["query"], 512), args.get("limit", 20)
    if gmail:
        batch = await api(account, credential, "/messages", params={"q": q, "maxResults": limit})
        messages = []
        for entry in batch.get("messages", []):
            item = await api(account, credential, "/messages/" + quote(entry["id"], safe=""),
                             params={"format": "metadata", "metadataHeaders": ["From", "To", "Subject", "Date"]})
            headers = {v["name"].lower(): v["value"] for v in item["payload"]["headers"]}
            messages.append({**headers, "received_at": headers.get("date"), "thread_id": entry.get("threadId"),
                             "message_id": message_key(account, entry["id"])})
        return {"messages": messages}
    batch = await api(account, credential, "/messages", params={"$search": json.dumps(q, ensure_ascii=False),
                      "$top": limit, "$select": "id,conversationId,subject,from,toRecipients,receivedDateTime"})
    return {"messages": [{**item, "message_id": message_key(account, item["id"])} for item in batch["value"]]}
