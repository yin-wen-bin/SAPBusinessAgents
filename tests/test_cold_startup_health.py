"""Offline startup diagnostics and liveness; do not launch a real SDK or SAP client."""
import asyncio
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sap_business_agents_platform import app as app_module
from sap_business_agents_platform import cli, startup_control
from sap_business_agents_platform.config import Settings
from sap_business_agents_platform.database import RunStore
from sap_business_agents_platform.models import RunCreate, RunMode, RunStatus
from sap_business_agents_platform.plugins import (
    BusinessAgentPluginProvider,
    PluginError,
    PluginManager,
    official_plugin_manifests,
)
from tests.test_startup_versioning import launcher


def test_frozen_serve_includes_early_timings_in_health(tmp_path, monkeypatch, capsys):
    manifest = {"digest": "frozen", "files": {"scripts/run_three_stage_acceptance.py": "checked"}}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    checks = []

    def environment(*_):
        checks.append("environment")
        return {"python": sys.executable, "digest": "environment"}

    monkeypatch.setattr(launcher, "release_environment", environment)
    monkeypatch.setattr(launcher, "verify_archive", lambda *_: checks.append("archive"))
    monkeypatch.setattr(launcher, "_bind_verified_imports", lambda *_: checks.append("campaign"))
    monkeypatch.setattr(launcher, "verify_loaded_sources", lambda *_: checks.append("imports"))
    monkeypatch.setattr(cli, "configure_internal_api_url", lambda *_: None)
    monkeypatch.setattr(startup_control, "_binding", None)
    monkeypatch.setattr(startup_control, "install_barrier", lambda *_: checks.append("barrier"))
    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls, root: SimpleNamespace()))
    application = FastAPI()

    @application.get("/api/health")
    async def health():
        return {"ok": True}

    monkeypatch.setattr(app_module, "create_app", lambda _: application)
    responses = []

    def listen(app, *, host, port):
        checks.append("listen")
        assert (host, port) == ("127.0.0.1", 9876)
        with TestClient(app) as client:
            responses.append(client.get("/api/health").json())

    monkeypatch.setattr(uvicorn, "run", listen)
    launcher.serve(SimpleNamespace(root=tmp_path, archive=tmp_path, port=9876))
    assert checks == ["environment", "archive", "campaign", "imports", "barrier", "listen"]
    binding = responses[0]["startup_binding"]
    assert binding["verified"] and binding["environment_digest"] == "environment"
    phases = binding["phases_ms"]
    assert {
        "release_manifest", "environment_verification", "source_archive_verification",
        "campaign_helper_import", "application_imports", "loaded_source_verification",
        "server_import", "settings_loading", "application_construction",
    } <= phases.keys()
    assert all(elapsed >= 0 for elapsed in phases.values())
    assert "API startup environment_verification:" in capsys.readouterr().err


def test_verification_failure_is_timed_but_never_authorizes_api(tmp_path, monkeypatch, capsys):
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(startup_control, "_binding", None)

    def fail(*_):
        raise launcher.environments.EnvironmentError("runtime_environment_changed")

    monkeypatch.setattr(launcher, "release_environment", fail)
    monkeypatch.setattr(launcher, "bind_frozen_imports", lambda *a, **k: pytest.fail("loaded source after failed verification"))
    with pytest.raises(launcher.environments.EnvironmentError, match="runtime_environment_changed"):
        launcher.serve(SimpleNamespace(root=tmp_path, archive=tmp_path, port=9876))
    assert startup_control.startup_projection()["verified"] is False
    output = capsys.readouterr().err
    assert "API startup environment_verification:" in output and "(incomplete)" in output


class _LocalConnector:
    async def health(self):
        return {"ok": True, "data": {"read_only": True}}

    async def execute_get(self, *_):
        pytest.fail("Startup must not read SAP")


