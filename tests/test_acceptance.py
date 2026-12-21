from __future__ import annotations

import json
import io
from datetime import date
from pathlib import Path

import pytest

from sap_business_agents_platform.acceptance import (
    CanonicalTestCase,
    agent_execution_digest,
    canonical_hash,
    compare_semantic_results,
    runtime_acceptance_identity,
    validate_direct_baseline,
)
from sap_business_agents_platform.acceptance_contract import contract_issues
from scripts.run_three_stage_acceptance import (
    _acceptance_prompt,
    _finalize_normalized,
    _limitation_codes,
    _normalize_acceptance_projection,
    _normalize_run,
    _normalize_record,
    _read_fixed_result,
    _read_sensitive_inputs_from_stdin,
    _extract_record_scope,
    _validate_projection_matches_visible_report,
)
from scripts.run_three_stage_campaign import (
    _matched_free_run_id,
    _read_sensitive_case_inputs,
    _terminal_acceptance,
    _validate_campaign,
    _validate_skill_gates,
)
from scripts.verify_agent_acceptance_campaign import verify_campaign
from scripts.promote_three_stage_acceptance import baseline_report
from scripts.build_material_shortage_direct_baseline import select_qualified_coverage


CONTRACT = {
    "business_keys": ["document", "item", "ledger"],
    "facts": ["as_of_status", "clearing_document"],
    "decimal_fields": ["amount"],
    "currency_fields": ["currency"],
    "metrics": ["open_items"],
    "required_limitations": ["bank_settlement_not_proven"],
}


def test_runtime_acceptance_identity_ignores_session_metadata() -> None:
    first = {
        "provider_id": "codex",
        "sdk_id": "codex-python-sdk",
        "version": "0.147.0",
        "model": "gpt-5.6-sol",
        "configuration_digest": "configuration-v1",
        "selected_at": "2026-09-05T10:00:00+08:00",
        "capabilities": ["planning", "tool_calling"],
    }
    second = {
        **first,
        "selected_at": "2026-09-05T11:00:00+08:00",
        "capabilities": ["tool_calling", "planning", "streaming"],
    }

    assert runtime_acceptance_identity(first) == runtime_acceptance_identity(second)
    assert canonical_hash(runtime_acceptance_identity(first)) == canonical_hash(
        runtime_acceptance_identity(second)
    )
    assert runtime_acceptance_identity({**second, "model": "gpt-6-astra"}) != (
        runtime_acceptance_identity(first)
    )


def test_v2_evidence_gaps_do_not_become_unexpected_scope_limitations():
    case = CanonicalTestCase.from_dict({
        "schema_version": "2.0", "case_id": "gap-separation", "agent_id": "ar-collection",
        "question": {"zh": "测试", "en": "Test"}, "input": {}, "business_conditions": {},
        "expected_grain": ["customer"], "expected_output": {
            "record_fields": ["customer"], "metric_ids": [], "minimum_primary_evidence_rows": 0,
            "allow_empty_result": True, "evidence_scope": "complete"}})
    contract = {"schema_version": "2.0", "business_keys": ["customer"], "facts": [],
                "metrics": [], "required_limitations": []}
    rule = {"business_status": "inconclusive", "source_complete": True,
            "evidence_complete": False, "business_complete": False,
            "evidence_gaps": ["date_missing"], "business_report": {
                "records": [], "metrics": [], "missing_evidence": ["date_missing"], "limitations": []}}
    value = _normalize_run({"result": {"rule_results": [rule]}}, case, contract)
    assert value["evidence_gap_codes"] == ["date_missing"]
    assert value["limitations"] == []


def test_fixed_agent_prefers_typed_workflow_records_and_inherits_completeness():
    case = CanonicalTestCase.from_dict({
        "schema_version": "2.0", "case_id": "typed-output", "agent_id": "po-status",
        "question": {"zh": "测试", "en": "Test"}, "input": {}, "business_conditions": {},
        "expected_grain": ["purchase_order"], "expected_output": {
            "record_fields": ["purchase_order", "receipt_status"], "metric_ids": [],
            "minimum_primary_evidence_rows": 1, "allow_empty_result": False,
            "evidence_scope": "complete"}})
    contract = {
        "business_keys": ["purchase_order"],
        "facts": ["receipt_status", "source_complete", "evidence_complete"],
        "metrics": [], "required_limitations": ["scope_limit"],
        "field_aliases": {}, "input_defaults": {}, "constant_defaults": {},
        "boolean_fields": ["source_complete", "evidence_complete"],
    }
    workflow_record = {"purchase_order": "1", "receipt_status": "fully_received"}
    report_record = {
        "purchase_order": "1",
        "receipt_status": {"zh": "全部入库", "en": "Fully received"},
    }
    run = {"result": {"rule_results": [{
        "business_status": "normal", "source_complete": True,
        "evidence_complete": True, "business_complete": True,
        "workflow_output": {"records": [workflow_record]},
        "business_report": {
            "records": [report_record], "metrics": [],
            "findings": [{"code": "SCOPE_LIMIT"}],
        },
    }]}}

    normalized = _normalize_run(run, case, contract)

    assert normalized["records"] == [{
        "purchase_order": "1",
        "receipt_status": "fully_received",
        "source_complete": True,
        "evidence_complete": True,
        "business_status": "normal",
    }]
    assert normalized["limitations"] == ["scope_limit"]


def test_acceptance_projection_enforces_status_domain_and_normalizes_boolean_facts():
    case = CanonicalTestCase.from_dict({
        "schema_version": "2.0", "case_id": "status-domain", "agent_id": "po-status",
        "question": {"zh": "测试", "en": "Test"}, "input": {}, "business_conditions": {},
        "expected_grain": ["purchase_order"], "expected_output": {
            "record_fields": ["purchase_order", "delivery_complete"], "metric_ids": [],
            "minimum_primary_evidence_rows": 1, "allow_empty_result": False,
            "evidence_scope": "complete"}})
    contract = {
        "business_keys": ["purchase_order"], "facts": ["delivery_complete"],
        "metrics": [], "required_limitations": [], "field_aliases": {},
        "input_defaults": {}, "constant_defaults": {},
        "boolean_fields": ["delivery_complete"],
        "business_status_values": ["normal", "attention", "inconclusive"],
    }
    projection = {
        "records": [{"purchase_order": "1", "delivery_complete": "true"}],
        "metrics": {}, "business_status": "normal", "source_complete": True,
        "evidence_complete": True, "business_complete": True,
        "evidence_gap_codes": [], "evidence_refs": ["ev_1"],
    }

    normalized = _normalize_acceptance_projection(projection, case, contract)
    assert normalized["records"][0]["delivery_complete"] is True

    with pytest.raises(ValueError, match="outside the declared output contract"):
        _normalize_acceptance_projection(
            {**projection, "business_status": "fully_received"}, case, contract
        )


def test_versioned_free_query_visible_report_uses_report_adapter() -> None:
    case = CanonicalTestCase.from_dict({
        "schema_version": "2.0",
        "case_id": "candidate-orders",
        "agent_id": "po-sales-impact",
        "question": {"zh": "查找候选销售订单", "en": "Find candidate sales orders"},
        "input": {"purchase_order": ["4500000114"]},
        "business_conditions": {},
        "expected_grain": ["sales_order"],
        "expected_output": {
            "record_fields": ["sales_order"],
            "metric_ids": [],
            "minimum_primary_evidence_rows": 1,
            "allow_empty_result": False,
            "evidence_scope": "complete",
        },
    })
    contract = {
        "contract_version": "1.0",
        "schema_version": "2.0",
        "business_keys": ["sales_order"],
        "facts": [],
        "metrics": [],
        "required_limitations": [],
        "field_aliases": {},
        "input_defaults": {},
        "constant_defaults": {},
        "record_schemas": {"sales_order": {"type": "string"}},
        "metric_schemas": {},
        "business_status_values": ["normal", "attention", "inconclusive"],
    }
    projection = {
        "records": [{"sales_order": "5706"}],
        "metrics": {},
        "business_status": "attention",
        "source_complete": True,
        "evidence_complete": True,
        "business_complete": True,
        "evidence_gap_codes": [],
        "evidence_refs": ["ev_1"],
    }
    run = {
        "result": {
            "acceptance_projection": projection,
            "completeness": {
                "source_complete": True,
                "evidence_complete": True,
                "business_complete": True,
            },
            "presentation": {
                "blocks": [
                        {
                            "type": "table",
                            "columns": [{"key": "sales_order"}],
                            "rows": [{"values": ["5706"]}],
                        },
                        {
                            "type": "metrics",
                            "metrics": [
                                {"id": "business_status", "value": "attention"},
                                {"id": "source_complete", "value": "true"},
                                {"id": "evidence_complete", "value": "true"},
                                {"id": "business_complete", "value": "true"},
                            ],
                        },
                    ]
                },
            }
        }

    comparison = _validate_projection_matches_visible_report(
        run, projection, case, contract
    )

    assert comparison.verdict == "MATCH"
    assert comparison.differences == ()

    run["result"]["presentation"]["blocks"][0]["rows"][0]["values"][0] = "5707"
    mismatch = _validate_projection_matches_visible_report(
        run, projection, case, contract
    )
    assert mismatch.verdict == "MISMATCH"
    assert mismatch.differences == (
        {
            "code": "acceptance_projection_visible_records_mismatch",
            "field": "sales_order",
            "locale": "zh",
            "path": "/report/blocks/0/rows/0/values/0/zh",
            "projection_path": "/acceptance_projection/records/0/sales_order",
            "constraint": "canonical_value_mismatch",
            "expected_type": "str",
            "actual_type": "str",
            "actual_kind": "noncanonical_value",
            "repair_action": "Render exactly the canonical value at projection_path in both locale cells. Do not modify the projection, source rows, scope or evidence to make the display agree.",
        },
    )
    diagnostic = json.dumps(mismatch.differences)
    assert "5706" not in diagnostic
    assert "5707" not in diagnostic


