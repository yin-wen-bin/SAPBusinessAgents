"""No SDK, SAP, business saves or background replay. Cover the real orchestration boundaries."""
import asyncio
import hashlib
import io
import json
import zipfile
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import work_assistant_runtime as native
from sap_business_agents_platform.runtime_contract import RuntimeContractError, current_deadline
from sap_business_agents_platform.codex_planner import CodexPlanner
from sap_business_agents_platform.workbuddy_planner import WorkBuddyPlanner
from sap_business_agents_platform.work_assistant import Assistant
from sap_business_agents_platform.work_assistant_task import WorkTask
from tests.test_work_assistant_flow import Script, ask, finish, page, workflow_fixture
from tests.test_work_assistant_runtime import Runtime, codex_clients, raw
from tests.test_work_assistant_runtime import sdk_fixture


def state(tmp):
    service, _, _ = workflow_fixture(tmp)
    return SimpleNamespace(settings=service.settings, store=service.store, workflow_drafts=service)


def test_real_drivers_switch_after_return_never_resend_or_share_foreign_thread(tmp_path,monkeypatch):
    s = state(tmp_path)
    replies = [raw("tool","object_search",'{"kind":"run","query":"first"}'),
               raw("tool","object_search",'{"kind":"run","query":"second"}'),
               raw("answer",text="Only the saved receipts were inspected.")]
    primary = codex_clients(monkeypatch, replies)
    secondary = sdk_fixture(monkeypatch,[raw("answer",text="handoff")])
    planners={"codex":CodexPlanner(tmp_path,"checked-model","high"),"workbuddy":WorkBuddyPlanner(tmp_path,"offline-b",runtime_snapshot={"model":"offline-b"})}
    class Switching(Runtime):
        @asynccontextmanager
        async def workbuddy_reservation(self):
            async with planners["workbuddy"].workbuddy_reservation():
                yield
        async def review_agent_feedback(self, **kw):
            dispatch = self.pinned.copy()
            self.calls.append((dispatch["provider_id"],current_deadline(),kw["operation_id"]))
            result = await planners[dispatch["provider_id"]].review_agent_feedback(**kw)
            # The call has returned. Updating settings now must not invalidate its result.
            if len(self.calls) in (1,2):
                p = "workbuddy" if len(self.calls)==1 else "codex"
                self.current_provider_id=p
                self.binding.update(provider_id=p, model="offline-b" if p=="workbuddy" else "checked-model",
                                    reasoning_effort=None if p=="workbuddy" else "high", authentication_binding_revision=11)
            return result
    rt=Switching("codex",planners["codex"])
    s.agent_runtime = s.sdk_manager = rt
    s.agent_lifecycle = SimpleNamespace(feedback_timeout_seconds=90)
    app=Assistant(s)
    for pos in range(3):
        result=asyncio.run(finish(app,ask("检查第一次、第二次和交接记录",request=f"send{pos}")))
        assert result["status"]=="completed",result
    assert [v[0] for v in rt.calls]==["codex","workbuddy","codex"]
    assert len({v[2] for v in rt.calls})==3
    assert [c.resumed for c in primary]==[False,False] and all(c.closed for c in primary+secondary)
    assert primary[0].cwd != primary[1].cwd and str(primary[0].cwd) != str(secondary[0].options.cwd)
    assert secondary[0].options.resume is None and primary[0].handle not in secondary[0].prompt
    assert "handoff" in primary[-1].prompt and "Only the saved receipts" in secondary[0].prompt
    assert not primary[0].cwd.exists()