def _isolated_app(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    settings = Settings(repository_root=repo, data_root=tmp_path / "state",
                        draft_root=tmp_path / "drafts", skillhub_root=tmp_path / "skills")
    return app_module.create_app(settings, planner=object(), sdk_manager=SimpleNamespace(list=lambda: []),
                                 embedded_provider=_LocalConnector(), authentication_adapters={})


def test_api_ready_with_slow_local_catalog_but_not_its_capability(tmp_path, monkeypatch):
    application = _isolated_app(tmp_path)
    entered, release = threading.Event(), threading.Event()
    catalog_requested = threading.Event()
    original = BusinessAgentPluginProvider._catalog_health
    manager = application.state.plugin_manager
    original_wait = manager.wait_for_startup_health

    def slow_health(provider):
        entered.set()
        assert release.wait(8), "The API waited for its optional catalog"
        return original(provider)

    async def wait_for_startup(plugin_id):
        if plugin_id == "business-agent-catalog":
            catalog_requested.set()
        await original_wait(plugin_id)

    monkeypatch.setattr(BusinessAgentPluginProvider, "_catalog_health", slow_health)
    monkeypatch.setattr(manager, "wait_for_startup_health", wait_for_startup)
    monkeypatch.setattr(startup_control, "_binding", {"verified": True, "phases_ms": {}})
    with TestClient(application) as client:
        try:
            assert entered.wait(5)
            health = client.get("/api/health")
            assert health.status_code == 200 and health.json()["sap_read"]["data"]["read_only"]
            phases = health.json()["startup_binding"]["phases_ms"]
            assert "workbuddy_recovery" in phases
            assert "plugin_health.embedded-sap-odata" in phases
            assert "background_plugin_health.business-agent-catalog" not in phases
            catalog = client.get("/api/plugins/business-agent-catalog").json()
            assert catalog["status"] == "starting" and catalog["health"] is None
            with pytest.raises(PluginError):
                manager.resolve("business_agent.v1", "list")
            assert client.get("/api/tools/skills").json() == []
            with ThreadPoolExecutor(max_workers=1) as pool:
                listing = pool.submit(client.get, "/api/agents?executable=true")
                try:
                    assert catalog_requested.wait(3) and not listing.done()
                    assert client.get("/api/health").status_code == 200
                finally:
                    release.set()
                assert listing.result(timeout=5).json() == []
        finally:
            release.set()
        phases = client.get("/api/health").json()["startup_binding"]["phases_ms"]
        assert "background_plugin_health.business-agent-catalog" in phases
        assert "background_plugin_health.sapskillhub" in phases


def test_runs_wait_only_for_their_catalog_and_share_one_check(tmp_path, monkeypatch):
    app = _isolated_app(tmp_path)
    manager = app.state.plugin_manager
    waiting, release = threading.Event(), threading.Event()
    health, submissions, waits = [], [], []
    check = BusinessAgentPluginProvider._catalog_health
    startup = manager.wait_for_startup_health

    def slow(provider):
        health.append(provider)
        assert release.wait(12)
        return check(provider)

    async def observe(plugin_id):
        if plugin_id == "business-agent-catalog":
            waits.append(plugin_id)
            if len(waits) == 4:
                waiting.set()
        await startup(plugin_id)

    async def submit(payload, **kwargs):
        submissions.append(payload.mode.value)
        return "run_dummy"

    monkeypatch.setattr(BusinessAgentPluginProvider, "_catalog_health", slow)
    monkeypatch.setattr(manager, "wait_for_startup_health", observe)
    monkeypatch.setattr(app.state.coordinator, "submit", submit)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=4) as pool:
        runs = [pool.submit(client.post, "/api/runs", json=payload) for payload in (
            {"mode": "agent", "agentId": "demo"},
            {"mode": "workflow", "workflowId": "demo"},
            {"mode": "free_query", "agentId": "demo", "query": "guided"},
        )]
        catalog = pool.submit(client.get, "/api/workflows/catalog")
        try:
            assert waiting.wait(5) and not catalog.done()
            assert not any(f.done() for f in runs) and not submissions
            assert client.get("/api/health").status_code == 200
            assert client.post("/api/runs", json={"mode": "free_query", "query": "plain"}).status_code == 202
            assert submissions == ["free_query"]
        finally:
            release.set()
        assert catalog.result(timeout=5).status_code == 200
        assert [f.result(timeout=5).status_code for f in runs] == [202] * 3
        assert len(health) == 1 and len(submissions) == 4


def test_failed_catalog_is_not_a_missing_agent(tmp_path, monkeypatch):
    app = _isolated_app(tmp_path)

    def fail(provider):
        raise RuntimeError("private initialization detail")

    monkeypatch.setattr(BusinessAgentPluginProvider, "_catalog_health", fail)
    with TestClient(app) as client:
        for response in (client.post("/api/runs", json={"mode": "agent", "agentId": "demo"}),
                         client.get("/api/workflows/catalog")):
            assert response.status_code == 503
            detail = response.json()["detail"]
            assert detail["code"] == "agent_catalog_unavailable"
            assert detail["detail"]["status"] == "failed"
            assert "private initialization detail" not in response.text
        assert client.get("/api/runs").json() == []


def test_missing_agent_in_ready_catalog_remains_not_found(tmp_path):
    with TestClient(_isolated_app(tmp_path)) as client:
        response = client.post("/api/runs", json={"mode": "agent", "agentId": "missing"})
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "agent_not_found"


def test_pending_dispatch_preserves_blocking_checks_before_recovery(tmp_path, monkeypatch):
    application = _isolated_app(tmp_path)
    application.state.store.create_execution_job(job_id="restart-job", workload_class="deterministic", subject_id="run")
    checks = []
    monkeypatch.setattr(BusinessAgentPluginProvider, "_catalog_health",
                        lambda _: checks.append("catalog") or {"ok": True})

    async def recover():
        manager = application.state.plugin_manager
        assert manager.get("business-agent-catalog")["status"] == "ready"
        assert manager.get("sapskillhub")["status"] == "ready"
        assert not manager._startup_health
        checks.append("recover")

    monkeypatch.setattr(application.state.coordinator, "start", recover)
    with TestClient(application) as client:
        assert client.get("/api/health").status_code == 200
        assert checks == ["catalog", "recover"]


