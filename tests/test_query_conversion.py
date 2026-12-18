"""No network. Exercise the replay contract, gap routing and immutable evidence."""
import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from sap_business_agents_platform import converted_query as fixed, numeric_aggregation as numeric
from sap_business_agents_platform import query_conversion as conversion
from sap_business_agents_platform.deterministic_evidence import bind_read
from sap_business_agents_platform.engine import _render_template
from sap_business_agents_platform.factory import AgentDraftService, _manifest_from_run, _parameterize_manifest
from sap_business_agents_platform.manifests import ManifestError, validate_execution
from sap_business_agents_platform.source_semantics import digest

REF = "ev_" + "a" * 24
OTHER = "ev_" + "b" * 24
Q = "MatlWrhsStkQtyInMatlBaseUnit"
U = "MaterialBaseUnit"
KEYS = ["Material", "Plant", "Batch", "InventoryStockType", "InventorySpecialStockType"]
ID = "sap_query_1"


def fixture(*, group=False):
    plan = dict(service_name=numeric.STOCK[0], odata_version="2.0", entity_set=numeric.STOCK[2],
                select_fields=[*KEYS, Q, U], filters=[dict(field="Material", operator="eq", value="2")], http_method="GET")
    steps = [dict(id=ID, tool="sap_read", plan=plan, source_evidence_ref=REF)]
    requests = [dict(operation="sum", field=Q, unit_field=U, evidence_ref=REF, group_by=["Plant"] if group else []),
                dict(operation="count", evidence_ref=REF, group_by=[])]
    rules = conversion._rules([{"request": r} for r in requests], {REF: steps[0]})
    spec = dict(step=ID, identity=list(numeric.STOCK), keys=KEYS, policy="all_stock_including_special",
                columns=[dict(key=Q, label={"zh": "数量", "en": "Quantity"})], projection=plan["select_fields"],
                fields={k: {"data_type": "Edm.Decimal" if k == Q else "Edm.String"} for k in plan["select_fields"]})
    recipe = dict(version=fixed.VERSION, sources=[spec], calculations=rules, material=True)
    info = dict(version=fixed.VERSION, status="converted", gaps=[], calculations=requests,
                dependencies=[dict(step=ID, role="final", evidence_ref=REF, identity=list(numeric.STOCK), plan_digest=digest(plan))])
    source = dict(kind="sap_business_agents_harness", steps=steps)
    manifest = _manifest_from_run("test-query", "Stock", source, "")
    manifest["module"] = "MM"
    inputs = _parameterize_manifest(manifest, source)
    assert conversion.install(manifest, info, recipe, inputs=inputs)
    validate_execution(manifest)
    row = dict(Material="2", Plant="A", Batch="", InventoryStockType="01", InventorySpecialStockType="")
    raw = {"ok": True, "data": {"results": [{**row, Q: "12.25", U: "PC"},
                                            {**row, "InventorySpecialStockType": "O", Q: "-2.25", U: "PC"}]},
           "source_complete": True, "pagination": {"total_count_known": True, "total_count": 2}}
    return manifest, recipe, raw, plan


def run(recipe, raw, plan):
    payload = bind_read(raw, run_id="test", step_id=ID, call_id="call", plan=plan)
    return fixed.evaluate(recipe, {ID: payload}, {ID: plan})["workflow_output"]


def test_quantity_and_count_preserve_keys_special_stock_units_and_read_ownership():
    manifest, recipe, raw, plan = fixture()
    execution = manifest["execution"]
    assert execution["steps"][0]["request"]["plan"]["odata_version"] == "2.0"
    assert execution["inputSchema"]["required"] == ["material"]
    assert REF not in json.dumps(execution)
    assert execution["steps"][0]["request"]["plan"]["filters"][0]["value"] == "{{input.material}}"
    rendered = _render_template(execution["steps"][0]["request"], {"input": {"material": "NEW"}})
    raw["data"]["results"][0][Q] = 0
    for row in raw["data"]["results"]:
        row["Material"] = "NEW"
    w = run(recipe, raw, rendered["plan"])
    assert (w["material"], w["total_quantity"], w["record_count"], w["unit"]) == ("NEW", "-2.25", 2, "PC")
    assert w["records"][0][Q] == 0
    assert w["records"] == w["business_report"]["records"]
    assert w["scope"][ID]["policy"] == "all_stock_including_special"
    assert w["calculations"][0]["evidence_refs"][0].startswith("ev_fixed_")
    assert w["calculations"][0]["groups"][0]["row_keys_digest"] == w["calculations"][1]["groups"][0]["row_keys_digest"]


