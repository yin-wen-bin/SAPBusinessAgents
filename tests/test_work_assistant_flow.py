"""Offline end-to-end turns. No runtime, SAP endpoint or document site is contacted."""
import asyncio
import hashlib
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sap_business_agents_platform.database import RunStore
from sap_business_agents_platform.models import RunCreate
from sap_business_agents_platform.work_assistant import Assistant, Message, router
from sap_business_agents_platform.work_assistant_docs import Documents
from sap_business_agents_platform.work_assistant_tools import Toolbox
from tests.test_workflow_assistant import setup as workflow_fixture


class Script:
    def __init__(self, provider, steps):
        self.provider, self.steps, self.calls = provider, list(steps), []

    async def resolve_binding(self, state, target):
        return {"provider_id": self.provider}

    @asynccontextmanager
    async def work_scope(self, state, binding, tid):
        yield time.monotonic() + 30

    async def execute_task(self, state, target, binding, history, observation, tools, **kwargs):
        # The fake SDK owns this script: a single dispatch gets every real callback.
        # Local-only fixture, no external process in flight.
        from sap_business_agents_platform.work_assistant_runtime import _dispatch_notice
        if not getattr(self,"offline_only",False): _dispatch_notice.get()(binding)
        all_fields = observation.get("page",{}).get("all")
        while self.steps:
            entry = await self.next_event(state,target,binding,history,observation,tools,**kwargs)
            action = entry["action"]
            if action in ("answer","clarify","blocked","complete"):
                return {"outcome":action,"text":entry["text"]}
            name = entry["name"] if action == "tool" else action
            args = entry.get("arguments",entry.get("proposal",{}))
            if name=="handoff":
                args = {**args,"kind":entry["name"]}
            if name=="prepare" and all_fields:
                args = {**args,"recommendations":{"/manifest/slug":"material-stock","/manifest/module":"MM"}}
            observation = await tools.invoke(name,{"arguments_json":json.dumps(args)})
            if tools.fatal: raise tools.fatal
        return {"outcome":"complete", "text":entry.get("text") or "verified"}

    async def next_event(self, state, target, binding, history, observation, tools, **kwargs):
        self.calls.append((target, observation))
        step = self.steps.pop(0)
        return step(observation) if callable(step) else step


def page():
    return {"kind":"page","id":"settings"}


def ask(message="why", request="r1", target=None, **extras):
    return Message(sessionId="sess",requestId=request,message=message,context=page(),target=target or page(),**extras)


async def finish(service, req):
    turn = service.start(req)
    if task := service.jobs.get(turn["turnId"]):
        await task
    return json.loads(service.records.get(req.sessionId,turn["turnId"])["payload_json"])


@pytest.mark.parametrize("provider", ["codex","workbuddy"])
def test_unseen_workflow_read_validate_preview_apply_idempotently(tmp_path, provider):
    service, _, draft = workflow_fixture(tmp_path)
    state = SimpleNamespace(settings=service.settings,store=service.store,workflow_drafts=service)
    target = {"kind":"workflow","id":draft.draft_id,"revision":draft.revision}
    title = {"zh":"采购例外复核","en":"PO exception check"}
    rt = Script(provider, [{"action":"tool","name":"object_read","arguments":{"path":"/title"}},
        {"action":"prepare","text":"仅调整名称","proposal":{"edits":[{"op":"replace","path":"/title","value":title}],
             "checks":[{"kind":"field_equals","path":"/title","expected":title}]}}])
    app = Assistant(state,runtime=rt)
    async def run():
        original = ask("核对当前工作流的名称，改成采购例外复核并验证",target=target)
        turn = await finish(app, original)
        assert turn["status"] == "completed", turn
        assert turn["candidate"]["validation"]["fixture_checks"][0]["status"] == "passed"
        assert service.get(draft.draft_id).revision == draft.revision and "proposal" not in turn
        assert json.loads(app.source("sess",turn["turnId"],0)["text"])["path"] == "/title"
        assert app.start(original)["turnId"] == turn["turnId"]
        with pytest.raises(ValueError, match="work_request_id_conflict"):
            app.start(ask("different",target=target))
        wrong = await finish(app,ask("save",request="wrong",applyTurnId=turn["turnId"]))
        assert wrong["error"] == "work_candidate_target_changed"
        save = ask("保存刚才的修改",request="r2",target=target)
        offered = await finish(app,save)
        assert offered["confirmTurnId"] == turn["turnId"] and not offered.get("applied")
        assert service.get(draft.draft_id).revision == draft.revision
        refused = await finish(app,ask("保存",request="stale",target=target,applyTurnId=turn["turnId"],expectedCandidateDigest="1"*64))
        assert refused["error"] == "work_candidate_digest_changed"
        misbound = await finish(app,ask("保存",request="wrong-revision",target={**target,"revision":draft.revision+1},
                                         applyTurnId=turn["turnId"],expectedCandidateDigest=turn["candidate"]["digest"]))
        assert misbound["error"] == "work_candidate_target_changed" and service.get(draft.draft_id).revision == draft.revision
        confirmation = ask("保存",request="r3",target=target,applyTurnId=turn["turnId"],expectedCandidateDigest=turn["candidate"]["digest"])
        applied = await finish(app,confirmation)
        assert applied["applied"] and applied["resultRevision"] == draft.revision + 1
        assert app.start(confirmation)["turnId"] == applied["turnId"]
        assert len(rt.calls) == 2 and service.get(draft.draft_id).workflow["title"] == title
        # Death after the domain commit, before the conversation ack: restore
        # the matching receipt without calling the model or the save path.
        lost = {**applied,"status":"running","progress":"saving_revision"}
        lost.pop("resultRevision")
        lost.pop("applied")
        app.records.update(lost)
        app.records.recover()
        restored = json.loads(app.records.get("sess",applied["turnId"])["payload_json"])
        assert restored["applied"] and restored["resultRevision"] == service.get(draft.draft_id).revision
    asyncio.run(run())


