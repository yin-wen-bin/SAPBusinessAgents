from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import threading
import time
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sap_business_agents_platform.app import create_app as platform_app
from sap_business_agents_platform.config import Settings
from sap_business_agents_platform.database import RunStore
from sap_business_agents_platform.engine import (
    _completeness_evidence_scope,
    _count_free_query_top_bounds,
    _presentation_tone,
    _result_evidence_refs,
    _resolve_server_defaults,
    _safe_business_csv_cell,
    _validate_input,
)
from sap_business_agents_platform.factory import infer_catalog_module
from sap_business_agents_platform.manifests import (
    AgentRepository,
    ManifestError,
    is_agent_executable,
    validate_execution,
)
from sap_business_agents_platform.models import (
    HarnessResult,
    LocalizedText,
    PlannerDecision,
    PresentationBlock,
    PresentationColumn,
    PresentationRow,
    RunCreate,
    RunMode,
    RunPresentation,
    RunResult,
    RunStatus,
    utc_now,
)
from sap_business_agents_platform.skills import SkillError, SkillRegistry
from sap_business_agents_platform.scheduler import LocalRunScheduler, WorkloadClass
from sap_business_agents_platform.workflows import workflow_digest


def create_app(settings=None, *, planner=None, **kwargs):
    from tests.free_query_harness_fixture import ScriptedHarness
    harness = ScriptedHarness(planner) if planner is not None else None
    app = platform_app(settings, planner=planner, harness=harness, **kwargs)
    if harness:
        harness.bind(app)
    return app


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        ({"sapModules": ["SD"]}, "SD"),
        ({"service": "API_PURCHASEORDER_PROCESS_SRV"}, "MM"),
        ({"entity_set": "A_ProductionOrder"}, "PP"),
        ({"entity_set": "A_OperationalAcctgDocItemCube"}, "FI"),
        ({"entity_set": "A_UnknownBusinessObject"}, "Common"),
    ],
)
def test_catalog_module_inference_is_advisory_and_bounded(
    plan: dict[str, Any], expected: str
) -> None:
    assert infer_catalog_module(plan) == expected


def test_business_report_positive_tone_maps_to_presentation_success() -> None:
    assert _presentation_tone("positive") == "success"
    assert _presentation_tone("warning") == "warning"
    assert _presentation_tone("unsupported") == "neutral"


def test_business_csv_cell_blocks_formula_injection_but_preserves_decimal() -> None:
    assert _safe_business_csv_cell("=HYPERLINK('x')") == "'=HYPERLINK('x')"
    assert _safe_business_csv_cell({"zh": "+危险", "en": "+risk"}) == "'+危险"
    assert _safe_business_csv_cell("-100.00", "decimal") == "-100.00"


def test_cors_uses_the_same_configured_local_origins_as_security_checks(
    tmp_path: Path,
) -> None:
    origin = "http://127.0.0.1:4324"
    app = create_app(
        replace(_settings(tmp_path), local_ui_origins=(origin,)),
        planner=FakePlanner(),
        embedded_provider=FakeEmbeddedProvider(),
    )
    with TestClient(app) as client:
        response = client.options(
            "/api/config/status",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
            },
        )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == origin


def test_validate_input_enforces_string_length_and_pattern() -> None:
    schema = {
        "type": "object",
        "properties": {
            "sales_order": {
                "type": "string",
                "minLength": 1,
                "maxLength": 10,
                "pattern": r"^[0-9]+$",
            }
        },
        "required": ["sales_order"],
        "additionalProperties": False,
    }

    _validate_input({"sales_order": "5814"}, schema)

    for invalid in ("查询订单5814的状态", "12345678901", "SO-5814"):
        try:
            _validate_input({"sales_order": invalid}, schema)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected invalid sales-order input to be rejected: {invalid}")


def test_agent_management_catalog_excludes_platform_assistants_and_creates_blank_draft(
    tmp_path: Path,
) -> None:
    app = create_app(
        _settings(tmp_path),
        planner=FakePlanner(),
        embedded_provider=FakeEmbeddedProvider(),
    )
    with TestClient(app) as client:
        catalog = client.get("/api/agents/catalog?state=all")
        assert catalog.status_code == 200, catalog.text
        assert catalog.json()
        assert all(item["id"] != "role-agent-matching" for item in catalog.json())
        created = client.post(
            "/api/authoring/agents",
            json={
                "source": "blank",
                "agentId": "api-created-agent",
                "module": "Common",
                "locale": "zh",
            },
        )
        assert created.status_code == 201, created.text
        draft = created.json()
        assert draft["revision"] == 1
        checked = client.post(
            f"/api/authoring/agents/{draft['draft_id']}/validate"
        )
        assert checked.status_code == 200, checked.text
        assert checked.json()["validation"]["verdict"] == "NOT_TESTED"
        listed = client.get("/api/authoring/agents?state=unpublished")
        assert listed.status_code == 200, listed.text
        assert listed.json()[0]["agent_id"] == "api-created-agent"
        assert listed.json()[0]["management"]["can_delete"] is True
        deleted = client.request(
            "DELETE",
            f"/api/authoring/agents/{draft['draft_id']}",
            json={"expectedRevision": 1, "confirmAgentId": "api-created-agent"},
        )
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["deleted"] is True
        assert client.get(f"/api/authoring/agents/{draft['draft_id']}").status_code == 404


def test_restricted_artifact_access_is_local_one_time_audited_and_csv_safe(
    tmp_path: Path,
) -> None:
    app = create_app(
        _settings(tmp_path),
        planner=FakePlanner(),
        embedded_provider=FakeEmbeddedProvider(),
    )
    run_id = "run_restricted_artifact"
    app.state.store.create_run(
        run_id,
        RunCreate(mode=RunMode.free_query, query="fixture", input={}),
    )
    public, refs = app.state.restricted_artifacts.materialize_skill_output(
        run_id=run_id,
        skill_id="sap-bank-receipt-evidence",
        output={
            "status": "complete",
            "receipts": [
                {
                    "statement_id": "STATEMENT-FIXTURE",
                    "statement_item": "1",
                    "payer_name": "=DANGEROUS-FORMULA",
                    "bank_reference": "+PRIVATE-REFERENCE",
                }
            ],
        },
    )
    assert public["restricted_artifact_ref"]["artifact_id"] == refs[0]["artifact_id"]
    artifact_id = refs[0]["artifact_id"]
    local = {"Origin": "http://127.0.0.1:4321"}

    with TestClient(app) as client:
        assert client.get("/api/security/csrf").status_code == 403
        csrf_response = client.get("/api/security/csrf", headers=local)
        assert csrf_response.status_code == 200
        csrf = csrf_response.json()["csrf_token"]
        reveal = client.post(
            f"/api/runs/{run_id}/structured-artifacts/{artifact_id}/reveal",
            json={"operation": "rows"},
            headers={**local, "X-SAPBA-CSRF": csrf},
        )
        assert reveal.status_code == 200, reveal.text
        token = reveal.json()["token"]
        rows = client.get(
            f"/api/runs/{run_id}/structured-artifacts/{artifact_id}/rows",
            headers={**local, "X-SAPBA-Reveal-Token": token},
        )
        assert rows.status_code == 200, rows.text
        assert rows.json()["rows"][0]["payer_name"] == "=DANGEROUS-FORMULA"
        replay = client.get(
            f"/api/runs/{run_id}/structured-artifacts/{artifact_id}/rows",
            headers={**local, "X-SAPBA-Reveal-Token": token},
        )
        assert replay.status_code == 401

        download_reveal = client.post(
            f"/api/runs/{run_id}/structured-artifacts/{artifact_id}/reveal",
            json={"operation": "download"},
            headers={**local, "X-SAPBA-CSRF": csrf},
        )
        csv_response = client.get(
            f"/api/runs/{run_id}/structured-artifacts/{artifact_id}/download",
            headers={
                **local,
                "X-SAPBA-Reveal-Token": download_reveal.json()["token"],
            },
        )
        assert csv_response.status_code == 200
        assert csv_response.content.startswith(b"\xef\xbb\xbf")
        assert "'=DANGEROUS-FORMULA" in csv_response.text
        assert "'+PRIVATE-REFERENCE" in csv_response.text

        deleted = client.request(
            "DELETE",
            f"/api/runs/{run_id}/structured-artifacts/{artifact_id}",
            json={"reason": "user_requested"},
            headers={**local, "X-SAPBA-CSRF": csrf},
        )
        assert deleted.status_code == 200
        assert deleted.json()["deleted_at"]

    event_types = [item.type for item in app.state.store.events_after(run_id)]
    assert event_types.count("restricted_artifact_reveal_authorized") == 2
    assert event_types.count("restricted_artifact_revealed") == 2
    assert event_types[-1] == "restricted_artifact_deleted"


def test_presentation_table_endpoint_pages_persisted_records_beyond_inline_limit(
    tmp_path: Path,
) -> None:
    app = create_app(
        _settings(tmp_path),
        planner=FakePlanner(),
        embedded_provider=FakeEmbeddedProvider(),
    )
    run_id = "run_presentation_paging"
    app.state.store.create_run(
        run_id,
        RunCreate(mode=RunMode.agent, agentId="ap-payment", input={}),
    )
    records = [
        {
            "accounting_document": f"DOC{index:04d}",
            "amount": str(index),
            "supplier_bank_account": "must-not-be-projected",
        }
        for index in range(207)
    ]
    columns = [
        PresentationColumn(
            key="accounting_document",
            label=LocalizedText(zh="会计凭证", en="Accounting document"),
        ),
        PresentationColumn(
            key="amount",
            label=LocalizedText(zh="金额", en="Amount"),
            format="decimal",
        ),
    ]
    result = RunResult(
        run_id=run_id,
        mode=RunMode.agent,
        agent_id="ap-payment",
        rule_results=[
            {
                "rule_id": "pageable_records",
                "business_report": {
                    "records": records,
                    "record_columns": [
                        {"key": "accounting_document"},
                        {"key": "amount", "format": "decimal"},
                    ],
                },
            }
        ],
        presentation=RunPresentation(
            title=LocalizedText(zh="供应商未清项", en="Supplier open items"),
            blocks=[
                PresentationBlock(
                    type="table",
                    title=LocalizedText(zh="业务记录", en="Business records"),
                    columns=columns,
                    rows=[
                        PresentationRow(
                            values=[
                                LocalizedText(
                                    zh=record["accounting_document"],
                                    en=record["accounting_document"],
                                ),
                                LocalizedText(zh=record["amount"], en=record["amount"]),
                            ]
                        )
                        for record in records[:200]
                    ],
                    total_rows=len(records),
                )
            ],
        ),
    )
    app.state.store.update_run(
        run_id,
        status=RunStatus.completed,
        result_json=result.model_dump(mode="json"),
    )

    with TestClient(app) as client:
        response = client.get(
            f"/api/runs/{run_id}/presentation/blocks/0/rows",
            params={"offset": 200, "limit": 20},
        )
    assert response.status_code == 200
    payload = response.json()
    assert payload["total_rows"] == 207
    assert payload["has_next"] is False
    assert len(payload["rows"]) == 7
    assert payload["rows"][0]["values"][0]["zh"] == "DOC0200"
    assert "must-not-be-projected" not in response.text


def test_p2p_multi_po_contract_accepts_one_to_fifty_unique_numeric_strings() -> None:
    root = Path(__file__).resolve().parents[1]
    schema = AgentRepository(root / "agents").get("procure-to-pay-status")["execution"][
        "inputSchema"
    ]
    _validate_input({"purchase_orders": ["1"]}, schema)
    _validate_input(
        {"purchase_orders": [str(4500000000 + index) for index in range(50)]},
        schema,
    )

    invalid_values = [
        {"purchase_orders": []},
        {"purchase_orders": [str(4500000000 + index) for index in range(51)]},
        {"purchase_orders": ["4500000001", "4500000001"]},
        {"purchase_orders": "4500000001"},
        {"purchase_orders": ["PO-4500000001"]},
        {"purchase_orders": [""]},
    ]
    for invalid in invalid_values:
        try:
            _validate_input(invalid, schema)
        except ValueError as exc:
            assert getattr(exc, "code", None) == "agent_input_invalid"
        else:
            raise AssertionError(f"Expected invalid P2P batch input to be rejected: {invalid}")


def test_validate_input_accepts_punctuated_sap_identifier_and_rejects_controls() -> None:
    schema = {
        "type": "object",
        "properties": {
            "supplier": {
                "type": "string",
                "minLength": 1,
                "maxLength": 10,
                "x-sapba-sap-identifier": True,
            }
        },
        "required": ["supplier"],
        "additionalProperties": False,
    }

    _validate_input({"supplier": "SUP-001"}, schema)

    for invalid in ("SUP\n001", "SUP\x7f001"):
        try:
            _validate_input({"supplier": invalid}, schema)
        except ValueError as exc:
            assert getattr(exc, "code", None) == "agent_input_invalid"
            assert getattr(exc, "detail", None) == {
                "constraint": "sap_identifier",
                "field": "supplier",
            }
        else:
            raise AssertionError("A SAP identifier containing control characters was accepted")


def test_validate_input_enforces_iso_date_and_bounded_date_range() -> None:
    schema = {
        "type": "object",
        "properties": {
            "date_from": {"type": "string", "format": "date"},
            "date_to": {"type": "string", "format": "date"},
        },
        "required": ["date_from", "date_to"],
        "additionalProperties": False,
        "dateRangePairs": [{"from": "date_from", "to": "date_to", "maxDays": 31}],
    }

    _validate_input({"date_from": "2026-08-01", "date_to": "2026-08-17"}, schema)
    for invalid in (
        {"date_from": "2026/08/01", "date_to": "2026-08-17"},
        {"date_from": "2026-08-17", "date_to": "2026-08-01"},
        {"date_from": "2026-01-01", "date_to": "2026-08-17"},
    ):
        try:
            _validate_input(invalid, schema)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected invalid date range to be rejected: {invalid}")


