from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from tests.workbuddy_sdk_fakes import install_fake_sdk
from typing import Any

from sap_business_agents_platform.runtime import RuntimeRouter, WorkBuddyRuntimeProbe
from sap_business_agents_platform.workbuddy_planner import WorkBuddyPlanner


class FakeManager:
    def __init__(self) -> None:
        self.default_provider_id = "codex"
        self.models = {"codex": "codex-model", "workbuddy": "workbuddy-model"}

    def list(self) -> list[dict[str, Any]]:
        return [
            {
                "provider_id": provider_id,
                "selectable": True,
                "blockers": [],
            }
            for provider_id in ("codex", "workbuddy")
        ]

    def runtime_snapshot(self, provider_id: str) -> dict[str, Any]:
        return {
            "provider_id": provider_id,
            "sdk_id": f"{provider_id}-sdk",
            "version": "1.0.0",
            "model": self.models[provider_id],
            "reasoning_effort": "medium",
            "model_catalog_digest": "catalog",
            "model_check_digest": "check",
            "runtime_configuration_revision": 7,
            "configuration_digest": provider_id,
            "capabilities": ["planning"],
            "selected_at": "2026-08-29T00:00:00Z",
        }

    def runtime_snapshot_for_model(self, provider_id: str, model_id: str) -> dict[str, Any]:
        return {**self.runtime_snapshot(provider_id), "model": model_id}


class FakePlanner:
    def __init__(self, provider_id: str) -> None:
        self.provider_id = provider_id
        self.calls: list[str] = []

    async def author_draft(self, query: str, *_args: Any, **_kwargs: Any) -> str:
        self.calls.append(query)
        return self.provider_id


def test_feedback_capabilities_are_declared_per_provider_not_inherited() -> None:
    codex = FakePlanner("codex")
    codex.feedback_capabilities = lambda: {
        "stream_events": False, "resume": False, "steer": False,
        "image_input": True,
    }
    router = RuntimeRouter(FakeManager(), {
        "codex": codex, "workbuddy": FakePlanner("workbuddy"),
    })
    assert router.feedback_capabilities("codex", "codex-model")["image_input"] is True
    assert router.feedback_capabilities("workbuddy", "workbuddy-model") == {
        "stream_events": False, "resume": False, "steer": False,
        "image_input": False,
    }


