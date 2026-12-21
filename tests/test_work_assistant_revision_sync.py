"""Regression tests for draft revisions, safe staging and in-turn edit feedback."""
import asyncio
import json

import pytest

from sap_business_agents_platform.work_assistant_runtime import NativeTools, RESULT_SCHEMA, _dispatch_notice
from sap_business_agents_platform.workbuddy_supervisor import StructuredDataTransport
from tests.test_work_assistant_advice import ADVICE, Callbacks, finish, proposal, scenario, values

REQUEST = "给当前页面所有字段设置合适的值"


@pytest.mark.parametrize("change", ["account", "model", "site", "digest", "session"])
def test_save_guard_uses_original_account_and_session_but_allows_new_default_model(tmp_path, change):
    from types import SimpleNamespace
    auth = {"authentication_binding_revision": 2, "service_site_revision": 1, "service_site": "china"}
    runtime = {"model":"model-one"}

    async def resolve(*args):
        return {"provider_id":"workbuddy", **runtime, **auth}

    def assert_current(provider, snapshot):
        assert provider == "workbuddy" and all(snapshot[k] == v for k, v in auth.items())

    app, obj, send = scenario(tmp_path, [("prepare",dict(proposal(**values), recommendations=ADVICE))], "workbuddy")
    app.state.runtime_authentication = SimpleNamespace(bind=lambda p, _: dict(auth), assert_binding=assert_current)
    app.runtime.resolve_binding = resolve
    first = asyncio.run(finish(app, send(REQUEST, savePolicy="auto", pageGuard=True)))
    assert first["autoApply"] and not first.get("applied")
    if change == "account":
        auth["authentication_binding_revision"] += 1
    if change == "site":
        auth["service_site_revision"] += 1
    runtime["model"] = "model-two"
    digest = first["candidate"]["digest"] if change != "digest" else "a"*64
    req = send("保存", "confirm", applyTurnId=first["turnId"], expectedCandidateDigest=digest)
    if change == "session":
        req.sessionId = "other"
    result = asyncio.run(finish(app, req))
    if change == "model":
        assert result["applied"] and result["readback"] == "matched"
    else:
        expected = {"digest":"work_candidate_digest_changed", "session":"work_turn_not_found"}
        assert result["error"] == expected.get(change,"work_edit_account_changed")
        assert not result.get("applied")
    assert app.runtime.calls == ["prepare"]
    assert app.state.store.get_agent_authoring_draft(obj["id"])["revision"] == obj["revision"] + int(change=="model")


def test_original_reference_is_rechecked_even_if_save_payload_omits_it(tmp_path):
    from sap_business_agents_platform.work_assistant import Object
    from sap_business_agents_platform.models import AgentAuthoringCreate
    app, obj, send = scenario(tmp_path, [("prepare", proposal(owner="物流"))])
    service = app.state.agent_lifecycle
    ref = asyncio.run(service.create(AgentAuthoringCreate(source="blank", agentId="other-draft", module="SD")))
    req = send("只修改业务域为物流")
    req.context = Object(kind="agent", id=ref["draft_id"], revision=ref["revision"])
    first = asyncio.run(finish(app, req))
    from sap_business_agents_platform.models import AgentDraftUpdate
    changed = dict(ref["package"]["manifest"], owner="本地参考资料")
    updated = service.update(ref["draft_id"], AgentDraftUpdate(expectedRevision=ref["revision"], manifest=changed))
    assert updated["revision"] == ref["revision"] + 1
    result = asyncio.run(finish(app, send("保存", "confirm", applyTurnId=first["turnId"],
                                       expectedCandidateDigest=first["candidate"]["digest"])))
    assert result["error"] == "work_target_revision_changed" and not result.get("applied")
    assert result["revisionConflict"] == {"role":"reference", "requested":1, "actual":2}
    assert app.state.store.get_agent_authoring_draft(obj["id"])["revision"] == obj["revision"]


