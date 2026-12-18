from __future__ import annotations

import asyncio
import copy
import json
import re
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from .config import Settings
from .database import RunStore
from .manifests import ManifestError, validate_execution
from .models import DraftRecord, RunMode, RunStatus, utc_now


class DraftError(RuntimeError):
    def __init__(self, message: str, *, code: str = "draft_error", blocker: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.blocker = blocker


def infer_catalog_module(value: Any) -> str:
    """Suggest a catalog grouping from a run plan without changing SAP scope."""

    explicit: list[str] = []
    text: list[str] = []

    def visit(item: Any, key: str = "") -> None:
        if isinstance(item, dict):
            for child_key, child in item.items():
                visit(child, str(child_key))
            return
        if isinstance(item, list):
            for child in item:
                visit(child, key)
            return
        if item is None:
            return
        raw = str(item)
        text.append(raw)
        if key in {"module", "sap_module", "sapModule", "sap_modules", "sapModules"} and raw in {
            "CO", "FI", "MM", "PP", "SD"
        }:
            explicit.append(raw)

    visit(value)
    if explicit:
        return explicit[0]
    haystack = " ".join(text).lower()
    keyword_groups = (
        ("CO", ("controlling", "cost center", "cost_center", "internal order", "internal_order")),
        ("FI", ("accounting document", "accounting_document", "acctgdoc", "operationalacctg", "glaccount", "journal entry", "bank accounting")),
        ("MM", ("purchase order", "purchase_order", "purchaseorder", "material document", "material_document", "supplier invoice", "supplierinvoice", "goods receipt", "api_material_stock_srv")),
        ("PP", ("production order", "production_order", "productionorder", "planned order", "planned_order", "plannedorder", "mrp", "capacity requirement")),
        ("SD", ("sales order", "sales_order", "salesorder", "outbound delivery", "billing document", "billing_document")),
    )
    for module, keywords in keyword_groups:
        if any(keyword in haystack for keyword in keywords):
            return module
    return "Common"


class AgentDraftService:
    def __init__(self, settings: Settings, store: RunStore, author: Any = None) -> None:
        self.settings = settings
        self.store = store
        self.author = author
        self.history: Any = None
        self._creation_locks: dict[str, asyncio.Lock] = {}
        self._background: dict[asyncio.Task, tuple[asyncio.Future, str | None]] = {}

    async def start_creation(self, session_id, payload, attach, retry=None):
        """Acknowledge only a persisted reservation. Never dispatch from a GET."""
        if not payload or not payload.expected_iteration or not payload.expected_result_digest or not payload.module:
            raise DraftError("Confirm the source and module.", code="confirmed_source_required")
        started = asyncio.get_running_loop().create_future()

        async def create():
            draft = await self.create_from_session(session_id, module=payload.module,
                expected_iteration=payload.expected_iteration, expected_result_digest=payload.expected_result_digest)
            return attach(draft)

        def finished(task):
            self._background.pop(task, None)
            if not task.cancelled():
                task.exception()  # The persisted creation progress owns asynchronous failures.

        task = asyncio.create_task(create())
        self._background[task] = started, retry
        task.add_done_callback(finished)
        await asyncio.wait({started, task}, return_when=asyncio.FIRST_COMPLETED)
        if started.done():
            return {"source_draft_id": started.result(), "session_id": session_id}
        return task.result()

    async def stop_creations(self):
        tasks = list(self._background)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def source_eligibility(self, run_id: str, session_id: str | None = None) -> str | None:
        """One conversion gate shared by API creation and history summaries."""
        return self.source_projection(run_id, session_id)["draft_blocker"]

    def source_projection(self, run_id: str, session_id: str | None = None) -> dict[str, Any]:
        from .pending_draft_source import PendingSourceError
        projection = {"can_create_draft": False, "draft_creation_mode": None, "draft_warnings": []}
        try:
            review = self._pending_source(run_id, session_id)
            if review:
                return {**projection, "can_create_draft": True, "draft_creation_mode": "needs_review",
                        "draft_warnings": review["evidence_gaps"], "draft_blocker": None}
        except PendingSourceError as exc:
            return {**projection, "draft_blocker": exc.code}
        except (KeyError, DraftError, ManifestError, OSError, ValueError, TypeError):
            return {**projection, "draft_blocker": "invalid_execution_plan"}
        blocker = self._standard_source_eligibility(run_id, session_id)
        return {**projection, "can_create_draft": blocker is None, "draft_blocker": blocker,
                "draft_creation_mode": "standard" if blocker is None else None}

    def _pending_source(self, run_id: str, session_id: str | None = None) -> dict[str, Any] | None:
        """Only the new incomplete-result path requires an accepted, audited source."""
        from .pending_draft_source import PendingSourceError, audit
        run = self.store.get_run(run_id)
        if (run.mode != RunMode.free_query or run.status not in {RunStatus.completed, RunStatus.inconclusive}
                or not run.result or (run.status == RunStatus.completed
                    and run.result.completeness.source_complete and run.result.completeness.business_complete
                    and not run.result.completeness.missing_evidence)):
            return None
        linked = self.store.get_free_query_session_by_run(run_id)
        if not session_id and linked:
            session_id = linked["session_id"]
        if not session_id:
            return None  # Unconfirmed legacy runs retain their strict old gate.
        session = self.store.get_free_query_session(session_id)
        item = self.store.get_free_query_iteration(session_id, session["current_iteration"])
        if (session.get("status") not in {"satisfied", "draft_created"}
                or item["run_id"] != run_id or self.store.active_free_query_feedback_request(session_id)):
            raise PendingSourceError("confirmed_source_required")
        with self.store._connect() as db:
            last_feedback = db.execute("SELECT status FROM free_query_feedback_requests WHERE session_id=? AND base_iteration=? ORDER BY created_at DESC,feedback_request_id DESC LIMIT 1",
                                       (session_id, session["current_iteration"])).fetchone()
        if last_feedback and last_feedback[0] not in {"completed", "iteration_created", "new_session_required"}:
            raise PendingSourceError("confirmed_source_required")
        execution_run = self._resolve_session_execution_run(session_id, item, allow_incomplete=True)
        plan = self._replay_plan(execution_run)
        if not plan or _contains_write_operation(plan):
            raise PendingSourceError("invalid_execution_plan")
        validate_execution(_manifest_from_run("free-query-validation", str(run.query or "SAP query"), plan, ""))
        return audit(self.settings, self.store, session, item, run, execution_run, plan)

    def _standard_source_eligibility(self, run_id: str, session_id: str | None = None) -> str | None:
        try:
            run = self.store.get_run(run_id)
            if run.mode != RunMode.free_query or run.status != RunStatus.completed:
                return "query_not_successful"
            if (not run.result or not run.result.completeness.source_complete
                    or not run.result.completeness.business_complete):
                return "incomplete_evidence"
            if not session_id:
                linked = self.store.get_free_query_session_by_run(run_id)
                session_id = linked["session_id"] if linked else None
            if session_id:
                session = self.store.get_free_query_session(session_id)
                item = self.store.get_free_query_iteration(session_id, session["current_iteration"])
                if item["run_id"] != run_id:
                    return "query_not_successful"
                if self.store.active_free_query_feedback_request(session_id):
                    return "query_not_successful"
                with self.store._connect() as db:
                    last_feedback = db.execute("SELECT status FROM free_query_feedback_requests WHERE session_id=? AND base_iteration=? ORDER BY created_at DESC,feedback_request_id DESC LIMIT 1", (session_id, session["current_iteration"])).fetchone()
                if last_feedback and last_feedback[0] not in {"completed", "iteration_created", "new_session_required"}:
                    return "query_not_successful"
                run = self._resolve_session_execution_run(session_id, item)
            plan = self._replay_plan(run)
            if not plan or _contains_write_operation(plan):
                return "invalid_execution_plan"
            validate_execution(_manifest_from_run("free-query-validation", str(run.query or "SAP query"), plan, ""))
        except (KeyError, DraftError, ManifestError, ValueError, TypeError):
            return "invalid_execution_plan"
        return None

    async def create_from_run(
        self,
        run_id: str,
        correction: str = "",
        *,
        origin: dict[str, Any] | None = None,
        execution_plan: dict[str, Any] | None = None,
        module: str | None = None,
    ) -> DraftRecord:
        context = self.history.protect(run_id=run_id) if self.history else nullcontext()
        with context:
            from .pending_draft_source import PendingSourceError
            try:
                review = self._pending_source(run_id)
            except PendingSourceError as exc:
                raise DraftError("The confirmed source cannot be converted safely.",
                                 code="free_query_source_ineligible", blocker=exc.code) from exc
            if review and not (origin or {}).get("free_query_session"):
                if origin or correction or execution_plan:
                    raise DraftError("Use the confirmed session to create an incomplete-result scaffold.",
                                     blocker="confirmed_source_required")
                return await self.create_from_session(review["source_session_id"], module=module)
            return await self._create_from_run_request(run_id, correction, origin=origin,
                execution_plan=execution_plan, module=module)

    async def _create_from_run_request(
        self, run_id: str, correction: str = "", *, origin: dict[str, Any] | None = None,
        execution_plan: dict[str, Any] | None = None, module: str | None = None,
    ) -> DraftRecord:
        key = _content_digest({"run_id": run_id, "correction": correction, "origin": origin or {}, "plan": execution_plan, "module": module})
        async with self._creation_locks.setdefault(key, asyncio.Lock()):
            background = self._background.get(asyncio.current_task())
            retry_at = None
            if background:
                previous = self.store.draft_creation_progress(key)
                retry = background[1]
                if retry is not None:
                    if (not previous or previous["status"] != "failed" or
                            retry != previous["draft_id"] + "@" + previous["updated_at"]):
                        raise DraftError("This attempt has changed.", code="draft_creation_changed")
                    retry_at = previous["updated_at"]
                elif previous and previous["status"] in ("failed", "creating"):
                    raise DraftError("Review the existing attempt.", code="draft_creation_changed")
            draft_id, claimed = self.store.reserve_draft_creation(key, f"draft_{uuid.uuid4().hex[:12]}")
            if not claimed:
                try:
                    return self.store.get_draft(draft_id)
                except KeyError as exc:
                    # Retry only a known failed attempt with no partial package.
                    # Unknown/in-flight work is never dispatched a second time.
                    if ((self.settings.draft_root / draft_id).exists()
                            or not self.store.retry_failed_draft_creation(key, draft_id, expected=retry_at)):
                        raise DraftError("Draft generation is already pending; retry the same request later.") from exc
            try:
                result = await self._create_from_run(run_id, correction, origin=origin,
                    execution_plan=execution_plan, module=module, draft_id=draft_id, creation_key=key)
                progress = self.store.draft_creation_progress(key)
                self.store.save_draft_creation_progress(key, draft_id, "generated",
                    {**progress["payload"], "phase": "awaiting_import"})
                return result
            except BaseException as exc:
                progress = self.store.draft_creation_progress(key)
                if progress:
                    code = ("draft_creation_cancelled" if isinstance(exc, asyncio.CancelledError)
                            else str(getattr(exc, "code", "draft_creation_failed")))
                    if not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code):
                        code = "draft_creation_failed"
                    self.store.save_draft_creation_progress(key, draft_id, "failed",
                        {**progress["payload"], "phase": "failed", "error_code": code})
                elif not (self.settings.draft_root / draft_id).exists():
                    self.store.release_draft_creation(key, draft_id)
                raise

    async def _create_from_run(
        self, run_id: str, correction: str, *, origin: dict[str, Any] | None,
        execution_plan: dict[str, Any] | None, module: str | None, draft_id: str, creation_key: str,
    ) -> DraftRecord:
        run = self.store.get_run(run_id)
        if run.mode != RunMode.free_query:
            raise DraftError("Only a free_query run can become an Agent draft.")
        blocker = self.source_eligibility(run_id)
        if blocker is not None:
            raise DraftError("Only a successful latest query with a validated plan can become an Agent draft.",
                             code="free_query_source_ineligible", blocker=blocker)
        review = self._pending_source(run_id)
        slug = f"free-query-{draft_id[-8:]}"
        draft_dir = (self.settings.draft_root / draft_id).resolve()
        if self.settings.draft_root.resolve() not in draft_dir.parents:
            raise DraftError("Draft path escaped the configured draft root.")
        query = str(run.query or "SAP free query")
        draft_plan = json.loads(json.dumps(execution_plan or self._replay_plan(run)))
        manifest = _manifest_from_run(slug, query, draft_plan, correction)
        manifest["module"] = module or infer_catalog_module(draft_plan)
        origin = json.loads(json.dumps(origin or {}))
        if review:
            from .pending_draft_source import digest
            if digest(draft_plan) != review["plan_digest"]:
                raise DraftError("The frozen source plan changed.", blocker="invalid_execution_plan")
            # This audit is derived from saved platform facts, never client origin.
            origin["pending_review"] = review
            manifest["authoring"]["source"] = "confirmed_incomplete_free_query"
            manifest["authoring"]["pendingReview"] = review
            manifest["summary"] = {"zh": "待完善只读草稿；来源证据不足，尚未试运行或正式验收。",
                                   "en": "Read-only scaffold with evidence gaps; trial and formal acceptance are not tested."}
            manifest["validation"] = {"verdict": "NOT_TESTED", "executable": False}
        if origin:
            if origin.get("workflow_draft_id") or origin.get("gap_id"):
                manifest.setdefault("authoring", {})["workflowGap"] = {
                    "workflowDraftId": origin.get("workflow_draft_id"),
                    "gapId": origin.get("gap_id"),
                }
            if isinstance(origin.get("free_query_session"), dict):
                manifest.setdefault("authoring", {})["freeQuerySession"] = json.loads(
                    json.dumps(origin["free_query_session"])
                )
        authored = {
            "content_zh": "只读 Agent 草稿。发布前必须复核业务语义、规则与证据完整性。",
            "content_en": "Read-only Agent draft. Review semantics, rules, and evidence completeness before publishing.",
            "rule_notes": ["Business owner must define deterministic completion criteria."],
        }
        # Publish a read-only creation projection before the first model await.
        # The real package/import still owns editing, readiness and acceptance.
        self.store.save_draft_creation_progress(creation_key, draft_id, "creating", {
            "source_run_id": run_id, "source_draft_id": draft_id,
            "agent_id": slug, "module": manifest["module"],
            "title": manifest["title"], "target_version": manifest["version"],
            "phase": "authoring",
        })
        background = self._background.get(asyncio.current_task())
        if background and not background[0].done():
            background[0].set_result(draft_id)
        author_draft = getattr(self.author, "author_draft", None)
        safe_skeleton = copy.deepcopy(authored)
        supports = getattr(self.author, "supports", None)
        # A verified final report already specifies its business facts. Neither a
        # new model turn nor inferred prose can supply a missing computation.
        from .query_conversion import analyze, install, scope_receipt
        authoring_supported = (not review and not scope_receipt(run)
                               and (not callable(supports) or bool(supports("author_draft"))))
        if not review and callable(author_draft) and authoring_supported and run.thread_id:
            try:
                pin = getattr(self.author, "pin", None)
                provider_id = run.runtime.provider_id if run.runtime else "codex"
                model_id = run.runtime.model if run.runtime else None
                context = pin(provider_id, model_id, getattr(run.runtime, "reasoning_effort", None) if run.runtime else None) if callable(pin) else nullcontext()
                if provider_id == "workbuddy":
                    context = self.author.pin_snapshot(run.runtime.model_dump(mode="json"))
                with context:
                    authored = await author_draft(
                        thread_id=run.thread_id,
                        query=query,
                        plan=draft_plan,
                        evidence=run.result.evidence,
                        completeness=run.result.completeness.model_dump(mode="json"),
                        correction=correction,
                    )
            except Exception as exc:
                code = getattr(exc, "code", "")
                detail = getattr(exc, "detail", None) or {}
                check = detail.get("last_output_check") if isinstance(detail, dict) else None
                if isinstance(check, dict) and check.get("schema_valid") is False:
                    code = "draft_output_schema_invalid"
                elif code not in {"workbuddy_structured_output_invalid", "workbuddy_structured_output_missing",
                                   "workbuddy_terminal_correction_stalled", "workbuddy_deadline_exceeded",
                                   "runtime_authentication_check_timeout", "runtime_authentication_check_required"}:
                    code = "draft_authoring_failed"
                raise DraftError("The runtime did not deliver a verified bilingual draft. No files were written.",
                                 code=code) from exc
        if authored.get("action") == "clarify":
            from .agent_feedback_context import clarification_state
            question = clarification_state({"question": authored.get("clarification"), "answer_mode": "text", "options": []},
                question=authored.get("clarification"), revision=1, turn=1,
                identifier="clarify_" + uuid.uuid4().hex[:20], target={})
            origin["pending_clarification"] = question
            authored = safe_skeleton
        from .runtime_harness import clarification_context
        origin["clarification_history"] = clarification_context(self.store, run_id)
        if review and self._pending_source(run_id) != review:
            raise DraftError("The accepted source changed before creation.", blocker="confirmed_source_required")
        from .converted_query import OPERATION
        info, recipe = await asyncio.to_thread(analyze, self.settings, self.store, run, draft_plan,
            incomplete=bool(review), clarification=bool(origin.get("pending_clarification")))
        if self.store.get_run(run_id).result != run.result:
            raise DraftError("The accepted report changed before creation.", blocker="confirmed_source_required")
        samples = {}
        if recipe or origin.get("free_query_session") or draft_plan.get("kind") == "sap_business_agents_harness":
            samples = _parameterize_manifest(manifest, draft_plan)
        recipe = install(manifest, info, recipe, inputs=samples)
        if recipe:
            origin["conversion_refs"] = [s["evidence_ref"] for s in info["dependencies"]]
            validate_execution(manifest)
            authored = {**authored, "rule_notes": [OPERATION],
                        **{"content_" + locale: "\n".join(
                            "- " + op for step in manifest["workflow"] for op in step["operations"][locale])
                           for locale in ("zh", "en")}}
        elif draft_plan.get("kind") == "sap_business_agents_harness":
            origin["conversion_gaps"] = info["gaps"]
        draft_dir.mkdir(parents=True, exist_ok=False)
        (draft_dir / "agent.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (draft_dir / "README.md").write_text(
            (_readme(slug, query, correction) if not review else
             f"# {query[:80]}\n\n待完善草稿 / Draft requiring completion\n\n"
             "用户确认不代表业务验收通过。来源、证据缺口和待办见 docs/pending-review.json。\n"
             "User confirmation is not PASS. Review provenance, gaps and todos in docs/pending-review.json.\n"
             "必须补齐业务输出和确定性规则，再执行试运行、正式验收与发布检查。\n"
             "Complete business output and deterministic rules; trial, acceptance and publication gates still apply.\n"), encoding="utf-8"
        )
        (draft_dir / "content.zh.md").write_text(
            f"# {manifest['title']['zh']}\n\n{authored['content_zh'].strip()}\n",
            encoding="utf-8",
        )
        (draft_dir / "content.en.md").write_text(
            f"# {manifest['title']['en']}\n\n{authored['content_en'].strip()}\n",
            encoding="utf-8",
        )
        fixture_dir = draft_dir / "fixtures"
        fixture_dir.mkdir()
        (fixture_dir / "validated-run.json").write_text(
            json.dumps(
                {
                    "source_run_id": run_id,
                    "query": run.query,
                    "plan": draft_plan,
                    "completeness": run.result.completeness.model_dump(),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        test_dir = draft_dir / "tests"
        test_dir.mkdir()
        (test_dir / "test_manifest_contract.py").write_text(
            """import json\nfrom pathlib import Path\n\n\ndef test_generated_manifest_is_read_only():\n    manifest = json.loads((Path(__file__).parents[1] / 'agent.json').read_text(encoding='utf-8'))\n    assert manifest['schemaVersion'] == 2\n    assert all(step.get('readOnly', True) for step in manifest['execution']['steps'])\n""",
            encoding="utf-8",
        )
        source_dir = draft_dir / "src"
        source_dir.mkdir()
        if recipe:
            (source_dir / "query-recipe.json").write_text(
                json.dumps(recipe, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        else:
            (source_dir / "rules.py").write_text(
                """\"\"\"Business-rule skeleton generated by Agent Factory.\n\nReplace this placeholder only with deterministic, reviewable rules.\n\"\"\"\n\n\ndef evaluate(evidence: dict) -> dict:\n    return {\n        \"status\": \"inconclusive\",\n        \"reason\": \"Business rule requires owner review.\",\n        \"evidence_count\": len(evidence),\n    }\n""",
                encoding="utf-8",
            )
        (source_dir / "rule-review-notes.json").write_text(
            json.dumps(authored["rule_notes"], ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        docs_dir = draft_dir / "docs"
        docs_dir.mkdir()
        if review:
            (docs_dir / "pending-review.json").write_text(json.dumps(review, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (docs_dir / "data-contract.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "input_schema": manifest["execution"]["inputSchema"],
                    "output_schema": manifest["execution"]["outputSchema"],
                    "conversion": info,
                    "recipe": recipe,
                    "evidence_sources": [
                        {
                            "step_id": step["id"],
                            "executor": step["executor"],
                            "read_only": step.get("readOnly", True),
                        }
                        for step in manifest["execution"]["steps"]
                        if step["executor"] != "rule"
                    ],
                    "completeness_policy": "Never infer source_complete=true without an explicit source assertion.",
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        if origin.get("gap_contract"):
            (docs_dir / "gap-contract.json").write_text(
                json.dumps(origin["gap_contract"], ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        if manifest.get("authoring", {}).get("parameterization"):
            _write_parameterized_files(draft_dir, manifest)
        draft = DraftRecord(
            draft_id=draft_id,
            run_id=run_id,
            status="generated",
            path=str(draft_dir),
            origin=origin,
            created_at=utc_now(),
        )
        self.store.save_draft(draft)
        return self.validate(draft_id)

    async def create_from_session(self, session_id: str, *, module: str | None = None,
                                  expected_iteration: int | None = None, expected_result_digest: str | None = None) -> DraftRecord:
        context = self.history.protect(session_id=session_id) if self.history else nullcontext()
        with context:
            async with self._creation_locks.setdefault(f"session:{session_id}", asyncio.Lock()):
                session = self.store.get_free_query_session(session_id)
                if ((expected_iteration is not None and expected_iteration != session.get("accepted_iteration"))
                        or (expected_result_digest is not None and expected_result_digest != session.get("accepted_result_digest"))):
                    raise DraftError("The confirmed result changed; review it again.", blocker="confirmed_source_required")
                return await self._create_from_session(session_id, module=module)

    async def _create_from_session(self, session_id: str, *, module: str | None) -> DraftRecord:
        session = self.store.get_free_query_session(session_id)
        if session.get("status") == "draft_created" and session.get("draft_id"):
            existing = self.store.get_draft(session["draft_id"])
            source = existing.origin.get("free_query_session") or {}
            if source.get("accepted_iteration") == session.get("accepted_iteration") and source.get("result_digest") == session.get("accepted_result_digest"):
                return existing
        if session.get("status") != "satisfied" or not session.get("accepted_iteration"):
            raise DraftError("The latest free-query result must be accepted before drafting an Agent.")
        if session["accepted_iteration"] != session["current_iteration"]:
            raise DraftError("Only the latest successful query can become an Agent draft.")
        iteration = self.store.get_free_query_iteration(
            session_id, int(session["accepted_iteration"])
        )
        if iteration.get("result_digest") != session.get("accepted_result_digest"):
            raise DraftError("The accepted free-query result digest no longer matches.")
        run = self.store.get_run(iteration["run_id"])
        blocker = self.source_eligibility(run.run_id, session_id)
        if blocker is not None:
            raise DraftError("Only a successful latest query with a validated execution plan can become an Agent draft.",
                             code="free_query_source_ineligible", blocker=blocker)
        if run.result is None:
            raise DraftError("The accepted free-query result is unavailable.")
        review = self._pending_source(run.run_id, session_id)
        execution_run = self._resolve_session_execution_run(session_id, iteration, allow_incomplete=bool(review))
        execution_plan = self._replay_plan(execution_run)
        feedback_history = [
            {
                "iteration": item["iteration"],
                "feedback_type": item.get("feedback_type"),
                "execution_action": item.get("execution_action"),
                "feedback": item.get("feedback"),
                "decision": item.get("decision"),
            }
            for item in self.store.list_free_query_iterations(session_id)
            if item.get("feedback")
        ]
        origin = {
            "free_query_session": {
                "source_session_id": session_id,
                "accepted_iteration": session["accepted_iteration"],
                "result_digest": session["accepted_result_digest"],
                "feedback_digest": _content_digest(feedback_history),
                "feedback_trace": [
                    {
                        "iteration": item["iteration"],
                        "feedback_type": item.get("feedback_type"),
                        "execution_action": item.get("execution_action"),
                    }
                    for item in feedback_history
                ],
                "plan_digest": _content_digest(execution_plan),
                "accepted_iteration_plan_digest": iteration.get("plan_digest"),
                "execution_source_run_id": execution_run.run_id,
                "runtime": ({k: (session.get("runtime") or {}).get(k) for k in
                             ("provider_id", "sdk_id", "version", "model", "configuration_digest")} if review else session.get("runtime")),
                "thread_id": None if review else session.get("thread_id"),
                "expectation_statuses": [
                    expectation.get("status")
                    for item in feedback_history
                    for expectation in (item.get("decision") or {}).get("candidate_expectations", [])
                ],
                "evidence_gaps": run.result.completeness.missing_evidence,
                "source_complete": run.result.completeness.source_complete,
                "business_complete": run.result.completeness.business_complete,
                "requires_parameterization_review": True,
            }
        }
        correction = "\n".join(
            f"Iteration {item['iteration']}: {item['feedback']}"
            for item in feedback_history
        )
        draft = await self.create_from_run(
            iteration["run_id"],
            correction,
            origin=origin,
            execution_plan=execution_plan,
            module=module,
        )
        draft = self.validate(draft.draft_id)
        # Do not overwrite a concurrently reopened or newly accepted session.
        # A process interruption leaves the creation reservation/package intact,
        # so retrying this same accepted source recovers rather than regenerates.
        with self.store._lock, self.store._connect() as db:
            bound = db.execute("UPDATE free_query_sessions SET status='draft_created',draft_id=?,updated_at=? "
                               "WHERE session_id=? AND status='satisfied' AND current_iteration=? "
                               "AND accepted_iteration=? AND accepted_result_digest=?",
                               (draft.draft_id, utc_now(), session_id, session["current_iteration"],
                                session["accepted_iteration"], session["accepted_result_digest"])).rowcount
        if not bound:
            current = self.store.get_free_query_session(session_id)
            if (current.get("draft_id") == draft.draft_id and current.get("status") == "draft_created"
                    and current.get("accepted_iteration") == session["accepted_iteration"]
                    and current.get("accepted_result_digest") == session["accepted_result_digest"]):
                return draft
            raise DraftError("The confirmed source changed while creating its draft; no new session binding was applied.",
                             blocker="confirmed_source_required")
        return draft

    def _resolve_session_execution_run(
        self, session_id: str, iteration: dict[str, Any], *, allow_incomplete: bool = False
    ) -> Any:
        """Follow presentation-only lineage to the latest real query run."""

        current = iteration
        visited: set[str] = set()
        while str(current.get("execution_action") or "") == "reinterpret":
            source_run_id = str(current.get("source_run_id") or "")
            if not source_run_id or source_run_id in visited:
                raise DraftError("The accepted result has invalid evidence-reuse lineage.")
            visited.add(source_run_id)
            source_iteration = self.store.get_free_query_iteration_by_run(source_run_id)
            if source_iteration is None or source_iteration.get("session_id") != session_id:
                raise DraftError("The accepted result references evidence outside its session.")
            current = source_iteration
        source_run = self.store.get_run(str(current.get("run_id") or ""))
        if (
            source_run.status not in ({RunStatus.completed, RunStatus.inconclusive} if allow_incomplete else {RunStatus.completed})
            or source_run.result is None
            or source_run.plan is None
        ):
            raise DraftError("The final SAP query plan is unavailable for Agent generation.")
        return source_run

    def _replay_plan(self, run: Any) -> dict[str, Any]:
        """Restore full validated requests from run-scoped harness call records."""

        plan = json.loads(json.dumps(run.plan or {}))
        if plan.get("kind") != "sap_business_agents_harness":
            return plan
        from .query_conversion import dependencies, safe_skill_input, scope_receipt
        required = dependencies(run)
        scoped = bool(required or scope_receipt(run).get("roles"))
        evidence_refs = {
            str(item.get("evidence_ref") or "")
            for item in (run.result.evidence if run.result else [])
            if isinstance(item, dict) and item.get("evidence_ref")
        }
        steps: list[dict[str, Any]] = []
        for call in self.store.list_harness_tool_calls(run.run_id):
            if call.get("status") != "completed":
                continue
            evidence_ref = str(call.get("evidence_ref") or "")
            if scoped and evidence_ref not in required:
                continue
            if (call.get("output") or {}).get("ok") is False:
                continue
            if not scoped and evidence_refs and evidence_ref not in evidence_refs:
                continue
            safe_input = call.get("safe_input")
            if not isinstance(safe_input, dict):
                continue
            if call.get("tool_name") == "sap_query_execute":
                query_plan = safe_input.get("plan")
                if not isinstance(query_plan, dict) or _contains_write_operation(query_plan):
                    continue
                steps.append(
                    {
                        "id": f"sap_query_{len(steps) + 1}",
                        "tool": "sap_read",
                        "plan": json.loads(json.dumps(query_plan)),
                        "source_evidence_ref": evidence_ref,
                    }
                )
            elif call.get("tool_name") == "sap_skill_execute":
                skill_id = str(safe_input.get("skill_id") or "")
                skill_input = safe_input.get("input")
                if skill_id and isinstance(skill_input, dict) and not _contains_write_operation(skill_input):
                    steps.append(
                        {
                            "id": f"skill_{len(steps) + 1}",
                            "tool": "skill",
                            "skill_id": skill_id,
                            "input": safe_skill_input(skill_input),
                            "source_evidence_ref": evidence_ref,
                        }
                    )
        if not steps:
            raise DraftError(
                "The accepted harness result has no replayable GET-only SAP or Skill plan."
            )
        return {
            "kind": "sap_business_agents_harness",
            "runtime": "deterministic_replay",
            "source_run_id": run.run_id,
            "steps": steps,
        }

    def _assert_not_imported(self, draft_id: str) -> None:
        imported = self.store.get_draft_import(draft_id)
        if imported:
            raise DraftError(f"Continue editing in Agent management: {imported['managed_draft_id']}")

    def validate(self, draft_id: str) -> DraftRecord:
        draft = self.store.get_draft(draft_id)
        path = Path(draft.path)
        issues: list[str] = []
        review_issues: list[str] = []
        try:
            manifest = json.loads((path / "agent.json").read_text(encoding="utf-8"))
            validate_execution(manifest, str(path / "agent.json"))
            if _contains_write_operation(manifest):
                issues.append("Draft contains a write-like SAP operation.")
            review_issues.extend(
                _gap_contract_issues(manifest, (draft.origin or {}).get("gap_contract"))
            )
            session_origin = (draft.origin or {}).get("free_query_session")
            if draft.origin.get("pending_review"):
                review_issues.append("Complete business output and deterministic rules, then run trial and formal acceptance; source confirmation grants no PASS.")
            review_issues.extend(item["message"] for item in draft.origin.get("conversion_gaps", []))
            if isinstance(session_origin, dict):
                if session_origin.get("requires_parameterization_review"):
                    review_issues.append(
                        "Free-query sample identifiers must be reviewed and mapped to Agent inputs."
                    )
                for gap in session_origin.get("evidence_gaps") or []:
                    review_issues.append(f"Accepted free-query evidence gap: {gap}.")
        except (OSError, json.JSONDecodeError, ManifestError) as exc:
            issues.append(str(exc))
        draft.status = "invalid" if issues else "needs_review" if review_issues else "validated"
        draft.validation = {
            "valid": not issues and not review_issues,
            "issues": [*issues, *review_issues],
            "review_required": bool(review_issues),
        }
        self.store.save_draft(draft)
        return draft

    def add_review_input(self, draft_id: str, review_input: str) -> DraftRecord:
        self._assert_not_imported(draft_id)
        draft = self.store.get_draft(draft_id)
        if draft.status == "applied":
            raise DraftError("An applied draft can no longer be revised in the isolation directory.")
        path = Path(draft.path)
        manifest_path = path / "agent.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        authoring = manifest.setdefault("authoring", {})
        authoring.setdefault("reviewInputs", []).append(review_input)
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        with (path / "review-notes.md").open("a", encoding="utf-8") as notes:
            notes.write(f"- {review_input}\n")
        draft.status = "generated"
        self.store.save_draft(draft)
        return self.validate(draft_id)

    def apply(self, draft_id: str) -> DraftRecord:
        self._assert_not_imported(draft_id)
        raise DraftError("agent_managed_publication_required: Publish through Agent management after confirming the technical ID and completing acceptance.")


def _manifest_from_run(
    slug: str, query: str, plan: dict[str, Any], correction: str
) -> dict[str, Any]:
    title = query[:80]
    plan_copy = json.loads(json.dumps(plan))
    execution_steps = _execution_steps_from_plan(plan_copy)
    return {
        "schemaVersion": 2,
        "slug": slug,
        "module": "Common",
        "title": {"zh": title, "en": title},
        "summary": {
            "zh": "由已验证的自由 SAP 查询生成的只读 Agent 草稿。",
            "en": "Read-only Agent draft generated from a validated free SAP query.",
        },
        "status": "Draft",
        "version": "0.1.0",
        "validation": {"verdict": "NOT_TESTED", "executable": False},
        "owner": "Unassigned",
        "tags": ["Generated draft", "Read-only"],
        "sapModules": ["Common"],
        "transactions": [],
        "tables": [str(plan.get("entity_set") or "SAP OData entity")],
        "systems": ["SAP S/4HANA"],
        "inputs": {"zh": ["原始自然语言查询"], "en": ["Original natural-language query"]},
        "outputs": {
            "zh": ["执行状态", "查询源完整性", "成功数据源数量"],
            "en": ["Execution status", "Query-source completeness", "Successful source count"],
        },
        "guardrails": {
            "zh": ["严格只读；发布前必须由业务与SAP负责人复核。"],
            "en": ["Strictly read-only; requires business and SAP review before publication."],
        },
        "workflow": [
            {
                "id": "execute-validated-plan",
                "title": {"zh": "执行已验证查询计划", "en": "Execute validated query plan"},
                "description": {
                    "zh": "通过已选择的 SAP 只读 Provider 验证并执行从成功自由查询保存的 GET-only 计划。",
                    "en": "Validate and execute the saved GET-only plan through the selected SAP read Provider.",
                },
                "tools": [
                    {
                        "name": "sap_read_execute_plan",
                        "kind": "SAP Read Provider",
                        "purpose": {"zh": "执行只读 SAP 查询。", "en": "Execute the read-only SAP query."},
                    }
                ],
                "executionStepIds": [step["id"] for step in execution_steps],
            },
            {
                "id": "validate-evidence",
                "title": {"zh": "验证证据完整性", "en": "Validate evidence completeness"},
                "description": {
                    "zh": "执行本地确定性完整性规则，不访问或修改 SAP。",
                    "en": "Run the local deterministic completeness rule without accessing or changing SAP.",
                },
                "tools": [
                    {
                        "name": "evidence_summary",
                        "kind": "Local deterministic rule",
                        "purpose": {"zh": "汇总证据完整性。", "en": "Summarize evidence completeness."},
                    }
                ],
                "executionStepIds": ["validate_evidence"],
            },
        ],
        "execution": {
            "mode": "deterministic",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "default": query,
                        "title": {"zh": "原始自然语言查询", "en": "Original natural-language query"},
                    }
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            "steps": [
                *execution_steps,
                {
                    "id": "validate_evidence",
                    "executor": "rule",
                    "operation": "evidence_summary",
                    "inputMapping": {
                        step["id"]: f"{{{{steps.{step['id']}.output}}}}"
                        for step in execution_steps
                    },
                },
            ],
            "outputSchema": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "title": {"zh": "执行状态", "en": "Execution status"}},
                    "source_complete": {"type": "boolean", "title": {"zh": "查询源完整性", "en": "Query-source completeness"}},
                    "successful_source_count": {"type": "integer", "title": {"zh": "成功数据源数量", "en": "Successful source count"}},
                },
                "required": ["status", "source_complete", "successful_source_count"],
                "additionalProperties": False,
            },
            "outputMapping": {
                "status": "{{steps.validate_evidence.output.status}}",
                "source_complete": "{{steps.validate_evidence.output.source_complete}}",
                "successful_source_count": "{{steps.validate_evidence.output.successful_source_count}}",
            },
            "acceptance": {
                "contractVersion": "1.0",
                "requiredAssessments": [],
                "comparisonMode": "business_semantic",
                "businessKeys": ["query"],
                "facts": ["status"],
                "metrics": ["successful_source_count"],
                "currencyAndUnitPolicy": "compare_only_when_same_or_conversion_validated",
                "requiredLimitations": ["source_completeness_not_overstated"],
            },
        },
        "authoring": {"source": "validated_free_query", "correction": correction},
    }


def _execution_steps_from_plan(plan: dict[str, Any]) -> list[dict[str, Any]]:
    if plan.get("kind") != "sap_business_agents_harness":
        return [
            {
                "id": "execute_plan",
                "executor": "sap_read",
                "operation": "execute_plan",
                "readOnly": True,
                "request": {"plan": plan},
            }
        ]
    execution_steps: list[dict[str, Any]] = []
    for index, step in enumerate(plan.get("steps") or [], start=1):
        step_id = str(step.get("id") or f"step_{index}")
        if step.get("tool") == "sap_read":
            execution_steps.append(
                {
                    "id": step_id,
                    "executor": "sap_read",
                    "operation": "execute_plan",
                    "readOnly": True,
                    "request": {"plan": step.get("plan")},
                }
            )
        elif step.get("tool") == "skill":
            execution_steps.append(
                {
                    "id": step_id,
                    "executor": "skill",
                    "operation": "execute",
                    "skillId": step.get("skill_id"),
                    "readOnly": True,
                    "request": step.get("input") or {},
                }
            )
    if not execution_steps:
        raise DraftError("The validated harness plan has no executable steps.")
    return execution_steps


def _parameterize_manifest(manifest: dict[str, Any], source_plan: dict[str, Any]) -> dict[str, Any]:
    """Remove discoverable sample keys from executable requests in a session draft.

    This is deliberately conservative. Literals whose business meaning cannot be
    identified remain visible to the reviewer and the draft stays needs_review.
    """

    execution = manifest.get("execution") or {}
    specs: dict[str, dict[str, Any]] = {}
    source_keys: dict[tuple[str, str], str] = {}
    samples: dict[str, Any] = {}
    for step in execution.get("steps") or []:
        request = step.get("request")
        if isinstance(request, dict):
            _parameterize_plan_filters(request, specs, source_keys, samples)
            if step.get("executor") == "skill":
                for field, sample in list(request.items()):
                    if (_is_parameterizable_sap_field(field) and isinstance(sample, (str, int))
                            and not isinstance(sample, bool) and sample != "" and not _is_template_value(sample)):
                        name = _parameter_name(field, "eq", sample, specs, source_keys)
                        samples[name] = sample
                        request[field] = "{{input." + name + "}}"
    # Only field-bound values become parameters. A global substring replacement
    # can corrupt service names, constants or version numbers for short samples.
    if specs:
        properties = {
            name: {
                key: value
                for key, value in spec.items()
                if key not in {"sample_hash", "source_field"}
            }
            for name, spec in specs.items()
        }
        execution["inputSchema"] = {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        }
        # Query scope and the grain of the displayed rows are separate contracts.
        manifest["inputs"] = {
            "zh": [str(spec["title"]["zh"]) for spec in specs.values()],
            "en": [str(spec["title"]["en"]) for spec in specs.values()],
        }
    authoring = manifest.setdefault("authoring", {})
    authoring["parameterization"] = {
        "status": "needs_review",
        "input_fields": list(specs),
        "source_plan_digest": _content_digest(source_plan),
        "sample_value_hashes": {
            name: spec["sample_hash"] for name, spec in specs.items()
        },
    }
    return samples


def _write_parameterized_files(path, manifest):
    execution = manifest["execution"]
    specs = execution["inputSchema"]["properties"]
    parameterization = manifest["authoring"]["parameterization"]
    fixture_path = path / "fixtures" / "validated-run.json"
    if fixture_path.is_file():
        fixture_path.write_text(
            json.dumps(
                {
                    "source": "accepted_free_query_iteration",
                    "parameterized_plan_digest": _content_digest(
                        [step.get("request") for step in execution.get("steps") or []]
                    ),
                    "sample_inputs": {
                        name: _fixture_placeholder(spec) for name, spec in specs.items()
                    },
                    "sample_value_hashes": parameterization["sample_value_hashes"],
                    "completeness_policy": (
                        "Missing evidence remains missing; fixture values are redacted."
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    contract_path = path / "docs" / "data-contract.json"
    if contract_path.is_file():
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
        contract["input_schema"] = execution.get("inputSchema")
        contract["sample_values_redacted"] = True
        contract_path.write_text(
            json.dumps(contract, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


def _parameterize_plan_filters(
    value: Any,
    specs: dict[str, dict[str, Any]],
    source_keys: dict[tuple[str, str], str],
    samples: dict[str, Any],
) -> None:
    if isinstance(value, dict):
        filters = value.get("filters")
        if isinstance(filters, list):
            for condition in filters:
                if not isinstance(condition, dict):
                    continue
                field = str(condition.get("field") or "").strip()
                if not _is_parameterizable_sap_field(field):
                    continue
                value_key = "value" if "value" in condition else "values" if "values" in condition else ""
                if not value_key:
                    continue
                sample = condition.get(value_key)
                if _is_template_value(sample) or sample is None:
                    continue
                name = _parameter_name(
                    field,
                    str(condition.get("operator") or "eq"),
                    sample,
                    specs,
                    source_keys,
                )
                condition[value_key] = f"{{{{input.{name}}}}}"
                samples[name] = sample
        for child in value.values():
            _parameterize_plan_filters(child, specs, source_keys, samples)
    elif isinstance(value, list):
        for child in value:
            _parameterize_plan_filters(child, specs, source_keys, samples)


def _parameter_name(
    field: str,
    operator: str,
    sample: Any,
    specs: dict[str, dict[str, Any]],
    source_keys: dict[tuple[str, str], str],
) -> str:
    sample_digest = _content_digest(sample)
    key = (field, sample_digest)
    if key in source_keys:
        return source_keys[key]
    base = re.sub(r"(?<!^)(?=[A-Z])", "_", field).lower()
    base = re.sub(r"[^a-z0-9_]+", "_", base).strip("_") or "sap_value"
    normalized_operator = operator.lower()
    if normalized_operator in {"ge", "gt"}:
        base += "_from"
    elif normalized_operator in {"le", "lt"}:
        base += "_to"
    name = base
    suffix = 2
    while name in specs:
        name = f"{base}_{suffix}"
        suffix += 1
    schema = _schema_for_sample(sample)
    schema["title"] = _localized_parameter_title(field)
    schema["source_field"] = field
    schema["sample_hash"] = sample_digest
    specs[name] = schema
    source_keys[key] = name
    return name


_PARAMETER_TITLES_ZH = {
    "accountingdocument": "财务凭证",
    "accountingdocumentitem": "财务凭证行项目",
    "companycode": "公司代码",
    "customer": "客户",
    "fiscalyear": "会计年度",
    "material": "物料",
    "plant": "工厂",
    "purchaseorder": "采购订单",
    "purchaseorderitem": "采购订单项目",
    "salesorder": "销售订单",
    "salesorderitem": "销售订单项目",
    "supplier": "供应商",
}


def _localized_parameter_title(field: str) -> dict[str, str]:
    normalized = re.sub(r"[^a-z0-9]+", "", field.lower())
    english = re.sub(r"(?<!^)(?=[A-Z])", " ", field).replace("_", " ").strip()
    english = english[:1].upper() + english[1:] if english else "Business field"
    return {
        "zh": _PARAMETER_TITLES_ZH.get(normalized, f"业务字段（{field}）"),
        "en": english,
    }


def _schema_for_sample(sample: Any) -> dict[str, Any]:
    if isinstance(sample, list):
        item = next((value for value in sample if value is not None), "")
        return {"type": "array", "minItems": 1, "items": _schema_for_sample(item)}
    if isinstance(sample, bool):
        return {"type": "boolean"}
    if isinstance(sample, int):
        return {"type": "integer"}
    if isinstance(sample, float):
        return {"type": "number"}
    schema: dict[str, Any] = {"type": "string", "minLength": 1}
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(sample)):
        schema["format"] = "date"
    return schema


def _fixture_placeholder(spec: dict[str, Any]) -> Any:
    value_type = spec.get("type")
    if value_type == "array":
        return ["<redacted>"]
    if value_type == "integer":
        return 1
    if value_type == "number":
        return 0
    if value_type == "boolean":
        return False
    return "<redacted>"


def _is_template_value(value: Any) -> bool:
    return isinstance(value, str) and "{{" in value and "}}" in value


def _is_parameterizable_sap_field(field: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", field.lower())
    if not normalized or any(
        token in normalized
        for token in ("status", "type", "category", "indicator", "flag")
    ):
        return False
    return any(
        token in normalized
        for token in (
            "order", "document", "material", "supplier", "customer", "companycode",
            "plant", "mrp", "date", "year", "period", "batch", "storagelocation",
            "invoice", "delivery", "organization", "costcenter", "workcenter", "wbs",
        )
    )


def _gap_contract_issues(manifest: dict[str, Any], gap_contract: Any) -> list[str]:
    if not isinstance(gap_contract, dict):
        return []
    execution = manifest.get("execution") or {}
    issues: list[str] = []
    if not (gap_contract.get("required_inputs") or gap_contract.get("required_outputs")):
        issues.append("Gap contract requires business-owner input and output definition review.")
    for label, contract_key, schema_key in (
        ("input", "required_inputs", "inputSchema"),
        ("output", "required_outputs", "outputSchema"),
    ):
        properties = ((execution.get(schema_key) or {}).get("properties") or {})
        for spec in gap_contract.get(contract_key) or []:
            if not isinstance(spec, dict):
                continue
            name = str(spec.get("name") or "")
            expected = str(spec.get("type") or "")
            actual = properties.get(name)
            if not isinstance(actual, dict):
                issues.append(f"Gap contract {label} port is not implemented: {name}.")
            elif expected and str(actual.get("type") or "") != expected:
                issues.append(
                    f"Gap contract {label} port type is unresolved: {name} expects {expected}."
                )
    return issues


def _contains_write_operation(value: Any) -> bool:
    write_terms = {"POST", "PATCH", "PUT", "DELETE", "POSTING", "UPDATE", "CREATE_DOCUMENT"}
    if isinstance(value, dict):
        return any(
            str(child).upper() in write_terms if key in {"http_method", "method", "operation"} else _contains_write_operation(child)
            for key, child in value.items()
        )
    if isinstance(value, list):
        return any(_contains_write_operation(child) for child in value)
    return False


def _readme(slug: str, query: str, correction: str) -> str:
    return f"""# {slug}\n\nGenerated from a validated free SAP query.\n\n- Query: {query}\n- User correction: {correction or 'None'}\n- Boundary: selected SAP Provider GET-only execution\n\nReview the business semantics, input schema, output contract, completeness requirements, and deterministic rules before publishing.\n"""


def _content_digest(value: Any) -> str:
    import hashlib

    payload = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()
