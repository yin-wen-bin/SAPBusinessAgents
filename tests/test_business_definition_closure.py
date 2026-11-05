"""Synthetic policies are test-only, never deployed business approvals."""
import copy
import hashlib
import json
import socket
import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from sap_business_agents_platform import business_definitions as bd
from sap_business_agents_platform.deterministic_evidence import bind_read, owned_reads, verify_inputs, verify_references
from sap_business_agents_platform.managed_rules import execute_managed_rule, source_digest
from sap_business_agents_platform.source_semantics import assess, catalog, public_assessment
from tests.test_supplier_item_trial_rule import inputs, row, SOURCE, evaluate

CONTEXT = "a" * 64
PLAN = {"service_name": "API_OPLACCTGDOCITEMCUBE_SRV", "odata_version": "2.0",
        "entity_set": "A_OperationalAcctgDocItemCube", "http_method": "GET", "select_fields": [],
        "filters": [{"field": "CompanyCode", "operator": "eq", "value": "C100"},
                    {"field": "PostingDate", "operator": "le", "value": "2022-12-31"}]}


@pytest.fixture
def reviewed(tmp_path, monkeypatch):
    monkeypatch.setattr(bd, "ROOT", tmp_path)
    (tmp_path / "config").mkdir()
    review = tmp_path / "review.json"
    review.write_text('{"owner":"synthetic","historical_scope":"test only"}', encoding="utf-8")
    policy = {"id": "synthetic-policy", "requirement": "supplier_invoice", "source_id": "operational-account-items",
        "system_context_digest": CONTEXT, "company_codes": ["C100"], "valid_from": "2010-01-01", "valid_to": "2022-12-31",
        "date_field": "PostingDate", "company_field": "CompanyCode", "exhaustive": True,
        "review_reference": "review.json", "review_sha256": hashlib.sha256(review.read_bytes()).hexdigest(),
        "rules": [{"when": {"AccountingDocumentType": ["RE", "Y1"]}, "classification": "included"},
                  {"when": {"AccountingDocumentType": ["KZ", "KA"]}, "classification": "excluded"}]}
    path = tmp_path / "config/business-definitions.json"
    def write(policy=policy):
        path.write_text(json.dumps({"version": bd.VERSION, "definitions": [] if policy is None else [policy]}), encoding="utf-8")
        return bd.catalog()
    return policy, write


def owned(rows, *, run_id="offline", step="read"):
    details = assess(PLAN, rows, catalog(), source_complete=True)
    payload = bind_read({"ok": True, "source_complete": True, "row_count": len(rows),
        "data": {"results": rows, "source_complete": True}, "source_semantics": [public_assessment(details)]},
        run_id=run_id, step_id=step, call_id="call-" + step, plan=PLAN)
    return owned_reads([{"source": "sap_read", "step_id": step, "call_id": "call-" + step, "payload": payload}], run_id=run_id)


def proofs(owned, frozen, *, system_context=CONTEXT):
    return bd.make_proofs(owned, run_id="offline", required=["supplier_invoice"], frozen=frozen, system_context=system_context)


def test_absent_definition_is_not_closed_by_observed_type_or_old_pass(reviewed):
    _, write = reviewed
    frozen = write(None)
    reads = owned([row()])
    p = proofs(reads, frozen)
    assert p[0]["verified"] is False
    assert "business_definition_review_required" in p[0]["evidence_gap_codes"]
    with pytest.raises(ValueError, match="complete_unproved"):
        bd.verify_completion({"business_complete": True}, p, ["supplier_invoice"])
    assert bd.preflight_issues({"execution": {"acceptance": {"businessDefinitions": ["supplier_invoice"]}}})


def test_valid_nonempty_definition_reaches_real_sandbox_without_another_read(reviewed):
    _, write = reviewed
    reads = owned([row()])
    primary = next(iter(reads.values()))
    supplemental = owned([row()], step="supplement")
    reads.update(supplemental)
    value = {"run_input": inputs()["run_input"], "sap_query_1": primary,
             "sap_query_2": next(iter(supplemental.values())), bd.INPUT: proofs(reads, write())}
    original = copy.deepcopy(value)
    with patch.object(socket.socket, "connect", side_effect=AssertionError("live network forbidden")):
        output = execute_managed_rule(SOURCE, value, expected_digest=source_digest(SOURCE))
    business = output["workflow_output"]
    assert value == original
    assert business["business_status"] == "reviewed" and business["business_complete"] is True
    assert business["open_invoice_count"] == 1 and business["invoice_definition_complete"] is True
    assert business["records"][0]["invoice_scope_status"] == "invoice"
    assert business["observed_type_open_invoice_count"] == 1
    bd.verify_saved(value[bd.INPUT], owned=reads, run_id="offline", required=["supplier_invoice"], frozen=write(), system_context=CONTEXT)
    bd.verify_completion(output, value[bd.INPUT], ["supplier_invoice"])
    verify_references(output, set(reads), definition_refs={p["evidence_ref"] for p in value[bd.INPUT]})
    with pytest.raises(ValueError):
        verify_references({"invoice_definition_evidence_refs": list(reads)}, set(reads))


