"""Real domain stores and draft gates; no model, live trial or SAP connection."""
import copy
from pathlib import Path
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import work_assistant_candidates as wa
from tests.test_agent_authoring import _service as agent_service, create as create_agent
from tests.test_workflow_assistant import setup as workflow_service


@pytest.fixture(params=["agent", "workflow"])
def target(request, tmp_path):
    if request.param == "agent":
        service, _, _ = agent_service(tmp_path)
        draft = create_agent(service)
        return SimpleNamespace(agent_lifecycle=service), {"kind": "agent", "id": draft["draft_id"], "revision": draft["revision"]}, "/readme"
    service, _, draft = workflow_service(tmp_path)
    return SimpleNamespace(workflow_drafts=service), {"kind": "workflow", "id": draft.draft_id, "revision": draft.revision}, "/title/en"


def replace(path, value):
    return {"edits": [{"op": "replace", "path": path, "value": value}]}


def test_large_agent_proposal_can_be_validated_then_explicitly_saved(tmp_path):
    service, store, _ = agent_service(tmp_path)
    draft = create_agent(service)
    app = SimpleNamespace(agent_lifecycle=service)
    obj = {"kind": "agent", "id": draft["draft_id"], "revision": draft["revision"]}
    # More than 100,000 UTF-8 bytes, though far fewer than 100,000 characters.
    body = "未截断的合成说明。\n" * 4300
    assert len(body.encode()) > 100_000
    candidate = wa.prepare(app, obj, replace("/readme", body))
    assert candidate["verification"]["business_acceptance"] is False
    assert store.get_agent_authoring_draft(obj["id"])["revision"] == obj["revision"]
    saved = wa.apply(app, obj, candidate)
    assert store.get_agent_authoring_revision(obj["id"], saved["revision"])["package"]["readme"] == body


def test_preview_does_not_write_and_apply_has_immutable_receipt(target):
    app, obj, path = target
    original = wa.context(app, obj, path=path)["text"]
    assert original != "revised"
    proposal = replace(path, "revised")
    proposal["checks"] = [{"kind": "field_equals", "path": path, "expected": "revised"}]
    candidate = wa.prepare(app, obj, proposal)
    assert wa.context(app, obj, path=path)["text"] == original
    assert candidate["changed"] and candidate["verification"]["fixture_checks"][0]["status"] == "passed"
    assert candidate["verification"]["live_run"] is candidate["verification"]["business_acceptance"] is False
    assert any(row["path"] == path for row in candidate["diff"])
    saved = wa.apply(app, obj, candidate)
    assert saved["revision"] == obj["revision"] + 1
    assert wa.context(app, saved["target"], path=path)["text"] == "revised"
    assert wa.context(app, obj, path=path)["text"] == original  # pinned history, not latest
    assert wa.apply(app, obj, candidate) == {**saved, "recovered": True}
    assert wa.context(app, {**obj, "revision": None})["target"]["revision"] == saved["revision"]


def test_invalid_fixture_tamper_stale_and_no_op_do_not_write(target):
    app, obj, path = target
    original = wa.context(app, obj, path=path, limit=32_000)["text"]
    assert len(original) < 32_000
    unchanged = wa.prepare(app, obj, replace(path, original))
    assert not unchanged["changed"]
    assert wa.apply(app, obj, unchanged)["status"] == "unchanged"
    proposal = replace(path, "planned")
    with pytest.raises(Exception, match="candidate_check_failed"):
        wa.prepare(app, obj, {**proposal, "checks": [{"kind": "field_equals", "path": path, "expected": "other"}]})
    verified = wa.prepare(app, obj, proposal)
    forged = copy.deepcopy(verified)
    forged["proposal"]["edits"][0]["value"] = "changed after checking"
    with pytest.raises(Exception, match="candidate_mismatch"):
        wa.apply(app, obj, forged)
    alternate = wa.prepare(app, obj, replace(path, "separate"))
    wa.apply(app, obj, alternate)
    with pytest.raises(Exception, match="revision_conflict"):
        wa.apply(app, obj, verified)
    assert wa.context(app, {**obj, "revision": None}, path=path)["text"] == "separate"


def test_existing_identity_schema_gates_are_not_weakened(target):
    app, obj, _ = target
    path = "/manifest/validation" if obj["kind"] == "agent" else "/id"
    with pytest.raises(Exception):
        wa.prepare(app, obj, replace(path, "fake-pass"))
    path = "/manifest/execution/steps" if obj["kind"] == "agent" else "/nodes"
    with pytest.raises(Exception):
        wa.prepare(app, obj, replace(path, "invalid"))
    assert wa.context(app, obj)["target"] == obj


def test_bound_read_pages_and_no_blank_drafts(target):
    app, obj, path = target
    head = wa.context(app, obj, path=path, limit=2)
    assert head["total"] > 2
    tail = wa.context(app, obj, path=path, offset=2)
    assert head["text"] + tail["text"] == wa.context(app, obj, path=path)["text"]
    with pytest.raises(KeyError):
        wa.context(app, {**obj, "id": "missing"})
    check = {"kind": "field_equals", "path": path, "expected": wa.context(app, obj, path=path)["text"]}
    replay = wa.verify_only(app, obj, [check])
    assert replay["target"] == obj and replay["verification"]["fixture_checks"][0]["status"] == "passed"
    assert wa.context(app, {**obj, "revision": None})["target"] == obj
    with pytest.raises(Exception, match="check_required"):
        wa.verify_only(app, obj, [])


