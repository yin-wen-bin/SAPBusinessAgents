"""Two providers, one real service and store. No external SDK or live business writes."""
import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import work_assistant_goals as g
from sap_business_agents_platform.work_assistant import Assistant
from sap_business_agents_platform.work_assistant_sources import choices
from tests.test_agent_authoring import _service, create
from tests.test_work_assistant_flow import finish, Message, Script


def fixture(tmp_path, provider, actions):
    service, store, _ = _service(tmp_path)
    draft = create(service)
    obj = {"kind":"agent","id":draft["draft_id"],"revision":draft["revision"]}
    app = Assistant(SimpleNamespace(store=store, agent_lifecycle=service,settings=service.settings),
                    runtime=Script(provider,actions))
    def send(text="给当前页面所有的字段，设置合适的内容",key="start",**opts):
        return Message(sessionId="test",requestId=key,context=obj,target=obj,message=text,
                       pageContext={"step":"purpose","fields":["/manifest/title/zh"]},**opts)
    return app,obj,send


def edit(**values):
    return {"action":"prepare","text":"candidate only","proposal":{"edits":[
        {"op":"replace","path":"/manifest/"+k.replace("_","/"),"value":v} for k,v in values.items()]}}


values = dict(title_en="Material stock",title_zh="物料库存",summary_en="Shows saved stock by material.",
              summary_zh="按物料汇总库存，口径依本次选择。",owner="库存管理",sapModules=["MM-IM"])


@pytest.mark.parametrize("provider",["codex","workbuddy"])
def test_requires_full_coverage_and_check_after_correction(tmp_path,provider):
    app,obj,send=fixture(tmp_path,provider,[edit(title_zh="标题",title_en="Title"),
        edit(**values)])
    turn=asyncio.run(finish(app,send()))
    assert turn.get("editOutcome")=="candidate_ready",turn
    assert turn["usage"]["calls"]==1 and turn["usage"]["tools"]==2 and turn["coverage"]["review"]=="direct"
    assert len(turn["coverage"]["items"])==8
    assert sum(x["status"]=="separate" for x in turn["coverage"]["items"])==2
    assert app.runtime.calls[0][1]["page"]["fields"][4]["zh"]=="业务域"
    assert app.state.store.get_agent_authoring_draft(obj["id"])["revision"]==obj["revision"]


@pytest.mark.parametrize("provider",["codex","workbuddy"])
def test_explicit_single_field_no_review_stray_change_rejected(tmp_path,provider):
    app,obj,send=fixture(tmp_path,provider,[edit(title_zh="越界",owner="库存"),edit(owner="库存")])
    turn=asyncio.run(finish(app,send("只修改业务域为库存")))
    assert turn.get("editOutcome")=="candidate_ready",turn
    assert app.runtime.calls[1][1]["review"]["issues"]==["outside_scope:/manifest/title/zh"]
    assert turn["coverage"]["review"]=="direct" and len(turn["candidate"]["changes"])==1
    assert len(app.runtime.calls)==2


@pytest.mark.parametrize("answer",["库存管理","不知道"])
def test_clarification_preserves_progress_and_blocks_premature_save(tmp_path,answer):
    app,obj,send=fixture(tmp_path,"codex",[edit(**values),{"action":"clarify","text":"业务域按库存管理吗？"},edit(**values)])
    first=asyncio.run(finish(app,send()))
    assert first.get("editOutcome")=="awaiting_input" and "candidate" not in first,first
    assert first.get("pendingCandidate")
    link=first["turnId"]
    with pytest.raises(ValueError,match="unavailable"):
        app.apply(first,link)
    req=send(answer,"answer",replyToTurnId=link)
    second=asyncio.run(finish(app,req))
    assert second.get("editOutcome")==("unresolved" if answer=="不知道" else "candidate_ready"),second
    assert len(app.runtime.calls)==(2 if answer=="不知道" else 3)
    assert app.start(req)["turnId"]==second["turnId"]
    with pytest.raises(ValueError,match="superseded"):
        app.start(send("late","other",replyToTurnId=link))