def test_legacy_recoverable_runs_and_feedback_also_block_deferral(tmp_path):
    path = tmp_path / "store.sqlite3"
    has_dispatch_work = startup_control.has_startup_dispatch_work
    assert has_dispatch_work(path) and not path.exists()  # Unknown is not empty; no database created.
    store = RunStore(path)
    assert not has_dispatch_work(path)
    store.create_run("run", RunCreate(mode=RunMode.free_query, query="offline"))
    for status in (RunStatus.queued, RunStatus.planning, RunStatus.validating, RunStatus.running):
        store.update_run("run", status=status)
        assert has_dispatch_work(path)
    store.update_run("run", status=RunStatus.completed)
    assert not has_dispatch_work(path)
    store.create_free_query_session(session_id="session", run_id="run", original_query="offline", runtime={})
    store.create_free_query_feedback_request(feedback_request_id="feedback", session_id="session",
                                              base_iteration=1, feedback="offline", feedback_type_hint=None, locale="en")
    assert has_dispatch_work(path)
    store.update_free_query_feedback_request("feedback", status="failed")
    assert not has_dispatch_work(path)


@pytest.mark.parametrize("action", ["disable", "replace", "rescan", "stop"])
def test_deferred_health_cannot_restore_a_superseded_binding(tmp_path, action):
    async def exercise():
        manager = PluginManager(tmp_path / "manifests", tmp_path / "registry.json", official_plugin_manifests())
        entered, release = asyncio.Event(), asyncio.Event()
        provider = BusinessAgentPluginProvider(SimpleNamespace(list=lambda: []))

        async def slow_health():
            entered.set()
            await release.wait()
            return {"ok": True}

        provider.health = slow_health
        plugin = "business-agent-catalog"
        manager.bind_provider(plugin, provider)
        await manager.start(defer_catalog_health=lambda: True)
        warmup = manager._startup_health[plugin]
        await asyncio.wait_for(entered.wait(), 3)
        if action == "disable":
            await manager.set_enabled(plugin, False)
        elif action == "replace":
            manager.bind_provider(plugin, BusinessAgentPluginProvider(SimpleNamespace(list=lambda: [])))
        elif action == "rescan":
            manager.rescan()
        else:
            await manager.stop()
        release.set()
        await asyncio.gather(warmup, return_exceptions=True)
        assert manager.get(plugin)["status"] == {
            "disable": "disabled", "replace": "discovered", "rescan": "discovered", "stop": "stopped",
        }[action]
        assert manager.get(plugin)["health"] is None
        with pytest.raises(PluginError):
            manager.resolve("business_agent.v1", "list")

    asyncio.run(exercise())


def test_catalog_health_validates_one_list_without_reusing_authority():
    visits = []

    def list_agents():
        visits.append("validated_list")
        return [
            {"execution": {"steps": []},
             "validation": {"verdict": "PASS", "executable": True, "freeQueryComparison": "MATCH",
                            "fixedAgentComparison": "MATCH"}},
            {"execution": {"steps": []},
             "validation": {"verdict": "PASS", "executable": True, "freeQueryComparison": "MATCH"}},
            {"validation": {"verdict": "NOT_TESTED"}},
        ]

    repo = SimpleNamespace(list=list_agents)
    result = asyncio.run(BusinessAgentPluginProvider(repo).health())
    assert result == {"ok": True, "data": {"agents": 3, "executable": 1}}
    assert visits == ["validated_list"]


def test_cancelled_catalog_get_does_not_cancel_shared_health(tmp_path):
    async def exercise():
        manager = PluginManager(tmp_path / "manifests", tmp_path / "registry.json", official_plugin_manifests())
        entered, release = asyncio.Event(), asyncio.Event()
        provider = BusinessAgentPluginProvider(SimpleNamespace(list=lambda: []))

        async def slow_health():
            entered.set()
            await release.wait()
            return {"ok": True}

        provider.health = slow_health
        plugin = "business-agent-catalog"
        manager.bind_provider(plugin, provider)
        await manager.start(defer_catalog_health=lambda: True)
        await asyncio.wait_for(entered.wait(), 3)
        request = asyncio.create_task(manager.wait_for_startup_health(plugin))
        await asyncio.sleep(0)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert manager.get(plugin)["status"] == "starting"
        release.set()
        await manager.wait_for_startup_health(plugin)
        assert manager.resolve("business_agent.v1", "list").provider is provider
        await manager.stop()

    asyncio.run(exercise())