def test_acceptance_prompt_declares_business_status_domain():
    case = CanonicalTestCase.from_dict({
        "schema_version": "2.0", "case_id": "status-prompt", "agent_id": "po-status",
        "question": {"zh": "测试", "en": "Test"}, "input": {}, "business_conditions": {},
        "expected_grain": ["purchase_order"], "expected_output": {
            "record_fields": ["purchase_order"], "metric_ids": [],
            "minimum_primary_evidence_rows": 0, "allow_empty_result": True,
            "evidence_scope": "complete"}})
    prompt = _acceptance_prompt(case, {
        "business_keys": ["purchase_order"], "facts": [], "metrics": [],
        "required_limitations": [],
        "business_status_values": ["normal", "attention", "inconclusive"],
    })
    assert "must be one of [normal, attention, inconclusive]" in prompt


def test_agent_execution_digest_changes_with_managed_rule_source() -> None:
    manifest = {
        "execution": {"mode": "deterministic", "steps": []},
        "managedRule": {"entrypoint": "evaluate", "sha256": "sha256:" + "a" * 64},
    }

    first = agent_execution_digest(manifest, "def evaluate(value):\n    return value\n")
    second = agent_execution_digest(manifest, "def evaluate(value):\n    return {}\n")

    assert first != second


def test_agent_execution_digest_binds_explicit_relationship_policy() -> None:
    legacy = {"execution": {"mode": "deterministic", "steps": []}}
    advisory = {
        "execution": {
            "mode": "deterministic",
            "steps": [],
            "relationshipPolicy": "advisory",
        }
    }

    assert agent_execution_digest(legacy) != agent_execution_digest(advisory)


def test_complete_zero_case_may_declare_zero_primary_evidence_rows() -> None:
    value = {
        "schema_version": "2.0",
        "case_id": "complete-zero",
        "agent_id": "ar-cash-application",
        "question": {"zh": "零结果", "en": "Zero result"},
        "input": {},
        "business_conditions": {},
        "expected_grain": ["company_code"],
        "expected_output": {
            "record_fields": ["company_code"],
            "metric_ids": [],
            "minimum_primary_evidence_rows": 0,
            "allow_empty_result": True,
            "evidence_scope": "complete",
        },
    }

    assert CanonicalTestCase.from_dict(value).expected_output is not None


def test_nonempty_case_cannot_lower_primary_evidence_requirement_to_zero() -> None:
    value = {
        "schema_version": "2.0",
        "case_id": "invalid-zero",
        "agent_id": "ar-collection",
        "question": {"zh": "非空", "en": "Nonempty"},
        "input": {},
        "business_conditions": {},
        "expected_grain": ["company_code"],
        "expected_output": {
            "record_fields": ["company_code"],
            "metric_ids": [],
            "minimum_primary_evidence_rows": 0,
            "allow_empty_result": False,
            "evidence_scope": "complete",
        },
    }

    with pytest.raises(ValueError, match="only when empty results are allowed"):
        CanonicalTestCase.from_dict(value)


def test_fixed_agent_normalization_uses_typed_output_metrics_and_rule_completeness() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "2.0",
            "case_id": "typed-output",
            "agent_id": "ar-collection",
            "question": {"zh": "测试", "en": "Test"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["company_code"],
            "expected_output": {
                "record_fields": ["company_code"],
                "metric_ids": ["requested_customer_count"],
                "minimum_primary_evidence_rows": 1,
                "allow_empty_result": False,
                "evidence_scope": "complete",
            },
        }
    )
    contract = {
        **CONTRACT,
        "business_keys": ["company_code"],
        "facts": [],
        "metrics": ["requested_customer_count"],
        "record_scope": "customer_results[].items[]",
        "required_limitations": [],
        "decimal_fields": [],
        "currency_fields": [],
    }
    run = {
        "result": {
            "completeness": {
                "source_complete": True,
                "evidence_complete": False,
                "business_complete": False,
            },
            "rule_results": [
                {
                    "business_status": "attention",
                    "source_complete": True,
                    "evidence_complete": True,
                    "business_complete": True,
                    "business_report": {"metrics": [], "missing_evidence": [], "limitations": []},
                    "workflow_output": {
                        "requested_customer_count": 1,
                        "customer_results": [
                            {"business_status": "attention", "items": [{"company_code": "1710"}]}
                        ],
                    },
                }
            ],
        }
    }

    normalized = _normalize_run(run, case, contract)

    assert normalized["metrics"] == {"requested_customer_count": 1}
    assert normalized["evidence_complete"] is True
    assert normalized["business_complete"] is True


def test_fixed_agent_normalization_reads_required_limitation_from_visible_overview() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "2.0", "case_id": "visible-limitation",
            "agent_id": "ar-cash-application",
            "question": {"zh": "测试", "en": "Test"}, "input": {},
            "business_conditions": {}, "expected_grain": ["company_code"],
            "expected_output": {
                "record_fields": ["company_code"], "metric_ids": [],
                "minimum_primary_evidence_rows": 0, "allow_empty_result": True,
                "evidence_scope": "complete",
            },
        }
    )
    contract = {
        **CONTRACT, "business_keys": ["company_code"], "facts": [], "metrics": [],
        "record_scope": "records[]", "required_limitations": ["fi_boundary"],
        "decimal_fields": [], "currency_fields": [],
        "limitation_keywords": {
            "fi_boundary": ["FI clearing is not independent bank settlement evidence"]
        },
    }
    run = {"result": {"rule_results": [{
        "business_status": "normal", "source_complete": True,
        "evidence_complete": True, "business_complete": True,
        "business_report": {
            "overview": {"en": "FI clearing is not independent bank settlement evidence."},
            "metrics": [], "missing_evidence": [], "limitations": [],
        },
        "workflow_output": {"records": []},
    }]}}

    normalized = _normalize_run(run, case, contract)

    assert normalized["limitations"] == ["fi_boundary"]


def test_acceptance_sensitive_input_is_read_only_from_stdin(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "scripts.run_three_stage_acceptance.sys.stdin",
        io.StringIO('{"receipt_reference":"  REF-FIXTURE  "}'),
    )

    assert _read_sensitive_inputs_from_stdin(True) == {
        "receipt_reference": "REF-FIXTURE"
    }


def test_acceptance_projection_separates_required_scope_limitations_from_gaps() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "2.0",
            "case_id": "scope-limitation",
            "agent_id": "ar-collection",
            "question": {"zh": "测试", "en": "Test"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["company_code"],
            "expected_output": {
                "record_fields": ["company_code"],
                "metric_ids": [],
                "minimum_primary_evidence_rows": 0,
                "allow_empty_result": True,
                "evidence_scope": "complete",
            },
        }
    )
    contract = {
        **CONTRACT,
        "business_keys": ["company_code"],
        "facts": [],
        "metrics": [],
        "decimal_fields": [],
        "currency_fields": [],
        "required_limitations": ["historical_snapshot_not_available"],
    }
    projection = {
        "records": [{"company_code": "1710"}],
        "metrics": {},
        "business_status": "attention",
        "source_complete": True,
        "evidence_complete": True,
        "business_complete": True,
        "evidence_gap_codes": [
            "historical_snapshot_not_available",
            "real_evidence_gap",
        ],
        "evidence_refs": ["evidence:fixture"],
    }

    normalized = _normalize_acceptance_projection(projection, case, contract)

    assert normalized["limitations"] == ["historical_snapshot_not_available"]
    assert normalized["evidence_gap_codes"] == ["real_evidence_gap"]


