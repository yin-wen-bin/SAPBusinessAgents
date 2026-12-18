"""Post-contract holdout: definition of a carrier notice vs actual delivery.

Only native replies, account/admission and surrounding business fixture data
are synthetic. No assistant tool, runtime step, prompt or turn is stubbed.
"""
import copy
import json
import re
import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from sap_business_agents_platform.codex_planner import CodexPlanner
from sap_business_agents_platform.work_assistant import Assistant, router
from sap_business_agents_platform.workbuddy_planner import WorkBuddyPlanner
from tests.test_work_assistant_runtime import Runtime, codex_clients, raw
from tests.test_work_assistant_runtime import sdk_fixture
from tests.test_workflow_assistant import setup as seed_workflow


@pytest.mark.parametrize("provider,lead_days", [("workbuddy", 8), ("codex", 5)])
def test_notice_lead_time_does_not_prove_notice_delivered(tmp_path, monkeypatch, provider, lead_days):
    workflow, _, draft = seed_workflow(tmp_path)
    for lead in (3, lead_days):
        material = copy.deepcopy(draft.workflow)
        material["description"] = {"zh": f"应提前 {lead} 个工作日通知承运商。",
                                   "en": f"Notify the carrier {lead} business days before pickup."}
        draft = workflow.update(draft.draft_id, draft.revision, material)
    target = {"kind": "workflow", "id": draft.draft_id, "revision": draft.revision}
    before = workflow.get(draft.draft_id).model_dump(mode="json")
    revisions_before = workflow.revisions(draft.draft_id)
    first, last = draft.revision - 1, draft.revision
    topic = "比较最近两个修订的承运商提前通知口径。能据此断定承运商收到通知了吗？"
    trace = []

    class SynthesizedReplies:
        """The synthetic SDK derives its final answer from actual returned material, not the question or expected values."""
        def pop(self, index):
            assert index == 0
            prompt = clients[-1].prompt.split("Platform context JSON:\n", 1)[1]
            ctx, _ = json.JSONDecoder().raw_decode(prompt)
            if trace:
                ctx["observations"]=clients[-1].outputs[-1]
            trace.append(ctx)
            if len(trace) == 1:
                assert ctx["target"] == target
                return raw("tool", "revision_compare", json.dumps({"before": first, "after": last}))
            if len(trace) == 2:
                self.diff = ctx["observations"]["material"]["text"]
                return raw("tool", "related_runs", "{}")
            assert len(trace) == 3
            available_runs = json.loads(ctx["observations"]["material"]["text"])
            assert not available_runs
            old = re.search(r'^-.*Notify the carrier (\d+) business days', self.diff, re.M).group(1)
            new = re.search(r'^\+.*Notify the carrier (\d+) business days', self.diff, re.M).group(1)
            return raw("answer", text=f"通知要求由 {old} 个工作日改为 {new} 个工作日。没有关联的执行或送达记录，不能证明承运商实际收到通知。")

    responses = SynthesizedReplies()
    if provider == "workbuddy":
        clients = sdk_fixture(monkeypatch, responses)
        planner=WorkBuddyPlanner(tmp_path,"checked-model",runtime_snapshot={"model":"checked-model"})
    else:
        clients = codex_clients(monkeypatch, responses)
        planner = CodexPlanner(tmp_path, "checked-model", "high")
    runtime = Runtime(provider, planner)
    state = SimpleNamespace(settings=workflow.settings, store=workflow.store, workflow_drafts=workflow,
                            agent_lifecycle=SimpleNamespace(feedback_timeout_seconds=90), agent_runtime=runtime, sdk_manager=runtime)
    assistant = Assistant(state)
    http = FastAPI()
    http.include_router(router(assistant))
    base = "/api/work-assistant"
    body = {"sessionId": "notice", "requestId": "first", "message": topic, "context": target, "target": target}
    with TestClient(http) as browser:
        submitted = browser.post(f"{base}/turns", json=body)
        assert submitted.status_code == 202, submitted.text
        tid = submitted.json()["turnId"]
        end = time.monotonic() + 90
        while time.monotonic() < end:
            turn = browser.get(f"{base}/sessions/notice").json()["turns"][0]
            if turn["status"] not in ("queued", "running"):
                break
            time.sleep(.03)
        assert turn["status"] == "completed", (turn, trace[-1]["observations"] if trace else None)
        assert f"3 个工作日改为 {lead_days} 个工作日" in turn["answer"] and "不能证明" in turn["answer"]
        assert not turn.get("candidate") and not turn.get("applied") and not turn.get("runId")
        assert len(turn["references"]) == 2 and len(clients)==1 and turn["usage"]["tools"]==2
        receipts = [browser.get(f"{base}/sessions/notice/turns/{tid}/sources/{i}").json() for i in range(2)]
        assert receipts[0]["ref"] == f"workflow:{draft.draft_id}@{first}..{last}"
        assert json.loads(receipts[0]["text"])["text"] == responses.diff
        assert json.loads(receipts[1]["text"])["text"] == "[]"
        assert workflow.get(draft.draft_id).model_dump(mode="json") == before
        assert workflow.revisions(draft.draft_id) == revisions_before