@pytest.mark.parametrize("mutation", ["tenant", "company", "old_date", "new_date", "unknown_type", "missing_origin", "ambiguous"])
def test_context_period_unknown_and_ambiguous_records_remain_blocked(reviewed, mutation):
    policy, write = reviewed
    r = row()
    context = CONTEXT
    if mutation == "tenant": context = "b" * 64
    if mutation == "company": r["CompanyCode"] = "OTHER"
    if mutation == "old_date": r["PostingDate"] = "2009-12-31"
    if mutation == "new_date": r["PostingDate"] = "2023-01-01"
    if mutation == "unknown_type": r["AccountingDocumentType"] = "UNREVIEWED"
    if mutation == "missing_origin": policy["rules"][0]["when"]["OriginDocument"] = ["confirmed"]
    if mutation == "ambiguous": policy["rules"].append(copy.deepcopy(policy["rules"][0]))
    p = proofs(owned([r]), write(policy), system_context=context)
    assert p[0]["verified"] is False and p[0]["records"][0]["classification"] == "unknown"


@pytest.mark.parametrize("mutation", ["review", "traversal", "unapproved", "duplicate_id", "invalid_rule"])
def test_review_material_integrity_and_registry_structure(reviewed, mutation):
    policy, write = reviewed
    if mutation == "review": policy["review_sha256"] = "0" * 64
    if mutation == "traversal": policy["review_reference"] = "../outside.json"
    if mutation == "unapproved": policy["exhaustive"] = False
    if mutation == "duplicate_id": policy["id"] = None
    if mutation == "invalid_rule": policy["rules"][0]["when"] = {}
    with pytest.raises((ValueError, TypeError)):
        write(policy)


def test_proof_cannot_be_replayed_on_another_run_or_modified_rows(reviewed):
    _, write = reviewed
    frozen = write()
    reads = owned([row()])
    p = proofs(reads, frozen)
    for mutation in ("run", "class", "source"):
        bad = copy.deepcopy(p)
        if mutation == "run": bad[0]["run_id"] = "another"
        if mutation == "class": bad[0]["records"][0]["classification"] = "excluded"
        if mutation == "source": bad[0]["source_digest"] = "sha256:" + "0" * 64
        with pytest.raises(ValueError):
            bd.verify_saved(bad, owned=reads, run_id="offline", required=["supplier_invoice"], frozen=frozen, system_context=CONTEXT)
    with pytest.raises(ValueError):
        verify_inputs(next(iter(reads.values())), run_id="another", owned=reads)


def test_full_population_not_re_y1_supplement_determines_invoice_universe(reviewed):
    policy, write = reviewed
    policy["rules"][0]["when"]["AccountingDocumentType"].append("ZINV")
    rows = [row(), row(AccountingDocument="SECOND", AccountingDocumentType="ZINV")]
    reads = owned(rows)
    primary = next(iter(reads.values()))
    supplemental = owned([rows[0]], step="supplement")
    reads.update(supplemental)
    value = {"run_input": inputs()["run_input"], "sap_query_1": primary,
        "sap_query_2": next(iter(supplemental.values())), bd.INPUT: proofs(reads, write(policy))}
    output = evaluate(value)
    assert output["record_count"] == 2 and output["observed_type_open_invoice_count"] == 1
    assert output["open_invoice_count"] == 2 and output["business_complete"] is True


def test_empty_context_and_duplicate_keys_cannot_manufacture_definition_approval(reviewed):
    _, write = reviewed
    assert proofs(owned([]), write(), system_context=None)[0]["verified"] is False
    assert proofs(owned([row(), row()]), write())[0]["verified"] is False
    assert proofs(owned([]), write())[0]["verified"] is True


