"""Ordered verification, local-only recovery, and platform-owned edit outcomes. No real SDK or SAP."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import work_assistant_candidates as wa
from sap_business_agents_platform import work_assistant as worker
from sap_business_agents_platform.work_assistant_task import WorkTask
from tests.test_work_assistant_flow import Script, ask, finish, workflow_fixture


def example(tmp):
    service,_,draft = workflow_fixture(tmp)
    state = SimpleNamespace(settings=service.settings,store=service.store,workflow_drafts=service)
    target={"kind":"workflow","id":draft.draft_id,"revision":draft.revision}
    check={"kind":"field_equals","path":"/title/en","expected":"New"}
    return state,target,{"edits":[{"op":"replace","path":"/title/en","value":"New"}],"checks":[dict(check) for _ in range(8)]}


@pytest.mark.parametrize("provider",["codex","workbuddy"])
def test_production_plugin_routes_one_prepare_and_all_local_checks(tmp_path,monkeypatch,provider):
    from tests.test_work_assistant_default_plugin import application
    from sap_business_agents_platform.workflow_factory import WorkflowDraftService
    from sap_business_agents_platform.manifests import AgentRepository
    app,router,_,gates=application(tmp_path,monkeypatch,provider)
    fixture,obj,p=example(tmp_path/"fixture")
    svc=fixture.workflow_drafts
    workflow=svc.get(obj["id"]).workflow
    app.state.workflow_drafts=WorkflowDraftService(app.state.settings,app.state.store,
        AgentRepository(svc.settings.repository_root/"agents"),None,None,None)
    draft=app.state.workflow_drafts.create(workflow["title"],workflow["description"],workflow)
    calls=[]
    async def review(**kwargs):
        calls.append((router.current_provider_id,kwargs["operation_id"]))
        from sap_business_agents_platform.work_assistant_runtime import _native
        receipt = await _native.get()["tools"].invoke("prepare",{"arguments_json":json.dumps(p)})
        assert receipt["ok"]
        return {"outcome":"complete","text":"checked"}
    monkeypatch.setitem(router.provider_factories,provider,lambda *a,**k:SimpleNamespace(review_agent_feedback=review))
    target={"kind":"workflow","id":draft.draft_id,"revision":draft.revision}
    turn=asyncio.run(finish(app.state.work_assistant,ask(target=target)))
    assert turn["status"]=="completed", (turn.get("error"),turn.get("lastIssue"))
    assert turn["candidate"] and turn["verification"]["completed"]==8 and calls==[(provider,turn["turnId"])]
    assert gates==[(provider,"review_agent_feedback","bounded",False),(provider,"review_agent_feedback","bounded",True)]
    assert app.state.workflow_drafts.get(draft.draft_id).revision==draft.revision


@pytest.mark.parametrize("provider",["codex","workbuddy"])
def test_original_eight_not_optional_and_plain_answer_cannot_promote(tmp_path,provider):
    state,target,proposal=example(tmp_path)
    short=copy.deepcopy(proposal)
    short["checks"].pop()
    proposal["checks"][-1]["expected"]="Missing"
    rt=Script(provider,[{"action":"prepare","proposal":proposal},
        {"action":"tool","name":"candidate_check","arguments":{"checks":short["checks"]}},
        {"action":"prepare","proposal":short},{"action":"answer","text":"Changes saved."}])
    app=worker.Assistant(state,runtime=rt)
    result=asyncio.run(finish(app,ask(target=target)))
    assert result["status"]=="interrupted" and result["editOutcome"]=="verification_incomplete"
    assert result["verification"]["completed"]==7 and result["verification"]["total"]==8
    assert rt.calls[2][1]["material"]["diagnostic_only"] is True
    assert result["firstIssue"]["validation"]["validation_issues"][0]=={
        "code":"fixture_assertion_failed","path":"/title/en","check_index":7,"expected":"Missing","actual":"New"}
    assert result["error"]=="work_assistant_original_checks_required"
    assert not app.records.get(result["sessionId"],result["turnId"])["candidate_json"]
    assert state.workflow_drafts.get(target["id"]).revision==target["revision"]
    # An independent task must run its own checks, not inherit previous temporary tests.
    rt.steps=[{"action":"prepare","proposal":short},{"action":"complete","text":"done"}]
    next_turn=asyncio.run(finish(app,ask(target=target,request="followup")))
    assert next_turn["candidate"]["validation"]["fixture_checks"]
    assert next_turn["verification"]["completed"]==7 and not next_turn.get("applied")


def test_no_shared_30_second_limit_and_shared_input_runs_once(monkeypatch):
    now=[0.0]; calls=[]
    monkeypatch.setattr(wa,"time",SimpleNamespace(monotonic=lambda:now[0]))
    def execute(source,inputs,**kw):
        calls.append((inputs,kw["timeout_seconds"]));now[0]+=18
        return {"sum":inputs["n"],"twice":2*inputs["n"]}
    monkeypatch.setattr(wa,"execute_managed_rule",execute)
    tests=[{"kind":"rule_output_equals","path":path,"expected":value,"inputs":{"n":n}}
           for n,path,value in [(1,"/sum",1),(2,"/sum",2),(1,"/twice",2)]]
    rows=wa._checks("agent",{},{"manifest":{},"rules":"test"},tests,stop_check=lambda:60-now[0])
    assert len(rows)==3 and now[0]==36 and [c[1] for c in calls]==[30,30]


@pytest.mark.parametrize("left,reason",[(31,"rule_timeout"),(4,"task_budget_exhausted")])
def test_timeout_stops_at_original_item(monkeypatch,left,reason):
    calls=[]
    def timeout(*args,**kwargs):
        calls.append(kwargs["timeout_seconds"])
        raise wa.ManagedRuleError("fixture",code="managed_rule_timeout")
    monkeypatch.setattr(wa,"execute_managed_rule",timeout)
    spec={"kind":"rule_output_equals","path":"/a","expected":1,"inputs":{}}
    with pytest.raises(wa.RuntimeContractError,match=reason) as exc:
        wa._checks("agent",{},{"rules":"test","manifest":{}},[spec,spec],stop_check=lambda:left)
    assert calls==[min(30,left)] and exc.value.detail["validation_issues"][0]["check_index"]==0


def test_checks_still_bounded_finite_and_typed():
    wa._proposal({"edits":[],"checks":[{"kind":"field_equals","path":"/title","expected":"字"*22000}]})
    for checks,code in [([{"expected":float("nan")}],"check_invalid"),
                        ({},"proposal_invalid")]:
        with pytest.raises(wa.RuntimeContractError,match=code): wa._proposal({"edits":[],"checks":checks})
    with pytest.raises(wa.RuntimeContractError,match="check_invalid"):
        wa._checks("workflow",{}, {},[{"kind":"rule_output_equals","inputs":{},"path":"/a","expected":0}])


def test_duplicate_stop_waits_for_the_original_local_worker_cleanup():
    import threading
    entered,allow_cleanup,exited=(threading.Event() for _ in range(3))
    def local(*,stop_check):
        entered.set()
        try:
            assert allow_cleanup.wait(5)
            stop_check()
            pytest.fail("a stopped worker must not start another item")
        finally: exited.set()
    async def run():
        job=asyncio.create_task(worker.local_work(local))
        assert await asyncio.to_thread(entered.wait,5)
        for _ in range(2):
            job.cancel(); await asyncio.sleep(.01)
            assert not job.done() and not exited.is_set()
        allow_cleanup.set()
        with pytest.raises(asyncio.CancelledError):await job
        assert exited.is_set()
    asyncio.run(run())


def test_historical_diagnostics_are_projected_only_on_read(tmp_path):
    state,target,_=example(tmp_path)
    app=worker.Assistant(state,runtime=Script("codex",[{"action":"answer","text":"Historical notes"}]))
    old=asyncio.run(finish(app,ask(target=target)))
    old["lastIssue"]={"tool":"candidate_check","error":"work_assistant_proposal_invalid","unresolved":True}
    app.records.update(old)
    before=app.records.get(old["sessionId"],old["turnId"])["payload_json"]
    view=app.records.session(old["sessionId"])[0]
    assert view["editOutcome"]=="verification_incomplete" and "verification" not in view and not view.get("candidate")
    assert view["answer"]==old["answer"] and view["status"]==old["status"]
    assert app.records.get(old["sessionId"],old["turnId"])["payload_json"]==before


def torn_turn(tmp, *, phase="between_checks", expired=False, provider="workbuddy"):
    # Interrupt after a real prepare persisted its 6th boundary and before item 7
    # spawned. Capture that exact database payload, as a killed process would leave it.
    state,target,proposal=example(tmp)
    rt=Script(provider,[{"action":"prepare","proposal":proposal}])
    app=worker.Assistant(state,runtime=rt)
    rt.offline_only=True
    capture=[]; real=app.records.update
    class SimulatedPowerLoss(BaseException): pass
    def observe(turn,**kwargs):
        real(turn,**kwargs)
        v=turn.get("verification",{})
        if v.get("phase")==phase and v.get("completed")==6:
            capture.append(json.loads(app.records.get(turn["sessionId"],turn["turnId"])["payload_json"]))
            raise SimulatedPowerLoss()
    app.records.update=observe
    with pytest.raises(SimulatedPowerLoss): asyncio.run(finish(app,ask(target=target)))
    assert len(capture)==1
    old=capture[0]
    if expired: old["verification"]["budgetEndsAt"]=1
    with state.store._connect() as db:
        db.execute("UPDATE work_assistant_turns SET status='running',candidate_json=NULL,payload_json=? WHERE turn_id=?",
                   (json.dumps(old),old["turnId"]))
    new=worker.Assistant(state,runtime=Script(provider,[]))
    new.records.recover()
    return state,target,new,old


@pytest.mark.parametrize("provider",["codex","workbuddy"])
def test_checked_prefix_resumes_only_remaining_items_without_sdk_and_deduplicates(tmp_path,monkeypatch,provider):
    state,target,app,old=torn_turn(tmp_path,provider=provider)
    old_binding=old["verification"]["binding"]
    compared=[]; compare=wa._compare
    def count(*args):
        compared.append(args[-1]);return compare(*args)
    monkeypatch.setattr(wa,"_compare",count)
    request=ask("继续",target=target,request="resume",resumeTurnId=old["turnId"])
    done=asyncio.run(finish(app,request))
    assert done["status"]=="completed" and done["editOutcome"]=="candidate_ready" and compared==[6,7]
    assert done["verification"]["binding"]==old_binding and done["verification"]["budgetEndsAt"]==old["verification"]["budgetEndsAt"]
    assert not app.runtime.calls and app.start(request)["turnId"]==done["turnId"]
    with pytest.raises(ValueError,match="already_resumed"):
        app.start(ask(target=target,request="other",resumeTurnId=old["turnId"]))
    assert state.workflow_drafts.get(target["id"]).revision==target["revision"]


@pytest.mark.parametrize("phase,expired",[("checking",False),("between_checks",True)])
def test_no_resume_for_unknown_worker_or_expired_task(tmp_path,phase,expired):
    _,target,app,old=torn_turn(tmp_path,phase=phase,expired=expired)
    assert not app.records.session(old["sessionId"])[0]["resumable"]
    with pytest.raises(ValueError,match="not_resumable"):
        app.start(ask(target=target,request="resume",resumeTurnId=old["turnId"]))
    assert not app.runtime.calls


def test_restored_fixture_receipt_does_not_repeat_worker_or_skip_a_later_assertion(tmp_path,monkeypatch):
    from tests.test_work_assistant_candidates import agent_service,create_agent
    svc,store,_=agent_service(tmp_path)
    draft=create_agent(svc)
    state=SimpleNamespace(agent_lifecycle=svc,store=store,settings=svc.settings)
    obj={"kind":"agent","id":draft["draft_id"],"revision":draft["revision"]}
    checks=[{"kind":"rule_output_equals","path":"/value","inputs":{"n":3},"expected":n} for n in (3,4)]
    prop={"edits":[{"op":"replace","path":"/rules","value":"def evaluate(inputs):\n    return {'value': inputs['n']}\n"}],"checks":checks}
    once=[]; execute=wa.execute_managed_rule
    def observed(*a,**kw):once.append(1);return execute(*a,**kw)
    monkeypatch.setattr(wa,"execute_managed_rule",observed)
    rt=Script("codex",[{"action":"prepare","proposal":prop}])
    rt.offline_only=True
    app=worker.Assistant(state,runtime=rt);save=app.records.update
    class Crash(BaseException):pass
    def interrupt(turn,**kw):
        save(turn,**kw)
        v=turn.get("verification",{})
        if v.get("phase")=="between_checks" and v.get("completed")==1:raise Crash()
    app.records.update=interrupt
    with pytest.raises(Crash):asyncio.run(finish(app,ask(target=obj)))
    service=worker.Assistant(state,runtime=Script("workbuddy",[]));service.records.recover()
    old=service.records.session("sess")[0]
    result=asyncio.run(finish(service,ask(target=obj,request="resume",resumeTurnId=old["turnId"])))
    assert result["error"]=="work_assistant_candidate_check_failed" and not result.get("candidate")
    issue=result["lastIssue"]["validation"]["validation_issues"][0]
    assert (issue["check_index"],issue["expected"],issue["actual"])==(1,4,3)
    assert once==[1] and not service.runtime.calls and len(rt.calls)==1


@pytest.mark.parametrize("fault",["validator","proposal","revision","cleanup","cursor"])
def test_changed_or_unclean_checkpoint_fails_closed(tmp_path,monkeypatch,fault):
    state,target,app,old=torn_turn(tmp_path)
    if fault=="validator":
        monkeypatch.setattr(wa,"_validator_binding",lambda:"different")
    elif fault=="proposal":
        task=WorkTask(state,old["sessionId"],target)
        task.put(old["turnId"]+"-"+old["verification"]["proposalDigest"]+".json",{})
    elif fault=="revision":
        wa.apply(state,target,wa.prepare(state,target,{"edits":[{"op":"replace","path":"/title/en","value":"other revision"}]}))
    elif fault=="cursor":
        parent=json.loads(app.records.get(old["sessionId"],old["turnId"])["payload_json"])
        parent["verification"]["completed"]=8
        app.records.update(parent)
    else:
        state.sdk_manager=SimpleNamespace(workbuddy=SimpleNamespace(supervisor=SimpleNamespace(pending=lambda:[{"status":"cleanup_pending"}])))
    result=asyncio.run(finish(app,ask(target=target,request="resume",resumeTurnId=old["turnId"])))
    assert result["status"]=="failed" and not result.get("candidate") and not app.runtime.calls
    assert not app.records.get(result["sessionId"],result["turnId"])["candidate_json"]
