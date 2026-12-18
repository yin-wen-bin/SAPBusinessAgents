"""Run the real managed-draft lifecycle; only the SDK and the trial executor are synthetic."""
import asyncio
import copy
import json
import subprocess
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import trial_review as review
from sap_business_agents_platform.agent_lifecycle import AgentLifecycleError, _catalog_validation_from_formal_report
from sap_business_agents_platform.manifests import is_agent_executable
from sap_business_agents_platform.models import (
    AgentAuthoringCreate, AgentDraftUpdate, AgentFeedbackRequest, AgentPublishRequest, AgentTechnicalIdUpdate,
    Completeness, RunCreate, RunMode, RunResult,
)
from tests.test_acceptance_contract import sample_manifest, sample_result
from tests.test_agent_lifecycle import _service


class ReviewRuntime:
    def __init__(self, replies):
        self.replies, self.calls, self.pinned = iter(replies), [], None
        self.default, self.reviewers = "workbuddy", []

    def snapshot(self, provider_id=None):
        provider_id = provider_id or self.default
        model = provider_id + "-test"
        return {"provider_id": provider_id, "model": model, "configuration_digest": "test",
                **({"actual_model": model, "model_identity_known": True, "model_identity_source": "assistant_message"}
                   if provider_id == "workbuddy" else {})}

    def snapshot_for_binding(self, snapshot):
        return snapshot

    @contextmanager
    def pin_snapshot(self, snapshot):
        assert snapshot["provider_id"] in {"workbuddy", "codex"}
        self.pinned = snapshot
        try:
            yield
        finally:
            self.pinned = None

    async def review_agent_feedback(self, **kwargs):
        assert self.pinned and kwargs["intent"] == "review_trial" and kwargs["thread_id"] is None
        assert "tool_policy" not in kwargs and "tool_session" not in kwargs
        self.calls.append(kwargs)
        self.reviewers.append((self.pinned["provider_id"], self.pinned["model"]))
        return next(self.replies)


def result(state="passed", **other):
    return {"state": state, "summary": {"zh": "本次范围已标明。", "en": "The trial scope is disclosed."},
            "dispositions": [], "edits": [], **other}


class Trial:
    def __init__(self, store):
        self.calls, self.store = [], store

    async def submit_agent_snapshot(self, manifest, inputs, *, draft_id, revision, rules_source, sensitive_inputs):
        self.calls.append(copy.deepcopy(inputs))
        run_id = "test_trial_" + str(len(self.calls))
        self.store.create_run(run_id, RunCreate(mode="agent", agentId=manifest["slug"], input=inputs))
        self.store.save_agent_run_snapshot(run_id, manifest, rules_source=rules_source, draft_id=draft_id, revision=revision)
        output = sample_result()["workflow_output"]
        # The public report is attached to the deterministic rule, not invented by the reviewer.
        business = output.pop("business_report")
        r = RunResult(run_id=run_id, mode=RunMode.agent, input=inputs, agent_id=manifest["slug"], workflow_output=output,
                      rule_results=[{"business_report": business}], completeness=Completeness(source_complete=True, business_complete=True),
                      presentation={"title": {"zh": "合成结果", "en": "Synthetic result"},
                          "blocks": [{"type": "metrics", "title": {"zh": "数量", "en": "Count"},
                                      "metrics": [{"id":"count","label": {"zh": "数量", "en": "Count"}, "value": {"zh":"1","en":"1"}}]}]})
        self.store.update_run(run_id, result_json=r.model_dump(mode="json"), status="completed")
        return run_id


