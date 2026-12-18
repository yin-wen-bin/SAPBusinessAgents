"""Offline context and diagnostic regressions. No model, SAP or production state."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sap_business_agents_platform.draft_prompt_material import (
    REF, annotate_failure, check_request, compact_draft, compact_trial, context_failure,
    reject_projection_artifacts,
)
from sap_business_agents_platform.runtime_contract import RuntimeContractError


def test_lossless_file_aliases_and_original_paths():
    rule = "金额保持分币种\n" * 500
    separate = rule + " "
    package = {"rules": rule, "files": {"src/rules.py": rule, "x~/": separate, "copy": separate},
               "binary_files": {"private": "binary"}}
    view = compact_draft(package)
    assert view["files"] == {"src/rules.py": {REF: "/rules"}, "x~/": separate, "copy": {REF: "/files/x~0~1"}}
    assert "binary_files" not in view and package["files"]["src/rules.py"] == rule
    for placeholder in ({REF: "/rules"}, json.dumps({REF: "/rules"})):
        with pytest.raises(RuntimeContractError):
            reject_projection_artifacts({"files": {"x": placeholder}}, package)
    old = {"rules": json.dumps({REF: "/test"})}
    reject_projection_artifacts(dict(old, readme="Changed title"), old)
    reject_projection_artifacts({"manifest": {"properties": {REF: {"type": "number"}}}}, {})
    with pytest.raises(RuntimeContractError):
        reject_projection_artifacts({"rules": "def evaluate(i): return " + repr({REF: "/rules"})}, package)
    refs = {}
    assert compact_draft({"rules": rule, "readme": rule}, references=refs)["readme"] == {REF: "/rules"}
    assert refs == {"/readme": "/rules"}


def test_rows_are_not_deduplicated_or_coerced():
    row = {"description": "已清" * 50, "amount": 0}
    output = {"rows": [row, dict(row)]}
    public = {"output": output, "business_report": output, "presentation": {"rows": [dict(row, amount=False), row]}}
    view = compact_trial(public)
    assert view["business_report"] == {REF: "/output"}
    assert view["presentation"] == public["presentation"] and len(view["output"]["rows"]) == 2
    literal = {REF: "/business_report"}
    refs = {}
    view = compact_trial({"output": literal, "business_report": output, "presentation": output}, references=refs)
    assert view["output"] == literal and refs == {"/presentation": "/business_report"}


def test_capacity_requires_same_request_count_and_trusted_window():
    large = "x" * 310_001
    check_request(large, window_tokens=1)
    check_request(large, source="catalog_max", exact_input_tokens=40, window_tokens=20)
    check_request("x", source="provider", exact_input_tokens=10, reserved_output_tokens=10, window_tokens=20)
    with pytest.raises(RuntimeContractError) as failure:
        check_request("x", source="bound_runtime", exact_input_tokens=11, reserved_output_tokens=10, window_tokens=20,
                      section_chars={"draft": 1, "private": "never"})
    code, diag = context_failure(failure.value)
    assert code == "draft_prompt_capacity_preflight" and diag == {
        "stage": "preflight", "section_chars": {"draft": 1}, "exact_input_tokens": 11,
        "window_tokens": 20, "reserved_output_tokens": 10}
    with pytest.raises(RuntimeContractError) as overflow:
        check_request("x", source="provider", exact_input_tokens=21, window_tokens=20)
    assert "reserved_output_tokens" not in context_failure(overflow.value)[1]


def test_transport_not_token_limit_or_permission_failure():
    for native, stage in [("workbuddy_message_limit", "transport"), ("agent_harness_source_too_large", "workspace")]:
        exc = RuntimeContractError(native)
        annotate_failure(exc, {"trial": 800_000, "sensitive": "secret"})
        assert context_failure(exc)[1] == {"stage": stage, "section_chars": {"trial": 800_000}}
    assert context_failure(RuntimeError("contextWindowExceeded: some user text")) is None
    assert context_failure(RuntimeContractError("agent_harness_source_link_rejected")) is None
    err = RuntimeContractError("workbuddy_message_limit")
    err.detail["cleanup_failure_code"] = "runtime_cleanup_incomplete"
    assert context_failure(err) is None


def test_workbuddy_structured_error_survives_worker_boundary():
    from sap_business_agents_platform.workbuddy_worker import native_failure_code
    from sap_business_agents_platform.workbuddy_diagnostics import NATIVE_FAILURE_CODES
    code = native_failure_code({"error": {"code": "context_length_exceeded", "message": "private"}})
    assert code in NATIVE_FAILURE_CODES and context_failure(RuntimeContractError(code))[1]["stage"] == "provider"
    assert native_failure_code({"message": "context_length_exceeded"}) != code


def test_codex_failed_terminal_not_misclassified_as_unstructured_output():
    from sap_business_agents_platform.codex_planner import CodexPlanner
    from openai_codex.generated.v2_all import Turn, TurnCompletedNotification

    async def stream():
        for thread_id, turn_id, window in [("thread", "t", 2200), ("other", "t", 1000), ("thread", "other", 123)]:
            yield SimpleNamespace(method="thread/tokenUsage/updated", payload=SimpleNamespace(
                thread_id=thread_id, turn_id=turn_id, token_usage=SimpleNamespace(model_context_window=window)))
        turn = Turn(id="t", status="failed", items=[], error={"message": "sensitive",
                    "codexErrorInfo": "contextWindowExceeded"})
        yield SimpleNamespace(method="turn/completed", payload=TurnCompletedNotification(thread_id="thread", turn=turn))
    thread = SimpleNamespace(id="thread",turn=AsyncMock(return_value=SimpleNamespace(id="t",stream=stream)))
    client = SimpleNamespace(thread_start=AsyncMock(return_value=thread))
    with pytest.raises(RuntimeError) as failure:
        asyncio.run(CodexPlanner._native_agent_feedback(SimpleNamespace(model="test", reasoning_effort=None),
            client, "prompt", {}, None, "isolated", trial_review=True))
    assert context_failure(failure.value) == ("draft_prompt_provider_context_limit",
        {"stage": "provider", "section_chars": {}, "window_tokens": 2200})
    thread.turn.assert_awaited_once()
