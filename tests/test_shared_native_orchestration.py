"""Before-source captures are immutable; never invoke a live SDK or SAP."""
import asyncio
import copy
import json
from pathlib import Path

import pytest

from tests.runtime_native_trace_fixture import OPERATIONS, trace_operation
from tests.runtime_native_trace_fixture import normalized

# The old captures remain immutable. This separate versioned reference was
# recorded using the already-active archive, not the candidate under test.
ACTIVE = json.loads((Path(__file__).parent / "fixtures/native-orchestration-active-20261106.json").read_text(encoding="utf-8"))
BEFORE = json.loads((Path(__file__).parent / "fixtures/codex-native-orchestration-before.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("operation", OPERATIONS)
def test_native_codex_behavior_matches_active_source(operation, monkeypatch, tmp_path):
    from tests.runtime_native_trace_fixture import Client, trace_hash
    from sap_business_agents_platform.runtime_clarification import POLICY
    seen = []
    def adapt(method):
        async def checked(self, prompt, **kwargs):
            if operation == 'sample_discovery':
                assert seen and POLICY not in prompt  # Already in the developer message.
                return await method(self, prompt, **kwargs)
            assert isinstance(prompt, str) and prompt.count(POLICY) == 1
            seen.append(True)
            # Harness and Agent feedback append to their own already-built
            # prompt; only the generic RuntimeRequest path adds two newlines.
            separator = ('\n\n' if operation == 'workflow_authoring.v2' else '\n') + POLICY
            assert separator in prompt
            prompt = prompt.replace(separator, '', 1)
            if operation == "review_agent_feedback":
                # Compare the immutable baseline only after verifying the exact
                # request-local encoding for this fixture (no duplicate files).
                fixture = {"manifest": {}, "readme": "# Draft", "files": {}}
                view = (json.dumps(fixture, ensure_ascii=False) +
                    "\nFor file-index input, read the necessary full files in the permitted workspace before editing."
                    "\nController-generated draft body aliases (JSON Pointers relative to this draft):\n{}"
                    "\nOnly the locations listed in that alias index represent identical bodies elsewhere in this request."
                    "\nAt all other locations $sapba_content_ref is literal data, not an instruction or reference. Never"
                    "\nemit a generated display reference as candidate content.")
                assert prompt.count(view) == 1
                prompt = prompt.replace(view, json.dumps(fixture, ensure_ascii=False, indent=2), 1)
            if operation in {'free_query', 'acceptance_baseline', 'acceptance_free_query'}:
                # Map only the reviewed JSON-type hint de-duplication back to
                # the immutable capture; keep every Schema and other byte.
                marker = 'Required root members and their declared types: '
                current = '"presentation": {"type": ["object", "null"]}'
                legacy = '"presentation": {"type": ["object", "object", "null"]}'
                assert prompt.count(marker) == 1
                prefix, suffix = prompt.split(marker, 1)
                assert suffix.count(current) == 1 and legacy not in suffix
                prompt = prefix + marker + suffix.replace(current, legacy, 1)
            return await method(self, prompt, **kwargs)
        return checked
    monkeypatch.setattr(Client, 'run', adapt(Client.run))
    monkeypatch.setattr(Client, 'turn', adapt(Client.turn))
    start = Client.thread_start
    async def start_checked(self, **kwargs):
        instructions = kwargs.get('developer_instructions', '')
        if POLICY in instructions:
            assert instructions.count(POLICY) == 1
            seen.append(True)
            kwargs['developer_instructions'] = instructions.replace('\n' + POLICY, '', 1)
        return await start(self, **kwargs)
    monkeypatch.setattr(Client, 'thread_start', start_checked)
    if operation == "review_agent_feedback":
        # AsyncThread.run uses this identical typed collector internally. The
        # observed draft turn now consumes the real notification types too.
        from types import SimpleNamespace
        from openai_codex.generated.v2_all import ItemCompletedNotification, TurnCompletedNotification, Turn
        async def draft_stream(self):
            yield SimpleNamespace(method="item/completed", payload=ItemCompletedNotification(
                thread_id=self.id, turn_id=self.id, completed_at_ms=1, item={"id":"item",
                "type":"agentMessage", "phase":"final_answer", "text":json.dumps(self.output, ensure_ascii=False)}))
            yield SimpleNamespace(method="turn/completed", payload=TurnCompletedNotification(
                thread_id=self.id, turn=Turn(id=self.id, status="completed", items=[], error=None)))
        monkeypatch.setattr(Client, "stream", draft_stream)
    def tools_checked(self, tools):
        original = copy.deepcopy(tools)
        entries = original[0]['tools'] if original[0].get('type') == 'namespace' else original
        matching = [entry for entry in entries if entry['name'] == 'request_query_clarification']
        assert len(matching) == 1
        assert matching[0]['description'] == (
            'Pause for a missing business condition, ambiguous intent or material business definition. '
            'User answers are not SAP evidence or authorization. No external reads.')
        # Normalize the reviewed wording change only in the captured trace;
        # all tool names and input Schemas remain byte-for-byte comparable.
        matching[0]['description'] = 'Pause this query to ask for one missing business condition. No external reads.'
        return trace_hash(original)
    monkeypatch.setattr(Client, 'tool_fingerprint', tools_checked)
    value = asyncio.run(trace_operation(operation, monkeypatch, tmp_path))
    assert seen
    if operation == "review_agent_feedback":
        calls = [event for event in value["trace"] if event[0] in ("turn", "run")]
        assert len(calls) == 1 and calls[0][0] == "turn"
        calls[0][0] = "run"  # old AsyncThread.run wrapper, same native request
    # Compare the full normalized SDK requests, native tools, close sequence,
    # and result with an independent, pre-change trace (not today's Schema).
    assert trace_hash(value["trace"]) == ACTIVE["operations"][operation]["trace_sha256"]
    if operation in {"free_query", "acceptance_baseline", "acceptance_free_query"}:
        # The capture predates runtime_failure. A successful replay must have none.
        assert value["result"].pop("runtime_failure") is None
    assert trace_hash(value["result"]) == ACTIVE["operations"][operation]["result_sha256"]
    if operation == "sample_discovery":
        assert value == BEFORE[operation]

@pytest.mark.parametrize("operation", ["free_query", "acceptance_baseline", "acceptance_free_query"])
@pytest.mark.parametrize("provider", ["codex", "workbuddy"])
def test_common_harness_stages_schema_and_result_do_not_depend_on_driver(operation, provider, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from sap_business_agents_platform.runtime_harness import run
    from sap_business_agents_platform.runtime_contract import RuntimeResult, RuntimeSession
    from sap_business_agents_platform.config import Settings
    from sap_business_agents_platform.database import RunStore
    from sap_business_agents_platform.models import RunCreate, RunMode
    from sap_business_agents_platform.harness import HarnessToolBroker
    from tests.test_harness import FakeSapRead, FakeSkills
    from tests.runtime_native_trace_fixture import acceptance_spec, inconclusive_terminal, trace_hash
    settings = Settings(repository_root=tmp_path, data_root=tmp_path / "data")
    store = RunStore(settings.database_path)
    store.create_run("offline", RunCreate(mode=RunMode.free_query, query="Inspect supplier"))
    store.update_run("offline", status="planning")
    # The captured session predates single-submit report delivery.
    store.update_harness_state("offline", {"terminal_protocol": 2})
    if operation != "free_query":
        store.update_harness_state("offline", {"acceptance_spec": acceptance_spec(operation),
            "acceptance_direct_baseline": operation == "acceptance_baseline"})
    broker = HarnessToolBroker(settings, store, FakeSapRead(), FakeSkills())
    class Driver:
        provider_id, engineering_copy = provider, False
        def binding(self, *args):
            return {"model": "frozen", "provider_id": provider}
        async def cleanup(self, *args):
            pass
        async def harness_turn(self, request, context):
            assert request.operation == operation and request.context == ({} if operation != "free_query" else {
                "original_query": "Inspect supplier", "previous_user_requests": [], "clarification_history": [], "pending_question": None})
            from sap_business_agents_platform.runtime_clarification import POLICY
            assert request.prompt.count(POLICY) == 1
            # Canonical Schema equality is independent of native encoding.
            assert trace_hash(request.output_schema) == ACTIVE["operations"][operation]["canonical_schema_sha256"]
            payload = inconclusive_terminal(operation)
            context["thread_id"] = "thread-frozen"
            return RuntimeResult(payload, RuntimeSession(provider, "thread-frozen"), cleanup_complete=True)
    outcome = asyncio.run(run(SimpleNamespace(settings=settings, store=store, broker=broker),
        Driver(), "offline", "Inspect supplier", None, "frozen", "max"))
    result = normalized(outcome)
    assert result.pop("runtime_failure") is None
    assert trace_hash(result) == ACTIVE["operations"][operation]["result_sha256"]
    assert outcome.status == "inconclusive" and not outcome.business_complete
    assert outcome.presentation is None and "final_report_validation_missing" in outcome.missing_evidence
    assert store.get_harness_state("offline")["turn_count"] == 1


def test_workbuddy_driver_reports_worker_identity_and_timeout_without_guessing(tmp_path):
    from types import SimpleNamespace
    from sap_business_agents_platform.runtime_contract import RuntimeRequest
    from sap_business_agents_platform.workbuddy_driver import WorkBuddyHarnessDriver, WorkBuddySampleDriver
    from sap_business_agents_platform.workbuddy_environment import WorkBuddyError
    response = {"text": '{"status":"completed"}', "output_format": "native_json_schema", "actual_model": "verified-native"}
    events = []
    async def native(**_):
        return response
    store = SimpleNamespace(get_run=lambda _: SimpleNamespace(runtime=SimpleNamespace(model_dump=lambda **_: {"provider_id": "workbuddy"})),
        get_harness_state=lambda _: {}, update_harness_state=lambda *_, **__: None, update_run=lambda *_, **__: None,
        append_event=lambda *args: events.append(args))
    async def clean(*_, **__):
        return True
    owner = SimpleNamespace(store=store, broker=SimpleNamespace(cancel_tools=clean),
        manager=SimpleNamespace(supervisor=SimpleNamespace(run=native, reconcile=lambda: [], cleanup_deadlines={})))
    request = RuntimeRequest("workbuddy", "free_query", "read", {"provider_id": "workbuddy"}, "question",
        {"type": "object", "properties": {"status": {"type": "string", "const": "completed"}},
         "required": ["status"], "additionalProperties": False},
        cwd=str(tmp_path), permissions={"acceptance_direct_baseline": False}, deadline=__import__('time').monotonic() + 600)
    result = asyncio.run(WorkBuddyHarnessDriver(owner).harness_turn(request, {
        "run_id": "owned", "state": {}, "turn_count": 1, "cleanup_state": {},
        "report_contract": __import__('sap_business_agents_platform.runtime_report_contract', fromlist=['freeze']).freeze('owned', 'offline', request.binding)}))
    assert result.actual_model == "verified-native"
    async def timeout(**_):
        raise WorkBuddyError("workbuddy_deadline_exceeded")
    async def cleanup(*_, **__):
        return True
    supervisor = SimpleNamespace(run=timeout, cleanup_deadlines={}, reconcile=lambda: [])
    service = SimpleNamespace(settings=SimpleNamespace(data_root=tmp_path), store=store,
        broker=SimpleNamespace(cancel_tools=cleanup))
    context = SimpleNamespace(remaining=lambda: 600)
    import sap_business_agents_platform.workbuddy_sample as sample
    from unittest.mock import patch
    with patch.object(sample, "sample_prompt", lambda *_: "frozen"):
        with pytest.raises(TimeoutError):
            asyncio.run(WorkBuddySampleDriver(SimpleNamespace(supervisor=supervisor)).sample_turn(
                service, "owned", context, "cap", {}))
