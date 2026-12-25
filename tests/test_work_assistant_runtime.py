"""Exercise both real driver/controller paths with synthetic native SDK clients."""
import asyncio
import time
import json
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from sap_business_agents_platform.codex_planner import CodexPlanner
from sap_business_agents_platform.runtime_admission import PreparedRuntime
from sap_business_agents_platform.runtime_contract import current_deadline, current_execution_owner, RuntimeContractError
from sap_business_agents_platform.work_assistant_runtime import (
    RESULT_SCHEMA, decode_result, resolve_binding, work_scope, execute_task, NativeTools)
from sap_business_agents_platform.workbuddy_planner import WorkBuddyPlanner
from tests.test_workbuddy_feedback import sdk_fixture as fake_messages
from tests.test_workflow_context_boundary import fake_client


def raw(action, name="", payload="", text=""):
    if action=="handoff" and text:
        return {"name":action,"arguments_json":json.dumps({"kind":name,**json.loads(payload)})}
    if action in ("answer", "clarify") and text:
        return {"outcome":action, "text":text}
    return {"name":name or action, "arguments_json":payload or "{}"}


def sdk_fixture(monkeypatch, results):
    import sys
    monkeypatch.setenv("SAPBA_WORK_ASSISTANT_WORKBUDDY_NATIVE","1")
    terminal=[]
    clients = fake_messages(monkeypatch,terminal)
    sdk = sys.modules["codebuddy_agent_sdk"]
    monkeypatch.setattr(sdk,"tool",lambda name,desc,schema:lambda callback:(name,callback),raising=False)
    monkeypatch.setattr(sdk,"create_sdk_mcp_server",lambda name,tools:dict(tools),raising=False)
    from sap_business_agents_platform import workbuddy_worker
    from sap_business_agents_platform.workbuddy_site import make_configuration, routing
    sdk=sys.modules["codebuddy_agent_sdk"]
    receive=sdk.CodeBuddySDKClient.receive_messages
    async def events(self):
        self.outputs=[]
        while results:
            spec=results.pop(0)
            if "outcome" in spec:
                terminal.append(spec)
                break
            receipt=await self.options.mcp_servers["sapba"][spec["name"]]({"arguments_json":spec["arguments_json"]})
            self.outputs.append(json.loads(receipt["content"][0]["text"]))
        else:
            terminal.append({"outcome":"complete","text":"done"})
        async for msg in receive(self):
            yield msg
    monkeypatch.setattr(sdk.CodeBuddySDKClient,"receive_messages",events)
    from sap_business_agents_platform.workbuddy_supervisor import WorkBuddySupervisor
    async def relay(self,*,operation,mode,snapshot,payload,tool_handler,**kwargs):
        site=make_configuration("china",1)
        loop=asyncio.get_running_loop()
        if kwargs.get("emit"):
            for event in ("agent_runtime_tool_started","agent_runtime_tool_finished"):
                kwargs["emit"](event, {"private":"do not forward"})
        def send(kind,**frame):
            if kind=="event" and kwargs.get("emit"):
                kwargs["emit"](frame["event"],frame["data"])
            if kind=="tool_call":
                def read():
                    job=asyncio.run_coroutine_threadsafe(tool_handler(frame["tool"],frame["arguments"]),loop)
                    return {"kind":"tool_result","call_id":frame["call_id"],"result":job.result(timeout=max(0,kwargs["deadline"]-time.monotonic()))}
                monkeypatch.setattr(workbuddy_worker,"read_frame",read)
        return await workbuddy_worker.execute({"operation":operation,"mode":mode,"payload":payload,"task_id":kwargs["task_id"],
            "snapshot":{**snapshot,**site},"service_site_config":routing(site),"cli_path":"fixture"},send)
    monkeypatch.setattr(WorkBuddySupervisor,"run",relay)
    return clients


