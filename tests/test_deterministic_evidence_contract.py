"""Real deterministic coordinator, local rule, persistence and trial completion.

Synthetic metadata/rows only; no model, SAP, credentials or production state.
"""
import asyncio
import copy
import hashlib
import json
from dataclasses import replace
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from sap_business_agents_platform.acceptance import agent_execution_digest
from sap_business_agents_platform.deterministic_evidence import bind_read, owned_reads, verify_inputs, verify_references
from sap_business_agents_platform.deterministic_result import completion
from sap_business_agents_platform.engine import RunCoordinator, _default_presentation, _step_execution_envelope
from sap_business_agents_platform.managed_rules import source_digest
from sap_business_agents_platform.models import RunCreate, RunMode, RunResult, RunStatus, utc_now
from tests.test_agent_lifecycle import _service
from tests.test_source_semantics import gl_plan
from tests.test_source_semantics_flow import provider_with_memory_http


RULE = '''def evaluate(inputs):
    evidence = inputs["evidence"]
    proof = evidence["source_semantics"][0]
    rows = [{"key": "|".join(item["source_key"]), "kind": item["record_kind"],
        "evidence_refs": evidence["evidence_refs"]} for item in proof["records"]]
    report = {"headline": {"zh": "项目核查", "en": "Item review"}, "records": rows,
        "columns": [{"key": "key", "label": {"zh": "项目", "en": "Item"}},
            {"key": "kind", "label": {"zh": "分类", "en": "Classification"}}],
        "metrics": [{"id": "count", "label": {"zh": "可确认数", "en": "Established count"}, "value": None}]}
    definitions = inputs.get("business_definition_proofs")
    complete = proof["business_complete"] and (definitions is None or bool(definitions)
        and all(item["verified"] is True for item in definitions))
    output = {"records": rows, "source_complete": evidence["source_complete"],
        "evidence_complete": complete, "business_complete": complete,
        "business_status": "reviewed" if complete else "needs_evidence",
        "evidence_gap_codes": [] if complete else ["historical_classification_proof_missing"],
        "evidence_refs": evidence["evidence_refs"], "business_report": report}
    return {"source_complete": True, "workflow_output": output, "business_report": report}
'''