def test_midcall_change_keeps_original_and_latest_eligible_default_wins(tmp_path):
    s=state(tmp_path)
    class RuntimeStub(Script):
        async def execute_task(self,state,target,binding,history,observation,tools,**kw):
            self.calls.append(binding["provider_id"])
            if len(self.calls)==1:
                in_flight.set()
                await done.wait()
                assert binding=={"provider_id":"codex"}
                await tools.invoke("object_search",{"arguments_json":'{"kind":"run","query":"scope"}'})
            return {"outcome":"answer","text":"done"}
    async def run():
        nonlocal in_flight,done
        in_flight,done=asyncio.Event(),asyncio.Event()
        rt=RuntimeStub("codex",[]); app=Assistant(s,runtime=rt)
        t=app.start(ask()); await in_flight.wait()
        rt.provider="codex"; rt.provider="workbuddy"
        assert app.start(ask())["turnId"]==t["turnId"]
        done.set(); await app.jobs[t["turnId"]]
        assert rt.calls==["codex"]
        await finish(app,ask(request="next"))
        assert rt.calls==["codex","workbuddy"]
        assert app.records.session("sess")[0]["status"]=="completed"
    in_flight=done=None
    asyncio.run(run())


def test_checkpoint_resumes_only_unsent_default_not_unknown_response(tmp_path):
    s=state(tmp_path)
    class Gates(Script):
        async def execute_task(self,state,target,binding,history,observation,tools,**kw):
            self.calls.append((binding["provider_id"],kw["deadline"]))
            if len(self.calls)==1:
                try: raise RuntimeContractError("runtime_authentication_check_required")
                except RuntimeContractError as exc: raise native.NotDispatched() from exc
            assert observation.get("user_message")=="why"
            raise RuntimeError("transport_result_unknown")
    rt=Gates("codex",[]); app=Assistant(s,runtime=rt)
    async def run():
        blocked=await finish(app,ask())
        assert blocked["resumable"] and blocked["error"]=="runtime_authentication_check_required"
        assert blocked["stepCount"]==1 and len(rt.calls)==1
        rt.provider="codex"
        msg=ask("继续",request="confirmed",resumeTurnId=blocked["turnId"])
        stopped=await finish(app,msg)
        assert stopped["error"]=="transport_result_unknown" and not stopped["resumable"]
        assert rt.calls[1][1] <= rt.calls[0][1]+.02
        assert app.start(msg)["turnId"]==stopped["turnId"]
        with pytest.raises(ValueError,match="already_resumed"):
            app.start(ask("继续",request="duplicate",resumeTurnId=blocked["turnId"]))
        with pytest.raises(ValueError,match="not_resumable"):
            app.start(ask("继续",request="unsafe",resumeTurnId=stopped["turnId"]))
        assert len(rt.calls)==2
    asyncio.run(run())


def test_no_arbitrary_step_cap_or_read_stagnation(tmp_path):
    s=state(tmp_path)
    def read(i):
        return {"action":"tool","name":"object_search","arguments":{"kind":"run","query":f"evidence-{i}"}}
    rt=Script("workbuddy",[read(i) for i in range(29)]+[{"action":"answer","text":"done"}])
    t=asyncio.run(finish(Assistant(s,runtime=rt),ask()))
    assert t["stepCount"]==1 and t["usage"]["tools"]==29 and t["status"]=="completed"
    repeated=Script("codex",[read(i%2) for i in range(10)]+[{"action":"answer","text":"done"}])
    finished=asyncio.run(finish(Assistant(s,runtime=repeated),ask(request="second")))
    assert finished["status"]=="completed" and finished["usage"]["tools"]==10


def test_failed_baseline_and_verified_fix_are_not_same_result(tmp_path):
    service,_,draft=workflow_fixture(tmp_path)
    s=SimpleNamespace(settings=service.settings,store=service.store,workflow_drafts=service)
    obj={"kind":"workflow","id":draft.draft_id,"revision":draft.revision}
    title={"zh":"新名称","en":"New title"}
    checks=[{"kind":"field_equals","path":"/title","expected":title}]
    rt=Script("codex",[{"action":"tool","name":"offline_check","arguments":{"checks":checks}},
        {"action":"prepare","proposal":{"edits":[{"op":"replace","path":"/title","value":title}],"checks":checks}}])
    result=asyncio.run(finish(Assistant(s,runtime=rt),ask("修改并核对",target=obj)))
    first=result["firstIssue"]
    fact=first["validation"]["validation_issues"][0]
    assert first["basis"]=="saved_revision" and fact["expected"]==title and first["object"]==obj
    assert fact["actual"]!=title and fact["check_index"]==0 and first["source"].endswith(":tool:1")
    assert not result.get("lastIssue") and result["candidate"]["validation"]["fixture_checks"][0]["status"]=="passed"
    assert result.get("applied") is not True and service.get(draft.draft_id).revision==draft.revision


