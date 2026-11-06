"""Shared, synthetic uncertainty handling. No SDK, SAP or production writes."""
import asyncio
import copy
import json
import socket
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from sap_business_agents_platform.agent_feedback_context import pending_questions, conversation_context
from sap_business_agents_platform.runtime_clarification import POLICY, reply_state
from sap_business_agents_platform.runtime_contract import RuntimeRequest
from sap_business_agents_platform.runtime_input_control import resume, InputControlError
from sap_business_agents_platform.runtime_prompts import AUTHOR_OUTPUT_SCHEMA
from tests.test_terminal_v2 import store, pause


@pytest.fixture(autouse=True)
def no_external(monkeypatch):
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("External connection forbidden"))


@pytest.mark.parametrize("provider", ["codex", "workbuddy"])
@pytest.mark.parametrize("operation", ["author_draft", "review_agent_feedback", "compose_workflow", "review_workflow",
    "repair_workflow", "review_workflow_feedback", "workflow_authoring.v2", "review_free_query_feedback",
    "revise_free_query_presentation", "analyze_role_matching", "review_role_matching_feedback"])
def test_shared_policy_preserves_contract_budget_and_permissions(provider, operation):
    schema = {"type": "object", "properties": {}, "additionalProperties": False, "required": []}
    request = RuntimeRequest(provider, operation, "test", {"provider_id": provider}, "saved facts", schema,
                             permissions={"sandbox": "read_only"}, deadline=100)
    assert request.prompt.endswith(POLICY)
    assert request.output_schema == schema and request.permissions == {"sandbox": "read_only"} and request.deadline == 100
    assert "User" not in schema and "enterprise" in request.prompt


def test_clarification_dependencies_are_bound_without_changing_probe_protocol():
    from sap_business_agents_platform.runtime_policy import ORCHESTRATION_FILES
    from sap_business_agents_platform.workbuddy_integration import INFRASTRUCTURE_FILES, PROTOCOL_FILES
    from sap_business_agents_platform.workbuddy_qualification import dependency_manifests
    affected = {"runtime_clarification.py", "agent_feedback_context.py", "database.py"}
    assert affected <= set(ORCHESTRATION_FILES) and affected <= set(INFRASTRUCTURE_FILES)
    assert not affected.intersection(PROTOCOL_FILES)
    for manifest in dependency_manifests().values():
        assert affected <= set(manifest["components"]["platform"]["files"])


def test_strict_creation_clarification_has_no_fabricated_content():
    output = dict(contract_version="author-draft/2", action="clarify", clarification={"zh": "发票的口径？", "en": "Which invoice definition?"},
                  content_zh="", content_en="", rule_notes=[])
    Draft202012Validator(AUTHOR_OUTPUT_SCHEMA).validate(output)
    for field in output:
        bad = copy.deepcopy(output); bad.pop(field)
        assert list(Draft202012Validator(AUTHOR_OUTPUT_SCHEMA).iter_errors(bad))
    def strict(schema):
        if isinstance(schema, dict):
            if schema.get("type") == "object":
                assert set(schema["required"]) == set(schema["properties"]) and schema["additionalProperties"] is False
            for value in schema.values(): strict(value)
        elif isinstance(schema, list):
            for value in schema: strict(value)
    strict(AUTHOR_OUTPUT_SCHEMA)


@pytest.mark.parametrize("status,action,disposition,expected", [
    ("queued", None, None, "processing"), ("running", None, None, "processing"),
    ("completed", "clarify", None, "needs_clarification"), ("completed", "reply", "defer", "deferred"),
    ("completed", "revise_agent", None, "confirmed"), ("failed", None, None, "pending")])
