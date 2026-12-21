"""Persistent, fail-closed workflow mail switch. No SDK or transport imports at startup."""
import json
import os
import sqlite3
import uuid

from .integrations import IntegrationError, _digest, _timestamp


def denied(code):
    return IntegrationError("Workflow mail is unavailable. Review the extension status.", code=code)


def current(db):
    row = db.execute("SELECT enabled, revision FROM mail_extension_state WHERE id=1").fetchone()
    if not row or row[0] not in (0, 1) or not isinstance(row[1], int) or row[1] < 0:
        raise denied("mail_state_unavailable")
    return bool(row[0]), row[1]


def require_current(db, revision=None):
    try:
        active, version = current(db)
    except sqlite3.Error:
        raise denied("mail_state_unavailable") from None
    if not active:
        raise denied("mail_disabled")
    if revision is not None and version != revision:
        raise denied("mail_state_changed")
    return version


class MailController:
    backend_id = "platform-mail"

    def __init__(self, state):
        self.state = state
        self._service = None
        self.version = None
        self.fault = None
        self.route_error = False
        self.maintenance = os.getenv("SAPBA_PLATFORM_MAIL_ENABLED", "1").lower() in {"0", "off", "false"}
        self._initialized = False

    def _read(self):
        with self.state._lock, self.state._connect() as db:
            if not self._initialized:
                # Create and seed together only on the first migration. An empty existing
                # table is corruption and must never silently re-enable the extension.
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='mail_extension_state'").fetchone():
                    db.execute("""CREATE TABLE mail_extension_state (
                        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
                        revision INTEGER NOT NULL CHECK(revision>=0))""")
                    db.execute("INSERT INTO mail_extension_state VALUES (1,1,0)")
                db.commit()
                self._initialized = True
            active, revision = current(db)
            if active and self._service:
                try:
                    db.execute("SELECT action_id,status,idempotency_key FROM mail_delivery_attempts LIMIT 0")
                except sqlite3.Error:
                    self._retire()
                    self.fault = "mail_delivery_log_unavailable"
            return active, revision

    def _retire(self):
        old, self._service = self._service, None
        self.fault = None
        if old is not None:
            old.retire()

    def status(self, *, initialize=False):
        with self.state._lock:
            try:
                active, version = self._read()
            except (sqlite3.Error, OSError, IntegrationError):
                self._retire()
                return dict(enabled=None, revision=None, available=False, error="mail_state_unavailable",
                            maintenance=self.maintenance)
            if version != self.version:
                self._retire()
                self.version = version
            if active and initialize and not self._service and not self.fault and not self.route_error:
                try:
                    from .mail_tools import MAIL_CAPABILITY
                    from .mail_service import PlatformMailService
                    if MAIL_CAPABILITY != "mail.v1":
                        raise ValueError("Unsupported mail contract")
                    self._service = PlatformMailService(self.state)
                    self._service.revision = version
                except Exception:
                    self.fault = "mail_initialization_failed"
            error = "mail_routes_unavailable" if self.route_error else self.fault
            return dict(enabled=active, revision=version, available=active and not error,
                        error=error if active else "mail_disabled", maintenance=self.maintenance)

    def require(self, revision=None):
        status = self.status(initialize=True)
        if not status["available"]:
            raise denied(status["error"])
        if revision is not None and status["revision"] != revision:
            raise denied("mail_state_changed")
        return status["revision"]

    @property
    def enabled(self):
        return self._service is not None and self._service.enabled

    def __getattr__(self, key):
        if key.startswith("_"):
            raise AttributeError(key)
        with self.state._lock:
            self.require()
            return getattr(self._service, key)

    def summary(self, conn, bindings):
        if self._service and self.enabled:
            return self._service.public(conn, bindings)
        return {**{k: v for k, v in conn.items() if k != "metadata"},
                **{k: conn["metadata"].get(k) for k in ("provider", "address", "permissions", "grants")},
                "origin": "platform", "runtime_provider_id": None, "callable": False, "ready": False,
                "bindings": [{"operation": b["operation"], "enabled": b["enabled"]} for b in bindings]}

    def impact(self, workflows, store, cid=None):
        affected = []
        def include(kind, key, definition):
            if not definition:
                return
            for item in [*definition.get("integrationInputs", []), *definition.get("outputActions", [])]:
                if item.get("capability") == "mail.v1" and (not cid or item.get("connectionId") == cid):
                    affected.append(dict(kind=kind, id=key, digest=_digest(definition)))
                    break

        for workflow in workflows.list(capability="mail.v1"):
            include("published", workflow["id"], workflow)
        for draft in store.list_workflow_drafts():
            if draft.status != "published":
                include("draft", draft.draft_id, draft.workflow)
        for run in store.list_recoverable_runs():
            if run.mode == "workflow":
                include("running", run.run_id, store.get_workflow_snapshot(run.run_id))
        with self.state._connect() as db:
            for row in db.execute("""SELECT status, action_id, draft_digest, run_id FROM integration_actions
                    WHERE status IN ('pending_approval','sending','send_outcome_unknown')
                    AND (? IS NULL OR connection_id=?)""", (cid, cid)):
                affected.append(dict(kind=row[0], id=row[1], digest=row[2], run_id=row[3]))
        affected.sort(key=lambda i: (i["kind"], i["id"]))
        return {"items": affected, "digest": _digest(affected)}

    def switch(self, enabled, expected_revision, *, confirm=None):
        if type(enabled) is not bool or type(expected_revision) is not int:
            raise denied("mail_configuration_invalid")
        with self.state._lock:
            before = self.status()
            if before["revision"] is None:
                raise denied("mail_state_unavailable")
            try:
                with self.state._connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    active, revision = current(db)
                    if revision != expected_revision:
                        raise denied("mail_state_changed")
                    if not enabled and confirm is not None:
                        confirm()
                    if active == enabled and (not active or not before["error"]):
                        return before
                    db.execute("UPDATE mail_extension_state SET enabled=?, revision=revision+1 WHERE id=1",
                               (enabled,))
                    db.execute("INSERT INTO integration_audit_events VALUES (?,?,?,?,?)",
                               ("integration_event_" + uuid.uuid4().hex, "mail_extension_changed", "mail.v1",
                                json.dumps(dict(enabled=enabled, revision=revision + 1)), _timestamp()))
            except (sqlite3.Error, OSError):
                raise denied("mail_state_write_failed") from None
            self._retire()
            return self.status(initialize=enabled)

    async def close(self):
        with self.state._lock:
            self._retire()
