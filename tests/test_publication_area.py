"""Only isolated temporary Git repositories and synthetic business objects."""
from dataclasses import replace
import asyncio
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path

import pytest

from sap_business_agents_platform.agent_publication import AgentPublicationWorkspace, PublicationInfrastructureError, validate_publication_root
from sap_business_agents_platform.agent_lifecycle import AgentLifecycleService
from sap_business_agents_platform.manifests import AgentRepository
from sap_business_agents_platform.workflows import agent_digest
from sap_business_agents_platform.models import AgentAuthoringCreate, AgentDraftUpdate, AgentPublishRequest
from tests.test_agent_publication import _git, _repository
from tests.test_agent_lifecycle import _service, _write_active_agent, _Unused


def split_dirty(dev):
    official = dev.parent / (dev.name + "-published")
    _git(dev, "switch", "-c", "codex/development")
    _git(dev, "worktree", "add", str(official), "main")
    (dev / "README.md").write_text("staged\n", encoding="utf-8")
    _git(dev, "add", "README.md")
    (dev / "README.md").write_text("unstaged\n", encoding="utf-8")
    (dev / "new-development.py").write_text("private_development = 1\n", encoding="utf-8")
    return official


def snapshot(dev):
    return (_git(dev, "diff", "--cached"), _git(dev, "diff"), _git(dev, "ls-files", "--others", "--exclude-standard"),
            (dev / "new-development.py").read_bytes(), _git(dev, "rev-parse", "HEAD"))


def test_dirty_dev_agent_publish_review_and_other_drafts_are_isolated(tmp_path):
    dev = tmp_path / "development"
    dev.mkdir()
    old, store, settings = _service(dev)
    manifest = _write_active_agent(old, dev)
    (dev / ".gitignore").write_text(".local-data/\n.prototype/\n", encoding="utf-8")
    _git(dev, "init", "-b", "main")
    _git(dev, "config", "user.email", "test@example.invalid")
    _git(dev, "config", "user.name", "Test")
    _git(dev, "add", ".")
    _git(dev, "commit", "-m", "Initial")
    official = split_dirty(dev)
    settings = replace(settings, publication_root=official)
    repo = AgentRepository(official / "agents", publication_store=store)
    service = AgentLifecycleService(settings, store, repo, _Unused(), _Unused(), _Unused())
    before = snapshot(dev)
    others = [asyncio.run(service.create(AgentAuthoringCreate(source="blank", agentId=slug, module="Common")))
              for slug in ("offline-a", "offline-c")]
    originals = [store.get_agent_authoring_draft(sibling["draft_id"]) for sibling in others]
    assert service.catalog()[0]["publication_evidence"] == "needs_review"  # sample PASS is not a publish receipt
    assert not repo.executable() and repo.snapshot(manifest["slug"])["publication_evidence"] == "needs_review"
    draft = service.create_version_draft(manifest["slug"], bump="patch", expected_version="1.0.0", expected_hash=agent_digest(manifest))
    package = draft["package"]
    package["manifest"]["summary"]["en"] = "Offline editorial change only."
    revised = service.update(draft["draft_id"], AgentDraftUpdate(expectedRevision=1, manifest=package["manifest"],
                             readme=package["readme"], rules=package.get("rules") or ""))
    checked = service.validate(draft["draft_id"])
    assert checked["validation"]["verdict"] == "PASS"
    assert not (settings.data_root / "publication-worktrees").exists()
    request = AgentPublishRequest(expectedRevision=revised["revision"], targetVersion="1.0.1", activate=True, requestId="split-agent-offline")
    result = service.publish(draft["draft_id"], request, schedule_refresh=False)
    assert result["commit_sha"] == _git(official, "rev-parse", "HEAD")
    assert service.publish(draft["draft_id"], request, schedule_refresh=False)["commit_sha"] == result["commit_sha"]
    assert service.catalog()[0]["publication_evidence"] == "published"
    assert [agent["slug"] for agent in repo.executable()] == [manifest["slug"]]
    assert [store.get_agent_authoring_draft(sibling["draft_id"]) for sibling in others] == originals
    assert service.agents.get(manifest["slug"])["version"] == "1.0.1"
    assert snapshot(dev) == before
    assert not (official / "new-development.py").exists()
    assert _git(official, "status", "--porcelain") == ""
    assert list((settings.data_root / "publication-worktrees").iterdir()) == []


