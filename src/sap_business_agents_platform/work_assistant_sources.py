"""Read-only provenance. Only persisted object relations can grant access to a source run."""
from __future__ import annotations

import json
import re

from .agent_feedback_context import safe_context


def capabilities(state, args):
    """Describe approved contracts only; do not probe a provider, start a skill or open a connection."""
    scope = args.get("kind")
    if scope is None:
        rows, unavailable = [], []
        for kind in ("skill", "plugin"):
            try:
                rows.extend(capabilities(state, {**args, "kind":kind})["contracts"])
            except ValueError as exc:
                if str(exc) == "work_capability_registry_unavailable":
                    unavailable.append(kind)
                elif str(exc) != "work_capability_not_approved_or_missing":
                    raise
        if len(unavailable) == 2:
            raise ValueError("work_capability_registry_unavailable")
        if not rows and args.get("id"):
            raise ValueError("work_capability_not_approved_or_missing")
        return {"contracts":rows, "unavailable":unavailable, "execution":"discovery only"}
    if scope not in ("plugin","skill"):
        raise ValueError("work_capability_kind_invalid")
    registry = getattr(state,"skills" if scope=="skill" else "plugin_manager",None)
    if not registry:
        raise ValueError("work_capability_registry_unavailable")
    key, query = args.get("id"), args.get("query","")
    if not isinstance(query,str) or len(query)>160 or (key is not None and not isinstance(key,str)):
        raise ValueError("work_capability_selector_invalid")
    records = []
    for item in registry.list():
        identity = item.get(scope+"_id") or item.get("id")
        if not identity or (key and identity!=key):
            continue
        record = {k:item[k] for k in ("title","name","description","version","available","enabled","status",
                                     "kind","read_only","capabilities") if k in item}
        if query.casefold() not in (identity+json.dumps(record,ensure_ascii=False)).casefold():
            continue
        if key:
            for schema in ("input_schema","public_output_schema","required_inputs","operations","instructions","usage","examples","limitations","output_policy"):
                if schema in item:
                    record[schema] = item[schema]
        records.append({"id":identity,"registry":scope,**record})
    if key and not records:
        raise ValueError("work_capability_not_approved_or_missing")
    return safe_context({"contracts":records, "execution":"discovery only; live use requires the original page and receipt"},
                        schema_keys=True,limit=None,collection_limit=None,max_depth=None)


def use_capability(state, args):
    """Only operations already authorized for local discovery. No generic invocation, probe or execute."""
    key, action = args["id"], args["operation"]
    if not isinstance(key,str) or not key:
        raise ValueError("work_capability_selector_invalid")
    if action == "skill_validate_input":
        contract = capabilities(state,{"id":key,"kind":"skill"})["contracts"][0]
        if contract.get("available") is not True or contract.get("read_only") is not True:
            raise ValueError("work_capability_not_approved_or_missing")
        state.skills.validate_input(key,args["inputs"])
        return {"skill":key,"contract_valid":True,"executed":False,
                "next":"Use the authorized SAP query entry for live execution."}
    if action == "agent_version":
        from .work_assistant_catalog import definition
        saved = definition(state,{"kind":"agent","id":key,"version":args["version"]})
        item = state.business_agents.get_version(key,saved["version"])
        material = safe_context(item,schema_keys=True,limit=None,collection_limit=None,max_depth=None)
        if material != saved["definition"]:
            raise ValueError("work_catalog_version_changed")
        return {"operation":"business_agent.v1.get_version","reference_only":True,"manifest":material}
    raise ValueError("work_capability_original_entry_required")


def imported_source(db, oid, as_of):
    return db.execute("""SELECT r.run_id,r.created_at,r.status,'imported_query' AS relation,
                         s.session_id,s.accepted_iteration
        FROM agent_draft_imports i JOIN drafts d ON d.draft_id=i.source_draft_id
        JOIN runs r ON r.run_id=d.run_id AND r.mode='free_query'
        LEFT JOIN free_query_sessions s ON s.draft_id=d.draft_id
        WHERE i.managed_draft_id=? AND (? IS NULL OR r.created_at<=?)""",
                      (oid, as_of, as_of)).fetchone()


def choices(question):
    marks = list(re.finditer(r"(?:^|[\s；;：:，,。])([A-Z])[\)）.、:：]\s*", question))
    if not 1 < len(marks) == len({m[1] for m in marks}):
        return {}
    options = {}
    for i, mark in enumerate(marks):
        end = marks[i+1].start() if i+1 < len(marks) else len(question)
        options[mark[1]] = re.split(r"[;；\n]", question[mark.end():end])[0].strip()
    return options


def conversation(db, rid):
    run = db.execute("SELECT query FROM runs WHERE run_id=? AND mode='free_query'", (rid,)).fetchone()
    if not run:
        return {}
    session = db.execute("""SELECT s.original_query,s.session_id,s.accepted_iteration,i.iteration,i.feedback,
                                   i.execution_action,i.result_digest,s.accepted_result_digest
                             FROM free_query_iterations i JOIN free_query_sessions s USING(session_id)
                             WHERE i.run_id=?""", (rid,)).fetchone()
    questions, consumed = {}, []
    for kind, encoded in db.execute("""SELECT event_type,data_json FROM events WHERE run_id=?
        AND event_type IN ('waiting_input','input_request_consumed') ORDER BY sequence""", (rid,)):
        data = json.loads(encoded)
        key = data.get("input_request_id")
        if not key:
            continue
        if kind == "waiting_input":
            body = data.get("question")
            if isinstance(body, str) and not data.get("sensitive"):
                questions[key] = {"id":key, "question":body, "options":choices(body)}
        else:
            consumed.append(key)
    question, *answers = (run[0] or "").split("\nAdditional user information / 用户补充：")
    # Old runs contain one appended answer per consumed input. Never pair by proximity
    # if a separator, request or explicit link is missing or duplicated.
    if len(answers) == len(consumed) == len(set(consumed)) and all(k in questions for k in consumed):
        for key, answer in zip(consumed, answers):
            item = questions[key]
            item.update(answer=answer, selected=item["options"].get(answer.strip().upper()))
    source = {"question":question, "decisions":list(questions.values()),
              "meaning":"User choices for this query only; not verified facts or permanent defaults."}
    if session:
        source.update(original=session[0], session=session[1], iteration=session[3], feedback=session[4],
                      action=session[5], confirmed=bool(session[6] and session[6]==session[7] and session[2]==session[3]))
    return safe_context(source, schema_keys=True, limit=None, collection_limit=None)
