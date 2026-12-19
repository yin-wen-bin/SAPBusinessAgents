"""Offline WorkBuddy feature tests; all receipts and credentials are synthetic."""
import asyncio
import sys
from types import SimpleNamespace

from sap_business_agents_platform import work_assistant_runtime as runtime
from sap_business_agents_platform.work_assistant import Assistant
from sap_business_agents_platform.workbuddy_worker import _usage
from tests.test_work_assistant_flow import ask, finish
from tests.test_work_assistant_continuity import state


def test_workbuddy_terminal_counters_reach_the_assistant(tmp_path,monkeypatch):
    from tests.test_work_assistant_runtime import Runtime, sdk_fixture, raw, WorkBuddyPlanner
    sdk_fixture(monkeypatch,[raw("answer",text="checked")])
    sdk=sys.modules["codebuddy_agent_sdk"]
    receive=sdk.CodeBuddySDKClient.receive_messages

    async def observed(self):
        async for msg in receive(self):
            if isinstance(msg, sdk.ResultMessage):
                msg.usage={"input_tokens":1159,"output_tokens":468,"cache_read_input_tokens":0}
                msg.num_turns=3
            yield msg
    monkeypatch.setattr(sdk.CodeBuddySDKClient,"receive_messages",observed)
    ctx=state(tmp_path/"agent")
    ctx.agent_lifecycle=SimpleNamespace(feedback_timeout_seconds=40)
    ctx.sdk_manager=ctx.agent_runtime=Runtime("workbuddy",WorkBuddyPlanner(
        tmp_path,"checked-model",runtime_snapshot={"model":"checked-model"}))
    turn=asyncio.run(finish(Assistant(ctx),ask("inspect")))
    assert turn["status"]=="completed", turn
    usage=turn["usage"]
    assert usage["inputTokens"]==1159 and usage["outputTokens"]==468
    assert usage["cachedInputTokens"]==0 and "cacheWriteTokens" not in usage
    assert usage["tokens"] is None and usage["modelCalls"] is None and usage["sdkTurns"]==3


def test_numeric_usage_does_not_count_cached_inputs_twice():
    msg = SimpleNamespace(usage={"input_tokens": 7, "output_tokens": 3,
        "cache_read_input_tokens": 5, "cache_creation_input_tokens": 2,
        "total_tokens": True, "internal": "hidden"}, num_turns=4)
    with runtime.native_context():
        runtime._native.get()["provider"] = "workbuddy"
        runtime.record_usage(_usage(msg))
        runtime.record_usage(_usage(msg))  # A repeated observation is not another billable turn.
        assert runtime.consume_usage() == {"inputTokens": 7, "outputTokens": 3,
            "cachedInputTokens": 5, "cacheWriteTokens": 2, "sdkTurns": 4}
        assert not runtime.consume_usage()
        msg.usage["total_tokens"] = 10
        runtime.record_usage(_usage(msg))
        assert runtime.consume_usage()["tokens"] == 10
        assert not _usage(SimpleNamespace(usage={"input_tokens": -1}))