async def setup(tmp, replies, service=None):
    if service is None:
        service, _, _ = _service(tmp)
    store = service.store
    service.runtime = ReviewRuntime(replies)
    service.coordinator = Trial(store)
    draft = await service.create(AgentAuthoringCreate(source="blank", agentId="review-test-agent", module="Common"))
    draft_id = draft["draft_id"]
    service.set_technical_id(draft_id, AgentTechnicalIdUpdate(agentId=draft["agent_id"], expectedRevision=draft["revision"]))
    package = copy.deepcopy(draft["package"])
    manifest = package["manifest"]
    execution = manifest["execution"]
    execution.update(sample_manifest()["execution"])
    execution["acceptance"].update(schemaVersion="1.0", comparisonMode="business_semantic")
    execution["inputSchema"]["properties"]["company"] = {"type": "string", "title": {"zh": "公司", "en": "Company"}}
    execution["outputMapping"] = {k: "{{steps.evaluate.output." + k + "}}" for k in execution["outputSchema"]["properties"]}
    manifest["owner"] = "Test business domain"
    manifest["inputs"] = {"zh": ["公司"], "en": ["Company"]}
    manifest["outputs"] = {l: [s["title"][l] for s in execution["outputSchema"]["properties"].values()] for l in ("zh", "en")}
    manifest["workflow"][0]["operations"] = {"zh": ["按已确认公司核对结果。"], "en": ["Check the selected company."]}
    draft = service.update(draft_id, AgentDraftUpdate(expectedRevision=draft["revision"], manifest=manifest,
                                                     rules="", readme=package["readme"]))
    await service.live_validate(draft_id, input_value={"company":"1710"}, expected_revision=draft["revision"])
    service.validation_report(draft_id)
    return service, draft_id


def body(service, draft_id, action="start", msg="请检查", **extra):
    draft = service.get_draft(draft_id)
    r = draft["trial_review"]
    return AgentFeedbackRequest(baseRevision=draft["revision"], baseTurn=draft["conversation"][-1]["turn"],
        feedback=msg, intent="review_trial", requestId=f"request-{draft['revision']}-{len(draft['conversation'])}",
        reviewAction=action, runId=r["run_id"], trialDigest=r["trial_digest"],
        reviewTurn=r.get("turn") if action != "start" else None, **extra)


async def submit(service, draft_id, action="start", msg="请检查"):
    req = body(service, draft_id, action, msg)
    accepted = await service.feedback(draft_id, req)
    await service._feedback_tasks[accepted["task_id"]]
    return req, service.get_draft(draft_id)


@pytest.mark.parametrize("provider", ["codex", "workbuddy"])
def test_default_reviewer_is_frozen_for_question_answer_and_executable_receipt(tmp_path, provider):
    async def scenario():
        service, did = await setup(tmp_path, [result("question"), result()])
        base = service.get_draft(did)
        assert base["metadata"]["runtime_snapshot"]["provider_id"] == "workbuddy"
        assert base["trial_review"]["state"] == "ready" and not service.runtime.calls
        service.runtime.default = provider
        req, d = await submit(service, did)
        assert d["trial_review"]["state"] == "question", d["conversation"][-1]
        assert (d["trial_review"]["provider_id"], d["trial_review"]["model"]) == (provider, provider+"-test")
        service.runtime.default = "workbuddy" if provider == "codex" else "codex"
        assert not d["publishability"]["can_publish"]
        prior = await service.feedback(did, req)
        assert prior["turn"] == d["trial_review"]["turn"] and len(service.runtime.calls) == 1
        with pytest.raises(AgentLifecycleError):
            await service.feedback(did, req.model_copy(update={"feedback": "other"}))
        _, d = await submit(service, did, "answer", "只核对本次指定公司。")
        assert d["trial_review"]["state"] == "passed", d["conversation"][-1]
        cert = d["acceptance"]
        assert cert["acceptanceMode"] == review.MODE and d["publishability"]["can_publish"]
        assert cert["reviewProvider"] == provider and cert["reviewModel"] == provider+"-test"
        assert service.runtime.reviewers == [(provider, provider+"-test")] * 2
        assert d["revision"] == base["revision"] and len(service.coordinator.calls) == 1
        assert d["metadata"]["runtime_snapshot"] == base["metadata"]["runtime_snapshot"]
        validation = _catalog_validation_from_formal_report(cert)
        assert validation["fixedAgentComparison"] == validation["freeQueryComparison"] == "NOT_TESTED"
        assert validation["providers"] == [provider+"-sdk-trial-review"] and validation["reviewModel"] == provider+"-test"
        assert is_agent_executable({**d["package"]["manifest"], "validation": validation})
        assert not is_agent_executable({**d["package"]["manifest"], "validation": {**validation, "reviewDigest": ""}})
        assert not service.store.list_agent_acceptance_campaigns(did)
        service.get_draft(did)
        assert len(service.runtime.calls) == 2
    asyncio.run(scenario())


