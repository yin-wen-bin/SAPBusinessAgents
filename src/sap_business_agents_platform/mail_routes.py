"""Local administration of mail accounts. Execution is owned by the workflow engine."""
from copy import deepcopy

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from .engine import _stable_json_digest
from .integrations import IntegrationError
from .workflow_composer import _binding_snapshot
from .workflow_factory import WorkflowDraftError
from .workflows import WorkflowError, workflow_digest


def fail(code="mail_configuration_invalid"):
    raise IntegrationError("Mail service request could not be completed.", code=code)


def fixed(binding):
    snapshot = _binding_snapshot(binding)
    return {**{k: snapshot[k] for k in ("connectionId", "integrationBackendId", "nativeServer", "nativeTool",
                                        "schemaHash", "approvalPolicy")},
            "bindingId": binding["binding_id"], "bindingSnapshot": snapshot}


def verify_run(store, run_id, coordinator, action=None, *, approve=False):
    run = store.get_run(run_id)
    if run.mode != "workflow" or not run.workflow_id:
        raise HTTPException(403, {"code": "mail_workflow_required"})
    workflow = store.get_workflow_snapshot(run_id)
    if (not run.result or run.result.workflow_revision != workflow_digest(workflow)
            or run.workflow_id != workflow["id"]):
        raise HTTPException(409, {"code": "mail_workflow_revision_changed"})
    if not action:
        return
    for item in workflow.get("outputActions", []):
        if (_stable_json_digest({"run_id": run_id, "action_id": item["id"]}) == action["idempotency_key"]
                and action["run_id"] == run_id and item.get("capability") == "mail.v1"
                and item.get("connectionId") == action["connection_id"]
                and item.get("bindingId") == action["binding_id"]
                and action["action_type"] == "mail." + item["operation"]):
            if approve and item["operation"] == "send":
                coordinator._verify_workflow_binding(item)
            return
    raise HTTPException(409, {"code": "mail_workflow_action_mismatch"})


async def body(request: Request):
    try:
        if "application/json" not in request.headers.get("content-type", ""):
            fail()
        data = await request.json()
        if not isinstance(data, dict):
            fail()
        return data
    except (ValueError, TypeError):
        fail()


