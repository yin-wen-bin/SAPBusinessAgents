"""Revision-bound trial reviews carried by the existing draft feedback queue."""
from __future__ import annotations

import asyncio
import copy
import json
import re
import time

from . import trial_review as review
from .acceptance import canonical_hash
from .agent_feedback_context import safe_context
from .models import AgentFeedbackRequest, TERMINAL_STATUSES, utc_now
from .security import sensitive_input_properties


def reject(service, code):
    return service._authoring_error("The saved trial review cannot continue.", code)


def converted_read_coverage(result):
    """Summarize only bound SAP page facts. Never include request paths, filters or row contents."""
    from .deterministic_evidence import owned_reads

    def count(value):
        return value if type(value) is int and value >= 0 else None

    def flag(value):
        return value if type(value) is bool else None

    reads = owned_reads(result["evidence"], run_id=result["run_id"])
    summaries = []
    for ref, raw in reads.items():
        page = raw.get("pagination") or raw["data"].get("pagination") or {}
        known = flag(page.get("total_count_known"))
        requests = []
        for step in (raw.get("step_results") or {}).values():
            for request in step.get("requests") or []:
                if isinstance(request, dict):
                    requests.append({"http_status": count(request.get("http_status")),
                                     "returned_rows": count(request.get("returned_rows"))})
        summaries.append({
            "evidence_ref": ref,
            "row_count": len(raw["data"]["results"]),
            "total_count_known": known,
            "total_count": count(page.get("total_count")) if known else None,
            "has_next": flag(page.get("has_next")),
            "source_truncated": flag(raw.get("source_truncated")),
            "source_complete": flag(raw.get("source_complete")),
            "requests": requests,
        })
    return summaries


def attach_read_coverage(public, report, result):
    # Previous trials keep their original projection, digest and certificate.
    if "converted_read_coverage" not in report:
        return
    coverage = converted_read_coverage(result)
    if canonical_hash(coverage) != canonical_hash(report["converted_read_coverage"]):
        raise ValueError("trial_review_stale")
    if not public.get("projection_limited"):
        public["converted_read_coverage"] = coverage


def load(service, draft, package, run_id, version=review.INPUT_VERSION):
    try:
        attempt = service.store.get_agent_validation_attempt(draft["draft_id"], run_id)
        material = review.definition_material(draft, package, version)
        definition = review.public_definition(material, version)
        bound = review.binding(draft, package, attempt, version, definition=definition)
        run = service.store.get_run(run_id)
        if (package["manifest"].get("authoring") or {}).get("conversion"):
            from .acceptance_contract import readiness, result_payload
            checked = readiness(package["manifest"], draft["revision"], result=result_payload(run.result))
            if checked["status"] != "ready":
                raise reject(service, "agent_acceptance_contract_not_ready")
        frozen = service.store.get_agent_run_snapshot(run_id)
        if (run.mode != "agent" or run.agent_id != draft["agent_id"] or run.status not in TERMINAL_STATUSES
                or str(run.status) != attempt["report"]["status"]
                or frozen["validation_draft_id"] != draft["draft_id"] or frozen["validation_revision"] != draft["revision"]
                or review.agent_execution_digest(frozen["manifest"], frozen.get("rules_source")) != bound["execution_digest"]):
            raise ValueError("trial_review_stale")
        execution = package["manifest"]["execution"]
        public = review.projection(run, attempt["report"], sensitive_input_properties(execution["inputSchema"]),
                                   version=version, output_schema=execution["outputSchema"])
        if version != 1 and review.material_hidden(material, definition):
            public["projection_limited"] = True
        if (package["manifest"].get("authoring") or {}).get("conversion"):
            attach_read_coverage(public, attempt["report"], result_payload(run.result))
        bound["output_digest"] = canonical_hash(public)
        bound["input_digest"] = canonical_hash(run.input)
        return bound, attempt["report"], public, run
    except RecursionError as exc:
        raise reject(service, "trial_review_output_not_fully_visible") from exc
    except (ValueError, KeyError) as exc:
        raise reject(service, "trial_review_stale") from exc


