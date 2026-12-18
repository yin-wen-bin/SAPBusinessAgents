"""An explicit free-query submission. A validation preview is never a delivery receipt."""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from .runtime_contract import RuntimeContractError
from .runtime_report_contract import DELIVERY, digest


class ReportSubmitted(Exception):
    """Host control signal, not model output, SDK success, or cleanup confirmation."""


def disposition(value):
    if (not isinstance(value, dict) or set(value) != {"status", "missing_evidence"}
            or value["status"] not in ("completed", "inconclusive")
            or not isinstance(value["missing_evidence"], list)
            or not all(isinstance(g, str) and g.strip() for g in value["missing_evidence"])
            or bool(value["missing_evidence"]) != (value["status"] == "inconclusive")):
        raise RuntimeContractError("report_delivery_disposition_invalid")
    return {"status": value["status"], "missing_evidence": list(dict.fromkeys(value["missing_evidence"]))}


def executed_reads(raw, call):
    """Project actual per-GET receipts (including page/step reads), not proposed steps."""
    plan = call["safe_input"].get("plan") or {}
    keys = ("service_name", "odata_version", "entity_set", "http_method")
    allowed = {tuple(step.get(k, plan.get(k, "GET" if k == "http_method" else None)) for k in keys)
               for step in (plan.get("steps") or [plan])}
    actual = []
    if isinstance(raw.get("step_results"), dict):
        for step in raw["step_results"].values():
            requests = step.get("requests") if isinstance(step, dict) else None
            if not isinstance(requests, list):
                raise RuntimeContractError("report_delivery_read_receipt_missing")
            for item in requests:
                identity = tuple(item.get(k) for k in keys) if isinstance(item, dict) else ()
                if identity not in allowed or identity[-1] != "GET":
                    raise RuntimeContractError("report_delivery_read_receipt_invalid")
                if not (isinstance(item.get("http_status"), int) and 200 <= item["http_status"] < 300):
                    if step.get("source_complete") is False:
                        continue
                    raise RuntimeContractError("report_delivery_read_receipt_invalid")
                if identity not in actual:
                    actual.append(identity)
    elif not plan.get("steps") and raw.get("ok") is not False:
        # Direct-only adapters may return rows without per-page receipts. The platform
        # records their actual, normalized execute_plan argument at dispatch below.
        saved = (call["output"].get("_direct_read") or {})
        identity = tuple(saved.get(k) for k in keys)
        if all(identity) and identity in allowed and identity[-1] == "GET":
            actual.append(identity)
    if not actual:
        raise RuntimeContractError("report_delivery_read_receipt_missing")
    return [{**dict(zip(keys, identity)), "evidence_ref": call["evidence_ref"]} for identity in actual]


def bindings(broker, run_id, presentation):
    """Derive receipts from owned, successful reads, never from a model-supplied plan."""
    from .harness import _evidence_sources_complete, _source_complete
    refs = []

    def collect(node):
        if isinstance(node, dict):
            for key, child in node.items():
                if key == "evidence_refs" and isinstance(child, list):
                    refs.extend(child)
                elif key == "evidence_ref" and isinstance(child, str):
                    refs.append(child)
                else:
                    collect(child)
        elif isinstance(node, list):
            for child in node:
                collect(child)

    collect(presentation.model_dump(mode="json"))
    refs = list(dict.fromkeys(refs))
    calls = broker.store.list_harness_tool_calls(run_id)
    sources, plans, owners = [], [], []
    for ref in refs:
        matches = [c for c in calls if c["status"] == "completed" and c.get("evidence_ref") == ref
                   and c["tool_name"] not in {"sap_evidence_read", "sap_money_aggregate"}
                   and (c.get("output") or {}).get("ok") is True and c["output"].get("evidence_ref") == ref]
        if not matches:
            raise RuntimeContractError("report_delivery_read_receipt_missing")
        try:
            raw, meta = broker._read_evidence(run_id, ref)
        except (OSError, ValueError) as exc:
            raise RuntimeContractError("report_delivery_evidence_mismatch") from exc
        for call in matches:
            out = call["output"]
            if (out.get("source_type") != meta.get("source_type")
                    or out.get("claim_scope") != meta.get("claim_scope")
                    or out.get("source_complete") is not meta.get("source_complete")
                    or meta.get("source_complete") is not _source_complete(raw)):
                raise RuntimeContractError("report_delivery_evidence_mismatch")
            if out["source_type"] in ("sap_live", "sap_skill"):
                if (out["source_type"], call["tool_name"]) not in {
                        ("sap_live", "sap_query_execute"), ("sap_skill", "sap_skill_execute"),
                        ("sap_skill", "sap_financial_classification_read")}:
                    raise RuntimeContractError("report_delivery_read_receipt_invalid")
            if call["tool_name"] == "sap_financial_classification_read":
                from .financial_classification import load_proof
                load_proof(broker, run_id, ref, broker.report_contract(run_id))
                if raw["source_evidence_ref"] not in refs:
                    refs.append(raw["source_evidence_ref"])
            if call["tool_name"] == "sap_query_execute":
                if out["source_type"] != "sap_live":
                    raise RuntimeContractError("report_delivery_read_receipt_invalid")
                for actual in executed_reads(raw, call):
                    if actual not in plans:
                        plans.append(actual)
            sources.append(out)
            owners.append((ref, call["call_id"], call["request_hash"], digest(call["safe_input"]), digest(out)))
    return refs, plans, _evidence_sources_complete(sources), digest(owners)