def test_fixed_agent_report_separates_required_scope_limitations_from_gaps() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "2.0",
            "case_id": "fixed-scope-limitation",
            "agent_id": "month-end-closing",
            "question": {"zh": "测试", "en": "Test"},
            "input": {"company_code": "1010"},
            "business_conditions": {"company_code": "1010"},
            "expected_grain": ["company_code"],
            "expected_output": {
                "record_fields": ["company_code"],
                "metric_ids": [],
                "minimum_primary_evidence_rows": 0,
                "allow_empty_result": True,
                "evidence_scope": "complete",
            },
        }
    )
    contract = {
        **CONTRACT,
        "schema_version": "2.0",
        "business_keys": ["company_code"],
        "facts": [],
        "metrics": [],
        "decimal_fields": [],
        "currency_fields": [],
        "required_limitations": ["fx_status_unavailable"],
        "record_scope": "scope",
        "input_defaults": {"company_code": "company_code"},
    }
    run = {
        "result": {
            "rule_results": [
                {
                    "business_status": "inconclusive",
                    "source_complete": True,
                    "evidence_complete": False,
                    "business_complete": False,
                    "missing_evidence": ["fx_status_unavailable", "real_gap"],
                    "business_report": {
                        "overview": {"en": "Month-end readiness is incomplete."},
                        "metrics": [],
                        "missing_evidence": ["fx_status_unavailable", "real_gap"],
                        "limitations": [],
                    },
                    "workflow_output": {"scope": {"company_code": "1010"}},
                }
            ]
        }
    }

    normalized = _normalize_run(run, case, contract)

    assert normalized["limitations"] == ["fx_status_unavailable"]
    assert normalized["evidence_gap_codes"] == ["real_gap"]


def test_acceptance_prompt_makes_record_scope_authoritative() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "2.0",
            "case_id": "record-scope",
            "agent_id": "ar-collection",
            "question": {"zh": "测试", "en": "Test"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["company_code"],
            "expected_output": {
                "record_fields": ["company_code"],
                "metric_ids": [],
                "minimum_primary_evidence_rows": 0,
                "allow_empty_result": True,
                "evidence_scope": "complete",
            },
        }
    )

    prompt = _acceptance_prompt(
        case,
        {**CONTRACT, "record_scope": "customer_results[].items[]"},
    )

    assert "record scope is authoritative" in prompt.casefold()
    assert "empty-result customer placeholders" in prompt
    assert "authoritative complete-zero result" in prompt
    assert "do not add a materialization gap" in prompt


def test_campaign_sensitive_inputs_are_scoped_to_a_case(monkeypatch) -> None:
    monkeypatch.setattr(
        "scripts.run_three_stage_campaign.sys.stdin",
        io.StringIO(
            '{"cases":{"ar-cash-application@0.1.0:secure-reference":'
            '{"receipt_reference":"REF-FIXTURE"}}}'
        ),
    )

    value = _read_sensitive_case_inputs(True)

    assert value == {
        "ar-cash-application@0.1.0:secure-reference": {
            "receipt_reference": "REF-FIXTURE"
        }
    }


def _result(records: list[dict], *, complete: bool = True) -> dict:
    return {
        "records": records,
        "metrics": {"open_items": len(records)},
        "limitations": ["bank_settlement_not_proven"],
        "source_complete": complete,
    }


def test_campaign_prompt_exposes_only_value_free_semantic_contract() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "2.0",
            "case_id": "summary-live-001",
            "agent_id": "summary-agent",
            "question": {"zh": "检查期间", "en": "Check the requested period"},
            "input": {"company_code": "1710", "period": 1},
            "business_conditions": {"company_code": "1710", "period": 1},
            "expected_grain": ["company_code", "period"],
            "expected_output": {
                "record_fields": ["company_code", "period", "business_status"],
                "metric_ids": ["posting_rows"],
                "minimum_primary_evidence_rows": 1,
                "allow_empty_result": False,
                "evidence_scope": "complete",
            },
        }
    )
    prompt = _acceptance_prompt(
        case,
        {
            "business_keys": ["company_code", "period"],
            "facts": ["business_status"],
            "metrics": ["posting_rows"],
            "required_limitations": ["period_control_evidence"],
        },
    )

    assert prompt.startswith("Check the requested period")
    assert "company_code, period" in prompt
    assert "posting_rows" in prompt
    assert "Always include these required limitation codes" in prompt
    assert "1710" not in prompt


def test_acceptance_prompt_includes_versioned_fact_definitions() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "2.0",
            "case_id": "mrp-facts-live-001",
            "agent_id": "mrp-exception-analysis",
            "question": {"zh": "检查 MRP", "en": "Check MRP"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["exception_number"],
            "expected_output": {
                "record_fields": ["exception_number", "priority_level"],
                "metric_ids": [],
                "minimum_primary_evidence_rows": 1,
                "allow_empty_result": False,
                "evidence_scope": "complete",
            },
        }
    )

    prompt = _acceptance_prompt(
        case,
        {
            "business_keys": ["exception_number"],
            "facts": ["priority_level"],
            "metrics": [],
            "required_limitations": [],
            "fact_definitions": {
                "priority_level": "10=high; 20=medium; not SAP native priority"
            },
        },
    )

    assert "Fact priority_level: 10=high; 20=medium" in prompt


def test_campaign_prompt_includes_comparison_units_and_only_blocking_status_rule() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "2.0",
            "case_id": "unit-live-001",
            "agent_id": "unit-agent",
            "question": {"zh": "检查数量", "en": "Check quantity"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["document"],
            "expected_output": {
                "record_fields": ["document", "quantity", "unit", "business_status"],
                "metric_ids": ["confirmed_quantity"],
                "minimum_primary_evidence_rows": 1,
                "allow_empty_result": False,
                "evidence_scope": "bounded",
            },
        }
    )

    prompt = _acceptance_prompt(
        case,
        {
            "business_keys": ["document"],
            "facts": ["business_status"],
            "decimal_fields": ["quantity"],
            "unit_fields": ["unit"],
            "metrics": ["confirmed_quantity"],
            "required_limitations": ["bank_settlement_not_proven"],
            "blocking_limitations": ["historical_balance_evidence"],
        },
    )

    assert "business_status, quantity, unit" in prompt
    assert "historical_balance_evidence" in prompt
    assert "required limitation remains unresolved" not in prompt
    assert "return null; never substitute zero for unknown" in prompt


def test_shortage_acceptance_contract_preserves_nonblocking_staleness_and_blank_keys() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "1.0",
            "case_id": "shortage-live-002",
            "agent_id": "material-shortage-procurement-response",
            "question": {"zh": "检查短缺", "en": "Check shortage"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["material", "plant", "requirement_id"],
        }
    )
    contract = {
        "business_keys": ["material", "plant", "requirement_id"],
        "facts": ["mrp_element_type", "business_status"],
        "metrics": ["shortage_quantity", "pending_pr"],
        "composite_blank_fields": ["requirement_id"],
        "composite_key_parts": {
            "requirement_id": [
                {"name": "profile", "aliases": ["MaterialShortageProfile"]},
                {"name": "counter", "aliases": ["MaterialShortageProfileCount"]},
                {"name": "mrp_area", "aliases": ["MRPArea"]},
                {"name": "segment", "aliases": ["MRPPlanningSegmentNumber"]},
                {"name": "segment_type", "aliases": ["MRPPlanningSegmentType"]},
            ]
        },
        "nonblocking_observation_codes": ["mrp_snapshot_stale"],
        "test_data_qualification_definition": (
            "Positive active coverage with external procurement F and complete sources qualifies."
        ),
        "value_mappings": {"mrp_element_type": {"02": "material_coverage"}},
    }

    prompt = _acceptance_prompt(case, contract)
    normalized = _normalize_record(
        {
            "material": "RM4_CP",
            "plant": "1710",
            "requirement_id": "PROFILE|001|1710|<blank>|02",
            "mrp_element_type": "02",
        },
        case,
        contract,
    )

    assert "non-blocking observations" in prompt
    assert "mrp_snapshot_stale" in prompt
    assert "represent every missing key segment exactly as (blank)" in prompt
    assert normalized["requirement_id"] == "PROFILE|001|1710|(blank)|02"
    assert normalized["mrp_element_type"] == "material_coverage"

    labelled = _normalize_record(
        {
            "requirement_id": (
                "profile=PROFILE;counter=001;mrp_area=1710;"
                "segment=<blank>;segment_type=02"
            )
        },
        case,
        contract,
    )
    assert labelled["requirement_id"] == "PROFILE|001|1710|(blank)|02"


