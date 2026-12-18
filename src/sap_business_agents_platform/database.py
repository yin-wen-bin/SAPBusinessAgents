from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from pathlib import Path
from threading import RLock, local
from contextlib import contextmanager, nullcontext
from typing import Any, Literal

from .models import (
    DraftRecord,
    RunCreate,
    RunEvent,
    RunMode,
    RunProgress,
    RunRecord,
    RunResult,
    RunStatus,
    RuntimeSnapshot,
    WorkflowDraftRecord,
    utc_now,
)


def _serving_source_digest():
    # Capture the binding of the process creating this run, never infer a
    # historical version by looking at today's active deployment pointer.
    from .startup_control import startup_projection
    binding = startup_projection()
    return binding.get("source_digest") if binding.get("verified") else None


class RunStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._free_query_connection = local()
        self._initialize()

    def runtime_authentication_blockers(self, provider_id: str) -> list[dict]:
        """Read existing activity only. No schema changes or deterministic-run lock."""
        result = []
        with self._connect() as connection:
            # Pending general-assistant turns may not yet have frozen a provider.
            for row in connection.execute("SELECT turn_id FROM work_assistant_turns WHERE status IN ('queued','running')"):
                result.append({"code":"runtime_authentication_business_active","task_id":row[0]})
            for table, key in (("runs", "run_id"), ("role_matching_sessions", "session_id"),
                               ("agent_acceptance_campaigns", "campaign_id")):
                # Table/column identifiers are constants, not request input.
                rows = connection.execute(f"SELECT * FROM {table} WHERE status IN ('queued','running','cancelling','cleanup_pending','planning','executing','summarizing','reviewing')").fetchall()
                for row in rows:
                    if table == "runs" and row["mode"] != "free_query":
                        continue
                    binding = _load(row["runtime_json"], {})
                    if binding.get("provider_id", "codex") == provider_id:
                        result.append({"code": "runtime_authentication_business_active", "task_id": row[key]})
            # Operations do not all carry a Runtime. Unknown active authoring
            # bindings conservatively block credential mutation for both SDKs.
            rows = connection.execute("SELECT operation_id,kind,detail_json FROM agent_draft_operations WHERE status IN ('queued','running','cancelling','cleanup_pending')").fetchall()
            for row in rows:
                if row["kind"] in {"publish", "activate", "refresh_site"}:
                    continue
                binding = _load(row["detail_json"], {}).get("runtime") or {}
                if not binding or binding.get("provider_id") == provider_id:
                    result.append({"code": "runtime_authentication_business_active", "task_id": row["operation_id"]})
        for draft in self.list_workflow_drafts():
            assistant = (draft.composition or {}).get("assistant_v2") or {}
            binding = assistant.get("runtime_snapshot") or {}
            if any(r.get("status") in {"running", "cancelling", "cleanup_pending"} for r in assistant.get("rounds", [])):
                if not binding or binding.get("provider_id") == provider_id:
                    result.append({"code": "runtime_authentication_business_active", "task_id": draft.draft_id})
        return result

    def _connect(self) -> sqlite3.Connection:
        owned = getattr(self._free_query_connection, 'value', None)
        if owned is not None:
            return nullcontext(owned)
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def atomic_free_query(self):
        """Synchronous receipt/iteration commit; never span await or SDK work."""
        with self._lock:
            if getattr(self._free_query_connection, 'value', None) is not None:
                raise RuntimeError('nested_free_query_transaction')
            with self._connect() as connection:
                connection.execute('BEGIN IMMEDIATE')
                self._free_query_connection.value = connection
                try:
                    yield
                finally:
                    self._free_query_connection.value = None

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS work_assistant_turns (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL, request_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL UNIQUE, input_hash TEXT NOT NULL,
                    status TEXT NOT NULL, payload_json TEXT NOT NULL,
                    candidate_json TEXT, sources_json TEXT NOT NULL DEFAULT '[]',
                    UNIQUE(session_id,request_id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS work_assistant_one_active
                    ON work_assistant_turns(session_id) WHERE status IN ('queued','running');
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    agent_id TEXT,
                    query TEXT,
                    query_origin TEXT CHECK(query_origin IN ('user', 'system')),
                    input_json TEXT NOT NULL,
                    plan_json TEXT,
                    result_json TEXT,
                    thread_id TEXT,
                    error_json TEXT,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    progress_json TEXT,
                    runtime_json TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES runs(run_id)
                );
                CREATE INDEX IF NOT EXISTS events_run_sequence ON events(run_id, sequence);
                CREATE TABLE IF NOT EXISTS run_secret_bindings (
                    secret_ref TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    field_name TEXT NOT NULL,
                    protected_value BLOB NOT NULL,
                    hmac_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    deleted_at TEXT,
                    FOREIGN KEY(run_id) REFERENCES runs(run_id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS run_secret_field
                    ON run_secret_bindings(run_id, field_name);
                CREATE TABLE IF NOT EXISTS structured_artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    format TEXT NOT NULL,
                    row_count INTEGER NOT NULL,
                    byte_count INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    classification TEXT NOT NULL,
                    hashed_indexes_json TEXT NOT NULL,
                    path TEXT NOT NULL,
                    protected_key BLOB NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    deleted_at TEXT,
                    deletion_reason TEXT,
                    FOREIGN KEY(run_id) REFERENCES runs(run_id)
                );
                CREATE INDEX IF NOT EXISTS structured_artifacts_run
                    ON structured_artifacts(run_id, created_at);
                CREATE TABLE IF NOT EXISTS artifact_reveal_tokens (
                    token_hash TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    artifact_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    artifact_sha256 TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    consumed_at TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(artifact_id) REFERENCES structured_artifacts(artifact_id)
                );
                CREATE TABLE IF NOT EXISTS free_query_sessions (
                    session_id TEXT PRIMARY KEY,
                    original_query TEXT NOT NULL,
                    runtime_json TEXT NOT NULL,
                    thread_id TEXT,
                    status TEXT NOT NULL,
                    current_iteration INTEGER NOT NULL,
                    accepted_iteration INTEGER,
                    accepted_result_digest TEXT,
                    accepted_at TEXT,
                    draft_id TEXT,
                    pending_feedback_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS free_query_history_settings (
                    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                    retention_days INTEGER NOT NULL CHECK(retention_days > 0)
                );
                INSERT OR IGNORE INTO free_query_history_settings VALUES (1, 30);
                CREATE TABLE IF NOT EXISTS free_query_history_cleanup (
                    history_id TEXT PRIMARY KEY,
                    session_id TEXT,
                    run_ids_json TEXT NOT NULL,
                    feedback_ids_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                );
                CREATE TABLE IF NOT EXISTS free_query_history_expired_runs (
                    run_id TEXT PRIMARY KEY,
                    history_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS free_query_feedback_requests (
                    feedback_request_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    base_iteration INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    feedback TEXT NOT NULL,
                    feedback_type_hint TEXT,
                    locale TEXT NOT NULL,
                    supplemental_input TEXT,
                    decision_json TEXT NOT NULL DEFAULT '{}',
                    run_id TEXT,
                    event_sequence INTEGER NOT NULL DEFAULT 0,
                    error_json TEXT,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT,
                    FOREIGN KEY(session_id) REFERENCES free_query_sessions(session_id)
                );
                CREATE INDEX IF NOT EXISTS free_query_feedback_session
                    ON free_query_feedback_requests(session_id, created_at);
                CREATE TABLE IF NOT EXISTS free_query_feedback_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    feedback_request_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(feedback_request_id)
                        REFERENCES free_query_feedback_requests(feedback_request_id)
                );
                CREATE INDEX IF NOT EXISTS free_query_feedback_event_sequence
                    ON free_query_feedback_events(feedback_request_id, sequence);
                CREATE TABLE IF NOT EXISTS free_query_iterations (
                    session_id TEXT NOT NULL,
                    iteration INTEGER NOT NULL,
                    run_id TEXT NOT NULL UNIQUE,
                    parent_iteration INTEGER,
                    feedback TEXT NOT NULL DEFAULT '',
                    feedback_type TEXT,
                    execution_action TEXT NOT NULL,
                    decision_json TEXT NOT NULL DEFAULT '{}',
                    plan_digest TEXT,
                    result_digest TEXT,
                    source_run_id TEXT,
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    PRIMARY KEY(session_id, iteration),
                    FOREIGN KEY(session_id) REFERENCES free_query_sessions(session_id),
                    FOREIGN KEY(run_id) REFERENCES runs(run_id)
                );
                CREATE INDEX IF NOT EXISTS free_query_iterations_run
                    ON free_query_iterations(run_id);
                CREATE TABLE IF NOT EXISTS free_query_evidence_links (
                    run_id TEXT NOT NULL,
                    evidence_ref TEXT NOT NULL,
                    source_run_id TEXT NOT NULL,
                    source_evidence_ref TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(run_id, evidence_ref),
                    FOREIGN KEY(run_id) REFERENCES runs(run_id)
                );
                CREATE TABLE IF NOT EXISTS drafts (
                    draft_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    path TEXT NOT NULL,
                    origin_json TEXT NOT NULL DEFAULT '{}',
                    validation_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS workflow_drafts (
                    draft_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    workflow_json TEXT NOT NULL,
                    path TEXT NOT NULL,
                    thread_id TEXT,
                    validation_run_id TEXT,
                    composition_json TEXT NOT NULL DEFAULT '{}',
                    validation_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS workflow_revisions (
                    draft_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    workflow_json TEXT NOT NULL,
                    diff_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(draft_id, revision)
                );
                CREATE TABLE IF NOT EXISTS workflow_run_snapshots (
                    run_id TEXT PRIMARY KEY,
                    workflow_json TEXT NOT NULL,
                    validation_draft_id TEXT,
                    validation_revision INTEGER,
                    FOREIGN KEY(run_id) REFERENCES runs(run_id)
                );
                CREATE TABLE IF NOT EXISTS workflow_conversation_turns (
                    draft_id TEXT NOT NULL,
                    turn INTEGER NOT NULL,
                    parent_turn INTEGER,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    user_message TEXT,
                    feedback_type TEXT,
                    action TEXT,
                    decision_json TEXT NOT NULL DEFAULT '{}',
                    base_revision INTEGER,
                    result_revision INTEGER,
                    proposal_digest TEXT,
                    workflow_hash TEXT,
                    diff_json TEXT NOT NULL DEFAULT '[]',
                    validation_run_id TEXT,
                    validation_report_digest TEXT,
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    PRIMARY KEY(draft_id, turn),
                    FOREIGN KEY(draft_id) REFERENCES workflow_drafts(draft_id)
                );
                CREATE INDEX IF NOT EXISTS workflow_conversation_validation
                    ON workflow_conversation_turns(validation_run_id);
                CREATE TABLE IF NOT EXISTS workflow_management_events (
                    event_id TEXT PRIMARY KEY,
                    workflow_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    from_version TEXT,
                    to_version TEXT,
                    workflow_hash TEXT,
                    branch TEXT,
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS workflow_management_events_workflow
                    ON workflow_management_events(workflow_id, created_at);
                CREATE TABLE IF NOT EXISTS agent_authoring_drafts (
                    draft_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    path TEXT NOT NULL,
                    thread_id TEXT,
                    source_version TEXT,
                    source_hash TEXT,
                    target_version TEXT,
                    risk_class TEXT NOT NULL DEFAULT 'behavior_change',
                    validation_run_id TEXT,
                    validation_json TEXT NOT NULL DEFAULT '{}',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS agent_draft_creation_keys (
                    creation_key TEXT PRIMARY KEY,
                    draft_id TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS agent_draft_creation_progress (
                    creation_key TEXT PRIMARY KEY,
                    draft_id TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS agent_draft_imports (
                    source_draft_id TEXT PRIMARY KEY,
                    managed_draft_id TEXT NOT NULL UNIQUE,
                    source_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS agent_authoring_agent
                    ON agent_authoring_drafts(agent_id, updated_at);
                CREATE TABLE IF NOT EXISTS agent_authoring_revisions (
                    draft_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    package_json TEXT NOT NULL,
                    diff_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(draft_id, revision),
                    FOREIGN KEY(draft_id) REFERENCES agent_authoring_drafts(draft_id)
                );
                CREATE TABLE IF NOT EXISTS agent_authoring_ui_state (
                    draft_id TEXT PRIMARY KEY,
                    last_step TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(draft_id) REFERENCES agent_authoring_drafts(draft_id)
                );
                CREATE TABLE IF NOT EXISTS agent_conversation_turns (
                    draft_id TEXT NOT NULL,
                    turn INTEGER NOT NULL,
                    parent_turn INTEGER,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    user_message TEXT,
                    decision_json TEXT NOT NULL DEFAULT '{}',
                    base_revision INTEGER,
                    result_revision INTEGER,
                    diff_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    request_id TEXT,
                    input_hash TEXT,
                    PRIMARY KEY(draft_id, turn),
                    FOREIGN KEY(draft_id) REFERENCES agent_authoring_drafts(draft_id)
                );
                CREATE TABLE IF NOT EXISTS agent_conversation_events (
                    draft_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    turn INTEGER,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(draft_id, sequence),
                    FOREIGN KEY(draft_id) REFERENCES agent_authoring_drafts(draft_id)
                );
                CREATE TABLE IF NOT EXISTS agent_validation_attempts (
                    draft_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    report_json TEXT NOT NULL DEFAULT '{}',
                    report_digest TEXT,
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    PRIMARY KEY(draft_id, run_id)
                );
                CREATE TABLE IF NOT EXISTS agent_acceptance_campaigns (
                    campaign_id TEXT PRIMARY KEY,
                    draft_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    operation_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    acceptance_mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    runtime_json TEXT NOT NULL DEFAULT '{}',
                    digests_json TEXT NOT NULL DEFAULT '{}',
                    report_json TEXT NOT NULL DEFAULT '{}',
                    report_digest TEXT,
                    artifact_dir TEXT,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    updated_at TEXT NOT NULL,
                    UNIQUE(draft_id, request_id)
                );
                CREATE INDEX IF NOT EXISTS agent_acceptance_campaign_draft
                    ON agent_acceptance_campaigns(draft_id, created_at);
                CREATE TABLE IF NOT EXISTS agent_acceptance_cases (
                    campaign_id TEXT NOT NULL,
                    case_id TEXT NOT NULL,
                    case_order INTEGER NOT NULL,
                    input_json TEXT NOT NULL DEFAULT '{}',
                    sensitive_fingerprints_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    baseline_run_id TEXT,
                    free_query_run_id TEXT,
                    fixed_agent_run_id TEXT,
                    result_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(campaign_id, case_id),
                    FOREIGN KEY(campaign_id) REFERENCES agent_acceptance_campaigns(campaign_id)
                );
                CREATE TABLE IF NOT EXISTS agent_acceptance_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    campaign_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    data_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    UNIQUE(campaign_id, sequence),
                    FOREIGN KEY(campaign_id) REFERENCES agent_acceptance_campaigns(campaign_id)
                );
                CREATE TABLE IF NOT EXISTS agent_draft_operations (
                    operation_id TEXT PRIMARY KEY,
                    draft_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    request_id TEXT,
                    input_hash TEXT,
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS agent_draft_active_operation
                    ON agent_draft_operations(draft_id)
                    WHERE status IN ('queued', 'running', 'cancelling');
                CREATE UNIQUE INDEX IF NOT EXISTS agent_draft_operation_request
                    ON agent_draft_operations(draft_id, request_id)
                    WHERE request_id IS NOT NULL;
                CREATE TABLE IF NOT EXISTS agent_management_events (
                    event_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    from_version TEXT,
                    to_version TEXT,
                    agent_hash TEXT,
                    branch TEXT,
                    commit_sha TEXT,
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS agent_management_events_agent
                    ON agent_management_events(agent_id, created_at);
                CREATE TABLE IF NOT EXISTS agent_published_identities (
                    agent_id TEXT PRIMARY KEY,
                    registered_at TEXT NOT NULL
                );
                INSERT OR IGNORE INTO agent_published_identities(agent_id, registered_at)
                    SELECT agent_id, MIN(created_at) FROM agent_management_events
                    WHERE action IN ('published', 'deleted') GROUP BY agent_id;
                CREATE TABLE IF NOT EXISTS agent_run_snapshots (
                    run_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    agent_version TEXT NOT NULL,
                    agent_digest TEXT NOT NULL,
                    manifest_json TEXT NOT NULL,
                    rules_source TEXT,
                    validation_draft_id TEXT,
                    validation_revision INTEGER,
                    FOREIGN KEY(run_id) REFERENCES runs(run_id)
                );
                CREATE TABLE IF NOT EXISTS role_matching_sessions (
                    session_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    locale TEXT NOT NULL,
                    paths_json TEXT NOT NULL,
                    runtime_json TEXT NOT NULL,
                    thread_id TEXT,
                    consent_to_runtime INTEGER NOT NULL,
                    current_revision INTEGER NOT NULL DEFAULT 0,
                    active_job_id TEXT,
                    event_sequence INTEGER NOT NULL DEFAULT 0,
                    error_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                CREATE TABLE IF NOT EXISTS role_matching_documents (
                    session_id TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    name TEXT NOT NULL,
                    extension TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    modified_at TEXT NOT NULL,
                    paths_json TEXT NOT NULL,
                    parser_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    issue_json TEXT,
                    chunk_count INTEGER NOT NULL,
                    cache_path TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    excluded INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(session_id, document_id),
                    FOREIGN KEY(session_id) REFERENCES role_matching_sessions(session_id)
                );
                CREATE INDEX IF NOT EXISTS role_matching_documents_hash
                    ON role_matching_documents(session_id, sha256);
                CREATE TABLE IF NOT EXISTS role_matching_chunks (
                    session_id TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    chunk_id TEXT NOT NULL,
                    locator_json TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    cache_path TEXT NOT NULL,
                    PRIMARY KEY(session_id, document_id, chunk_id)
                );
                CREATE TABLE IF NOT EXISTS role_matching_revisions (
                    session_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    parent_revision INTEGER,
                    mode TEXT NOT NULL,
                    catalog_digest TEXT NOT NULL,
                    document_ids_json TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    result_digest TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL,
                    PRIMARY KEY(session_id, revision)
                );
                CREATE TABLE IF NOT EXISTS role_matching_turns (
                    session_id TEXT NOT NULL,
                    turn INTEGER NOT NULL,
                    base_revision INTEGER,
                    result_revision INTEGER,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    message TEXT,
                    rematch_mode TEXT,
                    added_paths_json TEXT NOT NULL DEFAULT '[]',
                    excluded_document_ids_json TEXT NOT NULL DEFAULT '[]',
                    decision_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    PRIMARY KEY(session_id, turn)
                );
                CREATE TABLE IF NOT EXISTS role_matching_jobs (
                    session_id TEXT NOT NULL,
                    job_id TEXT PRIMARY KEY,
                    turn INTEGER NOT NULL,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    completed_at TEXT
                );
                CREATE TABLE IF NOT EXISTS role_matching_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS role_matching_events_sequence
                    ON role_matching_events(session_id, sequence);
                CREATE TABLE IF NOT EXISTS execution_jobs (
                    job_id TEXT PRIMARY KEY,
                    workload_class TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 100,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    lease_owner TEXT,
                    lease_expires_at TEXT,
                    heartbeat_at TEXT,
                    error_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                CREATE INDEX IF NOT EXISTS execution_jobs_claim
                    ON execution_jobs(workload_class, status, priority, created_at);
                CREATE INDEX IF NOT EXISTS execution_jobs_subject
                    ON execution_jobs(subject_id, created_at);
                CREATE TABLE IF NOT EXISTS harness_tool_calls (
                    call_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    safe_input_json TEXT NOT NULL,
                    output_json TEXT,
                    evidence_ref TEXT,
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    UNIQUE(run_id, tool_name, request_hash),
                    FOREIGN KEY(run_id) REFERENCES runs(run_id)
                );
                CREATE INDEX IF NOT EXISTS harness_calls_run
                    ON harness_tool_calls(run_id, created_at);
                CREATE TABLE IF NOT EXISTS harness_state (
                    run_id TEXT PRIMARY KEY,
                    state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES runs(run_id)
                );
                CREATE TABLE IF NOT EXISTS harness_tool_candidates (
                    run_id TEXT NOT NULL,
                    candidate_id TEXT NOT NULL,
                    candidate_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(run_id, candidate_id),
                    FOREIGN KEY(run_id) REFERENCES runs(run_id)
                );
                """
            )
            columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(runs)").fetchall()
            }
            for name in ("workflow_id", "parent_run_id", "node_id", "platform_source_digest"):
                if name not in columns:
                    connection.execute(f"ALTER TABLE runs ADD COLUMN {name} TEXT")
            if "progress_json" not in columns:
                connection.execute("ALTER TABLE runs ADD COLUMN progress_json TEXT")
            if "runtime_json" not in columns:
                connection.execute("ALTER TABLE runs ADD COLUMN runtime_json TEXT")
            if "query_origin" not in columns:
                connection.execute("ALTER TABLE runs ADD COLUMN query_origin TEXT CHECK(query_origin IN ('user', 'system'))")
            self._migrate_query_origins(connection)
            draft_columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(drafts)").fetchall()
            }
            if "origin_json" not in draft_columns:
                connection.execute("ALTER TABLE drafts ADD COLUMN origin_json TEXT NOT NULL DEFAULT '{}'")
            workflow_columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(workflow_drafts)").fetchall()
            }
            if "composition_json" not in workflow_columns:
                connection.execute(
                    "ALTER TABLE workflow_drafts ADD COLUMN composition_json TEXT NOT NULL DEFAULT '{}'"
                )
            feedback_columns = {
                str(row[1])
                for row in connection.execute(
                    "PRAGMA table_info(free_query_feedback_requests)"
                ).fetchall()
            }
            if "event_sequence" not in feedback_columns:
                connection.execute(
                    "ALTER TABLE free_query_feedback_requests "
                    "ADD COLUMN event_sequence INTEGER NOT NULL DEFAULT 0"
                )
            conversation_columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(agent_conversation_turns)").fetchall()
            }
            for name in ("request_id", "input_hash"):
                if name not in conversation_columns:
                    connection.execute(f"ALTER TABLE agent_conversation_turns ADD COLUMN {name} TEXT")
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS agent_conversation_request "
                "ON agent_conversation_turns(draft_id, request_id) WHERE request_id IS NOT NULL"
            )

    def _migrate_query_origins(self, connection: sqlite3.Connection) -> None:
        # Old runs did not persist their initiator. Positive public-submission
        # evidence admits user queries; formal acceptance/discovery wins over it.
        connection.execute("""
            WITH roots AS (
              SELECT r.run_id, COALESCE((
                SELECT first.run_id FROM free_query_iterations current
                JOIN free_query_iterations first ON first.session_id=current.session_id
                  AND first.iteration=1 WHERE current.run_id=r.run_id
              ),r.run_id) AS root_run_id
              FROM runs r WHERE r.mode='free_query' AND r.query_origin IS NULL
            ), system_sources AS (
              SELECT run_id FROM runs WHERE run_id GLOB 'acceptance_*'
              UNION SELECT run_id FROM harness_state
                WHERE json_extract(state_json,'$.acceptance_spec') IS NOT NULL
              UNION SELECT run_id FROM events
                WHERE event_type IN ('sample_discovery_started','sample_discovery_finished')
                  OR json_extract(data_json,'$.acceptance_campaign')=1
              UNION SELECT baseline_run_id FROM agent_acceptance_cases
              UNION SELECT free_query_run_id FROM agent_acceptance_cases
              UNION SELECT operation_id FROM agent_draft_operations WHERE kind='sample_discovery'
            ), manual_sources AS (
              SELECT run_id FROM runs WHERE query_origin='user'
              UNION SELECT run_id FROM events WHERE event_type='run_queued'
                AND json_extract(data_json,'$.mode')='free_query'
            )
            UPDATE runs SET query_origin=CASE WHEN
              (SELECT root_run_id FROM roots WHERE roots.run_id=runs.run_id)
                IN (SELECT run_id FROM manual_sources)
              AND run_id NOT IN (SELECT run_id FROM system_sources WHERE run_id IS NOT NULL)
              AND (SELECT root_run_id FROM roots WHERE roots.run_id=runs.run_id)
                NOT IN (SELECT run_id FROM system_sources WHERE run_id IS NOT NULL)
              THEN 'user' ELSE 'system' END
            WHERE mode='free_query' AND query_origin IS NULL
        """)
        # Revoke old history cleanup jobs that would delete system audit runs.
        # This never removes the acceptance/discovery evidence itself.
        retired_jobs = [row[0] for row in connection.execute("""
            SELECT DISTINCT c.history_id FROM free_query_history_cleanup c
            JOIN json_each(c.run_ids_json) ids JOIN runs r ON r.run_id=ids.value
            WHERE COALESCE(r.query_origin,'system')!='user'
        """)]
        for history_id in retired_jobs:
            connection.execute("DELETE FROM free_query_history_expired_runs WHERE history_id=?", (history_id,))
            connection.execute("DELETE FROM free_query_history_cleanup WHERE history_id=?", (history_id,))

    def create_run(
        self,
        run_id: str,
        request: RunCreate,
        *,
        parent_run_id: str | None = None,
        node_id: str | None = None,
        runtime: RuntimeSnapshot | dict[str, Any] | None = None,
        query_origin: Literal["user", "system"] = "system",
    ) -> RunRecord:
        created_at = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO runs
                (run_id, mode, status, agent_id, workflow_id, parent_run_id, node_id,
                 query, input_json, created_at, progress_json, runtime_json, query_origin, platform_source_digest)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    request.mode.value,
                    RunStatus.queued.value,
                    request.agent_id,
                    request.workflow_id,
                    parent_run_id,
                    node_id,
                    request.query,
                    _dump(request.input),
                    created_at,
                    _dump(RunProgress(updated_at=created_at)),
                    _dump(runtime) if runtime is not None else None,
                    query_origin if request.mode == RunMode.free_query else None,
                    _serving_source_digest(),
                ),
            )
        return self.get_run(run_id)

    def save_run_secret(
        self,
        *,
        secret_ref: str,
        run_id: str,
        field_name: str,
        protected_value: bytes,
        hmac_descriptor: dict[str, Any],
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO run_secret_bindings
                (secret_ref, run_id, field_name, protected_value, hmac_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    secret_ref,
                    run_id,
                    field_name,
                    protected_value,
                    _dump(hmac_descriptor),
                    utc_now(),
                ),
            )

    def get_run_secret(self, run_id: str, field_name: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM run_secret_bindings
                WHERE run_id = ? AND field_name = ? AND deleted_at IS NULL""",
                (run_id, field_name),
            ).fetchone()
        if row is None:
            raise KeyError(field_name)
        return {
            "secret_ref": str(row["secret_ref"]),
            "run_id": str(row["run_id"]),
            "field_name": str(row["field_name"]),
            "protected_value": bytes(row["protected_value"]),
            "hmac": _load(row["hmac_json"], {}),
            "created_at": str(row["created_at"]),
        }

    def delete_run_secrets(self, run_id: str) -> None:
        """Crypto-shred terminal run secrets while retaining a value-free tombstone."""

        with self._lock, self._connect() as connection:
            connection.execute(
                """UPDATE run_secret_bindings
                SET protected_value = X'', deleted_at = ?
                WHERE run_id = ? AND deleted_at IS NULL""",
                (utc_now(), run_id),
            )

    def create_structured_artifact(
        self,
        *,
        artifact_id: str,
        run_id: str,
        format: str,
        row_count: int,
        byte_count: int,
        sha256: str,
        classification: str,
        hashed_indexes: list[dict[str, Any]],
        path: str,
        protected_key: bytes,
        created_at: str,
        expires_at: str,
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO structured_artifacts
                (artifact_id, run_id, format, row_count, byte_count, sha256,
                 classification, hashed_indexes_json, path, protected_key,
                 created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    artifact_id,
                    run_id,
                    format,
                    row_count,
                    byte_count,
                    sha256,
                    classification,
                    _dump(hashed_indexes),
                    path,
                    protected_key,
                    created_at,
                    expires_at,
                ),
            )

    def get_structured_artifact(self, run_id: str, artifact_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM structured_artifacts
                WHERE run_id = ? AND artifact_id = ? AND NOT EXISTS
                (SELECT 1 FROM free_query_history_expired_runs e WHERE e.run_id=structured_artifacts.run_id)""",
                (run_id, artifact_id),
            ).fetchone()
        if row is None:
            raise KeyError(artifact_id)
        return _structured_artifact_from_row(row)

    def list_structured_artifacts(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM structured_artifacts
                WHERE run_id = ? ORDER BY created_at""",
                (run_id,),
            ).fetchall()
        return [_structured_artifact_from_row(row) for row in rows]

    def delete_structured_artifact(
        self, run_id: str, artifact_id: str, *, reason: str
    ) -> None:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """UPDATE structured_artifacts
                SET protected_key = X'', path = '', deleted_at = ?, deletion_reason = ?
                WHERE run_id = ? AND artifact_id = ? AND deleted_at IS NULL""",
                (utc_now(), reason, run_id, artifact_id),
            )
        if cursor.rowcount != 1:
            self.get_structured_artifact(run_id, artifact_id)

    def save_artifact_reveal_token(
        self,
        *,
        token_hash: str,
        run_id: str,
        artifact_id: str,
        operation: str,
        artifact_sha256: str,
        expires_at: str,
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO artifact_reveal_tokens
                (token_hash, run_id, artifact_id, operation, artifact_sha256,
                 expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    token_hash,
                    run_id,
                    artifact_id,
                    operation,
                    artifact_sha256,
                    expires_at,
                    utc_now(),
                ),
            )

    def consume_artifact_reveal_token(
        self,
        *,
        token_hash: str,
        run_id: str,
        artifact_id: str,
        operation: str,
        artifact_sha256: str,
        now: str,
    ) -> bool:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """UPDATE artifact_reveal_tokens SET consumed_at = ?
                WHERE token_hash = ? AND run_id = ? AND artifact_id = ?
                  AND operation = ? AND artifact_sha256 = ?
                  AND consumed_at IS NULL AND expires_at > ?""",
                (
                    now,
                    token_hash,
                    run_id,
                    artifact_id,
                    operation,
                    artifact_sha256,
                    now,
                ),
            )
        return cursor.rowcount == 1

    def get_run(self, run_id: str) -> RunRecord:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM runs WHERE run_id = ? AND NOT EXISTS "
                "(SELECT 1 FROM free_query_history_expired_runs e WHERE e.run_id=runs.run_id)", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        return _run_from_row(row)

    def list_runs(self, limit: int = 50) -> list[RunRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM runs WHERE NOT EXISTS (SELECT 1 FROM free_query_history_expired_runs e "
                "WHERE e.run_id=runs.run_id) ORDER BY created_at DESC LIMIT ?", (max(1, min(limit, 200)),)
            ).fetchall()
        return [_run_from_row(row) for row in rows]

    def workflow_business_run_count(self, workflow_id: str) -> int:
        """Count user-started workflow runs, excluding authoring validation snapshots."""
        with self._connect() as connection:
            row = connection.execute(
                """SELECT COUNT(*) AS count
                FROM runs
                LEFT JOIN workflow_run_snapshots snapshots ON snapshots.run_id = runs.run_id
                WHERE runs.mode = ? AND runs.workflow_id = ?
                  AND snapshots.validation_draft_id IS NULL""",
                (RunMode.workflow.value, workflow_id),
            ).fetchone()
        return int(row["count"] if row else 0)

    def list_recoverable_runs(self) -> list[RunRecord]:
        statuses = (
            RunStatus.queued.value,
            RunStatus.planning.value,
            RunStatus.validating.value,
            RunStatus.running.value,
        )
        placeholders = ",".join("?" for _ in statuses)
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT * FROM runs
                WHERE status IN ({placeholders})
                ORDER BY created_at""",
                statuses,
            ).fetchall()
        return [_run_from_row(row) for row in rows]

    def list_recoverable_free_query_runs(self) -> list[RunRecord]:
        return [
            record
            for record in self.list_recoverable_runs()
            if record.mode == RunMode.free_query
        ]

    def create_free_query_session(
        self,
        *,
        session_id: str,
        run_id: str,
        original_query: str,
        runtime: dict[str, Any],
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        created_at = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO free_query_sessions
                (session_id, original_query, runtime_json, thread_id, status,
                 current_iteration, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'running', 1, ?, ?)""",
                (session_id, original_query, _dump(runtime), thread_id, created_at, created_at),
            )
            connection.execute(
                """INSERT INTO free_query_iterations
                (session_id, iteration, run_id, parent_iteration, feedback,
                 execution_action, decision_json, created_at)
                VALUES (?, 1, ?, NULL, '', 'initial', '{}', ?)""",
                (session_id, run_id, created_at),
            )
        return self.get_free_query_session(session_id)

    def create_free_query_iteration(
        self,
        *,
        session_id: str,
        iteration: int,
        run_id: str,
        parent_iteration: int,
        feedback: str,
        feedback_type: str,
        execution_action: str,
        decision: dict[str, Any],
        source_run_id: str | None = None,
    ) -> dict[str, Any]:
        created_at = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO free_query_iterations
                (session_id, iteration, run_id, parent_iteration, feedback,
                 feedback_type, execution_action, decision_json, source_run_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    session_id, iteration, run_id, parent_iteration, feedback,
                    feedback_type, execution_action, _dump(decision), source_run_id, created_at,
                ),
            )
            connection.execute(
                """UPDATE free_query_sessions
                SET status = 'running', current_iteration = ?, pending_feedback_json = NULL,
                    updated_at = ? WHERE session_id = ?""",
                (iteration, created_at, session_id),
            )
        return self.get_free_query_iteration(session_id, iteration)

    def get_free_query_session(self, session_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM free_query_sessions WHERE session_id = ? AND NOT EXISTS "
                "(SELECT 1 FROM free_query_history_cleanup c WHERE c.session_id=free_query_sessions.session_id AND c.status='pending')", (session_id,)
            ).fetchone()
        if row is None:
            raise KeyError(session_id)
        return _free_query_session_from_row(row)

    def get_free_query_session_by_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT sessions.* FROM free_query_sessions sessions
                JOIN free_query_iterations iterations
                  ON iterations.session_id = sessions.session_id
                WHERE iterations.run_id = ?""",
                (run_id,),
            ).fetchone()
        return _free_query_session_from_row(row) if row is not None else None

    def get_free_query_iteration(self, session_id: str, iteration: int) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM free_query_iterations
                WHERE session_id = ? AND iteration = ?""",
                (session_id, iteration),
            ).fetchone()
        if row is None:
            raise KeyError((session_id, iteration))
        return _free_query_iteration_from_row(row)

    def get_free_query_iteration_by_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM free_query_iterations WHERE run_id = ?", (run_id,)
            ).fetchone()
        return _free_query_iteration_from_row(row) if row is not None else None

    def list_free_query_iterations(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM free_query_iterations
                WHERE session_id = ? ORDER BY iteration""",
                (session_id,),
            ).fetchall()
        return [_free_query_iteration_from_row(row) for row in rows]

    def update_free_query_session(self, session_id: str, **values: Any) -> dict[str, Any]:
        allowed = {
            "thread_id", "status", "current_iteration", "accepted_iteration",
            "accepted_result_digest", "accepted_at", "draft_id", "pending_feedback_json",
        }
        encoded: dict[str, Any] = {}
        for key, value in values.items():
            if key == "runtime":
                encoded["runtime_json"] = _dump(value.model_dump(mode="json") if hasattr(value, "model_dump") else value)
                continue
            if key not in allowed:
                raise ValueError(f"Unsupported free-query session field: {key}")
            if key == "pending_feedback_json" and value is not None and not isinstance(value, str):
                value = _dump(value)
            encoded[key] = value
        encoded["updated_at"] = utc_now()
        assignments = ", ".join(f"{name} = ?" for name in encoded)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                f"UPDATE free_query_sessions SET {assignments} WHERE session_id = ?",
                [*encoded.values(), session_id],
            )
            if cursor.rowcount == 0:
                raise KeyError(session_id)
        return self.get_free_query_session(session_id)

    def create_free_query_feedback_request(
        self,
        *,
        feedback_request_id: str,
        session_id: str,
        base_iteration: int,
        feedback: str,
        feedback_type_hint: str | None,
        locale: str,
        submission: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        created_at = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO free_query_feedback_requests
                (feedback_request_id, session_id, base_iteration, status, phase,
                 feedback, feedback_type_hint, locale, decision_json,
                 created_at, updated_at)
                 VALUES (?, ?, ?, 'queued', 'received', ?, ?, ?, ?, ?, ?)""",
                (
                    feedback_request_id,
                    session_id,
                    base_iteration,
                    feedback,
                    feedback_type_hint,
                    locale,
                    _dump({'_submission': submission} if submission else {}),
                    created_at,
                    created_at,
                ),
            )
            event_cursor = connection.execute(
                """INSERT INTO free_query_feedback_events
                (feedback_request_id, event_type, data_json, created_at)
                VALUES (?, 'feedback_received', ?, ?)""",
                (
                    feedback_request_id,
                    _dump(
                        {
                            "session_id": session_id,
                            "base_iteration": base_iteration,
                        }
                    ),
                    created_at,
                ),
            )
            connection.execute(
                """UPDATE free_query_feedback_requests SET event_sequence = ?
                WHERE feedback_request_id = ?""",
                (int(event_cursor.lastrowid), feedback_request_id),
            )
            connection.execute(
                """UPDATE free_query_sessions
                SET status = 'reviewing_feedback',
                    pending_feedback_json = ?, updated_at = ?
                WHERE session_id = ?""",
                (
                    _dump(
                        {
                            "feedback_request_id": feedback_request_id,
                            "base_iteration": base_iteration,
                            "status": "queued",
                            "phase": "received",
                        }
                    ),
                    created_at,
                    session_id,
                ),
            )
        return self.get_free_query_feedback_request(feedback_request_id)

    def get_free_query_feedback_request(self, feedback_request_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM free_query_feedback_requests WHERE feedback_request_id = ?",
                (feedback_request_id,),
            ).fetchone()
        if row is None:
            raise KeyError(feedback_request_id)
        return _free_query_feedback_request_from_row(row)

    def active_free_query_feedback_request(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM free_query_feedback_requests
                WHERE session_id = ? AND status IN ('queued', 'reviewing', 'waiting_input', 'cancelling', 'cleanup_pending')
                ORDER BY created_at DESC LIMIT 1""",
                (session_id,),
            ).fetchone()
        return _free_query_feedback_request_from_row(row) if row is not None else None

    def list_free_query_feedback_requests(self, session_id: str) -> list[dict[str, Any]]:
        """Session-owned clarification history, including failed reviews with no new run."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM free_query_feedback_requests WHERE session_id = ? ORDER BY created_at, feedback_request_id",
                (session_id,),
            ).fetchall()
        return [_free_query_feedback_request_from_row(row) for row in rows]

    def list_recoverable_free_query_feedback_requests(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM free_query_feedback_requests
                WHERE status IN ('queued', 'reviewing') ORDER BY created_at"""
            ).fetchall()
        return [_free_query_feedback_request_from_row(row) for row in rows]

    def update_free_query_feedback_request(
        self,
        feedback_request_id: str,
        *,
        status: str | None = None,
        phase: str | None = None,
        decision: dict[str, Any] | None = None,
        run_id: str | None = None,
        error: dict[str, Any] | None = None,
        supplemental_input: str | None = None,
        cancel_requested: bool | None = None,
        completed: bool = False,
        event_type: str | None = None,
        event_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        updated_at = utc_now()
        assignments: list[str] = ["updated_at = ?"]
        values: list[Any] = [updated_at]
        for name, value in (
            ("status", status),
            ("phase", phase),
            ("run_id", run_id),
            ("supplemental_input", supplemental_input),
        ):
            if value is not None:
                assignments.append(f"{name} = ?")
                values.append(value)
        if decision is not None:
            assignments.append("decision_json = ?")
            # Request identity is platform metadata, never model-authored.
            prior = self.get_free_query_feedback_request(feedback_request_id)['decision'] or {}
            values.append(_dump({**decision, **{k: prior[k] for k in ('_submission', '_continuation') if k in prior}}))
        if error is not None:
            assignments.append("error_json = ?")
            values.append(_dump(error))
        if cancel_requested is not None:
            assignments.append("cancel_requested = ?")
            values.append(1 if cancel_requested else 0)
        if completed:
            assignments.append("completed_at = ?")
            values.append(updated_at)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                f"UPDATE free_query_feedback_requests SET {', '.join(assignments)} "
                "WHERE feedback_request_id = ?",
                [*values, feedback_request_id],
            )
            if cursor.rowcount == 0:
                raise KeyError(feedback_request_id)
            if event_type:
                event_cursor = connection.execute(
                    """INSERT INTO free_query_feedback_events
                    (feedback_request_id, event_type, data_json, created_at)
                    VALUES (?, ?, ?, ?)""",
                    (feedback_request_id, event_type, _dump(event_data or {}), updated_at),
                )
                connection.execute(
                    """UPDATE free_query_feedback_requests SET event_sequence = ?
                    WHERE feedback_request_id = ?""",
                    (int(event_cursor.lastrowid), feedback_request_id),
                )
            request = connection.execute(
                "SELECT * FROM free_query_feedback_requests WHERE feedback_request_id = ?",
                (feedback_request_id,),
            ).fetchone()
            session_id = str(request["session_id"])
            connection.execute(
                """UPDATE free_query_sessions
                SET pending_feedback_json = ?, updated_at = ? WHERE session_id = ?""",
                (
                    _dump(
                        {
                            "feedback_request_id": feedback_request_id,
                            "base_iteration": int(request["base_iteration"]),
                            "status": str(request["status"]),
                            "phase": str(request["phase"]),
                            "run_id": request["run_id"],
                            "decision": _load(request["decision_json"], {}),
                            "error": _load(request["error_json"], None),
                        }
                    ),
                    updated_at,
                    session_id,
                ),
            )
        return self.get_free_query_feedback_request(feedback_request_id)

    def free_query_feedback_events_after(
        self, feedback_request_id: str, sequence: int = 0
    ) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM free_query_feedback_events
                WHERE feedback_request_id = ? AND sequence > ? ORDER BY sequence""",
                (feedback_request_id, max(0, sequence)),
            ).fetchall()
        return [
            {
                "sequence": int(row["sequence"]),
                "feedback_request_id": str(row["feedback_request_id"]),
                "type": str(row["event_type"]),
                "data": _load(row["data_json"], {}),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]

    def list_execution_jobs(self, *, statuses: tuple[str, ...] = ()) -> list[dict[str, Any]]:
        query = "SELECT * FROM execution_jobs"
        values: list[Any] = []
        if statuses:
            query += f" WHERE status IN ({','.join('?' for _ in statuses)})"
            values.extend(statuses)
        query += " ORDER BY priority, created_at"
        with self._connect() as connection:
            rows = connection.execute(query, values).fetchall()
        return [_execution_job_from_row(row) for row in rows]

    def latest_execution_job_for_subject(
        self,
        subject_id: str,
        *,
        statuses: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        query = "SELECT * FROM execution_jobs WHERE subject_id = ?"
        values: list[Any] = [subject_id]
        if statuses:
            query += f" AND status IN ({','.join('?' for _ in statuses)})"
            values.extend(statuses)
        query += " ORDER BY created_at DESC LIMIT 1"
        with self._connect() as connection:
            row = connection.execute(query, values).fetchone()
        return _execution_job_from_row(row) if row is not None else None

    def create_execution_job(
        self,
        *,
        job_id: str,
        workload_class: str,
        subject_id: str,
        priority: int = 100,
    ) -> dict[str, Any]:
        created_at = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO execution_jobs
                (job_id, workload_class, subject_id, status, priority, created_at, updated_at)
                VALUES (?, ?, ?, 'queued', ?, ?, ?)""",
                (job_id, workload_class, subject_id, priority, created_at, created_at),
            )
        return self.get_execution_job(job_id)

    def get_execution_job(self, job_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM execution_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        if row is None:
            raise KeyError(job_id)
        return _execution_job_from_row(row)

    def claim_execution_job(
        self, job_id: str, *, lease_owner: str, lease_expires_at: str
    ) -> dict[str, Any] | None:
        from .startup_control import maintenance_pending
        if maintenance_pending(self.path.parent):
            return None
        now = utc_now()
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """UPDATE execution_jobs
                SET status = 'running', attempt = attempt + 1, lease_owner = ?,
                    lease_expires_at = ?, heartbeat_at = ?, updated_at = ?
                WHERE job_id = ? AND status = 'queued'""",
                (lease_owner, lease_expires_at, now, now, job_id),
            )
        return self.get_execution_job(job_id) if cursor.rowcount else None

    def heartbeat_execution_job(
        self, job_id: str, *, lease_owner: str, lease_expires_at: str
    ) -> None:
        now = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """UPDATE execution_jobs SET heartbeat_at = ?, lease_expires_at = ?, updated_at = ?
                WHERE job_id = ? AND status = 'running' AND lease_owner = ?""",
                (now, lease_expires_at, now, job_id, lease_owner),
            )

    def finish_execution_job(
        self, job_id: str, *, status: str, error: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """UPDATE execution_jobs
                SET status = ?, error_json = ?, lease_owner = NULL,
                    lease_expires_at = NULL, completed_at = ?, updated_at = ?
                WHERE job_id = ?""",
                (status, _dump(error) if error is not None else None, now, now, job_id),
            )
        return self.get_execution_job(job_id)

    def requeue_execution_job(self, job_id: str) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """UPDATE execution_jobs SET status = 'queued', lease_owner = NULL,
                    lease_expires_at = NULL, heartbeat_at = NULL, updated_at = ?
                WHERE job_id = ?""",
                (now, job_id),
            )
        return self.get_execution_job(job_id)

    def execution_queue_position(self, job_id: str) -> int | None:
        job = self.get_execution_job(job_id)
        if job["status"] != "queued":
            return 0 if job["status"] == "running" else None
        with self._connect() as connection:
            row = connection.execute(
                """SELECT COUNT(*) AS count FROM execution_jobs
                WHERE workload_class = ? AND status = 'queued'
                  AND (priority < ? OR (priority = ? AND created_at <= ?))""",
                (
                    job["workload_class"],
                    job["priority"],
                    job["priority"],
                    job["created_at"],
                ),
            ).fetchone()
        return int(row["count"])

    def create_role_matching_session(self, item: dict[str, Any]) -> dict[str, Any]:
        now = item.get("created_at") or utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO role_matching_sessions
                (session_id, status, phase, locale, paths_json, runtime_json,
                 thread_id, consent_to_runtime, current_revision, active_job_id,
                 created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, NULL, ?, ?)""",
                (
                    item["session_id"], item.get("status", "queued"),
                    item.get("phase", "queued"), item.get("locale", "zh"),
                    _dump(item.get("paths") or []), _dump(item.get("runtime") or {}),
                    item.get("thread_id"), now, now,
                ),
            )
        return self.get_role_matching_session(str(item["session_id"]))

    def get_role_matching_session(self, session_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM role_matching_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        if row is None:
            raise KeyError(session_id)
        result = _role_matching_session_from_row(row)
        result["documents"] = len(self.list_role_matching_documents(session_id))
        result["revisions"] = len(self.list_role_matching_revisions(session_id))
        return result

    def update_role_matching_session(self, session_id: str, **values: Any) -> dict[str, Any]:
        allowed = {
            "status": "status", "phase": "phase", "paths": "paths_json",
            "runtime": "runtime_json", "thread_id": "thread_id",
            "current_revision": "current_revision", "active_job_id": "active_job_id",
            "error": "error_json", "completed_at": "completed_at",
        }
        assignments: list[str] = []
        parameters: list[Any] = []
        for name, value in values.items():
            column = allowed.get(name)
            if not column:
                continue
            assignments.append(f"{column} = ?")
            parameters.append(_dump(value) if name in {"paths", "runtime", "error"} and value is not None else value)
        assignments.append("updated_at = ?")
        parameters.append(utc_now())
        parameters.append(session_id)
        with self._lock, self._connect() as connection:
            connection.execute(
                f"UPDATE role_matching_sessions SET {', '.join(assignments)} WHERE session_id = ?",
                parameters,
            )
        return self.get_role_matching_session(session_id)

    def save_role_matching_documents(
        self, session_id: str, documents: list[dict[str, Any]], *, excluded: set[str] | None = None
    ) -> None:
        excluded = excluded or set()
        with self._lock, self._connect() as connection:
            connection.execute("UPDATE role_matching_documents SET active = 0 WHERE session_id = ?", (session_id,))
            for document in documents:
                connection.execute(
                    """INSERT OR REPLACE INTO role_matching_documents
                    (session_id, document_id, sha256, name, extension, size_bytes,
                     modified_at, paths_json, parser_version, status, issue_json,
                     chunk_count, cache_path, active, excluded)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
                    (
                        session_id, document["document_id"], document["sha256"], document["name"],
                        document["extension"], int(document["size_bytes"]),
                        str(document.get("modified_ns") or ""), _dump(document.get("paths") or []),
                        document["parser_version"], document["status"],
                        _dump(document.get("issue")) if document.get("issue") else None,
                        int(document.get("chunk_count") or 0), document["cache_path"],
                        1 if document["document_id"] in excluded else 0,
                    ),
                )
                connection.execute(
                    "DELETE FROM role_matching_chunks WHERE session_id = ? AND document_id = ?",
                    (session_id, document["document_id"]),
                )
                cache = Path(str(document["cache_path"]))
                if cache.exists():
                    payload = _load(cache.read_text(encoding="utf-8"), {})
                    for chunk in payload.get("chunks") or []:
                        connection.execute(
                            """INSERT INTO role_matching_chunks
                            (session_id, document_id, chunk_id, locator_json, content_hash, cache_path)
                            VALUES (?, ?, ?, ?, ?, ?)""",
                            (session_id, document["document_id"], chunk["chunk_id"],
                             _dump(chunk.get("locator") or {}), chunk.get("sha256") or "", str(cache)),
                        )

    def list_role_matching_documents(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM role_matching_documents WHERE session_id = ? AND active = 1 ORDER BY name, document_id",
                (session_id,),
            ).fetchall()
        return [_role_matching_document_from_row(row) for row in rows]

    def save_role_matching_revision(self, item: dict[str, Any]) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO role_matching_revisions
                (session_id, revision, parent_revision, mode, catalog_digest,
                 document_ids_json, result_json, result_digest, created_at, completed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (item["session_id"], int(item["revision"]), item.get("parent_revision"),
                 item["mode"], item["catalog_digest"], _dump(item.get("document_ids") or []),
                 _dump(item["result"]), item["result_digest"], item.get("created_at") or utc_now(),
                 item.get("completed_at") or utc_now()),
            )

    def list_role_matching_revisions(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM role_matching_revisions WHERE session_id = ? ORDER BY revision", (session_id,)
            ).fetchall()
        return [_role_matching_revision_from_row(row) for row in rows]

    def get_role_matching_revision(self, session_id: str, revision: int) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM role_matching_revisions WHERE session_id = ? AND revision = ?",
                (session_id, revision),
            ).fetchone()
        if row is None:
            raise KeyError((session_id, revision))
        return _role_matching_revision_from_row(row)

    def save_role_matching_turn(self, item: dict[str, Any]) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT OR REPLACE INTO role_matching_turns
                (session_id, turn, base_revision, result_revision, kind, status,
                 message, rematch_mode, added_paths_json, excluded_document_ids_json,
                 decision_json, created_at, completed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (item["session_id"], int(item["turn"]), item.get("base_revision"),
                 item.get("result_revision"), item["kind"], item["status"], item.get("message"),
                 item.get("rematch_mode"), _dump(item.get("added_paths") or []),
                 _dump(item.get("excluded_document_ids") or []), _dump(item.get("decision") or {}),
                 item.get("created_at") or utc_now(), item.get("completed_at")),
            )

    def list_role_matching_turns(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM role_matching_turns WHERE session_id = ? ORDER BY turn", (session_id,)
            ).fetchall()
        return [_role_matching_turn_from_row(row) for row in rows]

    def append_role_matching_event(self, session_id: str, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        created_at = utc_now()
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO role_matching_events (session_id, event_type, data_json, created_at) VALUES (?, ?, ?, ?)",
                (session_id, event_type, _dump(data), created_at),
            )
            sequence = int(cursor.lastrowid)
            connection.execute(
                "UPDATE role_matching_sessions SET event_sequence = ?, updated_at = ? WHERE session_id = ?",
                (sequence, created_at, session_id),
            )
        return {"sequence": sequence, "session_id": session_id, "type": event_type, "data": data, "created_at": created_at}

    def role_matching_events_after(self, session_id: str, sequence: int = 0) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM role_matching_events WHERE session_id = ? AND sequence > ? ORDER BY sequence",
                (session_id, max(0, sequence)),
            ).fetchall()
        return [{"sequence": int(row["sequence"]), "session_id": session_id,
                 "type": row["event_type"], "data": _load(row["data_json"], {}),
                 "created_at": row["created_at"]} for row in rows]

    def latest_role_runtime_event(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute("""SELECT data_json, created_at FROM role_matching_events
                WHERE session_id = ? AND event_type IN ('role_stage_started', 'role_stage_finished',
                'role_stage_failed', 'agent_runtime_activity', 'agent_runtime_connected',
                'agent_runtime_query_submitted', 'agent_runtime_sdk_closing', 'agent_runtime_sdk_closed')
                ORDER BY sequence DESC LIMIT 1""", (session_id,)).fetchone()
        return {"data": _load(row["data_json"], {}), "created_at": row["created_at"]} if row else None

    def save_role_matching_job(self, *, session_id: str, job_id: str, turn: int, mode: str, status: str) -> None:
        now = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT OR REPLACE INTO role_matching_jobs
                (session_id, job_id, turn, mode, status, created_at, completed_at)
                VALUES (?, ?, ?, ?, ?, COALESCE((SELECT created_at FROM role_matching_jobs WHERE job_id = ?), ?), ?)""",
                (session_id, job_id, turn, mode, status, job_id, now,
                 now if status in {"completed", "failed", "cancelled"} else None),
            )

    def delete_role_matching_session(self, session_id: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "DELETE FROM execution_jobs WHERE workload_class = 'role_matching' AND subject_id = ?",
                (session_id,),
            )
            connection.execute("DELETE FROM role_matching_events WHERE session_id = ?", (session_id,))
            connection.execute("DELETE FROM role_matching_jobs WHERE session_id = ?", (session_id,))
            connection.execute("DELETE FROM role_matching_turns WHERE session_id = ?", (session_id,))
            connection.execute("DELETE FROM role_matching_revisions WHERE session_id = ?", (session_id,))
            connection.execute("DELETE FROM role_matching_chunks WHERE session_id = ?", (session_id,))
            connection.execute("DELETE FROM role_matching_documents WHERE session_id = ?", (session_id,))
            connection.execute("DELETE FROM role_matching_sessions WHERE session_id = ?", (session_id,))

    def complete_free_query_iteration(
        self,
        run_id: str,
        *,
        thread_id: str | None,
        plan_digest: str | None,
        result_digest: str | None,
        status: str = "reviewing",
    ) -> None:
        item = self.get_free_query_iteration_by_run(run_id)
        if item is None:
            return
        completed_at = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """UPDATE free_query_iterations
                SET plan_digest = ?, result_digest = ?, completed_at = ?
                WHERE run_id = ?""",
                (plan_digest, result_digest, completed_at, run_id),
            )
            connection.execute(
                """UPDATE free_query_sessions
                SET thread_id = COALESCE(?, thread_id), status = ?, updated_at = ?
                WHERE session_id = ?""",
                (thread_id, status, completed_at, item["session_id"]),
            )

    def save_free_query_evidence_links(
        self, run_id: str, source_run_id: str, links: dict[str, str]
    ) -> None:
        with self._lock, self._connect() as connection:
            for alias, source_ref in links.items():
                connection.execute(
                    """INSERT INTO free_query_evidence_links
                    (run_id, evidence_ref, source_run_id, source_evidence_ref, created_at)
                    VALUES (?, ?, ?, ?, ?)""",
                    (run_id, alias, source_run_id, source_ref, utc_now()),
                )

    def list_free_query_evidence_links(self, run_id: str) -> list[dict[str, str]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT evidence_ref, source_run_id, source_evidence_ref
                FROM free_query_evidence_links WHERE run_id = ? ORDER BY evidence_ref""",
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def update_run(self, run_id: str, **values: Any) -> RunRecord:
        allowed = {
            "status", "query", "input_json", "plan_json", "result_json", "thread_id",
            "error_json", "cancel_requested", "started_at", "completed_at", "progress_json",
            "runtime_json",
        }
        encoded: dict[str, Any] = {}
        for key, value in values.items():
            if key not in allowed:
                raise ValueError(f"Unsupported run field: {key}")
            if key.endswith("_json") and value is not None and not isinstance(value, str):
                value = _dump(value)
            if isinstance(value, RunStatus):
                value = value.value
            if key == "cancel_requested":
                value = int(bool(value))
            encoded[key] = value
        if not encoded:
            return self.get_run(run_id)
        assignments = ", ".join(f"{name} = ?" for name in encoded)
        with self._lock, self._connect() as connection:
            params = list(encoded.values())
            if "status" in encoded:
                # A resumed run may cross a deployment. A single version is
                # evidence only if all observed lifecycle writers agree.
                assignments += ", platform_source_digest = CASE WHEN platform_source_digest IS NULL OR platform_source_digest = ? THEN platform_source_digest ELSE 'mixed' END"
                params.append(_serving_source_digest())
            cursor = connection.execute(
                f"UPDATE runs SET {assignments} WHERE run_id = ?", [*params, run_id]
            )
            if cursor.rowcount == 0:
                raise KeyError(run_id)
        return self.get_run(run_id)

    def set_progress(
        self,
        run_id: str,
        *,
        phase: str | None = None,
        state: str | None = None,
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
    ) -> RunEvent:
        """Persist the current activity and its SSE sequence atomically."""

        created_at = utc_now()
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT status, progress_json FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            current = _load(row["progress_json"], None)
            progress = (
                RunProgress.model_validate(current)
                if isinstance(current, dict)
                else _legacy_progress(RunStatus(row["status"]), created_at)
            )
            updates: dict[str, Any] = {"updated_at": created_at}
            for key, value in {
                "phase": phase,
                "state": state,
                "completed_units": completed_units,
                "total_units": total_units,
                "determinate": determinate,
                "elapsed_seconds": elapsed_seconds,
                "hard_limit_seconds": hard_limit_seconds,
                "deadline_phase": deadline_phase,
                "next_deadline_at": next_deadline_at,
                "extension_count": extension_count,
            }.items():
                if value is not None:
                    updates[key] = value
            # None is a meaningful reset for current activity identifiers.
            if state == "waiting_input":
                # There is no wall-clock execution deadline while awaiting input.
                updates["next_deadline_at"] = None
            updates.update(
                {
                    "current_step_id": current_step_id,
                    "current_node_id": current_node_id,
                    "current_tool": current_tool,
                }
            )
            progress = RunProgress.model_validate(
                {**progress.model_dump(mode="json"), **updates}
            )
            cursor = connection.execute(
                "INSERT INTO events (run_id, event_type, data_json, created_at) VALUES (?, ?, ?, ?)",
                (run_id, "progress_changed", "{}", created_at),
            )
            sequence = int(cursor.lastrowid)
            progress = progress.model_copy(update={"event_sequence": sequence})
            payload = {"progress": progress.model_dump(mode="json")}
            connection.execute(
                "UPDATE events SET data_json = ? WHERE sequence = ?",
                (_dump(payload), sequence),
            )
            connection.execute(
                "UPDATE runs SET progress_json = ? WHERE run_id = ?",
                (_dump(progress), run_id),
            )
        return RunEvent(
            sequence=sequence,
            run_id=run_id,
            type="progress_changed",
            data=payload,
            created_at=created_at,
        )

    def append_event(self, run_id: str, event_type: str, data: dict[str, Any] | None = None) -> RunEvent:
        created_at = utc_now()
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO events (run_id, event_type, data_json, created_at) VALUES (?, ?, ?, ?)",
                (run_id, event_type, _dump(data or {}), created_at),
            )
            sequence = int(cursor.lastrowid)
        return RunEvent(sequence=sequence, run_id=run_id, type=event_type, data=data or {}, created_at=created_at)

    def events_after(self, run_id: str, sequence: int = 0) -> list[RunEvent]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM events WHERE run_id = ? AND sequence > ? ORDER BY sequence",
                (run_id, max(0, sequence)),
            ).fetchall()
        return [
            RunEvent(
                sequence=int(row["sequence"]),
                run_id=row["run_id"],
                type=row["event_type"],
                data=_load(row["data_json"], {}),
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def save_harness_state(self, run_id: str, state: dict[str, Any]) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT OR REPLACE INTO harness_state (run_id, state_json, updated_at)
                VALUES (?, ?, ?)""",
                (run_id, _dump(state), utc_now()),
            )

    def update_harness_state(self, run_id: str, values: dict[str, Any]) -> dict[str, Any]:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT state_json FROM harness_state WHERE run_id = ?", (run_id,)
            ).fetchone()
            state = _load(row["state_json"], {}) if row is not None else {}
            state.update(values)
            connection.execute(
                """INSERT OR REPLACE INTO harness_state (run_id, state_json, updated_at)
                VALUES (?, ?, ?)""",
                (run_id, _dump(state), utc_now()),
            )
        return state

    def get_harness_state(self, run_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT state_json FROM harness_state WHERE run_id = ?", (run_id,)
            ).fetchone()
        return _load(row["state_json"], {}) if row is not None else {}

    def save_harness_tool_candidates(
        self, run_id: str, candidates: list[dict[str, Any]]
    ) -> None:
        with self._lock, self._connect() as connection:
            for candidate in candidates:
                candidate_id = str(candidate.get("candidate_id") or "")
                if not candidate_id:
                    continue
                connection.execute(
                    """INSERT OR REPLACE INTO harness_tool_candidates
                    (run_id, candidate_id, candidate_json, updated_at)
                    VALUES (?, ?, ?, ?)""",
                    (run_id, candidate_id, _dump(candidate), utc_now()),
                )

    def list_harness_tool_candidates(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT candidate_json FROM harness_tool_candidates
                WHERE run_id = ? ORDER BY candidate_id""",
                (run_id,),
            ).fetchall()
        return [
            value
            for row in rows
            if isinstance((value := _load(row["candidate_json"], None)), dict)
        ]

    def begin_harness_tool_call(
        self,
        *,
        call_id: str,
        run_id: str,
        tool_name: str,
        request_hash: str,
        safe_input: dict[str, Any],
        before_final_submission: bool = False,
    ) -> dict[str, Any] | None:
        """Create a call record, returning a completed identical call for idempotency."""
        with self._lock, self._connect() as connection:
            if before_final_submission and not connection.in_transaction:
                connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """SELECT * FROM harness_tool_calls
                WHERE run_id = ? AND tool_name = ? AND request_hash = ?""",
                (run_id, tool_name, request_hash),
            ).fetchone()
            if existing is not None:
                return _harness_call_from_row(existing)
            if before_final_submission and connection.execute(
                    "SELECT 1 FROM harness_state WHERE run_id=? AND json_extract(state_json,'$.submitted_report') IS NOT NULL",
                    (run_id,)).fetchone():
                # A different writer may have committed the final report after admission.
                return {"submission_closed": True}
            connection.execute(
                """INSERT INTO harness_tool_calls
                (call_id, run_id, tool_name, request_hash, status, safe_input_json, created_at)
                VALUES (?, ?, ?, ?, 'running', ?, ?)""",
                (call_id, run_id, tool_name, request_hash, _dump(safe_input), utc_now()),
            )
        return None

    def complete_harness_tool_call(
        self,
        call_id: str,
        *,
        status: str,
        output: dict[str, Any],
        evidence_ref: str | None = None,
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """UPDATE harness_tool_calls
                SET status = ?, output_json = ?, evidence_ref = ?, completed_at = ?
                WHERE call_id = ?""",
                (status, _dump(output), evidence_ref, utc_now(), call_id),
            )

    def list_harness_tool_calls(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM harness_tool_calls WHERE run_id = ? ORDER BY created_at",
                (run_id,),
            ).fetchall()
        return [_harness_call_from_row(row) for row in rows]

    def save_draft(self, draft: DraftRecord) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT OR REPLACE INTO drafts
                (draft_id, run_id, status, path, origin_json, validation_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    draft.draft_id,
                    draft.run_id,
                    draft.status,
                    draft.path,
                    _dump(draft.origin),
                    _dump(draft.validation),
                    draft.created_at,
                ),
            )

    def save_workflow_snapshot(
        self,
        run_id: str,
        workflow: dict[str, Any],
        *,
        draft_id: str | None = None,
        revision: int | None = None,
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT OR REPLACE INTO workflow_run_snapshots
                (run_id, workflow_json, validation_draft_id, validation_revision)
                VALUES (?, ?, ?, ?)""",
                (run_id, _dump(workflow), draft_id, revision),
            )
            if draft_id is not None:
                # Link a prepared validation to its actual run in the same commit
                # as the immutable snapshot, before the scheduler may take it.
                row = connection.execute(
                    "SELECT revision, workflow_json, validation_json FROM workflow_drafts WHERE draft_id=?",
                    (draft_id,),
                ).fetchone()
                validation = _load(row["validation_json"], {}) if row else {}
                if validation.get("dispatch_pending"):
                    if row["revision"] != revision or _load(row["workflow_json"], {}) != workflow:
                        raise ValueError("workflow_revision_conflict")
                    connection.execute("UPDATE workflow_drafts SET validation_run_id=? WHERE draft_id=?",
                                       (run_id, draft_id))

    def get_workflow_snapshot(self, run_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT workflow_json FROM workflow_run_snapshots WHERE run_id = ?", (run_id,)
            ).fetchone()
        if row is None:
            raise KeyError(run_id)
        return _load(row["workflow_json"], {})

    def save_workflow_draft(
        self,
        draft: WorkflowDraftRecord,
        *,
        diff: list[dict[str, Any]] | None = None,
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute("SELECT revision, composition_json, workflow_json, status FROM workflow_drafts WHERE draft_id=?", (draft.draft_id,)).fetchone()
            if existing:
                composition = _load(existing["composition_json"], {})
                if int(existing["revision"]) > draft.revision or (
                    int(existing["revision"]) == draft.revision and _load(existing["workflow_json"], {}) != draft.workflow
                ):
                    from .workflow_factory import WorkflowDraftError
                    raise WorkflowDraftError("Reload the changed workflow before saving.", code="workflow_revision_conflict")
                receipts = composition.get("work_assistant_saves")
                if receipts:
                    # A legacy writer may hold a snapshot loaded before the
                    # explicit save. Never replace that revision or its receipts.
                    db_rev = int(existing["revision"])
                    if draft.revision < db_rev or (draft.revision == db_rev
                            and (diff is not None or _load(existing["workflow_json"], {}) != draft.workflow)):
                        from .workflow_factory import WorkflowDraftError
                        raise WorkflowDraftError("Reload the changed workflow before saving.", code="workflow_revision_conflict")
                    draft.composition["work_assistant_saves"] = receipts
                else:
                    draft.composition.pop("work_assistant_saves", None)
                assistant = composition.get("assistant_v2")
                if assistant:
                    active = next((r for r in assistant.get("rounds", []) if r["status"] in {"running", "cancelling", "cleanup_pending"} and r["intent"] == "revise"), None)
                    if active and (_load(existing["workflow_json"], {}) != draft.workflow or existing["status"] != draft.status):
                        from .workflow_factory import WorkflowDraftError
                        raise WorkflowDraftError("A workflow revision is being prepared.", code="workflow_assistant_active")
                    # A concurrent read-only explanation must not be overwritten
                    # by a validation progress snapshot loaded before that round.
                    draft.composition["assistant_v2"] = assistant
            connection.execute(
                """INSERT OR REPLACE INTO workflow_drafts
                (draft_id, status, revision, workflow_json, path, thread_id,
                 validation_run_id, composition_json, validation_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    draft.draft_id,
                    draft.status,
                    draft.revision,
                    _dump(draft.workflow),
                    draft.path,
                    draft.thread_id,
                    draft.validation_run_id,
                    _dump(draft.composition),
                    _dump(draft.validation),
                    draft.created_at,
                    draft.updated_at,
                ),
            )
            if diff is not None:
                connection.execute(
                    """INSERT OR REPLACE INTO workflow_revisions
                    (draft_id, revision, workflow_json, diff_json, created_at)
                    VALUES (?, ?, ?, ?, ?)""",
                    (
                        draft.draft_id,
                        draft.revision,
                        _dump(draft.workflow),
                        _dump(diff),
                        draft.updated_at,
                    ),
                )

    def mutate_workflow_assistant(self, draft_id: str, mutate: Any) -> WorkflowDraftRecord:
        """Serialize assistant ownership, CAS, revision, Diff and terminal state.

        Assistant events/rounds live in the existing composition JSON. No SDK
        work or filesystem writes may occur inside this transaction.
        """
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM workflow_drafts WHERE draft_id = ?", (draft_id,)).fetchone()
            if row is None:
                raise KeyError(draft_id)
            draft = WorkflowDraftRecord(
                draft_id=row["draft_id"], status=row["status"], revision=row["revision"],
                workflow=_load(row["workflow_json"], {}), path=row["path"], thread_id=row["thread_id"],
                validation_run_id=row["validation_run_id"], composition=_load(row["composition_json"], {}),
                validation=_load(row["validation_json"], {}), created_at=row["created_at"], updated_at=row["updated_at"],
            )
            diff = mutate(draft)
            draft.updated_at = utc_now()
            connection.execute("""UPDATE workflow_drafts SET status=?, revision=?, workflow_json=?,
                validation_run_id=?, composition_json=?, validation_json=?, updated_at=? WHERE draft_id=?""",
                (draft.status, draft.revision, _dump(draft.workflow), draft.validation_run_id,
                 _dump(draft.composition), _dump(draft.validation), draft.updated_at, draft_id))
            if diff is not None:
                connection.execute("""INSERT INTO workflow_revisions
                    (draft_id, revision, workflow_json, diff_json, created_at) VALUES (?, ?, ?, ?, ?)""",
                    (draft_id, draft.revision, _dump(draft.workflow), _dump(diff), draft.updated_at))
            return draft

    def get_workflow_draft(self, draft_id: str) -> WorkflowDraftRecord:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM workflow_drafts WHERE draft_id = ?", (draft_id,)
            ).fetchone()
        if row is None:
            raise KeyError(draft_id)
        return WorkflowDraftRecord(
            draft_id=row["draft_id"],
            status=row["status"],
            revision=int(row["revision"]),
            workflow=_load(row["workflow_json"], {}),
            path=row["path"],
            thread_id=row["thread_id"],
            validation_run_id=row["validation_run_id"],
            composition=_load(row["composition_json"], {}),
            validation=_load(row["validation_json"], {}),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def list_workflow_revisions(self, draft_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT revision, diff_json, created_at FROM workflow_revisions
                WHERE draft_id = ? ORDER BY revision""",
                (draft_id,),
            ).fetchall()
        return [
            {
                "revision": int(row["revision"]),
                "diff": _load(row["diff_json"], []),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def save_workflow_conversation_turn(self, item: dict[str, Any]) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT OR REPLACE INTO workflow_conversation_turns
                (draft_id, turn, parent_turn, kind, status, user_message,
                 feedback_type, action, decision_json, base_revision,
                 result_revision, proposal_digest, workflow_hash, diff_json,
                 validation_run_id, validation_report_digest, created_at, completed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    item["draft_id"], int(item["turn"]), item.get("parent_turn"),
                    item["kind"], item["status"], item.get("user_message"),
                    item.get("feedback_type"), item.get("action"),
                    _dump(item.get("decision") or {}), item.get("base_revision"),
                    item.get("result_revision"), item.get("proposal_digest"),
                    item.get("workflow_hash"), _dump(item.get("diff") or []),
                    item.get("validation_run_id"), item.get("validation_report_digest"),
                    item.get("created_at") or utc_now(), item.get("completed_at"),
                ),
            )

    def fail_running_harness_tool_calls(
        self, run_id: str, *, code: str, message: str
    ) -> int:
        completed_at = utc_now()
        output = _dump({"ok": False, "code": code, "message": message})
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """UPDATE harness_tool_calls
                SET status = 'failed', output_json = ?, completed_at = ?
                WHERE run_id = ? AND status = 'running'""",
                (output, completed_at, run_id),
            )
        return int(cursor.rowcount)

    def list_workflow_conversation_turns(self, draft_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM workflow_conversation_turns
                WHERE draft_id = ? ORDER BY turn""",
                (draft_id,),
            ).fetchall()
        return [
            {
                "draft_id": row["draft_id"], "turn": int(row["turn"]),
                "parent_turn": row["parent_turn"], "kind": row["kind"],
                "status": row["status"], "user_message": row["user_message"],
                "feedback_type": row["feedback_type"], "action": row["action"],
                "decision": _load(row["decision_json"], {}),
                "base_revision": row["base_revision"],
                "result_revision": row["result_revision"],
                "proposal_digest": row["proposal_digest"],
                "workflow_hash": row["workflow_hash"],
                "diff": _load(row["diff_json"], []),
                "validation_run_id": row["validation_run_id"],
                "validation_report_digest": row["validation_report_digest"],
                "created_at": row["created_at"], "completed_at": row["completed_at"],
            }
            for row in rows
        ]

    def get_workflow_revision(self, draft_id: str, revision: int) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT workflow_json, diff_json, created_at FROM workflow_revisions
                WHERE draft_id = ? AND revision = ?""",
                (draft_id, revision),
            ).fetchone()
        if row is None:
            raise KeyError((draft_id, revision))
        return {
            "revision": revision,
            "workflow": _load(row["workflow_json"], {}),
            "diff": _load(row["diff_json"], []),
            "created_at": row["created_at"],
        }

    def list_workflow_drafts(self) -> list[WorkflowDraftRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM workflow_drafts ORDER BY updated_at DESC"
            ).fetchall()
        return [
            WorkflowDraftRecord(
                draft_id=row["draft_id"],
                status=row["status"],
                revision=int(row["revision"]),
                workflow=_load(row["workflow_json"], {}),
                path=row["path"],
                thread_id=row["thread_id"],
                validation_run_id=row["validation_run_id"],
                composition=_load(row["composition_json"], {}),
                validation=_load(row["validation_json"], {}),
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            for row in rows
        ]

    def append_workflow_management_event(
        self,
        *,
        event_id: str,
        workflow_id: str,
        action: str,
        from_version: str | None,
        to_version: str | None,
        workflow_hash: str | None,
        branch: str | None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO workflow_management_events
                (event_id, workflow_id, action, from_version, to_version,
                 workflow_hash, branch, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    event_id,
                    workflow_id,
                    action,
                    from_version,
                    to_version,
                    workflow_hash,
                    branch,
                    _dump(detail or {}),
                    utc_now(),
                ),
            )

    def list_workflow_management_events(self, workflow_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM workflow_management_events
                WHERE workflow_id = ? ORDER BY created_at DESC""",
                (workflow_id,),
            ).fetchall()
        return [
            {
                "event_id": row["event_id"],
                "workflow_id": row["workflow_id"],
                "action": row["action"],
                "from_version": row["from_version"],
                "to_version": row["to_version"],
                "workflow_hash": row["workflow_hash"],
                "branch": row["branch"],
                "detail": _load(row["detail_json"], {}),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def reserve_draft_creation(self, key: str, draft_id: str) -> tuple[str, bool]:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO agent_draft_creation_keys VALUES (?, ?)", (key, draft_id)
            )
            row = connection.execute(
                "SELECT draft_id FROM agent_draft_creation_keys WHERE creation_key = ?", (key,)
            ).fetchone()
            return str(row[0]), cursor.rowcount == 1

    def release_draft_creation(self, key: str, draft_id: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "DELETE FROM agent_draft_creation_keys WHERE creation_key = ? AND draft_id = ?",
                (key, draft_id),
            )

    def draft_creation_progress(self, key: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM agent_draft_creation_progress WHERE creation_key = ?", (key,)
            ).fetchone()
        return None if row is None else {**dict(row), "payload": json.loads(row["payload_json"])}

    def save_draft_creation_progress(self, key: str, draft_id: str, status: str, payload: dict[str, Any]) -> None:
        now = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO agent_draft_creation_progress VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(creation_key) DO UPDATE SET draft_id=excluded.draft_id,
                   status=excluded.status, payload_json=excluded.payload_json, updated_at=excluded.updated_at""",
                (key, draft_id, status, json.dumps(payload, ensure_ascii=False), now, now),
            )

    def creation_for_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                """SELECT * FROM agent_draft_creation_progress
                   WHERE json_extract(payload_json, '$.source_run_id') = ?
                     AND status IN ('creating', 'generated', 'failed')
                   ORDER BY updated_at DESC LIMIT 1""", (run_id,)
            ).fetchone()
        if not row:
            return None
        payload = json.loads(row["payload_json"])
        return {"source_draft_id": row["draft_id"], "source_run_id": run_id,
                "status": row["status"], "updated_at": row["updated_at"],
                "phase": payload["phase"], "module": payload["module"],
                "error_code": payload.get("error_code")}

    def dismiss_failed_creation(self, draft_id: str, expected: str) -> bool:
        """Remove only a failed placeholder from the list. Keep its diagnostic and reservation."""
        with self._lock, self._connect() as db:
            result = db.execute(
                """UPDATE agent_draft_creation_progress SET status='dismissed', updated_at=?
                   WHERE draft_id=? AND updated_at=? AND status='failed'
                     AND NOT EXISTS (SELECT 1 FROM drafts WHERE draft_id=?)
                     AND NOT EXISTS (SELECT 1 FROM agent_draft_imports WHERE source_draft_id=?)""",
                (utc_now(), draft_id, expected, draft_id, draft_id))
            return result.rowcount == 1

    def retry_failed_draft_creation(self, key: str, draft_id: str, *, expected: str | None = None) -> bool:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """UPDATE agent_draft_creation_progress SET status='creating', updated_at=?
                   WHERE creation_key=? AND draft_id=? AND status IN ('failed','dismissed')
                     AND (? IS NULL OR (updated_at=? AND status='failed'))""",
                (utc_now(), key, draft_id, expected, expected),
            )
            return cursor.rowcount == 1

    def list_pending_draft_creations(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM agent_draft_creation_progress
                   WHERE status IN ('creating', 'generated', 'failed') ORDER BY created_at"""
            ).fetchall()
        return [{**dict(row), "payload": json.loads(row["payload_json"])} for row in rows]

    def recover_draft_creations(self) -> None:
        # Called once by the platform startup recovery boundary. Never replay
        # an operation whose model execution was interrupted by process exit.
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT creation_key, payload_json FROM agent_draft_creation_progress WHERE status='creating'"
            ).fetchall()
            for row in rows:
                payload = json.loads(row["payload_json"])
                payload["error_code"] = "draft_creation_interrupted"
                connection.execute(
                    "UPDATE agent_draft_creation_progress SET status='failed', payload_json=?, updated_at=? WHERE creation_key=?",
                    (json.dumps(payload, ensure_ascii=False), utc_now(), row["creation_key"]),
                )

    def get_draft_import(self, source_draft_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM agent_draft_imports WHERE source_draft_id = ?", (source_draft_id,)
            ).fetchone()
        return dict(row) if row else None

    def save_draft_import(self, source_id: str, managed_id: str, source_hash: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO agent_draft_imports VALUES (?, ?, ?, ?)",
                (source_id, managed_id, source_hash, utc_now()),
            )
            connection.execute(
                "UPDATE agent_draft_creation_progress SET status='imported', updated_at=? WHERE draft_id=?",
                (utc_now(), source_id),
            )

    def finish_agent_validation(
        self, draft_id: str, run_id: str, revision: int, report: dict[str, Any], digest: str
    ) -> bool:
        """Commit the report only while this run still owns the draft revision."""
        with self._lock, self._connect() as connection:
            if report.get("type") == "trial":
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    """SELECT metadata_json, agent_id FROM agent_authoring_drafts
                    WHERE draft_id = ? AND revision = ? AND validation_run_id = ?
                    AND status = 'validating'""", (draft_id, revision, run_id),
                ).fetchone()
                attempt = connection.execute(
                    "SELECT 1 FROM agent_validation_attempts WHERE draft_id = ? AND run_id = ? AND revision = ?",
                    (draft_id, run_id, revision),
                ).fetchone()
                if row is None or attempt is None:
                    return False
                metadata = _load(row["metadata_json"], {})
                metadata["trial"] = report
                binding_complete = bool(
                    report.get("run_id") == run_id
                    and report.get("agent_id") == row["agent_id"]
                    and int(report.get("revision") or 0) == int(revision)
                    and report.get("execution_digest")
                    and report.get("acceptance_contract_digest")
                )
                successful = bool(
                    binding_complete
                    and report.get("status") in {"completed", "inconclusive"}
                    and report.get("verdict") in {"PASS", "INCONCLUSIVE"}
                    and report.get("business_output_available") is True
                    and report.get("output_schema_valid") is True
                    and report.get("read_only_audit") is True
                )
                errors = report.get("errors") or []
                error_codes = {
                    str(item.get("code") or "")
                    for item in (errors if isinstance(errors, list) else [errors])
                    if isinstance(item, dict)
                }
                noninvalidating = bool(
                    report.get("status") == "cancelled"
                    or any(
                        "timeout" in code or "interrupted" in code or code == "run_cancelled"
                        for code in error_codes
                    )
                )
                if successful:
                    metadata["effective_trial"] = report
                elif not noninvalidating:
                    # A completed invalid output or an unknown terminal failure
                    # blocks acceptance; never fall back to an older PASS.
                    metadata.pop("effective_trial", None)
                connection.execute(
                    """UPDATE agent_authoring_drafts SET status = ?, metadata_json = ?, updated_at = ?
                    WHERE draft_id = ? AND revision = ? AND validation_run_id = ?""",
                    ("validated" if report.get("status") in {"completed", "inconclusive"} else "needs_review",
                     _dump(metadata), utc_now(), draft_id, revision, run_id),
                )
                connection.execute(
                    """UPDATE agent_validation_attempts SET report_json = ?, report_digest = ?, completed_at = ?
                    WHERE draft_id = ? AND run_id = ? AND revision = ?""",
                    (_dump(report), digest, report["completed_at"], draft_id, run_id, revision),
                )
                return True
            cursor = connection.execute(
                """UPDATE agent_authoring_drafts SET status = ?, validation_json = ?, updated_at = ?
                WHERE draft_id = ? AND revision = ? AND validation_run_id = ?
                AND status = 'validating'
                AND EXISTS (SELECT 1 FROM agent_validation_attempts
                            WHERE draft_id = ? AND run_id = ? AND revision = ?)""",
                ("validated" if report["verdict"] == "PASS" else "needs_review", _dump(report),
                 utc_now(), draft_id, revision, run_id, draft_id, run_id, revision),
            )
            if cursor.rowcount != 1:
                return False
            connection.execute(
                """UPDATE agent_validation_attempts SET report_json = ?, report_digest = ?, completed_at = ?
                WHERE draft_id = ? AND run_id = ? AND revision = ?""",
                (_dump(report), digest, report["completed_at"], draft_id, run_id, revision),
            )
        return True

    def save_agent_authoring_draft(
        self, item: dict[str, Any], *, package: dict[str, Any] | None = None,
        diff: list[dict[str, Any]] | None = None,
        expected_revision: int | None = None, operation_id: str | None = None,
        deadline_check: Any = None,
    ) -> None:
        now = item.get("updated_at") or utc_now()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if callable(deadline_check):
                deadline_check()
            if expected_revision is not None:
                current = connection.execute(
                    "SELECT revision, status FROM agent_authoring_drafts WHERE draft_id = ?",
                    (item["draft_id"],),
                ).fetchone()
                if current is None or int(current["revision"]) != int(expected_revision):
                    raise ValueError("agent_draft_conflict")
                if current["status"] == "published":
                    raise ValueError("agent_draft_published")
            active = connection.execute(
                """SELECT operation_id FROM agent_draft_operations WHERE draft_id = ?
                AND status IN ('queued', 'running', 'cancelling')""", (item["draft_id"],),
            ).fetchone()
            if active is not None and active["operation_id"] != operation_id:
                raise ValueError("agent_draft_operation_active")
            if operation_id is not None and active is None:
                raise ValueError("agent_draft_operation_stale")
            from .agent_identity import draft_identity_kind, validate_agent_id
            identity_kind = draft_identity_kind(item)
            if identity_kind in {"new_agent", "version_upgrade"}:
                validate_agent_id(item["agent_id"])
                conflict = connection.execute(
                    """SELECT 1 FROM agent_authoring_drafts WHERE agent_id = ? AND draft_id != ?
                    AND status NOT IN ('published', 'cancelled') LIMIT 1""",
                    (item["agent_id"], item["draft_id"]),
                ).fetchone()
                permanent = connection.execute(
                    "SELECT 1 FROM agent_published_identities WHERE agent_id = ?", (item["agent_id"],),
                ).fetchone()
                if conflict or (permanent and identity_kind == "new_agent" and item["status"] != "published"):
                    raise ValueError("agent_technical_id_taken")
                if item["status"] == "published":
                    connection.execute("INSERT OR IGNORE INTO agent_published_identities VALUES (?, ?)",
                                       (item["agent_id"], now))
            connection.execute(
                """INSERT OR REPLACE INTO agent_authoring_drafts
                (draft_id, agent_id, source_type, status, revision, path, thread_id,
                 source_version, source_hash, target_version, risk_class,
                 validation_run_id, validation_json, metadata_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    item["draft_id"], item["agent_id"], item["source_type"], item["status"],
                    int(item["revision"]), item["path"], item.get("thread_id"),
                    item.get("source_version"), item.get("source_hash"), item.get("target_version"),
                    item.get("risk_class") or "behavior_change", item.get("validation_run_id"),
                    _dump(item.get("validation") or {}), _dump(item.get("metadata") or {}),
                    item.get("created_at") or now, now,
                ),
            )
            if package is not None:
                existing = connection.execute(
                    "SELECT package_json FROM agent_authoring_revisions WHERE draft_id = ? AND revision = ?",
                    (item["draft_id"], int(item["revision"])),
                ).fetchone()
                if existing is not None:
                    if _load(existing["package_json"], {}) != package:
                        raise ValueError("agent_revision_immutable")
                    if callable(deadline_check):
                        deadline_check()
                    return
                connection.execute(
                    """INSERT INTO agent_authoring_revisions
                    (draft_id, revision, package_json, diff_json, created_at)
                    VALUES (?, ?, ?, ?, ?)""",
                    (
                        item["draft_id"], int(item["revision"]), _dump(package),
                        _dump(diff or []), now,
                    ),
                )
            if callable(deadline_check):
                deadline_check()

    def register_published_agent_identities(self, agent_ids: set[str]) -> None:
        """Reserve formal IDs permanently, including inactive and residual published packages."""
        with self._lock, self._connect() as connection:
            connection.executemany("INSERT OR IGNORE INTO agent_published_identities VALUES (?, ?)",
                                   [(agent_id, utc_now()) for agent_id in sorted(agent_ids)])

    def agent_identity_taken(self, agent_id: str, *, draft_id: str | None = None, allow_published: bool = False) -> bool:
        """Read-only hint. The saving transaction repeats the check before assigning the name."""
        with self._connect() as connection:
            if not allow_published and connection.execute(
                "SELECT 1 FROM agent_published_identities WHERE agent_id = ?", (agent_id,),
            ).fetchone():
                return True
            return connection.execute(
                """SELECT 1 FROM agent_authoring_drafts WHERE agent_id = ? AND draft_id != ?
                AND status NOT IN ('published', 'cancelled') LIMIT 1""", (agent_id, draft_id or ""),
            ).fetchone() is not None

    def reserve_agent_operation(
        self, draft_id: str, expected_revision: int, kind: str,
        request_id: str | None = None, input_hash: str | None = None,
        *, allow_published: bool = False,
    ) -> dict[str, Any]:
        """Atomically claim one draft; request IDs cannot be reused for different inputs."""
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if request_id:
                prior = connection.execute(
                    "SELECT * FROM agent_draft_operations WHERE draft_id = ? AND request_id = ?",
                    (draft_id, request_id),
                ).fetchone()
                if prior is not None:
                    if (prior["kind"] != kind or int(prior["revision"]) != int(expected_revision)
                            or prior["input_hash"] != input_hash):
                        raise ValueError("agent_request_conflict")
                    return {**_agent_operation_from_row(prior), "reused": True}
            draft = connection.execute(
                "SELECT revision, status FROM agent_authoring_drafts WHERE draft_id = ?", (draft_id,),
            ).fetchone()
            if draft is None:
                raise KeyError(draft_id)
            if draft["status"] == "published" and not allow_published:
                raise ValueError("agent_draft_published")
            if int(draft["revision"]) != int(expected_revision):
                raise ValueError("agent_draft_conflict")
            active = connection.execute(
                """SELECT 1 FROM agent_draft_operations WHERE draft_id = ?
                AND status IN ('queued', 'running', 'cancelling')""", (draft_id,),
            ).fetchone()
            if active:
                raise ValueError("agent_draft_operation_active")
            now = utc_now()
            operation_id = f"agent_op_{uuid.uuid4().hex[:20]}"
            connection.execute(
                """INSERT INTO agent_draft_operations
                (operation_id, draft_id, revision, kind, status, request_id, input_hash, detail_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'running', ?, ?, '{}', ?, ?)""",
                (operation_id, draft_id, expected_revision, kind, request_id, input_hash, now, now),
            )
            return {"operation_id": operation_id, "draft_id": draft_id, "revision": expected_revision,
                    "kind": kind, "status": "running", "request_id": request_id, "input_hash": input_hash,
                    "detail": {}, "created_at": now, "updated_at": now, "reused": False}

    def get_agent_operation(self, draft_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM agent_draft_operations WHERE draft_id = ?
                AND status IN ('queued', 'running', 'cancelling')""", (draft_id,),
            ).fetchone()
        return _agent_operation_from_row(row) if row else None

    def latest_agent_operation(self, draft_id: str, kind: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM agent_draft_operations WHERE draft_id = ? AND kind = ?
                ORDER BY created_at DESC, rowid DESC LIMIT 1""", (draft_id, kind),
            ).fetchone()
        return _agent_operation_from_row(row) if row else None

    def get_agent_operation_by_id(self, draft_id: str, operation_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM agent_draft_operations WHERE draft_id = ? AND operation_id = ?",
                (draft_id, operation_id),
            ).fetchone()
        if row is None:
            raise KeyError(operation_id)
        return _agent_operation_from_row(row)

    def assert_agent_operation(self, draft_id: str, operation_id: str, expected_revision: int) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT 1 FROM agent_draft_operations o JOIN agent_authoring_drafts d ON d.draft_id = o.draft_id
                WHERE o.draft_id = ? AND o.operation_id = ? AND o.revision = ? AND d.revision = ?
                AND o.status IN ('queued', 'running') AND d.status != 'published'""",
                (draft_id, operation_id, expected_revision, expected_revision),
            ).fetchone()
        return row is not None

    def update_agent_operation(
        self, draft_id: str, operation_id: str, *, detail: dict[str, Any] | None = None,
        status: str | None = None,
    ) -> bool:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """UPDATE agent_draft_operations SET detail_json = COALESCE(?, detail_json),
                status = COALESCE(?, status), updated_at = ? WHERE draft_id = ? AND operation_id = ?
                AND status IN ('queued', 'running', 'cancelling')""",
                (_dump(detail) if detail is not None else None, status, utc_now(), draft_id, operation_id),
            )
            return cursor.rowcount == 1

    def append_agent_operation_tool_event(
        self, draft_id: str, operation_id: str, event: dict[str, Any]
    ) -> bool:
        """Atomically append a bounded, public-only authoring tool audit entry."""
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT detail_json, status FROM agent_draft_operations WHERE draft_id = ? AND operation_id = ?",
                (draft_id, operation_id),
            ).fetchone()
            if row is None or row["status"] not in {"queued", "running"}:
                return False
            detail = _load(row["detail_json"], {})
            if not isinstance(detail, dict):
                detail = {}
            events = list(detail.get("tool_events") or [])[-99:]
            public = {key: value[:100] if isinstance(value, str) else value
                      for key, value in event.items() if key in {"tool", "at", "status", "code"}
                      and (isinstance(value, (bool, int)) or isinstance(value, str)
                           and re.fullmatch(r"[A-Za-z0-9_.:+-]{1,100}", value))}
            events.append(public)
            detail["tool_events"] = events
            connection.execute(
                "UPDATE agent_draft_operations SET detail_json = ?, updated_at = ? WHERE draft_id = ? AND operation_id = ?",
                (_dump(detail), utc_now(), draft_id, operation_id),
            )
            sequence = int(connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM agent_conversation_events WHERE draft_id = ?", (draft_id,),
            ).fetchone()[0])
            connection.execute(
                "INSERT INTO agent_conversation_events (draft_id,sequence,turn,kind,payload_json,created_at) VALUES (?,?,?,?,?,?)",
                (draft_id, sequence, detail.get("turn"), "tool_summary", _dump(public), utc_now()),
            )
            return True

    def merge_agent_operation_detail(
        self, draft_id: str, operation_id: str, patch: dict[str, Any]
    ) -> bool:
        """Merge progress fields without racing task-scoped tool audit entries."""
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT detail_json, status FROM agent_draft_operations WHERE draft_id = ? AND operation_id = ?",
                (draft_id, operation_id),
            ).fetchone()
            if row is None or row["status"] not in {"queued", "running", "cancelling"}:
                return False
            detail = _load(row["detail_json"], {})
            if not isinstance(detail, dict):
                detail = {}
            detail.update(patch)
            connection.execute(
                "UPDATE agent_draft_operations SET detail_json = ?, updated_at = ? WHERE draft_id = ? AND operation_id = ?",
                (_dump(detail), utc_now(), draft_id, operation_id),
            )
            return True

    def finish_agent_operation(self, draft_id: str, operation_id: str, status: str = "completed") -> bool:
        if status in {"queued", "running", "cancelling"}:
            raise ValueError("agent_operation_terminal_status_required")
        return self.update_agent_operation(draft_id, operation_id, status=status)

    def reconcile_interrupted_agent_operation(
        self, draft_id: str, operation_id: str, *, status: str, detail: dict[str, Any]
    ) -> bool:
        """Finalize an interrupted publication only after Git proves its commit landed."""

        if status in {"queued", "running", "cancelling", "interrupted"}:
            raise ValueError("agent_operation_terminal_status_required")
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """UPDATE agent_draft_operations SET status = ?, detail_json = ?, updated_at = ?
                WHERE draft_id = ? AND operation_id = ? AND status = 'interrupted'""",
                (status, _dump(detail), utc_now(), draft_id, operation_id),
            )
            return cursor.rowcount == 1

    def recover_agent_operations(self) -> None:
        """Recover only fully persisted trial jobs; release orphan reservations.

        A process can die between reserving a trial operation and persisting the
        run/attempt owner.  Leaving that reservation active would permanently
        lock the draft, while allowing the scheduler to replay it would grant a
        draft-only execution exception without a persisted proof.  Keep a trial
        reservation only when its run, attempt, current draft revision and
        operation detail form one complete ownership chain; interrupt every
        other trial just like a non-replayable authoring operation.
        """
        now = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """SELECT * FROM agent_draft_operations
                WHERE status IN ('queued', 'running', 'cancelling')"""
            ).fetchall()
            for row in rows:
                if row["kind"] == "trial":
                    # Operation detail is platform-owned state.  Treat a
                    # malformed value as an orphan reservation and recover it
                    # below instead of allowing startup to fail closed at the
                    # whole API process boundary.
                    try:
                        detail = _load(row["detail_json"], {})
                    except (TypeError, ValueError, json.JSONDecodeError):
                        detail = {}
                    trial = detail.get("trial") if isinstance(detail, dict) else None
                    trial_run_id = trial.get("run_id") if isinstance(trial, dict) else None
                    draft_row = connection.execute(
                        "SELECT * FROM agent_authoring_drafts WHERE draft_id = ?",
                        (row["draft_id"],),
                    ).fetchone()
                    attempt_row = None
                    run_row = None
                    if isinstance(trial_run_id, str) and trial_run_id:
                        attempt_row = connection.execute(
                            "SELECT * FROM agent_validation_attempts WHERE draft_id = ? AND run_id = ?",
                            (row["draft_id"], trial_run_id),
                        ).fetchone()
                        run_row = connection.execute(
                            "SELECT * FROM runs WHERE run_id = ?", (trial_run_id,)
                        ).fetchone()
                    attempt_report = _load(attempt_row["report_json"], {}) if attempt_row else {}
                    complete_owner = bool(
                        draft_row is not None
                        and draft_row["status"] == "validating"
                        and int(draft_row["revision"]) == int(row["revision"])
                        and draft_row["validation_run_id"] == trial_run_id
                        and attempt_row is not None
                        and int(attempt_row["revision"]) == int(row["revision"])
                        and attempt_row["completed_at"] is None
                        and run_row is not None
                        and isinstance(trial, dict)
                        and attempt_report.get("type") == "trial"
                        and attempt_report.get("status") == "running"
                        and attempt_report.get("run_id") == trial_run_id
                        and attempt_report.get("operation_id") == row["operation_id"]
                    )
                    if complete_owner:
                        continue

                    # Fail a matching orphan run so the general coordinator
                    # cannot replay it as a normal public Agent execution.
                    if run_row is not None and str(run_row["status"]) not in {
                        "completed", "failed", "cancelled", "inconclusive"
                    }:
                        connection.execute(
                            """UPDATE runs SET status = 'failed', completed_at = ?, error_json = ?
                            WHERE run_id = ?""",
                            (now, _dump({"code": "agent_trial_operation_interrupted"}), trial_run_id),
                        )
                    if attempt_row is not None and attempt_row["completed_at"] is None:
                        interrupted_report = dict(attempt_report) if isinstance(attempt_report, dict) else {}
                        interrupted_report.update(
                            status="interrupted",
                            verdict="INCONCLUSIVE",
                            completed_at=now,
                            errors=[{"code": "agent_trial_operation_interrupted"}],
                        )
                        connection.execute(
                            """UPDATE agent_validation_attempts
                            SET report_json = ?, completed_at = ?
                            WHERE draft_id = ? AND run_id = ?""",
                            (_dump(interrupted_report), now, row["draft_id"], trial_run_id),
                        )
                    if draft_row is not None and draft_row["status"] == "validating" and int(draft_row["revision"]) == int(row["revision"]):
                        metadata = _load(draft_row["metadata_json"], {})
                        if not isinstance(metadata, dict):
                            metadata = {}
                        previous_trial = metadata.get("trial")
                        if isinstance(previous_trial, dict):
                            previous_trial = dict(previous_trial)
                            previous_trial.update(status="interrupted", verdict="INCONCLUSIVE", completed_at=now)
                            previous_trial["errors"] = [{"code": "agent_trial_operation_interrupted"}]
                            metadata["trial"] = previous_trial
                        connection.execute(
                            """UPDATE agent_authoring_drafts SET status = 'draft', validation_run_id = NULL,
                            metadata_json = ?, updated_at = ? WHERE draft_id = ? AND revision = ?""",
                            (_dump(metadata), now, row["draft_id"], row["revision"]),
                        )
                    connection.execute(
                        """UPDATE agent_draft_operations SET status = 'interrupted', detail_json = ?, updated_at = ?
                        WHERE operation_id = ?""",
                        (_dump({"status": "interrupted", "codes": ["agent_trial_operation_interrupted"], "revision": row["revision"], "completed_at": now}), now, row["operation_id"]),
                    )
                    continue

                detail = {**(_load(row["detail_json"], {}) or {}), "status": "interrupted", "codes": ["agent_operation_interrupted"],
                          "revision": row["revision"], "completed_at": now}
                if row["kind"] == "sample_discovery":
                    detail.update(run_id=row["operation_id"], bounded_discovery=True)
                    # Do not let the general scheduler replay discovery as an unrestricted query.
                    connection.execute(
                        """UPDATE runs SET status = 'failed', completed_at = ?, error_json = ?
                        WHERE run_id = ? AND status NOT IN ('completed','failed','cancelled','inconclusive')""",
                        (now, _dump({"code": "agent_operation_interrupted"}), row["operation_id"]),
                    )
                elif row["kind"] == "formal_acceptance":
                    campaign = connection.execute(
                        "SELECT campaign_id FROM agent_acceptance_campaigns WHERE operation_id = ?",
                        (row["operation_id"],),
                    ).fetchone()
                    if campaign is not None:
                        interrupted_report = {
                            "schema_version": "1.0",
                            "type": "formal_acceptance_attempt",
                            "campaign_id": campaign["campaign_id"],
                            "verdict": "NOT_TESTED",
                            "executable": False,
                            "error": {"code": "agent_acceptance_interrupted"},
                            "completed_at": now,
                        }
                        report_digest = "sha256:" + hashlib.sha256(
                            _dump(interrupted_report).encode("utf-8")
                        ).hexdigest()
                        connection.execute(
                            """UPDATE agent_acceptance_campaigns SET status = 'interrupted',
                            phase = 'completed', report_json = ?, report_digest = ?,
                            completed_at = ?, updated_at = ?
                            WHERE campaign_id = ? AND status NOT IN
                            ('passed','failed','blocked','cancelled','interrupted','superseded')""",
                            (_dump(interrupted_report), report_digest, now, now, campaign["campaign_id"]),
                        )
                        connection.execute(
                            """UPDATE agent_acceptance_cases SET status = 'interrupted',
                            phase = 'completed', result_json = ?, completed_at = ?, updated_at = ?
                            WHERE campaign_id = ? AND status NOT IN
                            ('pass','fail','blocked','cancelled','interrupted')""",
                            (
                                _dump({"verdict": "NOT_TESTED", "error": {"code": "agent_acceptance_interrupted"}}),
                                now, now, campaign["campaign_id"],
                            ),
                        )
                        _append_acceptance_event(
                            connection, campaign["campaign_id"], "campaign_interrupted",
                            {"code": "agent_acceptance_interrupted"}, now,
                        )
                connection.execute(
                    "UPDATE agent_draft_operations SET status = 'interrupted', detail_json = ?, updated_at = ? WHERE operation_id = ?",
                    (_dump(detail), now, row["operation_id"]),
                )
                turns = connection.execute(
                    """SELECT turn, decision_json FROM agent_conversation_turns WHERE draft_id = ?
                    AND status IN ('queued','running') AND json_extract(decision_json, '$.task_id') = ?""",
                    (row["draft_id"], row["operation_id"]),
                ).fetchall()
                for turn in turns:
                    decision = _load(turn["decision_json"], {}) or {}
                    decision.update(error_code="agent_operation_interrupted")
                    execution = decision.get("execution")
                    if isinstance(execution, dict):
                        execution["completed_at"] = now
                        if execution.get("started_at"):
                            from datetime import datetime
                            try:
                                execution["elapsed_seconds"] = max(0, (datetime.fromisoformat(now) - datetime.fromisoformat(execution["started_at"])).total_seconds())
                            except (TypeError, ValueError):
                                pass
                    connection.execute(
                        """UPDATE agent_conversation_turns SET status = 'failed', completed_at = ?, decision_json = ?
                        WHERE draft_id = ? AND turn = ?""", (now, _dump(decision), row["draft_id"], turn["turn"]),
                    )
                if row["kind"] == "feedback":
                    connection.execute(
                        "UPDATE agent_conversation_turns SET status = 'needs_review' "
                        "WHERE draft_id = ? AND status = 'waiting'", (row["draft_id"],),
                    )
            # A crash can happen after finishing one turn but before dispatching
            # the next. Never auto-run those orphaned requests on restart: the
            # user must inspect the current revision and resubmit explicitly.
            connection.execute(
                "UPDATE agent_conversation_turns SET status = 'needs_review' "
                "WHERE status = 'waiting'"
            )

    def get_agent_authoring_draft(self, draft_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM agent_authoring_drafts WHERE draft_id = ?", (draft_id,)
            ).fetchone()
        if row is None:
            raise KeyError(draft_id)
        return _agent_authoring_draft_from_row(row)

    def list_agent_authoring_drafts(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM agent_authoring_drafts ORDER BY updated_at DESC"
            ).fetchall()
        return [_agent_authoring_draft_from_row(row) for row in rows]

    def delete_agent_authoring_draft(
        self,
        draft_id: str,
        *,
        expected_revision: int,
        audit_event_id: str,
        agent_id: str,
        detail: dict[str, Any],
        operation_id: str | None = None,
    ) -> list[str]:
        """Delete authoring-only state while preserving immutable validation runs."""
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT revision FROM agent_authoring_drafts WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
            if row is None:
                raise KeyError(draft_id)
            if int(row["revision"]) != int(expected_revision):
                raise ValueError("agent_draft_conflict")
            active = connection.execute(
                """SELECT operation_id FROM agent_draft_operations WHERE draft_id = ?
                AND status IN ('queued','running','cancelling')""", (draft_id,),
            ).fetchone()
            if active and active["operation_id"] != operation_id:
                raise ValueError("agent_draft_operation_active")
            validation_rows = connection.execute(
                "SELECT run_id FROM agent_validation_attempts WHERE draft_id = ? ORDER BY created_at",
                (draft_id,),
            ).fetchall()
            retained_run_ids = [str(item["run_id"]) for item in validation_rows]
            connection.execute(
                "DELETE FROM agent_validation_attempts WHERE draft_id = ?", (draft_id,)
            )
            connection.execute(
                "DELETE FROM agent_conversation_turns WHERE draft_id = ?", (draft_id,)
            )
            connection.execute("DELETE FROM agent_authoring_ui_state WHERE draft_id = ?", (draft_id,))
            connection.execute(
                "DELETE FROM agent_authoring_revisions WHERE draft_id = ?", (draft_id,)
            )
            connection.execute(
                "DELETE FROM agent_authoring_drafts WHERE draft_id = ?", (draft_id,)
            )
            connection.execute("DELETE FROM agent_draft_operations WHERE draft_id = ?", (draft_id,))
            connection.execute(
                """INSERT INTO agent_management_events
                (event_id, agent_id, action, from_version, to_version, agent_hash,
                 branch, commit_sha, detail_json, created_at)
                VALUES (?, ?, 'draft_deleted', NULL, NULL, NULL, NULL, NULL, ?, ?)""",
                (audit_event_id, agent_id, _dump(detail), utc_now()),
            )
        return retained_run_ids

    def get_agent_authoring_ui_state(self, draft_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT last_step, updated_at FROM agent_authoring_ui_state WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
        return None if row is None else {
            "last_step": str(row["last_step"]),
            "updated_at": str(row["updated_at"]),
        }

    def save_agent_authoring_ui_state(self, draft_id: str, last_step: str) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._connect() as connection:
            if connection.execute(
                "SELECT 1 FROM agent_authoring_drafts WHERE draft_id = ?", (draft_id,)
            ).fetchone() is None:
                raise KeyError(draft_id)
            connection.execute(
                """INSERT INTO agent_authoring_ui_state (draft_id, last_step, updated_at)
                VALUES (?, ?, ?) ON CONFLICT(draft_id) DO UPDATE SET
                last_step = excluded.last_step, updated_at = excluded.updated_at""",
                (draft_id, last_step, now),
            )
        return {"last_step": last_step, "updated_at": now}

    def get_agent_authoring_revision(self, draft_id: str, revision: int) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM agent_authoring_revisions
                WHERE draft_id = ? AND revision = ?""", (draft_id, revision)
            ).fetchone()
        if row is None:
            raise KeyError((draft_id, revision))
        return {
            "draft_id": draft_id,
            "revision": int(row["revision"]),
            "package": _load(row["package_json"], {}),
            "diff": _load(row["diff_json"], []),
            "created_at": row["created_at"],
        }

    def list_agent_authoring_revisions(self, draft_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT revision, diff_json, created_at FROM agent_authoring_revisions
                WHERE draft_id = ? ORDER BY revision""", (draft_id,)
            ).fetchall()
        return [
            {"revision": int(row["revision"]), "diff": _load(row["diff_json"], []),
             "created_at": row["created_at"]}
            for row in rows
        ]

    def save_agent_conversation_turn(self, item: dict[str, Any]) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT OR REPLACE INTO agent_conversation_turns
                (draft_id, turn, parent_turn, kind, status, user_message,
                 decision_json, base_revision, result_revision, diff_json,
                 created_at, completed_at, request_id, input_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    item["draft_id"], int(item["turn"]), item.get("parent_turn"),
                    item["kind"], item["status"], item.get("user_message"),
                    _dump(item.get("decision") or {}), item.get("base_revision"),
                    item.get("result_revision"), _dump(item.get("diff") or []),
                    item.get("created_at") or utc_now(), item.get("completed_at"),
                    item.get("request_id"), item.get("input_hash"),
                ),
            )

    def pending_confirmed_trial_reviews(self) -> list[dict[str, Any]]:
        # Select only confirmed handoffs still pointing to the active revision/run.
        with self._connect() as con:
            rows = con.execute("""SELECT t.draft_id, t.turn, t.result_revision, t.decision_json
                FROM agent_authoring_drafts d JOIN agent_conversation_turns t ON t.draft_id=d.draft_id
                AND t.result_revision=d.revision WHERE d.status!='published' AND d.validation_run_id IS NOT NULL
                AND t.status='completed' AND json_extract(t.decision_json,'$.review_action')='apply'
                AND json_extract(t.decision_json,'$.recheck_error') IS NULL
                AND json_extract(t.decision_json,'$.new_run_id')=d.validation_run_id
                AND NOT EXISTS (SELECT 1 FROM agent_conversation_turns u WHERE u.draft_id=d.draft_id
                 AND json_extract(u.decision_json,'$.review_binding.run_id')=d.validation_run_id)""").fetchall()
        return [{"draft_id": r["draft_id"], "turn": r["turn"], "result_revision": r["result_revision"],
                 "decision": _load(r["decision_json"], {})} for r in rows]

    def note_blocked_trial_recheck(self, turn, run_id: str, code: str) -> None:
        with self._lock, self._connect() as con:
            con.execute("""UPDATE agent_conversation_turns SET decision_json=json_set(decision_json,'$.recheck_error',?)
                WHERE draft_id=? AND turn=? AND status='completed' AND json_extract(decision_json,'$.new_run_id')=?""",
                        (code, turn["draft_id"], turn["turn"], run_id))

    def has_current_trial_review(self, draft_id, run_id, revision):
        with self._connect() as con:
            return con.execute("""SELECT 1 FROM agent_conversation_turns WHERE draft_id=? AND base_revision=?
                AND json_extract(decision_json,'$.review_binding.run_id')=? LIMIT 1""",
                               (draft_id, revision, run_id)).fetchone() is not None

    def finish_trial_review_turn(self, item: dict[str, Any], operation_id: str) -> bool:
        """A late model reply cannot approve a cancelled turn or another trial/revision."""
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """UPDATE agent_conversation_turns SET status='completed', decision_json=?,
                result_revision=?, completed_at=? WHERE draft_id=? AND turn=? AND status='running'
                AND EXISTS (SELECT 1 FROM agent_authoring_drafts d JOIN agent_draft_operations o
                ON o.draft_id=d.draft_id WHERE d.draft_id=? AND d.revision=? AND d.validation_run_id=?
                AND d.status!='published' AND o.operation_id=? AND o.revision=d.revision AND o.status='running')""",
                (_dump(item["decision"]), item["result_revision"], item["completed_at"], item["draft_id"], item["turn"],
                 item["draft_id"], item["base_revision"], item["decision"]["review_binding"]["run_id"], operation_id))
            return cursor.rowcount == 1

    def list_agent_conversation_turns(self, draft_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM agent_conversation_turns
                WHERE draft_id = ? ORDER BY turn""", (draft_id,)
            ).fetchall()
        return [
            {
                "draft_id": row["draft_id"], "turn": int(row["turn"]),
                "parent_turn": row["parent_turn"], "kind": row["kind"],
                "status": row["status"], "user_message": row["user_message"],
                "decision": _load(row["decision_json"], {}),
                "base_revision": row["base_revision"],
                "result_revision": row["result_revision"],
                "diff": _load(row["diff_json"], []),
                "created_at": row["created_at"], "completed_at": row["completed_at"],
                "request_id": row["request_id"], "input_hash": row["input_hash"],
            }
            for row in rows
        ]

    def create_agent_feedback_turn(
        self, draft_id: str, *, item: dict[str, Any], base_turn: int,
        input_hash: str, enqueue_if_busy: bool,
    ) -> dict[str, Any]:
        """Accept a turn atomically; waiting turns never claim the active-operation slot."""
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            request_id = item.get("request_id")
            if request_id:
                prior = connection.execute(
                    "SELECT * FROM agent_conversation_turns WHERE draft_id = ? AND request_id = ?",
                    (draft_id, request_id),
                ).fetchone()
                if prior is not None:
                    if prior["input_hash"] != input_hash:
                        raise ValueError("agent_request_conflict")
                    decision = _load(prior["decision_json"], {}) or {}
                    return {"turn": int(prior["turn"]), "status": prior["status"],
                            "task_id": decision.get("task_id"), "reused": True}
            draft = connection.execute(
                "SELECT revision, status FROM agent_authoring_drafts WHERE draft_id = ?", (draft_id,),
            ).fetchone()
            if draft is None:
                raise KeyError(draft_id)
            if draft["status"] == "published":
                raise ValueError("agent_draft_published")
            if int(draft["revision"]) != int(item["base_revision"]):
                raise ValueError("agent_draft_conflict")
            latest = connection.execute(
                "SELECT COALESCE(MAX(turn), 0) FROM agent_conversation_turns WHERE draft_id = ?", (draft_id,),
            ).fetchone()[0]
            if int(base_turn) != int(latest):
                raise ValueError("agent_draft_conflict")
            active = connection.execute(
                "SELECT kind FROM agent_draft_operations WHERE draft_id = ? "
                "AND status IN ('queued','running','cancelling')", (draft_id,),
            ).fetchone()
            if active and (not enqueue_if_busy or active["kind"] != "feedback"):
                raise ValueError("agent_draft_operation_active")
            if active:
                waiting_count = connection.execute(
                    "SELECT COUNT(*) FROM agent_conversation_turns "
                    "WHERE draft_id = ? AND status = 'waiting'", (draft_id,),
                ).fetchone()[0]
                if waiting_count >= 20:
                    raise ValueError("agent_feedback_queue_full")
            if not active:
                pending = connection.execute(
                    "SELECT 1 FROM agent_conversation_turns WHERE draft_id = ? AND status = 'waiting'",
                    (draft_id,),
                ).fetchone()
                if pending:
                    raise ValueError("agent_draft_operation_active")
            item["turn"] = int(latest) + 1
            item["status"] = "waiting" if active else "queued"
            operation_id = None
            if not active:
                operation_id = f"agent_op_{uuid.uuid4().hex[:20]}"
                connection.execute(
                    "INSERT INTO agent_draft_operations "
                    "(operation_id,draft_id,revision,kind,status,request_id,input_hash,detail_json,created_at,updated_at) "
                    "VALUES (?,?,?,'feedback','running',?,?,?, ?,?)",
                    (operation_id, draft_id, item["base_revision"], request_id, input_hash,
                     _dump({"turn": item["turn"], "phase": "queued", "completed_units": 0,
                            "total_units": 4, "timeout_seconds": item["decision"]["execution"]["timeout_seconds"]}),
                     item["created_at"], item["created_at"]),
                )
                item["decision"]["task_id"] = operation_id
            connection.execute(
                "INSERT INTO agent_conversation_turns "
                "(draft_id,turn,parent_turn,kind,status,user_message,decision_json,base_revision,result_revision,"
                "diff_json,created_at,completed_at,request_id,input_hash) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (draft_id, item["turn"], item.get("parent_turn"), "feedback", item["status"],
                 item["user_message"], _dump(item["decision"]), item["base_revision"], None, "[]",
                 item["created_at"], None, request_id, input_hash),
            )
            return {"turn": item["turn"], "status": item["status"],
                    "task_id": operation_id, "reused": False}

    def pause_agent_feedback_queue(self, draft_id: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "UPDATE agent_conversation_turns SET status = 'needs_review' "
                "WHERE draft_id = ? AND status = 'waiting'", (draft_id,),
            )

    def claim_next_agent_feedback(self, draft_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM agent_draft_operations WHERE draft_id = ? "
                "AND status IN ('queued','running','cancelling')", (draft_id,),
            ).fetchone():
                return None
            row = connection.execute(
                "SELECT * FROM agent_conversation_turns WHERE draft_id = ? AND status = 'waiting' "
                "ORDER BY turn LIMIT 1", (draft_id,),
            ).fetchone()
            if row is None:
                return None
            draft = connection.execute(
                "SELECT revision,status FROM agent_authoring_drafts WHERE draft_id = ?", (draft_id,),
            ).fetchone()
            if draft is None or draft["status"] == "published" or int(draft["revision"]) != int(row["base_revision"]):
                connection.execute(
                    "UPDATE agent_conversation_turns SET status = 'needs_review' "
                    "WHERE draft_id = ? AND status = 'waiting'", (draft_id,),
                )
                return None
            operation_id = f"agent_op_{uuid.uuid4().hex[:20]}"
            decision = _load(row["decision_json"], {}) or {}
            decision["task_id"] = operation_id
            now = utc_now()
            connection.execute(
                "INSERT INTO agent_draft_operations "
                "(operation_id,draft_id,revision,kind,status,request_id,input_hash,detail_json,created_at,updated_at) "
                "VALUES (?,?,?,'feedback','running',?,?,?, ?,?)",
                (operation_id, draft_id, row["base_revision"], row["request_id"], row["input_hash"],
                 _dump({"turn": row["turn"], "phase": "queued", "completed_units": 0, "total_units": 4,
                        "timeout_seconds": decision.get("execution", {}).get("timeout_seconds", 3600)}), now, now),
            )
            connection.execute(
                "UPDATE agent_conversation_turns SET status = 'queued', decision_json = ? "
                "WHERE draft_id = ? AND turn = ?",
                (_dump(decision), draft_id, row["turn"]),
            )
            return {"turn": int(row["turn"]), "task_id": operation_id}

    def append_agent_conversation_event(
        self, draft_id: str, kind: str, payload: dict[str, Any], turn: int | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            sequence = int(connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM agent_conversation_events WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()[0])
            now = utc_now()
            connection.execute(
                "INSERT INTO agent_conversation_events "
                "(draft_id,sequence,turn,kind,payload_json,created_at) VALUES (?,?,?,?,?,?)",
                (draft_id, sequence, turn, kind, _dump(payload), now),
            )
            return {"sequence": sequence, "turn": turn, "kind": kind,
                    "payload": payload, "created_at": now}

    def list_agent_conversation_events(self, draft_id: str, after: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM agent_conversation_events WHERE draft_id = ? AND sequence > ? "
                "ORDER BY sequence LIMIT ?", (draft_id, after, min(max(limit, 1), 100)),
            ).fetchall()
        return [{"sequence": int(row["sequence"]), "turn": row["turn"], "kind": row["kind"],
                 "payload": _load(row["payload_json"], {}), "created_at": row["created_at"]} for row in rows]

    def latest_agent_conversation_event_sequence(self, draft_id: str) -> int:
        with self._connect() as connection:
            return int(connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM agent_conversation_events WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()[0])

    def list_agent_conversation_turn_diagnostics(self, draft_id: str, turn: int) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM agent_conversation_events WHERE draft_id = ? AND turn = ? "
                "AND kind IN ('tool_summary','runtime_diagnostic') ORDER BY sequence DESC LIMIT 100",
                (draft_id, turn),
            ).fetchall()
        return [{"sequence": int(row["sequence"]), "turn": row["turn"], "kind": row["kind"],
                 "payload": _load(row["payload_json"], {}), "created_at": row["created_at"]} for row in reversed(rows)]

    def create_agent_acceptance_campaign(
        self, *, campaign: dict[str, Any], cases: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Persist an immutable campaign request and its ordered cases."""
        now = campaign.get("created_at") or utc_now()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            prior = connection.execute(
                "SELECT * FROM agent_acceptance_campaigns WHERE draft_id = ? AND request_id = ?",
                (campaign["draft_id"], campaign["request_id"]),
            ).fetchone()
            if prior is not None:
                if prior["request_hash"] != campaign["request_hash"]:
                    raise ValueError("agent_acceptance_request_conflict")
                return _agent_acceptance_campaign_from_row(prior)
            connection.execute(
                """INSERT INTO agent_acceptance_campaigns
                (campaign_id, draft_id, revision, operation_id, request_id, request_hash,
                 agent_id, acceptance_mode, status, phase, runtime_json, digests_json,
                 report_json, artifact_dir, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?)""",
                (
                    campaign["campaign_id"], campaign["draft_id"], campaign["revision"],
                    campaign["operation_id"], campaign["request_id"], campaign["request_hash"],
                    campaign["agent_id"], campaign["acceptance_mode"],
                    campaign.get("status") or "queued", campaign.get("phase") or "preparing",
                    _dump(campaign.get("runtime") or {}), _dump(campaign.get("digests") or {}),
                    campaign.get("artifact_dir"), now, now,
                ),
            )
            for index, item in enumerate(cases):
                connection.execute(
                    """INSERT INTO agent_acceptance_cases
                    (campaign_id, case_id, case_order, input_json, sensitive_fingerprints_json,
                     status, phase, result_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'queued', 'preparing', '{}', ?, ?)""",
                    (
                        campaign["campaign_id"], item["case_id"], index,
                        _dump(item.get("input") or {}),
                        _dump(item.get("sensitive_fingerprints") or {}), now, now,
                    ),
                )
            _append_acceptance_event(connection, campaign["campaign_id"], "campaign_queued", {
                "case_count": len(cases), "acceptance_mode": campaign["acceptance_mode"]
            }, now)
            row = connection.execute(
                "SELECT * FROM agent_acceptance_campaigns WHERE campaign_id = ?",
                (campaign["campaign_id"],),
            ).fetchone()
        return _agent_acceptance_campaign_from_row(row)

    def get_agent_acceptance_campaign(self, draft_id: str, campaign_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM agent_acceptance_campaigns WHERE draft_id = ? AND campaign_id = ?",
                (draft_id, campaign_id),
            ).fetchone()
            if row is None:
                raise KeyError(campaign_id)
            case_rows = connection.execute(
                "SELECT * FROM agent_acceptance_cases WHERE campaign_id = ? ORDER BY case_order",
                (campaign_id,),
            ).fetchall()
        value = _agent_acceptance_campaign_from_row(row)
        value["cases"] = [_agent_acceptance_case_from_row(item) for item in case_rows]
        return value

    def get_agent_acceptance_campaign_by_id(self, campaign_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM agent_acceptance_campaigns WHERE campaign_id = ?",
                (campaign_id,),
            ).fetchone()
            if row is None:
                raise KeyError(campaign_id)
            case_rows = connection.execute(
                "SELECT * FROM agent_acceptance_cases WHERE campaign_id = ? ORDER BY case_order",
                (campaign_id,),
            ).fetchall()
        value = _agent_acceptance_campaign_from_row(row)
        value["cases"] = [_agent_acceptance_case_from_row(item) for item in case_rows]
        return value

    def list_agent_acceptance_campaigns(self, draft_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM agent_acceptance_campaigns WHERE draft_id = ?
                ORDER BY created_at DESC, rowid DESC""", (draft_id,),
            ).fetchall()
        return [_agent_acceptance_campaign_from_row(row) for row in rows]

    def update_agent_acceptance_campaign(
        self, draft_id: str, campaign_id: str, *, status: str | None = None,
        phase: str | None = None, report: dict[str, Any] | None = None,
        report_digest: str | None = None, cancel_requested: bool | None = None,
        started_at: str | None = None, completed_at: str | None = None,
        event_type: str | None = None, event_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """UPDATE agent_acceptance_campaigns SET
                status = COALESCE(?, status), phase = COALESCE(?, phase),
                report_json = COALESCE(?, report_json), report_digest = COALESCE(?, report_digest),
                cancel_requested = COALESCE(?, cancel_requested),
                started_at = COALESCE(?, started_at), completed_at = COALESCE(?, completed_at),
                updated_at = ? WHERE draft_id = ? AND campaign_id = ?""",
                (
                    status, phase, _dump(report) if report is not None else None, report_digest,
                    int(cancel_requested) if cancel_requested is not None else None,
                    started_at, completed_at, now, draft_id, campaign_id,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError(campaign_id)
            if event_type:
                _append_acceptance_event(connection, campaign_id, event_type, event_data or {}, now)
            row = connection.execute(
                "SELECT * FROM agent_acceptance_campaigns WHERE campaign_id = ?", (campaign_id,),
            ).fetchone()
        return _agent_acceptance_campaign_from_row(row)

    def update_agent_acceptance_case(
        self, campaign_id: str, case_id: str, *, status: str | None = None,
        phase: str | None = None, baseline_run_id: str | None = None,
        free_query_run_id: str | None = None, fixed_agent_run_id: str | None = None,
        result: dict[str, Any] | None = None, started_at: str | None = None,
        completed_at: str | None = None, event_type: str | None = None,
        event_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """UPDATE agent_acceptance_cases SET status = COALESCE(?, status),
                phase = COALESCE(?, phase), baseline_run_id = COALESCE(?, baseline_run_id),
                free_query_run_id = COALESCE(?, free_query_run_id),
                fixed_agent_run_id = COALESCE(?, fixed_agent_run_id),
                result_json = COALESCE(?, result_json), started_at = COALESCE(?, started_at),
                completed_at = COALESCE(?, completed_at), updated_at = ?
                WHERE campaign_id = ? AND case_id = ?""",
                (
                    status, phase, baseline_run_id, free_query_run_id, fixed_agent_run_id,
                    _dump(result) if result is not None else None, started_at, completed_at,
                    now, campaign_id, case_id,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError((campaign_id, case_id))
            if event_type:
                _append_acceptance_event(connection, campaign_id, event_type, {
                    "case_id": case_id, **(event_data or {})
                }, now)
            row = connection.execute(
                "SELECT * FROM agent_acceptance_cases WHERE campaign_id = ? AND case_id = ?",
                (campaign_id, case_id),
            ).fetchone()
        return _agent_acceptance_case_from_row(row)

    def agent_acceptance_events_after(self, campaign_id: str, sequence: int = 0) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT sequence, event_type, data_json, created_at
                FROM agent_acceptance_events WHERE campaign_id = ? AND sequence > ?
                ORDER BY sequence""", (campaign_id, sequence),
            ).fetchall()
        return [{"sequence": int(row["sequence"]), "type": row["event_type"],
                 "data": _load(row["data_json"], {}), "created_at": row["created_at"]}
                for row in rows]

    def bind_agent_acceptance_report(
        self, *, draft_id: str, campaign_id: str, revision: int,
        operation_id: str, report: dict[str, Any], report_digest: str,
        campaign_status: str,
    ) -> bool:
        """Atomically bind a current formal result and release its draft lock."""
        now = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            draft = connection.execute(
                "SELECT revision, status FROM agent_authoring_drafts WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
            operation = connection.execute(
                """SELECT 1 FROM agent_draft_operations WHERE draft_id = ? AND operation_id = ?
                AND revision = ? AND status IN ('queued','running','cancelling')""",
                (draft_id, operation_id, revision),
            ).fetchone()
            if draft is None or int(draft["revision"]) != int(revision) or draft["status"] == "published" or operation is None:
                return False
            connection.execute(
                """UPDATE agent_authoring_drafts SET validation_json = ?, status = ?, updated_at = ?
                WHERE draft_id = ? AND revision = ?""",
                (_dump(report), "validated" if report.get("verdict") == "PASS" else "needs_review",
                 now, draft_id, revision),
            )
            connection.execute(
                """UPDATE agent_acceptance_campaigns SET status = ?, phase = 'completed',
                report_json = ?, report_digest = ?, completed_at = ?, updated_at = ?
                WHERE draft_id = ? AND campaign_id = ?""",
                (campaign_status, _dump(report), report_digest, now, now, draft_id, campaign_id),
            )
            connection.execute(
                "UPDATE agent_draft_operations SET status = ?, updated_at = ? WHERE operation_id = ?",
                (campaign_status, now, operation_id),
            )
            _append_acceptance_event(connection, campaign_id, "campaign_completed", {
                "verdict": report.get("verdict"), "report_digest": report_digest
            }, now)
        return True

    def save_agent_validation_attempt(
        self, *, draft_id: str, run_id: str, revision: int,
        report: dict[str, Any], report_digest: str | None,
        completed_at: str | None = None,
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT OR REPLACE INTO agent_validation_attempts
                (draft_id, run_id, revision, report_json, report_digest, created_at, completed_at)
                VALUES (?, ?, ?, ?, ?, COALESCE((SELECT created_at FROM agent_validation_attempts
                WHERE draft_id = ? AND run_id = ?), ?), ?)""",
                (draft_id, run_id, revision, _dump(report), report_digest,
                 draft_id, run_id, utc_now(), completed_at),
            )

    def get_agent_validation_attempt(self, draft_id: str, run_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM agent_validation_attempts
                WHERE draft_id = ? AND run_id = ?""", (draft_id, run_id)
            ).fetchone()
        if row is None:
            raise KeyError((draft_id, run_id))
        return {
            "draft_id": row["draft_id"], "run_id": row["run_id"],
            "revision": int(row["revision"]), "report": _load(row["report_json"], {}),
            "report_digest": row["report_digest"], "created_at": row["created_at"],
            "completed_at": row["completed_at"],
        }

    def save_agent_run_snapshot(
        self, run_id: str, manifest: dict[str, Any], *, rules_source: str | None = None,
        draft_id: str | None = None, revision: int | None = None,
    ) -> None:
        from .workflows import agent_digest

        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT OR REPLACE INTO agent_run_snapshots
                (run_id, agent_id, agent_version, agent_digest, manifest_json,
                 rules_source, validation_draft_id, validation_revision)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id, str(manifest.get("slug") or ""), str(manifest.get("version") or ""),
                    agent_digest(manifest), _dump(manifest), rules_source, draft_id, revision,
                ),
            )

    def get_agent_run_snapshot(self, run_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM agent_run_snapshots WHERE run_id = ?", (run_id,)
            ).fetchone()
        if row is None:
            raise KeyError(run_id)
        return {
            "run_id": row["run_id"], "agent_id": row["agent_id"],
            "agent_version": row["agent_version"], "agent_digest": row["agent_digest"],
            "manifest": _load(row["manifest_json"], {}), "rules_source": row["rules_source"],
            "validation_draft_id": row["validation_draft_id"],
            "validation_revision": row["validation_revision"],
        }

    def append_agent_management_event(
        self, *, event_id: str, agent_id: str, action: str,
        from_version: str | None = None, to_version: str | None = None,
        agent_hash: str | None = None, branch: str | None = None,
        commit_sha: str | None = None, detail: dict[str, Any] | None = None,
    ) -> None:
        with self._lock, self._connect() as connection:
            if action in {"published", "deleted"}:
                connection.execute("INSERT OR IGNORE INTO agent_published_identities VALUES (?, ?)",
                                   (agent_id, utc_now()))
            connection.execute(
                """INSERT INTO agent_management_events
                (event_id, agent_id, action, from_version, to_version, agent_hash,
                 branch, commit_sha, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (event_id, agent_id, action, from_version, to_version, agent_hash,
                 branch, commit_sha, _dump(detail or {}), utc_now()),
            )

    def count_open_agent_runs(self, agent_id: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT COUNT(*) AS count FROM runs WHERE agent_id = ?
                AND status NOT IN ('completed', 'inconclusive', 'failed', 'cancelled')""",
                (agent_id,),
            ).fetchone()
        return int(row["count"] if row else 0)

    def get_draft(self, draft_id: str) -> DraftRecord:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM drafts WHERE draft_id = ?", (draft_id,)).fetchone()
        if row is None:
            raise KeyError(draft_id)
        return DraftRecord(
            draft_id=row["draft_id"],
            run_id=row["run_id"],
            status=row["status"],
            path=row["path"],
            origin=_load(row["origin_json"], {}),
            validation=_load(row["validation_json"], {}),
            created_at=row["created_at"],
        )


def _dump(value: Any) -> str:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _load(value: str | None, default: Any) -> Any:
    if not value:
        return default
    return json.loads(value)


def _free_query_session_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "session_id": row["session_id"],
        "original_query": row["original_query"],
        "runtime": _load(row["runtime_json"], {}),
        "thread_id": row["thread_id"],
        "status": row["status"],
        "current_iteration": int(row["current_iteration"]),
        "accepted_iteration": row["accepted_iteration"],
        "accepted_result_digest": row["accepted_result_digest"],
        "accepted_at": row["accepted_at"],
        "draft_id": row["draft_id"],
        "pending_feedback": _load(row["pending_feedback_json"], None),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _agent_acceptance_campaign_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "campaign_id": row["campaign_id"], "draft_id": row["draft_id"],
        "revision": int(row["revision"]), "operation_id": row["operation_id"],
        "request_id": row["request_id"], "request_hash": row["request_hash"],
        "agent_id": row["agent_id"], "acceptance_mode": row["acceptance_mode"],
        "status": row["status"], "phase": row["phase"],
        "runtime": _load(row["runtime_json"], {}), "digests": _load(row["digests_json"], {}),
        "report": _load(row["report_json"], {}), "report_digest": row["report_digest"],
        "artifact_dir": row["artifact_dir"], "cancel_requested": bool(row["cancel_requested"]),
        "created_at": row["created_at"], "started_at": row["started_at"],
        "completed_at": row["completed_at"], "updated_at": row["updated_at"],
    }


def _agent_acceptance_case_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "campaign_id": row["campaign_id"], "case_id": row["case_id"],
        "case_order": int(row["case_order"]), "input": _load(row["input_json"], {}),
        "sensitive_fingerprints": _load(row["sensitive_fingerprints_json"], {}),
        "status": row["status"], "phase": row["phase"],
        "baseline_run_id": row["baseline_run_id"],
        "free_query_run_id": row["free_query_run_id"],
        "fixed_agent_run_id": row["fixed_agent_run_id"],
        "result": _load(row["result_json"], {}), "created_at": row["created_at"],
        "started_at": row["started_at"], "completed_at": row["completed_at"],
        "updated_at": row["updated_at"],
    }


def _append_acceptance_event(
    connection: sqlite3.Connection, campaign_id: str, event_type: str,
    data: dict[str, Any], created_at: str,
) -> None:
    current = connection.execute(
        "SELECT COALESCE(MAX(sequence), 0) FROM agent_acceptance_events WHERE campaign_id = ?",
        (campaign_id,),
    ).fetchone()
    sequence = int(current[0]) + 1
    connection.execute(
        """INSERT INTO agent_acceptance_events
        (campaign_id, sequence, event_type, data_json, created_at) VALUES (?, ?, ?, ?, ?)""",
        (campaign_id, sequence, event_type, _dump(data), created_at),
    )


def _agent_operation_from_row(row: sqlite3.Row) -> dict[str, Any]:
    value = dict(row)
    raw_detail = value.pop("detail_json", "{}")
    try:
        detail = _load(raw_detail, {})
    except (TypeError, ValueError, json.JSONDecodeError):
        # Operation details are diagnostics, never execution authority.  A
        # malformed detail must not prevent the draft list or status endpoint
        # from loading; recovery will interrupt the orphan reservation.
        detail = {}
    value["detail"] = detail if isinstance(detail, dict) else {}
    return value


def _agent_authoring_draft_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "draft_id": row["draft_id"], "agent_id": row["agent_id"],
        "source_type": row["source_type"], "status": row["status"],
        "revision": int(row["revision"]), "path": row["path"],
        "thread_id": row["thread_id"], "source_version": row["source_version"],
        "source_hash": row["source_hash"], "target_version": row["target_version"],
        "risk_class": row["risk_class"], "validation_run_id": row["validation_run_id"],
        "validation": _load(row["validation_json"], {}),
        "metadata": _load(row["metadata_json"], {}),
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def _free_query_iteration_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "session_id": row["session_id"],
        "iteration": int(row["iteration"]),
        "run_id": row["run_id"],
        "parent_iteration": row["parent_iteration"],
        "feedback": row["feedback"],
        "feedback_type": row["feedback_type"],
        "execution_action": row["execution_action"],
        "decision": _load(row["decision_json"], {}),
        "plan_digest": row["plan_digest"],
        "result_digest": row["result_digest"],
        "source_run_id": row["source_run_id"],
        "created_at": row["created_at"],
        "completed_at": row["completed_at"],
    }


def _free_query_feedback_request_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "feedback_request_id": row["feedback_request_id"],
        "session_id": row["session_id"],
        "base_iteration": int(row["base_iteration"]),
        "status": row["status"],
        "phase": row["phase"],
        "feedback": row["feedback"],
        "feedback_type_hint": row["feedback_type_hint"],
        "locale": row["locale"],
        "supplemental_input": row["supplemental_input"],
        "decision": _load(row["decision_json"], {}),
        "run_id": row["run_id"],
        "event_sequence": int(row["event_sequence"]),
        "error": _load(row["error_json"], None),
        "cancel_requested": bool(row["cancel_requested"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
    }


def _execution_job_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "job_id": row["job_id"],
        "workload_class": row["workload_class"],
        "subject_id": row["subject_id"],
        "status": row["status"],
        "priority": int(row["priority"]),
        "attempt": int(row["attempt"]),
        "lease_owner": row["lease_owner"],
        "lease_expires_at": row["lease_expires_at"],
        "heartbeat_at": row["heartbeat_at"],
        "error": _load(row["error_json"], None),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
    }


def _role_matching_session_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "session_id": row["session_id"], "status": row["status"], "phase": row["phase"],
        "locale": row["locale"], "paths": _load(row["paths_json"], []),
        "runtime": _load(row["runtime_json"], {}), "thread_id": row["thread_id"],
        "consent_to_runtime": bool(row["consent_to_runtime"]),
        "current_revision": int(row["current_revision"]), "active_job_id": row["active_job_id"],
        "event_sequence": int(row["event_sequence"]), "error": _load(row["error_json"], None),
        "created_at": row["created_at"], "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
    }


def _role_matching_document_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "document_id": row["document_id"], "sha256": row["sha256"], "name": row["name"],
        "extension": row["extension"], "size_bytes": int(row["size_bytes"]),
        "modified_ns": row["modified_at"], "paths": _load(row["paths_json"], []),
        "parser_version": row["parser_version"], "status": row["status"],
        "issue": _load(row["issue_json"], None), "chunk_count": int(row["chunk_count"]),
        "cache_path": row["cache_path"], "active": bool(row["active"]),
        "excluded": bool(row["excluded"]),
    }


def _role_matching_revision_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "session_id": row["session_id"], "revision": int(row["revision"]),
        "parent_revision": row["parent_revision"], "mode": row["mode"],
        "catalog_digest": row["catalog_digest"],
        "document_ids": _load(row["document_ids_json"], []),
        "result": _load(row["result_json"], {}), "result_digest": row["result_digest"],
        "created_at": row["created_at"], "completed_at": row["completed_at"],
    }


def _role_matching_turn_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "session_id": row["session_id"], "turn": int(row["turn"]),
        "base_revision": row["base_revision"], "result_revision": row["result_revision"],
        "kind": row["kind"], "status": row["status"], "message": row["message"],
        "rematch_mode": row["rematch_mode"], "added_paths": _load(row["added_paths_json"], []),
        "excluded_document_ids": _load(row["excluded_document_ids_json"], []),
        "decision": _load(row["decision_json"], {}), "created_at": row["created_at"],
        "completed_at": row["completed_at"],
    }


def _structured_artifact_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "artifact_id": row["artifact_id"],
        "run_id": row["run_id"],
        "format": row["format"],
        "row_count": int(row["row_count"]),
        "byte_count": int(row["byte_count"]),
        "sha256": row["sha256"],
        "classification": row["classification"],
        "hashed_indexes": _load(row["hashed_indexes_json"], []),
        "path": row["path"],
        "protected_key": bytes(row["protected_key"]),
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "deleted_at": row["deleted_at"],
        "deletion_reason": row["deletion_reason"],
    }


def _run_from_row(row: sqlite3.Row) -> RunRecord:
    result_data = _load(row["result_json"], None)
    return RunRecord(
        run_id=row["run_id"],
        mode=RunMode(row["mode"]),
        status=RunStatus(row["status"]),
        agent_id=row["agent_id"],
        workflow_id=row["workflow_id"],
        parent_run_id=row["parent_run_id"],
        node_id=row["node_id"],
        query=row["query"],
        query_origin=row["query_origin"],
        input=_load(row["input_json"], {}),
        plan=_load(row["plan_json"], None),
        result=RunResult.model_validate(result_data) if result_data else None,
        thread_id=row["thread_id"],
        runtime=(
            RuntimeSnapshot.model_validate(_load(row["runtime_json"], {}))
            if "runtime_json" in row.keys() and row["runtime_json"]
            else None
        ),
        error=_load(row["error_json"], None),
        cancel_requested=bool(row["cancel_requested"]),
        created_at=row["created_at"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
        progress=(
            RunProgress.model_validate(_load(row["progress_json"], {}))
            if "progress_json" in row.keys() and row["progress_json"]
            else _legacy_progress(RunStatus(row["status"]), row["completed_at"] or row["created_at"])
        ),
    )


def _legacy_progress(status: RunStatus, updated_at: str) -> RunProgress:
    if status == RunStatus.completed:
        return RunProgress(
            phase="preparing_result", state="completed", completed_units=1,
            total_units=1, determinate=True, updated_at=updated_at,
        )
    if status == RunStatus.inconclusive:
        return RunProgress(
            phase="preparing_result", state="inconclusive", completed_units=1,
            total_units=1, determinate=True, updated_at=updated_at,
        )
    if status in {RunStatus.failed, RunStatus.cancelled}:
        return RunProgress(
            phase="preparing", state=status.value, determinate=False, updated_at=updated_at,
        )
    if status == RunStatus.waiting_input:
        return RunProgress(phase="preparing", state="waiting_input", updated_at=updated_at)
    phase = "received" if status == RunStatus.queued else "preparing"
    return RunProgress(phase=phase, state="active", updated_at=updated_at)


def _harness_call_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "call_id": row["call_id"],
        "run_id": row["run_id"],
        "tool_name": row["tool_name"],
        "request_hash": row["request_hash"],
        "status": row["status"],
        "safe_input": _load(row["safe_input_json"], {}),
        "output": _load(row["output_json"], None),
        "evidence_ref": row["evidence_ref"],
        "created_at": row["created_at"],
        "completed_at": row["completed_at"],
    }
