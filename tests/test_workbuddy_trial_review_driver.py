"""Use the real review controller and worker with a synthetic SDK and temp state."""
import asyncio
import json
from pathlib import Path

import pytest

from sap_business_agents_platform import trial_review
from sap_business_agents_platform.workbuddy_planner import WorkBuddyPlanner, WorkBuddyRuntimeError
from tests.test_workbuddy_feedback import PACKAGE, response, sdk_fixture


def review(planner, **extra):
    return planner.review_agent_feedback(
        locale="zh", intent=trial_review.INTENT, feedback="Review the saved run", package=PACKAGE,
        feedback_context={"source": "saved-trial-fixture"}, operation_id="owned-review-operation", **extra)


@pytest.mark.parametrize("state", trial_review.STATES)
def test_workbuddy_trial_review_uses_only_bound_worker_and_review_contract(tmp_path, monkeypatch, state):
    edits = [{"op": "replace", "path": "/manifest/title/en", "value": "Reviewed"}] if state == "proposal" else []
    reply = {"state": state, "summary": {"zh": "审阅", "en": "Reviewed"}, "dispositions": [],
             "edits_json": json.dumps(edits) if edits else ""}
    clients = sdk_fixture(monkeypatch, [reply])
    planner = WorkBuddyPlanner(tmp_path, "bound-offline-model", tool_broker=object())
    async def scenario():
        result = await review(planner)
        assert result == {"state": state, "summary": reply["summary"], "edits": edits, "dispositions": []}
        assert "owned-review-operation" in planner.supervisor.closed
        assert len(clients) == 1 and "saved-trial-fixture" in clients[0].prompt
        options = clients[0].options
        assert options.tools == options.allowed_tools == ["StructuredOutput"]
        assert options.permission_mode == "plan" and options.setting_sources == []
        assert not options.mcp_servers and options.resume is None and options.persist_session is False
        assert options.model == "bound-offline-model"
        assert json.loads(options.extra_args["json-schema"]) == trial_review.SCHEMA
        assert Path(options.cwd).name.startswith("sapba-trial-review-") and not Path(options.cwd).exists()
        for tool in ("Bash", "Read", "Write", "Agent", "WebFetch", "mcp__sap__read"):
            assert (await options.can_use_tool(tool, {}, None)).message == "tool_not_enabled_for_task"
    asyncio.run(scenario())


def test_workbuddy_trial_review_rejects_editing_contract_without_repair_or_fallback(tmp_path, monkeypatch):
    clients = sdk_fixture(monkeypatch, [response("reply")])
    planner = WorkBuddyPlanner(tmp_path, "bound-offline-model")
    with pytest.raises(WorkBuddyRuntimeError) as rejected:
        asyncio.run(review(planner))
    assert rejected.value.code == "runtime_report_validation_failed"
    assert len(clients) == 1


@pytest.mark.parametrize("extra", [{"tool_policy": {}}, {"tool_session": {}}, {"thread_id": "other"},
                                   {"image_inputs": []}])
def test_workbuddy_review_refuses_any_authoring_or_resume_context(tmp_path, monkeypatch, extra):
    clients = sdk_fixture(monkeypatch, [])
    planner = WorkBuddyPlanner(tmp_path, "bound-offline-model")
    with pytest.raises(WorkBuddyRuntimeError) as rejected:
        asyncio.run(review(planner, **extra))
    assert rejected.value.code == "trial_review_context_invalid" and not clients