def test_single_object_key_value_presentation_participates_in_acceptance() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "2.0",
            "case_id": "summary-live-001",
            "agent_id": "summary-agent",
            "question": {"zh": "检查期间", "en": "Check period"},
            "input": {"company_code": "1710", "period": 1},
            "business_conditions": {"company_code": "1710", "period": 1},
            "expected_grain": ["company_code", "period"],
            "expected_output": {
                "record_fields": ["company_code", "period", "business_status"],
                "metric_ids": ["posting_rows"],
                "minimum_primary_evidence_rows": 1,
                "allow_empty_result": False,
                "evidence_scope": "complete",
            },
        }
    )
    contract = {
        "business_keys": ["company_code", "period"],
        "facts": ["business_status"],
        "metrics": ["posting_rows"],
        "required_limitations": [],
        "field_aliases": {},
        "input_defaults": {},
        "constant_defaults": {},
    }
    run = {
        "result": {
            "completeness": {"source_complete": True},
            "presentation": {
                "blocks": [
                    {
                        "type": "key_value",
                        "entries": [
                            {"label": {"en": "company_code"}, "value": {"en": "1710"}},
                            {"label": {"en": "period"}, "value": {"en": "1"}},
                            {"label": {"en": "business_status"}, "value": {"en": "ready"}},
                        ],
                    },
                    {
                        "type": "metrics",
                        "metrics": [
                            {"id": "posting_rows", "value": {"en": "2"}},
                        ],
                    },
                ]
            },
        }
    }

    normalized = _normalize_run(run, case, contract)

    assert normalized["records"] == [
        {"company_code": "1710", "period": "1", "business_status": "ready"}
    ]
    assert normalized["metrics"] == {"posting_rows": "2"}


def test_canonical_table_takes_precedence_over_duplicate_scope_key_values() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "2.0",
            "case_id": "summary-live-002",
            "agent_id": "summary-agent",
            "question": {"zh": "检查期间", "en": "Check period"},
            "input": {"company_code": "1010", "period": 9},
            "business_conditions": {"company_code": "1010", "period": 9},
            "expected_grain": ["company_code", "period"],
            "expected_output": {
                "record_fields": ["company_code", "period", "business_status"],
                "metric_ids": [],
                "minimum_primary_evidence_rows": 1,
                "allow_empty_result": False,
                "evidence_scope": "complete",
            },
        }
    )
    contract = {
        "business_keys": ["company_code", "period"],
        "facts": ["business_status"],
        "metrics": [],
        "required_limitations": [],
        "field_aliases": {},
        "input_defaults": {},
        "constant_defaults": {},
    }
    run = {
        "result": {
            "completeness": {"source_complete": True},
            "presentation": {
                "blocks": [
                    {
                        "type": "key_value",
                        "entries": [
                            {"label": {"en": "company_code"}, "value": {"en": "1010"}},
                            {"label": {"en": "period"}, "value": {"en": "9"}},
                        ],
                    },
                    {
                        "type": "table",
                        "columns": [
                            {"key": "company_code"},
                            {"key": "period"},
                            {"key": "business_status"},
                        ],
                        "rows": [{"values": ["1010", "9", "inconclusive"]}],
                    },
                ]
            },
        }
    }

    normalized = _normalize_run(run, case, contract)

    assert normalized["records"] == [
        {"company_code": "1010", "period": "9", "business_status": "inconclusive"}
    ]


def test_table_aliases_are_applied_once_when_source_names_overlap_canonical_fields() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "2.0",
            "case_id": "rfq-live-001",
            "agent_id": "rfq-agent",
            "question": {"zh": "评估询价", "en": "Evaluate RFQ"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["rfq", "item"],
            "expected_output": {
                "record_fields": ["rfq", "item", "unit", "price_unit"],
                "metric_ids": [],
                "minimum_primary_evidence_rows": 1,
                "allow_empty_result": False,
                "evidence_scope": "complete",
            },
        }
    )
    contract = {
        "business_keys": ["rfq", "item"],
        "facts": [],
        "metrics": [],
        "required_limitations": [],
        "decimal_fields": ["price_unit"],
        "unit_fields": ["unit"],
        "field_aliases": {
            "price_unit": ["price_basis_qty"],
            "unit": ["price_unit"],
        },
        "input_defaults": {},
        "constant_defaults": {},
    }
    run = {
        "result": {
            "completeness": {"source_complete": True},
            "presentation": {
                "blocks": [
                    {
                        "type": "table",
                        "columns": [
                            {"key": "rfq"},
                            {"key": "item"},
                            {"key": "price_basis_qty"},
                            {"key": "price_unit"},
                        ],
                        "rows": [
                            {"values": ["700", "10", "1", "PC"]},
                        ],
                    }
                ]
            },
        }
    }

    normalized = _normalize_run(run, case, contract)

    assert normalized["records"] == [
        {"rfq": "700", "item": "10", "price_unit": "1", "unit": "PC"}
    ]


def test_hidden_action_table_can_supply_complete_acceptance_records() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "2.0",
            "case_id": "grir-live-001",
            "agent_id": "gr-ir-clearing",
            "question": {"zh": "核对GR/IR", "en": "Reconcile GR/IR"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["purchase_order", "purchase_order_item"],
            "expected_output": {
                "record_fields": [
                    "purchase_order",
                    "purchase_order_item",
                    "business_status",
                ],
                "metric_ids": ["examined_item_count"],
                "minimum_primary_evidence_rows": 1,
                "allow_empty_result": False,
                "evidence_scope": "complete",
            },
        }
    )
    normalized = _normalize_run(
        {
            "result": {
                "completeness": {"source_complete": True},
                "rule_results": [
                    {
                        "business_status": "normal",
                        "business_report": {
                            "records": [],
                            "metrics": [{"id": "examined_item_count", "value": 1}],
                            "action_tables": [
                                {
                                    "id": "all_reconciliation_records",
                                    "display": False,
                                    "acceptance_records": True,
                                    "rows": [
                                        {
                                            "purchase_order": "1",
                                            "purchase_order_item": "10",
                                            "business_status": "normal",
                                        }
                                    ],
                                }
                            ],
                        },
                    }
                ],
            }
        },
        case,
        {
            "business_keys": ["purchase_order", "purchase_order_item"],
            "facts": ["business_status"],
            "metrics": ["examined_item_count"],
            "required_limitations": [],
            "field_aliases": {},
            "input_defaults": {},
            "constant_defaults": {},
        },
    )

    assert normalized["records"] == [
        {
            "purchase_order": "1",
            "purchase_order_item": "10",
            "business_status": "normal",
        }
    ]
    assert normalized["metrics"] == {"examined_item_count": 1}


def test_positive_diagnostic_notice_is_not_reported_as_a_limitation() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "1.0",
            "case_id": "complete-live-001",
            "agent_id": "complete-agent",
            "question": {"zh": "检查", "en": "Check"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["document"],
        }
    )
    normalized = _normalize_run(
        {
            "result": {
                "completeness": {"source_complete": True},
                "presentation": {
                    "blocks": [
                        {
                            "type": "table",
                            "columns": [{"key": "document"}],
                            "rows": [{"values": ["1"]}],
                        },
                        {
                            "type": "notice",
                            "tone": "info",
                            "claim_scope": "diagnostic",
                            "text": {"en": "All exact reads returned source_complete=true."},
                        },
                    ]
                },
            }
        },
        case,
        {
            "business_keys": ["document"],
            "facts": [],
            "metrics": [],
            "required_limitations": [],
            "field_aliases": {},
            "input_defaults": {},
            "constant_defaults": {},
            "limitation_keywords": {"source_incomplete": ["source incomplete"]},
        },
    )

    assert normalized["limitations"] == []


def test_info_business_notice_emits_declared_limitation_code() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "1.0",
            "case_id": "horizon-live-001",
            "agent_id": "mrp-exception-analysis",
            "question": {"zh": "检查", "en": "Check"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["document"],
        }
    )
    normalized = _normalize_run(
        {
            "result": {
                "completeness": {"source_complete": True},
                "presentation": {
                    "blocks": [
                        {
                            "type": "table",
                            "columns": [{"key": "document"}],
                            "rows": [{"values": ["1"]}],
                        },
                        {
                            "type": "notice",
                            "tone": "info",
                            "claim_scope": "business_semantics",
                            "text": {
                                "en": "sap_shortage_time_horizon_applies: current material coverage and supply-demand horizon only; source_complete=true."
                            },
                        },
                    ]
                },
            }
        },
        case,
        {
            "business_keys": ["document"],
            "facts": [],
            "metrics": [],
            "required_limitations": ["sap_shortage_time_horizon_applies"],
            "field_aliases": {},
            "input_defaults": {},
            "constant_defaults": {},
            "ignored_notice_keywords": ["source_complete=true"],
            "limitation_keywords": {
                "sap_shortage_time_horizon_applies": ["time_horizon"],
                "mrp_coverage_evidence": ["material coverage"],
                "mrp_supply_demand_evidence": ["supply-demand"],
            },
        },
    )

    assert normalized["limitations"] == ["sap_shortage_time_horizon_applies"]


