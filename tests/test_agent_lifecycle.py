from __future__ import annotations

import asyncio
import json
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from sap_business_agents_platform.acceptance import agent_execution_digest
from sap_business_agents_platform.agent_lifecycle import (
    AgentLifecycleError,
    AgentLifecycleService,
    _catalog_validation_from_formal_report,
    _formal_acceptance_markdown,
)
from sap_business_agents_platform.config import Settings
from sap_business_agents_platform.database import RunStore
from sap_business_agents_platform.managed_rules import (
    ManagedRuleError,
    execute_managed_rule,
    source_digest,
    validate_managed_rule,
)
from sap_business_agents_platform.manifests import AgentRepository
from sap_business_agents_platform.models import (
    AgentActivateRequest,
    AgentDraftActivationRequest,
    AgentAuthoringCreate,
    AgentCatalogModuleUpdate,
    AgentDraftDeleteRequest,
    AgentDraftCatalogModuleUpdate,
    AgentDraftUpdate,
    AgentPublishRequest,
    AgentSiteRefreshRequest,
    AgentVersionDraftRequest,
    DraftRecord,
    RunCreate,
    RunStatus,
)
from sap_business_agents_platform.plugins import BusinessAgentPluginProvider
from sap_business_agents_platform.skills import SkillError
from sap_business_agents_platform.workflows import agent_digest


class _Unused:
    pass


def _source_draft(service, store, settings, source_id="draft_importsample"):
    package = service._blank_package("imported-agent", "SD", {"zh": "测试", "en": "Test"})
    package["files"] = {"src/rules.py": "# review required\n", "content.zh.md": "说明", "docs/source.json": "{}"}
    path = settings.draft_root / source_id
    service._write_package(path, package)
    (path / "attachment.bin").write_bytes(b"\xff\x00\xa0")
    (path / "__pycache__").mkdir()
    (path / "__pycache__" / "rules.pyc").write_bytes(b"\xff\x00")
    source = DraftRecord(draft_id=source_id, run_id="run_source", status="validated", path=str(path),
                         created_at="2026-09-06T00:00:00Z", validation={"valid": True},
                         origin={"free_query_session": {"source_session_id": "session_test", "accepted_iteration": 2, "result_digest": "hash"},
                                 "workflow_draft_id": "workflow_test", "gap_id": "gap_test"})
    store.save_draft(source)
    return source


def test_source_import_is_persistent_concurrent_complete_and_requires_review(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    service, store, settings = _service(tmp_path)
    source = _source_draft(service, store, settings)
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(service.import_source_draft, [source.draft_id] * 8))
    assert len({item["managed_draft_id"] for item in results}) == 1
    managed_id = results[0]["managed_draft_id"]
    draft = service.get_draft(managed_id)
    assert draft["status"] == "needs_review"
    assert draft["validation"]["verdict"] == "NOT_TESTED"
    assert draft["conversation"][0]["turn"] == 1
    assert draft["conversation"][0]["decision"]["source_draft_id"] == source.draft_id
    assert draft["metadata"]["origin"] == source.origin
    assert draft["metadata"]["source_run_id"] == source.run_id
    assert draft["package"]["files"]["src/rules.py"] == "# review required\n"
    assert (Path(draft["path"]) / "attachment.bin").read_bytes() == b"\xff\x00\xa0"
    assert service.list_drafts("unpublished")[0]["draft_id"] == managed_id
    restarted, _, _ = _service(tmp_path)
    assert restarted.import_source_draft(source.draft_id)["managed_draft_id"] == managed_id
    assert Path(source.path).exists()
    public = service._publication_package(draft, draft["package"])
    assert "binary_files" not in public
    assert "docs/source.json" not in public["files"]
    assert public["files"]["content.zh.md"] == "说明"
    assert "attachment.bin" in draft["metadata"]["private_source_files"]
    assert "attachment.bin" in draft["package"]["binary_files"]
    assert "__pycache__/rules.pyc" not in draft["package"]["binary_files"]


def test_import_recovers_after_mapping_failure_without_overwriting_managed_edits(tmp_path: Path, monkeypatch) -> None:
    service, store, settings = _service(tmp_path)
    source = _source_draft(service, store, settings)
    save = store.save_draft_import
    monkeypatch.setattr(store, "save_draft_import", lambda *args: (_ for _ in ()).throw(OSError("temporary")))
    with pytest.raises(OSError):
        service.import_source_draft(source.draft_id)
    draft = store.list_agent_authoring_drafts()[0]
    draft["revision"] = 2
    store.save_agent_authoring_draft(draft)
    monkeypatch.setattr(store, "save_draft_import", save)
    assert service.import_source_draft(source.draft_id)["managed_draft_id"] == draft["draft_id"]
    assert store.get_agent_authoring_draft(draft["draft_id"])["revision"] == 2


def test_import_rejects_registered_path_escape(tmp_path: Path) -> None:
    service, store, settings = _service(tmp_path)
    source = _source_draft(service, store, settings)
    source.path = str(tmp_path)
    store.save_draft(source)
    with pytest.raises(AgentLifecycleError, match="registered directory"):
        service.import_source_draft(source.draft_id)


def test_import_rejects_external_attachment(tmp_path: Path) -> None:
    service, store, settings = _service(tmp_path)
    source = _source_draft(service, store, settings)
    external = tmp_path / "outside.txt"
    external.write_text("not imported", encoding="utf-8")
    try:
        (Path(source.path) / "external.txt").symlink_to(external)
    except OSError as exc:
        # Ordinary Windows users cannot always create file symlinks. Exercise the
        # same pre-read escape check with a real, unprivileged directory junction.
        if getattr(exc, "winerror", None) != 1314:
            raise
        import _winapi
        outside_dir = tmp_path / "outside-dir"
        outside_dir.mkdir()
        (outside_dir / "attachment.txt").write_text("not imported", encoding="utf-8")
        junction = Path(source.path) / "external-dir"
        _winapi.CreateJunction(str(outside_dir), str(junction))
        # Path.is_junction is not available on our minimum Python (3.11).
        assert junction.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
        assert junction.resolve() == outside_dir.resolve()
    with pytest.raises(AgentLifecycleError, match="external file link"):
        service.import_source_draft(source.draft_id)