def test_confirmed_proposal_saves_once_and_rechecks_new_trial_without_browser(tmp_path):
    async def scenario():
        edits = [{"op":"replace", "path":"/manifest/execution/acceptance/scopeDefinition", "value":"Only the explicitly requested company."}]
        service, did = await setup(tmp_path, [result("proposal", edits=edits), result()])
        _, proposal = await submit(service, did)
        assert proposal["trial_review"]["state"] == "proposal", proposal["conversation"][-1]
        assert len(service.coordinator.calls) == 1
        service.runtime.default = "codex"
        apply, _ = await submit(service, did, "apply")
        for _ in range(150):
            await asyncio.sleep(.02)
            final = service.get_draft(did)
            if final["trial_review"]["state"] == "passed":
                break
        assert final["trial_review"]["state"] == "passed", final["conversation"][-1]
        assert service.runtime.reviewers == [("workbuddy", "workbuddy-test")] * 2
        assert final["revision"] == proposal["revision"] + 1 and service.coordinator.calls == [{"company":"1710"}] * 2
        assert final["trial_review"]["run_id"] != proposal["trial_review"]["run_id"]
        assert (await service.feedback(did, apply))["status"] == "completed" and len(service.runtime.calls) == 2
        assert not service.store.pending_confirmed_trial_reviews()
        with pytest.raises(AgentLifecycleError):
            await service.feedback(did, apply.model_copy(update={"request_id":"stale"}))
    asyncio.run(scenario())


def test_bounded_unknown_and_explicit_exclusion_are_not_fact_proofs():
    pkg = {"manifest":sample_manifest(), "rules":None}
    fields = pkg["manifest"]["execution"]["outputSchema"]["properties"]["records"]["items"]["properties"]
    fields["supplier_name"] = {"type":["string","null"], "title":{"zh":"供应商名称","en":"Supplier name"}}
    public = {"gaps":["supplier_name_missing"], "output":{"records":[{"supplier_name":None}]}, "projection_limited":False}
    report = dict(status="inconclusive",verdict="INCONCLUSIVE",source_complete=True,read_only_audit=True,
                  output_schema_valid=True,business_output_available=True,business_complete=False,evidence_complete=False)
    item = {"gap":"supplier_name_missing","basis":"declared_unknown","field":"/records/0/supplier_name","reason":"Nullable in the saved contract.","answerTurn":0}
    assert review.blockers(pkg, report, public, {"dispositions":[item]}, []) == []
    item = {**item,"basis":"excluded","answerTurn":2}
    turns = [{"turn":2, "user_message":"这项数据不再需要", "decision":{"review_action":"exclude","excluded_gap":"supplier_name_missing"}}]
    assert review.blockers(pkg, report, public, {"dispositions":[item]}, [])  # no actual user withdrawal
    assert not review.blockers(pkg, report, public, {"dispositions":[item]}, turns)
    pkg["manifest"]["execution"]["acceptance"]["facts"].append("supplier_name")
    assert review.blockers(pkg, report, public, {"dispositions":[item]}, turns)
    assert review.blockers(pkg, {**report,"status":"failed"}, public, {"dispositions":[]}, [])
    assert review.blockers(pkg, {**report,"read_only_audit":False}, public, {"dispositions":[]}, [])


def test_scope_and_self_certification_cannot_be_edited():
    pkg = {"manifest":sample_manifest(), "rules":None, "files":{}, "readme":""}
    for path, value in [("/manifest/validation", {"verdict":"PASS"}), ("/manifest/execution/inputSchema", {"type":"object"})]:
        with pytest.raises((ValueError, AgentLifecycleError)):
            review.proposal(pkg, [{"op":"add","path":path,"value":value}])