def test_settings_selection_does_not_move_workspace_or_act_as_execution_binding(tmp_path):
    s=state(tmp_path)
    a=WorkTask(s,"sess",{**page(),"provider":"codex","section":"runtime"})
    b=WorkTask(s,"sess",{**page(),"provider":"workbuddy","section":"runtime"})
    a.put("proposal.json",{"synthetic":"persisted"})
    assert b.key==a.key and b.get("proposal.json")=={"synthetic":"persisted"}
    assert WorkTask(s,"other",page()).get("proposal.json") is None


def test_same_sdk_changed_account_gets_fresh_native_context(tmp_path,monkeypatch):
    results=codex_clients(monkeypatch,[raw("answer",text="one"),raw("answer",text="two")])
    planner=CodexPlanner(tmp_path,"checked-model","high")
    rt=Runtime("codex",planner)
    s=SimpleNamespace(agent_runtime=rt, sdk_manager=rt, agent_lifecycle=SimpleNamespace(feedback_timeout_seconds=50))
    async def run():
        a=await native.resolve_binding(s,page())
        async with native.work_scope(s,a,"one-owner") as limit:
            await native.execute_task(s,page(),a,[],{},native.NativeTools({},None),deadline=limit,cancelled=lambda:False)
        rt.binding["authentication_binding_revision"]+=1
        b=await native.resolve_binding(s,page())
        async with native.work_scope(s,b,"second-owner") as limit:
            await native.execute_task(s,page(),b,[{"message":"portable account-neutral context"}],{},native.NativeTools({},None),deadline=limit,cancelled=lambda:False)
        assert [c.resumed for c in results]==[False,False] and results[0].handle!=results[1].handle
        assert results[0].cwd != results[1].cwd
        assert "portable account-neutral context" in results[1].prompt
    asyncio.run(run())


def test_invalid_new_default_never_uses_draft_binding_or_another_provider(tmp_path,monkeypatch):
    class Reject(Runtime):
        def prepare_admission(self,req):
            if self.current_provider_id=="workbuddy":
                raise RuntimeContractError("workbuddy_authentication_required")
            return super().prepare_admission(req)
    rt=Reject("workbuddy",object()); s=state(tmp_path); s.agent_runtime=s.sdk_manager=rt
    # No agent lifecycle or model implementation exists in this fixture.
    s.agent_lifecycle=SimpleNamespace(_feedback_runtime_snapshot=lambda *a:pytest.fail("old draft binding touched"))
    t=asyncio.run(finish(Assistant(s),ask("check the default")))
    assert t["progress"]=="waiting_for_default" and t["error"]=="workbuddy_authentication_required"
    assert t["resumable"] and not rt.calls and not t.get("dispatching")


