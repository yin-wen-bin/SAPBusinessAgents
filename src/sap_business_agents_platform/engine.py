from __future__ import annotations

import asyncio
import copy
import csv
import hashlib
import json
import re
import time
import uuid
from contextlib import nullcontext
from datetime import date
from io import StringIO
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from jsonschema import Draft202012Validator, FormatChecker

from . import rules
from .codex_planner import Planner
from .config import Settings
from .database import RunStore
from .harness import CodexHarnessController, classify_required_assessments
from .runtime_harness_result import outcome_errors
from .integrations import IntegrationError
from .manifests import AgentRepository, ManifestError, is_agent_executable, validate_execution
from .managed_rules import ManagedRuleError, execute_managed_rule
from .models import (
    Completeness,
    FreeQueryFeedback,
    HarnessLimits,
    HarnessLimitUsage,
    HarnessResult,
    LocalizedText,
    PresentationBlock,
    PresentationColumn,
    PresentationEntry,
    PresentationMetric,
    PresentationRow,
    RunCreate,
    RunMode,
    RunPresentation,
    RunResult,
    RunStatus,
    RuntimeSnapshot,
    TERMINAL_STATUSES,
    utc_now,
)
from .normalization import (
    SapInputNormalizationError,
    SapValueNormalizer,
    discover_agent_input_references,
)
from .plugins import PluginError, SapReadCapability
from .relationships import (
    ADVISORY_RELATIONSHIP_POLICY,
    LEGACY_RELATIONSHIP_POLICY,
    RelationshipCatalog,
    relationship_policy,
)
from .scheduler import LocalRunScheduler, WorkloadClass
from .harness_diagnostics import run_diagnostics
from .sap_read import SapReadError
from .skills import SkillError, SkillRegistry
from .security import LocalSecretProtector, SensitiveDataError, secret_domain, sensitive_input_properties
from .restricted_artifacts import RestrictedArtifactStore
from .workflows import (
    WorkflowError,
    WorkflowRepository,
    apply_transform,
    iter_node_connections,
    topological_order,
    validate_value,
    validate_workflow,
    workflow_digest,
)
from .workflow_integration_capabilities import (
    WorkflowIntegrationCapability,
    WorkflowIntegrationHandler,
    workflow_integration_capability,
)
from .workflow_presentation import (
    compose_workflow_presentation,
    workflow_ap_scopes_csv,
    workflow_markdown_report,
    workflow_orders_csv,
    workflow_stages_csv,
)


