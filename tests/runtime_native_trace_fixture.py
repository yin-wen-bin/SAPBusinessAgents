"""Model-free native seams for the six remaining orchestration operations."""
import asyncio
import dataclasses
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from sap_business_agents_platform.config import Settings
from sap_business_agents_platform.database import RunStore
from sap_business_agents_platform.models import RunCreate, RunMode

OPERATIONS = ("review_agent_feedback", "workflow_authoring.v2", "sample_discovery",
              "free_query", "acceptance_baseline", "acceptance_free_query")
HARNESS_OPERATIONS = OPERATIONS[3:]


def acceptance_spec(operation):
    return None if operation == "free_query" else {
        "record_fields": ["object_id"], "metric_fields": ["object_count"], "required_assessments": []}


def inconclusive_terminal(operation):
    result = {"status": "inconclusive", "intent": "read", "summary": {"zh": "证据不足", "en": "Insufficient evidence"},
        "source_complete": False, "business_complete": False, "missing_evidence": ["offline_probe"],
        "evidence_refs": [], "executed_plans": [], "presentation": None}
    if operation != "free_query":
        result["acceptance_projection"] = None
    return result


def trace_hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def normalized(value):
    if dataclasses.is_dataclass(value):
        value = dataclasses.asdict(value)
    if isinstance(value, dict):
        return {k: {"sha256": hashlib.sha256(json.dumps(v, ensure_ascii=False, sort_keys=True).encode()).hexdigest()}
                if k == "output_schema" else normalized(v) for k, v in value.items()
                if k not in {"cwd", "workspace_id", "elapsed_seconds", "base_digest"}}
    if isinstance(value, (tuple, list)):
        return [normalized(v) for v in value]
    if hasattr(value, "value"):
        return value.value
    if isinstance(value, str) and len(value) > 600:
        return {"sha256": hashlib.sha256(value.encode()).hexdigest(), "length": len(value)}
    return value


class Workspace:
    def __init__(self, repository, root):
        self.root, self.source = root, root / "source"
        self.base_commit, self.base_digest = "frozen-commit", "frozen-digest"

    def prepare(self, *_, **__):
        self.source.mkdir(parents=True, exist_ok=True)

    def _check_links_and_size(self):
        pass


class Client:
    def __init__(self, trace, output):
        self.trace, self.output, self.id = trace, output, "thread-frozen"
        self.bridge_command = None
        self.broker_transport = False
        self._client = SimpleNamespace(_sync=SimpleNamespace(request=self._request, _approval_handler=self._deny))

    def _request(self, method, params):
        assert method == "thread/start" and set(params) == {"dynamicTools"}
        self.trace.append(["native_broker", {"tool_schema_sha256": self.tool_fingerprint(params["dynamicTools"])}])
        return SimpleNamespace(thread=self)

    def tool_fingerprint(self, tools):
        return trace_hash(tools)

    @staticmethod
    def _deny(*_):
        raise AssertionError("Unexpected approval or SDK call in offline trace")

    async def __aenter__(self):
        self.trace.append(["open", {}])
        return self

    async def close(self):
        self.trace.append(["close", {}])

    async def thread_start(self, **kwargs):
        if self.bridge_command:
            assert kwargs["developer_instructions"].count(self.bridge_command) == 2
            kwargs["developer_instructions"] = kwargs["developer_instructions"].replace(
                self.bridge_command, "<run-owned-bridge-command>")
        self.trace.append(["thread_start", normalized(kwargs)])
        if self.broker_transport:
            assert self._client._sync.request("thread/start", {}).thread is self
        return self

    async def thread_resume(self, thread_id, **kwargs):
        self.trace.append(["thread_resume", {"thread_id": thread_id, **normalized(kwargs)}])
        return self

    async def run(self, prompt, **kwargs):
        self.trace.append(["run", {"prompt": normalized(prompt), **normalized(kwargs)}])
        return SimpleNamespace(final_response=json.dumps(self.output, ensure_ascii=False))

    async def turn(self, prompt, **kwargs):
        self.trace.append(["turn", {"prompt": normalized(prompt), **normalized(kwargs)}])
        return self

    async def steer(self, text):
        self.trace.append(["steer", normalized(text)])

    async def interrupt(self):
        self.trace.append(["interrupt", {}])

    async def stream(self):
        item = {"type": "agentMessage", "text": json.dumps(self.output, ensure_ascii=False)}
        root = SimpleNamespace(model_dump=lambda **_: item)
        yield SimpleNamespace(method="item/completed", payload=SimpleNamespace(item=SimpleNamespace(root=root)))
        yield SimpleNamespace(method="turn/completed", payload=SimpleNamespace(
            model_dump=lambda **_: {"turn": {"status": "completed"}}))


