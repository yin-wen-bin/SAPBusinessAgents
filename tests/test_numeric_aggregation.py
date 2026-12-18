"""Local replay: use immutable stock reads, never replay an SAP or model request."""
import copy
import json
import os
from pathlib import Path
import sqlite3
import time

import pytest

from tests.test_platform_report_delivery import FINAL, case, diagnosis, drive, submit
from sap_business_agents_platform.runtime_query_contract import ReadScope

QTY = "MatlWrhsStkQtyInMatlBaseUnit"
UNIT = "MaterialBaseUnit"
OLD = "run_7b70d83e65f64519"


def saved(tmp_path, provider="codex", opened=True, *, replay_handoff=False):
    if not os.environ.get("SAPBA_STOCK_REPLAY_ROOT"):
        pytest.skip("optional saved local evidence")
    root = Path(os.environ["SAPBA_STOCK_REPLAY_ROOT"]).resolve()
    db = sqlite3.connect((root/"platform.sqlite3").as_uri()+"?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        query = db.execute("SELECT query FROM runs WHERE run_id=?", (OLD,)).fetchone()[0]
        state = json.loads(db.execute("SELECT state_json FROM harness_state WHERE run_id=?", (OLD,)).fetchone()[0])
        calls = db.execute("SELECT * FROM harness_tool_calls WHERE run_id=? AND status='completed' "
                           "ORDER BY created_at", (OLD,)).fetchall()
    finally:
        db.close()
    broker, store, run, token = case(tmp_path, provider, opened=opened, query=query)
    answer = state["input_control"]
    assert answer["run_id"] == OLD and answer["answer"] == "A" and answer["resolution"] == "confirmed"
    # Model the real, pre-handoff point: the user's choice has been consumed, not yet finalized.
    store.update_harness_state(run, {"input_control": dict(answer, run_id=run, resolution="processing")})
    final = next(c for c in calls if c["call_id"] == state["submitted_report"]["call_id"])
    report = json.loads(final["safe_input_json"])["report"]
    if not replay_handoff:
        # The fixture imports only the read and schema calls. Start from the
        # actual pre-validation input, not a receipt owned by the old run.
        preview, = [c for c in calls if c["tool_name"] == "sap_final_report_validate"
                    and c["call_id"] != final["call_id"]
                    and json.loads(c["output_json"]).get("validation_ref") == report["validation_ref"]]
        original = json.loads(preview["safe_input_json"])["report"]
        assert dict(original, validation_ref=report["validation_ref"]) == report
        report = original
    ref, = report["blocks"][0]["evidence_refs"]
    assert ref == "ev_608d7af873dc732720a589fe"
    for c in calls:
        if c["tool_name"] not in ("sap_schema_get", "sap_query_execute"):
            continue
        uid = c["evidence_ref"]
        if uid:
            raw = json.loads((root/"harness"/OLD/"evidence"/(uid+".json")).read_bytes())
            assert broker._save_evidence(run, "sap_live", raw) == uid
        store.begin_harness_tool_call(call_id=c["call_id"], run_id=run, tool_name=c["tool_name"],
                                      request_hash=c["request_hash"], safe_input=json.loads(c["safe_input_json"]))
        store.complete_harness_tool_call(c["call_id"], status="completed", evidence_ref=uid,
                                         output=json.loads(c["output_json"]))
    if opened:
        broker.bind_read_scope(run, ReadScope(query))
    return broker, store, run, token, ref, report


def test_saved_foreign_validation_ref_cannot_attest_new_run(tmp_path):
    broker, store, run, token, _, report = saved(tmp_path, replay_handoff=True)
    out = submit(broker, run, token, {"report": report, "delivery": FINAL})
    assert not out["ok"]
    assert "aggregate_preview_unknown" in [issue["code"] for issue in out["validation_issues"]]
    assert not store.get_harness_state(run).get("submitted_report")


def test_saved_unbound_total_is_not_proof(tmp_path):
    broker, _, run, token, _, report = saved(tmp_path)
    out = submit(broker, run, token, {"report": report})
    assert out["ok"], out.get("validation_issues")
    facts = out["verification"]["business_facts"]
    assert len(facts["verified_paths"]) == 32
    assert [i["code"] for i in facts["issues"]] == ["business_claim_binding_required"]
    print("Saved unbound total:", facts["status"], out["verification"]["coverage"]["issues"])


def spec(ref, *, groups=()):
    return {"operation": "sum", "field": QTY, "unit_field": UNIT, "group_by": list(groups), "evidence_ref": ref}


@pytest.mark.parametrize("provider", ["codex", "workbuddy"])
def test_saved_stock_platform_total(tmp_path, monkeypatch, provider):
    broker, store, run, _, ref, report = saved(tmp_path, provider, opened=False)
    if provider == "workbuddy":
        from tests import test_workbuddy_isolation as isolated
        from tests.test_workbuddy_input_resume import clearance
        from sap_business_agents_platform import workbuddy_job_index as journal
        from sap_business_agents_platform.workbuddy_environment import digest, atomic_json, PROTOCOL
        original = isolated.supervisor

        def paused_supervisor(path, patch):
            manager, site = original(path, patch)
            journal.rebuild(manager.environment, clearance=clearance)
            snapshot = store.get_run(run).runtime.model_dump(mode="json") | site
            binding = {"protocol": PROTOCOL, "operation": "free_query", "task_id": run, "attempt_id": "a"*32,
                       "environment_digest": site["environment_digest"], "runtime_digest": digest(snapshot),
                       "deadline": time.time()+30}
            journal.claim(manager.environment.root, binding, deadline=time.monotonic()+10)
            pause = {**binding,
                     "status": "interrupted", "control_event": "waiting_input", "cleanup_complete": True,
                     "failure_code": "runtime_input_requested",
                     "input_request_id": store.get_harness_state(run)["input_control"]["id"]}
            atomic_json(manager.environment.root / "jobs" / (digest(run)+".json"), pause)
            return manager, site

        monkeypatch.setattr(isolated, "supervisor", paused_supervisor)
    # Replace only the unbound display claim with an instruction; no input numbers.
    report["blocks"].pop(0)
    args = {"tool_call_id": "quantity_final", "report": report, "aggregations": [spec(ref)], "delivery": FINAL}
    outcome = drive(monkeypatch, tmp_path, broker, store, run, provider, [args])
    assert outcome.source_complete and outcome.business_complete and outcome.status == "completed", diagnosis(store, run, outcome)
    assert outcome.evidence_refs == [ref] and len(outcome.executed_plans) == 1
    proof = outcome.presentation.verification
    assert proof.coverage.status == proof.business_facts.status == "verified"
    assert proof.summary_amounts.status == "not_requested"
    assert proof.scope_receipt["covering_evidence_refs"] == [ref]
    record, = proof.scope_receipt["aggregations"]
    assert record["source_rows"] == 4 and record["request"] == spec(ref)
    assert outcome.presentation.blocks[0].entries[0].value.zh == "18384 PC"
    assert len(outcome.presentation.blocks[1].rows) == 4
    print(provider, "bound result", record["source_rows"], outcome.presentation.blocks[0].entries[0].value.zh)


def test_stock_subject_and_answer_filters():
    from sap_business_agents_platform.runtime_contract import RuntimeContractError
    for query in ["MX-432的库存有多少？", "查询MX-432当前的库存有多少？", "Stock for MX-432", "物料号 MX-432 库存"]:
        scope = ReadScope(query)
        assert scope.constraints == [(("Material",), ["MX-432"])]
        p = {"service_name":"S", "odata_version":"2.0", "entity_set":"E",
             "filters":[{"field":"Material", "value":"MX-432"}]}
        scope.check(p)
        p["filters"][0]["value"] = "MX-999"
        with pytest.raises(RuntimeContractError):
            scope.check(p)
    assert not ReadScope("工厂1710的库存有多少？").constraints[0][0] == ("Material",)
    with pytest.raises(RuntimeContractError):
        ReadScope("MX-432的库存有多少？", {"material":"MX-433"}).require_resolved()
    answer = {"filters":[{"field":"Plant", "operator":"eq", "value":"1710"}]}
    scope = ReadScope("Stock", {"answer_scope":answer})
    with pytest.raises(RuntimeContractError):
        scope.check({"service_name":"S", "odata_version":"2.0", "entity_set":"E"})


def stock_source(tmp_path, change=None, question="物料 MX-432 的全部库存"):
    broker, store, run, token = case(tmp_path, query=question)
    identity = {"service_name":"API_MATERIAL_STOCK_SRV","odata_version":"2.0","entity_set":"A_MatlStkInAcctMod"}
    keys = ["Material", "Plant", "InventoryStockType", "InventorySpecialStockType"]
    fields = [*keys, QTY, UNIT]
    filters = [{"field":"Material", "value":"MX-432", "operator":"eq"}]
    plan = {**identity, "select_fields":fields, "filters":filters}
    rows = [{"Material":"MX-432","Plant":p,"InventoryStockType":k,"InventorySpecialStockType":"",
             QTY:v, UNIT:"EA"} for p,k,v in [("1710","01","4.35"),("1710","07","-1.1"),("1810","01","0.05")]]
    if change:
        change(plan, rows)
    base = {**identity, "runtime_available":True, "executable":True}
    store.begin_harness_tool_call(call_id="schema",run_id=run,tool_name="sap_schema_get",
                                  request_hash="schema",safe_input={})
    store.complete_harness_tool_call("schema",status="completed",output={"ok":True,"data":{
        "schema_authority":True, "fields_truncated":False,
        "entities":[{**base, "key_fields":keys}],
        "fields":[{**base,"field_name":f, "data_type":"Edm.Decimal" if f==QTY else "Edm.String"} for f in fields]}})
    raw = {"ok":True, "data":{"results":rows}, "source_complete":True,
           "step_results":{"read":{"requests":[{**identity,"http_method":"GET","http_status":200}]}}}
    ref = broker._save_evidence(run,"sap_live",raw)
    store.begin_harness_tool_call(call_id="read",run_id=run,tool_name="sap_query_execute",
                                  request_hash="read",safe_input={"plan":plan})
    store.complete_harness_tool_call("read",status="completed",evidence_ref=ref,
        output={"ok":True,"source_type":"sap_live","claim_scope":"customer_business_fact",
                "source_complete":True,"row_count":len(rows),"evidence_ref":ref})
    broker.bind_read_scope(run, ReadScope(question))
    return broker, store, run, token, ref


def request(*items):
    return {"report":{"schema_version":"2.0","title":{"zh":"库存","en":"Stock"},"blocks":[]},
            "aggregations": list(items)}


def test_bound_grouped_quantity_count_and_handoff(tmp_path):
    from sap_business_agents_platform.models import RunPresentation
    from sap_business_agents_platform.report_verification import verify
    broker, store, run, token, ref = stock_source(tmp_path)
    body = request(spec(ref), spec(ref, groups=["Plant"]), {"operation":"count","group_by":[],"evidence_ref":ref})
    out = submit(broker, run, token, body)
    assert out["ok"], out.get("validation_issues")
    report = RunPresentation.model_validate(out["validated_report"])
    proof = report.verification
    assert proof.business_facts.status == proof.coverage.status == "verified"
    assert [[e.value.zh for e in b.entries] for b in report.blocks] == [["3.3 EA"],["3.25 EA","0.05 EA"],["3"]]
    assert len({p["calculation_ref"] for p in proof.scope_receipt["aggregations"]}) == 3
    assert verify(broker, run, report, required=False)[2] == proof
    report.blocks[1].entries[0].value.en = "99 EA"
    assert verify(broker, run, report, required=False)[0][0]["code"] == "aggregate_display_changed"
    assert not store.get_harness_state(run).get("submitted_report")


@pytest.mark.parametrize("change,code", [
    (lambda p,r: r.append(r[0]), "aggregate_duplicate_source_key"),
    (lambda p,r: r[0].update({UNIT:"KG"}), "quantity_unit_or_material_mismatch"),
    (lambda p,r: r[0].update({QTY:None}), "quantity_decimal_invalid"),
    (lambda p,r: r[0].update({QTY:"NaN"}), "quantity_decimal_invalid"),
    (lambda p,r: r[0].update(Material="MX-434"), "aggregate_row_outside_scope"),
    (lambda p,r: p["filters"].append({"field":"Plant","value":"1710"}), "aggregate_exact_scope_required"),
    (lambda p,r: p.update(top=3), "aggregate_exact_scope_required"),
    (lambda p,r: p["select_fields"].remove(UNIT), "quantity_field_unit_unproven"),
])
def test_broken_input_never_commits(tmp_path, change, code):
    broker, store, run, token, ref = stock_source(tmp_path, change)
    out = submit(broker, run, token, {**request(spec(ref)), "delivery":FINAL})
    assert not out["ok"] and code in [x["code"] for x in out["validation_issues"]]
    assert not store.get_harness_state(run).get("submitted_report")


@pytest.mark.parametrize("answer,choice,owned", [
    ("B","全部库存记录合计",True), ("A","不含特殊库存",True), ("A","全部库存记录合计",False),
    ("不知道","全部库存记录合计",True), ("A","全部库存记录合计（不含特殊库存）",True),
])
def test_unknown_or_subset_choice_is_not_all(tmp_path, answer, choice, owned):
    query = "MX-432的库存有多少？\nAdditional user information / 用户补充：" + answer
    broker, store, run, token, ref = stock_source(tmp_path, question=query)
    store.update_harness_state(run, {"input_control": {
        "id":"input_test","tool":"request_query_clarification","status":"consumed",
        "resolution":"processing","source_type":"user_statement_not_evidence",
        "question":f"库存口径：A) {choice}；B) 仅自有库存", "answer":answer, "run_id":run if owned else "other"}})
    out = submit(broker, run, token, request(spec(ref)))
    assert not out["ok"] and out["validation_issues"][0]["code"] == "aggregate_stock_scope_clarification_required"


@pytest.mark.parametrize("changes", [
    {"field":"NetPriceAmount"}, {"unit_field":"Plant"}, {"group_by":[QTY]},
    {"rows":[0]}, {"value":"18384"}, {"evidence_ref":"ev_"+"0"*24}, {"operation":"count"},
])
def test_no_invented_operands_or_references(tmp_path, changes):
    broker, store, run, token, ref = stock_source(tmp_path)
    out = submit(broker, run, token, request(spec(ref) | changes))
    assert not out["ok"] and not out.get("validation_ref")
    assert out.get("code") != "tool_execution_failed"


def test_superseded_read_cannot_replace_confirmed_final(tmp_path):
    broker, _, run, token, ref, _ = saved(tmp_path)
    old = "ev_98e14ce25733a010ea44c693"
    assert old != ref
    out = submit(broker, run, token, request(spec(old)))
    assert not out["ok"] and out["validation_issues"][0]["code"] == "aggregate_read_superseded"


def test_record_count_alone_is_not_stock_quantity(tmp_path):
    broker, _, run, token, ref = stock_source(tmp_path, question="物料 MX-432 的全部库存有多少？")
    out = submit(broker, run, token, request({"operation":"count","group_by":[],"evidence_ref":ref}))
    assert out["ok"] and out["verification"]["coverage"]["status"] == "verified"
    assert out["verification"]["business_facts"]["status"] == "needs_evidence"


def test_incomplete_report_and_tampered_evidence_cannot_pass(tmp_path):
    from sap_business_agents_platform.runtime_report_delivery import bound_payload
    broker, _, run, token, ref = stock_source(tmp_path)
    out = submit(broker, run, token, request(spec(ref)) | {"delivery": FINAL})
    assert out["ok"]
    evidence = broker.settings.data_root/"harness"/run/"evidence"/(ref+".json")
    original = evidence.read_bytes()
    assert evidence.is_relative_to(tmp_path)
    evidence.write_bytes(original+b" ")
    with pytest.raises(Exception) as exc:
        bound_payload(broker, run)
    assert getattr(exc.value, "code", None) in ("evidence_digest_mismatch", "report_delivery_evidence_mismatch")


@pytest.mark.parametrize("entity,field,unit,zh", [
    (("API_PURCHASEORDER_PROCESS_SRV","2.0","A_PurchaseOrderItem"),"OrderQuantity","PurchaseOrderQuantityUnit","采购"),
    (("API_SALES_ORDER_SRV","2.0","A_SalesOrderItem"),"RequestedQuantity","RequestedQuantityUnit","订单需求"),
])
def test_shared_nonstock_quantity_pair(entity, field, unit, zh):
    from sap_business_agents_platform.numeric_aggregation import calculate
    plan = dict(zip(("service_name","odata_version","entity_set"),entity))
    plan["select_fields"] = [field, unit, "Material"]
    profile = {"technical_key":["Item"], "fields":{field:{"data_type":"Edm.Decimal"},
               unit:{"data_type":"Edm.String"}, "Material":{"data_type":"Edm.String"}}}
    rows = [{"Item":i, "Material":"MAT-1", field:v, unit:"PC"} for i,v in enumerate(["0.1","0.2"])]
    block, proof = calculate(spec("ev_"+"a"*24) | {"field":field,"unit_field":unit}, (plan,rows,profile,None))
    assert proof["source_rows"] == 2 and block.entries[0].value.zh == "0.3 PC" and zh in block.title.zh