def test_sources_run_scope_and_lost_option():
    import sqlite3
    from sap_business_agents_platform.work_assistant_sources import conversation, imported_source
    db=sqlite3.connect(":memory:")
    db.executescript("""
    CREATE TABLE runs(run_id,mode,query,status,created_at);
    CREATE TABLE agent_draft_imports(managed_draft_id,source_draft_id);
    CREATE TABLE drafts(draft_id,run_id);
    CREATE TABLE free_query_sessions(session_id,draft_id,original_query,accepted_iteration,accepted_result_digest);
    CREATE TABLE free_query_iterations(run_id,session_id,iteration,feedback,execution_action,result_digest);
    CREATE TABLE events(sequence,run_id,event_type,data_json);
    INSERT INTO free_query_sessions VALUES('q','d','stock?',1,'hash');
    INSERT INTO free_query_iterations VALUES('r','q',1,null,'query','hash');
    INSERT INTO agent_draft_imports VALUES('obj','d');
    INSERT INTO drafts VALUES('d','r');
    """)
    db.execute("insert into runs values('r','free_query',?,'done',1)",("stock?\nAdditional user information / 用户补充：A",))
    db.execute("insert into events values(1,'r','waiting_input',?)",(json.dumps({"input_request_id":"i","question":"库存：A) 全部库存记录合计；B) 可用"}),))
    assert imported_source(db,"obj",2)[0]=="r" and imported_source(db,"other",2) is None
    assert "selected" not in conversation(db,"r")["decisions"][0]
    db.execute("insert into events values(2,'r','input_request_consumed',?)",(json.dumps({"input_request_id":"i"}),))
    entry=conversation(db,"r")
    assert entry["decisions"][0]["selected"]=="全部库存记录合计" and entry["confirmed"]
    db.execute("update events set data_json='{}' where sequence=2")
    assert "answer" not in conversation(db,"r")["decisions"][0]


def test_parallel_investigation_is_read_only_and_local(tmp_path):
    from sap_business_agents_platform.work_assistant_tools import Toolbox
    from sap_business_agents_platform.work_assistant_docs import Documents
    from tests.test_work_assistant_flow import page
    calls=[]
    docs=Documents(reader=lambda url:(calls.append(url) or url,"<p>inventory</p>"))
    state=SimpleNamespace(sdk_manager=SimpleNamespace(default_provider_id="workbuddy"),
        skills=SimpleNamespace(list=lambda:[{"skill_id":"approved","entrypoint":"private","input_schema":{"type":"object"}}]))
    box=Toolbox(state,page(),page(),documents=docs)
    batch=[{"name":"capability_search","args":{"kind":"skill","id":"approved"}},{"name":"page_status","args":{}}]
    result=box.read("investigate",{"reads":batch})
    assert "private" not in str(result) and "input_schema" in str(result) and "workbuddy" in str(result)
    with pytest.raises(ValueError):
        box.read("investigate",{"reads":batch+[{"name":"project_edit","args":{}}]})
    docs.public_search("inventory")
    assert not calls
    for group in (batch[:1],batch*4):
        assert len(box.read("investigate",{"reads":group})["material"])==len(group)
    docs.read("sap-help")
    key=docs.public_search("inventory internal-receipt-999")[0]["id"]
    docs.read(key)
    assert all("internal" not in url and "999" not in url for url in calls)
    with pytest.raises(ValueError): docs.read("https://untrusted.invalid/path")