def test_saved_receipt_without_readback_does_not_retry_or_claim_verified(tmp_path, monkeypatch):
    def unavailable(*_):
        raise OSError("offline")

    update = dict(proposal(**values), recommendations=ADVICE)
    app, obj, send = scenario(tmp_path, [("prepare", update)])
    monkeypatch.setattr(app.candidates, "readback", unavailable)
    req = send(REQUEST, savePolicy="auto")
    result = asyncio.run(finish(app, req))
    assert result["applied"] and result["readback"] == "unavailable"
    assert result["editOutcome"] == "verification_incomplete"
    assert app.start(req)["turnId"] == result["turnId"]
    assert app.runtime.calls == ["prepare"]
    assert app.state.store.get_agent_authoring_draft(obj["id"])["revision"] == obj["revision"] + 1


def test_old_question_cannot_be_rebound_to_current_revision(tmp_path):
    app, obj, send = scenario(tmp_path, [("prepare", proposal(**values)), ("clarify", "业务域按库存管理吗？")])
    parent = asyncio.run(finish(app, send()))
    assert parent["editOutcome"] == "awaiting_input" and parent.get("pendingCandidate")
    obj["revision"] += 1
    with pytest.raises(ValueError, match="work_candidate_target_changed"):
        app.start(send("库存管理", "answer", replyToTurnId=parent["turnId"]))
    assert app.runtime.calls == ["prepare","clarify"]


@pytest.mark.parametrize("role", ["target", "reference"])
def test_stale_workflow_stops_before_model_call(tmp_path, role):
    from types import SimpleNamespace
    from sap_business_agents_platform.work_assistant import Assistant, Message
    from tests.test_work_assistant_flow import workflow_fixture
    service, _, draft = workflow_fixture(tmp_path)
    target = {"kind":"workflow", "id":draft.draft_id, "revision":draft.revision}
    state = SimpleNamespace(settings=service.settings, store=service.store, workflow_drafts=service)
    app = Assistant(state, runtime=Callbacks("workbuddy", []))
    req = Message(sessionId="workflow", requestId="change", context=target, target=target,
                  message=REQUEST, pageContext={"step":"design"}, savePolicy="auto")
    stale = req.target if role == "target" else req.context
    stale.revision += 1
    turn = asyncio.run(finish(app, req))
    assert turn["error"] == "work_target_revision_changed"
    assert turn["revisionConflict"] == {"role":role, "requested":draft.revision+1, "actual":draft.revision}
    assert not app.runtime.calls and not turn.get("applied")


def test_quoted_read_only_is_a_field_value_not_a_permission(tmp_path):
    from sap_business_agents_platform import work_assistant_goals as goals
    value = "This read-only SAP query shows the current stock of the specified material."
    msg = f"请只修改并保存英文说明 /manifest/summary/en，其他字段保持不变，设置为“{value}”"
    app, obj, send = scenario(tmp_path, [("prepare", proposal(summary_en=value))])
    turn = asyncio.run(finish(app, send(msg, savePolicy="auto")))
    assert turn["applied"] and turn["readback"] == "matched"
    assert turn["resultRevision"] == obj["revision"] + 1
    for prefix in ("暂不保存，", "请预览，", "只分析，", "Read-only. ", "仅给建议，"):
        assert not goals.can_save(prefix + msg)
    assert not goals.can_save(msg + "，暂不保存。")


def test_reviewed_no_change_answer_never_writes(tmp_path):
    keep = ["/manifest/"+key.replace("_", "/") for key in values]
    app, obj, send = scenario(tmp_path, [("prepare", {"edits": [], "keep": keep, "recommendations": ADVICE}),
                                         ("answer", "Reviewed and retained.")])
    result = asyncio.run(finish(app, send(REQUEST, savePolicy="auto")))
    assert result["editOutcome"] == "unchanged"
    assert len(result["coverage"]["items"]) == 8
    assert not result.get("applied") and not result.get("autoApply")
    assert app.state.store.get_agent_authoring_draft(obj["id"])["revision"] == obj["revision"]