def test_server_defaults_apply_only_to_omitted_opted_in_fields() -> None:
    schema = {
        "type": "object",
        "properties": {
            "profile": {
                "type": "string",
                "default": "SAP000000001",
                "x-sapba-server-default": True,
            },
            "ui_only": {"type": "string", "default": "not-injected"},
        },
        "required": ["profile"],
        "additionalProperties": False,
    }

    resolved, fields = _resolve_server_defaults({}, schema)
    assert resolved == {"profile": "SAP000000001"}
    assert fields == ["profile"]

    custom, fields = _resolve_server_defaults({"profile": "CUSTOM_001"}, schema)
    assert custom == {"profile": "CUSTOM_001"}
    assert fields == []

    explicit_empty, fields = _resolve_server_defaults({"profile": ""}, schema)
    assert explicit_empty == {"profile": ""}
    assert fields == []
    try:
        _validate_input(explicit_empty, schema)
    except ValueError:
        pass
    else:
        raise AssertionError("An explicit empty required input must not be replaced by a default")


def test_business_date_server_default_fills_only_an_omitted_date() -> None:
    schema = {
        "type": "object",
        "properties": {
            "date_to": {
                "type": "string",
                "format": "date",
                "x-sapba-server-default": "business_date",
            }
        },
        "required": ["date_to"],
        "additionalProperties": False,
    }

    resolved, fields = _resolve_server_defaults({}, schema)
    assert resolved == {"date_to": date.today().isoformat()}
    assert fields == ["date_to"]

    custom, fields = _resolve_server_defaults({"date_to": "2026-08-31"}, schema)
    assert custom == {"date_to": "2026-08-31"}
    assert fields == []


def test_fixed_agent_input_is_normalized_before_first_persistence(tmp_path: Path) -> None:
    app = create_app(
        _settings(tmp_path),
        planner=FakePlanner(),
        embedded_provider=FakeEmbeddedProvider(),
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/runs",
            json={
                "mode": "agent",
                "agentId": "mrp-exception-analysis",
                "input": {
                    "material": "  tg10\t",
                    "plant": " 1710 ",
                    "mrp_area": " 1710 ",
                    "shortage_profile": " sap000000001 ",
                    "shortage_counter": " 001 ",
                },
            },
        )
        assert response.status_code == 202
        record = client.get(f"/api/runs/{response.json()['run_id']}").json()

    assert record["input"] == {
        "material": "TG10",
        "plant": "1710",
        "mrp_area": "1710",
        "shortage_profile": "SAP000000001",
        "shortage_counter": "001",
    }


def test_supplier_performance_agent_accepts_hyphenated_supplier_id(tmp_path: Path) -> None:
    app = create_app(
        _settings(tmp_path),
        planner=FakePlanner(),
        embedded_provider=FakeEmbeddedProvider(),
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/runs",
            json={
                "mode": "agent",
                "agentId": "supplier-performance-risk",
                "input": {
                    "supplier": "SUP-001",
                    "purchasing_organization": "1710",
                    "date_from": "2017-10-01",
                    "date_to": "2017-10-31",
                },
            },
        )
        assert response.status_code == 202
        record = client.get(f"/api/runs/{response.json()['run_id']}").json()

        invalid = client.post(
            "/api/runs",
            json={
                "mode": "agent",
                "agentId": "supplier-performance-risk",
                "input": {
                    "supplier": "SUPPLIER001",
                    "purchasing_organization": "1710",
                    "date_from": "2017-10-01",
                    "date_to": "2017-10-31",
                },
            },
        )

    assert record["input"]["supplier"] == "SUP-001"
    assert invalid.status_code == 409
    assert invalid.json()["detail"] == {
        "code": "agent_input_invalid",
        "message": "Input supplier must contain at most 10 character(s).",
        "detail": {
            "constraint": "max_length",
            "field": "supplier",
            "maximum": 10,
        },
    }


