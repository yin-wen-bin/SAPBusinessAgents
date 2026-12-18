"""Use the existing publication workspace, deployment lock and local receipt directory.

Git main is authoritative. A prepared commit is never a published workflow.
Recovery only finishes the original database projection; it never merges or rebuilds.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from pathlib import Path

from .agent_publication import AgentPublicationWorkspace, PublicationInfrastructureError, deployment_file_lock, refresh_publication_indexes
from .startup_control import StartupBlocked, atomic, file_lock
from .repository_gate import repository_gate
from .workflow_factory import WorkflowDraftError, _json_diff


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _basis(draft):
    return _digest([draft.revision, draft.status, draft.workflow, draft.validation, draft.validation_run_id, draft.composition])


def _folder(service, draft_id):
    return service.settings.data_root / "site-releases" / "workflow-publications" / _digest(draft_id)


def _error(code):
    return WorkflowDraftError("The publication could not be confirmed." if code != "git_publication_base_changed"
                              else "The official version changed. Prepare again.", code=code)


def _record(path):
    try:
        result = json.loads(path.read_bytes())
        if not isinstance(result, dict) or not all(result.get(k) for k in ("draft", "request", "operation", "state", "fingerprint")):
            raise ValueError("incomplete receipt")
        return result
    except (ValueError, OSError) as exc:
        raise _error("workflow_publication_unconfirmed") from exc


def _finish(service, workspace, record, path):
    """Reconstruct only public publication fields from the exact committed tree."""
    draft = service.store.get_workflow_draft(record["draft"])
    sha = record["candidate"]
    if not workspace.is_merged(sha):
        raise _error("workflow_publication_unconfirmed")
    if draft.status == "published" and draft.validation.get("commit_sha") == sha:
        service._record_workflow_version_event(draft)
        if record["state"] != "published":
            atomic(path, {**record, "state": "published"})
        return draft
    if _basis(draft) != record["basis"]:
        raise _error("workflow_publication_unconfirmed")
    workflow = json.loads(workspace._git(["show", f"{sha}:{record['relative']}/workflow.json"]))
    diff = _json_diff(draft.workflow, workflow)
    draft.workflow = workflow
    draft.revision += 1
    draft.status = "published"
    if state := service._conversation_state(draft):
        draft.composition["conversation"] = {**state, "status": "published"}
    draft.validation.update({**record["result"], "commit_sha": sha, "publication_request_id": record["request"]})
    draft.updated_at = record["updated_at"]
    service._record_published_workflow(draft, diff)
    atomic(path, {**record, "state":"published"})
    return draft


def _workspace(service):
    return AgentPublicationWorkspace(service.settings.catalog_root, service.settings.data_root, development=service.settings.repository_root)


def publish(service, draft_id, inputs, request_id, expected_revision):
    workspace = _workspace(service)
    folder = _folder(service, draft_id)
    fingerprint = _digest([draft_id, expected_revision, inputs])
    if request_id:
        key = request_id
    else:
        original = service.store.get_workflow_draft(draft_id)
        revision = original.validation.get("published_from_revision") if original.status == "published" else original.revision
        key = "legacy-" + _digest([revision, fingerprint])
    path = folder / (_digest(key) + ".json")
    try:
        with file_lock(folder / "operation.lock"):
            if path.is_file():
                record = _record(path)
                if record["fingerprint"] != fingerprint:
                    raise _error("workflow_request_conflict")
                if record.get("candidate") and workspace.is_merged(record["candidate"]):
                    with deployment_file_lock(service.settings.data_root), repository_gate(workspace.repository_root).write(), service.store._lock:
                        return _finish(service, workspace, record, path)
                raise _error(record.get("error") or "workflow_publication_unconfirmed")
            # A lost response/unfinished handoff is never permission to start another operation.
            draft = service.store.get_workflow_draft(draft_id)
            for other in folder.glob("*.json"):
                prior = _record(other)
                if prior["state"] in {"preparing", "prepared"}:
                    raise _error("workflow_publication_unconfirmed")
            if expected_revision is not None and expected_revision != draft.revision:
                raise _error("workflow_revision_conflict")
            service._publication_validation(draft, **inputs)
            base = workspace.assert_clean_main()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", str(draft.workflow["id"])):
                raise _error("workflow_invalid")
            op = "workflow_op_" + uuid.uuid4().hex
            branch = workspace.branch_name(draft.workflow["id"], draft.workflow.get("version", "draft"), op)
            record = {"draft":draft_id, "request":key, "revision":draft.revision, "basis":_basis(draft),
                      "fingerprint":fingerprint, "base":base, "operation":op, "state":"preparing"}
            atomic(path, record)
            worktree = None
            try:
                worktree = workspace.create(op, branch, base)
                staged = service._publish_at(draft_id, stage_root=worktree, stage_branch=branch, **inputs)
                refresh_publication_indexes(worktree)
                relative = Path("workflows") / "Common" / staged.workflow["id"]
                sha = workspace.commit(worktree, f"Publish {staged.workflow['id']} v{staged.workflow['version']}", relative)
                fields = ("branch","target","published_version","published_from_revision","published_workflow_hash",
                          "publication_state","acknowledged_inconclusive","acknowledgement")
                record.update(state="prepared", candidate=sha, relative=relative.as_posix(), updated_at=staged.updated_at,
                              result={f:staged.validation[f] for f in fields})
                atomic(path, record)
                with deployment_file_lock(service.settings.data_root), repository_gate(workspace.repository_root).write(), service.store._lock:
                    latest = service.store.get_workflow_draft(draft_id)
                    if _basis(latest) != record["basis"]:
                        raise _error("workflow_revision_conflict")
                    service._publication_validation(latest, **inputs)
                    workspace.fast_forward(sha, base)
                    return _finish(service, workspace, record, path)
            except Exception as exc:
                if not record.get("candidate") or not workspace.is_merged(record["candidate"]):
                    atomic(path, {**record, "state":"failed", "error":getattr(exc, "code", "workflow_publication_failed")})
                else:
                    raise WorkflowDraftError("Published in Git; catalog reconciliation is pending.",
                        code="workflow_publication_projection_pending", detail={"publication_status":"published","commit_sha":record["candidate"]}) from exc
                raise
            finally:
                workspace.cleanup(worktree)
    except PublicationInfrastructureError as exc:
        raise WorkflowDraftError(str(exc), code=exc.code) from exc
    except StartupBlocked as exc:
        raise _error("workflow_publication_pending") from exc


def status(service, draft_id, request_id):
    path = _folder(service, draft_id) / (_digest(request_id) + ".json")
    if not path.is_file():
        return {"state":"unknown", "requestId":request_id}
    try:
        record = _record(path)
    except WorkflowDraftError:
        return {"state":"unknown","requestId":request_id,"code":"workflow_publication_unconfirmed"}
    if record["state"] == "prepared" and record.get("candidate"):
        try:
            if _workspace(service).is_merged(record["candidate"]):
                return {"state":"published", "requestId":request_id, "commit_sha":record["candidate"],
                        "projection_pending":True}
        except PublicationInfrastructureError:
            return {"state":"unknown", "requestId":request_id, "code":"git_publication_merge_unconfirmed"}
    return {"state":record["state"], "requestId":request_id, "code":record.get("error"),
            "commit_sha":record.get("candidate") if record["state"] == "published" else None}


def recover(service):
    if service.settings.publication_root is None:
        return
    workspace = _workspace(service)
    root = service.settings.data_root / "site-releases" / "workflow-publications"
    for path in root.glob("*/*.json"):
        try:
            if _record(path)["state"] not in {"preparing", "prepared"}:
                continue
            with file_lock(path.parent / "operation.lock"), deployment_file_lock(service.settings.data_root), repository_gate(workspace.repository_root).write(), service.store._lock:
                record = _record(path)
                if record["state"] not in {"preparing", "prepared"}:
                    continue
                if record.get("candidate") and workspace.is_merged(record["candidate"]):
                    _finish(service, workspace, record, path)
                else:
                    atomic(path, {**record, "state":"failed", "error":"workflow_publication_interrupted"})
                workspace.cleanup(workspace.worktree_root / record["operation"])
        except (StartupBlocked, PublicationInfrastructureError, WorkflowDraftError):
            # Do not interrupt a writer or replay a merge if its outcome cannot be proved.
            logging.getLogger(__name__).warning("Workflow publication reconciliation pending: %s", path.stem)
            continue