@pytest.mark.parametrize("provider", ["workbuddy", "codex"])
def test_nested_workflow_title_verified_without_approving_whole_array(tmp_path, provider):
    import copy
    from types import SimpleNamespace
    from sap_business_agents_platform.work_assistant import Assistant, Message
    from tests.test_work_assistant_flow import workflow_fixture
    service, _, draft = workflow_fixture(tmp_path)
    before = copy.deepcopy(draft.workflow)
    before["nodes"][0]["title"] = {"zh":"核查", "en":"Review"}
    draft = service.update(draft.draft_id, draft.revision, before)
    target = {"kind":"workflow", "id":draft.draft_id, "revision":draft.revision}
    path = "/nodes/0/title/zh"
    change = {"op":"replace", "path":path, "value":"采购异常复核"}
    other = {"op":"replace", "path":"/nodes/0/title/en", "value":"Unrequested"}
    callbacks = Callbacks(provider, [("prepare", {"edits":[change, other]}), ("prepare", {"edits":[change]})])
    state = SimpleNamespace(settings=service.settings, store=service.store, workflow_drafts=service)
    app = Assistant(state, runtime=callbacks)
    req = Message(sessionId="workflow", requestId="change", context=target, target=target,
                  message=f"请只修改并保存第一个工作流节点的中文名称 {path}，其他字段保持不变，改为“采购异常复核”",
                  pageContext={"step":"design", "selected":path}, savePolicy="auto")
    turn = asyncio.run(finish(app, req))
    assert "outside_scope:/nodes/0/title/en" in callbacks.results[0]["review"]["issues"]
    assert turn["requestedFields"] == [path] and turn["readback"] == "matched"
    before["nodes"][0]["title"]["zh"] = "采购异常复核"
    saved = service.store.get_workflow_draft(draft.draft_id)
    assert saved.workflow == before and saved.revision == draft.revision + 1


@pytest.mark.parametrize("legacy", [False, True])
def test_prepare_object_transport_shares_validation_and_receipt(legacy):
    async def check():
        calls = []

        async def stage(name, data):
            calls.append(data)
            return {"ok": True}

        tools = NativeTools({"prepare": "stage"}, stage)
        raw = {"edits": [], "recommendations": json.dumps(ADVICE)}
        value = {"arguments_json": json.dumps(raw)} if legacy else raw
        decoded = {"edits": [], "recommendations": ADVICE}
        assert await tools.invoke("prepare", value, call_id="a") == {"ok": True}
        assert await tools.invoke("prepare", decoded, call_id="a") == {"ok": True}
        assert calls == [decoded] and isinstance(raw["recommendations"], str)
        for bad in ('{"key":"private"}', '["private"]', 'null', 'private', '"{}"',
                    '{"/manifest/module":"private","/manifest/module":"MM"}',
                    '{"/manifest/slug": NaN}', '[]', None, ["private"]):
            raw = {"edits": [], "recommendations": bad}
            value = {"arguments_json": json.dumps(raw)} if legacy else raw
            issue = await tools.invoke("prepare", value)
            assert issue["code"] == "work_tool_invalid_arguments" and "private" not in str(issue)
        for bad in ({"edits": "[]"}, {"edits": [], "unknown": "private"}, {"keep": []}):
            value = {"arguments_json": json.dumps(bad)} if legacy else bad
            issue = await tools.invoke("prepare", value)
            assert issue["code"] == "work_tool_invalid_arguments" and "private" not in str(issue)
        assert len(calls) == 1
    asyncio.run(check())


@pytest.mark.parametrize("role", ["target", "reference"])
def test_stale_draft_rejected_before_dispatch(tmp_path, role):
    app, obj, send = scenario(tmp_path, [])
    message = send(REQUEST)
    stale = message.target if role == "target" else message.context
    stale.revision = obj["revision"] + 1
    result = asyncio.run(finish(app, message))
    assert result["error"] == "work_target_revision_changed"
    assert result["revisionConflict"] == {"role":role, "requested":obj["revision"]+1, "actual":obj["revision"]}
    assert not app.runtime.calls and not result.get("applied")


@pytest.mark.parametrize("provider", ["workbuddy", "codex"])
def test_no_candidate_distinct_from_malformed_proposal(tmp_path, provider):
    app, obj, send = scenario(tmp_path, [("answer", "I plan to check the fields.")], provider)
    turn = asyncio.run(finish(app, send(REQUEST, savePolicy="auto")))
    assert turn["editIssue"] == "work_edit_candidate_missing"
    assert turn["assistantResponse"] == "I plan to check the fields."
    assert turn["usage"]["calls"] == 1 and not turn.get("candidate")
    assert app.state.store.get_agent_authoring_draft(obj["id"])["revision"] == obj["revision"]