def test_received_is_not_resolved(status, action, disposition, expected):
    q = {"id": "q", "revision": 1, "scope_digest": "scope", "question": {"zh": "范围？", "en": "Scope?"}}
    turns = [{"turn": 1, "status": "completed", "decision": {"pending_clarification": q}},
             {"turn": 2, "status": status, "decision": {"reply_to_clarification_id": "q", "action": action,
                "clarification_disposition": disposition}}]
    assert reply_state(turns[1]) == expected
    projection = pending_questions(turns, 2, "scope")
    assert projection == [] if expected == "confirmed" else projection[0]["state"] == expected
    if projection:
        assert projection[0]["revision"] == 1 and projection[0]["applicable_revision"] == 2
        assert pending_questions(turns, 2, "different")[0]["state"] == "expired"
    assert q["revision"] == 1  # Projection never rewrites historical assertions.


def test_defer_query_stops_without_report_or_worker_and_is_idempotent(store):
    rid = pause(store)
    before = store.get_run("r")
    assert resume(store, "r", request_id=rid, value="不知道", sensitive={}, protector=None, disposition="defer") is None
    assert resume(store, "r", request_id=rid, value="不知道", sensitive={}, protector=None, disposition="defer") is None
    after = store.get_run("r")
    assert after.status == "inconclusive" and after.result == before.result and after.query == before.query
    assert after.error["code"] == "business_clarification_deferred"
    assert store.get_harness_state("r")["input_control"]["resolution"] == "deferred"
    with pytest.raises(InputControlError, match="conflict"):
        resume(store, "r", request_id=rid, value="changed", sensitive={}, protector=None, disposition="defer")
    with pytest.raises(InputControlError, match="closed"):
        resume(store, "r", request_id=rid, value="yes", sensitive={}, protector=None)


@pytest.mark.parametrize("block", ["cleanup", "cancel", "formal", "stale"])
def test_defer_preserves_boundaries(store, block):
    rid = pause(store)
    if block == "cleanup": store.update_harness_state("r", {"cleanup_incomplete": True})
    if block == "formal": store.update_harness_state("r", {"acceptance_spec": {}})
    if block == "cancel": store.update_run("r", cancel_requested=True)
    with pytest.raises(InputControlError):
        resume(store, "r", request_id="other" if block == "stale" else rid, value="unknown", sensitive={}, protector=None, disposition="defer")


def test_scoped_answers_survive_context_window_without_becoming_evidence(store):
    from sap_business_agents_platform.runtime_harness import clarification_context, conversation_context as query_context
    rid = pause(store)
    resume(store, "r", request_id=rid, value="only posted invoices", sensitive={}, protector=None)
    context = clarification_context(store, "r")
    assert context[0]["answer"] == "only posted invoices" and context[0]["resolution"] == "processing"
    assert context[0]["source_type"] == "user_statement_not_evidence"
    assert query_context(store, "r", baseline=True) == {}
    turns = [{"turn": 1, "kind": "initial", "status": "completed", "decision": {"clarification_history": context}}]
    turns += [{"turn": n, "kind": "feedback", "status": "completed", "decision": {}} for n in range(2, 31)]
    assert conversation_context(turns, 1, 31)[0]["decisions"][0]["answer"] == "only posted invoices"
    store.update_harness_state("r", {"clarification_history": [{"id": str(n), "resolution":"deferred", "question":"Unknown definition"} for n in range(230)]})
    assert len(query_context(store, "r", baseline=False)["clarification_history"]) == 231
    store.update_run("r", status="failed")
    assert query_context(store, "r", baseline=False)["clarification_history"][-1]["resolution"] == "pending"
    assert store.get_harness_state("r")["input_control"]["resolution"] == "processing"  # Projection, not a rewritten original answer.


