"""A late independently verified candidate, persisted failure ownership, and lossless request-local evidence."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from sap_business_agents_platform.work_assistant import Assistant
from sap_business_agents_platform.work_assistant_runtime import _wire_context
from tests.test_work_assistant_flow import Script, ask, finish, workflow_fixture


@pytest.mark.parametrize("provider", ["codex", "workbuddy"])
def test_late_candidate_still_needs_explicit_save(tmp_path, provider):
    service,_,draft=workflow_fixture(tmp_path)
    state=SimpleNamespace(settings=service.settings,store=service.store,workflow_drafts=service)
    target={"kind":"workflow","id":draft.draft_id,"revision":draft.revision}
    title={"zh":"候选修订","en":"Independent edit"}
    reads=[{"action":"tool","name":"object_search","arguments":{"kind":"run","query":f"receipt-{i}"}} for i in range(27)]
    rt=Script(provider,reads+[{"action":"prepare","proposal":{"edits":[{"op":"replace","path":"/title","value":title}],
        "checks":[{"kind":"field_equals","path":"/title","expected":title}]}}])
    app=Assistant(state,runtime=rt)
    t=asyncio.run(finish(app,ask("修订并验证",target=target)))
    assert len(rt.calls)==t["usage"]["tools"]==28 and t["stepCount"]==1 and t["status"]=="completed"
    assert t["candidate"]["digest"] and t["candidate"]["validation"]["fixture_checks"][0]["status"]=="passed"
    assert not t.get("applied") and service.get(draft.draft_id).revision==draft.revision


def test_previous_failure_is_not_current_and_legacy_stage_is_unknown(tmp_path):
    service,_,_=workflow_fixture(tmp_path)
    s=SimpleNamespace(settings=service.settings,store=service.store,workflow_drafts=service)
    read={"action":"tool","name":"object_search","arguments":{"kind":"run","query":"same"}}
    rt=Script("codex",[read]*4)
    app=Assistant(s,runtime=rt)
    first=asyncio.run(finish(app,ask()))
    assert first["status"]=="completed" and first["usage"]["tools"]==4
    # Preserve the stored historical failure without requiring a new one.
    first.update(status="failed",error="work_repeated_step_without_progress",failedAtStage="reading:object_search")
    app.records.update(first)
    class Inspect(Script):
        async def execute_task(self, state,target,binding,history,observation,tools,**kw):
            seen=next(item for item in history if item.get("turnId")==first["turnId"])
            assert seen["status"]=="failed" and seen["error"]==first["error"]
            assert seen["failed_at_stage"]==expected and "error" not in observation
            return {"outcome":"answer","text":"saved failure only"}
    expected=first["failedAtStage"]
    app.runtime=Inspect("workbuddy",[])
    assert asyncio.run(finish(app,ask(request="review")))["status"]=="completed"
    first.pop("failedAtStage")
    app.records.update(first)
    expected=None
    assert asyncio.run(finish(app,ask(request="legacy")))["status"]=="completed"


def test_wire_references_keep_exact_material_and_do_not_rewrite_history():
    obs={"rule":"范围与金额必须逐项复核"*80,"source":"example:1"}
    old={"error":"fixture_mismatch","evidence":{"large":"x"*500},"scope":"A"}
    envelope={"history":[{"observation":old},{"observation":obs},{"observation":old},{"message":"explain"}],
              "observations":obs,"available_tools":{"read":"scoped only"}}
    out=_wire_context(envelope)
    assert out["history"]==[{"observation":old},{"observation_same_as":"/observations"},
        {"observation_same_as":"/history/0/observation"},{"message":"explain"}]
    assert out["observations"]==obs and out["available_tools"]==envelope["available_tools"]
    assert len(json.dumps(out,ensure_ascii=False).encode())<len(json.dumps(envelope,ensure_ascii=False).encode())
    assert "observation" in envelope["history"][1]