@pytest.mark.parametrize("provider", ["workbuddy", "codex"])
def test_missing_proposal_then_encoded_recommendations(tmp_path, provider):
    update = dict(proposal(**values), recommendations=json.dumps(ADVICE))
    app, obj, send = scenario(tmp_path, [("proposal_read", {}), ("prepare", update)], provider)
    turn = asyncio.run(finish(app, send(REQUEST, savePolicy="auto")))
    assert turn["investigationNotes"][0]["error"] == "work_proposal_unavailable"
    assert turn["applied"] and turn["resultRevision"] == obj["revision"] + 1
    assert turn["readback"] == "matched" and len(turn["coverage"]["items"]) == 8


@pytest.mark.parametrize("mode", ["reviewed", "missing", "conflict", "blocked", "wrong_base"])
def test_explicit_keep_for_separate_controls_is_scoped_and_validated(tmp_path, mode):
    update = dict(proposal(**values), keep=list(ADVICE))
    if mode == "missing":
        update["keep"].remove("/manifest/module")
    if mode == "conflict":
        update["recommendations"] = {"/manifest/slug":"different-id"}
    if mode == "wrong_base":
        update["base"] = "4"
    steps = [("prepare", update)]
    if mode == "blocked":
        steps.append(("blocked", "Additional review needed."))
    app, obj, send = scenario(tmp_path, steps, "workbuddy")
    before = app.state.store.get_agent_authoring_revision(obj["id"], obj["revision"])["package"]["manifest"]
    turn = asyncio.run(finish(app, send(REQUEST, savePolicy="auto")))
    rev = app.state.store.get_agent_authoring_draft(obj["id"])["revision"]
    assert rev == obj["revision"] + int(mode == "reviewed")
    if mode == "reviewed":
        assert turn["readback"] == "matched" and turn["applied"]
        assert turn["recommendations"] == {path:before[path.split("/")[-1]] for path in ADVICE}
        after = app.state.store.get_agent_authoring_revision(obj["id"], rev)["package"]["manifest"]
        assert all(after[k] == before[k] for k in ("slug", "module"))
    else:
        assert not turn.get("applied") and not turn.get("autoApply")
    if mode == "missing":
        assert "separate_suggestion_missing:/manifest/module" in turn["coverage"]["issues"]
        assert "/manifest/module" in app.runtime.results[0]["hint"]
    if mode == "conflict":
        assert app.runtime.results[0]["error"] == "work_assistant_suggestion_conflict"
    if mode == "wrong_base":
        assert "Omit the base" in app.runtime.results[0]["hint"]


def test_full_page_edit_rejects_punctuation_only_scope_loss(tmp_path):
    from sap_business_agents_platform.models import AgentDraftUpdate
    app, obj, send = scenario(tmp_path, [], "workbuddy")
    service = app.state.agent_lifecycle
    manifest = app.state.store.get_agent_authoring_revision(obj["id"], obj["revision"])["package"]["manifest"]
    manifest.update(title={"zh":"指定物料库存查询", "en":"Current stock for a specified material"},
                    summary={"zh":"查询指定物料的当前库存。", "en":"Current stock。"},
                    owner="物流", sapModules=["MM-IM"])
    obj["revision"] = service.update(obj["id"], AgentDraftUpdate(expectedRevision=obj["revision"], manifest=manifest))["revision"]
    def change(value):
        return ("prepare", dict(proposal(summary_en=value), recommendations=ADVICE,
                  keep=["/manifest/"+key.replace("_", "/") for key in values if key != "summary_en"]))
    app.runtime.steps = [change("Current stock.")]
    rejected = asyncio.run(finish(app, send(REQUEST, savePolicy="auto")))
    assert not rejected.get("applied") and not rejected.get("autoApply")
    assert rejected["coverage"]["issues"] == ["summary_scope_missing:/manifest/summary/en"]
    assert app.runtime.results[0]["nextStep"]["summaryScope"]["savedTitleRestriction"] == "specified material"
    assert app.state.store.get_agent_authoring_draft(obj["id"])["revision"] == obj["revision"]
    app.runtime.steps = [change("Current stock."), change("Current stock for the selected material.")]
    fixed = asyncio.run(finish(app, send(REQUEST, "retry", savePolicy="auto")))
    assert fixed["readback"] == "matched" and fixed["resultRevision"] == obj["revision"] + 1