@pytest.mark.parametrize("provider",["codex","workbuddy"])
def test_new_saved_model_on_same_sdk_uses_last_selection_not_old_model_or_tab(tmp_path,provider):
    s=state(tmp_path)
    class Changing(Runtime):
        @asynccontextmanager
        async def workbuddy_reservation(self):
            yield
        async def review_agent_feedback(self,**kw):
            self.calls.append(self.pinned["model"])
            if len(self.calls)==1:
                self.binding["model"]="intermediate"
                self.binding["model"]="latest-valid"
                return raw("answer",text="first")
            return raw("answer",text="done")
    rt=Changing(provider,None)
    s.agent_runtime,s.agent_lifecycle=rt,SimpleNamespace(feedback_timeout_seconds=60)
    s.sdk_manager=rt
    outcome=asyncio.run(finish(Assistant(s),ask(target={**page(),"provider":"workbuddy" if provider=="codex" else "codex"})))
    assert outcome["status"]=="completed" and rt.calls==["checked-model"]
    latest=asyncio.run(finish(Assistant(s),ask(request="next")))
    assert rt.calls==["checked-model","latest-valid"]
    assert [(x["provider"],x["model"]) for x in outcome["providerHistory"]+latest["providerHistory"]]==[(provider,v) for v in rt.calls]


def test_failed_dispatch_gate_is_resumable_but_cleanup_is_not(tmp_path):
    s=state(tmp_path)
    class AtBoundary(Runtime):
        reason="runtime_authentication_check_required"
        def prepare_admission(self,request):
            if request.deadline:
                raise RuntimeContractError(self.reason)
            return super().prepare_admission(request)
    rt=AtBoundary("codex",None); s.agent_runtime,s.agent_lifecycle=rt,SimpleNamespace(feedback_timeout_seconds=30)
    s.sdk_manager=rt
    app=Assistant(s)
    first=asyncio.run(finish(app,ask()))
    assert first["resumable"] and first["error"]==rt.reason and not first.get("dispatching")
    rt.reason="workbuddy_cleanup_pending"
    failed=asyncio.run(finish(app,ask(request="resume",resumeTurnId=first["turnId"])))
    assert not failed["resumable"] and failed["error"]==rt.reason and not rt.calls