def register(app, gateway, check_request, store, coordinator, workflows, drafts, management, http_error):
    mail = gateway.mail

    async def guard(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        if request.method != "GET" or "/mail/oauth/" in request.url.path:
            check_request(request, request.headers.get("X-SAPBA-CSRF", ""))
        try:
            if not (request.method == "GET" and request.url.path.endswith(("/references", "/audit", "/bindings", "/providers"))):
                gateway.require_mail()
            yield
        except IntegrationError as exc:
            raise http_error(exc) from None
        except (WorkflowError, WorkflowDraftError) as exc:
            raise HTTPException(409, {"code": exc.code}) from None
        except (ValueError, KeyError, TypeError, AttributeError):
            raise HTTPException(422, {"code": "mail_configuration_invalid"}) from None

    router = APIRouter(dependencies=[Depends(guard)])
    base = "/api/plugins/mail"
    accounts = base + "/accounts"

    @router.get(base + "/providers")
    def providers():
        return mail.providers()

    @router.get("/api/settings/mail/oauth-clients/{provider}")
    def client(provider: str):
        return mail.client(provider)

    @router.put("/api/settings/mail/oauth-clients/{provider}")
    async def configure(provider: str, request: Request):
        return mail.client(provider, await body(request))

    @router.post(base + "/oauth/start")
    async def start(request: Request):
        return await mail.start(await body(request))

    @router.get(base + "/oauth/{key}")
    async def status(key: str):
        return mail.progress(key)

    @router.post(accounts + "/validate")
    async def validate(request: Request):
        return await mail.validate(await body(request))

    @router.post(accounts)
    async def save(request: Request):
        return mail.save(await body(request))

    @router.put(accounts + "/{cid}/permissions")
    async def permissions(cid: str, request: Request):
        return mail.permissions(cid, (await body(request)).get("permissions"))

    @router.put(accounts + "/{cid}")
    async def update(cid: str, request: Request):
        data = await body(request)
        if "enabled" in data:
            if data["enabled"] is False:
                impact = mail.impact(workflows, store, cid)
                if (impact["items"] or "impact_digest" in data) and data.get("impact_digest") != impact["digest"]:
                    fail("mail_confirm_impact")
            return mail.enable(cid, data["enabled"])
        from .mail_transport import text
        return mail.change(cid, display_name=text(data.get("display_name")))

    @router.post(accounts + "/{cid}/test")
    async def test(cid: str):
        import asyncio
        try:
            return await asyncio.wait_for(mail.execute(cid, "test", {}), 10)
        except TimeoutError:
            fail("mail_timeout")

    def refs(cid):
        return [{"id": w["id"], "version": w["version"], "hash": workflow_digest(w)}
                for w in workflows.list(capability="mail.v1") if any(i.get("connectionId") == cid for i in
                    [*w.get("integrationInputs", []), *w.get("outputActions", [])])]

    @router.get(accounts + "/{cid}/references")
    def references(cid: str):
        return {"items": refs(cid)}

    @router.get(accounts + "/{cid}/audit")
    def audit(cid: str):
        with gateway.state._connect() as db:
            rows = db.execute("""SELECT created_at,event_type FROM integration_audit_events
                WHERE subject_id=? OR subject_id IN (SELECT action_id FROM integration_actions WHERE connection_id=?)
                ORDER BY created_at DESC LIMIT 100""", (cid, cid)).fetchall()
        return {"items": [dict(row) for row in rows]}

    @router.delete(accounts + "/{cid}")
    async def disconnect(cid: str, request: Request):
        data = await body(request)
        if data.get("confirm") != cid or data.get("references") != refs(cid):
            fail("mail_confirm_impact")
        return mail.disconnect(cid)

    async def options():
        result = await gateway.workflow_catalog()
        names = {c["connection_id"]: c for c in gateway.mail_connections()}
        return [{"operation": b["operation"], "name": names[b["connection_id"]]["display_name"],
                 "address": names[b["connection_id"]].get("address"), **fixed(b)}
                for b in result["bindings"] if b["capability"] == "mail.v1" and b["enabled"]
                and b["connection_id"] in names]

    @router.get(base + "/bindings")
    async def bindings():
        return {"items": await options(), "service": mail.status()}

    @router.post(accounts + "/{cid}/migration")
    async def migrate(cid: str, request: Request):
        data = await body(request)
        target = mail.get(data["target"])
        ref = data["reference"]
        if gateway.state.get_connection(cid)["backend_id"] == mail.backend_id or ref not in refs(cid):
            fail("mail_confirm_impact")
        by_op = {o["operation"]: o for o in await options() if o["connectionId"] == target["connection_id"]}
        workflow = deepcopy(workflows.get(ref["id"]))
        for item in [*workflow.get("integrationInputs", []), *workflow.get("outputActions", [])]:
            if item.get("connectionId") != cid:
                continue
            option = by_op.get(item["operation"])
            if not option:
                fail("permission_required")
            item.update({k: v for k, v in option.items() if k not in {"name", "address", "operation"}})
            if "arguments" in item:
                if item["operation"] == "read" and "message_id" not in item["arguments"]:
                    fail("mail_mapping_review_required")
                if item["operation"] == "search" and "query" not in item["arguments"]:
                    fail("mail_mapping_review_required")
        draft = management.create_version_draft(ref["id"], bump="patch", expected_version=ref["version"],
                                                expected_workflow_hash=ref["hash"])["draft"]
        result = drafts.update(draft["draft_id"], draft["revision"], {**draft["workflow"],
                             **{k: workflow[k] for k in ("integrationInputs", "outputActions") if k in workflow}})
        gateway.state.audit("mail_migration_draft", cid, {"draft": result.draft_id})
        return {"draft_id": result.draft_id}

    @router.put("/api/runs/{run_id}/integration-actions/{action_id}/draft")
    async def edit(run_id: str, action_id: str, request: Request):
        data = await body(request)
        verify_run(store, run_id, coordinator, gateway.state.get_action(action_id))
        return {"action": gateway.state.edit_draft(action_id, data["draft"], data["expected_draft_digest"])}

    app.include_router(router)
