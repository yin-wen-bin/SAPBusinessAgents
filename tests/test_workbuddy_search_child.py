"""The public WorkBuddy child is a search tool, not an ambient browser."""
import asyncio
import sys
import time
from types import SimpleNamespace as NS

import pytest

from sap_business_agents_platform import workbuddy_worker as worker
from sap_business_agents_platform.work_assistant_research import normalize
from sap_business_agents_platform.work_assistant_workbuddy import worker_tool

Q = "Python official documentation"


def test_public_gate():
    allowed = worker._public_search_allowed
    assert allowed("WebSearch", {"query": Q}, Q)
    assert allowed("WebSearch", {"query": Q, "mode": "lite"}, Q)
    for name in ("Read", "read", "WebFetch", "Agent", "Bash", "Skill", "mcp__sapba__native_search"):
        assert not allowed(name, {"query": Q}, Q)
    for bad in (None, {}, {"query": "extra"}, {"query": Q, "mode": "deep"}, {"query": Q, "task": "extra"}):
        assert not allowed("WebSearch", bad, Q)


def test_private_relay():
    tools = NS(features={"native_search"}, notify=lambda _: None, research_calls=0)
    for txt in ("company-123", "file:///secret", "Python + credentials"):
        assert asyncio.run(worker_tool(tools, "_research_request", {"query": txt}))["ok"] is False
    result = asyncio.run(worker_tool(tools, "_research_request", {"query": Q}))
    assert result["_query"] == Q and result["_ticket"] == tools.challenge[0]
    from sap_business_agents_platform.runtime_contract import RuntimeContractError
    with pytest.raises(RuntimeContractError):
        asyncio.run(worker_tool(tools, "_research_result", {"ticket": "wrong"}))


@pytest.mark.parametrize("case", ["ok", "model", "unowned", "tool_error", "terminal_error", "no_hit", "expired"])
def test_search_receipt(monkeypatch, case):
    class Use(NS): pass
    class Result(NS): pass
    class Message(NS): pass
    class Final(NS): pass
    sdk = NS(AssistantMessage=Message, ResultMessage=Final, ToolUseBlock=Use, ToolResultBlock=Result,
             PermissionResultAllow=NS, PermissionResultDeny=NS, HookMatcher=NS)
    monkeypatch.setitem(sys.modules, "codebuddy_agent_sdk", sdk)
    parent = NS(model="chosen", mcp_servers={"private": 1}, system_prompt="private", resume="private",
                permission_mode="plan", tools=["StructuredOutput"])

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def query(self, text):
            assert Q in text and "private" not in text

        async def receive_messages(self):
            yield Message(model="different" if case == "model" else parent.model,
                          content=[Use(name="WebSearch", id="call", input={"query": Q, "mode": "lite"})])
            yield NS(content=[Result(tool_use_id="other" if case == "unowned" else "call",
                                     is_error=case == "tool_error", content=[{"text": "empty" if case == "no_hit"
                                                     else "https://docs.python.org/3/"}])])
            yield Final(is_error=case == "terminal_error", result="https://fabricated.invalid/", usage={"total_tokens": 12})

    def client(child):
        assert case != "expired"
        assert child.tools == child.allowed_tools == ["WebSearch"]
        assert not {n.lower() for n in child.disallowed_tools} & {"websearch", "read"}
        assert not child.mcp_servers and not child.resume and not child.persist_session
        assert "private" not in child.system_prompt and "strict-mcp-config" in child.extra_args
        return Session()

    monkeypatch.setattr(worker, "create_sdk_client", client)
    call = worker._public_session(parent, Q, time.monotonic() + (-1 if case == "expired" else 20))
    if case in {"expired", "model"}:
        with pytest.raises(TimeoutError if case == "expired" else worker.NativeTerminalFailure):
            asyncio.run(call)
        return
    report = asyncio.run(call)
    assert report["searched"] is (case == "ok")
    assert parent.tools == ["StructuredOutput"] and parent.resume == "private"
    if case == "ok":
        item, = normalize("workbuddy", Q, report)["references"]
        assert item["readStatus"] == "search_hit" and item["url"] == "https://docs.python.org/3/"
    else:
        assert not report["events"]
