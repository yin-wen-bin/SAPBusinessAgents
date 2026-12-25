from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import hmac
import importlib.util
import io
import json
import logging
import secrets
import subprocess
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .codex_planner import CodexPlanner, Planner
from .agent_lifecycle import AgentLifecycleError, AgentLifecycleService
from .agent_discovery_jobs import AgentDiscoveryJobs
from .agent_acceptance_campaigns import AgentAcceptanceJobs, TERMINAL_CAMPAIGN_STATUSES
from .sample_discovery import SampleDiscoveryService
from .config import Settings
from .plugin_api import require_plugin_request
from .plugin_installations import plugin_http_error, plugin_installation_router, require_idle
from .database import RunStore
from .engine import RunCoordinator, RunExecutionError, presentation_table_page
from .factory import AgentDraftService, DraftError
from .free_query_history import FreeQueryHistory
from .harness import CodexHarnessController, HarnessToolBroker
from .integrations import (
    IntegrationError,
    IntegrationGateway,
    IntegrationStateStore,
    build_integration_adapters,
)
from .manifests import AgentRepository
from .models import (
    AgentActivateRequest,
    AgentDraftActivationRequest,
    AgentAuthoringCreate,
    AgentCatalogModuleUpdate,
    AgentDeleteRequest,
    AgentDraftDeleteRequest,
    AgentDraftUpdate,
    AgentDraftUiStateUpdate,
    AgentDraftCatalogModuleUpdate,
    AgentFeedbackRequest,
    AgentFeedbackImageUpload,
    AgentTechnicalIdCheck,
    AgentTechnicalIdUpdate,
    AgentLifecycleRequest,
    AgentLiveValidationRequest,
    AgentPublishRequest,
    AgentSiteRefreshRequest,
    AgentSampleDiscoveryRequest,
    AgentStaticValidationRequest,
    AgentUndoRequest,
    AgentVersionDraftRequest,
    ArtifactDeleteRequest,
    ArtifactRevealRequest,
    DraftAuthoringCreate,
    DraftCreate,
    DraftInput,
    FreeQueryAccept,
    FreeQueryFeedback,
    FreeQueryFeedbackCancel,
    FreeQueryFeedbackInput,
    FreeQuerySessionCreate,
    RoleMatchingFeedback,
    RoleMatchingPreflightRequest,
    RoleMatchingSessionCreate,
    RoleMatchingWorkflowDraftRequest,
    RunCreate,
    RunPageLease,
    RunInput,
    TERMINAL_STATUSES,
    WorkflowCompositionCreate,
    WorkflowCompositionInput,
    WorkflowDeleteRequest,
    WorkflowDesignAccept,
    WorkflowDraftCreate,
    WorkflowDraftUpdate,
    WorkflowFeedbackInput,
    WorkflowFeedbackRequest,
    WorkflowLifecycleRequest,
    WorkflowPublishRequest,
    WorkflowValidationRequest,
    WorkflowValidationAccept,
    WorkflowVersionDraftRequest,
    WorkflowUndoRequest,
)
from .month_end_profiles import (
    MonthEndProfileError,
    MonthEndProfileService,
)
from .plugins import (
    AgentRuntimeCapability,
    BusinessAgentCapability,
    BusinessAgentPluginProvider,
    CodexRuntimePluginProvider,
    PluginError,
    PluginManager,
    SapReadCapability,
    SkillCapability,
    SkillhubPluginProvider,
    official_plugin_manifests,
)
from .sap_read import EmbeddedODataProvider, SapReadError, SapReadProvider
from .runtime import (
    CodexRuntimeProbe,
    RuntimeRouter,
    StaticRuntimeRouter,
    WorkBuddyRuntimeProbe,
)
from .role_matching import RoleMatchingError, RoleMatchingService
from .sdk_manager import SDKManager, SDKManagerError
from .skills import SkillRegistry
from .restricted_artifacts import RestrictedArtifactError, RestrictedArtifactStore
from .workbuddy_planner import WorkBuddyPlanner
from .workflow_factory import WorkflowDraftError, WorkflowDraftService
from .workflows import WorkflowError, WorkflowManagementService, WorkflowRepository
from .workflow_presentation import (
    compose_workflow_presentation,
    workflow_ap_scopes_csv,
    workflow_markdown_report,
    workflow_orders_csv,
    workflow_presentation_table_page,
)


LOGGER = logging.getLogger(__name__)
from .acceptance_runtime import AgentAcceptanceCampaignRequest


class HistorySettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    retention_days: int = Field(gt=0, strict=True)


def _safe_csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    else:
        text = str(value)
    if text.startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


class DraftImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LocalConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    values: dict[str, str] = Field(default_factory=dict)


class PluginEnableUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class ConnectionEnableUpdate(PluginEnableUpdate):
    impact_digest: str | None = None


class RuntimeDefaultUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider_id: str


class RuntimeModelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: str


class RuntimeModelCheck(RuntimeModelUpdate):
    reasoning_effort: str | None = Field(default=None, min_length=1, max_length=40)
    request_id: str | None = Field(default=None, alias="requestId", min_length=1, max_length=128)


class RuntimeReasoningUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reasoning_effort: str = Field(min_length=1, max_length=40)


class RuntimeDisableUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm_provider_id: str


class RuntimeAuthenticationOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(pattern="^(login|logout|switch_account)$")
    requestId: str = Field(pattern="^[a-zA-Z0-9_-]{1,128}$")
    confirm_provider_id: str | None = None
    service_site_digest: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")


class WorkBuddyServiceSiteUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_site: Literal["china", "international"]
    expected_revision: int = Field(ge=0, strict=True)
    requestId: str = Field(pattern="^[a-zA-Z0-9_-]{1,128}$")


class IntegrationBindingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    native_server: str
    native_tool: str
    enabled: bool = False
    expected_schema_hash: str | None = None
    argument_mapping: dict[str, Any] | None = None


class IntegrationSetupDraftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    integration_backend_id: str
    mode: str = "http_mcp"
    connection_id: str | None = None
    native_id: str = ""
    display_name: str = ""
    configuration: dict[str, Any] = Field(default_factory=dict)


class IntegrationSetupDraftUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    native_id: str | None = None
    display_name: str | None = None
    configuration: dict[str, Any] | None = None


class IntegrationMailActionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft: dict[str, Any]
    connection_id: str | None = None
    binding_id: str | None = None
    idempotency_key: str | None = None


class IntegrationMailActionDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str
    expected_draft_digest: str
    actor: str = "local-user"


class MonthEndProfileValidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: dict[str, Any]
    online: bool = False
    actor: str = "local-user"


class MonthEndProfileCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: dict[str, Any]
    expected_registry_digest: str
    actor: str = "local-user"


class MonthEndProfileUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: dict[str, Any]
    expected_registry_digest: str
    expected_profile_digest: str
    actor: str = "local-user"


class MonthEndProfileEnabledRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    expected_registry_digest: str
    expected_profile_digest: str
    actor: str = "local-user"