class FakeEmbeddedProvider:
    def __init__(self, *, complete: bool = True) -> None:
        self.complete = complete
        self.schema_calls: list[tuple[str, tuple[str, ...]]] = []
        self.validated_plans: list[dict[str, Any]] = []
        self.executed_plans: list[dict[str, Any]] = []

    async def health(self) -> dict[str, Any]:
        return {"ok": True, "data": {"runtime_enabled": True, "read_only": True}}

    async def catalog(self, query: str = "", skip: int = 0, limit: int = 100) -> dict[str, Any]:
        del skip, limit
        return {
            "ok": True,
            "data": {
                "items": [
                    {
                        "service_name": "API_PURCHASEORDER_PROCESS_SRV",
                        "odata_version": "2.0",
                        "entity_sets": ["A_PurchaseOrder"],
                        "read_only": True,
                        "query": query,
                    }
                ]
            },
        }

    async def guidance(self, query: str) -> dict[str, Any]:
        return {"ok": True, "data": {"query": query, "evidence_policy": "advisory_only"}}

    async def schema(
        self,
        service_name: str,
        entity_sets: list[str] | str,
        query: str = "",
        *,
        odata_version: str,
        include_fields: bool = True,
        max_fields: int = 5000,
    ) -> dict[str, Any]:
        del query, include_fields, max_fields
        entities = [entity_sets] if isinstance(entity_sets, str) else list(entity_sets)
        self.schema_calls.append((service_name, tuple(entities)))
        return {
            "ok": True,
            "data": {
                "service": {"service_name": service_name, "odata_version": odata_version},
                "entities": [
                    {
                        "service_name": service_name,
                        "odata_version": odata_version,
                        "entity_set": entity,
                        "runtime_available": True,
                        "executable": True,
                    }
                    for entity in entities
                ],
                "fields": [
                    {
                        "service_name": service_name,
                        "odata_version": odata_version,
                        "entity_set": entity,
                        "field_name": "PurchaseOrder",
                        "selectable": True,
                        "filterable": True,
                        "sortable": True,
                        "runtime_available": True,
                        "executable": True,
                    }
                    for entity in entities
                ],
                "schema_authority": True,
                "fields_truncated": False,
                "compatibility_status": "compatible",
            },
            "validation_issues": [],
        }

    async def validate_plan(self, plan: dict[str, Any], query: str = "") -> dict[str, Any]:
        del query
        self.validated_plans.append(plan)
        return {"ok": True, "status": "validated"}

    async def execute_plan(
        self,
        plan: dict[str, Any],
        query: str = "",
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        del query, conversation_id
        self.executed_plans.append(plan)
        entity_set = str(plan.get("entity_set") or "")
        if entity_set == "A_MRPMaterial":
            results = [
                {
                    "Material": "MAT001",
                    "MRPPlant": "1010",
                    "MRPArea": "1010",
                    "MaterialProcurementCategory": "F",
                    "MaterialProcurementCatName": "External procurement",
                    "BaseUnit": "ST",
                }
            ]
        elif entity_set == "MaterialCoverages":
            results = [
                {
                    "Material": "MAT001",
                    "MRPPlant": "1010",
                    "MRPArea": "1010",
                    "MaterialShortageProfile": "SAP000000001",
                    "MaterialShortageProfileCount": "001",
                    "MRPPlanningSegmentNumber": "",
                    "MRPPlanningSegmentType": "02",
                    "MaterialShortageStartDate": "2026-08-17",
                    "MaterialShortageEndDate": "9999-12-31",
                    "MaterialShortageQuantity": "10",
                    "MaterialBaseUnit": "ST",
                    "MaterialLastMRPDateTime": "2026-08-17T00:00:00Z",
                }
            ]
        else:
            results = [{"PurchaseOrder": "4500000001"}]
        return {
            "ok": True,
            "case_id": "case-001",
            "data": {
                "results": results,
                "source_complete": self.complete,
            },
            "pagination": {
                "total_count": 1,
                "total_count_known": True,
                "has_next": False,
            },
            "presentation": {"text": "One read-only SAP record was found."},
        }

    async def execute_get(self, request: dict[str, Any]) -> dict[str, Any]:
        return await self.execute_plan(request)


class FakePlanner:
    def __init__(
        self,
        *,
        clarify_once: bool = False,
        method: str = "GET",
        top: int | None = None,
    ) -> None:
        self.clarify_once = clarify_once
        self.method = method
        self.top = top
        self.calls = 0
        self.queries: list[str] = []

    async def plan(
        self,
        query: str,
        catalog: dict[str, Any],
        guidance: dict[str, Any],
        skills: list[dict[str, Any]],
        thread_id: str | None = None,
    ) -> PlannerDecision:
        del catalog, guidance, skills
        self.calls += 1
        self.queries.append(query)
        if self.clarify_once and self.calls == 1:
            return PlannerDecision(
                intent="Find a purchase order",
                needs_clarification=True,
                clarification_question="Which purchase order?",
                thread_id="thread-001",
            )
        plan = {
            "service_name": "API_PURCHASEORDER_PROCESS_SRV",
            "odata_version": "2.0",
            "entity_set": "A_PurchaseOrder",
            "http_method": self.method,
            "plan_kind": "direct",
            "filters": [
                {"field": "PurchaseOrder", "operator": "eq", "value": "4500000001", "value_type": "string"}
            ],
            "rationale": query,
        }
        if self.top is not None:
            plan["top"] = self.top
        return PlannerDecision(
            intent="Find a purchase order",
            plan=plan,
            thread_id=thread_id or "thread-001",
        )


class FeedbackPlanner(FakePlanner):
    def __init__(self) -> None:
        super().__init__()
        self.feedback_reviews: list[dict[str, Any]] = []
        self.presentation_revisions: list[dict[str, Any]] = []

    async def review_free_query_feedback(self, **payload: Any) -> dict[str, Any]:
        self.feedback_reviews.append(payload)
        feedback = str(payload.get("feedback") or "")
        hint = payload.get("feedback_type_hint")
        if "澄清" in feedback and not payload.get("supplemental_input"):
            return {
                "feedback_type": "unclear",
                "action": "clarify",
                "revised_intent": "",
                "revised_query": "",
                "required_changes": [],
                "preserved_scope": [],
                "candidate_expectations": [],
                "clarification_question": "请说明需要修改查询范围还是展示方式？",
                "reason": "The requested correction is ambiguous.",
            }
        if hint == "presentation":
            return {
                "feedback_type": "presentation",
                "action": "reinterpret",
                "revised_intent": "Present the same validated evidence differently",
                "revised_query": payload.get("previous_query"),
                "required_changes": ["presentation"],
                "preserved_scope": ["sap_evidence"],
                "candidate_expectations": [],
                "clarification_question": "",
                "reason": "Only presentation changes are required.",
            }
        return {
            "feedback_type": hint or "missing_evidence",
            "action": "requery",
            "revised_intent": "Collect the requested additional SAP evidence",
            "revised_query": f"{payload.get('previous_query')}\nCorrection: {feedback}",
            "required_changes": ["sap_evidence"],
            "preserved_scope": [],
            "candidate_expectations": [],
            "clarification_question": "",
            "reason": "The requested evidence requires another GET-only SAP query.",
        }

    async def revise_free_query_presentation(self, **payload: Any) -> dict[str, Any]:
        self.presentation_revisions.append(payload)
        presentation = json.loads(json.dumps(payload["previous_presentation"]))
        presentation["title"] = {
            "zh": "按用户反馈调整后的结果",
            "en": "Result revised from user feedback",
        }
        return {
            "summary": {
                "zh": "已基于上一轮已验证证据调整展示，未重新查询 SAP。",
                "en": "The presentation was revised from validated evidence without another SAP query.",
            },
            "presentation": presentation,
        }


class TimeoutSummaryPlanner(FakePlanner):
    async def summarize(self, **_kwargs: Any) -> dict[str, str]:
        raise TimeoutError("Simulated summary deadline")


class HarnessPlanner(FakePlanner):
    fixture_skill_id = "fixture-read-only"
    async def plan(
        self,
        query: str,
        catalog: dict[str, Any],
        guidance: dict[str, Any],
        skills: list[dict[str, Any]],
        thread_id: str | None = None,
    ) -> PlannerDecision:
        del catalog, guidance
        assert [item["skill_id"] for item in skills] == ["fixture-read-only"]
        return PlannerDecision(
            intent="Query SAP then run an approved read-only Skill",
            plan={
                "kind": "sap_business_agents_harness",
                "steps": [
                    {
                        "id": "query_sap",
                        "tool": "sap_read",
                        "reason": "Collect source evidence",
                        "plan": {
                            "service_name": "API_PURCHASEORDER_PROCESS_SRV",
                            "odata_version": "2.0",
                            "entity_set": "A_PurchaseOrder",
                            "http_method": "GET",
                            "plan_kind": "direct",
                        },
                    },
                    {
                        "id": "review_fixture",
                        "tool": "skill",
                        "skill_id": "fixture-read-only",
                        "reason": "Exercise the approved structured Skill contract",
                        "input": {"sap": "{{steps.query_sap.output}}"},
                    },
                ],
            },
            thread_id=thread_id or "thread-harness",
        )


class SchemaRejectingEmbeddedProvider(FakeEmbeddedProvider):
    async def validate_plan(self, plan: dict[str, Any], query: str = "") -> dict[str, Any]:
        del query
        self.validated_plans.append(plan)
        encoded = json.dumps(plan)
        invalid = "ObsoleteField" in encoded
        return {
            "ok": not invalid,
            "status": "validated" if not invalid else "rejected",
            "validation_issues": (
                []
                if not invalid
                else [
                    {
                        "code": "schema_drift_field_unavailable",
                        "entity_set": "A_PurchaseOrder",
                        "field": "ObsoleteField",
                    }
                ]
            ),
        }


class GroundingPlanner(FakePlanner):
    def __init__(self, *, needs_repair: bool = False) -> None:
        super().__init__()
        self.needs_repair = needs_repair
        self.ground_calls: list[int] = []

    async def plan(
        self,
        query: str,
        catalog: dict[str, Any],
        guidance: dict[str, Any],
        skills: list[dict[str, Any]],
        thread_id: str | None = None,
    ) -> PlannerDecision:
        decision = await super().plan(query, catalog, guidance, skills, thread_id)
        assert decision.plan is not None
        decision.plan["select_fields"] = ["PurchaseOrder", "ObsoleteField"]
        return decision

    async def ground_plan(
        self,
        *,
        query: str,
        decision: PlannerDecision,
        schemas: list[dict[str, Any]],
        relationships: dict[str, Any] | None = None,
        validation_failures: list[dict[str, Any]] | None = None,
        repair_attempt: int = 0,
    ) -> PlannerDecision:
        del query
        assert relationships is not None
        self.ground_calls.append(repair_attempt)
        assert schemas[0]["data"]["schema_authority"] is True
        assert any(
            item["field_name"] == "PurchaseOrder"
            for item in schemas[0]["data"]["fields"]
        )
        if repair_attempt:
            assert validation_failures
        keep_invalid = self.needs_repair
        assert decision.plan is not None
        plan = {**decision.plan, "select_fields": ["PurchaseOrder"]}
        if keep_invalid:
            plan["select_fields"].append("ObsoleteField")
        return decision.model_copy(update={"plan": plan})


class O2CRelationshipEmbeddedProvider(FakeEmbeddedProvider):
    async def schema(
        self,
        service_name: str,
        entity_sets: list[str] | str,
        query: str = "",
        *,
        odata_version: str,
        include_fields: bool = True,
        max_fields: int = 5000,
    ) -> dict[str, Any]:
        del query, include_fields, max_fields
        entities = [entity_sets] if isinstance(entity_sets, str) else list(entity_sets)
        self.schema_calls.append((service_name, tuple(entities)))
        fields_by_entity = {
            "A_SalesOrder": ["SalesOrder"],
            "A_OperationalAcctgDocItemCube": ["OrderID", "SalesDocument"],
        }
        return {
            "ok": True,
            "data": {
                "service": {"service_name": service_name, "odata_version": odata_version},
                "entities": [
                    {
                        "service_name": service_name,
                        "odata_version": odata_version,
                        "entity_set": entity,
                        "runtime_available": True,
                        "executable": True,
                    }
                    for entity in entities
                ],
                "fields": [
                    {
                        "service_name": service_name,
                        "odata_version": odata_version,
                        "entity_set": entity,
                        "field_name": field,
                        "selectable": True,
                        "filterable": True,
                        "sortable": True,
                        "runtime_available": True,
                        "executable": True,
                    }
                    for entity in entities
                    for field in fields_by_entity[entity]
                ],
                "schema_authority": True,
                "fields_truncated": False,
                "compatibility_status": "compatible",
            },
            "validation_issues": [],
        }


class O2CRelationshipPlanner(FakePlanner):
    def __init__(self, *, repair: bool = True) -> None:
        super().__init__()
        self.repair = repair
        self.ground_calls: list[int] = []
        self.relationship_snapshots: list[dict[str, Any]] = []

    @staticmethod
    def _plan(field: str) -> dict[str, Any]:
        return {
            "kind": "sap_business_agents_harness",
            "steps": [
                {
                    "id": "o2c_evidence",
                    "tool": "sap_read",
                    "reason": "Collect O2C evidence",
                    "plan": {
                        "service_name": "API_SALES_ORDER_SRV",
                        "odata_version": "2.0",
                        "entity_set": "A_SalesOrder",
                        "http_method": "GET",
                        "plan_kind": "multi_step",
                        "steps": [
                            {
                                "step_id": "sales_order",
                                "service_name": "API_SALES_ORDER_SRV",
                                "odata_version": "2.0",
                                "entity_set": "A_SalesOrder",
                                "http_method": "GET",
                                "filters": [
                                    {
                                        "field": "SalesOrder",
                                        "operator": "eq",
                                        "value": "SO_FIXTURE",
                                        "value_type": "string",
                                    }
                                ],
                            },
                            {
                                "step_id": "fi_evidence",
                                "service_name": "API_OPLACCTGDOCITEMCUBE_SRV",
                                "odata_version": "2.0",
                                "entity_set": "A_OperationalAcctgDocItemCube",
                                "http_method": "GET",
                                "filters": [
                                    {
                                        "field": field,
                                        "operator": "eq",
                                        "value": "SO_FIXTURE",
                                        "value_type": "string",
                                    }
                                ],
                            },
                        ],
                    },
                }
            ],
        }

    async def plan(
        self,
        query: str,
        catalog: dict[str, Any],
        guidance: dict[str, Any],
        skills: list[dict[str, Any]],
        thread_id: str | None = None,
    ) -> PlannerDecision:
        del query, catalog, guidance, skills
        return PlannerDecision(
            intent="Trace O2C evidence",
            plan=self._plan("OrderID"),
            thread_id=thread_id or "thread-o2c-relationships",
        )

    async def ground_plan(
        self,
        *,
        query: str,
        decision: PlannerDecision,
        schemas: list[dict[str, Any]],
        relationships: dict[str, Any] | None = None,
        validation_failures: list[dict[str, Any]] | None = None,
        repair_attempt: int = 0,
    ) -> PlannerDecision:
        del query, schemas
        self.ground_calls.append(repair_attempt)
        self.relationship_snapshots.append(relationships or {})
        if repair_attempt:
            assert validation_failures
            codes = {
                issue["code"]
                for failure in validation_failures
                for issue in failure.get("validation_issues", [])
            }
            assert "relationship_literal_semantic_mismatch" in codes
        field = "SalesDocument" if repair_attempt and self.repair else "OrderID"
        return decision.model_copy(update={"plan": self._plan(field)})


def _settings(tmp_path: Path) -> Settings:
    repository = Path(__file__).resolve().parents[1]
    return Settings(
        repository_root=repository,
        data_root=tmp_path / "data",
        draft_root=tmp_path / "drafts",
        skillhub_root=tmp_path / "skillhub",
        max_run_seconds=30,
        enforce_agent_acceptance=False,
    )


def _wait(client: TestClient, run_id: str, statuses: set[str] | None = None) -> dict[str, Any]:
    target = statuses or {"completed", "inconclusive", "failed", "cancelled", "waiting_input"}
    # Managed-rule subprocess startup can exceed five seconds on cold Windows CI.
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        run = client.get(f"/api/runs/{run_id}").json()
        if run["status"] in target:
            return run
        time.sleep(0.02)
    raise AssertionError(f"Run {run_id} did not reach {target}")


def _wait_feedback(
    client: TestClient,
    session_id: str,
    feedback_request_id: str,
    statuses: set[str] | None = None,
) -> dict[str, Any]:
    target = statuses or {
        "iteration_created",
        "waiting_input",
        "new_session_required",
        "failed",
        "cancelled",
    }
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        response = client.get(
            f"/api/free-query-sessions/{session_id}/feedback-requests/{feedback_request_id}"
        )
        assert response.status_code == 200, response.text
        request = response.json()
        if request["status"] in target:
            return request
        time.sleep(0.02)
    raise AssertionError(
        f"Feedback {feedback_request_id} did not reach {target}"
    )


def test_local_scheduler_runs_deterministic_and_free_query_lanes_in_parallel(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = RunStore(tmp_path / "scheduler.sqlite3")
        free_started = asyncio.Event()
        free_release = asyncio.Event()
        deterministic_finished = asyncio.Event()

        async def free_handler(_subject_id: str) -> None:
            free_started.set()
            await free_release.wait()

        async def deterministic_handler(_subject_id: str) -> None:
            deterministic_finished.set()

        async def feedback_handler(_subject_id: str) -> None:
            return None

        scheduler = LocalRunScheduler(
            store,
            {
                WorkloadClass.deterministic: deterministic_handler,
                WorkloadClass.free_query: free_handler,
                WorkloadClass.feedback_review: feedback_handler,
            },
            worker_counts={workload: 1 for workload in WorkloadClass},
        )
        await scheduler.start()
        try:
            await scheduler.enqueue(WorkloadClass.free_query, "free-run")
            await asyncio.wait_for(free_started.wait(), timeout=1)
            await scheduler.enqueue(WorkloadClass.deterministic, "fixed-run")
            await asyncio.wait_for(deterministic_finished.wait(), timeout=1)
        finally:
            free_release.set()
            await scheduler.stop()

    asyncio.run(scenario())


def test_repository_separates_active_and_inactive_schema_v2_agents() -> None:
    root = Path(__file__).resolve().parents[1]
    repository = AgentRepository(root / "agents")
    records = repository.list()
    all_records = repository.list_all()
    package_slugs = {
        json.loads(path.read_text(encoding="utf-8"))["slug"]
        for path in (root / "agents").glob("*/*/agent.json")
    }
    assert {record["slug"] for record in all_records} == package_slugs
    inactive = {
        record["slug"]
        for record in all_records
        if repository.lifecycle(record["slug"])["state"] == "inactive"
    }
    assert inactive == {"billing-dispute-classification", "billing-output-monitor"}
    assert {record["slug"] for record in records} == package_slugs - inactive
    executable = repository.executable()
    assert {record["slug"] for record in executable} == {
        record["slug"] for record in records if is_agent_executable(record)
    }
    assert "mm-listsofsoaffectedbythepo" in {record["slug"] for record in executable}
    for record in records:
        assert record["schemaVersion"] == 2
        if record.get("kind") == "platform_assistant":
            assert record["assistant"]["composable"] is False
            assert "execution" not in record
            continue
        assert record["execution"]["mode"] == "deterministic"
        assert all(
            step.get("readOnly") is True
            for step in record["execution"]["steps"]
            if step["executor"] in {"sap_read", "skill"}
        )


def test_repository_execution_eligibility_uses_lifecycle_and_validation(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    cases = [
        ("Common", "mm-po-gr-status", "active"),
        ("PP", "production-scheduling-capacity", "active"),
        ("FI", "ap-payment", "inactive"),
        ("SD", "billing-output-monitor", "inactive"),
        ("Common", "role-agent-matching", "active"),
    ]
    agents_root = tmp_path / "agents"
    for module, slug, state in cases:
        source = root / "agents" / module / slug / "agent.json"
        target = agents_root / module / slug
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target / "agent.json")
        (target / "publication.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "agent_id": slug,
                    "lifecycle_state": state,
                    "state": state,
                }
            ),
            encoding="utf-8",
        )

    repository = AgentRepository(agents_root)
    assert {item["slug"] for item in repository.list_all()} == {
        item[1] for item in cases
    }
    assert {item["slug"] for item in repository.list()} == {
        "mm-po-gr-status",
        "production-scheduling-capacity",
        "role-agent-matching",
    }
    assert [item["slug"] for item in repository.executable()] == ["mm-po-gr-status"]


@pytest.mark.parametrize("agent_id", ["billing-dispute-classification", "billing-output-monitor"])
def test_public_runtime_rejects_inactive_agent(tmp_path: Path, agent_id: str) -> None:
    settings = replace(_settings(tmp_path), enforce_agent_acceptance=True)
    app = create_app(
        settings,
        planner=FakePlanner(),
        embedded_provider=FakeEmbeddedProvider(),
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/runs",
            json={
                "mode": "agent",
                "agentId": agent_id,
                "input": {},
            },
        )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "agent_inactive"


def test_manifest_rejects_non_get_plan() -> None:
    manifest = {
        "execution": {
            "mode": "deterministic",
            "inputSchema": {"type": "object", "properties": {}},
            "steps": [
                {
                    "id": "write",
                    "executor": "sap_read",
                    "operation": "execute_plan",
                    "readOnly": True,
                    "request": {"http_method": "POST"},
                }
            ],
        }
    }
    try:
        validate_execution(manifest)
    except ManifestError as exc:
        assert "non-GET" in str(exc)
    else:
        raise AssertionError("A non-GET plan passed manifest validation")


def test_manifest_validates_opted_in_server_defaults() -> None:
    root = Path(__file__).resolve().parents[1]
    manifest = AgentRepository(root / "agents").get(
        "material-shortage-procurement-response"
    )
    validate_execution(manifest)

    invalid_marker = json.loads(json.dumps(manifest))
    invalid_marker["execution"]["inputSchema"]["properties"]["shortage_profile"][
        "x-sapba-server-default"
    ] = "true"
    try:
        validate_execution(invalid_marker)
    except ManifestError as exc:
        assert "x-sapba-server-default must be boolean" in str(exc)
    else:
        raise AssertionError("A non-boolean server-default marker passed validation")

    invalid_default = json.loads(json.dumps(manifest))
    invalid_default["execution"]["inputSchema"]["properties"]["shortage_counter"][
        "default"
    ] = "ABC"
    try:
        validate_execution(invalid_default)
    except ManifestError as exc:
        assert "default does not match pattern" in str(exc)
    else:
        raise AssertionError("An invalid server default passed manifest validation")


def test_manifest_rejects_malformed_output_mapping_template() -> None:
    root = Path(__file__).resolve().parents[1]
    manifest = AgentRepository(root / "agents").get("ar-cash-application")
    validate_execution(manifest)
    malformed = json.loads(json.dumps(manifest))
    malformed["execution"]["outputMapping"]["source_receipt_count"] = (
        "{{steps.evaluate_business_result.output.workflow_output.source_receipt_count}"
    )

    try:
        validate_execution(malformed)
    except ManifestError as exc:
        assert "malformed template expression" in str(exc)
    else:
        raise AssertionError("A malformed output mapping template passed validation")


def test_manifest_validates_sap_identifier_extension() -> None:
    root = Path(__file__).resolve().parents[1]
    manifest = AgentRepository(root / "agents").get("supplier-performance-risk")
    validate_execution(manifest)
    supplier = manifest["execution"]["inputSchema"]["properties"]["supplier"]
    assert supplier["x-sapba-sap-identifier"] is True
    assert "pattern" not in supplier

    invalid_marker = json.loads(json.dumps(manifest))
    invalid_marker["execution"]["inputSchema"]["properties"]["supplier"][
        "x-sapba-sap-identifier"
    ] = "true"
    try:
        validate_execution(invalid_marker)
    except ManifestError as exc:
        assert "x-sapba-sap-identifier must be boolean" in str(exc)
    else:
        raise AssertionError("A non-boolean SAP identifier marker passed validation")

    invalid_type = json.loads(json.dumps(manifest))
    invalid_type["execution"]["inputSchema"]["properties"]["supplier"]["type"] = "integer"
    try:
        validate_execution(invalid_type)
    except ManifestError as exc:
        assert "x-sapba-sap-identifier=true requires type=string" in str(exc)
    else:
        raise AssertionError("A non-string SAP identifier field passed validation")


