"""User-bound, workflow-only platform mail. No SDK discovery, logging of secrets or direct send API."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
import secrets
import sqlite3
import time
from urllib.parse import urlsplit, parse_qs

from . import mail_transport as wire
from .integrations import (
    IntegrationError, _stable_id, _tool_schema_hash, _json, _ready,
)
from .mail_transport import fail, text
from .security import LocalSecretProtector

VERSION = "1.0.0"
OPS = ("search", "read", "send")
MIGRATION = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS mail_schema_versions(version INTEGER PRIMARY KEY, applied TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mail_delivery_attempts (
    idempotency_key TEXT PRIMARY KEY, action_id TEXT UNIQUE, run_id TEXT,
    draft_digest TEXT, actor TEXT, approved_at TEXT, status TEXT
);
CREATE TABLE IF NOT EXISTS mail_accounts(
    connection_id TEXT PRIMARY KEY REFERENCES integration_connections(connection_id),
    provider TEXT NOT NULL, owner TEXT NOT NULL, address TEXT NOT NULL,
    config TEXT NOT NULL, UNIQUE(provider,owner));
CREATE TABLE IF NOT EXISTS mail_credentials(
    connection_id TEXT PRIMARY KEY REFERENCES mail_accounts(connection_id) ON DELETE CASCADE,
    encrypted BLOB NOT NULL, scopes TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS mail_account_permissions(
    connection_id TEXT PRIMARY KEY REFERENCES mail_accounts(connection_id) ON DELETE CASCADE,
    permissions TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mail_oauth_clients(provider TEXT PRIMARY KEY, encrypted BLOB NOT NULL);
SELECT idempotency_key,action_id,run_id,draft_digest,actor,approved_at,status FROM mail_delivery_attempts LIMIT 0;
SELECT connection_id,provider,owner,address,config FROM mail_accounts LIMIT 0;
SELECT connection_id,encrypted,scopes,expires FROM mail_credentials LIMIT 0;
SELECT connection_id,permissions FROM mail_account_permissions LIMIT 0;
SELECT provider,encrypted FROM mail_oauth_clients LIMIT 0;
INSERT OR IGNORE INTO mail_schema_versions VALUES(1, CURRENT_TIMESTAMP);
COMMIT;
"""


def seal(key, value):
    return LocalSecretProtector.protect(_json(value).encode(), purpose="platform-mail:" + key)


def open_secret(key, value):
    try:
        return json.loads(LocalSecretProtector.unprotect(value, purpose="platform-mail:" + key))
    except Exception:
        fail("mail_credentials_unavailable")


def contract(op):
    string = {"type": "string", "minLength": 1}
    recipients = {"type": "array", "items": string}
    if op == "search":
        props = {"query": {**string, "maxLength": 512}, "limit": {"type": "integer", "minimum": 1, "maximum": 50}}
        required = ["query"]
    elif op == "read":
        props, required = {"message_id": string}, ["message_id"]
    elif op == "send":
        props = dict(to=recipients, cc=recipients, bcc=recipients, subject=string, body=string, reply_to_message_id=string)
        required = ["to", "subject", "body"]
    else:
        fail()
    return {"native_tool": op + "_mail", "input_schema": {"type": "object", "properties": props,
            "required": required, "additionalProperties": False}, "output_schema": {"type": "object"}}


def binding(conn, op, enabled):
    cid, spec = conn["connection_id"], contract(op)
    return {**spec, "binding_id": _stable_id("binding", cid, "mail.v1", op), "connection_id": cid,
            "capability": "mail.v1", "operation": op, "native_server": cid, "enabled": enabled,
            "schema_hash": _tool_schema_hash(spec), "read_only": op != "send", "side_effect": op == "send",
            "approval_policy": "always" if op == "send" else "none",
            "snapshot": {"contract": spec, "adapter_version": VERSION, "provider_id": conn["provider_id"],
                         "backend_id": conn["backend_id"], "argument_mapping": {}}}