def create_app(
    settings: Settings | None = None,
    *,
    planner: Planner | None = None,
    embedded_provider: SapReadProvider | None = None,
    sdk_manager: SDKManager | None = None,
    integration_gateway: IntegrationGateway | None = None,
    harness: Any | None = None,
    authentication_adapters: dict[str, Any] | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    store = RunStore(settings.database_path)
    agents = AgentRepository(settings.catalog_root / "agents", publication_store=store if settings.publication_root else None)
    skill_registry = SkillRegistry(
        settings.skillhub_root, settings.repository_root / "config" / "skills.json"
    )
    from .read_capabilities import build_read_capabilities
    read_capabilities = build_read_capabilities(settings, embedded_provider=embedded_provider, skill_registry=skill_registry)
    selected_provider = "embedded"
    selected_plugin_id = "embedded-sap-odata"
    codex_sdk_installed = importlib.util.find_spec("openai_codex") is not None
    planner_supplied = planner is not None
    sdk_registry = sdk_manager or SDKManager(
        settings.repository_root / "config" / "sdks.json",
        settings.repository_root,
        runtime_probes={
            "codex": CodexRuntimeProbe(),
            "workbuddy": WorkBuddyRuntimeProbe(settings.repository_root),
        },
        selection_path=settings.sdk_runtime_state_path,
        legacy_model=settings.codex_model,
    )
    if planner_supplied:
        runtime_planner = StaticRuntimeRouter(planner)
    else:
        runtime_planner = RuntimeRouter(
            sdk_registry,
            {},
            provider_factories={
                "codex": lambda model, reasoning_effort=None: CodexPlanner(settings.repository_root, model=model, reasoning_effort=reasoning_effort, data_root=settings.data_root),
                "workbuddy": lambda model, reasoning_effort=None, runtime_snapshot=None: WorkBuddyPlanner(
                    settings.repository_root, model=model, supervisor=sdk_registry.workbuddy.supervisor,
                    runtime_snapshot=runtime_snapshot, tool_broker=harness_broker),
            },
        )
    plugin_manager = read_capabilities.manager
    plugin_manager.bind_provider(
        "codex-runtime", CodexRuntimePluginProvider(runtime_planner)
    )
    plugin_manager.bind_provider(
        "business-agent-catalog", BusinessAgentPluginProvider(agents)
    )
    integrations = integration_gateway or IntegrationGateway(
        plugin_manager,
        sdk_registry,
        IntegrationStateStore(settings.database_path),
        build_integration_adapters(settings.repository_root, sdk_registry),
    )
    sap_read = read_capabilities.sap_read
    month_end_profiles = MonthEndProfileService(
        repository_root=settings.repository_root,
        data_root=settings.data_root,
        database_path=settings.database_path,
        sap_client=settings.sap_client,
        sap_read=sap_read,
    )
    skills = read_capabilities.skills
    agent_runtime = AgentRuntimeCapability(plugin_manager)
    business_agents = BusinessAgentCapability(plugin_manager)
    workflows = WorkflowRepository(
        settings.catalog_root / "workflows", business_agents, store, official=settings.publication_root is not None
    )
    from .status_projection import CatalogHealthProjection, sdk_display_projection
    health_catalog = CatalogHealthProjection(agents, workflows, skill_registry)
    harness_broker = HarnessToolBroker(settings, store, sap_read, skills)
    harness = harness or (
        CodexHarnessController(settings, store, harness_broker)
        if settings.free_query_runtime == "harness" and not planner_supplied
        else None
    )
    coordinator = RunCoordinator(
        settings,
        store,
        business_agents,
        sap_read,
        skills,
        agent_runtime,
        workflows,
        harness=harness,
        integrations=integrations,
    )
    drafts = AgentDraftService(settings, store, agent_runtime)
    query_history = FreeQueryHistory(store, settings.data_root, coordinator)
    query_history.draft_check = drafts.source_eligibility
    query_history.draft_projection = drafts.source_projection
    drafts.history = query_history
    if not planner_supplied:
        from .workbuddy_harness import WorkBuddyHarnessController
        if hasattr(sdk_registry, "workbuddy"):
            coordinator.workbuddy_harness = WorkBuddyHarnessController(settings, store, harness_broker, sdk_registry.workbuddy)
            sdk_registry.workbuddy.supervisor.query_capacity.limit = settings.local_free_query_workers
    workflow_drafts = WorkflowDraftService(
        settings,
        store,
        business_agents,
        coordinator,
        sap_read,
        agent_runtime,
        integrations=integrations,
    )
    workflow_management = WorkflowManagementService(
        repository_root=settings.catalog_root,
        repository=workflows,
        store=store,
        drafts=workflow_drafts,
    )
    agent_lifecycle = AgentLifecycleService(
        settings,
        store,
        agents,
        workflows,
        coordinator,
        agent_runtime,
        drafts,
        skills=skills,
    )
    agent_lifecycle.authoring_tool_broker = harness_broker
    from .agent_catalog import AgentCatalogProjection, CatalogSourceChanged, management_catalog
    agent_catalog = AgentCatalogProjection(agent_lifecycle)
    agent_lifecycle.catalog_projection = agent_catalog
    sample_discovery = AgentDiscoveryJobs(
        settings, store, agent_lifecycle, sdk_registry,
        SampleDiscoveryService(settings, store, harness_broker),
    )
    if hasattr(sdk_registry, "workbuddy"):
        sample_discovery.service.workbuddy_manager = sdk_registry.workbuddy
    acceptance_campaigns = AgentAcceptanceJobs(
        settings, store, agent_lifecycle, coordinator, sdk_registry,
    )
    role_matching = RoleMatchingService(
        settings, store, business_agents, agent_runtime, workflow_drafts
    )
    restricted_artifacts = RestrictedArtifactStore(
        settings.data_root,
        store,
        retention_days=settings.restricted_artifact_retention_days,
    )
    artifact_csrf_token = secrets.token_urlsafe(32)
    from .runtime_authentication import RuntimeAuthenticationService
    from .runtime_authentication_adapters import OfficialAuthenticationAdapter
    provider_ids = ([item.provider_id for item in sdk_registry.definitions] if hasattr(sdk_registry, "definitions")
                    else [item["provider_id"] for item in sdk_registry.list()])
    adapters = authentication_adapters if authentication_adapters is not None else {
        provider_id: OfficialAuthenticationAdapter(settings.repository_root, provider_id, getattr(sdk_registry, "workbuddy", None))
        for provider_id in provider_ids
    }
    def authentication_busy(provider_id):
        result = store.runtime_authentication_blockers(provider_id)
        supervisor = getattr(getattr(sdk_registry, "workbuddy", None), "supervisor", None)
        if provider_id == "workbuddy" and supervisor and (supervisor.active or supervisor.pending()):
            result.append({"code": "runtime_authentication_business_active"})
        return result
    authentication = RuntimeAuthenticationService(settings.sdk_runtime_state_path.parent, adapters,
        busy=authentication_busy, changed=getattr(sdk_registry, "apply_authentication_state", None))
    owned_supervisor = getattr(getattr(sdk_registry, 'workbuddy', None), 'supervisor', None)
    if owned_supervisor is not None:
        owned_supervisor.authentication_failed = authentication.report_workbuddy_failure
    # Injected test managers retain their legacy mock probes unless explicitly opted in.
    if sdk_manager is None or authentication_adapters is not None:
        sdk_registry.authentication_service = authentication
        if getattr(sdk_registry, 'online_update', None):
            sdk_registry.online_update.bind_authentication_service()
        for controller in (getattr(coordinator, "harness", None), getattr(coordinator, "workbuddy_harness", None)):
            if controller:
                controller.authentication_service = authentication
    sdk_display = sdk_display_projection(sdk_registry) if hasattr(sdk_registry, "definitions") else None
    catalog_prewarm = None

    async def prewarm_catalog_views():
        # Avoid starting two more scans of the same local files while plugin
        # health checks are still loading those catalogs on a cold start.
        await asyncio.gather(*(plugin_manager.wait_for_startup_health(plugin)
                               for plugin in ("business-agent-catalog", "sapskillhub")))
        health_catalog.view()
        agent_catalog.get()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        nonlocal catalog_prewarm
        from .startup_control import has_startup_dispatch_work, startup_phase
        with startup_phase("workbuddy_recovery"):
            if hasattr(sdk_registry, "workbuddy"):
                try:
                    sdk_registry.workbuddy.supervisor.reconcile()
                    if callable(getattr(sdk_registry, "migrate_workbuddy_site", None)):
                        sdk_registry.migrate_workbuddy_site(only_existing=True)
                except (SDKManagerError, OSError, ValueError, TypeError):
                    # Leave WorkBuddy blocked for an explicit recheck, not the API
                    # or the independent Codex lifecycle. Never reset owned jobs.
                    logging.getLogger(__name__).warning("WorkBuddy cleanup requires an explicit recheck.")
        with startup_phase("operation_recovery"):
            store.recover_agent_operations()
            store.recover_draft_creations()
            work_assistant.records.recover()
        with startup_phase("publication_reconciliation"):
            agent_lifecycle.reconcile_publications()
            from .workflow_publication import recover as recover_workflow_publications
            recover_workflow_publications(workflow_drafts)
        with startup_phase("plugin_start"):
            def may_defer_catalog_health():
                with startup_phase("startup_dispatch_work_check"):
                    return not has_startup_dispatch_work(settings.database_path)

            await plugin_manager.start(startup=True, defer_catalog_health=may_defer_catalog_health)
        with startup_phase("display_prewarm"):
            catalog_prewarm = asyncio.create_task(prewarm_catalog_views())
            if sdk_display:
                for provider_id in provider_ids:
                    sdk_display.get(provider_id)
        with startup_phase("coordinator_start"):
            await coordinator.start()
            from .agent_trial_review import resume as resume_confirmed_trial_reviews
            resume_confirmed_trial_reviews(agent_lifecycle)
        with startup_phase("history_start"):
            await query_history.start()
        with startup_phase("role_matching_start"):
            await role_matching.start()
        with startup_phase("workflow_recovery"):
            workflow_drafts.assistant.recover()
        with startup_phase("local_maintenance_start"):
            await agent_lifecycle.start_feedback_image_cleanup()
            authentication.start_external_sync()
        try:
            yield
        finally:
            await drafts.stop_creations()
            await work_assistant.stop()
            catalog_prewarm.cancel()
            await asyncio.gather(catalog_prewarm, return_exceptions=True)
            health_catalog.close()
            agent_catalog.close()
            if sdk_display:
                sdk_display.close()
            if getattr(sdk_registry, 'online_update', None):
                await sdk_registry.online_update.close()
            await authentication.close()
            await query_history.stop()
            await workflow_drafts.assistant.stop()
            await acceptance_campaigns.stop()
            await sample_discovery.stop()
            await agent_lifecycle.stop()
            await role_matching.stop()
            await coordinator.stop()
            await integrations.close()
            await plugin_manager.stop()
            if hasattr(sdk_registry, "workbuddy"):
                await sdk_registry.workbuddy.supervisor.close()

    app = FastAPI(
        title="SAPBusinessAgents Local Prototype",
        version="0.2.0",
        lifespan=lifespan,
    )
    app.include_router(plugin_installation_router(plugin_manager, settings))
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.local_ui_origins),
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["*"],
        expose_headers=["Server-Timing", "X-Runtime-Trace"],
    )
    app.state.settings = settings
    app.state.store = store
    app.state.month_end_profiles = month_end_profiles
    app.state.harness_broker = harness_broker
    app.state.agents = agents
    app.state.business_agents = business_agents
    app.state.plugin_manager = plugin_manager
    app.state.sap_read = sap_read
    app.state.sap_read_provider = selected_provider
    app.state.skills = skills
    app.state.agent_runtime = agent_runtime
    app.state.coordinator = coordinator
    app.state.drafts = drafts
    app.state.query_history = query_history
    app.state.workflows = workflows
    app.state.workflow_drafts = workflow_drafts
    app.state.workflow_management = workflow_management
    app.state.agent_lifecycle = agent_lifecycle
    app.state.agent_sample_discovery = sample_discovery
    app.state.agent_acceptance_campaigns = acceptance_campaigns
    app.state.role_matching = role_matching
    app.state.restricted_artifacts = restricted_artifacts
    app.state.sdk_manager = sdk_registry
    app.state.runtime_authentication = authentication
    app.state.integrations = integrations
    from .work_assistant import Assistant as WorkAssistant, router as work_assistant_router
    work_assistant = WorkAssistant(app.state)
    app.state.work_assistant = work_assistant
    app.include_router(work_assistant_router(work_assistant))

    from .startup_control import install_barrier
    install_barrier(app, settings)

    @app.middleware("http")
    async def trace_runtime_admission(request: Request, call_next):
        path = request.url.path
        needs_workflows = (
            (request.method in {"POST", "PUT"} and path.startswith("/api/authoring/workflows"))
            or path in {"/api/plugins/mail/state", "/api/plugins/catalog", "/api/plugins/catalog/refresh"}
            or (path == "/api/plugins/connections" and "include_bindings" in request.query_params)
            or (path.startswith("/api/plugins/connections/") and path.endswith("/enabled"))
            or path.startswith("/api/plugins/mail/accounts/")
        )
        if needs_workflows:
            await plugin_manager.wait_for_startup_health("business-agent-catalog")
        if request.method != 'POST' or request.url.path != '/api/runs':
            return await call_next(request)
        from .runtime_admission import tracing, measure
        with tracing('submission', store) as trace:
            request.state.runtime_admission_trace = trace
            with measure('request'):
                response = await call_next(request)
            response.headers['Server-Timing'] = trace.header()
            response.headers['X-Runtime-Trace'] = trace.trace_id
            return response

    @app.middleware("http")
    async def invalidate_sdk_display(request: Request, call_next):
        response = await call_next(request)
        if sdk_display and request.method not in {"GET", "HEAD", "OPTIONS"} and request.url.path.startswith(
                ("/api/system/sdk-runtimes", "/api/system/sdks")):
            sdk_display.invalidate()
            control_result = getattr(request.state, "sdk_control_result", None)
            if control_result:
                sdk_display.publish_control(*control_result)
        return response

    @app.exception_handler(RequestValidationError)
    async def safe_role_matching_validation_error(
        request: Request, exc: RequestValidationError
    ) -> Response:
        if not request.url.path.startswith(("/api/role-matching/", "/api/authoring/agents")) and "/authentication" not in request.url.path:
            return await request_validation_exception_handler(request, exc)
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {
                        "type": str(item.get("type") or "value_error"),
                        "loc": list(item.get("loc") or []),
                        "msg": str(item.get("msg") or "Invalid role-matching input."),
                    }
                    for item in exc.errors()
                ]
            },
        )

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        from .startup_control import startup_projection
        catalog = health_catalog.view(refresh=catalog_prewarm is None or catalog_prewarm.done())
        default_runtime_id = str(
            getattr(sdk_registry, "default_provider_id", "codex")
        )
        sap_read_plugin = plugin_manager.get(selected_plugin_id)
        plugins = plugin_manager.list()
        sap_read_status = sap_read_plugin.get("health") or {
            "ok": False,
            "error": {"code": "health_not_run", "message": "Provider health check has not run."},
        }
        return {
            "ok": True,
            "startup_binding": startup_projection(),
            "service": "sap-business-agents-local",
            "loopback_only": True,
            "sap_read": {
                "selected_provider": selected_provider,
                "plugin_id": selected_plugin_id,
                "status": sap_read_plugin["status"],
                **sap_read_status,
            },
            "codex_sdk_installed": codex_sdk_installed,
            "free_query_runtime": {
                "selected": default_runtime_id,
                "execution_mode": (
                    "harness"
                    if harness is not None and default_runtime_id == "codex"
                    else "validated_plan"
                ),
                "harness_enabled": harness is not None and default_runtime_id == "codex",
                "protocol": (
                    "agent_runtime.v2"
                    if harness is not None and default_runtime_id == "codex"
                    else "agent_runtime.v1"
                ),
                "native_web_search": harness is not None and default_runtime_id == "codex",
                "automatic_fallback": False,
            },
            "executable_agents": catalog["executable_agents"],
            "published_workflows": catalog["published_workflows"],
            "approved_skills": catalog["approved_skills"],
            "catalog_status": catalog["status_refresh"],
            "catalog_timings_ms": catalog.get("timings_ms"),
            "plugins": {
                "total": len(plugins),
                "ready": sum(
                    item["status"] == "ready" for item in plugins
                ),
            },
        }

    @app.get("/api/plugins")
    def list_plugins() -> list[dict[str, Any]]:
        return plugin_manager.list()

    @app.get("/api/month-end/profiles")
    def list_month_end_profiles() -> dict[str, Any]:
        return month_end_profiles.registry()

    @app.post("/api/month-end/profiles/validate")
    async def validate_month_end_profile(
        payload: MonthEndProfileValidateRequest,
    ) -> dict[str, Any]:
        try:
            return await month_end_profiles.validate(
                payload.profile, online=payload.online, actor=payload.actor
            )
        except MonthEndProfileError as exc:
            raise _month_end_profile_http_error(exc) from exc

    @app.post("/api/month-end/profiles", status_code=201)
    def create_month_end_profile(
        payload: MonthEndProfileCreateRequest,
    ) -> dict[str, Any]:
        try:
            return month_end_profiles.create(
                payload.profile,
                expected_registry_digest=payload.expected_registry_digest,
                actor=payload.actor,
            )
        except MonthEndProfileError as exc:
            raise _month_end_profile_http_error(exc) from exc

    @app.put("/api/month-end/profiles/{profile_id}")
    def update_month_end_profile(
        profile_id: str, payload: MonthEndProfileUpdateRequest
    ) -> dict[str, Any]:
        try:
            return month_end_profiles.update(
                profile_id,
                payload.profile,
                expected_registry_digest=payload.expected_registry_digest,
                expected_profile_digest=payload.expected_profile_digest,
                actor=payload.actor,
            )
        except MonthEndProfileError as exc:
            raise _month_end_profile_http_error(exc) from exc

    @app.put("/api/month-end/profiles/{profile_id}/enabled")
    def set_month_end_profile_enabled(
        profile_id: str,
        payload: MonthEndProfileEnabledRequest,
        action_confirmation: str | None = Header(
            default=None, alias="X-SAPBA-Action"
        ),
    ) -> dict[str, Any]:
        try:
            return month_end_profiles.set_enabled(
                profile_id,
                payload.enabled,
                expected_registry_digest=payload.expected_registry_digest,
                expected_profile_digest=payload.expected_profile_digest,
                actor=payload.actor,
                confirmation=action_confirmation,
            )
        except MonthEndProfileError as exc:
            raise _month_end_profile_http_error(exc) from exc

    @app.get("/api/plugins/setup-options")
    def list_plugin_setup_options(
        capability: str | None = None,
    ) -> dict[str, Any]:
        try:
            items = integrations.setup_options(capability)
            return {"items": items, "total": len(items)}
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    @app.post("/api/plugins/setup-drafts", status_code=201)
    async def create_plugin_setup_draft(
        payload: IntegrationSetupDraftCreate,
    ) -> dict[str, Any]:
        try:
            return {
                "setup": await integrations.create_setup_draft(
                    payload.model_dump()
                )
            }
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    @app.get("/api/plugins/setup-drafts/{setup_id}")
    def get_plugin_setup_draft(setup_id: str) -> dict[str, Any]:
        try:
            return {"setup": integrations.get_setup_draft(setup_id)}
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    @app.put("/api/plugins/setup-drafts/{setup_id}")
    def update_plugin_setup_draft(
        setup_id: str, payload: IntegrationSetupDraftUpdate
    ) -> dict[str, Any]:
        try:
            return {
                "setup": integrations.update_setup_draft(
                    setup_id, payload.model_dump(exclude_unset=True)
                )
            }
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    @app.post("/api/plugins/setup-drafts/{setup_id}/validate")
    async def validate_plugin_setup_draft(setup_id: str) -> dict[str, Any]:
        try:
            return await integrations.validate_setup_draft(setup_id)
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    def connection_result(result: dict[str, Any], capability: str | None) -> dict[str, Any]:
        """Mail screens need connection identity and authorization, never sibling SDK tools."""
        if capability != "mail.v1" or not result.get("connection"):
            return result
        connection = {k: v for k, v in result["connection"].items() if k != "metadata"}
        return {**result, "connection": connection}

    @app.post("/api/plugins/setup-drafts/{setup_id}/commit")
    async def commit_plugin_setup_draft(setup_id: str, capability: str | None = None) -> dict[str, Any]:
        try:
            return connection_result(await integrations.commit_setup_draft(setup_id), capability)
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    @app.get("/api/plugins/catalog")
    async def list_plugin_catalog(
        runtime_provider_id: str | None = None,
        source_kind: str | None = None,
        status: str | None = None,
        capability: str | None = None,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        try:
            items = await integrations.list_catalog(
                provider_id=runtime_provider_id,
                source_kind=source_kind,
                status=status,
                capability=capability,
            )
            await require_agent_catalog()
            reference_counts = _integration_workflow_reference_counts(
                workflows.list(capability=capability if capability == "mail.v1" else None)
            )
            for item in items:
                connection_id = (item.get("connection") or {}).get("connection_id")
                item["workflow_reference_count"] = reference_counts.get(
                    str(connection_id or ""), 0
                )
            total = len(items)
            page = items[offset : offset + limit]
            next_offset = offset + len(page)
            return {
                "items": page,
                "total": total,
                "offset": offset,
                "limit": limit,
                "next_offset": next_offset if next_offset < total else None,
            }
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    @app.post("/api/plugins/catalog/refresh")
    async def refresh_plugin_catalog(
        capability: str | None = None, runtime_provider_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            items = await integrations.list_catalog(force_refresh=True, capability=capability, provider_id=runtime_provider_id)
            await require_agent_catalog()
            reference_counts = _integration_workflow_reference_counts(
                workflows.list(capability=capability if capability == "mail.v1" else None)
            )
            for item in items:
                connection_id = (item.get("connection") or {}).get("connection_id")
                item["workflow_reference_count"] = reference_counts.get(
                    str(connection_id or ""), 0
                )
            return {"items": items, "total": len(items)}
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    @app.get("/api/plugins/runtime-adapters")
    def list_plugin_runtime_adapters() -> dict[str, Any]:
        items = integrations.runtime_adapters()
        return {"items": items, "total": len(items)}

    @app.get("/api/plugins/connections")
    def list_plugin_connections(
        capability: str | None = None, include_bindings: bool = False,
    ) -> dict[str, Any]:
        if capability == "mail.v1":
            service = integrations.mail.status(initialize=True)
            items = integrations.mail_connections(include_bindings)
            if not service["available"]:
                for item in items:
                    item.update(ready=False, callable=False)
            if include_bindings:
                counts = _integration_workflow_reference_counts(workflows.list(capability="mail.v1"))
                for item in items:
                    item["workflow_reference_count"] = counts.get(item["connection_id"], 0)
        elif capability:
            items = []
        else:
            items = integrations.state.list_connections()
            if include_bindings:
                groups: dict[str, list] = {}
                for binding in integrations.state.list_bindings():
                    groups.setdefault(binding["connection_id"], []).append(binding)
                for item in items:
                    item["bindings"] = groups.get(item["connection_id"], [])
        return {"items": items, "total": len(items), **({"service": service} if capability == "mail.v1" else {})}

    @app.post("/api/plugins/catalog/{catalog_id}/connect")
    async def connect_plugin_catalog_item(catalog_id: str, capability: str | None = None) -> dict[str, Any]:
        try:
            return connection_result(await integrations.connect(catalog_id), capability)
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    @app.post("/api/plugins/connections/{connection_id}/refresh")
    async def refresh_plugin_connection(connection_id: str, capability: str | None = None) -> dict[str, Any]:
        try:
            return connection_result({"connection": await integrations.refresh_connection(connection_id)}, capability)
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    @app.post("/api/plugins/connections/{connection_id}/authenticate")
    async def authenticate_plugin_connection(connection_id: str, capability: str | None = None) -> dict[str, Any]:
        try:
            return connection_result(await integrations.authenticate_connection(connection_id), capability)
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    @app.put("/api/plugins/connections/{connection_id}/enabled")
    async def set_plugin_connection_enabled(
        request: Request, connection_id: str, payload: ConnectionEnableUpdate, capability: str | None = None,
    ) -> dict[str, Any]:
        require_plugin_request(request, settings)
        try:
            connection = integrations.state.get_connection(connection_id)
            if connection["backend_id"] == integrations.mail.backend_id:
                raise denied("mail_managed_account")
            # A missing or misleading query parameter cannot exempt a compatibility account.
            is_mail = any(item["connection_id"] == connection_id for item in integrations.mail_connections())
            if capability == "mail.v1" or is_mail:
                _require_local_artifact_request(request, request.headers.get("X-SAPBA-CSRF", ""))
                if not is_mail:
                    raise denied("mail_connection_required")
                if not payload.enabled and payload.impact_digest != integrations.mail.impact(workflows, store, connection_id)["digest"]:
                    raise denied("mail_confirm_impact")
            connection = await integrations.set_connection_enabled(connection_id, payload.enabled)
            return connection_result({"connection": connection}, capability)
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    @app.get("/api/plugins/connections/{connection_id}/bindings")
    def list_plugin_connection_bindings(connection_id: str) -> dict[str, Any]:
        try:
            integrations.state.get_connection(connection_id)
            items = integrations.state.list_bindings(connection_id)
            return {"items": items, "total": len(items)}
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    @app.put(
        "/api/plugins/connections/{connection_id}/bindings/{capability}/{operation}"
    )
    async def bind_plugin_connection_tool(
        connection_id: str,
        capability: str,
        operation: str,
        payload: IntegrationBindingUpdate,
    ) -> dict[str, Any]:
        try:
            binding = await integrations.bind_tool(
                connection_id,
                capability,
                operation,
                native_server=payload.native_server,
                native_tool=payload.native_tool,
                enabled=payload.enabled,
                expected_schema_hash=payload.expected_schema_hash,
                argument_mapping=payload.argument_mapping,
            )
            return {"binding": binding}
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    import getpass
    from .mail_control import denied

    def register_mail():
        from . import mail_routes
        mail_routes.register(app, integrations,
                             lambda request, csrf: _require_local_artifact_request(request, csrf),
                             store, coordinator, workflows, workflow_drafts, workflow_management, _integration_http_error)
        integrations.mail.route_error = False
        return mail_routes

    mail_routes = None
    try:
        mail_routes = register_mail()
    except Exception:
        integrations.mail.route_error = True

    @app.get("/api/plugins/mail/state")
    def mail_state(request: Request, connection_id: str | None = None) -> dict[str, Any]:
        require_plugin_request(request, settings)
        return {**integrations.mail.status(initialize=True),
                "impact": integrations.mail.impact(workflows, store, connection_id)}

    @app.put("/api/plugins/mail/state")
    async def update_mail_state(request: Request) -> dict[str, Any]:
        nonlocal mail_routes
        require_plugin_request(request, settings)
        _require_local_artifact_request(request, request.headers.get("X-SAPBA-CSRF", ""))
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError
            def confirm():
                if data.get("impact_digest") != integrations.mail.impact(workflows, store)["digest"]:
                    raise denied("mail_confirm_impact")
            if mail_routes is None and data.get("enabled") is True:
                try:
                    mail_routes = register_mail()
                except Exception:
                    raise denied("mail_routes_unavailable") from None
            return integrations.mail.switch(data.get("enabled"), data.get("revision"), confirm=confirm)
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc
        except ValueError:
            raise HTTPException(422, {"code": "mail_configuration_invalid"}) from None

    def verify_mail_run(*args, **kwargs):
        if mail_routes is None:
            raise HTTPException(409, {"code": "mail_routes_unavailable"})
        mail_routes.verify_run(*args, **kwargs)

    @app.post("/api/runs/{run_id}/integration-actions", status_code=201)
    def create_integration_action(
        run_id: str, payload: IntegrationMailActionCreate, request: Request
    ) -> dict[str, Any]:
        try:
            _require_local_artifact_request(request, request.headers.get("X-SAPBA-CSRF", ""))
            verify_mail_run(store, run_id, coordinator)
            if payload.binding_id or payload.connection_id:
                raise HTTPException(403, {"code": "mail_workflow_action_required"})
            action = integrations.create_mail_draft(
                run_id,
                payload.draft,
                connection_id=payload.connection_id,
                binding_id=payload.binding_id,
                idempotency_key=payload.idempotency_key,
            )
            return {"action": action}
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    @app.get("/api/runs/{run_id}/integration-actions")
    def list_integration_actions(run_id: str) -> dict[str, Any]:
        try:
            verify_mail_run(store, run_id, coordinator)
            items = integrations.state.list_actions(run_id)
            for item in items:
                if item.get("connection_id"):
                    conn = integrations.state.get_connection(item["connection_id"])
                    item["sender"] = conn["metadata"].get("address") or conn["display_name"]
            return {"items": items, "total": len(items), "service": integrations.mail.status()}
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc

    @app.post("/api/runs/{run_id}/integration-actions/{action_id}/decision")
    async def decide_integration_action(
        run_id: str,
        action_id: str,
        payload: IntegrationMailActionDecision,
        request: Request,
        x_sapba_action: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            if payload.decision == "approve" and x_sapba_action != "mail-send":
                raise IntegrationError(
                    "Mail send confirmation header is required.",
                    code="integration_approval_required",
                )
            store.get_run(run_id)
            action = integrations.state.get_action(action_id)
            if action["run_id"] != run_id:
                raise IntegrationError(
                    "Integration action does not belong to this run.",
                    code="integration_action_run_mismatch",
                )
            _require_local_artifact_request(request, request.headers.get("X-SAPBA-CSRF", ""))
            verify_mail_run(store, run_id, coordinator, action, approve=payload.decision == "approve")
            result = await integrations.decide_mail_action(
                action_id,
                decision=payload.decision,
                expected_draft_digest=payload.expected_draft_digest,
                actor=getpass.getuser(),
            )
            return {"action": result}
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc
        except IntegrationError as exc:
            raise _integration_http_error(exc) from exc

    @app.get("/api/plugins/{plugin_id}")
    def get_plugin(plugin_id: str) -> dict[str, Any]:
        try:
            return plugin_manager.get(plugin_id)
        except PluginError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/capabilities")
    def list_capabilities() -> list[dict[str, Any]]:
        return plugin_manager.capabilities()

    @app.get("/api/providers/sap-read")
    def list_sap_read_providers() -> dict[str, Any]:
        providers = [
            item
            for item in plugin_manager.list()
            if any(
                capability.get("capability") == "sap_read.v2"
                for capability in item.get("capabilities") or []
            )
        ]
        return {
            "selected_provider": selected_provider,
            "selected_plugin_id": selected_plugin_id,
            "items": providers,
            "automatic_fallback": False,
        }

    @app.post("/api/providers/sap-read/{provider_id}/health")
    async def check_sap_read_provider(provider_id: str) -> dict[str, Any]:
        try:
            plugin = plugin_manager.get(provider_id)
            if not any(
                capability.get("capability") == "sap_read.v2"
                for capability in plugin.get("capabilities") or []
            ):
                raise HTTPException(404, "Not a SAP read Provider")
            health_result = await plugin_manager.health(provider_id)
            return {"plugin": plugin_manager.get(provider_id), "health": health_result}
        except PluginError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/plugins/rescan")
    async def rescan_plugins(request: Request) -> dict[str, Any]:
        require_plugin_request(request, settings)
        require_idle(settings)
        try:
            result = plugin_manager.rescan()
            await plugin_manager.start()
            return {**result, "items": plugin_manager.list()}
        except PluginError as exc:
            raise plugin_http_error(exc) from exc

    @app.post("/api/plugins/{plugin_id}/health")
    async def check_plugin_health(plugin_id: str, request: Request) -> dict[str, Any]:
        require_plugin_request(request, settings)
        try:
            health_result = await plugin_manager.health(plugin_id)
            return {"plugin": plugin_manager.get(plugin_id), "health": health_result}
        except PluginError as exc:
            raise plugin_http_error(exc) from exc

    @app.put("/api/plugins/{plugin_id}/enabled")
    async def set_plugin_enabled(
        plugin_id: str, payload: PluginEnableUpdate, request: Request
    ) -> dict[str, Any]:
        require_plugin_request(request, settings)
        if plugin_id not in plugin_manager.runtime_enabled:
            from .startup_control import maintenance_pending
            if maintenance_pending(settings.data_root):
                raise HTTPException(409, {"code": "plugin_busy"})
        try:
            return await plugin_manager.set_enabled(plugin_id, payload.enabled)
        except PluginError as exc:
            raise plugin_http_error(exc) from exc

    @app.get("/api/agents")
    async def list_agents(executable: bool = False) -> list[dict[str, Any]]:
        await plugin_manager.wait_for_startup_health("business-agent-catalog")
        try:
            return await run_in_threadpool(business_agents.executable if executable else business_agents.list)
        except PluginError as exc:
            raise HTTPException(503, {"code": exc.code, "message": str(exc)}) from exc

    @app.get("/api/agents/catalog")
    def managed_agent_catalog(
        state: str = Query("all", pattern="^(active|inactive|all)$"),
        view: str = Query("full", pattern="^(full|summary)$"),
        refresh: bool = False,
    ) -> Any:
        try:
            if view == "summary":
                return agent_catalog.get(state, refresh=refresh)
            return agent_lifecycle.catalog(state)
        except CatalogSourceChanged as exc:
            raise HTTPException(409, {"code": "agent_catalog_source_changed"}) from exc
        except AgentLifecycleError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc), "detail": exc.detail}) from exc

    @app.get("/api/agents/{agent_id}/versions")
    def list_agent_versions(agent_id: str) -> list[dict[str, Any]]:
        try:
            return agent_lifecycle.versions(agent_id)
        except KeyError as exc:
            raise HTTPException(404, "Agent not found") from exc

    @app.put("/api/agents/{agent_id}/catalog-module")
    def update_agent_catalog_module(
        agent_id: str, payload: AgentCatalogModuleUpdate
    ) -> dict[str, Any]:
        try:
            return agent_lifecycle.set_catalog_module(agent_id, payload)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.get("/api/agents/{agent_id}/versions/{version}")
    def get_agent_version(agent_id: str, version: str) -> dict[str, Any]:
        try:
            return agent_lifecycle.version(agent_id, version)
        except KeyError as exc:
            raise HTTPException(404, "Agent version not found") from exc

    @app.post("/api/agents/{agent_id}/versions/draft", status_code=201)
    def create_agent_version_draft(agent_id: str, payload: AgentVersionDraftRequest) -> dict[str, Any]:
        try:
            return agent_lifecycle.create_version_draft(
                agent_id,
                bump=payload.bump,
                expected_version=payload.expected_version,
                expected_hash=payload.expected_agent_hash,
            )
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/agents/{agent_id}/deactivate")
    def deactivate_agent(agent_id: str, payload: AgentLifecycleRequest) -> dict[str, Any]:
        try:
            return agent_lifecycle.deactivate(agent_id, payload)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/agents/{agent_id}/activate")
    def activate_agent(agent_id: str, payload: AgentActivateRequest) -> dict[str, Any]:
        try:
            return agent_lifecycle.activate(agent_id, payload)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/agents/{agent_id}/rollback")
    def rollback_agent(agent_id: str, payload: AgentActivateRequest) -> dict[str, Any]:
        try:
            return agent_lifecycle.rollback(agent_id, payload)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.delete("/api/agents/{agent_id}")
    def delete_agent(agent_id: str, payload: AgentDeleteRequest) -> dict[str, Any]:
        try:
            return agent_lifecycle.delete(agent_id, payload)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.get("/api/agents/{agent_id}")
    async def get_agent(agent_id: str, view: str = Query("manifest", pattern="^(manifest|management)$")) -> dict[str, Any]:
        try:
            if view == "management":
                values = await run_in_threadpool(management_catalog, agent_lifecycle, agent_id=agent_id)
                if not values:
                    raise KeyError(agent_id)
                return values[0]
            await plugin_manager.wait_for_startup_health("business-agent-catalog")
            return await run_in_threadpool(business_agents.get, agent_id)
        except CatalogSourceChanged as exc:
            raise HTTPException(409, {"code": "agent_catalog_source_changed"}) from exc
        except AgentLifecycleError as exc:
            raise _agent_lifecycle_http_error(exc) from exc
        except KeyError as exc:
            raise HTTPException(404, "Agent not found") from exc
        except PluginError as exc:
            raise HTTPException(503, {"code": exc.code, "message": str(exc)}) from exc

    @app.post("/api/role-matching/preflight")
    def preflight_role_matching(payload: RoleMatchingPreflightRequest) -> dict[str, Any]:
        try:
            return role_matching.preflight(
                payload.paths, role_description=payload.role_description
            )
        except Exception as exc:
            code = str(getattr(exc, "code", "role_matching_preflight_failed"))
            raise HTTPException(409, {"code": code, "message": str(exc), "detail": getattr(exc, "detail", None)}) from exc

    @app.post("/api/role-matching/sessions", status_code=202)
    async def create_role_matching_session(payload: RoleMatchingSessionCreate) -> dict[str, Any]:
        await require_agent_catalog()
        try:
            return await role_matching.create(
                paths=payload.paths,
                role_description=payload.role_description,
                locale=payload.locale,
                consent=payload.consent_to_runtime,
            )
        except RoleMatchingError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc), "detail": exc.detail}) from exc

    @app.get("/api/role-matching/sessions/{session_id}")
    def get_role_matching_session(session_id: str) -> dict[str, Any]:
        try:
            return role_matching.get(session_id)
        except KeyError as exc:
            raise HTTPException(404, "Role-matching session not found") from exc

    @app.get("/api/role-matching/sessions/{session_id}/documents")
    def get_role_matching_documents(session_id: str) -> list[dict[str, Any]]:
        try:
            return role_matching.documents(session_id)
        except KeyError as exc:
            raise HTTPException(404, "Role-matching session not found") from exc

    @app.get("/api/role-matching/sessions/{session_id}/revisions")
    def get_role_matching_revisions(session_id: str) -> list[dict[str, Any]]:
        try:
            return role_matching.revisions(session_id)
        except KeyError as exc:
            raise HTTPException(404, "Role-matching session not found") from exc

    @app.get("/api/role-matching/sessions/{session_id}/revisions/{revision}")
    def get_role_matching_revision(session_id: str, revision: int) -> dict[str, Any]:
        try:
            return role_matching.revision(session_id, revision)
        except KeyError as exc:
            raise HTTPException(404, "Role-matching revision not found") from exc

    @app.get("/api/role-matching/sessions/{session_id}/events")
    async def role_matching_events(
        request: Request, session_id: str, after: int = Query(0, ge=0)
    ) -> StreamingResponse:
        try:
            role_matching.get(session_id)
        except KeyError as exc:
            raise HTTPException(404, "Role-matching session not found") from exc

        async def stream() -> AsyncIterator[str]:
            last_event_id = request.headers.get("last-event-id", "")
            try:
                resumed = int(last_event_id) if last_event_id else 0
            except ValueError:
                resumed = 0
            sequence = max(after, resumed)
            while True:
                if await request.is_disconnected():
                    return
                events = store.role_matching_events_after(session_id, sequence)
                for event in events:
                    sequence = int(event["sequence"])
                    data = json.dumps(event, ensure_ascii=False)
                    yield f"id: {sequence}\nevent: {event['type']}\ndata: {data}\n\n"
                session = role_matching.get(session_id)
                if session["status"] in {"completed", "failed", "cancelled"} and not events:
                    return
                if not events:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(0.35)

        return StreamingResponse(
            stream(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/role-matching/sessions/{session_id}/feedback", status_code=202)
    async def submit_role_matching_feedback(
        session_id: str, payload: RoleMatchingFeedback
    ) -> dict[str, Any]:
        try:
            return await role_matching.feedback(
                session_id,
                base_revision=payload.base_revision,
                message=payload.message,
                mode=payload.rematch_mode,
                added_paths=payload.added_paths,
                added_role_description=payload.added_role_description,
                excluded_document_ids=payload.excluded_document_ids,
            )
        except KeyError as exc:
            raise HTTPException(404, "Role-matching session not found") from exc
        except RoleMatchingError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc), "detail": exc.detail}) from exc

    @app.post("/api/role-matching/sessions/{session_id}/cancel", status_code=202)
    async def cancel_role_matching_session(session_id: str) -> dict[str, Any]:
        try:
            return await role_matching.cancel(session_id)
        except KeyError as exc:
            raise HTTPException(404, "Role-matching session not found") from exc

    @app.post(
        "/api/role-matching/sessions/{session_id}/workflow-suggestions/{suggestion_id}/draft",
        status_code=201,
    )
    def create_role_matching_workflow_draft(
        session_id: str, suggestion_id: str, payload: RoleMatchingWorkflowDraftRequest
    ) -> dict[str, Any]:
        try:
            draft = role_matching.create_workflow_draft(
                session_id, suggestion_id, revision=payload.revision,
                catalog_digest=payload.expected_catalog_digest,
            )
            return draft.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Role-matching session or revision not found") from exc
        except RoleMatchingError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc), "detail": exc.detail}) from exc

    @app.get("/api/role-matching/sessions/{session_id}/revisions/{revision}/report.md")
    def download_role_matching_report(session_id: str, revision: int) -> Response:
        try:
            content = role_matching.markdown(session_id, revision)
        except KeyError as exc:
            raise HTTPException(404, "Role-matching revision not found") from exc
        return Response(content, media_type="text/markdown; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="role-matching-report.md"'})

    @app.get("/api/role-matching/sessions/{session_id}/revisions/{revision}/report.json")
    def download_role_matching_json(session_id: str, revision: int) -> Response:
        try:
            payload = role_matching.revision(session_id, revision)
        except RoleMatchingError as exc:
            raise HTTPException(status_code=404, detail={"code": exc.code, "message": str(exc)}) from exc
        return Response(
            json.dumps(payload, ensure_ascii=False, indent=2),
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="role-matching-report.json"'},
        )

    @app.get("/api/role-matching/sessions/{session_id}/revisions/{revision}/{kind}.csv")
    def download_role_matching_csv(session_id: str, revision: int, kind: str) -> Response:
        if kind not in {"operations", "agent_matches", "workflow_suggestions", "agent_gaps"}:
            raise HTTPException(404, "Role-matching table not found")
        try:
            content = role_matching.csv(session_id, revision, kind)
        except KeyError as exc:
            raise HTTPException(404, "Role-matching revision not found") from exc
        return Response("\ufeff" + content, media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{kind}.csv"'})

    @app.delete("/api/role-matching/sessions/{session_id}", status_code=204)
    async def delete_role_matching_session(session_id: str) -> Response:
        try:
            await role_matching.delete(session_id)
        except KeyError as exc:
            raise HTTPException(404, "Role-matching session not found") from exc
        except RoleMatchingError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc), "detail": exc.detail}) from exc
        return Response(status_code=204)

    def catalog_unavailable(exc: PluginError) -> HTTPException:
        state = plugin_manager.get("business-agent-catalog")["status"]
        return HTTPException(503, {
            "code": "agent_catalog_unavailable",
            "message": "Agent 目录暂不可用，请检查插件状态。Agent catalog unavailable; check plugin status.",
            "detail": {"plugin": "business-agent-catalog", "status": state, "reason": exc.code},
        })

    async def require_agent_catalog() -> None:
        # Share the deferred startup check. Never hold up health checks or unrelated runs.
        await plugin_manager.wait_for_startup_health("business-agent-catalog")
        try:
            # Re-resolve after waiting: a health result may have been superseded.
            plugin_manager.resolve(business_agents.capability, "get")
        except PluginError as exc:
            raise catalog_unavailable(exc) from exc

    workflow_dependencies = [Depends(require_agent_catalog)]

    @app.get("/api/workflows", dependencies=workflow_dependencies)
    def list_workflows() -> list[dict[str, Any]]:
        try:
            return workflows.list()
        except WorkflowError as exc:
            raise HTTPException(503, {"code": exc.code, "message": str(exc)}) from exc

    @app.get("/api/workflows/catalog", dependencies=workflow_dependencies)
    def workflow_catalog(state: str = Query(default="active")) -> list[dict[str, Any]]:
        try:
            return workflows.catalog(state)
        except WorkflowError as exc:
            raise HTTPException(503, {"code": exc.code, "message": str(exc)}) from exc

    @app.get("/api/workflows/{workflow_id}/versions", dependencies=workflow_dependencies)
    def workflow_versions(workflow_id: str) -> list[dict[str, Any]]:
        try:
            return workflows.versions(workflow_id)
        except KeyError as exc:
            raise HTTPException(404, "Workflow not found") from exc
        except WorkflowError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc)}) from exc

    @app.get("/api/workflows/{workflow_id}/versions/{version}", dependencies=workflow_dependencies)
    def workflow_version(workflow_id: str, version: str) -> dict[str, Any]:
        try:
            return workflows.get_version(workflow_id, version)
        except KeyError as exc:
            raise HTTPException(404, "Workflow version not found") from exc
        except WorkflowError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc)}) from exc

    @app.post("/api/workflows/{workflow_id}/versions/draft", status_code=201, dependencies=workflow_dependencies)
    def create_workflow_version_draft(
        workflow_id: str, payload: WorkflowVersionDraftRequest
    ) -> dict[str, Any]:
        try:
            return workflow_management.create_version_draft(
                workflow_id,
                bump=payload.bump,
                expected_version=payload.expected_version,
                expected_workflow_hash=payload.expected_workflow_hash,
            )
        except KeyError as exc:
            raise HTTPException(404, "Workflow not found") from exc
        except (WorkflowError, WorkflowDraftError) as exc:
            raise HTTPException(
                409,
                {
                    "code": getattr(exc, "code", "workflow_management_failed"),
                    "message": str(exc),
                    "detail": getattr(exc, "detail", None),
                },
            ) from exc

    @app.post("/api/workflows/{workflow_id}/deactivate", dependencies=workflow_dependencies)
    def deactivate_workflow(
        workflow_id: str, payload: WorkflowLifecycleRequest
    ) -> dict[str, Any]:
        try:
            return workflow_management.deactivate(
                workflow_id,
                expected_version=payload.expected_version,
                expected_workflow_hash=payload.expected_workflow_hash,
                reason=payload.reason,
            )
        except KeyError as exc:
            raise HTTPException(404, "Workflow not found") from exc
        except (WorkflowError, subprocess.CalledProcessError) as exc:
            raise HTTPException(
                409,
                {
                    "code": getattr(exc, "code", "workflow_management_failed"),
                    "message": str(exc),
                    "detail": getattr(exc, "detail", None),
                },
            ) from exc

    @app.post("/api/workflows/{workflow_id}/activate", dependencies=workflow_dependencies)
    def activate_workflow(
        workflow_id: str, payload: WorkflowLifecycleRequest
    ) -> dict[str, Any]:
        try:
            return workflow_management.activate(
                workflow_id,
                expected_version=payload.expected_version,
                expected_workflow_hash=payload.expected_workflow_hash,
                reason=payload.reason,
            )
        except KeyError as exc:
            raise HTTPException(404, "Workflow not found") from exc
        except (WorkflowError, subprocess.CalledProcessError) as exc:
            raise HTTPException(
                409,
                {
                    "code": getattr(exc, "code", "workflow_management_failed"),
                    "message": str(exc),
                    "detail": getattr(exc, "detail", None),
                },
            ) from exc

    @app.delete("/api/workflows/{workflow_id}", dependencies=workflow_dependencies)
    def delete_workflow(
        workflow_id: str, payload: WorkflowDeleteRequest
    ) -> dict[str, Any]:
        try:
            return workflow_management.delete(
                workflow_id,
                expected_version=payload.expected_version,
                expected_workflow_hash=payload.expected_workflow_hash,
                confirm_workflow_id=payload.confirm_workflow_id,
            )
        except KeyError as exc:
            raise HTTPException(404, "Workflow not found") from exc
        except (WorkflowError, subprocess.CalledProcessError) as exc:
            raise HTTPException(
                409,
                {
                    "code": getattr(exc, "code", "workflow_management_failed"),
                    "message": str(exc),
                    "detail": getattr(exc, "detail", None),
                },
            ) from exc

    @app.get("/api/workflows/{workflow_id}", dependencies=workflow_dependencies)
    def get_workflow(workflow_id: str) -> dict[str, Any]:
        try:
            return workflows.get(workflow_id)
        except KeyError as exc:
            raise HTTPException(404, "Workflow not found") from exc
        except WorkflowError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc)}) from exc

    @app.post("/api/runs", status_code=202)
    async def create_run(payload: RunCreate, request: Request) -> dict[str, Any]:
        if payload.agent_id or payload.mode.value == "workflow":
            await require_agent_catalog()
        try:
            run_id = await coordinator.submit(
                payload, query_origin="user" if payload.acceptance_spec is None else "system"
            )
            response: dict[str, Any] = {"run_id": run_id, "status": "queued"}
            trace = getattr(request.state, 'runtime_admission_trace', None)
            if trace is not None:
                trace.run_id = run_id
            if payload.mode.value == "free_query":
                session = store.get_free_query_session_by_run(run_id)
                if session is not None:
                    response.update(
                        {
                            "session_id": session["session_id"],
                            "iteration": session["current_iteration"],
                        }
                    )
            return response
        except KeyError as exc:
            raise HTTPException(404, "Agent or workflow not found") from exc
        except (RunExecutionError, WorkflowError) as exc:
            # A provider failure during snapshot acquisition is not a missing Agent.
            if exc.code == "agent_not_found" and isinstance(exc.__cause__, PluginError):
                raise catalog_unavailable(exc.__cause__) from exc
            detail = getattr(exc, "detail", None)
            safe_fields: list[str] = []
            if isinstance(detail, dict):
                if detail.get("field"):
                    safe_fields.append(str(detail["field"]))
                if isinstance(detail.get("fields"), list):
                    safe_fields.extend(str(field) for field in detail["fields"])
            LOGGER.warning(
                "run_create_rejected code=%s fields=%s",
                getattr(exc, "code", "run_rejected"),
                sorted(set(safe_fields)),
            )
            raise HTTPException(
                409,
                {
                    "code": getattr(exc, "code", "run_rejected"),
                    "message": str(exc),
                    "detail": getattr(exc, "detail", None),
                },
            ) from exc

    @app.get("/api/runs")
    def list_runs(limit: int = Query(50, ge=1, le=200)) -> list[dict[str, Any]]:
        return [item.model_dump(mode="json") for item in store.list_runs(limit)]

    @app.get("/api/system/free-query-history")
    def get_query_history_settings() -> dict[str, int]:
        return query_history.settings()

    @app.put("/api/system/free-query-history")
    def update_query_history_settings(payload: HistorySettingsUpdate) -> dict[str, int]:
        return query_history.update_settings(payload.retention_days)

    @app.get("/api/free-query-sessions")
    def list_query_history(limit: int = Query(20, ge=1, le=100),
                           offset: int = Query(0, ge=0)) -> dict[str, Any]:
        return query_history.list(limit=limit, offset=offset)

    @app.get("/api/free-query-history/{history_id}/retry-query")
    def get_query_history_retry(history_id: str) -> dict[str, str]:
        try:
            return query_history.retry_query(history_id)
        except KeyError as exc:
            raise HTTPException(404, "Query history expired or deleted") from exc

    @app.post("/api/free-query-sessions", status_code=201)
    def create_free_query_session(payload: FreeQuerySessionCreate) -> dict[str, Any]:
        try:
            return coordinator.create_free_query_session_from_run(payload.source_run_id)
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc
        except RunExecutionError as exc:
            raise HTTPException(
                409,
                {"code": exc.code, "message": str(exc), "detail": exc.detail},
            ) from exc

    @app.get("/api/free-query-sessions/{session_id}")
    def get_free_query_session(session_id: str) -> dict[str, Any]:
        try:
            result = coordinator.free_query_session(session_id)
            imported = store.get_draft_import(result["draft_id"]) if result.get("draft_id") else None
            result["managed_draft_id"] = imported["managed_draft_id"] if imported else None
            latest = next((i for i in result["iterations"] if i["iteration"] == result["current_iteration"]), None)
            if latest:
                result.update(drafts.source_projection(latest["run_id"], session_id))
                creation = store.creation_for_run(latest["run_id"])
                if creation:
                    result["draft_creation"] = creation
            else:
                result.update(can_create_draft=False, draft_blocker="invalid_execution_plan",
                              draft_creation_mode=None, draft_warnings=[])
            return result
        except KeyError as exc:
            raise HTTPException(404, "Free-query session not found") from exc

    @app.get("/api/free-query-sessions/{session_id}/iterations/{iteration}")
    def get_free_query_iteration(session_id: str, iteration: int) -> dict[str, Any]:
        try:
            session = coordinator.free_query_session(session_id)
        except KeyError as exc:
            raise HTTPException(404, "Free-query session not found") from exc
        match = next(
            (item for item in session["iterations"] if item["iteration"] == iteration),
            None,
        )
        if match is None:
            raise HTTPException(404, "Free-query iteration not found")
        return match

    @app.post("/api/free-query-sessions/{session_id}/feedback", status_code=202)
    async def submit_free_query_feedback(
        session_id: str, payload: FreeQueryFeedback
    ) -> dict[str, Any]:
        try:
            return await coordinator.submit_free_query_feedback(session_id, payload)
        except KeyError as exc:
            raise HTTPException(404, "Free-query session not found") from exc
        except RunExecutionError as exc:
            raise HTTPException(
                409,
                {"code": exc.code, "message": str(exc), "detail": exc.detail},
            ) from exc

    @app.post("/api/free-query-sessions/{session_id}/feedback-input", status_code=202)
    async def submit_free_query_feedback_input(
        session_id: str, payload: FreeQueryFeedbackInput
    ) -> dict[str, Any]:
        try:
            return await coordinator.provide_free_query_feedback_input(
                session_id, payload.base_iteration, payload.input,
                **({"feedback_request_id": payload.feedback_request_id, "expected_question": payload.expected_question}
                   if payload.feedback_request_id else {})
            )
        except KeyError as exc:
            raise HTTPException(404, "Free-query session not found") from exc
        except RunExecutionError as exc:
            raise HTTPException(
                409,
                {"code": exc.code, "message": str(exc), "detail": exc.detail},
            ) from exc

    @app.get(
        "/api/free-query-sessions/{session_id}/feedback-requests/{feedback_request_id}"
    )
    def get_free_query_feedback_request(
        session_id: str, feedback_request_id: str
    ) -> dict[str, Any]:
        try:
            return coordinator.free_query_feedback_request(
                session_id, feedback_request_id
            )
        except KeyError as exc:
            raise HTTPException(404, "Free-query feedback request not found") from exc

    @app.get(
        "/api/free-query-sessions/{session_id}/feedback-requests/{feedback_request_id}/events"
    )
    async def free_query_feedback_events(
        request: Request,
        session_id: str,
        feedback_request_id: str,
        after: int = Query(0, ge=0),
    ) -> StreamingResponse:
        try:
            coordinator.free_query_feedback_request(session_id, feedback_request_id)
        except KeyError as exc:
            raise HTTPException(404, "Free-query feedback request not found") from exc

        async def stream() -> AsyncIterator[str]:
            last_event_id = request.headers.get("last-event-id", "")
            try:
                resumed_after = int(last_event_id) if last_event_id else 0
            except ValueError:
                resumed_after = 0
            sequence = max(after, resumed_after)
            while True:
                if await request.is_disconnected():
                    return
                events = coordinator.free_query_feedback_events(
                    session_id, feedback_request_id, sequence
                )
                for event in events:
                    sequence = int(event["sequence"])
                    data = json.dumps(event, ensure_ascii=False)
                    yield (
                        f"id: {sequence}\nevent: {event['type']}\ndata: {data}\n\n"
                    )
                latest = coordinator.free_query_feedback_request(
                    session_id, feedback_request_id
                )
                if latest["status"] in {
                    "iteration_created",
                    "new_session_required",
                    "completed",
                    "failed",
                    "cancelled",
                } and not events:
                    return
                if not events:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(0.35)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post(
        "/api/free-query-sessions/{session_id}/feedback-requests/{feedback_request_id}/cancel"
    )
    async def cancel_free_query_feedback(
        session_id: str,
        feedback_request_id: str,
        _payload: FreeQueryFeedbackCancel,
    ) -> dict[str, Any]:
        try:
            return await coordinator.cancel_free_query_feedback(
                session_id, feedback_request_id
            )
        except KeyError as exc:
            raise HTTPException(404, "Free-query feedback request not found") from exc

    @app.post("/api/free-query-sessions/{session_id}/accept")
    def accept_free_query_result(
        session_id: str, payload: FreeQueryAccept
    ) -> dict[str, Any]:
        try:
            return coordinator.accept_free_query_result(
                session_id, payload.iteration, payload.expected_result_digest
            )
        except KeyError as exc:
            raise HTTPException(404, "Free-query session not found") from exc
        except RunExecutionError as exc:
            raise HTTPException(
                409,
                {"code": exc.code, "message": str(exc), "detail": exc.detail},
            ) from exc

    @app.post("/api/free-query-sessions/{session_id}/reopen")
    def reopen_free_query_session(session_id: str) -> dict[str, Any]:
        try:
            return coordinator.reopen_free_query_session(session_id)
        except KeyError as exc:
            raise HTTPException(404, "Free-query session not found") from exc
        except RunExecutionError as exc:
            raise HTTPException(
                409,
                {"code": exc.code, "message": str(exc), "detail": exc.detail},
            ) from exc

    def attach_management_draft(draft: Any) -> dict[str, Any]:
        payload = draft.model_dump(mode="json")
        try:
            payload.update(agent_lifecycle.import_source_draft(draft.draft_id))
        except (AgentLifecycleError, OSError, ValueError, KeyError):
            payload.update(managed_draft_id=None, management_import_status="failed",
                           management_import_error="management_import_failed")
        return payload

    def guard_source_draft_write(draft_id: str) -> None:
        imported = store.get_draft_import(draft_id)
        if imported:
            raise HTTPException(409, {"code": "draft_managed_elsewhere",
                "message": "Continue editing and publishing in Agent management.",
                "managed_draft_id": imported["managed_draft_id"]})

    @app.post("/api/free-query-sessions/{session_id}/agent-draft", status_code=201)
    async def create_free_query_session_agent_draft(
        session_id: str, payload: DraftCreate | None = None,
        background: bool = False, retry: str | None = None,
    ) -> dict[str, Any]:
        try:
            if background:
                result = await drafts.start_creation(session_id, payload, attach_management_draft, retry)
                if "source_draft_id" in result and "draft_id" not in result:
                    return JSONResponse(result, status_code=202)
                return result
            if retry is not None:
                raise DraftError("Retry requires a bound background request.", code="draft_creation_changed")
            draft = await drafts.create_from_session(
                session_id, module=payload.module if payload else None,
                expected_iteration=payload.expected_iteration if payload else None,
                expected_result_digest=payload.expected_result_digest if payload else None,
            )
            return attach_management_draft(draft)
        except KeyError as exc:
            raise HTTPException(404, "Free-query session not found") from exc
        except DraftError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc), "blocker": exc.blocker}) from exc

    def business_display_for(record: Any) -> dict[str, Any] | None:
        # Saved execution schema only. Never borrow today's Agent definition or
        # rewrite the persisted result, validation record or historical PASS.
        if record.mode.value != "agent" or record.result is None:
            return None
        try:
            snapshot = store.get_agent_run_snapshot(record.run_id)
        except KeyError:
            return None
        execution = snapshot["manifest"].get("execution") or {}
        if execution.get("mode") != "deterministic":
            return None
        from .business_result_display import project
        original = record.result.model_dump(mode="json")
        try:
            return project(original, execution.get("outputSchema") or {})
        except (TypeError, ValueError, AttributeError, KeyError):
            # An invalid legacy display must not replace a saved result with a
            # fabricated success or break access to the original run record.
            original["business_display"] = {"status": "unavailable", "code": "business_display_projection_unavailable"}
            return {"result": original, "sources": {}}

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        try:
            record = store.get_run(run_id)
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc
        payload = record.model_dump(mode="json")
        display = business_display_for(record)
        if display is not None:
            payload["result"] = display["result"]
        lifecycle_state = store.get_harness_state(run_id)
        if record.mode == "free_query":
            from .runtime_input_control import choice_groups
            from .numeric_aggregation import review_control
            question = lifecycle_state.get('input_control') or {}
            if (record.status == 'waiting_input' and question.get('status') == 'waiting'
                    and question.get('tool') == 'request_query_clarification'):
                payload['input_choices'] = choice_groups(question['question'])
            review = review_control(record, lifecycle_state)
            if review:
                payload['saved_review_request'] = review['id']
        payload['page_lease'] = {'enabled': False}  # Legacy clients; no page lifetime control.
        payload['cancellation'] = lifecycle_state.get('cancellation')
        payload['cleanup_pending'] = lifecycle_state.get('cleanup_incomplete') is True
        job = store.latest_execution_job_for_subject(run_id, statuses=('queued', 'running'))
        payload['queue_position'] = coordinator.scheduler.queue_position(job['job_id']) if job and job['status'] == 'queued' else None
        free_query_session = store.get_free_query_session_by_run(run_id)
        if free_query_session is not None:
            iteration = store.get_free_query_iteration_by_run(run_id)
            from .free_query_display import project as free_query_progress
            payload['progress_display'] = free_query_progress(store,record,iteration)
            if iteration:
                payload['execution_facts'] = coordinator._free_query_execution_facts(record,iteration)
            payload["free_query_session"] = {
                "session_id": free_query_session["session_id"],
                "status": free_query_session["status"],
                "current_iteration": free_query_session["current_iteration"],
                "accepted_iteration": free_query_session["accepted_iteration"],
                "iteration": iteration["iteration"] if iteration else None,
            }
        if record.result and record.result.mode.value == "workflow":
            derived = record.result.workflow_presentation or compose_workflow_presentation(
                record.result
            )
            if derived:
                payload["result"]["workflow_presentation"] = derived
        if record.mode.value == "free_query":
            payload.update(drafts.source_projection(run_id))
        return payload

    def workflow_view_for(run_id: str) -> tuple[Any, dict[str, Any]]:
        try:
            record = store.get_run(run_id)
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc
        if record.result is None:
            raise HTTPException(409, "Run result is not available")
        view = record.result.workflow_presentation or compose_workflow_presentation(
            record.result
        )
        if not view:
            raise HTTPException(404, "Workflow presentation is not available")
        return record.result, view

    @app.get("/api/runs/{run_id}/workflow-presentation")
    def get_workflow_presentation(run_id: str) -> dict[str, Any]:
        _, view = workflow_view_for(run_id)
        return view

    @app.get("/api/runs/{run_id}/workflow-presentation/tables/{table_id}/rows")
    def get_workflow_presentation_rows(
        run_id: str,
        table_id: str,
        offset: int = Query(0, ge=0),
        limit: int = Query(200, ge=1, le=200),
    ) -> dict[str, Any]:
        result, _ = workflow_view_for(run_id)
        try:
            return workflow_presentation_table_page(
                result, table_id, offset=offset, limit=limit
            )
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/runs/{run_id}/workflow-report.md")
    def download_workflow_report(run_id: str) -> Response:
        _, view = workflow_view_for(run_id)
        return Response(
            workflow_markdown_report(view),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="workflow-report.md"'},
        )

    @app.get("/api/runs/{run_id}/workflow-orders.csv")
    def download_workflow_orders(run_id: str) -> Response:
        _, view = workflow_view_for(run_id)
        return Response(
            "\ufeff" + workflow_orders_csv(view),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="workflow-orders.csv"'},
        )

    @app.get("/api/runs/{run_id}/workflow-ap-scopes.csv")
    def download_workflow_scopes(run_id: str) -> Response:
        _, view = workflow_view_for(run_id)
        return Response(
            "\ufeff" + workflow_ap_scopes_csv(view),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="workflow-ap-scopes.csv"'},
        )

    @app.get("/api/runs/{run_id}/presentation/blocks/{block_index}/rows")
    def get_presentation_table_rows(
        run_id: str,
        block_index: int,
        offset: int = Query(0, ge=0),
        limit: int = Query(200, ge=1, le=200),
        group: str | None = Query(None, max_length=500),
    ) -> dict[str, Any]:
        try:
            record = store.get_run(run_id)
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc
        if record.result is None:
            raise HTTPException(409, "Run result is not available")
        display = business_display_for(record)
        if display is not None:
            from .business_result_display import table_page
            try:
                page = table_page(display, block_index, offset=offset, limit=limit, group=group)
            except ValueError as exc:
                raise HTTPException(404, str(exc)) from exc
            if page is not None:
                return page
        elif group is not None:
            raise HTTPException(404, "This result has no declared grouping.")
        output_schema: dict[str, Any] | None = None
        if record.agent_id:
            try:
                manifest = agents.get(record.agent_id)
            except KeyError:
                manifest = {}
            execution = manifest.get("execution") if isinstance(manifest, dict) else None
            candidate = execution.get("outputSchema") if isinstance(execution, dict) else None
            output_schema = candidate if isinstance(candidate, dict) else None
        try:
            return presentation_table_page(
                record.result,
                block_index,
                offset=offset,
                limit=limit,
                output_schema=output_schema,
            )
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/runs/{run_id}/artifacts/{name}")
    def download_artifact(run_id: str, name: str) -> FileResponse:
        try:
            record = store.get_run(run_id)
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc
        allowed = {
            str(item.get("name")): str(item.get("media_type") or "application/octet-stream")
            for item in (record.result.artifacts if record.result else [])
        }
        if name not in allowed or Path(name).name != name:
            raise HTTPException(404, "Artifact not found")
        path = (settings.data_root / "artifacts" / run_id / name).resolve()
        artifact_root = (settings.data_root / "artifacts" / run_id).resolve()
        if artifact_root not in path.parents or not path.is_file():
            raise HTTPException(404, "Artifact not found")
        return FileResponse(path, media_type=allowed[name], filename=name)

    restricted_headers = {
        "Cache-Control": "no-store",
        "Content-Security-Policy": "sandbox",
        "X-Content-Type-Options": "nosniff",
    }

    def _require_local_artifact_request(request: Request, csrf: str | None = None) -> None:
        origin = str(request.headers.get("origin") or "")
        allowed_origins = set(settings.local_ui_origins)
        if origin not in allowed_origins:
            raise HTTPException(403, "Restricted evidence is available only to the local UI.")
        if csrf is not None and not hmac.compare_digest(csrf, artifact_csrf_token):
            raise HTTPException(403, "Restricted evidence CSRF validation failed.")

    def _consume_reveal_token(
        run_id: str,
        artifact_id: str,
        operation: str,
        token: str | None,
    ) -> dict[str, Any]:
        if not token:
            raise HTTPException(401, "A reveal token is required.")
        try:
            artifact = store.get_structured_artifact(run_id, artifact_id)
        except KeyError as exc:
            raise HTTPException(404, "Restricted evidence not found") from exc
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        if not store.consume_artifact_reveal_token(
            token_hash=token_hash,
            run_id=run_id,
            artifact_id=artifact_id,
            operation=operation,
            artifact_sha256=str(artifact["sha256"]),
            now=now,
        ):
            raise HTTPException(401, "Reveal token is invalid, expired, or already used.")
        return artifact

    def _artifact_cursor(
        *, run_id: str, artifact_id: str, artifact_sha256: str, offset: int
    ) -> str:
        payload = json.dumps(
            {
                "run_id": run_id,
                "artifact_id": artifact_id,
                "sha256": artifact_sha256,
                "offset": offset,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        signature = hmac.new(
            artifact_csrf_token.encode("utf-8"), payload, hashlib.sha256
        ).digest()
        return base64.urlsafe_b64encode(payload + signature).decode("ascii").rstrip("=")

    def _artifact_cursor_offset(
        cursor: str,
        *,
        run_id: str,
        artifact_id: str,
        artifact_sha256: str,
    ) -> int:
        try:
            encoded = cursor + "=" * (-len(cursor) % 4)
            decoded = base64.urlsafe_b64decode(encoded.encode("ascii"))
            payload, signature = decoded[:-32], decoded[-32:]
            expected = hmac.new(
                artifact_csrf_token.encode("utf-8"), payload, hashlib.sha256
            ).digest()
            value = json.loads(payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(400, "Restricted evidence cursor is invalid.") from exc
        if not hmac.compare_digest(signature, expected) or (
            value.get("run_id") != run_id
            or value.get("artifact_id") != artifact_id
            or value.get("sha256") != artifact_sha256
        ):
            raise HTTPException(400, "Restricted evidence cursor is invalid.")
        offset = value.get("offset")
        if not isinstance(offset, int) or offset < 0:
            raise HTTPException(400, "Restricted evidence cursor is invalid.")
        return offset

    @app.get("/api/security/csrf")
    def artifact_csrf(request: Request) -> JSONResponse:
        _require_local_artifact_request(request)
        return JSONResponse({"csrf_token": artifact_csrf_token}, headers=restricted_headers)

    @app.post("/api/runs/{run_id}/structured-artifacts/{artifact_id}/reveal")
    def reveal_structured_artifact(
        request: Request,
        run_id: str,
        artifact_id: str,
        payload: ArtifactRevealRequest,
        x_sapba_csrf: str = Header(alias="X-SAPBA-CSRF"),
    ) -> JSONResponse:
        _require_local_artifact_request(request, x_sapba_csrf)
        try:
            artifact = store.get_structured_artifact(run_id, artifact_id)
            RestrictedArtifactStore._require_available(artifact)
        except KeyError as exc:
            raise HTTPException(404, "Restricted evidence not found") from exc
        except RestrictedArtifactError as exc:
            raise HTTPException(410, {"code": exc.code, "message": str(exc)}) from exc
        token = secrets.token_urlsafe(32)
        expires = datetime.now(timezone.utc) + timedelta(minutes=2)
        store.save_artifact_reveal_token(
            token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
            run_id=run_id,
            artifact_id=artifact_id,
            operation=payload.operation,
            artifact_sha256=str(artifact["sha256"]),
            expires_at=expires.isoformat(),
        )
        store.append_event(
            run_id,
            "restricted_artifact_reveal_authorized",
            {"artifact_id": artifact_id, "operation": payload.operation},
        )
        return JSONResponse(
            {"token": token, "operation": payload.operation, "expires_at": expires.isoformat()},
            headers=restricted_headers,
        )

    @app.get("/api/runs/{run_id}/structured-artifacts/{artifact_id}/rows")
    def structured_artifact_rows(
        request: Request,
        run_id: str,
        artifact_id: str,
        offset: int = Query(0, ge=0),
        cursor: str | None = Query(default=None),
        limit: int = Query(20, ge=1, le=200),
        x_sapba_reveal_token: str | None = Header(default=None, alias="X-SAPBA-Reveal-Token"),
    ) -> JSONResponse:
        _require_local_artifact_request(request)
        artifact = _consume_reveal_token(
            run_id, artifact_id, "rows", x_sapba_reveal_token
        )
        if cursor:
            offset = _artifact_cursor_offset(
                cursor,
                run_id=run_id,
                artifact_id=artifact_id,
                artifact_sha256=str(artifact["sha256"]),
            )
        try:
            rows = restricted_artifacts.rows(run_id, artifact_id)
        except RestrictedArtifactError as exc:
            raise HTTPException(410, {"code": exc.code, "message": str(exc)}) from exc
        store.append_event(
            run_id,
            "restricted_artifact_revealed",
            {"artifact_id": artifact_id, "operation": "rows"},
        )
        next_offset = offset + limit
        return JSONResponse(
            {
                "offset": offset,
                "limit": limit,
                "total_rows": len(rows),
                "rows": rows[offset : next_offset],
                "next_cursor": (
                    _artifact_cursor(
                        run_id=run_id,
                        artifact_id=artifact_id,
                        artifact_sha256=str(artifact["sha256"]),
                        offset=next_offset,
                    )
                    if next_offset < len(rows)
                    else None
                ),
            },
            headers=restricted_headers,
        )

    @app.get("/api/runs/{run_id}/structured-artifacts/{artifact_id}/download")
    def structured_artifact_download(
        request: Request,
        run_id: str,
        artifact_id: str,
        x_sapba_reveal_token: str | None = Header(default=None, alias="X-SAPBA-Reveal-Token"),
    ) -> Response:
        _require_local_artifact_request(request)
        _consume_reveal_token(run_id, artifact_id, "download", x_sapba_reveal_token)
        try:
            rows = restricted_artifacts.rows(run_id, artifact_id)
        except RestrictedArtifactError as exc:
            raise HTTPException(410, {"code": exc.code, "message": str(exc)}) from exc
        store.append_event(
            run_id,
            "restricted_artifact_revealed",
            {"artifact_id": artifact_id, "operation": "download"},
        )
        columns = sorted({str(key) for row in rows for key in row})
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(buffer, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: _safe_csv_cell(row.get(key)) for key in columns})
        headers = {
            **restricted_headers,
            "Content-Disposition": f'attachment; filename="{artifact_id}.csv"',
        }
        return Response(
            content="\ufeff" + buffer.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers=headers,
        )

    @app.delete("/api/runs/{run_id}/structured-artifacts/{artifact_id}")
    def delete_structured_artifact(
        request: Request,
        run_id: str,
        artifact_id: str,
        payload: ArtifactDeleteRequest,
        x_sapba_csrf: str = Header(alias="X-SAPBA-CSRF"),
    ) -> JSONResponse:
        _require_local_artifact_request(request, x_sapba_csrf)
        try:
            artifact = restricted_artifacts.delete(run_id, artifact_id, reason=payload.reason)
        except KeyError as exc:
            raise HTTPException(404, "Restricted evidence not found") from exc
        store.append_event(
            run_id,
            "restricted_artifact_deleted",
            {"artifact_id": artifact_id, "reason": payload.reason},
        )
        return JSONResponse(
            RestrictedArtifactStore.public_ref(artifact), headers=restricted_headers
        )

    @app.get("/api/runs/{run_id}/events")
    async def run_events(
        request: Request,
        run_id: str,
        after: int = Query(0, ge=0),
    ) -> StreamingResponse:
        try:
            store.get_run(run_id)
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc

        async def stream() -> AsyncIterator[str]:
            last_event_id = request.headers.get("last-event-id", "")
            try:
                resumed_after = int(last_event_id) if last_event_id else 0
            except ValueError:
                resumed_after = 0
            sequence = max(after, resumed_after)
            while True:
                if await request.is_disconnected():
                    return
                events = store.events_after(run_id, sequence)
                for event in events:
                    sequence = event.sequence
                    data = json.dumps(event.model_dump(mode="json"), ensure_ascii=False)
                    yield f"id: {event.sequence}\nevent: {event.type}\ndata: {data}\n\n"
                record = store.get_run(run_id)
                if record.status in TERMINAL_STATUSES and not events:
                    return
                if not events:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(0.35)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/runs/{run_id}/input", status_code=202)
    async def provide_input(run_id: str, payload: RunInput, request: Request) -> dict[str, Any]:
        try:
            if payload.clarification_disposition == 'review_saved':
                authentication_request(request)
                return await coordinator.review_saved_quantity(run_id, payload.input_request_id, harness_broker)
            mode = await coordinator.provide_input(
                run_id, payload.input, payload.sensitive_inputs, input_request_id=payload.input_request_id,
                **({"clarification_disposition": payload.clarification_disposition} if payload.clarification_disposition else {})
            )
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc
        except RunExecutionError as exc:
            if (exc.code.startswith(('runtime_authentication_', 'workbuddy_', 'saved_review_'))
                    or exc.code in ('input_choice_ambiguous','runtime_cleanup_incomplete','sdk_maintenance_active')):
                raise HTTPException(409, {"code": exc.code, "phase": (exc.detail or {}).get("phase")
                    if isinstance(exc.detail, dict) else None}) from exc
            raise HTTPException(409, str(exc)) from exc
        return {"run_id": run_id, "status": "accepted", "mode": mode}

    @app.put('/api/runs/{run_id}/view-lease', deprecated=True)
    async def update_run_page_lease(run_id: str, payload: 'RunPageLease') -> dict[str, Any]:
        """Compatibility only: accepting an old heartbeat never changes run state."""
        try:
            store.get_run(run_id)
        except KeyError as exc:
            raise HTTPException(404, 'Run not found') from exc
        return {'enabled': False}

    @app.post("/api/runs/{run_id}/cancel", status_code=202)
    async def cancel_run(run_id: str) -> dict[str, str]:
        try:
            coordinator.request_cancel(run_id)
        except KeyError as exc:
            raise HTTPException(404, "Run not found") from exc
        return {"run_id": run_id, "status": "cancellation_requested"}

    @app.post(
        "/api/internal/harness/tools/{tool_name}",
        include_in_schema=False,
    )
    async def harness_tool_call(
        tool_name: str,
        payload: dict[str, Any],
        x_sapba_run: str = Header(default=""),
        x_sapba_capability: str = Header(default=""),
    ) -> dict[str, Any]:
        arguments = payload.get("arguments")
        if not isinstance(arguments, dict):
            raise HTTPException(422, "arguments must be an object")
        result = await harness_broker.handle(
            x_sapba_run, x_sapba_capability, tool_name, dict(arguments)
        )
        if result.get("code") == "harness_capability_denied":
            raise HTTPException(403, "Harness capability denied")
        return result

    @app.get("/api/runtime-change-sets/{change_set_id}")
    def runtime_change_set(change_set_id: str) -> dict[str, Any]:
        from .runtime_changesets import RuntimeChangeSets
        from .runtime_execution import RuntimeExecutionError
        try:
            return RuntimeChangeSets(settings.data_root / "runtime-change-sets").get(change_set_id)
        except RuntimeExecutionError as exc:
            raise HTTPException(404 if exc.code.endswith("not_found") else 409, {"code": exc.code}) from exc

    @app.post("/api/runtime-change-sets/{change_set_id}/confirm-and-apply")
    def confirm_runtime_change_set(change_set_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        from .runtime_changesets import RuntimeChangeSets
        from .runtime_execution import RuntimeExecutionError
        if type(payload.get("expectedRevision")) is not int or not isinstance(payload.get("digest"), str):
            raise HTTPException(422, {"code": "runtime_changeset_confirmation_invalid"})
        try:
            return RuntimeChangeSets(settings.data_root / "runtime-change-sets").require_applicable(
                change_set_id, revision=payload["expectedRevision"], digest=payload["digest"])
        except RuntimeExecutionError as exc:
            raise HTTPException(404 if exc.code.endswith("not_found") else 409, {"code": exc.code}) from exc

    @app.get("/api/tools/sap-read")
    async def sap_read_tools(query: str = "") -> dict[str, Any]:
        try:
            return await sap_read.catalog(query=query, limit=100)
        except (SapReadError, PluginError) as exc:
            raise HTTPException(503, {"code": exc.code, "message": str(exc)}) from exc

    @app.get("/api/tools/skills")
    async def skill_tools() -> list[dict[str, Any]]:
        await plugin_manager.wait_for_startup_health("sapskillhub")
        try:
            return await run_in_threadpool(skills.list_all_approved_skills)
        except PluginError as exc:
            raise HTTPException(503, {"code": exc.code, "message": str(exc)}) from exc

    @app.post("/api/runs/{run_id}/create-agent-draft", status_code=201)
    async def create_draft(run_id: str, payload: DraftCreate) -> dict[str, Any]:
        try:
            origin = _agent_draft_origin(workflow_drafts, payload)
            draft = await drafts.create_from_run(
                run_id, payload.correction, origin=origin, module=payload.module
            )
            if origin:
                workflow_drafts.link_agent_draft(
                    str(origin["workflow_draft_id"]), str(origin["gap_id"]), draft.draft_id
                )
            return attach_management_draft(draft)
        except KeyError as exc:
            raise HTTPException(404, "Run or workflow gap not found") from exc
        except WorkflowDraftError as exc:
            raise HTTPException(
                409, {"code": exc.code, "message": str(exc), "detail": exc.detail}
            ) from exc
        except DraftError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc), "blocker": exc.blocker}) from exc

    @app.post("/api/authoring/drafts", status_code=201)
    async def create_authoring_draft(payload: DraftAuthoringCreate) -> dict[str, Any]:
        try:
            origin = _agent_draft_origin(workflow_drafts, payload)
            draft = await drafts.create_from_run(
                payload.run_id, payload.correction, origin=origin, module=payload.module
            )
            if origin:
                workflow_drafts.link_agent_draft(
                    str(origin["workflow_draft_id"]), str(origin["gap_id"]), draft.draft_id
                )
            return attach_management_draft(draft)
        except KeyError as exc:
            raise HTTPException(404, "Run or workflow gap not found") from exc
        except WorkflowDraftError as exc:
            raise HTTPException(
                409, {"code": exc.code, "message": str(exc), "detail": exc.detail}
            ) from exc
        except DraftError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/authoring/drafts/{draft_id}/import-to-management")
    def import_authoring_draft(draft_id: str, _payload: DraftImportRequest | None = None) -> dict[str, Any]:
        try:
            return agent_lifecycle.import_source_draft(draft_id)
        except KeyError as exc:
            raise HTTPException(404, "Source draft not found") from exc
        except AgentLifecycleError as exc:
            raise _agent_lifecycle_http_error(exc) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(409, {"code": "management_import_failed", "message": "The draft could not be imported; its source is retained."}) from exc

    @app.get("/api/authoring/drafts/{draft_id}")
    def get_draft(draft_id: str) -> dict[str, Any]:
        try:
            return store.get_draft(draft_id).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Draft not found") from exc

    @app.post("/api/authoring/drafts/{draft_id}/validate")
    def validate_draft(draft_id: str) -> dict[str, Any]:
        guard_source_draft_write(draft_id)
        try:
            return drafts.validate(draft_id).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Draft not found") from exc

    @app.post("/api/authoring/drafts/{draft_id}/input")
    def revise_draft(draft_id: str, payload: DraftInput) -> dict[str, Any]:
        guard_source_draft_write(draft_id)
        try:
            return drafts.add_review_input(draft_id, payload.input).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Draft not found") from exc
        except DraftError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/authoring/drafts/{draft_id}/apply")
    def apply_draft(draft_id: str) -> dict[str, Any]:
        guard_source_draft_write(draft_id)
        try:
            store.get_draft(draft_id)
        except KeyError as exc:
            raise HTTPException(404, "Draft not found") from exc
        raise HTTPException(409, {
            "code": "agent_managed_publication_required",
            "message": "Import this draft into Agent management, confirm its technical ID and complete acceptance before publication.",
            "import_url": f"/api/authoring/drafts/{draft_id}/import-to-management",
        })

    @app.post("/api/authoring/agents", status_code=201)
    async def create_managed_agent_draft(payload: AgentAuthoringCreate) -> dict[str, Any]:
        try:
            return await agent_lifecycle.create(payload)
        except (AgentLifecycleError, KeyError, DraftError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.delete("/api/authoring/draft-creations/{draft_id}")
    def dismiss_creation(draft_id: str, expected: str) -> dict[str, str]:
        import re
        if not re.fullmatch(r"draft_[0-9a-f]{12}", draft_id):
            raise HTTPException(404, "Unknown creation")
        if ((settings.draft_root / draft_id).exists() or
                not store.dismiss_failed_creation(draft_id, expected)):
            raise HTTPException(409, {"code": "draft_creation_changed"})
        return {"status": "dismissed", "source_draft_id": draft_id}

    @app.get("/api/authoring/agents")
    def list_managed_agent_drafts(
        state: str = Query(default="all", pattern="^(all|unpublished)$"),
    ) -> list[dict[str, Any]]:
        return agent_lifecycle.list_drafts(state)

    @app.get("/api/authoring/agents/{draft_id}")
    def get_managed_agent_draft(
        draft_id: str, view: str | None = Query(default=None, pattern="^acceptance_setup$"),
    ) -> dict[str, Any]:
        try:
            if view == "acceptance_setup":
                # Display preparation does not need conversations, revisions,
                # artifacts or management history. Execution still validates all.
                draft = store.get_agent_authoring_draft(draft_id)
                value = {"draft_id": draft["draft_id"], "revision": draft["revision"]}
            else:
                value = agent_lifecycle.get_draft(draft_id)
                if value.get("trial_review"):
                    # This page reviews persisted material. Opening or polling it must
                    # not resolve the unrelated default provider or probe a reviewer.
                    return value
            try:
                from .acceptance_runtime import resolve_acceptance_runtime, acceptance_runtime_digest
                runtime = resolve_acceptance_runtime(sdk_registry)
                value["formal_acceptance_runtime"] = runtime
                value["formal_acceptance_runtime_digest"] = acceptance_runtime_digest(runtime)
            except Exception as exc:
                value["formal_acceptance_runtime"] = {
                    "available": False,
                    "error": {"code": str(getattr(exc, "code", "runtime_not_selectable"))},
                }
            return value
        except KeyError as exc:
            raise HTTPException(404, "Agent draft not found") from exc

    @app.put("/api/authoring/agents/{draft_id}")
    def update_managed_agent_draft(draft_id: str, payload: AgentDraftUpdate) -> dict[str, Any]:
        try:
            return agent_lifecycle.update(draft_id, payload)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.put("/api/authoring/agents/{draft_id}/ui-state")
    def update_agent_draft_ui_state(
        draft_id: str, payload: AgentDraftUiStateUpdate
    ) -> dict[str, Any]:
        try:
            return agent_lifecycle.set_draft_ui_state(draft_id, payload.last_step)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.put("/api/authoring/agents/{draft_id}/catalog-module")
    def update_agent_draft_catalog_module(
        draft_id: str, payload: AgentDraftCatalogModuleUpdate
    ) -> dict[str, Any]:
        try:
            return agent_lifecycle.set_draft_catalog_module(draft_id, payload)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/authoring/agents/{draft_id}/technical-id/check")
    def check_agent_technical_id(draft_id: str, payload: AgentTechnicalIdCheck) -> dict[str, Any]:
        try:
            return agent_lifecycle.check_technical_id(draft_id, payload.agent_id)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.put("/api/authoring/agents/{draft_id}/technical-id")
    def update_agent_technical_id(draft_id: str, payload: AgentTechnicalIdUpdate) -> dict[str, Any]:
        try:
            return agent_lifecycle.set_technical_id(draft_id, payload)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.delete("/api/authoring/agents/{draft_id}")
    def delete_managed_agent_draft(
        draft_id: str, payload: AgentDraftDeleteRequest
    ) -> dict[str, Any]:
        try:
            return agent_lifecycle.delete_draft(draft_id, payload)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.get("/api/authoring/agents/{draft_id}/diff")
    def managed_agent_diff(
        draft_id: str,
        from_revision: int | None = Query(default=None, alias="fromRevision", ge=1),
        to_revision: int | None = Query(default=None, alias="toRevision", ge=1),
        baseline: str = Query(default="revision", pattern="^(revision|source)$"),
    ) -> dict[str, Any]:
        try:
            return agent_lifecycle.get_diff(draft_id, from_revision, to_revision, baseline=baseline)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.get("/api/authoring/agents/{draft_id}/conversation")
    def managed_agent_conversation(draft_id: str) -> dict[str, Any]:
        try:
            return agent_lifecycle.conversation(draft_id)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.get("/api/authoring/agents/{draft_id}/conversation/events")
    async def managed_agent_conversation_events(
        request: Request, draft_id: str, after: int = Query(0, ge=0),
    ) -> StreamingResponse:
        try:
            agent_lifecycle.store.get_agent_authoring_draft(draft_id)
        except KeyError as exc:
            raise HTTPException(404, "Agent draft not found") from exc

        from .agent_feedback_events import stream_feedback_events
        return StreamingResponse(stream_feedback_events(request, agent_lifecycle.store, draft_id, after=after), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/authoring/agents/{draft_id}/feedback/{turn_number}/cancel")
    async def cancel_managed_agent_feedback(draft_id: str, turn_number: int) -> dict[str, Any]:
        try:
            return await agent_lifecycle.cancel_feedback(draft_id, turn_number)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/authoring/agents/{draft_id}/feedback-images")
    def upload_managed_agent_feedback_image(
        draft_id: str, payload: AgentFeedbackImageUpload,
    ) -> dict[str, Any]:
        try:
            return agent_lifecycle.save_feedback_image(draft_id, payload.data_url)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/authoring/agents/{draft_id}/feedback", status_code=202)
    async def revise_managed_agent_with_runtime(
        draft_id: str, payload: AgentFeedbackRequest
    ) -> dict[str, Any]:
        try:
            return await agent_lifecycle.submit_feedback(draft_id, payload)
        except (AgentLifecycleError, KeyError, PluginError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/authoring/agents/{draft_id}/undo")
    def undo_managed_agent_revision(draft_id: str, payload: AgentUndoRequest) -> dict[str, Any]:
        try:
            return agent_lifecycle.undo(
                draft_id,
                expected_revision=payload.base_revision,
                target_revision=payload.target_revision,
            )
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/authoring/agents/{draft_id}/validate")
    def validate_managed_agent_draft(
        draft_id: str, payload: AgentStaticValidationRequest | None = None,
    ) -> dict[str, Any]:
        try:
            return agent_lifecycle.validate(draft_id, expected_revision=payload.expected_revision if payload else None)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/authoring/agents/{draft_id}/live-validate", status_code=202)
    async def live_validate_managed_agent(
        draft_id: str, payload: AgentLiveValidationRequest
    ) -> dict[str, Any]:
        try:
            return await agent_lifecycle.live_validate(
                draft_id, purpose=payload.purpose, confirm_debug=payload.confirm_debug, fixture=payload.fixture,
                input_value=payload.input,
                auto_discover=payload.auto_discover,
                expected_revision=payload.expected_revision,
                sensitive_inputs=payload.sensitive_inputs,
                request_id=payload.request_id,
            )
        except (AgentLifecycleError, RunExecutionError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/authoring/agents/{draft_id}/sample-discovery/preflight")
    def preflight_managed_agent_sample_discovery(
        draft_id: str, payload: AgentSampleDiscoveryRequest,
    ) -> dict[str, Any]:
        try:
            return sample_discovery.preflight(draft_id, payload)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/authoring/agents/{draft_id}/sample-discovery", status_code=202)
    async def start_managed_agent_sample_discovery(
        draft_id: str, payload: AgentSampleDiscoveryRequest,
    ) -> dict[str, Any]:
        try:
            return sample_discovery.start(draft_id, payload)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.get("/api/authoring/agents/{draft_id}/sample-discovery/{run_id}")
    def get_managed_agent_sample_discovery(draft_id: str, run_id: str) -> dict[str, Any]:
        try:
            return sample_discovery.get(draft_id, run_id)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/authoring/agents/{draft_id}/sample-discovery/{run_id}/cancel")
    async def cancel_managed_agent_sample_discovery(draft_id: str, run_id: str) -> dict[str, Any]:
        try:
            return await sample_discovery.cancel(draft_id, run_id)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/authoring/agents/{draft_id}/acceptance-campaigns", status_code=202)
    async def start_managed_agent_acceptance_campaign(
        draft_id: str, payload: AgentAcceptanceCampaignRequest,
    ) -> dict[str, Any]:
        try:
            return acceptance_campaigns.start(draft_id, payload, managed_publication=True)
        except (AgentLifecycleError, RunExecutionError, KeyError, ValueError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.get("/api/authoring/agents/{draft_id}/acceptance-campaigns")
    def list_managed_agent_acceptance_campaigns(draft_id: str) -> list[dict[str, Any]]:
        try:
            agent_lifecycle.get_draft(draft_id)
            return acceptance_campaigns.list(draft_id)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.get("/api/authoring/agents/{draft_id}/acceptance-campaigns/{campaign_id}")
    def get_managed_agent_acceptance_campaign(
        draft_id: str, campaign_id: str,
    ) -> dict[str, Any]:
        try:
            return acceptance_campaigns.get(draft_id, campaign_id)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.get("/api/authoring/agents/{draft_id}/acceptance-campaigns/{campaign_id}/events")
    async def managed_agent_acceptance_events(
        request: Request, draft_id: str, campaign_id: str,
        after: int = Query(0, ge=0),
    ) -> StreamingResponse:
        try:
            acceptance_campaigns.get(draft_id, campaign_id)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

        async def stream() -> AsyncIterator[str]:
            last_event_id = request.headers.get("last-event-id", "")
            try:
                resumed = int(last_event_id) if last_event_id else 0
            except ValueError:
                resumed = 0
            sequence = max(after, resumed)
            while True:
                if await request.is_disconnected():
                    return
                events = acceptance_campaigns.events(draft_id, campaign_id, sequence)
                for event in events:
                    sequence = int(event["sequence"])
                    yield (
                        f"id: {sequence}\nevent: {event['type']}\n"
                        f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                    )
                current = acceptance_campaigns.get(draft_id, campaign_id)
                if current["status"] in TERMINAL_CAMPAIGN_STATUSES and not events:
                    return
                if not events:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(
            stream(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/authoring/agents/{draft_id}/acceptance-campaigns/{campaign_id}/cancel")
    async def cancel_managed_agent_acceptance_campaign(
        draft_id: str, campaign_id: str,
    ) -> dict[str, Any]:
        try:
            return await acceptance_campaigns.cancel(draft_id, campaign_id)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.get("/api/authoring/agents/{draft_id}/acceptance-campaigns/{campaign_id}/artifacts/{name}")
    def managed_agent_acceptance_artifact(
        draft_id: str, campaign_id: str, name: str,
    ) -> FileResponse:
        try:
            path = acceptance_campaigns.artifact(draft_id, campaign_id, name)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc
        media = "application/json" if name.endswith(".json") else "text/markdown; charset=utf-8"
        return FileResponse(path, media_type=media, filename=name)

    @app.get("/api/authoring/agents/{draft_id}/validation-report")
    def managed_agent_validation_report(draft_id: str) -> dict[str, Any]:
        try:
            return agent_lifecycle.validation_report(draft_id)
        except (AgentLifecycleError, KeyError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/authoring/agents/{draft_id}/publish", status_code=202)
    async def publish_managed_agent(draft_id: str, payload: AgentPublishRequest) -> dict[str, Any]:
        try:
            current = agent_lifecycle.get_draft(draft_id)
            if int(current["revision"]) != payload.expected_revision:
                raise AgentLifecycleError(
                    "Agent draft revision changed.", code="agent_draft_conflict"
                )
            return agent_lifecycle.start_publish(draft_id, payload)
        except (AgentLifecycleError, KeyError, subprocess.CalledProcessError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/authoring/agents/{draft_id}/activate", status_code=202)
    async def activate_published_agent_draft(
        draft_id: str, payload: AgentDraftActivationRequest
    ) -> dict[str, Any]:
        try:
            return agent_lifecycle.start_activation(draft_id, payload)
        except (AgentLifecycleError, KeyError, subprocess.CalledProcessError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/authoring/agents/{draft_id}/refresh-site", status_code=202)
    async def refresh_published_agent_site(
        draft_id: str, payload: AgentSiteRefreshRequest
    ) -> dict[str, Any]:
        try:
            return agent_lifecycle.start_site_refresh(draft_id, payload)
        except (AgentLifecycleError, KeyError, subprocess.CalledProcessError) as exc:
            raise _agent_lifecycle_http_error(exc) from exc

    @app.post("/api/authoring/workflows", status_code=201)
    def create_workflow_draft(payload: WorkflowDraftCreate) -> dict[str, Any]:
        try:
            return workflow_drafts.create(
                payload.title, payload.description, payload.workflow, payload.requestId
            ).model_dump(mode="json")
        except (WorkflowDraftError, WorkflowError, KeyError) as exc:
            raise HTTPException(
                409, {"code": getattr(exc, "code", "workflow_draft_error"), "message": str(exc)}
            ) from exc

    @app.post("/api/authoring/workflows/compose", status_code=202)
    async def compose_workflow_draft(payload: WorkflowCompositionCreate) -> dict[str, Any]:
        try:
            return workflow_drafts.start_composition(
                payload.requirement, payload.locale
            ).model_dump(mode="json")
        except (WorkflowDraftError, WorkflowError, PluginError) as exc:
            raise HTTPException(
                409,
                {
                    "code": getattr(exc, "code", "workflow_composition_failed"),
                    "message": str(exc),
                    "detail": getattr(exc, "detail", None),
                },
            ) from exc

    @app.get("/api/authoring/workflows/{draft_id}")
    def get_workflow_draft(draft_id: str, publicationRequestId: str | None = None) -> dict[str, Any]:
        try:
            result = workflow_drafts.get(draft_id).model_dump(mode="json")
            if publicationRequestId and workflow_drafts.settings.publication_root is not None:
                from .workflow_publication import status
                result["publicationOperation"] = status(workflow_drafts, draft_id, publicationRequestId)
            return result
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc

    @app.put("/api/authoring/workflows/{draft_id}")
    def update_workflow_draft(
        draft_id: str, payload: WorkflowDraftUpdate
    ) -> dict[str, Any]:
        try:
            return workflow_drafts.update(
                draft_id, payload.expected_revision, payload.workflow
            ).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc
        except (WorkflowDraftError, WorkflowError) as exc:
            raise HTTPException(
                409,
                {
                    "code": getattr(exc, "code", "workflow_draft_error"),
                    "message": str(exc),
                    "detail": getattr(exc, "detail", None),
                },
            ) from exc

    @app.get("/api/authoring/workflows/{draft_id}/revisions")
    def workflow_draft_revisions(draft_id: str) -> dict[str, Any]:
        try:
            return {"items": workflow_drafts.revisions(draft_id)}
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc

    @app.get("/api/authoring/workflows/{draft_id}/conversation")
    def workflow_conversation(draft_id: str) -> dict[str, Any]:
        try:
            return workflow_drafts.conversation(draft_id)
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc

    @app.post("/api/authoring/workflows/{draft_id}/feedback", status_code=202)
    async def workflow_feedback(
        draft_id: str, payload: WorkflowFeedbackRequest
    ) -> dict[str, Any]:
        try:
            if payload.intent:
                return workflow_drafts.assistant.submit(draft_id, payload.model_dump(mode="json", by_alias=True)).model_dump(mode="json")
            return workflow_drafts.submit_feedback(
                draft_id,
                base_turn=payload.base_turn,
                base_revision=payload.base_revision,
                feedback=payload.feedback,
                feedback_type_hint=payload.feedback_type_hint,
                locale=payload.locale,
                validation_run_id=payload.validation_run_id,
            ).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc
        except (WorkflowDraftError, PluginError) as exc:
            raise HTTPException(
                409,
                {"code": getattr(exc, "code", "workflow_feedback_failed"), "message": str(exc), "detail": getattr(exc, "detail", None)},
            ) from exc

    @app.get("/api/authoring/workflows/{draft_id}/assistant")
    def workflow_assistant_snapshot(draft_id: str) -> dict[str, Any]:
        try:
            return workflow_drafts.assistant.snapshot(draft_id)
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc

    @app.post("/api/authoring/workflows/{draft_id}/assistant/{request_id}/cancel")
    async def cancel_workflow_assistant(draft_id: str, request_id: str) -> dict[str, Any]:
        try:
            return workflow_drafts.assistant.cancel(draft_id, request_id).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc
        except WorkflowDraftError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc)}) from exc

    @app.get("/api/authoring/workflows/{draft_id}/assistant/events")
    async def workflow_assistant_events(draft_id: str, request: Request, after: int = 0) -> StreamingResponse:
        try:
            workflow_drafts.get(draft_id)
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc
        try:
            cursor = max(0, after, int(request.headers.get("last-event-id") or 0))
        except ValueError as exc:
            raise HTTPException(400, "Invalid event cursor") from exc
        async def stream():
            nonlocal cursor
            while not await request.is_disconnected():
                snapshot = workflow_drafts.assistant.snapshot(draft_id)
                for item in snapshot["events"]:
                    if item["id"] > cursor:
                        cursor = item["id"]
                        yield f"id: {cursor}\nevent: workflow_assistant\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
                yield ": heartbeat\n\n"
                await asyncio.sleep(1)
        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    @app.post("/api/authoring/workflows/{draft_id}/feedback-input", status_code=202)
    async def workflow_feedback_input(
        draft_id: str, payload: WorkflowFeedbackInput
    ) -> dict[str, Any]:
        try:
            return workflow_drafts.provide_feedback_input(
                draft_id, base_turn=payload.base_turn, value=payload.input,
                **({"disposition": payload.clarificationDisposition, "expected_revision": payload.expectedRevision,
                    "expected_question": payload.expectedQuestion} if payload.clarificationDisposition else {})
            ).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc
        except WorkflowDraftError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc), "detail": exc.detail}) from exc

    @app.post("/api/authoring/workflows/{draft_id}/accept-design")
    def accept_workflow_design(
        draft_id: str, payload: WorkflowDesignAccept
    ) -> dict[str, Any]:
        try:
            return workflow_drafts.accept_design(
                draft_id,
                base_turn=payload.base_turn,
                revision=payload.revision,
                workflow_hash=payload.workflow_hash,
            ).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc
        except WorkflowDraftError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc), "detail": exc.detail}) from exc

    @app.post("/api/authoring/workflows/{draft_id}/accept-validation")
    def accept_workflow_validation(
        draft_id: str, payload: WorkflowValidationAccept
    ) -> dict[str, Any]:
        try:
            return workflow_drafts.accept_validation(
                draft_id,
                validation_run_id=payload.validation_run_id,
                validation_report_digest=payload.validation_report_digest,
                accepted_gap_codes=payload.accepted_gap_codes,
            ).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft or validation run not found") from exc
        except WorkflowDraftError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc), "detail": exc.detail}) from exc

    @app.post("/api/authoring/workflows/{draft_id}/undo")
    def undo_workflow_revision(
        draft_id: str, payload: WorkflowUndoRequest
    ) -> dict[str, Any]:
        try:
            return workflow_drafts.undo(
                draft_id,
                base_turn=payload.base_turn,
                base_revision=payload.base_revision,
                target_revision=payload.target_revision,
            ).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft or revision not found") from exc
        except (WorkflowDraftError, WorkflowError) as exc:
            raise HTTPException(409, {"code": getattr(exc, "code", "workflow_undo_failed"), "message": str(exc), "detail": getattr(exc, "detail", None)}) from exc

    @app.get("/api/authoring/workflows/{draft_id}/validation-attempts")
    def workflow_validation_attempts(draft_id: str) -> dict[str, Any]:
        try:
            return {"items": workflow_drafts.validation_attempts(draft_id)}
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc

    @app.get("/api/authoring/workflows/{draft_id}/validation-attempts/{run_id}/report")
    def workflow_validation_attempt_report(draft_id: str, run_id: str) -> dict[str, Any]:
        try:
            return workflow_drafts.validation_attempt_report(draft_id, run_id)
        except KeyError as exc:
            raise HTTPException(404, "Workflow validation report not found") from exc

    @app.post("/api/authoring/workflows/{draft_id}/composition-input", status_code=202)
    async def continue_workflow_composition(
        draft_id: str, payload: WorkflowCompositionInput
    ) -> dict[str, Any]:
        try:
            return workflow_drafts.provide_composition_input(
                draft_id, payload.input,
                **({"disposition": payload.clarificationDisposition, "expected_revision": payload.expectedRevision,
                    "expected_question": payload.expectedQuestion} if payload.clarificationDisposition else {})
            ).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc
        except WorkflowDraftError as exc:
            raise HTTPException(
                409, {"code": exc.code, "message": str(exc), "detail": exc.detail}
            ) from exc

    @app.post("/api/authoring/workflows/{draft_id}/reconcile", status_code=202)
    async def reconcile_workflow_draft(draft_id: str, confirmation: str | None = None) -> dict[str, Any]:
        try:
            return (await workflow_drafts.reconcile(draft_id, confirmation=confirmation)).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc
        except (WorkflowDraftError, PluginError) as exc:
            raise HTTPException(
                409,
                {
                    "code": getattr(exc, "code", "workflow_reconcile_failed"),
                    "message": str(exc),
                    "detail": getattr(exc, "detail", None),
                },
            ) from exc

    @app.get("/api/authoring/workflows/{draft_id}/gaps/{gap_id}")
    def get_workflow_gap(draft_id: str, gap_id: str, locale: str = "zh") -> dict[str, Any]:
        try:
            return workflow_drafts.gap(
                draft_id, gap_id, locale="en" if locale == "en" else "zh"
            )
        except KeyError as exc:
            raise HTTPException(404, "Workflow gap not found") from exc

    @app.post("/api/authoring/workflows/{draft_id}/validate", status_code=202)
    async def validate_workflow_draft(
        draft_id: str, payload: WorkflowValidationRequest
    ) -> dict[str, Any]:
        try:
            draft = await workflow_drafts.validate_live(
                draft_id, payload.input, ai_review=payload.ai_review,
                expected_revision=payload.expected_revision, request_id=payload.request_id,
                auto_discover=payload.auto_discover,
                expectations=[
                    item.model_dump(mode="json") for item in payload.expectations
                ],
            )
            return draft.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc
        except (WorkflowDraftError, WorkflowError, PluginError, SapReadError) as exc:
            raise HTTPException(
                409,
                {
                    "code": getattr(exc, "code", "workflow_validation_failed"),
                    "message": str(exc),
                    "detail": getattr(exc, "detail", None),
                },
            ) from exc

    @app.post("/api/authoring/workflows/{draft_id}/publish")
    def publish_workflow_draft(
        draft_id: str, payload: WorkflowPublishRequest
    ) -> dict[str, Any]:
        try:
            return workflow_drafts.publish(
                draft_id,
                confirm_mail_body=payload.confirm_mail_body,
                acknowledge_inconclusive=payload.acknowledge_inconclusive,
                validation_run_id=payload.validation_run_id,
                validation_report_digest=payload.validation_report_digest,
                accepted_gap_codes=payload.accepted_gap_codes,
                request_id=payload.request_id,
                expected_revision=payload.expected_revision,
            ).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft not found") from exc
        except (WorkflowDraftError, WorkflowError, subprocess.CalledProcessError) as exc:
            raise HTTPException(
                409,
                {
                    "code": getattr(exc, "code", "workflow_publish_failed"),
                    "message": str(exc),
                    "detail": getattr(exc, "detail", None),
                },
            ) from exc

    @app.get("/api/authoring/workflows/{draft_id}/validation-report")
    def workflow_validation_report(draft_id: str) -> dict[str, Any]:
        try:
            return workflow_drafts.validation_report(draft_id)
        except KeyError as exc:
            raise HTTPException(404, "Workflow draft or validation run not found") from exc
        except WorkflowDraftError as exc:
            raise HTTPException(
                409,
                {
                    "code": exc.code,
                    "message": str(exc),
                    "detail": exc.detail,
                },
            ) from exc

    @app.get("/api/authoring/workflows/{draft_id}/validation-artifacts/{name}")
    def workflow_validation_artifact(draft_id: str, name: str) -> FileResponse:
        try:
            path, media_type = workflow_drafts.validation_artifact(draft_id, name)
        except KeyError as exc:
            raise HTTPException(404, "Validation artifact not found") from exc
        except WorkflowDraftError as exc:
            raise HTTPException(
                409,
                {
                    "code": exc.code,
                    "message": str(exc),
                    "detail": exc.detail,
                },
            ) from exc
        return FileResponse(path, media_type=media_type, filename=name)

    @app.get("/api/config/status")
    def config_status() -> dict[str, Any]:
        runtime_items = sdk_registry.list()
        codex_runtime = next(
            (item for item in runtime_items if item.get("provider_id") == "codex"), {}
        )
        return {
            "sap_read_provider": selected_provider,
            "sap_base_url_configured": bool(settings.sap_base_url),
            "sap_credentials_configured": bool(settings.sap_username and settings.sap_password),
            "sap_client_configured": bool(settings.sap_client),
            "sap_verify_ssl": settings.sap_verify_ssl,
            "sap_env_file_configured": bool(settings.sap_env_file),
            "skillhub_root": str(settings.skillhub_root),
            "skillhub_available": settings.skillhub_root.is_dir(),
            "codex_sdk_installed": importlib.util.find_spec("openai_codex") is not None,
            "codex_model": codex_runtime.get("default_model_id"),
            "codex_model_source": codex_runtime.get("model_source"),
            "default_agent_runtime": getattr(sdk_registry, "default_provider_id", None),
            "data_root": str(settings.data_root),
        }

    @app.get("/api/system/sdk-runtimes")
    def list_sdk_runtimes(response: Response, view: str | None = None, provider_id: str | None = None) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        if provider_id is not None and provider_id not in provider_ids:
            raise HTTPException(404, {"code": "runtime_not_found"})
        selected_providers = provider_ids if provider_id is None else [provider_id]
        items=([(sdk_display.get_summary(selected) if view=='summary' else sdk_display.get(selected))
                for selected in selected_providers] if sdk_display else
               [item for item in sdk_registry.list() if provider_id is None or item['provider_id'] == provider_id])
        maintenance=getattr(sdk_registry,'maintenance_status',None)
        if callable(maintenance):
            # Live installer facts do not invalidate cached auth/model/evidence
            # projections on every downloaded chunk, nor authorize any action.
            items=[{**item,'update_status':maintenance(item['provider_id'])} for item in items]
        return {
            "default_provider_id": getattr(sdk_registry, "default_provider_id", None),
            "items":items,
        }

    def authentication_error(exc):
        return HTTPException(404 if exc.code in {"runtime_not_found", "runtime_authentication_operation_not_found"} else 409,
                             {"code": exc.code, "message": str(exc), "detail": exc.detail})

    def authentication_request(request: Request):
        origin = request.headers.get("origin")
        if (request.headers.get("x-sapba-action") != "runtime-authentication"
                or origin is not None and origin not in settings.local_ui_origins
                or request.headers.get("sec-fetch-site") == "cross-site"):
            raise HTTPException(403, {"code": "runtime_authentication_request_forbidden"})

    @app.get("/api/system/sdk-runtimes/{provider_id}/authentication")
    def get_authentication(provider_id: str, response: Response):
        response.headers["Cache-Control"] = "no-store"
        try:
            return {"authentication": authentication.view(provider_id)}
        except SDKManagerError as exc:
            raise authentication_error(exc) from None

    @app.put("/api/system/sdk-runtimes/workbuddy/service-site")
    def save_workbuddy_service_site(payload: WorkBuddyServiceSiteUpdate, request: Request, response: Response):
        authentication_request(request)
        response.headers["Cache-Control"] = "no-store"
        try:
            site = sdk_registry.save_workbuddy_site(payload.service_site, payload.expected_revision, payload.requestId)
            return {"service_site_configuration": site}
        except SDKManagerError as exc:
            raise authentication_error(exc) from None

    @app.post("/api/system/sdk-runtimes/{provider_id}/authentication/check")
    async def check_authentication(provider_id: str, request: Request, response: Response):
        authentication_request(request)
        response.headers["Cache-Control"] = "no-store"
        try:
            expected_site = request.headers.get("x-sapba-service-site-digest")
            if provider_id == "workbuddy" and expected_site is not None and authentication._context(provider_id).get("service_site_digest") != expected_site:
                raise SDKManagerError("Service site changed.", code="workbuddy_service_site_changed")
            return {"authentication": await authentication.check(provider_id)}
        except SDKManagerError as exc:
            raise authentication_error(exc) from None

    @app.post("/api/system/sdk-runtimes/{provider_id}/authentication/operations", status_code=202)
    async def start_authentication(provider_id: str, payload: RuntimeAuthenticationOperation, request: Request):
        authentication_request(request)
        if payload.confirm_provider_id is not None and payload.confirm_provider_id != provider_id:
            raise HTTPException(403, {"code": "runtime_authentication_confirmation_mismatch"})
        if payload.action in {"logout", "switch_account"} and payload.confirm_provider_id != provider_id:
            raise HTTPException(403, {"code": "runtime_authentication_confirmation_mismatch"})
        try:
            operation = await authentication.start(provider_id, payload.action, payload.requestId,
                                                  confirmed=payload.confirm_provider_id == provider_id,
                                                  service_site_digest=payload.service_site_digest)
            return JSONResponse(status_code=202, headers={"Cache-Control": "no-store"},
                                content={"operation_id": operation["operation_id"], "operation": operation})
        except SDKManagerError as exc:
            raise authentication_error(exc) from None

    @app.get("/api/system/sdk-runtimes/{provider_id}/authentication/operations/{operation_id}")
    def get_authentication_operation(provider_id: str, operation_id: str, response: Response):
        response.headers["Cache-Control"] = "no-store"
        try:
            return {"operation": authentication.operation(provider_id, operation_id)}
        except SDKManagerError as exc:
            raise authentication_error(exc) from None

    @app.post("/api/system/sdk-runtimes/{provider_id}/authentication/operations/{operation_id}/cancel")
    async def cancel_authentication(provider_id: str, operation_id: str, request: Request, response: Response):
        authentication_request(request)
        response.headers["Cache-Control"] = "no-store"
        try:
            return {"operation": await authentication.cancel(provider_id, operation_id)}
        except SDKManagerError as exc:
            raise authentication_error(exc) from None

    @app.post("/api/system/sdk-runtimes/check")
    async def check_all_sdk_runtimes() -> dict[str, Any]:
        return {
            "default_provider_id": getattr(sdk_registry, "default_provider_id", None),
            "items": await sdk_registry.check_all(),
        }

    @app.post("/api/system/sdk-runtimes/{provider_id}/check")
    async def check_sdk_runtime(provider_id: str) -> dict[str, Any]:
        try:
            check_provider = getattr(sdk_registry, "check_provider", None)
            if not callable(check_provider):
                raise SDKManagerError(
                    "Runtime checks are unavailable.",
                    code="runtime_check_unavailable",
                )
            return {"item": await check_provider(provider_id)}
        except SDKManagerError as exc:
            status_code = 404 if exc.code == "runtime_not_found" else 409
            raise HTTPException(
                status_code,
                {"code": exc.code, "message": str(exc), "detail": exc.detail},
            ) from exc

    @app.put("/api/system/sdk-runtimes/default")
    def set_default_sdk_runtime(payload: RuntimeDefaultUpdate) -> dict[str, Any]:
        try:
            set_default = getattr(sdk_registry, "set_default", None)
            if not callable(set_default):
                raise SDKManagerError(
                    "Runtime selection is unavailable.",
                    code="runtime_selection_unavailable",
                )
            item = set_default(payload.provider_id)
            return {
                "default_provider_id": payload.provider_id,
                "item": item,
                "message": "The default Agent Runtime was updated for new tasks.",
            }
        except SDKManagerError as exc:
            status_code = 404 if exc.code == "runtime_not_found" else 409
            raise HTTPException(
                status_code,
                {"code": exc.code, "message": str(exc), "detail": exc.detail},
            ) from exc

    @app.post("/api/system/sdk-runtimes/{provider_id}/enable")
    def enable_sdk_runtime(provider_id: str, request: Request) -> dict[str, Any]:
        try:
            set_enabled = getattr(sdk_registry, "set_enabled", None)
            if not callable(set_enabled):
                raise SDKManagerError(
                    "Runtime enablement is unavailable.",
                    code="runtime_enablement_unavailable",
                )
            item = set_enabled(provider_id, True)
            request.state.sdk_control_result = (provider_id, item)
            return {"item": item}
        except SDKManagerError as exc:
            status_code = 404 if exc.code == "runtime_not_found" else 409
            raise HTTPException(
                status_code,
                {"code": exc.code, "message": str(exc), "detail": exc.detail},
            ) from exc

    @app.post("/api/system/sdk-runtimes/{provider_id}/disable")
    def disable_sdk_runtime(
        provider_id: str,
        payload: RuntimeDisableUpdate,
        request: Request,
        x_sapba_action: str | None = Header(default=None),
    ) -> dict[str, Any]:
        if x_sapba_action != "runtime-disable":
            raise HTTPException(
                403,
                {
                    "code": "runtime_disable_confirmation_required",
                    "message": "Runtime disable confirmation header is required.",
                },
            )
        if payload.confirm_provider_id != provider_id:
            raise HTTPException(
                403,
                {
                    "code": "runtime_disable_confirmation_mismatch",
                    "message": "The Runtime confirmation does not match the target provider.",
                },
            )
        try:
            set_enabled = getattr(sdk_registry, "set_enabled", None)
            if not callable(set_enabled):
                raise SDKManagerError(
                    "Runtime enablement is unavailable.",
                    code="runtime_enablement_unavailable",
                )
            item = set_enabled(provider_id, False)
            request.state.sdk_control_result = (provider_id, item)
            return {"item": item}
        except SDKManagerError as exc:
            status_code = 404 if exc.code == "runtime_not_found" else 409
            raise HTTPException(
                status_code,
                {"code": exc.code, "message": str(exc), "detail": exc.detail},
            ) from exc

    @app.get("/api/system/sdk-runtimes/{provider_id}/models")
    def list_runtime_models(provider_id: str, view: str | None = None) -> dict[str, Any]:
        try:
            if view == 'summary' and provider_id == 'workbuddy' and sdk_display:
                return sdk_display.models_summary()
            method = getattr(sdk_registry, "models", None)
            if not callable(method):
                raise SDKManagerError(
                    "Runtime model discovery is unavailable.",
                    code="model_catalog_unavailable",
                )
            return method(provider_id)
        except SDKManagerError as exc:
            status_code = 404 if exc.code == "runtime_not_found" else 409
            raise HTTPException(
                status_code,
                {"code": exc.code, "message": str(exc), "detail": exc.detail},
            ) from exc

    @app.post("/api/system/sdk-runtimes/{provider_id}/models/refresh")
    async def refresh_runtime_models(provider_id: str) -> dict[str, Any]:
        try:
            method = getattr(sdk_registry, "refresh_models", None)
            if not callable(method):
                raise SDKManagerError(
                    "Runtime model discovery is unavailable.",
                    code="model_catalog_unavailable",
                )
            return await method(provider_id)
        except SDKManagerError as exc:
            status_code = 404 if exc.code == "runtime_not_found" else 409
            raise HTTPException(
                status_code,
                {"code": exc.code, "message": str(exc), "detail": exc.detail},
            ) from exc

    @app.post("/api/system/sdk-runtimes/{provider_id}/models/check")
    async def check_runtime_model(
        provider_id: str, payload: RuntimeModelCheck
    ) -> dict[str, Any]:
        try:
            method = getattr(sdk_registry, "check_model", None)
            if not callable(method):
                raise SDKManagerError(
                    "Runtime model checks are unavailable.",
                    code="runtime_model_check_unavailable",
                )
            if provider_id == "workbuddy" and payload.request_id is not None:
                return await method(provider_id, payload.model_id, reasoning_effort=payload.reasoning_effort, request_id=payload.request_id)
            if payload.reasoning_effort is not None:
                return await method(provider_id, payload.model_id, reasoning_effort=payload.reasoning_effort)
            return await method(provider_id, payload.model_id)
        except SDKManagerError as exc:
            status_code = 404 if exc.code == "runtime_not_found" else 409
            raise HTTPException(
                status_code,
                {"code": exc.code, "message": str(exc), "detail": exc.detail},
            ) from exc

    @app.put("/api/system/sdk-runtimes/{provider_id}/models/{model_id}/reasoning-effort")
    async def set_runtime_reasoning_effort(provider_id: str, model_id: str, payload: RuntimeReasoningUpdate) -> dict[str, Any]:
        try:
            return {"item": await sdk_registry.set_reasoning_effort(provider_id, model_id, payload.reasoning_effort)}
        except SDKManagerError as exc:
            raise HTTPException(404 if exc.code == "runtime_not_found" else 409,
                                {"code": exc.code, "message": str(exc), "detail": exc.detail}) from exc

    @app.put("/api/system/sdk-runtimes/{provider_id}/default-model")
    async def set_runtime_default_model(
        provider_id: str, payload: RuntimeModelUpdate
    ) -> dict[str, Any]:
        try:
            method = getattr(sdk_registry, "set_default_model", None)
            if not callable(method):
                raise SDKManagerError(
                    "Runtime model selection is unavailable.",
                    code="runtime_model_selection_unavailable",
                )
            item = await method(provider_id, payload.model_id)
            return {
                "item": item,
                "message": "The default model was updated for new Runtime tasks.",
            }
        except SDKManagerError as exc:
            status_code = 404 if exc.code == "runtime_not_found" else 409
            raise HTTPException(
                status_code,
                {"code": exc.code, "message": str(exc), "detail": exc.detail},
            ) from exc

    @app.get("/api/system/sdks")
    def list_sdks() -> dict[str, Any]:
        return {"items": sdk_registry.list()}

    @app.post("/api/system/sdks/check")
    async def check_all_sdks() -> dict[str, Any]:
        return {"items": await sdk_registry.check_all()}

    @app.post("/api/system/sdks/{sdk_id}/check")
    async def check_sdk(sdk_id: str, scope: Literal["full", "versions"] = "full") -> dict[str, Any]:
        try:
            return {"item": await (sdk_registry.check_versions(sdk_id) if scope == "versions" else sdk_registry.check(sdk_id))}
        except SDKManagerError as exc:
            status_code = 404 if exc.code == "sdk_not_found" else 409
            raise HTTPException(status_code, {"code": exc.code, "message": str(exc), "detail": exc.detail}) from exc

    @app.post("/api/system/sdks/{sdk_id}/update-operations/{operation_id}/recover")
    async def recover_sdk_update(
        sdk_id: str, operation_id: str, response: Response,
        x_sapba_action: str | None = Header(default=None),
        retry_of: str | None = Query(default=None, alias='retryOf', max_length=64),
        expected_target_version: str | None = Query(default=None, alias='expectedTargetVersion', max_length=64),
        action: Literal['continue','verify_once','keep_current'] = 'continue',
        request_id: str | None = Query(default=None, alias='requestId', max_length=128),
    ) -> dict[str, Any]:
        if x_sapba_action != "sdk-update":
            raise HTTPException(403, "SDK recovery confirmation header is required")
        try:
            item = await sdk_registry.recover_update(sdk_id, operation_id, expected_target_version=expected_target_version,
                **({'action':action,'request_id':request_id} if action!='continue' or request_id is not None else {}),
                **({'retry_of':retry_of} if retry_of is not None else {}))
        except SDKManagerError as exc:
            raise HTTPException(404 if exc.code == 'sdk_not_found' else 409,
                {"code":exc.code,"message":str(exc),"detail":exc.detail}) from exc
        response.status_code = 202
        return {"item":item,"operation_id":item["operation_id"],"message":"SDK recovery accepted.","restart_required":False}

    @app.post("/api/system/sdks/{sdk_id}/update")
    async def update_sdk(
        sdk_id: str,
        response: Response,
        x_sapba_action: str | None = Header(default=None),
        expected_target_version: str | None = Query(default=None, alias='expectedTargetVersion', max_length=64),
        request_id: str | None = Query(default=None, alias='requestId', max_length=128),
    ) -> dict[str, Any]:
        if x_sapba_action != "sdk-update":
            raise HTTPException(403, "SDK update confirmation header is required")
        try:
            item = (await sdk_registry.update(sdk_id,expected_target_version=expected_target_version,request_id=request_id)
                    if request_id is not None else await sdk_registry.update(sdk_id,expected_target_version=expected_target_version)
                    if expected_target_version is not None
                    else await sdk_registry.update(sdk_id))
        except SDKManagerError as exc:
            status_code = 404 if exc.code == "sdk_not_found" else 409
            raise HTTPException(status_code, {"code": exc.code, "message": str(exc), "detail": exc.detail}) from exc
        if item.get("maintenance_kind") == "online_upgrade":
            response.status_code = 202
            return {"item": item, "operation_id": item["operation_id"], "message": "SDK update accepted.", "restart_required": False}
        return {
            "item": item,
            "message": ("Upgrade candidate prepared; active environment unchanged. Target evidence review required."
                        if item.get('maintenance_kind')=='upgrade_candidate' else
                        "Environment repair completed." if item.get("maintenance_kind") == "environment_repair" else "Target SDK version installed."),
            "restart_required": bool(item.get("restart_required")),
        }

    @app.put("/api/config/{target}")
    def update_local_config(target: str, payload: LocalConfigUpdate) -> dict[str, Any]:
        if target != "sap":
            raise HTTPException(404, "Unknown local configuration target")
        env_path = settings.repository_root / ".env"
        allowed = {
            "SAP_BASE_URL",
            "SAP_ODATA_BASE_URL",
            "SAP_USERNAME",
            "SAP_PASSWORD",
            "SAP_CLIENT",
            "SAP_VERIFY_SSL",
            "SAP_AUTH_TYPE",
            "SAP_ODATA_TIMEOUT_MS",
        }
        unknown = sorted(set(payload.values).difference(allowed))
        if unknown:
            raise HTTPException(400, "Unsupported configuration keys: " + ", ".join(unknown))
        _merge_env(env_path, payload.values)
        return {
            "ok": True,
            "target": target,
            "configured_keys": sorted(payload.values),
            "restart_required": True,
        }

    return app