def test_manifest_rejects_non_get_inside_multi_step_array() -> None:
    manifest = {
        "execution": {
            "mode": "deterministic",
            "inputSchema": {"type": "object", "properties": {}},
            "steps": [
                {
                    "id": "write",
                    "executor": "sap_read",
                    "operation": "execute_plan",
                    "readOnly": True,
                    "request": {
                        "plan_kind": "multi_step",
                        "steps": [
                            {
                                "service_name": "API_TEST_SRV",
                                "odata_version": "2.0",
                                "entity_set": "A_Test",
                                "http_method": "PATCH",
                            }
                        ],
                    },
                }
            ],
        }
    }
    try:
        validate_execution(manifest)
    except ManifestError as exc:
        assert "non-GET" in str(exc)
    else:
        raise AssertionError("A nested non-GET plan passed manifest validation")


def test_fixed_agent_runs_without_codex_and_persists_events(tmp_path: Path) -> None:
    embedded = FakeEmbeddedProvider()
    planner = FakePlanner()
    app = create_app(_settings(tmp_path), planner=planner, embedded_provider=embedded)
    with TestClient(app) as client:
        response = client.post(
            "/api/runs",
            json={
                "mode": "agent",
                "agentId": "procure-to-pay-status",
                "input": {"purchase_orders": ["4500000001"]},
            },
        )
        assert response.status_code == 202
        run = _wait(client, response.json()["run_id"])
        assert run["status"] == "completed"
        assert run["result"]["completeness"]["source_complete"] is True
        assert len(embedded.executed_plans) == 1
        assert planner.calls == 0
        assert run["result"]["rule_results"][0]["rule_id"] == "p2p_deterministic_status_v3"
        assert run["result"]["summary"]["zh"]
        assert run["result"]["presentation"]["schema_version"] == "1.0"
        assert any(
            block["type"] in {"table", "key_value"}
            for block in run["result"]["presentation"]["blocks"]
        )
        assert run["result"]["tool_calls"][0]["plugin_id"] == "embedded-sap-odata"
        assert run["result"]["tool_calls"][0]["capability"] == "sap_read.v2"
        assert run["result"]["tool_calls"][0]["odata_versions"] == ["2.0"]
        assert run["result"]["evidence"][0]["call_id"].startswith("call_")
        artifact_names = {artifact["name"] for artifact in run["result"]["artifacts"]}
        assert {"report.md", "business-stages.csv", "evidence.csv", "result.json"}.issubset(
            artifact_names
        )
        report = client.get(f"/api/runs/{run['run_id']}/artifacts/report.md")
        assert report.status_code == 200
        assert "## 业务结论" in report.text
        assert "## 关键业务指标" in report.text
        assert "## 建议下一步" in report.text
        events = app.state.store.events_after(run["run_id"])
        assert "step_started" in {event.type for event in events}
        assert "rule_completed" in {event.type for event in events}


def test_embedded_provider_is_the_only_sap_read_capability(
    tmp_path: Path,
) -> None:
    embedded = FakeEmbeddedProvider()
    app = create_app(
        _settings(tmp_path),
        planner=FakePlanner(),
        embedded_provider=embedded,
    )
    with TestClient(app) as client:
        providers = client.get("/api/providers/sap-read").json()
        assert providers["selected_provider"] == "embedded"
        assert providers["selected_plugin_id"] == "embedded-sap-odata"
        assert providers["automatic_fallback"] is False
        response = client.post(
            "/api/runs",
            json={
                "mode": "agent",
                "agentId": "procure-to-pay-status",
                "input": {"purchase_orders": ["4500000001"]},
            },
        )
        run = _wait(client, response.json()["run_id"])
        assert run["status"] == "completed"
        assert run["result"]["tool_calls"][0]["plugin_id"] == "embedded-sap-odata"
        assert len(embedded.executed_plans) == 1


def test_complete_mm_api_evidence_skips_every_conditional_adt_step(
    tmp_path: Path,
) -> None:
    embedded = FakeEmbeddedProvider()
    app = create_app(
        _settings(tmp_path),
        planner=FakePlanner(),
        embedded_provider=embedded,
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/runs",
            json={
                "mode": "agent",
                "agentId": "material-shortage-procurement-response",
                "input": {
                    "material": "MAT001",
                    "plant": "1010",
                    "mrp_area": "1010",
                    "purchasing_organization": "1010",
                    "shortage_profile": "SAP000000001",
                    "shortage_counter": "001",
                    "as_of": "2026-08-17",
                },
            },
        )
        run = _wait(client, response.json()["run_id"])
        assert run["status"] == "completed"
        assert len(embedded.executed_plans) == 8
        adt_steps = {
            "adt_mrp", "adt_pr", "adt_po_scope", "adt_po",
            "adt_source_scope", "adt_source",
        }
        skipped = {
            item["step_id"]
            for item in run["result"]["steps"]
            if item["status"] == "skipped"
        }
        assert skipped == adt_steps
        assert all(call.get("skill_id") != "sap-adt-table-export" for call in run["result"]["tool_calls"])
        events = app.state.store.events_after(run["run_id"])
        assert sum(event.type == "step_skipped" for event in events) == 6


def test_shortage_agent_api_defaults_are_persisted_and_custom_values_override(
    tmp_path: Path,
) -> None:
    embedded = FakeEmbeddedProvider()
    app = create_app(
        _settings(tmp_path),
        planner=FakePlanner(),
        embedded_provider=embedded,
    )
    base_input = {
        "material": "MAT001",
        "plant": "1010",
        "mrp_area": "1010",
        "purchasing_organization": "1010",
        "as_of": "2026-08-17",
    }

    with TestClient(app) as client:
        default_response = client.post(
            "/api/runs",
            json={
                "mode": "agent",
                "agentId": "material-shortage-procurement-response",
                "input": base_input,
            },
        )
        assert default_response.status_code == 202
        default_run = _wait(client, default_response.json()["run_id"])
        assert default_run["input"]["shortage_profile"] == "SAP000000001"
        assert default_run["input"]["shortage_counter"] == "001"
        assert default_run["result"]["input"]["shortage_profile"] == "SAP000000001"
        assert default_run["result"]["input"]["shortage_counter"] == "001"
        default_events = app.state.store.events_after(default_run["run_id"])
        defaults_event = next(
            event for event in default_events if event.type == "input_defaults_applied"
        )
        assert defaults_event.data == {
            "scope": "agent",
            "agent_id": "material-shortage-procurement-response",
            "fields": ["shortage_profile", "shortage_counter"],
        }
        coverage_plan = next(
            plan
            for plan in embedded.executed_plans
            if plan.get("entity_set") == "MaterialCoverages"
        )
        coverage_filters = {
            item["field"]: item["value"] for item in coverage_plan["filters"]
        }
        assert coverage_filters["MaterialShortageProfile"] == "SAP000000001"
        assert coverage_filters["MaterialShortageProfileCount"] == "001"

        custom_response = client.post(
            "/api/runs",
            json={
                "mode": "agent",
                "agentId": "material-shortage-procurement-response",
                "input": {
                    **base_input,
                    "shortage_profile": "CUSTOM_001",
                    "shortage_counter": "007",
                },
            },
        )
        assert custom_response.status_code == 202
        custom_run = _wait(client, custom_response.json()["run_id"])
        assert custom_run["input"]["shortage_profile"] == "CUSTOM_001"
        assert custom_run["input"]["shortage_counter"] == "007"
        custom_events = app.state.store.events_after(custom_run["run_id"])
        assert all(event.type != "input_defaults_applied" for event in custom_events)
        custom_coverage_plan = next(
            plan
            for plan in reversed(embedded.executed_plans)
            if plan.get("entity_set") == "MaterialCoverages"
        )
        custom_filters = {
            item["field"]: item["value"] for item in custom_coverage_plan["filters"]
        }
        assert custom_filters["MaterialShortageProfile"] == "CUSTOM_001"
        assert custom_filters["MaterialShortageProfileCount"] == "007"


def test_published_workflow_catalog_exposes_safe_publication_metadata(tmp_path: Path) -> None:
    app = create_app(
        _settings(tmp_path),
        planner=FakePlanner(),
        embedded_provider=FakeEmbeddedProvider(),
    )
    with TestClient(app) as client:
        response = client.get("/api/workflows/catalog?state=all")
    assert response.status_code == 200, response.text
    catalog = {item["id"]: item for item in response.json()}
    assert {"p2p-batch-payment-review", "workflow-ec0e3072"} <= set(catalog)
    legacy = catalog["p2p-batch-payment-review"]
    assert legacy["publication"] == {
        "validation_status": "unknown",
        "validation_run_id": None,
        "validated_at": None,
        "evidence_gap_codes": [],
        "acknowledgement_recorded": False,
    }
    published = catalog["workflow-ec0e3072"]
    assert published["read_only"] is True
    assert published["node_count"] == 2
    assert published["publication"]["validation_status"] == "inconclusive"
    assert published["publication"]["acknowledgement_recorded"] is True
    assert published["publication"]["evidence_gap_codes"] == [
        "bank_settlement_not_proven",
        "payment_run_and_bank_master_evidence",
    ]
    assert set(published) == {
        "id",
        "version",
        "title",
        "description",
        "read_only",
        "node_count",
        "lifecycle",
        "management",
        "publication",
    }
    assert published["lifecycle"]["state"] == "active"
    assert published["lifecycle"]["current_version"] == "1.0.0"
    assert published["management"]["can_deactivate"] is True
    assert published["management"]["can_activate"] is False


def test_shortage_agent_explicit_empty_or_null_defaulted_input_is_rejected(
    tmp_path: Path,
) -> None:
    app = create_app(
        _settings(tmp_path),
        planner=FakePlanner(),
        embedded_provider=FakeEmbeddedProvider(),
    )
    base_input = {
        "material": "MAT001",
        "plant": "1010",
        "mrp_area": "1010",
        "purchasing_organization": "1010",
        "shortage_counter": "001",
        "as_of": "2026-08-17",
    }
    with TestClient(app) as client:
        for invalid in ("", None):
            response = client.post(
                "/api/runs",
                json={
                    "mode": "agent",
                    "agentId": "material-shortage-procurement-response",
                    "input": {**base_input, "shortage_profile": invalid},
                },
            )
            assert response.status_code == 409
            payload = response.json()["detail"]
            assert payload["code"] == "agent_input_invalid"
            assert payload["detail"] == {
                "constraint": "required",
                "fields": ["shortage_profile"],
            }


