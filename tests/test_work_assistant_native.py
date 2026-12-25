"""Native deliveries use disposable stores only: no live model, SAP or draft."""
import asyncio
import copy
import json
import time

import pytest

from sap_business_agents_platform.work_assistant import Assistant
from sap_business_agents_platform import work_assistant_runtime as runtime
from tests.test_work_assistant_flow import Script, ask, finish
from tests.test_work_assistant_goals import edit, fixture, values
from tests.test_work_assistant_verification import example


@pytest.mark.parametrize("provider", ["codex", "workbuddy"])
def test_auto_only_once_and_reconcile_disconnected_write(tmp_path, monkeypatch, provider):
    state, target, proposal = example(tmp_path)
    service = Assistant(state,runtime=Script(provider,[{"action":"prepare","proposal":proposal}]))
    real_apply = service.candidates.apply
    attempts = []

    def lost(*args):
        attempts.append(real_apply(*args))
        raise ConnectionResetError

    monkeypatch.setattr(service.candidates,"apply",lost)
    request = ask("Update the English title",target=target,savePolicy="auto")
    turn = asyncio.run(finish(service, request))
    assert turn["applied"] and turn["readback"]=="matched" and turn["reconciled"]
    assert service.start(request)["turnId"] == turn["turnId"] and len(attempts)==1
    assert turn["resultRevision"] == target["revision"]+1
    assert [e["kind"] for e in turn["progressEvents"]][-3:]==["saving","readback","end"]
    assert state.workflow_drafts.get(target["id"]).workflow["title"]["en"] == "New"
    # Crash after business CAS, before closing the assistant record.
    service.records.update({**turn,"status":"running","progress":"saving_revision","applied":False,"resultRevision":None})
    service.records.recover()
    restored=service.records.session("sess")[-1]
    assert restored["resultRevision"]==turn["resultRevision"] and restored["applied"] and len(attempts)==1


@pytest.mark.parametrize("provider", ["codex","workbuddy"])
def test_sample_question_corrected_incrementally_without_deleting_checks(tmp_path, provider):
    initial = edit(title_zh="示例库存有多少？",title_en="How much inventory?")
    initial["proposal"]["checks"]=[{"kind":"field_equals","path":x["path"],"expected":x["value"]}
                                    for x in initial["proposal"]["edits"]]
    def fix(actual):
        assert all(x["status"]=="changed" for x in actual["review"]["items"][:2])
        assert len([x for x in actual["review"]["advice"] if x.startswith("question_as_name:")])==2
        proposal = edit(**values)["proposal"]
        proposal.update(base=actual["actual"]["digest"],reason="A query is not a reusable name")
        return {"action":"prepare","proposal":proposal}
    service, target, send = fixture(tmp_path,provider,[initial,fix])
    req=send(savePolicy="auto")
    result=asyncio.run(finish(service,req))
    assert result["readback"]=="matched" and result["resultRevision"]==target["revision"]+1
    assert len(result["testCorrections"])==1 and result["verification"]["completed"]==2
    assert len(result["coverage"]["items"])==8 and result["coverage"]["issues"]==[]
    assert result["usage"]["calls"]==1 and result["usage"]["tools"]==2
    events=result["progressEvents"]
    assert [e["seq"] for e in events]==sorted({e["seq"] for e in events})
    assert [e["kind"] for e in events if e["kind"] in {"candidate","verification"}]==["candidate","verification"]*2
    assert any(e["kind"]=="verification" and e["state"]=="attention" for e in events)
    assert any(e.get("completed")==e.get("total")==2 and e["state"]=="done" for e in events)
    assert all(set(e)<={"kind","state","operation","seq","at","completed","total"} for e in events)
    assert service.records.session(req.sessionId)[-1]["progressEvents"]==events
    assert service.start(req)["turnId"]==result["turnId"]
    saved = service.state.store.get_agent_authoring_revision(target["id"],result["resultRevision"])
    assert saved["package"]["manifest"]["title"]=={"zh":values["title_zh"],"en":values["title_en"]}