@pytest.mark.parametrize("provider", ["codex", "workbuddy"])
def test_agent_defer_uses_real_queue_and_preserves_revision(tmp_path, provider):
    from tests.test_agent_authoring import _service, create, Runtime
    from tests.test_agent_feedback_session import request
    service, db, _ = _service(tmp_path)
    service.runtime = Runtime("clarify")
    draft = create(service)
    async def scenario():
        first = await service.submit_feedback(draft["draft_id"], request(draft, "Which scope?", "ask"))
        await service._feedback_tasks[first["task_id"]]
        current = service.get_draft(draft["draft_id"])
        q = current["pending_clarifications"][0]
        raw = db.get_agent_authoring_draft(draft["draft_id"])
        raw["metadata"]["runtime_snapshot"]["provider_id"] = provider
        db.save_agent_authoring_draft(raw)
        service._feedback_runtime_snapshot = lambda *_: pytest.fail("A deferred answer cannot refresh authentication")
        body = request(current, "I don't know", "defer", intent="explain", replyToClarificationId=q["id"], clarificationDisposition="defer")
        accepted = await service.submit_feedback(draft["draft_id"], body)
        assert service.get_draft(draft["draft_id"])["pending_clarifications"][0]["state"] == "processing"
        await service._feedback_tasks[accepted["task_id"]]
        repeated = await service.submit_feedback(draft["draft_id"], body)
        assert repeated["turn"] == accepted["turn"]
        final = service.get_draft(draft["draft_id"])
        assert final["revision"] == current["revision"] and final["package"] == current["package"]
        assert final["pending_clarifications"][0]["state"] == "deferred"
        assert len(service.runtime.calls) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("provider", ["codex", "workbuddy"])
def test_workflow_defer_no_model_or_mutation(tmp_path, provider):
    from tests.test_workflow_assistant import setup, payload
    from sap_business_agents_platform.workflow_assistant import state
    service, author, draft = setup(tmp_path)
    author.action = "clarify"
    async def scenario():
        service.assistant.submit(draft.draft_id, payload("ask"))
        await asyncio.gather(*service.assistant.tasks.values())
        def bind(current): state(current)["runtime_snapshot"]["provider_id"] = provider
        service.store.mutate_workflow_assistant(draft.draft_id, bind)
        original = service.store.get_workflow_draft(draft.draft_id)
        q = state(original)["rounds"][0]
        body = payload("defer", replyToClarificationId=q["clarification_id"], clarificationDisposition="defer")
        service.assistant.submit(draft.draft_id, body)
        service.assistant.submit(draft.draft_id, body)
        current = service.store.get_workflow_draft(draft.draft_id)
        assert current.workflow == original.workflow and current.revision == original.revision
        assert state(current)["rounds"][0]["clarification_resolution"] == "deferred"
        assert len(state(current)["rounds"]) == 2 and len(author.calls) == 1 and not service.assistant.tasks
    asyncio.run(scenario())


@pytest.mark.parametrize("answer", ["不知道", "I don't know", "暂无法确认"])
def test_unknown_bound_query_answer_does_not_resume(store, answer):
    rid = pause(store)
    assert resume(store, "r", request_id=rid, value=answer, sensitive={}, protector=None) is None
    assert store.get_run("r").status == "inconclusive"


def test_validated_answer_is_definition_not_evidence(store):
    from sap_business_agents_platform.runtime_input_control import finish_answer
    rid = pause(store)
    resume(store, "r", request_id=rid, value="Include credits", sensitive={}, protector=None)
    finish_answer(store, "r", report_validated=False)
    assert store.get_harness_state("r")["input_control"]["resolution"] == "processing"
    before = store.get_run("r").model_dump()
    finish_answer(store, "r", report_validated=True)
    answer = store.get_harness_state("r")["input_control"]
    assert answer["resolution"] == "confirmed" and answer["confirmation_scope"] == "this_run_definition_only"
    assert store.get_run("r").model_dump() == before