def test_reviewed_catalog_test_is_bound_to_commit_index_and_working_bytes(tmp_path):
    from sap_business_agents_platform.publication_migration import _git as raw, preflight
    dev = _repository(tmp_path)
    name = "agents/Common/sample-agent/tests/test_offline.py"
    target = dev / name
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(b"def test_current(): assert 1\n")
    _git(dev, "add", name)
    _git(dev, "commit", "-m", "Test baseline")
    head = _git(dev, "rev-parse", "HEAD")
    target.write_bytes(b"def test_current(): assert 2\n")
    digest = lambda v: hashlib.sha256(v).hexdigest()
    proof = {name: {"head": head, "base_sha256": digest(raw(dev, "cat-file", "blob", head + ":" + name)),
                    "index_sha256": digest(raw(dev, "cat-file", "blob", ":" + name)), "worktree_sha256": digest(target.read_bytes())}}
    check = lambda reviews: preflight(dev, tmp_path / "official", reviewed_tests=reviews)["blockers"]
    assert "verify_catalog_differences" in check({})
    assert not check(proof)
    target.write_bytes(target.read_bytes() + b"# drift\n")
    assert "verify_catalog_differences" in check(proof)
    target.write_bytes(b"def test_current(): assert 2\n")
    _git(dev, "add", name)
    assert "verify_catalog_differences" in check(proof)
    proof[name]["index_sha256"] = digest(raw(dev, "cat-file", "blob", ":" + name))
    assert not check(proof)
    extra = target.parent.parent / "rules.py"
    extra.write_bytes(b"changed = True\n")
    assert "verify_catalog_differences" in check({**proof, extra.relative_to(dev).as_posix(): proof[name]})


def test_launcher_resolves_publication_setting_without_importing_the_api(tmp_path):
    import os
    import subprocess
    import sys
    dev = _repository(tmp_path)
    official = split_dirty(dev)
    launcher = Path(__file__).resolve().parents[1] / "scripts/service-startup.py"
    probe = """
import os, runpy, sys
from pathlib import Path
resolve = runpy.run_path(sys.argv[1])['settings_for']
try:
    settings = resolve(Path(sys.argv[2]))
except Exception as exc:
    assert getattr(exc,'code',None) == sys.argv[3], (type(exc).__name__, str(exc))
else:
    assert sys.argv[3] == 'ok' and settings.catalog_root == Path(os.environ['SAPBA_PUBLICATION_ROOT'])
assert 'sap_business_agents_platform.app' not in sys.modules
"""
    for target, expected in ((official, "ok"), (tmp_path / "missing", "publication_root_invalid"),
                             (dev, "publication_root_invalid"), (None, "publication_root_required")):
        env = {k:v for k,v in os.environ.items() if k != "SAPBA_PUBLICATION_ROOT"}
        if target is not None:
            env["SAPBA_PUBLICATION_ROOT"] = str(target)
        subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(launcher), str(dev), expected],
                       env=env, check=True, timeout=30)