@pytest.mark.parametrize("fault", [
    "incomplete", "truncated", "failed_filter", "wrong_scope", "bad_decimal", "empty", "missing_unit",
    "mixed_units", "duplicate", "missing_key", "next_page", "wrong_count", "mismatched_entity", "unknown_class",
    "single_class_now_mixed", "partial_step", "bounded", "invalid_pair", "redacted",
])
def test_never_publish_partial_total(fault):
    _, recipe, raw, plan = fixture()
    rows = raw["data"]["results"]
    if fault == "incomplete": raw["source_complete"] = False
    if fault == "truncated": raw["source_truncated"] = True
    if fault == "failed_filter": raw["failed_filter_values"] = ["2"]
    if fault == "wrong_scope": rows[1]["Material"] = "3"
    if fault == "bad_decimal": rows[1][Q] = "N/A"
    if fault == "empty": rows.clear()
    if fault == "missing_unit": del rows[1][U]
    if fault == "mixed_units": rows[1][U] = "KG"
    if fault == "duplicate": rows[1]["InventorySpecialStockType"] = ""
    if fault == "missing_key": del rows[1]["Batch"]
    if fault == "next_page": raw["pagination"]["has_next"] = True
    if fault == "wrong_count": raw["pagination"]["total_count"] = 3
    if fault == "mismatched_entity": plan["entity_set"] = "Unknown"
    if fault == "unknown_class": rows[1]["InventoryStockType"] = ""
    if fault == "single_class_now_mixed": recipe["sources"][0]["policy"] = "single_class"
    if fault == "partial_step": raw["step_results"] = {"step_1": {"source_complete": False}}
    if fault == "bounded": plan["top"] = 1
    if fault == "invalid_pair": recipe["calculations"][0]["request"]["unit_field"] = "Plant"
    if fault == "redacted": raw["rows_redacted"] = True
    result = run(recipe, raw, plan)
    assert result["business_complete"] is False and result["missing_evidence"]
    assert result["total_quantity"] is None and result["record_count"] is None
    assert result["business_report"]["metrics"] == [] and result["calculations"] == []


def test_group_by_uses_original_decimal_and_unit_constraints():
    _, recipe, raw, plan = fixture(group=True)
    raw["data"]["results"][1].update(Plant="B", MaterialBaseUnit="KG")
    out = run(recipe, raw, plan)
    assert out["business_complete"] and "total_quantity" not in out
    assert [(g["group"]["Plant"], g["unit"], g["value"]) for g in out["calculations"][0]["groups"]] == [
        ("A", "PC", "12.25"), ("B", "KG", "-2.25")]


@pytest.mark.parametrize("fault", ["output", "filter", "group", "scope", "source", "role", "receipt"])
def test_changed_mapping_or_rule_blocks_execution(fault):
    manifest, recipe, _, _ = fixture()
    execution = manifest["execution"]
    if fault == "output": execution["outputMapping"]["total_quantity"] = "18384"
    if fault == "filter": execution["steps"][0]["request"]["plan"]["filters"] = []
    if fault == "group": recipe["calculations"][0]["request"]["group_by"] = ["Plant"]
    if fault == "scope": recipe["sources"][0]["policy"] = "single_class"
    if fault == "source": execution["steps"].pop(0)
    if fault == "role": manifest["authoring"]["conversion"]["dependencies"][0]["role"] = "exploration"
    if fault == "receipt": manifest["authoring"]["conversion"]["calculations"][1]["evidence_ref"] = OTHER
    with pytest.raises(ManifestError):
        validate_execution(manifest)


def test_bound_runtime_rejects_substituted_evidence():
    manifest, _, raw, plan = fixture()
    read = bind_read(raw, run_id="test", step_id=ID, call_id="call", plan=plan)
    evidence = [{"payload": read, "step_id": ID, "call_id": "call", "source": "sap_read"}]
    store = NS(get_run=lambda _: NS(input={"material": "2"}, result=NS(evidence=evidence)),
               get_agent_run_snapshot=lambda _: {"manifest": manifest})
    def execute():
        return fixed.execute(store, "test", manifest["execution"]["steps"][-1], NS(normalize_plan=lambda p: p))
    assert execute()["workflow_output"]["total_quantity"] == "10"
    read["data"]["results"][0][Q] = "999"
    with pytest.raises(ValueError, match="binding_mismatch"):
        execute()