def test_creation_clarification_imports_safe_skeleton_and_question(tmp_path):
    from sap_business_agents_platform.factory import AgentDraftService
    from tests.test_agent_authoring import _service
    from tests.test_free_query_history import seed
    management, db, settings = _service(tmp_path)
    seed(db, "creation-source")
    db.update_run("creation-source", thread_id="synthetic")
    class Author:
        async def author_draft(self, **_):
            return dict(contract_version="author-draft/2", action="clarify", clarification={"zh":"发票包括什么？", "en":"What counts as an invoice?"},
                        content_zh="", content_en="", rule_notes=[])
    async def scenario():
        factory = AgentDraftService(settings, db, Author())
        management.legacy_factory = factory
        source = await factory.create_from_run("creation-source", module="FI")
        imported = management.import_source_draft(source.draft_id)
        draft = management.get_draft(imported["managed_draft_id"])
        assert draft["pending_clarifications"][0]["question"]["en"] == "What counts as an invoice?"
        assert draft["revision"] == 1 and draft["validation"]["verdict"] != "PASS"
        assert not draft["publishability"]["can_publish"]
        assert draft["package"]["rules"] is None  # No fabricated executable rule.
        assert draft["validation"]["executable"] is False
    asyncio.run(scenario())


def test_workflow_recovery_keeps_unconfirmed_question_and_cleanup_gate(tmp_path):
    from tests.test_workflow_assistant import setup
    from sap_business_agents_platform.workflow_assistant import state, clarification_scope, question_applies
    service, author, draft = setup(tmp_path)
    def seed(current):
        state(current)["rounds"] = [dict(request_id="q", status="completed", base_revision=1, clarification_id="q:c",
            clarification_resolution="processing", clarification_scope=clarification_scope(current.workflow)),
            dict(request_id="a", status="running", reply_to="q:c")]
    service.store.mutate_workflow_assistant(draft.draft_id, seed)
    service.assistant.recover()
    current = service.store.get_workflow_draft(draft.draft_id)
    q, a = state(current)["rounds"]
    assert q["status"] == "waiting_input" and q["clarification_resolution"] == "pending"
    assert a["status"] == "cleanup_pending" and not author.calls
    current.revision += 1
    current.workflow["title"] = {"zh":"新名字", "en":"New name"}
    assert question_applies(q, current)
    current.workflow["nodes"][0]["position"] = {"x": 999, "y": 333}
    assert question_applies(q, current)  # Canvas-only movement does not change the answer's scope.
    assert current.workflow["nodes"][0]["position"] == {"x": 999, "y": 333}
    current.workflow["nodes"][0]["inputs"] = {"position": "business-value"}
    assert not question_applies(q, current)  # Same-named business fields remain significant.
    current.workflow["nodes"] = []
    assert not question_applies(q, current)


def test_legacy_workflow_unknown_retains_question_without_scheduling(tmp_path):
    from tests.test_workflow_assistant import setup
    from sap_business_agents_platform.workflow_factory import WorkflowDraftError
    service, author, draft = setup(tmp_path)
    draft.status = "waiting_input"
    draft.composition["clarification_question"] = "Invoice definition?"
    service.store.save_workflow_draft(draft)
    service._schedule_composition = lambda *a, **k: pytest.fail("Cannot schedule unknown answer")
    answer = service.provide_composition_input(draft.draft_id, "不知道")
    assert answer.revision == draft.revision and answer.status == "waiting_input"
    assert answer.composition["clarification_deferred"]["resolution"] == "deferred"
    with pytest.raises(WorkflowDraftError):
        service.provide_composition_input(draft.draft_id, "unknown", disposition="defer", expected_revision=99, expected_question="other")


