"""Offline conversion, presentation and acceptance invariants using run-owned reads."""
import copy

import pytest

from sap_business_agents_platform.acceptance_contract import compile_contract, normalized_issues, readiness
from sap_business_agents_platform.deterministic_evidence import bind_read
from sap_business_agents_platform.engine import _default_presentation
from sap_business_agents_platform.models import RunResult
from sap_business_agents_platform.runtime_report_delivery import bound_payload
from sap_business_agents_platform import converted_query
from tests.test_numeric_aggregation import request, spec, stock_source
from tests.test_platform_report_delivery import FINAL, submit
from tests.test_query_conversion import fixture, ID, Q, U


@pytest.mark.parametrize("delivery", ["full", "compact", "bare", "explicit", "changed", "unknown", "conflict"])
def test_preview_to_delivery(tmp_path, delivery):
    broker, store, run, token, ref = stock_source(tmp_path)
    args = request(spec(ref), {"operation": "count", "group_by": [], "evidence_ref": ref})
    preview = submit(broker, run, token, args)["validated_report"]
    body = {"report": preview, "delivery": FINAL}
    if delivery == "bare":
        preview.pop("validation_ref")
    if delivery in ("compact", "bare"):
        preview.pop("verification")
        preview.pop("financial_verification")
    if delivery == "explicit":
        body["aggregations"] = args["aggregations"]
    if delivery == "changed":
        preview["blocks"][0]["entries"][0]["value"]["zh"] = "999 EA"
    if delivery == "unknown":
        preview["validation_ref"] = "validation_" + "1" * 24
    if delivery == "conflict":
        body["aggregations"] = args["aggregations"][1:]
    submitted = submit(broker, run, token, body)
    if delivery in ("changed", "unknown", "conflict"):
        assert not submitted["ok"]
        assert not store.get_harness_state(run).get("submitted_report")
        return
    assert submitted["ok"], submitted
    saved = bound_payload(broker, run)
    assert saved["business_complete"] and saved["status"] == "completed"
    proof = saved["presentation"]["verification"]["scope_receipt"]["aggregations"]
    assert [x["groups"][0]["value"] for x in proof] == ["3.3", "3"]
    assert len(saved["presentation"]["blocks"]) == 2


def sample(*, single=False, group=False):
    manifest, recipe, raw, plan = fixture(group=group)
    if single:
        raw["data"]["results"].pop()
        raw["pagination"]["total_count"] = 1
    payload = bind_read(raw, run_id="test", step_id=ID, call_id="call", plan=plan)
    rule = converted_query.evaluate(recipe, {ID: payload}, {ID: plan})
    result = RunResult(run_id="test", mode="agent", rule_results=[rule], workflow_output=rule["workflow_output"],
                       evidence=[dict(source="sap_read", step_id=ID, call_id="call", payload=payload)])
    result.presentation = _default_presentation(result, output_schema=manifest["execution"]["outputSchema"])
    return manifest, result.model_dump(mode="json"), payload["evidence_ref"]


@pytest.mark.parametrize("single,group", [(True, False), (False, False), (False, True)])
def test_automatic_check_and_formal_readiness(single, group):
    manifest, result, ref = sample(single=single, group=group)
    assert readiness(manifest, 1)["status"] == "trial_required"
    status = readiness(manifest, 1, result=result)
    assert status["status"] == "ready", status["issues"]
    blocks = result["presentation"]["blocks"]
    for item in [i for b in blocks for i in b["metrics"] + b["rows"] + b["entries"]]:
        assert item["evidence_refs"] == [ref]
    assert any(b["entries" if single else "rows"] for b in blocks)
    assert any(b["metrics"] for b in blocks)


def test_signed_paging_facts_follow_the_trial_and_not_the_review_message():
    from sap_business_agents_platform.agent_trial_review import attach_read_coverage, converted_read_coverage
    _, result, ref = sample()
    coverage = converted_read_coverage(result)
    row, = coverage
    assert row["evidence_ref"] == ref and row["row_count"] == 2
    assert not (set(row) & {"source_plan", "results", "filters", "request_path", "payload"})
    assert all(set(r) == {"http_status", "returned_rows"} for r in row["requests"])
    public = {}
    attach_read_coverage(public, {}, result)
    assert public == {}
    report = {"converted_read_coverage": coverage}
    attach_read_coverage(public, report, result)
    assert public == report
    hidden = {"projection_limited": True}
    attach_read_coverage(hidden, report, result)
    assert "converted_read_coverage" not in hidden
    coverage[0]["row_count"] = 300
    with pytest.raises(ValueError, match="trial_review_stale"):
        attach_read_coverage({}, report, result)
    with pytest.raises(ValueError):
        converted_read_coverage(dict(result, run_id="other"))