@pytest.mark.parametrize(("status", "verdict"), [(RunStatus.completed, "PASS"), (RunStatus.inconclusive, "INCONCLUSIVE"), (RunStatus.failed, "FAIL")])
def test_list_synchronizes_validation_terminal_without_sap(tmp_path: Path, monkeypatch, status, verdict) -> None:
    service, store, _ = _service(tmp_path)
    draft = asyncio.run(service.create(AgentAuthoringCreate(source="blank", agentId="sync-agent", module="SD")))
    draft.update(status="validating", validation_run_id="validation_current", validation={"verdict": "pending"})
    store.save_agent_authoring_draft(draft)
    store.save_agent_validation_attempt(draft_id=draft["draft_id"], run_id="validation_current", revision=1, report={"verdict": "pending"}, report_digest=None)
    run = SimpleNamespace(status=status, completed_at="2026-09-06T00:00:00Z", error=None,
                          result=SimpleNamespace(tool_calls=[], workflow_output={"business_status": "inconclusive", "source_complete": True, "evidence_complete": True}, errors=[],
                              completeness=SimpleNamespace(source_complete=True, business_complete=True),
                              rule_results=[{"business_report": {"headline": {"zh": "业务检查完成", "en": "Business check completed"}, "metrics": [{"id": "record_count", "value": 0}]}}],
                              presentation={"blocks": [{"type": "metrics", "metrics": [{"id": "record_count", "value": "0"}]}]}))
    monkeypatch.setattr(store, "get_run", lambda _: run)
    listed = service.list_drafts("unpublished")[0]
    assert listed["validation"]["verdict"] == "pending"  # trial never upgrades formal acceptance
    assert listed["metadata"]["trial"]["verdict"] == verdict
    assert listed["status"] == ("validated" if status in {RunStatus.completed, RunStatus.inconclusive} else "needs_review")
    assert listed["sync_error"] is None
    report = service.validation_report(draft["draft_id"])
    assert report["trial"]["report_digest"]
    assert report["acceptance"]["verdict"] == "NOT_TESTED"
    assert not report["publishability"]["can_publish"]


def test_list_keeps_sync_gap_and_stale_run_cannot_update_revision(tmp_path: Path) -> None:
    service, store, _ = _service(tmp_path)
    draft = asyncio.run(service.create(AgentAuthoringCreate(source="blank", agentId="sync-agent", module="SD")))
    draft.update(status="validating", revision=2, validation_run_id="new_run", validation={"verdict": "pending"})
    store.save_agent_authoring_draft(draft)
    assert service.list_drafts("unpublished")[0]["sync_error"] == "validation_state_unavailable"
    assert not store.finish_agent_validation(draft["draft_id"], "old_run", 1,
        {"verdict": "PASS", "completed_at": "2026-09-06T00:00:00Z"}, "hash")
    assert not store.finish_agent_validation(draft["draft_id"], "old_run", 2,
        {"verdict": "PASS", "completed_at": "2026-09-06T00:00:00Z"}, "hash")
    assert not store.finish_agent_validation(draft["draft_id"], "new_run", 1,
        {"verdict": "PASS", "completed_at": "2026-09-06T00:00:00Z"}, "hash")
    assert not store.finish_agent_validation(draft["draft_id"], "new_run", 2,
        {"verdict": "PASS", "completed_at": "2026-09-06T00:00:00Z"}, "hash")  # missing attempt
    current = store.get_agent_authoring_draft(draft["draft_id"])
    assert current["revision"] == 2 and current["validation"]["verdict"] == "pending"


def test_latest_cancelled_trial_preserves_effective_trial_and_completed_failure_clears_it(tmp_path: Path) -> None:
    service, store, _ = _service(tmp_path)
    draft = asyncio.run(service.create(AgentAuthoringCreate(
        source="blank", agentId="effective-trial-agent", module="SD"
    )))

    def finish(run_id: str, report: dict) -> None:
        current = store.get_agent_authoring_draft(draft["draft_id"])
        current.update(status="validating", validation_run_id=run_id)
        store.save_agent_authoring_draft(current)
        store.save_agent_validation_attempt(
            draft_id=draft["draft_id"], run_id=run_id, revision=1,
            report={"type": "trial", "run_id": run_id}, report_digest=None,
        )
        value = {
            "type": "trial", "run_id": run_id, "agent_id": draft["agent_id"],
            "revision": 1, "execution_digest": "sha256:execution",
            "acceptance_contract_digest": "sha256:contract",
            "completed_at": "2026-09-20T00:00:00Z",
            **report,
        }
        assert store.finish_agent_validation(
            draft["draft_id"], run_id, 1, value, "sha256:report"
        )

    finish("trial_pass", {
        "status": "completed", "verdict": "PASS", "business_output_available": True,
        "output_schema_valid": True, "read_only_audit": True,
    })
    metadata = store.get_agent_authoring_draft(draft["draft_id"])["metadata"]
    assert metadata["effective_trial"]["run_id"] == "trial_pass"

    finish("trial_cancelled", {
        "status": "cancelled", "verdict": "FAIL", "business_output_available": False,
        "output_schema_valid": False, "read_only_audit": False,
        "errors": [{"code": "run_cancelled"}],
    })
    metadata = store.get_agent_authoring_draft(draft["draft_id"])["metadata"]
    assert metadata["trial"]["run_id"] == "trial_cancelled"
    assert metadata["effective_trial"]["run_id"] == "trial_pass"

    finish("trial_bad_output", {
        "status": "completed", "verdict": "FAIL", "business_output_available": False,
        "output_schema_valid": False, "read_only_audit": True,
    })
    metadata = store.get_agent_authoring_draft(draft["draft_id"])["metadata"]
    assert metadata["trial"]["run_id"] == "trial_bad_output"
    assert "effective_trial" not in metadata


def _service(
    tmp_path: Path, *, skills: object | None = None
) -> tuple[AgentLifecycleService, RunStore, Settings]:
    settings = Settings(
        repository_root=tmp_path,
        data_root=tmp_path / ".local-data",
        draft_root=tmp_path / ".prototype" / "authoring",
    )
    store = RunStore(settings.database_path)
    service = AgentLifecycleService(
        settings,
        store,
        AgentRepository(tmp_path / "agents"),
        _Unused(),
        _Unused(),
        _Unused(),
        skills=skills,
    )
    return service, store, settings


def _write_active_agent(service: AgentLifecycleService, root: Path) -> dict:
    package = service._blank_package(
        "managed-test-agent",
        "Common",
        {"zh": "测试固定Agent", "en": "Test Fixed Agent"},
    )
    package["manifest"]["version"] = "1.0.0"
    package["manifest"]["owner"] = "Test business domain"
    package["manifest"]["workflow"][0]["operations"] = {
        "zh": ["核对输入并生成确定性业务结果。"],
        "en": ["Check input and produce a deterministic business result."],
    }
    package["manifest"]["inputs"] = {"zh": ["范围"], "en": ["Scope"]}
    package["manifest"]["execution"]["inputSchema"]["properties"] = {
        "scope": {"type": "string", "title": {"zh": "范围", "en": "Scope"}}
    }
    package["manifest"]["validation"] = {
        "verdict": "PASS",
        "executable": True,
        "acceptanceMode": "deterministic_runtime",
        "fixedAgentComparison": "MATCH",
        "freeQueryComparison": "NOT_TESTED",
        "evidenceScope": "bounded",
        "testedAt": "2026-01-01T00:00:00Z",
        "providers": ["embedded-odata"],
        "summary": {"zh": "原始限定范围验收。", "en": "Original bounded acceptance."},
        "reportPath": "docs/acceptance.md",
        "blockingLimitations": [],
    }
    package["files"]["docs/acceptance.md"] = "# Original acceptance\n"
    directory = root / "agents" / "Common" / "managed-test-agent"
    service._write_package(directory, package)
    return package["manifest"]