def codex_clients(monkeypatch, results):
    from sap_business_agents_platform import workflow_context_boundary as policy
    from sap_business_agents_platform import codex_driver
    monkeypatch.setenv("SAPBA_WORK_ASSISTANT_CODEX_NATIVE","1")
    seen = []

    class FakeNative:
        def __init__(self, path):
            self._client = fake_client()._client
            self._client._sync.request = self.request
            self._client._sync._approval_handler = lambda *_:pytest.fail("Unapproved call")
            self.cwd, self.closed = path, False
            self.handle = f"owned-{len(seen)}"
            seen.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *unused):
            self.closed = True

        def request(self, method, params, **kwargs):
            assert method == "thread/start"
            specs, = params["dynamicTools"]
            assert specs["name"] == "sapba_work"
            self.names = {tool["name"] for tool in specs["tools"]}
            return SimpleNamespace(thread=SimpleNamespace(id=self.handle))

        async def thread_start(self, **options):
            assert options["model"] == "checked-model"
            assert getattr(options["sandbox"], "value", options["sandbox"]) in {"read-only", "read_only"}
            self.resumed = False
            self.id = self._client._sync.request("thread/start",options).thread.id
            return self

    async def observed(client,prompt,*,output_schema,effort,observe_context_window,interrupt_on_cancel):
        assert interrupt_on_cancel
        assert output_schema == RESULT_SCHEMA and effort == "high"
        client.prompt = prompt
        client.outputs = []
        while results:
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            if "outcome" in result:
                return SimpleNamespace(final_response=json.dumps(result),usage={"total_tokens":27})
            name = result["name"]
            assert name in client.names
            args = {"namespace":"sapba_work","threadId":client.id,"turnId":"t","callId":str(len(client.outputs)+1),
                    "arguments":{"arguments_json":result["arguments_json"]},"tool":name}
            receipt = await asyncio.to_thread(client._client._sync._approval_handler,"item/tool/call",args)
            client.outputs.append(json.loads(receipt["contentItems"][0]["text"]))
        return SimpleNamespace(final_response=json.dumps({"outcome":"complete","text":"verified"}))

    monkeypatch.setattr(policy, "context_client", FakeNative)
    monkeypatch.setattr(codex_driver, "observed_role_run", observed)
    return seen


class Runtime:
    @property
    def default_provider_id(self):
        return self.current_provider_id

    def __init__(self, provider, planner):
        self.current_provider_id = provider
        self.planner = planner
        self.binding = {"provider_id": provider, "model": "checked-model", "authentication_binding_revision": 8,
                        "version": "test", "reasoning_effort": "high" if provider == "codex" else None}
        self.pinned = None
        self.requests, self.calls = [], []

    def prepare_admission(self, request):
        self.requests.append(request)
        assert request.operation == "review_agent_feedback" and request.permission_mode == "bounded"
        return PreparedRuntime(dict(self.binding), request.operation, request.permission_mode)

    @asynccontextmanager
    async def workbuddy_reservation(self):
        async with self.planner.workbuddy_reservation():
            yield

    @contextmanager
    def pin_snapshot(self, snapshot):
        self.pinned = snapshot
        try:
            yield
        finally:
            self.pinned = None

    async def review_agent_feedback(self, **options):
        assert self.pinned == self.binding
        self.calls.append((current_execution_owner(), current_deadline(), options["operation_id"]))
        return await self.planner.review_agent_feedback(**options)


@pytest.mark.parametrize("provider", ["codex", "workbuddy"])
def test_one_scoped_run_and_registered_tools(tmp_path, monkeypatch, provider):
    replies = [raw("answer", text="done")]
    if provider == "codex":
        replies.insert(0,raw("tool","inspect_record",'{"section":"counts"}'))
        clients = codex_clients(monkeypatch, replies)
        planner = CodexPlanner(tmp_path, "checked-model", "high")
    else:
        clients = sdk_fixture(monkeypatch, replies)
        planner = WorkBuddyPlanner(tmp_path, "checked-model",runtime_snapshot={"model":"checked-model"})
    runtime = Runtime(provider, planner)
    state = SimpleNamespace(agent_runtime=runtime, sdk_manager=runtime, agent_lifecycle=SimpleNamespace(feedback_timeout_seconds=40))
    target = {"kind": "page", "id": "history"}
    async def inspect(name,args):
        assert name=="inspect_record" and args=={"section":"counts"}
        return {"ok":True,"count":2}
    tools = NativeTools({"inspect_record": "Read a saved count"},inspect)
    phases=[]
    tools.notify=phases.append
    async def scenario():
        binding = await resolve_binding(state, target)
        async with work_scope(state, binding, "work-turn-offline") as deadline:
            history = [{"message": "Inspect, then fix. password=private-fixture"}]
            result = await execute_task(state,target,binding,history,{},tools,deadline=deadline,cancelled=lambda:False)
            assert result == replies_or_done
        assert runtime.calls == [("work-turn-offline", deadline, "work-turn-offline")]
        assert not runtime.pinned and len(runtime.requests)==2 and len(clients)==1
        client, = clients
        assert client.closed and "private-fixture" not in client.prompt
        if provider=="workbuddy":
            assert phases[:2]==["tool","tool_finished"] and "connected" in phases and "waiting" in phases
            assert client.options.allowed_tools == ["StructuredOutput","mcp__sapba__inspect_record"]
            assert client.options.max_turns is None and client.options.resume is None
            assert set(client.options.mcp_servers["sapba"])=={"inspect_record"}
            assert json.loads(client.options.extra_args["json-schema"]) == RESULT_SCHEMA
            assert not Path(client.options.cwd).exists()
        else:
            assert not client.cwd.exists() and client.outputs==[{"ok":True,"count":2}]
    replies_or_done = replies[-1]
    asyncio.run(scenario())