def history(turns, version=review.INPUT_VERSION):
    rows = [{"turn": t["turn"], "action": t["decision"].get("review_action"), "excluded_gap": t["decision"].get("excluded_gap"),
             "user_message": safe_context(t.get("user_message")) if version == 1 else t.get("user_message"),
             "state": (t["decision"].get("review") or {}).get("state"),
             "summary": (t["decision"].get("review") or {}).get("summary"),
             "dispositions": (t["decision"].get("review") or {}).get("dispositions", [])} for t in turns]
    if version == 1:
        return rows
    result = []
    for row in rows:
        visible = review.public_definition(row)
        if review.material_hidden(row, visible):
            visible["review_material_limited"] = True
        result.append(visible)
    return result


def context_turns(turns, current, bound):
    # Only completed previous turns may resolve questions. Reconstruct the current
    # user's input as it existed before the reviewer answered, also during verification.
    eligible = [t for t in turns if t["turn"] < current["turn"] and t["status"] == "completed"]
    chain = current["decision"].get("review_chain")
    if chain:
        eligible = [t for t in eligible if t["decision"].get("review_chain") == chain]
    prior = [t for t in eligible if t["decision"].get("review_binding") == bound]
    history_of_origin = []
    origin = current["decision"].get("review_origin")
    parent = next((t for t in eligible if t["turn"] == origin), None)
    if parent:
        history_of_origin = [t for t in eligible if t["turn"] <= origin and
                             t["decision"].get("review_binding") == parent["decision"]["review_binding"]]
    prior.append({**current, "decision": {**current["decision"], "review": None}})
    return prior, history(history_of_origin + prior, bound.get("review_input_version", 1))


def view(draft, package, turns, acceptance):
    if not review.applies(package["manifest"]):
        return None
    trial = (draft.get("metadata") or {}).get("trial") or {}
    run_id = draft.get("validation_run_id")
    latest = review.latest(turns, run_id, draft["revision"])
    value = {"mode": review.MODE, "revision": draft["revision"], "run_id": run_id,
             "trial_digest": trial.get("report_digest") if trial.get("run_id") == run_id else None,
             "trial_verdict": trial.get("verdict"), "gaps": trial.get("missing_evidence") or [],
             "state": "ready" if trial.get("report_digest") else "trial_required"}
    if latest:
        decision = latest["decision"]
        result = decision.get("review") or {}
        try:
            reviewer = review.saved_reviewer(decision)
        except (TypeError, ValueError):
            reviewer = {}
        if reviewer:
            value.update(mode=decision.get("review_mode", review.LEGACY_MODE),
                         provider_id=reviewer["provider_id"], model=reviewer["model"])
        value.update({k: result[k] for k in ("summary", "state", "blockers", "dispositions", "changes", "scope", "save_only") if k in result},
                     turn=latest["turn"], request_id=latest.get("request_id"), operation_status=latest["status"])
        if latest["status"] != "completed":
            value["state"] = latest["status"]
            value["error_code"] = decision.get("error_code")
            if decision.get("context_diagnostic"):
                from .agent_feedback_context import public_context_diagnostic
                diag = public_context_diagnostic(value["error_code"], decision["context_diagnostic"])
                if diag:
                    value["context_diagnostic"] = diag
        elif value["state"] == "passed" and acceptance.get("acceptanceMode") != value["mode"]:
            value.update(state="needs_review", error_code="trial_review_stale")
            value.pop("summary", None)
    else:
        applied = next((t for t in reversed(turns) if t["result_revision"] == draft["revision"] and
                        t["decision"].get("review_action") == "apply"), None)
        if applied:
            error = applied["decision"].get("recheck_error") or applied["decision"].get("error_code")
            if error:
                value["error_code"] = error
    return value


