"""Single-submit free queries: real broker, store, cleanup and controllers; no SAP or model."""
import asyncio
import copy
import json
import os
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sap_business_agents_platform.config import Settings
from sap_business_agents_platform.database import RunStore
from sap_business_agents_platform.harness import HarnessToolBroker
from sap_business_agents_platform.models import RunCreate, RunMode, RuntimeSnapshot, RunStatus
from sap_business_agents_platform.runtime_contract import RuntimeContractError, cleanup_binding
from sap_business_agents_platform.runtime_report_contract import DELIVERY, digest
from sap_business_agents_platform.runtime_report_delivery import bound_payload, executed_reads


FINAL = {"status": "completed", "missing_evidence": []}
GAPS = {"status": "inconclusive", "missing_evidence": ["business_definition_missing"]}


def case(tmp_path, provider="codex", *, run="run_fixture", query="Storage locations for fixture material?", opened=True):
    settings = Settings(repository_root=tmp_path, data_root=tmp_path/"data", draft_root=tmp_path/"drafts",
                        skillhub_root=tmp_path/"skills", internal_api_url="http://127.0.0.1:1")
    store = RunStore(settings.database_path)
    binding = RuntimeSnapshot(provider_id=provider, sdk_id="fixture", model="offline", reasoning_effort="low",
                              configuration_digest="fixture")
    store.create_run(run, RunCreate(mode=RunMode.free_query, query=query), runtime=binding)
    broker = HarnessToolBroker(settings, store, SimpleNamespace(), SimpleNamespace(list_all_approved_skills=lambda: []))
    if opened:
        store.update_harness_state(run, {"terminal_protocol": 2, "report_delivery_protocol": DELIVERY})
        token = broker.open_session(run)
    else:
        token = None
    return broker, store, run, token


def seed(broker, run, *, value="A", complete=True):
    plan = {"service_name": "FIXTURE_SRV", "entity_set": "Stock", "odata_version": "2.0", "http_method": "GET"}
    raw = {"ok": True, "source_complete": complete, "data": {"results": [{"Plant": value}]},
           "step_results": {"first": {"requests": [{**plan, "http_status": 200}]}}}
    ref = broker._save_evidence(run, "sap_live", raw)
    broker.store.begin_harness_tool_call(call_id="read_" + value, run_id=run, tool_name="sap_query_execute",
        request_hash=digest(plan | {"where": value}), safe_input={"plan": plan})
    broker.store.complete_harness_tool_call("read_" + value, status="completed", evidence_ref=ref,
        output={"ok": True, "source_type": "sap_live", "claim_scope": "customer_business_fact",
                "source_complete": complete, "row_count": 1, "evidence_ref": ref})
    return ref


def body(ref=None):
    return {"title": {"en": "Fixture stock", "zh": "离线库存"},
            "blocks": [{"type": "notice", "text": {"en": "Fixture", "zh": "测试"},
                        "claim_scope": "customer_business_fact" if ref else "diagnostic",
                        "evidence_refs": [ref] if ref else []}]}


def submit(broker, run, token, args):
    return asyncio.run(broker.handle(run, token, "sap_final_report_validate", copy.deepcopy(args)))


def diagnosis(store, run, outcome):
    return (outcome.stop_reason, outcome.missing_evidence, outcome.runtime_failure,
            [(c["tool_name"], (c.get("output") or {}).get("code"), (c.get("output") or {}).get("validation_issues"))
             for c in store.list_harness_tool_calls(run) if c["status"] == "failed"])