def test_exact_engineering_copy_audit_test_and_handoff(tmp_path,monkeypatch):
    from sap_business_agents_platform import authoring_workspace as isolation, database
    from sap_business_agents_platform.authoring_harness import AuthoringHarnessError
    s=state(tmp_path)
    package={"src/report.py":b"original\r\n","tests/offline.py":b"print('sample')\n",
             "site/browser.mjs":b"// synthetic browser fixture\n","src/security.py":b"# protected\n"}
    def git(ws,*args):
        if args[0]=="rev-parse": return b"123abc\n"
        if args[0]=="ls-tree":
            return b"\0".join(b"100644 blob 123\t"+p.encode() for p in package)+b"\0"
        assert args[0]=="archive"
        stream=io.BytesIO()
        with zipfile.ZipFile(stream,"w") as artifact:
            for p,v in package.items(): artifact.writestr(p,v)
        return stream.getvalue()
    monkeypatch.setattr(isolation.AuthoringWorkspace,"_git",git)
    monkeypatch.setattr(database,"_serving_source_digest",lambda:None)
    calls=[]
    allowed=True
    def runner(ws,mode,rel,args,stop):
        assert ws.source.is_relative_to(tmp_path) and 0<stop()<=30
        calls.append((mode,rel,args))
        if not allowed:
            raise AuthoringHarnessError("agent_harness_sandbox_preflight_failed")
        return 0,b"isolated output",b""
    monkeypatch.setattr("sap_business_agents_platform.work_assistant_execution.run_engineering",runner)
    task=WorkTask(s,"ticket",page())
    name="src/report.py"
    def tool(name,args): return task.engineering(name,args,lambda:12)
    original=tool("project_read",{"path":name})
    assert original["file_sha256"]==hashlib.sha256(package[name]).hexdigest() and original["base_kind"]=="git_commit" and not original["modified"]
    with pytest.raises(ValueError,match="file_changed"):
        tool("project_edit",{"path":name,"expected_sha256":None,"text":"no"})
    tool("project_edit",{"path":name,"expected_sha256":original["file_sha256"],"text":"change\n"})
    with pytest.raises(ValueError,match="not_editable"):
        tool("project_edit",{"path":"src/security.py","expected_sha256":None,"text":"no"})
    with pytest.raises(ValueError,match="not_editable"):
        tool("project_edit",{"path":"src/SECURITY.py","expected_sha256":None,"text":"no"})
    # New default/new controller, same private work. A different session cannot pick it up.
    task=WorkTask(s,"ticket",{**page(),"provider":"workbuddy"})
    current=tool("project_read",{"path":name})
    assert current["text"]=="change\n" and current["modified"] and current["base_file_sha256"]==original["file_sha256"]
    assert [v["path"] for v in json.loads(tool("project_diff",{})["text"])]==[name]
    assert tool("project_command",{"runner":"python","path":"tests/offline.py","argv":["A B"]})["exit_code"]==0
    assert calls[-1]==("python","tests/offline.py",["A B"])  # an argument, not a shell command
    with pytest.raises(ValueError,match="runner_unavailable"):
        tool("project_test",{"runner":"browser_test","path":"site/browser.mjs"})
    assert tool("project_test",{"runner":"node_test","path":"site/browser.mjs"})["exit_code"]==0
    candidate=tool("project_propose",{})
    assert task.review()==candidate and not candidate["applied"] and candidate["test"]["candidate"]==candidate["candidate"]
    assert len(calls)==2 and not (s.settings.repository_root/name).exists()
    allowed=False
    with pytest.raises(AuthoringHarnessError,match="sandbox_preflight_failed"):
        tool("project_command",{"runner":"python","path":"tests/offline.py"})
    assert len(calls)==3  # no fallback command was sent
    with pytest.raises(AuthoringHarnessError,match="sandbox_preflight_failed"):
        tool("project_test",{"runner":"node_test","path":"site/browser.mjs"})
    with pytest.raises(ValueError,match="test_receipt_changed"): task.review()
    assert tool("project_propose",{})["test"] is None
    with pytest.raises(ValueError,match="test_required"): task.review()
    parsed=tool("project_check",{"path":"tests/offline.py"})
    assert parsed["detail"]=={"valid":True} and not parsed["executed_project_code"]
    tool("project_edit",{"path":"tests/parse.json","expected_sha256":None,"text":"{broken}"})
    invalid=tool("project_check",{"path":"tests/parse.json"})
    assert invalid["exit_code"]==1 and invalid["detail"]["line"]==1 and len(calls)==4
    latest=tool("project_read",{"path":name})
    tool("project_edit",{"path":name,"expected_sha256":latest["file_sha256"],"text":"changed after test"})
    with pytest.raises(ValueError,match="candidate_changed"): task.review()
    assert tool("project_propose",{})["test"] is None
    assert WorkTask(s,"different",page()).get("change-set.json") is None


def test_serving_overlay_remains_reopenable_after_native_tool_step(tmp_path,monkeypatch):
    from sap_business_agents_platform import authoring_workspace as ws, database, startup_control as control
    s=state(tmp_path);target=page()
    monkeypatch.setattr(ws.AuthoringWorkspace,"prepare",lambda self,_:(
        self.source.mkdir(parents=True),setattr(self,"base_commit","synthetic")))
    filename="src/approved.py";raw=b"answer = 42\n"
    body={"files":{filename:hashlib.sha256(raw).hexdigest()}};digest=control.digest(body)
    ar=s.settings.data_root/"startup-releases"/digest
    p=ar/"source"/filename;p.parent.mkdir(parents=True);p.write_bytes(raw)
    (ar/"manifest.json").write_text(json.dumps({**body,"digest":digest}))
    monkeypatch.setattr(database,"_serving_source_digest",lambda:digest)
    t=WorkTask(s,"overlay",target)
    assert t.engineering("project_read",{"path":filename},None)["base_kind"]=="serving_archive"
    reopened=WorkTask(s,"overlay",target)
    assert reopened.workspace().source==t.workspace().source
    assert reopened.engineering("project_read",{"path":filename},None)["text"]==raw.decode()