def effective_certificate(service, draft, package):
    if not service.store.has_current_trial_review(draft["draft_id"], draft.get("validation_run_id"), draft["revision"]):
        return None
    turns = service.store.list_agent_conversation_turns(draft["draft_id"])
    latest = review.latest(turns, draft.get("validation_run_id"), draft["revision"])
    if not latest or (latest["decision"].get("review") or {}).get("state") != "passed":
        return None
    try:
        version = latest["decision"]["review_binding"].get("review_input_version", 1)
        bound, report, public, _ = load(service, draft, package, draft["validation_run_id"], version)
        prior, dialogue = context_turns(turns, latest, bound)
        if (latest["decision"].get("review_history_digest") != canonical_hash(dialogue)
                or any(t.get("review_material_limited") for t in dialogue)
                or review.blockers(package, report, public, latest["decision"]["review"], prior)):
            return None
    except (ValueError, KeyError, TypeError, RuntimeError):
        return None
    return review.certificate(latest, bound)


def admit(service, draft, payload, turns, fingerprint, *, origin=None):
    service.require_technical_identity(draft)
    revision, draft_id = draft["revision"], draft["draft_id"]
    package = service.store.get_agent_authoring_revision(draft_id, revision)["package"]
    if not review.applies(package["manifest"]):
        raise reject(service, "trial_review_not_applicable")
    last = review.latest(turns, payload.run_id, revision)
    action = payload.review_action
    prior_version = (last["decision"]["review_binding"].get("review_input_version", 1) if last else review.INPUT_VERSION)
    version = review.INPUT_VERSION if action == "start" else prior_version
    bound, _, public, _ = load(service, draft, package, payload.run_id, version)
    if payload.review_gap and payload.review_gap not in public["gaps"]:
        raise reject(service, "trial_review_stale")
    if payload.base_revision != revision or payload.trial_digest != bound["trial_digest"]:
        raise reject(service, "trial_review_stale")
    if action == "start":
        if last and last["status"] not in {"failed", "cancelled", "interrupted", "needs_review"}:
            historical = bound if version == prior_version else load(service, draft, package, payload.run_id, prior_version)[0]
            stale_pass = last["decision"].get("review", {}).get("state") == "passed" and not effective_certificate(service, draft, package)
            if not stale_pass and last["decision"].get("review_binding") == historical:
                raise reject(service, "trial_review_already_started")
    elif (not last or last["turn"] != payload.review_turn or last["status"] != "completed"
          or last["decision"].get("review_binding") != bound
          or last["decision"].get("review", {}).get("state") not in
          ({"proposal"} if action in {"apply", "save"} else {"question", "needs_evidence", "proposal"})):
        raise reject(service, "trial_review_stale")
    try:
        predecessor = last if action != "start" else None
        if origin is not None:
            predecessor = next((t for t in turns if t["turn"] == origin and t["status"] == "completed" and
                                t["decision"].get("review_action") == "apply" and
                                t["decision"].get("new_run_id") == payload.run_id), None)
            if not predecessor:
                raise ValueError("trial_review_stale")
        if predecessor:
            prev = predecessor["decision"]
            mode = prev.get("review_mode", review.LEGACY_MODE)
            snapshot = review.saved_reviewer(prev)
            verify_reviewer(service, snapshot, mode)
        else:
            mode = review.MODE
            select = getattr(service.runtime, "trial_review_snapshot", service.runtime.snapshot)
            snapshot = review.validate_reviewer(select(), mode)
    except Exception as exc:
        code = getattr(exc, "code", None)
        if not code and isinstance(exc, ValueError) and str(exc) in {
                "trial_review_stale", "trial_review_runtime_changed", "workbuddy_model_identity_unknown",
                "workbuddy_model_alias_not_allowed"}:
            code = str(exc)
        raise reject(service, code or "trial_review_runtime_required") from exc
    turn = {"draft_id": draft_id, "kind": "feedback", "parent_turn": payload.base_turn or None,
            "user_message": payload.feedback, "base_revision": revision, "result_revision": None, "diff": [],
            "request_id": payload.request_id, "input_hash": fingerprint, "created_at": utc_now(),
            "decision": {"intent": review.INTENT, "review_binding": bound, "review_action": action,
                         "excluded_gap": payload.review_gap,
                         "review_parent": payload.review_turn, "review_origin": origin or (
                             predecessor["decision"].get("review_origin") if predecessor else None),
                         **({"review_mode": mode, "reviewer_digest": canonical_hash(snapshot),
                             "review_chain": (predecessor["decision"]["review_chain"] if predecessor
                                              else payload.request_id)} if mode == review.MODE else {}),
                         "runtime_snapshot": snapshot, "locale": payload.locale,
                         "execution": {"timeout_seconds": float(service.feedback_timeout_seconds), "elapsed_seconds": 0}}}
    try:
        record = service.store.create_agent_feedback_turn(draft_id, item=turn, base_turn=payload.base_turn,
                                                         input_hash=fingerprint, enqueue_if_busy=False)
    except ValueError as exc:
        raise reject(service, str(exc)) from exc
    if not record["reused"]:
        service.store.append_agent_conversation_event(draft_id, "turn_queued", {"status": record["status"]}, record["turn"])
        service._start_feedback_task(draft_id, turn, payload, record["task_id"])
    return {"draft_id": draft_id, "base_revision": revision, **{k: record[k] for k in ("turn", "task_id", "status")}}


