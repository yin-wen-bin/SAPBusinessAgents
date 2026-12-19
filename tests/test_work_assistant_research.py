"""No real providers, business operations, site requests or production database."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import work_assistant_runtime as runtime
from sap_business_agents_platform.work_assistant import Assistant
from sap_business_agents_platform.work_assistant_docs import Documents
from sap_business_agents_platform.work_assistant_research import normalize, public_query
from sap_business_agents_platform.work_assistant_sessions import reviewed, prior_session
from sap_business_agents_platform.work_assistant_tools import Toolbox, TOOLS
from sap_business_agents_platform.work_assistant_schemas import SCHEMA
from sap_business_agents_platform.manifests import AgentRepository
from tests.test_work_assistant_flow import Script, ask, finish, page
from tests.test_work_assistant_continuity import state
from tests.test_work_assistant_local_runner import synthetic_task
from tests.test_workbuddy_assistant_native import fixture_binding


class Research(Script):
    async def resolve_binding(self, ctx, *args):
        return fixture_binding(ctx,{"provider_id":self.provider,"model":"offline","authentication_binding_revision":1},"native_search")

    async def execute_task(self, state, target, binding, history, observation, tools, **kwargs):
        assert "native_search" in tools.names
        assert not tools.resume
        async def lookup(query):
            assert query=="SAP inventory management"
            tools.research_calls+=1
            # A simulated primary-source excerpt, never live verification.
            return {"searched":True,"events":[{"url":"https://help.sap.com/docs/inventory",
                    "opened":True,"body":"Inventory management\nComponent MM-IM"}]}
        tools.research = lookup
        async def read(name, **kw):
            message = await tools.invoke(name,kw)
            assert message["ok"],message
            return message["material"]
        # Old tool error followed by corrected investigation.
        assert not (await tools.invoke("capability_search",{"arguments_json":'{"kind":"unsupported"}'}))["ok"]
        assert not (await tools.invoke("document_read",{"id":"sap-api"}))["ok"]
        assert len(json.loads((await read("capability_search"))["text"])["contracts"])==2
        assert (await read("object_read",path="/manifest/module"))["text"]=="MM"
        assert (await read("object_read",path="/manifest/owner"))["text"]=="MM"
        agents = json.loads((await read("catalog_search",kind="agent",query="MM-IM"))["text"])
        parts,offset,digest=[],0,None
        while offset is not None:
            chunk = await read("catalog_read",kind="agent",id=agents[0]["id"],version=agents[0]["version"],offset=offset)
            assert not digest or digest==chunk["sha256"]
            digest=chunk["sha256"]
            parts.append(chunk["text"])
            offset=chunk["next_offset"]
        ref = json.loads("".join(parts))
        report = await read("native_search",query="SAP inventory management")
        code = report["references"][0]["excerpt"].split()[-1]
        assert code in ref["definition"]["sapModules"] and ref["reference_only"]
        assert ref["definition"]["module"]=="MM"
        return {"outcome":"answer","text":code+" · material-stock-query"}


def stock(tmp_path, provider, manifest, agent_path, message):
    context=state(tmp_path)
    context.agent_runtime=SimpleNamespace()
    context.agent_lifecycle=SimpleNamespace(store=context.store)
    context.store.get_agent_authoring_draft=lambda key:{"revision":3}
    context.store.get_agent_authoring_revision=lambda key, rev:{"package":{"manifest":manifest}}
    context.skills=SimpleNamespace(list=lambda:[{"skill_id":"inventory"}])
    context.plugin_manager=SimpleNamespace(list=lambda:[{"id":"catalog"}])
    context.agents=AgentRepository(agent_path)
    def box(*args,**options):
        return Toolbox(*args,documents=Documents(lambda u:(u,"<title>SAP Help Portal</title>")),**options)
    app=Assistant(context,runtime=Research(provider,[]),toolbox=box)
    target={"kind":"agent","id":"stock","revision":3}
    result=asyncio.run(finish(app,ask(message,target=target)))
    assert result["status"]=="completed" and not result.get("editOutcome"),result
    assert result["answer"]=="MM-IM · material-stock-query"
    assert not {"firstIssue","lastIssue","applied","candidate"} & result.keys()
    assert result["target"]==target and len(result["investigationNotes"])==2
    assert result["usage"]["researchCalls"]==1
    assert result["references"][-1]["readStatus"]=="body"
    return result


@pytest.mark.parametrize("provider",["codex","workbuddy"])
def test_stock_consultation(tmp_path,provider):
    agents=tmp_path/"catalog"
    path=agents/"MM"/"material"/"agent.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"slug":"material","version":"0.1.0","module":"MM","sapModules":["MM-IM"]}))
    stock(tmp_path,provider,{"module":"MM","owner":"MM","sapModules":["MM"]},agents,
          "有没有更合适的SAP业务组件的名称？建议的技术ID是什么？")


@pytest.mark.parametrize("text",["SAP EWMS4-02","SAP 1710", "SAP project-name", "api_key", "SAP https://example.com",
                                 "SAP vendor 17300003", "SAP /../", "SAP customer Alice", "SAP user@customer.local"])
def test_private_queries_do_not_cross_the_boundary(text):
    with pytest.raises(ValueError,match="public_concepts"):
        public_query(text)


def test_traceability():
    assert not TOOLS.keys()-SCHEMA.keys()
    report=normalize("workbuddy","SAP API",{"searched":True,"summary":"https://invented.example.com",
        "events":[{"url":"https://help.sap.com/a","opened":True,"body":"title only"},
                  {"url":"https://127.0.0.1/admin"},{"url":"https://contoso.com/?secret=s"},{"url":"https://example.com/hit"}]})
    assert "invented" not in report["unverified_synopsis"]
    assert [e["readStatus"] for e in report["references"]]==["opened","search_hit"]
    with pytest.raises(ValueError,match="not_observed"):
        normalize("codex","SAP",{"summary":"https://help.sap.com/"})
    with pytest.raises(ValueError,match="empty_body"):
        Documents(lambda u:(u,"<head><title>Title</title></head><script>fake</script>")).read("sap-help")


def test_parallel_read_idempotency_and_write_exclusion():
    async def run():
        both=asyncio.Event()
        running=[]
        async def invoke(name,data):
            if name=="prepare":
                assert not running
                return {"ok":True}
            running.append(name)
            if len(running)==2:both.set()
            await asyncio.wait_for(both.wait(),1)
            running.remove(name)
            return {"ok":True}
        tools=runtime.NativeTools({"catalog_search":"a","prepare":"b"},invoke)
        results=await asyncio.gather(tools.invoke("catalog_search",{},call_id="a"),
            tools.invoke("catalog_search",{},call_id="b"),tools.invoke("prepare",{"edits":[]}),
            tools.invoke("catalog_search",{},call_id="a"))
        assert all(v["ok"] for v in results)
        assert not (await tools.invoke("catalog_search",{"query":"other"},call_id="a"))["ok"]
        assert not (await tools.invoke("prepare",{}))["ok"]
    asyncio.run(run())

def test_reference_reads_and_streaming_search(tmp_path):
    ctx=state(tmp_path/"state")
    ctx.workflows=SimpleNamespace(catalog=lambda _: [
        {"id":"stock","version":"1.1.0","publication":{"evidence":"published"}}],
        get_version=lambda k,v:{"id":k,"version":v,"nodes":[{"condition":"ready","mapping":{"to":"quantity"}}]},
        versions=lambda k:[{"version":"1.1.0"},{"version":"1.0.0"}])
    box=Toolbox(ctx,page(),page())
    record=json.loads(box.read("catalog_read",{"kind":"workflow","id":"stock","version":"1.0.0"})["material"]["text"])
    assert record["publication"]=="archived_reference" and record["definition"]["nodes"][0]["mapping"]["to"]=="quantity"
    box.source_root=tmp_path/"source"
    box.source_root.mkdir()
    (box.source_root/"a.py").write_bytes(b"invalid encoding: \xff")
    (box.source_root/"b.py").write_text("unique_match\n"*65)
    page1=box.read("source_search",{"query":"unique_match"})["material"]
    assert json.loads(page1["text"])["skipped"]==["a.py"]
    assert page1["next_cursor"]==60
    page2=box.read("source_search",{"query":"unique_match","cursor":60})["material"]
    assert len(json.loads(page2["text"])["matches"])==5


def test_open_receipt_can_lead_to_verified_document_not_a_title():
    from sap_business_agents_platform.work_assistant_research import publish
    url="https://help.sap.com/docs/fixture"
    seen=[]
    def reader(link):
        seen.append(link)
        return link,"<h1>Title</h1><p>Verified fixture documentation.</p>"
    docs=Documents(reader)
    report=normalize("codex","SAP",{"searched":True,"events":[{"url":url,"opened":True}]})
    publish(SimpleNamespace(docs=docs,sources=[]),report)
    entry=report["references"][0]
    assert entry["readStatus"]=="opened" and not seen
    assert "Verified fixture" in docs.read(entry["document_id"])[1] and seen==[url]
    with pytest.raises(ValueError,match="empty_body"):
        Documents(lambda u:(u,"<html><body><h1>Title</h1></body></html>")).read("sap-help")


def test_official_requirement_is_not_closed_by_a_title(tmp_path):
    app=Assistant(state(tmp_path),runtime=Script("codex",[{"action":"answer","text":"opinion"}]))
    result=asyncio.run(finish(app,ask("请提供官方文档")))
    assert result["editOutcome"]=="unresolved" and result["lastIssue"]["error"]=="work_official_source_not_verified"


def test_capability_and_thread_binding(tmp_path):
    binding={"provider_id":"codex","model":"m"}
    obj=state(tmp_path/"ctx")
    assert not reviewed(obj,binding)
    fixture_binding(obj,binding,"resume")
    assert "resume" in reviewed(obj,binding)
    assert not reviewed(obj,{**binding,"model":"other"})
    assert not reviewed(obj,{**binding,"provider_id":"workbuddy"})
    (Path(obj.settings.data_root)/"runtime-validation-audit/fixture/work.codex.resume.txt").write_text("changed")
    assert not reviewed(obj,binding)
    task=synthetic_task(tmp_path,{})
    task.put("native-session.json",{"scope":"x","turn":"a","handle":"u"})
    entry={"turnId":"a","status":"completed"}
    assert prior_session(task,[entry],"x")=="u"
    assert not prior_session(task,[entry],"y")
    assert not prior_session(task,[dict(entry,status="cancelled")],"x")
    assert not prior_session(task,[dict(entry,turnId="b")],"x")


def test_large_files_and_core_are_review_only(tmp_path):
    path="src/sap_business_agents_platform/app.py"
    task=synthetic_task(tmp_path,{path:"x=1\n","docs/huge.txt":"line\n"*430000+"unique-target"})
    def use(name,**args): return task.engineering(name,args,None)
    assert "huge.txt" in use("project_search",query="unique-target")["text"]
    before=use("project_read",path=path)
    use("project_edit",path=path,text="x=2\n",expected_sha256=before["file_sha256"])
    after = use("project_read",path=path)
    use("project_edit",path=path,find="x=2",replace="x=3",expected_sha256=after["file_sha256"])
    assert "x=3" in use("project_read",path=path)["text"]
    with pytest.raises(ValueError,match="changed"):
        use("project_edit",path=path,find="x=3",replace="x=4",expected_sha256=after["file_sha256"])
    assert path in use("project_status")["text"]
    assert use("project_propose")["applied"] is False
    with pytest.raises(ValueError,match="passing_test"):
        task.review()


@pytest.mark.parametrize("provider",["codex","workbuddy"])
def test_scoped_native_search_through_sdk_adapters(tmp_path,monkeypatch,provider):
    """Real controller, admission, planner and SDK adapters. Replace only the SDK I/O."""
    from tests.test_work_assistant_runtime import Runtime, codex_clients, sdk_fixture, raw, CodexPlanner, WorkBuddyPlanner
    from sap_business_agents_platform import workbuddy_worker, codex_driver
    from sap_business_agents_platform import workflow_context_boundary as policy
    replies=[raw("tool","native_search",json.dumps({"query":"SAP inventory management"})),
             raw("answer",text="A reference was found")]
    public=[]
    link="https://help.sap.com/docs/inventory"
    if provider=="codex":
        clients=codex_clients(monkeypatch,replies)
        original=policy.context_client
        class Public:
            def __init__(self,cwd):
                from tests.test_workflow_context_boundary import fake_client
                from dataclasses import make_dataclass
                self._client=fake_client()._client
                sync=self._client._sync
                sync.config=make_dataclass("Config",[("launch_args_override",tuple)])(sync.config.launch_args_override)
                self.cwd=cwd
            async def __aenter__(self):return self
            async def __aexit__(self,*unused):self.closed=True
            async def thread_start(self,**opts):
                args = self._client._sync.config.launch_args_override
                assert 'web_search="live"' in args and 'web_search="disabled"' not in args
                assert "multi_agent" in args and "shell_tool" in args
                assert opts["config"]["web_search"]=="live" and opts["ephemeral"]
                assert opts["model"]=="checked-model" and not list(self.cwd.iterdir())
                self.id="public"
                return self
            async def turn(self,text,**opts):
                public.append(text)
                async def events():
                    yield SimpleNamespace(method="item/completed",payload=SimpleNamespace(item=SimpleNamespace(
                        type="webSearch",action=SimpleNamespace(type="openPage",url=link))))
                return SimpleNamespace(stream=events,id="search",interrupt=None)
        observed=codex_driver.observed_role_run
        async def run(thread,prompt,**opts):
            if thread.id!="public":
                return await observed(thread,prompt,**opts)
            handle=await thread.turn(prompt)
            async for _ in handle.stream():pass
            return SimpleNamespace(final_response="unverified",usage=SimpleNamespace(total_tokens=5))
        monkeypatch.setattr(codex_driver,"observed_role_run",run)
        monkeypatch.setattr(policy,"context_client",lambda cwd:Public(cwd) if cwd.name.startswith("public-") else original(cwd))
        planner=CodexPlanner(tmp_path,"checked-model","high")
    else:
        import sys
        clients=sdk_fixture(monkeypatch,replies)
        sdk=sys.modules["codebuddy_agent_sdk"]
        monkeypatch.setattr(sdk,"HookMatcher",lambda **kw:SimpleNamespace(**kw),raising=False)
        original=sdk.CodeBuddySDKClient.receive_messages
        async def messages(client):
            if client.options.mcp_servers:
                async for msg in original(client):yield msg
                return
            assert set(client.options.allowed_tools)=={"WebSearch"}
            assert not client.options.resume and not client.options.persist_session
            assert client.options.model=="offline-model"
            allowed=client.options.hooks["PreToolUse"][0].hooks[0]
            assert await allowed({"tool_name":"WebFetch","tool_input":{"url":"https://localhost"}})
            assert await allowed({"tool_name":"Read","tool_input":{}})
            public.append(client.prompt)
            identified=sdk.AssistantMessage()
            identified.model=client.options.model
            identified.content=[]
            yield identified
            assert await allowed({"tool_name":"WebSearch","tool_input":{"query":"SAP inventory"}})
            for name,data,reply in [("WebSearch",{"query":"SAP inventory management"},link)]:
                assert not await allowed({"tool_name":name,"tool_input":data})
                use=sdk.ToolUseBlock()
                use.id=use.name=name
                use.input=data
                yield SimpleNamespace(content=[use])
                result=sdk.ToolResultBlock()
                result.tool_use_id=name
                result.content=reply
                result.is_error=False
                yield SimpleNamespace(content=[result])
            yield sdk.ResultMessage({})
        monkeypatch.setattr(sdk.CodeBuddySDKClient,"receive_messages",messages)
        planner=WorkBuddyPlanner(tmp_path,"offline-model",runtime_snapshot={"model":"offline-model"})
    route=Runtime(provider,planner)
    if provider=="workbuddy":route.binding.update(model="offline-model")
    ctx=state(tmp_path/"business")
    fixture_binding(ctx,route.binding,"native_search")
    ctx.sdk_manager=ctx.agent_runtime=route
    ctx.agent_lifecycle=SimpleNamespace(feedback_timeout_seconds=40)
    app=Assistant(ctx)
    result=asyncio.run(finish(app,ask("INTERNAL-context for EWMS4-02 supplier 17300003")))
    assert result["status"]=="completed" and result.get("references"),result
    assert result["references"][0]["url"]==link
    assert result["references"][0]["readStatus"]==("opened" if provider=="codex" else "search_hit")
    assert len(public)==1 and all(word not in public[0] for word in ("INTERNAL-context","EWMS4-02","17300003"))
    assert len(route.calls)==1 and result["usage"]["calls"]==2 and all(client.closed for client in clients)
    assert not result.get("applied")


def test_running_supplement_is_owned_and_deduplicated(tmp_path):
    app=Assistant(state(tmp_path))
    first=ask("question")
    turn={"sessionId":"sess","turnId":"wa_sample","requestId":first.requestId,"context":page(),"target":page(),
          "status":"running","canSteer":True,"message":"question","createdAt":"2026-01-01"}
    app.records.accept(turn,"digest",first)
    calls=[]
    async def steer(text):calls.append(text)
    async def run():
        tools=SimpleNamespace(steer=steer,closed=False,deadline=asyncio.get_running_loop().time()+10,features={"steer"})
        app.live_tools[turn["turnId"]]=(tools,turn)
        req=ask("detail","r2",steerTurnId=turn["turnId"])
        assert (await app.supplement(req))["status"]=="delivered"
        assert (await app.supplement(req))["status"]=="delivered" and calls==["detail"]
        with pytest.raises(ValueError,match="conflict"):
            await app.supplement(req.model_copy(update={"message":"different"}))
        turn["saveDigest"]="frozen"
        with pytest.raises(ValueError,match="unavailable"):
            await app.supplement(req.model_copy(update={"requestId":"r3"}))
        assert len(app.records.session("sess"))==1
    asyncio.run(run())


def test_long_user_input_and_approved_skill_no_execution(tmp_path):
    text="word"*33000
    assert ask(text).message==text
    calls=[]
    ctx=state(tmp_path)
    ctx.skills=SimpleNamespace(list=lambda:[{"skill_id":"sample","available":True,"read_only":True}],
        validate_input=lambda key,inputs:calls.append((key,inputs)),execute=lambda *args:pytest.fail("unexpected SAP"))
    box=Toolbox(ctx,page(),page())
    response=box.read("capability_use",{"operation":"skill_validate_input","id":"sample","inputs":{"count":2}})
    assert not json.loads(response["material"]["text"])["executed"] and calls==[("sample",{"count":2})]
    with pytest.raises(ValueError,match="original_entry"):
        box.read("capability_use",{"operation":"execute","id":"sample"})

@pytest.mark.parametrize("complete",[False,True])
def test_protected_long_message_requires_real_pages(tmp_path,complete):
    class Reader(Script):
        async def execute_task(self,state,target,binding,history,observation,tools,**kwargs):
            locator=observation["user_message"]
            assert locator["tool"]=="message_read" and history[-1]["message"]==locator
            offset=0
            collected=""
            while offset is not None:
                result=await tools.invoke("message_read",{"offset":offset,"limit":12000})
                part=result["material"]
                collected+=part["text"]
                if not complete:break
                offset=part["next_offset"]
            assert "hidden-key" not in collected
            assert collected.endswith("end request") is complete
            return {"outcome":"answer","text":"done"}
    app=Assistant(state(tmp_path),runtime=Reader("codex",[]))
    result=asyncio.run(finish(app,ask("password=hidden-key "+"notes "*23000+"end request")))
    assert result["status"]=="completed",result.get("error")
    if complete:
        assert not result.get("lastIssue")
    else:
        assert result["lastIssue"]["error"]=="work_user_request_unread"
