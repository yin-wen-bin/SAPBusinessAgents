"""Contextual conversations. One provider-owned job per send, receipt-backed draft commits."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from contextlib import AsyncExitStack
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from . import work_assistant_goals as goals
from .agent_feedback_context import public_context_diagnostic
from .draft_prompt_material import context_failure
from .models import utc_now
from .plugin_api import require_plugin_request
from .startup_control import admission, file_lock
from .authoring_harness import content_digest
from .runtime_contract import RuntimeContractError
from .work_assistant_tools import TOOLS, Toolbox, RevisionChanged, dumped, target_version
from .work_assistant_tools import BrowserSessions
from .work_assistant_task import WorkTask, object_identity
from .work_assistant_runtime import DefaultMoved, NotDispatched, NativeTools, binding_key, observe_dispatch, consume_usage
from .runtime_contract import deadline_scope

_ID = r"^[A-Za-z0-9_.:-]{1,160}$"
log = logging.getLogger(__name__)


class Object(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["agent", "workflow", "run", "page"]
    id: str = Field(min_length=1, max_length=300)
    revision: int | None = Field(default=None, ge=1)
    section: Literal["runtime","history","plugins","trial","acceptance","publish"] | None = None
    provider: Literal["workbuddy","codex"] | None = None


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sessionId: str = Field(pattern=_ID)
    requestId: str = Field(pattern=_ID)
    message: str = Field(min_length=1)
    context: Object
    target: Object | None = None
    saveIncomplete: bool | None = Field(default=None, strict=True)
    applyTurnId: str | None = Field(default=None, pattern=_ID)
    expectedCandidateDigest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    resumeTurnId: str | None = Field(default=None, pattern=_ID)
    replyToTurnId: str | None = Field(default=None, pattern=_ID)
    pageContext: goals.Page | None = None
    savePolicy: Literal["manual", "auto"] | None = None
    pageGuard: bool | None = None
    screenshot: str | None = Field(default=None,repr=False)
    screenshots: list[str] | None = Field(default=None,repr=False)
    steerTurnId: str | None = Field(default=None,pattern=_ID)
    attachmentId: str | None = Field(default=None,pattern=r"^feedback_image_[a-f0-9]{32}$")


class Receipt(BaseModel):
    runId: str = Field(pattern=_ID)


async def local_work(call, *args, deadline=None, **kwargs):
    """Keep the turn/maintenance guard until an already-started local worker exits."""
    stopped = threading.Event()
    def checkpoint():
        if stopped.is_set():
            raise RuntimeError("work_local_cancelled")
        left = None if deadline is None else deadline - time.monotonic()
        if left is not None and left <= 0:
            raise TimeoutError
        return left
    def run():
        checkpoint()
        return call(*args, stop_check=checkpoint, **kwargs)
    task = asyncio.create_task(asyncio.to_thread(run))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        stopped.set()
        # A duplicate Stop must not cancel the join and release the guard while
        # a native fixture is still running/cleaning up in the worker thread.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled(): task.exception()
        raise


def _save_command(message):
    # A model recommendation, quoted instruction, question or "do not save"
    # isn't consent. Other phrasings can always use the explicit Apply button.
    return bool(re.fullmatch(r"(?:请|帮我)?(?:确认|直接)?(?:保存|应用)(?:(?:刚才|上次|这个|该|上述|刚刚|本次|已验证)(?:的)?)*(?:候选(?:修改)?|修改|修订|改动|方案|更改)(?:到草稿)?[。！! ]*|(?:保存|应用)[。！! ]*|(?:please )?(?:save|apply)(?: (?:the |this |that |previous |validated |last )*(?:candidate|changes|revision|draft))?[.! ]*", message.strip(), re.I))


def local_checkpoint(item):
    v = item.get("verification") or {}
    return (v.get("phase") == "between_checks" and v.get("safeBoundary") is True
            and not item.get("dispatching") and v.get("budgetEndsAt",0) > time.time())


def _tool_stage(name, operation):
    # Public vocabulary only: no tool arguments, identifiers, messages or outputs.
    if name == "prepare":
        return "candidate"
    if operation:
        return "editing" if operation == "editing" else "verification"
    if name in {"catalog_search", "catalog_read"}:
        return "catalog"
    if name in {"run_read", "evidence_read"}:
        return "evidence"
    if name in {"source_search", "source_read", "project_search", "project_read"}:
        return "source"
    if name == "test_browser":
        return "browser"
    return "reading"


def _progress(turn, kind, state="running", operation=None):
    """Called under the turn writer lock. A GET never appends or infers events."""
    events = turn.get("progressEvents", [])
    last = events[-1] if events else {}
    data = {"kind": kind, "state": state}
    if operation is not None:
        data["operation"] = operation
    if kind == "verification" and operation is None:
        check = turn.get("verification") or {}
        if check.get("total", 0) > 0:
            data.update(completed=check["completed"], total=check["total"])
    if data == {k: v for k, v in last.items() if k not in ("at", "seq")}:
        return
    # Compact the current count, or an immediately finished read, not another
    # attempt. Out-of-order parallel completions carry their own operation id.
    merge = (kind == last.get("kind") and last.get("state") == "running"
             and operation == last.get("operation"))
    seq = last.get("seq", 0) + 1
    prefix = events[:-1] if merge else events
    if (state == "done" and kind in {"reading", "source", "catalog", "evidence"}
            and prefix and prefix[-1]["kind"] == kind and prefix[-1]["state"] == state):
        prefix = prefix[:-1]
    # Copy on write: the queued POST and running task initially share a snapshot.
    turn["progressEvents"] = [*prefix, dict(data, seq=seq, at=utc_now())]


def _end_progress(turn):
    if "progressEvents" not in turn:
        return  # historic turn
    status = turn["status"]
    if status == "completed":
        if turn.get("applied"):
            # The GET rechecks the receipt; never persist a promise of success here.
            _progress(turn, "readback", "done" if turn.get("readback") == "matched" else "attention")
        outcome = turn.get("editOutcome")
        status = ("waiting" if outcome in {"awaiting_input", "awaiting_action"} else
                  "attention" if outcome in {"unresolved", "verification_incomplete"} else "done")
    if status in {"done", "waiting", "attention", "failed", "interrupted"}:
        if turn["progressEvents"][-1]["kind"] != "end":
            _progress(turn, "end", status)


class CheckJournal:
    """An ordered passed prefix in the turn row. The private plan is immutable and content-addressed."""
    def __init__(self, task, records, turn, budget_end, *, safe, prior=None):
        self.task, self.records, self.turn = task, records, turn
        self.end, self.safe, self.prior = budget_end, safe, prior
        self.owner = (prior or turn.get("verification") or {}).get("owner",turn["turnId"])
        self.scope = None
        self.receipts = {}
        self.routing = []
        self.sources = []
        self.advice = {}
        self.review_only = False
        self.correction = None

    def artifact(self, sha):
        return self.owner+"-"+sha+".json"

    def original(self, projection):
        proposal = self.task.get(projection["owner"]+"-"+projection["proposalDigest"]+".json")
        if proposal is None or content_digest(proposal) != projection["proposalDigest"]:
            raise ValueError("work_checkpoint_changed")
        return proposal

    def can_correct(self, previous, proposal):
        # Stage identified the amendable set from persisted server provenance.
        # Removing or reordering a temporary assertion cannot remove another one.
        editable = (self.correction or {}).get("editable",set())
        remaining = list(self.tests)
        for test in previous:
            if test in remaining:
                remaining.remove(test)
            elif (test.get("kind")!="field_equals" or test.get("path") in goals.SEPARATE
                  or content_digest(test) not in editable):
                return False
        return True

    def pin(self, proposal):
        sha = content_digest(proposal)
        self.tests = proposal.get("checks",[])
        old = self.prior or self.turn.get("verification")
        edits_sha = content_digest([object_identity(self.turn["target"]), proposal["edits"]])
        # Only an explicit answer/resume inherits an earlier task's verification.
        if old:
            if self.prior and sha != old["proposalDigest"]: raise ValueError("work_checkpoint_changed")
            previous = self.original(old).get("checks",[])
            if content_digest(self.tests[:len(previous)]) != content_digest(previous):
                # Only the owner of assistant-generated tests can amend a test. A
                # checkpoint, imported test or independent fixture has no such grant.
                valid = (self.correction and not self.prior and old.get("testSource") == "assistant"
                         and old["proposalDigest"] == self.correction["from"])
                if not valid or not self.can_correct(previous, proposal):
                    raise RuntimeContractError("work_assistant_original_checks_required",
                        [{"code":"retain_original_assertions","required_count":len(previous)}])
                self.turn.setdefault("testCorrections", []).append({
                    "from":old["proposalDigest"], "to":sha, "reason":self.correction["reason"],
                    "removed":[content_digest(t) for t in previous if t not in self.tests],
                    "added":[content_digest(t) for t in self.tests if t not in previous]})
        if not self.prior:
            self.task.put(self.artifact(sha),proposal)
            self.turn["verification"] = {"owner":self.owner,"testSource":"assistant","proposalDigest":sha,"editsDigest":edits_sha,"total":len(proposal.get("checks",[])),
                "sources":self.sources,
                "completed":0,"phase":"preparing","safeBoundary":False,"budgetEndsAt":self.end}
            # Keep the existing diagnostic tool, never its results as a candidate receipt.
            self.task.put("proposal.json",proposal)
        self.turn.update(progress="validating",editOutcome="verification_incomplete",checkpointSafe=False)
        self.records.update(self.turn, event=("verification",))

    def begin(self, binding):
        v = self.turn["verification"]
        if self.prior and (self.prior.get("binding") != binding or not local_checkpoint({"verification":self.prior})
                or not 0 <= self.prior["completed"] <= v["total"]):
            raise ValueError("work_checkpoint_changed")
        self.scope = binding
        v["binding"] = binding
        offset = self.prior["completed"] if self.prior else 0
        self.chain = content_digest(["passed-prefix/1",binding,self.owner,self.end])
        if self.prior:
            saved = self.task.get(self.boundary_name(offset))
            for i in range(offset):
                self.chain = content_digest([self.chain,i,self.tests[i],"passed"])
            if (not saved or content_digest(saved)!=self.prior.get("checkpointDigest")
                    or saved["chain"]!=self.chain or saved["completed"]!=offset):
                raise ValueError("work_checkpoint_changed")
            self.receipts = saved["receipts"]
        self.mark("between_checks",offset,None)
        return offset

    def boundary_name(self, completed):
        # Two alternating slots retain the previous committed boundary across a torn write.
        return self.artifact(content_digest(["checkpoint",self.scope,completed%2]))

    def mark(self, phase, completed, index, elapsed=0.0):
        v = self.turn["verification"]
        if phase=="between_checks":
            if index is not None:
                self.chain = content_digest([self.chain,index,self.tests[index],"passed"])
            saved={"chain":self.chain,"completed":completed,"receipts":self.receipts}
            self.task.put(self.boundary_name(completed),saved)
            v["checkpointDigest"]=content_digest(saved)
        v.update(phase=phase, completed=completed, currentIndex=index, itemSeconds=round(elapsed,3),
                 remainingSeconds=max(0,round(self.end-time.time(),2)),
                 safeBoundary=bool(self.safe and phase=="between_checks"))
        self.records.update(self.turn, event=("verification",))

    def cache_name(self, key):
        return self.artifact(content_digest(["fixture",self.scope,key]))

    def cached(self, key):
        if key not in self.receipts: return None
        record = self.task.get(self.cache_name(key))
        if (not record or content_digest(record)!=self.receipts[key] or record["binding"] != self.scope or record["input"] != key):
            raise ValueError("work_checkpoint_changed")
        return record["results"]

    def cache(self, key, results):
        record={"binding":self.scope,"input":key,"results":results}
        self.task.put(self.cache_name(key),record)
        self.receipts[key]=content_digest(record)


# These produce references, not test receipts. Never classify by error message alone.
INVESTIGATION = {"investigate", "capability_use", "history_read", "previous_source", "source_search", "source_read",
                 "object_search", "object_read", "revision_compare", "revision_read", "document_read",
                 "document_search", "public_search", "native_search", "catalog_search", "catalog_read",
                 "related_runs", "run_read", "evidence_read", "capability_search", "project_search",
                 "project_read", "project_status", "project_diff", "project_output", "page_status", "message_read"}


def investigation(issue):
    code = str(issue.get("error", ""))
    if issue.get("tool") == "proposal_read" and code == "work_proposal_unavailable":
        return True
    return (issue.get("tool") in INVESTIGATION and issue.get("basis", "tool") == "tool"
            and not any(k in code for k in ("cleanup", "mismatch", "integrity", "deadline", "budget_exhausted",
                                           "revision_changed", "manifest_changed", "ownership", "permission_revoked")))


def record_investigation(turn, issue):
    event = {k:issue[k] for k in ("tool", "error", "source") if k in issue}
    notes = turn.setdefault("investigationNotes", [])
    if event not in notes:
        notes.append(event)


class Records:
    def __init__(self, store, state=None):
        self.store, self.state = store, state

    def get(self, sid, tid):
        with self.store._connect() as db:
            row = db.execute("SELECT * FROM work_assistant_turns WHERE session_id=? AND turn_id=?", (sid, tid)).fetchone()
        if row is None:
            raise KeyError("work_turn_not_found")
        return row

    def session(self, sid):
        with self.store._connect() as db:
            rows = list(db.execute("SELECT payload_json,candidate_json FROM work_assistant_turns WHERE session_id=? ORDER BY sequence", (sid,)))
            turns = [json.loads(row[0]) for row in rows]
        candidates={t["turnId"]:json.loads(row[1]) for t,row in zip(turns,rows) if row[1]}
        for item in turns:
            if item.get("resumable") and item.get("localResume") and not local_checkpoint(item):
                item.update(resumable=False,error="work_assistant_task_budget_exhausted")
            if item["status"] == "completed" and item.get("editOutcome") not in ("unresolved","verification_incomplete"):
                for key in ("firstIssue", "lastIssue"):
                    if investigation(item.get(key) or {}):
                        record_investigation(item, item.pop(key))
            # A historical plain answer is not a candidate. Do not invent an
            # assertion count or rewrite the stored answer/terminal record.
            issue = item.get("lastIssue") or {}
            if (item["status"]=="completed" and not item.get("editOutcome") and not item.get("candidate")
                    and not item.get("applied") and issue.get("unresolved") and issue.get("tool") in {"candidate_check","prepare"}):
                item["editOutcome"]="verification_incomplete"
        if self.state is not None:
            for item in turns:
                source_id=item.get("sourceTurnId") if item.get("applied") else item["turnId"]
                candidate=candidates.get(source_id)
                if not candidate or candidate.get("target",{}).get("kind")!="agent":continue
                try:
                    original=self.original_checkpoint(sid,source_id,candidate)
                    from .work_assistant_candidates import candidate_diagnostics
                    diagnostic=candidate_diagnostics(self.state,candidate,original=original,
                        receipt=item if item.get("applied") and item.get("resultRevision") else None)
                    item["candidateDiagnostics"]=diagnostic
                except (OSError,ValueError,KeyError,RuntimeError,TypeError,AttributeError):
                    item["candidateDiagnostics"]={"version":1,"available":False,"reason":"stage_evidence_unavailable"}
        return turns

    def original_checkpoint(self, sid, tid, candidate):
        from pathlib import Path
        from .work_assistant_task import clean_path
        data=Path(self.state.settings.data_root).resolve()
        key=content_digest([sid,object_identity(candidate["target"])])
        path=clean_path(data,data/"work-assistant"/key/(tid+".json"))
        if not path.is_file():return None
        record=json.loads(path.read_bytes())
        if record.get("task")!=key or record.get("hash")!=content_digest(record.get("value")):
            raise ValueError("work_checkpoint_changed")
        original=record["value"].get("candidate")
        if original and original.get("digest")==candidate.get("digest") and original.get("target")==candidate.get("target"):
            return original
        return None

    def accept(self, payload, digest, req):
        with self.store._lock, self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT input_hash,payload_json FROM work_assistant_turns WHERE session_id=? AND request_id=?",
                             (req.sessionId, req.requestId)).fetchone()
            if old:
                if old[0] != digest:
                    raise ValueError("work_request_id_conflict")
                return json.loads(old[1]), False
            if db.execute("""SELECT 1 FROM work_assistant_turns, json_each(payload_json,'$.supplements') AS extra
                              WHERE session_id=? AND json_extract(extra.value,'$.requestId')=?""",
                          (req.sessionId,req.requestId)).fetchone():
                raise ValueError("work_request_id_conflict")
            if db.execute("SELECT 1 FROM work_assistant_turns WHERE session_id=? AND status IN ('queued','running')",
                          (req.sessionId,)).fetchone():
                raise ValueError("work_session_busy")
            if req.replyToTurnId:
                prior = db.execute("SELECT turn_id,status,payload_json FROM work_assistant_turns WHERE session_id=? ORDER BY sequence DESC LIMIT 1",
                                   (req.sessionId,)).fetchone()
                if (not prior or prior[0]!=req.replyToTurnId or prior[1]!="completed"
                        or req.applyTurnId or req.resumeTurnId):
                    raise ValueError("work_question_superseded")
                question = json.loads(prior[2])
                if question.get("editOutcome")!="awaiting_input":
                    raise ValueError("work_question_superseded")
                if req.target and object_identity(req.target.model_dump(exclude_none=True))!=object_identity(question["target"]):
                    raise ValueError("work_candidate_target_changed")
                payload.update(target=question["target"], replyToTurnId=prior[0])
            if req.resumeTurnId:
                parent = db.execute("SELECT payload_json FROM work_assistant_turns WHERE session_id=? AND turn_id=?",
                                    (req.sessionId,req.resumeTurnId)).fetchone()
                if req.applyTurnId or not parent or not json.loads(parent[0]).get("resumable"):
                    raise ValueError("work_checkpoint_not_resumable")
                prior = json.loads(parent[0])
                if prior.get("localResume") and not local_checkpoint(prior):
                    raise ValueError("work_checkpoint_not_resumable")
                if req.target and object_identity(req.target.model_dump(exclude_none=True)) != object_identity(prior["target"]):
                    raise ValueError("work_candidate_target_changed")
                if db.execute("SELECT 1 FROM work_assistant_turns WHERE session_id=? AND json_extract(payload_json,'$.resumeTurnId')=?",
                              (req.sessionId,req.resumeTurnId)).fetchone():
                    raise ValueError("work_checkpoint_already_resumed")
                if db.execute("""SELECT 1 FROM work_assistant_turns WHERE session_id=?
                    AND json_extract(payload_json,'$.target.kind')=? AND json_extract(payload_json,'$.target.id')=?
                    AND sequence>(SELECT sequence FROM work_assistant_turns WHERE session_id=? AND turn_id=?)""",
                    (req.sessionId,prior["target"]["kind"],prior["target"]["id"],req.sessionId,req.resumeTurnId)).fetchone():
                    raise ValueError("work_checkpoint_superseded")
                payload.update(target=prior["target"],resumeTurnId=req.resumeTurnId)
                if prior.get("localResume"):
                    payload["localResume"] = True
            if req.target is None and not (req.resumeTurnId or req.replyToTurnId or req.applyTurnId):
                prior = db.execute("SELECT payload_json FROM work_assistant_turns WHERE session_id=? ORDER BY sequence DESC LIMIT 1",
                                   (req.sessionId,)).fetchone()
                if prior:
                    previous = json.loads(prior[0])
                    payload["target"] = dict(previous["target"])
                    if previous.get("applied") and previous.get("resultRevision"):
                        payload["target"]["revision"] = previous["resultRevision"]
            _progress(payload, "queued")
            db.execute("""INSERT INTO work_assistant_turns(session_id,request_id,turn_id,input_hash,status,payload_json)
                          VALUES (?,?,?,?,'queued',?)""", (req.sessionId, req.requestId, payload["turnId"], digest, dumped(payload)))
            return payload, True

    def update(self, turn, *, candidate=None, sources=None, event=None):
        encoded=dumped(candidate,preserve_order=True) if candidate is not None else None
        with self.store._lock, self.store._connect() as db:
            if event:
                _progress(turn, *event)
            _end_progress(turn)
            db.execute("""UPDATE work_assistant_turns SET status=?,payload_json=?,
                        candidate_json=COALESCE(?,candidate_json),sources_json=COALESCE(?,sources_json) WHERE turn_id=?""",
                       (turn["status"], dumped(turn), encoded,
                        dumped(sources) if sources is not None else None, turn["turnId"]))
            if candidate is not None:
                from .work_assistant_diagnostics import contract_digest
                actual=db.execute("SELECT candidate_json FROM work_assistant_turns WHERE turn_id=?",(turn["turnId"],)).fetchone()
                if actual is None or contract_digest(json.loads(actual[0]))!=contract_digest(candidate):
                    raise ValueError("work_assistant_storage_contract_changed")

    def saved_revision(self, candidate):
        sql = {"agent":"SELECT metadata_json FROM agent_authoring_drafts WHERE draft_id=?",
               "workflow":"SELECT composition_json FROM workflow_drafts WHERE draft_id=?"}
        with self.store._connect() as db:
            row = db.execute(sql[candidate["target"]["kind"]],(candidate["target"]["id"],)).fetchone()
        revision = (json.loads(row[0]).get("work_assistant_saves") or {}).get(candidate["digest"]) if row else None
        return revision if type(revision) is int and revision == candidate["base_revision"]+1 else None

    def recover(self):
        with self.store._lock, self.store._connect() as db:
            for row in db.execute("SELECT turn_id,payload_json,session_id FROM work_assistant_turns WHERE status IN ('running','queued')").fetchall():
                item = json.loads(row[1])
                revision = None
                # Reconcile a torn save only from the receipt atomically kept
                # with the business revision. Recovery never re-applies edits.
                if item.get("progress") == "saving_revision" and item.get("sourceTurnId"):
                    parent = db.execute("SELECT candidate_json FROM work_assistant_turns WHERE session_id=? AND turn_id=?",
                                        (row[2],item.get("receiptTurnId", item["sourceTurnId"]))).fetchone()
                    if parent and parent[0]:
                        c = json.loads(parent[0])
                        kind, oid = c["target"]["kind"], c["target"]["id"]
                        sql = {"agent":"SELECT metadata_json FROM agent_authoring_drafts WHERE draft_id=?",
                               "workflow":"SELECT composition_json FROM workflow_drafts WHERE draft_id=?"}.get(kind)
                        obj = db.execute(sql,(oid,)).fetchone() if sql else None
                        match = (json.loads(obj[0]).get("work_assistant_saves") or {}).get(c["digest"]) if obj else None
                        if type(match) is int and match == c["base_revision"] + 1:
                            revision = match
                if revision is None:
                    was_local = item.get("progress") == "validating" and bool(item.get("verification"))
                    item["interruptedAtStage"] = item.get("progress")
                    item.update(status="interrupted", error="work_interrupted_check_original", progress="interrupted")
                    item["resumable"] = (bool(item.get("checkpointSafe")) and not item.get("sourceTurnId")
                                         and not item.get("dispatching"))
                    if was_local:
                        item.update(localResume=True, resumable=local_checkpoint(item), editOutcome="verification_incomplete")
                else:
                    item.update(status="completed",progress="completed",applied=True,editOutcome="saved",resultRevision=revision)
                _end_progress(item)
                db.execute("UPDATE work_assistant_turns SET status=?,payload_json=? WHERE turn_id=?",
                           (item["status"],dumped(item), row[0]))


def safe_error(exc):
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict) and detail.get("cleanup_failure_code"):
        return "runtime_cleanup_incomplete"
    if isinstance(exc,TimeoutError):
        return "runtime_deadline_exceeded"
    raw = getattr(exc, "code", None) or (exc.args[0] if exc.args else None)
    return raw if isinstance(raw, str) and re.fullmatch(r"[a-z][a-z0-9_]{2,100}", raw) else "work_step_unavailable"


def admission_issue(exc, code):
    # Report only reasons supplied by the gate. Never expose SDK text, account
    # details or the exception message; never use these labels to authorize work.
    auth = "账号认证尚未核实，请在系统配置中核对。 / Account authentication is not confirmed."
    messages = {
        "work_assistant_provider_native_disabled": "此运行环境的原生工作助手尚未启用。 / Native assistant not enabled for this provider.",
        "runtime_default_selection_unavailable": "平台无法读取默认 Runtime 设置。 / The platform could not read the default Runtime setting.",
        "runtime_default_not_configured": "尚未选择系统默认 Runtime。 / No system default Runtime is selected.",
        "runtime_disabled": "所选 Runtime 已停用。 / The selected Runtime is disabled.",
        "authentication_unavailable": auth, "authentication_not_checked": auth,
        "workbuddy_authentication_required": auth, "runtime_authentication_check_required": auth,
        "workbuddy_session_missing": "WorkBuddy 找不到原生会话。平台记录仍保留，请从原会话继续。 / WorkBuddy session missing. Continue from platform history.",
        "workbuddy_image_unverified": "WorkBuddy 未能核实本轮截图。未按识图成功处理。 / WorkBuddy could not verify the attached images.",
        "workbuddy_image_scope_invalid": "截图不可用或已改变，请重新附加。 / The image is missing or changed. Reattach it.",
        "runtime_authentication_required": auth,
        "runtime_model_not_configured": "所选 Runtime 尚未设置默认模型。 / No default model is configured for this Runtime.",
        "runtime_model_check_required": "所选模型缺少有效的兼容核对。 / The selected model does not have a current compatibility check.",
        "sdk_not_installed": "没有找到所选 SDK。 / The selected SDK is not installed.",
        "workbuddy_sdk_operation_not_certified": "此操作缺少适用的 SDK 接入认证。 / No applicable SDK certification covers this operation.",
    }
    reasons = [code]
    if code == "runtime_not_selectable":
        for error in (exc, exc.__cause__):
            detail = getattr(error, "detail", None)
            if isinstance(detail, dict) and isinstance(detail.get("blockers"), list):
                reasons.extend(item for item in detail["blockers"] if isinstance(item, str))
    known = list(dict.fromkeys(k for k in reasons if k in messages))
    if known:
        return {"tool": "runtime_admission", "error": code, "basis": "runtime_admission", "unresolved": True,
                "validation": [messages[k] for k in known]}


def preview(c):
    return {"summary": c.get("summary") or "", "changes": c["diff"], "validation": c["verification"],
            "digest": c["digest"], "baseRevision": c["base_revision"]}


def _wire_review(report, candidate):
    """Keep the complete review on the record; don't resend values already in the actual diff."""
    diffs = {diff["path"]:diff for diff in candidate["diff"]}
    items = []
    for original in report["items"]:
        item = dict(original)
        change = diffs.get(item["path"], {})
        for key in ("before","after"):
            if key in item and key in change and dumped(item[key]) == dumped(change[key]):
                del item[key]
        if "suggested" in item and item.get("reason")==item["suggested"]:
            item.pop("reason",None)
        items.append(item)
    return {**report,"items":items}