@pytest.mark.parametrize("provider", ["codex", "workbuddy"])
@pytest.mark.parametrize("unknown", [False, True])
@pytest.mark.parametrize("definition_state", ["legacy", "missing", "approved", "forged"])
def test_read_rule_result_trial_end_to_end(tmp_path, monkeypatch, provider, unknown, definition_state):
    service, store, settings = _service(tmp_path)
    package = service._blank_package("offline-contract", "FI", {"zh": "离线夹具", "en": "Offline fixture"})
    package["rules"] = RULE
    package["manifest"]["managedRule"] = {"path": "src/rules.py", "entrypoint": "evaluate", "sha256": source_digest(RULE)}
    execution = package["manifest"]["execution"]
    package["manifest"]["workflow"][0]["executionStepIds"] = ["read", "calculate"]
    execution["steps"] = [
        {"id": "read", "executor": "sap_read", "operation": "execute_plan", "readOnly": True, "request": {"plan": gl_plan()}},
        {"id": "calculate", "executor": "rule", "operation": "managed_agent_rule", "inputMapping": {"evidence": "{{steps.read.output}}"}},
    ]
    if definition_state != "legacy":
        from sap_business_agents_platform import business_definitions as bd
        from sap_business_agents_platform.source_semantics import catalog
        monkeypatch.setattr(bd, "ROOT", tmp_path)
        settings = replace(settings, sap_env_file=tmp_path / "sap-test.env")
        settings.sap_env_file.write_text("SYNTHETIC_CONTEXT=offline", encoding="utf-8")
        review = tmp_path / "review.txt"
        review.write_text("Synthetic GL record definition, test only", encoding="utf-8")
        policy = {"id": "synthetic", "requirement": "supplier_invoice", "source_id": catalog()["sources"][0]["id"],
            "system_context_digest": bd.context_digest(settings), "company_codes": ["1710"],
            "valid_from": "2010-01-01", "valid_to": "2022-12-31", "date_field": "PostingDate",
            "company_field": "CompanyCode", "exhaustive": True, "review_reference": "review.txt",
            "review_sha256": hashlib.sha256(review.read_bytes()).hexdigest(),
            "rules": [{"when": {"BusinessTransactionType": ["RFBU"]}, "classification": "included"}]}
        (tmp_path / "config").mkdir()
        (tmp_path / "config/business-definitions.json").write_text(json.dumps({"version": bd.VERSION,
            "definitions": [policy] if definition_state == "approved" else []}), encoding="utf-8")
        execution["acceptance"]["businessDefinitions"] = ["supplier_invoice"]
        if definition_state == "forged":
            execution["steps"][1]["inputMapping"][bd.INPUT] = [{"verified": True}]
    execution["outputSchema"] = {"type": "object", "properties": {
        "source_complete": {"type": "boolean"}, "business_complete": {"type": "boolean"},
        "evidence_complete": {"type": "boolean"}, "business_status": {"type": "string"},
        "records": {"type": "array", "items": {"type": "object", "properties": {
            "key": {"type": "string", "title": {"zh": "项目", "en": "Item"}},
            "kind": {"type": "string", "title": {"zh": "分类", "en": "Classification"}},
            "evidence_refs": {"type": "array", "items": {"type": "string"}, "title": {"zh": "证据", "en": "Evidence"}},
        }}},
        "business_report": {"type": "object"}, "evidence_refs": {"type": "array", "items": {"type": "string"}},
        "evidence_gap_codes": {"type": "array", "items": {"type": "string"}},
    }, "additionalProperties": False}
    for key, schema in execution["outputSchema"]["properties"].items():
        schema["title"] = {"zh": key, "en": key}
    package["manifest"]["outputs"] = {lang: list(execution["outputSchema"]["properties"]) for lang in ("zh", "en")}
    execution["outputMapping"] = {key: "{{steps.calculate.output.workflow_output." + key + "}}" for key in execution["outputSchema"]["properties"]}
    rid, did = "acceptance_offline_" + provider, "draft_offline"
    draft = {"draft_id": did, "agent_id": "offline-contract", "source_type": "blank", "status": "draft",
        "revision": 1, "path": str(tmp_path/"draft"), "metadata": {}, "validation": {}, "created_at": utc_now(), "updated_at": utc_now()}
    store.save_agent_authoring_draft(draft, package=package)
    op = store.reserve_agent_operation(did, 1, "trial")
    report = {"type": "trial", "run_id": rid, "revision": 1, "operation_id": op["operation_id"],
        "status": "running", "verdict": "pending", "execution_digest": agent_execution_digest(package["manifest"], RULE)}
    store.create_run(rid, RunCreate(mode=RunMode.agent, agentId="offline-contract", input={}))
    store.save_agent_run_snapshot(rid, package["manifest"], rules_source=RULE, draft_id=did, revision=1)
    store.save_agent_validation_attempt(draft_id=did, run_id=rid, revision=1, report=report, report_digest=None)
    draft.update(status="validating", validation_run_id=rid, metadata={"trial": report, "runtime_snapshot": {"provider_id": provider}})
    store.save_agent_authoring_draft(draft, expected_revision=1, operation_id=op["operation_id"])
    store.update_agent_operation(did, op["operation_id"], detail={"trial": report})
    sap, trace = provider_with_memory_http(tmp_path, {"SpecialGLCode": "UNPROVEN"} if unknown else None)
    owner = RunCoordinator(settings, store, service.agents, sap, SimpleNamespace(), SimpleNamespace())
    # Real coordinator, Provider validator/metadata/query transport, managed-rule
    # subprocess and lifecycle. Only the external HTTP and SDK boundary is fake.
    async def scenario():
        with patch.object(socket.socket, "connect", side_effect=AssertionError("live network forbidden")):
            await owner._execute_scheduled_run(rid)
    asyncio.run(scenario())
    run = store.get_run(rid)
    if definition_state == "forged":
        assert run.status == RunStatus.failed and run.error["code"] == "business_definition_input_reserved"
        assert store.get_agent_authoring_revision(did, 1)["package"]["manifest"]["validation"]["executable"] is False
        return
    assert run.error is None, run.error
    assert trace.count("data") == 1
    complete = not unknown and definition_state != "missing"
    assert run.status == (RunStatus.completed if complete else RunStatus.inconclusive), store.get_harness_state(rid).get("business_definition_proofs")
    output = run.result.workflow_output
    assert output["records"][0]["kind"] == ("unknown" if unknown else "posted_normal")
    assert output["evidence_refs"] == run.result.evidence[0]["payload"]["evidence_refs"]
    assert run.result.completeness.business_complete is complete
    main = next(b for b in run.result.presentation.blocks if b.title and b.title.zh == "业务记录")
    assert main.type == "key_value" and len(main.entries) == 2  # existing single-record layout
    trial = service.validation_report(did)["trial"]
    assert trial["verdict"] == ("PASS" if complete else "INCONCLUSIVE")
    assert trial["evidence_complete"] is complete and trial["business_complete"] is complete
    assert store.get_agent_authoring_draft(did)["validation"] == {}
    assert store.get_agent_authoring_revision(did, 1)["package"]["manifest"]["validation"]["executable"] is False
    before = store.get_agent_validation_attempt(did, rid)
    service.validation_report(did)
    assert store.get_agent_validation_attempt(did, rid) == before