def test_preview_is_not_a_submission_and_conflicting_or_late_calls_cannot_replace_final(tmp_path):
    broker, store, run, token = case(tmp_path)
    chosen, other = seed(broker, run), seed(broker, run, value="B")
    preview = submit(broker, run, token, {"report": body(other)})
    assert preview["ok"] and preview["report_preview"] and "control" not in preview
    assert not store.get_harness_state(run).get("terminal_handoff_elapsed_deadline")
    with pytest.raises(RuntimeContractError):
        bound_payload(broker, run)
    args = {"tool_call_id": "finish", "report": body(chosen), "delivery": GAPS}
    final = submit(broker, run, token, args)
    assert final["control"] == "report_submitted" and "validated_report" not in final
    assert submit(broker, run, token, args) == {**final, "idempotent_replay": True}
    assert submit(broker, run, token, dict(args, delivery=FINAL))["code"] == "harness_tool_call_conflict"
    assert submit(broker, run, token, dict(args, tool_call_id="late"))["code"] == "report_already_submitted"
    assert not asyncio.run(broker.handle(run, token, "request_query_clarification", {"question": "Late?"}))["ok"]
    payload = bound_payload(broker, run)
    assert payload["status"] == "inconclusive" and payload["missing_evidence"] == GAPS["missing_evidence"]
    assert payload["evidence_refs"] == [chosen] and len(payload["executed_plans"]) == 1
    assert payload["executed_plans"][0]["evidence_ref"] == chosen


@pytest.mark.parametrize("fault", ["foreign", "digest", "missing_read", "not_get", "cancel", "waiting", "cleanup", "bad_gap", "inflight"])
def test_rejects_invalid_submissions(tmp_path, fault):
    broker, store, run, token = case(tmp_path)
    ref = seed(broker,run)
    if fault == "foreign": ref = "ev_" + "0"*24
    if fault == "digest":
        (broker.settings.data_root/"harness"/run/"evidence"/(ref+".json")).write_text("{}")
    if fault in {"not_get", "missing_read"}:
        with store._connect() as db:
            if fault == "missing_read":
                db.execute("UPDATE harness_tool_calls SET evidence_ref=NULL WHERE call_id='read_A'")
            else:
                db.execute("UPDATE harness_tool_calls SET safe_input_json=json_set(safe_input_json,'$.plan.http_method','POST') WHERE call_id='read_A'")
    if fault == "cancel": store.update_run(run, cancel_requested=True)
    if fault == "waiting": store.update_run(run, status=RunStatus.waiting_input)
    if fault == "cleanup": store.update_harness_state(run, {"cleanup_incomplete": True})
    if fault == "inflight":
        store.begin_harness_tool_call(call_id="pending", run_id=run, tool_name="sap_query_execute",
                                      request_hash="pending", safe_input={})
    decision = dict(FINAL, missing_evidence=["unresolved"]) if fault == "bad_gap" else FINAL
    assert not submit(broker, run, token, {"report": body(ref), "delivery": decision})["ok"]
    assert not store.get_harness_state(run).get("submitted_report")


def test_no_evidence_never_implies_complete_and_bound_receipt_is_rechecked(tmp_path):
    broker, store, run, token = case(tmp_path)
    result = submit(broker, run, token, {"report": body(), "delivery": FINAL})
    assert result["control"] == "report_submitted"
    assert bound_payload(broker, run)["business_complete"] is False
    receipt = store.get_harness_state(run)["submitted_report"]
    store.update_harness_state(run, {"submitted_report": {**receipt, "report_hash": "foreign"}})
    with pytest.raises(RuntimeContractError, match="binding_invalid"):
        bound_payload(broker, run)


def test_multistep_only_actual_successful_gets_not_planned_or_skipped_reads():
    base = {"service_name": "Fixture", "odata_version": "2.0", "http_method": "GET"}
    steps = [{**base, "entity_set": name} for name in ["Items", "Headers", "Skipped"]]
    call = {"safe_input": {"plan": {"steps": steps}}, "evidence_ref": "fixture"}
    raw = {"step_results": {str(i): {"requests": [{**s, "http_status": 200}]*2 if i<2 else []}
                            for i,s in enumerate(steps)}}
    assert [s["entity_set"] for s in executed_reads(raw, call)] == ["Items", "Headers"]


