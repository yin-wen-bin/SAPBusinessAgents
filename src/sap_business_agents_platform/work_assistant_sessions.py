"""Task-private handles and feature proofs, never sourced from user or page JSON."""
import hashlib
import json
import re

from .work_assistant_task import object_identity


# Retrieval hint only: never authorizes an edit, a resume or a save.
_FOLLOW_UP = re.compile(
    r"上(?:次|一轮|轮|面|述|文)|刚才|前面|你说的|你提到|交接记录|继续|接着|为什么这样|第[一二三四五六七八九十\d]+(?:项|条|个|次)"
    r"|\b(?:previous|next|above|earlier|continue|your (?:answer|suggestion)|you mentioned|that option)\b", re.I)


def relevant_history(history, target, message, *, linked=None):
    """Keep receipts and open work, not prior answers as facts. Full originals stay in history_read."""
    summary = []
    last = receipt = failure = None
    linked_targets = {r.get("sourceTurnId") for r in history if r.get("applied") or r.get("identityConfirmed")}
    linked_targets.update(r.get(k) for r in history for k in ("replyToTurnId", "resumeTurnId"))
    for row in history:
        obj = row.get("target") or {}
        if (obj.get("kind"), obj.get("id")) != (target.get("kind"), target.get("id")):
            continue
        if row.get("applied"):
            receipt = {k:row.get(k) for k in ("turnId","sourceTurnId","resultRevision","readback")}
            if row.get("candidateDiagnostics"):
                diagnostic=row["candidateDiagnostics"]
                receipt["diagnostics"]={"storage_order_changed":diagnostic.get("storage_order_changed"),
                    "stages":{k:{"available":v.get("available"),"status":v.get("status")} for k,v in diagnostic.get("stages",{}).items()},
                    "details":"history_read"}
            continue
        if object_identity(obj) != object_identity(target):
            continue
        last = row
        if row.get("status") in ("failed","interrupted"):
            failure = row
        if row["turnId"] in linked_targets or row["turnId"] == linked:
            continue
        if (row.get("editOutcome") in ("awaiting_input","unresolved","verification_incomplete","awaiting_action")
                or row.get("candidate") or row.get("pendingCandidate") or row.get("resumable")):
            summary.append({"turnId":row["turnId"],"open":row.get("editOutcome") or row.get("status"),
                            "candidate":bool(row.get("candidate") or row.get("pendingCandidate")),
                            "question":row.get("answer") if row.get("editOutcome")=="awaiting_input" else None,
                            "linked_run":row.get("runId"),"details":"history_read"})
    if receipt:
        summary.append({"last_save":receipt})
        if last is None and receipt["resultRevision"] == target.get("revision"):
            last = next((r for r in reversed(history) if r.get("turnId")==receipt.get("sourceTurnId")),None)
    if failure and not linked and failure["turnId"] not in linked_targets:
        # Only the latest diagnostic pointer for this exact target, never the failed proposal.
        summary.append({"turnId":failure["turnId"],"status":failure["status"],"error":failure.get("error"),
                        "failed_at_stage":failure.get("failedAtStage"),"details":"history_read"})
    if last and not linked and (_FOLLOW_UP.search(message) or message.strip().casefold() in ("why","why?","为什么","为什么？")):
        text = last.get("assistantResponse") or last.get("answer") or ""
        # An excerpt is a locator, never a replacement for the user's instructions.
        summary.append({"turnId":last["turnId"], "answerRole":"Unverified prior assistant suggestion, not a rule.",
                        "excerpt":text[:800],"full_answer":"history_read","has_more":len(text)>800})
    return summary


def review_case(provider, feature):
    from .runtime_validation import ValidationCase
    return ValidationCase(f"work.{provider}.{feature}", ("review_agent_feedback",),
        assertions=("live_sdk","isolation","model_identity","owned_receipt","cleanup_complete",feature),
        fixture="work-assistant/"+feature)


def receipt_features(state, binding, allowed):
    """Use only references pinned by admission; never discover grants by scanning a directory."""
    from pathlib import Path
    from .runtime_validation import digest, check_result
    from .runtime_validation_store import relative_file, verify_artifacts
    from .work_assistant_runtime import binding_key
    approved = binding.get("work_assistant_reviews")
    if not isinstance(approved,dict):
        return frozenset()
    root = Path(state.settings.data_root).resolve() / "runtime-validation-audit"
    if root.resolve()!=root:
        return frozenset()
    valid = set()
    for feature in allowed & approved.keys():
        try:
            ref = approved[feature]
            path = relative_file(root,ref["path"])
            if path.resolve()!=path or path.stat().st_nlink!=1 or path.parent.name!="attempts":
                continue
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest()!=ref["sha256"]:
                continue
            record = json.loads(raw)
            case = review_case(binding["provider_id"],feature)
            result = check_result(case,record["result"])
            if (record["status"]!= "passed" or result["status"]!="passed"
                    or not result["job_id"] or result["job_id"]!=record["job_id"]
                    or result["binding_digest"]!=digest({"work_binding":binding_key(binding)})
                    or result["binding_digest"]!=record["binding_digest"]):
                continue
            verify_artifacts(path.parent.parent,result["artifacts"])
            if binding["provider_id"] == "workbuddy" and feature == "image_input":
                methods = [k for k in ("view_image", "direct_image") if result["checks"].get(k) is True]
                if len(methods) != 1:
                    continue
                valid.add(methods[0])
            valid.add(feature)
        except (AttributeError,TypeError,OSError,KeyError,ValueError,RuntimeError):
            continue
    return frozenset(valid)


def reviewed(state, binding):
    # Existing runtime admission is mandatory but does not prove additional privileges.
    provider = binding.get("provider_id")
    allowed = {"native_search","resume","image_input"}
    if provider == "codex":
        allowed.add("steer")
    return receipt_features(state,binding,allowed) if provider in ("codex","workbuddy") else frozenset()


def session_scope(task, context, identity, specs, features):
    return hashlib.sha256(json.dumps([task.key, object_identity(context),context.get("section"),
                                      context.get("provider"),identity,specs,sorted(features)],
                                    sort_keys=True).encode()).hexdigest()


def prior_session(task, history, scope):
    if not history or history[-1].get("status")!="completed" or history[-1].get("error") or any(
            e.get("status")!="delivered" for e in history[-1].get("supplements",[])):
        return None
    last = task.get("native-session.json") or {}
    if (last.get("scope")==scope and last.get("turn")==history[-1].get("turnId")
            and re.fullmatch(r"[A-Za-z0-9_-]+", last.get("handle",""))):
        return last["handle"]
    return None