def test_final_skill_and_prerequisite_retained_with_explicit_blocking_gaps():
    _, _, _, plan = fixture()
    roles = {REF: "final", OTHER: "prerequisite", "ev_ignored": "exploration"}
    source = NS(run_id="run_x", plan={"kind": "sap_business_agents_harness"}, result=NS(
        presentation=None, evidence=[dict(evidence_ref=ref) for ref in roles],
        verification=NS(scope_receipt={"roles": roles, "receipt_ref": "scope_x"},
                        summary_amounts=NS(status="not_requested"), detail_amounts=NS(status="not_requested"),
                        business_facts=NS(status="needs_evidence"), coverage=NS(status="verified"))))
    skill = dict(skill_id="read-thing", read_only=True, validated=True, available=True, output_policy="public",
                 input_schema={"type": "object"}, output_schema={"type": "object"})
    def call(tool, ref, **inputs):
        return dict(call_id=tool, status="completed", tool_name=tool, evidence_ref=ref, safe_input=inputs,
                    output={"ok": True, "skills": [skill]})
    calls = [call("list_all_approved_skills", None), call("sap_query_execute", "ev_ignored", plan=plan),
             call("sap_query_execute", OTHER, plan=plan), call("sap_skill_execute", REF, skill_id="read-thing",
                  input={"Material": "2"}, gap_token="NEVER_COPY")]
    store = NS(list_harness_tool_calls=lambda _: calls)
    factory = AgentDraftService(None, store)
    source_plan = factory._replay_plan(source)
    assert [s["tool"] for s in source_plan["steps"]] == ["sap_read", "skill"]
    assert "NEVER_COPY" not in json.dumps(source_plan)
    info, recipe = conversion.analyze(None, store, source, source_plan)
    assert recipe is None and info["status"] == "needs_review"
    assert {"conversion_source_relation", "conversion_skill_projection", "conversion_projection"} <= {
        g["code"] for g in info["gaps"]}
    manifest = _manifest_from_run("skill-example", "Example", source_plan, "")
    _parameterize_manifest(manifest, source_plan)
    conversion.install(manifest, info, recipe)
    validate_execution(manifest)
    step = manifest["execution"]["steps"][1]
    assert step["request"]["Material"] == "{{input.material}}"
    assert step["sourceContractDigest"] and conversion.skill_matches(step, skill)
    assert not conversion.skill_matches(step, dict(skill, validated=False))
    assert "NEVER_COPY" not in json.dumps(manifest)
    calls[-1]["safe_input"]["input"]["api_key"] = "NEVER_COPY"
    scrubbed = factory._replay_plan(source)
    assert "NEVER_COPY" not in json.dumps(scrubbed)
    info, _ = conversion.analyze(None, store, source, scrubbed)
    assert "conversion_skill_contract" in {g["code"] for g in info["gaps"]}
    calls.pop()
    info, _ = conversion.analyze(None, store, source, factory._replay_plan(source))
    assert "conversion_dependency_missing" in {g["code"] for g in info["gaps"]}


def test_legacy_or_unrepresentable_result_does_not_inherit_pass():
    info, recipe = conversion.analyze(None, None, NS(run_id="run", result=NS(presentation=None)), {})
    assert not recipe and info["gaps"][0]["code"] == "conversion_unverified_source"
    assert info["status"] == "needs_review"


@pytest.mark.parametrize("damage", ["none", "changed_read", "wrong_result", "missing_proof"])
def test_closed_run_to_draft_uses_exact_delivery_and_no_model(tmp_path, damage):
    from tests.test_numeric_aggregation import stock_source, request, spec
    from tests.test_platform_report_delivery import FINAL, submit, bound_payload
    from sap_business_agents_platform.models import RunResult, RunPresentation, Completeness
    broker, store, run, token, ref = stock_source(tmp_path)
    args = request(spec(ref), spec(ref, groups=["Plant"]), {"operation": "count", "group_by": [], "evidence_ref": ref})
    submit(broker, run, token, {**args, "delivery": FINAL})
    verified = RunPresentation.model_validate(bound_payload(broker, run)["presentation"])
    if damage == "wrong_result":
        verified.blocks[0].entries[0].value.zh = "100 EA"
    result = RunResult(run_id=run, mode="free_query", presentation=verified, verification=verified.verification,
                       completeness=Completeness(source_complete=True, business_complete=True),
                       evidence=[dict(evidence_ref=ref)])
    if damage == "changed_read":
        (broker.settings.data_root / "harness" / run / "evidence" / (ref + ".json")).write_text("{}")
    if damage == "missing_proof":
        store.update_harness_state(run, {"submitted_report": None})
    store.update_run(run, status="completed", plan_json={"kind": "sap_business_agents_harness"},
                     result_json=result, thread_id="closed")
    factory = AgentDraftService(broker.settings, store, NS(supports=lambda *_: pytest.fail("Unexpected author")))
    draft = asyncio.run(factory.create_from_run(run, module="MM"))
    from pathlib import Path
    manifest = json.loads((Path(draft.path)/"agent.json").read_text(encoding="utf-8"))
    info = manifest["authoring"]["conversion"]
    assert manifest["validation"]["verdict"] == "NOT_TESTED"
    assert asyncio.run(factory.create_from_run(run, module="MM")).draft_id == draft.draft_id
    if damage != "none":
        assert info["status"] == "needs_review" and info["gaps"]
        assert draft.validation["review_required"]
        assert not any(s["operation"] == fixed.OPERATION for s in manifest["execution"]["steps"])
    else:
        assert info["status"] == "converted" and info["equivalent_on_saved_evidence"]
        steps = manifest["execution"]["steps"]
        assert "MX-432" not in json.dumps(steps)
        assert len(steps) == 2 and len(steps[1]["recipe"]["calculations"]) == 3
        raw, _ = broker._read_evidence(run, ref)
        plan = _render_template(steps[0]["request"], {"input": {"material": "MX-432"}})["plan"]
        out = fixed.evaluate(steps[1]["recipe"], {ID: {**raw, "evidence_ref": ref}}, {ID: plan})["workflow_output"]
        assert (out["total_quantity"], out["unit"], out["record_count"]) == ("3.3", "EA", 3)
        assert [a["groups"] for a in out["calculations"]] == [
            a["groups"] for a in verified.verification.scope_receipt["aggregations"]]
