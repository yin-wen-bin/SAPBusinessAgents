from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from .acceptance_projection import AcceptanceProjectionSpec


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RunMode(StrEnum):
    agent = "agent"
    free_query = "free_query"
    workflow = "workflow"


class RunStatus(StrEnum):
    queued = "queued"
    planning = "planning"
    waiting_input = "waiting_input"
    validating = "validating"
    running = "running"
    completed = "completed"
    inconclusive = "inconclusive"
    failed = "failed"
    cancelled = "cancelled"


class RunProgress(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phase: Literal[
        "received", "preparing", "reading_sap", "validating_evidence", "preparing_result"
    ] = "received"
    state: Literal[
        "active", "waiting_input", "completed", "inconclusive", "failed", "cancelled"
    ] = "active"
    current_step_id: str | None = None
    current_node_id: str | None = None
    current_tool: str | None = None
    completed_units: int = Field(default=0, ge=0)
    total_units: int | None = Field(default=None, ge=0)
    determinate: bool = False
    event_sequence: int = Field(default=0, ge=0)
    elapsed_seconds: int = Field(default=0, ge=0)
    hard_limit_seconds: int | None = Field(default=None, ge=1)
    deadline_phase: Literal["querying", "finalizing", "completed"] | None = None
    next_deadline_at: str | None = None
    extension_count: int = Field(default=0, ge=0)
    updated_at: str = Field(default_factory=utc_now)


TERMINAL_STATUSES = {
    RunStatus.completed,
    RunStatus.inconclusive,
    RunStatus.failed,
    RunStatus.cancelled,
}


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    mode: RunMode
    agent_id: str | None = Field(default=None, alias="agentId")
    workflow_id: str | None = Field(default=None, alias="workflowId")
    query: str | None = None
    input: dict[str, Any] = Field(default_factory=dict)
    sensitive_inputs: dict[str, str] = Field(
        default_factory=dict, alias="sensitiveInputs"
    )
    acceptance_spec: AcceptanceProjectionSpec | None = Field(default=None, alias="acceptanceSpec")
    page_lease_id: str | None = Field(default=None, alias="pageLeaseId", pattern=r"^[A-Za-z0-9_-]{32,128}$", description="Legacy compatibility only; ignored by execution.")

    @model_validator(mode="after")
    def validate_mode_payload(self) -> "RunCreate":
        if self.page_lease_id and (self.mode != RunMode.free_query or self.acceptance_spec is not None):
            raise ValueError('page leases are only supported for ordinary free queries')
        if self.acceptance_spec is not None and self.mode != RunMode.free_query:
            raise ValueError("acceptanceSpec is only available in free-query acceptance mode")
        if self.query is not None:
            self.query = self.query.strip()
        if self.mode == RunMode.agent and not self.agent_id:
            raise ValueError("agentId is required for agent mode")
        if self.mode == RunMode.free_query and not str(self.query or "").strip():
            raise ValueError("query is required for free_query mode")
        if self.mode == RunMode.workflow and not self.workflow_id:
            raise ValueError("workflowId is required for workflow mode")
        normalized_sensitive: dict[str, str] = {}
        for name, value in self.sensitive_inputs.items():
            if not isinstance(value, str):
                raise ValueError(f"sensitiveInputs.{name} must be a string")
            trimmed = value.strip()
            if not trimmed:
                raise ValueError(f"sensitiveInputs.{name} must not be blank")
            normalized_sensitive[str(name)] = trimmed
        self.sensitive_inputs = normalized_sensitive
        return self


class RunPageLease(BaseModel):
    """Legacy request shape for the disabled, read-only compatibility endpoint."""
    model_config = ConfigDict(extra='forbid')
    pageLeaseId: str = Field(pattern=r'^[A-Za-z0-9_-]{32,128}$')
    action: Literal['renew', 'depart'] = 'renew'


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    input_request_id: str | None = Field(default=None, alias="inputRequestId")
    clarification_disposition: Literal["defer", "review_saved"] | None = Field(default=None, alias="clarificationDisposition")
    input: str | None = Field(default=None, min_length=1)
    sensitive_inputs: dict[str, str] = Field(
        default_factory=dict, alias="sensitiveInputs"
    )

    @model_validator(mode="after")
    def strip_input(self) -> "RunInput":
        if self.input is not None:
            self.input = self.input.strip()
            if not self.input:
                self.input = None
        self.sensitive_inputs = {
            str(name): value.strip()
            for name, value in self.sensitive_inputs.items()
            if isinstance(value, str) and value.strip()
        }
        if self.clarification_disposition == "review_saved" and self.input:
            raise ValueError("saved review does not accept replacement input")
        if self.clarification_disposition and (not self.input_request_id or self.sensitive_inputs):
            raise ValueError("defer requires a bound inputRequestId and no sensitive input")
        if self.input is None and not self.sensitive_inputs and not self.clarification_disposition:
            raise ValueError("input or sensitiveInputs is required")
        return self


class FreeQueryFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    base_iteration: int = Field(alias="baseIteration", ge=1)
    request_id: str | None = Field(default=None, alias='requestId', pattern=r'^[A-Za-z0-9_-]{16,128}$')
    continuation_mode: Literal['review', 'evidence_only'] | None = Field(default=None, alias='continuationMode')
    recovery_iteration: int | None = Field(default=None, alias='recoveryIteration', ge=1)
    recovery_kind: Literal['saved_result', 'confirmed_progress'] | None = Field(default=None, alias='recoveryKind')
    recovery_digest: str | None = Field(default=None, alias='recoveryDigest', pattern=r'^sha256:[0-9a-f]{64}$')
    page_lease_id: str | None = Field(default=None, alias='pageLeaseId', pattern=r'^[A-Za-z0-9_-]{32,128}$', deprecated=True, description="Legacy compatibility only; ignored by execution.")
    feedback: str = Field(min_length=1, max_length=12_000)
    locale: Literal["zh", "en"] = "zh"
    feedback_type_hint: Literal[
        "scope_or_filter",
        "relationship",
        "missing_evidence",
        "business_rule",
        "presentation",
    ] | None = Field(default=None, alias="feedbackTypeHint")

    @model_validator(mode="after")
    def strip_feedback(self) -> "FreeQueryFeedback":
        recovery = (self.recovery_iteration, self.recovery_kind, self.recovery_digest)
        if any(v is not None for v in recovery) and (any(v is None for v in recovery) or not self.request_id):
            raise ValueError('Recovery requires requestId, recoveryIteration, recoveryKind and recoveryDigest')
        if self.continuation_mode is not None and not self.request_id:
            raise ValueError('Continuation mode requires requestId')
        self.feedback = self.feedback.strip()
        if not self.feedback:
            raise ValueError("feedback must not be blank")
        return self


class FreeQueryFeedbackInput(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    base_iteration: int = Field(alias="baseIteration", ge=1)
    input: str = Field(min_length=1, max_length=12_000)
    feedback_request_id: str | None = Field(default=None, alias="feedbackRequestId", max_length=120)
    expected_question: str | None = Field(default=None, alias="expectedQuestion", max_length=12_000)
    sensitive_inputs: dict[str, str] = Field(
        default_factory=dict, alias="sensitiveInputs"
    )

    @model_validator(mode="after")
    def strip_input(self) -> "FreeQueryFeedbackInput":
        if bool(self.feedback_request_id) != bool(self.expected_question):
            raise ValueError("feedbackRequestId and expectedQuestion must be supplied together")
        self.input = self.input.strip()
        if not self.input:
            raise ValueError("input must not be blank")
        self.sensitive_inputs = {
            str(name): value.strip()
            for name, value in self.sensitive_inputs.items()
            if isinstance(value, str) and value.strip()
        }
        return self


class ArtifactRevealRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["rows", "download"] = "rows"


class ArtifactDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Keep the tombstone reason platform-defined. Free text here could itself
    # contain a bank reference or another business identifier.
    reason: Literal["user_requested"] = "user_requested"


class FreeQueryFeedbackCancel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def strip_reason(self) -> "FreeQueryFeedbackCancel":
        self.reason = self.reason.strip()
        return self


class FreeQueryAccept(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    iteration: int = Field(ge=1)
    expected_result_digest: str = Field(alias="expectedResultDigest", min_length=8)


class FreeQuerySessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    source_run_id: str = Field(alias="sourceRunId", min_length=1)


class Completeness(BaseModel):
    source_complete: bool = False
    business_complete: bool = False
    reason: str = "No SAP evidence has been collected."
    missing_evidence: list[str] = Field(default_factory=list)


class LocalizedText(BaseModel):
    model_config = ConfigDict(extra="forbid")

    zh: str = ""
    en: str = ""


class PresentationColumn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    label: LocalizedText
    format: Literal["text", "date", "datetime", "integer", "decimal", "currency", "status"] = "text"


class PresentationEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: LocalizedText
    value: LocalizedText
    evidence_refs: list[str] = Field(default_factory=list)


class PresentationMetric(PresentationEntry):
    id: str = Field(min_length=1, pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    tone: Literal["neutral", "success", "warning", "error"] = "neutral"
    calculation_ref: str | None = Field(default=None, description="Owned sap_money_aggregate calculation reference. Never guess a reference.")
    calculation_item: str | None = None
    calculation_field: Literal["amount", "count"] | None = Field(default=None, description="Use the exact canonical string from this calculation field in value.zh and value.en, without grouping, units or currency suffixes. Formatting is presentation-only.")
    currency: str | None = Field(default=None, description="Exact calculation currency for amount; literal JSON null for count. Counts are not monetary amounts.")


class PresentationRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    values: list[LocalizedText]
    evidence_refs: list[str] = Field(default_factory=list)


class PresentationBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["text", "key_value", "metrics", "table", "bullet_list", "notice"]
    title: LocalizedText | None = None
    tone: Literal["neutral", "success", "warning", "error", "info"] = "neutral"
    claim_scope: Literal[
        "customer_business_fact", "product_documentation", "business_semantics", "diagnostic"
    ] = "diagnostic"
    evidence_refs: list[str] = Field(default_factory=list)
    text: LocalizedText | None = None
    entries: list[PresentationEntry] = Field(default_factory=list)
    metrics: list[PresentationMetric] = Field(default_factory=list)
    columns: list[PresentationColumn] = Field(default_factory=list)
    rows: list[PresentationRow] = Field(default_factory=list, max_length=200)
    items: list[LocalizedText] = Field(default_factory=list)
    total_rows: int | None = Field(default=None, ge=0)
    display_truncated: bool = False
    source_complete: bool | None = None

    @model_validator(mode="after")
    def validate_shape(self) -> "PresentationBlock":
        populated = {
            "text": self.text is not None,
            "key_value": bool(self.entries),
            "metrics": bool(self.metrics),
            "table": bool(self.columns),
            "bullet_list": bool(self.items),
            "notice": self.text is not None,
        }
        if not populated[self.type]:
            raise ValueError(f"presentation block {self.type} has no display content")
        if self.type == "table":
            if any(len(row.values) != len(self.columns) for row in self.rows):
                raise ValueError("presentation table rows must match the declared column count")
            if self.total_rows is None:
                self.total_rows = len(self.rows)
            if self.total_rows < len(self.rows):
                raise ValueError("presentation table total_rows cannot be smaller than displayed rows")
            if self.total_rows > len(self.rows):
                self.display_truncated = True
        return self


class RunPresentation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    title: LocalizedText
    blocks: list[PresentationBlock]
    validation_ref: str | None = None
    financial_verification: Literal["not_requested", "unverified", "verified_metrics_only"] = Field(default="not_requested", description="Platform-derived verification status. Omit on a new report, or use the reported expected status. Non-metric business prose/tables remain unverified even when all numeric metrics bind. Copy the returned validated_report unchanged into the terminal.")

    @classmethod
    def model_validate(cls, obj, *args, **kwargs):
        if cls is RunPresentation and isinstance(obj, dict) and obj.get("schema_version") == "2.0":
            return RunPresentationV2.model_validate(obj, *args, **kwargs)
        return super().model_validate(obj, *args, **kwargs)


class ValueBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["source", "calculation"]
    evidence_ref: str | None = None
    source_key: dict[str, str | int] = Field(default_factory=dict)
    source_field: str | None = None
    currency_field: str | None = None
    calculation_ref: str | None = None
    calculation_item: str | None = None
    calculation_field: Literal["amount", "count"] | None = None
    currency: str | None = None

    @model_validator(mode="after")
    def validate_binding(self):
        if self.kind == "source":
            if not self.evidence_ref or not self.source_key or not self.source_field or any(
                    (self.calculation_ref, self.calculation_item, self.calculation_field, self.currency)):
                raise ValueError("Source bindings require an owned row key and field, not a calculation")
        elif (not self.calculation_ref or not self.calculation_item or not self.calculation_field
              or self.source_key or self.source_field or self.currency_field):
            raise ValueError("Calculation bindings require a calculation item and field, not a source row")
        return self


class VerificationDimension(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["verified", "needs_evidence", "failed", "not_requested"] = "not_requested"
    verified_paths: list[str] = Field(default_factory=list)
    issues: list[dict[str, Any]] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)


class ReportVerification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal["sapba.report-verification/2"] = "sapba.report-verification/2"
    summary_amounts: VerificationDimension = Field(default_factory=VerificationDimension)
    detail_amounts: VerificationDimension = Field(default_factory=VerificationDimension)
    business_facts: VerificationDimension = Field(default_factory=VerificationDimension)
    coverage: VerificationDimension = Field(default_factory=VerificationDimension)
    scope_receipt: dict[str, Any] = Field(default_factory=dict)


class PresentationRowV2(PresentationRow):
    value_bindings: dict[str, ValueBinding] = Field(default_factory=dict)


class PresentationBlockV2(PresentationBlock):
    rows: list[PresentationRowV2] = Field(default_factory=list, max_length=200)
    text_template: LocalizedText | None = None
    value_bindings: dict[str, ValueBinding] = Field(default_factory=dict)
    fact_rule: Literal["open_items_exist"] | None = None
    row_set_binding: ValueBinding | None = None

    @model_validator(mode="before")
    @classmethod
    def template_display(cls, value):
        if isinstance(value, dict) and value.get('text') is None and value.get('text_template') is not None:
            return {**value, 'text': value['text_template']}
        return value


class RunPresentationV2(RunPresentation):
    schema_version: Literal["2.0"] = "2.0"
    blocks: list[PresentationBlockV2]
    verification: ReportVerification | None = Field(default=None, description="Platform-derived. Omit on a new candidate; copy the canonical validated report unchanged.")


class HarnessLimitUsage(BaseModel):
    limit: int | None = None
    used: int = 0
    reached: bool = False


class HarnessLimits(BaseModel):
    tool_calls: HarnessLimitUsage = Field(default_factory=HarnessLimitUsage)
    turns: HarnessLimitUsage = Field(default_factory=HarnessLimitUsage)
    runtime_seconds: HarnessLimitUsage = Field(default_factory=HarnessLimitUsage)
    reached_kind: Literal["tool_calls", "turns", "runtime_seconds"] | None = None
    hard_limit_seconds: int | None = Field(default=None, ge=1)
    query_seconds_granted: int = Field(default=0, ge=0)
    finalization_seconds_reserved: int = Field(default=0, ge=0)
    extension_count: int = Field(default=0, ge=0)
    extension_reasons: list[str] = Field(default_factory=list)
    deadline_phase: Literal["querying", "finalizing", "completed"] | None = None
    elapsed_seconds: int = Field(default=0, ge=0)


class RuntimeSnapshot(BaseModel):
    model_config = ConfigDict(extra="allow")  # Preserve optional Provider-specific frozen bindings.
    provider_id: str
    sdk_id: str
    version: str | None = None
    cli_version: str | None = None
    model: str | None = None
    model_source: str | None = None
    reasoning_effort: str | None = None
    reasoning_effort_source: str | None = None
    model_catalog_digest: str | None = None
    model_check_digest: str | None = None
    runtime_configuration_revision: int | None = None
    configuration_digest: str
    capabilities: list[str] = Field(default_factory=list)
    selected_at: str | None = None


class HarnessResult(BaseModel):
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    runtime: Literal["codex_app_server", "workbuddy_worker"] = "codex_app_server"
    protocol: Literal["agent_runtime.v2"] = "agent_runtime.v2"
    thread_id: str | None = None
    turn_count: int = 0
    tool_call_count: int = 0
    budgeted_tool_call_count: int = 0
    web_search_count: int = 0
    discovered_tool_count: int = 0
    activated_tool_count: int = 0
    limits: HarnessLimits = Field(default_factory=HarnessLimits)
    stop_reason: Literal[
        "completed",
        "waiting_input",
        "interrupted",
        "limit_reached",
        "capability_unavailable",
        "terminal_handoff_failed",
    ] = "capability_unavailable"


class RunResult(BaseModel):
    run_id: str
    mode: RunMode
    agent_id: str | None = None
    workflow_id: str | None = None
    workflow_revision: str | None = None
    query: str | None = None
    input: dict[str, Any] = Field(default_factory=dict)
    plan: dict[str, Any] | None = None
    steps: list[dict[str, Any]] = Field(default_factory=list)
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    rule_results: list[dict[str, Any]] = Field(default_factory=list)
    node_results: list[dict[str, Any]] = Field(default_factory=list)
    integration_results: list[dict[str, Any]] = Field(default_factory=list)
    integration_actions: list[dict[str, Any]] = Field(default_factory=list)
    workflow_output: dict[str, Any] = Field(default_factory=dict)
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    completeness: Completeness = Field(default_factory=Completeness)
    summary: dict[str, str] = Field(default_factory=dict)
    presentation: RunPresentationV2 | RunPresentation | None = None
    verification: ReportVerification | None = Field(default=None, exclude_if=lambda v: v is None)
    # Populated only by the Runtime's acceptance mode. Ordinary free-query
    # callers keep this null and continue to use the business presentation.
    acceptance_projection: dict[str, Any] | None = None
    workflow_presentation: dict[str, Any] | None = None
    errors: list[dict[str, Any]] = Field(default_factory=list)
    thread_id: str | None = None
    runtime: RuntimeSnapshot | None = None
    harness: HarnessResult | None = None
    started_at: str | None = None
    completed_at: str | None = None


class RunRecord(BaseModel):
    run_id: str
    mode: RunMode
    status: RunStatus
    agent_id: str | None = None
    workflow_id: str | None = None
    parent_run_id: str | None = None
    node_id: str | None = None
    query: str | None = None
    query_origin: Literal["user", "system"] | None = None
    input: dict[str, Any] = Field(default_factory=dict)
    plan: dict[str, Any] | None = None
    result: RunResult | None = None
    thread_id: str | None = None
    runtime: RuntimeSnapshot | None = None
    error: dict[str, Any] | None = None
    cancel_requested: bool = False
    created_at: str
    started_at: str | None = None
    completed_at: str | None = None
    progress: RunProgress = Field(default_factory=RunProgress)


class RunEvent(BaseModel):
    sequence: int
    run_id: str
    type: str
    data: dict[str, Any]
    created_at: str


class PlannerDecision(BaseModel):
    intent: str
    needs_clarification: bool = False
    clarification_question: str = ""
    plan: dict[str, Any] | None = None
    thread_id: str | None = None


class DraftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    correction: str = ""
    module: Literal["CO", "Common", "FI", "MM", "PP", "SD"] | None = None
    workflow_draft_id: str | None = Field(default=None, alias="workflowDraftId")
    gap_id: str | None = Field(default=None, alias="gapId")
    expected_iteration: int | None = Field(default=None, ge=1, alias="expectedIteration")
    expected_result_digest: str | None = Field(default=None, alias="expectedResultDigest")


class DraftAuthoringCreate(DraftCreate):
    run_id: str


class DraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input: str = Field(min_length=1)


class DraftRecord(BaseModel):
    draft_id: str
    run_id: str
    status: Literal["generated", "needs_review", "validated", "invalid", "applied"]
    path: str
    origin: dict[str, Any] = Field(default_factory=dict)
    validation: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class AgentAuthoringCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    source: Literal["blank", "clone", "free_query", "workflow_gap"] = "blank"
    agent_id: str | None = Field(default=None, alias="agentId", pattern=r"^[a-z0-9][a-z0-9-]{2,79}$")
    module: Literal["CO", "Common", "FI", "MM", "PP", "SD"] | None = None
    title: dict[str, str] | None = None
    source_agent_id: str | None = Field(
        default=None, alias="sourceAgentId", pattern=r"^[a-z0-9][a-z0-9-]{2,79}$"
    )
    run_id: str | None = Field(default=None, alias="runId")
    workflow_draft_id: str | None = Field(default=None, alias="workflowDraftId")
    gap_id: str | None = Field(default=None, alias="gapId")
    bump: Literal["patch", "minor", "major"] = "patch"
    locale: Literal["zh", "en"] = "zh"

    @field_validator("agent_id", mode="before")
    @classmethod
    def canonical_agent_id(cls, value: Any) -> Any:
        from .agent_identity import validate_agent_id
        return None if value is None else validate_agent_id(value)

    @model_validator(mode="after")
    def validate_source(self) -> "AgentAuthoringCreate":
        if self.source == "blank" and (not self.agent_id or not self.module):
            raise ValueError("blank Agent creation requires agentId and module")
        if self.source == "clone" and not self.source_agent_id:
            raise ValueError("clone Agent creation requires sourceAgentId")
        if self.source in {"free_query", "workflow_gap"} and not self.run_id:
            raise ValueError(f"{self.source} Agent creation requires runId")
        if self.source == "workflow_gap" and (not self.workflow_draft_id or not self.gap_id):
            raise ValueError("workflow_gap creation requires workflowDraftId and gapId")
        return self


class AgentDraftUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    expected_revision: int = Field(alias="expectedRevision", ge=1)
    manifest: dict[str, Any] | None = None
    readme: str | None = Field(default=None, max_length=200_000)
    rules: str | None = Field(default=None, max_length=500_000)
    runtime_binding_mode: Literal['preserve','current_default'] = Field(default='preserve',alias='runtimeBindingMode')
    expected_runtime_digest: str | None = Field(default=None,alias='expectedRuntimeDigest',pattern=r'^[0-9a-f]{64}$')
    request_id: str | None = Field(default=None,alias='requestId',pattern=r'^[A-Za-z0-9_-]{8,128}$')

    @model_validator(mode='after')
    def explicit_binding_request(self):
        if self.runtime_binding_mode=='current_default' and (not self.expected_runtime_digest or not self.request_id):
            raise ValueError('Explicit binding requires the reviewed digest and requestId.')
        if self.runtime_binding_mode=='preserve' and self.expected_runtime_digest is not None:
            raise ValueError('A binding digest requires explicit current_default selection.')
        return self


class AgentDraftCatalogModuleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    module: Literal["CO", "Common", "FI", "MM", "PP", "SD"]
    expected_revision: int = Field(alias="expectedRevision", ge=1)
    expected_catalog_revision: int | None = Field(
        default=None, alias="expectedCatalogRevision", ge=1
    )


class AgentDraftUiStateUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    last_step: Literal["purpose", "io", "logic", "trial", "acceptance", "publish"] = Field(
        alias="lastStep"
    )


class AgentDraftDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    expected_revision: int = Field(alias="expectedRevision", ge=1)
    confirm_agent_id: str = Field(alias="confirmAgentId", min_length=1, max_length=80)


class AgentFeedbackAnnotation(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    kind: Literal["manifest_field", "readme", "rules", "static_issue", "trial_issue", "acceptance_issue"]
    path: str = Field(min_length=1, max_length=512)
    comment: str = Field(min_length=1, max_length=2000)
    revision: int = Field(ge=1)
    source_id: str | None = Field(default=None, alias="sourceId", max_length=100)
    source_digest: str | None = Field(default=None, alias="sourceDigest", max_length=100)

    @model_validator(mode="after")
    def strip_comment(self) -> "AgentFeedbackAnnotation":
        self.comment = self.comment.strip()
        if not self.comment:
            raise ValueError("annotation comment must not be blank")
        return self


class AgentFeedbackImageUpload(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    data_url: str = Field(alias="dataUrl", min_length=32, max_length=1_500_000)


class AgentFeedbackSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    kind: Literal["manifest_field", "readme", "rules", "trial_report", "acceptance_report"]
    path: str = Field(min_length=1, max_length=512)
    excerpt: str = Field(min_length=1, max_length=1000)
    revision: int = Field(ge=1)
    source_id: str | None = Field(default=None, alias="sourceId", max_length=100)
    source_digest: str | None = Field(default=None, alias="sourceDigest", max_length=100)


class AgentFeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    base_turn: int = Field(alias="baseTurn", ge=0)
    base_revision: int = Field(alias="baseRevision", ge=1)
    feedback: str = Field(min_length=1, max_length=12_000)
    locale: Literal["zh", "en"] = "zh"
    intent: Literal["explain", "revise", "review_trial"] = "revise"
    review_action: Literal["start", "answer", "exclude", "apply", "save"] | None = Field(default=None, alias="reviewAction")
    review_turn: int | None = Field(default=None, alias="reviewTurn", ge=1)
    review_gap: str | None = Field(default=None, alias="reviewGap", min_length=1, max_length=1000)
    trial_digest: str | None = Field(default=None, alias="trialDigest", pattern=r"^sha256:[a-f0-9]{64}$")
    step: Literal["purpose", "io", "logic", "trial", "acceptance", "publish"] | None = None
    field_path: str | None = Field(default=None, alias="fieldPath", max_length=512, pattern=r"^/manifest(?:/[A-Za-z0-9_~.-]+)*$")
    run_id: str | None = Field(default=None, alias="runId", min_length=1, max_length=100)
    acceptance_campaign_id: str | None = Field(default=None, alias="acceptanceCampaignId", min_length=1, max_length=100)
    request_id: str | None = Field(default=None, alias="requestId", min_length=1, max_length=100)
    retry_of_turn: int | None = Field(default=None, alias="retryOfTurn", ge=1)
    annotations: list[AgentFeedbackAnnotation] = Field(default_factory=list, max_length=20)
    reply_to_clarification_id: str | None = Field(default=None, alias="replyToClarificationId", max_length=100)
    clarification_option_id: str | None = Field(default=None, alias="clarificationOptionId", max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    clarification_disposition: Literal["defer"] | None = Field(default=None, alias="clarificationDisposition")
    enqueue_if_busy: bool = Field(default=False, alias="enqueueIfBusy")
    image_ids: list[str] = Field(default_factory=list, alias="imageIds", max_length=3)
    selection: AgentFeedbackSelection | None = None
    execution_mode: Literal["trusted_local", "restricted"] | None = Field(default=None, alias="executionMode")
    trusted_local_confirmed: bool = Field(default=False, alias="trustedLocalConfirmed")

    @model_validator(mode="after")
    def strip_feedback(self) -> "AgentFeedbackRequest":
        if self.intent == "review_trial":
            if (not self.run_id or not self.trial_digest or not self.request_id or not self.review_action
                    or (self.review_action == "start") != (self.review_turn is None)
                    or self.enqueue_if_busy or self.annotations or self.image_ids or self.selection
                    or self.acceptance_campaign_id or self.field_path or self.execution_mode or self.trusted_local_confirmed
                    or self.clarification_disposition or self.reply_to_clarification_id or self.clarification_option_id
                    or self.retry_of_turn or (self.review_action == "exclude") != bool(self.review_gap)):
                raise ValueError("A review action must address one saved trial and its current review turn.")
        elif self.review_action or self.review_turn or self.review_gap or self.trial_digest:
            raise ValueError("Review fields are only valid for a trial review.")
        if self.clarification_disposition and (not self.reply_to_clarification_id or self.clarification_option_id or self.annotations or self.image_ids or self.selection):
            raise ValueError("defer must only answer a bound clarification")
        self.feedback = self.feedback.strip()
        if not self.feedback:
            raise ValueError("feedback must not be blank")
        return self


class AgentTechnicalIdCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    agent_id: str = Field(alias="agentId", min_length=1, max_length=100)


class AgentTechnicalIdUpdate(AgentTechnicalIdCheck):
    expected_revision: int = Field(alias="expectedRevision", ge=1)


class AgentUndoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    base_revision: int = Field(alias="baseRevision", ge=1)
    target_revision: int = Field(alias="targetRevision", ge=1)


class AgentLiveValidationRequest(BaseModel):
    purpose: Literal["trial", "debug", "offline"] = "trial"
    confirm_debug: bool = Field(default=False, alias="confirmDebug", strict=True)
    fixture: dict[str, Any] | None = None
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    input: dict[str, Any] = Field(default_factory=dict)
    auto_discover: bool = Field(default=False, alias="autoDiscover")
    expected_revision: int | None = Field(default=None, alias="expectedRevision", ge=1)
    sensitive_inputs: dict[str, str] = Field(default_factory=dict, alias="sensitiveInputs", repr=False)
    request_id: str | None = Field(default=None, alias="requestId", min_length=1, max_length=100)


class AgentSampleRuntimeSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    provider_id: Literal["codex", "workbuddy"] = Field(alias="providerId")
    model_id: str = Field(alias="modelId", min_length=1, max_length=128)
    binding_digest: str = Field(alias="bindingDigest", pattern=r"^[0-9a-f]{64}$")


class AgentSampleDiscoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    expected_revision: int = Field(alias="expectedRevision", ge=1)
    input: dict[str, Any] = Field(default_factory=dict)
    selected_fields: list[str] | None = Field(default=None, alias="selectedFields", min_length=1, max_length=50)
    request_id: str | None = Field(default=None, alias="requestId", min_length=1, max_length=100)
    prepare_runtime: bool = Field(default=False, alias="prepareRuntime")
    runtime_selection: AgentSampleRuntimeSelection | None = Field(default=None, alias="runtimeSelection")
    runtime_policy: Literal["system_default"] | None = Field(default=None, alias="runtimePolicy")

    @model_validator(mode="after")
    def validate_sample_runtime_intent(self):
        if self.runtime_policy is not None and self.runtime_selection is not None:
            raise ValueError("sample_runtime_intent_conflict")
        return self


class AgentAcceptanceCase(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    case_id: str = Field(alias="caseId", pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
    input: dict[str, Any] = Field(default_factory=dict)
    sensitive_inputs: dict[str, str] = Field(
        default_factory=dict, alias="sensitiveInputs", repr=False
    )

    @field_validator("sensitive_inputs")
    @classmethod
    def validate_sensitive_inputs(cls, value: dict[str, str]) -> dict[str, str]:
        normalized: dict[str, str] = {}
        for name, item in value.items():
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"sensitiveInputs.{name} must not be blank")
            normalized[str(name)] = item.strip()
        return normalized


class AgentAcceptanceCampaignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    expected_revision: int = Field(alias="expectedRevision", ge=1)
    request_id: str = Field(alias="requestId", min_length=1, max_length=100)
    cases: list[AgentAcceptanceCase] = Field(min_length=1, max_length=5)
    runtime_model_id: str | None = Field(default=None, alias="runtimeModelId", min_length=1, max_length=128)

    @field_validator("cases")
    @classmethod
    def validate_case_ids(cls, value: list[AgentAcceptanceCase]) -> list[AgentAcceptanceCase]:
        identifiers = [item.case_id for item in value]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("caseId must be unique within an acceptance campaign")
        return value


class AgentStaticValidationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    expected_revision: int | None = Field(default=None, alias="expectedRevision", ge=1)


class AgentPublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    expected_revision: int = Field(alias="expectedRevision", ge=1)
    request_id: str = Field(alias="requestId", min_length=1, max_length=100)
    target_version: str = Field(alias="targetVersion", pattern=r"^\d+\.\d+\.\d+$")
    activate: bool = False
    validation_report_digest: str | None = Field(
        default=None, alias="validationReportDigest", pattern=r"^sha256:[0-9a-f]{64}$"
    )


class AgentVersionDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    bump: Literal["patch", "minor", "major"] = "patch"
    expected_version: str = Field(alias="expectedVersion", pattern=r"^\d+\.\d+\.\d+$")
    expected_agent_hash: str = Field(
        alias="expectedAgentHash", pattern=r"^sha256:[0-9a-f]{64}$"
    )


class AgentSiteRefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    request_id: str = Field(alias="requestId", min_length=1, max_length=100)


class AgentCatalogModuleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    module: Literal["CO", "Common", "FI", "MM", "PP", "SD"]
    expected_version: str = Field(alias="expectedVersion", pattern=r"^\d+\.\d+\.\d+$")
    expected_agent_hash: str = Field(
        alias="expectedAgentHash", pattern=r"^sha256:[0-9a-f]{64}$"
    )
    expected_catalog_revision: int = Field(alias="expectedCatalogRevision", ge=1)


class AgentLifecycleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    expected_version: str = Field(alias="expectedVersion", pattern=r"^\d+\.\d+\.\d+$")
    expected_agent_hash: str = Field(
        alias="expectedAgentHash", pattern=r"^sha256:[0-9a-f]{64}$"
    )
    reason: str | None = Field(default=None, max_length=500)


class AgentActivateRequest(AgentLifecycleRequest):
    version: str | None = Field(default=None, pattern=r"^\d+\.\d+\.\d+$")


class AgentDraftActivationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    request_id: str = Field(alias="requestId", min_length=1, max_length=100)
    expected_revision: int = Field(alias="expectedRevision", ge=1)
    expected_version: str = Field(alias="expectedVersion", pattern=r"^\d+\.\d+\.\d+$")
    expected_agent_hash: str = Field(alias="expectedAgentHash", pattern=r"^sha256:[0-9a-f]{64}$")
    target_version: str = Field(alias="targetVersion", pattern=r"^\d+\.\d+\.\d+$")
    expected_target_digest: str = Field(alias="expectedTargetDigest", pattern=r"^sha256:[0-9a-f]{64}$")
    reason: str | None = Field(default=None, max_length=500)


class AgentDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    expected_version: str = Field(alias="expectedVersion", pattern=r"^\d+\.\d+\.\d+$")
    expected_agent_hash: str = Field(
        alias="expectedAgentHash", pattern=r"^sha256:[0-9a-f]{64}$"
    )
    confirm_agent_id: str = Field(alias="confirmAgentId", min_length=1, max_length=80)


class WorkflowDraftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: dict[str, str] = Field(
        default_factory=lambda: {"zh": "未命名工作流", "en": "Untitled workflow"}
    )
    description: dict[str, str] = Field(default_factory=lambda: {"zh": "", "en": ""})
    workflow: dict[str, Any] | None = None
    requestId: str | None = Field(default=None, min_length=1, max_length=128)


class WorkflowAssistantReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["workflow_field", "diagnostic"]
    draftId: str
    revision: int = Field(ge=1)
    path: str = Field(min_length=1, max_length=500)
    comment: str | None = Field(default=None, min_length=1, max_length=2000)
    objectId: str | None = Field(default=None, min_length=1, max_length=500)
    objectKind: Literal["node", "connection"] | None = None

    @model_validator(mode="after")
    def annotation_binding(self) -> "WorkflowAssistantReference":
        if self.comment is not None:
            self.comment = self.comment.strip()
            if not self.comment:
                raise ValueError("annotation comment must not be blank")
        if (self.objectId is None) != (self.objectKind is None):
            raise ValueError("objectId and objectKind must be supplied together")
        return self


class WorkflowCompositionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requirement: str = Field(min_length=1, max_length=12_000)
    locale: Literal["zh", "en"] = "zh"

    @model_validator(mode="after")
    def strip_requirement(self) -> "WorkflowCompositionCreate":
        self.requirement = self.requirement.strip()
        if not self.requirement:
            raise ValueError("requirement must not be blank")
        return self


class WorkflowCompositionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input: str = Field(min_length=1, max_length=4_000)
    clarificationDisposition: Literal["defer"] | None = None
    expectedRevision: int | None = Field(default=None, ge=1)
    expectedQuestion: str | None = Field(default=None, max_length=12_000)

    @model_validator(mode="after")
    def strip_input(self) -> "WorkflowCompositionInput":
        self.input = self.input.strip()
        if not self.input:
            raise ValueError("input must not be blank")
        return self


class WorkflowFeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    base_turn: int = Field(alias="baseTurn", ge=1)
    base_revision: int = Field(alias="baseRevision", ge=1)
    feedback: str = Field(min_length=1, max_length=12_000)
    feedback_type_hint: Literal[
        "goal_scope",
        "stage_or_agent",
        "mapping",
        "condition",
        "output_or_completeness",
        "validation_input",
        "validation_expectation",
        "agent_capability",
        "presentation",
        "new_intent",
    ] | None = Field(default=None, alias="feedbackTypeHint")
    locale: Literal["zh", "en"] = "zh"
    validation_run_id: str | None = Field(default=None, alias="validationRunId")
    request_id: str | None = Field(default=None, alias="requestId", min_length=1, max_length=128)
    intent: Literal["explain", "revise"] | None = None
    execution_mode: Literal["restricted", "full_access"] = Field(default="restricted", alias="executionMode")
    trusted_local_confirmed: bool = Field(default=False, alias="trustedLocalConfirmed")
    budget_seconds: int = Field(default=3600, ge=1, le=3600, alias="budgetSeconds")
    references: list[WorkflowAssistantReference] = Field(default_factory=list, max_length=20)
    allowed_change_paths: list[str] | None = Field(default=None, alias="allowedChangePaths", min_length=1, max_length=20)
    reply_to_clarification_id: str | None = Field(default=None, alias="replyToClarificationId", max_length=150)
    clarification_disposition: Literal["defer"] | None = Field(default=None, alias="clarificationDisposition")

    @model_validator(mode="after")
    def strip_feedback(self) -> "WorkflowFeedbackRequest":
        if self.clarification_disposition and (not self.reply_to_clarification_id or self.references or self.allowed_change_paths):
            raise ValueError("defer must only answer a bound clarification")
        self.feedback = self.feedback.strip()
        if not self.feedback:
            raise ValueError("feedback must not be blank")
        if self.intent and not self.request_id:
            raise ValueError("workflow authoring v2 requires requestId")
        if self.allowed_change_paths is not None:
            from .workflow_candidate import checked_scope
            checked_scope(self.allowed_change_paths, [r.model_dump() for r in self.references], intent=self.intent)
        return self


class WorkflowFeedbackInput(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    base_turn: int = Field(alias="baseTurn", ge=1)
    input: str = Field(min_length=1, max_length=4_000)
    clarificationDisposition: Literal["defer"] | None = None
    expectedRevision: int | None = Field(default=None, ge=1)
    expectedQuestion: str | None = Field(default=None, max_length=12_000)

    @model_validator(mode="after")
    def strip_input(self) -> "WorkflowFeedbackInput":
        self.input = self.input.strip()
        if not self.input:
            raise ValueError("input must not be blank")
        return self


class WorkflowDesignAccept(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    base_turn: int = Field(alias="baseTurn", ge=1)
    revision: int = Field(ge=1)
    workflow_hash: str = Field(alias="workflowHash", pattern=r"^sha256:[0-9a-f]{64}$")


class WorkflowValidationAccept(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    validation_run_id: str = Field(alias="validationRunId", min_length=1)
    validation_report_digest: str = Field(
        alias="validationReportDigest", pattern=r"^sha256:[0-9a-f]{64}$"
    )
    accepted_gap_codes: list[str] = Field(default_factory=list, alias="acceptedGapCodes")


class WorkflowUndoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    base_turn: int = Field(alias="baseTurn", ge=1)
    base_revision: int = Field(alias="baseRevision", ge=1)
    target_revision: int = Field(alias="targetRevision", ge=1)


class WorkflowDraftUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(alias="expectedRevision", ge=1)
    workflow: dict[str, Any]


class WorkflowValidationExpectation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    output: str = Field(min_length=1, pattern=r"^[A-Za-z][A-Za-z0-9_]{0,127}$")
    operator: Literal["equals", "one_of", "exists", "non_empty", "decimal_within"]
    expected: Any = None
    tolerance: str | int | float | None = None

    @model_validator(mode="after")
    def validate_expectation_shape(self) -> "WorkflowValidationExpectation":
        if self.operator in {"equals", "decimal_within"} and "expected" not in self.model_fields_set:
            raise ValueError(f"expected is required for {self.operator}")
        if self.operator == "one_of" and (
            "expected" not in self.model_fields_set
            or not isinstance(self.expected, list)
            or not self.expected
        ):
            raise ValueError("one_of requires a non-empty expected array")
        if self.operator == "decimal_within" and self.tolerance is None:
            raise ValueError("decimal_within requires tolerance")
        if self.operator != "decimal_within" and self.tolerance is not None:
            raise ValueError("tolerance is only valid for decimal_within")
        if self.operator in {"exists", "non_empty"} and "expected" in self.model_fields_set:
            raise ValueError(f"expected is not valid for {self.operator}")
        return self


class WorkflowValidationRequest(BaseModel):
    ai_review: bool = Field(default=False, alias="aiReview", strict=True)
    expected_revision: int | None = Field(default=None, alias="expectedRevision", gt=0)
    request_id: str | None = Field(default=None, alias="requestId", min_length=1, max_length=128)
    model_config = ConfigDict(extra="forbid")

    auto_discover: bool = Field(default=True, alias="autoDiscover")
    input: dict[str, Any] = Field(default_factory=dict)
    expectations: list[WorkflowValidationExpectation] = Field(default_factory=list)


class WorkflowPublishRequest(BaseModel):
    confirm_mail_body: bool = Field(default=False, alias="confirmMailBody")
    model_config = ConfigDict(extra="forbid")

    request_id: str | None = Field(default=None, alias="requestId", min_length=1, max_length=128)
    expected_revision: int | None = Field(default=None, alias="expectedRevision", gt=0)
    acknowledge_inconclusive: bool = Field(default=False, alias="acknowledgeInconclusive")
    validation_run_id: str | None = Field(default=None, alias="validationRunId")
    validation_report_digest: str | None = Field(
        default=None,
        alias="validationReportDigest",
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    accepted_gap_codes: list[str] = Field(default_factory=list, alias="acceptedGapCodes")


class WorkflowVersionDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bump: Literal["patch", "minor", "major"] = "patch"
    expected_version: str = Field(alias="expectedVersion", pattern=r"^\d+\.\d+\.\d+$")
    expected_workflow_hash: str = Field(
        alias="expectedWorkflowHash", pattern=r"^sha256:[0-9a-f]{64}$"
    )


class WorkflowLifecycleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: str = Field(alias="expectedVersion", pattern=r"^\d+\.\d+\.\d+$")
    expected_workflow_hash: str = Field(
        alias="expectedWorkflowHash", pattern=r"^sha256:[0-9a-f]{64}$"
    )
    reason: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def strip_reason(self) -> "WorkflowLifecycleRequest":
        self.reason = self.reason.strip() if self.reason else None
        return self


class WorkflowDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: str = Field(alias="expectedVersion", pattern=r"^\d+\.\d+\.\d+$")
    expected_workflow_hash: str = Field(
        alias="expectedWorkflowHash", pattern=r"^sha256:[0-9a-f]{64}$"
    )
    confirm_workflow_id: str = Field(alias="confirmWorkflowId", min_length=1, max_length=128)


class WorkflowDraftRecord(BaseModel):
    draft_id: str
    status: Literal[
        "planning",
        "waiting_input",
        "needs_agents",
        "needs_integrations",
        "draft",
        "invalid",
        "validated",
        "inconclusive",
        "needs_review",
        "published",
    ]
    revision: int
    workflow: dict[str, Any]
    path: str
    thread_id: str | None = None
    validation_run_id: str | None = None
    composition: dict[str, Any] = Field(default_factory=dict)
    validation: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    updated_at: str


class RoleMatchingSessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    paths: list[str] = Field(default_factory=list, max_length=100)
    role_description: str | None = Field(
        default=None, alias="roleDescription", max_length=12_000
    )
    locale: Literal["zh", "en"] = "zh"
    consent_to_runtime: bool = Field(alias="consentToRuntime")

    @model_validator(mode="after")
    def normalize_paths(self) -> "RoleMatchingSessionCreate":
        self.paths = [value.strip() for value in self.paths]
        self.role_description = (
            self.role_description.strip() if self.role_description is not None else None
        ) or None
        if any(not value for value in self.paths):
            raise ValueError("paths must not contain blank entries")
        if not self.paths and not self.role_description:
            raise ValueError("paths or roleDescription must be provided")
        if not self.consent_to_runtime:
            raise ValueError("consentToRuntime must be true")
        return self


class RoleMatchingPreflightRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    paths: list[str] = Field(default_factory=list, max_length=100)
    role_description: str | None = Field(
        default=None, alias="roleDescription", max_length=12_000
    )

    @model_validator(mode="after")
    def normalize_paths(self) -> "RoleMatchingPreflightRequest":
        self.paths = [value.strip() for value in self.paths]
        self.role_description = (
            self.role_description.strip() if self.role_description is not None else None
        ) or None
        if any(not value for value in self.paths):
            raise ValueError("paths must not contain blank entries")
        if not self.paths and not self.role_description:
            raise ValueError("paths or roleDescription must be provided")
        return self


class RoleMatchingFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    base_revision: int = Field(alias="baseRevision", ge=1)
    message: str = Field(min_length=1, max_length=12_000)
    rematch_mode: Literal["incremental", "full"] = Field(
        default="incremental", alias="rematchMode"
    )
    added_paths: list[str] = Field(default_factory=list, alias="addedPaths", max_length=100)
    added_role_description: str | None = Field(
        default=None, alias="addedRoleDescription", max_length=12_000
    )
    excluded_document_ids: list[str] = Field(
        default_factory=list, alias="excludedDocumentIds", max_length=500
    )

    @model_validator(mode="after")
    def normalize_values(self) -> "RoleMatchingFeedback":
        self.message = self.message.strip()
        self.added_paths = [value.strip() for value in self.added_paths]
        self.added_role_description = (
            self.added_role_description.strip()
            if self.added_role_description is not None
            else None
        ) or None
        if not self.message or any(not value for value in self.added_paths):
            raise ValueError("feedback values must not be blank")
        return self


class RoleMatchingWorkflowDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    revision: int = Field(ge=1)
    expected_catalog_digest: str = Field(alias="expectedCatalogDigest", min_length=1)