def test_formal_campaign_projects_to_public_manifest_validation() -> None:
    report = {
        "type": "formal_acceptance",
        "campaign_id": "campaign_test",
        "tested_at": "2026-09-14T13:41:07Z",
        "verdict": "PASS",
        "executable": True,
        "acceptanceMode": "three_stage",
        "freeQueryComparison": "MATCH",
        "fixedAgentComparison": "MATCH",
        "blockingLimitations": [],
        "read_only_audit": True,
        "report_digest": "sha256:report",
        "cases": [
            {
                "case_id": "case-1",
                "verdict": "PASS",
                "baseline": {
                    "normalized_result": {
                        "source_complete": True,
                        "evidence_complete": True,
                        "business_complete": True,
                    }
                },
                "free_query": {"comparison": {"verdict": "MATCH"}},
                "fixed_agent": {"comparison": {"verdict": "MATCH"}},
                "source_anchors": {"verdict": "PASS"},
            }
        ],
    }

    validation = _catalog_validation_from_formal_report(report)

    assert validation == {
        "verdict": "PASS",
        "testedAt": "2026-09-14T13:41:07Z",
        "evidenceScope": "complete",
        "providers": [
            "codex-sdk-direct-sap",
            "free-query",
            "embedded-sap-odata",
        ],
        "summary": {
            "zh": "独立SAP基线、自由查询和固定Agent的业务语义一致。",
            "en": "The independent SAP baseline, free query, and fixed Agent are semantically consistent.",
        },
        "reportPath": "docs/formal-acceptance.md",
        "executable": True,
        "acceptanceMode": "three_stage",
        "freeQueryComparison": "MATCH",
        "fixedAgentComparison": "MATCH",
        "blockingLimitations": [],
        "baselineRuntime": "codex_sdk_direct_sap",
        "usedSapBusinessAgentsForBaseline": False,
        "campaignId": "campaign_test",
        "reportDigest": "sha256:report",
    }
    markdown = _formal_acceptance_markdown(
        report,
        {
            "slug": "test-agent",
            "title": {"zh": "测试Agent", "en": "Test Agent"},
        },
    )
    assert "| case-1 | PASS | PASS | MATCH | MATCH | PASS |" in markdown
    assert "`validation.json`" in markdown


def test_formal_campaign_publication_package_passes_site_contract(tmp_path: Path) -> None:
    service, _store, _settings = _service(tmp_path)
    _write_active_agent(service, tmp_path)
    package = service._capture_package(
        tmp_path / "agents" / "Common" / "managed-test-agent"
    )
    report = {
        "type": "formal_acceptance",
        "campaign_id": "campaign_test",
        "tested_at": "2026-09-14T13:41:07Z",
        "verdict": "PASS",
        "executable": True,
        "acceptanceMode": "three_stage",
        "freeQueryComparison": "MATCH",
        "fixedAgentComparison": "MATCH",
        "blockingLimitations": [],
        "read_only_audit": True,
        "cases": [
            {
                "case_id": "case-1",
                "verdict": "PASS",
                "baseline": {
                    "normalized_result": {
                        "source_complete": True,
                        "evidence_complete": True,
                        "business_complete": True,
                    }
                },
                "free_query": {"comparison": {"verdict": "MATCH"}},
                "fixed_agent": {"comparison": {"verdict": "MATCH"}},
                "source_anchors": {"verdict": "PASS"},
            }
        ],
    }
    package["manifest"]["validation"] = _catalog_validation_from_formal_report(report)
    package["files"]["docs/formal-acceptance.md"] = _formal_acceptance_markdown(
        report, package["manifest"]
    )

    service._validate_documentation_package(package)


def test_deterministic_campaign_uses_catalog_not_tested_for_free_query() -> None:
    validation = _catalog_validation_from_formal_report(
        {
            "tested_at": "2026-09-14T13:41:07Z",
            "verdict": "PASS",
            "executable": True,
            "acceptanceMode": "deterministic_runtime",
            "freeQueryComparison": "NOT_APPLICABLE",
            "fixedAgentComparison": "MATCH",
            "cases": [],
        }
    )

    assert validation["freeQueryComparison"] == "NOT_TESTED"
    assert validation["evidenceScope"] == "bounded"
    assert validation["providers"] == [
        "codex-sdk-direct-sap",
        "embedded-sap-odata",
    ]


def test_activation_rejects_drifted_skill_before_git_mutation(tmp_path: Path) -> None:
    class _DriftedSkills:
        def get(self, _skill_id: str) -> dict:
            raise SkillError(
                "Skill package digest does not match the approved package.",
                code="skill_package_digest_mismatch",
            )

    service, _store, _settings = _service(tmp_path, skills=_DriftedSkills())
    manifest = _write_active_agent(service, tmp_path)
    manifest["execution"]["steps"].insert(
        0,
        {
            "id": "read_history",
            "executor": "skill",
            "operation": "execute",
            "skillId": "sap-ar-dunning-history-evidence",
            "readOnly": True,
            "inputMapping": {},
        },
    )
    manifest["workflow"][0]["executionStepIds"].insert(0, "read_history")
    directory = tmp_path / "agents" / "Common" / "managed-test-agent"
    package = service._blank_package(
        "managed-test-agent",
        "Common",
        {"zh": "测试固定Agent", "en": "Test Fixed Agent"},
    )
    package["manifest"] = manifest
    service._write_package(directory, package)

    with pytest.raises(AgentLifecycleError) as error:
        service.activate(
            "managed-test-agent",
            AgentActivateRequest(
                expectedVersion="1.0.0",
                expectedAgentHash=agent_digest(manifest),
                version="1.0.0",
            ),
        )

    assert error.value.code == "skill_package_digest_mismatch"
    assert not (tmp_path / ".git").exists()


def test_blank_agent_creates_immutable_revision_and_requires_live_validation(tmp_path: Path) -> None:
    service, store, _settings = _service(tmp_path)
    draft = asyncio.run(
        service.create(
            AgentAuthoringCreate(
                source="blank", agentId="inventory-review-agent", module="Common"
            )
        )
    )

    assert draft["revision"] == 1
    assert draft["package"]["manifest"]["slug"] == "inventory-review-agent"
    checked = service.validate(draft["draft_id"])
    assert checked["validation"]["verdict"] == "NOT_TESTED"
    assert checked["validation"]["requires_live_validation"] is True
    assert store.get_agent_authoring_revision(draft["draft_id"], 1)["package"] == draft["package"]


def test_structured_edit_creates_new_revision_and_diff(tmp_path: Path) -> None:
    service, _store, _settings = _service(tmp_path)
    draft = asyncio.run(
        service.create(
            AgentAuthoringCreate(source="blank", agentId="revision-test-agent", module="Common")
        )
    )
    manifest = draft["package"]["manifest"]
    manifest["summary"]["zh"] = "更新后的说明"
    revised = service.update(
        draft["draft_id"],
        AgentDraftUpdate(
            expectedRevision=1,
            manifest=manifest,
            readme=draft["package"]["readme"],
            rules="",
        ),
    )

    assert revised["revision"] == 2
    assert any(item["path"] == "/manifest/summary/zh" for item in revised["diff"])
    assert service.store.get_agent_authoring_revision(draft["draft_id"], 1)["package"]["manifest"]["summary"]["zh"] != "更新后的说明"