def test_restart_does_not_redispatch_a_committed_final_or_reuse_a_modified_receipt(tmp_path,monkeypatch):
    broker,store,run,token=case(tmp_path)
    args={"tool_call_id":"final","report":body(seed(broker,run)),"delivery":FINAL}
    assert submit(broker,run,token,args)["control"]=="report_submitted"
    with pytest.raises(RuntimeContractError,match="report_delivery_reconciliation_required"):
        drive(monkeypatch,tmp_path,broker,store,run,"codex",[])
    with store._connect() as db:
        db.execute("UPDATE harness_tool_calls SET request_hash='changed' WHERE call_id='read_A'")
    with pytest.raises(RuntimeContractError,match="report_delivery_evidence_mismatch"):
        bound_payload(broker,run)


def test_direct_adapter_requires_host_receipt_and_foreign_scope_cannot_be_attached():
    plan={"service_name":"Fixture","odata_version":"4.0","http_method":"GET","entity_set":"Stock"}
    call={"safe_input":{"plan":plan},"evidence_ref":"fixture","output":{}}
    with pytest.raises(RuntimeContractError,match="read_receipt_missing"):
        executed_reads({"ok":True},call)
    call["output"]["_direct_read"]={**plan,"entity_set":"Other"}
    with pytest.raises(RuntimeContractError,match="read_receipt_missing"):
        executed_reads({"ok":True},call)
    call["output"]["_direct_read"]=plan
    assert executed_reads({"ok":True},call)==[{**plan,"evidence_ref":"fixture"}]


def drive(monkeypatch, tmp_path, broker, store, run, provider, reports, *, cancel_at_close=False, fail_cleanup=False,
          lose_sdk_notice=False, native_without_final=False):
    """Exercise the real SDK drivers and _run; only provider process/input and dispatch binding are synthetic."""
    from sap_business_agents_platform.runtime_harness import _run
    from sap_business_agents_platform.codex_driver import CodexHarnessDriver
    from sap_business_agents_platform.workbuddy_driver import WorkBuddyHarnessDriver
    from tests.test_workbuddy_isolation import supervisor
    owner = SimpleNamespace(settings=broker.settings, store=store, broker=broker, _active_turns={})
    async def monitor(*args):
        if lose_sdk_notice:
            from sap_business_agents_platform.runtime_harness import monitor_deadline
            return await monitor_deadline(owner, *args)
        await asyncio.Event().wait()
    owner._monitor_deadline = monitor
    if provider == "codex":
        class Turn:
            id="test-turn"
            async def interrupt(self): pass
            async def stream(self):
                for args in reports:
                    reply=await broker.handle(run,broker._tokens[run],"sap_final_report_validate",copy.deepcopy(args))
                    assert reply["ok"], reply
                    if lose_sdk_notice and reply.get("control") == "report_submitted":
                        async with asyncio.timeout(6):
                            await asyncio.Event().wait()
                    item = {"type":"mcpToolCall","tool":"sap_final_report_validate","status":"completed"}
                    yield SimpleNamespace(method="item/completed",payload=SimpleNamespace(item=SimpleNamespace(model_dump=lambda **kw:item)))
                if not native_without_final:
                    pytest.fail("Codex asked the model to repeat the final envelope")
        class Client:
            async def __aenter__(self): return self
            async def __aexit__(self,*exc):
                if cancel_at_close: store.update_run(run,cancel_requested=True)
                if fail_cleanup: raise RuntimeError("fixture close failed")
            async def thread_start(self,**kw): return SimpleNamespace(id="fixture-thread",turn=AsyncMock(return_value=Turn()))
        monkeypatch.setattr("sap_business_agents_platform.harness._safe_codex", lambda *args,**kw:Client())
        driver=CodexHarnessDriver(owner)
        binding = store.get_run(run).runtime.model_dump(mode="json")
    else:
        manager, site=supervisor(tmp_path/"isolated-worker",monkeypatch)
        real_run=manager.run
        async def run_worker(**kw):
            assert "output_schema" not in kw["payload"] and "terminal_contract" not in kw["payload"]
            kw["payload"].update(scenario="platform_report", fixture_reports=reports, fixture_native=native_without_final)
            return await real_run(**kw)
        monkeypatch.setattr(manager,"run",run_worker)
        owner.manager=SimpleNamespace(supervisor=manager)
        driver=WorkBuddyHarnessDriver(owner)
        binding = store.get_run(run).runtime.model_dump(mode="json") | site
    monkeypatch.setattr(driver,"binding",lambda *_: binding)
    monkeypatch.setattr(driver,"engineering_copy",False)
    with cleanup_binding():
        return asyncio.run(_run(owner,driver,run,store.get_run(run).query,None,"offline","low"))