def assertion_keys(checks, detail=None):
    if not isinstance(checks,(list,tuple)):
        return []
    if isinstance(detail,dict):
        detail=detail.get("validation_issues")
    indexes={v["check_index"] for v in detail or () if isinstance(v,dict) and type(v.get("check_index")) is int} if isinstance(detail,list) else set()
    paths = {v["path"] for v in detail or () if isinstance(v,dict) and v.get("path")} if isinstance(detail,list) else set()
    return sorted({hashlib.sha256(dumped(c).encode()).hexdigest() for i,c in enumerate(checks or ())
                   if isinstance(c,dict) and (i in indexes if indexes else not paths or c.get("path") in paths)})


def verified_issue(turn, name, checks, action_key, owner):
    old = turn.get("lastIssue") or {}
    if turn.get("editOutcome")=="verification_incomplete" and name in {"candidate_check","offline_check"}:
        return
    if old.get("object") and old["object"] != object_identity(owner):
        return
    checked = old.get("assertions")
    if ((name=="prepare" and old.get("tool")=="prepare" and old.get("basis")=="candidate")
        or (checked and set(checked) <= set(assertion_keys(checks)) and name in {"prepare","candidate_check","offline_check"}
         and not (name == "offline_check" and old.get("basis") == "candidate"))
            or (name == old.get("tool") and action_key == old.get("actionKey"))):
        turn.pop("lastIssue",None)