def verify_reviewer(service, snapshot, mode):
    # The SDK registry rechecks current eligibility for the *saved* account,
    # model and environment. Its observation timestamp, default revision and
    # selection-source label can legitimately change; never use it to rebind.
    current = review.validate_reviewer(service.runtime.snapshot_for_binding(copy.deepcopy(snapshot)), mode)
    keys = ("provider_id", "model", "reasoning_effort", "version", "cli_version", "model_check_digest",
            "environment_digest", "sdk_fingerprint", "service_site", "service_site_digest",
            "authentication_binding_revision")
    if any(current.get(key) != snapshot.get(key) for key in keys):
        raise ValueError("trial_review_runtime_changed")


async def evaluate(service, draft, package, turn, operation_id, bound, report, public, turns):
    decision = turn["decision"]
    snapshot = decision["runtime_snapshot"]
    prior, dialogue = context_turns(turns, turn, bound)
    decision["review_history_digest"] = canonical_hash(dialogue)
    definition = review.review_definition(draft, package, bound.get("review_input_version", 1))
    with service.runtime.pin_snapshot(snapshot):
        out = await service._await_feedback_runtime(service.runtime.review_agent_feedback(
            feedback=safe_context(turn["user_message"]), locale=decision["locale"], package=definition,
            history=dialogue, thread_id=None, operation_id=operation_id, intent=review.INTENT, feedback_context=public),
            draft_id=draft["draft_id"], operation_id=operation_id, timeout=float(service.feedback_timeout_seconds))
    # The shared driver decodes its strict schema. Independently validate injected adapters too.
    out = review.decode({"state": out["state"], "summary": out["summary"], "dispositions": out["dispositions"],
                         "edits_json": json.dumps(out["edits"], ensure_ascii=False) if out.get("edits") else ""})
    state = out["state"]
    result = {"state": state, "summary": out["summary"], "dispositions": out["dispositions"], "blockers": [], "scope": public["scope"]}
    if state == "passed":
        result["blockers"] = review.blockers(package, report, public, out, prior)
        if any(t.get("review_material_limited") for t in dialogue):
            result["blockers"].append("trial_review_output_not_fully_visible")
        if decision["review_action"] == "answer":
            from .runtime_clarification import explicitly_unknown
            if explicitly_unknown(turn.get("user_message") or ""):
                result["blockers"].append("trial_review_answer_unresolved")
        if result["blockers"]:
            result.update(state="needs_evidence", summary={
                "zh": "结论：本次试运行还不能确认结果符合草稿中约定的业务要求。\n"
                      "下一步：查看尚未确认的事项，再针对具体问题核对记录或明确业务口径。",
                "en": "Conclusion: This trial does not yet show that the result meets the agreed business requirements.\n"
                      "Next step: Review the open issues and check the relevant records or clarify the business definition.",
            })
    elif state == "proposal":
        private = (draft.get("metadata") or {}).get("private_source_files") or []
        try:
            _, diff = review.proposal(package, out["edits"], private)
        except ValueError as exc:
            if str(exc) != "trial_review_scope_change":
                raise
            _, diff = review.proposal(package, out["edits"], private, draft_only=True)
            result["save_only"] = True
        changes = [{k: x.get(k) for k in ("path", "change", "before", "after", "before_exists", "after_exists")} for x in diff]
        if review.public_definition(changes) != changes:
            raise reject(service, "trial_review_private_diff")
        result["changes"] = changes
        decision["proposed_edits"] = out["edits"]  # private; never accept the proposal back from the browser
    return result