def test_wizard_position_is_persistent_and_does_not_change_content_revision(tmp_path: Path) -> None:
    service, store, _settings = _service(tmp_path)
    draft = asyncio.run(
        service.create(
            AgentAuthoringCreate(source="blank", agentId="wizard-position-agent", module="Common")
        )
    )
    stored_before = store.get_agent_authoring_draft(draft["draft_id"])

    saved = service.set_draft_ui_state(draft["draft_id"], "trial")
    detail = service.get_draft(draft["draft_id"])
    listed = service.list_drafts("unpublished")[0]
    stored_after = store.get_agent_authoring_draft(draft["draft_id"])

    assert saved["last_step"] == "trial"
    assert detail["ui_state"]["last_step"] == "trial"
    assert listed["ui_state"]["last_step"] == "trial"
    assert stored_after["revision"] == stored_before["revision"]
    assert stored_after["updated_at"] == stored_before["updated_at"]
    with pytest.raises(AgentLifecycleError) as invalid:
        service.set_draft_ui_state(draft["draft_id"], "compose")
    assert invalid.value.code == "agent_wizard_step_invalid"


def test_source_diff_uses_the_pinned_complete_published_package(tmp_path: Path) -> None:
    service, _store, _settings = _service(tmp_path)
    current = _write_active_agent(service, tmp_path)
    draft = service.create_version_draft(
        current["slug"],
        bump="patch",
        expected_version=current["version"],
        expected_hash=agent_digest(current),
    )
    revised = service.update(
        draft["draft_id"],
        AgentDraftUpdate(
            expectedRevision=draft["revision"],
            manifest=draft["package"]["manifest"],
            readme=draft["package"]["readme"] + "\nReviewer note.\n",
            rules=draft["package"].get("rules") or "",
        ),
    )

    diff = service.get_diff(
        draft["draft_id"], to_revision=revised["revision"], baseline="source"
    )
    paths = {item["path"] for item in diff["changes"]}

    assert diff["from_revision"] == "1.0.0"
    assert "/readme" in paths
    assert "/manifest/version" in paths
    assert "/directory" not in paths
    assert "/rules_source" not in paths


def test_unpublished_draft_delete_removes_authoring_state_and_preserves_validation_run(
    tmp_path: Path,
) -> None:
    service, store, _settings = _service(tmp_path)
    draft = asyncio.run(
        service.create(
            AgentAuthoringCreate(source="blank", agentId="deletable-agent", module="Common")
        )
    )
    run_id = "run_retained_validation"
    store.create_run(
        run_id,
        RunCreate(mode="agent", agentId="deletable-agent", input={}),
    )
    store.update_run(run_id, status=RunStatus.completed)
    store.save_agent_run_snapshot(
        run_id,
        draft["package"]["manifest"],
        draft_id=draft["draft_id"],
        revision=1,
    )
    store.save_agent_validation_attempt(
        draft_id=draft["draft_id"],
        run_id=run_id,
        revision=1,
        report={"status": "completed"},
        report_digest="sha256:" + "0" * 64,
        completed_at=draft["updated_at"],
    )
    draft_row = store.get_agent_authoring_draft(draft["draft_id"])
    draft_row.update(status="needs_review", validation_run_id=run_id)
    store.save_agent_authoring_draft(draft_row)
    draft_path = Path(draft["path"])

    result = service.delete_draft(
        draft["draft_id"],
        AgentDraftDeleteRequest(expectedRevision=1, confirmAgentId="deletable-agent"),
    )

    assert result["deleted"] is True
    assert result["retained_validation_run_ids"] == [run_id]
    assert not draft_path.exists()
    with pytest.raises(KeyError):
        store.get_agent_authoring_draft(draft["draft_id"])
    assert store.get_run(run_id).run_id == run_id
    assert store.get_agent_run_snapshot(run_id)["validation_draft_id"] == draft["draft_id"]
    with store._connect() as connection:
        event = connection.execute(
            "SELECT action, detail_json FROM agent_management_events WHERE event_id = ?",
            (result["audit_event_id"],),
        ).fetchone()
    assert event["action"] == "draft_deleted"
    assert "deletable-agent" not in event["detail_json"]


def test_draft_delete_rejects_confirmation_conflict_and_active_validation(tmp_path: Path) -> None:
    service, store, _settings = _service(tmp_path)
    draft = asyncio.run(
        service.create(
            AgentAuthoringCreate(source="blank", agentId="guarded-agent", module="Common")
        )
    )
    with pytest.raises(AgentLifecycleError) as mismatch:
        service.delete_draft(
            draft["draft_id"],
            AgentDraftDeleteRequest(expectedRevision=1, confirmAgentId="other-agent"),
        )
    assert mismatch.value.code == "agent_draft_delete_confirmation_mismatch"

    with pytest.raises(AgentLifecycleError) as conflict:
        service.delete_draft(
            draft["draft_id"],
            AgentDraftDeleteRequest(expectedRevision=2, confirmAgentId="guarded-agent"),
        )
    assert conflict.value.code == "agent_draft_conflict"

    run_id = "run_active_validation"
    store.create_run(
        run_id,
        RunCreate(mode="agent", agentId="guarded-agent", input={}),
    )
    draft_row = store.get_agent_authoring_draft(draft["draft_id"])
    draft_row.update(status="validating", validation_run_id=run_id)
    store.save_agent_authoring_draft(draft_row)
    with pytest.raises(AgentLifecycleError) as active:
        service.delete_draft(
            draft["draft_id"],
            AgentDraftDeleteRequest(expectedRevision=1, confirmAgentId="guarded-agent"),
        )
    assert active.value.code == "agent_draft_validation_active"
    assert Path(draft["path"]).exists()


def test_unpublished_draft_listing_is_localized_and_excludes_published(tmp_path: Path) -> None:
    service, store, _settings = _service(tmp_path)
    draft = asyncio.run(
        service.create(
            AgentAuthoringCreate(source="blank", agentId="listed-agent", module="FI")
        )
    )
    listed = service.list_drafts("unpublished")
    assert listed[0]["agent_id"] == "listed-agent"
    assert listed[0]["module"] == "FI"
    assert listed[0]["title"]["zh"] == "新固定Agent"
    assert listed[0]["management"]["can_delete"] is True

    draft_row = store.get_agent_authoring_draft(draft["draft_id"])
    draft_row["status"] = "published"
    store.save_agent_authoring_draft(draft_row)
    assert service.list_drafts("unpublished") == []
    assert service.list_drafts("all")[0]["status"] == "published"

    with pytest.raises(AgentLifecycleError) as published:
        service.delete_draft(
            draft["draft_id"],
            AgentDraftDeleteRequest(expectedRevision=1, confirmAgentId="listed-agent"),
        )
    assert published.value.code == "agent_draft_published"


def test_draft_delete_rejects_path_outside_authoring_root(tmp_path: Path) -> None:
    service, store, _settings = _service(tmp_path)
    draft = asyncio.run(
        service.create(
            AgentAuthoringCreate(source="blank", agentId="path-guard-agent", module="Common")
        )
    )
    draft_row = store.get_agent_authoring_draft(draft["draft_id"])
    draft_row["path"] = str(tmp_path / "outside")
    store.save_agent_authoring_draft(draft_row)

    with pytest.raises(AgentLifecycleError) as invalid:
        service.delete_draft(
            draft["draft_id"],
            AgentDraftDeleteRequest(expectedRevision=1, confirmAgentId="path-guard-agent"),
        )
    assert invalid.value.code == "agent_draft_path_invalid"
    assert Path(draft["path"]).exists()