def test_explicit_publication_in_temporary_repository(tmp_path):
    async def scenario():
        service, did = await setup(tmp_path, [result()])
        (tmp_path / ".gitignore").write_text(".local-data/\n.prototype/\n", encoding="utf-8")
        # Real catalogs already track their module directories. Without this file
        # Git collapses every package path to "?? agents/" in an empty fixture.
        module = tmp_path / "agents" / "Common"
        module.mkdir(parents=True, exist_ok=True)
        (module / "README.md").write_text("# Common\n", encoding="utf-8")
        for args in (["init","-b","main"], ["config","user.name","Offline test"],
                     ["config","user.email","fixture@example.invalid"], ["add",".gitignore","agents/Common/README.md"], ["commit","-m","Fixture"]):
            subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
        _, d = await submit(service, did)
        assert not (tmp_path / "agents" / "Common" / d["agent_id"]).exists()
        assert d["publishability"]["can_publish"]
        receipt = service.publish(did, AgentPublishRequest(expectedRevision=d["revision"], targetVersion="0.1.0",
            validationReportDigest=d["acceptance"]["report_digest"], activate=False, requestId="offline-explicit-publish"),
            schedule_refresh=False)
        assert receipt["active"] is False and len(receipt["commit_sha"]) == 40
        folder = tmp_path / "agents" / "Common" / d["agent_id"]
        manifest = json.loads((folder / "agent.json").read_text(encoding="utf-8"))
        assert manifest["validation"]["acceptanceMode"] == review.MODE and is_agent_executable(manifest)
        proof = (folder / manifest["validation"]["reportPath"]).read_text(encoding="utf-8")
        assert d["acceptance"]["reviewDigest"] in proof and "NOT_TESTED" in proof
        assert "请检查" not in proof and len(service.runtime.calls) == 1
    asyncio.run(scenario())


def test_review_rejects_changed_trial_or_history_and_unsupported_provider(tmp_path):
    async def scenario():
        service, did = await setup(tmp_path, [result("question"), result()])
        original = service.runtime.snapshot
        service.runtime.snapshot = lambda: original("unknown")
        with pytest.raises(AgentLifecycleError) as err:
            await service.feedback(did, body(service, did))
        assert err.value.code == "trial_review_runtime_required" and not service.runtime.calls
        service.runtime.snapshot = lambda: {**original("workbuddy"), "model_identity_known": False}
        with pytest.raises(AgentLifecycleError) as err:
            await service.feedback(did, body(service, did))
        assert err.value.code == "workbuddy_model_identity_unknown" and not service.runtime.calls
        service.runtime.snapshot = lambda: {**original("workbuddy"), "model": "auto"}
        with pytest.raises(AgentLifecycleError) as err:
            await service.feedback(did, body(service, did))
        assert err.value.code == "workbuddy_model_alias_not_allowed" and not service.runtime.calls
        service.runtime.snapshot = original
        _, d = await submit(service, did)
        old = body(service, did, "answer").model_copy(update={"trial_digest":"stale"})
        with pytest.raises(AgentLifecycleError) as err:
            await service.feedback(did, old)
        assert err.value.code == "trial_review_stale"
        _, d = await submit(service, did, "answer", "Use the requested company only.")
        assert d["publishability"]["can_publish"]
        turns = service.store.list_agent_conversation_turns(did)
        question = turns[-2]
        question["decision"]["review"]["summary"]["en"] = "tampered"
        service.store.save_agent_conversation_turn(question)
        assert not service.get_draft(did)["publishability"]["can_publish"]
        assert not service.store.finish_trial_review_turn(turns[-1], "expired-operation")
        assert len(service.coordinator.calls) == 1
    asyncio.run(scenario())


def test_controller_is_context_only_and_refuses_fallback():
    from sap_business_agents_platform.runtime_agent_authoring import run_feedback
    calls = []
    summary = {"zh": "结论：本次核对的范围还未确定。\n待确认：只核对已开票订单，还是也包括未开票订单？",
               "en": "Conclusion: The scope of this check is still open.\nTo confirm: Should uninvoiced orders be included?"}
    class Driver:
        provider_id = "codex"
        @asynccontextmanager
        async def feedback_session(self, **options):
            assert options["workspace"] is options["tool_session"] is None
            assert options["profile"]["full_access"] is False and list(options["cwd"].iterdir()) == []
            yield object()
        async def feedback_turn(self, session, prompt, **options):
            assert options["workspace"] is options["image_inputs"] is options["thread_id"] is None
            calls.append(prompt)
            return {"state":"question", "summary":summary, "dispositions":[], "edits_json":""}, None
    planner = SimpleNamespace(model="offline-only", _driver=Driver())
    async def scenario():
        options = dict(feedback="Review", locale="en", package={}, intent=review.INTENT, feedback_context={"output":"synthetic"})
        expected = {"state": "question", "summary": summary, "edits": [], "dispositions": []}
        assert await run_feedback(planner, **options) == expected
        with pytest.raises(ValueError, match="trial_review_context_invalid"):
            await run_feedback(planner, **options, tool_session=object())
        planner._driver.provider_id = "workbuddy"
        assert await run_feedback(planner, **options) == expected
        planner._driver.provider_id = "unbound"
        with pytest.raises(ValueError, match="trial_review_runtime_required"):
            await run_feedback(planner, **options)
        assert len(calls) == 2 and calls[0] == calls[1] and '"saved_trial"' in calls[0]
        instructions, _ = calls[0].split("Review request JSON:", 1)
        assert "结论： / 依据： / 待确认： / 下一步：" in instructions
        assert "Conclusion: / Evidence: / To confirm: / Next step:" in instructions
    asyncio.run(scenario())