def _integration_http_error(exc: IntegrationError) -> HTTPException:
    status = 409
    if exc.code in {
        "plugin_catalog_item_not_found",
        "integration_connection_not_found",
        "integration_binding_not_found",
        "integration_action_not_found",
        "integration_setup_draft_not_found",
    }:
        status = 404
    elif exc.code in {
        "integration_setup_invalid",
        "integration_setup_forbidden_field",
        "integration_setup_url_credentials_forbidden",
        "integration_setup_url_secret_forbidden",
    }:
        status = 422
    elif exc.code in {
        "integration_approval_required",
        "permission_required",
        "integration_draft_tampered",
        "integration_action_run_mismatch",
    }:
        status = 403
    return HTTPException(
        status,
        {"code": exc.code, "message": str(exc), "detail": exc.detail},
    )


def _month_end_profile_http_error(exc: MonthEndProfileError) -> HTTPException:
    status = 409
    if exc.code == "month_end_profile_not_found":
        status = 404
    elif exc.code in {
        "month_end_profile_invalid",
        "month_end_profile_registry_invalid",
    }:
        status = 422
    elif exc.code in {
        "month_end_profile_registry_external_read_only",
        "month_end_profile_confirmation_required",
    }:
        status = 403
    return HTTPException(
        status,
        {"code": exc.code, "message": str(exc), "detail": exc.detail},
    )