def test_nested_negative_and_gap_cannot_be_overridden_by_outer_success():
    value = {"business_complete": True, "workflow_output": {"records": [{"business_complete": True}],
        "source_complete": True, "evidence_complete": False, "business_complete": False,
        "evidence_gap_codes": ["missing_historical_proof"]}}
    assert completion(value)["business_complete"] is False
    assert completion(value)["missing_evidence"] == ["missing_historical_proof"]
    summary = _step_execution_envelope({"executor": "rule"}, value, execution_status="completed")
    assert summary["evidence_complete"] is False and summary["evidence_status"] == "partial"
    # Ordinary row facts and business-process statuses are not completeness flags.
    assert completion({"business_complete": True, "records": [{"business_complete": False}]})["business_complete"] is True
    assert completion({"business_status": "inconclusive"})["business_complete"] is None
    assert completion({"business_complete": "true"})["business_complete"] is False
    assert completion({"business_complete": True, "evidence_gap_codes": ["gap"]})["business_complete"] is False


def test_owned_reference_integrity_scope_and_retransmission():
    payload = bind_read({"ok": True, "source_complete": True, "data": {"results": [{"key": "item"}]}},
        run_id="r", step_id="read", call_id="c", plan={"http_method": "GET"})
    envelope = {"call_id": "c", "step_id": "read", "source": "sap_read", "payload": payload}
    owned = owned_reads([envelope], run_id="r")
    verify_inputs({"evidence": payload}, run_id="r", owned=owned)
    verify_references({"records": [{"classification_evidence_refs": payload["evidence_refs"]}]}, set(owned))
    for field, value in [("call_id", "other"), ("step_id", "other"), ("source", "untrusted")]:
        with pytest.raises(ValueError): owned_reads([{**envelope, field: value}], run_id="r")
    with pytest.raises(ValueError): verify_inputs(payload, run_id="other-run", owned=owned)
    with pytest.raises(ValueError): verify_inputs(payload, run_id="r", owned={})
    with pytest.raises(ValueError): verify_inputs({"source_semantics": [{"business_complete": True}]}, run_id="r", owned=owned)
    forged = copy.deepcopy(payload); forged["data"]["results"][0]["key"] = "tampered"
    with pytest.raises(ValueError): verify_inputs(forged, run_id="r", owned=owned)
    with pytest.raises(ValueError): verify_references({"evidence_refs": ["made-up"]}, set(owned))
    with pytest.raises(ValueError): bind_read(payload, run_id="r", step_id="read", call_id="c", plan={})


def test_legacy_column_alias_renders_real_rows_and_unknown_metric_not_zero():
    report = {"records": [{"key": "a"}, {"key": "b"}], "columns": [{"key": "key", "label": {"zh": "项目", "en": "Item"}}],
        "metrics": [{"id": "count", "value": None}]}
    value = RunResult(run_id="display-only", mode=RunMode.agent, rule_results=[{"business_report": report}])
    presentation = _default_presentation(value)
    assert len(next(b for b in presentation.blocks if b.type == "table").rows) == 2
    assert next(b for b in presentation.blocks if b.type == "metrics").metrics[0].value.zh == "尚不能确定"
    report["record_columns"] = []  # canonical declaration wins, no fallback.
    value.rule_results = [{"business_report": report}]
    assert not any(b.type == "table" for b in _default_presentation(value).blocks)


def test_case_alias_requires_owned_transport_and_cannot_prove_classification():
    from sap_business_agents_platform.deterministic_evidence import legacy_case_refs
    payload = bind_read({"case_id": "case-valid", "data": {"results": [{"case_id": "row-not-proof"}]}},
        run_id="r", step_id="read", call_id="c", plan={"http_method": "GET"})
    owned = owned_reads([{"call_id": "c", "step_id": "read", "source": "sap_read", "payload": payload}], run_id="r")
    aliases = legacy_case_refs(owned)
    assert aliases == {"case-valid"}
    verify_references({"evidence_refs": ["case-valid"]}, set(owned), case_refs=aliases)
    for field, ref in [("evidence_refs", "row-not-proof"), ("evidence_refs", "other-run-case"),
                       ("classification_evidence_refs", "case-valid")]:
        with pytest.raises(ValueError):
            verify_references({field: [ref]}, set(owned), case_refs=aliases)