def test_new_review_reads_system_default_even_inside_an_unrelated_codex_pin(monkeypatch):
    from sap_business_agents_platform import acceptance_runtime
    from sap_business_agents_platform.plugins import AgentRuntimeCapability
    from sap_business_agents_platform.runtime import RuntimeRouter, RuntimeUnavailableError
    registry = SimpleNamespace(default_provider_id="workbuddy", configuration_revision=4)
    router = RuntimeRouter(registry, {})
    capability = AgentRuntimeCapability.__new__(AgentRuntimeCapability)
    monkeypatch.setattr(capability, "_planner", lambda: router)
    token = router._pinned_binding.set(("codex", "draft-model", None))
    seen = []
    def formal(manager):
        seen.append(manager.default_provider_id)
        return {"provider_id": "workbuddy"}
    try:
        monkeypatch.setattr(acceptance_runtime, "resolve_acceptance_runtime", formal)
        assert capability.trial_review_snapshot()["provider_id"] == "workbuddy"
        registry.default_provider_id = "codex"
        def changing(provider):
            registry.configuration_revision += 1
            return {"provider_id": provider}
        monkeypatch.setattr(router, "snapshot", changing)
        with pytest.raises(RuntimeUnavailableError) as err:
            router.trial_review_snapshot()
        assert err.value.code == "trial_review_runtime_changed" and seen == ["workbuddy"]
        registry.default_provider_id = None
        with pytest.raises(RuntimeUnavailableError) as err:
            router.trial_review_snapshot()
        assert err.value.code == "runtime_default_not_configured"
    finally:
        router._pinned_binding.reset(token)


def test_changed_frozen_reviewer_cannot_answer_or_certify(tmp_path):
    async def scenario():
        service, did = await setup(tmp_path, [result("question")])
        await submit(service, did)
        service.runtime.snapshot_for_binding = lambda snapshot: service.runtime.snapshot("codex")
        with pytest.raises(AgentLifecycleError) as error:
            await service.feedback(did, body(service, did, "answer"))
        assert error.value.code == "trial_review_runtime_changed"
        assert len(service.runtime.calls) == 1 and not service.get_draft(did)["publishability"]["can_publish"]
        turn = service.store.list_agent_conversation_turns(did)[-1]
        decision = turn["decision"]
        decision["review"] = result()
        decision["review"]["blockers"] = []
        decision["runtime_snapshot"] = service.runtime.snapshot("codex")
        assert review.certificate(turn, decision["review_binding"]) is None
        # Legacy receipts only ever attested Codex, even if an imported row
        # advertises an otherwise valid WorkBuddy model.
        decision.pop("review_mode")
        decision["runtime_snapshot"] = service.runtime.snapshot("workbuddy")
        assert review.certificate(turn, decision["review_binding"]) is None
    asyncio.run(scenario())


def test_public_projection_has_all_permitted_rows_and_no_secret_material():
    r = SimpleNamespace(workflow_output={"records":list(range(230)), "raw_rows":["private raw"]},
                        presentation=None, evidence=[{"id":"e","raw_rows":["private raw"]}],
                        rule_results=[{"business_report":{"metrics":[{"id":"count","value":230}]}}])
    run = SimpleNamespace(result=r, input={"company":"1710","bank":"private reference","other":{"secret_ref":"private id"}})
    p = review.projection(run, {}, ["bank"])
    assert len(p["output"]["records"]) == 230 and not p["projection_limited"]
    assert p["scope"] == {"company":"1710"} and p["business_report"]["metrics"][0]["value"] == 230
    assert "private" not in json.dumps(p)
    r.workflow_output["raw_rows_restricted"] = True
    p = review.projection(run, {}, ["bank"])
    assert p["projection_limited"] and "records" not in p["output"]