def test_workflow_history_does_not_trim_unresolved_questions(tmp_path):
    from tests.test_workflow_assistant import setup, payload, finished
    from sap_business_agents_platform.workflow_assistant import state, clarification_scope
    service, author, draft = setup(tmp_path)
    def seed(current):
        state(current)["rounds"] = [dict(request_id=f"old-{n}", status="completed", base_revision=1,
            intent="explain", message="Explain saved facts") for n in range(230)]
        state(current)["rounds"][-1].update(clarification_id="unresolved", question="Definition? token=redact-me",
            clarification_resolution="deferred", clarification_scope=clarification_scope(current.workflow))
    service.store.mutate_workflow_assistant(draft.draft_id, seed)
    async def scenario():
        service.assistant.submit(draft.draft_id, payload("next"))
        await finished(service.assistant)
    asyncio.run(scenario())
    history = author.calls[0]["history"]
    assert len(history) == 230
    assert history[-1]["clarification_id"] == "unresolved" and history[-1]["clarification_resolution"] == "deferred"
    assert history[-1]["owner_draft_id"] == draft.draft_id and history[-1]["question_applicable"] is True
    assert "redact-me" not in json.dumps(history)


def test_query_followup_unknown_stops_review_and_queued_answer_is_not_confirmed(tmp_path):
    from sap_business_agents_platform.models import FreeQueryFeedbackInput
    with pytest.raises(ValueError):
        FreeQueryFeedbackInput(baseIteration=1, input="yes", feedbackRequestId="f")
    assert FreeQueryFeedbackInput(baseIteration=1, input="yes").feedback_request_id is None  # Legacy request.
    from unittest.mock import AsyncMock
    from tests.test_free_query_lifecycle import coordinator, new_run
    from sap_business_agents_platform.engine import RunExecutionError
    from sap_business_agents_platform.runtime_harness import clarification_context
    owner = coordinator(tmp_path)
    owner.normalizer = SimpleNamespace(strip_text=lambda text: text.strip())
    owner.scheduler = SimpleNamespace(enqueue=AsyncMock(return_value={"job_id": "queued"}), queue_position=lambda _: 1)
    new_run(owner, "r")
    owner.store.create_free_query_session(session_id="s", run_id="r", original_query="Saved scope", runtime={})
    owner.store.create_free_query_feedback_request(feedback_request_id="f", session_id="s", base_iteration=1,
        feedback="Which invoices?", feedback_type_hint=None, locale="en")
    owner.store.update_free_query_feedback_request("f", status="waiting_input", decision={"action":"clarify", "clarification_question":"Include credits?"})
    owner.store.update_free_query_session("s", status="waiting_input")
    kwargs = dict(feedback_request_id="f", expected_question="Include credits?")
    async def scenario():
        first = await owner.provide_free_query_feedback_input("s", 1, "I don't know", **kwargs)
        assert first["status"] == "waiting_input" and owner.scheduler.enqueue.await_count == 0
        await owner.provide_free_query_feedback_input("s", 1, "I don't know", **kwargs)
        assert len(clarification_context(owner.store, "r")) == 1
        assert clarification_context(owner.store, "r")[0]["resolution"] == "deferred"
        with pytest.raises(RunExecutionError):
            await owner.provide_free_query_feedback_input("s", 1, "yes", feedback_request_id="f", expected_question="Stale?")
        await owner.provide_free_query_feedback_input("s", 1, "Include credits in this analysis", **kwargs)
        await owner.provide_free_query_feedback_input("s", 1, "Include credits in this analysis", **kwargs)
        assert owner.scheduler.enqueue.await_count == 1
        answer = owner.store.get_free_query_feedback_request("f")["decision"]["_clarifications"][-1]
        assert answer["resolution"] == "processing" and answer["source_type"] == "user_statement_not_evidence"
        with pytest.raises(RunExecutionError):
            await owner.provide_free_query_feedback_input("s", 1, "Different answer", **kwargs)
        owner.store.update_free_query_feedback_request("f", status="failed")
        owner.store.update_free_query_session("s", status="reviewing", pending_feedback_json=None)
        assert clarification_context(owner.store, "r")[-1]["resolution"] == "pending"
        assert clarification_context(owner.store, "r")[-1]["answer"] == "Include credits in this analysis"
    asyncio.run(scenario())