async def execute(service, draft_id, turn, operation_id):
    d = turn["decision"]
    rev, started, status = turn["base_revision"], time.monotonic(), "failed"
    handed_off = False
    try:
        service._assert_operation(draft_id, operation_id, rev)
        turn["status"] = "running"
        d["execution"]["started_at"] = utc_now()
        service.store.save_agent_conversation_turn(turn)
        draft = service.store.get_agent_authoring_draft(draft_id)
        package = service.store.get_agent_authoring_revision(draft_id, rev)["package"]
        version = d["review_binding"].get("review_input_version", 1)
        bound, report, public, run = load(service, draft, package, d["review_binding"]["run_id"], version)
        if bound != d["review_binding"]:
            raise reject(service, "trial_review_stale")
        verify_reviewer(service, review.saved_reviewer(d), d.get("review_mode", review.LEGACY_MODE))
        turns = service.store.list_agent_conversation_turns(draft_id)
        # Old receipts always verify against their original serialization. A
        # live continuation may use v1 only if its material is still complete;
        # otherwise fail this turn and allow an explicit new v2 review.
        if version == 1:
            fresh, _, complete, _ = load(service, draft, package, bound["run_id"])
            _, dialogue = context_turns(turns, turn, bound)
            if (fresh["definition_digest"] != bound["definition_digest"] or complete != public
                    or complete["projection_limited"] or review.public_definition(dialogue) != dialogue):
                raise reject(service, "trial_review_output_not_fully_visible")
        if d["review_action"] in {"apply", "save"}:
            save_only = d["review_action"] == "save"
            parent = next(t for t in turns if t["turn"] == d["review_parent"])
            candidate, _ = review.proposal(package, parent["decision"]["proposed_edits"],
                                           (draft.get("metadata") or {}).get("private_source_files") or [], draft_only=save_only)
            schema = package["manifest"]["execution"]["inputSchema"]
            sensitive = set(sensitive_input_properties(schema)) & set(run.input)
            hydrated = service.coordinator._hydrate_sensitive_inputs(run.run_id, run.input, schema) if sensitive and not save_only else run.input
            # Same normalized inputs (including resolved defaults), never client-submitted scope.
            applied = service._apply_package(draft_id, rev, candidate, kind="feedback", operation_id=operation_id,
                                             record_turn=False, safe_runtime=not save_only)
            if applied["revision"] != rev + 1:
                raise reject(service, "trial_review_empty_proposal")
            turn.update(result_revision=rev + 1)
            d["review"] = {"state": "applied", "summary": parent["decision"]["review"]["summary"]}
            if save_only:
                status, handed_off = "completed", True
                turn.update(status=status, completed_at=utc_now())
                service.store.save_agent_conversation_turn(turn)
                service._finish_operation(draft_id, operation_id)
                return
            d["trial_request_id"] = "review-trial:" + operation_id
            service.store.save_agent_conversation_turn(turn)
            service._finish_operation(draft_id, operation_id)
            handed_off = True
            trial = await service.live_validate(draft_id, expected_revision=rev + 1,
                input_value={k: v for k, v in hydrated.items() if k not in sensitive},
                sensitive_inputs={k: hydrated[k] for k in sensitive}, request_id=d["trial_request_id"])
            d["new_run_id"] = trial["run_id"]
        else:
            result = await evaluate(service, draft, package, turn, operation_id, bound, report, public, turns)
            service._assert_operation(draft_id, operation_id, rev)
            rebound, *_ = load(service, service.store.get_agent_authoring_draft(draft_id), package, bound["run_id"], version)
            if rebound != bound:
                raise reject(service, "trial_review_stale")
            d.update(review=result, summary=result["summary"], assistant_message=result["summary"])
            turn["result_revision"] = rev
        status = "completed"
    except asyncio.CancelledError:
        status, d["error_code"] = "cancelled", "agent_feedback_cancelled"
    except Exception as exc:
        code = getattr(exc, "code", None) or (str(exc) if isinstance(exc, ValueError) else None)
        d["error_code"] = code if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{1,99}", code) else service._feedback_error_code(exc)
        if (getattr(exc, "detail", None) or {}).get("cleanup_failure_code"):
            d["error_code"] = "runtime_cleanup_incomplete"
        elif d["error_code"] != "runtime_cleanup_incomplete":
            from .draft_prompt_material import context_failure
            failure = context_failure(exc)
            if failure:
                d["error_code"], d["context_diagnostic"] = failure
    finally:
        turn.update(status=status, completed_at=utc_now())
        d["execution"].update(completed_at=turn["completed_at"], elapsed_seconds=time.monotonic() - started)
        if status == "completed" and not handed_off:
            if not service.store.finish_trial_review_turn(turn, operation_id):
                turn.update(status="cancelled")
                d["error_code"] = "trial_review_stale"
                d.pop("review", None)
                service.store.save_agent_conversation_turn(turn)
        else:
            service.store.save_agent_conversation_turn(turn)
        if not handed_off and d.get("error_code") not in {"runtime_cleanup_incomplete", "agent_feedback_cleanup_failed"}:
            service._finish_operation(draft_id, operation_id, turn["status"])
        service.store.append_agent_conversation_event(draft_id, "turn_finished", {"status": turn["status"],
            "result_revision": turn.get("result_revision"), "error_code": d.get("error_code")}, turn["turn"])
        service.store.pause_agent_feedback_queue(draft_id)
    if handed_off and d.get("new_run_id"):
        schedule_recheck(service, turn)