def test_metric_value_mapping_can_explicitly_map_unknown_text_to_null() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "1.0",
            "case_id": "metric-live-001",
            "agent_id": "metric-agent",
            "question": {"zh": "检查", "en": "Check"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["document"],
        }
    )
    normalized = _finalize_normalized(
        {
            "records": [{"document": "1"}],
            "metrics": {"ready": "Not determined"},
            "limitations": [],
            "source_complete": True,
        },
        case,
        {
            "business_keys": ["document"],
            "facts": [],
            "metrics": ["ready"],
            "metric_value_mappings": {"ready": {"not determined": None}},
        },
        business_status="",
    )

    assert normalized["metrics"]["ready"] is None


def test_canonical_business_report_fields_are_not_reinterpreted_as_display_aliases() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "1.0",
            "case_id": "canonical-live-001",
            "agent_id": "canonical-agent",
            "question": {"zh": "检查", "en": "Check"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["document"],
        }
    )
    normalized = _finalize_normalized(
        {
            "records": [{"document": "1", "unit": "PC", "price_unit": "1"}],
            "metrics": {},
            "limitations": [],
            "source_complete": True,
        },
        case,
        {
            "business_keys": ["document"],
            "facts": [],
            "metrics": [],
            "decimal_fields": ["price_unit"],
            "unit_fields": ["unit"],
            "field_aliases": {
                "price_unit": ["price_basis_qty"],
                "unit": ["price_unit"],
            },
        },
        business_status="",
        records_are_canonical=True,
    )

    assert normalized["records"][0]["unit"] == "PC"
    assert normalized["records"][0]["price_unit"] == "1"


def test_one_notice_can_emit_multiple_canonical_limitations() -> None:
    assert _limitation_codes(
        "billing_output_status_evidence missing; billing_dispute_case_evidence missing",
        {
            "limitation_keywords": {
                "billing_output_status_evidence": ["output evidence"],
                "billing_dispute_case_evidence": ["dispute evidence"],
            }
        },
    ) == ["billing_output_status_evidence", "billing_dispute_case_evidence"]


def test_blocking_limitation_overrides_raw_sap_status_in_business_status() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "1.0",
            "case_id": "blocked-live-001",
            "agent_id": "blocked-agent",
            "question": {"zh": "检查状态", "en": "Check status"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["document"],
        }
    )
    normalized = _finalize_normalized(
        {
            "records": [{"document": "1", "business_status": "C"}],
            "metrics": {},
            "limitations": ["missing_business_evidence"],
            "source_complete": True,
        },
        case,
        {
            "business_keys": ["document"],
            "facts": ["business_status"],
            "metrics": [],
            "blocking_limitations": ["missing_business_evidence"],
        },
        business_status="",
    )

    assert normalized["records"][0]["business_status"] == "capability_blocked"


def test_semantic_comparison_ignores_record_order_and_decimal_format() -> None:
    first = {
        "document": "1900000019",
        "item": "1",
        "ledger": "0L",
        "as_of_status": "open",
        "clearing_document": "",
        "amount": "-1000.00",
        "currency": "USD",
    }
    second = {
        "document": "5100000088",
        "item": "1",
        "ledger": "0L",
        "as_of_status": "open_subsequently_cleared",
        "clearing_document": "2000000014",
        "amount": "-200",
        "currency": "USD",
    }
    expected = _result([first, second])
    actual = _result([{**second, "amount": "-200.0"}, first])

    comparison = compare_semantic_results(expected, actual, CONTRACT)

    assert comparison.verdict == "MATCH"
    assert comparison.differences == ()


def test_semantic_comparison_treats_null_and_blank_optional_facts_as_equal() -> None:
    expected = _result(
        [{"document": "1", "item": "1", "ledger": "0L", "as_of_status": None, "clearing_document": ""}]
    )
    actual = _result(
        [{"document": "1", "item": "1", "ledger": "0L", "as_of_status": "", "clearing_document": None}]
    )

    comparison = compare_semantic_results(expected, actual, CONTRACT)

    assert comparison.verdict == "MATCH"


def test_semantic_comparison_allows_declared_blank_business_key_segments() -> None:
    expected = _result(
        [{"document": "1", "item": "1", "ledger": "", "as_of_status": "open"}]
    )
    actual = _result(
        [{"document": "1", "item": "1", "ledger": "", "as_of_status": "open"}]
    )

    comparison = compare_semantic_results(
        expected,
        actual,
        {**CONTRACT, "blank_business_key_fields": ["ledger"]},
    )

    assert comparison.verdict == "MATCH"


def test_semantic_comparison_reports_records_facts_and_completeness() -> None:
    expected = _result(
        [
            {
                "document": "1900000019",
                "item": "1",
                "ledger": "0L",
                "as_of_status": "open",
                "clearing_document": "",
                "amount": "-1000",
                "currency": "USD",
            }
        ],
        complete=False,
    )
    actual = _result([], complete=True)
    actual["limitations"] = []

    comparison = compare_semantic_results(expected, actual, CONTRACT)

    assert comparison.verdict == "MISMATCH"
    assert {item["code"] for item in comparison.differences} == {
        "record_set_mismatch",
        "metric_mismatch",
        "completeness_overstated",
        "required_limitations_missing",
    }


def test_v2_comparison_allows_more_conservative_source_completeness() -> None:
    expected = _result([], complete=True)
    actual = _result([], complete=False)
    contract = {**CONTRACT, "schema_version": "2.0"}

    comparison = compare_semantic_results(expected, actual, contract)

    assert comparison.verdict == "MATCH"
    assert comparison.differences == ()


def test_semantic_comparison_blocks_when_evidence_is_blocked() -> None:
    comparison = compare_semantic_results(
        {"blocked": True},
        {"records": []},
        CONTRACT,
    )

    assert comparison.verdict == "BLOCKED"


def test_canonical_case_and_independent_baseline_contract() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "1.0",
            "case_id": "ap-payment-live-001",
            "agent_id": "ap-payment",
            "question": {"zh": "查询供应商未清项", "en": "Query supplier open items"},
            "input": {"company_code": "1710", "supplier": "17300001", "as_of": "2018-10-01"},
            "business_conditions": {"company_code": "1710"},
            "expected_grain": ["accounting_document", "accounting_document_item", "ledger"],
        }
    )
    normalized = {"records": [], "metrics": {}, "limitations": [], "source_complete": True}
    baseline = {
        "runtime": "codex_app_direct_sap",
        "used_sap_business_agents": False,
        "http_method": "GET",
        "schema_hash": "sha256:" + "a" * 64,
        "result_hash": canonical_hash(normalized),
        "normalized_result": normalized,
    }

    assert case.case_id == "ap-payment-live-001"
    assert validate_direct_baseline(baseline) == normalized


def test_v2_case_and_multisource_baseline_require_complete_primary_evidence() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "2.0",
            "case_id": "ar-live-001",
            "agent_id": "ar-collection",
            "question": {"zh": "查询客户未清项", "en": "Query customer open items"},
            "input": {"company_code": "1710", "customer": "1", "as_of": "2018-10-01"},
            "business_conditions": {"financial_account_type": "D"},
            "expected_grain": ["document", "item"],
            "expected_output": {
                "record_fields": ["document", "item", "business_status"],
                "metric_ids": ["open_items"],
                "minimum_primary_evidence_rows": 1,
                "allow_empty_result": False,
                "evidence_scope": "complete",
            },
        }
    )
    normalized = {
        "records": [{"document": "1", "item": "1", "business_status": "attention"}],
        "metrics": {"open_items": 1},
        "limitations": [],
        "source_complete": True,
    }
    source = {
        "source_id": "items",
        "service_name": "API_TEST_SRV",
        "odata_version": "2.0",
        "entity_set": "A_Item",
        "schema_hash": "sha256:" + "a" * 64,
        "query_hash": "sha256:" + "b" * 64,
        "row_count": 1,
        "page_count": 1,
        "stable_order_by": ["Document", "Item"],
        "paging_complete": True,
        "source_complete": True,
        "primary": True,
    }
    baseline = {
        "schema_version": "2.0",
        "runtime": "codex_app_direct_sap",
        "used_sap_business_agents": False,
        "http_methods": ["GET"],
        "sources": [source],
        "result_hash": canonical_hash(normalized),
        "normalized_result": normalized,
    }

    baseline["supplemental_sources"] = [
        {
            "source_id": "item_incompletion",
            "provider": "sap-adt-table-export",
            "object": "VBUV",
            "fields": ["VBELN", "POSNR", "FDNAM"],
            "filter_hash": "sha256:" + "c" * 64,
            "manifest_hash": "sha256:" + "d" * 64,
            "row_count": 0,
            "paging_complete": True,
            "source_complete": True,
            "read_only": True,
            "validated": True,
            "hash_verified": True,
        }
    ]

    assert validate_direct_baseline(baseline, case) == normalized

    baseline["supplemental_sources"][0]["hash_verified"] = False
    try:
        validate_direct_baseline(baseline, case)
    except ValueError as exc:
        assert "hash_verified must be true" in str(exc)
    else:
        raise AssertionError("unverified ADT baseline evidence was accepted")
    baseline["supplemental_sources"][0]["hash_verified"] = True

    baseline["qualification"] = {
        "status": "blocked",
        "reasons": ["qualified_test_data_missing"],
        "evidence_source_ids": ["items"],
        "evidence_hash": canonical_hash({"candidate": "complete-but-not-qualified"}),
    }
    assert validate_direct_baseline(baseline, case) == normalized
    baseline["qualification"]["evidence_source_ids"] = ["unknown-source"]
    try:
        validate_direct_baseline(baseline, case)
    except ValueError as exc:
        assert "unknown source" in str(exc)
    else:
        raise AssertionError("unknown qualification evidence source was accepted")
    baseline["qualification"]["evidence_source_ids"] = ["items"]

    baseline["sources"][0]["paging_complete"] = False
    try:
        validate_direct_baseline(baseline, case)
    except ValueError as exc:
        assert "incomplete" in str(exc)
    else:
        raise AssertionError("incomplete v2 baseline was accepted")


