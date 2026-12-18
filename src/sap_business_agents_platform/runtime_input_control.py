"""Run-bound input controls, separate from model business terminals."""
from __future__ import annotations

import json
import re
import uuid

VERSION = 2
TOOLS = (
    {"name": "request_query_clarification", "description": "Pause for a missing business condition, ambiguous intent or material business definition. User answers are not SAP evidence or authorization. No external reads.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["question"],
                     "properties": {"question": {"type": "string", "minLength": 1, "maxLength": 2000}}}},
    {"name": "request_secure_receipt_reference", "description": "Pause to request a bank receipt reference through the protected UI. Never pass its value to this tool.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["question"],
                     "properties": {"question": {"type": "string", "minLength": 1, "maxLength": 2000}}}},
)
NAMES = frozenset(t["name"] for t in TOOLS)


def choice_groups(question):
    """Parse displayed labels, not prose, amounts or e.g. 'special stock O)'."""
    markers = list(re.finditer(r"(?:^|[；;：:。?？]\s*|(?<=\s))([A-Z])[)）.、]\s*", question, re.M))
    groups = []
    for i, marker in enumerate(markers):
        key = marker[1]
        if key == "A":
            groups.append({})
        if not groups:
            continue
        if key != chr(65 + len(groups[-1])):
            return []
        end = markers[i+1].start() if i+1 < len(markers) else None
        label = question[marker.end():end].strip(" \n；;。?？")
        if i+1 < len(markers) and markers[i+1][1] == "A":
            label = re.split(r"\n\s*\d+[.、)）]", label, maxsplit=1)[0].strip()
        if not label:
            return []
        groups[-1][key] = label
    return groups if groups and all(len(g) >= 2 for g in groups) else []


def bind_choices(question, answer):
    groups = choice_groups(question)
    value = answer.strip().upper()
    if len(groups) == 1 and value in groups[0]:
        keys = [value]
    elif groups and re.fullmatch(r"\d+\s*[:：]\s*[A-Z](?:\s*[;；,，]\s*\d+\s*[:：]\s*[A-Z])*", value):
        pairs = re.findall(r"(\d+)\s*[:：]\s*([A-Z])", value)
        if [i for i, _ in pairs] != [str(i+1) for i in range(len(groups))]:
            return []
        keys = [k for _, k in pairs]
    else:
        return []
    if not all(k in g for k, g in zip(keys, groups)):
        return []
    return [{"question_index": i, "key": k, "label": g[k]}
            for i, (k,g) in enumerate(zip(keys,groups), 1)]


class InputControlError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class InputPause(Exception):
    """A committed control event; never a fabricated native business result."""


def pending(store, run_id):
    item = store.get_harness_state(run_id).get("input_control") or {}
    return item if item.get("status") in {"pending", "waiting"} else None


def tools_for_task(tools, *, formal=False, version=2):
    return [tool for tool in tools if tool["name"] not in NAMES or
            version == VERSION and (not formal or tool["name"] == "request_query_clarification")]