def schedule_recheck(service, turn):
    run_id = turn["decision"]["new_run_id"]
    if run_id in service._review_rechecks:
        return
    task = asyncio.create_task(recheck(service, turn))
    service._review_rechecks[run_id] = task
    task.add_done_callback(lambda _: service._review_rechecks.pop(run_id, None))


async def recheck(service, turn):
    """Only an explicit apply can schedule this handoff. GET never dispatches a model."""
    draft_id, rev, run_id = turn["draft_id"], turn["result_revision"], turn["decision"]["new_run_id"]
    try:
        while True:
            draft = service.store.get_agent_authoring_draft(draft_id)
            if draft["revision"] != rev or draft.get("validation_run_id") != run_id:
                return
            if service.store.get_run(run_id).status in TERMINAL_STATUSES:
                break
            await asyncio.sleep(1)
        service.validation_report(draft_id)
        attempt = service.store.get_agent_validation_attempt(draft_id, run_id)
        turns = service.store.list_agent_conversation_turns(draft_id)
        if review.latest(turns, run_id, rev):
            return
        if attempt["report"]["status"] not in {"completed", "inconclusive"}:
            service.store.note_blocked_trial_recheck(turn, run_id, "trial_review_invalid_trial")
            return
        payload = AgentFeedbackRequest(baseRevision=rev, baseTurn=turns[-1]["turn"], feedback="Review the confirmed revision.",
            intent=review.INTENT, reviewAction="start", runId=run_id, trialDigest=attempt["report_digest"],
            requestId="review-result:" + run_id, locale=turn["decision"]["locale"])
        draft = service.store.get_agent_authoring_draft(draft_id)
        admit(service, draft, payload, turns, canonical_hash(payload.model_dump()), origin=turn["turn"])
    except (RuntimeError, ValueError, KeyError) as exc:
        # Do not replay the model, edit or trial on an uncertain handoff.
        code = getattr(exc, "code", None) or "trial_review_stale"
        service.store.note_blocked_trial_recheck(turn, run_id, code)
        service.store.append_agent_conversation_event(draft_id, "trial_review_recheck_blocked",
            {"run_id": run_id, "code": code}, turn["turn"])


def resume(service):
    for turn in service.store.pending_confirmed_trial_reviews():
        schedule_recheck(service, turn)