@pytest.mark.parametrize("message",["解释上次修改的原因","如何修改中文名称？","请修改中文名称，暂不保存",
                                   "Give suggestions for how to edit the name", "只生成修改方案"])
def test_user_message_not_permission_to_write(tmp_path,message):
    service,target,send=fixture(tmp_path,"codex",[edit(title_zh="现有库存")])
    turn=asyncio.run(finish(service,send(message,savePolicy="auto")))
    assert not turn.get("autoApply") and not turn.get("applied")
    assert service.state.store.get_agent_authoring_draft(target["id"])["revision"]==target["revision"]


@pytest.mark.parametrize("mode",["dirty","partial","separate","wrong_value","blocked","clarify","page","cleanup"])
def test_incomplete_or_unsafe_never_writes(tmp_path,mode):
    msg="修改中文名称"
    if mode=="wrong_value": msg="中文名称改为“原料库存”"
    if mode=="separate": msg="修改技术 ID"
    if mode=="partial": msg="完善所有字段"
    steps=[edit(title_zh="当前库存")]
    if mode in ("clarify","blocked"):
        steps.append({"action":mode,"text":"Which business domain?"})
    service,target,send=fixture(tmp_path,"workbuddy",steps)
    if mode=="cleanup":
        from contextlib import asynccontextmanager
        @asynccontextmanager
        async def fail(*_):
            yield time.monotonic()+60
            raise RuntimeError("runtime_cleanup_incomplete")
        service.runtime.work_scope=fail
    req=send(msg,savePolicy="auto",pageGuard=mode=="page")
    req.pageContext.hasLocalChanges=mode=="dirty"
    turn=asyncio.run(finish(service,req))
    assert not turn.get("applied")
    assert service.state.store.get_agent_authoring_draft(target["id"])["revision"]==target["revision"]
    if mode=="page":
        assert turn["autoApply"] and turn["candidate"]
    else:
        assert not turn.get("candidate")
    if mode=="clarify":
        assert turn["editOutcome"]=="awaiting_input" and turn["pendingCandidate"]


def test_assistant_cannot_replace_explicit_check_or_drop_independent_rule(tmp_path):
    state,target,proposal=example(tmp_path)
    wrong=copy.deepcopy(proposal)
    wrong["checks"][0]["expected"]="Not New"
    wrong["checks"][0]["kind"]="rule_output_equals"
    wrong["checks"][0]["inputs"]={}
    from sap_business_agents_platform.work_assistant import CheckJournal
    journal=CheckJournal(None,None,{"turnId":"t"},0,safe=False)
    journal.correction={"protected":set()}
    journal.tests=proposal["checks"]
    assert not journal.can_correct(wrong["checks"],proposal)
    journal.correction={"protected":{"/title/en"}}
    assert not journal.can_correct([{**proposal["checks"][0],"expected":"Original"}],proposal)


def test_different_proposals_with_same_gaps_can_continue(tmp_path):
    service,target,send=fixture(tmp_path,"codex",[edit(title_zh=s) for s in ("库存多少？","有多少库存？","第三次？")])
    turn=asyncio.run(finish(service,send(savePolicy="auto")))
    assert turn.get("error")!="work_repeated_step_without_progress" and not turn.get("applied")
    assert turn["usage"]["tools"]==3 and turn["pendingCandidate"]


def test_call_identity_and_malformed_arguments_never_execute_twice():
    calls=[]
    async def call(name,data):
        calls.append(data)
        return {"ok":True}
    async def scenario():
        tools=runtime.NativeTools({"read":"test"},call)
        for args in ("[]",'{"x":1,"x":2}', '{"x":NaN}'):
            assert not (await tools.invoke("read",{"arguments_json":args}))["ok"]
        for value in (1,1,2):
            result=await tools.invoke("read",{"arguments_json":json.dumps({"v":value})},call_id="same")
            assert result["ok"]==(value==1)
        assert calls==[{"v":1}]
    asyncio.run(scenario())