def test_v2_semantic_comparison_checks_units_decimal_metrics_and_limitations() -> None:
    contract = {
        "schema_version": "2.0",
        "business_keys": ["material"],
        "facts": ["business_status"],
        "decimal_fields": ["quantity"],
        "currency_fields": [],
        "unit_fields": ["unit"],
        "metrics": ["total_quantity"],
        "decimal_metrics": ["total_quantity"],
        "required_limitations": [],
    }
    expected = {
        "records": [{"material": "M1", "business_status": "normal", "quantity": "1.0", "unit": "EA"}],
        "metrics": {"total_quantity": "1.00"},
        "limitations": ["bounded_capacity_evidence"],
        "source_complete": True,
    }
    actual = {
        "records": [{"material": "M1", "business_status": "normal", "quantity": "1", "unit": "PC"}],
        "metrics": {"total_quantity": 1},
        "limitations": [],
        "source_complete": True,
    }

    comparison = compare_semantic_results(expected, actual, contract)

    assert comparison.verdict == "MISMATCH"
    assert {item["code"] for item in comparison.differences} == {
        "currency_or_unit_mismatch",
        "baseline_limitations_missing",
    }


def test_baseline_v3_accepts_get_and_semantic_read_only_adt_and_compares_all_completeness() -> None:
    normalized = {
        "records": [{"document": "1", "business_status": "inconclusive"}],
        "metrics": {"rows": 1},
        "business_status": "inconclusive",
        "source_complete": True,
        "evidence_complete": False,
        "business_complete": False,
        "evidence_gap_codes": ["bank_settlement_not_proven"],
        "limitations": ["bank_settlement_not_proven"],
    }
    baseline = {
        "schema_version": "3.0",
        "runtime": "codex_app_direct_sap",
        "used_sap_business_agents": False,
        "sources": [
            {
                "source_id": "fi",
                "access_method": "odata_get",
                "http_method": "GET",
                "semantic_read_only": True,
                "schema_hash": "sha256:" + "a" * 64,
                "query_hash": "sha256:" + "b" * 64,
                "stable_order_by": ["Document"],
                "paging_complete": True,
                "source_complete": True,
                "row_count": 1,
                "page_count": 1,
            },
            {
                "source_id": "history",
                "access_method": "adt_data_preview",
                "http_method": "POST",
                "semantic_read_only": True,
                "schema_hash": "sha256:" + "c" * 64,
                "query_hash": "sha256:" + "d" * 64,
                "stable_order_by": ["Object", "Item"],
                "paging_complete": True,
                "source_complete": True,
                "row_count": 1,
                "page_count": 1,
            },
        ],
        "normalized_result": normalized,
        "result_hash": canonical_hash(normalized),
    }

    assert validate_direct_baseline(baseline) == normalized
    actual = {**normalized, "evidence_complete": True, "evidence_gap_codes": []}
    comparison = compare_semantic_results(
        normalized,
        actual,
        {
            "schema_version": "3.0",
            "business_keys": ["document"],
            "facts": ["business_status"],
            "metrics": ["rows"],
            "required_limitations": [],
        },
    )
    assert comparison.verdict == "MISMATCH"
    assert {item["code"] for item in comparison.differences} >= {
        "completeness_mismatch",
        "evidence_gap_mismatch",
    }