def test_skill_contract_gap_fails_closed_instead_of_being_recorded(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    calls: list[dict[str, Any]] = []

    class CapabilityGapSap(FakeEmbeddedProvider):
        async def execute_plan(
            self,
            plan: dict[str, Any],
            query: str = "",
            conversation_id: str | None = None,
        ) -> dict[str, Any]:
            result = await super().execute_plan(plan, query, conversation_id)
            result["ok"] = False
            result["error"] = {
                "code": "schema_drift_field_unavailable",
                "message": "Fixture simulates a released API evidence gap.",
            }
            result["data"]["source_complete"] = False
            return result

    async def incompatible_contract(
        _registry: SkillRegistry,
        skill_id: str,
        input_payload: dict[str, Any],
    ) -> dict[str, Any]:
        calls.append(input_payload)
        raise SkillError(
            "Installed sap-adt-table-export contract still exposes caller-managed connection selection.",
            code="skill_contract_incompatible",
            detail={
                "skill_id": skill_id,
                "expected_contract": "skill_managed_default_connection",
            },
        )

    monkeypatch.setattr(SkillRegistry, "execute", incompatible_contract)
    embedded = CapabilityGapSap(complete=False)
    app = create_app(
        _settings(tmp_path),
        planner=FakePlanner(),
        embedded_provider=embedded,
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/runs",
            json={
                "mode": "agent",
                "agentId": "material-shortage-procurement-response",
                "input": {
                    "material": "MAT001",
                    "plant": "1010",
                    "mrp_area": "1010",
                    "purchasing_organization": "1010",
                    "shortage_profile": "SAP000000001",
                    "shortage_counter": "001",
                    "as_of": "2026-08-17",
                },
            },
        )
        run = _wait(client, response.json()["run_id"])

    assert run["status"] == "failed"
    assert run["error"]["code"] == "skill_contract_incompatible"
    assert calls
    assert all("connection_profile" not in payload for payload in calls)


def test_skillhub_local_configuration_endpoint_is_not_writable(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings, planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider())
    with TestClient(app) as client:
        response = client.put(
            "/api/config/skillhub",
            json={"values": {"SAP_USERNAME": "caller-must-not-configure-skillhub"}},
        )
    assert response.status_code == 404
    assert not (settings.skillhub_root / ".env").exists()


def test_plugin_api_exposes_lifecycle_and_capability_inventory(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider())
    with TestClient(app) as client:
        plugins = client.get("/api/plugins")
        assert plugins.status_code == 200
        assert {item["plugin_id"] for item in plugins.json()} == {
            "business-agent-catalog",
            "codex-runtime",
            "embedded-sap-odata",
            "sapskillhub",
        }
        capabilities = client.get("/api/capabilities").json()
        assert {
            "agent_runtime.v2",
            "agent_runtime.v1",
            "authoring.v1",
            "business_agent.v1",
            "sap_read.v2",
            "skill_catalog.v1",
            "skill_execute.v1",
        }.issubset({item["capability"] for item in capabilities})
        health = client.post("/api/plugins/embedded-sap-odata/health")
        assert health.status_code == 200
        assert health.json()["plugin"]["status"] == "ready"
        catalog = client.get("/api/tools/sap-read")
        assert catalog.status_code == 200


def test_core_plugins_reject_lifecycle_requests(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings, planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider())
    ids = {"business-agent-catalog", "codex-runtime", "embedded-sap-odata", "sapskillhub"}
    headers = {"X-SAPBA-Action": "plugin-lifecycle"}
    with TestClient(app) as client:
        plugins = client.get("/api/plugins").json()
        assert {p["plugin_id"] for p in plugins if not p["can_disable"]} == ids
        state = settings.plugin_state_path
        before = state.read_bytes() if state.exists() else None
        for plugin_id in ids:
            url = "/api/plugins/" + plugin_id
            results = [
                client.put(url + "/enabled", json={"enabled": False}),
                client.delete(url + "/installation", headers=headers),
                *(client.put(url + "/installation", headers=headers,
                             json={"action": action, "version": "1.0.0"})
                  for action in ("install", "upgrade", "rollback")),
            ]
            for response in results:
                assert response.status_code == 409, response.text
                assert response.json()["detail"]["code"] == "plugin_protected"
            item = client.get(url).json()
            assert item["enabled"] and not item["managed"]
            assert item["version"] == app.version
        assert (state.read_bytes() if state.exists() else None) == before
        free = client.post("/api/runs", json={"mode": "free_query", "query": "查询采购订单 4500000001"})
        assert _wait(client, free.json()["run_id"])["status"] == "completed"


def test_unavailable_runtime_does_not_block_fixed_agent_but_blocks_free_query(
    tmp_path: Path, monkeypatch,
) -> None:
    from sap_business_agents_platform.plugins import CodexRuntimePluginProvider

    async def failed_health(self):
        raise RuntimeError("Runtime unavailable")

    monkeypatch.setattr(CodexRuntimePluginProvider, "health", failed_health)
    planner = FakePlanner()
    app = create_app(_settings(tmp_path), planner=planner, embedded_provider=FakeEmbeddedProvider())
    with TestClient(app) as client:
        runtime = client.get("/api/plugins/codex-runtime").json()
        assert runtime["enabled"] and runtime["status"] == "failed"

        fixed = client.post(
            "/api/runs",
            json={
                "mode": "agent",
                "agentId": "procure-to-pay-status",
                "input": {"purchase_orders": ["4500000001"]},
            },
        )
        fixed_run = _wait(client, fixed.json()["run_id"])
        assert fixed_run["status"] == "completed"
        assert planner.calls == 0

        free = client.post(
            "/api/runs", json={"mode": "free_query", "query": "查询采购订单 4500000001"}
        )
        free_run = _wait(client, free.json()["run_id"])
        assert free_run["status"] == "failed"
        assert free_run["error"]["code"] == "capability_unavailable"


def test_free_query_uses_explicit_harness_and_embedded_validation(tmp_path: Path) -> None:
    embedded = FakeEmbeddedProvider(complete=False)
    planner = FakePlanner()
    app = create_app(_settings(tmp_path), planner=planner, embedded_provider=embedded)
    with TestClient(app) as client:
        response = client.post(
            "/api/runs",
            json={"mode": "free_query", "query": "查询采购订单 4500000001"},
        )
        run = _wait(client, response.json()["run_id"])
        assert run["status"] == "inconclusive"
        assert run["thread_id"] == "thread-001"
        assert run["runtime"]["provider_id"] == "codex"
        assert run["runtime"]["sdk_id"] == "codex-python-sdk"
        assert run["result"]["runtime"] == run["runtime"]
        assert planner.calls == 1
        assert len(embedded.validated_plans) == 2
        assert embedded.validated_plans[-1:] == embedded.executed_plans
        assert embedded.schema_calls == [
            ("API_PURCHASEORDER_PROCESS_SRV", ("A_PurchaseOrder",))
        ]
        assert run["result"]["summary"]["zh"] == "One read-only SAP record was found."
        assert run["result"]["presentation"]["blocks"][0]["type"] == "text"
        execute = next(call for call in run["result"]["tool_calls"] if call["tool"] == "sap_query_execute")
        assert execute["input"]["plan"]["odata_version"] == "2.0"
        assert client.get(
            f"/api/runs/{run['run_id']}/artifacts/result.json"
        ).status_code == 200
        assert client.get(
            f"/api/runs/{run['run_id']}/artifacts/evidence.csv"
        ).status_code == 200


def test_harness_never_calls_retired_summary(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings, planner=TimeoutSummaryPlanner(), embedded_provider=FakeEmbeddedProvider())
    with TestClient(app) as client:
        response = client.post(
            "/api/runs", json={"mode": "free_query", "query": "查询采购订单 4500000001"}
        )
        run = _wait(client, response.json()["run_id"])
        assert run["status"] == "completed"
        assert run["result"]["evidence"]
        assert run["result"]["summary"]["zh"] == "One read-only SAP record was found."
        assert run["result"]["errors"] == []
        assert run["runtime"]["execution_flow"] == "harness"


def test_free_query_with_explicit_top_is_inconclusive_even_when_embedded_is_complete(
    tmp_path: Path,
) -> None:
    embedded = FakeEmbeddedProvider(complete=True)
    app = create_app(_settings(tmp_path), planner=FakePlanner(top=1), embedded_provider=embedded)
    with TestClient(app) as client:
        response = client.post(
            "/api/runs",
            json={"mode": "free_query", "query": "查询采购订单 4500000001"},
        )
        run = _wait(client, response.json()["run_id"])
        assert run["status"] == "inconclusive"
        assert run["result"]["completeness"]["source_complete"] is False
        assert run['result']['harness']['stop_reason'] == 'completed'
        assert embedded.executed_plans[0]["top"] == 1


def test_harness_completeness_uses_validated_final_evidence_scope(tmp_path: Path) -> None:
    app = create_app(
        _settings(tmp_path),
        planner=FakePlanner(),
        embedded_provider=FakeEmbeddedProvider(),
    )
    run_id = "run_final_scope"
    app.state.store.create_run(
        run_id,
        RunCreate(mode=RunMode.free_query, query="supplier open items"),
    )
    final_ref = "ev_111111111111111111111111"
    diagnostic_ref = "ev_222222222222222222222222"
    result = RunResult(
        run_id=run_id,
        mode=RunMode.free_query,
        query="supplier open items",
        plan={
            "kind": "sap_business_agents_harness",
            "steps": [
                {
                    "id": "final_query",
                    "tool": "sap_read",
                    "plan": {
                        "service_name": "API_TEST_SRV",
                        "odata_version": "2.0",
                        "entity_set": "A_Test",
                    },
                }
            ],
        },
        evidence=[
            {
                "evidence_ref": diagnostic_ref,
                "source_type": "sap_live",
                "source_complete": False,
                "row_count": 1000,
            },
            {
                "evidence_ref": final_ref,
                "source_type": "sap_live",
                "source_complete": True,
                "row_count": 6,
            },
        ],
        rule_results=[
            {
                "rule_id": "harness_evidence_contract",
                "business_complete": True,
                "missing_evidence": [],
                "evidence_refs": [final_ref],
            }
        ],
        presentation=RunPresentation(
            title=LocalizedText(zh="供应商项目", en="Supplier items"),
            blocks=[
                PresentationBlock(
                    type="notice",
                    text=LocalizedText(zh="最终范围完整。", en="Final scope is complete."),
                    claim_scope="customer_business_fact",
                    evidence_refs=[final_ref],
                    source_complete=True,
                )
            ],
            validation_ref="validation_final_scope",
        ),
        harness=HarnessResult(stop_reason="completed"),
    )

    selected, scope = _completeness_evidence_scope(result)
    assert [item["evidence_ref"] for item in selected] == [final_ref]
    assert scope == {
        "final_report_scoped": True,
        "referenced_count": 1,
        "audit_only_count": 1,
        "missing_reference_count": 0,
    }
    unknown_reference = result.model_copy(deep=True)
    unknown_reference.rule_results[0]["evidence_refs"].append(
        "ev_999999999999999999999999"
    )
    _, unknown_scope = _completeness_evidence_scope(unknown_reference)
    assert unknown_scope["missing_reference_count"] == 1

    app.state.coordinator._complete_result(run_id, result)
    completed = app.state.store.get_run(run_id)
    assert completed.status.value == "completed"
    assert completed.result is not None
    assert completed.result.completeness.source_complete is True
    assert "final-report evidence sources" in completed.result.completeness.reason
    assert "1 non-final diagnostic evidence source" in completed.result.completeness.reason
    assert len(completed.result.evidence) == 2


def test_harness_completeness_remains_inconclusive_for_cited_incomplete_evidence(
    tmp_path: Path,
) -> None:
    app = create_app(
        _settings(tmp_path),
        planner=FakePlanner(),
        embedded_provider=FakeEmbeddedProvider(),
    )
    run_id = "run_incomplete_final_scope"
    app.state.store.create_run(
        run_id,
        RunCreate(mode=RunMode.free_query, query="supplier open items"),
    )
    incomplete_ref = "ev_333333333333333333333333"
    result = RunResult(
        run_id=run_id,
        mode=RunMode.free_query,
        plan={
            "kind": "sap_business_agents_harness",
            "steps": [
                {
                    "id": "final_query",
                    "tool": "sap_read",
                    "plan": {
                        "service_name": "API_TEST_SRV",
                        "odata_version": "2.0",
                        "entity_set": "A_Test",
                    },
                }
            ],
        },
        evidence=[
            {
                "evidence_ref": incomplete_ref,
                "source_type": "sap_live",
                "source_complete": False,
                "row_count": 1000,
            }
        ],
        rule_results=[
            {
                "rule_id": "harness_evidence_contract",
                "business_complete": True,
                "missing_evidence": [],
                "evidence_refs": [incomplete_ref],
            }
        ],
        presentation=RunPresentation(
            title=LocalizedText(zh="供应商项目", en="Supplier items"),
            blocks=[
                PresentationBlock(
                    type="notice",
                    text=LocalizedText(zh="范围不完整。", en="Scope is incomplete."),
                    claim_scope="customer_business_fact",
                    evidence_refs=[incomplete_ref],
                    source_complete=False,
                )
            ],
            validation_ref="validation_incomplete_scope",
        ),
        harness=HarnessResult(stop_reason="completed"),
    )

    app.state.coordinator._complete_result(run_id, result)
    completed = app.state.store.get_run(run_id)
    assert completed.status.value == "inconclusive"
    assert completed.result is not None
    assert completed.result.completeness.source_complete is False
    assert "final-report evidence source is bounded" in completed.result.completeness.reason


def test_nested_embedded_top_bounds_are_counted_without_counting_skill_limits() -> None:
    plan = {
        "kind": "sap_business_agents_harness",
        "steps": [
            {
                "id": "query_sap",
                "tool": "sap_read",
                "plan": {
                    "plan_kind": "multi_step",
                    "top": 2,
                    "steps": [{"id": "one", "top": 300}, {"id": "two", "$top": 300}],
                },
            },
            {
                "id": "review",
                "tool": "skill",
                "input": {"top": 999},
            },
        ],
    }
    assert _count_free_query_top_bounds(plan) == 3


def test_harness_rejects_invalid_schema_before_business_read(tmp_path: Path) -> None:
    embedded = SchemaRejectingEmbeddedProvider()
    planner = FakePlanner()
    planner.fixture_plan = {"service_name": "API_PURCHASEORDER_PROCESS_SRV", "odata_version": "2.0",
        "entity_set": "A_PurchaseOrder", "select_fields": ["ObsoleteField"], "http_method": "GET"}
    app = create_app(_settings(tmp_path), planner=planner, embedded_provider=embedded)
    with TestClient(app) as client:
        run = _wait(client, client.post("/api/runs", json={"mode": "free_query", "query": "查询采购订单"}).json()["run_id"])
        assert run["status"] == "failed"
        assert run["error"]["code"] == "free_query_plan_rejected"
        assert embedded.executed_plans == []
        assert embedded.validated_plans[0]["select_fields"] == ["ObsoleteField"]


def test_missing_harness_never_calls_legacy_planner(tmp_path: Path) -> None:
    embedded, planner = FakeEmbeddedProvider(), FakePlanner()
    app = platform_app(_settings(tmp_path), planner=planner, embedded_provider=embedded)
    with TestClient(app) as client:
        run = _wait(client, client.post("/api/runs", json={"mode": "free_query", "query": "采购订单"}).json()["run_id"])
        assert run["status"] == "failed"
        assert run["error"]["code"] == "runtime_harness_unavailable"
        assert planner.calls == 0 and embedded.executed_plans == []


def test_query_flow_does_not_infer_harness_from_provider_or_thread(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from sap_business_agents_platform.runtime_query_history import query_flow
    record = SimpleNamespace(runtime=SimpleNamespace(model_dump=lambda **_: {"provider_id": "codex"}), result=None, thread_id="thr_old")
    assert query_flow(record) == "unknown"
    assert query_flow(record, [{"type": "validation_started", "data": {"phase": "live_schema_grounding"}}]) == "planner_legacy"
    assert query_flow(record, [{"type": "harness_completed", "data": {}}]) == "harness"


def test_query_flow_conflicting_history_is_view_only(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from sap_business_agents_platform.runtime_query_history import query_flow
    record = SimpleNamespace(runtime=SimpleNamespace(model_dump=lambda **_: {"execution_flow": "harness"}), result=None)
    events = [{"type": "validation_started", "data": {"phase": "live_schema_grounding"}}]
    assert query_flow(record, events) == "unknown"
    assert events == [{"type": "validation_started", "data": {"phase": "live_schema_grounding"}}]


def test_free_query_can_pause_for_clarification_and_resume_thread(tmp_path: Path) -> None:
    planner = FakePlanner(clarify_once=True)
    app = create_app(_settings(tmp_path), planner=planner, embedded_provider=FakeEmbeddedProvider())
    with TestClient(app) as client:
        response = client.post("/api/runs", json={"mode": "free_query", "query": "查询采购订单"})
        run_id = response.json()["run_id"]
        waiting = _wait(client, run_id, {"waiting_input"})
        assert waiting["thread_id"] == "thread-001"
        input_response = client.post(
            f"/api/runs/{run_id}/input", json={"input": "4500000001"}
        )
        assert input_response.status_code == 202
        assert input_response.json()["mode"] == "clarification"
        completed = _wait(client, run_id, {"completed", "inconclusive", "failed"})
        assert completed["status"] == "completed"
        assert planner.calls == 2


def test_free_query_creates_immutable_session_iterations_and_requeries_for_new_evidence(
    tmp_path: Path,
) -> None:
    planner = FeedbackPlanner()
    embedded = FakeEmbeddedProvider()
    app = create_app(_settings(tmp_path), planner=planner, embedded_provider=embedded)
    with TestClient(app) as client:
        created = client.post(
            "/api/runs",
            json={"mode": "free_query", "query": "查询采购订单 4500000001"},
        )
        assert created.status_code == 202
        session_id = created.json()["session_id"]
        first_run_id = created.json()["run_id"]
        first = _wait(client, first_run_id)
        assert first["status"] == "completed"
        assert len(embedded.executed_plans) == 1
        assert app.state.coordinator.planner.supports("review_free_query_feedback")

        feedback = client.post(
            f"/api/free-query-sessions/{session_id}/feedback",
            json={
                "baseIteration": 1,
                "feedback": "需要补充完整的发票和清账证据。",
                "feedbackTypeHint": "missing_evidence",
                "locale": "zh",
            },
        )
        assert feedback.status_code == 202, feedback.json()
        assert feedback.json()["status"] == "queued"
        reviewed = _wait_feedback(
            client, session_id, feedback.json()["feedback_request_id"]
        )
        assert reviewed["decision"]["action"] == "requery"
        second = _wait(client, reviewed["run_id"])
        assert second["status"] == "completed"
        assert second["thread_id"] == first["thread_id"]
        assert len(embedded.executed_plans) == 2

        session = client.get(f"/api/free-query-sessions/{session_id}").json()
        assert session["current_iteration"] == 2
        assert session["status"] == "reviewing"
        assert [item["iteration"] for item in session["iterations"]] == [1, 2]
        assert session["iterations"][0]["run_id"] == first_run_id
        assert session["iterations"][0]["result_digest"]
        assert session["iterations"][1]["parent_iteration"] == 1
        assert session["iterations"][1]["execution_action"] == "requery"
        stale = client.post(
            f"/api/free-query-sessions/{session_id}/feedback",
            json={
                "baseIteration": 1,
                "feedback": "基于已过期页面再次提交。",
                "locale": "zh",
            },
        )
        assert stale.status_code == 409
        assert stale.json()["detail"]["code"] == "free_query_iteration_conflict"
        # The first result remains addressable and unchanged after the correction.
        assert client.get(f"/api/runs/{first_run_id}").json()["result"] == first["result"]


def test_free_query_feedback_returns_before_runtime_review_finishes(
    tmp_path: Path,
) -> None:
    class HeldFeedbackPlanner(FeedbackPlanner):
        def __init__(self) -> None:
            super().__init__()
            self.review_started = threading.Event()
            self.review_released = threading.Event()
            self.review_finished = threading.Event()

        async def review_free_query_feedback(self, **payload: Any) -> dict[str, Any]:
            self.review_started.set()
            try:
                await asyncio.to_thread(self.review_released.wait, 30)
                return await super().review_free_query_feedback(**payload)
            finally:
                self.review_finished.set()

    planner = HeldFeedbackPlanner()
    app = create_app(
        _settings(tmp_path),
        planner=planner,
        embedded_provider=FakeEmbeddedProvider(),
    )
    with TestClient(app) as client:
        created = client.post(
            "/api/runs",
            json={"mode": "free_query", "query": "查询采购订单 4500000001"},
        ).json()
        _wait(client, created["run_id"])
        try:
            response = client.post(
                f"/api/free-query-sessions/{created['session_id']}/feedback",
                json={
                    "baseIteration": 1,
                    "feedback": "需要补充发票证据。",
                    "feedbackTypeHint": "missing_evidence",
                    "locale": "zh",
                },
            )
            assert response.status_code == 202
            assert response.json()["status"] == "queued"
            # Assert ordering, not a runner-dependent wall-clock threshold.
            assert planner.review_started.wait(15)
            assert not planner.review_finished.is_set()
            planner.review_released.set()
            request_id = response.json()["feedback_request_id"]
            events = client.get(
                f"/api/free-query-sessions/{created['session_id']}/feedback-requests/{request_id}/events",
                headers={"Accept": "text/event-stream"},
            )
            assert events.status_code == 200
            assert "feedback_received" in events.text
        finally:
            planner.review_released.set()


def test_free_query_presentation_feedback_reuses_validated_evidence_without_sap_get(
    tmp_path: Path,
) -> None:
    planner = FeedbackPlanner()
    embedded = FakeEmbeddedProvider()
    app = create_app(_settings(tmp_path), planner=planner, embedded_provider=embedded)
    with TestClient(app) as client:
        created = client.post(
            "/api/runs",
            json={"mode": "free_query", "query": "查询采购订单 4500000001"},
        ).json()
        first = _wait(client, created["run_id"])
        assert first["result"]["evidence"]
        initial_get_count = len(embedded.executed_plans)

        feedback = client.post(
            f"/api/free-query-sessions/{created['session_id']}/feedback",
            json={
                "baseIteration": 1,
                "feedback": "请改成更容易阅读的业务表格。",
                "feedbackTypeHint": "presentation",
                "locale": "zh",
            },
        )
        assert feedback.status_code == 202
        reviewed = _wait_feedback(
            client,
            created["session_id"],
            feedback.json()["feedback_request_id"],
        )
        assert reviewed["decision"]["action"] == "reinterpret"
        revised = _wait(client, reviewed["run_id"])
        assert revised["status"] == first["status"], revised.get("error")
        assert len(embedded.executed_plans) == initial_get_count
        assert revised["result"]["tool_calls"] == []
        assert revised["result"]["plan"]["kind"] == "free_query_evidence_reinterpretation"
        assert revised["result"]["presentation"]["title"]["zh"] == "按用户反馈调整后的结果"
        assert revised["result"]["completeness"] == first["result"]["completeness"]
        assert all(
            item["source"] == "free_query_session_evidence"
            for item in revised["result"]["evidence"]
        )
        events = app.state.store.events_after(revised["run_id"])
        completed = next(item for item in events if item.type == "run_completed")
        assert completed.data["sap_get_count"] == 0

        session = client.get(
            f"/api/free-query-sessions/{created['session_id']}"
        ).json()
        digest = session["iterations"][-1]["result_digest"]
        accepted = client.post(
            f"/api/free-query-sessions/{created['session_id']}/accept",
            json={"iteration": 2, "expectedResultDigest": digest},
        )
        assert accepted.status_code == 200
        drafted = client.post(
            f"/api/free-query-sessions/{created['session_id']}/agent-draft"
        )
        assert drafted.status_code == 201, drafted.json()
        origin = drafted.json()["origin"]["free_query_session"]
        assert origin["execution_source_run_id"] == created["run_id"]
        assert origin["accepted_iteration_plan_digest"]
        manifest = json.loads(
            (Path(drafted.json()["path"]) / "agent.json").read_text(encoding="utf-8")
        )
        encoded_steps = json.dumps(manifest["execution"]["steps"])
        assert "free_query_evidence_reinterpretation" not in encoded_steps
        assert "{{input.purchase_order}}" in encoded_steps


def test_free_query_feedback_clarification_does_not_start_sap_or_new_run(
    tmp_path: Path,
) -> None:
    planner = FeedbackPlanner()
    embedded = FakeEmbeddedProvider()
    app = create_app(_settings(tmp_path), planner=planner, embedded_provider=embedded)
    with TestClient(app) as client:
        created = client.post(
            "/api/runs",
            json={"mode": "free_query", "query": "查询采购订单 4500000001"},
        ).json()
        _wait(client, created["run_id"])
        initial_get_count = len(embedded.executed_plans)
        initial_run_count = len(client.get("/api/runs").json())

        feedback = client.post(
            f"/api/free-query-sessions/{created['session_id']}/feedback",
            json={
                "baseIteration": 1,
                "feedback": "这个结果需要澄清后再修正。",
                "locale": "zh",
            },
        )
        assert feedback.status_code == 202
        reviewed = _wait_feedback(
            client,
            created["session_id"],
            feedback.json()["feedback_request_id"],
        )
        assert reviewed["status"] == "waiting_input"
        assert "查询范围还是展示方式" in reviewed["decision"]["clarification_question"]
        assert len(embedded.executed_plans) == initial_get_count
        assert len(client.get("/api/runs").json()) == initial_run_count

        resumed = client.post(
            f"/api/free-query-sessions/{created['session_id']}/feedback-input",
            json={"baseIteration": 1, "input": "查询范围，需要发票证据。"},
        )
        assert resumed.status_code == 202
        resumed_review = _wait_feedback(
            client,
            created["session_id"],
            resumed.json()["feedback_request_id"],
        )
        assert resumed_review["decision"]["action"] == "requery"
        _wait(client, resumed_review["run_id"])
        assert len(embedded.executed_plans) == initial_get_count + 1


def test_presentation_feedback_canonicalizes_known_source_refs_to_iteration_aliases(
    tmp_path: Path,
) -> None:
    planner = FeedbackPlanner()
    app = create_app(
        _settings(tmp_path), planner=planner, embedded_provider=FakeEmbeddedProvider()
    )
    with TestClient(app) as client:
        created = client.post(
            "/api/runs",
            json={"mode": "free_query", "query": "查询采购订单 4500000001"},
        ).json()
        first = _wait(client, created["run_id"])
        stored_result = app.state.store.get_run(created["run_id"]).result
        assert stored_result is not None
        source_ref = next(iter(_result_evidence_refs(stored_result)))

        async def copy_stale_source_ref(**payload: Any) -> dict[str, Any]:
            presentation = json.loads(json.dumps(payload["previous_presentation"]))
            presentation["blocks"][0]["evidence_refs"] = [source_ref]
            return {
                "summary": {"zh": "调整展示", "en": "Revised presentation"},
                "presentation": presentation,
            }

        planner.revise_free_query_presentation = copy_stale_source_ref  # type: ignore[method-assign]
        feedback = client.post(
            f"/api/free-query-sessions/{created['session_id']}/feedback",
            json={
                "baseIteration": 1,
                "feedback": "只调整展示。",
                "feedbackTypeHint": "presentation",
                "locale": "zh",
            },
        )
        reviewed = _wait_feedback(
            client,
            created["session_id"],
            feedback.json()["feedback_request_id"],
        )
        revised = _wait(client, reviewed["run_id"])
        assert revised["status"] == "completed", revised.get("error")
        encoded = json.dumps(revised["result"]["presentation"])
        assert source_ref not in encoded
        alias_ref = revised["result"]["evidence"][0]["evidence_ref"]
        assert alias_ref in encoded


def test_accepted_free_query_session_generates_traceable_needs_review_agent_draft(
    tmp_path: Path,
) -> None:
    planner = FeedbackPlanner()
    app = create_app(
        _settings(tmp_path), planner=planner, embedded_provider=FakeEmbeddedProvider()
    )
    with TestClient(app) as client:
        created = client.post(
            "/api/runs",
            json={"mode": "free_query", "query": "查询采购订单 4500000001"},
        ).json()
        _wait(client, created["run_id"])
        session = client.get(
            f"/api/free-query-sessions/{created['session_id']}"
        ).json()
        digest = session["iterations"][-1]["result_digest"]
        accepted = client.post(
            f"/api/free-query-sessions/{created['session_id']}/accept",
            json={"iteration": 1, "expectedResultDigest": digest},
        )
        assert accepted.status_code == 200
        assert accepted.json()["status"] == "satisfied"

        drafted = client.post(
            f"/api/free-query-sessions/{created['session_id']}/agent-draft"
        )
        assert drafted.status_code == 201
        assert drafted.json()["status"] == "needs_review", drafted.json()["validation"]
        origin = drafted.json()["origin"]["free_query_session"]
        assert origin["source_session_id"] == created["session_id"]
        assert origin["accepted_iteration"] == 1
        assert origin["result_digest"] == digest
        assert origin["requires_parameterization_review"] is True
        manifest = json.loads(
            (Path(drafted.json()["path"]) / "agent.json").read_text(encoding="utf-8")
        )
        assert list(manifest["execution"]["inputSchema"]["properties"]) == [
            "purchase_order"
        ]
        assert manifest["execution"]["inputSchema"]["properties"]["purchase_order"]["title"] == {
            "zh": "采购订单",
            "en": "Purchase Order",
        }
        encoded_steps = json.dumps(manifest["execution"]["steps"])
        assert "4500000001" not in encoded_steps
        assert "{{input.purchase_order}}" in encoded_steps
        fixture = json.loads(
            (Path(drafted.json()["path"]) / "fixtures" / "validated-run.json").read_text(
                encoding="utf-8"
            )
        )
        assert fixture["sample_inputs"]["purchase_order"] == "<redacted>"
        locked = client.get(
            f"/api/free-query-sessions/{created['session_id']}"
        ).json()
        assert locked["status"] == "draft_created"
        assert locked["draft_id"] == drafted.json()["draft_id"]
        managed_id = drafted.json()["managed_draft_id"]
        assert managed_id and locked["managed_draft_id"] == managed_id
        repeated = client.post(f"/api/free-query-sessions/{created['session_id']}/agent-draft").json()
        assert repeated["draft_id"] == drafted.json()["draft_id"]
        assert repeated["managed_draft_id"] == managed_id
        managed = client.get(f"/api/authoring/agents/{managed_id}").json()
        assert managed["status"] == "needs_review"
        assert managed["validation"]["verdict"] == "NOT_TESTED"
        assert managed["metadata"]["origin"]["free_query_session"] == origin


def test_non_deterministic_agent_can_start_a_guided_read_only_query(tmp_path: Path) -> None:
    planner = FakePlanner()
    app = create_app(_settings(tmp_path), planner=planner, embedded_provider=FakeEmbeddedProvider())
    with TestClient(app) as client:
        response = client.post(
            "/api/runs",
            json={
                "mode": "free_query",
                "agentId": "ap-payment",
                "query": "查询供应商发票是否已经付款",
            },
        )
        assert response.status_code == 202
        run = _wait(client, response.json()["run_id"])
        assert run["status"] == "completed"
        assert run["agent_id"] == "ap-payment"
        assert run["result"]["agent_id"] == "ap-payment"
        assert run["query"] == "查询供应商发票是否已经付款"
        assert len(planner.queries) == 1
        assert "advisory business context" in planner.queries[0]
        assert '"agent_id": "ap-payment"' in planner.queries[0]
        assert "Original user question:\n查询供应商发票是否已经付款" in planner.queries[0]


def test_free_query_rejects_codex_write_plan_before_sap(tmp_path: Path) -> None:
    embedded = FakeEmbeddedProvider()
    app = create_app(_settings(tmp_path), planner=FakePlanner(method="POST"), embedded_provider=embedded)
    with TestClient(app) as client:
        response = client.post("/api/runs", json={"mode": "free_query", "query": "创建采购订单"})
        run = _wait(client, response.json()["run_id"])
        assert run["status"] == "failed"
        assert run["error"]["code"] == "runtime_plan_contract_invalid"
        assert embedded.executed_plans == []


def test_free_query_without_business_receipt_creates_review_only_draft(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path), planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider())
    with TestClient(app) as client:
        response = client.post(
            "/api/runs", json={"mode": "free_query", "query": "查询采购订单 4500000001"}
        )
        run = _wait(client, response.json()["run_id"])
        draft_response = client.post(
            f"/api/runs/{run['run_id']}/create-agent-draft", json={"correction": ""}
        )
        assert draft_response.status_code == 201
        draft = draft_response.json()
        assert draft["status"] == "needs_review"
        assert draft["validation"]["review_required"] and not draft["validation"]["valid"]
        manifest = json.loads((Path(draft["path"]) / "agent.json").read_text(encoding="utf-8"))
        conversion = manifest["authoring"]["conversion"]
        assert conversion["status"] == "needs_review"
        assert "conversion_unverified_source" in {gap["code"] for gap in conversion["gaps"]}
        assert manifest["validation"] == {"verdict": "NOT_TESTED", "executable": False}
        assert all(step["operation"] != "replay_verified_query_v1" for step in manifest["execution"]["steps"])
        assert manifest["schemaVersion"] == 2
        assert manifest["module"] == "MM"
        assert manifest["sapModules"] == ["Common"]
        assert manifest["execution"]["steps"][0]["readOnly"] is True
        assert (Path(draft["path"]) / "content.zh.md").is_file()
        assert (Path(draft["path"]) / "content.en.md").is_file()
        assert (Path(draft["path"]) / "src" / "rules.py").is_file()
        assert (Path(draft["path"]) / "docs" / "data-contract.json").is_file()


def test_draft_creation_import_failure_retries_existing_source_and_guards_legacy_writes(tmp_path: Path, monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from sap_business_agents_platform.agent_lifecycle import AgentLifecycleError
    provider = FakeEmbeddedProvider()
    app = create_app(_settings(tmp_path), planner=FakePlanner(), embedded_provider=provider)
    with TestClient(app) as client:
        run_id = client.post("/api/runs", json={"mode": "free_query", "query": "查询采购订单 4500000001"}).json()["run_id"]
        _wait(client, run_id)
        calls_before = len(provider.executed_plans)
        service = app.state.agent_lifecycle
        original_import = service.import_source_draft
        monkeypatch.setattr(service, "import_source_draft", lambda _: (_ for _ in ()).throw(AgentLifecycleError("temporary", code="test_failure")))
        route = f"/api/runs/{run_id}/create-agent-draft"
        with ThreadPoolExecutor(max_workers=3) as pool:
            responses = list(pool.map(lambda _: client.post(route, json={"correction": ""}).json(), range(3)))
        assert len({item["draft_id"] for item in responses}) == 1
        source_id = responses[0]["draft_id"]
        assert all(item["management_import_status"] == "failed" for item in responses)
        monkeypatch.setattr(service, "import_source_draft", original_import)
        assert client.post(f"/api/authoring/drafts/{source_id}/import-to-management", json={"path": "../outside"}).status_code == 422
        assert client.post("/api/authoring/drafts/draft_unknown/import-to-management").status_code == 404
        imported = client.post(f"/api/authoring/drafts/{source_id}/import-to-management").json()
        managed_id = imported["managed_draft_id"]
        assert client.post(route, json={"correction": ""}).json()["managed_draft_id"] == managed_id
        assert client.post("/api/authoring/agents", json={"source": "free_query", "runId": run_id}).json()["draft_id"] == managed_id
        listed = client.get("/api/authoring/agents?state=unpublished").json()
        assert sum(item["draft_id"] == managed_id for item in listed) == 1
        managed = client.get(f"/api/authoring/agents/{managed_id}").json()
        result = client.get(f"/api/runs/{run_id}").json()["result"]
        assert managed["metadata"]["source_result_available"] is True
        assert managed["metadata"]["source_summary"] == result["summary"]
        assert managed["metadata"]["source_evidence_refs"] == sorted({item["evidence_ref"] for item in result["evidence"] if item.get("evidence_ref")})
        for action, body in [("input", {"input": "change"}), ("apply", {}), ("validate", {})]:
            rejected = client.post(f"/api/authoring/drafts/{source_id}/{action}", json=body)
            assert rejected.status_code == 409
            assert rejected.json()["detail"]["managed_draft_id"] == managed_id
        assert client.get(f"/api/authoring/drafts/{source_id}").status_code == 200
        assert len(provider.executed_plans) == calls_before


def test_gap_origin_is_preserved_and_linked_when_free_query_becomes_agent_draft(
    tmp_path: Path,
) -> None:
    app = create_app(
        _settings(tmp_path), planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider()
    )
    with TestClient(app) as client:
        workflow = app.state.workflow_drafts.create(
            {"zh": "付款复核", "en": "Payment review"},
            {"zh": "只读工作流", "en": "Read-only workflow"},
            None,
        )
        gap = {
            "gap_id": "gap_bank_settlement",
            "stage_id": "bank_settlement",
            "title": {"zh": "银行扣款核验 Agent", "en": "Bank settlement Agent"},
            "description": {"zh": "核验银行结算证据", "en": "Verify bank settlement evidence"},
            "required_inputs": [
                {
                    "name": "payment_document",
                    "type": "string",
                    "required": True,
                    "description": {"zh": "付款凭证", "en": "Payment document"},
                }
            ],
            "required_outputs": [
                {
                    "name": "settlement_status",
                    "type": "string",
                    "required": True,
                    "description": {"zh": "结算状态", "en": "Settlement status"},
                }
            ],
            "guardrails": {"zh": ["严格只读"], "en": ["Strictly read-only"]},
            "acceptance": {"zh": "真机验收", "en": "Live acceptance"},
            "status": "missing",
            "agent_draft_id": None,
        }
        workflow.status = "needs_agents"
        workflow.composition = {"requirement": "核验付款", "gaps": [gap]}
        app.state.store.save_workflow_draft(workflow)

        response = client.post(
            "/api/runs", json={"mode": "free_query", "query": "查询采购订单 4500000001"}
        )
        run = _wait(client, response.json()["run_id"])
        incomplete_origin = client.post(
            f"/api/runs/{run['run_id']}/create-agent-draft",
            json={"correction": "", "workflowDraftId": workflow.draft_id},
        )
        assert incomplete_origin.status_code == 409
        assert incomplete_origin.json()["detail"]["code"] == "workflow_gap_origin_invalid"
        created = client.post(
            f"/api/runs/{run['run_id']}/create-agent-draft",
            json={
                "correction": "",
                "workflowDraftId": workflow.draft_id,
                "gapId": gap["gap_id"],
            },
        )

        assert created.status_code == 201, created.text
        agent_draft = created.json()
        assert agent_draft["status"] == "needs_review"
        assert agent_draft["origin"]["workflow_draft_id"] == workflow.draft_id
        assert agent_draft["origin"]["gap_id"] == gap["gap_id"]
        gap_manifest = json.loads(
            (Path(agent_draft["path"]) / "agent.json").read_text(encoding="utf-8")
        )
        assert gap_manifest["module"] == "MM"
        assert (Path(agent_draft["path"]) / "docs" / "gap-contract.json").is_file()
        linked = client.get(f"/api/authoring/workflows/{workflow.draft_id}").json()
        assert linked["composition"]["gaps"][0]["status"] == "agent_draft_created"
        assert linked["composition"]["gaps"][0]["agent_draft_id"] == agent_draft["draft_id"]


def test_standard_skill_contract_and_free_query_harness(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    skillhub = tmp_path / "skillhub"
    (repository / "agents").mkdir(parents=True)
    (repository / "config").mkdir()
    skillhub.mkdir()
    entrypoint = skillhub / "run.py"
    entrypoint.write_text(
        """import argparse, json\nfrom pathlib import Path\np = argparse.ArgumentParser()\np.add_argument('--input', required=True)\np.add_argument('--output', required=True)\na = p.parse_args()\ndata = json.loads(Path(a.input).read_text(encoding='utf-8'))\nPath(a.output).write_text(json.dumps({'ok': True, 'source_complete': True, 'received': bool(data['sap'])}), encoding='utf-8')\n""",
        encoding="utf-8",
    )
    allowlist = {
        "schema_version": "1.0",
        "skills": [
            {
                "skill_id": "fixture-read-only",
                "description": {"zh": "测试", "en": "Fixture"},
                "entrypoint": "run.py",
                "input_schema": {
                    "type": "object",
                    "properties": {"sap": {"type": "object"}},
                    "required": ["sap"],
                    "additionalProperties": False,
                },
                "output_schema": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "source_complete": {"type": "boolean"},
                        "received": {"type": "boolean"},
                    },
                    "required": ["ok", "source_complete", "received"],
                    "additionalProperties": False,
                },
                    "read_only": True,
                    "validated": True,
                    "timeout": 5,
                    "output_policy": "public",
            }
        ],
    }
    (repository / "config" / "skills.json").write_text(
        json.dumps(allowlist), encoding="utf-8"
    )
    settings = Settings(
        repository_root=repository,
        data_root=tmp_path / "data",
        draft_root=tmp_path / "drafts",
        skillhub_root=skillhub,
        max_run_seconds=10,
    )
    registry = SkillRegistry(skillhub, repository / "config" / "skills.json")
    assert registry.list()[0]["available"] is True
    app = create_app(settings, planner=HarnessPlanner(), embedded_provider=FakeEmbeddedProvider())
    with TestClient(app) as client:
        response = client.post(
            "/api/runs", json={"mode": "free_query", "query": "查询并复核采购订单"}
        )
        run = _wait(client, response.json()["run_id"])
        assert run["status"] == "completed"
        assert [item["source_type"] for item in run["result"]["evidence"]] == [
            "sap_live",
            "sap_skill",
        ]
        skill_call = next(call for call in run["result"]["tool_calls"] if call["tool"] == "sap_skill_execute")
        assert skill_call["input"]["skill_id"] == "fixture-read-only"


def test_progress_tracks_delayed_sap_activity_instead_of_existing_rule_results(
    tmp_path: Path,
) -> None:
    class DelayedSap(FakeEmbeddedProvider):
        async def execute_plan(
            self,
            plan: dict[str, Any],
            query: str = "",
            conversation_id: str | None = None,
        ) -> dict[str, Any]:
            await asyncio.sleep(0.2)
            return await super().execute_plan(plan, query, conversation_id)

    app = create_app(
        _settings(tmp_path),
        planner=FakePlanner(),
        embedded_provider=DelayedSap(),
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/runs",
            json={
                "mode": "agent",
                "agentId": "mrp-exception-analysis",
                "input": {
                    "material": " tg10 ",
                    "plant": "1710",
                    "mrp_area": "1710",
                    "shortage_profile": "SAP000000001",
                    "shortage_counter": "001",
                },
            },
        )
        run_id = response.json()["run_id"]
        deadline = time.monotonic() + 3
        observed = None
        while time.monotonic() < deadline:
            candidate = client.get(f"/api/runs/{run_id}").json()
            if candidate["progress"]["phase"] == "reading_sap":
                observed = candidate
                break
            time.sleep(0.01)
        assert observed is not None
        assert observed["progress"]["current_tool"] == "sap_read"
        assert observed["progress"]["state"] == "active"

        completed = _wait(client, run_id)
        assert completed["progress"]["phase"] == "preparing_result"
        assert completed["progress"]["state"] in {"completed", "inconclusive"}
        progress_events = [
            event for event in app.state.store.events_after(run_id)
            if event.type == "progress_changed"
        ]
        assert progress_events
        assert progress_events[-1].sequence == completed["progress"]["event_sequence"]


def _workflow_management_repository(tmp_path: Path) -> Path:
    source = Path(__file__).resolve().parents[1]
    repository = tmp_path / "managed-repository"
    repository.mkdir()
    for name in ("agents", "config", "workflows"):
        shutil.copytree(
            source / name,
            repository / name,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    # Management tests need a deterministic legacy baseline. Local, uncommitted
    # lifecycle metadata from the developer worktree must not change whether the
    # copied workflow starts active or inactive.
    for publication in (repository / "workflows").rglob("publication.json"):
        publication.unlink()
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=repository, check=True, capture_output=True
    )
    subprocess.run(["git", "config", "user.name", "Workflow Test"], cwd=repository, check=True)
    subprocess.run(
        ["git", "config", "user.email", "workflow@example.invalid"],
        cwd=repository,
        check=True,
    )
    subprocess.run(
        ["git", "config", "core.longpaths", "true"],
        cwd=repository,
        check=True,
    )
    subprocess.run(["git", "add", "."], cwd=repository, check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"], cwd=repository, check=True, capture_output=True
    )
    return repository


def _commit_management_change(repository: Path, message: str) -> None:
    subprocess.run(["git", "add", "-A"], cwd=repository, check=True)
    subprocess.run(
        ["git", "commit", "-m", message], cwd=repository, check=True, capture_output=True
    )


def test_workflow_management_creates_semver_draft_without_changing_current(
    tmp_path: Path,
) -> None:
    repository = _workflow_management_repository(tmp_path)
    settings = replace(_settings(tmp_path), repository_root=repository)
    app = create_app(
        settings, planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider()
    )
    with TestClient(app) as client:
        item = {
            row["id"]: row for row in client.get("/api/workflows/catalog?state=all").json()
        }["workflow-ec0e3072"]
        response = client.post(
            "/api/workflows/workflow-ec0e3072/versions/draft",
            json={
                "bump": "patch",
                "expectedVersion": item["lifecycle"]["current_version"],
                "expectedWorkflowHash": item["lifecycle"]["workflow_hash"],
            },
        )
        assert response.status_code == 201, response.text
        payload = response.json()
        assert payload["target_version"] == "1.0.1"
        assert payload["draft"]["workflow"]["id"] == "workflow-ec0e3072"
        assert payload["draft"]["workflow"]["version"] == "1.0.1"
        assert "validation" not in payload["draft"]["workflow"]
        assert payload["draft"]["composition"]["version_origin"] == {
            "workflow_id": "workflow-ec0e3072",
            "source_version": "1.0.0",
            "source_hash": item["lifecycle"]["workflow_hash"],
            "target_version": "1.0.1",
        }
        duplicate = client.post(
            "/api/workflows/workflow-ec0e3072/versions/draft",
            json={
                "bump": "patch",
                "expectedVersion": item["lifecycle"]["current_version"],
                "expectedWorkflowHash": item["lifecycle"]["workflow_hash"],
            },
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["detail"]["code"] == "workflow_version_draft_exists"
        managed = {
            row["id"]: row for row in client.get("/api/workflows/catalog?state=all").json()
        }["workflow-ec0e3072"]
        assert managed["management"]["can_create_version"] is False
        current = json.loads(
            (repository / "workflows/Common/workflow-ec0e3072/workflow.json").read_text(
                encoding="utf-8"
            )
        )
        assert current["version"] == "1.0.0"
        assert client.get("/api/workflows/workflow-ec0e3072/versions").json()[0][
            "current"
        ] is True
        assert subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repository,
            check=True,
            capture_output=True,
            text=True,
        ).stdout == ""


def test_publishing_new_version_archives_previous_current_workflow(tmp_path: Path) -> None:
    repository = _workflow_management_repository(tmp_path)
    settings = replace(_settings(tmp_path), repository_root=repository)
    app = create_app(
        settings, planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider()
    )
    workflow_id = "workflow-ec0e3072"
    with TestClient(app) as client:
        item = {
            row["id"]: row for row in client.get("/api/workflows/catalog?state=all").json()
        }[workflow_id]
        created = client.post(
            f"/api/workflows/{workflow_id}/versions/draft",
            json={
                "bump": "patch",
                "expectedVersion": item["lifecycle"]["current_version"],
                "expectedWorkflowHash": item["lifecycle"]["workflow_hash"],
            },
        ).json()
        draft_id = created["draft"]["draft_id"]
        draft = app.state.store.get_workflow_draft(draft_id)
        digest = workflow_digest(draft.workflow)
        conversation = app.state.workflow_drafts.conversation(draft_id)
        draft = app.state.workflow_drafts.accept_design(
            draft_id,
            base_turn=conversation["current_turn"],
            revision=draft.revision,
            workflow_hash=digest,
        )
        report = {
            "schema_version": 1,
            "run_id": "run_version_validation",
            "workflow_revision": draft.revision,
            "workflow_hash": digest,
            "phase": "completed",
            "verdict": "pass",
            "evidence_gaps": [],
            "report_digest": "sha256:" + "a" * 64,
            "completed_at": utc_now(),
        }
        draft.status = "validated"
        draft.validation_run_id = report["run_id"]
        draft.validation = {
            "workflow_hash": digest,
            "completed_at": report["completed_at"],
            "validation_report": report,
        }
        app.state.store.save_workflow_draft(draft)
        app.state.workflow_drafts.accept_validation(
            draft_id,
            validation_run_id=report["run_id"],
            validation_report_digest=report["report_digest"],
            accepted_gap_codes=[],
        )

        published = client.post(
            f"/api/authoring/workflows/{draft_id}/publish", json={}
        )
        assert published.status_code == 200, published.text
        current = json.loads(
            (repository / f"workflows/Common/{workflow_id}/workflow.json").read_text(
                encoding="utf-8"
            )
        )
        archived = json.loads(
            (
                repository
                / f"workflows/Common/{workflow_id}/versions/1.0.0/workflow.json"
            ).read_text(encoding="utf-8")
        )
        assert current["version"] == "1.0.1"
        assert archived["version"] == "1.0.0"
        publication = json.loads(
            (repository / f"workflows/Common/{workflow_id}/publication.json").read_text(
                encoding="utf-8"
            )
        )
        assert publication["state"] == "active"
        assert publication["currentVersion"] == "1.0.1"
        versions = client.get(f"/api/workflows/{workflow_id}/versions").json()
        assert [row["version"] for row in versions] == ["1.0.1", "1.0.0"]


def test_workflow_deactivation_blocks_new_runs_and_can_be_reactivated(
    tmp_path: Path,
) -> None:
    repository = _workflow_management_repository(tmp_path)
    settings = replace(_settings(tmp_path), repository_root=repository)
    app = create_app(
        settings, planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider()
    )
    with TestClient(app) as client:
        item = {
            row["id"]: row for row in client.get("/api/workflows/catalog?state=all").json()
        }["workflow-ec0e3072"]
        request = {
            "expectedVersion": item["lifecycle"]["current_version"],
            "expectedWorkflowHash": item["lifecycle"]["workflow_hash"],
            "reason": "maintenance",
        }
        response = client.post(
            "/api/workflows/workflow-ec0e3072/deactivate", json=request
        )
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "inactive"
        inactive = client.get("/api/workflows/catalog?state=inactive").json()
        assert "workflow-ec0e3072" in {row["id"] for row in inactive}
        rejected = client.post(
            "/api/runs",
            json={
                "mode": "workflow",
                "workflowId": "workflow-ec0e3072",
                "input": {"purchase_orders": ["4500000001"], "as_of": "2026-08-30"},
            },
        )
        assert rejected.status_code == 409
        assert rejected.json()["detail"]["code"] == "workflow_inactive"
        assert client.get("/api/runs").json() == []

        _commit_management_change(repository, "Deactivate workflow")
        refreshed = {
            row["id"]: row for row in client.get("/api/workflows/catalog?state=all").json()
        }["workflow-ec0e3072"]
        activated = client.post(
            "/api/workflows/workflow-ec0e3072/activate",
            json={
                "expectedVersion": refreshed["lifecycle"]["current_version"],
                "expectedWorkflowHash": refreshed["lifecycle"]["workflow_hash"],
            },
        )
        assert activated.status_code == 200, activated.text
        assert activated.json()["state"] == "active"


def test_strict_permanent_delete_requires_inactive_unrun_workflow(
    tmp_path: Path,
) -> None:
    repository = _workflow_management_repository(tmp_path)
    settings = replace(_settings(tmp_path), repository_root=repository)
    app = create_app(
        settings, planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider()
    )
    workflow_id = "p2p-batch-payment-review"
    with TestClient(app) as client:
        item = {
            row["id"]: row for row in client.get("/api/workflows/catalog?state=all").json()
        }[workflow_id]
        request = {
            "expectedVersion": item["lifecycle"]["current_version"],
            "expectedWorkflowHash": item["lifecycle"]["workflow_hash"],
        }
        blocked = client.request(
            "DELETE",
            f"/api/workflows/{workflow_id}",
            json={**request, "confirmWorkflowId": workflow_id},
        )
        assert blocked.status_code == 409
        assert "workflow_must_be_inactive" in blocked.json()["detail"]["detail"]["blockers"]

        deactivated = client.post(f"/api/workflows/{workflow_id}/deactivate", json=request)
        assert deactivated.status_code == 200, deactivated.text
        _commit_management_change(repository, "Deactivate deletable workflow")
        current = {
            row["id"]: row for row in client.get("/api/workflows/catalog?state=all").json()
        }[workflow_id]
        mismatch = client.request(
            "DELETE",
            f"/api/workflows/{workflow_id}",
            json={
                "expectedVersion": current["lifecycle"]["current_version"],
                "expectedWorkflowHash": current["lifecycle"]["workflow_hash"],
                "confirmWorkflowId": "wrong-id",
            },
        )
        assert mismatch.status_code == 409
        deleted = client.request(
            "DELETE",
            f"/api/workflows/{workflow_id}",
            json={
                "expectedVersion": current["lifecycle"]["current_version"],
                "expectedWorkflowHash": current["lifecycle"]["workflow_hash"],
                "confirmWorkflowId": workflow_id,
            },
        )
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["deleted"] is True
        assert not (repository / "workflows/Common" / workflow_id).exists()
        assert client.get(f"/api/workflows/{workflow_id}").status_code == 404


def test_validation_snapshot_is_not_counted_as_business_workflow_run(tmp_path: Path) -> None:
    app = create_app(
        _settings(tmp_path), planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider()
    )
    store = app.state.store
    validation_request = RunCreate(
        mode=RunMode.workflow,
        workflowId="workflow-ec0e3072",
        input={},
    )
    store.create_run("run_validation_only", validation_request)
    store.save_workflow_snapshot(
        "run_validation_only", {"id": "workflow-ec0e3072"}, draft_id="draft_1", revision=1
    )
    assert store.workflow_business_run_count("workflow-ec0e3072") == 0
    store.create_run("run_business", validation_request)
    store.save_workflow_snapshot("run_business", {"id": "workflow-ec0e3072"})
    assert store.workflow_business_run_count("workflow-ec0e3072") == 1


def test_historical_workflow_presentation_endpoints_are_read_only(tmp_path: Path) -> None:
    embedded = FakeEmbeddedProvider()
    app = create_app(
        _settings(tmp_path), planner=FakePlanner(), embedded_provider=embedded
    )
    run_id = "run_historical_workflow_presentation"
    app.state.store.create_run(
        run_id,
        RunCreate(
            mode=RunMode.workflow,
            workflowId="workflow-ec0e3072",
            input={"purchase_orders": ["4500000031"]},
        ),
    )
    result = RunResult(
        run_id=run_id,
        mode=RunMode.workflow,
        workflow_id="workflow-ec0e3072",
        node_results=[
            {
                "node_id": "trace_procure_to_pay_status",
                "status": "completed",
                "output": {
                    "source_complete": True,
                    "evidence_complete": True,
                    "po_results": [
                        {
                            "purchase_order": "4500000031",
                            "company_code": "1710",
                            "supplier": "17300002",
                            "business_status": "complete",
                            "source_complete": True,
                            "evidence_complete": True,
                            "payment_document_status": "confirmed",
                            "bank_settlement_status": "not_assessed",
                            "business_report": {
                                "headline": {"zh": "SAP付款流程已确认", "en": "SAP payment flow confirmed"},
                                "records": [
                                    {
                                        "purchase_order": "4500000031",
                                        "order_quantity": "4",
                                        "net_received_quantity": "4",
                                        "net_invoiced_quantity": "4",
                                        "unit": "PC",
                                    }
                                ],
                                "record_columns": [
                                    {"key": "purchase_order", "label": {"zh": "采购订单", "en": "Purchase order"}}
                                ],
                                "evidence_tables": [
                                    {
                                        "id": "documents",
                                        "title": {"zh": "凭证明细", "en": "Document details"},
                                        "columns": [
                                            {"key": "document", "label": {"zh": "凭证", "en": "Document"}}
                                        ],
                                        "rows": [{"document": "5000000025"}],
                                    }
                                ],
                            },
                        }
                    ],
                    "business_report": {},
                },
            },
            {
                "node_id": "review_payment_readiness",
                "status": "completed",
                "output": {
                    "source_complete": True,
                    "evidence_complete": True,
                    "scope_results": [
                        {
                            "scope_id": "1710:17300002",
                            "company_code": "1710",
                            "supplier": "17300002",
                            "purchase_orders": ["4500000031"],
                            "business_status": "complete",
                            "source_complete": True,
                            "evidence_complete": True,
                            "payment_run_evidence_complete": False,
                            "bank_master_evidence_complete": False,
                            "bank_settlement_evidence_complete": False,
                            "bank_settlement_status": "not_assessed",
                        }
                    ],
                    "business_report": {},
                },
            },
        ],
    )
    app.state.store.update_run(
        run_id,
        status=RunStatus.inconclusive,
        result_json=result.model_dump(mode="json"),
        completed_at=utc_now(),
    )

    with TestClient(app) as client:
        before = len(embedded.executed_plans)
        run_response = client.get(f"/api/runs/{run_id}")
        assert run_response.status_code == 200
        presentation = run_response.json()["result"]["workflow_presentation"]
        assert presentation["order_results"][0]["purchase_order"] == "4500000031"
        assert presentation["source_complete"] is True
        assert presentation["evidence_complete"] is False
        assert client.get(f"/api/runs/{run_id}/workflow-presentation").status_code == 200
        report = client.get(f"/api/runs/{run_id}/workflow-report.md")
        assert report.status_code == 200
        assert "5000000025" in report.text
        assert "4500000031" in client.get(
            f"/api/runs/{run_id}/workflow-orders.csv"
        ).text
        assert "1710:17300002" in client.get(
            f"/api/runs/{run_id}/workflow-ap-scopes.csv"
        ).text
        table_id = presentation["order_results"][0]["evidence_tables"][0]["table_id"]
        rows = client.get(
            f"/api/runs/{run_id}/workflow-presentation/tables/{table_id}/rows"
        )
        assert rows.status_code == 200
        assert rows.json()["rows"] == [{"document": "5000000025"}]
        assert len(embedded.executed_plans) == before

    persisted = app.state.store.get_run(run_id)
    assert persisted.result is not None
    assert persisted.result.workflow_presentation is None