def commit(broker, run_id, call_id, request_hash, contract, output, decision):
    """Commit the exact report and its final intent atomically, before interrupting the SDK."""
    from .models import utc_now
    from .harness import _validated_presentation_snapshot
    store = broker.store
    decision = disposition(decision)
    ref = output["validation_ref"]
    checked = _validated_presentation_snapshot(ref, [{"tool_name": "sap_final_report_validate",
        "status": "completed", "output": output}])
    if checked is None or not isinstance(output.get("_validated_report"), dict):
        raise RuntimeContractError("report_delivery_snapshot_invalid")
    _, _, _, read_binding = bindings(broker, run_id, checked)
    receipt = {"protocol": DELIVERY, "run_id": run_id, "call_id": call_id, "request_hash": request_hash,
               "contract_digest": contract["digest"], "validation_ref": ref, "report_hash": output["report_hash"],
               "read_binding": read_binding, "delivery": decision}
    broker._ensure_writable(run_id)
    cutoff = time.monotonic() + broker.budget_snapshot(run_id)["hard_limit_seconds"] - broker._elapsed_seconds(run_id)
    with store._lock, store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT status,cancel_requested,state_json FROM runs JOIN harness_state USING(run_id) "
                         "WHERE run_id=?", (run_id,)).fetchone()
        state = json.loads(row[2]) if row else {}
        auth = state.get("assistant_tool_authorization") or {}
        try:
            expires = datetime.fromisoformat(auth["expires_at"])
            authorized = expires.tzinfo is not None and datetime.now(timezone.utc) < expires
        except (TypeError, KeyError, ValueError):
            authorized = False
        if (auth.get("kind") != "free_query" or auth.get("target_id") != run_id
                or auth.get("request_digest") != contract["request_digest"] or not authorized):
            raise RuntimeContractError("report_delivery_not_authorized")
        if time.monotonic() >= cutoff:
            raise RuntimeContractError("harness_deadline_exceeded")
        if (not row or row[0] not in ("planning", "running", "validating") or row[1]
                or state.get("report_delivery_protocol") != DELIVERY or state.get("cleanup_incomplete")
                or (state.get("input_control") or {}).get("status") in ("pending", "waiting")
                or (state.get("report_contract") or {}).get("digest") != contract["digest"]
                or state.get("submitted_report")):
            raise RuntimeContractError("report_delivery_not_authorized")
        if db.execute("SELECT 1 FROM harness_tool_calls WHERE run_id=? AND status='running' AND call_id!=?",
                      (run_id, call_id)).fetchone():
            raise RuntimeContractError("report_delivery_tools_pending")
        output = {**output, "control": "report_submitted", "_submission": receipt}
        changed = db.execute("UPDATE harness_tool_calls SET status='completed',output_json=?,completed_at=? "
            "WHERE run_id=? AND call_id=? AND request_hash=? AND tool_name='sap_final_report_validate' AND status='running'",
            (json.dumps(output, ensure_ascii=False), utc_now(), run_id, call_id, request_hash))
        if changed.rowcount != 1:
            raise RuntimeContractError("report_delivery_call_mismatch")
        state["submitted_report"] = receipt
        db.execute("UPDATE harness_state SET state_json=?,updated_at=? WHERE run_id=?",
                   (json.dumps(state, ensure_ascii=False), utc_now(), run_id))
    return output


def bound_payload(broker, run_id):
    from .harness import _validated_presentation_snapshot, _effective_missing_evidence
    state = broker.store.get_harness_state(run_id)
    receipt = state.get("submitted_report") or {}
    contract = broker.report_contract(run_id)
    if (contract.get("delivery_protocol") != DELIVERY or receipt.get("protocol") != DELIVERY
            or receipt.get("run_id") != run_id or receipt.get("contract_digest") != contract["digest"]):
        raise RuntimeContractError("report_delivery_binding_invalid")
    calls = broker.store.list_harness_tool_calls(run_id)
    call = next((c for c in calls if c["call_id"] == receipt.get("call_id")), {})
    output = call.get("output") or {}
    if (call.get("request_hash") != receipt.get("request_hash") or output.get("_submission") != receipt
            or output.get("control") != "report_submitted" or output.get("report_hash") != receipt.get("report_hash")
            or not isinstance(output.get("_validated_report"), dict)):
        raise RuntimeContractError("report_delivery_binding_invalid")
    report = _validated_presentation_snapshot(receipt["validation_ref"], [call])
    if report is None:
        raise RuntimeContractError("report_delivery_snapshot_invalid")
    refs, plans, complete, read_binding = bindings(broker, run_id, report)
    if read_binding != receipt["read_binding"]:
        raise RuntimeContractError("report_delivery_evidence_mismatch")
    decision = disposition(receipt["delivery"])
    gaps = list(dict.fromkeys(decision["missing_evidence"] + _effective_missing_evidence([], calls)))
    if not complete:
        gaps.append("source_completeness_unproven")
    proof = getattr(report, "verification", None)
    if not any(block.claim_scope == "customer_business_fact" for block in report.blocks) and not (
            proof and any(d.status == "verified" for d in (proof.business_facts, proof.summary_amounts, proof.detail_amounts))):
        gaps.append("business_claims_unverified")
    summary = next((b.text for b in report.blocks if b.type == "text" and b.text), report.title)
    return {"status": "inconclusive" if gaps else decision["status"], "intent": "validated_live_sap_result",
            "summary": summary.model_dump(mode="json"), "source_complete": complete, "business_complete": not gaps,
            "missing_evidence": list(dict.fromkeys(gaps)), "evidence_refs": refs, "executed_plans": plans,
            "presentation": report.model_dump(mode="json")}