REFERENCE_READS = {"source_read", "source_search", "object_read", "document_read", "project_read",
                   "catalog_read", "catalog_search", "document_search", "public_search", "history_read",
                   "revision_read", "run_read", "previous_source", "evidence_read", "project_output"}


def attempt_kind(name, args):
    """Only edits and verifications participate in the consecutive-failure guard."""
    if name in {"prepare", "candidate_check", "offline_check", "project_test", "project_check", "project_command"}:
        return "validating"
    if name == "project_edit":
        return "editing"
    if name == "test_browser":
        if args.get("action") in ("component_edit", "edit"):
            return "editing"
        if args.get("action") == "build":
            return "validating"
    return None


PREPARATION_HELP = {
    "work_assistant_candidate_mismatch": "Resubmit the complete proposal against the saved revision. Omit the base property entirely, including empty strings. Keep all checks and field decisions.",
    "work_assistant_proposal_invalid": "Use edits and checks arrays. Put raw values under recommendations, e.g. {\"/manifest/slug\":\"example-query\"}.",
    "work_assistant_check_invalid": "Use field_equals (kind,path,expected) or Agent rule_output_equals (also inputs).",
    "runtime_agent_feedback_invalid": "Use editable JSON paths only. For a reviewed value use keep, not an empty patch.",
    "work_assistant_empty_edit": "List reviewed paths in keep, or provide raw suggested values in recommendations.",
    "work_assistant_suggestion_invalid": "Use a valid technical ID or an allowed catalogue group, not an explanation.",
    "work_assistant_separate_control": "Not editable here. Use recommendations on a separate field in scope.",
    "work_assistant_suggestion_conflict": "Retain user-specified values. Align the suggestion and temporary check.",
    "work_assistant_candidate_check_failed": "Compare actual and expected. For your own temporary test, supply reason and the revised checks list. Keep protected checks.",
    "work_assistant_check_requirement_conflict": "A proposed check contradicts the required value. Correct the temporary test; do not change the user requirement.",
    "work_assistant_original_checks_required": "See check_index and source. Keep protected checks; only your own temporary tests can change with a reason.",
}


def failure_key(owner, name, args, issue, proposal, material, pending, task, box):
    # Volatile receipt IDs and timestamps are not evidence of a new attempt.
    basis = (material or {}).get("candidate") if isinstance(material, dict) else None
    if name == "candidate_check":
        basis = content_digest(task.get("proposal.json"))
    elif name == "test_browser":
        basis = getattr(box, "browser_revision", None)
    elif name.startswith("project_") and not basis and getattr(task, "_ws", None):
        basis = content_digest(task._ws.platform_changes())
    elif name == "prepare":
        basis = content_digest([proposal, (pending or {}).get("candidate_digest")])
    checks = (material or {}).get("output_sha256") if isinstance(material, dict) else None
    return content_digest([object_identity(owner), name, args, basis, checks, issue.get("error"),
                           issue.get("validation"), issue.get("assertions")])


def _record_tool(usage, name, start, reply):
    """Per-operation counters only; never capture arguments, tool output or validation values."""
    elapsed = round((time.monotonic()-start)*1000, 2)
    metrics = usage.setdefault("toolStats",{}).setdefault(name, {"calls":0,"errors":0,"elapsedMs":0,"bytes":0})
    metrics["calls"] += 1
    metrics["elapsedMs"] = round(metrics["elapsedMs"] + elapsed, 2)
    if reply is not None:
        size = len(dumped(reply).encode())
        metrics["bytes"] += size
        usage["toolResultBytes"] = usage.get("toolResultBytes",0) + size
        if "same_as" in reply:
            usage["reusedReads"] = usage.get("reusedReads",0) + 1
    code = reply.get("error") if reply is not None else "interrupted"
    if code:
        metrics["errors"] += 1
    if name == "prepare":
        if code in {"work_tool_invalid_arguments","work_assistant_proposal_invalid","work_assistant_check_invalid",
                    "work_assistant_suggestion_invalid","runtime_agent_feedback_invalid"}:
            outcome = "formatErrors"
        elif code or (reply.get("review") or {}).get("issues"):
            outcome = "notVerified"
        else:
            outcome = "verified"
        metrics[outcome] = metrics.get(outcome,0)+1


def _account_scope(snapshot):
    # Model selection can change independently. Never persist credentials or account names.
    return content_digest({key: snapshot.get(key) for key in (
        "authentication_binding_revision", "service_site", "service_site_revision", "service_site_digest"
    )})