def test_record_scope_is_array_explicit_inherits_parent_context_and_fails_closed() -> None:
    root = {
        "customer_results": [
            {
                "customer": "C1",
                "business_status": "attention",
                "source_complete": True,
                "items": [{"document": "1", "amount": "10.00"}],
            }
        ]
    }

    assert _extract_record_scope(root, "customer_results[].items[]") == [
        {
            "customer": "C1",
            "business_status": "attention",
            "source_complete": True,
            "document": "1",
            "amount": "10.00",
        }
    ]
    for invalid in ("customer_results.items[]", "customer_results[*]", "../items[]"):
        try:
            _extract_record_scope(root, invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Unsafe or ambiguous recordScope was accepted: {invalid}")


def test_campaign_v2_flattens_cases_and_preserves_agent_version_identity() -> None:
    entries = _validate_campaign(
        {
            "schema_version": "2.0",
            "agents": [
                {
                    "module": "FI",
                    "agent_id": "ar-collection",
                    "agent_version": "1.1.0",
                    "agent_execution_digest": "sha256:" + "a" * 64,
                    "acceptance_contract_digest": "sha256:" + "b" * 64,
                    "runtime_snapshot": {
                        "provider_id": "codex",
                        "sdk_id": "codex-python-sdk",
                        "version": "0.144.4",
                    },
                    "agent_catalog_digest": "sha256:" + "c" * 64,
                    "prerequisite_skill_gates": [],
                    "required_coverage_tags": ["current_overdue"],
                    "cases": [
                        {
                            "case_id": "current-overdue",
                            "kind": "mandatory_live",
                            "coverage_tags": ["current_overdue"],
                            "required_stages": ["baseline", "free_query", "fixed_agent"],
                            "expected_business_status": ["attention"],
                            "expected_source_complete": True,
                            "expected_evidence_complete": True,
                            "expected_business_complete": True,
                            "expected_gap_codes": [],
                            "case": "case.json",
                            "baseline": "baseline.json",
                            "output": "output",
                        }
                    ],
                }
            ],
        }
    )

    assert entries[0]["agent_id"] == "ar-collection"
    assert entries[0]["agent_version"] == "1.1.0"
    assert entries[0]["case_id"] == "current-overdue"


def test_campaign_skill_gate_is_identity_pinned_and_audited(tmp_path: Path) -> None:
    gate = {
        "schema_version": "2.0",
        "skill_id": "sap-bank-receipt-evidence",
        "git_commit": "a" * 40,
        "package_sha256": "b" * 64,
        "profile_sha256": "c" * 64,
        "metadata_sha256": "d" * 64,
        "output_schema_sha256": "e" * 64,
        "baseline_hash": "sha256:" + "f" * 64,
        "comparison_hash": "sha256:" + "1" * 64,
        "readonly_audit": {"verdict": "PASS"},
        "privacy_audit": {"verdict": "PASS"},
        "independent_validation": {
            "reader_id": "direct-reader-v1",
            "reader_sha256": "sha256:" + "2" * 64,
            "tested_skill_imported": False,
            "tested_skill_runtime_called": False,
            "metadata_sha256": ["sha256:" + "3" * 64],
            "source_snapshot_hashes": ["sha256:" + "4" * 64],
            "complete_zero_sample_passed": True,
            "nonzero_sample_passed": True,
            "partition_count": 2,
        },
        "verdict": "PASS",
    }
    gate_path = tmp_path / "gate.json"
    gate_path.write_text(json.dumps(gate), encoding="utf-8")
    entry = {
        "prerequisite_skill_gates": [
            {
                "skill_id": "sap-bank-receipt-evidence",
                "path": "gate.json",
                "git_commit": "a" * 40,
                "package_sha256": "b" * 64,
            }
        ]
    }

    snapshots = _validate_skill_gates(entry, tmp_path)

    assert snapshots[0]["skill_id"] == "sap-bank-receipt-evidence"
    gate["skill_id"] = "different-skill"
    gate_path.write_text(json.dumps(gate), encoding="utf-8")
    with pytest.raises(ValueError, match="identity"):
        _validate_skill_gates(entry, tmp_path)

    gate["skill_id"] = "sap-bank-receipt-evidence"
    gate["privacy_audit"] = {"verdict": "FAIL"}
    gate_path.write_text(json.dumps(gate), encoding="utf-8")
    with pytest.raises(ValueError, match="privacy_audit"):
        _validate_skill_gates(entry, tmp_path)

    gate["privacy_audit"] = {"verdict": "PASS"}
    gate["independent_validation"]["tested_skill_imported"] = True
    gate_path.write_text(json.dumps(gate), encoding="utf-8")
    with pytest.raises(ValueError, match="imported the tested Skill"):
        _validate_skill_gates(entry, tmp_path)


def test_campaign_certification_requires_agent_aggregate_and_pinned_case_artifact(
    tmp_path: Path,
) -> None:
    execution_digest = "sha256:" + "a" * 64
    contract_digest = "sha256:" + "b" * 64
    campaign = {
        "schema_version": "2.0",
        "agents": [
            {
                "module": "FI",
                "agent_id": "ar-collection",
                "agent_version": "1.1.0",
                "agent_execution_digest": execution_digest,
                "acceptance_contract_digest": contract_digest,
                "runtime_snapshot": {"provider_id": "codex"},
                "agent_catalog_digest": "sha256:" + "c" * 64,
                "prerequisite_skill_gates": [],
                "required_coverage_tags": ["current_overdue"],
                "cases": [
                    {
                        "case_id": "current-overdue",
                        "kind": "mandatory_live",
                        "coverage_tags": ["current_overdue"],
                        "required_stages": ["baseline", "free_query", "fixed_agent"],
                        "expected_business_status": ["attention"],
                        "expected_source_complete": True,
                        "expected_evidence_complete": True,
                        "expected_business_complete": True,
                        "expected_gap_codes": [],
                        "case": "case.json",
                        "baseline": "baseline.json",
                        "output": "output",
                    }
                ],
            }
        ],
    }
    campaign_path = tmp_path / "campaign.json"
    campaign_path.write_text(json.dumps(campaign), encoding="utf-8")
    acceptance_path = tmp_path / "acceptance.json"
    acceptance_path.write_text(
        json.dumps(
            {
                "verdict": "PASS",
                "hashes": {
                    "agent_execution_digest": execution_digest,
                    "acceptance_contract_digest": contract_digest,
                    "reuse_fingerprint": "sha256:" + "d" * 64,
                },
                "fixed_agent": {"run_id": "acceptance-fixed"},
            }
        ),
        encoding="utf-8",
    )
    state = {
        "campaign_hash": canonical_hash(campaign),
        "cases": {
            "ar-collection@1.1.0:current-overdue": {
                "verdict": "PASS",
                "acceptance_path": str(acceptance_path),
            }
        },
        "agents": {
            "ar-collection@1.1.0": {
                "verdict": "PASS",
                "missing_coverage_tags": [],
                "failed_mandatory_cases": [],
            }
        },
    }
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")

    certification = verify_campaign(campaign_path, state_path)

    # An aggregate PASS plus matching labels cannot certify missing baseline,
    # candidate snapshot, stage artifacts or source anchors.
    assert certification["verdict"] == "BLOCKED"
    assert any(item["code"] == "candidate_snapshot_required" for item in certification["blockers"])


def test_deterministic_agents_use_supported_acceptance_contracts() -> None:
    root = Path(__file__).resolve().parents[1]
    manifests = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((root / "agents").glob("*/*/agent.json"))
        if path.parent.name not in {"ap-payment", "mm-po-gr-status", "role-agent-matching"}
    ]

    for manifest in manifests:
        acceptance = manifest["execution"]["acceptance"]
        if acceptance.get("contractVersion") == "1.0":
            assert contract_issues(manifest) == []
            continue
        assert acceptance["schemaVersion"] == "2.0"
        assert acceptance["businessKeys"]
        assert acceptance["metrics"]
        assert "business_status" in acceptance["facts"]
        expected_limitations = {
            "ar-collection": [],
            "ar-cash-application": ["fi_clearing_is_not_bank_settlement"],
            "month-end-closing": [
                "fx_valuation_run_status_source_unavailable"
            ],
            "billing-output-monitor": ["billing_output_status_evidence"],
            "billing-dispute-classification": ["billing_dispute_case_evidence"],
            "shortage-allocation-advisor": ["atp_availability_evidence"],
            "due-delivery-prioritization": [
                "current_stock_not_historical_atp"
            ],
            "production-variance-analysis": [],
            "demand-forecast-planning": [],
            "new-sales-demand-coverage": ["mrp_simulation_not_formal_atp"],
            "mrp-exception-analysis": ["sap_shortage_time_horizon_applies"],
            "production-scheduling-capacity": [
                "complete_capacity_bucket_evidence"
            ],
            "cost-center-expense-anomaly": ["plan_evidence_missing"],
            "budget-rolling-forecast": ["budget_evidence_missing"],
                "internal-order-project-control": [
                    "plan_evidence",
                    "budget_evidence",
                    "commitment_evidence",
                    "budget_ledger_ambiguous",
                    "wbs_commitment_source_unavailable",
                    "internal_order_commitment_source_unavailable",
                    "currency_not_comparable",
                    "wbs_mode_acceptance",
                    "internal_order_mode_acceptance",
                    "free_query_comparison",
                    "test_data_gap",
                ],
                "product-cost-variance": [],
            "co-month-end-allocation-settlement": [
                "allocation_cycle_evidence",
                "object_status_evidence",
                "settlement_rule_evidence",
            ],
        }.get(manifest["slug"], [])
        assert acceptance["requiredLimitations"] == expected_limitations
        assert isinstance(acceptance["summaryRecord"], bool)
        assert isinstance(acceptance["blockingLimitations"], list)
        assert isinstance(acceptance["ignoredNoticeKeywords"], list)

    purchase_order_impact = next(
        item for item in manifests if item["slug"] == "mm-listsofsoaffectedbythepo"
    )
    acceptance = purchase_order_impact["execution"]["acceptance"]
    assert acceptance["contractVersion"] == "1.0"
    assert acceptance["requiredLimitations"] == ["POTENTIAL_EXPOSURE_ONLY"]
    assert "business_status" not in acceptance["facts"]
    assert "business_status" in purchase_order_impact["execution"]["outputSchema"]["properties"]


def test_agent_status_matches_terminal_three_stage_verdict() -> None:
    root = Path(__file__).resolve().parents[1]
    manifests = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((root / "agents").glob("*/*/agent.json"))
    ]

    deterministic = [item for item in manifests if item.get("kind") != "platform_assistant"]
    assert deterministic
    for manifest in deterministic:
        verdict = manifest["validation"]["verdict"]
        expected = "passed" if verdict == "PASS" else verdict.lower()
        allowed = {f"Three-stage live acceptance {expected}"}
        if manifest["validation"].get("acceptanceMode") == "runtime_trial_review":
            from sap_business_agents_platform.manifests import _valid_review_receipt
            assert verdict == "PASS" and _valid_review_receipt(manifest["validation"])
            assert manifest["status"] == "Runtime trial review passed"
            continue
        if manifest["validation"].get("acceptanceMode") == "deterministic_runtime":
            allowed.add(f"Live acceptance {expected}")
        assert manifest["status"] in allowed


def test_completed_fixed_result_can_be_reused_only_for_the_exact_case(tmp_path: Path) -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "2.0",
            "case_id": "sample-live-001",
            "agent_id": "sample-agent",
            "question": {"zh": "测试", "en": "Test"},
            "input": {"company_code": "1710"},
            "business_conditions": {"company_code": "1710"},
            "expected_grain": ["company_code"],
            "expected_output": {
                "record_fields": ["company_code", "business_status"],
                "metric_ids": ["rows"],
                "minimum_primary_evidence_rows": 1,
                "allow_empty_result": False,
                "evidence_scope": "complete",
            },
        }
    )
    path = tmp_path / "result.json"
    path.write_text(
        json.dumps(
            {
                "run_id": "fixed-1",
                "mode": "agent",
                "agent_id": "sample-agent",
                "input": {"company_code": "1710"},
                "completed_at": "2026-08-20T00:00:00Z",
                "completeness": {"source_complete": True, "business_complete": True},
            }
        ),
        encoding="utf-8",
    )

    reused = _read_fixed_result(path, case)
    assert reused["status"] == "completed"
    assert reused["result"]["run_id"] == "fixed-1"

    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["input"] = {"company_code": "1010"}
    path.write_text(json.dumps(payload), encoding="utf-8")
    try:
        _read_fixed_result(path, case)
    except ValueError as exc:
        assert "input does not match" in str(exc)
    else:
        raise AssertionError("mismatching fixed result was reused")


def test_manifest_driven_composite_field_extraction_is_not_agent_hardcoded() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "1.0",
            "case_id": "generic",
            "agent_id": "generic",
            "question": {"zh": "查询", "en": "Query"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["document"],
        }
    )
    contract = {
        "business_keys": ["document"],
        "facts": ["clearing_date", "status"],
        "metrics": [],
        "decimal_fields": [],
        "currency_fields": [],
        "unit_fields": [],
        "field_aliases": {},
        "field_extractors": {
            "clearing_date": {
                "source": ["later_clearing", "subsequent_clearing"],
                "pattern": r"(\d{4}-\d{2}-\d{2})",
                "default": "",
            },
            "status": {
                "source": "dunning_text",
                "contains": {"history unknown": "unknown", "dunned": "confirmed"},
                "default": "none",
            },
        },
    }

    record = _normalize_record(
        {
            "document": "1",
            "subsequent_clearing": "2022-06-09; document 10",
            "dunning_text": "History unknown: later event only",
        },
        case,
        contract,
    )

    assert record["clearing_date"] == "2022-06-09"
    assert record["status"] == "unknown"