def test_legacy_activation_requires_receipt_version_check_and_unchanged_business_files(tmp_path):
    from sap_business_agents_platform.acceptance import agent_execution_digest
    from sap_business_agents_platform.publication_evidence import agent_status
    dev = _repository(tmp_path)
    rel = Path("agents/Common/sample-agent/agent.json")
    p = dev / rel.parent
    def write(path, value):
        path.write_text(json.dumps(value), encoding="utf-8")
    def commit(msg):
        _git(dev, "add", ".")
        _git(dev, "commit", "-m", msg)
        return _git(dev, "rev-parse", "HEAD")
    slug, version = "sample-agent", "1.0.0"
    v = {"verdict":"PASS","executable":True,"testedAt":"2026-01-01","fixedAgentComparison":"MATCH",
         "freeQueryComparison":"NOT_TESTED","acceptanceMode":"deterministic_runtime","blockingLimitations":[],
         "reportPath":"docs/review.md","evidenceScope":"direct_sap_baseline_fixed_agent_frontend",
         "candidateLifecycleState":"validated_pending_activation"}
    manifest = {"slug":slug,"version":version,"execution":{"input":"retained"},"validation":v}
    write(dev / rel, manifest)
    (p / "docs").mkdir()
    (p / "docs/review.md").write_text("Preserved original review.",encoding="utf-8")
    write(p / "validation.json", {**v,"agentExecutionDigest":agent_execution_digest(manifest)})
    write(p / "publication.json", {"agent_id":slug,"latest_version":version,"state":"inactive"})
    commit("Prepared, not active")
    branch = "codex/agent-sample-agent-activate-v1.0.0-aabbccdd"
    digest = agent_digest(manifest)
    write(p / "publication.json", {"agent_id":slug,"latest_version":version,"active_version":version,
          "active_digest":digest,"activated_at":"2026-01-02","lifecycle_state":"active","git_branch":branch})
    sha = commit("Activate sample-agent v1.0.0")
    key = (slug,version,digest,"activated")
    receipts = {key:[(sha,branch)]}
    def status(r=receipts):
        return agent_status(dev,rel,json.loads((dev / rel).read_bytes()),r)
    assert status({}) == status({key:[(sha,"wrong-branch")]}) == "needs_review"
    assert status() == "published"
    write(dev / rel, {**manifest, "validation":{**v,"evidenceScope":"bounded"}})
    assert status() == "needs_review"  # an uncommitted change is not the correction
    commit("Normalize the old scope label")
    assert status() == "published"
    write(dev / rel, {**manifest,"validation":{**v,"evidenceScope":"complete"}})
    assert status() == "needs_review"
    write(dev / rel, manifest)
    (p / "rules.py").write_text("changed = True",encoding="utf-8")
    assert status() == "needs_review"
    (p / "rules.py").unlink()
    (p / "docs/review.md").write_text("different review",encoding="utf-8")
    assert status() == "needs_review"


def test_migration_keeps_the_index_unstaged_and_untracked_bytes(tmp_path):
    from sap_business_agents_platform.publication_migration import preflight, split_at_snapshot
    dev = _repository(tmp_path)
    official = tmp_path / "official"
    (dev / "README.md").write_text("one", encoding="utf-8")
    _git(dev, "add", "README.md")
    (dev / "README.md").write_text("two", encoding="utf-8")
    (dev / "new-development.py").write_bytes(b"offline\n")
    before = snapshot(dev)
    expected = preflight(dev, official)
    assert not expected["blockers"] and not official.exists()
    (dev / "agents/Common/sample-agent/extra").write_bytes(b"unreviewed")
    assert "verify_catalog_differences" in preflight(dev, official)["blockers"]
    with pytest.raises(PublicationInfrastructureError):
        split_at_snapshot(dev, official, expected, maintenance_guard=nullcontext)
    assert _git(dev, "branch", "--show-current") == "main" and not official.exists()
    (dev / "agents/Common/sample-agent/extra").unlink()
    split_at_snapshot(dev, official, expected, maintenance_guard=nullcontext)
    assert _git(dev, "branch", "--show-current") == "codex/development"
    assert snapshot(dev) == before and _git(official, "rev-parse", "HEAD") == expected["head"]
    assert _git(official, "status", "--porcelain") == ""


def test_only_target_catalog_rows_not_unrelated_readme_changes_can_be_committed(tmp_path):
    dev = _repository(tmp_path)
    index = dev / "README.md"
    index.write_text("# Existing guide\n", encoding="utf-8")
    _git(dev, "add", "README.md")
    _git(dev, "commit", "-m", "Index")
    official = split_dirty(dev)
    ws = AgentPublicationWorkspace(official, tmp_path / "data")
    base = ws.assert_clean_main()
    work = ws.create("index-test", "codex/index-test", base)
    try:
        row = "| FI | [Sample](agents/Common/sample-agent/README.md) | 1.0.0 |\n"
        target = work / "README.md"
        target.write_text("unrelated prose\n" + row, encoding="utf-8")
        with pytest.raises(PublicationInfrastructureError) as bad:
            ws.commit(work, "invalid", Path("agents/Common/sample-agent"))
        assert bad.value.code == "git_publication_scope_invalid"
        target.write_text("# Existing guide\n" + row, encoding="utf-8")
        assert ws.commit(work, "catalog row only", Path("agents/Common/sample-agent")) != base
    finally:
        ws.cleanup(work)