class Assistant:
    def __init__(self, state, *, runtime=None, candidates=None, toolbox=Toolbox):
        from . import work_assistant_candidates, work_assistant_runtime
        self.state, self.records = state, Records(state.store,state)
        self.runtime, self.candidates = runtime or work_assistant_runtime, candidates or work_assistant_candidates
        self.toolbox = toolbox
        self.browsers = BrowserSessions(getattr(getattr(state, "settings", None), "data_root", None))
        self.jobs = {}
        self.live_tools = {}

    async def supplement(self, req):
        """Never create a second turn or resend an instruction of unknown disposition."""
        from .agent_feedback_context import safe_context
        tid = req.steerTurnId
        if (not req.message.strip() or req.pageContext or req.applyTurnId or req.replyToTurnId or req.resumeTurnId
                or req.screenshots or req.screenshot or req.attachmentId or req.expectedCandidateDigest):
            raise ValueError("work_supplement_text_only")
        def owned(item):
            scope = req.target or req.context
            return (item["sessionId"]==req.sessionId and item["turnId"]==tid and
                    object_identity(scope.model_dump(exclude_none=True))==object_identity(item["target"]))
        for item in self.records.session(req.sessionId):
            if req.requestId==item["requestId"]:
                raise ValueError("work_request_id_conflict")
            for recorded in item.get("supplements",[]):
                if recorded["requestId"] == req.requestId:
                    if not owned(item) or recorded["message"]!=req.message:
                        raise ValueError("work_request_id_conflict")
                    return recorded
        tools, turn = self.live_tools.get(tid,(None,None))
        if (not tools or not owned(turn) or not tools.steer or tools.closed or not turn.get("canSteer")
                or turn["status"]!="running" or turn.get("saveDigest") or "steer" not in tools.features):
            raise ValueError("work_supplement_unavailable")
        target_version(self.state,turn["target"])
        record = {"requestId":req.requestId,"message":req.message,"status":"unknown"}
        turn.setdefault("supplements",[]).append(record)
        self.records.update(turn)
        try:
            async with asyncio.timeout_at(tools.deadline):
                await tools.steer(safe_context(req.message,limit=None))
            if not tools.closed:
                record["status"] = "delivered"
                self.records.update(turn)
        except (OSError,RuntimeError,ValueError,TimeoutError):
            pass  # Read back the original attempt. Never blindly steer again.
        return record

    def start(self, req):
        if req.steerTurnId:
            raise ValueError("work_supplement_unavailable")
        if not req.message.strip():
            raise ValueError("work_empty_message")
        if req.screenshots and (req.screenshot or req.attachmentId or not all(req.screenshots)):
            raise ValueError("work_image_scope_invalid")
        if (req.screenshot or req.screenshots or req.attachmentId) and (req.applyTurnId or req.resumeTurnId or (req.screenshot and req.attachmentId)):
            raise ValueError("work_image_scope_invalid")
        if req.pageGuard and req.savePolicy!="auto":
            raise ValueError("work_confirmation_invalid")
        if req.saveIncomplete and (not req.applyTurnId or not req.expectedCandidateDigest):
            raise ValueError("work_confirmation_invalid")
        if req.expectedCandidateDigest and not req.applyTurnId:
            raise ValueError("work_confirmation_invalid")
        raw = req.model_dump(exclude_none=True)
        turn = {"turnId": "wa_" + uuid.uuid4().hex, "requestId": req.requestId, "sessionId": req.sessionId,
                "message": req.message.strip(), "context": raw["context"], "target": raw.get("target", raw["context"]),
                "createdAt": utc_now(), "status": "queued", "progress": "queued", "references": [], "answer": ""}
        turn.update(savePolicy=req.savePolicy or "manual")
        digest = hashlib.sha256(dumped(raw).encode()).hexdigest()
        with admission(self.state.settings.data_root):
            turn, new = self.records.accept(turn, digest, req)
        if new:
            task = asyncio.create_task(self.execute(turn.copy(), req))
            self.jobs[turn["turnId"]] = task
            task.add_done_callback(lambda _: self.jobs.pop(turn["turnId"], None))
        return turn

    def complete(self, turn, **fields):
        if turn.get("editOutcome")=="verification_incomplete" and "editOutcome" not in fields:
            turn.update(**fields,status="interrupted",progress="verification_incomplete",resumable=False,
                error=(turn.get("lastIssue") or {}).get("error") or "work_assistant_verification_incomplete")
            self.records.update(turn)
            return
        turn.update(status="completed", progress="completed", **fields)

    def checked_proposal(self, task, turn, proposal, journal, *, stop_check):
        # A second API process must not adopt a checkpoint while its original verifier owns it.
        with file_lock(task._file(journal.owner+".verify.lock")):
            if journal.prior:
                manager = getattr(self.state,"sdk_manager",None)
                if manager is not None and (manager.workbuddy.supervisor.pending()
                        or any(job == journal.owner or job.startswith(journal.owner + ":step:")
                               for job in manager.workbuddy.supervisor.active)):
                    raise RuntimeError("runtime_cleanup_incomplete")
            return self.candidates.prepare(self.state,turn["target"],proposal,stop_check=stop_check,journal=journal)

    def finish_check(self, turn, c, text=""):
        if c["changed"]:
            self.complete(turn, editOutcome="candidate_ready", candidate=preview(c), answer=text)
        else:
            self.complete(turn, editOutcome="unchanged", answer=text)
        turn["verification"].update(phase="finished",safeBoundary=False)

    def check_origin(self, original):
        """Recheck the original reference and account, never the currently selected model."""
        context = original.get("context") or {}
        target = original["target"]
        if context.get("kind") in ("agent", "workflow") and any(
                context.get(k) != target.get(k) for k in ("kind", "id")):
            target_version(self.state, context, role="reference")
        if original.get("accountScope"):
            provider = original["provider"]
            auth = getattr(self.state, "runtime_authentication", None)
            if auth is None:
                raise ValueError("work_edit_account_changed")
            current = auth.bind(provider, {})
            if _account_scope(current) != original["accountScope"]:
                raise ValueError("work_edit_account_changed")
            auth.assert_binding(provider, current)

    async def confirm_identity(self, turn, req):
        row = self.records.get(turn["sessionId"], req.applyTurnId)
        parent = json.loads(row["payload_json"])
        if parent.get("editOutcome")!="awaiting_action":
            return False
        report = parent["coverage"]
        if (row["status"]!="completed" or not row["candidate_json"] or not req.expectedCandidateDigest
                or not req.pageContext or req.pageContext.step!="purpose"
                or report["issues"]!=["separate_action_required:/manifest/slug"]
                or report["digest"]!=req.expectedCandidateDigest):
            raise ValueError("work_candidate_unavailable")
        candidate = json.loads(row["candidate_json"])
        if candidate["digest"]!=req.expectedCandidateDigest:
            raise ValueError("work_candidate_digest_changed")
        suggested = next(r["suggested"] for r in report["items"] if r["path"]=="/manifest/slug")
        revision, checked = await local_work(self.candidates.after_identity,self.state,candidate,turn["target"],suggested)
        turn["target"]["revision"] = revision
        turn["sourceTurnId"] = req.applyTurnId
        turn["identityConfirmed"] = suggested
        if not checked or not checked["changed"]:
            self.complete(turn,editOutcome="unchanged")
        else:
            # Crash recovery must use the revalidated digest, not the pre-rename candidate.
            turn["receiptTurnId"] = turn["turnId"]
            self.commit(turn,req.applyTurnId,checked)
        return True

    def apply(self, turn, source, expected=None, *, incomplete=False):
        row = self.records.get(turn["sessionId"], source)
        parent = json.loads(row["payload_json"])
        if (row["status"] != "completed" or not row["candidate_json"] or not parent.get("pendingCandidate" if incomplete else "candidate")
                or bool(parent.get("canSaveIncomplete")) != incomplete
                or not incomplete and parent.get("editOutcome") not in (None,"candidate_ready")):
            raise ValueError("work_candidate_unavailable")
        c = json.loads(row["candidate_json"])
        if (report:=parent.get("coverage")) and (report.get("digest")!=c["digest"]
                or not incomplete and (report.get("issues") or report.get("review") not in {"verified","direct"})):
            raise ValueError("work_goal_review_incomplete")
        if expected is not None and expected != c["digest"]:
            raise ValueError("work_candidate_digest_changed")
        if (any(parent["target"].get(k) != turn["target"].get(k) for k in ("kind", "id"))
                or turn["target"].get("revision") not in (None,c["base_revision"])):
            raise ValueError("work_candidate_target_changed")
        if incomplete:
            turn["savedIncomplete"] = True
            turn["remainingIssues"] = parent.get("remainingIssues") or []
        self.commit(turn, source, c)

    def commit(self, turn, source, candidate):
        """Persist intent before CAS. A lost response is resolved from the atomic domain receipt only."""
        original = turn if source == turn["turnId"] else json.loads(self.records.get(turn["sessionId"], source)["payload_json"])
        self.check_origin(original)
        turn.update(sourceTurnId=source, progress="saving_revision", saveDigest=candidate["digest"])
        self.records.update(turn, event=("saving",), candidate=candidate if source == turn["turnId"] or turn.get("receiptTurnId") else None)
        try:
            saved = self.candidates.apply(self.state, candidate["target"], candidate)
            if (saved.get("digest") != candidate["digest"] or saved.get("status") != "saved"
                    or saved["revision"] != candidate["base_revision"] + 1):
                raise ValueError("work_save_receipt_mismatch")
            revision = saved["revision"]
        except Exception:
            revision = self.records.saved_revision(candidate)
            if revision is None:
                raise
            turn["reconciled"] = True
        turn.update(resultRevision=revision, applied=True)
        try:
            turn["readback"] = self.candidates.readback(self.state, turn, candidate)
        except (KeyError,ValueError,RuntimeError,AttributeError,OSError):
            turn["readback"] = "unavailable"
        if turn["readback"]!="matched":
            self.complete(turn, editOutcome="verification_incomplete",
                answer="修订已保存，但保存后校验未通过或无法确认；请查看阶段差异，勿重复保存。 / Revision saved; post-save verification failed or is unavailable. Inspect stage evidence; do not save again.")
        else:
            self.complete(turn, editOutcome="saved")

    async def execute(self, turn, req):
        sid, tid = turn["sessionId"], turn["turnId"]
        prepared = None
        box = None
        selecting = False
        started = time.monotonic()
        try:
            turn.update(status="running", progress="reading_context")
            self.records.update(turn, event=("context",))
            history = [t for t in self.records.session(sid) if t["turnId"] != tid]
            for previous in history:
                previous.pop("progressEvents", None)
            if req.applyTurnId:
                if req.pageContext and req.pageContext.hasLocalChanges:
                    raise ValueError("work_unsaved_local_changes")
                if await self.confirm_identity(turn, req):
                    return
                self.apply(turn, req.applyTurnId, req.expectedCandidateDigest, incomplete=bool(req.saveIncomplete))
                return
            if _save_command(req.message) and not (req.resumeTurnId or req.replyToTurnId):
                parent = next((t for t in reversed(history) if t.get("candidate") and
                               all(t["target"].get(k) == turn["target"].get(k) for k in ("kind","id","revision"))), None)
                if parent and parent.get("candidate"):
                    self.complete(turn, confirmTurnId=parent["turnId"],
                                  answer="请核对候选差异，然后点击保存修订。 / Review the candidate and confirm Save revision.")
                else:
                    self.complete(turn,answer="请在要保存的候选旁选择「保存修订」。 / Select Save revision on the intended candidate.")
                return
            turn["target"] = target_version(self.state, turn["target"])
            context = target_version(self.state, turn["context"], role="reference")
            if req.replyToTurnId or req.resumeTurnId:
                prior = json.loads(self.records.get(sid, req.replyToTurnId or req.resumeTurnId)["payload_json"])
                self.check_origin(prior)
                if prior.get("accountScope") and turn.get("localResume"):
                    turn["accountScope"] = prior["accountScope"]
            box = self.toolbox(self.state, turn["target"], context, as_of=turn["createdAt"])
            box.browser_scope = (self.browsers, self.browsers.key(sid, turn["target"], context), tid)
            task = WorkTask(self.state, sid, turn["target"])
            box.task = task
            turn["context"] = context
            self.records.update(turn)
            if turn.get("localResume"):
                # Explicit resume of deterministic work only: no model selection, SDK
                # dispatch, second request for checks, or fresh execution allowance.
                parent_row = self.records.get(sid,req.resumeTurnId)
                parent = json.loads(parent_row["payload_json"])
                if req.resumeTurnId in self.jobs and not self.jobs[req.resumeTurnId].done():
                    raise RuntimeError("work_original_still_running")
                if (parent_row["status"]!="interrupted" or parent.get("target")!=turn["target"]
                        or not parent.get("resumable") or not local_checkpoint(parent)):
                    raise ValueError("work_checkpoint_not_resumable")
                prior = parent["verification"]
                deadline = time.monotonic() + prior["budgetEndsAt"] - time.time()
                turn.update(verification=dict(prior),providerHistory=parent.get("providerHistory",[]),
                    stepCount=parent.get("stepCount",0),references=parent.get("references",[]),
                    provider=parent.get("provider"),model=parent.get("model"),editOutcome="verification_incomplete")
                turn.pop("localResume",None)
                self.records.update(turn,sources=json.loads(parent_row["sources_json"] or "[]"))
                journal = CheckJournal(task,self.records,turn,prior["budgetEndsAt"],safe=True,prior=prior)
                proposal = journal.original(prior)
                async with asyncio.timeout_at(deadline):
                    prepared = await local_work(self.checked_proposal,task,turn,proposal,journal,deadline=deadline)
                journal_data=task.get(prior["owner"]+".json") or {}
                check_goal=journal_data.get("goal",{})
                report=goals.evaluate(check_goal,prepared,journal_data.get("message",""),
                    actual=getattr(journal,"evaluated",None),previous=journal_data.get("coverage"))
                if report["review"]!="direct" and (check_goal.get("fields") or report["issues"]):
                    turn.update(coverage=report,pendingCandidate=preview(prepared))
                    self.complete(turn,editOutcome="unresolved",answer="本地检查已恢复，仍需复核需求。 / Checks restored; scope review still required.")
                    prepared=None
                    return
                self.finish_check(turn,prepared)
                if not prepared["changed"]: prepared=None
                return
            tools = {**TOOLS, "previous_source": "Read a cited source from this conversation by turn_id and zero-based index.",
                     "history_read": "Session turns (not authority): turn_id? or newest first, cursor? for older turns, offset?/limit? within page. candidateDiagnostics compares checked/stored/saved stages. For a post-save failure, locate the observed transition and trace its source; distinguish evidence from hypotheses. A save or matched readback alone is not full validation. Prevention must address the transition and a storage-roundtrip regression."}
            # Common paging and repeat-read instructions are sent just once.
            obs = {"current_page": context, "work_target": turn["target"], "related_runs_at_start": box.run_index,
                   "user_message": req.message}
            from .work_assistant_sessions import relevant_history
            transcript = relevant_history(history, turn["target"], req.message,
                                          linked=req.replyToTurnId or req.resumeTurnId)
            box.run_ids.update(t["runId"] for t in history if t.get("runId"))
            if history:
                obs["earlier_history"] = {"count":len(history),"tool":"history_read","cursor":0}
            # Deduplicate the decision chain without turning old replies into enterprise rules.
            prior_decisions = {}
            for old in history:
                if object_identity(old["target"]) != object_identity(turn["target"]):
                    continue
                for decision in old.get("decisions",[]):
                    prior_decisions[content_digest(decision)] = decision
            if prior_decisions and not req.replyToTurnId:
                transcript.insert(0,{"prior_decisions":list(prior_decisions.values()),
                    "scope":"This exact revision only. Retain unknowns; do not repeat unanswered decisions."})
            transcript.append({"message": req.message, "target": turn["target"]})
            budget_end = None
            origin = req.message
            same_page = object_identity(context) == object_identity(turn["target"])
            goal = goals.describe(self.state, turn["target"], req.pageContext if same_page else None,
                                  box.run_index, req.message, catalogue=box)
            pending = None
            if prior_decisions:
                goal["decisionFields"] = goals.decision_fields(goal,prior_decisions.values())
            decisions = []
            unresolved_tools = {}
            if req.replyToTurnId:
                saved = task.get(req.replyToTurnId+".question.json")
                if not saved or saved.get("remaining",0)<=0:
                    raise ValueError("work_question_unavailable")
                goal, pending = goals.narrow(saved["goal"],req.message), saved["candidate"]
                decisions = saved["decisions"] + [{"question":saved["question"],"answer":req.message}]
                turn["decisions"] = decisions
                goal["decisionFields"] = goals.decision_fields(goal,decisions)
                turn["origin"] = saved["origin"]
                if saved.get("investigationNotes"):
                    turn["investigationNotes"] = saved["investigationNotes"]
                if saved.get("firstIssue"):
                    turn["firstIssue"]=saved["firstIssue"]
                if saved.get("lastIssue"):
                    turn["lastIssue"]=saved["lastIssue"]
                if saved.get("verification"):
                    turn.update(verification=saved["verification"],editOutcome="verification_incomplete")
                if pending:
                    turn.update(pendingCandidate=preview(pending), coverage=saved.get("coverage"))
                if goals.unknown(req.message):
                    self.complete(turn, editOutcome="unresolved",
                                  answer="已保留现有成果。缺少依据，未继续依赖该答案的修改。 / Progress retained; the missing decision remains open.")
                    return
                budget_end = time.time()+saved["remaining"]
                if "verification" in turn:
                    turn["verification"]["budgetEndsAt"] = budget_end
                origin = saved["origin"]
                if saved.get("savePolicy") != "auto": turn["savePolicy"] = "manual"
            obs["page"] = goal
            if not same_page and req.pageContext:
                obs["reference_page"] = goals.describe(self.state,context,req.pageContext,box.run_index,"")
            if decisions:
                obs.update(original_goal=origin, decisions=decisions, pending_proposal=(pending or {}).get("proposal"),
                           review=turn.get("coverage"))
            if goal.get("edit"):
                turn["requestedFields"]=goal.get("scope",[])
            if req.pageContext and turn["context"].get("kind")=="page" and (
                    turn["context"].get("provider") or turn["context"].get("section")=="runtime"
                    or "plugin" in turn["context"]["id"]):
                try:
                    obs["saved_status"] = box.read("page_status",{})["material"]
                except (ValueError,KeyError,RuntimeError,AttributeError) as exc:
                    obs["saved_status"] = {"unavailable": safe_error(exc)}
            if goal.get("followUps"):
                turn["followUps"]=goal["followUps"]
            if req.resumeTurnId:
                saved = task.get(req.resumeTurnId + ".json")
                if not saved or not saved["safe"]:
                    raise ValueError("work_checkpoint_not_resumable")
                obs, budget_end, origin = (saved[k] for k in ("obs","budget_end","message"))
                transcript = [e for e in saved["history"] if "tool" not in e and not e.get("answerRole")]
                obs["continuation_message"] = req.message
                if json.loads(self.records.get(sid,req.resumeTurnId)["payload_json"]).get("timeoutCheckpoint"):
                    budget_end = None  # new, explicit continuation of staged work; no live operation replay
                goal = saved.get("goal",goal)
                if saved.get("savePolicy") != "auto": turn["savePolicy"] = "manual"
                pending = saved.get("candidate")
                decisions = saved.get("decisions",[])
                if pending:
                    obs.update(pending_proposal=pending["proposal"], review=saved.get("coverage"))
                    turn.update(pendingCandidate=preview(pending),coverage=saved["coverage"])
                turn.update(stepCount=saved["steps"],providerHistory=saved["segments"])
                if saved.get("verification"):
                    turn.update(verification=saved["verification"],editOutcome="verification_incomplete")
                for key in ("firstIssue","lastIssue","investigationNotes"):
                    if saved.get(key): turn[key]=saved[key]
                box.run_ids.update(saved.get("run_ids",[]))
                box.restore_selectors(saved.get("selectors",{}))
                box.sources = saved.get("sources",[])
                turn["references"] = [{k:v for k,v in s.items() if k!="text"} for s in box.sources]
                self.records.update(turn,sources=box.sources)
            if req.resumeTurnId or req.replyToTurnId:
                unresolved_tools = {tuple(k):v for k,v in saved.get("outstanding",[])}
            if turn["target"]["kind"] in ("agent", "workflow") and not goal.get("inspection"):
                tools["prepare"] = ("Stage and validate {edits:[{op:add|replace|remove,path:JSON pointer,value}], "
                    "checks?:[{kind:field_equals,path,expected}|{kind:rule_output_equals,inputs,path,expected}], "
                    "keep?:[paths inspected and found suitable], recommendations?:{separate path:suggestion}}. "
                    "For an Agent use /manifest/..., /rules or /files/...; workflow uses root fields. "
                    "Separate controls: /manifest/slug (technical ID) and /manifest/module (catalog): give raw "
                    "suggested values in recommendations. For a full-page review, list /manifest/slug and "
                    "/manifest/module in keep if you recommend retaining their saved values. Never omit their "
                    "decisions. Edits may be [] for review with keep. "
                    "Omit base on first or full proposals. Only pass a previous candidate digest as base for an "
                    "incremental change. To correct temporary tests supply reason "
                    "and the entire revised checks list; keep user, decision and independent requirements.")
            tools["handoff"] = ("Prepare a link, not a live action: {kind:sap_query,question?} or {kind:agent_trial,inputs?} "
                                "or {kind:system_settings|plugin_settings|engineering_review}.")
            if pending and not decisions:
                obs.update(pending_proposal=pending["proposal"], review=turn.get("coverage"), original_goal=origin)
            if goal.get("inspection"):
                tools["inspect_fields"] = ("For a read-only scope assessment: "
                    "{items:[{path,status,reason?}]}, one per page.scope, no edits. Use retained, recommend, "
                    "separate, needs_confirmation or blocked. Include your summary in text.")
            def checkpoint(safe, event=None):
                if safe:
                    task.put(tid+".json", {"safe":True,"savePolicy":turn["savePolicy"],"message":origin,"budget_end":budget_end,"obs":goals.transient_safe(obs),"history":transcript,
                        "steps":turn.get("stepCount",0),"segments":turn.get("providerHistory",[]),"run_ids":sorted(box.run_ids),
                        "sources":box.sources,"selectors":box.selectors(),"investigationNotes":turn.get("investigationNotes"),"firstIssue":turn.get("firstIssue"),"lastIssue":turn.get("lastIssue"),
                        "goal":goals.portable(goal),"candidate":pending,"coverage":turn.get("coverage"),
                        "decisions":decisions,"verification":turn.get("verification"),"outstanding":list(unresolved_tools.items())})
                turn["checkpointSafe"]=safe
                self.records.update(turn, event=event)
            def starting(snapshot):
                usage["calls"] += 1
                turn["dispatching"]={"provider":snapshot["provider_id"],"model":snapshot.get("model"),
                                     "step":count}
                self.records.update(turn)
            checkpoint(True)
            async with AsyncExitStack() as stack:
                if budget_end is not None:
                    bound = time.monotonic() + budget_end - time.time()
                    if bound <= time.monotonic(): raise TimeoutError
                    stack.enter_context(deadline_scope(bound))
                    await stack.enter_async_context(asyncio.timeout_at(bound))
                selecting = True
                admission_started = time.monotonic()
                turn["progress"] = "checking_default"
                self.records.update(turn, event=("binding",))
                binding = await self.runtime.resolve_binding(self.state, turn["target"])
                deadline = await stack.enter_async_context(self.runtime.work_scope(self.state, binding, tid))
                if budget_end is not None:
                    deadline = min(bound, deadline) if deadline is not None else bound
                if budget_end is None and deadline is not None:
                    budget_end = time.time() + deadline - time.monotonic()
                await stack.enter_async_context(asyncio.timeout_at(deadline))
                from .work_assistant_sessions import reviewed, prior_session, session_scope
                from .work_assistant_research import public_query, normalize, publish, requires_official
                features = reviewed(self.state, binding)
                if (req.screenshots or req.screenshot or req.attachmentId or req.resumeTurnId
                        or (req.pageContext and req.pageContext.hasLocalChanges)
                        or not any(binding.get(k) for k in ("account_id","authentication_binding_digest","authentication_binding_revision"))):
                    features = features - {"resume"}
                if "native_search" in features:
                    tools["native_search"] = ("Research public documentation with this provider only. query: generic "
                        "public English terms e.g. SAP inventory management, no names/IDs or internal content. "
                        "For an opened URL without a body, use document_read with the returned document_id if present.")
                else:
                    obs["native_search"] = "Unavailable: no reviewed isolated search for this binding."
                if req.screenshot or req.screenshots or req.attachmentId:
                    from .work_assistant_runtime import bind_images
                    refs = [bind_images(self.state,binding,task,image,req.attachmentId)
                            for image in req.screenshots or [req.screenshot]]
                    turn["imageStatus"] = "included" if all(refs) else "unsupported"
                    if all(refs):
                        turn.update(attachmentId=refs[0],attachmentIds=refs)
                    obs["screenshot"] = "Attached for current dispatch only." if all(refs) else (
                        "Not available. Use page hints if sufficient; otherwise ask for a description. Never claim to see the image.")
                count = turn.get("stepCount", 0) + 1
                provider = binding["provider_id"]
                auth = getattr(self.state, "runtime_authentication", None)
                if "authentication_binding_revision" in binding and auth is not None:
                    # The SDK snapshot can contain additional routing metadata. Compare
                    # two account-service snapshots, while still verifying the admitted one.
                    current = auth.bind(provider, {})
                    auth.assert_binding(provider, binding)
                    turn["accountScope"] = _account_scope(current)
                # A rejected account proof is still a pre-dispatch admission failure.
                selecting = False
                turn.update(framework=provider + "_native", provider=provider, model=binding.get("model"),
                            progress="working", stepCount=count)
                turn.setdefault("providerHistory", []).append({"provider":provider, "model":binding.get("model"),
                    "binding":binding_key(binding), "fromStep":count, "throughStep":count})
                box.dispatch_info = {k:binding.get(k) for k in ("provider_id","model","version","reasoning_effort")}
                usage = turn["usage"] = {"calls":0,"tools":0,"tokens":None,"modelCalls":None,
                    "prepareMs":round((admission_started-started)*1000,2),
                    "admissionMs":round((time.monotonic()-admission_started)*1000,2)}
                previous_failure = None
                observed = {}
                handoff = None
                verified = False
                verified_supplements = 0
                inspection = None
                checkpoint(False, ("working",))

                async def invoke(name, args, invalid=None):
                    at, reply = time.monotonic(), None
                    try:
                        reply = await run_tool(name, args, invalid)
                        return reply
                    finally:
                        _record_tool(usage,name,at,reply)

                async def run_tool(name, args, invalid):
                    nonlocal pending, handoff, verified, inspection, previous_failure, verified_supplements
                    from .work_assistant_candidates import stage
                    from .agent_feedback_context import safe_context
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError
                    usage["tools"] += 1
                    owner = turn["target"]
                    key = content_digest([name, args])
                    operation = attempt_kind(name, args)
                    turn["progress"] = operation or "reading:" + name
                    stage_name, op_id = _tool_stage(name, operation), usage["tools"]
                    self.records.update(turn, event=(stage_name, "running", op_id))
                    result = None
                    proposal = None
                    try:
                        if invalid:
                            if name == "prepare":
                                verified = False
                                turn["editOutcome"] = "verification_incomplete"
                            raise ValueError("work_tool_invalid_arguments")
                        if name == "prepare":
                            verified = False
                            supplements = [r["message"] for r in turn.get("supplements",[]) if r["status"]=="delivered"]
                            turn["editOutcome"] = "verification_incomplete"
                            if goal.get("inspection"):
                                raise ValueError("work_goal_inspection_only")
                            if budget_end is None:
                                raise RuntimeError("runtime_budget_binding_missing")
                            journal = CheckJournal(task, self.records, turn, budget_end,
                                                   safe=not getattr(box,"browser_used",False))
                            if not goal.get("edit") and args.get("edits"):
                                # The native tool expresses a proposed edit; only a resolved,
                                # unambiguous final delivery can authorize automatic saving.
                                goal["edit"] = True
                                goals.field_policy(goal, origin)
                                goal["specifiedValues"] = goals.explicit_values(origin)
                            proposal = stage(args, pending, journal, goal)
                            if journal.routing:
                                turn.setdefault("suggestionRouting",[]).extend(journal.routing)
                            if journal.advice:
                                turn["recommendations"] = dict(journal.advice)
                            elif not args.get("base"):
                                turn.pop("recommendations",None)
                            self.records.update(turn, event=("candidate", "done", op_id))
                            candidate = await local_work(self.checked_proposal, task, turn, proposal, journal, deadline=deadline)
                            verified_issue(turn, name, proposal.get("checks"), key, owner)
                            report = goals.evaluate(goal, candidate, origin, keep=args.get("keep",[]),
                                                    recommendations=journal.advice,actual=getattr(journal,"evaluated",None),
                                                    previous=turn.get("coverage") if pending and
                                                        (pending["digest"]==candidate["digest"] or "base" in args or decisions) else None)
                            # Never silently drop original checks or infer wider write authority.
                            # A steer received in-flight must be considered by a subsequent preparation.
                            for extra in supplements:
                                amended = goals.describe(self.state,owner,req.pageContext if same_page else None,
                                                         box.run_index,extra)
                                if amended.get("edit") and (amended.get("scope") or amended.get("missingPage")):
                                    extra_report = goals.evaluate(amended,candidate,extra,keep=args.get("keep",[]),
                                        recommendations=args.get("recommendations"),actual=getattr(journal,"evaluated",None))
                                    report["issues"].extend(i for i in extra_report["issues"] if i not in report["issues"])
                            checks = candidate["verification"]
                            report["issues"].extend("unmapped_input:"+p for p in checks.get("unmapped", []))
                            report["issues"].extend("new_issue:"+i["code"] for i in checks.get("readiness", []) if not i["existing"])
                            pending = candidate
                            verified_supplements = len(supplements)
                            verified = not report["issues"]
                            turn.update(pendingCandidate=preview(candidate), coverage=report, progress="working")
                            result = {"review":_wire_review(report,candidate), "actual":preview(candidate),
                                      "suggestionsOnly":journal.routing, "checkSources":journal.sources}
                            if any(i.startswith("summary_scope_missing:") for i in report["issues"]):
                                result["nextStep"] = goals.staging_guide(goal)
                                result["hint"] = ("The English summary omits a restriction stated in both titles "
                                                  "and the Chinese summary. Preserve that scope, not just punctuation. "
                                                  "Resubmit the complete proposal with all checks and keep decisions.")
                            elif any(i.startswith("separate_suggestion_missing:") for i in report["issues"]):
                                result["nextStep"] = goals.staging_guide(goal)
                                missing = [i.split(":",1)[1] for i in report["issues"]
                                           if i.startswith("separate_suggestion_missing:")]
                                result["hint"] = ("Verification incomplete. Resubmit all edits, checks and keep paths "
                                                  "without base. Review each missing separate field. " +
                                                  ("If suitable, append these exact strings to the keep array: "
                                                   + json.dumps(missing) + ". Otherwise, " if goal.get("all") else "") +
                                                  "provide raw suggestions in recommendations.")
                            elif verified and candidate["changed"] and native.edit_feedback:
                                result["nextStep"] = ("Coverage complete for this candidate. Review the actual diff. "
                                    "If it satisfies the request, finish now. Avoid redundant prepare calls. "
                                    "An invalid replacement prevents saving. " + goals.VERIFIED_HANDOFF)
                        elif name == "handoff":
                            kind = args.get("kind")
                            allowed = {"sap_query":{"question":str},"agent_trial":{"inputs":dict},
                                       "system_settings":{}, "plugin_settings":{}, "engineering_review":{}}
                            if (not isinstance(kind,str) or kind not in allowed or
                                    any(k not in allowed[kind] or not isinstance(v,allowed[kind][k])
                                        for k,v in args.items() if k!="kind")):
                                raise ValueError("unsupported_work_handoff")
                            handoff = args
                            result = {"link_requested":kind,"executed":False}
                        elif name == "inspect_fields":
                            inspection = goals.inspect_fields(goal,args)
                            result = inspection
                        else:
                            if name == "offline_check":
                                owner = box.read_owner(args)
                            if name == "native_search":
                                query = public_query(args.get("query"))
                                if "native_search" not in native.features or not native.research:
                                    raise ValueError("work_search_not_verified")
                                receipt = await native.research(query)
                                result = publish(box,normalize(provider, query, receipt))
                            elif name == "message_read":
                                from .work_assistant_tools import bounded
                                result = {"source":"current_message","material":bounded(protected_message,args)}
                                read_pages.add((result["material"]["offset"],len(result["material"]["text"])))
                            elif name == "history_read":
                                from .work_assistant_tools import history_page
                                result = {"source":"session_history","material":history_page(history,args)}
                            elif name == "previous_source":
                                src = self.source(sid,args["turn_id"],args["index"])
                                box.sources.append(src)
                                result = {"source":src["ref"],"material":src["text"]}
                            else:
                                if name == "test_browser" and args.get("action") == "open_frontend":
                                    box.preview_fixtures = goals.preview_responses(owner["kind"], goal.get("fields",[]),
                                        pending if verified else None)
                                result = await local_work(box.read, name, args, deadline=deadline)
                            material = result.get("material")
                            if isinstance(material,dict) and material.get("exit_code") not in (None,0):
                                issue = {"error":{"project_check":"work_static_check_failed",
                                    "project_command":"work_project_command_failed"}.get(name,"work_project_test_failed"),
                                    "tool":name,"basis":"candidate","source":result.get("source"),"unresolved":True,
                                    "actionKey":key, "validation":{"expected":0,"actual":material["exit_code"],
                                    "tested_digest":material.get("candidate"),"file":material.get("file"),
                                    "detail":material.get("detail"),"output_sha256":material.get("output_sha256")}}
                                turn["lastIssue"] = issue
                                turn.setdefault("firstIssue",dict(issue))
                                result = {**result,"error":issue["error"]}
                            else:
                                verified_issue(turn,name,args.get("checks"),key,owner)
                            turn["references"] = [{k:v for k,v in src.items() if k!="text"} for src in box.sources]
                            self.records.update(turn,sources=box.sources)
                    except TimeoutError:
                        raise
                    except (ValueError, KeyError, OSError, RuntimeError, TypeError) as exc:
                        code = safe_error(exc)
                        result = {"error":code,"tool":name,"basis":"candidate" if name in ("prepare","candidate_check")
                                  else "saved_revision" if name=="offline_check" else "tool",
                                  "revision":owner.get("revision"),"object":object_identity(owner),
                                  "source":f"work:{tid}:tool:{usage['tools']}"}
                        if isinstance(getattr(exc,"detail",None),(list,dict)):
                            result["validation"] = safe_context(exc.detail)
                        if invalid:
                            result.update(invalid)
                        if code in {"invalid_page","work_assistant_page_invalid","invalid_result_cursor"}:
                            result["hint"] = "Use offset/cursor >= 0 and limit >= 1. Use line (1-based) instead of offset for source_read."
                        if code == "work_read_content_changed":
                            result["hint"] = "Content changed. Restart at offset 0 without the previous expected_sha256."
                        if name=="prepare" and code in PREPARATION_HELP:
                            result.update(hint=PREPARATION_HELP[code],
                                fields={f["path"]:f.get("action","edit") for f in goal.get("fields",[])
                                        if f["path"] in goal.get("scope",[])},
                                checkSources=(turn.get("verification") or {}).get("sources",[]))
                        if (name=="prepare" and invalid and goal.get("all")
                                and (invalid.get("field") or [None])[0]=="recommendations"):
                            result["hint"] += (" For a full-page edit, if the current values are appropriate, "
                                "omit recommendations entirely and explicitly include /manifest/module and "
                                "/manifest/slug in keep. Resubmit the full proposal with all checks, omitting base.")
                        issue = {**result,"unresolved":True,"actionKey":key}
                        if code == "work_assistant_candidate_check_failed":
                            issue["assertions"] = assertion_keys((proposal or args).get("checks"),result.get("validation"))
                        if proposal:
                            issue["proposalDigest"] = content_digest(proposal)
                        if investigation(issue) or (invalid and name!="prepare"):
                            record_investigation(turn, issue)
                        else:
                            turn["lastIssue"] = issue
                            turn.setdefault("firstIssue",dict(result))
                        self.records.update(turn)
                        if code in {"work_assistant_rule_timeout","work_assistant_task_budget_exhausted",
                                    "managed_rule_isolation_failed","work_checkpoint_changed",
                                    "work_target_revision_changed","historical_platform_file_mismatch",
                                    "historical_platform_manifest_mismatch","work_source_manifest_changed",
                                    "runtime_execution_owner_mismatch","work_test_browser_click_unconfirmed",
                                    "work_frontend_native_event_unconfirmed"} or "cleanup" in code:
                            raise
                    # Do not let an unrelated pass erase a failure on another file or test.
                    material = result.get("material")
                    if not invalid and (name in {"project_test","project_edit","project_check","project_command","candidate_check","offline_check"} or (
                            name == "test_browser" and operation)):
                        subject = (name, content_digest([object_identity(owner),args.get("path"),
                            args.get("runner"), args.get("action"), args.get("file"),args.get("argv",[])]))
                        if name in ("candidate_check","offline_check"):
                            subject += (key,)
                        if result.get("error"):
                            unresolved_tools[subject] = dict(turn["lastIssue"])
                        elif subject in unresolved_tools:
                            resolved = unresolved_tools.pop(subject)
                            if turn.get("lastIssue")==resolved:
                                turn.pop("lastIssue",None)
                    if name == "prepare" and not result.get("error"):
                        passed = set(assertion_keys(proposal.get("checks")))
                        for subject, issue in list(unresolved_tools.items()):
                            failed = issue.get("assertions") or []
                            if (subject[0] in ("candidate_check","offline_check") and failed and set(failed) <= passed
                                    and issue.get("object")==object_identity(owner)):
                                del unresolved_tools[subject]
                    if name == "investigate":
                        for entry in result.get("material") or []:
                            if entry.get("error") and investigation(entry):
                                record_investigation(turn, entry)
                    if name not in INVESTIGATION:
                        transcript.append({"tool":name,"source":result.get("source"),"error":result.get("error")})
                    issue_found = bool(result.get("error")) or (name == "prepare" and not verified)
                    finish = (stage_name, "attention" if issue_found else "done", op_id)
                    if name == "prepare" and proposal is not None:
                        finish = ("verification", finish[1])
                    if not operation:
                        # Searches (including A/B/A), re-reads and diagnostic errors are not retries.
                        previous_failure = None
                        if not result.get("error") and material is not None and name in REFERENCE_READS:
                            fingerprint = content_digest([result["source"], material])
                            if fingerprint in observed and len(dumped(material)) > 1024 and not args.get("repeat_full"):
                                result = {"source":result["source"], "same_as":observed[fingerprint],
                                          "hint":"Same material. Use repeat_full:true to retrieve this page again."}
                            else:
                                observed[fingerprint] = {"tool":name,"number":usage["tools"]}
                    elif result.get("error") or (name == "prepare" and not verified):
                        if not result.get("error"):
                            turn["lastIssue"] = {"tool":name, "error":"work_goal_incomplete", "basis":"candidate",
                                "object":object_identity(owner), "actionKey":key, "unresolved":True,
                                "validation":{"issues":report["issues"]}}
                        issue = turn["lastIssue"]
                        signature = failure_key(owner,name,args,issue,proposal,material,pending,task,box)
                        if previous_failure == signature:
                            turn["progress"] = operation
                            turn["repeatBlocker"] = {"tool":name,"stage":operation,"cause":issue["error"]}
                            checkpoint(not getattr(box,"browser_used",False), finish)
                            raise ValueError("work_repeated_step_without_progress")
                        previous_failure = signature
                    else:
                        previous_failure = None
                    checkpoint(not getattr(box,"browser_used",False), finish)
                    return {"ok":not bool(result.get("error")), **result}

                # Materialize oversized text once under this task. Never truncate the user goal.
                from .agent_feedback_context import safe_context
                protected_message = safe_context(origin, limit=None)
                read_pages = set()
                for entry in transcript:
                    previous = entry.get("message")
                    if entry.get("turnId") and isinstance(previous,str) and len(previous.encode()) > 128 * 1024:
                        entry["message"] = {"tool":"history_read","turnId":entry["turnId"],
                                            "characters":len(previous),"digest":content_digest(previous)}
                if len(origin.encode()) > 128 * 1024:
                    tools["message_read"] = "Read full current user request, offset? limit?; read all pages before delivery."
                    locator = {"tool":"message_read","characters":len(protected_message),"digest":content_digest(protected_message)}
                    for key in ("user_message","original_goal"):
                        if obs.get(key) == origin:
                            obs[key] = locator
                    for entry in transcript:
                        if entry.get("message") == origin:
                            entry["message"] = locator
                native = NativeTools(tools, invoke)
                native.on_invalid = invoke
                if ("prepare" in tools and goal.get("edit") and not goal.get("missingPage")
                        and not goal.get("unsavedReferenceOnly") and not (req.pageContext and req.pageContext.hasLocalChanges)
                        and goals.can_save(origin)
                        and not re.search(r"独立复核|独立审阅|independent review|second opinion",origin,re.I)):
                    def edit_feedback(outcome):
                        if (outcome not in ("answer", "complete") or handoff or unresolved_tools
                                or native.closed or native.stop.is_set() or turn.get("supplements")
                                or usage.get("editCorrections") or turn.get("repeatBlocker")
                                or (deadline is not None and time.monotonic() >= deadline)):
                            return None
                        issue = turn.get("lastIssue") or {}
                        if issue.get("tool") == "prepare" and issue.get("unresolved") and not verified:
                            if issue.get("error") == "work_tool_invalid_arguments":
                                hint = issue.get("hint") or "Use the declared parameter schema."
                            elif issue.get("error") == "work_goal_incomplete" and any(
                                    i.startswith(("summary_scope_missing:", "separate_suggestion_missing:"))
                                    for i in (turn.get("coverage") or {}).get("issues", [])):
                                hint = goals.staging_guide(goal)["instruction"]
                            else:
                                return None
                            usage["editCorrections"] = 1
                            return ("The last prepare failed. Prior changes cannot be saved. A read or "
                                    "candidate_check cannot fix this. Call mcp__sapba__prepare again with "
                                    "the complete corrected proposal, preserving all original checks. " + hint +
                                    " If unable to resolve, use clarify or blocked. ")
                        if pending or usage.get("toolStats", {}).get("prepare"):
                            return None
                        usage["editCorrections"] = 1
                        return ("No draft candidate received. Use mcp__sapba__prepare to stage and verify "
                                "edits, keep and recommendations. This is an allowed in-memory check. "
                                "If unable to proceed, use clarify or blocked. ")
                    native.edit_feedback = edit_feedback
                    obs["draftEdit"] = goals.staging_guide(goal)
                native.features = features
                native.deadline = deadline
                scope = session_scope(task,context,binding_key(binding),native.specs,features)
                if "resume" in features and (req.replyToTurnId or any("excerpt" in e for e in transcript)):
                    native.resume = prior_session(task,history,scope)
                if provider == "workbuddy" and "resume" in features:
                    from .work_assistant_workbuddy import select_project
                    select_project(native, task.get("native-session.json") or {})
                if native.resume:
                    transcript = [e for e in transcript if "excerpt" not in e]
                turn["nativeCapabilities"] = sorted(features)
                turn["continuedSession"] = bool(native.resume)
                def notify(phase):
                    if native.closed or turn["status"]!="running":
                        return
                    turn["nativePhase"] = phase
                    turn["canSteer"] = bool(native.steer and not native.closed)
                    # Tool callbacks carry the operation identity and checked result.
                    # SDK tool notifications are hints only, not extra completions.
                    hint = {"connected":"connected", "ready":"connected", "waiting":"waiting",
                            "web":"web", "reply":"reply"}.get(phase)
                    self.records.update(turn, event=(hint,) if hint else None)
                native.notify = notify
                self.live_tools[tid] = (native,turn)
                dispatch_started = time.monotonic()
                try:
                    target_version(self.state, turn["target"])
                    target_version(self.state, context, role="reference")
                    with observe_dispatch(starting):
                        response = await self.runtime.execute_task(self.state, turn["target"], binding,
                            transcript, obs, native, deadline=deadline, cancelled=lambda: asyncio.current_task().cancelling()>0)
                except (DefaultMoved, NotDispatched) as exc:
                    selecting = True
                    turn["progress"] = "checking_default"
                    checkpoint(True)
                    raise exc.__cause__ or exc
                finally:
                    self.live_tools.pop(tid,None)
                    turn.pop("canSteer",None)
                    native.closed = True
                    usage["dispatchMs"] = round((time.monotonic()-dispatch_started)*1000,2)
                    usage.update(native.sizes)
                    usage.update(consume_usage())
                    if native.research_calls:
                        usage["calls"] += native.research_calls
                        usage["researchCalls"] = native.research_calls
                        # A partial cost breakdown must not be shown as the total of all SDK sessions.
                        for field in ("inputTokens","outputTokens","cachedInputTokens","cacheWriteTokens","sdkTurns","modelCalls"):
                            usage.pop(field,None)
                        costs = [usage["tokens"], *native.research_tokens]
                        usage["tokens"] = sum(costs) if (len(costs)==1+native.research_calls and
                                          all(type(c) is int and c>=0 for c in costs)) else None
                turn.pop("dispatching",None)
                if native.fatal:
                    raise native.fatal
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError
                outcome, answer = response["outcome"], response["text"]
                # Keep the SDK response separate from platform receipts even if validation fails.
                if goal.get("edit") or turn.get("verification"):
                    turn["assistantResponse"] = answer
                if native.session and "resume" in features:
                    session = {"turn":tid,"scope":scope,"handle":native.session}
                    if provider == "workbuddy":
                        session["project"] = native.project
                    task.put("native-session.json",session)
                if outcome in ("answer","complete"):
                    missing = None
                    if "message_read" in tools:
                        end = 0
                        for offset,size in sorted(read_pages):
                            if offset <= end:
                                end = max(end,offset+size)
                        if end < len(protected_message):
                            missing = "work_user_request_unread"
                    if (requires_official(origin) or any(requires_official(r["message"]) for r in turn.get("supplements",[]))) and not any(
                            src.get("sourceType")=="official_general_reference" and src.get("readStatus")=="body"
                            for src in box.sources):
                        missing = "work_official_source_not_verified"
                    if any(item["status"]!="delivered" for item in turn.get("supplements",[])):
                        missing = "work_supplement_unconfirmed"
                    if missing:
                        turn["lastIssue"] = {"tool":"delivery","error":missing,"unresolved":True}
                        self.complete(turn,editOutcome="unresolved",answer=answer)
                        return
                # Only the last successfully prepared, scope-safe candidate may be offered.
                # It cannot be applied by a normal save, resume or automatic page refresh.
                issues = (turn.get("coverage") or {}).get("issues") or []
                if (pending and pending["changed"] and outcome in ("blocked", "clarify", "complete")
                        and (issues or outcome != "complete")
                        and not any(i.startswith(("outside_scope:", "keep_value_required:", "requested_value_mismatch",
                                                  "separate_action_required:", "page_scope_unknown")) for i in issues)
                        and not handoff and not unresolved_tools and not turn.get("supplements")
                        and goals.can_save(origin) and not goal.get("inspection")
                        and not goal.get("unsavedReferenceOnly") and not (req.pageContext and req.pageContext.hasLocalChanges)
                        and (turn.get("coverage") or {}).get("digest") == pending["digest"]
                        and (not (turn.get("lastIssue") or {}).get("unresolved")
                             or turn["lastIssue"].get("error") == "work_goal_incomplete")):
                    prepared = pending
                    turn.update(pendingCandidate=preview(pending), canSaveIncomplete=True,
                                remainingIssues=issues or ["request_incomplete"])
                if outcome == "clarify":
                    if any(d["question"].strip() == answer.strip() for d in decisions):
                        self.complete(turn,editOutcome="unresolved",answer="仍缺少依据，未重复询问。 / Decision remains unresolved.")
                        return
                    task.put(tid+".question.json", {"goal":goals.portable(goal),"origin":origin,"question":answer,
                        "candidate":pending,"verification":turn.get("verification"),"coverage":turn.get("coverage"),
                        "decisions":decisions,"investigationNotes":turn.get("investigationNotes"),"firstIssue":turn.get("firstIssue"),"lastIssue":turn.get("lastIssue"),
                        "outstanding":list(unresolved_tools.items()),
                        "savePolicy":turn["savePolicy"],"remaining":max(0,deadline-time.monotonic()) if deadline else 0})
                    self.complete(turn,editOutcome="awaiting_input",answer=answer)
                    return
                if unresolved_tools:
                    turn["lastIssue"] = next(iter(unresolved_tools.values()))
                blocker = turn.get("lastIssue") or {}
                if (pending and outcome=="complete" and not handoff and not unresolved_tools
                        and blocker.get("error")=="work_goal_incomplete" and not turn.get("supplements")
                        and not (req.pageContext and req.pageContext.hasLocalChanges)
                        and not goal.get("unsavedReferenceOnly")
                        and turn["coverage"]["issues"]==["separate_action_required:/manifest/slug"]
                        and any(r.get("suggested") and r.get("required") and r["path"]=="/manifest/slug"
                                for r in turn["coverage"]["items"])
                        and not re.search(r"独立复核|独立审阅|independent review|second opinion",origin,re.I)):
                    target_version(self.state,turn["target"])
                    turn.pop("lastIssue",None)
                    prepared = pending
                    self.complete(turn,editOutcome="awaiting_action",
                                  answer="请先通过专用入口确认技术 ID，再核对剩余修改。 / Confirm the ID before rechecking changes.")
                    return
                if outcome == "blocked" or unresolved_tools or (blocker.get("unresolved") and blocker.get("tool")=="prepare"):
                    if blocker.get("tool")=="prepare" and outcome!="blocked" and blocker.get("error")!="work_goal_incomplete":
                        self.complete(turn, answer="未保存：仍有检查未通过，请查看具体原因。 / Not saved: see the failed checks.")
                        return
                    self.complete(turn,editOutcome="unresolved",answer=answer if outcome=="blocked" else
                                  "仍有检查未通过。 / Some checks remain unresolved.")
                    return
                if goal.get("inspection"):
                    if inspection:
                        target_version(self.state, turn["target"])
                    blocked = not inspection or any(i["status"] in ("needs_confirmation","blocked") for i in inspection["items"])
                    self.complete(turn, coverage=inspection, editOutcome="unresolved" if blocked else "inspected",answer=answer)
                    return
                if pending or (goal.get("edit") and not handoff) or goal.get("missingPage"):
                    # Verified previews are still useful, but an answer is never a write instruction.
                    preview_answer = outcome == "answer" and (not goals.can_save(origin)
                        or (pending is not None and not pending["changed"]))
                    if not pending or not verified or (outcome != "complete" and not preview_answer):
                        if goal.get("missingPage"):
                            issue, reason = "work_page_scope_missing", "请打开要修改的页面再试。 / Open the page to edit and try again."
                        elif not pending:
                            issue, reason = "work_edit_candidate_missing", "模型未提交可核验的修改，未保存。 / No draft candidate was submitted. Nothing saved."
                        else:
                            issue, reason = "work_edit_not_confirmed", "候选修改尚未确认，未保存。 / Candidate not confirmed. Nothing saved."
                        self.complete(turn, editOutcome="unresolved", editIssue=issue, answer=reason)
                        return
                    target_version(self.state, turn["target"])
                    self.check_origin(turn)
                    if (req.pageContext and req.pageContext.hasLocalChanges) or goal.get("unsavedReferenceOnly"):
                        self.complete(turn,editOutcome="unresolved",error="work_unsaved_local_changes",
                                      answer="页面有未保存输入，候选已保留。 / Unsaved local input; candidate retained.")
                        return
                    additions = turn.get("supplements",[])
                    if len(additions)!=verified_supplements or any(goals.PREVIEW.search(x["message"]) or
                            goals.READ.search(x["message"]) or re.search(r"独立复核|独立审阅|independent review|second opinion",x["message"],re.I)
                            for x in additions):
                        self.complete(turn,editOutcome="unresolved",error="work_supplement_scope_review",
                                      answer="已保留候选，请核对补充要求后继续。 / Review the additional scope before saving.")
                        return
                    if handoff or re.search(r"独立复核|独立审阅|independent review|second opinion",origin,re.I):
                        self.complete(turn,editOutcome="unresolved",
                            answer="单独操作或独立审阅尚未完成，候选已保留。 / Separate action or independent review still pending.")
                        return
                    turn.pop("pendingCandidate", None)
                    self.finish_check(turn,pending,answer)
                    if pending["changed"]:
                        prepared = pending
                        if (outcome=="complete" and turn["savePolicy"]=="auto" and goals.can_save(origin) and not turn.get("canSaveIncomplete")
                                and not goals.PREVIEW.search(goals.edit_instruction(req.message)) and not handoff
                                and not (req.resumeTurnId and not turn.get("verification"))):
                            turn["autoApply"] = True
                    return
                if not handoff:
                    self.complete(turn,answer=answer)
                    return
                kind = handoff["kind"]
                args = handoff
                if kind == "sap_query":
                    route, label = "/zh/ask/?assistantTurn=" + tid, "自由查询 / Free query"
                elif kind in {"system_settings","plugin_settings"}:
                    route, label = (("/zh/settings/","系统配置 / Settings") if kind=="system_settings" else
                                    ("/zh/plugins/","插件管理 / Plugins"))
                elif kind == "engineering_review" and "project_propose" in tools:
                    receipt=await local_work(task.review,deadline=deadline)
                    self.complete(turn,answer=response.get("text") or "",engineeringCandidate=receipt)
                    return
                elif kind == "agent_trial" and turn["target"]["kind"] == "agent":
                    route = "/zh/agent-management/?draft=" + quote(turn["target"]["id"], safe="") + "&step=trial&assistantTurn=" + tid
                    label = "草稿试运行 / Trial"
                else:
                    raise ValueError("unsupported_work_handoff")
                handoff = {"kind":kind, "label":label,"url":route, "turnId":tid}
                if kind == "sap_query":
                    handoff["question"] = str(args.get("question") or req.message)
                elif args.get("inputs"):
                    from .security import sensitive_input_properties
                    saved = self.state.store.get_agent_authoring_revision(turn["target"]["id"],turn["target"]["revision"])
                    schema = saved["package"]["manifest"]["execution"]["inputSchema"]
                    permitted = set(schema.get("properties",{})) - set(sensitive_input_properties(schema))
                    handoff["inputs"] = {k:v for k,v in args["inputs"].items() if k in permitted and
                                         (type(v) in (str,int,float,bool) or v is None)}
                self.complete(turn, answer=response.get("text") or "", actions=[handoff])
                return
        except asyncio.CancelledError:
            turn.pop("candidate",None)
            turn["resumable"]=False
            if turn.get("verification"):
                turn["editOutcome"]="verification_incomplete"
                turn["verification"].update(phase="stopped",safeBoundary=False)
            turn["interruptedAtStage"] = turn.get("progress")
            turn.update(status="interrupted", progress="interrupted", error="work_interrupted_check_original")
            self.records.update(turn)
            raise
        except Exception as exc:
            turn.pop("candidate", None)
            if turn.get("editOutcome")=="candidate_ready":
                turn["editOutcome"]="verification_incomplete"
            failure = context_failure(exc)
            if failure:
                code, diagnostic = failure
                turn["contextDiagnostic"] = public_context_diagnostic(code, diagnostic)
            else:
                code = safe_error(exc)
            if isinstance(exc, RevisionChanged):
                turn["revisionConflict"] = exc.conflict
            if isinstance(exc,TimeoutError) and turn.get("progress")=="validating":
                code = "work_assistant_task_budget_exhausted"
            if turn.get("verification") and not selecting and turn.get("editOutcome")=="verification_incomplete":
                v = turn["verification"]
                v.update(phase="blocked",safeBoundary=False,remainingSeconds=max(0,round(v["budgetEndsAt"]-time.time(),2)))
                if isinstance(getattr(exc,"detail",None),dict) and (turn.get("lastIssue") or {}).get("error")!=code:
                    from .agent_feedback_context import safe_context
                    turn["lastIssue"]={"tool":"prepare","error":code,"unresolved":True,"basis":"candidate","validation":safe_context(exc.detail)}
            if selecting and (issue := admission_issue(exc, code)):
                # The safe checkpoint retains the previous tool diagnostic for
                # an explicit resume. This turn shows why its dispatch stopped.
                turn.setdefault("firstIssue", issue)
                turn["lastIssue"] = issue
            eligibility = ((code.startswith(("workbuddy_","runtime_","sdk_","work_assistant_provider_")) or code=="work_assistant_binding_changed")
                           and not any(k in code for k in ("cleanup","deadline","timeout","cancel","unknown_result")))
            can_resume = selecting and bool(turn.get("checkpointSafe")) and not isinstance(exc,TimeoutError) and eligibility
            if (isinstance(exc,TimeoutError) and turn.get("checkpointSafe") and not turn.get("sourceTurnId")
                    and not getattr(box,"browser_used",False) and code != "runtime_cleanup_incomplete"):
                turn["timeoutCheckpoint"] = True
                can_resume = True
            turn["interruptedAtStage" if can_resume else "failedAtStage"] = turn.get("progress")
            turn.update(status="interrupted" if can_resume else "failed",
                        progress="waiting_for_default" if can_resume and selecting else "interrupted" if can_resume else "failed",error=code,resumable=can_resume)
            self.records.update(turn)
            log.info("Work assistant %s stopped: %s (%s)", tid, turn["error"], type(exc).__name__)
        finally:
            # Do not show a completed result or offer an applicable candidate
            # until the provider scope (including its cleanup) has actually exited.
            if getattr(box, "browser_used", False):
                try:
                    await asyncio.to_thread(self.browsers.finish, box.browser_scope[1], tid, turn["status"] == "completed")
                except RuntimeError:
                    turn.pop("candidate", None)
                    if turn.get("verification"): turn["editOutcome"]="verification_incomplete"
                    turn["failedAtStage"] = "browser_cleanup"
                    turn.update(status="failed", progress="failed", error="work_test_browser_cleanup_unconfirmed")
                    self.records.update(turn)
            if (turn["status"] == "completed" and prepared and turn.get("autoApply")
                    and not req.pageGuard and not asyncio.current_task().cancelling()):
                turn["status"] = "running"
                try:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError
                    self.commit(turn, tid, prepared)
                except Exception as error:
                    if isinstance(error, RevisionChanged):
                        turn["revisionConflict"] = error.conflict
                    turn["pendingCandidate"] = turn.pop("candidate")
                    turn.update(status="interrupted",progress="interrupted",error=safe_error(error),
                                editOutcome="unresolved",answer="未能确认保存，请先核对原修订。 / Save not confirmed. Check the revision.")
            if "usage" in turn:
                turn["usage"].update(elapsedMs=round((time.monotonic()-started)*1000),
                                     changedFields=len((turn.get("candidate") or {}).get("changes",[])))
            if turn["status"] == "completed":
                self.records.update(turn, candidate=prepared)
            elif "usage" in turn and turn["status"] in ("failed","interrupted"):
                self.records.update(turn)

    def source(self, sid, tid, index):
        sources = json.loads(self.records.get(sid, tid)["sources_json"])
        if type(index) is not int or not 0 <= index < len(sources):
            raise KeyError("work_source_not_found")
        return sources[index]

    def attach(self, sid, tid, rid):
        row = self.records.get(sid, tid)
        turn = json.loads(row["payload_json"])
        if not turn.get("actions") or (turn.get("runId") and turn["runId"] != rid):
            raise ValueError("work_handoff_mismatch")
        run = self.state.store.get_run(rid)
        action = turn["actions"][0]
        if action.get("kind") not in {"agent_trial","sap_query"}:
            raise ValueError("work_handoff_mismatch")
        if run.created_at < turn["createdAt"]:
            raise ValueError("work_handoff_mismatch")
        if action["kind"] == "agent_trial":
            snap = self.state.store.get_agent_run_snapshot(rid)
            if snap["validation_draft_id"] != turn["target"]["id"] or snap["validation_revision"] != turn["target"]["revision"]:
                raise ValueError("work_handoff_mismatch")
        elif run.mode != "free_query" or (run.query or "").strip() != action["question"].strip():
            raise ValueError("work_handoff_mismatch")
        turn.update(runId=rid,runStatus=run.status)
        self.records.update(turn)
        return turn

    async def stop(self):
        jobs = tuple(self.jobs.values())
        for job in jobs:
            job.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
        await asyncio.to_thread(self.browsers.stop)
        self.records.recover()