def test_manifest_driven_business_status_can_be_derived_from_metric() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "1.0",
            "case_id": "status-from-metric",
            "agent_id": "generic",
            "question": {"zh": "查询", "en": "Query"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["document"],
        }
    )
    value = {
        "records": [{"document": "1"}],
        "metrics": {"finding_count": "0 findings"},
        "limitations": [],
        "source_complete": True,
    }
    contract = {
        "business_keys": ["document"],
        "facts": ["business_status"],
        "metrics": ["finding_count"],
        "decimal_fields": [],
        "currency_fields": [],
        "unit_fields": [],
        "input_defaults": {},
        "constant_defaults": {},
        "field_aliases": {},
        "field_extractors": {},
        "business_status_from_metric": {
            "metric": "finding_count",
            "zero": "normal",
            "nonzero": "attention",
        },
    }

    finalized = _finalize_normalized(value, case, contract, business_status="")

    assert finalized["records"] == [{"document": "1", "business_status": "normal"}]


def test_summary_fact_can_be_zeroed_by_an_integer_zero_metric() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "1.0",
            "case_id": "zero-summary-fact",
            "agent_id": "generic",
            "question": {"zh": "查询", "en": "Query"},
            "input": {"material": "M1"},
            "business_conditions": {},
            "expected_grain": ["material"],
        }
    )
    value = {
        "records": [{"material": "M1"}],
        "metrics": {"planned_rows": 0},
        "limitations": [],
        "source_complete": True,
    }
    contract = {
        "business_keys": ["material"],
        "facts": ["business_status"],
        "metrics": ["planned_rows"],
        "decimal_fields": ["planned_quantity"],
        "currency_fields": [],
        "unit_fields": [],
        "input_defaults": {},
        "constant_defaults": {},
        "field_aliases": {},
        "field_extractors": {},
        "zero_fact_when_metric_zero": {"planned_quantity": "planned_rows"},
    }

    finalized = _finalize_normalized(
        value, case, contract, business_status="capability_blocked"
    )

    assert finalized["records"][0]["planned_quantity"] == "0"


def test_multi_metric_status_rule_overrides_model_status_deterministically() -> None:
    case = CanonicalTestCase.from_dict(
        {
            "schema_version": "1.0",
            "case_id": "multi-metric-status",
            "agent_id": "generic",
            "question": {"zh": "查询", "en": "Query"},
            "input": {},
            "business_conditions": {},
            "expected_grain": ["document"],
        }
    )
    value = {
        "records": [{"document": "1", "business_status": "normal"}],
        "metrics": {"shortage": "0 ST", "pending": 2},
        "limitations": [],
        "source_complete": True,
    }
    contract = {
        "business_keys": ["document"],
        "facts": ["business_status"],
        "metrics": ["shortage", "pending"],
        "decimal_fields": [],
        "currency_fields": [],
        "unit_fields": [],
        "input_defaults": {},
        "constant_defaults": {},
        "field_aliases": {},
        "field_extractors": {},
        "business_status_from_any_positive_metric": {
            "metrics": ["shortage", "pending"],
            "positive": "attention",
            "zero": "normal",
        },
    }

    finalized = _finalize_normalized(value, case, contract, business_status="normal")

    assert finalized["records"][0]["business_status"] == "attention"


def test_campaign_only_reuses_a_free_run_after_semantic_match() -> None:
    assert _matched_free_run_id(
        {"free_query": {"run_id": "run_match", "comparison": {"verdict": "MATCH"}}}
    ) == "run_match"


def test_campaign_recovers_a_current_terminal_acceptance_artifact() -> None:
    expected_hash = "sha256:" + "a" * 64
    artifact = {
        "verdict": "BLOCKED",
        "blocking_limitations": ["capability_gap"],
        "free_query": {
            "run_id": "run-1",
            "comparison": {"verdict": "MATCH", "expected_hash": expected_hash},
        },
        "fixed_agent": {
            "comparison": {"verdict": "MATCH", "expected_hash": expected_hash},
        },
    }
    assert _terminal_acceptance(artifact, expected_hash) == ("BLOCKED", "run-1")
    artifact["blocking_limitations"] = []
    assert _terminal_acceptance(artifact, expected_hash) is None


def test_public_acceptance_report_contains_sanitized_multisource_completeness(tmp_path: Path) -> None:
    artifact = {
        "case": {
            "case_id": "sample-live-001",
            "input": {"company_code": "1710"},
            "business_conditions": {"company_code": "1710"},
            "expected_grain": ["document"],
        },
        "direct_baseline": {
            "nonblocking_observations": [
                {
                    "code": "mrp_snapshot_stale",
                    "severity": "warning",
                    "blocking": False,
                    "last_mrp_date": "2026-05-12",
                    "age_days": 103,
                }
            ],
            "sources": [
                {
                    "source_id": "items",
                    "service_name": "API_TEST_SRV",
                    "odata_version": "2.0",
                    "entity_set": "A_Item",
                    "row_count": 2,
                    "page_count": 1,
                    "stable_order_by": ["Document"],
                    "paging_complete": True,
                    "source_complete": True,
                }
            ],
            "supplemental_sources": [
                {
                    "source_id": "item_incompletion_log",
                    "provider": "sap-adt-table-export",
                    "object": "VBUV",
                    "fields": ["VBELN", "POSNR", "FDNAM"],
                    "row_count": 0,
                    "paging_complete": True,
                    "source_complete": True,
                    "hash_verified": True,
                    "filter_hash": "sha256:" + "a" * 64,
                    "manifest_hash": "sha256:" + "b" * 64,
                }
            ],
        },
    }

    report = baseline_report(tmp_path, artifact)

    assert "API_TEST_SRV" in report
    assert "A_Item" in report
    assert "Paging complete" in report
    assert "mrp_snapshot_stale" in report
    assert "blocking=`false`" in report
    assert "Supplemental read-only evidence" in report
    assert "sap-adt-table-export" in report
    assert "VBUV" in report
    assert "Hash verified" in report
    assert "1710" not in report
    assert _matched_free_run_id(
        {"free_query": {"run_id": "run_stale", "comparison": {"verdict": "MISMATCH"}}}
    ) is None


def test_material_shortage_candidate_selection_skips_zero_expired_and_internal_rows() -> None:
    master_rows = [
        {
            "Material": "ZERO",
            "MRPPlant": "1710",
            "MRPArea": "1710",
            "MaterialProcurementCategory": "F",
        },
        {
            "Material": "EXPIRED",
            "MRPPlant": "1710",
            "MRPArea": "1710",
            "MaterialProcurementCategory": "F",
        },
        {
            "Material": "INTERNAL",
            "MRPPlant": "1710",
            "MRPArea": "1710",
            "MaterialProcurementCategory": "E",
        },
        {
            "Material": "ACTIVE",
            "MRPPlant": "1710",
            "MRPArea": "1710",
            "MaterialProcurementCategory": "F",
        },
    ]
    coverage_rows = [
        {
            "Material": "ZERO",
            "MRPPlant": "1710",
            "MRPArea": "1710",
            "MaterialShortageQuantity": "0",
            "MaterialShortageEndDate": "9999-12-31",
        },
        {
            "Material": "EXPIRED",
            "MRPPlant": "1710",
            "MRPArea": "1710",
            "MaterialShortageQuantity": "10",
            "MaterialShortageEndDate": "2026-08-22",
        },
        {
            "Material": "INTERNAL",
            "MRPPlant": "1710",
            "MRPArea": "1710",
            "MaterialShortageQuantity": "20",
            "MaterialShortageEndDate": "9999-12-31",
        },
        {
            "Material": "ACTIVE",
            "MRPPlant": "1710",
            "MRPArea": "1710",
            "MaterialShortageQuantity": "30",
            "MaterialShortageEndDate": "/Date(253402214400000)/",
        },
    ]

    selected = select_qualified_coverage(
        master_rows,
        coverage_rows,
        as_of=date(2026, 8, 23),
    )

    assert [row["Material"] for row in selected] == ["ACTIVE"]


def test_campaign_accepts_an_optional_reusable_fixed_result() -> None:
    entries = _validate_campaign(
        {
            "schema_version": "1.0",
            "agents": [
                {
                    "module": "MM",
                    "agent_id": "inventory-health-balancing",
                    "case": "case.json",
                    "baseline": "baseline.json",
                    "fixed_result": "fixed/result.json",
                    "output": "campaign-final",
                }
            ],
        }
    )

    assert entries[0]["fixed_result"] == "fixed/result.json"