def test_protected_agent_contents_are_never_tool_material(tmp_path):
    svc, store, _ = agent_service(tmp_path)
    draft = create_agent(svc)
    obj = {"kind": "agent", "id": draft["draft_id"], "revision": draft["revision"]}
    current = store.get_agent_authoring_draft(obj["id"])
    current["metadata"]["private_source_files"] = ["internal.json"]
    store.save_agent_authoring_draft(current, expected_revision=obj["revision"])
    app = SimpleNamespace(agent_lifecycle=svc)
    assert "/files/internal.json" not in wa.context(app, obj)["paths"]
    assert "binary_files" not in wa.public_revision(app, obj)
    with pytest.raises(Exception, match="private_file"):
        wa.prepare(app, obj, {"edits": [{"op": "add", "path": "/files/internal.json", "value": "x"}]})


def test_candidate_rule_replays_synthetic_input_without_live_run(tmp_path):
    svc, _, _ = agent_service(tmp_path)
    draft = create_agent(svc)
    obj = {"kind": "agent", "id": draft["draft_id"], "revision": draft["revision"]}
    app = SimpleNamespace(agent_lifecycle=svc)
    proposal = replace("/rules", 'def evaluate(inputs):\n    return {"total": sum(inputs["rows"])}\n')
    proposal["checks"] = [{"kind": "rule_output_equals", "inputs": {"rows": [12, -5]},
                           "path": "/total", "expected": 7}]
    prepared = wa.prepare(app, obj, proposal)
    assert prepared["verification"]["fixture_checks"] == [
        {"kind": "rule_output_equals", "path": "/total", "status": "passed"}]
    assert wa.context(app, obj)["target"] == obj
    proposal["checks"][0]["expected"] = 17
    with pytest.raises(Exception, match="candidate_check_failed"):
        wa.prepare(app, obj, proposal)


def test_no_new_fixture_starts_after_cancellation_or_expired_turn(monkeypatch):
    material = {"manifest": {}, "rules": "def evaluate(inputs): return {}"}
    calls = []
    monkeypatch.setattr(wa, "execute_managed_rule", lambda *a, **kw: calls.append(kw["timeout_seconds"]) or {"x": 1})
    def stop_after_first():
        if calls:
            raise RuntimeError("cancelled")
        return 3.0
    fixture = {"kind": "rule_output_equals", "inputs": {}, "path": "/x", "expected": 1}
    with pytest.raises(RuntimeError, match="cancelled"):
        wa._checks("agent", {}, material, [fixture, fixture], stop_check=stop_after_first)
    assert len(calls) == 1 and 0 < calls[0] <= 3.0
    with pytest.raises(Exception, match="task_budget_exhausted"):
        wa._checks("agent", {}, material, [fixture], stop_check=lambda: 0)
    assert len(calls) == 1


def test_legacy_workflow_writer_cannot_overwrite_candidate_or_erase_receipts(tmp_path):
    svc, _, original = workflow_service(tmp_path)
    obj = {"kind": "workflow", "id": original.draft_id, "revision": original.revision}
    app = SimpleNamespace(workflow_drafts=svc)
    candidate = wa.prepare(app, obj, replace("/title/en", "assistant revision"))
    wa.apply(app, obj, candidate)
    with pytest.raises(Exception) as stale:
        svc.store.save_workflow_draft(original)
    assert stale.value.code == "workflow_revision_conflict"
    original.revision += 1  # older manual edit, prepared concurrently from previous baseline
    with pytest.raises(Exception) as collision:
        svc.store.save_workflow_draft(original, diff=[])
    assert collision.value.code == "workflow_revision_conflict"
    current = svc.store.get_workflow_draft(obj["id"])
    current.composition.pop("work_assistant_saves")
    svc.store.save_workflow_draft(current)
    assert wa.apply(app, obj, candidate)["recovered"] is True


def test_stale_manual_workflow_never_replaces_committed_file_mirror(tmp_path, monkeypatch):
    svc, _, draft = workflow_service(tmp_path)
    obj = {"kind": "workflow", "id": draft.draft_id, "revision": draft.revision}
    app = SimpleNamespace(workflow_drafts=svc)
    candidate = wa.prepare(app, obj, replace("/title/en", "winner"))
    save = svc.store.save_workflow_draft
    def interleaved(*args, **kwargs):
        wa.apply(app, obj, candidate)
        return save(*args, **kwargs)
    monkeypatch.setattr(svc.store, "save_workflow_draft", interleaved)
    manual = copy.deepcopy(draft.workflow)
    manual["title"]["en"] = "stale loser"
    with pytest.raises(Exception) as conflict:
        svc.update(draft.draft_id, draft.revision, manual)
    assert conflict.value.code == "workflow_revision_conflict"
    import json
    assert json.loads((Path(draft.path) / "workflow.json").read_text(encoding="utf-8"))["title"]["en"] == "winner"