def test_historical_contradiction_is_visible_without_changing_saved_verdict():
    from sap_business_agents_platform.business_result_display import project
    from sap_business_agents_platform.models import RunPresentation
    result = {"completeness": {"business_complete": True},
        "workflow_output": {"evidence_complete": False},
        "presentation": {"schema_version": "1.0", "title": {"zh": "原结果", "en": "Saved"}, "blocks": []}}
    before = copy.deepcopy(result)
    view = project(result, {"properties": {}})["result"]
    assert result == before and view["completeness"]["business_complete"] is True
    assert view["presentation"]["blocks"][0]["title"]["zh"] == "历史完成标记与证据不一致"
    RunPresentation.model_validate(view["presentation"])
    assert len(project(view, {"properties": {}})["result"]["presentation"]["blocks"]) == 1


def test_saved_main_table_recovery_is_display_only_and_respects_field_visibility():
    from sap_business_agents_platform.business_result_display import project
    output = {"records": [{"document": "x", "internal": "do-not-display"}],
        "business_report": {"records": [{"document": "x", "internal": "do-not-display"}],
            "columns": [{"key": "document"}, {"key": "internal"}]}}
    result = {"workflow_output": output, "presentation": {"schema_version": "1.0", "title": {"zh": "原结果", "en": "Saved"}, "blocks": []}}
    schema = {"properties": {"records": {"items": {"properties": {"document": {"type": "string"},
        "internal": {"type": "string", "x-sapba-internal": True}}}}}}
    before = copy.deepcopy(result)
    view = project(result, schema)
    assert result == before and len(view["result"]["presentation"]["blocks"]) == 1
    block = view["result"]["presentation"]["blocks"][0]
    assert [c["key"] for c in block["columns"]] == ["document"]
    assert block["rows"][0]["values"] == [{"zh": "x", "en": "x"}]
    assert len(project(view["result"], schema)["result"]["presentation"]["blocks"]) == 1
    schema["properties"]["records"]["x-sapba-display"] = {"visible": False}
    assert project(result, schema)["result"]["presentation"]["blocks"] == []


def test_trial_sync_rejects_old_shape_contradiction_without_rewriting_completed_history(tmp_path, monkeypatch):
    from sap_business_agents_platform.models import AgentAuthoringCreate
    service, store, _ = _service(tmp_path)
    draft = asyncio.run(service.create(AgentAuthoringCreate(source="blank", agentId="sync-contract", module="FI")))
    did, rid = draft["draft_id"], "offline-terminal"
    draft.update(status="validating", validation_run_id=rid)
    store.save_agent_authoring_draft(draft)
    store.save_agent_validation_attempt(draft_id=did, run_id=rid, revision=1, report={"type": "trial"}, report_digest=None)
    result = SimpleNamespace(tool_calls=[], errors=[],
        workflow_output={"business_status": "inconclusive", "source_complete": True, "evidence_complete": False},
        completeness=SimpleNamespace(source_complete=True, business_complete=True),
        rule_results=[{"business_report": {"metrics": [{"id": "count", "value": 1}]},
            "workflow_output": {"evidence_gap_codes": ["proof_missing"]}}],
        presentation={"blocks": [{"type": "metrics", "metrics": [{"id": "count", "value": "1"}]}]})
    monkeypatch.setattr(store, "get_run", lambda _: SimpleNamespace(status=RunStatus.completed, completed_at=utc_now(), error=None, result=result))
    trial = service.validation_report(did)["trial"]
    assert trial["verdict"] == "INCONCLUSIVE" and not trial["evidence_complete"]
    assert trial["missing_evidence"] == ["proof_missing"]
    # Immutable legacy attempt must not be rewritten by the new reader.
    legacy = {"type": "trial", "verdict": "PASS", "completed_at": utc_now(), "legacy": True}
    store.save_agent_validation_attempt(draft_id=did, run_id=rid, revision=1, report=legacy,
        report_digest="original-history", completed_at=legacy["completed_at"])
    before = store.get_agent_validation_attempt(did, rid)
    assert service.validation_report(did)["trial"]["verdict"] == "PASS"
    assert store.get_agent_validation_attempt(did, rid) == before