def test_draft_delete_restores_package_when_database_delete_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _store, _settings = _service(tmp_path)
    draft = asyncio.run(
        service.create(
            AgentAuthoringCreate(source="blank", agentId="restore-delete", module="Common")
        )
    )
    draft_path = Path(draft["path"])
    original_files = {
        item.relative_to(draft_path).as_posix(): item.read_bytes()
        for item in draft_path.rglob("*")
        if item.is_file()
    }

    def fail_delete(*args, **kwargs):
        raise RuntimeError("simulated database failure")

    monkeypatch.setattr(service.store, "delete_agent_authoring_draft", fail_delete)
    with pytest.raises(RuntimeError, match="simulated database failure"):
        service.delete_draft(
            draft["draft_id"],
            AgentDraftDeleteRequest(
                expectedRevision=draft["revision"], confirmAgentId="restore-delete"
            ),
        )

    assert service.get_draft(draft["draft_id"])["agent_id"] == "restore-delete"
    assert {
        item.relative_to(draft_path).as_posix(): item.read_bytes()
        for item in draft_path.rglob("*")
        if item.is_file()
    } == original_files


def test_managed_rule_is_scanned_and_runs_in_isolated_process() -> None:
    source = "from decimal import Decimal\n\ndef evaluate(inputs):\n    return {'total': str(Decimal(inputs['left']) + Decimal(inputs['right']))}\n"
    digest = source_digest(source)
    assert validate_managed_rule(source, expected_digest=digest)["ok"] is True
    assert execute_managed_rule(source, {"left": "1.20", "right": "2.30"}, expected_digest=digest) == {"total": "3.50"}

    with pytest.raises(ManagedRuleError):
        validate_managed_rule("def evaluate(inputs):\n    return open('secret').read()\n")


def test_managed_rule_preserves_unicode_across_isolated_process() -> None:
    source = "def evaluate(inputs):\n    return {'text': '中文验收'}\n"

    assert execute_managed_rule(
        source, {}, expected_digest=source_digest(source)
    ) == {"text": "中文验收"}


def test_managed_rule_reuses_identical_report_without_losing_rows_or_raising_limit():
    source = "def evaluate(inputs):\n    report = {'records': [{'text': 'a' * 1200} for i in range(1000)]}\n    return {'business_report': report, 'workflow_output': {'business_report': report}}\n"
    result = execute_managed_rule(source, {}, expected_digest=source_digest(source))
    assert len(result['business_report']['records']) == 1000
    assert result['business_report'] == result['workflow_output']['business_report']
    huge = "def evaluate(inputs):\n    return {'text': 'a' * 2100000}\n"
    with pytest.raises(ManagedRuleError, match='2 MB'):
        execute_managed_rule(huge, {}, expected_digest=source_digest(huge))


def test_managed_rule_exception_never_leaks_evidence_values():
    source = "def evaluate(inputs):\n    return inputs['private-reference-12345']\n"
    with pytest.raises(ManagedRuleError) as error:
        execute_managed_rule(source, {}, expected_digest=source_digest(source))
    assert 'private-reference-12345' not in str(error.value)


def test_inactive_agent_is_hidden_from_business_catalog_but_available_to_management(tmp_path: Path) -> None:
    service, _store, _settings = _service(tmp_path)
    manifest = _write_active_agent(service, tmp_path)
    directory = tmp_path / "agents" / "Common" / "managed-test-agent"
    service._write_json(
        directory / "publication.json",
        {
            "schemaVersion": 1,
            "agent_id": "managed-test-agent",
            "lifecycle_state": "inactive",
            "state": "inactive",
            "active_version": "1.0.0",
            "latest_version": "1.0.0",
            "active_digest": agent_digest(manifest),
        },
    )

    assert service.agents.list() == []
    managed = service.catalog("inactive")[0]
    assert managed["id"] == "managed-test-agent"
    assert managed["management"]["can_activate"] is True
    assert managed["management"]["activate_blockers"] == []


def test_inactive_blocked_agent_cannot_be_offered_for_activation(tmp_path: Path) -> None:
    service, _store, _settings = _service(tmp_path)
    manifest = _write_active_agent(service, tmp_path)
    manifest["validation"].update(verdict="BLOCKED", executable=False)
    directory = tmp_path / "agents" / "Common" / "managed-test-agent"
    service._write_json(directory / "agent.json", manifest)
    service._write_json(
        directory / "publication.json",
        {
            "schemaVersion": 1,
            "agent_id": "managed-test-agent",
            "lifecycle_state": "inactive",
            "state": "inactive",
            "active_version": "1.0.0",
            "latest_version": "1.0.0",
            "active_digest": agent_digest(manifest),
        },
    )

    managed = service.catalog("inactive")[0]["management"]
    assert managed["can_activate"] is False
    assert managed["activate_blockers"] == ["agent_validation_pass_required"]