def test_summary_scope_requires_saved_bilingual_evidence_and_respects_explicit_values():
    from sap_business_agents_platform import work_assistant_goals as goals
    path = "/manifest/summary/en"
    goal = dict(step="purpose", edit=True, all=True, scope=[path], fields=[
        {"path":"/manifest/title/zh","saved":"所选供应商"},
        {"path":"/manifest/title/en","saved":"Invoices for a selected supplier"},
        {"path":"/manifest/summary/zh","saved":"只读查询所选供应商的发票。"}])
    assert goals.summary_scope(goal) == "selected supplier"
    assert not goals.summary_scope(dict(goal, fields=goal["fields"][:2]))
    assert not goals.summary_scope(dict(goal, fixedValues={path:"Overview"}))
    assert not goals.summary_scope(dict(goal, preserve=[path]))
    assert not goals.summary_scope(dict(goal, all=False))


@pytest.mark.parametrize("mode", ["recover", "repeat", "blocked", "advice", "preview", "invalid", "stale", "uncorrected"])
def test_workbuddy_edit_feedback_is_bounded_and_task_local(tmp_path, mode):
    class Formatter(Callbacks):
        async def execute_task(self, state, target, binding, history, observation, tools, **kwargs):
            _dispatch_notice.get()(binding)
            transport = StructuredDataTransport(RESULT_SCHEMA, edit_feedback=tools.edit_feedback)
            text = {"outcome": "blocked" if mode == "blocked" else "answer", "text": "Plan"}
            value = {"data": text}
            def submit(call_id):
                return transport.check(value, submission_id=call_id*64, origin="formatter_hook",
                                       phase="native_candidate")["repair_feedback"]
            if mode in {"invalid","stale","uncorrected"}:
                if mode != "invalid":
                    assert (await tools.invoke("prepare", dict(proposal(**values),recommendations=ADVICE)))["ok"]
                failed = await tools.invoke("prepare", {"edits":[], "recommendations":"not json"})
                assert failed["error"] == "work_tool_invalid_arguments"
                text.update(outcome="complete", text="Checked")
            first = submit("a")
            if mode in {"recover", "repeat", "invalid", "stale", "uncorrected"}:
                assert not first["terminal_validated"] and "prepare" in first["instruction"]
                assert submit("a") == first
                if mode in {"recover", "invalid", "stale"}:
                    await tools.invoke("prepare", dict(proposal(**values), recommendations=ADVICE))
                    text.update(outcome="complete", text="Checked")
                assert submit("b")["terminal_validated"]
            else:
                assert first["terminal_validated"]
            terminal = transport.check(value, submission_id=None, origin="native_terminal", phase="native_terminal")
            assert terminal["repair_feedback"]["terminal_validated"]
            assert transport.accepts_native_result(json.dumps(value))
            return text

    app, obj, send = scenario(tmp_path, [])
    app.runtime = Formatter("workbuddy", [])
    message = {"advice": "仅分析当前页面并给出建议", "preview": "修改当前页面所有字段，暂不保存"}.get(mode, REQUEST)
    turn = asyncio.run(finish(app, send(message, savePolicy="auto")))
    assert turn["usage"]["calls"] == 1
    if mode == "uncorrected":
        assert turn["error"] == "work_tool_invalid_arguments" and not turn.get("autoApply")
    else:
        assert turn["status"] == "completed"
    assert turn["usage"].get("editCorrections", 0) == int(mode in {"recover","repeat","invalid","stale","uncorrected"})
    applied = mode in {"recover","invalid","stale"}
    assert bool(turn.get("applied")) == applied
    assert app.state.store.get_agent_authoring_draft(obj["id"])["revision"] == obj["revision"] + int(applied)
