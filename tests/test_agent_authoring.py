from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from sap_business_agents_platform.agent_authoring import apply_package_edits, package_changes
from sap_business_agents_platform.agent_lifecycle import AgentLifecycleError, AgentLifecycleService
from sap_business_agents_platform.config import Settings
from sap_business_agents_platform.database import RunStore
from sap_business_agents_platform.manifests import AgentRepository
from sap_business_agents_platform.models import AgentAuthoringCreate, AgentDraftUpdate, AgentFeedbackRequest, AgentPublishRequest, RunStatus


def _service(tmp_path):
    settings = Settings(repository_root=tmp_path, data_root=tmp_path / ".local-data", draft_root=tmp_path / ".prototype" / "authoring")
    store = RunStore(settings.database_path)
    service = AgentLifecycleService(settings, store, AgentRepository(tmp_path / "agents"), SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
    return service, store, settings


class Runtime:
    def __init__(self, action="clarify", mutate=None, delay=0):
        self.action, self.mutate, self.delay = action, mutate, delay
        self.calls = []
        self.bindings = []

    def snapshot(self):
        return {"provider_id": "codex", "model": "gpt-5.6-sol"}

    @contextmanager
    def pin(self, provider, model):
        self.bindings.append((provider, model))
        yield

    def supports(self, capability):
        return True

    async def review_agent_feedback(self, **kwargs):
        self.calls.append(kwargs)
        await asyncio.sleep(self.delay)
        result = {"action": self.action, "summary": {"zh": "请确认范围", "en": "Confirm the scope"}, "thread_id": "isolated-thread"}
        if self.action == "revise_agent":
            package = copy.deepcopy(kwargs["package"])
            if self.mutate:
                self.mutate(package)
            result["package"] = package
        return result


def create(service):
    draft = asyncio.run(service.create(AgentAuthoringCreate(source="blank", agentId="author-test", module="SD")))
    return service.set_technical_id(draft["draft_id"], SimpleNamespace(expected_revision=1, agent_id=draft["agent_id"]))


def feedback_payload(draft, text="请说明并调整", request="req-1"):
    return AgentFeedbackRequest(baseTurn=max((item["turn"] for item in draft["conversation"]), default=0), baseRevision=draft["revision"], feedback=text, requestId=request)


def test_trial_reports_the_specific_missing_business_output_contract(tmp_path):
    service, _, _ = _service(tmp_path)
    draft = create(service)
    service.validate = lambda *_args, **_kwargs: {
        "status": "invalid",
        "metadata": {
            "static_checks": {
                "errors": [
                    {
                        "code": "agent_business_output_contract_missing",
                        "message": "Business output missing.",
                    }
                ]
            }
        },
    }
    with pytest.raises(AgentLifecycleError) as failure:
        asyncio.run(
            service.live_validate(
                draft["draft_id"],
                expected_revision=draft["revision"],
                input_value={},
            )
        )
    assert failure.value.code == "agent_business_output_contract_missing"


def test_runtime_optional_input_dependency_is_rejected_before_revision(tmp_path):
    service, _, _ = _service(tmp_path)
    draft = create(service)
    def mutate(package):
        execution = package["manifest"]["execution"]
        execution["inputSchema"]["properties"]["optional_filter"] = {
            "type": "string", "title": {"zh": "可选筛选", "en": "Optional filter"}}
        execution["steps"][0].setdefault("request", {})["optional_probe"] = "{{input.optional_filter}}"
    service.runtime = Runtime("revise_agent", mutate)
    _, result = asyncio.run(send_and_wait(service, draft, feedback_payload(draft)))
    assert result["revision"] == draft["revision"]
    failure = result["conversation"][-1]
    assert failure["status"] == "failed"
    assert failure["decision"]["validation_issues"][0]["code"] == "agent_optional_input_unguarded"


def test_feedback_binds_authoring_broker_to_request_and_closes_it(tmp_path):
    service, _, _ = _service(tmp_path)
    draft = create(service)
    service.runtime = Runtime("reply")

    class Broker:
        settings = SimpleNamespace(internal_api_url="http://127.0.0.1:8765", repository_root=tmp_path)

        def __init__(self):
            self.opened = None
            self.closed = None

        def open_authoring_session(self, *args):
            self.opened = args
            service.store.append_agent_operation_tool_event(args[0], args[1],
                {"tool": "tool_catalog_search", "status": "completed", "code": None})
            return "opaque-capability"

        def close_authoring_session(self, operation_id):
            self.closed = operation_id

    broker = Broker()
    service.authoring_tool_broker = broker
    submitted, result = asyncio.run(send_and_wait(
        service, draft, feedback_payload(draft, "请核对 T811C-CYCLE 中英文标签")
    ))
    assert result["conversation"][-1]["status"] == "completed"
    assert broker.opened[0] == draft["draft_id"]
    assert broker.opened[5] == (("T811C", "CYCLE"),)
    assert broker.closed == submitted["task_id"]
    passed = service.runtime.calls[-1]["tool_session"]
    assert passed["operation_id"] == submitted["task_id"]
    assert passed["capability"] == "opaque-capability"
    operation = service.store.get_agent_operation_by_id(draft["draft_id"], submitted["task_id"])
    assert operation["detail"]["tool_events"][0]["tool"] == "tool_catalog_search"


async def send_and_wait(service, draft, payload):
    submitted = await service.submit_feedback(draft["draft_id"], payload)
    await service._feedback_tasks[submitted["task_id"]]
    return submitted, service.get_draft(draft["draft_id"])


def test_new_codex_turn_pins_tool_policy_without_changing_past_turns(tmp_path):
    service, _, _ = _service(tmp_path)
    draft = create(service)
    service.runtime = Runtime('reply')
    before = copy.deepcopy(draft['conversation'])
    _, result = asyncio.run(send_and_wait(service, draft, feedback_payload(draft)))
    policy = {'version': 2, 'mode': 'full_access'}
    assert service.runtime.calls[-1]['tool_policy'] == policy
    assert result['conversation'][-1]['decision']['authoring_policy'] == policy
    assert result['conversation'][:-1] == before


def test_explanation_feedback_is_tool_free_context_bound_and_does_not_create_revision(tmp_path):
    service, store, _ = _service(tmp_path)
    service.runtime = Runtime("reply")
    draft = create(service)
    store.save_agent_validation_attempt(
        draft_id=draft["draft_id"], run_id="run-123", revision=draft["revision"],
        report={"status": "failed", "verdict": "FAIL", "input": {"secret": "hidden"}},
        report_digest=None,
    )
    payload = AgentFeedbackRequest(
        baseTurn=max(item["turn"] for item in draft["conversation"]),
        baseRevision=draft["revision"],
        feedback="Explain the trial result without changing the Agent.",
        requestId="explain-1",
        intent="explain",
        step="trial",
        runId="run-123",
    )

    submitted, result = asyncio.run(send_and_wait(service, draft, payload))

    assert submitted["status"] == "queued"
    assert result["revision"] == draft["revision"]
    assert result["conversation"][-1]["decision"]["intent"] == "explain"
    call = service.runtime.calls[-1]
    assert call["intent"] == "explain"
    assert call["feedback_context"] == {
        "step": "trial", "run_id": "run-123",
        "run_evidence": {"status": "failed", "verdict": "FAIL"},
    }
    assert call["thread_id"] is None
    assert "tool_policy" not in call


def test_explanation_feedback_rejects_a_runtime_revision(tmp_path):
    service, _, _ = _service(tmp_path)
    service.runtime = Runtime(
        "revise_agent",
        lambda package: package["manifest"]["title"].update(en="Unexpected change"),
    )
    draft = create(service)
    payload = AgentFeedbackRequest(
        baseTurn=max(item["turn"] for item in draft["conversation"]),
        baseRevision=draft["revision"],
        feedback="Explain this definition.",
        requestId="explain-write-1",
        intent="explain",
        step="logic",
    )

    _, result = asyncio.run(send_and_wait(service, draft, payload))

    assert result["revision"] == draft["revision"]
    assert result["package"] == draft["package"]
    assert result["conversation"][-1]["status"] == "failed"
    assert result["conversation"][-1]["decision"]["error_code"] == "agent_explanation_write_rejected"


def test_feedback_context_rejects_records_from_another_draft(tmp_path):
    service, store, _ = _service(tmp_path)
    draft = create(service)
    other = asyncio.run(
        service.create(AgentAuthoringCreate(source="blank", agentId="other-author-test", module="SD"))
    )
    store.save_agent_validation_attempt(
        draft_id=other["draft_id"], run_id="other-run", revision=other["revision"],
        report={"status": "completed", "verdict": "PASS"}, report_digest=None,
    )
    payload = AgentFeedbackRequest(
        baseTurn=max(item["turn"] for item in draft["conversation"]),
        baseRevision=draft["revision"], feedback="Explain this run.",
        requestId="foreign-context", intent="explain", runId="other-run",
    )

    with pytest.raises(AgentLifecycleError) as invalid:
        asyncio.run(service.submit_feedback(draft["draft_id"], payload))

    assert invalid.value.code == "agent_feedback_context_invalid"
    assert store.get_agent_operation(draft["draft_id"]) is None


def test_feedback_operation_persists_public_progress_phases(tmp_path):
    service, store, _ = _service(tmp_path)
    draft = create(service)

    class BlockingRuntime(Runtime):
        def __init__(self):
            super().__init__("reply")
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def review_agent_feedback(self, **kwargs):
            self.calls.append(kwargs)
            self.started.set()
            await self.release.wait()
            return {"action": "reply", "summary": {"zh": "已完成", "en": "Done"}, "thread_id": "progress-thread"}

    async def scenario():
        runtime = BlockingRuntime()
        service.runtime = runtime
        submitted = await service.submit_feedback(draft["draft_id"], feedback_payload(draft))
        queued = store.get_agent_operation_by_id(draft["draft_id"], submitted["task_id"])
        assert queued["detail"] == {
            "turn": submitted["turn"], "phase": "queued", "completed_units": 0,
            "total_units": 4, "timeout_seconds": 3600.0,
        }
        await runtime.started.wait()
        running = store.get_agent_operation_by_id(draft["draft_id"], submitted["task_id"])
        assert running["detail"]["phase"] == "generating_revision"
        assert running["detail"]["completed_units"] == 1
        assert running["detail"]["started_at"]
        assert running["detail"]["deadline_at"]
        assert "feedback" not in running["detail"]
        runtime.release.set()
        await service._feedback_tasks[submitted["task_id"]]
        completed = store.get_agent_operation_by_id(draft["draft_id"], submitted["task_id"])
        assert completed["status"] == "completed"
        assert completed["detail"]["phase"] == "completed"
        assert completed["detail"]["completed_units"] == completed["detail"]["total_units"] == 4

    asyncio.run(scenario())


def test_diff_preserves_values_text_binary_and_stable_step_identity():
    before = {"manifest": {"workflow": [{"id": "a", "title": "old"}, {"id": "b"}], "zero": None}, "readme": "first\nold\n", "rules": None, "binary_files": {"image.bin": "YQ=="}}
    after = {"manifest": {"workflow": [{"id": "b"}, {"id": "a", "title": "new"}], "new": ""}, "readme": "first\nnew\n", "rules": "def evaluate(): pass", "binary_files": {"image.bin": "Yg=="}}
    changes = package_changes(before, after)
    keyed = {item["path"]: item for item in changes}
    assert keyed["/manifest/workflow/@a/title"]["before"] == "old"
    assert keyed["/manifest/workflow"]["change"] == "reordered"
    assert keyed["/manifest/zero"]["before_exists"] and not keyed["/manifest/zero"]["after_exists"]
    assert keyed["/manifest/new"]["after"] == ""
    assert "-old" in keyed["/readme"]["unified_diff"] and "+new" in keyed["/readme"]["unified_diff"]
    assert keyed["/binary_files/image.bin"]["before"]["byte_count"] == 1
    assert "YQ==" not in json.dumps(changes)


def test_complete_undo_removes_rules_and_files_and_writes_single_turn(tmp_path):
    service, store, _ = _service(tmp_path)
    draft = create(service)
    revised = service.update(draft["draft_id"], AgentDraftUpdate(expectedRevision=1, manifest=draft["package"]["manifest"], readme="Changed", rules="def evaluate(inputs): return {}"))
    restored = service.undo(draft["draft_id"], expected_revision=2, target_revision=1)
    assert restored["revision"] == 3
    assert restored["package"] == draft["package"]
    assert not (Path(restored["path"]) / "rules.py").exists()
    assert len(restored["conversation"]) == len(revised["conversation"]) + 1
    assert restored["conversation"][-1]["kind"] == "undo"
    assert service.get_diff(draft["draft_id"], 1, 3)["changes"] == []
    assert store.get_agent_authoring_revision(draft["draft_id"], 2)["package"]["rules"]


def test_failed_database_save_restores_entire_package(tmp_path, monkeypatch):
    service, store, _ = _service(tmp_path)
    draft = create(service)
    original = (Path(draft["path"]) / "README.md").read_bytes()
    monkeypatch.setattr(store, "save_agent_authoring_draft", lambda *a, **kw: (_ for _ in ()).throw(ValueError("agent_draft_conflict")))
    with pytest.raises(ValueError):
        service.update(draft["draft_id"], AgentDraftUpdate(expectedRevision=1, manifest=draft["package"]["manifest"], readme="new", rules=""))
    assert (Path(draft["path"]) / "README.md").read_bytes() == original
    assert store.get_agent_authoring_draft(draft["draft_id"])["revision"] == 1
    assert store.get_agent_operation(draft["draft_id"]) is None


@pytest.mark.parametrize("action", ["clarify", "reply", "revise_agent"])
def test_feedback_without_actual_change_keeps_revision_and_bound_model(tmp_path, action):
    service, store, _ = _service(tmp_path)
    service.runtime = Runtime(action)
    draft = create(service)
    submitted, result = asyncio.run(send_and_wait(service, draft, feedback_payload(draft)))
    assert result["revision"] == 1
    assert result["conversation"][-1]["decision"]["action"] == action
    assert result["conversation"][-1]["user_message"] == "请说明并调整"
    assert service.runtime.bindings == [("codex", "gpt-5.6-sol")]
    assert store.get_agent_operation(draft["draft_id"]) is None
    # Request retries return the original result, rather than append another turn.
    duplicate = asyncio.run(service.submit_feedback(draft["draft_id"], feedback_payload(draft)))
    assert duplicate["turn"] == submitted["turn"]
    assert len(service.runtime.calls) == 1


def test_clarification_then_revision_preserves_history_and_only_one_new_turn(tmp_path):
    service, _, _ = _service(tmp_path)
    service.runtime = Runtime()
    draft = create(service)
    _, clarified = asyncio.run(send_and_wait(service, draft, feedback_payload(draft)))
    service.runtime.action = "revise_agent"
    service.runtime.mutate = lambda package: package["manifest"]["title"].update(zh="更新后的名称")
    submitted, result = asyncio.run(send_and_wait(service, clarified, feedback_payload(clarified, "是的，请修改", "req-2")))
    assert result["revision"] == 2
    assert result["package"]["manifest"]["title"]["zh"] == "更新后的名称"
    assert len(result["conversation"]) == len(clarified["conversation"]) + 1
    assert service.runtime.calls[-1]["history"][-1]["action"] == "clarify"
    duplicate = asyncio.run(service.submit_feedback(draft["draft_id"], feedback_payload(clarified, "是的，请修改", "req-2")))
    assert duplicate["task_id"] == submitted["task_id"]


def test_first_feedback_allows_zero_turn_on_version_draft(tmp_path):
    service, store, _ = _service(tmp_path)
    service.runtime = Runtime()
    draft = create(service)
    with store._connect() as connection:
        connection.execute("DELETE FROM agent_conversation_turns WHERE draft_id = ?", (draft["draft_id"],))
    draft = service.get_draft(draft["draft_id"])
    _, result = asyncio.run(send_and_wait(service, draft, feedback_payload(draft)))
    assert result["conversation"][0]["turn"] == 1


@pytest.mark.parametrize("failure", ["timeout", "cancel", "invalid"])
def test_failed_feedback_keeps_original_draft_and_sanitizes_errors(tmp_path, failure):
    service, store, _ = _service(tmp_path)
    service.runtime = Runtime("bogus" if failure == "invalid" else "reply", delay=1 if failure != "invalid" else 0)
    service.feedback_timeout_seconds = 0.001 if failure == "timeout" else 180
    draft = create(service)

    async def scenario():
        task = await service.submit_feedback(draft["draft_id"], feedback_payload(draft))
        if failure == "cancel":
            await asyncio.sleep(0)
            await service.cancel_feedback(draft["draft_id"], task["turn"])
        elif task["task_id"] in service._feedback_tasks:
            await service._feedback_tasks[task["task_id"]]
    asyncio.run(scenario())
    result = service.get_draft(draft["draft_id"])
    assert result["revision"] == 1 and result["package"] == draft["package"]
    assert result["conversation"][-1]["status"] in {"failed", "cancelled"}
    assert store.get_agent_operation(draft["draft_id"]) is None


def test_concurrent_authoring_blocks_update_undo_validate_and_publish(tmp_path):
    service, _, _ = _service(tmp_path)
    service.runtime = Runtime(delay=1)
    draft = create(service)

    async def scenario():
        task = await service.submit_feedback(draft["draft_id"], feedback_payload(draft))
        for callback in (
            lambda: service.update(draft["draft_id"], AgentDraftUpdate(expectedRevision=1, manifest=draft["package"]["manifest"])),
            lambda: service.undo(draft["draft_id"], expected_revision=1, target_revision=1),
            lambda: service.validate(draft["draft_id"]),
            lambda: service.publish(draft["draft_id"], SimpleNamespace(expected_revision=1)),
        ):
            with pytest.raises(AgentLifecycleError) as error:
                callback()
            assert error.value.code == "agent_draft_operation_active"
        await asyncio.sleep(0)
        await service.cancel_feedback(draft["draft_id"], task["turn"])
    asyncio.run(scenario())


def test_trial_success_cannot_fabricate_formal_acceptance_and_secrets_not_saved(tmp_path, monkeypatch):
    service, store, _ = _service(tmp_path)
    draft = create(service)
    calls = []

    async def submit(manifest, inputs, **kwargs):
        calls.append((manifest, inputs, kwargs))
        return "run_trial"

    def descriptor(value, *, domain):
        return {"algorithm": "HMAC-SHA-256", "key_id": "test", "domain": domain, "digest": hashlib.sha256(("test-only-key:" + value).encode()).hexdigest()}
    service.coordinator = SimpleNamespace(submit_agent_snapshot=submit, secret_protector=SimpleNamespace(hmac_descriptor=descriptor))
    trial = asyncio.run(service.live_validate(draft["draft_id"], expected_revision=1, input_value={}, sensitive_inputs={"receipt_reference": "SECRET"}, request_id="trial-1"))
    assert calls[0][2]["sensitive_inputs"]["receipt_reference"] == "SECRET"
    assert "SECRET" not in json.dumps(store.get_agent_authoring_draft(draft["draft_id"]))
    run = SimpleNamespace(status=RunStatus.completed, completed_at=utc, error=None, result=SimpleNamespace(
        tool_calls=[], workflow_output={"business_status": "inconclusive", "source_complete": True, "evidence_complete": True}, errors=[],
        completeness=SimpleNamespace(source_complete=True, business_complete=True),
        rule_results=[{"business_report": {"headline": {"zh": "业务检查完成", "en": "Business check completed"}, "metrics": [{"id": "record_count", "value": 0}]}}],
        presentation={"blocks": [{"type": "metrics", "metrics": [{"id": "record_count", "value": "0"}]}]},
    ))
    monkeypatch.setattr(store, "get_run", lambda _: run)
    report = service.validation_report(draft["draft_id"])
    assert report["trial"]["verdict"] == "PASS"
    assert "fixedAgentComparison" not in report["trial"]
    assert report["acceptance"]["verdict"] == "NOT_TESTED"
    assert report["publishability"]["can_publish"] is False
    assert store.get_agent_operation(draft["draft_id"]) is None
    with pytest.raises(AgentLifecycleError) as error:
        service.publish(draft["draft_id"], AgentPublishRequest(expectedRevision=1, targetVersion="0.1.0", requestId="test-publish"))
    assert error.value.code == "agent_validation_pass_required"
    duplicate = asyncio.run(service.live_validate(draft["draft_id"], expected_revision=1, input_value={}, sensitive_inputs={"receipt_reference": "SECRET"}, request_id="trial-1"))
    assert duplicate["run_id"] == trial["run_id"] and len(calls) == 1
    with pytest.raises(AgentLifecycleError) as conflict:
        asyncio.run(service.live_validate(draft["draft_id"], expected_revision=1, input_value={}, sensitive_inputs={"receipt_reference": "DIFFERENT"}, request_id="trial-1"))
    assert conflict.value.code == "agent_request_conflict"


def test_completed_trial_without_public_business_result_fails(tmp_path, monkeypatch):
    service, store, _ = _service(tmp_path)
    draft = create(service)

    async def submit(*_args, **_kwargs):
        return "run_without_business_output"

    service.coordinator = SimpleNamespace(submit_agent_snapshot=submit, secret_protector=None)
    asyncio.run(service.live_validate(draft["draft_id"], expected_revision=1, input_value={}))
    run = SimpleNamespace(
        status=RunStatus.completed, completed_at=utc, error=None,
        result=SimpleNamespace(
            tool_calls=[], workflow_output={"business_status": "inconclusive", "source_complete": True, "evidence_complete": True},
            errors=[], completeness=SimpleNamespace(source_complete=True, business_complete=True),
            rule_results=[{"rule_id": "evidence_completeness", "source_complete": True}],
            presentation={"blocks": [{"type": "text", "text": {"zh": "查询已经结束。", "en": "Query completed."}}]},
        ),
    )
    monkeypatch.setattr(store, "get_run", lambda _: run)
    report = service.validation_report(draft["draft_id"])["trial"]
    assert report["verdict"] == "FAIL"
    assert report["business_output_available"] is False
    assert report["business_record_count"] == 0
    assert report["business_output_issues"][0]["code"] == "agent_trial_business_output_missing"


utc = "2026-09-09T00:00:00Z"


def test_auto_discover_defaults_are_not_pretended_live_samples(tmp_path):
    service, _, _ = _service(tmp_path)
    draft = create(service)
    with pytest.raises(AgentLifecycleError) as error:
        asyncio.run(service.live_validate(draft["draft_id"], input_value={}, auto_discover=True))
    assert error.value.code == "agent_sample_confirmation_required"


def test_sensitive_trial_without_protector_fails_before_run_creation(tmp_path):
    service, store, _ = _service(tmp_path)
    draft = create(service)
    with pytest.raises(AgentLifecycleError) as error:
        asyncio.run(service.live_validate(draft["draft_id"], input_value={}, sensitive_inputs={"receipt_reference": "secret"}))
    assert error.value.code == "agent_secure_input_unsupported"
    assert store.get_agent_operation(draft["draft_id"]) is None


@pytest.mark.parametrize("executable", [None, False, True])
def test_external_formal_report_requires_explicit_execution_approval(tmp_path, executable):
    from sap_business_agents_platform.acceptance import agent_execution_digest, canonical_hash
    from tests.test_acceptance_contract import sample_manifest, sample_result
    from sap_business_agents_platform.models import RunCreate, RunResult, RunMode
    service, store, _ = _service(tmp_path)
    draft = create(service)
    manifest = copy.deepcopy(draft["package"]["manifest"])
    manifest["owner"] = "SD-O2C"
    manifest["sapModules"] = ["SD-SLS"]
    manifest["workflow"][0]["operations"] = {
        "zh": ["根据结构化输入执行本地确定性规则并输出完整性状态。"],
        "en": ["Run the local deterministic rule over structured input and emit completeness status."],
    }
    manifest["execution"].update(sample_manifest()["execution"])
    for key in manifest["execution"]["outputSchema"]["properties"]:
        manifest["execution"]["outputMapping"][key] = "{{steps." + manifest["execution"]["steps"][0]["id"] + ".output." + key + "}}"
    draft = service.update(
        draft["draft_id"],
        AgentDraftUpdate(expectedRevision=draft["revision"], manifest=manifest),
    )
    report = {"verdict": "PASS", "execution_digest": agent_execution_digest(draft["package"]["manifest"], None), "fixedAgentComparison": "MATCH", "freeQueryComparison": "MATCH", "acceptanceMode": "three_stage", "executable": executable, "blockingLimitations": []}
    row = store.get_agent_authoring_draft(draft["draft_id"])
    store.create_run("trial-contract", RunCreate(mode=RunMode.agent, agentId=draft["agent_id"]))
    store.update_run("trial-contract", result_json=RunResult(run_id="trial-contract", mode=RunMode.agent, **sample_result()).model_dump(mode="json"), status="completed")
    trial_binding = {
        "run_id": "trial-contract",
        "agent_id": draft["agent_id"],
        "revision": draft["revision"],
        "execution_digest": report["execution_digest"],
        "acceptance_contract_digest": canonical_hash(
            draft["package"]["manifest"]["execution"]["acceptance"]
        ),
    }
    row["metadata"]["trial"] = copy.deepcopy(trial_binding)
    row["metadata"]["effective_trial"] = copy.deepcopy(trial_binding)
    row["validation"] = report
    store.save_agent_authoring_draft(row)
    result = service.validation_report(draft["draft_id"])
    assert result["publishability"]["can_publish"] is (executable is True)


def test_package_unsafe_paths_rejected_before_write(tmp_path):
    service, _, _ = _service(tmp_path)
    draft = create(service)
    for name in ("../outside.txt", "agent.json", "rules.py", "versions/0.1.0/x", "C:/outside"):
        bad = copy.deepcopy(draft["package"])
        bad["files"][name] = "unsafe"
        with pytest.raises(AgentLifecycleError):
            service._validate_package_paths(bad)


def test_cancel_before_worker_starts_releases_operation(tmp_path):
    service, store, _ = _service(tmp_path)
    service.runtime = Runtime(delay=5)
    draft = create(service)

    async def scenario():
        task = await service.submit_feedback(draft["draft_id"], feedback_payload(draft))
        await service.cancel_feedback(draft["draft_id"], task["turn"])
    asyncio.run(scenario())
    assert store.get_agent_operation(draft["draft_id"]) is None
    assert service.get_draft(draft["draft_id"])["conversation"][-1]["status"] == "cancelled"
    assert service.runtime.calls == []


def test_cancel_is_persisted_before_stubborn_runtime_returns_revision(tmp_path):
    service, store, _ = _service(tmp_path)
    entered = asyncio.Event()
    observed_statuses = []

    class StubbornRuntime(Runtime):
        async def review_agent_feedback(self, **kwargs):
            entered.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                observed_statuses.append(store.get_agent_operation(draft["draft_id"])["status"])
            return {"action": "revise_agent", "summary": {"zh": "修改标题", "en": "Rename"}, "edits": [{"op": "replace", "path": "/manifest/title/zh", "value": "不应保存"}]}

    service.runtime = StubbornRuntime()
    draft = create(service)

    async def scenario():
        submitted = await service.submit_feedback(draft["draft_id"], feedback_payload(draft))
        await entered.wait()
        await service.cancel_feedback(draft["draft_id"], submitted["turn"])
        return submitted

    submitted = asyncio.run(scenario())
    result = service.get_draft(draft["draft_id"])
    assert observed_statuses == ["cancelling"]
    assert result["revision"] == 1 and result["package"] == draft["package"]
    assert result["conversation"][-1]["status"] == "cancelled"
    assert result["conversation"][-1]["result_revision"] is None
    assert store.get_agent_operation(draft["draft_id"]) is None
    assert store.get_agent_operation_by_id(draft["draft_id"], submitted["task_id"])["status"] == "cancelled"


def test_cancel_completed_feedback_is_read_only(tmp_path):
    service, store, _ = _service(tmp_path)
    service.runtime = Runtime("reply")
    draft = create(service)
    submitted, result = asyncio.run(send_and_wait(service, draft, feedback_payload(draft)))
    operation = store.get_agent_operation_by_id(draft["draft_id"], submitted["task_id"])
    asyncio.run(service.cancel_feedback(draft["draft_id"], submitted["turn"]))
    assert service.get_draft(draft["draft_id"])["conversation"] == result["conversation"]
    assert store.get_agent_operation_by_id(draft["draft_id"], submitted["task_id"]) == operation


def test_stop_finalizes_feedback_cancelled_before_worker_starts(tmp_path):
    service, store, _ = _service(tmp_path)
    service.runtime = Runtime(delay=5)
    draft = create(service)

    async def scenario():
        await service.submit_feedback(draft["draft_id"], feedback_payload(draft))
        await service.stop()

    asyncio.run(scenario())
    assert store.get_agent_operation(draft["draft_id"]) is None
    assert service.get_draft(draft["draft_id"])["conversation"][-1]["status"] == "cancelled"
    assert service.runtime.calls == []


def test_private_source_material_is_not_sent_or_destroyed(tmp_path):
    service, store, _ = _service(tmp_path)
    service.runtime = Runtime("revise_agent", mutate=lambda package: package["manifest"]["title"].update(zh="新标题"))
    draft = create(service)
    op = service._reserve_operation(draft["draft_id"], 1, "edit")
    package = copy.deepcopy(draft["package"])
    package["files"]["docs/private.json"] = "PRIVATE_SOURCE"
    package["binary_files"] = {"attachment.bin": "YQ=="}
    service._apply_package(draft["draft_id"], 1, package, kind="manual_edit", operation_id=op["operation_id"])
    service._finish_operation(draft["draft_id"], op["operation_id"])
    row = store.get_agent_authoring_draft(draft["draft_id"])
    row["metadata"]["private_source_files"] = ["docs/private.json", "attachment.bin"]
    store.save_agent_authoring_draft(row)
    draft = service.get_draft(draft["draft_id"])
    _, result = asyncio.run(send_and_wait(service, draft, feedback_payload(draft)))
    assert "PRIVATE_SOURCE" not in json.dumps(service.runtime.calls)
    assert "binary_files" not in service.runtime.calls[0]["package"]
    assert result["package"]["files"]["docs/private.json"] == "PRIVATE_SOURCE"
    assert result["package"]["binary_files"] == {"attachment.bin": "YQ=="}


@pytest.mark.parametrize("mutation", [
    lambda package: package["manifest"].update(module="FI"),
    lambda package: package["manifest"].update(slug="different-id"),
    lambda package: package.update(rules="import os\ndef evaluate(inputs): return os.environ"),
    lambda package: package["files"].update({"../secret": "bad"}),
])
def test_invalid_runtime_package_never_changes_draft(tmp_path, mutation):
    service, _, _ = _service(tmp_path)
    service.runtime = Runtime("revise_agent", mutate=mutation)
    draft = create(service)
    _, result = asyncio.run(send_and_wait(service, draft, feedback_payload(draft)))
    assert result["revision"] == 1
    assert result["package"] == draft["package"]
    assert result["conversation"][-1]["status"] == "failed"


@pytest.mark.parametrize("metadata", ["unavailable", "missing_local_catalog", "catalog_estimate"])
def test_planner_large_complete_inline_request_without_known_window_and_explicit_model(tmp_path, monkeypatch, metadata):
    from contextlib import asynccontextmanager
    from sap_business_agents_platform.codex_planner import CodexPlanner
    planner = CodexPlanner(tmp_path, "gpt-5.6-sol")
    turns = []
    @asynccontextmanager
    async def session(**options):
        assert options["workspace"] is None and options["tool_session"] is None
        yield {}
    async def send(_session, prompt, **options):
        assert options["workspace"] is None
        turns.append(prompt)
        return {"action": "reply", "summary": {"en": "saved", "zh": "说明"}}, None
    monkeypatch.setattr(planner._driver, "feedback_session", session)
    monkeypatch.setattr(planner._driver, "feedback_turn", send)
    def measure(*args, **options):
        if metadata == "missing_local_catalog":
            raise FileNotFoundError()
        return {"source": "bundled_catalog", "window_tokens": 1000, "estimated_input_tokens": 999999}
    if metadata != "unavailable":
        monkeypatch.setattr(planner._driver, "feedback_request_capacity", measure, raising=False)
    body = "x" * 300_001 + "MANDATORY_RULE_AT_END"
    decision = asyncio.run(planner.review_agent_feedback(feedback="Explain", locale="en",
        intent="explain", package={"manifest": {"example":{"$sapba_content_ref":"/not-an-alias"}},
                                   "rules": body, "files": {"src/rules.py": body}}))
    assert decision["action"] == "reply" and len(turns) == 1
    assert turns[0].count(body) == 1 and "src/rules.py" in turns[0]
    index = turns[0].split("Controller-generated draft body aliases (JSON Pointers relative to this draft):\n", 1)[1].splitlines()[0]
    assert json.loads(index) == {"/files/src~1rules.py": "/rules"}
    assert "/not-an-alias" in turns[0]
    planner.model = None
    with pytest.raises(ValueError, match="agent_runtime_binding_missing"):
        asyncio.run(planner.review_agent_feedback(feedback="modify", locale="en", package={}))


@pytest.mark.parametrize("action", ["clarify", "reply", "revise_agent"])
def test_planner_response_discriminator_and_empty_isolated_workspace(tmp_path, action):
    from sap_business_agents_platform.codex_planner import CodexPlanner
    planner = CodexPlanner(tmp_path, "gpt-5.6-sol")
    calls = []
    raw = {"action": action, "summary": {"zh": "说明", "en": "Explanation"}, "manifest_json": '{"slug":"x"}', "readme": "# Agent", "rules_source": "", "files_json": "{}"}
    raw.update(required_changes=[], edits_json="", clarification_json="")

    async def run(prompt, **kwargs):
        assert "action" in kwargs["output_schema"]["required"]
        return SimpleNamespace(final_response=json.dumps(raw))

    async def start(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id="thread-test", run=run)

    decision = asyncio.run(planner._run_agent_feedback(SimpleNamespace(thread_start=start), "prompt", {}, None, str(tmp_path / "empty")))
    assert decision["action"] == action
    assert ("package" in decision) == (action == "revise_agent")
    assert calls[0]["model"] == "gpt-5.6-sol" and calls[0]["cwd"] == str(tmp_path / "empty")


@pytest.mark.parametrize("full", [False, True])
def test_codex_allowed_file_turn_reads_exact_frozen_text_without_inlining(tmp_path, monkeypatch, full):
    from contextlib import asynccontextmanager
    from sap_business_agents_platform.authoring_workspace import AuthoringWorkspace
    from sap_business_agents_platform.codex_planner import CodexPlanner
    from sap_business_agents_platform.runtime_execution import FULL_ACCESS_POLICY, LEGACY_TOOL_POLICY
    planner = CodexPlanner(tmp_path, "bound-offline-model")
    package = {"manifest": {"slug":"test"}, "rules": "# ORIGINAL\r\n# rule\n",
               "readme":"说明\r\n", "files":{"rule-copy.py":"# ORIGINAL\n# rule\n"}}
    def prepare(ws, candidate, **opts):
        ws.source.mkdir(parents=True)
        ws.base_digest = "synthetic"
        ws.write_package(candidate)
    monkeypatch.setattr(AuthoringWorkspace, "prepare", prepare)
    @asynccontextmanager
    async def session(**options):
        assert options["profile"]["full_access"] == full
        yield {"preflight":"fixture"}
    async def send(_, prompt, *, workspace, **options):
        assert "rule-copy.py" in prompt and "# ORIGINAL" not in prompt
        assert (workspace.agent / "rules.py").read_bytes() == package["rules"].encode("utf-8")
        assert (workspace.agent / "README.md").read_bytes() == package["readme"].encode("utf-8")
        assert (workspace.agent / "files/rule-copy.py").read_bytes() == package["files"]["rule-copy.py"].encode("utf-8")
        assert workspace.read_package() == workspace.read_package(exclude_test_artifacts=True) == package
        return {"action": "reply", "summary": {"en": "Checked", "zh": "已查看"}}, None
    monkeypatch.setattr(planner._driver, "feedback_session", session)
    monkeypatch.setattr(planner._driver, "feedback_turn", send)
    decision = asyncio.run(planner.review_agent_feedback(feedback="Review", locale="en", package=package,
        intent="revise", tool_policy=FULL_ACCESS_POLICY if full else LEGACY_TOOL_POLICY))
    assert decision["action"] == "reply"


def test_targeted_edits_preserve_complete_package_and_pointer_escaping():
    package = {"manifest": {"title": {"zh": "旧名称"}, "tags": ["one", "two"], "validation": {"verdict": "PASS"}}, "readme": "Complete long README", "rules": None, "files": {"docs/a~b.md": "old"}}
    edited = apply_package_edits(package, [
        {"op": "replace", "path": "/manifest/title/zh", "value": "新名称"},
        {"op": "remove", "path": "/manifest/tags/0"},
        {"op": "add", "path": "/manifest/tags/-", "value": "three"},
        {"op": "replace", "path": "/files/docs~1a~0b.md", "value": "new"},
    ])
    assert edited["manifest"]["title"]["zh"] == "新名称"
    assert edited["manifest"]["tags"] == ["two", "three"]
    assert edited["files"]["docs/a~b.md"] == "new"
    assert edited["readme"] == package["readme"]
    assert edited["manifest"]["validation"] == package["manifest"]["validation"]
    assert package["manifest"]["title"]["zh"] == "旧名称"


def test_workspace_file_limit_precedes_native_session_not_context_limit(tmp_path, monkeypatch):
    from sap_business_agents_platform.authoring_harness import AuthoringHarnessError
    from sap_business_agents_platform.authoring_workspace import AuthoringWorkspace
    from sap_business_agents_platform.codex_planner import CodexPlanner
    from sap_business_agents_platform.runtime_execution import LEGACY_TOOL_POLICY
    planner = CodexPlanner(tmp_path, "bound-offline-model")
    def prepare(ws, candidate, **opts):
        ws.source.mkdir(parents=True)
        ws.write_package(candidate)
    monkeypatch.setattr(AuthoringWorkspace, "prepare", prepare)
    monkeypatch.setattr(planner._driver, "feedback_session", lambda **kw: pytest.fail("native session opened"))
    with pytest.raises(AuthoringHarnessError, match="agent_harness_source_too_large"):
        asyncio.run(planner.review_agent_feedback(feedback="Modify", locale="en",
            package={"manifest": {}, "readme": "x" * (2 * 1024 * 1024 + 1)}, tool_policy=LEGACY_TOOL_POLICY))


def test_trial_prompt_indexes_only_controller_generated_aliases(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from sap_business_agents_platform.codex_planner import CodexPlanner
    planner = CodexPlanner(tmp_path, "bound-offline-model")
    @asynccontextmanager
    async def session(**options):
        assert options["workspace"] is None and options["tool_session"] is None
        yield {}
    row = {"amount": "22.00", "$sapba_content_ref": "/literal/business/reference"}
    trial = {"output": {"rows":[row, row]}, "presentation": {"rows":[row, row]}}
    body = "x" * 300_001 + "trailing rule"
    async def send(_, prompt, **options):
        payload = json.loads(prompt.split("\nReview request JSON:\n", 1)[1])
        assert payload["body_aliases"] == {"draft": {"/files/rules.py": "/rules"},
                                           "saved_trial": {"/presentation": "/output"}}
        assert payload["saved_trial"]["output"]["rows"] == [row, row]
        assert payload["draft"]["rules"] == body
        return {"state":"question", "summary":{"en":"Which scope?", "zh":"哪个范围？"},
                "edits_json":"", "dispositions":[]}, None
    monkeypatch.setattr(planner._driver, "feedback_session", session)
    monkeypatch.setattr(planner._driver, "feedback_turn", send)
    result = asyncio.run(planner.review_agent_feedback(feedback="Review", locale="en", intent="review_trial",
        package={"rules":body, "files":{"rules.py":body}}, feedback_context=trial))
    assert result["state"] == "question"


@pytest.mark.parametrize("edits", [
    [],
    [{"op": "replace", "path": "/manifest/missing", "value": 1}],
    [{"op": "replace", "path": "/manifest/title/xx~2yy", "value": 1}],
    [{"op": "replace", "path": "/manifest/validation/verdict", "value": "PASS"}],
    [{"op": "replace", "path": "/manifest", "value": {}}],
    [{"op": "replace", "path": "/binary_files/file", "value": "abc"}],
    [{"op": "remove", "path": "/manifest/tags/3"}],
    [{"op": "remove", "path": "/manifest/tags/-"}],
    [{"op": "add", "path": "/manifest/tags/4", "value": "four"}],
    [{"op": "replace", "path": "/manifest/tags/01", "value": "one"}],
    [{"op": "add", "path": "/manifest/title", "value": {}}],
    [{"op": "remove", "path": "/manifest/title"}, {"op": "add", "path": "/manifest/title", "value": {}}],
    [{"op": "replace", "path": "/manifest/title", "value": {}}, {"op": "add", "path": "/manifest/title/zh", "value": "x"}],
    [{"op": "copy", "path": "/readme", "value": "x"}],
    [{"op": "remove", "path": "/readme", "value": None}],
    [{"op": "replace", "path": "/readme", "value": float("nan")}],
    [{"op": "replace", "path": "/readme", "value": "\ud800"}],
    [{"op": "replace", "path": "/readme", "value": "x"}] * 101,
])
def test_invalid_targeted_edits_fail_without_mutating_source(edits):
    package = {"manifest": {"title": {"zh": "old"}, "tags": ["a", "b"]}, "readme": "Original"}
    original = copy.deepcopy(package)
    with pytest.raises(AgentLifecycleError) as error:
        apply_package_edits(package, edits)
    assert error.value.code == "runtime_agent_feedback_invalid"
    assert package == original


def test_large_utf8_targeted_edits_pass_legacy_decode_and_shared_validator_without_truncation():
    from sap_business_agents_platform.runtime_agent_authoring import decode_feedback

    package = {"manifest": {}, "rules": "old", "files": {"src/rules.py": "old", "tests/check.py": "old"}}
    rule = "# 合成规则\n" * 3100
    edits = [{"op": "replace", "path": p, "value": rule} for p in ("/rules", "/files/src~1rules.py")]
    edits.append({"op": "replace", "path": "/files/tests~1check.py", "value": "# synthetic test\n" * 2000})
    encoded = json.dumps(edits, ensure_ascii=False)
    assert len(encoded.encode("utf-8")) > 100_000
    decoded = decode_feedback({"action": "revise_agent", "summary": "synthetic", "edits_json": encoded}, package, None)
    assert decoded["edits"] == edits
    changed = apply_package_edits(package, decoded["edits"])
    assert changed["rules"] == changed["files"]["src/rules.py"] == rule
    assert changed["files"]["tests/check.py"] == edits[-1]["value"]
    assert package["rules"] == package["files"]["src/rules.py"] == "old"


def test_targeted_runtime_rename_produces_exactly_one_revision_and_real_diff(tmp_path):
    service, _, _ = _service(tmp_path)

    class TargetedRuntime(Runtime):
        async def review_agent_feedback(self, **kwargs):
            return {"action": "revise_agent", "summary": {"zh": "已修改名称", "en": "Renamed"}, "edits": [{"op": "replace", "path": "/manifest/title/zh", "value": "业务化新名称"}]}

    service.runtime = TargetedRuntime()
    draft = create(service)
    _, revised = asyncio.run(send_and_wait(service, draft, feedback_payload(draft)))
    assert revised["revision"] == 2
    assert revised["package"]["manifest"]["title"]["zh"] == "业务化新名称"
    assert revised["package"]["readme"] == draft["package"]["readme"]
    assert len(revised["conversation"]) == len(draft["conversation"]) + 1
    assert [item["path"] for item in service.get_diff(draft["draft_id"], 1, 2)["changes"]] == ["/manifest/title/zh"]


def test_legacy_draft_lazily_binds_first_available_model_and_keeps_it(tmp_path):
    service, store, _ = _service(tmp_path)
    draft = create(service)  # no Runtime available at creation
    assert draft["metadata"]["runtime_snapshot"] is None

    class ConfigurableRuntime(Runtime):
        selected = "gpt-5.6-sol"

        def snapshot(self):
            return {"provider_id": "codex", "model": self.selected}

    service.runtime = ConfigurableRuntime()
    _, first = asyncio.run(send_and_wait(service, draft, feedback_payload(draft)))
    assert first["conversation"][-1]["status"] == "completed"
    assert first["metadata"]["runtime_snapshot"]["model"] == "gpt-5.6-sol"
    service.runtime.selected = "gpt-5.6-terra"
    _, second = asyncio.run(send_and_wait(service, first, feedback_payload(first, "继续解释", "next")))
    assert second["metadata"]["runtime_snapshot"]["model"] == "gpt-5.6-sol"
    assert service.runtime.bindings == [("codex", "gpt-5.6-sol"), ("codex", "gpt-5.6-sol")]
    assert store.get_agent_authoring_draft(draft["draft_id"])["metadata"]["runtime_snapshot"]["model"] == "gpt-5.6-sol"


@pytest.mark.parametrize("snapshot", [None, {"provider_id": "codex", "model": None}])
def test_unbound_draft_does_not_call_disabled_or_implicit_runtime(tmp_path, snapshot):
    service, _, _ = _service(tmp_path)
    draft = create(service)

    class DisabledRuntime(Runtime):
        def snapshot(self):
            if snapshot is None:
                raise ValueError("runtime_disabled")
            return snapshot

    service.runtime = DisabledRuntime()
    _, result = asyncio.run(send_and_wait(service, draft, feedback_payload(draft)))
    assert result["conversation"][-1]["status"] == "failed"
    assert result["conversation"][-1]["decision"]["error_code"] == "agent_runtime_binding_missing"
    assert service.runtime.calls == []
    assert result["metadata"]["runtime_snapshot"] is None


def test_planner_accepts_concise_edits_without_expanding_response(tmp_path):
    from sap_business_agents_platform.codex_planner import CodexPlanner
    planner = CodexPlanner(tmp_path, "gpt-5.6-sol")
    edits = [{"op": "replace", "path": "/manifest/title/zh", "value": "new"}]

    async def run(prompt, **kwargs):
        from tests.test_workbuddy_feedback import response
        return SimpleNamespace(final_response=json.dumps(response("revise_agent", edits_json=json.dumps(edits))))

    async def start(**kwargs):
        return SimpleNamespace(id="targeted-thread", run=run)

    decision = asyncio.run(planner._run_agent_feedback(SimpleNamespace(thread_start=start), "prompt", {"manifest": {"title": {"zh": "old"}}}, None, str(tmp_path)))
    assert decision["edits"] == edits
    assert "package" not in decision