@pytest.mark.parametrize("provider,kind,expected", [
    ("codex", "preflight", "draft_prompt_capacity_preflight"),
    ("workbuddy", "preflight", "draft_prompt_capacity_preflight"),
    ("codex", "native", "draft_prompt_provider_context_limit"),
    ("workbuddy", "native", "draft_prompt_provider_context_limit"),
    ("workbuddy", "transport", "draft_prompt_transport_limit"),
    ("codex", "text_only", "work_step_unavailable"),
    ("codex", "cleanup", "runtime_cleanup_incomplete"),
])
def test_work_turn_capacity_error_survives_public_get(tmp_path, monkeypatch, provider, kind, expected):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sap_business_agents_platform.work_assistant import Assistant, router
    from sap_business_agents_platform.workbuddy_environment import WorkBuddyError
    from tests.test_agent_authoring import _service
    from tests.test_work_assistant_flow import ask, finish

    calls = []
    if provider == "codex":
        error = RuntimeError("private SDK message containing context_length_exceeded")
        if kind in {"native", "cleanup"}:
            error.detail = {"native_error_code": "contextWindowExceeded", "window_tokens": 8192,
                            "private": "private SDK diagnostic"}
            if kind == "cleanup":
                error.detail["cleanup_failure_code"] = "runtime_cleanup_incomplete"
        calls = codex_clients(monkeypatch, [error])
        planner = CodexPlanner(tmp_path, "checked-model", "high")
    else:
        sdk_fixture(monkeypatch, [])
        planner = WorkBuddyPlanner(tmp_path, "checked-model",runtime_snapshot={"model":"checked-model"})
        async def fail_worker(**kwargs):
            calls.append(kwargs["operation"])
            raise WorkBuddyError("workbuddy_message_limit" if kind == "transport"
                                 else "workbuddy_context_window_exceeded", "private SDK message")
        monkeypatch.setattr(planner.supervisor, "run", fail_worker)
    if kind == "preflight":
        monkeypatch.setattr(planner._driver, "feedback_request_capacity", lambda *a, **kw: {
            "window_tokens": 8192, "exact_input_tokens": 8000, "reserved_output_tokens": 256,
            "source": "bound_runtime"}, raising=False)
    service, store, settings = _service(tmp_path)
    rt = Runtime(provider, planner)
    state = SimpleNamespace(store=store, settings=settings, agent_lifecycle=service, agent_runtime=rt, sdk_manager=rt)
    turn = asyncio.run(finish(Assistant(state), ask("修复")))
    assert len(rt.calls) == 1 and len(calls) == (0 if kind == "preflight" else 1)
    api = FastAPI()
    api.include_router(router(Assistant(state)))
    with TestClient(api) as client:
        assert client.get("/api/work-assistant/sessions/sess").json()["turns"] == [turn]
    assert turn["status"] == "failed" and turn["error"] == expected and "candidate" not in turn
    assert "private SDK" not in json.dumps(turn)
    diag = turn.get("contextDiagnostic", {})
    if kind in ("preflight", "native", "transport"):
        assert diag["stage"] == {"preflight":"preflight","native":"provider","transport":"transport"}[kind]
        assert diag["section_chars"]["context"] > 0
    else:
        assert not diag
    if kind == "preflight":
        assert (diag["exact_input_tokens"], diag["reserved_output_tokens"], diag["window_tokens"]) == (8000, 256, 8192)
    if kind == "native" and provider == "workbuddy":
        assert "window_tokens" not in diag  # The SDK reported overflow, not a token count.


@pytest.mark.parametrize("bad", [raw("shell", "x"), raw("tool", "missing"), raw("tool", "read", "[]"),
                                raw("tool", "read", '{"x":1,"x":2}'), raw("tool","read",'{"x":NaN}'),
                                raw("prepare", payload='{"edits":[]}'), raw("save"), raw("answer", text=""),
                                raw("handoff", "publish")])
def test_invalid_steps_do_not_fallback(bad):
    with pytest.raises(RuntimeContractError, match="work_assistant_invalid_result"):
        decode_result(bad)


def test_binding_change_and_cancel_reject_before_native_call():
    runtime = Runtime("codex", object())
    target = {"kind": "agent", "id": "agent-1"}
    state = SimpleNamespace(agent_runtime=runtime, sdk_manager=runtime, store=SimpleNamespace(get_agent_authoring_draft=lambda _: {"revision": 2}),
                            agent_lifecycle=SimpleNamespace(_feedback_runtime_snapshot=lambda _: dict(runtime.binding)))
    async def scenario():
        binding = await resolve_binding(state, target)
        async with work_scope(state, binding, "owner") as deadline:
            runtime.binding["authentication_binding_revision"] = 9
            with pytest.raises(RuntimeContractError, match="work_assistant_binding_changed"):
                await execute_task(state, target, binding, [], [], {}, deadline=deadline, cancelled=lambda: False)
            with pytest.raises(asyncio.CancelledError):
                await execute_task(state, target, binding, [], [], {}, deadline=deadline, cancelled=lambda: True)
        assert not runtime.calls
    asyncio.run(scenario())