def _integration_workflow_reference_counts(
    workflow_items: list[dict[str, Any]],
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for workflow in workflow_items:
        if not isinstance(workflow, dict):
            continue
        definition = workflow.get("workflow")
        if not isinstance(definition, dict):
            definition = workflow
        seen: set[str] = set()
        for item in [
            *(definition.get("integrationInputs") or []),
            *(definition.get("outputActions") or []),
        ]:
            if not isinstance(item, dict):
                continue
            connection_id = str(item.get("connectionId") or "")
            if connection_id:
                seen.add(connection_id)
        for connection_id in seen:
            counts[connection_id] = counts.get(connection_id, 0) + 1
    return counts


def _agent_lifecycle_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(404, "Agent or Agent draft not found")
    code = str(getattr(exc, "code", "agent_management_failed"))
    status = 404 if code in {"agent_not_found", "agent_version_not_found"} else 409
    return HTTPException(
        status,
        {
            "code": code,
            "message": str(exc),
            "detail": getattr(exc, "detail", None),
        },
    )


def _agent_draft_origin(workflow_drafts: WorkflowDraftService, payload: Any) -> dict[str, Any]:
    workflow_draft_id = getattr(payload, "workflow_draft_id", None)
    gap_id = getattr(payload, "gap_id", None)
    if bool(workflow_draft_id) != bool(gap_id):
        raise WorkflowDraftError(
            "workflowDraftId and gapId must be provided together.",
            code="workflow_gap_origin_invalid",
        )
    if not workflow_draft_id or not gap_id:
        return {}
    gap = workflow_drafts.gap(str(workflow_draft_id), str(gap_id), locale="zh")["gap"]
    if str(gap.get("gap_type") or "agent_missing") != "agent_missing":
        raise WorkflowDraftError(
            "Only Agent gaps can create an Agent draft through free query.",
            code="workflow_gap_resolution_invalid",
        )
    return {
        "workflow_draft_id": str(workflow_draft_id),
        "gap_id": str(gap_id),
        "gap_contract": gap,
    }


def _merge_env(path: Path, updates: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    current: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line and not line.lstrip().startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                current[key.strip()] = value
    current.update({key: value.replace("\r", "").replace("\n", "") for key, value in updates.items()})
    path.write_text("".join(f"{key}={value}\n" for key, value in sorted(current.items())), encoding="utf-8")
