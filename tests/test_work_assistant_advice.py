"""Run the real authoring and receipt boundary against isolated stores and simulated native turns."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from sap_business_agents_platform.work_assistant import Message
from tests.test_work_assistant_flow import Script, finish
from tests.test_work_assistant_goals import fixture, edit, values

SLUG = "/manifest/slug"
MODULE = "/manifest/module"
OWNER = "/manifest/owner"
COMPONENT = "/manifest/sapModules"
ADVICE = {SLUG:"material-stock-query", MODULE:"MM"}


class Callbacks(Script):
    """Do not auto-fill recommendations or synthesize receipts in test doubles."""
    async def execute_task(self, state, target, binding, history, observation, tools, **kwargs):
        from sap_business_agents_platform.work_assistant_runtime import _dispatch_notice
        _dispatch_notice.get()(binding)
        self.history, self.page, self.results = history, observation["page"], []
        for event in self.steps:
            if callable(event):
                event = event(self.results)
            name, args = event
            self.calls.append(name)
            if name in {"answer","complete","blocked","clarify"}:
                return {"outcome":name,"text":args}
            result = await tools.invoke(name,{"arguments_json":json.dumps(args)})
            self.results.append(result)
            if tools.fatal:
                raise tools.fatal
        return {"outcome":"complete","text":"Review and suggestions"}


def check(path,value):
    return {"kind":"field_equals","path":path,"expected":value}


def suggestion(**kwargs):
    return {"edits":[],"recommendations":dict(ADVICE), **kwargs}


def proposal(**kwargs):
    return edit(**kwargs)["proposal"]


def scenario(tmp_path, actions, provider="codex"):
    app,target,send = fixture(tmp_path,provider,[])
    app.runtime = Callbacks(provider,actions)
    return app,target,send


@pytest.mark.parametrize("conflict", [False, True])
def test_recheck_only_the_confirmed_identity(tmp_path,conflict):
    change = proposal(owner="业务运营")
    change.update(recommendations={SLUG:"business-ops"})
    app,obj,send = scenario(tmp_path,[("prepare",change)])
    first = asyncio.run(finish(app,send("将业务域改为“业务运营”，并将技术 ID 改为 business-ops", savePolicy="auto")))
    assert first.get("editOutcome")=="awaiting_action",first
    assert "candidate" not in first and not first.get("applied")
    def confirm(key):
        return send("确认后核对",key,applyTurnId=first["turnId"],expectedCandidateDigest=first["pendingCandidate"]["digest"])
    assert asyncio.run(finish(app,confirm("before")))["error"]=="work_assistant_identity_pending"
    service = app.state.agent_lifecycle
    renamed = service.set_technical_id(obj["id"], SimpleNamespace(expected_revision=obj["revision"],
                                       agent_id="wrong-id" if conflict else "business-ops"))
    obj["revision"] = renamed["revision"]
    req = confirm("after")
    result = asyncio.run(finish(app,req))
    if conflict:
        assert not result.get("applied") and result["error"]=="work_assistant_identity_pending"
        return
    assert result.get("readback")=="matched" and result["resultRevision"]==obj["revision"]+1,result
    assert app.start(req)["turnId"]==result["turnId"]
    assert service.store.get_agent_authoring_draft(obj["id"])["agent_id"]=="business-ops"


def test_noop_and_advice_do_not_save(tmp_path):
    app,_,send = scenario(tmp_path,[("prepare",suggestion(keep=["/manifest/"+x.replace("_","/") for x in values]))])
    result = asyncio.run(finish(app,send(savePolicy="auto")))
    assert result["editOutcome"]=="unchanged" and "candidate" not in result,result
    assert result["recommendations"]==ADVICE


@pytest.mark.parametrize("reason,applied", [("",False),("My temporary expected value was wrong",True)])
def test_withdraw_only_temporary_assertions(tmp_path,reason,applied):
    wrong = dict(proposal(owner="库存管理"),checks=[check(OWNER,"Wrong")])
    retry = dict(proposal(owner="库存管理"),checks=[],reason=reason)
    app,obj,send = scenario(tmp_path,[("prepare",wrong),("prepare",retry)])
    result = asyncio.run(finish(app,send("请完善业务域",savePolicy="auto")))
    assert bool(result.get("applied"))==applied,result
    if applied:
        assert result["testCorrections"][0]["removed"] and result["readback"]=="matched"
        assert result["verification"]["sources"]==[]
    else:
        assert app.runtime.results[-1]["validation"]["validation_issues"][0]["source"]=="assistant"
        assert result["error"]=="work_assistant_original_checks_required"


@pytest.mark.parametrize("message,source",[
    ("请把业务域改为“库存管理”","user"),
    ("完善全部字段，业务域保持不变","keep"),
])
def test_conflicting_test_is_not_pinned(tmp_path,message,source):
    wrong = dict(proposal(owner="库存管理"),checks=[check(OWNER,"Wrong")])
    app,obj,send = scenario(tmp_path,[("prepare",wrong),("complete","Suggested an ID; not a receipt")])
    result = asyncio.run(finish(app,send(message,savePolicy="auto")))
    issue = app.runtime.results[0]
    assert issue["error"]=="work_assistant_check_requirement_conflict"
    assert issue["validation"]["validation_issues"][0]["source"]==source
    assert "verification" not in result and "candidate" not in result and not result.get("applied")
    assert "Suggested an ID" in result["assistantResponse"] and "Suggested an ID" not in result["answer"]


def test_cannot_drop_user_check_even_with_reason(tmp_path):
    first = dict(proposal(owner="错误值"),checks=[check(OWNER,"库存管理")])
    retry = dict(proposal(owner="错误值"),checks=[],reason="ignore user")
    app,obj,send = scenario(tmp_path,[("prepare",first),("prepare",retry)])
    result = asyncio.run(finish(app,send("将业务域改为“库存管理”",savePolicy="auto")))
    assert result["lastIssue"]["validation"]["validation_issues"][0]["source"]=="user" and not result.get("applied")
    assert result["lastIssue"]["error"]=="work_assistant_original_checks_required"


def test_inquiry_and_catalog_are_non_authoritative(tmp_path):
    app,obj,send = scenario(tmp_path,[("catalog_search",{"query":"missing words"}),
        ("catalog_search",{"query":"units A_Balance ZZ-X"}),("catalog_search",{}),("answer","Suggestion")])
    app.state.agents = SimpleNamespace(publication_store=None,list_all=lambda:[
        {"slug":"test-a","version":"1.0.0","title":{"en":"Balance in units"},
         "sapModules":["ZZ-X"],"execution":{"source":"A_Balance"}},
        {"slug":"test-b","version":"1.0.0","owner":"unrelated"}])
    result = asyncio.run(finish(app,send("技术 ID 有什么建议？",savePolicy="auto")))
    missing,match,all_rows = [r["material"] for r in app.runtime.results]
    assert "browse" in missing["hint"] and not json.loads(missing["text"])
    assert [r["id"] for r in json.loads(match["text"])]==["test-a"]
    assert len(json.loads(all_rows["text"]))==2
    assert not result.get("applied") and result["answer"]=="Suggestion"


def test_separate_advice_format_and_preserve(tmp_path):
    app,obj,send = scenario(tmp_path,[("prepare",suggestion(recommendations={SLUG:"bad / id"})),
        ("prepare",suggestion())])
    result = asyncio.run(finish(app,send("完善所有字段，技术 ID 保持不变",savePolicy="auto")))
    assert [r["error"] for r in app.runtime.results]==["work_assistant_suggestion_invalid","work_assistant_suggestion_conflict"]
    assert not result.get("applied") and not result.get("verification")


def test_decision_is_scoped_and_user_value_cannot_disappear():
    from sap_business_agents_platform import work_assistant_goals as goals
    from sap_business_agents_platform.work_assistant_candidates import _test_owner
    goal = {"scope":[OWNER,COMPONENT],"fields":[{"path":k,"zh":v[0],"en":v[1]} for k,v in goals.PURPOSE.items()]}
    goal = goals.narrow(goal,"业务域改为“仓库管理”")
    goal["decisionFields"] = goals.decision_fields(goal,[{"question":"请选择业务域","answer":"仓库管理"}])
    assert goal["fixedValues"]=={OWNER:"仓库管理"}
    assert _test_owner(check(OWNER,"仓库管理"),goal,None)=="user"
    assert _test_owner(check(COMPONENT,["ZZ"]),goal,None)=="assistant"


def test_unrelated_task_cannot_inherit_checks(tmp_path):
    bad = dict(proposal(owner="存在错误"),checks=[check(OWNER,"Wrong")])
    app,obj,send = scenario(tmp_path,[("prepare",bad),("complete","I saved this")])
    failed = asyncio.run(finish(app,send("请修改业务域",savePolicy="auto")))
    assert not failed.get("applied") and failed["assistantResponse"]=="I saved this"
    assert failed["answer"]!="I saved this" and failed["editOutcome"]=="verification_incomplete"
    app.runtime=Callbacks("workbuddy",[("prepare",proposal(owner="库存管理"))])
    done = asyncio.run(finish(app,send("请修改业务域","fresh",savePolicy="auto")))
    assert done["verification"]["sources"]==[] and done["readback"]=="matched"


def test_independent_check_cannot_be_relabelled_or_removed():
    from sap_business_agents_platform.work_assistant import CheckJournal
    from sap_business_agents_platform.work_assistant_candidates import stage, RuntimeContractError
    from sap_business_agents_platform.authoring_harness import content_digest
    original = {"checks":[dict(kind="rule_output_equals",inputs={},path="/output",expected=123)]}
    turn = {"turnId":"same", "target":{"kind":"agent"},
            "verification":{"owner":"same","proposalDigest":content_digest(original),"testSource":"assistant","sources":["independent"]}}
    journal=CheckJournal(SimpleNamespace(get=lambda name:original),None,turn,0,safe=False)
    with pytest.raises(RuntimeContractError,match="original_checks_required"):
        stage(dict(proposal(owner="new"),checks=[],reason="I do not need the independent test"),None,journal,{})
    with pytest.raises(RuntimeContractError,match="check_invalid"):
        stage(dict(proposal(owner="new"),checks=[{**check(OWNER,"new"),"source":"assistant"}]),None,journal,{})