def test_review_material_retains_long_tail_rows_gaps_anchors_and_nested_public_rules():
    long = "x" * 310_000 + "LAST-RULE"
    nested = {"text": long}
    for _ in range(18):
        nested = {"nested": nested}
    package = {"manifest": {"execution": nested}, "rules": long, "files": {"private": "PRIVATE"}}
    draft = {"metadata": {"private_source_files": ["private"]}}
    assert review.review_definition(draft, package) == {**package, "files": {}}
    assert review.review_definition(draft, package, 1)["rules"] != long
    records = [{"amount": 5, "ccy": "EUR"}] * 231
    trial = SimpleNamespace(workflow_output={"records": records, "tail": long}, presentation=None,
                            rule_results=[{"business_report":{"summary":"first"}}, {"business_report":{"tail":long}}],
                            evidence=[{"id":f"ref-{i}"} for i in range(232)])
    run = SimpleNamespace(result=trial, input={"company": "1710"})
    report = {"missing_evidence":["known"] * 210 + ["last_missing"], "errors":["none"] * 207 + ["last_error"]}
    public = review.projection(run, report)
    assert public["output"]["records"] == records and public["output"]["tail"] == long
    assert public["evidence"][-1] == {"id":"ref-231"} and public["errors"][-1] == "last_error"
    assert public["additional_business_reports"][-1]["tail"] == long and public["gaps"][-1] == "last_missing"
    assert not public["projection_limited"] and review.projection(run, report, version=1)["projection_limited"]


def test_free_query_sdk_owner_is_not_business_material_but_same_name_in_schema_is():
    session = {"runtime": {"integration_runtime": {"credential_owner": "PRIVATE-OWNER", "version": "fixture"}},
               "evidence_ref": "anchor-1"}
    pkg = {"manifest":{"authoring":{"freeQuerySession":session}, "execution":{"outputSchema":{"properties":{}}}},
           "rules":"rule()", "files":{}}
    material = review.definition_material({}, pkg)
    public = review.public_definition(material)
    assert "PRIVATE-OWNER" not in json.dumps(public) and material == public
    assert public["manifest"]["authoring"]["freeQuerySession"]["evidence_ref"] == "anchor-1"
    assert session["runtime"]["integration_runtime"]["credential_owner"] == "PRIVATE-OWNER"
    assert "PRIVATE-OWNER" in json.dumps(review.definition_material({}, pkg, 1))
    properties = pkg["manifest"]["execution"]["outputSchema"]["properties"]
    properties["credential_owner"] = {"type":"string"}
    material = review.definition_material({}, pkg)
    assert review.material_hidden(material, review.public_definition(material))


def test_review_hides_secret_material_and_disallows_pass_on_partial_business_results():
    r = SimpleNamespace(workflow_output={"records":[{"amount":1}], "source_rows":["PRIVATE"]},
                        presentation=None, evidence=[{"id":"token=PRIVATE"}], rule_results=[])
    run = SimpleNamespace(result=r, input={})
    report = dict(status="completed",verdict="PASS",source_complete=True,read_only_audit=True,
                  output_schema_valid=True,business_output_available=True,business_complete=True,evidence_complete=True)
    p = review.projection(run, report)
    assert "PRIVATE" not in json.dumps(p)
    assert review.blockers({}, report, p, {"dispositions":[]}, []) == ["trial_review_output_not_fully_visible"]
    r.evidence = []
    assert not review.projection(run, report)["projection_limited"]  # ancillary private raw reads stay outside
    assert review.projection(run, report, output_schema={"properties":{"source_rows":{}}})["projection_limited"]
    r.evidence = [{"id":"r1", "truncated":True}]
    assert review.projection(run, report)["projection_limited"]