def router(service):
    api = APIRouter(prefix="/api/work-assistant")
    def checked(fn, *args):
        try:
            return fn(*args)
        except KeyError as exc:
            raise HTTPException(404, {"code":safe_error(exc)}) from None
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(409, {"code":safe_error(exc)}) from None

    @api.post("/turns", status_code=202)
    async def submit(req: Message, request: Request):
        require_plugin_request(request, service.state.settings)
        if req.steerTurnId:
            try:
                return await service.supplement(req)
            except (ValueError,RuntimeError,KeyError) as exc:
                raise HTTPException(409,{"code":safe_error(exc)}) from None
        return checked(service.start, req)

    @api.get("/sessions/{sid}")
    def session(sid: str):
        turns = service.records.session(sid)
        for item in turns:
            if item.get("applied") and item.get("sourceTurnId") and item.get("resultRevision"):
                try:
                    row = service.records.get(sid,item["sourceTurnId"])
                    candidate = json.loads(row["candidate_json"] or "{}")
                    item["readback"] = service.candidates.readback(service.state,item,candidate)
                except (KeyError,ValueError,RuntimeError,AttributeError,OSError):
                    item["readback"] = "unavailable"
        linked = [t for t in turns if t.get("runId")]
        if linked:
            with service.state.store._connect() as db:
                for turn in linked:
                    row = db.execute("SELECT status FROM runs WHERE run_id=?",(turn["runId"],)).fetchone()
                    turn["runStatus"] = row[0] if row else "unknown"
        return {"sessionId":sid, "turns":turns}

    @api.get("/sessions/{sid}/turns/{tid}/sources/{index}")
    def source(sid: str, tid: str, index: int):
        return checked(service.source, sid, tid, index)

    @api.post("/sessions/{sid}/turns/{tid}/cancel")
    async def cancel(sid: str, tid: str, request: Request):
        require_plugin_request(request, service.state.settings)
        row = checked(service.records.get, sid, tid)
        task = service.jobs.get(tid)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            row = service.records.get(sid, tid)
            if row["status"] == "queued":
                item = json.loads(row["payload_json"])
                item["interruptedAtStage"] = item.get("progress")
                item.update(status="interrupted", error="work_interrupted_check_original",progress="interrupted")
                service.records.update(item)
                return item
        return json.loads(row["payload_json"])

    @api.post("/sessions/{sid}/turns/{tid}/handoff")
    async def receipt(sid:str, tid:str, payload:Receipt, request:Request):
        require_plugin_request(request, service.state.settings)
        return checked(service.attach, sid, tid, payload.runId)
    return api