@pytest.mark.parametrize("mode", ["deterministic_runtime", "three_stage"])
def test_metadata_only_version_reuses_pass_acceptance_and_publishes_local_commit(tmp_path: Path, mode: str) -> None:
    service, _store, _settings = _service(tmp_path)
    current = _write_active_agent(service, tmp_path)
    current["execution"]["relationshipPolicy"] = "advisory"
    current["validation"]["acceptanceMode"] = mode
    if mode == "three_stage":
        current["validation"]["freeQueryComparison"] = "MATCH"
    service._write_json(service.agents._path(current["slug"]), current)
    (tmp_path / ".gitignore").write_text(".local-data/\n.prototype/\n", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "Initial"], cwd=tmp_path, check=True, capture_output=True)

    draft = service.create_version_draft(
        "managed-test-agent",
        bump="patch",
        expected_version="1.0.0",
        expected_hash=agent_digest(current),
    )
    package = draft["package"]
    package["manifest"]["summary"]["en"] = "Updated documentation only."
    revised = service.update(
        draft["draft_id"],
        AgentDraftUpdate(
            expectedRevision=1,
            manifest=package["manifest"],
            readme=package["readme"],
            rules=package.get("rules") or "",
        ),
    )
    validated = service.validate(draft["draft_id"])
    assert validated["risk_class"] == "metadata_only"
    assert validated["validation"]["verdict"] == "PASS"

    result = service.publish(
        draft["draft_id"],
        AgentPublishRequest(
            expectedRevision=revised["revision"],
            targetVersion="1.0.1",
            activate=True,
            requestId=f"metadata-publish-{mode}",
        ),
        schedule_refresh=False,
    )
    assert result["active"] is True
    assert len(result["commit_sha"]) == 40
    assert service.agents.get("managed-test-agent")["version"] == "1.0.1"
    published = service.agents.get("managed-test-agent")["validation"]
    assert {k: v for k, v in published.items() if k != "documentationReuse"} == current["validation"]
    assert published["documentationReuse"]["sourceVersion"] == "1.0.0"
    assert published["documentationReuse"]["executionDigest"] == validated["validation"]["execution_digest"]
    assert published["testedAt"] != published["documentationReuse"]["reviewedAt"]
    assert validated["validation"]["sap_get_count"] == 0
    assert (tmp_path / "agents" / "Common" / "managed-test-agent" / "versions" / "1.0.0" / "agent.json").is_file()
    assert subprocess.run(["git", "status", "--porcelain"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout == ""


def _pending_inactive_version(tmp_path: Path, monkeypatch, *, publication_version: str = "1.0.1"):
    service, store, _settings = _service(tmp_path)
    current = _write_active_agent(service, tmp_path)
    draft = service.create_version_draft(
        current["slug"], bump="patch", expected_version="1.0.0",
        expected_hash=agent_digest(current),
    )
    directory = tmp_path / "agents" / "Common" / current["slug"]
    package = service._capture_package(directory)
    package["manifest"]["version"] = "1.0.1"
    service._write_package(directory / "versions" / "1.0.1", package)
    service._write_json(directory / "publication.json", {
        "schemaVersion": 1, "agent_id": current["slug"], "state": "active",
        "lifecycle_state": "active", "active_version": "1.0.0",
        "latest_version": "1.0.1", "active_digest": agent_digest(current),
    })
    stored = store.get_agent_authoring_draft(draft["draft_id"])
    stored.update(status="published", target_version="1.0.1")
    store.save_agent_authoring_draft(stored)
    publication = store.reserve_agent_operation(draft["draft_id"], 1, "publish", "publish-test", "publish-hash", allow_published=True)
    store.update_agent_operation(draft["draft_id"], publication["operation_id"], status="completed", detail={
        "result": {"publication_status": "published", "active": False, "version": publication_version, "commit_sha": "a" * 40}
    })
    (tmp_path / ".gitignore").write_text(".local-data/\n.prototype/\n", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "Initial"], cwd=tmp_path, check=True, capture_output=True)
    monkeypatch.setattr(service, "_validate_documentation_package", lambda _package: None)
    monkeypatch.setattr(service._site_release, "prepare", lambda *_args, **_kwargs: {"fingerprint": "test-build", "dist_path": "test"})
    monkeypatch.setattr(service._site_release, "switch", lambda *_args, **_kwargs: {"status": "completed"})
    return service, store, draft, current


def test_pending_activation_requires_matching_publication_and_blocks_uncertain_retry(tmp_path: Path, monkeypatch) -> None:
    mismatched = tmp_path / "mismatched"
    mismatched.mkdir()
    service, _store, _draft, _current = _pending_inactive_version(mismatched, monkeypatch, publication_version="9.9.9")
    assert service.catalog("active")[0]["pending_activation"] is None

    confirmed = tmp_path / "confirmed"
    confirmed.mkdir()
    service, store, draft, current = _pending_inactive_version(confirmed, monkeypatch)
    pending = service.catalog("active")[0]["pending_activation"]
    operation = store.reserve_agent_operation(draft["draft_id"], 1, "activate", "prior-activation", "prior-hash", allow_published=True)
    store.update_agent_operation(draft["draft_id"], operation["operation_id"], status="failed", detail={
        "activation_status": "unknown", "candidate_commit_sha": "b" * 40,
    })
    assert service.catalog("active")[0]["pending_activation"]["blockers"] == ["agent_activation_state_unconfirmed"]
    with pytest.raises(AgentLifecycleError, match="not confirmed") as exc:
        service.start_activation(draft["draft_id"], AgentDraftActivationRequest(
            requestId="different-request", expectedRevision=1,
            expectedVersion="1.0.0", expectedAgentHash=agent_digest(current),
            targetVersion="1.0.1", expectedTargetDigest=pending["digest"],
        ))
    assert exc.value.code == "agent_activation_state_unconfirmed"


def test_published_inactive_upgrade_is_visible_and_activates_without_switching_main(tmp_path: Path, monkeypatch) -> None:
    service, store, draft, current = _pending_inactive_version(tmp_path, monkeypatch)
    item = service.catalog("active")[0]
    pending = item["pending_activation"]
    assert pending["version"] == "1.0.1"
    assert pending["draft_id"] == draft["draft_id"]
    assert pending["can_activate"] is True
    payload = AgentDraftActivationRequest(
        requestId="activate-test", expectedRevision=1,
        expectedVersion="1.0.0", expectedAgentHash=agent_digest(current),
        targetVersion="1.0.1", expectedTargetDigest=pending["digest"],
    )

    async def activate():
        first = service.start_activation(draft["draft_id"], payload)
        duplicate = service.start_activation(draft["draft_id"], payload)
        assert duplicate["operation_id"] == first["operation_id"]
        await service._publication_tasks[first["operation_id"]]

    asyncio.run(activate())
    operation = store.latest_agent_operation(draft["draft_id"], "activate")
    assert operation["detail"]["result"]["site_refresh_status"] == "completed"
    assert service.agents.get(current["slug"])["version"] == "1.0.1"
    assert service.agents.lifecycle(current["slug"])["active_version"] == "1.0.1"
    assert service.agents.get_version(current["slug"], "1.0.0")["version"] == "1.0.0"
    assert service.catalog("active")[0]["pending_activation"] is None
    assert service.catalog("active")[0]["latest_activation"]["activation_status"] == "active"
    assert subprocess.run(["git", "branch", "--show-current"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip() == "main"
    assert subprocess.run(["git", "status", "--porcelain"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout == ""


def test_published_inactive_agent_without_active_version_can_be_activated(tmp_path: Path, monkeypatch) -> None:
    service, _store, draft, current = _pending_inactive_version(tmp_path, monkeypatch)
    directory = tmp_path / "agents" / "Common" / current["slug"]
    lifecycle = service.agents.lifecycle(current["slug"])
    service._activate_package(directory, directory / "versions" / "1.0.1", lifecycle)
    lifecycle.update(state="inactive", lifecycle_state="inactive", active_version=None, active_digest=None)
    service._write_json(directory / "publication.json", lifecycle)
    subprocess.run(["git", "add", "agents"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "Published inactive version"], cwd=tmp_path, check=True, capture_output=True)
    item = service.catalog("inactive")[0]
    pending = item["pending_activation"]
    assert pending["can_activate"] is True
    payload = AgentDraftActivationRequest(
        requestId="activate-first-version", expectedRevision=1,
        expectedVersion="1.0.1", expectedAgentHash=item["digest"],
        targetVersion="1.0.1", expectedTargetDigest=pending["digest"],
    )

    async def activate():
        operation = service.start_activation(draft["draft_id"], payload)
        await service._publication_tasks[operation["operation_id"]]

    asyncio.run(activate())
    assert service.agents.lifecycle(current["slug"])["active_version"] == "1.0.1"
    assert service.agents.lifecycle(current["slug"])["state"] == "active"


def test_activation_build_failure_keeps_old_version_and_main(tmp_path: Path, monkeypatch) -> None:
    from sap_business_agents_platform.site_release import SiteReleaseError

    service, store, draft, current = _pending_inactive_version(tmp_path, monkeypatch)
    monkeypatch.setattr(service._site_release, "prepare", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        SiteReleaseError("Build failed", code="site_build_failed", phase="building_site")
    ))
    before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()
    pending = service.catalog("active")[0]["pending_activation"]
    payload = AgentDraftActivationRequest(
        requestId="activate-build-failure", expectedRevision=1,
        expectedVersion="1.0.0", expectedAgentHash=agent_digest(current),
        targetVersion="1.0.1", expectedTargetDigest=pending["digest"],
    )

    async def activate():
        operation = service.start_activation(draft["draft_id"], payload)
        with pytest.raises(SiteReleaseError):
            await service._publication_tasks[operation["operation_id"]]

    asyncio.run(activate())
    assert store.latest_agent_operation(draft["draft_id"], "activate")["detail"]["failure_code"] == "site_build_failed"
    assert service.agents.get(current["slug"])["version"] == "1.0.0"
    assert service.agents.lifecycle(current["slug"])["active_version"] == "1.0.0"
    assert subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip() == before
    assert subprocess.run(["git", "branch", "--show-current"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip() == "main"


def test_activation_site_failure_keeps_activated_version_and_refresh_only_retries_site(tmp_path: Path, monkeypatch) -> None:
    service, _store, draft, current = _pending_inactive_version(tmp_path, monkeypatch)
    monkeypatch.setattr(service._site_release, "switch", lambda *_args, **_kwargs: {"status": "failed", "failure_code": "site_start_failed"})
    pending = service.catalog("active")[0]["pending_activation"]
    payload = AgentDraftActivationRequest(
        requestId="activate-site-failure", expectedRevision=1,
        expectedVersion="1.0.0", expectedAgentHash=agent_digest(current),
        targetVersion="1.0.1", expectedTargetDigest=pending["digest"],
    )

    async def activate():
        operation = service.start_activation(draft["draft_id"], payload)
        await service._publication_tasks[operation["operation_id"]]

    asyncio.run(activate())
    assert service.agents.lifecycle(current["slug"])["active_version"] == "1.0.1"
    assert service.get_draft(draft["draft_id"])["activation_operation"]["site_refresh_status"] == "failed"
    activation_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()
    monkeypatch.setattr(service._site_release, "switch", lambda *_args, **_kwargs: {"status": "completed"})

    async def refresh():
        operation = service.start_site_refresh(draft["draft_id"], AgentSiteRefreshRequest(requestId="refresh-activated-site"))
        await service._publication_tasks[operation["operation_id"]]

    asyncio.run(refresh())
    assert service.get_draft(draft["draft_id"])["publication_operation"]["site_refresh_status"] == "completed"
    assert subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip() == activation_sha


def test_presentation_gap_is_separate_from_execution_errors_and_blocks_acceptance_reuse(tmp_path: Path) -> None:
    service, _store, _settings = _service(tmp_path)
    current = _write_active_agent(service, tmp_path)
    draft = service.create_version_draft(
        current["slug"],
        bump="patch",
        expected_version=current["version"],
        expected_hash=agent_digest(current),
    )
    package = draft["package"]
    package["manifest"]["owner"] = "Unassigned"
    revised = service.update(
        draft["draft_id"],
        AgentDraftUpdate(
            expectedRevision=1,
            manifest=package["manifest"],
            readme=package["readme"],
            rules="",
        ),
    )

    checked = service.validate(revised["draft_id"])

    assert checked["status"] == "validated"
    assert checked["static_checks"]["errors"] == []
    assert checked["static_checks"]["presentation_contract"]["status"] == "needs_input"
    assert "agent_presentation_contract_invalid" in checked["publishability"]["blockers"]
    assert checked["acceptance"]["verdict"] == "NOT_TESTED"


def test_published_catalog_module_changes_without_touching_agent_or_acceptance(tmp_path: Path) -> None:
    service, _store, _settings = _service(tmp_path)
    current = _write_active_agent(service, tmp_path)
    original_hash = agent_digest(current)
    original_validation = json.loads(json.dumps(current["validation"]))
    (tmp_path / ".gitignore").write_text(".local-data/\n.prototype/\n", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "Initial"], cwd=tmp_path, check=True, capture_output=True)

    result = service.set_catalog_module(
        current["slug"],
        AgentCatalogModuleUpdate(
            module="MM",
            expectedVersion=current["version"],
            expectedAgentHash=original_hash,
            expectedCatalogRevision=1,
        ),
    )

    reloaded = service.agents.get(current["slug"])
    assert result["catalog_module"] == "MM"
    assert result["catalog_revision"] == 2
    assert result["acceptance_reused"] is True
    assert result["reload_required"] is True
    assert service.agents.catalog_module(current["slug"]) == "MM"
    assert service.agents.repository_module(current["slug"]) == "Common"
    assert service.catalog("active")[0]["module"] == "MM"
    projected = BusinessAgentPluginProvider(service.agents).list()[0]
    assert projected["module"] == "MM"
    assert projected["catalog_module"] == "MM"
    assert projected["repository_module"] == "Common"
    assert BusinessAgentPluginProvider(service.agents).get(current["slug"])["module"] == "Common"
    assert reloaded["module"] == "Common"
    assert reloaded["sapModules"] == current["sapModules"]
    assert reloaded["validation"] == original_validation
    assert agent_digest(reloaded) == original_hash
    assert subprocess.run(["git", "status", "--porcelain"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout == ""

    version_draft = service.create_version_draft(
        current["slug"],
        bump="patch",
        expected_version=current["version"],
        expected_hash=original_hash,
    )
    assert version_draft["catalog_module"] == "MM"
    assert version_draft["package"]["manifest"]["module"] == "Common"
    assert version_draft["has_publishable_changes"] is False

    clone = asyncio.run(
        service.create(
            AgentAuthoringCreate(
                source="clone",
                sourceAgentId=current["slug"],
                agentId="catalog-module-clone",
            )
        )
    )
    assert clone["catalog_module"] == "MM"
    assert clone["package"]["manifest"]["module"] == "MM"

    reclassified_draft = service.set_draft_catalog_module(
        version_draft["draft_id"],
        AgentDraftCatalogModuleUpdate(
            module="FI",
            expectedRevision=version_draft["revision"],
            expectedCatalogRevision=2,
        ),
    )
    assert reclassified_draft["revision"] == version_draft["revision"]
    assert reclassified_draft["catalog_module"] == "FI"
    assert reclassified_draft["package"]["manifest"]["module"] == "Common"
    assert reclassified_draft["has_publishable_changes"] is False

    with pytest.raises(AgentLifecycleError) as conflict:
        service.set_catalog_module(
            current["slug"],
            AgentCatalogModuleUpdate(
                module="FI",
                expectedVersion=current["version"],
                expectedAgentHash=original_hash,
                expectedCatalogRevision=1,
            ),
        )
    assert conflict.value.code == "agent_catalog_module_conflict"


def test_new_agent_draft_module_revision_preserves_validation_evidence(tmp_path: Path) -> None:
    from tests.test_acceptance_contract import sample_manifest, sample_result
    from sap_business_agents_platform.models import RunResult, RunMode
    service, store, _settings = _service(tmp_path)
    draft = asyncio.run(
        service.create(
            AgentAuthoringCreate(source="blank", agentId="module-draft-agent", module="Common")
        )
    )
    package = draft["package"]
    package["manifest"]["execution"].update(sample_manifest()["execution"])
    for key in package["manifest"]["execution"]["outputSchema"]["properties"]:
        package["manifest"]["execution"]["outputMapping"][key] = "{{steps." + package["manifest"]["execution"]["steps"][0]["id"] + ".output." + key + "}}"
    package["manifest"]["outputs"] = {locale: [schema["title"][locale] for schema in package["manifest"]["execution"]["outputSchema"]["properties"].values()] for locale in ("zh", "en")}
    package["manifest"]["owner"] = "Test business domain"
    package["manifest"]["workflow"][0]["operations"] = {
        "zh": ["核对输入并生成确定性业务结果。"],
        "en": ["Check input and produce a deterministic business result."],
    }
    draft = service.update(
        draft["draft_id"],
        AgentDraftUpdate(
            expectedRevision=1,
            manifest=package["manifest"],
            readme=package["readme"],
            rules="",
        ),
    )
    stored = store.get_agent_authoring_draft(draft["draft_id"])
    store.create_run("module-trial", RunCreate(mode=RunMode.agent, agentId=draft["agent_id"]))
    store.update_run("module-trial", result_json=RunResult(run_id="module-trial", mode=RunMode.agent, **sample_result()).model_dump(mode="json"), status="completed")
    stored["status"] = "validated"
    stored["validation"] = {
        "type": "formal_acceptance",
        "verdict": "PASS",
        "revision": 2,
        "execution_digest": agent_execution_digest(
            draft["package"]["manifest"], draft["package"].get("rules")
        ),
        "executable": True,
        "fixedAgentComparison": "MATCH",
        "acceptanceMode": "deterministic_runtime",
        "blockingLimitations": [],
    }
    stored["metadata"] = {
        **stored.get("metadata", {}),
        "trial": {
            "run_id": "module-trial",
            "revision": 2,
            "verdict": "PASS",
            "business_output_available": True,
            "output_schema_valid": True,
            "read_only_audit": True,
        },
    }
    store.save_agent_authoring_draft(stored, expected_revision=2)

    updated = service.set_draft_catalog_module(
        draft["draft_id"],
        AgentDraftCatalogModuleUpdate(module="MM", expectedRevision=2),
    )

    assert updated["revision"] == 3
    assert updated["catalog_module"] == "MM"
    assert updated["package"]["manifest"]["module"] == "MM"
    assert updated["package"]["manifest"]["sapModules"] == ["Common"]
    assert updated["trial"]["catalog_metadata_revision"] == 3
    assert updated["validation"]["verdict"] == "PASS"
    assert updated["acceptance"]["verdict"] == "PASS"


def test_permanent_delete_is_blocked_while_agent_is_active(tmp_path: Path) -> None:
    service, _store, _settings = _service(tmp_path)
    _write_active_agent(service, tmp_path)
    assert "agent_must_be_inactive" in service._delete_blockers("managed-test-agent")


def test_documentation_reuse_rejects_changed_acceptance_before_git(tmp_path: Path):
    service, _, _ = _service(tmp_path)
    current = _write_active_agent(service, tmp_path)
    draft = service.create_version_draft(current["slug"], bump="patch", expected_version=current["version"], expected_hash=agent_digest(current))
    service.validate(draft["draft_id"])
    current["validation"]["testedAt"] = "2026-02-01T00:00:00Z"
    service._write_json(service.agents._path(current["slug"]), current)
    with pytest.raises(AgentLifecycleError) as error:
        service.publish(draft["draft_id"], AgentPublishRequest(expectedRevision=1, targetVersion="1.0.1", requestId="stale-acceptance"))
    assert error.value.code == "agent_validation_report_conflict"
    assert not (tmp_path / ".git").exists()


def test_publication_failure_is_persisted_as_failed_not_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, store, _settings = _service(tmp_path)
    draft = asyncio.run(
        service.create(
            AgentAuthoringCreate(
                source="blank",
                agentId="publication-failure-agent",
                module="Common",
                title={"zh": "测试", "en": "Test"},
            )
        )
    )

    def fail(*_args, **_kwargs):
        raise AgentLifecycleError("candidate build failed", code="site_build_failed")

    monkeypatch.setattr(service, "_publish_owned", fail)
    with pytest.raises(AgentLifecycleError) as failure:
        service.publish(
            draft["draft_id"],
            AgentPublishRequest(
                expectedRevision=draft["revision"],
                requestId="publication-failure",
                targetVersion="0.1.0",
                activate=True,
            ),
        )
    assert failure.value.code == "site_build_failed"
    operation = store.latest_agent_operation(draft["draft_id"], "publish")
    assert operation is not None
    assert operation["status"] == "failed"
    assert operation["detail"]["publication_status"] == "failed"
    assert operation["detail"]["failure_code"] == "site_build_failed"


def test_documentation_package_requires_full_catalog_and_report(tmp_path: Path):
    service, _, _ = _service(tmp_path)
    _write_active_agent(service, tmp_path)
    package = service._capture_package(tmp_path / "agents/Common/managed-test-agent")
    service._validate_documentation_package(package)
    del package["manifest"]["validation"]["testedAt"]
    with pytest.raises(AgentLifecycleError) as error:
        service._validate_documentation_package(package)
    assert error.value.code == "agent_package_invalid"


def test_first_publication_adds_missing_generated_facts_block_without_rewriting_readme():
    original = "# New Agent\n\nHuman-authored usage notes.\n"

    prepared = AgentLifecycleService._publication_readme_with_facts_block(original)

    assert prepared.startswith(original)
    assert prepared.count("<!-- generated:facts:start -->") == 1
    assert prepared.count("<!-- generated:facts:end -->") == 1
    assert AgentLifecycleService._publication_readme_with_facts_block(prepared) == prepared


@pytest.mark.parametrize(
    "readme",
    [
        "# Agent\n\n<!-- generated:facts:start -->\n",
        "# Agent\n\n<!-- generated:facts:end -->\n",
        (
            "# Agent\n\n<!-- generated:facts:start -->\n"
            "<!-- generated:facts:start -->\n<!-- generated:facts:end -->\n"
        ),
        "# Agent\n\n<!-- generated:facts:end -->\n<!-- generated:facts:start -->\n",
    ],
)
def test_publication_rejects_incomplete_duplicate_or_reversed_facts_blocks(readme: str):
    with pytest.raises(AgentLifecycleError) as error:
        AgentLifecycleService._publication_readme_with_facts_block(readme)

    assert error.value.code == "agent_documentation_block_invalid"


def test_publication_capture_excludes_runtime_cache_and_local_environment(tmp_path: Path):
    service, _, _ = _service(tmp_path)
    _write_active_agent(service, tmp_path)
    directory = tmp_path / "agents/Common/managed-test-agent"
    (directory / "__pycache__").mkdir()
    (directory / "__pycache__/test.pyc").write_bytes(b"cache")
    (directory / ".env").write_text("TEST_ONLY=not-a-real-secret")
    package = service._capture_package(directory)
    assert not any("__pycache__" in p or p == ".env" for p in package["files"])
    archive = directory / "versions/1.0.0"
    service._copy_current_package(directory, archive)
    assert not (archive / ".env").exists()
    assert not (archive / "__pycache__").exists()
