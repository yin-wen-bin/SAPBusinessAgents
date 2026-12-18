"""The actual application/plugin/router chain. Only isolated SDK and account data."""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from sap_business_agents_platform.app import create_app
from sap_business_agents_platform.config import Settings
from sap_business_agents_platform.plugins import AgentRuntimeCapability, PluginManager
from sap_business_agents_platform.runtime import RuntimeRouter
from sap_business_agents_platform.runtime_authentication import RuntimeAuthenticationService
from sap_business_agents_platform.work_assistant import admission_issue
from sap_business_agents_platform.work_assistant_runtime import resolve_binding
from tests.test_runtime_admission_performance import manager as codex_registry
from tests.test_runtime_authentication_api import Auth, Healthy
from tests.test_work_assistant_flow import ask, finish
from tests.test_workbuddy_three_layers import fixture as workbuddy_install


def application(tmp_path, monkeypatch, selected):
    settings = Settings(repository_root=tmp_path, data_root=tmp_path/"data",
                        draft_root=tmp_path/"drafts", skillhub_root=tmp_path/"skills")
    registry = codex_registry(tmp_path)
    wb, _ = workbuddy_install(tmp_path, monkeypatch, {"review_agent_feedback": ["bounded"]})
    wb.set_enabled(True)
    registry.workbuddy = wb
    registry.set_default(selected)
    adapters = {p: Auth() for p in ("codex", "workbuddy")}
    accounts = RuntimeAuthenticationService(settings.sdk_runtime_state_path.parent, adapters)
    for p in adapters:
        asyncio.run(accounts.check(p))
    app = create_app(settings, sdk_manager=registry, embedded_provider=Healthy(),
                     authentication_adapters=adapters)
    facade = app.state.agent_runtime
    assert isinstance(facade, AgentRuntimeCapability) and isinstance(facade.manager, PluginManager)
    router = facade._planner()
    assert isinstance(router, RuntimeRouter) and router.manager is app.state.sdk_manager is registry
    # Production's lifespan checks the plugin's installation health before
    # dispatch. Exercise that real check on our two simulated installations.
    asyncio.run(facade.manager.health("codex-runtime"))
    calls, checks = [], []
    def simulated(provider, model):
        async def review_agent_feedback(**kwargs):
            calls.append((provider, model, router.current_provider_id, kwargs["operation_id"]))
            return {"outcome":"answer", "text":"Offline reply"}
        return SimpleNamespace(review_agent_feedback=review_agent_feedback)
    for p in adapters:
        monkeypatch.setitem(router.provider_factories, p, lambda model, *args, _p=p, **kw: simulated(_p, model))
    original = router.prepare_admission
    def observe(request):
        checks.append((request.provider_id, request.operation, request.permission_mode, request.deadline is not None))
        return original(request)  # real selection, enabled/model/account/operation gates
    monkeypatch.setattr(router, "prepare_admission", observe)
    return app, router, calls, checks


def saved_turn(app):
    # No application lifespan or native worker is started for a status GET.
    return TestClient(app).get("/api/work-assistant/sessions/sess").json()["turns"][-1]


@pytest.mark.parametrize("provider,model", [("codex","test-model"), ("workbuddy","new-model")])
def test_app_dispatches_saved_default_despite_other_tab_and_enclosing_pin(tmp_path, monkeypatch, provider, model):
    app, router, calls, checks = application(tmp_path, monkeypatch, provider)
    other = "workbuddy" if provider == "codex" else "codex"
    with router.pin(other, "test-model" if other == "codex" else "new-model", "medium"):
        assert app.state.agent_runtime.current_provider_id == other
        turn = asyncio.run(finish(app.state.work_assistant, ask(target={"kind":"page","id":"settings","provider":other})))
        assert app.state.agent_runtime.current_provider_id == other
    assert turn["status"] == "completed", (turn.get("error"), turn.get("lastIssue"), calls, checks)
    assert saved_turn(app)["provider"] == provider
    assert calls == [(provider, model, provider, turn["turnId"])]
    assert checks == [(provider,"review_agent_feedback","bounded",False), (provider,"review_agent_feedback","bounded",True)]


@pytest.mark.parametrize("provider", ["codex","workbuddy"])
@pytest.mark.parametrize("fault", ["disabled","auth","missing_default"])
def test_app_denial_retains_reason_without_dispatch_or_fallback(tmp_path, monkeypatch, provider, fault):
    app, router, calls, checks = application(tmp_path, monkeypatch, provider)
    registry = router.manager
    if fault == "missing_default":
        registry._runtime_config["default_provider_id"] = None
        registry._persist_runtime_config()
        assert registry.default_provider_id is None
        expected, reason = "runtime_default_not_configured", "尚未选择"
    elif fault == "disabled":
        # Simulate a stale persisted selection; do not let the fixture silently
        # clear it before the real gate gets to inspect the selected provider.
        if provider == "workbuddy":
            registry.workbuddy.environment.mutate(lambda state: state.update(enabled=False))
        else:
            registry._provider_runtime_state(registry._get_provider(provider))["enabled"] = False
        expected = "runtime_disabled" if provider == "workbuddy" else "runtime_not_selectable"
        reason = "已停用"
    else:
        registry.authentication_service._account(provider)["invalidation_pending"] = True
        expected = "runtime_not_selectable" if provider == "codex" else "runtime_authentication_check_required"
        reason = "账号认证"
    turn = asyncio.run(finish(app.state.work_assistant, ask()))
    assert turn["error"] == expected, turn
    assert turn["progress"] == "waiting_for_default" and turn["resumable"]
    assert not calls and not turn.get("dispatching") and not turn.get("candidate")
    assert all(p == provider and op == "review_agent_feedback" and mode == "bounded" for p,op,mode,_ in checks)
    issue = saved_turn(app)["lastIssue"]
    assert issue["basis"] == "runtime_admission" and any(reason in line for line in issue["validation"])


@pytest.mark.parametrize("provider", ["codex","workbuddy"])
def test_app_rechecks_before_dispatch_if_auth_changes(tmp_path, monkeypatch, provider):
    app, router, calls, checks = application(tmp_path, monkeypatch, provider)
    original = router.prepare_admission
    def invalidate_before_dispatch(request):
        if request.deadline is not None:
            router.manager.authentication_service._account(provider)["invalidation_pending"] = True
        return original(request)
    monkeypatch.setattr(router, "prepare_admission", invalidate_before_dispatch)
    turn = asyncio.run(finish(app.state.work_assistant, ask()))
    assert [c[3] for c in checks] == [False,True] and not calls and not turn.get("dispatching")
    assert turn["progress"] == "waiting_for_default" and any("账号认证" in s for s in saved_turn(app)["lastIssue"]["validation"])


def test_missing_registry_is_not_a_default_and_not_a_plugin_manager_lookup():
    state = SimpleNamespace(agent_runtime=SimpleNamespace(current_provider_id="codex"))
    with pytest.raises(Exception) as failure:
        asyncio.run(resolve_binding(state, {}))
    assert failure.value.code == "runtime_default_selection_unavailable"


def test_admission_explanation_never_exposes_untrusted_blocker_or_sdk_message():
    exc = RuntimeError("private credential")
    exc.detail = {"blockers":["runtime_disabled","private credential","runtime_disabled",{}]}
    issue = admission_issue(exc, "runtime_not_selectable")
    assert len(issue["validation"]) == 1 and "private" not in str(issue)