def test_catalog_refresh_uses_attested_live_ui_not_main_or_development(tmp_path, monkeypatch):
    from sap_business_agents_platform.publication_site import register_source
    from sap_business_agents_platform.site_release import SiteReleaseError, SiteReleaseManager
    dev = _repository(tmp_path)
    official = split_dirty(dev)
    data = tmp_path / "offline-data"
    manager = SiteReleaseManager(dev, data, publication_root=official)
    monkeypatch.setattr(manager, "verify_serving_base", lambda fingerprint: fingerprint == key or pytest.fail("wrong live site"))
    live = tmp_path / "audited-inputs"
    key = "a" * 64
    dist = data / "site-builds" / key / "dist"
    dist.mkdir(parents=True)
    def write(path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return hashlib.sha256(content).hexdigest()
    def persist(path, obj):
        return write(path, json.dumps(obj).encode())
    packages = {"node_modules/astro":{"version":"1","integrity":"offline-test-only"}}
    lock = json.dumps({"lockfileVersion":3,"packages":packages}).encode()
    index = {path:write(live / path, raw) for path,raw in {"site/package.json":b"{}", "site/package-lock.json":lock,
             "site/astro.config.mjs":b"// installed UI", "site/src/WorkAssistant.tsx":b"live UI not yet in main"}.items()}
    write(dev / "site/package-lock.json", b"unrelated development lock")
    persist(live / "site/node_modules/.package-lock.json", {"packages":packages})
    persist(live / "site/node_modules/astro/package.json", {"version":"1"})
    write(dev / "site/src/WorkAssistant.tsx", b"unreleased code")
    outputs = {"sapba-build.json":persist(dist / "sapba-build.json", {"fingerprint":key}), "index.html":write(dist / "index.html", b"old")}
    persist(dist.parents[1] / "current.json", {"fingerprint":key, "dist_path":str(dist)})
    manifest, receipt = live / "index.json", live / "proof.json"
    mh, rh = persist(manifest,index), persist(receipt,{"fingerprint":key,"files":outputs})
    args = dict(operation_id="offline-only",agent_id="sample-agent",version="1",catalog_module="Common")
    with pytest.raises(SiteReleaseError):
        manager.prepare(official, **args)
    register_source(data, live, manifest, mh, receipt, rh, build_site=live / "site")
    def build(stage, **kw):
        assert (stage / "site/src/WorkAssistant.tsx").read_bytes() == b"live UI not yet in main"
        assert (stage / "agents/Common/sample-agent/agent.json").read_bytes() == (official / "agents/Common/sample-agent/agent.json").read_bytes()
        assert not (stage / "new-development.py").exists()
        next_key = "b" * 64
        next_dist = data / "site-builds" / next_key / "dist"
        persist(next_dist / "sapba-build.json", {"fingerprint":next_key})
        return {"fingerprint":next_key,"dist_path":str(next_dist)}
    monkeypatch.setattr(manager, "_prepare", build)
    result = manager.prepare(official, **args)
    assert result["base_site"] == key and manager.current_fingerprint() == key
    write(dist / "index.html", b"changed since approval")
    with pytest.raises(SiteReleaseError) as exc:
        manager.prepare(official, **args)
    assert exc.value.code == "site_publication_base_changed"


def test_competing_candidates_dirty_official_and_wrong_checkout(tmp_path):
    dev = _repository(tmp_path)
    official = split_dirty(dev)
    before = snapshot(dev)
    validate_publication_root(dev, official)
    for wrong in (dev, tmp_path / "absent", official / "agents"):
        with pytest.raises(PublicationInfrastructureError):
            validate_publication_root(dev, wrong)
    workspace = AgentPublicationWorkspace(official, tmp_path / "test-data")
    base = workspace.assert_clean_main()
    candidates = []
    for name in ("B", "C"):
        wt = workspace.create("test-" + name, "codex/candidate-" + name, base)
        package = Path("agents/Common/sample-agent")
        (wt / package / "README.md").write_text(name, encoding="utf-8")
        candidates.append(workspace.commit(wt, name, package))
        workspace.cleanup(wt)
    extra = official / "unrelated"
    extra.write_text("do not silently delete", encoding="utf-8")
    with pytest.raises(PublicationInfrastructureError, match="clean") as exc:
        workspace.fast_forward(candidates[0], base)
    assert exc.value.code == "git_worktree_dirty"
    extra.unlink()
    workspace.fast_forward(candidates[0], base)
    with pytest.raises(PublicationInfrastructureError) as exc:
        workspace.fast_forward(candidates[1], base)
    assert exc.value.code == "git_publication_base_changed"
    assert _git(official, "rev-parse", "HEAD") == candidates[0]
    assert not workspace.is_merged(candidates[1])
    assert snapshot(dev) == before
    from sap_business_agents_platform.config import Settings
    with pytest.raises(PublicationInfrastructureError) as missing:
        Settings(repository_root=dev, data_root=tmp_path / "data", draft_root=tmp_path / "drafts")
    assert missing.value.code == "publication_root_required"


@pytest.mark.parametrize("scenario", ["normal", "stale", "lost_reply"])
def test_exact_trial_review_is_rechecked_at_final_merge(tmp_path, monkeypatch, scenario):
    from tests.test_codex_trial_review import setup, submit, result
    from sap_business_agents_platform.agent_lifecycle import AgentLifecycleError
    dev = tmp_path / "dev"
    dev.mkdir()
    async def prepare():
        service, did = await setup(dev, [result()])
        _, draft = await submit(service, did)
        return service, did, draft
    old, did, draft = asyncio.run(prepare())
    module = dev / "agents/Common"
    module.mkdir(parents=True, exist_ok=True)
    (module / "README.md").write_text("Offline fixture", encoding="utf-8")
    (dev / ".gitignore").write_text(".local-data/\n.prototype/\n", encoding="utf-8")
    _git(dev,"init","-b","main")
    _git(dev,"config","user.name","Offline")
    _git(dev,"config","user.email","fixture@example.invalid")
    _git(dev,"add",".gitignore","agents/Common/README.md")
    _git(dev,"commit","-m","Initial")
    official = split_dirty(dev)
    service = AgentLifecycleService(replace(old.settings, publication_root=official), old.store,
                    AgentRepository(official / "agents", publication_store=old.store), old.workflows, old.coordinator, old.runtime)
    base = _git(official, "rev-parse", "HEAD")
    request = AgentPublishRequest(expectedRevision=draft["revision"], targetVersion="0.1.0",
                                  validationReportDigest=draft["acceptance"]["report_digest"], activate=False, requestId="offline-reviewed")
    if scenario == "stale":
        commit = service._publication_workspace.commit
        def changed_after_prepare(*args):
            sha = commit(*args)
            with old.store._connect() as connection:
                cursor = connection.execute("UPDATE agent_conversation_turns SET decision_json=json_set(decision_json,'$.review.state','question') WHERE draft_id=? AND json_extract(decision_json,'$.review.state')='passed'", (did,))
                assert cursor.rowcount == 1
            return sha
        monkeypatch.setattr(service._publication_workspace, "commit", changed_after_prepare)
        with pytest.raises(AgentLifecycleError):
            service.publish(did, request, schedule_refresh=False)
        assert _git(official, "rev-parse", "HEAD") == base and old.store.get_agent_authoring_draft(did)["status"] != "published"
    elif scenario == "lost_reply":
        with monkeypatch.context() as m:
            def lost(*args, **kwargs):
                raise OSError("injected post-merge disconnect")
            m.setattr(service, "_audit", lost)
            with pytest.raises(AgentLifecycleError):
                service.publish(did, request, schedule_refresh=False)
        sha = _git(official, "rev-parse", "HEAD")
        prior = old.store.latest_agent_operation(did, "publish")
        assert sha != base and prior["detail"]["projection_pending"] and prior["detail"]["publication_status"] == "published"
        with pytest.raises(AgentLifecycleError):
            service.publish(did, request.model_copy(update={"request_id":"do-not-duplicate"}), schedule_refresh=False)
        service.reconcile_publications()
        assert old.store.get_agent_authoring_draft(did)["status"] == "published"
        assert old.store.latest_agent_operation(did, "publish")["status"] == "completed"
        assert _git(official, "rev-parse", "HEAD") == sha
    else:
        receipt = service.publish(did, request, schedule_refresh=False)
        assert receipt["commit_sha"] == _git(official, "rev-parse", "HEAD") != base
        assert receipt["active"] is False and len(old.runtime.calls) == 1
