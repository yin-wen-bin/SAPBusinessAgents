"""Exercises the shared draft boundaries; never connects to SAP or a model."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

from sap_business_agents_platform.agent_lifecycle import AgentLifecycleError
from sap_business_agents_platform.models import RunStatus
from sap_business_agents_platform.workflow_factory import WorkflowDraftService, workflow_digest
from tests.test_codex_trial_review import setup, result, submit
from tests.test_work_assistant_goals import fixture, edit
from tests.test_work_assistant_flow import finish


@pytest.mark.parametrize("provider", ["codex", "workbuddy"])
def test_finish_without_keyword_and_opt_in_partial(tmp_path, provider):
    app, target, send = fixture(tmp_path, provider, [edit(title_zh="库存汇总")])
    t = asyncio.run(finish(app, send("中文名称用库存汇总", savePolicy="auto")))
    assert t.get("applied") and t["readback"] == "matched", t
    app, target, send = fixture(tmp_path / "partial", provider, [edit(title_zh="库存汇总")])
    p = asyncio.run(finish(app, send(savePolicy="auto")))
    assert not p.get("applied") and p.get("canSaveIncomplete"), p
    inputs = dict(applyTurnId=p["turnId"], expectedCandidateDigest=p["pendingCandidate"]["digest"])
    denied = asyncio.run(finish(app, send("保存", "no", **inputs)))
    assert not denied.get("applied")
    request = send("存为待完善草稿", "yes", **inputs, saveIncomplete=True)
    saved = asyncio.run(finish(app, request))
    assert saved.get("savedIncomplete") and saved.get("applied") and saved.get("remainingIssues"), saved
    assert app.start(request)["turnId"] == saved["turnId"]
    assert app.state.store.get_agent_authoring_draft(target["id"])["revision"] == target["revision"] + 1


def test_preview_preserves_verified_candidate_without_writing(tmp_path):
    app, target, send = fixture(tmp_path, "workbuddy", [edit(title_zh="库存汇总"),
                                                        {"action":"answer", "text":"仅供预览"}])
    t = asyncio.run(finish(app, send("修改中文名称，暂不保存", savePolicy="auto")))
    assert t.get("candidate") and not t.get("applied"), t
    assert app.state.store.get_agent_authoring_draft(target["id"])["revision"] == target["revision"]


def test_debug_cannot_replace_trial(tmp_path):
    async def scenario():
        service, did = await setup(tmp_path, [])
        original = service.get_draft(did)
        args = dict(input_value={"company":"1710"}, expected_revision=original["revision"])
        offline = await service.live_validate(did, purpose="offline", **args)
        assert offline["checked"] == ["input"] and len(service.coordinator.calls) == 1
        with pytest.raises(AgentLifecycleError, match="Confirm"):
            await service.live_validate(did, purpose="debug", **args)
        args.update(request_id="debug-request-123456", purpose="debug", confirm_debug=True)
        live = await service.live_validate(did, **args)
        assert not live["eligible_for_review"] and live["verdict"] == "NOT_TESTED"
        assert (await service.live_validate(did, **args))["run_id"] == live["run_id"]
        after = service.get_draft(did)
        assert len(service.coordinator.calls) == 2 and after["debug"]["status"] == "completed"
        assert after["trial"]["run_id"] == original["trial"]["run_id"] != live["run_id"]
        with pytest.raises(KeyError):
            service.store.get_agent_validation_attempt(did, live["run_id"])
    asyncio.run(scenario())


def test_review_save_without_replay(tmp_path):
    async def scenario():
        edits = [{"op":"replace","path":"/manifest/execution/inputSchema/properties/company/title/zh","value":"公司代码"}]
        service, did = await setup(tmp_path, [result("proposal", edits=edits)])
        _, proposal = await submit(service, did)
        assert proposal["trial_review"].get("save_only"), proposal["trial_review"]
        _, saved = await submit(service, did, "save")
        assert saved["revision"] == proposal["revision"] + 1, saved["conversation"][-1]
        assert len(service.coordinator.calls) == 1 and len(service.runtime.calls) == 1
        assert not service.store.pending_confirmed_trial_reviews()
    asyncio.run(scenario())


@pytest.mark.parametrize("status", [RunStatus.cancelled, RunStatus.failed])
def test_monitor_does_not_resubmit(status):
    service = object.__new__(WorkflowDraftService)
    d = NS(validation_run_id="one", validation={}, revision=1, composition={}, workflow={})
    record = NS(status=status, error={"code":"original"})
    service.store = NS(get_run=lambda _:record, get_workflow_draft=lambda _:d)
    emitted = []
    service._finalize_validation_report = lambda *x: emitted.append(x)
    asyncio.run(service._monitor_validation("test", "one", {}, repair_attempt=0))
    assert d.validation["error"] == record.error and emitted == [(d, record)]
    assert d.revision == 1


def test_layout_change_preserves_bound_result_only():
    service = object.__new__(WorkflowDraftService)
    old = {"nodes":[{"id":"a","position":{"x":0}}]}
    base = workflow_digest(old)
    state = {"accepted_design":{"revision":1,"workflow_hash":base}}
    d = NS(workflow=old, validation={"valid":True,"workflow_hash":base}, revision=1,
           validation_run_id="test", composition={"conversation":state})
    new = deepcopy(old)
    new["nodes"][0]["position"]["x"] = 1
    service._replace_design(d, new)
    assert state["accepted_design"]["revision"] == 2 and d.validation["original_workflow_hash"] == base
    assert d.validation["workflow_hash"] == workflow_digest(new)
    service._replace_design(d, {**new,"connections":[{"from":"a","to":"b"}]})
    assert not d.validation["valid"] and not d.validation_run_id

def test_direct_details_must_match_real_read_and_display():
    from sap_business_agents_platform.authoring_checks import candidate_business_output_issues, trial_business_output_summary
    from sap_business_agents_platform.deterministic_evidence import bind_read
    from tests.test_authoring_business_output import _manifest
    m = _manifest(business_field=True)
    execution = m["execution"]
    execution["steps"][0]["readOnly"] = True
    execution["outputSchema"]["properties"]["records"]["items"]["properties"] = {"item":{"type":"string"}}
    assert candidate_business_output_issues(m)
    execution["outputMapping"] = {"records":"{{steps.read.output.data.results}}"}
    assert not candidate_business_output_issues(m)
    data = [{"item":"sample"}]
    output = bind_read({"data":{"results":data}}, run_id="sim", step_id="read", call_id="test", plan={})
    result = NS(run_id="sim", workflow_output={"records":data}, rule_results=[],
                evidence=[dict(step_id="read", call_id="test", source="sap_read", payload=output)],
                presentation={"blocks":[{"rows":data}]})
    assert trial_business_output_summary(result, m)["business_output_available"]
    result.workflow_output["records"] = [{"item":"wrong"}]
    assert not trial_business_output_summary(result, m)["business_output_available"]
    result.workflow_output["records"] = data
    result.run_id = "unowned"
    assert not trial_business_output_summary(result, m)["business_output_available"]


def test_reconcile_requires_confirmation_bound_to_exact_graph(monkeypatch):
    from sap_business_agents_platform.workflow_factory import WorkflowDraftError
    from sap_business_agents_platform import workflow_factory as module
    old = {"id":"draft","nodes":[{"id":"manual"}]}
    new = {"id":"draft","nodes":[{"id":"changed"}]}
    d = NS(draft_id="wf", revision=4, composition={}, workflow=deepcopy(old))
    service = object.__new__(WorkflowDraftService)
    service.agents = {}
    service.store = NS(save_workflow_draft=lambda *a,**kw:None)
    service._write_draft = lambda *_: None
    monkeypatch.setattr(module, "compile_workflow_proposal", lambda **kw: (deepcopy(new),{}))
    def attempt(token):
        return service._apply_compiled_proposal(d, proposal={}, catalog={}, provider_id="codex", confirm_replacement=token)
    with pytest.raises(WorkflowDraftError) as first:
        attempt("")
    assert d.workflow == old and first.value.code == "workflow_reconcile_confirmation_required"
    new["nodes"][0]["id"] = "different"
    with pytest.raises(WorkflowDraftError) as second:
        attempt(first.value.detail["confirmation"])
    assert d.workflow == old and d.revision == 4
    changed = attempt(second.value.detail["confirmation"])
    assert changed.revision == 5 and changed.workflow == new


def test_compatible_schema_annotations_and_direction():
    from sap_business_agents_platform.agent_lifecycle import _breaking_schema_change as breaks
    before = {"type":"object","properties":{"id":{"type":"string","title":"Label"}}}
    new = deepcopy(before)
    new["properties"]["id"]["title"] = "New name"
    assert not breaks(before, new)
    new["required"] = ["id"]
    assert breaks(before, new) and not breaks(before, new, output=True)
    assert breaks(new, before, output=True)

@pytest.mark.parametrize("linked", [True, False])
def test_recover_validation_does_not_dispatch_again(tmp_path, linked):
    from tests.test_workflow_draft_boundary import service, _p2p_ap_workflow
    from sap_business_agents_platform.models import RunCreate
    factory = service(tmp_path)
    draft = factory.create({"zh":"测试","en":"Test"}, {}, _p2p_ap_workflow())
    draft.validation.update(dispatch_pending=True, request_id="test-dispatch",
                            expectations=[{"output":"payment_status","operator":"exists"}])
    factory.store.save_workflow_draft(draft)
    if linked:
        factory.store.create_run("original", RunCreate(mode="workflow", workflowId=draft.workflow["id"], input={}))
        factory.store.save_workflow_snapshot("original", draft.workflow, draft_id=draft.draft_id, revision=draft.revision)
    factory.assistant.recover()
    after = factory.get(draft.draft_id)
    assert "dispatch_pending" not in after.validation
    assert after.validation_run_id == ("original" if linked else None)
    assert after.validation["expectations"] == draft.validation["expectations"]
    assert after.validation["phase"] == ("queued" if linked else "completed")
    if not linked:
        assert after.validation["verdict"] == "blocked"