def request(store, run_id, name, arguments):
    from jsonschema import Draft202012Validator
    from .models import utc_now
    tool = next(t for t in TOOLS if t["name"] == name)
    if list(Draft202012Validator(tool["inputSchema"]).iter_errors(arguments)):
        raise InputControlError("input_request_invalid")
    question = arguments["question"].strip()
    if not question:
        raise InputControlError("input_request_invalid")
    with store._lock, store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state_json FROM harness_state WHERE run_id=?", (run_id,)).fetchone()
        state = json.loads(row[0]) if row else {}
        run = db.execute("SELECT status,cancel_requested FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if state.get("terminal_protocol") != VERSION or not run or run[1] or run[0] in {"completed", "failed", "cancelled", "inconclusive"}:
            raise InputControlError("input_request_not_authorized")
        if state.get("submitted_report"):
            raise InputControlError("report_already_submitted")
        if name == "request_secure_receipt_reference" and state.get("acceptance_spec") is not None:
            raise InputControlError("acceptance_secure_input_unavailable")
        prior = state.get("input_control") or {}
        if prior.get("status") in {"pending", "waiting"}:
            if prior["tool"] != name or prior["question"] != question:
                raise InputControlError("input_request_conflict")
            return {"ok": True, "input_request_id": prior["id"], "control": "waiting_input"}
        if prior.get("status") == "consumed":
            prior["resolution"] = "needs_clarification"
            state.setdefault("clarification_history", []).append(dict(prior))
        item = {"id": "input_" + uuid.uuid4().hex, "tool": name, "question": question,
                "status": "pending", "created_at": utc_now(), "generation": int(prior.get("generation", 0)) + 1}
        state["input_control"] = item
        db.execute("UPDATE harness_state SET state_json=?,updated_at=? WHERE run_id=?",
                   (json.dumps(state, ensure_ascii=False), utc_now(), run_id))
    store.append_event(run_id, "input_request_committed", {"input_request_id": item["id"], "tool": name})
    return {"ok": True, "input_request_id": item["id"], "control": "waiting_input"}


def outcome(controller, run_id, context, turn_count, started):
    import time
    from .harness import HarnessOutcome, _evidence_sources_complete
    from .models import utc_now
    item = pending(controller.store, run_id)
    if not item:
        raise InputControlError("input_request_missing")
    if not context["cleanup_state"].get("complete"):
        controller.store.update_harness_state(run_id, {"cleanup_incomplete": True})
        raise InputControlError("runtime_cleanup_incomplete")
    item = {**item, "status": "waiting", "cleanup_confirmed_at": utc_now()}
    if controller.store.get_harness_state(run_id).get("acceptance_spec") is not None:
        item["status"] = "missing_input"
        controller.store.update_harness_state(run_id, {"input_control": item})
        calls, evidence = controller.broker.snapshot(run_id)
        return HarnessOutcome(status="inconclusive", stop_reason="capability_unavailable",
            thread_id=context.get("thread_id"), turn_count=turn_count,
            summary={"zh": item["question"], "en": item["question"]}, missing_evidence=["acceptance_input_missing"],
            business_complete=False, tool_calls=calls, evidence=evidence,
            elapsed_seconds=int(time.monotonic() - started))
    controller.store.update_harness_state(run_id, {"input_control": item})
    calls, evidence = controller.broker.snapshot(run_id)
    secure = item["tool"] == "request_secure_receipt_reference"
    return HarnessOutcome(status="waiting_input", stop_reason="waiting_input", thread_id=context.get("thread_id"),
        turn_count=turn_count, clarification_question=item["question"],
        input_kind="secure_business_reference" if secure else None,
        input_field="receipt_reference" if secure else None, source_complete=_evidence_sources_complete(evidence),
        business_complete=False, summary={"zh": item["question"], "en": item["question"]}, tool_calls=calls, evidence=evidence,
        elapsed_seconds=int(time.monotonic() - started))


def resume(store, run_id, *, request_id, value, sensitive, protector, disposition=None):
    """Consume request, save protected input and enqueue run state atomically."""
    from .models import utc_now
    from .runtime_clarification import explicitly_unknown
    if disposition == "defer" or request_id and not sensitive and explicitly_unknown(value or ""):
        return defer(store, run_id, request_id=request_id, value=value, sensitive=sensitive)
    prepared = None
    if sensitive:
        if set(sensitive) != {"receipt_reference"} or value:
            raise InputControlError("input_request_kind_mismatch")
        raw = sensitive["receipt_reference"].strip()
        if not raw:
            raise InputControlError("input_blank")
        ref, protected, descriptor = protector.create_secret_ref(
            run_id=run_id, field="receipt_reference", value=raw, domain="bank-receipt-reference")
        prepared = (ref, protected, descriptor)
    elif not value or not value.strip():
        raise InputControlError("input_blank")
    with store._lock, store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state_json FROM harness_state WHERE run_id=?", (run_id,)).fetchone()
        state = json.loads(row[0]) if row else {}
        item = state.get("input_control") or {}
        run = db.execute("SELECT status,cancel_requested,query,input_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if request_id is not None and item.get("id") != request_id:
            raise InputControlError("input_request_stale")
        if not run or run[0] != "waiting_input" or run[1] or item.get("status") != "waiting":
            raise InputControlError("input_request_consumed_or_closed")
        if bool(prepared) != (item["tool"] == "request_secure_receipt_reference"):
            raise InputControlError("input_request_kind_mismatch")
        public = json.loads(run[3])
        if prepared:
            ref, protected, descriptor = prepared
            db.execute("INSERT INTO run_secret_bindings(secret_ref,run_id,field_name,protected_value,hmac_json,created_at) VALUES (?,?,?,?,?,?) "
                       "ON CONFLICT(run_id,field_name) DO UPDATE SET secret_ref=excluded.secret_ref,protected_value=excluded.protected_value,hmac_json=excluded.hmac_json,created_at=excluded.created_at,deleted_at=NULL",
                       (ref, run_id, "receipt_reference", protected, json.dumps(descriptor), utc_now()))
            public["receipt_reference"] = {"provided": True, "secret_ref": ref, "hmac": descriptor}
            text = "A bank receipt reference was supplied through the protected input channel."
        else:
            text = value.strip()
            groups = choice_groups(item["question"])
            selected = bind_choices(item["question"], text)
            if len(groups) > 1 and not selected and re.fullmatch(r"[a-zA-Z]", text):
                raise InputControlError("input_choice_ambiguous")
            if selected:
                item["selections"] = selected
        from .runtime_query_clock import resume_wait, now
        resume_wait(state, now())
        item.update(status="consumed", consumed_at=utc_now(), resolution="processing",
                    answer=text, source_type="user_statement_not_evidence", run_id=run_id)
        state["input_control"] = item
        state["platform_clarification_question"] = None
        query = (run[2] or "") + "\nAdditional user information / 用户补充：" + text
        db.execute("UPDATE harness_state SET state_json=?,updated_at=? WHERE run_id=?",
                   (json.dumps(state, ensure_ascii=False), utc_now(), run_id))
        db.execute("UPDATE runs SET status='queued',query=?,input_json=?,error_json=NULL WHERE run_id=?",
                   (query, json.dumps(public, ensure_ascii=False), run_id))
    store.append_event(run_id, "input_request_consumed", {"input_request_id": item["id"]})
    return query


def defer(store, run_id, *, request_id, value, sensitive):
    """Stop a cleaned input pause, without resuming a worker or inventing a report."""
    from .models import utc_now
    from .runtime_query_clock import checked, now, timestamp
    if not request_id or sensitive:
        raise InputControlError("input_request_kind_mismatch")
    answer = (value or "").strip()
    with store._lock, store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state_json FROM harness_state WHERE run_id=?", (run_id,)).fetchone()
        state = json.loads(row[0]) if row else {}
        item = state.get("input_control") or {}
        run = db.execute("SELECT status,cancel_requested FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if item.get("id") != request_id:
            raise InputControlError("input_request_stale")
        if item.get("status") == "deferred" and run and run[0] == "inconclusive" and not run[1]:
            if item.get("answer") != answer:
                raise InputControlError("input_request_conflict")
            return None
        if not run or run[0] != "waiting_input" or run[1] or item.get("status") != "waiting":
            raise InputControlError("input_request_consumed_or_closed")
        if state.get("cleanup_incomplete") or state.get("acceptance_spec") is not None:
            raise InputControlError("input_request_not_authorized")
        clock = checked(state)
        if clock is not None:
            if clock["mode"] != "waiting":
                raise InputControlError("runtime_execution_clock_not_waiting")
            clock.update(mode="stopped", waiting_seconds=clock["waiting_seconds"] +
                         max(0, (now() - timestamp(clock["waiting_started_at"])).total_seconds()),
                         waiting_started_at=None, generation=clock["generation"] + 1)
        item.update(status="deferred", resolution="deferred", answer=answer, consumed_at=utc_now(),
                    source_type="user_statement_not_evidence", run_id=run_id)
        state["input_control"] = item
        db.execute("UPDATE harness_state SET state_json=?,updated_at=? WHERE run_id=?",
                   (json.dumps(state, ensure_ascii=False), utc_now(), run_id))
        error = {"code": "business_clarification_deferred", "message": item["question"],
                 "detail": {"input_request_id": request_id, "resolution": "deferred", "cleanup_complete": True}}
        from .models import RunProgress
        progress_row = db.execute("SELECT progress_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
        progress = RunProgress.model_validate(json.loads(progress_row[0]) if progress_row[0] else {})
        progress.state, progress.deadline_phase, progress.next_deadline_at = "inconclusive", "completed", None
        if clock is not None:
            progress.elapsed_seconds = int(clock["elapsed_seconds"])
        progress.updated_at = utc_now()
        db.execute("UPDATE runs SET status='inconclusive',completed_at=?,error_json=?,progress_json=? WHERE run_id=?",
                   (utc_now(), json.dumps(error, ensure_ascii=False), progress.model_dump_json(), run_id))
    store.append_event(run_id, "clarification_deferred", {"input_request_id": request_id})
    return None


def finish_answer(store, run_id, *, report_validated):
    """Record use of an answer only after the existing report checks succeeded.

    This is a task definition, not evidence completeness, classification proof,
    authorization or acceptance. Failure leaves the answer unconfirmed.
    """
    if not report_validated:
        return
    from .models import utc_now
    with store._lock, store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state_json FROM harness_state WHERE run_id=?", (run_id,)).fetchone()
        state = json.loads(row[0]) if row else {}
        item = state.get("input_control") or {}
        run = db.execute("SELECT cancel_requested FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if not run or run[0] or state.get("cleanup_incomplete") or item.get("status") != "consumed":
            return
        item.update(resolution="confirmed", confirmation_scope="this_run_definition_only")
        db.execute("UPDATE harness_state SET state_json=?,updated_at=? WHERE run_id=?",
                   (json.dumps(state, ensure_ascii=False), utc_now(), run_id))


def recover(store, run_id, *, cleanup_complete):
    """Recover a committed pause without replaying an interrupted model turn."""
    from .models import RunStatus, utc_now
    item = pending(store, run_id)
    if not item:
        return False
    if not cleanup_complete:
        store.update_harness_state(run_id, {"cleanup_incomplete": True})
        store.update_run(run_id, status=RunStatus.inconclusive, error_json={
            "code": "runtime_cleanup_incomplete", "message": "Input pause cleanup requires confirmation.",
            "detail": {"input_request_id": item["id"], "phase": "input_pause", "cleanup_complete": False}})
        return True
    formal = store.get_harness_state(run_id).get("acceptance_spec") is not None
    if not formal:
        from .runtime_query_clock import RunClock
        RunClock(store).transition(run_id, "pause")
    item = {**item, "status": "missing_input" if formal else "waiting", "cleanup_confirmed_at": utc_now()}
    secure = item["tool"] == "request_secure_receipt_reference"
    store.update_harness_state(run_id, {"input_control": item, "cleanup_incomplete": False})
    store.update_run(run_id, status=RunStatus.inconclusive if formal else RunStatus.waiting_input,
        error_json={"code": "acceptance_input_missing" if formal else "clarification_required",
            "message": item["question"], "detail": {"input_request_id": item["id"],
                **({"input_kind": "secure_business_reference", "field": "receipt_reference"} if secure else {})}})
    session = store.get_free_query_session_by_run(run_id)
    if session:
        store.update_free_query_session(session["session_id"], status="inconclusive" if formal else "waiting_input")
    store.append_event(run_id, "input_pause_recovered", {"input_request_id": item["id"], "cleanup_complete": True})
    return True