def test_runtime_router_pins_existing_task_when_default_changes() -> None:
    manager = FakeManager()
    codex = FakePlanner("codex")
    workbuddy = FakePlanner("workbuddy")
    router = RuntimeRouter(manager, {"codex": codex, "workbuddy": workbuddy})

    existing = router.snapshot()
    assert existing["model"] == "codex-model"
    assert existing["configuration_digest"] == hashlib.sha256(
        json.dumps(
            {
                "sdk_configuration_digest": "codex",
                "model": "codex-model",
                "reasoning_effort": "medium",
                "model_catalog_digest": "catalog",
                "model_check_digest": "check",
                "runtime_configuration_revision": 7,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    manager.default_provider_id = "workbuddy"

    with router.pin(existing["provider_id"], existing["model"]):
        assert asyncio.run(router.author_draft("existing")) == "codex"
    assert asyncio.run(router.author_draft("new")) == "workbuddy"
    assert codex.calls == ["existing"]
    assert workbuddy.calls == ["new"]


def test_runtime_router_uses_isolated_provider_instances_per_model() -> None:
    manager = FakeManager()
    created: dict[str, FakePlanner] = {}

    def factory(model: str | None, reasoning_effort: str | None) -> FakePlanner:
        assert reasoning_effort == "medium"
        planner = FakePlanner(f"codex:{model}")
        created[str(model)] = planner
        return planner

    router = RuntimeRouter(manager, {}, provider_factories={"codex": factory})
    existing = router.snapshot()
    manager.models["codex"] = "new-model"

    with router.pin(existing["provider_id"], existing["model"]):
        assert asyncio.run(router.author_draft("existing")) == "codex:codex-model"
    assert asyncio.run(router.author_draft("new")) == "codex:new-model"
    assert created["codex-model"].calls == ["existing"]
    assert created["new-model"].calls == ["new"]


def test_workbuddy_adapter_denies_builtin_tools_and_resumes_session(
    tmp_path: Path, monkeypatch: Any
) -> None:
    captured: dict[str, Any] = {}
    response = json.dumps(
        {
            "verdict": "pass", "issues": [], "summary": {"zh": "通过", "en": "Pass"},
        }
    )

    class CodeBuddyAgentOptions:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)
            self.__dict__.update(kwargs)

    class TextBlock:
        def __init__(self, text: str) -> None:
            self.text = text

    class AssistantMessage:
        def __init__(self, content: list[Any]) -> None:
            self.content = content

    class ResultMessage:
        def __init__(self) -> None:
            self.session_id = "workbuddy-session"
            self.is_error = False
            self.errors: list[str] = []
            self.result = response
            self.structured_output = json.loads(response)

    class PermissionResultDeny:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class CodeBuddySDKClient:
        def __init__(self, *, options: Any, transport: Any = None) -> None:
            self.options = options

        async def __aenter__(self) -> "CodeBuddySDKClient":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def query(self, prompt: str) -> None:
            captured["prompt"] = prompt

        async def receive_messages(self):
            yield AssistantMessage([TextBlock(response)])
            yield ResultMessage()

        async def interrupt(self) -> None:
            return None

    fake_module = SimpleNamespace(
        AssistantMessage=AssistantMessage,
        CodeBuddyAgentOptions=CodeBuddyAgentOptions,
        CodeBuddySDKClient=CodeBuddySDKClient,
        PermissionResultDeny=PermissionResultDeny,
        PermissionResultAllow=PermissionResultDeny,
        ResultMessage=ResultMessage,
        TextBlock=TextBlock,
        ToolUseBlock=type("ToolUse", (), {}),
        ToolResultBlock=type("ToolResult", (), {}),
    )
    install_fake_sdk(monkeypatch, fake_module)
    from tests.workbuddy_fakes import inline_worker
    inline_worker(monkeypatch)

    planner = WorkBuddyPlanner(tmp_path)
    events: list[tuple[str, dict[str, Any]]] = []
    with planner.bind_events(lambda event_type, data: events.append((event_type, data))):
        decision = asyncio.run(
            planner.review_workflow(
                workflow={}, agent_contracts=[], validation_input={}, review_contract={},
                thread_id="prior-session",
            )
        )

    # Native identity is retained as metadata, not an unscoped conversation key.
    assert decision['thread_id'].startswith("workbuddy:")
    assert decision['thread_id'] != "prior-session"
    assert planner._driver.sessions[decision['thread_id']]["native_session_id"] == "workbuddy-session"
    assert decision['verdict'] == 'pass'
    # Native formatting is not business/tool execution permission.
    assert captured["tools"] == ["StructuredOutput"]
    assert captured["allowed_tools"] == ["StructuredOutput"]
    from sap_business_agents_platform.runtime_prompts import WORKFLOW_REVIEW_OUTPUT_SCHEMA
    assert json.loads(captured["extra_args"]["json-schema"]) == WORKFLOW_REVIEW_OUTPUT_SCHEMA
    assert captured["permission_mode"] == "plan"
    assert captured["setting_sources"] == []
    assert captured["resume"] is None
    assert {"WebFetch", "Agent", "Skill"}.issubset(
        set(captured["disallowed_tools"])
    )
    assert callable(captured["can_use_tool"])
    for tool in ("Bash", "Read", "WebFetch", "Agent", "Skill"):
        rejected = asyncio.run(captured["can_use_tool"](tool, {}, None))
        assert rejected.kwargs["message"] == "tool_not_enabled_for_task"
    assert "Return exactly one JSON object" in captured["prompt"]
    # Preserve the exact legacy order; the new WorkBuddy-only diagnostics are
    # additive and explicitly checked rather than hiding arbitrary new events.
    followup_events = {"workbuddy_native_budget", "workbuddy_native_wait", "workbuddy_formatter_progress"}
    assert [event_type for event_type, _data in events if event_type not in followup_events] == [
        "agent_runtime_turn_started",
        "agent_runtime_connected",
        "agent_runtime_query_submitted",
        "agent_runtime_activity",
        "agent_runtime_result_received",
        "agent_runtime_sdk_closing",
        "agent_runtime_sdk_closed",
        "agent_runtime_turn_completed",
    ]
    budget = [data for kind, data in events if kind == "workbuddy_native_budget"]
    assert len(budget) == 1 and budget[0]["budget_strategy"] == "supervisor_deadline"
    assert budget[0]["native_timeout_propagation"] == "unverified"
    waits = [data["worker_wait_state"] for kind, data in events if kind == "workbuddy_native_wait"]
    assert waits[0] == "sdk_connecting" and waits[-1] == "sdk_closed"
    formatter = [data for kind, data in events if kind == "workbuddy_formatter_progress"]
    assert len(formatter) == 1 and formatter[0]["formatter_stage"] == "terminal_checked"
    assert "schema_valid" not in formatter[0]  # Inline fixture has no checker negotiation.
    activity = next(data for kind, data in events if kind == "agent_runtime_activity")
    assert activity["message_count"] == 2 and activity["assistant_message_count"] == 1
    assert activity["terminal_result_received"] is True
    assert "first_response_ms" in activity and "first_assistant_ms" in activity
    assert all(data["provider_id"] == "workbuddy" for _event, data in events)


def test_workbuddy_authentication_probe_rejects_login_flow(
    tmp_path: Path, monkeypatch: Any
) -> None:
    cancelled = False

    class Options:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)
    class Transport:
        def __init__(self, *, options):
            assert options.tools == options.setting_sources == []
        async def connect(self):
            pass
        async def write(self, message):
            pass
        async def read_messages(self):
            yield {"type": "control_response", "response": {"request_id": "sapba_auth_init", "subtype": "success",
                "response": {"account": {}}}}
        async def close(self) -> None:
            nonlocal cancelled
            cancelled = True

    monkeypatch.setitem(
        sys.modules,
        "codebuddy_agent_sdk",
        SimpleNamespace(),
    )
    monkeypatch.setitem(sys.modules, "codebuddy_agent_sdk.transport", SimpleNamespace(SubprocessTransport=Transport))
    from sap_business_agents_platform.workbuddy_manager import WorkBuddyManager
    async def isolated_login(self):
        from sap_business_agents_platform.workbuddy_worker import execute
        from sap_business_agents_platform.workbuddy_site import make_configuration, routing
        return await execute({"operation": "authentication", "payload": {}, "cli_path": "locked-fixture-cli",
            "snapshot": make_configuration("china", 1), "service_site_config": routing(make_configuration("china", 1))}, lambda *_args, **_kwargs: None)
    monkeypatch.setattr(WorkBuddyManager, "check", isolated_login)
    # SDK import is exercised only inside the worker, not the management facade.
    import codebuddy_agent_sdk
    codebuddy_agent_sdk.CodeBuddyAgentOptions = Options
    codebuddy_agent_sdk.CodeBuddySDKClient = object
    codebuddy_agent_sdk.ResultMessage = object
    codebuddy_agent_sdk.AssistantMessage = object
    codebuddy_agent_sdk.TextBlock = object
    codebuddy_agent_sdk.PermissionResultAllow = object
    codebuddy_agent_sdk.PermissionResultDeny = object
    probe = WorkBuddyRuntimeProbe(tmp_path)
    result = asyncio.run(probe.check_authentication(None))  # type: ignore[arg-type]

    assert result["authenticated"] is False
    assert result["status"] == "login_required"
    assert result["error"]["code"] == "workbuddy_existing_login_unavailable"
    assert cancelled is True