def test_requirements_are_opt_in_and_output_enums_do_not_approve_coverage():
    assert bd.requirements({}) == []
    for value in (True, ["supplier_invoice", "supplier_invoice"], ["../policy"]):
        with pytest.raises(ValueError):
            bd.requirements({"execution": {"acceptance": {"businessDefinitions": value}}})


@pytest.mark.parametrize("provider", ["codex", "workbuddy"])
@pytest.mark.parametrize("mutation", [None, "classification", "count", "unproved_definition"])
def test_native_report_validation_and_handoff_share_exact_definition_guard(tmp_path, reviewed, provider, mutation):
    from tests.test_runtime_report_contract import make_broker, report
    from sap_business_agents_platform.runtime_contract import RuntimeContractError
    policy, write = reviewed
    context = tmp_path / "context.env"
    context.write_text("synthetic-context", encoding="utf-8")
    policy["system_context_digest"] = hashlib.sha256(context.read_bytes()).hexdigest()
    frozen = write(policy)
    keys = ["company_code", "fiscal_year", "accounting_document", "accounting_document_item"]
    fields = keys + ["record_kind", "invoice_scope_status"]
    spec = {"record_fields": fields, "metric_fields": ["open_invoice_count"],
        "source_semantics": {"version": "1.0", "view": "account_items", "ledgerScope": None,
            "categories": ["posted_normal", "posted_special", "noted_item"], "configurationTime": "posting_date"},
        "business_definition_requirements": ["supplier_invoice"], "business_definition_digest": frozen["digest"],
        "business_definition_keys": keys}
    if mutation == "unproved_definition":
        write(None)  # A changed approval binding cannot acquire a valid report.
    broker, store, run, token = make_broker(tmp_path, acceptance=spec, runtime={"provider_id": provider,
        "sdk_id": "synthetic-" + provider, "configuration_digest": "synthetic"})
    broker.settings = replace(broker.settings, sap_env_file=context)
    raw = {"rows": [row()], "source_complete": True}
    ref = broker._save_evidence(run, "sap_live", raw)
    details = assess(PLAN, raw["rows"], catalog(), source_complete=True)
    store.begin_harness_tool_call(call_id="primary", run_id=run, tool_name="sap_query_execute", request_hash=ref, safe_input={"plan": PLAN})
    store.complete_harness_tool_call("primary", status="completed", output={"ok": True, "source_complete": True,
        "evidence_ref": ref, "source_type": "sap_live", "row_count": 1,
        "source_semantics": [public_assessment(details)]}, evidence_ref=ref)
    canonical = dict(zip(keys, [row()[k] for k in details["technical_key"]]))
    canonical["invoice_scope_status"] = "not_invoice" if mutation == "classification" else "invoice"
    canonical["record_kind"] = "posted_normal"
    projection = {"records": [{**canonical, "evidence_refs": [ref]}],
        "metrics": {"open_invoice_count": 0 if mutation == "count" else 1}, "business_status": "reviewed",
        "source_complete": True, "evidence_complete": True, "business_complete": True,
        "evidence_gap_codes": [], "evidence_refs": [ref]}
    text = lambda v: {"zh": str(v), "en": str(v)}
    candidate = report(blocks=[{"type": "table", "evidence_refs": [ref],
        "columns": [{"key": k, "label": text(k)} for k in fields],
        "rows": [{"values": [text(canonical[k]) for k in fields], "evidence_refs": [ref]}]},
        {"type": "metrics", "evidence_refs": [ref], "metrics": [{"id": "open_invoice_count",
            "label": text("open_invoice_count"), "value": text(projection["metrics"]["open_invoice_count"])}]
            + [{"id": k, "label": text(k), "value": text(str(projection[k]).lower()), "evidence_refs": [ref]}
               for k in ("business_status", "source_complete", "evidence_complete", "business_complete")]}])
    async def scenario():
        with patch.object(socket.socket, "connect", side_effect=AssertionError("live network forbidden")):
            result = await broker.handle(run, token, "sap_final_report_validate", {"report": candidate, "acceptance_projection": projection})
            if mutation:
                assert not result["ok"] and result["validation_ref"] is None
                assert any(i["code"].startswith("business_definition_") for i in result["validation_issues"]), result
            else:
                assert result["ok"], result["validation_issues"]
                broker.assert_source_reassessment_current(run, validation_ref=result["validation_ref"])
                context.write_text("changed-synthetic-context", encoding="utf-8")
                with pytest.raises(RuntimeContractError, match="business_definition_revalidation_required"):
                    broker.assert_source_reassessment_current(run, validation_ref=result["validation_ref"])
    asyncio.run(scenario())