class RunExecutionError(RuntimeError):
    def __init__(self, message: str, *, code: str = "run_failed", detail: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


class InputValidationError(ValueError):
    """A safe, structured input error that never echoes the submitted value."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "agent_input_invalid",
        field: str | None = None,
        fields: list[str] | None = None,
        constraint: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        payload: dict[str, Any] = {"constraint": constraint}
        if field:
            payload["field"] = field
        if fields:
            payload["fields"] = fields
        if detail:
            payload.update(detail)
        self.code = code
        self.detail = payload


class _MailWorkflowIntegrationHandler:
    def normalize_input(self, operation: str, result: Any) -> Any:
        return _normalize_mail_integration_result(operation, result)

    def create_output_action(
        self,
        run_id: str,
        item: dict[str, Any],
        draft: dict[str, Any],
        integrations: Any,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return integrations.create_mail_draft(
            run_id,
            draft,
            connection_id=item.get("connectionId"),
            binding_id=(item.get("bindingId") if item.get("operation") == "send" else None),
            idempotency_key=idempotency_key,
        )


class RunCoordinator:
    def __init__(
        self,
        settings: Settings,
        store: RunStore,
        agents: AgentRepository,
        sap_read: SapReadCapability,
        skills: SkillRegistry,
        planner: Planner,
        workflows: WorkflowRepository | None = None,
        harness: CodexHarnessController | None = None,
        integrations: Any = None,
        workflow_integration_handlers: dict[str, WorkflowIntegrationHandler] | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.agents = agents
        self.sap_read = sap_read
        self.skills = skills
        self.planner = planner
        self.workflows = workflows
        self.harness = harness
        self.integrations = integrations
        self._workflow_integration_handlers: dict[str, WorkflowIntegrationHandler] = {
            "mail.v1": _MailWorkflowIntegrationHandler(),
            **(workflow_integration_handlers or {}),
        }
        self.relationships = RelationshipCatalog.load(
            settings.repository_root / "config" / "business-relationships.json"
        )
        self.normalizer = SapValueNormalizer(
            settings.repository_root / "config" / "sap-value-normalization.json"
        )
        self.secret_protector = LocalSecretProtector(settings.data_root)
        self.restricted_artifacts = RestrictedArtifactStore(
            settings.data_root,
            store,
            retention_days=settings.restricted_artifact_retention_days,
        )
        self._acceptance_runs: set[str] = set()
        self._active_execution_tasks: dict[str, asyncio.Task[Any]] = {}
        self._cancellation_tasks: dict[str, asyncio.Task[Any]] = {}
        self._active_feedback_tasks: dict[str, asyncio.Task[Any]] = {}
        self._feedback_cancel_tasks: dict[str, asyncio.Task[Any]] = {}
        self._free_query_session_locks: dict[str, asyncio.Lock] = {}
        self.scheduler = LocalRunScheduler(
            store,
            {
                WorkloadClass.deterministic: self._execute_scheduled_run,
                WorkloadClass.free_query: self._execute_scheduled_run,
                WorkloadClass.feedback_review: self._execute_feedback_request,
            },
            worker_counts={
                WorkloadClass.deterministic: settings.local_deterministic_workers,
                WorkloadClass.free_query: settings.local_free_query_workers,
                WorkloadClass.feedback_review: settings.local_feedback_workers,
            },
            lease_seconds=settings.scheduler_lease_seconds,
        )

    def _future_session_binding(self, session: dict[str, Any]) -> dict[str, Any]:
        snapshot = session.get("runtime") or {}
        auth = getattr(getattr(self.planner, "manager", None), "authentication_service", None)
        if auth:
            auth.assert_binding(str(snapshot.get("provider_id") or "codex"), snapshot)
        if snapshot.get("provider_id") == "workbuddy":
            return self.planner.snapshot_for_binding(snapshot)
        resolve = getattr(self.planner, "resolve_legacy_snapshot", None)
        if snapshot.get("reasoning_effort") is None and callable(resolve):
            snapshot = resolve(snapshot)
            self.store.update_free_query_session(str(session["session_id"]), runtime=snapshot)
            session["runtime"] = snapshot
        return snapshot

    def _future_runtime_binding(self, record: Any) -> dict[str, Any]:
        original = record.runtime.model_dump(mode="json") if record.runtime else {}
        auth = getattr(getattr(self.planner, "manager", None), "authentication_service", None)
        if auth:
            auth.assert_binding(str(original.get("provider_id") or "codex"), original)
        if original.get("provider_id") == "workbuddy":
            return self.planner.snapshot_for_binding(original)
        if original.get("reasoning_effort") is not None:
            return original
        state = self.store.get_harness_state(record.run_id)
        if state.get("future_runtime_binding"):
            return state["future_runtime_binding"]
        resolve = getattr(self.planner, "resolve_legacy_snapshot", None)
        if not callable(resolve):
            return original
        session = self.store.get_free_query_session_by_run(record.run_id)
        binding = self._future_session_binding(session) if session else resolve(original)
        self.store.update_harness_state(record.run_id, {"future_runtime_binding": binding})
        self.store.append_event(record.run_id, "runtime_future_binding_created", {
            "provider_id": binding.get("provider_id"), "model": binding.get("model"),
            "reasoning_effort": binding.get("reasoning_effort"),
            "configuration_digest": binding.get("configuration_digest"),
        })
        return binding

    async def start(self) -> None:
        for record in self.store.list_recoverable_runs():
            from .runtime_input_control import pending as pending_input, recover as recover_input
            input_control = pending_input(self.store, record.run_id)
            if input_control:
                cleanup_complete = bool(input_control.get("cleanup_confirmed_at"))
                if record.runtime and record.runtime.provider_id == "workbuddy" and self.workbuddy_harness:
                    cleanup_complete = not self.workbuddy_harness.manager.supervisor.reconcile()
                recover_input(self.store, record.run_id, cleanup_complete=cleanup_complete)
                for job in self.store.list_execution_jobs(statuses=("queued", "running")):
                    if job["subject_id"] == record.run_id:
                        self.store.finish_execution_job(job["job_id"], status="completed")
                continue
        await self.scheduler.start()
        for record in self.store.list_recoverable_runs():
            active_job = self.store.latest_execution_job_for_subject(
                record.run_id, statuses=("queued", "running")
            )
            if active_job is not None:
                continue
            self.store.update_run(record.run_id, status=RunStatus.queued, error_json=None)
            self.store.append_event(
                record.run_id,
                "runtime_resumed",
                {
                    "thread_id": record.thread_id,
                    "runtime_provider_id": (
                        record.runtime.provider_id if record.runtime else None
                    ),
                    "reason": "runtime_restart",
                    "sap_queries_replayed": False,
                },
            )
            await self._schedule_run(record.run_id, record.mode)
        for request in self.store.list_recoverable_free_query_feedback_requests():
            active_job = self.store.latest_execution_job_for_subject(
                request["feedback_request_id"], statuses=("queued", "running")
            )
            if active_job is None:
                await self.scheduler.enqueue(
                    WorkloadClass.feedback_review,
                    request["feedback_request_id"],
                    priority=50,
                )

    async def stop(self) -> None:
        await self.scheduler.stop()

    async def _schedule_run(self, run_id: str, mode: RunMode) -> dict[str, Any]:
        workload = (
            WorkloadClass.free_query
            if mode == RunMode.free_query
            else WorkloadClass.deterministic
        )
        job = await self.scheduler.enqueue(workload, run_id)
        self.store.append_event(
            run_id,
            "scheduler_job_created",
            {
                "job_id": job["job_id"],
                "workload_class": workload.value,
                "queue_position": self.scheduler.queue_position(job["job_id"]),
            },
        )
        return job

    async def submit(
        self, request: RunCreate, *, query_origin: Literal["user", "system"] = "system"
    ) -> str:
        defaulted_fields: list[str] = []
        workflow: dict[str, Any] | None = None
        agent_package: dict[str, Any] | None = None
        pending_secrets: list[tuple[str, str, str]] = []
        if request.mode == RunMode.free_query and request.sensitive_inputs:
            unknown_sensitive = sorted(
                set(request.sensitive_inputs).difference({"receipt_reference"})
            )
            if unknown_sensitive:
                raise RunExecutionError(
                    "Unknown sensitive input fields: " + ", ".join(unknown_sensitive),
                    code="free_query_sensitive_input_invalid",
                )
            pending_secrets.append(
                (
                    "receipt_reference",
                    "bank-receipt-reference",
                    request.sensitive_inputs["receipt_reference"],
                )
            )
            request = request.model_copy(
                update={
                    "input": {
                        **request.input,
                        "receipt_reference": {"provided": True},
                    },
                    "sensitive_inputs": {},
                }
            )
        if request.mode == RunMode.agent:
            try:
                snapshot_loader = getattr(self.agents, "snapshot", None)
                agent_package = (
                    snapshot_loader(str(request.agent_id))
                    if callable(snapshot_loader)
                    else {
                        **self.agents.package(str(request.agent_id)),
                        "active": self.agents.is_active(str(request.agent_id)),
                    }
                )
                agent = agent_package["manifest"]
            except (KeyError, PluginError) as exc:
                raise RunExecutionError("Agent not found.", code="agent_not_found") from exc
            from .publication_evidence import runtime_eligible
            if "publication_evidence" in agent_package and not runtime_eligible(agent_package["publication_evidence"]):
                raise RunExecutionError("Publication evidence is not confirmed for this Agent version.",
                                        code="agent_publication_unverified")
            if agent_package.get("active") is False:
                raise RunExecutionError(
                    "The fixed Agent is inactive and cannot accept new runs.",
                    code="agent_inactive",
                    detail={"agent_id": request.agent_id},
                )
            if self.settings.enforce_agent_acceptance and not is_agent_executable(agent):
                raise RunExecutionError(
                    "The fixed Agent has not passed live three-stage acceptance.",
                    code="agent_live_validation_required",
                    detail={
                        "agent_id": request.agent_id,
                        "verdict": (agent.get("validation") or {}).get("verdict", "NOT_TESTED"),
                    },
                )
            try:
                sensitive = sensitive_input_properties(agent["execution"]["inputSchema"])
                misplaced = sorted(set(request.input).intersection(sensitive))
                unknown_sensitive = sorted(set(request.sensitive_inputs).difference(sensitive))
                if misplaced:
                    raise InputValidationError(
                        "Sensitive inputs must be supplied through sensitiveInputs.",
                        code="sensitive_input_channel_required",
                        fields=misplaced,
                        constraint="sensitive_channel",
                    )
                if unknown_sensitive:
                    raise InputValidationError(
                        "Unknown sensitive input fields: " + ", ".join(unknown_sensitive),
                        code="agent_input_invalid",
                        fields=unknown_sensitive,
                        constraint="additional_properties",
                    )
                combined_input = dict(request.input)
                combined_input.update(request.sensitive_inputs)
                effective_input, defaulted_fields = _resolve_server_defaults(
                    combined_input,
                    agent["execution"]["inputSchema"],
                )
                effective_input = self.normalizer.normalize_input(
                    effective_input,
                    agent["execution"]["inputSchema"],
                    field_references=discover_agent_input_references(agent),
                )
                _validate_input(effective_input, agent["execution"]["inputSchema"])
            except (KeyError, SapInputNormalizationError, ValueError) as exc:
                error_code = (
                    exc.code
                    if isinstance(exc, SapInputNormalizationError)
                    and exc.code == "sap_input_normalization_conflict"
                    else "agent_input_invalid"
                    if isinstance(exc, SapInputNormalizationError)
                    else str(getattr(exc, "code", "agent_input_invalid"))
                )
                raise RunExecutionError(
                    str(exc),
                    code=error_code,
                    detail=getattr(exc, "detail", None),
                ) from exc
            public_input = dict(effective_input)
            for field, definition in sensitive.items():
                if field not in effective_input:
                    continue
                value = str(effective_input[field])
                public_input[field] = {"provided": True}
                pending_secrets.append((field, secret_domain(definition, field), value))
            request = request.model_copy(
                update={"input": public_input, "sensitive_inputs": {}}
            )
        if request.mode == RunMode.workflow:
            if self.workflows is None:
                raise RunExecutionError("Workflow runtime is unavailable.", code="workflow_unavailable")
            workflow = self.workflows.get_runnable(str(request.workflow_id))
            active_check = getattr(self.agents, "is_active", None)
            if callable(active_check):
                inactive_agents = sorted(
                    {
                        str(node.get("agentId") or "")
                        for node in (workflow.get("nodes") or [])
                        if isinstance(node, dict)
                        and node.get("agentId")
                        and not active_check(str(node.get("agentId")))
                    }
                )
                if inactive_agents:
                    raise RunExecutionError(
                        "The workflow references an inactive fixed Agent.",
                        code="workflow_agent_inactive",
                        detail={"agent_ids": inactive_agents},
                    )
            try:
                submission_schema = _submission_schema(workflow, request.input)
                normalized_input = self.normalizer.normalize_input(
                    request.input, submission_schema
                )
                _validate_input(
                    normalized_input,
                    submission_schema,
                    error_code="workflow_input_invalid",
                )
            except (SapInputNormalizationError, ValueError) as exc:
                raise RunExecutionError(
                    str(exc),
                    code=str(getattr(exc, "code", "workflow_validation_failed")),
                    detail=getattr(exc, "detail", None),
                ) from exc
            request = request.model_copy(update={"input": normalized_input})
        run_id = f"run_{uuid.uuid4().hex[:16]}"
        protected_secrets: list[tuple[str, str, bytes, dict[str, str]]] = []
        for field, domain, value in pending_secrets:
            try:
                secret_ref, protected, descriptor = self.secret_protector.create_secret_ref(
                    run_id=run_id,
                    field=field,
                    value=value,
                    domain=domain,
                )
            except SensitiveDataError as exc:
                raise RunExecutionError(str(exc), code=exc.code) from exc
            request.input[field] = {
                "provided": True,
                "secret_ref": secret_ref,
                "hmac": descriptor,
            }
            protected_secrets.append((field, secret_ref, protected, descriptor))
        runtime_snapshot: dict[str, Any] | None = None
        if request.mode == RunMode.free_query:
            snapshot = getattr(self.planner, "snapshot", None)
            if callable(snapshot):
                try:
                    from .runtime_admission import prepare, snapshot as original_snapshot, RuntimeAdmissionRequest
                    runtime_snapshot = (await original_snapshot(snapshot) if request.acceptance_spec is not None
                        else await prepare(self.planner, RuntimeAdmissionRequest(operation='free_query')))
                except Exception as exc:
                    raise RunExecutionError(
                        str(exc),
                        code=str(getattr(exc, "code", "runtime_not_selectable")),
                    ) from exc
        if request.mode == RunMode.free_query:
            from .runtime_policy import ORCHESTRATION_VERSION
            runtime_snapshot = {**(runtime_snapshot or {"provider_id": "codex", "sdk_id": "codex-python-sdk",
                "configuration_digest": "injected", "capabilities": []}),
                "execution_flow": "harness", "orchestration_version": ORCHESTRATION_VERSION}
        self.store.create_run(run_id, request, runtime=runtime_snapshot, query_origin=query_origin)
        if request.mode == RunMode.free_query:
            if request.acceptance_spec is not None:
                self.store.update_harness_state(run_id, {
                    "acceptance_spec": request.acceptance_spec.model_dump(mode="json"),
                    "required_assessments": list(request.acceptance_spec.required_assessments or []),
                    "required_assessments_declared": request.acceptance_spec.required_assessments is not None,
                    "required_assessments_source": "acceptance_spec",
                })
            else:
                assessment_intent = classify_required_assessments(str(request.query or ""))
                self.store.update_harness_state(run_id, {
                    "assessment_intent": assessment_intent,
                    "required_assessments": assessment_intent["required_assessments"],
                    "required_assessments_declared": True,
                    "required_assessments_source": "user_query",
                })
        for field, secret_ref, protected, descriptor in protected_secrets:
            self.store.save_run_secret(
                secret_ref=secret_ref,
                run_id=run_id,
                field_name=field,
                protected_value=protected,
                hmac_descriptor=descriptor,
            )
        if request.mode == RunMode.agent:
            package = agent_package or {"manifest": agent, "rules_source": None}
            self.store.save_agent_run_snapshot(
                run_id,
                package["manifest"],
                rules_source=package.get("rules_source"),
            )
        if request.mode == RunMode.free_query:
            self.store.create_free_query_session(
                session_id=f"fq_{uuid.uuid4().hex[:16]}",
                run_id=run_id,
                original_query=str(request.query or ""),
                runtime=runtime_snapshot or {
                    "provider_id": "codex",
                    "sdk_id": "codex-python-sdk",
                    "version": None,
                    "configuration_digest": "legacy",
                    "capabilities": [],
                },
            )
        if defaulted_fields:
            self.store.append_event(
                run_id,
                "input_defaults_applied",
                {
                    "scope": "agent",
                    "agent_id": request.agent_id,
                    "fields": defaulted_fields,
                },
            )
        if workflow is not None:
            self.store.save_workflow_snapshot(run_id, workflow)
        queued_event: dict[str, Any] = {"mode": request.mode.value}
        if runtime_snapshot:
            queued_event["runtime_provider_id"] = runtime_snapshot["provider_id"]
            queued_event["runtime_sdk_id"] = runtime_snapshot["sdk_id"]
        self.store.append_event(run_id, "run_queued", queued_event)
        await self._schedule_run(run_id, request.mode)
        return run_id

    async def submit_acceptance(self, request: RunCreate) -> str:
        """Run an unaccepted fixed Agent only from an in-process validation campaign."""

        if request.mode != RunMode.agent:
            raise RunExecutionError(
                "Acceptance submission only supports fixed Agents.",
                code="acceptance_mode_invalid",
        )
        try:
            snapshot_loader = getattr(self.agents, "snapshot", None)
            package = (
                snapshot_loader(str(request.agent_id))
                if callable(snapshot_loader)
                else self.agents.package(str(request.agent_id))
            )
            agent = package["manifest"]
            effective_input, defaulted_fields = _resolve_server_defaults(
                request.input,
                agent["execution"]["inputSchema"],
            )
            effective_input = self.normalizer.normalize_input(
                effective_input,
                agent["execution"]["inputSchema"],
                field_references=discover_agent_input_references(agent),
            )
            _validate_input(effective_input, agent["execution"]["inputSchema"])
        except (KeyError, ManifestError, PluginError, SapInputNormalizationError, ValueError) as exc:
            error_code = (
                exc.code
                if isinstance(exc, SapInputNormalizationError)
                and exc.code == "sap_input_normalization_conflict"
                else "agent_input_invalid"
                if isinstance(exc, SapInputNormalizationError)
                else str(getattr(exc, "code", "agent_input_invalid"))
            )
            raise RunExecutionError(
                str(exc),
                code=error_code,
                detail=getattr(exc, "detail", None),
            ) from exc
        request = request.model_copy(update={"input": effective_input})
        run_id = f"acceptance_{uuid.uuid4().hex[:16]}"
        self._acceptance_runs.add(run_id)
        self.store.create_run(run_id, request)
        self.store.save_agent_run_snapshot(
            run_id,
            package["manifest"],
            rules_source=package.get("rules_source"),
        )
        if defaulted_fields:
            self.store.append_event(
                run_id,
                "input_defaults_applied",
                {
                    "scope": "acceptance_agent",
                    "agent_id": request.agent_id,
                    "fields": defaulted_fields,
                },
            )
        self.store.append_event(
            run_id,
            "run_queued",
            {"mode": request.mode.value, "acceptance_campaign": True},
        )
        await self._schedule_run(run_id, request.mode)
        return run_id

    async def submit_acceptance_query(
        self,
        request: RunCreate,
        *,
        runtime: dict[str, Any],
        direct_baseline: bool = False,
        hard_limit_seconds: int | None = None,
        acceptance_contract_digest: str | None = None,
        acceptance_revision: int | None = None,
    ) -> str:
        """Submit a Runtime-pinned acceptance query without exposing baseline facts.

        Direct baselines are marked before scheduler admission so the Harness
        starts in an empty read-only workspace with web and engineering tools
        disabled.  This avoids the race inherent in mutating run state after a
        normal public submission.
        """
        if request.mode != RunMode.free_query or request.acceptance_spec is None:
            raise RunExecutionError(
                "Acceptance queries require free-query mode and an acceptance projection.",
                code="acceptance_query_invalid",
            )
        unknown_sensitive = sorted(set(request.sensitive_inputs).difference({"receipt_reference"}))
        if unknown_sensitive:
            raise RunExecutionError(
                "This acceptance Runtime cannot expose the requested protected fields.",
                code="acceptance_sensitive_input_unsupported",
                detail={"fields": unknown_sensitive},
            )
        from .runtime_policy import ORCHESTRATION_VERSION
        runtime = {**runtime, "execution_flow": "harness", "orchestration_version": ORCHESTRATION_VERSION}
        RuntimeSnapshot.model_validate(runtime)
        run_id = f"acceptance_{uuid.uuid4().hex[:16]}"
        public_input = copy.deepcopy(request.input)
        protected_secrets: list[tuple[str, str, bytes, dict[str, str]]] = []
        if request.sensitive_inputs:
            value = request.sensitive_inputs["receipt_reference"]
            secret_ref, protected, descriptor = self.secret_protector.create_secret_ref(
                run_id=run_id, field="receipt_reference", value=value,
                domain="bank-receipt-reference",
            )
            public_input["receipt_reference"] = {
                "provided": True, "secret_ref": secret_ref, "hmac": descriptor,
            }
            protected_secrets.append(("receipt_reference", secret_ref, protected, descriptor))
        safe_request = request.model_copy(update={"input": public_input, "sensitive_inputs": {}})
        self.store.create_run(run_id, safe_request, runtime=runtime, query_origin="system")
        state: dict[str, Any] = {
            "acceptance_spec": request.acceptance_spec.model_dump(mode="json"),
            "acceptance_direct_baseline": direct_baseline,
            "required_assessments": list(request.acceptance_spec.required_assessments or []),
            "required_assessments_declared": request.acceptance_spec.required_assessments is not None,
            "required_assessments_source": "formal_acceptance_contract",
            "acceptance_contract_digest": acceptance_contract_digest,
            "acceptance_revision": acceptance_revision,
        }
        if hard_limit_seconds:
            reserved = min(60, max(1, hard_limit_seconds // 10))
            state["time_budget"] = {
                "hard_limit_seconds": hard_limit_seconds,
                "query_seconds_granted": max(1, hard_limit_seconds - reserved),
                "finalization_seconds_reserved": reserved,
                "extension_count": 0, "extension_reasons": [],
                "deadline_phase": "querying", "progress_marker": 0,
            }
        self.store.update_harness_state(run_id, state)
        for field, secret_ref, protected, descriptor in protected_secrets:
            self.store.save_run_secret(
                secret_ref=secret_ref, run_id=run_id, field_name=field,
                protected_value=protected, hmac_descriptor=descriptor,
            )
        self.store.create_free_query_session(
            session_id=f"fq_{uuid.uuid4().hex[:16]}", run_id=run_id,
            original_query=str(request.query or ""), runtime=runtime,
        )
        self.store.append_event(run_id, "run_queued", {
            "mode": "free_query", "acceptance_campaign": True,
            "direct_baseline": direct_baseline,
            "runtime_provider_id": runtime.get("provider_id"),
        })
        await self._schedule_run(run_id, RunMode.free_query)
        return run_id

    async def submit_agent_snapshot(
        self,
        agent: dict[str, Any],
        input_value: dict[str, Any],
        *,
        sensitive_inputs: dict[str, str] | None = None,
        rules_source: str | None = None,
        draft_id: str | None = None,
        revision: int | None = None,
    ) -> str:
        """Execute an immutable draft/version snapshot during an acceptance campaign."""

        validate_execution(agent, f"agent-snapshot:{agent.get('slug')}")
        sensitive_inputs = dict(sensitive_inputs or {})
        sensitive = sensitive_input_properties(agent["execution"]["inputSchema"])
        misplaced = sorted(set(input_value).intersection(sensitive))
        unknown_sensitive = sorted(set(sensitive_inputs).difference(sensitive))
        if misplaced:
            raise RunExecutionError(
                "Sensitive inputs must be supplied through the protected acceptance channel.",
                code="sensitive_input_channel_required",
                detail={"fields": misplaced},
            )
        if unknown_sensitive:
            raise RunExecutionError(
                "Unknown sensitive acceptance input fields: "
                + ", ".join(unknown_sensitive),
                code="agent_input_invalid",
                detail={"fields": unknown_sensitive},
            )
        try:
            combined_input = dict(input_value)
            combined_input.update(sensitive_inputs)
            effective_input, defaulted_fields = _resolve_server_defaults(
                combined_input,
                agent["execution"]["inputSchema"],
            )
            effective_input = self.normalizer.normalize_input(
                effective_input,
                agent["execution"]["inputSchema"],
                field_references=discover_agent_input_references(agent),
            )
            _validate_input(effective_input, agent["execution"]["inputSchema"])
        except (KeyError, ManifestError, SapInputNormalizationError, ValueError) as exc:
            raise RunExecutionError(
                str(exc),
                code=str(getattr(exc, "code", "agent_input_invalid")),
                detail=getattr(exc, "detail", None),
            ) from exc
        run_id = f"acceptance_{uuid.uuid4().hex[:16]}"
        public_input = dict(effective_input)
        protected_secrets: list[tuple[str, str, bytes, dict[str, str]]] = []
        for field, definition in sensitive.items():
            if field not in effective_input:
                continue
            try:
                secret_ref, protected, descriptor = self.secret_protector.create_secret_ref(
                    run_id=run_id,
                    field=field,
                    value=str(effective_input[field]),
                    domain=secret_domain(definition, field),
                )
            except SensitiveDataError as exc:
                raise RunExecutionError(str(exc), code=exc.code) from exc
            public_input[field] = {
                "provided": True,
                "secret_ref": secret_ref,
                "hmac": descriptor,
            }
            protected_secrets.append((field, secret_ref, protected, descriptor))
        request = RunCreate(
            mode=RunMode.agent,
            agentId=str(agent.get("slug") or ""),
            input=public_input,
        )
        self._acceptance_runs.add(run_id)
        self.store.create_run(run_id, request)
        for field, secret_ref, protected, descriptor in protected_secrets:
            self.store.save_run_secret(
                secret_ref=secret_ref,
                run_id=run_id,
                field_name=field,
                protected_value=protected,
                hmac_descriptor=descriptor,
            )
        self.store.save_agent_run_snapshot(
            run_id,
            agent,
            rules_source=rules_source,
            draft_id=draft_id,
            revision=revision,
        )
        if defaulted_fields:
            self.store.append_event(
                run_id,
                "input_defaults_applied",
                {
                    "scope": "agent_snapshot",
                    "agent_id": request.agent_id,
                    "fields": defaulted_fields,
                },
            )
        self.store.append_event(
            run_id,
            "run_queued",
            {
                "mode": request.mode.value,
                "acceptance_campaign": True,
                "draft_id": draft_id,
                "revision": revision,
            },
        )
        await self._schedule_run(run_id, request.mode)
        return run_id

    async def submit_workflow_snapshot(
        self,
        workflow: dict[str, Any],
        input_value: dict[str, Any],
        *,
        draft_id: str | None = None,
        revision: int | None = None,
    ) -> str:
        if self.workflows is None:
            raise RunExecutionError("Workflow runtime is unavailable.", code="workflow_unavailable")
        validate_workflow(workflow, self.agents, source=f"workflow:{workflow.get('id')}")
        try:
            schema = _submission_schema(workflow, input_value)
            input_value = self.normalizer.normalize_input(input_value, schema)
            _validate_input(input_value, schema)
        except (SapInputNormalizationError, ValueError) as exc:
            raise RunExecutionError(
                str(exc),
                code=str(getattr(exc, "code", "workflow_validation_failed")),
                detail=getattr(exc, "detail", None),
            ) from exc
        request = RunCreate(
            mode=RunMode.workflow,
            workflowId=str(workflow.get("id")),
            input=input_value,
        )
        run_id = f"run_{uuid.uuid4().hex[:16]}"
        self.store.create_run(run_id, request)
        self.store.save_workflow_snapshot(
            run_id, workflow, draft_id=draft_id, revision=revision
        )
        self.store.append_event(
            run_id,
            "run_queued",
            {"mode": request.mode.value, "draft_id": draft_id, "revision": revision},
        )
        await self._schedule_run(run_id, request.mode)
        return run_id

    async def _verify_answer_binding(self, record):
        if not record.runtime or record.runtime.provider_id != 'workbuddy':
            return
        auth = getattr(getattr(self.planner, 'manager', None), 'authentication_service', None)
        if auth is None:
            return  # Injected offline planners have no authentication adapter.
        from .sdk_manager import SDKManagerError
        try:
            await auth.verify_input_resume(record.runtime.model_dump(mode='json'))
        except SDKManagerError as exc:
            raise RunExecutionError('Runtime verification required before continuing.',
                                    code=exc.code, detail=exc.detail) from exc

    async def review_saved_quantity(self, run_id, request_id, broker):
        """Recompute a saved aggregate, without restarting or changing a failed run."""
        from .numeric_aggregation import review_control, saved_quantity_review
        from .sdk_manager import SDKManagerError
        record = self.store.get_run(run_id)
        item = review_control(record, self.store.get_harness_state(run_id))
        if not item or item["id"] != request_id:
            raise RunExecutionError('No matching stored answer.', code='saved_review_unavailable')
        self._require_harness_history(record)
        def check_idle():
            current = self.store.get_run(run_id)
            task = self._active_execution_tasks.get(run_id)
            if (not review_control(current, self.store.get_harness_state(run_id))
                    or current.runtime != record.runtime or current.query != record.query
                    or self.store.latest_execution_job_for_subject(run_id, statuses=('queued', 'running'))
                    or (task is not None and not task.done())):
                raise RunExecutionError('Saved review is not available.', code='saved_review_unavailable')
        check_idle()
        await self._verify_answer_binding(record)
        try:
            manager = self.planner.manager
            snapshot = record.runtime.model_dump(mode='json')
            async with manager.authentication_service.use('workbuddy', snapshot):
                def checked():
                    from .workbuddy_inspection import inspect
                    environment = manager.workbuddy.environment
                    with inspect(environment):
                        manager.authentication_service.assert_binding("workbuddy", snapshot)
                        environment.assert_operation(snapshot, 'free_query')
                        return saved_quantity_review(broker, record, request_id)
                result = await asyncio.to_thread(checked)
                manager.authentication_service.assert_binding("workbuddy", snapshot)
                check_idle()
                return result
        except SDKManagerError as exc:
            raise RunExecutionError('Runtime verification required.', code=exc.code, detail=exc.detail) from exc
        except (ValueError, TypeError, KeyError, OSError, RuntimeError) as exc:
            raise RunExecutionError('Cannot verify this saved quantity.', code='saved_review_unavailable') from exc

    async def provide_input(
        self,
        run_id: str,
        value: str | None,
        sensitive_inputs: dict[str, str] | None = None,
        *, input_request_id: str | None = None, clarification_disposition: str | None = None,
    ) -> str:
        value = self.normalizer.strip_text(value or "")
        sensitive_inputs = dict(sensitive_inputs or {})
        if not value and not sensitive_inputs and clarification_disposition != "defer":
            raise RunExecutionError(
                "Supplemental input must not be blank.", code="input_blank"
            )
        record = self.store.get_run(run_id)
        if record.mode == RunMode.free_query:
            self._require_harness_history(record)
        from .runtime_input_control import pending, resume, InputControlError
        control = pending(self.store, run_id)
        if control or input_request_id is not None or self.store.get_harness_state(run_id).get("terminal_protocol") == 2 and self.store.get_harness_state(run_id).get("input_control"):
            from .runtime_clarification import explicitly_unknown
            if (control and control.get('status') == 'waiting' and record.status == RunStatus.waiting_input
                    and not record.cancel_requested and (input_request_id is None or input_request_id == control['id'])
                    and clarification_disposition != 'defer' and not (input_request_id and not sensitive_inputs and explicitly_unknown(value))
                    and record.mode == RunMode.free_query):
                if self.store.get_harness_state(run_id).get('cleanup_incomplete'):
                    raise RunExecutionError('Cleanup is pending.', code='runtime_cleanup_incomplete')
                await self._verify_answer_binding(record)
                input_request_id = control['id']  # Bind legacy callers too across the await.
            try:
                query = resume(self.store, run_id, request_id=input_request_id, value=value,
                               sensitive=sensitive_inputs, protector=self.secret_protector, disposition=clarification_disposition)
            except InputControlError as exc:
                raise RunExecutionError("The input request is invalid, expired or already consumed.", code=exc.code) from exc
            if query is None:
                self._sync_free_query_iteration(run_id, status=RunStatus.inconclusive)
                return "deferred"
            assessment_intent = classify_required_assessments(query)
            self.store.update_harness_state(run_id, {"assessment_intent": assessment_intent,
                "required_assessments": assessment_intent["required_assessments"], "required_assessments_declared": True,
                "required_assessments_source": "user_query_with_clarification"})
            session = self.store.get_free_query_session_by_run(run_id)
            if session is not None:
                self.store.update_free_query_session(session["session_id"], status="running")
            await self._schedule_run(run_id, record.mode)
            return "clarification"
        if clarification_disposition:
            raise RunExecutionError("A current bound question is required.", code="input_request_stale")
        if sensitive_inputs:
            if record.mode != RunMode.free_query or set(sensitive_inputs) != {
                "receipt_reference"
            }:
                raise RunExecutionError(
                    "Only receipt_reference is accepted as secure free-query input.",
                    code="free_query_sensitive_input_invalid",
                )
            if record.status != RunStatus.waiting_input:
                raise RunExecutionError(
                    "This run is not waiting for secure input.",
                    code="run_not_waiting_input",
                )
            field = "receipt_reference"
            raw_value = self.normalizer.strip_text(sensitive_inputs[field])
            secret_ref, protected, descriptor = self.secret_protector.create_secret_ref(
                run_id=run_id,
                field=field,
                value=raw_value,
                domain="bank-receipt-reference",
            )
            self.store.save_run_secret(
                secret_ref=secret_ref,
                run_id=run_id,
                field_name=field,
                protected_value=protected,
                hmac_descriptor=descriptor,
            )
            public_input = dict(record.input)
            public_input[field] = {
                "provided": True,
                "secret_ref": secret_ref,
                "hmac": descriptor,
            }
            self.store.update_run(run_id, input_json=public_input)
            self.store.append_event(
                run_id,
                "secure_input_received",
                {"field": field, "provided": True},
            )
            value = value or "A secure business reference was provided through the protected input channel."
        if (
            record.mode == RunMode.free_query
            and (record.runtime is None or record.runtime.provider_id == "codex")
            and self.harness is not None
            and record.status not in TERMINAL_STATUSES
            and await self.harness.steer(run_id, value)
        ):
            return "steer"
        if record.status != RunStatus.waiting_input:
            raise RunExecutionError("This run is not waiting for input.", code="run_not_waiting_input")
        query = f"{record.query or ''}\nAdditional user information / 用户补充：{value}".strip()
        if record.mode == RunMode.free_query:
            assessment_intent = classify_required_assessments(query)
            self.store.update_harness_state(run_id, {
                "assessment_intent": assessment_intent,
                "required_assessments": assessment_intent["required_assessments"],
                "required_assessments_declared": True,
                "required_assessments_source": "user_query_with_clarification",
            })
        from .runtime_query_clock import queue_legacy_input
        queue_legacy_input(self.store, run_id, query)
        event_payload = {"mode": "clarification"}
        if sensitive_inputs:
            event_payload["secure_fields"] = sorted(sensitive_inputs)
        else:
            event_payload["input"] = value
        self.store.append_event(run_id, "input_received", event_payload)
        session = self.store.get_free_query_session_by_run(run_id)
        if session is not None:
            self.store.update_free_query_session(session["session_id"], status="running")
        await self._schedule_run(run_id, record.mode)
        return "clarification"

    def free_query_session(self, session_id: str) -> dict[str, Any]:
        session = self.store.get_free_query_session(session_id)
        iterations: list[dict[str, Any]] = []
        for item in self.store.list_free_query_iterations(session_id):
            record = self.store.get_run(item["run_id"])
            result = record.result
            iterations.append(
                {
                    **item,
                    "status": record.status.value,
                    "query": record.query,
                    "thread_id": record.thread_id,
                    "runtime": record.runtime.model_dump(mode="json") if record.runtime else None,
                    "summary": result.summary if result else {},
                    "completeness": (
                        result.completeness.model_dump(mode="json") if result else None
                    ),
                    "presentation": (
                        result.presentation.model_dump(mode="json")
                        if result and result.presentation
                        else None
                    ),
                    "errors": result.errors if result else [],
                    "execution_facts": self._free_query_execution_facts(record, item),
                    "change_summary": _free_query_change_summary(
                        self.store,
                        session_id,
                        item["iteration"],
                    ),
                }
            )
        active_feedback = self.store.active_free_query_feedback_request(session_id)
        scheduler_status: str | None = None
        queue_position: int | None = None
        if active_feedback is not None:
            job = self.store.latest_execution_job_for_subject(
                active_feedback["feedback_request_id"],
                statuses=("queued", "running"),
            )
            if job is not None:
                scheduler_status = str(job["status"])
                queue_position = self.scheduler.queue_position(str(job["job_id"]))
        return {
            **session,
            **self._free_query_recovery_options(session),
            "execution_flow": self._query_flow(self.store.get_run(iterations[-1]["run_id"]), session.get("runtime")),
            "iterations": iterations,
            "active_feedback_request": active_feedback,
            "scheduler_status": scheduler_status,
            "queue_position": queue_position,
        }

    def _free_query_execution_facts(self, record, item):
        recovery = (item.get('decision') or {}).get('_recovery')
        anchor = recovery.get('cancelled_run_id') if isinstance(recovery,dict) else None
        historical = self.store.get_free_query_session_by_run(anchor) if anchor else None
        cancelled_iteration = next((i['iteration'] for i in self.store.list_free_query_iterations(item['session_id'])
                                    if i['run_id'] == anchor),None) if historical and historical['session_id']==item['session_id'] else None
        return {'run_id':record.run_id,'status':record.status.value,'cancel_requested':record.cancel_requested,
            'evidence_reused':item.get('execution_action')=='reinterpret',
            'historical_cancelled_iteration':cancelled_iteration,
            'legacy_recovery_context':bool(recovery and self.store.get_harness_state(record.run_id).get('execution_context_version') != 2)}

    def create_free_query_session_from_run(self, run_id: str) -> dict[str, Any]:
        existing = self.store.get_free_query_session_by_run(run_id)
        if existing is not None:
            return self.free_query_session(existing["session_id"])
        record = self.store.get_run(run_id)
        if (
            record.mode != RunMode.free_query
            or record.status not in {RunStatus.completed, RunStatus.inconclusive}
            or record.result is None
        ):
            raise RunExecutionError(
                "Only a completed standalone free query can start a correction session.",
                code="free_query_session_source_invalid",
            )
        runtime = (
            record.runtime.model_dump(mode="json")
            if record.runtime
            else {
                "provider_id": "codex",
                "sdk_id": "codex-python-sdk",
                "version": None,
                "configuration_digest": "historical",
                "capabilities": [],
            }
        )
        session_id = f"fq_{uuid.uuid4().hex[:16]}"
        self.store.create_free_query_session(
            session_id=session_id,
            run_id=run_id,
            original_query=str(record.query or ""),
            runtime=runtime,
            thread_id=record.thread_id,
        )
        self.store.complete_free_query_iteration(
            run_id,
            thread_id=record.thread_id,
            plan_digest=_stable_digest(record.plan),
            result_digest=_stable_digest(record.result.model_dump(mode="json")),
        )
        return self.free_query_session(session_id)

    async def submit_free_query_feedback(
        self,
        session_id: str,
        payload: FreeQueryFeedback,
        *,
        supplemental_input: str | None = None,
    ) -> dict[str, Any]:
        lock = self._free_query_session_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            dump = payload.model_dump(mode='json')
            if payload.continuation_mode is None:
                dump.pop('continuation_mode', None)
            fingerprint = _stable_digest(dump)
            request_id = ('fqfeedback_' + hashlib.sha256(f'{session_id}:{payload.request_id}'.encode()).hexdigest()[:20]
                          if payload.request_id else f'fqfeedback_{uuid.uuid4().hex[:20]}')
            if payload.request_id:
                try: existing = self.store.get_free_query_feedback_request(request_id)
                except KeyError: existing = None
                if existing is not None:
                    decision = existing.get('decision') or {}
                    expected = (decision.get('_submission') or {}).get('request_digest') or (decision.get('_recovery') or {}).get('request_digest')
                    if expected != fingerprint:
                        raise RunExecutionError('This request ID belongs to different content.', code='free_query_request_conflict')
                    if existing.get('status') == 'iteration_created' and existing.get('run_id'):
                        pending = self.store.get_run(existing['run_id'])
                        if (pending.status == RunStatus.queued and not pending.cancel_requested
                                and not self.store.get_harness_state(pending.run_id).get('feedback_handoff')
                                and not self.store.latest_execution_job_for_subject(pending.run_id)):
                            await self._queue_feedback_iteration(pending.run_id)
                    return self.free_query_feedback_request(session_id, request_id)
            if payload.recovery_kind is not None and payload.continuation_mode != 'review':
                return await self._submit_free_query_recovery(session_id, payload)
            if payload.recovery_kind is not None:
                session, _previous, continuation = self._review_recovery_context(session_id, payload)
            else:
                session, _previous = self._validate_free_query_feedback_context(session_id, payload.base_iteration)
                continuation = None
            if self.store.active_free_query_feedback_request(session_id) is not None:
                raise RunExecutionError(
                    "A feedback review is already active for this session.",
                    code="free_query_iteration_active",
                )
            feedback_request_id = request_id
            with self.store.atomic_free_query():
                request = self.store.create_free_query_feedback_request(
                    feedback_request_id=feedback_request_id,
                session_id=session_id,
                base_iteration=payload.base_iteration,
                feedback=payload.feedback,
                feedback_type_hint=payload.feedback_type_hint,
                    locale=payload.locale,
                    submission={'request_digest':fingerprint, 'payload':dump},
                )
                if continuation:
                    request = self.store.update_free_query_feedback_request(feedback_request_id, decision={'_continuation':continuation})
            if supplemental_input:
                request = self.store.update_free_query_feedback_request(
                    feedback_request_id,
                    supplemental_input=supplemental_input,
                )
            job = await self.scheduler.enqueue(
                WorkloadClass.feedback_review, feedback_request_id, priority=50
            )
            return {
                "session_id": session_id,
                "feedback_request_id": feedback_request_id,
                "status": request["status"],
                "phase": request["phase"],
                "scheduler_status": job["status"],
                "queue_position": self.scheduler.queue_position(job["job_id"]),
            }

    def _review_recovery_context(self, session_id, payload):
        session = self.store.get_free_query_session(session_id)
        if session['status'] == 'draft_created':
            raise RunExecutionError('This session is locked to a draft.',code='free_query_session_locked')
        if payload.base_iteration != session['current_iteration'] or payload.recovery_iteration > payload.base_iteration:
            raise RunExecutionError('The session changed.',code='free_query_iteration_conflict')
        item = self.store.get_free_query_iteration(session_id, session['current_iteration'])
        latest = self.store.get_run(item['run_id'])
        anchor = self._free_query_recovery_anchor(session,item,latest)
        if not anchor:
            raise RunExecutionError('Recovery is not applicable.',code='free_query_recovery_not_applicable')
        self._free_query_recovery_clear(latest)
        if anchor != latest.run_id:
            self._free_query_recovery_clear(self.store.get_run(anchor))
        if session['current_iteration'] >= self.settings.max_free_query_iterations:
            raise RunExecutionError('The session reached its round limit.',code='free_query_iteration_limit')
        source = self._free_query_recovery_source(session,payload.recovery_iteration,payload.recovery_kind)
        if _stable_digest(source.result.model_dump(mode='json')) != payload.recovery_digest:
            raise RunExecutionError('The selected context changed.',code='free_query_recovery_context_changed')
        self._future_session_binding(session)
        return session, source, {'iteration':payload.recovery_iteration,'kind':payload.recovery_kind,
            'context_digest':payload.recovery_digest,'cancelled_run_id':anchor,'previous_run_id':latest.run_id}

    def _continuation_execution_context(self, record, source, recovery, *, action='reinterpret'):
        historical = self.store.get_run(recovery['cancelled_run_id'])
        original_session = self.store.get_free_query_session_by_run(historical.run_id)
        source_session = self.store.get_free_query_session_by_run(source.run_id)
        if not original_session or not source_session or original_session['session_id'] != source_session['session_id']:
            raise RunExecutionError('Execution context belongs to another session.',code='free_query_recovery_context_unavailable')
        events = [event for event in self.store.events_after(historical.run_id) if event.type == 'cancellation_requested']
        reason = events[-1].data.get('reason') if events else None
        return {'version':2,
            'current_round': {'run_id':record.run_id if record else None, 'status':record.status.value if record else 'reviewing',
                'cancel_requested':bool(record.cancel_requested) if record else False,'sap_reads_authorized':False,
                'requested_action':action},
            'reference_source': {'run_id':source.run_id,'iteration':recovery['iteration'],'kind':recovery['kind'],
                'is_completed_result':recovery['kind']=='saved_result'},
            'historical_cancelled_round': {'run_id':historical.run_id,'status':historical.status.value,
                'cancel_requested':historical.cancel_requested,'started_at':historical.started_at,
                'requested_at':events[-1].created_at if events else None,'completed_at':historical.completed_at,
                'cancellation_reason':reason if reason in {'user_cancelled','page_left','page_lease_expired','shutdown','service_shutdown'} else 'not_recorded',
                'browser_action':'not_recorded'}}

    def _validate_free_query_feedback_context(
        self, session_id: str, base_iteration: int
    ) -> tuple[dict[str, Any], Any]:
        session = self.store.get_free_query_session(session_id)
        latest = self.store.get_free_query_iteration(session_id, session["current_iteration"])
        self._require_harness_history(self.store.get_run(latest["run_id"]), session.get("runtime"))
        if session["status"] == "draft_created":
            raise RunExecutionError(
                "This session is locked to an Agent draft.",
                code="free_query_session_locked",
            )
        if base_iteration != session["current_iteration"]:
            raise RunExecutionError(
                "The free-query session has a newer iteration.",
                code="free_query_iteration_conflict",
            )
        previous_item = self.store.get_free_query_iteration(
            session_id, session["current_iteration"]
        )
        previous = self.store.get_run(previous_item["run_id"])
        if previous.status in {RunStatus.cancelled, RunStatus.failed}:
            raise RunExecutionError(
                "The last round stopped. Explicitly choose saved results or confirmed progress to start a new round.",
                code="free_query_recovery_required")
        if previous.status not in {RunStatus.completed, RunStatus.inconclusive}:
            raise RunExecutionError(
                "The latest free-query iteration is still active.",
                code="free_query_iteration_active",
            )
        if session["current_iteration"] >= self.settings.max_free_query_iterations:
            raise RunExecutionError(
                "The free-query session reached its iteration limit.",
                code="free_query_iteration_limit",
            )
        provider_id = str((session.get("runtime") or {}).get("provider_id") or "codex")
        feedback_reviewer = getattr(self.planner, "review_free_query_feedback", None)
        supports = getattr(self.planner, "supports", None)
        if (
            provider_id not in {"codex", "workbuddy"}
            or not callable(feedback_reviewer)
            or (callable(supports) and not supports("review_free_query_feedback"))
        ):
            raise RunExecutionError(
                "The selected Agent Runtime has not passed multi-turn feedback acceptance.",
                code="runtime_feedback_not_supported",
            )
        if not previous.thread_id or not previous.result:
            raise RunExecutionError(
                "The previous Runtime thread or result is unavailable.",
                code="free_query_feedback_context_unavailable",
            )
        return session, previous

    def _free_query_recovery_source(self, session, iteration, kind):
        item = self.store.get_free_query_iteration(session['session_id'], iteration)
        record = self.store.get_run(item['run_id'])
        self._require_harness_history(record, session.get('runtime'))
        if kind == 'saved_result':
            if (record.status not in {RunStatus.completed, RunStatus.inconclusive} or record.result is None
                    or record.result.presentation is None or item.get('result_digest') != _stable_digest(record.result.model_dump(mode='json'))
                    or self.store.get_harness_state(record.run_id).get('cleanup_incomplete')):
                raise RunExecutionError('No saved result exists for this round.', code='free_query_recovery_context_unavailable')
            return record
        if kind != 'confirmed_progress' or record.status != RunStatus.cancelled:
            raise RunExecutionError('This round has no confirmed progress.', code='free_query_recovery_context_unavailable')
        self._free_query_recovery_clear(record)
        from .harness import _latest_validated_presentation
        calls = self.store.list_harness_tool_calls(record.run_id)
        presentation = _latest_validated_presentation(calls)
        evidence = [{'evidence_ref': c['output']['evidence_ref'], 'source_complete': False}
                    for c in calls if c.get('status') == 'completed' and isinstance(c.get('output'), dict)
                    and c['output'].get('evidence_ref') and c.get('evidence_ref') == c['output']['evidence_ref']
                    and c.get('tool_name') not in {'sap_evidence_read', 'sap_money_aggregate'}]
        known = {e['evidence_ref'] for e in evidence}
        if presentation is None or not known or not _presentation_evidence_refs(presentation.model_dump(mode='json')) <= known:
            raise RunExecutionError('No intact validated progress is available.', code='free_query_recovery_context_unavailable')
        result = RunResult(run_id=record.run_id, mode=RunMode.free_query, query=record.query,
            plan=record.plan, presentation=presentation, evidence=evidence,
            summary={'zh':'已校验报告进展；原轮次已取消，未完成终态交接。',
                     'en':'Validated report progress only; the original round was cancelled before terminal handoff.'},
            completeness=Completeness(source_complete=False, business_complete=False,
                reason='Cancelled progress is not a completed result.', missing_evidence=['cancelled_terminal_handoff_incomplete']))
        # An ephemeral context, never a result persisted onto the cancelled run.
        return record.model_copy(update={'result':result, 'status':RunStatus.inconclusive, 'thread_id':None})

    def _free_query_recovery_clear(self, latest):
        state = self.store.get_harness_state(latest.run_id)
        proof = (state.get('cancellation') or {}).get('status') == 'complete'
        if latest.status == RunStatus.failed:
            detail = (latest.error or {}).get('detail') or {}
            receipt = state.get('recovery_cleanup')
            receipt = receipt if isinstance(receipt, dict) else {}
            proof = (isinstance(detail, dict) and detail.get('cleanup_complete') is True) or (
                receipt.get('protocol') == 'sapba.failed-recovery-cleanup/1'
                and receipt.get('status') == 'complete'
                and receipt.get('run_id') == latest.run_id
                and receipt.get('error_digest') == _stable_digest(latest.error)
                and receipt.get('runtime_digest') == _stable_digest(latest.runtime.model_dump(mode='json') if latest.runtime else {}))
        if (state.get('cleanup_incomplete') or not proof
                or self.store.latest_execution_job_for_subject(latest.run_id, statuses=('queued','running','cleanup_pending'))):
            raise RunExecutionError('The stopped round still needs confirmed cleanup.', code='free_query_recovery_cleanup_pending')
        task = self._active_execution_tasks.get(latest.run_id)
        if task is not None and not task.done():
            raise RunExecutionError('The stopped round is still exiting.', code='free_query_recovery_cleanup_pending')

    def _free_query_recovery_anchor(self, session, item, latest):
        if latest.status == RunStatus.cancelled:
            return latest.run_id
        recovery = (item.get('decision') or {}).get('_recovery')
        if (latest.status != RunStatus.failed or item.get('execution_action') != 'reinterpret'
                or not isinstance(recovery, dict)
                or self.store.get_harness_state(latest.run_id).get('recovery') != recovery):
            return None
        anchor = recovery.get('cancelled_run_id')
        try:
            original = self.store.get_run(anchor)
            original_session = self.store.get_free_query_session_by_run(anchor)
        except (KeyError, TypeError):
            return None
        if (not original_session or original_session['session_id'] != session['session_id']
                or original.status != RunStatus.cancelled):
            return None
        return anchor

    def _free_query_recovery_options(self, session):
        result = {'recovery_sources':[], 'recovery_blocker':None, 'recovery_available':False}
        latest_item = self.store.get_free_query_iteration(session['session_id'], session['current_iteration'])
        latest = self.store.get_run(latest_item['run_id'])
        anchor = self._free_query_recovery_anchor(session, latest_item, latest)
        if not anchor or session['status'] == 'draft_created': return result
        result['recovery_available'] = True
        try:
            self._free_query_recovery_clear(latest)
            if anchor != latest.run_id:
                self._free_query_recovery_clear(self.store.get_run(anchor))
            if session['current_iteration'] >= self.settings.max_free_query_iterations:
                raise RunExecutionError('The session reached its round limit.', code='free_query_iteration_limit')
        except RunExecutionError as exc:
            result['recovery_blocker'] = exc.code
            return result
        for item in self.store.list_free_query_iterations(session['session_id']):
            for kind in ('saved_result','confirmed_progress'):
                try: source = self._free_query_recovery_source(session,item['iteration'],kind)
                except (RunExecutionError, KeyError, ValueError): continue
                result['recovery_sources'].append({'iteration':item['iteration'], 'kind':kind,
                    'context_digest':_stable_digest(source.result.model_dump(mode='json'))})
        if not result['recovery_sources']: result['recovery_blocker']='free_query_recovery_context_unavailable'
        return result

    async def _submit_free_query_recovery(self, session_id, payload):
        request_id = 'fqfeedback_' + hashlib.sha256(f'{session_id}:{payload.request_id}'.encode()).hexdigest()[:20]
        body=payload.model_dump(mode='json')
        if payload.continuation_mode is None: body.pop('continuation_mode',None)
        fingerprint = _stable_digest(body)
        try: existing = self.store.get_free_query_feedback_request(request_id)
        except KeyError: existing = None
        if existing:
            if (existing.get('decision') or {}).get('_recovery',{}).get('request_digest') != fingerprint:
                raise RunExecutionError('This request ID belongs to different content.', code='free_query_request_conflict')
            return self.free_query_feedback_request(session_id,request_id)
        session = self.store.get_free_query_session(session_id)
        if session['status']=='draft_created':
            raise RunExecutionError('This session is locked to a draft.',code='free_query_session_locked')
        if payload.base_iteration != session['current_iteration'] or payload.recovery_iteration > payload.base_iteration:
            raise RunExecutionError('The session has changed. Recheck the selected context.',code='free_query_iteration_conflict')
        latest_item = self.store.get_free_query_iteration(session_id,session['current_iteration'])
        latest = self.store.get_run(latest_item['run_id'])
        anchor = self._free_query_recovery_anchor(session, latest_item, latest)
        if not anchor:
            raise RunExecutionError('Recovery requires a stopped round or its failed recovery.',code='free_query_recovery_not_applicable')
        self._free_query_recovery_clear(latest)
        if anchor != latest.run_id:
            self._free_query_recovery_clear(self.store.get_run(anchor))
        if self.store.active_free_query_feedback_request(session_id) is not None:
            raise RunExecutionError('Another request is active.',code='free_query_iteration_active')
        if session['current_iteration'] >= self.settings.max_free_query_iterations:
            raise RunExecutionError('The session reached its round limit.',code='free_query_iteration_limit')
        source = self._free_query_recovery_source(session,payload.recovery_iteration,payload.recovery_kind)
        if _stable_digest(source.result.model_dump(mode='json')) != payload.recovery_digest:
            raise RunExecutionError('The selected context changed.',code='free_query_recovery_context_changed')
        runtime = self._future_session_binding(session)  # Original strict account/site/model binding.
        recovery={'iteration':payload.recovery_iteration,'kind':payload.recovery_kind,
            'context_digest':payload.recovery_digest,'request_digest':fingerprint,'cancelled_run_id':anchor,
            'previous_run_id':latest.run_id}
        decision={'action':'reinterpret','feedback_type':'presentation','_recovery':recovery,
                  'reason':'Explicit continuation from persisted evidence; no new SAP reads authorized.'}
        with self.store.atomic_free_query():
            self.store.create_free_query_feedback_request(feedback_request_id=request_id,session_id=session_id,
                base_iteration=payload.base_iteration,feedback=payload.feedback,feedback_type_hint=payload.feedback_type_hint,locale=payload.locale)
            self.store.update_free_query_feedback_request(request_id,decision=decision)
            run_id='run_'+uuid.uuid4().hex[:16]; number=session['current_iteration']+1
            self.store.create_run(run_id,RunCreate(mode=RunMode.free_query,query=source.query or session['original_query']),
                runtime=runtime,query_origin=source.query_origin or 'user')
            self.store.update_harness_state(run_id,{'execution_flow':'harness','recovery':recovery})
            self.store.create_free_query_iteration(session_id=session_id,iteration=number,run_id=run_id,
                parent_iteration=payload.base_iteration,feedback=payload.feedback,feedback_type='presentation',
                execution_action='reinterpret',decision=decision,source_run_id=source.run_id)
            refs=sorted(_result_evidence_refs(source.result))
            links={f"fqev_{hashlib.sha256(f'{session_id}:{number}:{ref}'.encode()).hexdigest()[:24]}":ref for ref in refs}
            self.store.save_free_query_evidence_links(run_id,source.run_id,links)
            self.store.append_event(run_id,'free_query_recovery_created',{'source_iteration':payload.recovery_iteration,
                'source_kind':payload.recovery_kind,'cancelled_run_id':anchor,'previous_run_id':latest.run_id,'sap_get_count':0})
            self.store.update_free_query_feedback_request(request_id,status='iteration_created',phase='completed',
                decision=decision,run_id=run_id,completed=True,event_type='feedback_iteration_queued',
                event_data={'iteration':number,'run_id':run_id,'execution_action':'reinterpret','sap_get_expected':False})
            self.store.update_free_query_session(session_id,status='running',pending_feedback_json=None)
        await self._queue_feedback_iteration(run_id)
        return self.free_query_feedback_request(session_id,request_id)

    async def _execute_feedback_request(self, feedback_request_id: str) -> None:
        request = self.store.get_free_query_feedback_request(feedback_request_id)
        session_id = str(request["session_id"])
        lock = self._free_query_session_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            task = asyncio.create_task(self._execute_feedback_request_locked(feedback_request_id))
            self._active_feedback_tasks[feedback_request_id] = task
            try:
                await task
            except asyncio.CancelledError:
                if not self.store.get_free_query_feedback_request(feedback_request_id)['cancel_requested']:
                    raise
            except Exception as exc:
                persisted = self.store.get_free_query_feedback_request(feedback_request_id)
                if persisted['status'] == 'iteration_created':
                    # The committed queued run is recovered by the existing
                    # startup scheduler; never turn it into another review.
                    return
                if not persisted['cancel_requested']:
                    code = str(getattr(exc, 'code', 'free_query_feedback_review_unavailable'))
                    decision = copy.deepcopy(persisted.get('decision') or {})
                    for answer in decision.get('_clarifications') or []:
                        if answer.get('resolution') == 'processing':
                            answer['resolution'] = 'pending'
                    self.store.update_free_query_feedback_request(feedback_request_id, status='failed', phase='completed',
                        decision=decision, error={'code': code, 'message': str(exc)}, completed=True,
                        event_type='feedback_review_failed', event_data={'code': code})
                    self.store.update_free_query_session(session_id, status='reviewing', pending_feedback_json=None)
            finally:
                self._active_feedback_tasks.pop(feedback_request_id, None)
        cancellation = self._feedback_cancel_tasks.get(feedback_request_id)
        if cancellation and not cancellation.done():
            await asyncio.shield(cancellation)
        while self.store.get_free_query_feedback_request(feedback_request_id)['status'] == 'cleanup_pending':
            await asyncio.sleep(5)

    async def _execute_feedback_request_locked(self, feedback_request_id: str) -> None:
        feedback_request = self.store.get_free_query_feedback_request(feedback_request_id)
        if feedback_request['status'] == 'iteration_created':
            return
        if feedback_request['status'] == 'cleanup_pending':
            return  # Never turn uncertain cleanup into a resumed model call.
        if feedback_request["cancel_requested"] or feedback_request["status"] == "cancelled":
            self.store.update_free_query_feedback_request(
                feedback_request_id,
                status="cancelled",
                phase="completed",
                completed=True,
                event_type="feedback_cancelled",
            )
            self.store.update_free_query_session(
                feedback_request["session_id"], status="reviewing", pending_feedback_json=None
            )
            return
        continuation = (feedback_request.get('decision') or {}).get('_continuation')
        if continuation:
            request_payload = (feedback_request['decision'].get('_submission') or {}).get('payload')
            session, previous, continuation = self._review_recovery_context(
                feedback_request['session_id'],FreeQueryFeedback.model_validate(request_payload))
        else:
            session, previous = self._validate_free_query_feedback_context(
                feedback_request["session_id"], int(feedback_request["base_iteration"]))
        session_id = str(session["session_id"])
        runtime_snapshot = self._future_session_binding(session)
        provider_id = str(runtime_snapshot.get("provider_id") or "codex")
        model_id = runtime_snapshot.get("model")
        feedback_reviewer = getattr(self.planner, "review_free_query_feedback", None)
        self.store.update_free_query_feedback_request(
            feedback_request_id,
            status="reviewing",
            phase="runtime_review",
            event_type="feedback_review_started",
            event_data={"runtime_provider_id": provider_id},
        )
        try:
            pin = getattr(self.planner, "pin", None)
            context = pin(provider_id, model_id, runtime_snapshot.get("reasoning_effort")) if callable(pin) else nullcontext()
            if provider_id == "workbuddy" or "authentication_binding_revision" in runtime_snapshot:
                context = self.planner.pin_snapshot(runtime_snapshot)
            with context:
                bind_events=getattr(self.planner,'bind_events',None)
                events=bind_events(lambda name,data:self.store.update_free_query_feedback_request(
                    feedback_request_id,event_type=name,event_data=data)) if callable(bind_events) else nullcontext()
                with events:
                    decision = await feedback_reviewer(
                        thread_id=None if continuation else previous.thread_id,
                        original_query=session["original_query"],
                        previous_query=str(previous.query or session["original_query"]),
                        previous_plan=previous.plan,
                        previous_summary=previous.result.summary,
                        previous_presentation=(
                            previous.result.presentation.model_dump(mode="json")
                            if previous.result.presentation
                            else None
                        ),
                        deterministic_rule_results=previous.result.rule_results,
                        available_evidence_refs=sorted(_result_evidence_refs(previous.result)),
                        completeness=previous.result.completeness.model_dump(mode="json"),
                        feedback=feedback_request["feedback"],
                        feedback_type_hint=feedback_request["feedback_type_hint"],
                        supplemental_input=feedback_request["supplemental_input"],
                        **({"clarification_history": feedback_request["decision"]["_clarifications"]}
                           if (feedback_request.get("decision") or {}).get("_clarifications") else {}),
                        **({'recovery':True,'execution_context':self._continuation_execution_context(None,previous,continuation,action='review')} if continuation else {}),
                    )
        except Exception as exc:
            raise RunExecutionError(
                "Agent Runtime could not review the correction; no SAP query was started.",
                code="free_query_feedback_review_unavailable",
            ) from exc
        if self.store.get_free_query_feedback_request(feedback_request_id)['cancel_requested']:
            return
        decision = _normalize_feedback_decision(
            decision,
            feedback_request["feedback_type_hint"],
            available_evidence_refs=_result_evidence_refs(previous.result),
        )
        submission_payload = ((feedback_request.get('decision') or {}).get('_submission') or {}).get('payload') or {}
        if submission_payload.get('continuation_mode') == 'evidence_only' and decision['action'] == 'requery':
            raise RunExecutionError('This request permits evidence reuse only.',code='free_query_evidence_only_requested')
        if continuation:
            decision['_continuation'] = continuation
            if decision['action'] == 'reinterpret':
                decision['_recovery'] = continuation
        action = decision["action"]
        # User statements remain scoped definitions, not evidence. Preserve all
        # question/answer pairs independently of the model's latest decision.
        answers = copy.deepcopy((feedback_request.get("decision") or {}).get("_clarifications") or [])
        for answer in answers:
            if answer.get("resolution") == "processing":
                answer["resolution"] = "needs_clarification" if action == "clarify" else "confirmed"
                answer["confirmation_scope"] = "this_session_definition_only"
        if answers:
            decision["_clarifications"] = answers
        self.store.update_free_query_feedback_request(
            feedback_request_id,
            phase="deciding",
            decision=decision,
            event_type="feedback_decision_created",
            event_data={
                "action": action,
                "feedback_type": decision["feedback_type"],
            },
        )
        if action == "clarify":
            self.store.update_free_query_feedback_request(
                feedback_request_id,
                status="waiting_input",
                phase="deciding",
                decision=decision,
                event_type="feedback_waiting_input",
                event_data={"question": decision["clarification_question"]},
            )
            self.store.update_free_query_session(session["session_id"], status="waiting_input")
            return
        if action == "start_new_session":
            self.store.update_free_query_feedback_request(
                feedback_request_id,
                status="new_session_required",
                phase="completed",
                decision=decision,
                completed=True,
                event_type="feedback_review_completed",
                event_data={"action": action},
            )
            self.store.update_free_query_session(session["session_id"], status="reviewing")
            return
        self.store.update_free_query_feedback_request(
            feedback_request_id,
            phase="preparing_iteration",
        )
        run_id = self._commit_feedback_iteration(feedback_request, session, previous, decision, provider_id, continuation, runtime_snapshot)
        await self._queue_feedback_iteration(run_id)


    async def _queue_feedback_iteration(self, run_id):
        await self._schedule_run(run_id,RunMode.free_query)
        self.store.update_harness_state(run_id,{'feedback_handoff':'queued'})

    def _commit_feedback_iteration(self, feedback_request, session, previous, decision, provider_id, continuation, runtime_snapshot):
        """Commit iteration, receipt, lineage and session together before enqueue."""
        feedback_request_id = feedback_request["feedback_request_id"]
        session_id = session["session_id"]
        action = decision["action"]
        with self.store.atomic_free_query():
            iteration = int(session["current_iteration"]) + 1
            query = str(decision.get("revised_query") or previous.query or session["original_query"])
            run_request = RunCreate(mode=RunMode.free_query, query=query)
            run_id = f"run_{uuid.uuid4().hex[:16]}"
            self.store.create_run(
                run_id, run_request, runtime=runtime_snapshot,
                query_origin=previous.query_origin or "system",
            )
            self.store.update_run(run_id, thread_id=None if continuation else previous.thread_id)
            if continuation:
                self.store.update_harness_state(run_id,{'execution_flow':'harness','execution_context_version':2,
                    'continuation_context':continuation, **({'recovery':continuation} if action=='reinterpret' else {})})
            source_run_id = previous.run_id if action == "reinterpret" else None
            if action == "reinterpret":
                previous_state = self.store.get_harness_state(previous.run_id)
                self.store.update_harness_state(run_id, {
                    "assessment_intent": copy.deepcopy(previous_state.get("assessment_intent") or {}),
                    "required_assessments": list(previous_state.get("required_assessments") or []),
                    "required_assessments_declared": bool(previous_state.get("required_assessments_declared", True)),
                    "required_assessments_source": "reused_evidence_iteration",
                })
            else:
                assessment_intent = classify_required_assessments(query)
                self.store.update_harness_state(run_id, {
                    "assessment_intent": assessment_intent,
                    "required_assessments": assessment_intent["required_assessments"],
                    "required_assessments_declared": True,
                    "required_assessments_source": "feedback_requery",
                })
            self.store.create_free_query_iteration(
                session_id=session_id,
                iteration=iteration,
                run_id=run_id,
                parent_iteration=session["current_iteration"],
                feedback=feedback_request["feedback"],
                feedback_type=decision["feedback_type"],
                execution_action=action,
                decision=decision,
                source_run_id=source_run_id,
            )
            if action == "reinterpret":
                refs = sorted(_result_evidence_refs(previous.result))
                links = {
                    f"fqev_{hashlib.sha256(f'{session_id}:{iteration}:{ref}'.encode()).hexdigest()[:24]}": ref
                    for ref in refs
                }
                self.store.save_free_query_evidence_links(run_id, previous.run_id, links)
            self.store.append_event(
                run_id,
                "run_queued",
                {
                    "mode": "free_query",
                    "session_id": session_id,
                    "iteration": iteration,
                    "feedback_type": decision["feedback_type"],
                    "execution_action": action,
                    "runtime_provider_id": provider_id,
                },
            )
            self.store.update_free_query_feedback_request(
                feedback_request_id,
                status="iteration_created",
                phase="completed",
                decision=decision,
                run_id=run_id,
                completed=True,
                event_type="feedback_iteration_queued",
                event_data={
                    "iteration": iteration,
                    "run_id": run_id,
                    "execution_action": action,
                    "sap_get_expected": action == "requery",
                },
            )
            self.store.update_free_query_session(
                session_id, status="running", pending_feedback_json=None
            )
        return run_id

    async def provide_free_query_feedback_input(
        self, session_id: str, base_iteration: int, value: str, *,
        feedback_request_id: str | None = None, expected_question: str | None = None,
    ) -> dict[str, Any]:
        from .runtime_clarification import explicitly_unknown
        value = self.normalizer.strip_text(value)
        if not value:
            raise RunExecutionError("Supplemental input must not be blank.", code="input_blank")
        deferred = explicitly_unknown(value)
        with self.store.atomic_free_query():
            session = self.store.get_free_query_session(session_id)
            request = (self.store.get_free_query_feedback_request(feedback_request_id) if feedback_request_id
                       else self.store.active_free_query_feedback_request(session_id))
            if not request or request["session_id"] != session_id or request["cancel_requested"]:
                raise RunExecutionError("The question is no longer applicable.", code="free_query_feedback_not_waiting_input")
            if int(request["base_iteration"]) != base_iteration or session["current_iteration"] != base_iteration:
                raise RunExecutionError("The free-query session has a newer iteration.", code="free_query_iteration_conflict")
            decision = copy.deepcopy(request.get("decision") or {})
            question = decision.get("clarification_question")
            answers = decision.setdefault("_clarifications", [])
            last = answers[-1] if answers else {}
            if last.get("question") == expected_question and last.get("answer") == value and last.get("resolution") in {"processing", "deferred"}:
                return {"session_id": session_id, "feedback_request_id": request["feedback_request_id"], "status": request["status"]}
            if (session["status"] != "waiting_input" or request["status"] != "waiting_input" or not question
                    or expected_question is not None and expected_question != question):
                raise RunExecutionError("The question changed or its answer is being reviewed.", code="free_query_feedback_not_waiting_input")
            if last.get("resolution") == "deferred" and last.get("question") == question and last.get("answer") == value:
                return {"session_id": session_id, "feedback_request_id": request["feedback_request_id"], "status": request["status"]}
            answers.append({"question": question, "answer": value, "resolution": "deferred" if deferred else "processing",
                "feedback_request_id": request["feedback_request_id"], "base_iteration": base_iteration,
                "source_type": "user_statement_not_evidence", "answered_at": utc_now()})
            updated = self.store.update_free_query_feedback_request(request["feedback_request_id"],
                status="waiting_input" if deferred else "queued", phase="deciding" if deferred else "received",
                decision=decision, supplemental_input=value, event_type="feedback_waiting_input" if deferred else "feedback_received",
                event_data={"supplemental": True, "resolution": "deferred" if deferred else "processing"})
            self.store.update_free_query_session(session_id, status="waiting_input" if deferred else "reviewing_feedback")
        if deferred:
            return {"session_id": session_id, "feedback_request_id": request["feedback_request_id"], "status": updated["status"]}
        job = await self.scheduler.enqueue(
            WorkloadClass.feedback_review, request["feedback_request_id"], priority=50
        )
        return {
            "session_id": session_id,
            "feedback_request_id": request["feedback_request_id"],
            "status": updated["status"],
            "queue_position": self.scheduler.queue_position(job["job_id"]),
        }

    def free_query_feedback_request(
        self, session_id: str, feedback_request_id: str
    ) -> dict[str, Any]:
        request = self.store.get_free_query_feedback_request(feedback_request_id)
        if request["session_id"] != session_id:
            raise KeyError(feedback_request_id)
        job = self.store.latest_execution_job_for_subject(feedback_request_id)
        return {
            **request,
            "scheduler_status": job["status"] if job else None,
            "queue_position": (
                self.scheduler.queue_position(job["job_id"]) if job else None
            ),
        }

    def free_query_feedback_events(
        self, session_id: str, feedback_request_id: str, sequence: int = 0
    ) -> list[dict[str, Any]]:
        self.free_query_feedback_request(session_id, feedback_request_id)
        return self.store.free_query_feedback_events_after(
            feedback_request_id, sequence
        )

    async def cancel_free_query_feedback(
        self, session_id: str, feedback_request_id: str
    ) -> dict[str, Any]:
        request = self.free_query_feedback_request(session_id, feedback_request_id)
        if request['status'] == 'iteration_created' and request.get('run_id'):
            await self.cancel(request['run_id'])
            return request
        if request["status"] in {
            "iteration_created",
            "new_session_required",
            "completed",
            "failed",
            "cancelled",
        }:
            return request
        task = self._feedback_cancel_tasks.get(feedback_request_id)
        if task is None:
            task = asyncio.create_task(self._cancel_feedback_owned(session_id, feedback_request_id))
            self._feedback_cancel_tasks[feedback_request_id] = task
        return await asyncio.shield(task)

    async def _cancel_feedback_owned(self, session_id, feedback_request_id):
        before = self.store.get_free_query_feedback_request(feedback_request_id)
        if before['status'] == 'cleanup_pending':
            return before
        self.store.update_free_query_feedback_request(
            feedback_request_id,
            status="cancelling",
            phase="cleanup",
            cancel_requested=True,
            event_type="feedback_cancellation_requested",
        )
        execution = self._active_feedback_tasks.get(feedback_request_id)
        complete = before['status'] != 'reviewing' or execution is not None
        if execution and not execution.done():
            execution.cancel()
            done, pending = await asyncio.wait({execution}, timeout=10)
            complete = not pending
            if done and not execution.cancelled():
                try:
                    execution.result()
                except BaseException:
                    complete = False
        updated = self.store.update_free_query_feedback_request(feedback_request_id,
            status='cancelled' if complete else 'cleanup_pending', phase='completed' if complete else 'cleanup',
            completed=complete, event_type='feedback_cancelled' if complete else 'feedback_cleanup_pending')
        job = self.store.latest_execution_job_for_subject(
            feedback_request_id, statuses=("queued", "running")
        )
        if job is not None and complete:
            await self.scheduler.cancel(str(job["job_id"]))
        self.store.update_free_query_session(
            session_id, status="reviewing", pending_feedback_json=None
        )
        return updated

    def accept_free_query_result(
        self, session_id: str, iteration: int, expected_result_digest: str
    ) -> dict[str, Any]:
        session = self.store.get_free_query_session(session_id)
        if iteration != session["current_iteration"]:
            raise RunExecutionError(
                "Only the latest iteration can be accepted.",
                code="free_query_iteration_conflict",
            )
        item = self.store.get_free_query_iteration(session_id, iteration)
        record = self.store.get_run(item["run_id"])
        if record.status not in {RunStatus.completed, RunStatus.inconclusive}:
            raise RunExecutionError(
                "The latest iteration has not finished.", code="free_query_iteration_active"
            )
        if item.get("result_digest") != expected_result_digest:
            raise RunExecutionError(
                "The result changed after the page was loaded.",
                code="free_query_result_digest_conflict",
            )
        self.store.update_free_query_session(
            session_id,
            status="satisfied",
            accepted_iteration=iteration,
            accepted_result_digest=expected_result_digest,
            accepted_at=utc_now(),
        )
        return self.free_query_session(session_id)

    def reopen_free_query_session(self, session_id: str) -> dict[str, Any]:
        session = self.store.get_free_query_session(session_id)
        if session["status"] == "draft_created":
            raise RunExecutionError(
                "A session linked to an Agent draft cannot be reopened.",
                code="free_query_session_locked",
            )
        self.store.update_free_query_session(
            session_id,
            status="reviewing",
            accepted_iteration=None,
            accepted_result_digest=None,
            accepted_at=None,
        )
        return self.free_query_session(session_id)

    def _request_cancellation(self, run_id: str, *, reason='user_cancelled'):
        record = self.store.get_run(run_id)
        if record.status in TERMINAL_STATUSES:
            return None
        if not record.cancel_requested:
            self.store.update_run(run_id, cancel_requested=True)
            self.store.append_event(run_id, 'cancellation_requested', {'reason': reason})
        queued = self.store.latest_execution_job_for_subject(run_id, statuses=('queued',))
        if queued:
            self.store.finish_execution_job(queued['job_id'], status='cancelled')
        if record.mode != RunMode.free_query:
            return None  # Preserve deterministic execution's existing checkpoints.
        provider = record.runtime.provider_id if record.runtime else 'codex'
        controller = getattr(self, 'workbuddy_harness', None) if provider == 'workbuddy' else self.harness
        broker = getattr(controller, 'broker', None)
        if broker:
            broker.close_session(run_id)  # Revoke reads/writes before the first await.
        current = self._cancellation_tasks.get(run_id)
        if current:
            return current
        self.store.update_harness_state(run_id, {'cancellation': {'status': 'stopping', 'reason': reason}})
        task = asyncio.create_task(self._cancel_owned_query(run_id, controller, broker), name='query-cancel-' + run_id)
        self._cancellation_tasks[run_id] = task
        return task

    async def cancel(self, run_id: str, *, reason='user_cancelled') -> None:
        task = self.request_cancel(run_id, reason=reason)
        if task:
            # HTTP disconnection does not abandon the platform's owned cleanup.
            await asyncio.shield(task)

    def request_cancel(self, run_id: str, *, reason='user_cancelled'):
        """Persist intent and revoke tools immediately; HTTP need not await SDK exit."""
        return self._request_cancellation(run_id, reason=reason)

    async def _settle_query_cancellation(self, run_id, controller, checks, tool_cleanup, execution, interrupt):
        from .runtime_cancellation import cleanup_confirmed
        record = self.store.get_run(run_id)
        if not record.cancel_requested or record.status in TERMINAL_STATUSES:
            return True
        state = self.store.get_harness_state(run_id)
        native_complete = cleanup_confirmed(record, state)
        # A closed, positively confirmed client cannot answer a pending interrupt
        # RPC. Cancel only that local waiter, never another SDK/process operation.
        execution_done = execution is None or execution.done()
        tools_done = tool_cleanup is None or (tool_cleanup.done() and not tool_cleanup.cancelled()
            and tool_cleanup.exception() is None and tool_cleanup.result() is True)
        if native_complete and execution_done and tools_done and interrupt is not None and not interrupt.done():
            interrupt.cancel()
            return False
        pending = [task for task in checks if not task.done()]
        complete = not pending and tools_done
        for task in checks:
            if task.done() and not task.cancelled() and task.exception() is not None:
                if task is not interrupt or not native_complete:
                    complete = False
        complete = complete and (not state.get('cleanup_incomplete') or native_complete)
        supervisor = getattr(getattr(controller, 'manager', None), 'supervisor', None)
        worker_active = bool(supervisor and run_id in supervisor.active)
        if worker_active:
            complete = False
        if not complete:
            reasons = []
            if not execution_done: reasons.append('execution_unwinding')
            if not tools_done: reasons.append('tools_not_drained')
            if interrupt is not None and not interrupt.done(): reasons.append('sdk_interrupt_waiting')
            if state.get('cleanup_incomplete') and not native_complete: reasons.append('runtime_cleanup_unconfirmed')
            if worker_active: reasons.append('native_worker_active')
            if not reasons: reasons.append('cleanup_task_failed')
            cancellation = {**(state.get('cancellation') or {}), 'pending_checks': reasons}
            if cancellation != state.get('cancellation'):
                self.store.update_harness_state(run_id, {'cancellation': cancellation})
            return False
        job = self.store.latest_execution_job_for_subject(run_id, statuses=('queued', 'running'))
        if job:
            await self.scheduler.cancel(job['job_id'])
        self.store.update_harness_state(run_id, {'cancellation': {
            **(state.get('cancellation') or {}), 'status': 'complete', 'pending_checks': []}, 'cleanup_incomplete': False})
        self._finish_cancelled(run_id)
        self.store.delete_run_secrets(run_id)
        return True

    async def _cancel_owned_query(self, run_id, controller, broker):
        from .runtime_contract import cleanup_scope
        with cleanup_scope():
            checks = set()
            tool_cleanup = None
            interrupt = None
            if broker:
                tool_cleanup = asyncio.create_task(broker.cancel_tools(run_id, timeout=10))
                checks.add(tool_cleanup)
            execution = self._active_execution_tasks.get(run_id)
            if execution and not execution.done():
                execution.cancel()
                checks.add(execution)
            # Task cancellation drives native cleanup. Interrupt also covers a
            # native process registered just before the execution task unwinds.
            if controller and callable(getattr(controller, 'interrupt', None)):
                interrupt = asyncio.create_task(controller.interrupt(run_id))
                checks.add(interrupt)
            if checks:
                done, pending = await asyncio.wait(checks, timeout=10)
            else:
                done, pending = set(), set()
            if await self._settle_query_cancellation(run_id, controller, checks, tool_cleanup, execution, interrupt):
                return
            state = self.store.get_harness_state(run_id)
            self.store.update_harness_state(run_id, {'cancellation': {
                **(state.get('cancellation') or {}), 'status': 'cleanup_pending'}, 'cleanup_incomplete': True})
            self.store.append_event(run_id, 'query_cleanup_pending', {'pending_checks': len(pending)})
            # Observe the original cleanup's completion, with no second cleanup
            # window, SDK request, process stop, probe or business retry.
            async def settle_later():
                try:
                    await self._settle_query_cancellation(run_id, controller, checks, tool_cleanup, execution, interrupt)
                except Exception as error:
                    self.store.append_event(run_id, 'query_cleanup_reconciliation_failed', {'error_type': type(error).__name__})
            def observed(_):
                current = self._cancellation_tasks.get(run_id)
                if current is not None and not current.done():
                    return
                task = asyncio.create_task(settle_later(), name='query-cleanup-observed-' + run_id)
                self._cancellation_tasks[run_id] = task
                task.add_done_callback(lambda value: None if value.cancelled() else value.exception())
            for task in pending:
                task.add_done_callback(observed)

    async def _execute_scheduled_run(self, run_id: str) -> None:
        record = self.store.get_run(run_id)
        timeout = (
            self.settings.free_query_run_seconds
            + (15 if self.settings.max_free_query_seconds is not None else 0)
            if record.mode == RunMode.free_query
            else self.settings.deterministic_run_seconds
        )
        async def execute_owned():
            session = self.store.get_free_query_session_by_run(run_id) if record.mode == RunMode.free_query else None
            lock = self._free_query_session_locks.setdefault(session['session_id'], asyncio.Lock()) if session else nullcontext()
            async with lock:
                ordinary = record.mode == RunMode.free_query and not self.store.get_harness_state(run_id).get('acceptance_spec')
                reserve = (self.workbuddy_harness.manager.supervisor.reserve(task_id=run_id, parallel=ordinary)
                    if record.runtime and record.runtime.provider_id == 'workbuddy' and getattr(self, 'workbuddy_harness', None)
                    else nullcontext())
                async with reserve:
                    if self.store.get_run(run_id).cancel_requested:
                        return
                    # Capacity/session waiting does not consume the execution budget.
                    from .runtime_contract import execution_owner
                    ownership = execution_owner(run_id) if ordinary and record.runtime and record.runtime.provider_id == 'workbuddy' else nullcontext()
                    with ownership:
                        await asyncio.wait_for(self._execute(run_id), timeout=timeout)
        execution_task = asyncio.create_task(execute_owned())
        self._active_execution_tasks[run_id] = execution_task
        try:
            await execution_task
        except asyncio.CancelledError:
            if not self.store.get_run(run_id).cancel_requested:
                raise
        except TimeoutError:
            latest = self.store.get_run(run_id)
            if latest.status not in TERMINAL_STATUSES:
                self._finish_error(
                    run_id,
                    RunExecutionError(
                        "Run exceeded its workload time budget.", code="run_timeout"
                    ),
                    RunStatus.inconclusive,
                )
        except Exception as exc:
            latest = self.store.get_run(run_id)
            if latest.status not in TERMINAL_STATUSES:
                self._finish_error(run_id, exc, RunStatus.failed)
        finally:
            self._active_execution_tasks.pop(run_id, None)
            self._acceptance_runs.discard(run_id)
            if self.store.get_run(run_id).status in TERMINAL_STATUSES:
                self.store.delete_run_secrets(run_id)
        cancellation = self._cancellation_tasks.get(run_id)
        if cancellation and not cancellation.done():
            await asyncio.shield(cancellation)
        # Unconfirmed cleanup retains this scheduling slot. It is not a new
        # ten-second retry loop and does not restart or redispatch the query.
        while self.store.get_harness_state(run_id).get('cleanup_incomplete'):
            await asyncio.sleep(5)

    async def cancel_acceptance_run(self, run_id: str, *, timeout: float = 10) -> bool:
        """Revoke writes immediately and bound cleanup of this campaign's tasks."""
        record = self.store.get_run(run_id)
        self.store.update_run(run_id, cancel_requested=True)
        if record.status not in TERMINAL_STATUSES:
            self._finish_cancelled(run_id)
        task = self._active_execution_tasks.get(run_id)
        broker = getattr(self.harness, "broker", None)
        pending_tasks = set()
        if broker is not None:
            broker.close_session(run_id)
            pending_tasks.add(asyncio.create_task(broker.cancel_tools(run_id, timeout=timeout)))
        if task and not task.done():
            task.cancel()
            pending_tasks.add(task)
        if pending_tasks:
            done, pending = await asyncio.wait(pending_tasks, timeout=max(0, timeout))
            if pending:
                return False
            for finished in done:
                if finished.cancelled():
                    continue
                try:
                    if finished.result() is False:
                        return False
                except Exception:
                    return False
        if self.store.get_harness_state(run_id).get("cleanup_incomplete"):
            return False
        return True

    async def _execute(self, run_id: str) -> None:
        record = self.store.get_run(run_id)
        if record.cancel_requested:
            await self.cancel(run_id)
            return
        started = record.started_at or utc_now()
        self.store.update_run(run_id, started_at=started)
        self.store.append_event(run_id, "run_started", {"mode": record.mode.value})
        self._set_progress(run_id, phase="preparing", state="active")
        if record.mode == RunMode.agent:
            await self._execute_agent(run_id)
        elif record.mode == RunMode.free_query:
            from .runtime_admission import tracing
            with tracing('dispatch', self.store, run_id):
                self.store.append_event(run_id, 'runtime_dispatch_started', {})
                await self._execute_free_query(run_id)
        else:
            await self._execute_workflow(run_id)

    def _is_persisted_draft_trial(self, run_id: str, snapshot: dict[str, Any] | None) -> bool:
        """Recover draft-only execution authority, not a publication certificate.

        The in-memory acceptance set is intentionally insufficient after restart.
        A snapshot or run-name prefix alone never grants this exception: require
        the current immutable revision and its still-owned persisted trial.
        """
        from .acceptance import agent_execution_digest
        from .workflows import agent_digest

        if not isinstance(snapshot, dict):
            return False
        draft_id, revision = snapshot.get("validation_draft_id"), snapshot.get("validation_revision")
        if not isinstance(draft_id, str) or not draft_id or not isinstance(revision, int):
            return False
        try:
            run = self.store.get_run(run_id)
            draft = self.store.get_agent_authoring_draft(draft_id)
            attempt = self.store.get_agent_validation_attempt(draft_id, run_id)
            package = self.store.get_agent_authoring_revision(draft_id, revision)["package"]
            report = attempt["report"]
            manifest = snapshot["manifest"]
            operation_id = report.get("operation_id")
            if not isinstance(operation_id, str) or not operation_id:
                return False
            operation = self.store.get_agent_operation_by_id(draft_id, operation_id)
            return bool(
                run.mode == RunMode.agent
                and run.agent_id == draft["agent_id"] == snapshot["agent_id"] == manifest.get("slug")
                and snapshot["run_id"] == run_id
                and snapshot["agent_version"] == manifest.get("version")
                and snapshot["agent_digest"] == agent_digest(manifest)
                and draft["status"] == "validating"
                and draft["revision"] == revision == attempt["revision"] == report.get("revision") == operation["revision"]
                and draft.get("validation_run_id") == run_id == attempt["run_id"] == report.get("run_id")
                and report.get("type") == "trial"
                and not attempt.get("completed_at")
                and report.get("status") == "running"
                and (draft.get("metadata") or {}).get("trial") == report
                and operation["kind"] == "trial"
                and operation["status"] in {"queued", "running"}
                and (operation.get("detail") or {}).get("trial") == report
                and package["manifest"] == manifest
                and package.get("rules") == snapshot.get("rules_source")
                and report.get("execution_digest") == agent_execution_digest(manifest, snapshot.get("rules_source"))
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            return False

    async def _execute_agent(self, run_id: str) -> None:
        record = self.store.get_run(run_id)
        self.store.update_run(run_id, status=RunStatus.validating)
        self.store.append_event(run_id, "validation_started", {"agent_id": record.agent_id})
        try:
            snapshot = None
            try:
                snapshot = self.store.get_agent_run_snapshot(run_id)
                agent = snapshot["manifest"]
            except KeyError:
                # Compatibility for immutable historical runs created before snapshots existed.
                agent = self.agents.get(str(record.agent_id))
            validate_execution(agent, f"agent:{record.agent_id}")
            if ((agent.get("authoring") or {}).get("conversion") or {}).get("gaps"):
                raise RunExecutionError("Resolve free-query conversion gaps before execution.",
                                        code="conversion_review_required")
            if (
                self.settings.enforce_agent_acceptance
                and run_id not in self._acceptance_runs
                and not self._is_persisted_draft_trial(run_id, snapshot)
                and not is_agent_executable(agent)
            ):
                raise RunExecutionError(
                    "The fixed Agent has not passed live three-stage acceptance.",
                    code="agent_live_validation_required",
                    detail={
                        "agent_id": record.agent_id,
                        "verdict": (agent.get("validation") or {}).get("verdict", "NOT_TESTED"),
                    },
                )
            execution_input = self._hydrate_sensitive_inputs(
                run_id, record.input, agent["execution"]["inputSchema"]
            )
            _validate_input(execution_input, agent["execution"]["inputSchema"])
        except (KeyError, ManifestError, PluginError, SkillError, ValueError) as exc:
            raise RunExecutionError(
                str(exc),
                code=str(getattr(exc, "code", "agent_validation_failed")),
                detail=getattr(exc, "detail", None),
            ) from exc

        execution = agent["execution"]
        self.store.update_harness_state(run_id, {"source_semantics_definition":
            copy.deepcopy((execution.get("acceptance") or {}).get("sourceSemantics"))})
        from . import business_definitions
        if business_definitions.requirements(agent):
            self.store.update_harness_state(run_id, {"business_definition_catalog": business_definitions.catalog()})
        fixed_relationship_policy = relationship_policy(agent)
        total_steps = len(execution["steps"])
        self._set_progress(
            run_id,
            phase="preparing",
            state="active",
            completed_units=0,
            total_units=total_steps,
            determinate=True,
        )
        context: dict[str, Any] = {"input": execution_input, "steps": {}}
        agent_started_monotonic = time.perf_counter()
        deterministic_budget = float(self.settings.deterministic_run_seconds)
        # Production keeps the required 540s/60s split.  Short test or
        # operator-configured budgets preserve the same 90/10 ratio instead
        # of consuming almost the entire run with the finalization reserve.
        finalization_reserve = min(
            60.0, max(1.0, deterministic_budget * 0.10)
        )
        evidence_budget = max(
            1.0, deterministic_budget - finalization_reserve
        )
        result_plan: dict[str, Any] = {"mode": "deterministic", "steps": execution["steps"]}
        if "relationshipPolicy" in execution:
            result_plan["relationshipPolicy"] = fixed_relationship_policy
        result = RunResult(
            run_id=run_id,
            mode=RunMode.agent,
            agent_id=record.agent_id,
            input=record.input,
            plan=result_plan,
            started_at=record.started_at,
        )
        self.store.update_run(run_id, status=RunStatus.running, plan_json=result.plan)

        sap_activity_started = False
        for index, step in enumerate(execution["steps"]):
            self._ensure_not_cancelled(run_id)
            step_id = step["id"]
            if not _when_matches(step.get("when"), context):
                timestamp = utc_now()
                on_skip = step.get("onSkip") if isinstance(step.get("onSkip"), dict) else {}
                candidate = on_skip.get("output") if isinstance(on_skip.get("output"), dict) else on_skip
                skipped = copy.deepcopy(candidate) if candidate else {
                    "ok": True,
                    "status": "skipped",
                    "reason": "condition_false",
                    "source_complete": True,
                    "evidence_complete": True,
                }
                execution_envelope = _step_execution_envelope(
                    step, skipped, execution_status="skipped"
                )
                context["steps"][step_id] = {
                    "output": skipped,
                    "execution": execution_envelope,
                    "private_refs": [],
                }
                result.steps.append(
                    {
                        "step_id": step_id,
                        "executor": step["executor"],
                        "operation": step.get("operation"),
                        "status": "skipped",
                        "reason": "condition_false",
                        "started_at": timestamp,
                        "completed_at": timestamp,
                        "execution": execution_envelope,
                    }
                )
                self.store.append_event(
                    run_id,
                    "step_skipped",
                    {"step_id": step_id, "reason": "condition_false", "index": index},
                )
                self._set_progress(
                    run_id,
                    phase="validating_evidence" if sap_activity_started else "preparing",
                    state="active",
                    current_step_id=step_id,
                    completed_units=index + 1,
                    total_units=total_steps,
                    determinate=True,
                )
                self.store.update_run(run_id, result_json=result)
                continue
            executor = str(step.get("executor") or "")
            phase = (
                "reading_sap"
                if executor in {"sap_read", "skill"}
                else "validating_evidence"
                if sap_activity_started
                else "preparing"
            )
            if executor in {"sap_read", "skill"}:
                sap_activity_started = True
            self._set_progress(
                run_id,
                phase=phase,
                state="active",
                current_step_id=step_id,
                current_tool="sap_read" if executor == "sap_read" else executor or None,
                completed_units=index,
                total_units=total_steps,
                determinate=True,
            )
            self.store.append_event(
                run_id,
                "step_started",
                {"step_id": step_id, "executor": step["executor"], "index": index},
            )
            started_at = utc_now()
            started_monotonic = time.perf_counter()
            call_id = (
                f"call_{uuid.uuid4().hex[:16]}"
                if step["executor"] in {"sap_read", "skill"}
                else None
            )
            rendered = _render_template(step.get("request") or step.get("inputMapping") or {}, context)
            step_advisories: list[dict[str, Any]] = []
            try:
                if executor in {"sap_read", "skill"}:
                    remaining_evidence = evidence_budget - (
                        time.perf_counter() - agent_started_monotonic
                    )
                    if remaining_evidence <= 0:
                        raise RunExecutionError(
                            "The evidence-reading phase reached its time limit.",
                            code="evidence_stage_timeout",
                        )
                    try:
                        output = await asyncio.wait_for(
                            self._execute_step(
                                run_id,
                                step,
                                rendered,
                                record.query or "",
                                call_id=call_id,
                                relationship_policy_value=fixed_relationship_policy,
                                relationship_advisories=step_advisories,
                            ),
                            timeout=remaining_evidence,
                        )
                    except TimeoutError as exc:
                        raise RunExecutionError(
                            "The evidence-reading phase reached its time limit.",
                            code="evidence_stage_timeout",
                        ) from exc
                else:
                    remaining_total = deterministic_budget - (
                        time.perf_counter() - agent_started_monotonic
                    )
                    if remaining_total <= 0:
                        raise RunExecutionError(
                            "The deterministic rule and report stage reached its time limit.",
                            code="finalization_stage_timeout",
                        )
                    try:
                        output = await asyncio.wait_for(
                            self._execute_step(
                                run_id,
                                step,
                                rendered,
                                record.query or "",
                                call_id=call_id,
                                relationship_policy_value=fixed_relationship_policy,
                                relationship_advisories=step_advisories,
                            ),
                            timeout=remaining_total,
                        )
                    except TimeoutError as exc:
                        raise RunExecutionError(
                            "The deterministic rule and report stage reached its time limit.",
                            code="finalization_stage_timeout",
                        ) from exc
            except (
                SapReadError,
                SkillError,
                PluginError,
                RunExecutionError,
                ValueError,
            ) as exc:
                result.steps.append(
                    {
                        "step_id": step_id,
                        "executor": step["executor"],
                        "operation": step.get("operation"),
                        "status": "failed",
                        "started_at": started_at,
                        "completed_at": utc_now(),
                        "error": _error_payload(exc),
                    }
                )
                if (
                    step.get("failurePolicy", "fail_run") != "record_gap"
                    or not _is_recoverable_evidence_error(exc)
                ):
                    self.store.update_run(run_id, result_json=result)
                    raise
                gap = {
                    "ok": False,
                    "status": "capability_blocked",
                    "source_complete": False,
                    "source_truncated": False,
                    "step_id": step_id,
                    "error": _error_payload(exc),
                }
                output = _redact_sensitive(gap)
                execution_envelope = _step_execution_envelope(
                    step, output, execution_status="failed"
                )
                context["steps"][step_id] = {
                    "output": output,
                    "execution": execution_envelope,
                    "private_refs": [],
                }
                result.errors.append(gap["error"])
                result.evidence.append(
                    {
                        "step_id": step_id,
                        "source": step["executor"],
                        "operation": step.get("operation"),
                        "payload": output,
                    }
                )
                if step["executor"] in {"sap_read", "skill"}:
                    result.tool_calls.append(
                        {
                            **_plugin_trace(
                                self.skills
                                if step["executor"] == "skill"
                                else self.sap_read,
                                "skill_execute.v1"
                                if step["executor"] == "skill"
                                else "sap_read.v2",
                                "execute"
                                if step["executor"] == "skill"
                                else str(step.get("operation") or ""),
                            ),
                            "call_id": call_id,
                            "step_id": step_id,
                            "tool": "sap_read"
                            if step["executor"] in {"sap_read"}
                            else "skill",
                            "operation": step.get("operation"),
                            "status": "capability_blocked",
                            "duration_ms": round(
                                (time.perf_counter() - started_monotonic) * 1000, 3
                            ),
                            "error": gap["error"],
                        }
                    )
                self.store.append_event(
                    run_id,
                    "evidence_gap_recorded",
                    {"step_id": step_id, "error": gap["error"]},
                )
                self._set_progress(
                    run_id,
                    phase=phase,
                    state="active",
                    current_step_id=step_id,
                    completed_units=index + 1,
                    total_units=total_steps,
                    determinate=True,
                )
                self.store.update_run(run_id, result_json=result)
                continue
            output = _redact_sensitive(output)
            private_refs: list[dict[str, Any]] = []
            public_output = _public_step_output(step, output)
            if step.get("executor") == "skill" and isinstance(output, dict):
                skill_contract = self.skills.get(str(step.get("skillId") or ""))
                public_output, private_refs = self.restricted_artifacts.materialize_skill_output(
                    run_id=run_id,
                    skill_id=str(step.get("skillId") or ""),
                    output=output,
                    skill_contract=skill_contract,
                )
            execution_envelope = _step_execution_envelope(
                step, public_output, execution_status="completed"
            )
            context["steps"][step_id] = {
                # Preserve the validated business payload for deterministic downstream rules.
                # Only the safe projection is copied into persisted evidence and events.
                "output": output,
                "execution": execution_envelope,
                # Deliberately never copied into RunResult, SQLite, SSE, or Runtime input.
                "private_refs": [item.get("artifact_id") for item in private_refs],
            }
            step_record = {
                "step_id": step_id,
                "executor": step["executor"],
                "operation": step.get("operation"),
                "status": "completed",
                "started_at": started_at,
                "completed_at": utc_now(),
                "output_reference": f"steps.{step_id}.output",
                "execution": execution_envelope,
            }
            if step_advisories:
                step_record["advisories"] = step_advisories
            result.steps.append(step_record)
            if step["executor"] in {"sap_read", "skill"}:
                operation = "execute" if step["executor"] == "skill" else str(step.get("operation") or "")
                plan_trace = (
                    _sap_plan_trace_fields(
                        rendered.get("plan") if isinstance(rendered.get("plan"), dict) else rendered
                    )
                    if step["executor"] == "sap_read"
                    else {}
                )
                trace = _plugin_trace(
                    self.skills if step["executor"] == "skill" else self.sap_read,
                    "skill_execute.v1" if step["executor"] == "skill" else "sap_read.v2",
                    operation,
                )
                result.tool_calls.append(
                    {
                        **trace,
                        "call_id": call_id,
                        "step_id": step_id,
                        "tool": "sap_read" if step["executor"] in {"sap_read"} else step["executor"],
                        "operation": operation,
                        **plan_trace,
                        "status": "completed",
                        "duration_ms": round((time.perf_counter() - started_monotonic) * 1000, 3),
                    }
                )
                result.evidence.append(
                    {
                        **trace,
                        "call_id": call_id,
                        "step_id": step_id,
                        "source": "sap_read" if step["executor"] in {"sap_read"} else step["executor"],
                        "payload": public_output,
                    }
                )
                self.store.append_event(
                    run_id,
                    "evidence_received",
                    {"step_id": step_id, **trace, "call_id": call_id},
                )
            if step["executor"] == "rule":
                result.rule_results.append(output)
                rule_summary = output.get("summary") if isinstance(output, dict) else None
                if isinstance(rule_summary, dict):
                    result.summary = {
                        key: str(value)
                        for key, value in rule_summary.items()
                        if key in {"zh", "en"} and value is not None
                    }
                self.store.append_event(run_id, "rule_completed", {"step_id": step_id, "result": output})
            self.store.append_event(run_id, "tool_completed", {"step_id": step_id})
            self._set_progress(
                run_id,
                phase=phase,
                state="active",
                current_step_id=step_id,
                completed_units=index + 1,
                total_units=total_steps,
                determinate=True,
            )
            self.store.update_run(run_id, result_json=result)

        output_schema = execution.get("outputSchema")
        output_mapping = execution.get("outputMapping")
        if isinstance(output_schema, dict) and isinstance(output_mapping, dict):
            try:
                result.workflow_output = _render_template(output_mapping, context)
                validate_value(
                    result.workflow_output,
                    output_schema,
                    label=f"Agent {record.agent_id} workflow output",
                )
            except WorkflowError as exc:
                raise RunExecutionError(
                    str(exc), code=exc.code, detail=exc.detail
                ) from exc
        self._set_progress(
            run_id,
            phase="preparing_result",
            state="active",
            completed_units=total_steps,
            total_units=total_steps,
            determinate=True,
        )
        self._complete_result(run_id, result, output_schema=output_schema)
        self._acceptance_runs.discard(run_id)

    def _hydrate_sensitive_inputs(
        self, run_id: str, public_input: dict[str, Any], schema: dict[str, Any]
    ) -> dict[str, Any]:
        hydrated = copy.deepcopy(public_input)
        for field in sensitive_input_properties(schema):
            descriptor = public_input.get(field)
            if descriptor is None:
                continue
            if not isinstance(descriptor, dict) or descriptor.get("provided") is not True:
                raise RunExecutionError(
                    "A sensitive input was not stored through the secure input channel.",
                    code="secret_resolution_failed",
                    detail={"field": field},
                )
            try:
                binding = self.store.get_run_secret(run_id, field)
                if binding["secret_ref"] != descriptor.get("secret_ref"):
                    raise KeyError(field)
                hydrated[field] = self.secret_protector.reveal_run_secret(
                    run_id=run_id,
                    field=field,
                    protected_value=binding["protected_value"],
                )
            except (KeyError, SensitiveDataError) as exc:
                raise RunExecutionError(
                    "A sensitive input could not be resolved.",
                    code="secret_resolution_failed",
                    detail={"field": field},
                ) from exc
        return hydrated

    async def _execute_step(
        self,
        run_id: str,
        step: dict[str, Any],
        rendered: dict[str, Any],
        query: str,
        *,
        call_id: str | None = None,
        relationship_policy_value: str = LEGACY_RELATIONSHIP_POLICY,
        relationship_advisories: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        executor = step["executor"]
        operation = step.get("operation")
        if executor in {"sap_read"}:
            trace = _plugin_trace(self.sap_read, "sap_read.v2", str(operation or ""))
            candidate_plan = rendered.get("plan") if isinstance(rendered.get("plan"), dict) else rendered
            normalized_plan = self.normalizer.normalize_plan(candidate_plan)
            if operation == "execute_plan":
                from .deterministic_projection import retain_account_item_dimensions
                normalized_plan = retain_account_item_dimensions(normalized_plan)
            if isinstance(rendered.get("plan"), dict):
                rendered["plan"] = normalized_plan
            else:
                rendered.clear()
                rendered.update(normalized_plan)
            candidate_plan = normalized_plan
            self.store.append_event(
                run_id,
                "tool_started",
                {
                    "step_id": step["id"],
                    "tool": "sap_read",
                    "operation": operation,
                    "call_id": call_id,
                    **_sap_plan_trace_fields(candidate_plan),
                    **trace,
                },
            )
            if operation == "execute_plan":
                plan = rendered.get("plan") if "plan" in rendered else rendered
                relationship_findings = self.relationships.validate_plans(
                    [(str(step.get("id") or "deterministic_sap_plan"), plan)]
                )
                if relationship_policy_value == ADVISORY_RELATIONSHIP_POLICY:
                    relationship_failures, advisories = self.relationships.partition_findings(
                        relationship_findings
                    )
                    if advisories:
                        if relationship_advisories is not None:
                            relationship_advisories.extend(advisories)
                        self.store.append_event(
                            run_id,
                            "relationship_advisories_recorded",
                            {
                                "step_id": str(step.get("id") or ""),
                                "count": len(advisories),
                                "codes": sorted({str(item.get("code") or "") for item in advisories}),
                            },
                        )
                else:
                    relationship_failures = relationship_findings
                if relationship_failures:
                    raise RunExecutionError(
                        (
                            "The deterministic Agent plan contains an invalid cross-step relationship."
                            if relationship_policy_value == ADVISORY_RELATIONSHIP_POLICY
                            else "The deterministic Agent plan uses an unapproved cross-entity business relationship."
                        ),
                        code=(
                            "agent_relationship_invalid"
                            if relationship_policy_value == ADVISORY_RELATIONSHIP_POLICY
                            else "agent_relationship_rejected"
                        ),
                        detail={"failures": relationship_failures},
                    )
                from .source_semantics import bind_scope
                state_reader = getattr(self.store, "get_harness_state", None)
                definition = (state_reader(run_id) if state_reader else {}).get("source_semantics_definition")
                with bind_scope(definition):
                    validation = await self.sap_read.validate_plan(plan, query)
                    if validation.get("ok") is not True:
                        raise SapReadError(
                            "The selected SAP Provider rejected the deterministic Agent plan.",
                            code="sap_read_plan_rejected",
                            detail=validation,
                        )
                    output = await self.sap_read.execute_plan(plan, query)
                    from .deterministic_evidence import bind_read
                    try:
                        return bind_read(_redact_sensitive(output), run_id=run_id, step_id=step["id"],
                                         call_id=call_id, plan=plan)
                    except ValueError as exc:
                        raise RunExecutionError(str(exc), code=str(exc)) from exc
            if operation == "execute_get":
                return await self.sap_read.execute_get(rendered)
        if executor == "skill":
            skill_id = str(step.get("skillId") or "")
            rendered = {
                key: value for key, value in rendered.items() if value is not None
            }
            try:
                skill = self.skills.get(skill_id)
            except (KeyError, SkillError):
                skill = {}
            if step.get("sourceContractDigest"):
                from .query_conversion import skill_matches
                if not skill_matches(step, skill):
                    raise RunExecutionError("Converted Skill contract changed.", code="conversion_skill_contract_changed")
            rendered = self.normalizer.normalize_input(
                rendered, skill.get("input_schema") or {"type": "object"}
            )
            trace = _plugin_trace(self.skills, "skill_execute.v1", "execute")
            self.store.append_event(
                run_id,
                "tool_started",
                {
                    "step_id": step["id"],
                    "tool": "skill",
                    "skill_id": skill_id,
                    "call_id": call_id,
                    **trace,
                },
            )
            return await self.skills.execute(skill_id, rendered)
        if executor == "rule":
            if operation == "replay_verified_query_v1":
                from .converted_query import execute
                try:
                    return await asyncio.to_thread(execute, self.store, run_id, step, self.normalizer)
                except ValueError as exc:
                    raise RunExecutionError(str(exc), code="conversion_evidence_invalid") from exc
            if str(operation) == "managed_agent_rule":
                try:
                    from .deterministic_evidence import owned_reads, verify_inputs
                    try:
                        persisted = self.store.get_run(run_id).result
                        owned = owned_reads(persisted.evidence if persisted else [], run_id=run_id)
                        verify_inputs(rendered, run_id=run_id, owned=owned)
                    except ValueError as exc:
                        raise RunExecutionError(str(exc), code=str(exc)) from exc
                    snapshot = self.store.get_agent_run_snapshot(run_id)
                    from . import business_definitions
                    required_definitions = business_definitions.requirements(snapshot["manifest"])
                    proofs = []
                    if required_definitions:
                        if business_definitions.INPUT in rendered:
                            raise RunExecutionError("business_definition_input_reserved", code="business_definition_input_reserved")
                        frozen = self.store.get_harness_state(run_id).get("business_definition_catalog")
                        if frozen != business_definitions.catalog():
                            raise RunExecutionError("business_definition_binding_changed", code="business_definition_binding_changed")
                        selected_reads = business_definitions.input_reads(rendered, owned)
                        proofs = business_definitions.make_proofs(selected_reads, run_id=run_id, required=required_definitions,
                            frozen=frozen, system_context=business_definitions.context_digest(self.settings))
                        rendered = {**rendered, business_definitions.INPUT: copy.deepcopy(proofs)}
                        saved = dict(self.store.get_harness_state(run_id).get("business_definition_proofs") or {})
                        saved[str(call_id or step["id"])] = proofs
                        self.store.update_harness_state(run_id, {"business_definition_proofs": saved})
                    source = snapshot.get("rules_source")
                    managed = snapshot["manifest"].get("managedRule") or {}
                    if not source:
                        raise ManagedRuleError(
                            "The managed Agent rule source is unavailable.",
                            code="managed_rule_source_unavailable",
                        )
                    output = await asyncio.to_thread(
                        execute_managed_rule,
                        source,
                        rendered,
                        expected_digest=str(managed.get("sha256") or ""),
                    )
                    try:
                        business_definitions.verify_completion(output, proofs, required_definitions)
                    except ValueError as exc:
                        raise RunExecutionError(str(exc), code=str(exc)) from exc
                    return output
                except ManagedRuleError as exc:
                    raise RunExecutionError(
                        str(exc), code=exc.code
                    ) from exc
            # Central rules are trusted platform code, but they must not block the
            # event loop: the caller enforces the deterministic finalization
            # budget with ``asyncio.wait_for``. Managed rules remain isolated in
            # their dedicated subprocess and resource sandbox above.
            return await asyncio.to_thread(
                rules.evaluate,
                str(operation),
                rendered,
            )
        raise ValueError(f"Unsupported executor: {executor}")

    async def _execute_workflow(self, run_id: str) -> None:
        record = self.store.get_run(run_id)
        if self.workflows is None:
            raise RunExecutionError("Workflow runtime is unavailable.", code="workflow_unavailable")
        try:
            workflow = self.store.get_workflow_snapshot(run_id)
            validate_workflow(
                workflow,
                self.agents,
                source=f"workflow:{record.workflow_id}",
                require_pins=True,
            )
        except (KeyError, WorkflowError, ValueError) as exc:
            code = getattr(exc, "code", "workflow_validation_failed")
            raise RunExecutionError(str(exc), code=code, detail=getattr(exc, "detail", None)) from exc

        self.store.update_run(run_id, status=RunStatus.running, plan_json=workflow)
        node_order = topological_order(workflow)
        total_nodes = len(node_order)
        self._set_progress(
            run_id,
            phase="preparing",
            state="active",
            completed_units=0,
            total_units=total_nodes,
            determinate=True,
        )
        self.store.append_event(
            run_id,
            "workflow_started",
            {
                "workflow_id": record.workflow_id,
                "revision": workflow_digest(workflow),
                "node_count": len(workflow.get("nodes") or []),
            },
        )
        result = RunResult(
            run_id=run_id,
            mode=RunMode.workflow,
            workflow_id=record.workflow_id,
            workflow_revision=workflow_digest(workflow),
            input=record.input,
            plan=workflow,
            started_at=record.started_at,
        )
        try:
            workflow_input = await self._execute_workflow_integration_inputs(
                run_id, workflow, record.input, result
            )
            _validate_input(
                workflow_input,
                workflow["inputSchema"],
                error_code="workflow_input_invalid",
            )
            private_ports = {i["targetPort"] for i in workflow.get("integrationInputs", []) if i.get("includeBody")}
            result.input = {k: v for k, v in workflow_input.items() if k not in private_ports}
        except (IntegrationError, ValueError) as exc:
            raise RunExecutionError(
                str(exc),
                code=str(getattr(exc, "code", "workflow_integration_input_failed")),
                detail=getattr(exc, "detail", None),
            ) from exc
        nodes = {str(item["id"]): item for item in workflow.get("nodes") or []}
        node_outputs: dict[str, dict[str, Any]] = {}
        degraded = False
        blocked_nodes: set[str] = set()

        for node_index, node_id in enumerate(node_order):
            self._ensure_not_cancelled(run_id)
            node = nodes[node_id]
            agent_id = str(node["agentId"])
            self._set_progress(
                run_id,
                phase="preparing",
                state="active",
                current_node_id=node_id,
                completed_units=node_index,
                total_units=total_nodes,
                determinate=True,
            )
            try:
                should_run = _workflow_run_if_matches(
                    node,
                    workflow_input,
                    node_outputs,
                )
            except WorkflowError as exc:
                raise RunExecutionError(str(exc), code=exc.code, detail=exc.detail) from exc
            if not should_run:
                degraded = True
                blocked_nodes.add(node_id)
                on_skip = node.get("onSkip") if isinstance(node.get("onSkip"), dict) else {}
                skipped_output = copy.deepcopy(on_skip.get("outputs") or {})
                reason_code = str(
                    on_skip.get("reasonCode") or "empty_upstream_collection"
                )
                if skipped_output:
                    node_outputs[node_id] = skipped_output
                skipped_completeness = {
                    "source_complete": False,
                    "business_complete": False,
                    "reason": "The node's required upstream collection was empty.",
                    "missing_evidence": [
                        "workflow_node_skipped_empty_input",
                        reason_code,
                    ],
                }
                result.node_results.append(
                    {
                        "node_id": node_id,
                        "agent_id": agent_id,
                        "status": "skipped",
                        "reason": "Required upstream collection is empty.",
                        "error": {
                            "code": "node_skipped_empty_input",
                            "message": "Required upstream collection is empty.",
                            "reason_code": reason_code,
                        },
                        "output": skipped_output,
                        "completeness": skipped_completeness,
                    }
                )
                self.store.append_event(
                    run_id,
                    "node_skipped_empty_input",
                    {
                        "node_id": node_id,
                        "agent_id": agent_id,
                        "reason": "Required upstream collection is empty.",
                        "reason_code": reason_code,
                        "explicit_terminal_output": bool(skipped_output),
                    },
                )
                self.store.update_run(run_id, result_json=result)
                self._set_progress(
                    run_id,
                    phase="validating_evidence",
                    state="active",
                    current_node_id=node_id,
                    completed_units=node_index + 1,
                    total_units=total_nodes,
                    determinate=True,
                )
                continue
            self.store.append_event(
                run_id,
                "node_started",
                {"node_id": node_id, "agent_id": agent_id},
            )
            if isinstance(node.get("forEach"), dict):
                node_output, foreach_degraded = await self._execute_foreach_node(
                    run_id=run_id,
                    workflow=workflow,
                    node=node,
                    workflow_input=workflow_input,
                    node_outputs=node_outputs,
                    result=result,
                )
                node_outputs[node_id] = node_output
                degraded = degraded or foreach_degraded
                self.store.update_run(run_id, result_json=result)
                self._set_progress(
                    run_id,
                    phase="validating_evidence",
                    state="active",
                    current_node_id=node_id,
                    completed_units=node_index + 1,
                    total_units=total_nodes,
                    determinate=True,
                )
                continue
            try:
                node_input = _resolve_node_input(
                    workflow,
                    node_id,
                    workflow_input,
                    node_outputs,
                )
                snapshot_loader = getattr(self.agents, "snapshot", None)
                agent_package = (
                    snapshot_loader(
                        agent_id,
                        str(node.get("agentVersion") or ""),
                        str(node.get("agentDigest") or ""),
                    )
                    if callable(snapshot_loader)
                    else self.agents.package(
                        agent_id,
                        str(node.get("agentVersion") or ""),
                        str(node.get("agentDigest") or ""),
                    )
                )
                agent = agent_package["manifest"]
                node_input, defaulted_fields = _resolve_server_defaults(
                    node_input,
                    agent["execution"]["inputSchema"],
                )
                node_input = self.normalizer.normalize_input(
                    node_input,
                    agent["execution"]["inputSchema"],
                    field_references=discover_agent_input_references(agent),
                )
                _validate_input(node_input, agent["execution"]["inputSchema"])
            except WorkflowError as exc:
                if exc.code == "workflow_output_unavailable":
                    degraded = True
                    blocked_nodes.add(node_id)
                    result.node_results.append(
                        {
                            "node_id": node_id,
                            "agent_id": agent_id,
                            "status": "skipped",
                            "reason": str(exc),
                            "error": {"code": exc.code, "message": str(exc)},
                        }
                    )
                    self.store.append_event(
                        run_id,
                        "node_skipped",
                        {"node_id": node_id, "agent_id": agent_id, "reason": str(exc)},
                    )
                    self._set_progress(
                        run_id,
                        phase="preparing",
                        state="active",
                        current_node_id=node_id,
                        completed_units=node_index + 1,
                        total_units=total_nodes,
                        determinate=True,
                    )
                    continue
                self.store.append_event(
                    run_id,
                    "mapping_failed",
                    {"node_id": node_id, "agent_id": agent_id, "error": str(exc)},
                )
                raise RunExecutionError(str(exc), code=exc.code, detail=exc.detail) from exc
            except (SapInputNormalizationError, ValueError) as exc:
                if str(exc).startswith("Missing required input:"):
                    degraded = True
                    blocked_nodes.add(node_id)
                    result.node_results.append(
                        {
                            "node_id": node_id,
                            "agent_id": agent_id,
                            "status": "skipped",
                            "reason": str(exc),
                            "error": {
                                "code": "workflow_output_unavailable",
                                "message": str(exc),
                            },
                        }
                    )
                    self.store.append_event(
                        run_id,
                        "node_skipped",
                        {"node_id": node_id, "agent_id": agent_id, "reason": str(exc)},
                    )
                    continue
                self.store.append_event(
                    run_id,
                    "mapping_failed",
                    {"node_id": node_id, "agent_id": agent_id, "error": str(exc)},
                )
                raise RunExecutionError(str(exc), code="mapping_failed") from exc
            except KeyError as exc:
                self.store.append_event(
                    run_id,
                    "mapping_failed",
                    {"node_id": node_id, "agent_id": agent_id, "error": str(exc)},
                )
                raise RunExecutionError(str(exc), code="mapping_failed") from exc

            if defaulted_fields:
                self.store.append_event(
                    run_id,
                    "input_defaults_applied",
                    {
                        "scope": "workflow_node",
                        "node_id": node_id,
                        "agent_id": agent_id,
                        "fields": defaulted_fields,
                    },
                )

            self.store.append_event(
                run_id,
                "node_input_resolved",
                {"node_id": node_id, "agent_id": agent_id, "fields": sorted(node_input)},
            )
            child_run_id = f"run_{uuid.uuid4().hex[:16]}"
            child_request = RunCreate(mode=RunMode.agent, agentId=agent_id, input=node_input)
            self.store.create_run(
                child_run_id,
                child_request,
                parent_run_id=run_id,
                node_id=node_id,
            )
            self.store.save_agent_run_snapshot(
                child_run_id,
                agent_package["manifest"],
                rules_source=agent_package.get("rules_source"),
            )
            self.store.append_event(
                child_run_id,
                "run_queued",
                {"mode": RunMode.agent.value, "parent_run_id": run_id, "node_id": node_id},
            )
            try:
                await self._execute(child_run_id)
            except Exception as exc:
                self._finish_error(child_run_id, exc, RunStatus.failed)
            child = self.store.get_run(child_run_id)
            if child.status in {RunStatus.failed, RunStatus.cancelled} or child.result is None:
                error = child.error or {
                    "code": "workflow_node_failed",
                    "message": f"Agent node {node_id} did not return a result.",
                }
                result.node_results.append(
                    {
                        "node_id": node_id,
                        "agent_id": agent_id,
                        "run_id": child_run_id,
                        "status": child.status.value,
                        "input": node_input,
                        "error": error,
                    }
                )
                self.store.update_run(run_id, result_json=result)
                raise RunExecutionError(
                    str(error.get("message") or "Workflow node failed."),
                    code=str(error.get("code") or "workflow_node_failed"),
                    detail={"node_id": node_id, "child_run_id": child_run_id},
                )
            node_output = child.result.workflow_output
            try:
                validate_value(
                    node_output,
                    agent["execution"]["outputSchema"],
                    label=f"Node {node_id} output",
                )
            except WorkflowError as exc:
                raise RunExecutionError(str(exc), code=exc.code, detail=exc.detail) from exc
            node_outputs[node_id] = node_output
            node_result = {
                "node_id": node_id,
                "agent_id": agent_id,
                "run_id": child_run_id,
                "status": child.status.value,
                "input": node_input,
                "output": node_output,
                "completeness": child.result.completeness.model_dump(mode="json"),
            }
            result.node_results.append(node_result)
            result.evidence.extend(
                [{**item, "node_id": node_id, "agent_id": agent_id} for item in child.result.evidence]
            )
            result.tool_calls.extend(
                [{**item, "node_id": node_id, "agent_id": agent_id} for item in child.result.tool_calls]
            )
            result.rule_results.extend(
                [{**item, "node_id": node_id, "agent_id": agent_id} for item in child.result.rule_results]
            )
            if child.status == RunStatus.inconclusive:
                degraded = True
                self.store.append_event(
                    run_id,
                    "node_inconclusive",
                    {"node_id": node_id, "agent_id": agent_id, "run_id": child_run_id},
                )
            else:
                self.store.append_event(
                    run_id,
                    "node_completed",
                    {"node_id": node_id, "agent_id": agent_id, "run_id": child_run_id},
                )
            self.store.update_run(run_id, result_json=result)
            self._set_progress(
                run_id,
                phase="validating_evidence",
                state="active",
                current_node_id=node_id,
                completed_units=node_index + 1,
                total_units=total_nodes,
                determinate=True,
            )

        try:
            result.workflow_output = _resolve_workflow_output(
                workflow, workflow_input, node_outputs
            )
            validate_value(
                result.workflow_output,
                workflow["outputSchema"],
                label=f"Workflow {record.workflow_id} output",
            )
        except WorkflowError as exc:
            if exc.code == "workflow_output_unavailable":
                degraded = True
                result.errors.append({"code": exc.code, "message": str(exc)})
            else:
                raise RunExecutionError(str(exc), code=exc.code, detail=exc.detail) from exc
        try:
            result.integration_actions = await self._create_workflow_output_actions(
                run_id, workflow, workflow_input, result.workflow_output
            )
        except (IntegrationError, ValueError) as exc:
            raise RunExecutionError(
                str(exc),
                code=str(getattr(exc, "code", "workflow_output_action_failed")),
                detail=getattr(exc, "detail", None),
            ) from exc
        self._set_progress(
            run_id,
            phase="preparing_result",
            state="active",
            completed_units=total_nodes,
            total_units=total_nodes,
            determinate=True,
        )
        self._complete_workflow_result(run_id, result, degraded=degraded or bool(blocked_nodes))

    async def _execute_workflow_integration_inputs(
        self,
        run_id: str,
        workflow: dict[str, Any],
        supplied_input: dict[str, Any],
        result: RunResult,
    ) -> dict[str, Any]:
        if any(item.get("capability") == "mail.v1" for item in
               [*workflow.get("integrationInputs", []), *workflow.get("outputActions", [])]):
            if hasattr(self.integrations, "require_mail"):
                self.integrations.require_mail()
        effective = copy.deepcopy(supplied_input)
        for item in workflow.get("integrationInputs") or []:
            if self.integrations is None:
                raise IntegrationError(
                    "Workflow integration runtime is unavailable.",
                    code="runtime_adapter_unavailable",
                )
            _, handler = self._workflow_integration_handler(item, input_operation=True)
            target_port = str(item["targetPort"])
            if target_port in effective:
                raise IntegrationError(
                    "Runtime integration input would overwrite caller input.",
                    code="workflow_integration_input_override",
                    detail={"target_port": target_port},
                )
            self._verify_workflow_binding(item)
            arguments = _render_template(
                item.get("arguments") or {}, {"input": effective}
            )
            self.store.append_event(
                run_id,
                "integration_input_started",
                {
                    "integration_input_id": item["id"],
                    "capability": item["capability"],
                    "operation": item["operation"],
                    "binding_id": item["bindingId"],
                },
            )
            platform = item.get("integrationBackendId") == "platform-mail"
            kwargs = {}
            if platform:
                if (self.store.get_run(run_id).mode != RunMode.workflow
                        or result.workflow_revision != workflow_digest(self.store.get_workflow_snapshot(run_id))):
                    raise IntegrationError("Workflow snapshot changed.", code="mail_workflow_required")
                kwargs["approval_context"] = {"workflow_run_id": run_id}
            native_result = await self.integrations.invoke_binding(
                str(item["bindingId"]), arguments, **kwargs
            )
            normalized = handler.normalize_input(str(item["operation"]), native_result)
            if platform and item["operation"] == "read":
                body = native_result.get("body", "")
                if isinstance(body, dict):
                    body = body.get("content", "")
                if body:
                    normalized.update(content_summary=body[:500], content_digest=_stable_json_digest(body))
                    if item.get("includeBody") is True:
                        normalized["body"] = body
                    if item.get("extractPurchaseOrder") is True:
                        match = re.search(r"(?<!\d)45\d{8}(?!\d)", body)
                        if match:
                            normalized["purchase_order"] = match[0]
                            normalized["purchase_orders"] = list(dict.fromkeys(
                                re.findall(r"(?<!\d)45\d{8}(?!\d)", body)
                            ))
            if item.get("resultPointer"):
                normalized = _json_pointer(
                    normalized, str(item["resultPointer"])
                )
            effective[target_port] = normalized
            record = {
                "integration_input_id": item["id"],
                "capability": item["capability"],
                "operation": item["operation"],
                "binding_id": item["bindingId"],
                "target_port": target_port,
                "argument_digest": _stable_json_digest(arguments),
                "output": {"digest": _stable_json_digest(normalized)} if item.get("includeBody") else normalized,
            }
            result.integration_results.append(record)
            self.store.append_event(
                run_id,
                "integration_input_completed",
                {
                    key: value
                    for key, value in record.items()
                    if key != "output"
                },
            )
            self.store.update_run(run_id, result_json=result)
        return effective

    async def _create_workflow_output_actions(
        self,
        run_id: str,
        workflow: dict[str, Any],
        workflow_input: dict[str, Any],
        workflow_output: dict[str, Any],
    ) -> list[dict[str, Any]]:
        actions: list[dict[str, Any]] = []
        for item in workflow.get("outputActions") or []:
            if self.integrations is None:
                raise IntegrationError(
                    "Workflow integration runtime is unavailable.",
                    code="runtime_adapter_unavailable",
                )
            capability, handler = self._workflow_integration_handler(
                item, input_operation=False
            )
            if capability.requires_output_binding(str(item["operation"])):
                self._verify_workflow_binding(item)
            draft = _render_template(
                item.get("draftMapping") or {},
                {"input": workflow_input, "output": workflow_output},
            )
            action = handler.create_output_action(
                run_id,
                item,
                draft,
                self.integrations,
                _stable_json_digest(
                    {"run_id": run_id, "action_id": item["id"]}
                ),
            )
            if item["capability"] == "mail.v1":
                actions.append({k: action[k] for k in ("action_id", "status", "draft_digest", "action_type")})
            else:
                actions.append(action)
            self.store.append_event(
                run_id,
                "integration_action_created",
                {
                    "action_id": action["action_id"],
                    "workflow_action_id": item["id"],
                    "status": action["status"],
                    "draft_digest": action["draft_digest"],
                },
            )
        return actions

    def _workflow_integration_handler(
        self, item: dict[str, Any], *, input_operation: bool
    ) -> tuple[WorkflowIntegrationCapability, WorkflowIntegrationHandler]:
        capability_id = str(item.get("capability") or "")
        operation = str(item.get("operation") or "")
        capability = workflow_integration_capability(capability_id)
        handler = self._workflow_integration_handlers.get(capability_id)
        allowed = frozenset()
        if capability is not None:
            allowed = (
                capability.input_operations
                if input_operation
                else capability.output_operations
            )
        if handler is None or operation not in allowed:
            raise IntegrationError(
                "Workflow integration capability or operation is unavailable.",
                code="workflow_integration_operation_invalid",
            )
        return capability, handler

    def _verify_workflow_binding(self, item: dict[str, Any]) -> None:
        binding = self.integrations.state.get_binding(str(item["bindingId"]))
        connection = self.integrations.state.get_connection(
            str(item["connectionId"])
        )
        expected = {
            "capability": item["capability"],
            "operation": item["operation"],
            "connection_id": item["connectionId"],
            "backend_id": item["integrationBackendId"],
            "native_server": item["nativeServer"],
            "native_tool": item["nativeTool"],
            "schema_hash": item["schemaHash"],
        }
        actual = {
            "capability": binding["capability"],
            "operation": binding["operation"],
            "connection_id": binding["connection_id"],
            "backend_id": connection["backend_id"],
            "native_server": binding["native_server"],
            "native_tool": binding["native_tool"],
            "schema_hash": binding["schema_hash"],
        }
        if connection["backend_id"] == "platform-mail":
            from .workflow_composer import _binding_snapshot
            from .integrations import _ready
            if not (binding["enabled"] and _ready(connection) and self.integrations._supports_binding(connection)
                    and self.integrations.mail.compatible(connection, binding)):
                raise IntegrationError("Review account and permissions.", code="permission_required")
            expected["snapshot"] = item.get("bindingSnapshot")
            actual["snapshot"] = _binding_snapshot({**binding, "integration_backend_id": connection["backend_id"],
                                                    "adapter_version": binding["snapshot"]["adapter_version"]})
        if actual != expected:
            raise IntegrationError(
                "The workflow integration binding changed after publication.",
                code="tool_contract_changed",
                detail={"expected": expected, "actual": actual},
            )

    async def _execute_foreach_node(
        self,
        *,
        run_id: str,
        workflow: dict[str, Any],
        node: dict[str, Any],
        workflow_input: dict[str, Any],
        node_outputs: dict[str, dict[str, Any]],
        result: RunResult,
    ) -> tuple[dict[str, Any], bool]:
        node_id = str(node["id"])
        agent_id = str(node["agentId"])
        foreach = node["forEach"]
        collection = _resolve_workflow_source(
            foreach.get("source") or {}, workflow_input, node_outputs
        )
        if not isinstance(collection, list):
            raise RunExecutionError(
                f"Workflow foreach source for {node_id} is not an array.",
                code="workflow_contract_violation",
            )
        iteration_items = _group_iteration_items(collection, foreach.get("groupBy"))
        maximum = int(foreach.get("maxItems") or 50)
        if len(iteration_items) > maximum:
            raise RunExecutionError(
                f"Workflow foreach node {node_id} exceeds maxItems={maximum}.",
                code="workflow_foreach_limit_exceeded",
            )
        concurrency = int(foreach.get("maxConcurrency") or 4)
        semaphore = asyncio.Semaphore(concurrency)
        snapshot_loader = getattr(self.agents, "snapshot", None)
        if callable(snapshot_loader):
            agent_package = snapshot_loader(
                agent_id,
                str(node.get("agentVersion") or ""),
                str(node.get("agentDigest") or ""),
            )
        else:
            agent_package = self.agents.package(
                agent_id,
                str(node.get("agentVersion") or ""),
                str(node.get("agentDigest") or ""),
            )
        agent = agent_package["manifest"]

        async def run_item(index: int, iteration_item: Any) -> dict[str, Any]:
            async with semaphore:
                self._ensure_not_cancelled(run_id)
                self.store.append_event(
                    run_id,
                    "foreach_item_started",
                    {"node_id": node_id, "agent_id": agent_id, "iteration_index": index},
                )
                node_input = _resolve_node_input(
                    workflow,
                    node_id,
                    workflow_input,
                    node_outputs,
                    iteration_item,
                )
                node_input, defaulted_fields = _resolve_server_defaults(
                    node_input, agent["execution"]["inputSchema"]
                )
                node_input = self.normalizer.normalize_input(
                    node_input,
                    agent["execution"]["inputSchema"],
                    field_references=discover_agent_input_references(agent),
                )
                _validate_input(node_input, agent["execution"]["inputSchema"])
                if defaulted_fields:
                    self.store.append_event(
                        run_id,
                        "input_defaults_applied",
                        {
                            "scope": "workflow_iteration",
                            "node_id": node_id,
                            "iteration_index": index,
                            "fields": defaulted_fields,
                        },
                    )
                child_run_id = f"run_{uuid.uuid4().hex[:16]}"
                self.store.create_run(
                    child_run_id,
                    RunCreate(mode=RunMode.agent, agentId=agent_id, input=node_input),
                    parent_run_id=run_id,
                    node_id=node_id,
                )
                self.store.save_agent_run_snapshot(
                    child_run_id,
                    agent_package["manifest"],
                    rules_source=agent_package.get("rules_source"),
                )
                self.store.append_event(
                    child_run_id,
                    "run_queued",
                    {
                        "mode": RunMode.agent.value,
                        "parent_run_id": run_id,
                        "node_id": node_id,
                        "iteration_index": index,
                    },
                )
                try:
                    await self._execute(child_run_id)
                except Exception as exc:
                    self._finish_error(child_run_id, exc, RunStatus.failed)
                child = self.store.get_run(child_run_id)
                if child.status in {RunStatus.failed, RunStatus.cancelled} or child.result is None:
                    error = child.error or {
                        "code": "workflow_node_failed",
                        "message": f"Agent iteration {node_id}[{index}] did not return a result.",
                    }
                    if str(error.get("code") or "") in {
                        "agent_version_mismatch",
                        "write_operation_rejected",
                        "workflow_contract_violation",
                        "agent_input_invalid",
                        "mapping_failed",
                    }:
                        raise RunExecutionError(
                            str(error.get("message") or "Workflow iteration failed."),
                            code=str(error.get("code") or "workflow_node_failed"),
                            detail={"node_id": node_id, "iteration_index": index},
                        )
                    self.store.append_event(
                        run_id,
                        "foreach_item_inconclusive",
                        {"node_id": node_id, "iteration_index": index, "error": error},
                    )
                    return {
                        "iteration_index": index,
                        "run_id": child_run_id,
                        "status": "inconclusive",
                        "input": node_input,
                        "error": error,
                    }
                output = child.result.workflow_output
                validate_value(
                    output,
                    agent["execution"]["outputSchema"],
                    label=f"Node {node_id}[{index}] output",
                )
                self.store.append_event(
                    run_id,
                    "foreach_item_completed",
                    {
                        "node_id": node_id,
                        "iteration_index": index,
                        "run_id": child_run_id,
                        "status": child.status.value,
                    },
                )
                return {
                    "iteration_index": index,
                    "run_id": child_run_id,
                    "status": child.status.value,
                    "input": node_input,
                    "output": output,
                    "completeness": child.result.completeness.model_dump(mode="json"),
                    "child_result": child.result,
                }

        iterations = await asyncio.gather(
            *(run_item(index, item) for index, item in enumerate(iteration_items))
        )
        iterations.sort(key=lambda item: int(item["iteration_index"]))
        degraded = any(item.get("status") != RunStatus.completed.value for item in iterations)
        port_values: dict[str, list[Any]] = {
            str(port): []
            for port in (agent["execution"]["outputSchema"].get("properties") or {})
        }
        for iteration in iterations:
            output = iteration.get("output")
            if isinstance(output, dict):
                for port in port_values:
                    if port in output:
                        port_values[port].append(output[port])
            else:
                if "business_status" in port_values:
                    port_values["business_status"].append("inconclusive")
                for port in ("source_complete", "evidence_complete"):
                    if port in port_values:
                        port_values[port].append(False)
        child_completeness = [
            item["completeness"]
            for item in iterations
            if isinstance(item.get("completeness"), dict)
        ]
        completeness = {
            "source_complete": bool(iterations)
            and len(child_completeness) == len(iterations)
            and all(item.get("source_complete") is True for item in child_completeness),
            "business_complete": bool(iterations)
            and len(child_completeness) == len(iterations)
            and all(item.get("business_complete") is True for item in child_completeness),
            "missing_evidence": sorted(
                {
                    str(gap)
                    for item in child_completeness
                    for gap in item.get("missing_evidence") or []
                    if str(gap)
                }
                | ({"workflow_iteration_failed"} if degraded else set())
            ),
        }
        node_result = {
            "node_id": node_id,
            "agent_id": agent_id,
            "status": "inconclusive" if degraded else "completed",
            "iterations": [
                {key: value for key, value in item.items() if key != "child_result"}
                for item in iterations
            ],
            "output": port_values,
            "completeness": completeness,
        }
        result.node_results.append(node_result)
        for iteration in iterations:
            child_result = iteration.get("child_result")
            if child_result is None:
                continue
            index = int(iteration["iteration_index"])
            result.evidence.extend(
                [
                    {**item, "node_id": node_id, "agent_id": agent_id, "iteration_index": index}
                    for item in child_result.evidence
                ]
            )
            result.tool_calls.extend(
                [
                    {**item, "node_id": node_id, "agent_id": agent_id, "iteration_index": index}
                    for item in child_result.tool_calls
                ]
            )
            result.rule_results.extend(
                [
                    {**item, "node_id": node_id, "agent_id": agent_id, "iteration_index": index}
                    for item in child_result.rule_results
                ]
            )
        return port_values, degraded

    def _complete_workflow_result(
        self, run_id: str, result: RunResult, *, degraded: bool
    ) -> None:
        node_completeness = [
            item.get("completeness")
            for item in result.node_results
            if isinstance(item.get("completeness"), dict)
        ]
        source_complete = bool(node_completeness) and all(
            item.get("source_complete") is True for item in node_completeness
        )
        business_complete = bool(node_completeness) and all(
            item.get("business_complete") is True for item in node_completeness
        )
        missing = sorted(
            {
                str(gap)
                for item in node_completeness
                for gap in item.get("missing_evidence") or []
                if str(gap)
            }
        )
        output_source_flags: list[bool] = []
        output_evidence_flags: list[bool] = []
        for item in result.node_results:
            if isinstance(item.get("output"), dict):
                _collect_workflow_completeness_flags(
                    item["output"],
                    output_source_flags,
                    output_evidence_flags,
                )
        if any(value is False for value in output_source_flags):
            source_complete = False
            missing.append("workflow_node_source_incomplete")
        if any(value is False for value in output_evidence_flags):
            business_complete = False
            missing.append("workflow_node_evidence_incomplete")
        if any(item.get("status") == "skipped" for item in result.node_results):
            missing.append("workflow_node_skipped")
            source_complete = False
            business_complete = False
            if "source_complete" in result.workflow_output:
                result.workflow_output["source_complete"] = False
            if "evidence_complete" in result.workflow_output:
                result.workflow_output["evidence_complete"] = False
        result.completeness = Completeness(
            source_complete=source_complete,
            business_complete=business_complete and not degraded,
            reason=(
                "All workflow nodes completed with complete source and business evidence."
                if source_complete and business_complete and not degraded
                else "At least one workflow node is inconclusive, skipped, bounded, or incomplete."
            ),
            missing_evidence=sorted(set(missing)),
        )
        result.summary = {
            "zh": "工作流已完成。" if not degraded else "工作流已完成，但存在未确认或范围受限的结果。",
            "en": "Workflow completed." if not degraded else "Workflow completed with inconclusive or bounded results.",
        }
        result.workflow_presentation = compose_workflow_presentation(result)
        if result.workflow_presentation:
            result.summary = dict(result.workflow_presentation["title"])
        result.completed_at = utc_now()
        result.artifacts = self._write_artifacts(result)
        status = (
            RunStatus.completed
            if source_complete and business_complete and not degraded
            else RunStatus.inconclusive
        )
        self._set_progress(
            run_id,
            phase="preparing_result",
            state=status.value,
            completed_units=max(1, len(result.node_results)),
            total_units=max(1, len(result.node_results)),
            determinate=True,
        )
        self.store.update_run(
            run_id,
            status=status,
            result_json=result,
            completed_at=result.completed_at,
            error_json=None,
        )
        self.store.append_event(
            run_id,
            "workflow_completed" if status == RunStatus.completed else "workflow_inconclusive",
            {"status": status.value, "completeness": result.completeness.model_dump()},
        )

    async def _execute_free_query(self, run_id: str) -> None:
        record = self.store.get_run(run_id)
        self._require_harness_history(record)
        # A queue wait is a new safety boundary, not a reusable submit receipt.
        callback = getattr(self.planner, 'prepare_admission', None)
        if record.runtime and record.runtime.provider_id == 'codex' and callable(callback):
            from .runtime_admission import prepare, RuntimeAdmissionRequest
            frozen = self._future_runtime_binding(record)
            checked = await prepare(self.planner, RuntimeAdmissionRequest(
                provider_id='codex', snapshot=frozen, operation='free_query'))
            for key in ('provider_id', 'model', 'version', 'cli_version', 'reasoning_effort', 'authentication_binding_revision'):
                if frozen.get(key) != checked.get(key):
                    raise RunExecutionError('The frozen Runtime binding is no longer current.', code='runtime_binding_changed')
            if self.store.get_run(run_id).cancel_requested:
                return
        if (record.runtime.provider_id if record.runtime else "codex") == "codex":
            check = getattr(self.planner, "require_harness_available", None)
            if callable(check):
                check()
        iteration = self.store.get_free_query_iteration_by_run(run_id)
        if iteration and iteration.get("execution_action") == "reinterpret":
            await self._execute_free_query_reinterpret(run_id, iteration)
            return
        provider_id = record.runtime.provider_id if record.runtime else "codex"
        model_id = record.runtime.model if record.runtime else None
        pin = getattr(self.planner, "pin", None)
        context = pin(provider_id, model_id, self._future_runtime_binding(record).get("reasoning_effort")) if callable(pin) else nullcontext()
        if provider_id == "workbuddy" or "authentication_binding_revision" in self._future_runtime_binding(record):
            context = self.planner.pin_snapshot(self._future_runtime_binding(record))
        bind_events = getattr(self.planner, "bind_events", None)
        # Resolving an event sink selects a Provider too. Enter the saved
        # Runtime binding first; never consult another/global default here.
        with context:
            event_context = (
                bind_events(
                    lambda event_type, data: self.store.append_event(
                        run_id, event_type, data
                    )
                )
                if callable(bind_events)
                else nullcontext()
            )
            with event_context:
                if provider_id == "workbuddy":
                    if not getattr(self, "workbuddy_harness", None):
                        raise RunExecutionError("WorkBuddy harness is unavailable.", code="runtime_operation_unavailable")
                    with self.planner.pin_snapshot(self._future_runtime_binding(record)):
                        await self._execute_workbuddy_harness(run_id)
                    return
                if (
                    provider_id == "codex"
                    and self.harness is not None
                    and self.settings.free_query_runtime == "harness"
                ):
                    await self._execute_free_query_harness(run_id)
                    return
                raise RunExecutionError("The query Harness is unavailable; check the local Runtime configuration.",
                                        code="runtime_harness_unavailable")

    def _query_flow(self, record, snapshot=None):
        from .runtime_query_history import query_flow
        return query_flow(record, self.store.events_after(record.run_id), snapshot)

    def _require_harness_history(self, record, snapshot=None):
        flow = self._query_flow(record, snapshot)
        if flow != "harness":
            raise RunExecutionError("This historical query cannot be resumed; start a new Harness query.",
                code="runtime_operation_retired" if flow == "planner_legacy" else "runtime_query_history_unknown")

    async def _execute_free_query_reinterpret(
        self, run_id: str, iteration: dict[str, Any]
    ) -> None:
        record = self.store.get_run(run_id)
        source_run_id = str(iteration.get("source_run_id") or "")
        if not source_run_id:
            raise RunExecutionError(
                "Presentation revision has no source run.",
                code="free_query_evidence_lineage_missing",
            )
        source = self.store.get_run(source_run_id)
        recovery = (iteration.get('decision') or {}).get('_recovery')
        if recovery:
            session=self.store.get_free_query_session(iteration['session_id'])
            source=self._free_query_recovery_source(session,recovery['iteration'],recovery['kind'])
            if _stable_digest(source.result.model_dump(mode='json')) != recovery['context_digest']:
                raise RunExecutionError('Recovery context changed before dispatch.',code='free_query_recovery_context_changed')
        if source.result is None or source.result.presentation is None:
            raise RunExecutionError(
                "The previous validated presentation is unavailable.",
                code="free_query_evidence_lineage_missing",
            )
        links = self.store.list_free_query_evidence_links(run_id)
        alias_by_source = {
            item["source_evidence_ref"]: item["evidence_ref"] for item in links
        }
        if not alias_by_source:
            raise RunExecutionError(
                "No validated evidence can be reused for this correction.",
                code="free_query_evidence_lineage_missing",
            )
        aliased_presentation = _replace_evidence_refs(
            source.result.presentation.model_dump(mode="json"), alias_by_source
        )
        provider_id = record.runtime.provider_id if record.runtime else "codex"
        presentation_reviser = getattr(self.planner, "revise_free_query_presentation", None)
        supports = getattr(self.planner, "supports", None)
        if (
            provider_id not in {"codex", "workbuddy"}
            or not callable(presentation_reviser)
            or (callable(supports) and not supports("revise_free_query_presentation"))
        ):
            raise RunExecutionError(
                "The selected Agent Runtime cannot revise a validated presentation.",
                code="runtime_feedback_not_supported",
            )
        self.store.update_run(run_id, status=RunStatus.planning)
        self._set_progress(
            run_id, phase="preparing_result", state="active", determinate=False
        )
        self.store.append_event(
            run_id,
            "feedback_reinterpretation_started",
            {"source_run_id": source_run_id, "sap_get_count": 0},
        )
        execution_context = None
        if recovery:
            execution_context = self._continuation_execution_context(self.store.get_run(run_id),source,recovery)
            self.store.update_harness_state(run_id,{'execution_context_version':2})
        phase = 'runtime_binding'
        try:
            pin = getattr(self.planner, "pin", None)
            model_id = record.runtime.model if record.runtime else None
            binding = self._future_runtime_binding(record)
            if provider_id == "workbuddy" or "authentication_binding_revision" in binding:
                context = self.planner.pin_snapshot(binding)
            else:
                context = pin(provider_id, model_id, binding.get("reasoning_effort")) if callable(pin) else nullcontext()
            with context:
                phase = 'runtime_invocation'
                bind_events = getattr(self.planner,'bind_events',None)
                events = bind_events(lambda name,data:self.store.append_event(run_id,name,data)) if callable(bind_events) else nullcontext()
                with events:
                    revised = await presentation_reviser(
                    thread_id=None if recovery else str(record.thread_id or source.thread_id or ""),
                    query=str(record.query or source.query or ""),
                    feedback=str(iteration.get("feedback") or ""),
                    previous_presentation=aliased_presentation,
                    allowed_evidence_refs=sorted(alias_by_source.values()),
                    completeness=source.result.completeness.model_dump(mode="json"),
                    rule_results=source.result.rule_results,
                    **({'recovery':True, 'execution_context':execution_context} if recovery else {}),
                    )
        except Exception as exc:
            from .runtime_diagnostics import safe_stage_diagnostic, _STAGE_CODES
            codes = _STAGE_CODES | {
                'runtime_authentication_binding_changed', 'runtime_authentication_binding_invalid',
                'runtime_authentication_check_required', 'runtime_authentication_check_failed',
                'runtime_authentication_operation_active', 'runtime_authentication_state_invalid',
                'workbuddy_service_site_changed', 'workbuddy_sdk_integration_required',
                'workbuddy_sdk_operation_not_certified', 'workbuddy_environment_digest_mismatch',
                'workbuddy_model_identity_changed', 'runtime_model_check_required',
                'workbuddy_cleanup_pending', 'runtime_disabled', 'runtime_not_selectable',
                'workbuddy_reservation_owner_mismatch', 'runtime_execution_owner_mismatch',
                'runtime_execution_owner_expired',
            }
            chain, current, seen = [], exc, set()
            cleanup_confirmed, cleanup_failed = phase == 'runtime_binding', False
            while current is not None and id(current) not in seen and len(chain) < 4:
                seen.add(id(current))
                code = getattr(current, 'code', None)
                observed = getattr(current, 'detail', None)
                if isinstance(observed, dict):
                    cleanup_confirmed = cleanup_confirmed or observed.get('cleanup_complete') is True
                    cleanup_failed = cleanup_failed or bool(observed.get('cleanup_failure_code'))
                cleanup_failed = cleanup_failed or code == 'runtime_cleanup_incomplete'
                kind = type(current).__name__
                chain.append({'code': code if isinstance(code, str) and code in codes else 'runtime_execution_failed',
                              'error_class': kind if kind in {
                                  'TypeError', 'ValueError', 'KeyError', 'AttributeError', 'TimeoutError',
                                  'PermissionError', 'RuntimeContractError', 'WorkBuddyError',
                                  'WorkBuddyRuntimeError', 'SDKManagerError', 'RuntimeUnavailableError',
                              } else 'unknown'})
                current = current.__cause__
            raw_detail = getattr(exc, 'detail', None)
            detail = safe_stage_diagnostic(
                {**(raw_detail if isinstance(raw_detail, dict) else {}), 'failure_code':chain[0]['code']},
                schema={}, operation='revise_free_query_presentation', phase=phase)
            detail.update(cause_code=next((item['code'] for item in chain if item['code'] != 'runtime_execution_failed'),
                                         'runtime_execution_failed'), causes=chain, automatic_retry=False)
            detail['cleanup_complete'] = bool(cleanup_confirmed and not cleanup_failed)
            frames, tb = [], exc.__traceback__
            while tb is not None:
                path = Path(tb.tb_frame.f_code.co_filename)
                if path.resolve().is_relative_to(Path(__file__).resolve().parent):
                    frames.append({'module':path.name, 'function':tb.tb_frame.f_code.co_name,
                                   'line':tb.tb_lineno})
                tb = tb.tb_next
            detail['platform_frames'] = frames[-8:]
            detail['exception_sha256'] = hashlib.sha256(str(exc).encode('utf-8',errors='replace')).hexdigest()
            try:
                self.store.append_event(run_id, 'feedback_reinterpretation_failed', detail)
            except Exception:
                detail['failure_event_delivery_failed'] = True
            raise RunExecutionError(
                "Agent Runtime could not revise the validated presentation.",
                code="free_query_presentation_revision_failed",
                detail=detail,
            ) from exc
        # A resumed Runtime thread may copy a source evidence reference from an
        # earlier turn even though the current prompt contains only aliases.  It
        # is safe to canonicalize references that are already part of this
        # iteration's lineage; references outside both sets remain rejected.
        revised_presentation = _replace_evidence_refs(
            copy.deepcopy(revised.get("presentation")), alias_by_source
        )
        presentation = RunPresentation.model_validate(revised_presentation)
        referenced = _presentation_evidence_refs(presentation.model_dump(mode="json"))
        unknown = referenced.difference(alias_by_source.values())
        if unknown:
            raise RunExecutionError(
                "The revised presentation referenced evidence outside this session.",
                code="free_query_evidence_reference_rejected",
            )
        result = RunResult(
            run_id=run_id,
            mode=RunMode.free_query,
            query=record.query,
            plan={
                "kind": "free_query_evidence_reinterpretation",
                "source_run_id": source_run_id,
                "source_plan": source.plan,
            },
            steps=[
                {
                    "step_id": "reuse_validated_evidence",
                    "executor": "platform",
                    "operation": "reuse_session_evidence",
                    "status": "completed",
                }
            ],
            tool_calls=[],
            evidence=[
                {
                    "evidence_ref": item["evidence_ref"],
                    "source": "free_query_session_evidence",
                    "source_run_id": item["source_run_id"],
                    "source_evidence_ref": item["source_evidence_ref"],
                    "source_complete": source.result.completeness.source_complete,
                }
                for item in links
            ],
            rule_results=copy.deepcopy(source.result.rule_results),
            summary={
                "zh": str((revised.get("summary") or {}).get("zh") or ""),
                "en": str((revised.get("summary") or {}).get("en") or ""),
            },
            presentation=presentation,
            errors=copy.deepcopy(source.result.errors),
            thread_id=revised.get('thread_id') if recovery else record.thread_id or source.thread_id,
            runtime=record.runtime,
            started_at=record.started_at,
        )
        # Reinterpretation preserves the exact evidence completeness. The ordinary
        # completeness collector cannot dereference cross-run aliases, so finalize
        # this result explicitly without weakening the source assertions.
        result.completeness = source.result.completeness.model_copy(deep=True)
        if recovery:
            # Recovery is analysis, not a new SAP/business verification PASS.
            result.completeness.business_complete=False
            result.completeness.missing_evidence=list(dict.fromkeys([*result.completeness.missing_evidence,'recovery_analysis_only']))
            result.presentation.validation_ref=None
            if result.presentation.financial_verification != 'not_requested':
                result.presentation.financial_verification='unverified'
            if self.store.get_run(run_id).cancel_requested:
                raise asyncio.CancelledError()
            if not result.thread_id:
                raise RunExecutionError('The new analysis thread was not confirmed.',code='free_query_recovery_context_unavailable')
            self.store.update_run(run_id,thread_id=result.thread_id)
        result.completed_at = utc_now()
        result.artifacts = self._write_artifacts(result)
        status = RunStatus.inconclusive if recovery else source.status
        self._set_progress(
            run_id,
            phase="preparing_result",
            state=status.value,
            completed_units=1,
            total_units=1,
            determinate=True,
        )
        self.store.update_run(
            run_id,
            status=status,
            plan_json=result.plan,
            result_json=result,
            completed_at=result.completed_at,
            error_json=None,
        )
        self.store.append_event(
            run_id,
            "run_completed" if status == RunStatus.completed else "run_inconclusive",
            {
                "status": status.value,
                "evidence_reused": True,
                "sap_get_count": 0,
                "completeness": result.completeness.model_dump(mode="json"),
            },
        )
        self._sync_free_query_iteration(run_id, status=status)

    async def _execute_free_query_harness(self, run_id: str) -> None:
        record = self.store.get_run(run_id)
        query = str(record.query or "").strip()
        harness_query = query
        if record.agent_id:
            try:
                guided_agent = self.agents.get(str(record.agent_id))
            except (KeyError, PluginError) as exc:
                raise RunExecutionError(
                    f"Guided Agent context is unavailable: {record.agent_id}",
                    code="guided_agent_not_found",
                ) from exc
            harness_query = _guided_agent_question(guided_agent, query)
        self.store.update_run(run_id, status=RunStatus.planning)
        self._set_progress(run_id, phase="preparing", state="active", determinate=False)
        self.store.append_event(
            run_id,
            "planning_started",
            {"query": query, "agent_id": record.agent_id, "runtime": "codex_app_server"},
        )
        outcome = await self.harness.run(
            run_id,
            harness_query,
            record.thread_id,
            record.runtime.model if record.runtime else None,
            reasoning_effort=self._future_runtime_binding(record).get("reasoning_effort"),
        )
        if self.store.get_run(run_id).cancel_requested:
            return
        self.store.update_run(run_id, thread_id=outcome.thread_id)
        if outcome.status == "waiting_input":
            question = outcome.clarification_question or "请补充完成查询所必需的信息。"
            input_control = self.store.get_harness_state(run_id).get("input_control") or {}
            input_detail = {
                **({"input_kind": outcome.input_kind, "field": outcome.input_field} if outcome.input_kind and outcome.input_field else {}),
                **({"input_request_id": input_control["id"]} if input_control.get("status") == "waiting" else {}),
            } or None
            self.store.update_run(
                run_id,
                status=RunStatus.waiting_input,
                error_json={
                    "code": "clarification_required",
                    "message": question,
                    "detail": input_detail,
                },
            )
            self._set_progress(
                run_id, phase="preparing", state="waiting_input", determinate=False,
                elapsed_seconds=outcome.elapsed_seconds,
                hard_limit_seconds=outcome.hard_limit_seconds or self.settings.free_query_run_seconds,
            )
            self.store.append_event(
                run_id,
                "waiting_input",
                {
                    "question": question,
                    "runtime": "codex_app_server",
                    **(input_detail or {}),
                },
            )
            session = self.store.get_free_query_session_by_run(run_id)
            if session is not None:
                self.store.update_free_query_session(
                    session["session_id"], thread_id=outcome.thread_id, status="waiting_input"
                )
            return
        if outcome.stop_reason == "interrupted" and self.store.get_run(run_id).cancel_requested:
            self._finish_cancelled(run_id)
            return
        plan = {
            "kind": "sap_business_agents_harness",
            "runtime": "codex_app_server",
            "steps": outcome.executed_plans,
        }
        result = RunResult(
            run_id=run_id,
            mode=RunMode.free_query,
            agent_id=record.agent_id,
            query=query,
            plan=plan,
            steps=[
                {
                    "step_id": call["call_id"],
                    "executor": "codex_harness",
                    "operation": call["tool"],
                    "status": call["status"],
                }
                for call in outcome.tool_calls
            ],
            tool_calls=outcome.tool_calls,
            evidence=outcome.evidence,
            rule_results=[
                {
                    "rule_id": "harness_evidence_contract",
                    "business_complete": outcome.business_complete,
                    "missing_evidence": outcome.missing_evidence,
                    "evidence_refs": outcome.evidence_refs,
                },
                *outcome.verified_rule_results,
            ],
            summary=outcome.summary,
            presentation=outcome.presentation,
            verification=getattr(outcome.presentation, 'verification', None),
            acceptance_projection=outcome.acceptance_projection,
            errors=outcome_errors(outcome),
            thread_id=outcome.thread_id,
            harness=HarnessResult(
                diagnostics=run_diagnostics(self.store, run_id),
                thread_id=outcome.thread_id,
                turn_count=outcome.turn_count,
                tool_call_count=len(outcome.tool_calls),
                budgeted_tool_call_count=outcome.budgeted_tool_call_count,
                web_search_count=outcome.web_search_count,
                discovered_tool_count=outcome.discovered_tool_count,
                activated_tool_count=outcome.activated_tool_count,
                stop_reason=outcome.stop_reason,
                limits=HarnessLimits(
                    tool_calls=HarnessLimitUsage(
                        limit=self.settings.max_tool_calls,
                        used=outcome.budgeted_tool_call_count,
                        reached=outcome.limit_kind == "tool_calls",
                    ),
                    turns=HarnessLimitUsage(
                        limit=self.settings.max_harness_turns,
                        used=outcome.turn_count,
                        reached=outcome.limit_kind == "turns",
                    ),
                    runtime_seconds=HarnessLimitUsage(
                        limit=outcome.hard_limit_seconds or self.settings.free_query_run_seconds,
                        used=outcome.elapsed_seconds,
                        reached=outcome.limit_kind == "runtime_seconds",
                    ),
                    reached_kind=outcome.limit_kind,
                    hard_limit_seconds=(
                        outcome.hard_limit_seconds
                        or self.settings.free_query_run_seconds
                    ),
                    query_seconds_granted=outcome.query_seconds_granted,
                    finalization_seconds_reserved=outcome.finalization_seconds_reserved,
                    extension_count=outcome.extension_count,
                    extension_reasons=outcome.extension_reasons,
                    deadline_phase=outcome.deadline_phase,
                    elapsed_seconds=outcome.elapsed_seconds,
                ),
            ),
            started_at=record.started_at,
        )
        self.store.update_run(run_id, status=RunStatus.running, plan_json=plan)
        self.store.append_event(
            run_id,
            "harness_completed",
            {
                "thread_id": outcome.thread_id,
                "turn_count": outcome.turn_count,
                "tool_call_count": len(outcome.tool_calls),
                "web_search_count": outcome.web_search_count,
                "stop_reason": outcome.stop_reason,
            },
        )
        self.store.set_progress(
            run_id,
            phase="preparing_result",
            state="active",
            determinate=False,
            elapsed_seconds=outcome.elapsed_seconds,
            hard_limit_seconds=(
                outcome.hard_limit_seconds or self.settings.free_query_run_seconds
            ),
            deadline_phase="completed",
            extension_count=outcome.extension_count,
        )
        self._complete_result(run_id, result)

    async def _execute_workbuddy_harness(self, run_id: str) -> None:
        record = self.store.get_run(run_id)
        query = str(record.query or "").strip()
        harness_query = query
        if record.agent_id:
            try:
                guided_agent = self.agents.get(str(record.agent_id))
            except (KeyError, PluginError) as exc:
                raise RunExecutionError(
                    f"Guided Agent context is unavailable: {record.agent_id}",
                    code="guided_agent_not_found",
                ) from exc
            harness_query = _guided_agent_question(guided_agent, query)
        self.store.update_run(run_id, status=RunStatus.planning)
        self._set_progress(run_id, phase="preparing", state="active", determinate=False)
        self.store.append_event(
            run_id,
            "planning_started",
            {"query": query, "agent_id": record.agent_id, "runtime": "workbuddy_worker"},
        )
        outcome = await self.workbuddy_harness.run(
            run_id,
            harness_query,
            record.thread_id,
            record.runtime.model if record.runtime else None,
            reasoning_effort=self._future_runtime_binding(record).get("reasoning_effort"),
        )
        if self.store.get_run(run_id).cancel_requested:
            return
        self.store.update_run(run_id, thread_id=outcome.thread_id)
        if outcome.status == "waiting_input":
            question = outcome.clarification_question or "请补充完成查询所必需的信息。"
            input_control = self.store.get_harness_state(run_id).get("input_control") or {}
            input_detail = {
                **({"input_kind": outcome.input_kind, "field": outcome.input_field} if outcome.input_kind and outcome.input_field else {}),
                **({"input_request_id": input_control["id"]} if input_control.get("status") == "waiting" else {}),
            } or None
            self.store.update_run(
                run_id,
                status=RunStatus.waiting_input,
                error_json={
                    "code": "clarification_required",
                    "message": question,
                    "detail": input_detail,
                },
            )
            self._set_progress(
                run_id, phase="preparing", state="waiting_input", determinate=False,
                elapsed_seconds=outcome.elapsed_seconds,
                hard_limit_seconds=outcome.hard_limit_seconds or self.settings.free_query_run_seconds,
            )
            self.store.append_event(
                run_id,
                "waiting_input",
                {
                    "question": question,
                    "runtime": "workbuddy_worker",
                    **(input_detail or {}),
                },
            )
            session = self.store.get_free_query_session_by_run(run_id)
            if session is not None:
                self.store.update_free_query_session(
                    session["session_id"], thread_id=outcome.thread_id, status="waiting_input"
                )
            return
        if outcome.stop_reason == "interrupted" and self.store.get_run(run_id).cancel_requested:
            self._finish_cancelled(run_id)
            return
        plan = {
            "kind": "sap_business_agents_harness",
            "runtime": "workbuddy_worker",
            "steps": outcome.executed_plans,
        }
        result = RunResult(
            run_id=run_id,
            mode=RunMode.free_query,
            agent_id=record.agent_id,
            query=query,
            plan=plan,
            steps=[
                {
                    "step_id": call["call_id"],
                    "executor": "workbuddy_harness",
                    "operation": call["tool"],
                    "status": call["status"],
                }
                for call in outcome.tool_calls
            ],
            tool_calls=outcome.tool_calls,
            evidence=outcome.evidence,
            rule_results=[
                {
                    "rule_id": "harness_evidence_contract",
                    "business_complete": outcome.business_complete,
                    "missing_evidence": outcome.missing_evidence,
                    "evidence_refs": outcome.evidence_refs,
                },
                *outcome.verified_rule_results,
            ],
            summary=outcome.summary,
            presentation=outcome.presentation,
            verification=getattr(outcome.presentation, 'verification', None),
            acceptance_projection=outcome.acceptance_projection,
            errors=outcome_errors(outcome),
            thread_id=outcome.thread_id,
            harness=HarnessResult(
                runtime="workbuddy_worker",
                diagnostics=run_diagnostics(self.store, run_id),
                thread_id=outcome.thread_id,
                turn_count=outcome.turn_count,
                tool_call_count=len(outcome.tool_calls),
                budgeted_tool_call_count=outcome.budgeted_tool_call_count,
                web_search_count=outcome.web_search_count,
                discovered_tool_count=outcome.discovered_tool_count,
                activated_tool_count=outcome.activated_tool_count,
                stop_reason=outcome.stop_reason,
                limits=HarnessLimits(
                    tool_calls=HarnessLimitUsage(
                        limit=self.settings.max_tool_calls,
                        used=outcome.budgeted_tool_call_count,
                        reached=outcome.limit_kind == "tool_calls",
                    ),
                    turns=HarnessLimitUsage(
                        limit=self.settings.max_harness_turns,
                        used=outcome.turn_count,
                        reached=outcome.limit_kind == "turns",
                    ),
                    runtime_seconds=HarnessLimitUsage(
                        limit=outcome.hard_limit_seconds or self.settings.free_query_run_seconds,
                        used=outcome.elapsed_seconds,
                        reached=outcome.limit_kind == "runtime_seconds",
                    ),
                    reached_kind=outcome.limit_kind,
                    hard_limit_seconds=(
                        outcome.hard_limit_seconds
                        or self.settings.free_query_run_seconds
                    ),
                    query_seconds_granted=outcome.query_seconds_granted,
                    finalization_seconds_reserved=outcome.finalization_seconds_reserved,
                    extension_count=outcome.extension_count,
                    extension_reasons=outcome.extension_reasons,
                    deadline_phase=outcome.deadline_phase,
                    elapsed_seconds=outcome.elapsed_seconds,
                ),
            ),
            started_at=record.started_at,
        )
        self.store.update_run(run_id, status=RunStatus.running, plan_json=plan)
        self.store.append_event(
            run_id,
            "harness_completed",
            {
                "thread_id": outcome.thread_id,
                "turn_count": outcome.turn_count,
                "tool_call_count": len(outcome.tool_calls),
                "web_search_count": outcome.web_search_count,
                "stop_reason": outcome.stop_reason,
            },
        )
        self.store.set_progress(
            run_id,
            phase="preparing_result",
            state="active",
            determinate=False,
            elapsed_seconds=outcome.elapsed_seconds,
            hard_limit_seconds=(
                outcome.hard_limit_seconds or self.settings.free_query_run_seconds
            ),
            deadline_phase="completed",
            extension_count=outcome.extension_count,
        )
        self._complete_result(run_id, result)


    def _complete_result(
        self,
        run_id: str,
        result: RunResult,
        *,
        output_schema: dict[str, Any] | None = None,
    ) -> None:
        if self.store.get_run(run_id).cancel_requested:
            return
        if result.runtime is None:
            result.runtime = self.store.get_run(run_id).runtime
        completeness_evidence, evidence_scope = _completeness_evidence_scope(result)
        flags = rules._collect_source_complete(completeness_evidence)
        evidence_source_complete = (
            bool(flags)
            and all(flags)
            and evidence_scope["missing_reference_count"] == 0
        )
        explicit_top_bounds = (
            _count_free_query_top_bounds(result.plan)
            if result.mode == RunMode.free_query and isinstance(result.plan, dict)
            else 0
        )
        source_complete = evidence_source_complete and explicit_top_bounds == 0
        if explicit_top_bounds:
            completeness_reason = (
                f"Free-query plan contains {explicit_top_bounds} explicit top bound(s); "
                "bounded evidence cannot establish source completeness even when the SAP Provider "
                "reports no next page."
            )
        elif source_complete and evidence_scope["final_report_scoped"]:
            completeness_reason = (
                "All final-report evidence sources report source_complete=true."
            )
            audit_only_count = evidence_scope["audit_only_count"]
            if audit_only_count:
                completeness_reason += (
                    f" {audit_only_count} non-final diagnostic evidence source(s) remain "
                    "available in the audit log and do not affect the final report scope."
                )
        elif source_complete:
            completeness_reason = "All SAP evidence sources report source_complete=true."
        elif evidence_scope["missing_reference_count"]:
            completeness_reason = (
                "At least one final-report evidence reference is unavailable; source "
                "completeness cannot be established."
            )
        elif evidence_scope["final_report_scoped"]:
            completeness_reason = (
                "At least one final-report evidence source is bounded, incomplete, or "
                "lacks a completeness assertion."
            )
        else:
            completeness_reason = (
                "At least one evidence source is bounded, incomplete, or lacks a "
                "completeness assertion."
            )
        missing_evidence = sorted(
            {
                str(item)
                for rule_result in result.rule_results
                if isinstance(rule_result, dict)
                for item in rule_result.get("missing_evidence") or []
                if str(item)
            }
        )
        conclusive_rules = [
            item
            for item in result.rule_results
            if isinstance(item, dict) and item.get("rule_id") != "evidence_completeness"
        ]
        # ``business_complete`` means that the evidence contract needed for a
        # conclusion is covered.  It does not mean that the business process itself
        # is finished: a fully evidenced blocked or partial P2P/O2C process is still
        # a valid completed query.  Legacy and free-query rules remain conclusive
        # unless they explicitly declare otherwise.
        business_complete = all(
            item.get("business_complete", True) is not False
            for item in conclusive_rules
        )
        if result.mode == RunMode.agent:
            from .deterministic_result import completion
            declared = completion(result.workflow_output, *conclusive_rules)
            source_complete = source_complete and declared["source_complete"] is not False
            business_complete = business_complete and declared["business_complete"] is not False
            missing_evidence = sorted(set(missing_evidence + declared["missing_evidence"]))
            if not business_complete and not missing_evidence:
                missing_evidence.append("deterministic_business_evidence_incomplete")
            from .deterministic_evidence import legacy_case_refs, owned_reads, verify_references
            try:
                reads = owned_reads(result.evidence, run_id=run_id)
                owned = set(reads)
                definition_refs = set()
                from . import business_definitions
                snapshot = self.store.get_agent_run_snapshot(run_id)
                required = business_definitions.requirements(snapshot["manifest"])
                if required:
                    state = self.store.get_harness_state(run_id)
                    frozen = state.get("business_definition_catalog")
                    if frozen != business_definitions.catalog():
                        raise ValueError("business_definition_binding_changed")
                    saved_proofs = state.get("business_definition_proofs") or {}
                    if not saved_proofs:
                        raise ValueError("business_definition_proofs_missing")
                    for proofs in saved_proofs.values():
                        business_definitions.verify_saved(proofs, owned=reads, run_id=run_id, required=required,
                            frozen=frozen, system_context=business_definitions.context_digest(self.settings))
                        business_definitions.verify_completion({"workflow_output": result.workflow_output}, proofs, required)
                        owned.update(p["evidence_ref"] for p in proofs)
                        definition_refs.update(p["evidence_ref"] for p in proofs)
                if owned:
                    verify_references(result.workflow_output, owned, case_refs=legacy_case_refs(reads), definition_refs=definition_refs)
                    verify_references(conclusive_rules, owned, case_refs=legacy_case_refs(reads), definition_refs=definition_refs)
            except ValueError as exc:
                raise RunExecutionError(str(exc), code=str(exc)) from exc
        if missing_evidence:
            completeness_reason += " Missing required business evidence: " + ", ".join(
                missing_evidence
            ) + "."
        result.completeness = Completeness(
            source_complete=source_complete,
            business_complete=business_complete,
            reason=completeness_reason,
            missing_evidence=missing_evidence,
        )
        if result.presentation is None:
            result.presentation = _default_presentation(result, output_schema=output_schema)
        result.completed_at = utc_now()
        result.artifacts = self._write_artifacts(result)
        status = (
            RunStatus.completed
            if source_complete and business_complete
            else RunStatus.inconclusive
        )
        current_progress = self.store.get_run(run_id).progress
        self._set_progress(
            run_id,
            phase="preparing_result",
            state=status.value,
            completed_units=(
                current_progress.total_units
                if current_progress.determinate and current_progress.total_units is not None
                else current_progress.completed_units
            ),
            total_units=current_progress.total_units,
            determinate=current_progress.determinate,
        )
        self.store.update_run(
            run_id,
            status=status,
            result_json=result,
            completed_at=result.completed_at,
            error_json=None,
        )
        self.store.append_event(
            run_id,
            "run_completed" if status == RunStatus.completed else "run_inconclusive",
            {
                "status": status.value,
                "completeness": result.completeness.model_dump(),
                "evidence_scope": evidence_scope,
            },
        )
        self._sync_free_query_iteration(run_id, status=status)

    def _sync_free_query_iteration(self, run_id: str, *, status: RunStatus) -> None:
        item = self.store.get_free_query_iteration_by_run(run_id)
        if item is None:
            return
        record = self.store.get_run(run_id)
        result_digest = (
            _stable_digest(record.result.model_dump(mode="json")) if record.result else None
        )
        self.store.complete_free_query_iteration(
            run_id,
            thread_id=record.thread_id,
            plan_digest=_stable_digest(record.plan),
            result_digest=result_digest,
            status=(
                "cancelled"
                if status == RunStatus.cancelled
                else "reviewing"
                if status in {RunStatus.completed, RunStatus.inconclusive, RunStatus.failed}
                else "running"
            ),
        )

    def _write_artifacts(self, result: RunResult) -> list[dict[str, Any]]:
        artifact_root = (self.settings.data_root / "artifacts" / result.run_id).resolve()
        expected_root = (self.settings.data_root / "artifacts").resolve()
        if expected_root not in artifact_root.parents:
            raise RunExecutionError("Artifact path escaped the local data root.")
        artifact_root.mkdir(parents=True, exist_ok=True)
        snapshot = result.model_dump(mode="json", exclude={"artifacts"})
        (artifact_root / "result.json").write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        csv_buffer = StringIO()
        writer = csv.DictWriter(
            csv_buffer,
            fieldnames=["step_id", "source", "payload_json"],
            lineterminator="\n",
        )
        writer.writeheader()
        for item in result.evidence:
            writer.writerow(
                {
                    "step_id": item.get("step_id", ""),
                    "source": item.get("source", ""),
                    "payload_json": json.dumps(item.get("payload"), ensure_ascii=False),
                }
            )
        (artifact_root / "evidence.csv").write_text(csv_buffer.getvalue(), encoding="utf-8-sig")
        workflow_view = result.workflow_presentation or compose_workflow_presentation(result)
        business_report = _find_business_report(result.rule_results)
        report = (
            workflow_markdown_report(workflow_view)
            if workflow_view
            else _business_markdown_report(result, business_report)
        )
        (artifact_root / "report.md").write_text(report, encoding="utf-8")
        artifacts = [{"name": "report.md", "media_type": "text/markdown"}]
        if workflow_view:
            stage_csv = workflow_stages_csv(workflow_view)
            orders_csv = workflow_orders_csv(workflow_view)
            scopes_csv = workflow_ap_scopes_csv(workflow_view)
            (artifact_root / "business-stages.csv").write_text(
                stage_csv, encoding="utf-8-sig"
            )
            (artifact_root / "workflow-report.md").write_text(
                report, encoding="utf-8"
            )
            (artifact_root / "workflow-orders.csv").write_text(
                orders_csv, encoding="utf-8-sig"
            )
            (artifact_root / "workflow-ap-scopes.csv").write_text(
                scopes_csv, encoding="utf-8-sig"
            )
            artifacts.extend(
                [
                    {"name": "business-stages.csv", "media_type": "text/csv"},
                    {"name": "workflow-report.md", "media_type": "text/markdown"},
                    {"name": "workflow-orders.csv", "media_type": "text/csv"},
                    {"name": "workflow-ap-scopes.csv", "media_type": "text/csv"},
                ]
            )
        elif business_report:
            stage_buffer = StringIO()
            stage_writer = csv.DictWriter(
                stage_buffer,
                fieldnames=["stage", "status", "business_explanation"],
                lineterminator="\n",
            )
            stage_writer.writeheader()
            for stage in business_report.get("stages") or []:
                if not isinstance(stage, dict):
                    continue
                stage_writer.writerow(
                    {
                        "stage": _localized_text(stage.get("label"), "zh"),
                        "status": _localized_text(stage.get("state_label"), "zh"),
                        "business_explanation": _localized_text(stage.get("detail"), "zh"),
                    }
                )
            (artifact_root / "business-stages.csv").write_text(
                stage_buffer.getvalue(), encoding="utf-8-sig"
            )
            artifacts.append(
                {"name": "business-stages.csv", "media_type": "text/csv"}
            )
            for table in business_report.get("action_tables") or []:
                if not isinstance(table, dict):
                    continue
                artifact_name = str(table.get("artifact_name") or "").strip()
                if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}\.csv", artifact_name):
                    raise RunExecutionError("Action-table artifact name is invalid.")
                columns = [
                    column
                    for column in table.get("columns") or []
                    if isinstance(column, dict) and str(column.get("key") or "").strip()
                ]
                rows = [row for row in table.get("rows") or [] if isinstance(row, dict)]
                if not columns and rows:
                    columns = [
                        {"key": key, "label": {"zh": key, "en": key}}
                        for key in rows[0]
                    ]
                action_buffer = StringIO()
                action_writer = csv.writer(action_buffer, lineterminator="\n")
                action_writer.writerow(
                    [_localized_text(column.get("label"), "zh") for column in columns]
                )
                for row in rows:
                    action_writer.writerow(
                        [
                            _safe_business_csv_cell(
                                row.get(str(column.get("key"))),
                                str(column.get("format") or "text"),
                            )
                            for column in columns
                        ]
                    )
                (artifact_root / artifact_name).write_text(
                    action_buffer.getvalue(), encoding="utf-8-sig"
                )
                artifacts.append({"name": artifact_name, "media_type": "text/csv"})
            for artifact in business_report.get("json_artifacts") or []:
                if not isinstance(artifact, dict):
                    continue
                artifact_name = str(artifact.get("artifact_name") or "").strip()
                if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}\.json", artifact_name):
                    raise RunExecutionError("Business-report JSON artifact name is invalid.")
                (artifact_root / artifact_name).write_text(
                    json.dumps(artifact.get("payload"), ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                artifacts.append({"name": artifact_name, "media_type": "application/json"})
        artifacts.extend(
            [
                {"name": "evidence.csv", "media_type": "text/csv"},
                {"name": "result.json", "media_type": "application/json"},
            ]
        )
        return artifacts

    def _ensure_not_cancelled(self, run_id: str) -> None:
        if self.store.get_run(run_id).cancel_requested:
            self._finish_cancelled(run_id)
            raise asyncio.CancelledError()

    def _set_progress(
        self,
        run_id: str,
        *,
        phase: str,
        state: str,
        current_step_id: str | None = None,
        current_node_id: str | None = None,
        current_tool: str | None = None,
        completed_units: int | None = None,
        total_units: int | None = None,
        determinate: bool | None = None,
        elapsed_seconds: int | None = None,
        hard_limit_seconds: int | None = None,
        deadline_phase: str | None = None,
        next_deadline_at: str | None = None,
        extension_count: int | None = None,
    ) -> None:
        self.store.set_progress(
            run_id,
            phase=phase,
            state=state,
            current_step_id=current_step_id,
            current_node_id=current_node_id,
            current_tool=current_tool,
            completed_units=completed_units,
            total_units=total_units,
            determinate=determinate,
            elapsed_seconds=elapsed_seconds,
            hard_limit_seconds=hard_limit_seconds,
            deadline_phase=deadline_phase,
            next_deadline_at=next_deadline_at,
            extension_count=extension_count,
        )
        record = self.store.get_run(run_id)
        if not record.parent_run_id:
            return
        parent = self.store.get_run(record.parent_run_id)
        if parent.status in TERMINAL_STATUSES:
            return
        # A workflow remains active while its child runs. It mirrors the child's
        # real phase and tool, but keeps the parent's node-level unit counts.
        self.store.set_progress(
            record.parent_run_id,
            phase=phase,
            state="active",
            current_step_id=current_step_id,
            current_node_id=record.node_id,
            current_tool=current_tool,
            completed_units=parent.progress.completed_units,
            total_units=parent.progress.total_units,
            determinate=parent.progress.determinate,
        )

    def _finish_cancelled(self, run_id: str) -> None:
        state = self.store.get_harness_state(run_id)
        if (state.get('cancellation') or {}).get('status') in {'stopping', 'cleanup_pending'}:
            return
        if self.store.get_run(run_id).status in TERMINAL_STATUSES:
            return
        completed = utc_now()
        progress = self.store.get_run(run_id).progress
        self._set_progress(
            run_id,
            phase=progress.phase,
            state="cancelled",
            current_step_id=progress.current_step_id,
            current_node_id=progress.current_node_id,
            current_tool=progress.current_tool,
            completed_units=progress.completed_units,
            total_units=progress.total_units,
            determinate=progress.determinate,
        )
        self.store.update_run(run_id, status=RunStatus.cancelled, completed_at=completed)
        self.store.append_event(run_id, "run_cancelled", {})
        self._sync_free_query_iteration(run_id, status=RunStatus.cancelled)

    def _finish_error(self, run_id: str, exc: Exception, status: RunStatus) -> None:
        if self.store.get_run(run_id).cancel_requested:
            return
        if isinstance(exc, asyncio.CancelledError):
            return
        error = _error_payload(exc)
        completed = utc_now()
        try:
            progress = self.store.get_run(run_id).progress
            self._set_progress(
                run_id,
                phase=progress.phase,
                state="inconclusive" if status == RunStatus.inconclusive else "failed",
                current_step_id=progress.current_step_id,
                current_node_id=progress.current_node_id,
                current_tool=progress.current_tool,
                completed_units=progress.completed_units,
                total_units=progress.total_units,
                determinate=progress.determinate,
            )
            self.store.update_run(
                run_id,
                status=status,
                error_json=error,
                completed_at=completed,
            )
            self.store.append_event(
                run_id,
                "run_inconclusive" if status == RunStatus.inconclusive else "run_failed",
                {"error": error},
            )
            self._sync_free_query_iteration(run_id, status=status)
        except KeyError:
            pass


def _stable_digest(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _normalize_feedback_decision(
    value: Any,
    feedback_type_hint: str | None,
    *,
    available_evidence_refs: set[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RunExecutionError(
            "Agent Runtime returned an invalid feedback decision.",
            code="free_query_feedback_decision_invalid",
        )
    feedback_types = {
        "scope_or_filter", "relationship", "missing_evidence", "business_rule",
        "presentation", "new_intent", "unclear",
    }
    actions = {"requery", "reinterpret", "clarify", "start_new_session"}
    feedback_type = str(value.get("feedback_type") or feedback_type_hint or "unclear")
    action = str(value.get("action") or "requery")
    if feedback_type not in feedback_types or action not in actions:
        raise RunExecutionError(
            "Agent Runtime returned an unsupported feedback decision.",
            code="free_query_feedback_decision_invalid",
        )
    # Evidence reuse is intentionally narrow. Any non-presentation correction is
    # re-queried unless the Runtime needs clarification or identifies a new intent.
    if action == "reinterpret" and feedback_type != "presentation":
        action = "requery"
    if feedback_type == "presentation" and feedback_type_hint not in {None, "presentation"}:
        action = "requery"
    clarification = str(value.get("clarification_question") or "").strip()
    if action == "clarify" and not clarification:
        clarification = "请说明希望修正的数据范围、业务关系或展示方式。"
    allowed_refs = available_evidence_refs or set()
    expectations = []
    for item in value.get("candidate_expectations") or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "not_verifiable")
        if status not in {"confirmed", "mismatch", "not_verifiable"}:
            status = "not_verifiable"
        statement = str(item.get("statement") or "").strip()
        if statement:
            refs = sorted(
                {
                    str(ref)
                    for ref in item.get("evidence_refs") or []
                    if str(ref) in allowed_refs
                }
            )
            if status in {"confirmed", "mismatch"} and not refs:
                status = "not_verifiable"
            expectations.append(
                {"statement": statement, "status": status, "evidence_refs": refs}
            )
    return {
        "feedback_type": feedback_type,
        "action": action,
        "revised_intent": str(value.get("revised_intent") or "").strip(),
        "revised_query": str(value.get("revised_query") or "").strip(),
        "required_changes": [str(item) for item in value.get("required_changes") or []],
        "preserved_scope": [str(item) for item in value.get("preserved_scope") or []],
        "candidate_expectations": expectations,
        "clarification_question": clarification,
        "reason": str(value.get("reason") or "").strip(),
    }


def _presentation_evidence_refs(value: Any) -> set[str]:
    refs: set[str] = set()
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "evidence_refs" and isinstance(child, list):
                refs.update(str(item) for item in child if str(item))
            else:
                refs.update(_presentation_evidence_refs(child))
    elif isinstance(value, list):
        for child in value:
            refs.update(_presentation_evidence_refs(child))
    return refs


def _result_evidence_refs(result: RunResult) -> set[str]:
    refs: set[str] = set()
    for index, item in enumerate(result.evidence):
        if not isinstance(item, dict):
            continue
        explicit = str(item.get("evidence_ref") or "").strip()
        if explicit:
            refs.add(explicit)
            continue
        # Older single-turn results predate evidence_ref. Give each persisted
        # evidence object a stable lineage key without copying its SAP payload.
        digest = hashlib.sha256(
            json.dumps(item, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:20]
        refs.add(f"legacy_evidence_{index + 1}_{digest}")
    if result.presentation:
        refs.update(
            _presentation_evidence_refs(result.presentation.model_dump(mode="json"))
        )
    return refs


def _replace_evidence_refs(value: Any, aliases: dict[str, str]) -> Any:
    if isinstance(value, dict):
        replaced: dict[str, Any] = {}
        for key, child in value.items():
            if key == "evidence_refs" and isinstance(child, list):
                replaced[key] = [aliases.get(str(item), str(item)) for item in child]
            else:
                replaced[key] = _replace_evidence_refs(child, aliases)
        return replaced
    if isinstance(value, list):
        return [_replace_evidence_refs(child, aliases) for child in value]
    return value


def _free_query_change_summary(
    store: RunStore, session_id: str, iteration: int
) -> dict[str, Any]:
    current_item = store.get_free_query_iteration(session_id, iteration)
    if iteration <= 1:
        return {
            "plan_changed": False,
            "result_changed": False,
            "execution_action": current_item["execution_action"],
        }
    previous_item = store.get_free_query_iteration(session_id, iteration - 1)
    if current_item.get('execution_action') == 'reinterpret' and current_item.get('source_run_id'):
        source_item=store.get_free_query_iteration_by_run(current_item['source_run_id'])
        if source_item and source_item['session_id']==session_id:
            previous_item=source_item
    current = store.get_run(current_item["run_id"])
    previous = store.get_run(previous_item["run_id"])
    current_missing = set(
        current.result.completeness.missing_evidence if current.result else []
    )
    previous_missing = set(
        previous.result.completeness.missing_evidence if previous.result else []
    )
    def canonical_refs(record):
        aliases={}
        pending=[record.run_id];seen=set()
        while pending:
            rid=pending.pop()
            if rid in seen: continue
            seen.add(rid)
            for link in store.list_free_query_evidence_links(rid):
                aliases[link['evidence_ref']]=link['source_evidence_ref']
                pending.append(link['source_run_id'])
        for ref in aliases:
            value=aliases[ref];visited={ref}
            while value in aliases and value not in visited:
                visited.add(value);value=aliases[value]
            aliases[ref]=value
        return aliases
    def business(record):
        if not record.result:return None
        aliases=canonical_refs(record)
        return {'rules':_replace_evidence_refs(record.result.rule_results,aliases),
                'sources':sorted({aliases.get(str(e.get('evidence_ref')),str(e.get('evidence_ref')))
                                  for e in record.result.evidence if e.get('evidence_ref')})}
    reuse=current_item.get('execution_action')=='reinterpret'
    return {
        "plan_changed": False if reuse else _stable_digest(current.plan) != _stable_digest(previous.plan),
        "result_changed": _stable_digest(business(current)) != _stable_digest(business(previous)),
        "lineage_changed": current_item.get('source_run_id') is not None,
        "comparison_iteration": previous_item['iteration'],
        "execution_action": current_item["execution_action"],
        "added_evidence_gaps": sorted(current_missing - previous_missing),
        "resolved_evidence_gaps": sorted(previous_missing - current_missing),
        "summary_changed": (current.result.summary if current.result else {})
        != (previous.result.summary if previous.result else {}),
    }


def _error_payload(exc: Exception) -> dict[str, Any]:
    return _redact_sensitive({
        "code": str(getattr(exc, "code", "run_failed")),
        "message": str(exc),
        "detail": getattr(exc, "detail", None),
    })


def _plugin_trace(provider: Any, capability: str, operation: str) -> dict[str, Any]:
    describe = getattr(provider, "plugin_metadata", None)
    if callable(describe):
        return dict(describe(operation))
    return {
        "plugin_id": "legacy-injected-provider",
        "plugin_version": "0.0.0",
        "capability": capability,
    }


def _resolve_server_defaults(
    value: dict[str, Any],
    schema: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    resolved = copy.deepcopy(value)
    applied: list[str] = []
    properties = schema.get("properties") or {}
    if not isinstance(properties, dict):
        return resolved, applied
    for name, property_schema in properties.items():
        if name in resolved or not isinstance(property_schema, dict):
            continue
        marker = property_schema.get("x-sapba-server-default")
        if marker == "business_date":
            resolved[name] = date.today().isoformat()
            applied.append(str(name))
            continue
        if marker is not True:
            continue
        if "default" not in property_schema:
            continue
        resolved[name] = copy.deepcopy(property_schema["default"])
        applied.append(str(name))
    return resolved, applied


def _validate_input(
    value: dict[str, Any],
    schema: dict[str, Any],
    *,
    error_code: str = "agent_input_invalid",
) -> None:
    required = schema.get("required") or []
    missing = [name for name in required if value.get(name) in (None, "")]
    if missing:
        raise InputValidationError(
            "Missing required input: " + ", ".join(missing),
            code=error_code,
            fields=[str(name) for name in missing],
            constraint="required",
        )
    dependent_required = schema.get("dependentRequired")
    if isinstance(dependent_required, dict):
        for trigger, dependencies in dependent_required.items():
            if trigger not in value or value.get(trigger) in (None, ""):
                continue
            if not isinstance(dependencies, list):
                continue
            dependent_missing = [
                str(name) for name in dependencies if value.get(str(name)) in (None, "")
            ]
            if dependent_missing:
                raise InputValidationError(
                    f"Input {trigger} requires: {', '.join(dependent_missing)}",
                    code=error_code,
                    fields=dependent_missing,
                    constraint="dependent_required",
                    detail={"trigger": str(trigger)},
                )
    properties = schema.get("properties") or {}
    unknown = sorted(set(value).difference(properties))
    if schema.get("additionalProperties") is False and unknown:
        raise InputValidationError(
            "Unknown input fields: " + ", ".join(unknown),
            code=error_code,
            fields=[str(name) for name in unknown],
            constraint="additional_properties",
        )

    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(value), key=lambda item: list(item.absolute_path))
    if errors:
        error = errors[0]
        path = [str(item) for item in error.absolute_path]
        field = path[0] if path else None
        constraint_map = {
            "minLength": "min_length",
            "maxLength": "max_length",
            "minItems": "min_items",
            "maxItems": "max_items",
            "uniqueItems": "unique_items",
            "additionalProperties": "additional_properties",
            "dependentRequired": "dependent_required",
        }
        constraint = constraint_map.get(str(error.validator), str(error.validator or "schema"))
        fields: list[str] = [field] if field else []
        if error.validator == "required":
            required_names = [str(item) for item in error.validator_value or []]
            fields = [name for name in required_names if name not in value]
            field = fields[0] if len(fields) == 1 else None
        detail: dict[str, Any] = {"constraint": constraint}
        if field:
            detail["field"] = field
        if fields:
            detail["fields"] = fields
        if error.validator in {"minimum", "minLength", "minItems"}:
            detail["minimum"] = error.validator_value
        if error.validator in {"maximum", "maxLength", "maxItems"}:
            detail["maximum"] = error.validator_value
        message = "Input does not satisfy the declared contract."
        if field and error.validator == "maxLength":
            message = f"Input {field} must contain at most {error.validator_value} character(s)."
        elif field and error.validator == "minLength":
            message = f"Input {field} must contain at least {error.validator_value} character(s)."
        elif field and error.validator == "pattern":
            message = f"Input {field} has an invalid format."
        elif field and error.validator == "type":
            message = f"Input {field} has an invalid type."
        raise InputValidationError(
            message,
            code=error_code,
            field=field,
            fields=None if field else (fields or None),
            constraint=constraint,
            detail={key: item for key, item in detail.items() if key not in {"constraint", "field", "fields"}},
        )
    dependent_required = schema.get("dependentRequired")
    if isinstance(dependent_required, dict):
        for trigger, dependencies in dependent_required.items():
            if trigger not in value or value.get(trigger) in (None, ""):
                continue
            if not isinstance(dependencies, list):
                continue
            dependent_missing = [
                str(name)
                for name in dependencies
                if value.get(str(name)) in (None, "")
            ]
            if dependent_missing:
                raise InputValidationError(
                    f"Input {trigger} requires: {', '.join(dependent_missing)}",
                    code=error_code,
                    fields=dependent_missing,
                    constraint="dependent_required",
                    detail={"trigger": str(trigger)},
                )
    properties = schema.get("properties") or {}
    unknown = sorted(set(value).difference(properties))
    if schema.get("additionalProperties") is False and unknown:
        raise InputValidationError(
            "Unknown input fields: " + ", ".join(unknown),
            code=error_code,
            fields=[str(name) for name in unknown],
            constraint="additional_properties",
        )
    for name, property_schema in properties.items():
        if name not in value or not isinstance(property_schema, dict):
            continue
        item = value[name]
        property_type = property_schema.get("type")
        if property_type == "integer":
            if isinstance(item, bool) or not isinstance(item, int):
                raise InputValidationError(
                    f"Input {name} must be an integer.",
                    code=error_code,
                    field=str(name),
                    constraint="integer",
                )
            minimum_value = property_schema.get("minimum")
            maximum_value = property_schema.get("maximum")
            if isinstance(minimum_value, (int, float)) and item < minimum_value:
                raise InputValidationError(
                    f"Input {name} must be at least {minimum_value}.",
                    code=error_code,
                    field=str(name),
                    constraint="minimum",
                    detail={"minimum": minimum_value},
                )
            if isinstance(maximum_value, (int, float)) and item > maximum_value:
                raise InputValidationError(
                    f"Input {name} must be at most {maximum_value}.",
                    code=error_code,
                    field=str(name),
                    constraint="maximum",
                    detail={"maximum": maximum_value},
                )
            continue
        if property_schema.get("type") != "string" or not isinstance(item, str):
            continue
        minimum = property_schema.get("minLength")
        maximum = property_schema.get("maxLength")
        pattern = property_schema.get("pattern")
        if isinstance(minimum, int) and len(item) < minimum:
            raise InputValidationError(
                f"Input {name} must contain at least {minimum} character(s).",
                code=error_code,
                field=str(name),
                constraint="min_length",
                detail={"minimum": minimum},
            )
        if isinstance(maximum, int) and len(item) > maximum:
            raise InputValidationError(
                f"Input {name} must contain at most {maximum} character(s).",
                code=error_code,
                field=str(name),
                constraint="max_length",
                detail={"maximum": maximum},
            )
        if property_schema.get("x-sapba-sap-identifier") is True and any(
            ord(character) < 32 or ord(character) == 127 for character in item
        ):
            raise InputValidationError(
                f"Input {name} contains a control character.",
                code=error_code,
                field=str(name),
                constraint="sap_identifier",
            )
        if isinstance(pattern, str) and re.search(pattern, item) is None:
            raise InputValidationError(
                f"Input {name} has an invalid format.",
                code=error_code,
                field=str(name),
                constraint="pattern",
            )
        if property_schema.get("format") == "date":
            try:
                parsed_date = date.fromisoformat(item)
            except ValueError as exc:
                raise InputValidationError(
                    f"Input {name} must be an ISO date (YYYY-MM-DD).",
                    code=error_code,
                    field=str(name),
                    constraint="date",
                ) from exc
            if (
                property_schema.get("x-sapba-not-after-business-date") is True
                and parsed_date > date.today()
            ):
                raise InputValidationError(
                    f"Input {name} must not be later than the business date.",
                    code=error_code,
                    field=str(name),
                    constraint="business_date",
                    detail={"maximum": date.today().isoformat()},
                )
    for pair in schema.get("dateRangePairs") or []:
        if not isinstance(pair, dict):
            continue
        start_name = str(pair.get("from") or "")
        end_name = str(pair.get("to") or "")
        if start_name not in value or end_name not in value:
            continue
        try:
            start = date.fromisoformat(str(value[start_name]))
            end = date.fromisoformat(str(value[end_name]))
        except ValueError as exc:
            raise InputValidationError(
                "Date range inputs must use YYYY-MM-DD.",
                code=error_code,
                fields=[start_name, end_name],
                constraint="date",
            ) from exc
        if end < start:
            raise InputValidationError(
                f"Input {end_name} must not be earlier than {start_name}.",
                code=error_code,
                field=end_name,
                constraint="date_range_order",
                detail={"from": start_name, "to": end_name},
            )
        maximum = pair.get("maxDays")
        if isinstance(maximum, int) and (end - start).days > maximum:
            raise InputValidationError(
                f"The date range must not exceed {maximum} days.",
                code=error_code,
                fields=[start_name, end_name],
                constraint="max_days",
                detail={"maximum": maximum, "from": start_name, "to": end_name},
            )
    for pair in schema.get("numericOrderPairs") or []:
        if not isinstance(pair, dict):
            continue
        lower_name = str(pair.get("lower") or "")
        upper_name = str(pair.get("upper") or "")
        if lower_name not in value or upper_name not in value:
            continue
        if value[lower_name] >= value[upper_name]:
            raise InputValidationError(
                f"Input {lower_name} must be less than {upper_name}.",
                code=error_code,
                fields=[lower_name, upper_name],
                constraint="numeric_order",
                detail={"lower": lower_name, "upper": upper_name},
            )


_TEMPLATE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


def _stable_json_digest(value: Any) -> str:
    canonical = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalize_mail_integration_result(operation: str, result: Any) -> Any:
    payload = _integration_structured_payload(result)
    if operation == "search":
        messages = _mail_message_collection(payload)
        return [_mail_message_ref(item) for item in messages if isinstance(item, dict)]
    if operation == "read":
        if isinstance(payload, dict):
            for key in ("message", "item", "data"):
                if isinstance(payload.get(key), dict):
                    payload = payload[key]
                    break
        return _mail_message_ref(payload) if isinstance(payload, dict) else {
            "native_result_digest": _stable_json_digest(result)
        }
    raise IntegrationError(
        "Unsupported mail integration input operation.",
        code="workflow_integration_operation_invalid",
    )


def _integration_structured_payload(result: Any) -> Any:
    if not isinstance(result, dict):
        return result
    for key in ("structuredContent", "structured_content"):
        if key in result:
            return result[key]
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                continue
            try:
                return json.loads(item["text"])
            except json.JSONDecodeError:
                continue
    return result


def _mail_message_collection(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in ("messages", "items", "value", "data", "results"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            nested = _mail_message_collection(value)
            if nested:
                return nested
    return []


def _mail_message_ref(message: dict[str, Any]) -> dict[str, Any]:
    message_id = _first_text(
        message, "message_id", "messageId", "id", "internetMessageId"
    )
    thread_id = _first_text(
        message, "thread_id", "threadId", "conversationId", "conversation_id"
    )
    sender = _mail_address(message.get("sender") or message.get("from"))
    recipients = _mail_addresses(
        message.get("recipients")
        or message.get("to")
        or message.get("toRecipients")
        or []
    )
    subject = _first_text(message, "subject", "title")
    received_at = _first_text(
        message,
        "received_at",
        "receivedAt",
        "receivedDateTime",
        "date",
        "sentDateTime",
    )
    body = message.get("body")
    if isinstance(body, dict):
        body = body.get("content") or body.get("text")
    content = str(
        message.get("snippet")
        or message.get("bodyPreview")
        or message.get("content_summary")
        or body
        or ""
    )
    value: dict[str, Any] = {
        "message_id": message_id,
        "thread_id": thread_id,
        "sender": sender,
        "recipients": recipients,
        "subject": subject,
        "received_at": received_at,
        "content_summary": content[:500],
    }
    if content:
        value["content_digest"] = _stable_json_digest(content)
    return {key: item for key, item in value.items() if item not in (None, "", [])}


def _mail_addresses(value: Any) -> list[str]:
    values = value if isinstance(value, list) else [value]
    result: list[str] = []
    for item in values:
        address = _mail_address(item)
        if address and address not in result:
            result.append(address)
    return result


def _mail_address(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if not isinstance(value, dict):
        return None
    nested = value.get("emailAddress")
    if isinstance(nested, dict):
        value = nested
    for key in ("address", "email", "mail", "name"):
        if value.get(key):
            return str(value[key]).strip() or None
    return None


def _first_text(value: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        if value.get(key) is not None:
            text = str(value[key]).strip()
            if text:
                return text
    return None


def _json_pointer(value: Any, pointer: str) -> Any:
    if pointer in {"", "/"}:
        return value
    if not pointer.startswith("/"):
        raise IntegrationError(
            "Integration resultPointer must be an absolute JSON Pointer.",
            code="workflow_integration_result_mapping_invalid",
        )
    current = value
    for raw in pointer[1:].split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            raise IntegrationError(
                "Integration resultPointer is unavailable in the normalized result.",
                code="workflow_integration_result_mapping_invalid",
                detail={"pointer": pointer},
            )
    return current


def _render_template(value: Any, context: dict[str, Any], *, _filter_list: bool = False) -> Any:
    if isinstance(value, dict):
        return {key: _render_template(child, context, _filter_list=key == "filters") for key, child in value.items()}
    if isinstance(value, list):
        from .authoring_checks import is_empty_filter_value, validate_filter_omission
        rendered = []
        for child in value:
            if isinstance(child, dict) and "omitIfEmpty" in child:
                if not _filter_list:
                    raise ValueError("agent_optional_filter_invalid")
                field = validate_filter_omission(child)
                if is_empty_filter_value(_lookup_optional(context, f"input.{field}")):
                    continue
                child = {key: item for key, item in child.items() if key != "omitIfEmpty"}
            rendered.append(_render_template(child, context))
        return rendered
    if not isinstance(value, str):
        return value
    exact = _TEMPLATE.fullmatch(value)
    if exact:
        path = exact.group(1)
        if path.endswith("?"):
            return _lookup_optional(context, path[:-1])
        return _lookup(context, path)
    return _TEMPLATE.sub(lambda match: str(_lookup(context, match.group(1))), value)


def _lookup(context: dict[str, Any], path: str) -> Any:
    current: Any = context
    for part in path.split("."):
        if isinstance(current, list) and part.isdecimal() and int(part) < len(current):
            current = current[int(part)]
            continue
        if not isinstance(current, dict) or part not in current:
            raise ValueError(f"Template path is unavailable: {path}")
        current = current[part]
    return current


def _lookup_optional(context: dict[str, Any], path: str) -> Any:
    current: Any = context
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _when_matches(value: Any, context: dict[str, Any]) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict):
        raise ValueError("Agent step condition must be an object.")
    actual = _render_template(value.get("source"), context)
    expected = value.get("equals")
    if not isinstance(actual, bool) or not isinstance(expected, bool):
        raise ValueError("Agent step condition must compare booleans.")
    return actual is expected


def _resolve_node_input(
    workflow: dict[str, Any],
    node_id: str,
    workflow_input: dict[str, Any],
    node_outputs: dict[str, dict[str, Any]],
    iteration_item: Any = None,
) -> dict[str, Any]:
    resolved: dict[str, Any] = {}
    for connection in iter_node_connections(workflow, node_id):
        target = connection.get("to") or {}
        port = str(target.get("port") or "")
        value = _resolve_workflow_source(
            connection.get("from") or {}, workflow_input, node_outputs, iteration_item
        )
        try:
            resolved[port] = apply_transform(value, connection.get("transform"))
        except (ValueError, TypeError, WorkflowError) as exc:
            if isinstance(exc, WorkflowError):
                raise
            raise WorkflowError(str(exc), code="mapping_failed") from exc
    return resolved


def _resolve_workflow_output(
    workflow: dict[str, Any],
    workflow_input: dict[str, Any],
    node_outputs: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    output: dict[str, Any] = {}
    required = {str(item) for item in workflow.get("outputSchema", {}).get("required") or []}
    for item in workflow.get("outputs") or []:
        name = str(item.get("name") or "")
        try:
            if item.get("aggregate") is not None:
                output[name] = _resolve_workflow_aggregate(
                    item["aggregate"],
                    workflow_input,
                    node_outputs,
                    conditional_nodes={
                        str(node.get("id") or "")
                        for node in workflow.get("nodes") or []
                        if isinstance(node, dict) and isinstance(node.get("runIf"), dict)
                    },
                )
            else:
                value = _resolve_workflow_source(
                    item.get("source") or {}, workflow_input, node_outputs
                )
                output[name] = apply_transform(value, item.get("transform"))
        except WorkflowError as exc:
            if exc.code == "workflow_output_unavailable" and name not in required:
                continue
            raise
    return output


def _resolve_workflow_source(
    source: dict[str, Any],
    workflow_input: dict[str, Any],
    node_outputs: dict[str, dict[str, Any]],
    iteration_item: Any = None,
) -> Any:
    scope = source.get("scope")
    if scope == "constant":
        return source.get("value")
    if scope == "workflow_input":
        port = str(source.get("port") or "")
        if port not in workflow_input:
            raise WorkflowError(
                f"Workflow input {port!r} is unavailable.",
                code="workflow_output_unavailable",
            )
        return workflow_input[port]
    if scope == "node_output":
        node_id = str(source.get("nodeId") or "")
        port = str(source.get("port") or "")
        if node_id not in node_outputs or port not in node_outputs[node_id]:
            raise WorkflowError(
                f"Node output {node_id}.{port} is unavailable.",
                code="workflow_output_unavailable",
            )
        return node_outputs[node_id][port]
    if scope == "iteration_item":
        if iteration_item is None:
            raise WorkflowError(
                "Iteration item is unavailable outside a foreach node.",
                code="workflow_output_unavailable",
            )
        return _json_pointer_get(iteration_item, str(source.get("pointer") or ""))
    raise WorkflowError("Workflow mapping source is unsupported.", code="mapping_failed")


def _json_pointer_get(value: Any, pointer: str) -> Any:
    if pointer in {"", "/"}:
        return value
    if not pointer.startswith("/"):
        raise WorkflowError("JSON Pointer must start with /.", code="mapping_failed")
    current = value
    for raw in pointer[1:].split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            raise WorkflowError("JSON Pointer did not resolve.", code="mapping_failed")
    return current


def _group_iteration_items(items: list[Any], group_by: Any) -> list[Any]:
    if group_by is None:
        return list(items)
    if not isinstance(group_by, dict) or not group_by:
        raise WorkflowError("foreach.groupBy must be a non-empty object.", code="mapping_failed")
    grouped: dict[tuple[Any, ...], dict[str, Any]] = {}
    for item in items:
        key_values = tuple(_json_pointer_get(item, str(pointer)) for pointer in group_by.values())
        try:
            hash(key_values)
        except TypeError as exc:
            raise WorkflowError("foreach.groupBy values must be scalar.", code="mapping_failed") from exc
        group = grouped.setdefault(
            key_values,
            {"key": dict(zip(group_by.keys(), key_values, strict=True)), "items": []},
        )
        group["items"].append(item)
    return list(grouped.values())


def _resolve_workflow_aggregate(
    aggregate: dict[str, Any],
    workflow_input: dict[str, Any],
    node_outputs: dict[str, dict[str, Any]],
    conditional_nodes: set[str] | None = None,
) -> Any:
    values: list[Any] = []
    for source in aggregate.get("sources") or []:
        try:
            value = _resolve_workflow_source(source, workflow_input, node_outputs)
        except WorkflowError as exc:
            if (
                exc.code == "workflow_output_unavailable"
                and source.get("scope") == "node_output"
                and str(source.get("nodeId") or "") in (conditional_nodes or set())
            ):
                continue
            raise
        values.extend(value if isinstance(value, list) else [value])
    operator = str(aggregate.get("operator") or "")
    if operator == "collect":
        collected: list[Any] = []
        for value in values:
            collected.extend(value if isinstance(value, list) else [value])
        return collected
    if operator == "all_true":
        return bool(values) and all(value is True for value in values)
    if operator == "status_precedence":
        precedence = [str(item) for item in aggregate.get("precedence") or []]
        rank = {status: index for index, status in enumerate(precedence)}
        if not values:
            raise WorkflowError("Cannot aggregate an empty status list.", code="workflow_output_unavailable")
        return min((str(value) for value in values), key=lambda value: rank.get(value, -1))
    raise WorkflowError("Workflow aggregate is unsupported.", code="mapping_failed")


def _workflow_run_if_matches(
    node: dict[str, Any],
    workflow_input: dict[str, Any],
    node_outputs: dict[str, dict[str, Any]],
) -> bool:
    condition = node.get("runIf")
    if not isinstance(condition, dict):
        return True
    if condition.get("operator") != "non_empty":
        raise WorkflowError("Workflow runIf operator is unsupported.", code="mapping_failed")
    value = _resolve_workflow_source(
        condition.get("source") or {}, workflow_input, node_outputs
    )
    return isinstance(value, (str, list, dict)) and len(value) > 0


def _collect_workflow_completeness_flags(
    value: Any,
    source_flags: list[bool],
    evidence_flags: list[bool],
) -> None:
    if isinstance(value, dict):
        if isinstance(value.get("source_complete"), bool):
            source_flags.append(value["source_complete"])
        if isinstance(value.get("evidence_complete"), bool):
            evidence_flags.append(value["evidence_complete"])
        for child in value.values():
            if isinstance(child, (dict, list)):
                _collect_workflow_completeness_flags(child, source_flags, evidence_flags)
    elif isinstance(value, list):
        for child in value:
            if isinstance(child, (dict, list)):
                _collect_workflow_completeness_flags(child, source_flags, evidence_flags)


def _normalize_free_steps(plan: dict[str, Any]) -> list[dict[str, Any]]:
    if plan.get("kind") != "sap_business_agents_harness":
        return [
            {
                "id": "sap_read_plan",
                "tool": "sap_read",
                "plan": plan,
                "reason": plan.get("rationale", "Execute the validated SAP read plan."),
            }
        ]
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        raise RunExecutionError("Harness plan steps must be a non-empty array.", code="invalid_codex_plan")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            raise RunExecutionError("Harness plan contains an invalid step.", code="invalid_codex_plan")
        step_id = str(step.get("id") or f"step_{index}")
        if step_id in seen or not re.fullmatch(r"[a-z][a-z0-9_-]*", step_id):
            raise RunExecutionError(f"Invalid or duplicate harness step id: {step_id}", code="invalid_codex_plan")
        seen.add(step_id)
        normalized.append({**step, "id": step_id})
    return normalized


def _guided_agent_question(agent: dict[str, Any], query: str) -> str:
    title = agent.get("title") if isinstance(agent.get("title"), dict) else {}
    summary = agent.get("summary") if isinstance(agent.get("summary"), dict) else {}
    workflow = [
        {"id": step.get("id"), "title": step.get("title")}
        for step in agent.get("workflow") or []
        if isinstance(step, dict)
    ]
    context = {
        "agent_id": agent.get("slug"),
        "module": agent.get("module"),
        "title": title,
        "purpose": summary,
        "sap_modules": agent.get("sapModules") or [],
        "workflow": workflow,
    }
    return (
        "The user selected this SAPBusinessAgents profile as advisory business context. "
        "It does not have a deterministic execution contract, so do not claim that the fixed "
        "Agent ran. Use the profile only to understand intent, and select only registered GET-only "
        "SAP tools or approved read-only Skills from the supplied catalogs.\n\n"
        f"Selected Agent context:\n{json.dumps(context, ensure_ascii=False)}\n\n"
        f"Original user question:\n{query}"
    )




def _sap_plan_trace_fields(plan: dict[str, Any]) -> dict[str, Any]:
    """Return only versioned public identities; never return paths or transport data."""

    refs: list[tuple[str, str, str]] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            service = str(value.get("service_name") or "")
            version = str(value.get("odata_version") or "")
            entity = str(value.get("entity_set") or "")
            if service and version and entity and (service, version, entity) not in refs:
                refs.append((service, version, entity))
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(plan)
    if not refs:
        return {}
    result: dict[str, Any] = {
        "odata_versions": sorted({version for _service, version, _entity in refs}),
        "odata_refs": [
            {"service_name": service, "odata_version": version, "entity_set": entity}
            for service, version, entity in refs
        ],
    }
    if len(refs) == 1:
        service, version, entity = refs[0]
        result.update(
            {
                "service_name": service,
                "odata_version": version,
                "entity_set": entity,
            }
        )
    return result


def _count_free_query_top_bounds(plan: dict[str, Any]) -> int:
    """Count explicit result-size bounds in SAP read portions of a free-query plan."""

    def visit(value: Any) -> int:
        if isinstance(value, dict):
            count = sum(
                1
                for key, child in value.items()
                if key in {"top", "$top"} and child is not None
            )
            return count + sum(visit(child) for child in value.values())
        if isinstance(value, list):
            return sum(visit(child) for child in value)
        return 0

    # An inconclusive Harness run can legitimately reach its time/turn limit
    # before any SAP execute plan succeeds.  Its audit plan then has an empty
    # ``steps`` array.  Completion must preserve that controlled INCONCLUSIVE
    # outcome instead of reclassifying it as an invalid Codex plan.
    if plan.get("kind") == "sap_business_agents_harness" and plan.get("steps") == []:
        return 0
    count = 0
    for harness_step in _normalize_free_steps(plan):
        # The model Harness records successful OData plans directly; the old
        # audit envelope wrapped them as tool=sap_read/plan. Accept both without
        # counting unrelated Skill/local limits as business result bounds.
        if harness_step.get("service_name") and harness_step.get("entity_set"):
            count += visit(harness_step)
            continue
        if harness_step.get("tool") not in {"sap_read"}:
            continue
        sap_plan = harness_step.get("plan")
        if isinstance(sap_plan, dict):
            count += visit(sap_plan)
    return count




def _completeness_evidence_scope(
    result: RunResult,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Select evidence that can affect the final report's source completeness.

    Harness investigations intentionally retain superseded and failed diagnostic
    reads for audit.  Once a presentation has passed the run-scoped final-report
    validator, only evidence cited by that presentation or its final evidence
    contract should determine the public report's source range.  Unknown final
    references fail closed.
    """

    scope = {
        "final_report_scoped": False,
        "referenced_count": 0,
        "audit_only_count": 0,
        "missing_reference_count": 0,
    }
    presentation = result.presentation
    if (
        result.mode != RunMode.free_query
        or result.harness is None
        or presentation is None
        or not presentation.validation_ref
    ):
        return result.evidence, scope

    references = _collect_final_evidence_refs(presentation.model_dump(mode="json"))
    for rule_result in result.rule_results:
        if not isinstance(rule_result, dict):
            continue
        if rule_result.get("rule_id") != "harness_evidence_contract":
            continue
        references.update(
            str(item)
            for item in rule_result.get("evidence_refs") or []
            if str(item)
        )
    if not references:
        return result.evidence, scope

    selected = [
        item
        for item in result.evidence
        if isinstance(item, dict) and str(item.get("evidence_ref") or "") in references
    ]
    available = {
        str(item.get("evidence_ref"))
        for item in selected
        if item.get("evidence_ref")
    }
    scope.update(
        {
            "final_report_scoped": True,
            "referenced_count": len(references),
            "audit_only_count": sum(
                1
                for item in result.evidence
                if not isinstance(item, dict)
                or str(item.get("evidence_ref") or "") not in references
            ),
            "missing_reference_count": len(references - available),
        }
    )
    return selected, scope


def _collect_final_evidence_refs(value: Any) -> set[str]:
    references: set[str] = set()
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "evidence_refs" and isinstance(child, list):
                references.update(str(item) for item in child if str(item))
            else:
                references.update(_collect_final_evidence_refs(child))
    elif isinstance(value, list):
        for child in value:
            references.update(_collect_final_evidence_refs(child))
    return references




def _find_business_report(rule_results: list[dict[str, Any]]) -> dict[str, Any] | None:
    for rule_result in rule_results:
        report = rule_result.get("business_report") if isinstance(rule_result, dict) else None
        if isinstance(report, dict):
            return report
    return None


def _text_pair(value: Any, fallback: str = "") -> LocalizedText:
    if isinstance(value, LocalizedText):
        return value
    if isinstance(value, dict):
        zh = str(value.get("zh") or value.get("en") or fallback)
        en = str(value.get("en") or value.get("zh") or fallback)
        return LocalizedText(zh=zh, en=en)
    text = str(fallback if value is None or value == "" else value)
    return LocalizedText(zh=text, en=text)


def _presentation_value(
    value: Any,
    value_format: str = "text",
    value_schema: dict[str, Any] | None = None,
) -> LocalizedText:
    schema = value_schema if isinstance(value_schema, dict) else {}
    display = schema.get("x-sapba-display")
    display = display if isinstance(display, dict) else {}
    labels = display.get("labels")
    labels = labels if isinstance(labels, dict) else {}

    def enum_label(item: Any) -> LocalizedText:
        configured = labels.get(str(item))
        return _text_pair(configured, str(item))

    if isinstance(value, list):
        localized = [enum_label(item) for item in value]
        return LocalizedText(
            zh="、".join(item.zh for item in localized),
            en=", ".join(item.en for item in localized),
        )
    if str(value) in labels:
        return enum_label(value)
    if isinstance(value, bool):
        return LocalizedText(zh="是" if value else "否", en="Yes" if value else "No")
    value_format = str(display.get("format") or value_format)
    if value_format == "status" and not isinstance(value, dict):
        labels = {
            "confirmed": LocalizedText(zh="已确认", en="Confirmed"),
            "matched": LocalizedText(zh="已匹配", en="Matched"),
            "partial": LocalizedText(zh="部分确认", en="Partially confirmed"),
            "open": LocalizedText(zh="存在差额", en="Difference remains"),
            "not_confirmed": LocalizedText(zh="未确认", en="Not confirmed"),
            "not_found": LocalizedText(zh="未找到", en="Not found"),
            "unknown": LocalizedText(zh="无法确认", en="Unknown"),
            "not_assessed": LocalizedText(zh="未单独核验", en="Not independently verified"),
            "not_requested": LocalizedText(zh="未启用", en="Not enabled"),
            "candidate": LocalizedText(zh="风险候选", en="Risk candidate"),
            "not_candidate": LocalizedText(zh="未发现风险", en="No risk found"),
            "snapshot_only": LocalizedText(zh="仅库存快照", en="Stock snapshot only"),
            "no_stock": LocalizedText(zh="无当前库存", en="No current stock"),
            "inconclusive": LocalizedText(zh="无法确认", en="Inconclusive"),
            "normal": LocalizedText(zh="正常", en="Normal"),
            "attention": LocalizedText(zh="需要关注", en="Attention required"),
            "complete": LocalizedText(zh="已完成", en="Complete"),
            "partial_complete": LocalizedText(zh="部分完成", en="Partially complete"),
            "requires_action": LocalizedText(zh="需要处理", en="Follow-up required"),
            "gr_without_ir": LocalizedText(zh="已收货但缺少发票", en="Goods receipt without invoice"),
            "ir_without_gr": LocalizedText(zh="已有发票但缺少收货", en="Invoice without goods receipt"),
            "quantity_difference": LocalizedText(zh="收货与发票数量不一致", en="Receipt and invoice quantity differ"),
            "price_difference": LocalizedText(zh="数量一致但金额未平", en="Quantity matches but value remains open"),
            "return_pending": LocalizedText(zh="退货或贷项尚未匹配", en="Return or credit remains unmatched"),
            "unit_conflict": LocalizedText(zh="计量单位不一致", en="Unit of measure conflict"),
            "currency_conflict": LocalizedText(zh="币种不一致", en="Currency conflict"),
            "evidence_incomplete": LocalizedText(zh="证据不足", en="Evidence incomplete"),
            "high": LocalizedText(zh="高", en="High"),
            "medium": LocalizedText(zh="中", en="Medium"),
            "low": LocalizedText(zh="低", en="Low"),
        }
        normalized = str(value or "").strip().lower()
        if normalized in labels:
            return labels[normalized]
    return _text_pair(value)


def _output_property_schema(
    output_schema: dict[str, Any] | None, key: str
) -> dict[str, Any]:
    if not isinstance(output_schema, dict):
        return {}
    properties = output_schema.get("properties")
    if not isinstance(properties, dict):
        return {}
    value = properties.get(key)
    return value if isinstance(value, dict) else {}


def _schema_visible(schema: dict[str, Any]) -> bool:
    display = schema.get("x-sapba-display")
    return not (isinstance(display, dict) and display.get("visible") is False)


def _schema_label(schema: dict[str, Any], fallback: Any) -> LocalizedText:
    return _text_pair(schema.get("title"), str(fallback or ""))


def _presentation_tone(value: Any) -> str:
    normalized = str(value or "neutral").strip().lower()
    aliases = {"positive": "success"}
    normalized = aliases.get(normalized, normalized)
    return (
        normalized
        if normalized in {"neutral", "success", "warning", "error", "info"}
        else "neutral"
    )


def _finding_text(value: Any) -> LocalizedText:
    if not isinstance(value, dict):
        return _text_pair(value)
    explicit = value.get("detail") or value.get("text") or value.get("label")
    if explicit:
        return _text_pair(explicit)
    code = str(value.get("code") or "Finding")
    raw = str(value.get("value") or "").strip()
    object_id = str(value.get("object") or "").strip()
    value_text = _text_pair(value.get("value_text"))

    def build(localized: str) -> str:
        parts = [code]
        if raw:
            parts.append(raw)
        text = " — ".join(parts)
        if localized:
            text += f" — {localized}"
        if object_id:
            text += f" ({object_id})"
        return text

    return LocalizedText(zh=build(value_text.zh), en=build(value_text.en))


def _default_presentation(
    result: RunResult,
    *,
    output_schema: dict[str, Any] | None = None,
) -> RunPresentation:
    report = _find_business_report(result.rule_results)
    summary = _text_pair(result.summary, "查询已经结束。")
    title = summary
    blocks: list[PresentationBlock] = []
    if report:
        deferred_stage_block: PresentationBlock | None = None
        title = _text_pair(report.get("headline"), summary.zh)
        overview = _text_pair(report.get("overview"))
        if overview.zh or overview.en:
            blocks.append(
                PresentationBlock(
                    type="text",
                    text=overview,
                    claim_scope="customer_business_fact",
                    tone=_presentation_tone(report.get("tone")),
                )
            )
        stages = [item for item in report.get("stages") or [] if isinstance(item, dict)]
        if stages:
            columns = [
                PresentationColumn(
                    key="stage", label=LocalizedText(zh="业务阶段", en="Business stage")
                ),
                PresentationColumn(
                    key="status", label=LocalizedText(zh="状态", en="Status"), format="status"
                ),
                PresentationColumn(
                    key="detail", label=LocalizedText(zh="说明", en="Explanation")
                ),
            ]
            rows = [
                PresentationRow(
                    values=[
                        _text_pair(item.get("label") or item.get("id")),
                        _text_pair(item.get("state_label") or item.get("state")),
                        _text_pair(item.get("detail")),
                    ]
                )
                for item in stages
            ]
            stage_block = PresentationBlock(
                type="table",
                title=LocalizedText(zh="各阶段结果", en="Results by stage"),
                claim_scope="customer_business_fact",
                columns=columns,
                rows=rows,
                total_rows=len(rows),
            )
            if report.get("stages_after_summary") is True:
                deferred_stage_block = stage_block
            else:
                blocks.append(stage_block)
        metrics = [item for item in report.get("metrics") or [] if isinstance(item, dict)]
        if metrics:
            presentation_metrics: list[PresentationMetric] = []
            for index, item in enumerate(metrics):
                metric_id = str(item.get("id") or item.get("name") or f"metric_{index + 1}")
                metric_schema = _output_property_schema(output_schema, metric_id)
                metric_value = LocalizedText(zh="尚不能确定", en="Not established") if item.get("value") is None else _presentation_value(
                    item.get("value"),
                    str(item.get("format") or "text"),
                    metric_schema,
                )
                metric_unit = str(item.get("unit") or "").strip()
                if metric_unit and (metric_value.zh or metric_value.en):
                    metric_value = LocalizedText(
                        zh=f"{metric_value.zh} {metric_unit}",
                        en=f"{metric_value.en} {metric_unit}",
                    )
                presentation_metrics.append(
                    PresentationMetric(
                        id=metric_id,
                        label=(
                            _schema_label(metric_schema, metric_id)
                            if metric_schema
                            else _text_pair(item.get("label") or metric_id)
                        ),
                        value=metric_value,
                        evidence_refs=list(item.get("evidence_refs") or []),
                    )
                )
            blocks.append(
                PresentationBlock(
                    type="metrics",
                    title=LocalizedText(zh="关键业务指标", en="Key business metrics"),
                    claim_scope="customer_business_fact",
                    metrics=presentation_metrics,
                )
            )
        summary_sections = [
            item
            for item in report.get("summary_sections") or []
            if isinstance(item, dict) and item.get("display") is not False
        ]
        for section_index, section in enumerate(summary_sections):
            entries: list[PresentationEntry] = []
            for item in section.get("entries") or []:
                if not isinstance(item, dict):
                    continue
                value = item.get("value")
                rendered_value = (
                    LocalizedText(zh="未返回", en="Not returned")
                    if value is None
                    else _presentation_value(value, str(item.get("format") or "text"))
                )
                entries.append(
                    PresentationEntry(
                        label=_text_pair(item.get("label") or item.get("key")),
                        value=rendered_value,
                        evidence_refs=[
                            str(ref) for ref in item.get("evidence_refs") or [] if str(ref)
                        ],
                    )
                )
            if entries:
                section_source_complete = section.get("source_complete")
                blocks.append(
                    PresentationBlock(
                        type="key_value",
                        title=_text_pair(
                            section.get("title"),
                            str(section.get("id") or f"Summary {section_index + 1}"),
                        ),
                        claim_scope="customer_business_fact",
                        entries=entries,
                        source_complete=(
                            section_source_complete
                            if isinstance(section_source_complete, bool)
                            else None
                        ),
                    )
                )
        if deferred_stage_block is not None:
            blocks.append(deferred_stage_block)
        action_tables = [
            item
            for item in report.get("action_tables") or []
            if isinstance(item, dict) and item.get("display") is not False
        ]
        for table_index, table in enumerate(action_tables):
            table_columns = [
                item for item in table.get("columns") or [] if isinstance(item, dict)
            ]
            columns: list[PresentationColumn] = []
            for index, item in enumerate(table_columns):
                column_format = str(item.get("format") or "text")
                if column_format not in {
                    "text", "date", "datetime", "integer", "decimal", "currency", "status"
                }:
                    column_format = "text"
                columns.append(
                    PresentationColumn(
                        key=str(item.get("key") or f"column_{index + 1}"),
                        label=_text_pair(item.get("label") or item.get("key")),
                        format=column_format,
                    )
                )
            table_records = [
                item for item in table.get("rows") or [] if isinstance(item, dict)
            ]
            source_complete = table.get("source_complete")
            source_complete = source_complete if isinstance(source_complete, bool) else None
            if columns and table_records:
                rows = [
                    PresentationRow(
                        values=[
                            _presentation_value(record.get(column.key), column.format)
                            for column in columns
                        ],
                        evidence_refs=[
                            str(ref)
                            for ref in record.get("_evidence_refs") or []
                            if str(ref)
                        ],
                    )
                    for record in table_records[:200]
                ]
                blocks.append(
                    PresentationBlock(
                        type="table",
                        title=_text_pair(
                            table.get("title"),
                            str(table.get("id") or f"Action table {table_index + 1}"),
                        ),
                        claim_scope="customer_business_fact",
                        columns=columns,
                        rows=rows,
                        total_rows=int(table.get("total_rows") or len(table_records)),
                        source_complete=source_complete,
                    )
                )
            elif columns:
                empty_state = _text_pair(table.get("empty_state"))
                if empty_state.zh or empty_state.en:
                    blocks.append(
                        PresentationBlock(
                            type="notice",
                            title=_text_pair(
                                table.get("title"),
                                str(table.get("id") or f"Action table {table_index + 1}"),
                            ),
                            tone="success" if source_complete is True else "warning",
                            claim_scope="customer_business_fact",
                            text=empty_state,
                            source_complete=source_complete,
                        )
                    )
        from .deterministic_result import record_columns as declared_columns
        record_columns = declared_columns(report)
        records = (
            []
            if report.get("display_records") is False
            else [item for item in report.get("records") or [] if isinstance(item, dict)]
        )
        if record_columns and records:
            columns: list[PresentationColumn] = []
            column_schemas: list[dict[str, Any]] = []
            for index, item in enumerate(record_columns):
                key = str(item.get("key") or f"column_{index + 1}")
                property_schema = _output_property_schema(output_schema, key)
                if property_schema and not _schema_visible(property_schema):
                    continue
                display = property_schema.get("x-sapba-display") if property_schema else None
                display = display if isinstance(display, dict) else {}
                column_format = str(display.get("format") or item.get("format") or "text")
                if column_format not in {
                    "text", "date", "datetime", "integer", "decimal", "currency", "status"
                }:
                    column_format = "text"
                columns.append(
                    PresentationColumn(
                        key=key,
                        label=(
                            _schema_label(property_schema, key)
                            if property_schema
                            else _text_pair(item.get("label") or key)
                        ),
                        format=column_format,
                    )
                )
                column_schemas.append(property_schema)
            rows = [
                PresentationRow(
                    values=[
                        _presentation_value(
                            record.get(column.key), column.format, column_schemas[index]
                        )
                        for index, column in enumerate(columns)
                    ],
                    evidence_refs=list(record.get("evidence_refs") or record.get("_evidence_refs") or []),
                )
                for record in records[:200]
            ]
            if len(records) == 1:
                blocks.append(
                    PresentationBlock(
                        type="key_value",
                        title=LocalizedText(zh="业务记录", en="Business record"),
                        claim_scope="customer_business_fact",
                        entries=[
                            PresentationEntry(label=column.label, value=rows[0].values[index],
                                              evidence_refs=rows[0].evidence_refs)
                            for index, column in enumerate(columns)
                        ],
                    )
                )
            else:
                blocks.append(
                    PresentationBlock(
                        type="table",
                        title=LocalizedText(zh="业务记录", en="Business records"),
                        claim_scope="customer_business_fact",
                        columns=columns,
                        rows=rows,
                        total_rows=len(records),
                        source_complete=result.completeness.source_complete,
                    )
                )
        evidence_tables = [
            item for item in report.get("evidence_tables") or [] if isinstance(item, dict)
        ]
        for table_index, table in enumerate(evidence_tables):
            table_columns = [
                item for item in table.get("columns") or [] if isinstance(item, dict)
            ]
            table_records = [
                item for item in table.get("rows") or [] if isinstance(item, dict)
            ]
            if not table_columns or not table_records:
                continue
            columns = [
                PresentationColumn(
                    key=str(item.get("key") or f"column_{index + 1}"),
                    label=_text_pair(item.get("label") or item.get("key")),
                    format=str(item.get("format") or "text"),
                )
                for index, item in enumerate(table_columns)
            ]
            rows = [
                PresentationRow(
                    values=[
                        _presentation_value(record.get(column.key), column.format)
                        for column in columns
                    ]
                )
                for record in table_records[:200]
            ]
            blocks.append(
                PresentationBlock(
                    type="table",
                    title=_text_pair(
                        table.get("title"),
                        str(table.get("id") or f"Evidence table {table_index + 1}"),
                    ),
                    claim_scope="customer_business_fact",
                    columns=columns,
                    rows=rows,
                    total_rows=len(table_records),
                    source_complete=result.completeness.source_complete,
                )
            )
        findings = [_finding_text(item) for item in report.get("findings") or []]
        if findings:
            blocks.append(
                PresentationBlock(
                    type="bullet_list",
                    title=LocalizedText(zh="业务发现", en="Business findings"),
                    claim_scope="customer_business_fact",
                    items=findings,
                )
            )
        gaps = [_text_pair(item) for item in report.get("missing_evidence") or []]
        if gaps:
            blocks.append(
                PresentationBlock(
                    type="bullet_list",
                    title=LocalizedText(zh="尚缺少的证据或能力", en="Missing evidence or capability"),
                    tone="warning",
                    claim_scope="diagnostic",
                    items=gaps,
                )
            )
        actions_value = report.get("next_actions") or []
        if isinstance(actions_value, dict):
            zh_actions = actions_value.get("zh") or []
            en_actions = actions_value.get("en") or []
            action_count = max(len(zh_actions), len(en_actions))
            actions = [
                _text_pair(
                    {
                        "zh": zh_actions[index] if index < len(zh_actions) else en_actions[index],
                        "en": en_actions[index] if index < len(en_actions) else zh_actions[index],
                    }
                )
                for index in range(action_count)
            ]
        else:
            actions = [_text_pair(item) for item in actions_value]
        if actions:
            blocks.append(
                PresentationBlock(
                    type="bullet_list",
                    title=LocalizedText(zh="建议下一步", en="Recommended next steps"),
                    claim_scope="diagnostic",
                    items=actions,
                )
            )
    elif result.mode == RunMode.workflow and result.node_results:
        rows: list[PresentationRow] = []
        for node in result.node_results:
            if not isinstance(node, dict):
                continue
            node_summary = node.get("summary") or node.get("result", {}).get("summary") or ""
            rows.append(
                PresentationRow(
                    values=[
                        _text_pair(node.get("node_id") or node.get("agent_id")),
                        _text_pair(node.get("status")),
                        _text_pair(node_summary),
                    ]
                )
            )
        if rows:
            blocks.append(
                PresentationBlock(
                    type="table",
                    title=LocalizedText(zh="工作流节点结果", en="Workflow node results"),
                    columns=[
                        PresentationColumn(
                            key="node", label=LocalizedText(zh="节点", en="Node")
                        ),
                        PresentationColumn(
                            key="status", label=LocalizedText(zh="状态", en="Status"), format="status"
                        ),
                        PresentationColumn(
                            key="conclusion", label=LocalizedText(zh="结论", en="Conclusion")
                        ),
                    ],
                    rows=rows,
                    total_rows=len(rows),
                )
            )
    if not blocks:
        blocks.append(
            PresentationBlock(
                type="text",
                text=summary,
                tone="error" if result.errors else "neutral",
                claim_scope="diagnostic" if result.errors else "customer_business_fact",
            )
        )
    return RunPresentation(schema_version="1.0", title=title, blocks=blocks)


def presentation_table_page(
    result: RunResult,
    block_index: int,
    *,
    offset: int,
    limit: int,
    output_schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a projected page for a truncated deterministic presentation table.

    Persisted presentations intentionally keep at most 200 rows.  The complete
    deterministic records remain in the business report, so pages can be rebuilt
    without re-running SAP or exposing fields that are not declared by the table.
    """
    if result.presentation is None:
        raise ValueError("Run result has no presentation.")
    if block_index < 0 or block_index >= len(result.presentation.blocks):
        raise ValueError("Presentation block was not found.")
    block = result.presentation.blocks[block_index]
    if block.type != "table":
        raise ValueError("Presentation block is not a table.")
    report = _find_business_report(result.rule_results)
    if report is None:
        raise ValueError("Run result has no pageable business report.")
    source_kind, records = _presentation_table_records(report, block)
    total_rows = len(records)
    page_records = records[offset : offset + limit]
    rows = [
        PresentationRow(
            values=[
                _presentation_value(
                    record.get(column.key),
                    column.format,
                    (
                        _output_property_schema(output_schema, column.key)
                        if source_kind == "records"
                        else None
                    ),
                )
                for column in block.columns
            ],
            evidence_refs=[
                str(ref)
                for ref in record.get("evidence_refs") or record.get("_evidence_refs") or []
                if str(ref)
            ],
        )
        for record in page_records
    ]
    return {
        "block_index": block_index,
        "offset": offset,
        "limit": limit,
        "rows": [row.model_dump(mode="json") for row in rows],
        "total_rows": total_rows,
        "has_next": offset + len(rows) < total_rows,
    }


def _presentation_table_records(
    report: dict[str, Any], block: PresentationBlock
) -> tuple[str, list[dict[str, Any]]]:
    block_title = block.title or LocalizedText(zh="", en="")
    block_titles = {block_title.zh.strip(), block_title.en.strip()} - {""}
    block_keys = [column.key for column in block.columns]
    records = [item for item in report.get("records") or [] if isinstance(item, dict)]
    record_columns = [
        str(item.get("key") or "")
        for item in report.get("record_columns") or []
        if isinstance(item, dict) and str(item.get("key") or "")
    ]
    business_record_titles = {"业务记录", "Business record", "Business records"}
    if records and (
        block_titles & business_record_titles
        or (
            len(records) == block.total_rows
            and block_keys
            and [key for key in record_columns if key in block_keys] == block_keys
        )
    ):
        return "records", records

    candidates: list[tuple[str, list[dict[str, Any]]]] = []
    for source_name in ("action_tables", "evidence_tables"):
        for table_index, table in enumerate(report.get(source_name) or []):
            if not isinstance(table, dict):
                continue
            table_records = [
                item for item in table.get("rows") or [] if isinstance(item, dict)
            ]
            table_keys = [
                str(item.get("key") or "")
                for item in table.get("columns") or []
                if isinstance(item, dict) and str(item.get("key") or "")
            ]
            table_title = _text_pair(
                table.get("title"),
                str(table.get("id") or f"{source_name}_{table_index + 1}"),
            )
            title_matches = bool(
                block_titles & {table_title.zh.strip(), table_title.en.strip()}
            )
            shape_matches = (
                len(table_records) == block.total_rows and table_keys == block_keys
            )
            if table_records and title_matches and shape_matches:
                return f"{source_name}:{table_index}", table_records
            if table_records and shape_matches:
                candidates.append((f"{source_name}:{table_index}", table_records))
    if len(candidates) == 1:
        return candidates[0]
    raise ValueError("Presentation table does not have a pageable record source.")


def _localized_text(value: Any, locale: str = "zh") -> str:
    if isinstance(value, dict):
        return str(value.get(locale) or value.get("zh") or value.get("en") or "")
    return "" if value is None else str(value)


def _safe_business_csv_cell(value: Any, column_format: str = "text") -> str:
    """Render localized business text without allowing spreadsheet formulas."""
    text = _localized_text(value, "zh")
    if column_format not in {"decimal", "integer"} and text.startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def _markdown_cell(value: Any) -> str:
    return _localized_text(value, "zh").replace("|", "\\|").replace("\n", " ").strip()


def _markdown_business_value(value: Any, value_format: str = "text") -> str:
    if value_format == "status" and not isinstance(value, dict):
        labels = {
            "confirmed": "已确认",
            "matched": "已匹配",
            "partial": "部分确认",
            "open": "存在差额",
            "not_confirmed": "未确认",
            "not_found": "未找到",
            "unknown": "无法确认",
            "not_assessed": "未单独核验",
            "not_requested": "未启用",
            "candidate": "风险候选",
            "not_candidate": "未发现风险",
            "snapshot_only": "仅库存快照",
            "no_stock": "无当前库存",
            "inconclusive": "无法确认",
            "normal": "正常",
            "attention": "需要关注",
            "requires_action": "需要处理",
            "gr_without_ir": "已收货但缺少发票",
            "ir_without_gr": "已有发票但缺少收货",
            "quantity_difference": "收货与发票数量不一致",
            "price_difference": "数量一致但金额未平",
            "return_pending": "退货或贷项尚未匹配",
            "unit_conflict": "计量单位不一致",
            "currency_conflict": "币种不一致",
            "evidence_incomplete": "证据不足",
            "high": "高",
            "medium": "中",
            "low": "低",
        }
        normalized = str(value or "").strip().lower()
        if normalized in labels:
            return labels[normalized]
    return _markdown_cell(value)


def _business_markdown_report(
    result: RunResult,
    business_report: dict[str, Any] | None,
) -> str:
    summary = result.summary.get("zh") or result.summary.get("en") or ""
    lines = ["# SAP 业务查询结果", ""]
    if business_report:
        headline = _localized_text(business_report.get("headline"), "zh")
        overview = _localized_text(business_report.get("overview"), "zh")
        lines.extend(["## 业务结论", "", f"**{headline}**", "", overview, ""])
        stages = [
            stage
            for stage in business_report.get("stages") or []
            if isinstance(stage, dict)
        ]
        if stages:
            lines.extend(
                [
                    "## 各阶段结果",
                    "",
                    "| 业务阶段 | 状态 | 说明 |",
                    "| --- | --- | --- |",
                ]
            )
            for stage in stages:
                lines.append(
                    "| "
                    + " | ".join(
                        [
                            _markdown_cell(stage.get("label")),
                            _markdown_cell(stage.get("state_label")),
                            _markdown_cell(stage.get("detail")),
                        ]
                    )
                    + " |"
                )
            lines.append("")
        metrics = [
            metric
            for metric in business_report.get("metrics") or []
            if isinstance(metric, dict)
        ]
        if metrics:
            lines.extend(
                [
                    "## 关键业务指标",
                    "",
                    "| 指标 | 结果 |",
                    "| --- | --- |",
                ]
            )
            for metric in metrics:
                lines.append(
                    f"| {_markdown_cell(metric.get('label'))} | "
                    f"{_markdown_cell(metric.get('value'))} |"
                )
            lines.append("")
        from .deterministic_result import record_columns as declared_columns
        record_columns = [column for column in declared_columns(business_report)
                          if str(column.get("key") or "").strip()]
        records = (
            []
            if business_report.get("display_records") is False
            else [
                record
                for record in business_report.get("records") or []
                if isinstance(record, dict)
            ]
        )
        if record_columns and records:
            lines.extend(
                [
                    "## 业务记录",
                    "",
                    "| "
                    + " | ".join(
                        _markdown_cell(column.get("label"))
                        for column in record_columns
                    )
                    + " |",
                    "| " + " | ".join("---" for _ in record_columns) + " |",
                ]
            )
            for record in records[:200]:
                lines.append(
                    "| "
                    + " | ".join(
                        _markdown_business_value(
                            record.get(str(column.get("key"))),
                            str(column.get("format") or "text"),
                        )
                        for column in record_columns
                    )
                    + " |"
                )
            if len(records) > 200:
                lines.extend(
                    [
                        "",
                        f"> 页面报告展示前 200 条；完整 {len(records)} 条请下载 `result.json`。",
                    ]
                )
            lines.append("")
        action_tables = [
            table
            for table in business_report.get("action_tables") or []
            if isinstance(table, dict) and table.get("display") is not False
        ]
        for table in action_tables:
            columns = [
                column
                for column in table.get("columns") or []
                if isinstance(column, dict) and str(column.get("key") or "").strip()
            ]
            rows = [row for row in table.get("rows") or [] if isinstance(row, dict)]
            if not columns:
                continue
            lines.extend([f"## {_markdown_cell(table.get('title'))}", ""])
            if not rows:
                lines.extend([_markdown_cell(table.get("empty_state")), ""])
                continue
            lines.extend(
                [
                    "| "
                    + " | ".join(_markdown_cell(column.get("label")) for column in columns)
                    + " |",
                    "| " + " | ".join("---" for _ in columns) + " |",
                ]
            )
            for row in rows[:200]:
                lines.append(
                    "| "
                    + " | ".join(
                        _markdown_business_value(
                            row.get(str(column.get("key"))),
                            str(column.get("format") or "text"),
                        )
                        for column in columns
                    )
                    + " |"
                )
            if len(rows) > 200:
                lines.extend(
                    [
                        "",
                        f"> 页面报告展示前 200 条；完整 {len(rows)} 条请下载 `{table.get('artifact_name')}`。",
                    ]
                )
            lines.append("")
        evidence_tables = [
            table
            for table in business_report.get("evidence_tables") or []
            if isinstance(table, dict)
        ]
        for table in evidence_tables:
            columns = [
                column
                for column in table.get("columns") or []
                if isinstance(column, dict) and str(column.get("key") or "").strip()
            ]
            rows = [row for row in table.get("rows") or [] if isinstance(row, dict)]
            if not columns or not rows:
                continue
            lines.extend(
                [
                    f"## {_markdown_cell(table.get('title'))}",
                    "",
                    "| " + " | ".join(_markdown_cell(column.get("label")) for column in columns) + " |",
                    "| " + " | ".join("---" for _ in columns) + " |",
                ]
            )
            for row in rows:
                lines.append(
                    "| "
                    + " | ".join(
                        _markdown_business_value(
                            row.get(str(column.get("key"))),
                            str(column.get("format") or "text"),
                        )
                        for column in columns
                    )
                    + " |"
                )
            lines.append("")
        findings = [
            finding
            for finding in business_report.get("findings") or []
            if isinstance(finding, dict)
        ]
        if findings:
            lines.extend(["## 业务发现", ""])
            for finding in findings:
                lines.append(f"- {_markdown_cell(_finding_text(finding).model_dump())}")
            lines.append("")
        missing_evidence = business_report.get("missing_evidence") or []
        if isinstance(missing_evidence, list) and missing_evidence:
            lines.extend(["## 尚缺少的证据或能力", ""])
            lines.extend(f"- {_markdown_cell(item)}" for item in missing_evidence)
            lines.append("")
        actions = business_report.get("next_actions")
        localized_actions = actions.get("zh") if isinstance(actions, dict) else actions
        if isinstance(localized_actions, list) and localized_actions:
            lines.extend(["## 建议下一步", ""])
            lines.extend(f"{index}. {action}" for index, action in enumerate(localized_actions, 1))
            lines.append("")
    else:
        lines.extend(["## 查询结论", "", summary or "当前没有可展示的业务结论。", ""])
    completeness_label = (
        "本次查询范围已完整返回"
        if result.completeness.source_complete
        else "当前查询结果存在范围限制"
    )
    lines.extend(
        [
            "## 数据范围说明",
            "",
            f"**{completeness_label}**",
            "",
            result.completeness.reason,
            "",
            "## 运行信息",
            "",
            f"- 运行编号：`{result.run_id}`",
            f"- 运行方式：{'固定 Agent' if result.mode == RunMode.agent else '自由 SAP 查询'}",
            f"- Agent：`{result.agent_id or 'N/A'}`",
            f"- 完成时间：{result.completed_at or 'N/A'}",
            "",
        ]
    )
    return "\n".join(lines)


def _safe_message(response: dict[str, Any], locale: str, fallback: str) -> str:
    presentation = response.get("presentation")
    if isinstance(presentation, dict) and presentation.get("text"):
        text = presentation["text"]
        if isinstance(text, dict):
            return str(text.get(locale) or text.get("en") or text.get("zh") or fallback)
        return str(text)
    snapshot = response.get("result_snapshot")
    if isinstance(snapshot, dict) and snapshot.get("final_message"):
        message = snapshot["final_message"]
        if isinstance(message, dict):
            return str(message.get(locale) or message.get("en") or message.get("zh") or fallback)
        return str(message)
    return fallback


_SENSITIVE_KEYS = {
    "password",
    "sap_password",
    "api_key",
    "apikey",
    "authorization",
    "access_token",
    "refresh_token",
    "secret",
}


def _redact_sensitive(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if str(key).lower() in _SENSITIVE_KEYS else _redact_sensitive(child)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [_redact_sensitive(child) for child in value]
    return value


def _step_execution_envelope(
    step: dict[str, Any], output: Any, *, execution_status: str
) -> dict[str, Any]:
    payload = output if isinstance(output, dict) else {}
    completeness = payload.get("completeness")
    completeness = completeness if isinstance(completeness, dict) else {}
    source_complete = payload.get("source_complete")
    if source_complete is None:
        source_complete = completeness.get("source_complete")
    evidence_complete = payload.get("evidence_complete")
    if evidence_complete is None:
        evidence_complete = completeness.get("evidence_complete", source_complete)
    if step.get("executor") == "rule":
        from .deterministic_result import completion
        declared = completion(payload)
        if declared["source_complete"] is not None:
            source_complete = declared["source_complete"]
        if declared["evidence_complete"] is not None:
            evidence_complete = declared["evidence_complete"]
    raw_status = str(payload.get("evidence_status") or payload.get("status") or "")
    status_map = {
        "complete": "available",
        "completed": "available",
        "available": "available",
        "not_found": "not_found",
        "partial": "partial",
        "source_unavailable": "unavailable",
        "capability_blocked": "unavailable",
        "failed": "unavailable",
        "skipped": "not_requested",
        "not_requested": "not_requested",
        "not_applicable": "not_applicable",
    }
    def source_rows(value: Any) -> tuple[bool, list[dict[str, Any]]]:
        if isinstance(value, dict):
            # Provider query diagnostics can repeat the canonical data.results.
            # Select that collection, including an explicit empty collection;
            # never remove legitimate duplicate records by comparing values.
            for key in ("rows", "receipts", "results"):
                if isinstance(value.get(key), list):
                    return True, [item for item in value[key] if isinstance(item, dict)]
            if isinstance(value.get("data"), dict):
                found, collected = source_rows(value["data"])
                if found:
                    return True, collected
            found, collected = False, []
            for key, child in value.items():
                if key == "data":
                    continue
                present, records = source_rows(child)
                found = found or present
                collected.extend(records)
            return found, collected
        if isinstance(value, list):
            found, collected = False, []
            for child in value:
                present, records = source_rows(child)
                found = found or present
                collected.extend(records)
            return found, collected
        return False, []

    _, rows = source_rows(payload)
    nested_failures: list[Any] = []
    nested_issues: list[dict[str, Any]] = []

    def inspect(value: Any) -> None:
        if isinstance(value, dict):
            nested_failures.extend(value.get("failed_filter_values") or [])
            nested_issues.extend(
                item for item in value.get("validation_issues") or [] if isinstance(item, dict)
            )
            for child in value.values():
                inspect(child)
        elif isinstance(value, list):
            for child in value:
                inspect(child)

    inspect(payload)
    evidence_status = status_map.get(
        raw_status, "available" if execution_status == "completed" else "unavailable"
    )
    if execution_status == "completed" and source_complete is True and not rows:
        evidence_status = "not_found"
    count = payload.get("row_count")
    if not isinstance(count, int):
        count = payload.get("returned_row_count")
    if not isinstance(count, int):
        count = len(rows)
    artifact_refs = []
    restricted_ref = payload.get("restricted_artifact_ref")
    if isinstance(restricted_ref, dict):
        artifact_refs.append(restricted_ref)
    issues = payload.get("validation_issues")
    envelope = {
        "execution_status": execution_status,
        "evidence_status": evidence_status,
        "required": step.get("required", True) is not False,
        "source_complete": bool(source_complete),
        "evidence_complete": bool(evidence_complete),
        "record_count": max(0, count),
        "preview_rows": rows[:20],
        "artifact_refs": artifact_refs,
        "failed_filter_values": [
            *(payload.get("failed_filter_values") or []),
            *nested_failures,
        ],
        "validation_issues": [
            *(list(issues) if isinstance(issues, list) else []),
            *nested_issues,
        ],
    }
    if step.get("executor") == "rule":
        from .business_result_display import rule_record_summary
        envelope.update(rule_record_summary(output, execution_status=execution_status))
    return envelope


def _is_recoverable_evidence_error(exc: Exception) -> bool:
    code = str(getattr(exc, "code", ""))
    if code in {
        "sap_read_plan_rejected",
        "agent_relationship_rejected",
        "agent_relationship_invalid",
        "skill_contract_incompatible",
        "skill_input_connection_forbidden",
        "skill_package_digest_mismatch",
        "skill_manifest_mismatch",
        "skill_profile_drift",
        "skill_metadata_drift",
        "secret_resolution_failed",
        "sap_input_normalization_conflict",
    }:
        return False
    if code.startswith(("skill_input", "skill_output", "workflow_", "agent_input")):
        return False
    detail = getattr(exc, "detail", None)
    status = detail.get("http_status") if isinstance(detail, dict) else None
    if status == 400:
        return False
    return code in {
        "sap_read_timeout",
        "sap_read_transport_error",
        "sap_read_permission_denied",
        "capability_unavailable",
        "selected_provider_unavailable",
        "source_unavailable",
        "run_timeout",
    } or isinstance(exc, TimeoutError)


def _public_step_output(step: dict[str, Any], output: Any) -> Any:
    """Keep raw ADT rows and connection details in transient execution context only."""

    if step.get("executor") != "skill" or step.get("skillId") != "sap-adt-table-export":
        return output
    if not isinstance(output, dict):
        return output
    public = copy.deepcopy(output)
    rows = public.pop("rows", [])
    public["rows_redacted"] = True
    public["returned_row_count"] = len(rows) if isinstance(rows, list) else public.get("row_count", 0)
    source = public.get("source")
    if isinstance(source, dict):
        for key in ("client", "endpoint", "metadata_endpoint", "system_alias"):
            source.pop(key, None)
    return public


def _submission_schema(workflow, input_value):
    integration_ports = {
        str(item.get("targetPort") or "")
        for item in workflow.get("integrationInputs") or []
        if isinstance(item, dict) and item.get("targetPort")
    }
    overridden = sorted(integration_ports.intersection(input_value))
    if overridden:
        raise InputValidationError(
            "Runtime integration inputs cannot be supplied by the caller.",
            code="workflow_integration_input_override",
            fields=overridden,
            constraint="integration_owned",
        )
    submission_schema = copy.deepcopy(workflow["inputSchema"])
    submission_schema["required"] = [
        item
        for item in submission_schema.get("required") or []
        if str(item) not in integration_ports
    ]
    return submission_schema