def test_report_and_evidence_ownership_no_crossed_runs(tmp_path):
    service,_,draft = workflow_fixture(tmp_path)
    state = SimpleNamespace(settings=service.settings, store=service.store)
    request = RunCreate(mode="free_query", query="example")
    for rid in ("old","new","other"):
        state.store.create_run(rid,request)
    with state.store._connect() as db:
        for rid in ("old","new"):
            db.execute("INSERT INTO workflow_run_snapshots VALUES(?,?,?,?)",(rid,"{}",draft.draft_id,draft.revision))
    box = Toolbox(state,{"kind":"workflow","id":draft.draft_id,"revision":draft.revision},page())
    assert [r["run_id"] for r in box.run_index] == ["new","old"]
    assert "queued" in box.read("run_read",{"run_id":"new"})["material"]["text"]
    with pytest.raises(ValueError,match="not_linked"):
        box.read("run_read",{"run_id":"other"})
    with pytest.raises(ValueError,match="unobserved"):
        box.read("evidence_read",{"run_id":"new","evidence_ref":"bogus"})
    assert "queued" in box.read("run_read",{"run_id":"old","section":"summary"})["material"]["text"]


def test_official_docs_only_network_keys_not_query_or_model_urls():
    calls = []
    def read(url):
        calls.append(url)
        return url, '<main>Documentation text <a href="/docs/cli/usage">Allowed</a><a href="https://bad.invalid/">No</a></main>'
    docs = Documents(read)
    results = docs.search("workbuddy supplier-123")
    assert results[0]["id"].startswith("workbuddy") and calls == []
    url, text, links = docs.read("workbuddy")
    assert text.startswith("Documentation text") and len(links) == 1
    docs.read(links[0])
    assert len(calls) == 2 and all("supplier" not in url for url in calls)
    with pytest.raises(ValueError, match="unknown_official_document"):
        docs.read("https://www.codebuddy.cn/docs/?supplier=123")


def test_saved_workflow_can_be_found_from_an_unbound_page_without_creating_a_draft(tmp_path):
    service,_,draft = workflow_fixture(tmp_path)
    state = SimpleNamespace(settings=service.settings,store=service.store,workflow_drafts=service)
    box = Toolbox(state,page(),page())
    result = box.read("object_search",{"kind":"workflow","query":draft.draft_id})["material"]["text"]
    assert draft.draft_id in result
    assert box.read("object_read",{"owner_id":draft.draft_id,"path":"/title"})["material"]["target"]["revision"] == draft.revision
    assert box.target == page() and len(service.store.list_workflow_drafts()) == 1


def test_historical_code_follows_pinned_manifest_not_the_checkout(tmp_path,monkeypatch):
    from sap_business_agents_platform import startup_control
    import sap_business_agents_platform.database as db_module
    service,_,_ = workflow_fixture(tmp_path)
    state = SimpleNamespace(settings=service.settings,store=service.store)
    body = b"def archived_only(): pass"
    manifest = {"files":{"src/sap_business_agents_platform/held.py":hashlib.sha256(body).hexdigest()}}
    key = startup_control.digest(manifest)
    path = Path(service.settings.data_root) / "startup-releases" / key
    file = path / "source/src/sap_business_agents_platform/held.py"
    file.parent.mkdir(parents=True)
    file.write_bytes(body)
    (path/"manifest.json").write_text(json.dumps({**manifest,"digest":key}),encoding="utf-8")
    monkeypatch.setattr(db_module,"_serving_source_digest",lambda:key)
    service.store.create_run("pinned",RunCreate(mode="free_query",query="sample"))
    box = Toolbox(state,{"kind":"run","id":"pinned"},page())
    assert "held.py" in box.read("source_search",{"query":"archived_only","run_id":"pinned"})["material"]["text"]
    assert key in box.read("source_read",{"path":"held.py","run_id":"pinned"})["source"]
    file.write_bytes(body+b"\n")
    with pytest.raises(ValueError,match="file_mismatch"):
        box.read("source_read",{"path":"held.py","run_id":"pinned"})
    monkeypatch.setattr(db_module,"_serving_source_digest",lambda:"a"*64)
    service.store.update_run("pinned",status="running")
    with pytest.raises(ValueError,match="unproven"):
        Toolbox(state,{"kind":"run","id":"pinned"},page()).source_archive("pinned")