@pytest.mark.parametrize("provider",["codex","workbuddy"])
def test_image_bound_to_task_not_transcript(tmp_path,monkeypatch,provider):
    import base64
    from tests.test_work_assistant_runtime import Runtime, codex_clients, raw, CodexPlanner, WorkBuddyPlanner, sdk_fixture
    from tests.test_work_assistant_flow import ask
    service,store,_ = _service(tmp_path)
    data="data:image/png;base64,"+base64.b64encode(b"\x89PNG\r\n\x1a\n"+b"\x00"*4+b"IHDR"+b"0"*16).decode()
    result=[raw("answer", text="Description")]
    if provider=="codex":
        clients=codex_clients(monkeypatch,result)
        runtime=Runtime(provider,CodexPlanner(tmp_path,"checked-model","high"))
    else:
        clients=sdk_fixture(monkeypatch,result)
        runtime=Runtime(provider,WorkBuddyPlanner(tmp_path,"offline-model",runtime_snapshot={"model":"offline-model"}))
        runtime.binding.update(model="offline-model")
    runtime.feedback_capabilities=lambda p,m:{"image_input":p=="codex"}
    state=SimpleNamespace(agent_runtime=runtime,sdk_manager=runtime,store=store,settings=service.settings,agent_lifecycle=service)
    app=Assistant(state)
    turn=asyncio.run(finish(app,ask("Explain the label",screenshot=data)))
    assert turn["status"]=="completed",turn
    assert data not in json.dumps(turn)
    if provider=="codex":
        assert turn["imageStatus"]=="included" and len(clients[0].prompt)==2
        assert data in str(clients[0].prompt[1])
        wrong=ask("Use image",attachmentId=turn["attachmentId"]).model_copy(update={"sessionId":"other"})
        refused=asyncio.run(finish(app,wrong))
        assert refused["status"]=="failed" and len(clients)==1
    else:
        assert turn["imageStatus"]=="unsupported" and data not in str(clients[0].prompt)


def test_verified_frontend_refuses_unbound_assets(tmp_path,monkeypatch):
    from sap_business_agents_platform import publication_site as site, work_assistant_tools as wt
    data=tmp_path.resolve()
    key="f"*64
    dist=data/"site-builds"/key/"dist"
    dist.mkdir(parents=True)
    (dist/"index.html").write_bytes(b"not the original")
    monkeypatch.setattr(site,"approved_inputs",lambda *a:(key,{"dist_digest":"0"*64},tmp_path,None))
    with pytest.raises(ValueError,match="active_build_mismatch"):
        wt._verified_site(data)
    resp=g.preview_responses("agent",[{"path":"/manifest/owner","saved":"Old"}],{"proposal":edit(owner="New")["proposal"]})
    assert resp["/api/authoring/agents/preview"]["package"]["manifest"]["owner"]=="New"


def test_legacy_missing_scope_is_not_one_file(tmp_path):
    app,obj,send=fixture(tmp_path,"codex",[])
    goal=g.describe(app.state,obj,None,[],"给当前页面所有的字段，设置合适的内容")
    assert goal["missingPage"]
    report=g.evaluate(goal,dict(diff=[{"path":"/readme","after":"x"}],changed=True,digest="test",
                                   proposal={"edits":[{"path":"/readme","value":"x"}]}),"")
    assert "page_scope_unknown" in report["issues"]