@pytest.mark.parametrize("provider",["codex","workbuddy"])
def test_both_runtime_paths_submit_once_and_no_native_result_is_needed(tmp_path,monkeypatch,provider):
    broker,store,run,_=case(tmp_path,provider,opened=False)
    ref=seed(broker,run)
    forms=[{"tool_call_id":"preview","report":body()},
           {"tool_call_id":"submit","report":body(ref),"delivery":FINAL}]
    outcome=drive(monkeypatch,tmp_path,broker,store,run,provider,forms)
    assert outcome.status=="completed" and outcome.source_complete and outcome.business_complete, diagnosis(store,run,outcome)
    assert outcome.evidence_refs==[ref] and len(outcome.executed_plans)==1
    events=[e.type for e in store.events_after(run)]
    assert events.count("platform_report_bound")==1 and "terminal_handoff_accepted" not in events
    assert store.get_harness_state(run)["cleanup_confirmation"]["complete"]


@pytest.mark.parametrize("failure",["cancel","cleanup"])
def test_final_claim_cannot_win_cancel_or_uncertain_cleanup(tmp_path,monkeypatch,failure):
    broker,store,run,_=case(tmp_path,opened=False)
    reports=[{"tool_call_id":"final","report":body(seed(broker,run)),"delivery":FINAL}]
    if failure=="cancel":
        outcome=drive(monkeypatch,tmp_path,broker,store,run,"codex",reports,cancel_at_close=True)
        assert outcome.stop_reason=="interrupted" and not outcome.business_complete
    else:
        with pytest.raises((RuntimeError,RuntimeContractError),match="cleanup"):
            drive(monkeypatch,tmp_path,broker,store,run,"codex",reports,fail_cleanup=True)
    assert not any(e.type=="platform_report_bound" for e in store.events_after(run))


def test_codex_lost_tool_notification_uses_committed_receipt_without_extending_deadline(tmp_path,monkeypatch):
    broker,store,run,_=case(tmp_path,opened=False)
    result=drive(monkeypatch,tmp_path,broker,store,run,"codex",
        [{"tool_call_id":"final","report":body(seed(broker,run)),"delivery":FINAL}],lose_sdk_notice=True)
    assert result.status=="completed" and store.get_harness_state(run)["submitted_report"]


@pytest.mark.parametrize("provider", ["codex","workbuddy"])
def test_native_or_text_after_preview_cannot_commit_final(tmp_path,monkeypatch,provider):
    broker,store,run,_=case(tmp_path,provider,opened=False)
    try:
        result=drive(monkeypatch,tmp_path,broker,store,run,provider,
            [{"tool_call_id":"preview","report":body(seed(broker,run))}], native_without_final=True)
    except RuntimeContractError as exc:
        assert exc.code=="report_final_submission_missing"
    else:
        assert result.status=="inconclusive" and result.runtime_failure["code"]=="report_final_submission_missing"
    assert not store.get_harness_state(run).get("submitted_report")
    assert not any(e.type=="platform_report_bound" for e in store.events_after(run))