def test_saved_campaign_relations_are_draft_and_revision_bound(tmp_path):
    store = RunStore(tmp_path/"synthetic.sqlite")
    for rid in ("baseline","fixed","elsewhere"):
        store.create_run(rid,RunCreate(mode="free_query",query="fixture"))
    with store._connect() as db:
        for key,rev,fixed in (("c1",2,"fixed"),("c2",1,"elsewhere")):
            db.execute("""INSERT INTO agent_acceptance_campaigns
                (campaign_id,draft_id,revision,operation_id,request_id,request_hash,agent_id,acceptance_mode,status,phase,created_at,updated_at)
                VALUES (?,'draft',?,'op',?,'hash','agent','three-way','failed','compare','2026','2026')""",(key,rev,key))
            db.execute("""INSERT INTO agent_acceptance_cases
                (campaign_id,case_id,case_order,status,phase,baseline_run_id,fixed_agent_run_id,created_at,updated_at)
                VALUES (?,'one',1,'failed','compare','baseline',?,'2026','2026')""",(key,fixed))
    box = Toolbox(SimpleNamespace(store=store),{"kind":"agent","id":"draft","revision":2},page())
    data = box.read("related_runs",{"via":"campaign","campaign_id":"c1"})["material"]["text"]
    assert "baseline" in data and "fixed" in data and box.run_ids == {"baseline","fixed"}
    assert box.read("related_runs",{"via":"campaign","campaign_id":"c2"})["material"]["text"] == "[]"


def test_handoff_does_not_dispatch_and_attaches_only_matching_new_run(tmp_path):
    service,_,_ = workflow_fixture(tmp_path)
    state = SimpleNamespace(settings=service.settings,store=service.store)
    app = Assistant(state,runtime=Script("workbuddy",[{"action":"handoff","name":"sap_query",
                            "arguments":{"question":"carrier notifications"},"text":"请在原表单确认。"}]))
    t = asyncio.run(finish(app,ask("please query")))
    assert t["actions"][0]["question"] == "carrier notifications" and service.store.list_runs() == []
    service.store.create_run("wrong",RunCreate(mode="free_query",query="other"))
    with pytest.raises(ValueError,match="handoff_mismatch"):
        app.attach("sess",t["turnId"],"wrong")
    service.store.create_run("actual",RunCreate(mode="free_query",query="carrier notifications"))
    assert app.attach("sess",t["turnId"],"actual")["runId"] == "actual"


def test_http_recovery_and_source_scope(tmp_path):
    service,_,_ = workflow_fixture(tmp_path)
    class Delayed(Script):
        async def execute_task(self,*args,**kwargs):
            await asyncio.Event().wait()
    assistant = Assistant(SimpleNamespace(settings=service.settings,store=service.store),runtime=Delayed("codex",[]))
    http = FastAPI()
    http.include_router(router(assistant))
    path = "/api/work-assistant"
    body = ask().model_dump(exclude_none=True)
    with TestClient(http) as client:
        assert client.post(path+"/turns",json=body,headers={"Origin":"https://evil.invalid"}).status_code == 403
        res = client.post(path+"/turns",json=body)
        assert res.status_code == 202
        tid = res.json()["turnId"]
        assert client.post(path+"/turns",json=body).json()["turnId"] == tid
        assert client.post(path+"/turns",json={**body,"message":"other"}).status_code == 409
        assert client.get(path+"/sessions/other/turns/"+tid+"/sources/0").status_code == 404
        assert client.post(path+"/sessions/other/turns/"+tid+"/cancel").status_code == 404
        assert client.post(path+"/sessions/sess/turns/"+tid+"/cancel").json()["status"] == "interrupted"
        assert len(client.get(path+"/sessions/sess").json()["turns"]) == 1
    with service.store._connect() as db:
        db.execute("UPDATE work_assistant_turns SET status='running' WHERE turn_id=?",(tid,))
    assistant.records.recover()
    assert assistant.records.session("sess")[0]["status"] == "interrupted"
    assert not assistant.jobs