def test_missing_pagination_is_unknown_and_receipts_include_only_observed_counts():
    from sap_business_agents_platform.agent_trial_review import converted_read_coverage
    _, _, raw, plan = fixture()
    raw.pop("pagination", None)
    raw["data"].pop("pagination", None)
    def receipt():
        payload = bind_read(raw, run_id="test", step_id=ID, call_id="call", plan=plan)
        item = dict(source="sap_read", step_id=ID, call_id="call", payload=payload)
        return converted_read_coverage({"run_id": "test", "evidence": [item]})[0]
    assert receipt()["total_count"] is None and receipt()["has_next"] is None
    raw["pagination"] = dict(total_count_known=True, total_count=2, has_next=False)
    raw["step_results"] = {"read": {"requests": [dict(http_status=200, returned_rows=2, request_path="private")]}}
    assert receipt()["total_count"] == 2 and receipt()["has_next"] is False
    assert receipt()["requests"] == [dict(http_status=200, returned_rows=2)]
    raw["pagination"]["total_count_known"] = False
    assert receipt()["total_count"] is None


def test_public_trial_detail_status_and_second_page_keep_owned_references():
    from sap_business_agents_platform.business_result_display import project, table_page, public_refs
    manifest, result, ref = sample()
    saved = copy.deepcopy(result)
    view = project(result, manifest["execution"]["outputSchema"])
    assert result == saved
    blocks = view["result"]["presentation"]["blocks"]
    assert all(i["evidence_refs"] == [ref] for b in blocks for kind in ("entries", "rows", "metrics")
               for i in b.get(kind, []))
    index, = view["sources"]
    assert table_page(view, index, offset=1, limit=1)["rows"][0]["evidence_refs"] == [ref]
    assert public_refs({"_evidence_refs": ["legacy"]}) == ["legacy"]
    assert public_refs({"evidence_refs": "corrupt"}) == []


@pytest.mark.parametrize("method", ["render_rows", "table_page"])
def test_missing_public_references_block_formal_review(monkeypatch, method):
    from sap_business_agents_platform import business_result_display as display
    manifest, result, _ = sample()
    original = getattr(display, method)
    def drop_reference(*args, **kwargs):
        output = original(*args, **kwargs)
        rows = output if isinstance(output, list) else output["rows"]
        rows[0]["evidence_refs"] = []
        return output
    monkeypatch.setattr(display, method, drop_reference)
    status = readiness(manifest, 1, result=result)
    assert status["status"] != "ready" and status["issues"]


@pytest.mark.parametrize("fault", ["key", "metric", "fact", "scope", "status", "unit", "invariant", "blank", "missing"])
def test_static_contract_changes_block(fault):
    manifest = fixture()[0]
    ex = manifest["execution"]
    a = ex["acceptance"]
    if fault == "key":
        a["businessKeys"].remove("Plant")
    if fault == "metric":
        a["metricDefinitions"].pop("total_quantity")
    if fault == "fact":
        a["factDefinitions"].pop("Batch")
    if fault == "scope":
        a["scopeDefinition"] = "only unrestricted"
    if fault == "status":
        ex["outputSchema"]["properties"].pop("evidence_complete")
    if fault == "unit":
        a["metricInvariants"]["total_quantity"]["unitField"] = "Plant"
    if fault == "invariant":
        a["metricInvariants"].pop("total_quantity")
    if fault == "blank":
        a["blankBusinessKeyFields"].append("Material")
    if fault == "missing":
        a["recordDefinition"] = ""
    checked = readiness(manifest, 1)
    assert not checked["definition_ready"] and checked["issues"]


@pytest.mark.parametrize("fault", ["sum", "count", "empty_material", "missing", "null", "duplicate",
                                   "unit", "zero", "other_run", "visible", "source", "reference"])
def test_false_trial_proof_cannot_enter_review(fault):
    manifest, result, ref = sample()
    w = result["workflow_output"]
    if fault == "sum":
        w["total_quantity"] = "9.999"
    if fault == "count":
        w["record_count"] = 1
    if fault == "empty_material":
        w["records"][0]["Material"] = ""
    if fault == "missing":
        w["records"][0].pop("Batch")
    if fault == "null":
        w["records"][0]["Batch"] = None
    if fault == "duplicate":
        w["records"][1] = copy.deepcopy(w["records"][0])
    if fault == "unit":
        w["records"][0][U] = "KG"
    if fault == "zero":
        w["records"][0][Q] = "0"
    if fault == "other_run":
        result["run_id"] = "foreign"
    if fault == "visible":
        next(b["rows"][0] for b in result["presentation"]["blocks"] if b["rows"])["evidence_refs"] = []
    if fault == "source":
        result["evidence"][0]["payload"]["source_complete"] = False
    if fault == "reference":
        w["business_report"]["metrics"][0]["evidence_refs"] = ["ev_other"]
    checked = readiness(manifest, 1, result=result)
    assert checked["status"] == "needs_input" and checked["issues"]


def test_decimal_sum_uses_identical_units_and_exact_arithmetic():
    contract = compile_contract(fixture()[0])
    output = sample()[1]["workflow_output"]
    projection = dict(output, metrics={"total_quantity": "10.00", "record_count": 2})
    assert not normalized_issues(projection, contract)
    projection["records"][0][U] = "KG"
    assert "contract_metric_invariant_failed" in {x["code"] for x in normalized_issues(projection, contract)}