@pytest.mark.skipif(not os.environ.get("SAPBA_STOCK_REPLAY_ROOT"),reason="optional saved stock evidence; never contact SAP")
@pytest.mark.parametrize("provider", ["codex","workbuddy"])
def test_saved_stock_final_report_replay(tmp_path,monkeypatch,provider):
    # No replay writes to the original DB, artifacts or evidence. The one explicit
    # final intent is synthetic; it did not exist on the historical failed run.
    root=Path(os.environ["SAPBA_STOCK_REPLAY_ROOT"]).resolve()
    old="run_dac25578415041ab"
    db=sqlite3.connect((root/"platform.sqlite3").as_uri()+"?mode=ro",uri=True)
    db.row_factory=sqlite3.Row
    try:
        query=db.execute("SELECT query FROM runs WHERE run_id=?",(old,)).fetchone()[0]
        rows=db.execute("SELECT * FROM harness_tool_calls WHERE run_id=? AND tool_name IN "
            "('sap_query_execute','sap_final_report_validate') AND status='completed' ORDER BY created_at",(old,)).fetchall()
        schemas=db.execute("SELECT * FROM harness_tool_calls WHERE run_id=? AND tool_name='sap_schema_get' "
                           "AND status='completed' AND created_at<=? ORDER BY created_at",(old,rows[0]["created_at"])).fetchall()
    finally:
        db.close()
    read,saved=rows
    ref=read["evidence_ref"]
    assert re.fullmatch(r"ev_[a-f0-9]{24}",ref)
    broker,store,run,_=case(tmp_path,provider,query=query,opened=False)
    # The technical record key is proved by the original metadata, not inferred from these three rows.
    for index, schema in enumerate(schemas):
        call_id=f"fixture_schema_{index}"
        store.begin_harness_tool_call(call_id=call_id,run_id=run,tool_name="sap_schema_get",
            request_hash=schema["request_hash"],safe_input=json.loads(schema["safe_input_json"]))
        store.complete_harness_tool_call(call_id,status="completed",output=json.loads(schema["output_json"]))
    raw=json.loads((root/"harness"/old/"evidence"/(ref+".json")).read_bytes())
    assert broker._save_evidence(run,"sap_live",raw)==ref
    read_out=json.loads(read["output_json"])
    store.begin_harness_tool_call(call_id="fixture_read",run_id=run,tool_name="sap_query_execute",
        request_hash=read["request_hash"],safe_input=json.loads(read["safe_input_json"]))
    store.complete_harness_tool_call("fixture_read",status="completed",evidence_ref=ref,output=read_out)
    report=json.loads(saved["safe_input_json"])["report"]
    outcome=drive(monkeypatch,tmp_path,broker,store,run,provider,
        [{"tool_call_id":"stock_final","report":report,"delivery":FINAL}])
    assert outcome.stop_reason=="completed" and outcome.status=="inconclusive" and not outcome.business_complete, diagnosis(store,run,outcome)
    assert {"business_claims_unverified","source_business_completeness_unproven"} <= set(outcome.missing_evidence)
    assert outcome.evidence_refs==[ref] and len(outcome.executed_plans)==1
    assert outcome.executed_plans[0]["entity_set"]=="A_MatlStkInAcctMod" and read_out["row_count"]==3
    assert len(next(b for b in outcome.presentation.blocks if b.type=="table").rows)==3
    assert "6081" in json.dumps(outcome.presentation.model_dump(mode="json"))
    # Now use the real provider-specific coordinator persistence and read it
    # through a new store, as on page refresh, not just the in-memory outcome.
    from sap_business_agents_platform.engine import RunCoordinator
    coordinator=RunCoordinator.__new__(RunCoordinator)
    coordinator.settings, coordinator.store=broker.settings,store
    coordinator.planner=SimpleNamespace(snapshot_for_binding=lambda snapshot:snapshot)
    coordinator.harness=coordinator.workbuddy_harness=SimpleNamespace(run=AsyncMock(return_value=outcome), broker=broker)
    persist=coordinator._execute_workbuddy_harness if provider=="workbuddy" else coordinator._execute_free_query_harness
    asyncio.run(persist(run))
    refreshed=RunStore(broker.settings.database_path).get_run(run)
    assert refreshed.status==RunStatus.inconclusive and refreshed.result.completeness.business_complete is False
    assert refreshed.result.presentation.validation_ref==store.get_harness_state(run)["submitted_report"]["validation_ref"]
    assert refreshed.result.plan["steps"]==outcome.executed_plans
    assert {e["code"] for e in refreshed.result.errors}=={"harness_inconclusive"}