@pytest.mark.parametrize("schema", [
    {"properties":{"records":{"type":"array","items":{"type":"object","required":["raw_rows"]}}}},
    {"allOf":[{"$ref":"#/$defs/recordSet"}]},
    {"properties":{"records":{"items":{"anyOf":[{"required":["raw_rows"]}, {"type":"null"}]}}}},
])
def test_indirect_or_required_hidden_output_cannot_support_pass(schema):
    result = SimpleNamespace(workflow_output={"records":[{"raw_rows":["PRIVATE"]}]},
                             presentation=None, evidence=[], rule_results=[])
    p = review.projection(SimpleNamespace(result=result, input={}), {}, output_schema=schema)
    assert "PRIVATE" not in json.dumps(p) and p["projection_limited"]


def test_existing_v1_review_keeps_its_receipt_and_rejects_duplicate_start(tmp_path):
    from sap_business_agents_platform import agent_trial_review as controller
    from sap_business_agents_platform.acceptance import canonical_hash
    async def scenario():
        service, did = await setup(tmp_path, [result()])
        service.runtime.default = "codex"
        _, d = await submit(service, did)
        current = service.store.list_agent_conversation_turns(did)[-1]
        assert current["decision"]["review_binding"]["review_input_version"] == 2
        draft = service.store.get_agent_authoring_draft(did)
        pkg = service.store.get_agent_authoring_revision(did, draft["revision"])["package"]
        bound, *_ = controller.load(service, draft, pkg, draft["validation_run_id"], 1)
        assert "review_input_version" not in bound
        current["decision"]["review_binding"] = bound
        for key in ("review_chain", "review_mode", "reviewer_digest"):
            current["decision"].pop(key)
        current["decision"]["review_history_digest"] = canonical_hash(controller.context_turns([], current, bound)[1])
        service.store.save_agent_conversation_turn(current)
        legacy = review.certificate(current, bound)
        service.runtime.default = "workbuddy"
        assert legacy and legacy["acceptanceMode"] == review.LEGACY_MODE and "reviewProvider" not in legacy
        assert service.get_draft(did)["acceptance"] == legacy
        with pytest.raises(AgentLifecycleError) as err:
            await service.feedback(did, body(service, did))
        assert err.value.code == "trial_review_already_started" and len(service.runtime.calls) == 1
    asyncio.run(scenario())


def test_long_trial_tail_reaches_reviewer_but_hidden_anchor_blocks_its_pass(tmp_path):
    async def scenario():
        service, did = await setup(tmp_path, [result()])
        draft = service.store.get_agent_authoring_draft(did)
        run = service.store.get_run(draft["validation_run_id"])
        saved = run.result.model_dump(mode="json")
        long = "x" * 310_000 + "LAST-CURRENCY-QUALIFIER"
        saved["workflow_output"]["limit_explanation"] = long
        saved["evidence"].append({"evidence_id":"token=PRIVATE", "step_id":"read"})
        service.store.update_run(run.run_id, result_json=saved)
        _, d = await submit(service, did)
        reviewed = service.runtime.calls[0]["feedback_context"]
        assert reviewed["output"]["limit_explanation"] == long and "PRIVATE" not in json.dumps(reviewed)
        assert d["trial_review"]["state"] == "needs_evidence"
        assert "trial_review_output_not_fully_visible" in d["trial_review"]["blockers"]
        summary = d["trial_review"]["summary"]
        assert summary["zh"].startswith("结论：本次试运行还不能确认") and "\n下一步：" in summary["zh"]
        assert summary["en"].startswith("Conclusion: This trial does not yet show") and "\nNext step:" in summary["en"]
        assert not d["publishability"]["can_publish"] and len(service.coordinator.calls) == 1
    asyncio.run(scenario())