def test_explicit_save_get_reads_back_exact_revision_and_receipt(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sap_business_agents_platform.work_assistant import router
    service,target,ask=fixture(tmp_path,"codex",[edit(owner="物流")])
    first=asyncio.run(finish(service,ask("只修改业务域为物流")))
    saved=asyncio.run(finish(service,ask("保存","save",applyTurnId=first["turnId"],expectedCandidateDigest=first["candidate"]["digest"])))
    assert saved.get("applied"),saved
    app=FastAPI()
    app.include_router(router(service))
    with TestClient(app) as client:
        for _ in range(2):
            assert client.get("/api/work-assistant/sessions/test").json()["turns"][-1]["readback"]=="matched"
    assert service.state.store.get_agent_authoring_draft(target["id"])["revision"]==target["revision"]+1


def test_explicit_review_and_repeated_candidate_stop(tmp_path):
    app,obj,send=fixture(tmp_path,"codex",[edit(**values)])
    first=asyncio.run(finish(app,send("完善全部字段，并独立复核")))
    assert "independentReview" not in first and first["usage"]["calls"]==1
    assert first["editOutcome"]=="unresolved" and "candidate" not in first
    item=edit(title_zh="候选")
    app.runtime.steps=[item,item]
    result=asyncio.run(finish(app,send(key="unchanged")))
    assert result.get("error")=="work_repeated_step_without_progress" and not result.get("candidate"),result
    assert result.get("pendingCandidate") and result["usage"]["tools"]==2


def test_narrow_and_local_only():
    g1={"scope":list(g.PURPOSE),"all":True,"fields":[g._field(p,n,"saved") for p,n in g.PURPOSE.items()]}
    smaller=g.narrow(g1,"仅修改业务域")
    assert smaller["scope"]==["/manifest/owner"] and g1["all"]
    assert "unsavedReferenceOnly" not in g.transient_safe({"page":{"unsavedReferenceOnly":"local"}})["page"]

def test_sample_binding_and_scope_choices():
    assert choices("范围：A) 全部记录；B) 仅自有；或其他。")=={"A":"全部记录","B":"仅自有"}
    assert not choices("A) 甲；A) 乙")
    assert g._sample_in("Which stock for TEST-02?",["sha256:"+hashlib.sha256(b'"TEST-02"').hexdigest()])
    assert not g.can_save("给所有字段设置合适内容，暂不保存")


@pytest.mark.parametrize("provider",["codex","workbuddy"])
def test_inspection_requires_each_saved_field_without_editing(tmp_path,provider):
    items=[dict(path=p,status="retained",reason="Suitable for this definition") for p in g.PURPOSE]
    items[4].update(status="recommend",reason="A business domain is not a person")
    def inspect(rows):
        return dict(action="tool",name="inspect_fields",arguments={"items":rows},text="Reviewed")
    app,obj,send=fixture(tmp_path,provider,[edit(owner="未授权修改"),inspect(items[:2]),inspect(items)])
    turn=asyncio.run(finish(app,send("请检查所有字段，不要修改")))
    assert turn.get("editOutcome")=="inspected" and turn["coverage"]["review"]=="inspected",turn
    assert len(turn["coverage"]["items"])==8 and not turn.get("candidate")
    assert not turn.get("verification") and app.state.store.get_agent_authoring_draft(obj["id"])["revision"]==obj["revision"]


def test_specific_workflow_field_is_not_whole_object(tmp_path):
    from tests.test_work_assistant_flow import workflow_fixture
    service,_,draft=workflow_fixture(tmp_path)
    obj={"kind":"workflow","id":draft.draft_id,"revision":draft.revision}
    goal=g.describe(SimpleNamespace(workflow_drafts=service),obj,
                    g.Page(step="compose",selected="/title/zh"),[],"修改工作流名称")
    assert goal["scope"]==["/title/zh"]
    changes=[{"path":"/title/en","after":"not requested"}]
    result=g.evaluate(goal,dict(diff=changes,changed=True,digest="test",proposal={"edits":changes}),"")
    assert result["issues"]==["not_addressed:/title/zh","outside_scope:/title/en"]


def test_preview_uses_editor_and_exact_local_api_shapes():
    from sap_business_agents_platform import work_assistant_tools as web
    ctx = web.FrontCopy.__new__(web.FrontCopy)
    ctx.fixtures = g.preview_responses("agent")
    ctx.component_changes = {}
    ctx.route = "/zh/agent-management/?draft=preview&step=purpose"
    assert web._browser_action({"action":"open_frontend","route":"/zh/workflows/?view=create&draft=preview&step=review"})
    assert not web._browser_action({"action":"open_frontend","route":"/zh/workflows/?view=create&draft=live&step=review"})
    assert ctx.fixtures["/api/authoring/workflows/preview/conversation"]["turns"] == []
    assert ctx.fixtures["/api/system/sdk-runtimes"]["items"][0]["provider_id"]=="codex"
    assert ctx.response(web._FRONT_ORIGIN+"/api/runs/preview/events","GET","","XHR")[0]==204
    url=web._FRONT_ORIGIN+"/api/authoring/agents/preview/ui-state"
    assert ctx.response(url,"PUT",'{"lastStep":"purpose"}',"XHR")[0]==200
    assert ctx.response(url,"PUT",'{"lastStep":"purpose","save":true}',"XHR")[0]==400