async def trace_operation(operation, monkeypatch, tmp_path):
    from sap_business_agents_platform import harness, runtime_execution, workflow_authoring_runtime
    from sap_business_agents_platform import codex_planner, sample_discovery
    from sap_business_agents_platform import runtime_workflow_authoring, authoring_workspace, runtime_changesets, runtime_tool_bridge
    from tests.test_agent_sample_discovery import manifest
    trace = []
    output = None
    if operation in HARNESS_OPERATIONS:
        from sap_business_agents_platform.runtime_harness_contract import terminal_schema
        from sap_business_agents_platform.runtime_strict_schema import NativeContract
        output = NativeContract(terminal_schema(acceptance_spec(operation), version=2)).encode(inconclusive_terminal(operation))
    if operation == "sample_discovery":
        output = {"suggestions": []}
    elif operation == "workflow_authoring.v2":
        output = {"action": "explain", "answer": "No changes", "question": "", "workflow_json": "null"}
    elif operation == "review_agent_feedback":
        output = {"action": "reply", "summary": {"zh": "未修改", "en": "Unchanged"},
            "manifest_json": "", "readme": "", "rules_source": "", "files_json": "", "edits_json": "",
            "required_changes": [], "clarification_json": ""}
    client = Client(trace, output)
    client.broker_transport = operation == "acceptance_baseline"
    create_bridge = runtime_tool_bridge.create
    def recorded_bridge(settings, broker, run_id, capability):
        path, instructions = create_bridge(settings, broker, run_id, capability)
        binding = json.loads(path.read_bytes())
        assert binding["run_id"] == run_id and binding["capability"] == capability
        trace.append(["shell_bridge", {"tool_schema_sha256": client.tool_fingerprint(binding["tools"])}])
        client.bridge_command = f'"{sys.executable}" -I -B "{Path(runtime_tool_bridge.__file__).resolve()}" "{path.resolve()}"'
        return path, instructions
    monkeypatch.setattr(runtime_tool_bridge, "create", recorded_bridge)
    async def probe(*_, **__):
        trace.append(["preflight", {}])
        return {"status": "passed"}
    monkeypatch.setattr(runtime_execution, "command_preflight", probe)
    monkeypatch.setattr(authoring_workspace, "AuthoringWorkspace", Workspace)
    monkeypatch.setattr(runtime_workflow_authoring, "WorkflowWorkspace", Workspace)
    monkeypatch.setattr(runtime_changesets.RuntimeChangeSets, "create", lambda *_, **__: None)
    monkeypatch.setattr(codex_planner, "_tool_authoring_codex", lambda *_, **__: client)
    monkeypatch.setattr(codex_planner, "_agent_authoring_codex", lambda *_, **__: client)
    monkeypatch.setattr(harness, "_safe_codex", lambda *_, **__: client)
    async def collect(*_, **__):
        return SimpleNamespace(final_response=json.dumps(output))
    monkeypatch.setattr(workflow_authoring_runtime, "collect_turn", collect)
    if operation == "review_agent_feedback":
        value = await codex_planner.CodexPlanner(tmp_path, "fixture-model", "max").review_agent_feedback(
            feedback="Explain without changing", locale="en", package={"manifest": {}, "readme": "# Draft", "files": {}},
            intent="explain", history=[{"user": "Original request"}])
    elif operation == "workflow_authoring.v2":
        planner = codex_planner.CodexPlanner(tmp_path, "fixture-model", "max")
        value = await workflow_authoring_runtime.run(planner, workflow={"id": "frozen", "nodes": []}, message="Explain",
            intent="explain", execution_mode="full_access", history=[], catalog={}, references=[],
            emit=lambda *_: None, cleanup_state={})
    else:
        settings = Settings(repository_root=tmp_path, data_root=tmp_path / "data")
        store = RunStore(settings.database_path)
        store.create_run("offline", RunCreate(mode=RunMode.free_query, query="Inspect supplier"), runtime={
            "sdk_id": "codex", "provider_id": "codex", "configuration_digest": "fixture-digest",
            "model": "gpt-5.6-sol", "reasoning_effort": "max"})
        store.update_run("offline", status="planning")
        from tests.test_harness import FakeSapRead, FakeSkills
        broker = harness.HarnessToolBroker(settings, store, FakeSapRead(), FakeSkills())
        if operation == "sample_discovery":
            value = await sample_discovery.SampleDiscoveryService(settings, store, broker).discover(
                "offline", manifest(), {"company_code": "1710"}, revision=2)
        else:
            assert client.broker_transport == (operation == "acceptance_baseline")
            # Replay the persisted pre-delivery session represented by the immutable trace.
            store.update_harness_state("offline", {"terminal_protocol": 2})
            if operation != "free_query":
                store.update_harness_state("offline", {"acceptance_spec": {
                    "record_fields": ["object_id"], "metric_fields": ["object_count"], "required_assessments": []},
                    "acceptance_direct_baseline": operation == "acceptance_baseline"})
            value = await harness.CodexHarnessController(settings, store, broker).run(
                "offline", "Inspect supplier", None, "fixture-model", "max")
    return {"trace": trace, "result": normalized(value)}