def test_continuing_partially_visible_v1_chain_cannot_upgrade_it_to_pass(tmp_path):
    from sap_business_agents_platform import agent_trial_review as controller
    async def scenario():
        service, did = await setup(tmp_path, [result("question"), result()])
        draft = service.store.get_agent_authoring_draft(did)
        run_id = draft["validation_run_id"]
        saved = service.store.get_run(run_id).result.model_dump(mode="json")
        saved["workflow_output"]["limit_explanation"] = "q" * 300_001
        service.store.update_run(run_id, result_json=saved)
        await submit(service, did)
        pkg = service.store.get_agent_authoring_revision(did, draft["revision"])["package"]
        bound, _, old, _ = controller.load(service, draft, pkg, run_id, 1)
        assert old["projection_limited"]
        old_turn = service.store.list_agent_conversation_turns(did)[-1]
        old_turn["decision"]["review_binding"] = bound
        service.store.save_agent_conversation_turn(old_turn)
        _, stopped = await submit(service, did, "answer", "Use the recorded scope.")
        assert stopped["trial_review"]["error_code"] == "trial_review_output_not_fully_visible"
        assert len(service.runtime.calls) == 1 and not stopped["publishability"]["can_publish"]
        _, fresh = await submit(service, did)
        assert fresh["trial_review"]["state"] == "passed" and len(service.runtime.calls) == 2
        assert len(service.coordinator.calls) == 1 and fresh["revision"] == draft["revision"]
    asyncio.run(scenario())


def test_unanswered_question_stays_open_even_if_model_claims_pass(tmp_path):
    async def scenario():
        service, did = await setup(tmp_path, [result("question"), result()])
        await submit(service, did)
        _, d = await submit(service, did, "answer", "不知道")
        assert d["trial_review"]["state"] == "needs_evidence"
        assert "trial_review_answer_unresolved" in d["trial_review"]["blockers"]
        assert not d["publishability"]["can_publish"] and len(service.coordinator.calls) == 1
    asyncio.run(scenario())


def test_confirmed_handoff_after_restart_never_replays_trial_or_failed_admission(tmp_path, monkeypatch):
    from sap_business_agents_platform import agent_trial_review as controller
    async def scenario():
        edits = [{"op":"replace","path":"/manifest/execution/acceptance/scopeDefinition","value":"Requested company only."}]
        service, did = await setup(tmp_path, [result("proposal", edits=edits)])
        await submit(service, did)
        with monkeypatch.context() as patch:
            patch.setattr(controller, "schedule_recheck", lambda service, turn: None)
            await submit(service, did, "apply")
        assert len(service.store.pending_confirmed_trial_reviews()) == 1
        def unavailable(*_):
            raise ValueError("offline")
        service.runtime.snapshot_for_binding = unavailable
        controller.resume(service)
        controller.resume(service)
        assert len(service._review_rechecks) == 1
        await asyncio.gather(*service._review_rechecks.values())
        d = service.get_draft(did)
        assert d["trial_review"]["error_code"] == "trial_review_runtime_required" and not d["publishability"]["can_publish"]
        assert not service.store.pending_confirmed_trial_reviews()
        assert len(service.coordinator.calls) == 2 and len(service.runtime.calls) == 1
    asyncio.run(scenario())


def test_registered_feedback_and_get_routes_without_live_dependencies(tmp_path):
    import httpx
    from sap_business_agents_platform.app import create_app
    from sap_business_agents_platform.config import Settings
    from tests.test_sdk_manager import FakeSDKManager, HealthyEmbeddedProvider
    async def scenario():
        registry = FakeSDKManager()
        preview_calls = []
        registry.runtime_snapshot = lambda: preview_calls.append(True)
        app = create_app(Settings(repository_root=Path(__file__).resolve().parents[1], data_root=tmp_path / "data",
            draft_root=tmp_path / "drafts", skillhub_root=tmp_path / "skills"), planner=object(),
            embedded_provider=HealthyEmbeddedProvider(), sdk_manager=registry)
        service, did = await setup(tmp_path, [result("question")], service=app.state.agent_lifecycle)
        route = "/api/authoring/agents/" + did
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
            assert (await client.get(route)).json()["trial_review"]["state"] == "ready"
            req = body(service, did).model_dump(mode="json", by_alias=True, exclude_none=True)
            assert (await client.post(route+"/feedback", json={**req,"trustedLocalConfirmed":True})).status_code == 422
            response = await client.post(route+"/feedback", json=req)
            assert response.status_code == 202, response.text
            task = service._feedback_tasks.get(response.json()["task_id"])
            if task:
                await task
            assert (await client.get(route)).json()["trial_review"]["state"] == "question"
            assert (await client.post(route+"/feedback", json=req)).json()["task_id"] == response.json()["task_id"]
            assert len(service.runtime.calls) == 1 and not preview_calls
    asyncio.run(scenario())