class PlatformMailService:
    backend_id = "platform-mail"

    def __init__(self, state):
        self.state = state
        self.enabled = os.getenv("SAPBA_PLATFORM_MAIL_ENABLED", "1").lower() not in {"0", "off", "false"}
        self.pending = {}
        self.sessions = {}
        self.locks = {}
        self.revision = None
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="platform-mail")
        try:
            with state._lock, state._connect() as db:
                db.executescript(MIGRATION)
        except Exception:
            self.pool.shutdown(wait=False, cancel_futures=True)
            raise

    def check(self):
        if not self.enabled:
            fail("mail_disabled")

    @contextmanager
    def transaction(self):
        self.check()
        with self.state._lock, self.state._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.check()
            if self.revision is not None:
                from .mail_control import require_current
                require_current(db, self.revision)
            yield db

    def client(self, provider, data=None, *, private=False):
        if provider not in wire.CLOUD:
            fail()
        key = "oauth:" + provider
        if data is not None:
            config = {"client_id": text(data.get("client_id"), 512)}
            if provider == "gmail":
                config["client_secret"] = text(data.get("client_secret"), 1024)
            with self.transaction() as db:
                db.execute("INSERT OR REPLACE INTO mail_oauth_clients VALUES(?,?)", (provider, seal(key, config)))
            self.state.audit("mail_application_configured", provider, {})
        with self.state._connect() as db:
            row = db.execute("SELECT encrypted FROM mail_oauth_clients WHERE provider=?", (provider,)).fetchone()
        if private:
            if not row:
                fail("mail_application_required")
            return open_secret(key, row[0])
        if row:
            open_secret(key, row[0])
        return {"provider": provider, "configured": bool(row), "redirect_uri": "http://127.0.0.1:{port}/"}

    def providers(self):
        if not self.enabled:
            return {"enabled": False, "items": []}
        with self.state._connect() as db:
            clients = dict(db.execute("SELECT provider, encrypted FROM mail_oauth_clients"))
        items = []
        for p in wire.PROVIDERS:
            info = {"provider": p, "configured": p not in wire.CLOUD}
            if p in wire.CLOUD:
                info["redirect_uri"] = "http://127.0.0.1:{port}/"
                if p in clients:
                    try:
                        open_secret("oauth:" + p, clients[p])
                        info["configured"] = True
                    except IntegrationError:
                        pass
            items.append(info)
        return {"enabled": True, "items": items}

    def prune(self):
        now = time.monotonic()
        for cache in (self.sessions, self.pending):
            for key, val in list(cache.items()):
                if val["until"] <= now:
                    self.expire(cache, key)

    def expire(self, cache, key):
        item = cache.pop(key, {})
        if item.get("server"):
            item["server"].close()

    def stage(self, config, credential, cid=None):
        self.check()
        self.prune()
        if len(self.pending) >= 32:
            fail("mail_capacity")
        p = config["provider"]
        config.setdefault("owner", config["address"])
        if cid:
            old = self.account(cid)
            if any(old[k] != config[k] for k in ("provider", "owner", "address")):
                fail("mail_identity_mismatch")
            for proto in ("imap", "smtp"):
                if proto in config and old[proto]["username"] != config[proto]["username"]:
                    fail("mail_identity_mismatch")
        allowed = wire.grants(p, credential) if p in wire.CLOUD else list(OPS)
        key = secrets.token_urlsafe(32)
        self.pending[key] = {"config": config, "credential": seal(key, credential), "cid": cid,
                             "allowed": allowed, "until": time.monotonic() + 300}
        asyncio.get_running_loop().call_later(300, self.expire, self.pending, key)
        return {"ticket": key, "provider": p, "address": config["address"], "available_operations": allowed}

    async def start(self, data):
        self.check()
        self.prune()
        if len(self.sessions) >= 12:
            fail("mail_capacity")
        p = data.get("provider")
        client = self.client(p, private=True)
        cid = data.get("connection_id")
        if cid and self.account(cid)["provider"] != p:
            fail()
        key, nonce, verifier = (secrets.token_urlsafe(40) for _ in range(3))
        record = {"status": "waiting", "until": time.monotonic() + 300}
        send = data.get("send") is True

        async def callback(reader, writer):
            ok = False
            try:
                line = (await asyncio.wait_for(reader.readline(), 3)).decode("ascii").strip().split()
                if len(line) != 3 or line[0] != "GET":
                    return
                uri = urlsplit(line[1])
                params = parse_qs(uri.query, max_num_fields=32)
                if (uri.path != "/" or params.get("state") != [nonce] or record["status"] != "waiting"
                        or self.sessions.get(key) is not record or record["until"] <= time.monotonic()):
                    return
                record["status"] = "checking"
                record["server"].close()
                try:
                    self.check()
                    if "error" in params:
                        desc = str(params.get("error_description"))
                        fail("mail_organization_denied" if any(word in desc for word in ("AADSTS","admin","policy"))
                             else "mail_authorization_denied")
                    cred = await wire.token(p, client, code=text(params["code"][0], 8192),
                                            redirect_uri=redirect, code_verifier=verifier)
                    self.check()
                    cred["client_id"] = client["client_id"]
                    owner, address = await wire.identity(p, cred)
                    if send and "send" not in wire.grants(p, cred):
                        fail("mail_scope_missing")
                    if record["until"] <= time.monotonic() or self.sessions.get(key) is not record:
                        fail("mail_session_expired")
                    record.update(self.stage(dict(provider=p, address=address, owner=owner), cred, cid))
                    record["status"] = "ready"
                    ok = True
                except Exception as exc:
                    record.update(status="failed", code=getattr(exc, "code", "mail_authorization_failed"))
                self.state.audit("mail_oauth_" + record["status"], cid or p, {"provider": p})
            except (TimeoutError, ValueError, UnicodeError):
                pass
            finally:
                result = b"200 OK" if ok else b"400 Bad Request"
                writer.write(b"HTTP/1.1 " + result + b"\r\nContent-Type: text/plain; charset=utf-8\r\n"
                             b"Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nConnection: close\r\n\r\n"
                             b"Return to SAP Business Agents to check the result. You can close this window.")
                writer.close()

        server = await asyncio.start_server(callback, "127.0.0.1", 0, limit=16384)
        if not self.enabled:
            server.close()
            fail("mail_disabled")
        redirect = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
        record["server"] = server
        self.sessions[key] = record
        asyncio.get_running_loop().call_later(300, self.expire, self.sessions, key)
        return {"session_id": key, "url": wire.authorization_url(p, client, redirect, nonce, verifier, send)}

    def progress(self, key):
        self.check()
        self.prune()
        item = self.sessions.get(key)
        if not item:
            fail("mail_session_expired")
        return {k: v for k, v in item.items() if k not in {"server", "until"}}

    async def protocol(self, config, credential, op, args, context=None):
        def invoke():
            self.check()
            if config.get("id") and op != "test":
                self.verify(config["id"], op, context)
            return wire.protocol_call(config, credential, op, args)
        future = asyncio.get_running_loop().run_in_executor(self.pool, invoke)
        try:
            return await asyncio.wait_for(future, timeout=9 if op == "test" else 30)
        except TimeoutError:
            if op == "send":
                raise OSError("Delivery status unknown") from None
            fail("mail_timeout")
        except IntegrationError:
            raise
        except Exception:
            if op == "send":
                raise OSError("Delivery status unknown") from None
            fail("mail_server_unavailable")

    async def validate(self, data):
        self.check()
        config, credential = wire.configuration(data)
        result = await self.protocol(config, credential, "test", {"protocol": data.get("protocol")})
        self.check()
        if data.get("protocol") in ("imap", "smtp"):
            return result
        return {**result, **self.stage(config, credential, data.get("connection_id"))}

    def account(self, cid):
        self.check()
        with self.state._connect() as db:
            row = db.execute("SELECT config FROM mail_accounts WHERE connection_id=?", (cid,)).fetchone()
        if not row:
            fail("mail_account_missing")
        return {**json.loads(row[0]), "id": cid}

    def write_secret(self, db, cid, cred):
        db.execute("INSERT OR REPLACE INTO mail_credentials VALUES(?,?,?,?)",
                   (cid, seal(cid, cred), cred.get("scope"), cred.get("expires")))

    def write_permissions(self, db, conn, permissions):
        if not isinstance(permissions, list) or any(op not in conn["metadata"]["available_operations"] for op in permissions):
            fail("mail_scope_missing")
        cid = conn["connection_id"]
        db.execute("INSERT OR REPLACE INTO mail_account_permissions VALUES(?,?)", (cid, _json(sorted(set(permissions)))))
        for op in OPS:
            self.state.save_binding(binding(conn, op, op in permissions), db=db)

    def save(self, data):
        self.check()
        self.prune()
        key = data.get("ticket")
        ticket = self.pending.get(key)
        if not ticket:
            fail("mail_session_expired")
        config, existing = ticket["config"], ticket["cid"]
        cid = existing or "mail_" + secrets.token_hex(16)
        p, addr = config["provider"], config["address"]
        try:
            with self.transaction() as db:
                old = {}
                if existing:
                    self.account(cid)
                    old = self.state.get_connection(cid)
                conn = dict(connection_id=cid, catalog_id="platform:" + cid, backend_id=self.backend_id,
                            provider_id=p, native_id=cid, display_name=text(data.get("display_name") or old.get("display_name") or addr),
                            source_kind="platform_mail", enabled=old.get("enabled", True), status="ready",
                            auth_status="authorized", health_status="healthy", metadata={
                                "address": addr, "adapter_version": VERSION, "available_operations": ticket["allowed"],
                                "configuration": {k: v for k, v in config.items() if k != "owner"}})
                self.state.upsert_connection(conn, db=db)
                db.execute("""INSERT INTO mail_accounts VALUES(?,?,?,?,?) ON CONFLICT(connection_id)
                              DO UPDATE SET config=excluded.config""", (cid, p, config["owner"], addr, _json(config)))
                self.write_secret(db, cid, open_secret(key, ticket["credential"]))
                self.write_permissions(db, conn, data.get("permissions", []))
        except sqlite3.IntegrityError:
            fail("mail_account_exists")
        self.pending.pop(key, None)
        self.state.audit("mail_account_saved", cid, {"provider": p, "permissions": data.get("permissions", [])})
        return self.get(cid)

    def get(self, cid):
        self.account(cid)
        return self.public(self.state.get_connection(cid), self.state.list_bindings(cid))

    def permissions(self, cid, permissions):
        with self.transaction() as db:
            self.account(cid)
            conn = self.state.get_connection(cid)
            if not _ready(conn):
                fail("connection_required")
            self.write_permissions(db, conn, permissions)
        self.state.audit("mail_permissions_saved", cid, {"permissions": permissions})
        return self.get(cid)

    def change(self, cid, **fields):
        with self.transaction() as db:
            self.account(cid)
            conn = self.state.get_connection(cid)
            self.state.upsert_connection({**conn, **fields}, db=db)
        self.state.audit("mail_account_updated", cid, {"fields": list(fields)})
        return self.get(cid)

    def enable(self, cid, enabled):
        if type(enabled) is not bool:
            fail()
        return self.change(cid, enabled=enabled)

    def disconnect(self, cid):
        with self.transaction() as db:
            self.account(cid)
            conn = self.state.get_connection(cid)
            self.write_permissions(db, conn, [])
            db.execute("DELETE FROM mail_accounts WHERE connection_id=?", (cid,))
            self.state.upsert_connection({**conn, "enabled": False, "status": "disconnected",
                                         "auth_status": "revoked", "metadata": {}}, db=db)
        self.state.audit("mail_disconnected", cid, {})
        return {"status": "disconnected"}

    def compatible(self, conn, item):
        if item["operation"] not in OPS:
            return False
        expected = binding(conn, item["operation"], item["enabled"])
        return all(item.get(k) == v for k, v in expected.items())

    def public(self, conn, bindings):
        info = conn["metadata"]
        return {**{k: v for k, v in conn.items() if k != "metadata"}, **info,
                "origin": "platform", "runtime_provider_id": None, "callable": self.enabled,
                "ready": self.enabled and _ready(conn),
                "bindings": [{"operation": b["operation"], "enabled": b["enabled"],
                              "requires_review": not self.compatible(conn, b)} for b in bindings]}

    def catalog(self, c):
        return {"catalog_id": c["catalog_id"], "source_kind": c["source_kind"],
                "integration_backend_id": self.backend_id, "runtime_provider_id": None,
                "native_id": c["native_id"], "name": c["display_name"], "connection": c,
                "capabilities": [{"capability": "mail.v1", "operations": list(OPS)}],
                "connection_status": c["status"], "auth_status": c["auth_status"],
                "compatibility": {"supported": True}}

    async def get_tool_contract(self, server, name):
        self.account(server)
        return contract(name.removesuffix("_mail"))

    async def credentials(self, account):
        cid, p = account["id"], account["provider"]
        with self.state._connect() as db:
            row = db.execute("SELECT encrypted FROM mail_credentials WHERE connection_id=?", (cid,)).fetchone()
        if not row:
            fail("mail_credentials_unavailable")
        credential = open_secret(cid, row[0])
        if p in wire.CLOUD and credential["expires"] <= time.time() + 60:
            client = self.client(p, private=True)
            if client["client_id"] != credential.get("client_id"):
                fail("mail_reauthorization_required")
            latest = await wire.token(p, client, refresh=credential["refresh_token"])
            latest["client_id"] = client["client_id"]
            latest["scope"] = latest.get("scope") or credential["scope"]
            wire.grants(p, latest)
            with self.transaction() as db:
                if not db.execute("SELECT 1 FROM mail_credentials WHERE connection_id=? AND encrypted=?",
                                  (cid, row[0])).fetchone():
                    fail("mail_reauthorization_required")
                self.write_secret(db, cid, latest)
            return latest
        return credential

    def verify(self, cid, op, context):
        conn = self.state.get_connection(cid)
        if not _ready(conn):
            fail("connection_required")
        with self.state._connect() as db:
            row = db.execute("SELECT permissions FROM mail_account_permissions WHERE connection_id=?", (cid,)).fetchone()
        if not row or op not in json.loads(row[0]):
            fail("permission_required")
        if not (context or {}).get("workflow_run_id"):
            fail("mail_workflow_required")
        if op == "send":
            action = self.state.get_action(context["action_id"])
            if (action["status"] != "sending" or action["connection_id"] != cid
                    or action["run_id"] != context["workflow_run_id"]
                    or action["draft_digest"] != context["draft_digest"]):
                fail("integration_approval_required")

    async def execute(self, cid, op, args, context=None):
        async with self.locks.setdefault(cid, asyncio.Lock()):
            self.check()
            if not self.state.get_connection(cid)["enabled"]:
                fail("connection_required")
            account = self.account(cid)
            if op != "test":
                self.verify(cid, op, context)
            try:
                credential = await self.credentials(account)
                self.check()
                if op != "test":
                    self.verify(cid, op, context)
                if account["provider"] in wire.CLOUD:
                    if op != "test" and op not in wire.grants(account["provider"], credential):
                        fail("mail_scope_missing")
                    result = await wire.cloud_call(account, credential, op, args)
                else:
                    result = await self.protocol(account, credential, op, args, context)
            except Exception as exc:
                code = exc.code if isinstance(exc, IntegrationError) else "mail_server_unavailable"
                auth = code in {"mail_authentication_failed", "mail_reauthorization_required",
                                "mail_scope_missing", "mail_identity_mismatch"}
                if auth or op == "test":
                    self.change(cid, status="error", health_status="failed",
                                auth_status="expired" if auth else "authorized")
                self.state.audit("mail_" + op + "_error", cid, {"code": code})
                if op == "send" and not isinstance(exc, IntegrationError):
                    raise OSError("Delivery outcome unknown") from None
                fail(code)
            self.state.audit("mail_" + op, cid, {"run_id": (context or {}).get("workflow_run_id"),
                                                "delivery": result.get("delivery")})
            if op == "test":
                return self.change(cid, status="ready", auth_status="authorized", health_status="healthy")
            return result

    async def invoke_exact(self, connection, item, arguments, context):
        return await self.execute(connection["connection_id"], item["operation"], arguments, context)

    async def close(self):
        self.retire()

    def retire(self):
        self.enabled = False
        for key in list(self.sessions):
            self.expire(self.sessions, key)
        self.pending.clear()
        self.pool.shutdown(wait=False, cancel_futures=True)
