"""Compute literal row counts and quantities over one owned, complete SAP read.

No user-provided operands, row masks, formulas, currency conversions or business
classifications. The same operation renders the block and rechecks it at handoff.
"""
from __future__ import annotations

from decimal import Decimal, localcontext
import json
import re

from jsonschema import Draft202012Validator

from .models import LocalizedText, PresentationBlockV2, PresentationEntry
from .runtime_query_contract import IDENTIFIER, obj
from .source_semantics import digest


STOCK = ("API_MATERIAL_STOCK_SRV", "2.0", "A_MatlStkInAcctMod")
# Names, service AND entity must match. Numeric type alone does not prove
# additivity or the unit. Verify the concrete schema again on every use.
PAIRS = {
    STOCK: {"MatlWrhsStkQtyInMatlBaseUnit": ("MaterialBaseUnit", "库存数量", "Stock quantity")},
    ("API_SALES_ORDER_SRV", "2.0", "A_SalesOrderItem"): {
        "RequestedQuantity": ("RequestedQuantityUnit", "订单需求数量", "Requested quantity")},
    ("API_PURCHASEORDER_PROCESS_SRV", "2.0", "A_PurchaseOrderItem"): {
        "OrderQuantity": ("PurchaseOrderQuantityUnit", "采购订单数量", "Purchase order quantity")},
}
REQUESTS = {
    "type": "array", "minItems": 1, "maxItems": 8, "uniqueItems": True,
    "items": obj({
        "operation": {"type": "string", "enum": ["sum", "count"]},
        "evidence_ref": {"type": "string", "pattern": "^ev_[a-f0-9]{24}$"},
        "field": IDENTIFIER, "unit_field": IDENTIFIER,
        "group_by": {"type": "array", "items": IDENTIFIER, "uniqueItems": True, "maxItems": 6},
    }, ("operation", "evidence_ref", "group_by")),
}
VALIDATOR = Draft202012Validator(REQUESTS)


def require(condition, code):
    if not condition:
        raise ValueError(code)


def identity(plan):
    return tuple(plan.get(k) for k in ("service_name", "odata_version", "entity_set"))


_ALL = re.compile(
    r"(?:全部|所有)(?:库存)?(?:记录|行|明细)?(?:合计|汇总|求和)?|"
    r"all (?:stock |inventory )?(?:records|rows|stock|inventory)(?: combined)?", re.I)


def stock_decision(run, state, rows):
    """Only an explicit full-set choice can settle mixed stock. Never infer A=yes."""
    control = state.get("input_control") or {}
    query = run.query or ""
    classes = {(r.get("InventoryStockType"), r.get("InventorySpecialStockType")) for r in rows}
    if (not control and len(classes) <= 1
            and not re.search(r"不含|排除|仅|除外|除了|限定|不包括|可用|自有|except|excluding|only|without|available", query, re.I)):
        return "single_class"
    if not control:
        if (re.search(r"(?:全部|所有)库存|\ball (?:stock|inventory)\b", query, re.I)
                and not re.search(r"不含|排除|仅|除外|除了|限定|不包括|except|excluding|only|without", query, re.I)):
            return "explicit_all"
        return None
    answer = (control.get("answer") or "").strip()
    if (control.get("run_id") != run.run_id or control.get("tool") != "request_query_clarification"
            or control.get("status") != "consumed" or control.get("resolution") not in ("processing", "confirmed")
            or control.get("source_type") != "user_statement_not_evidence" or not answer
            or not query.endswith("\nAdditional user information / 用户补充：" + answer)):
        return None
    question = control.get("question") or ""
    if not re.search(r"库存|stock|inventory", question, re.I) or not control.get("id"):
        return None
    from .runtime_input_control import bind_choices
    choices = bind_choices(question, answer)
    if "selections" in control and control["selections"] != choices:
        return None
    if choices:
        # An object selection and an inventory policy are distinct. Unknown
        # additional constraints are not permission to add the whole row set.
        if len(choices) > 1 and not (len(choices) == 2 and
                re.fullmatch(r"(?:物料(?:编号|号)?|material(?: number)?)(?:[（(]查询该物料在各工厂/库存地点的库存明细[）)])?",
                             choices[0]["label"], re.I)):
            return None
        selected = choices[-1]["label"]
        # Only positive, non-restricting explanatory notes are allowed.
        # Never use an estimate in a label as an operand or strip arbitrary qualifiers.
        selected = re.sub(
            r"[（(]\s*(?:(?:含所有库存类型与寄售/特殊库存|含无限制、质检、冻结等所有库存类型|含所有库存类型)"
            r"(?:，共\s*[\d,.]+\s*[A-Za-z]+)?|[\d,.]+\s*[A-Za-z]+)\s*[）)]$", "", selected).strip()
    else:
        selected = answer
    if not _ALL.fullmatch(selected):
        return None
    return digest({k: control.get(k) for k in ("id", "run_id", "generation", "question", "answer")})


def number(value):
    require(type(value) in (str, int) and re.fullmatch(r"[+-]?[0-9]{1,40}(?:\.[0-9]{1,18})?", str(value)),
            "quantity_decimal_invalid")
    return Decimal(value)


def review_control(record, state):
    """An answer acknowledged just before an authentication dispatch failure."""
    from .runtime_cancellation import cleanup_confirmed
    item = state.get("input_control") or {}
    cleanup = state.get("cleanup_confirmation") or {}
    if (record.mode != "free_query" or record.status != "failed" or record.cancel_requested
            or record.result is not None or not record.runtime or record.runtime.provider_id != "workbuddy"
            or (record.error or {}).get("code") not in {
                "runtime_authentication_check_required", "runtime_authentication_check_timeout"}
            or state.get("acceptance_spec") is not None or state.get("cleanup_incomplete")
            or state.get("submitted_report") or cleanup.get("complete") is not True
            or not cleanup_confirmed(record, state) or cleanup.get("active_turn_id")
            or item.get("tool") != "request_query_clarification" or item.get("status") != "consumed"
            or item.get("resolution") != "processing" or not item.get("cleanup_confirmed_at")
            or item.get("run_id") != record.run_id or not item.get("answer")
            or (state.get("execution_clock") or {}).get("mode") != "queued"):
        return None
    return item


def saved_quantity_review(broker, record, request_id):
    """Read-only calculation, not an execution terminal, acceptance, or new read."""
    import hashlib
    from .runtime_report_contract import digest as contract_digest, contract_file
    run_id = record.run_id
    state = broker.store.get_harness_state(run_id)
    item = review_control(record, state)
    require(item and item.get("id") == request_id, "input_request_stale")
    calls = broker.store.list_harness_tool_calls(run_id)
    last = calls[-1] if calls else {}
    out, payload = last.get("output") or {}, last.get("safe_input") or {}
    require(last.get("tool_name") == "sap_final_report_validate" and last.get("status") == "failed"
            and [i.get("code") for i in out.get("validation_issues", [])] == ["aggregate_stock_scope_clarification_required"]
            and last.get("created_at") and last["created_at"] < item["created_at"]
            and set(payload) == {"report", "aggregations"}, "saved_review_unavailable")
    requests = payload["aggregations"]
    require(VALIDATOR.is_valid(requests) and all(r["operation"] == "sum" for r in requests),
            "aggregate_request_invalid")
    # Do not approve, render, migrate or rebind a failed historical report. Its
    # original request ended BEFORE the saved answer. Verify that boundary and
    # independently compute only the literal quantities, never monetary claims.
    contract = state["report_contract"]
    path = contract_file(broker.settings.data_root, run_id)
    raw = path.read_bytes()
    previous, sep, answer = record.query.rpartition("\nAdditional user information / 用户补充：")
    original = json.dumps({"query":previous,"acceptance_spec":None},sort_keys=True).encode()
    require(sep and answer == item["answer"] and json.loads(raw) == contract
            and hashlib.sha256(raw).hexdigest() == state["report_contract_file"]["sha256"]
            and contract["digest"] == state["report_contract_file"]["digest"]
            and contract["digest"] == contract_digest({k:v for k,v in contract.items() if k != "digest"})
            and contract["run_id"] == run_id and contract["acceptance_spec"] is None
            and contract["request_digest"] == hashlib.sha256(original).hexdigest()
            and contract["runtime_digest"] == contract_digest(record.runtime.model_dump(mode="json")),
            "saved_review_binding_changed")
    reads = [c for c in calls if c["tool_name"] == "sap_query_execute"]
    require(reads and all(r["evidence_ref"] == reads[-1]["evidence_ref"] for r in requests)
            and identity(reads[-1]["safe_input"]["plan"]) == STOCK
            and not reads[-1]["output"].get("source_semantics"), "saved_review_unavailable")
    blocks, receipts = render(broker, run_id, requests)
    require((blocks, receipts) == render(broker, run_id, requests), "saved_review_verification_failed")
    return {"run_id": run_id, "mode": "saved_quantity_review", "input_request_id": request_id,
            "blocks": [b.model_dump(mode="json") for b in blocks],
            "rows": [p["source_rows"] for p in receipts],
            "calculation_refs": [p["calculation_ref"] for p in receipts]}


def key(row, fields):
    require(all(type(row.get(name)) in (str, int) for name in fields), "aggregate_source_key_missing")
    return tuple(row[name] for name in fields)


def canonical(value):
    if value == 0:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def source(broker, run_id, ref):
    from .report_verification import evidence
    from .report_scope import same_filters, scope_for_run
    from .runtime_report_delivery import executed_reads
    from .technical_record_proof import technical_profile
    from .runtime_contract import RuntimeContractError

    call, rows = evidence(broker, run_id, ref)
    raw, meta = broker._read_evidence(run_id, ref)
    plan = call["safe_input"]["plan"]
    state = broker.store.get_harness_state(run_id)
    run, answer, scope = scope_for_run(broker, run_id)
    require(call["output"].get("evidence_ref") == ref and call["output"].get("source_type") == "sap_live"
            and raw.get("ok") is True and raw.get("source_complete") is True and not raw.get("source_truncated")
            and not raw.get("failed_filter_values") and meta.get("claim_scope") == "customer_business_fact",
            "aggregate_incomplete_read")
    page = raw.get("pagination") or {}
    require(not page.get("has_next") and (not page.get("total_count_known") or page.get("total_count") == len(rows)),
            "aggregate_incomplete_read")
    require(plan.get("plan_kind", "direct") == "direct" and not plan.get("steps")
            and not plan.get("function_parameters") and not plan.get("scope_relation_ref")
            and not scope.unresolved and same_filters(plan, scope, run.query or "", answer,
                                                       state["source_semantics_catalog"]),
            "aggregate_exact_scope_required")
    # Never resurrect a superseded read of the same subject/filters, even if
    # its key layout, row count or values happen to match the final read.
    def subject(p):
        return identity(p), sorted((f.get("field"), f.get("operator", "eq"), str(f.get("value")))
                                   for f in p.get("filters", []))
    reads = [c for c in broker.store.list_harness_tool_calls(run_id)
             if c["tool_name"] == "sap_query_execute" and c["status"] == "completed"
             and (c.get("output") or {}).get("ok") is True
             and subject((c.get("safe_input") or {}).get("plan") or {}) == subject(plan)]
    require(reads and reads[-1]["evidence_ref"] == ref, "aggregate_read_superseded")
    try:
        require(len(executed_reads(raw, call)) == 1, "aggregate_read_receipt_invalid")
    except RuntimeContractError:
        raise ValueError("aggregate_read_receipt_invalid") from None
    profile = technical_profile(broker, run_id, call)
    require(profile and rows, "aggregate_complete_keyed_rows_required")
    keys = profile["technical_key"]
    require(len({key(row, keys) for row in rows}) == len(rows), "aggregate_duplicate_source_key")
    require(all(f.get("operator", "eq") == "eq" and all(
        f["field"] in row and row[f["field"]] is not None and str(row[f["field"]]) == str(f["value"])
        for row in rows) for f in plan.get("filters", [])), "aggregate_row_outside_scope")
    decision = None
    if identity(plan) == STOCK:
        require({"InventoryStockType", "InventorySpecialStockType", "Material"} <= set(keys)
                and all(r["InventoryStockType"] and r["Material"] for r in rows),
                "aggregate_stock_dimensions_missing")
        decision = stock_decision(run, state, rows)
        require(decision, "aggregate_stock_scope_clarification_required")
    return plan, rows, profile, decision


def calculate(request, evidence):
    plan, rows, profile, decision = evidence
    groups = request["group_by"]
    fields = profile["fields"]
    selected = set(plan.get("select_fields", []))
    keys = profile["technical_key"]
    require(set(groups) <= set(keys) & selected, "aggregate_group_key_invalid")
    count = request["operation"] == "count"
    field, unit = request.get("field"), request.get("unit_field")
    if count:
        require(field is None and unit is None, "aggregate_count_is_row_count")
        zh, en = "记录数", "Record count"
    else:
        pair = PAIRS.get(identity(plan), {}).get(field)
        require(pair and unit == pair[0] and {field, unit, "Material"} <= selected
                and fields.get(field, {}).get("data_type") == "Edm.Decimal"
                and fields.get(unit, {}).get("data_type") == "Edm.String"
                and "Material" in fields, "quantity_field_unit_unproven")
        _, zh, en = pair
    buckets = {}
    for row in rows:
        bucket = key(row, groups)
        buckets.setdefault(bucket, []).append(row)
    require(len(buckets) <= 200, "aggregate_groups_exceed_display_limit")
    entries, results = [], []
    for group, members in sorted(buckets.items(), key=lambda item: json.dumps(item[0])):
        unit_value = None
        if count:
            value = str(len(members))
        else:
            unit_value = members[0].get(unit)
            material = members[0].get("Material")
            require(type(unit_value) is str and unit_value.strip() and unit_value == unit_value.strip()
                    and type(material) is str and material.strip()
                    and all(r.get(unit) == unit_value and r.get("Material") == material for r in members),
                    "quantity_unit_or_material_mismatch")
            with localcontext() as ctx:
                ctx.prec = 60 + len(str(len(members)))
                value = canonical(sum((number(r.get(field)) for r in members), Decimal(0)))
        dims = dict(zip(groups, group))
        results.append({"group": dims, "value": value, "unit": unit_value, "count": len(members),
                        "row_keys_digest": digest(sorted([list(key(r, keys)) for r in members], key=str))})
        label = " · ".join(f"{k}={v}" for k, v in dims.items())
        if not label and not count:
            label = str(members[0]["Material"])
        display = value if count else f"{value} {unit_value}"
        entries.append(PresentationEntry(label=LocalizedText(zh=label or "全部记录", en=label or "All records"),
            value=LocalizedText(zh=display, en=display), evidence_refs=[request["evidence_ref"]]))
    block = PresentationBlockV2(type="key_value", claim_scope="customer_business_fact",
        title=LocalizedText(zh=zh+"（按本次范围）", en=en+" (selected scope)"),
        evidence_refs=[request["evidence_ref"]], entries=entries)
    return block, {"request": request, "source_rows": len(rows), "technical_key": keys,
                   "decision": decision, "plan_digest": digest(plan), "groups": results}


def render(broker, run_id, requests):
    require(VALIDATOR.is_valid(requests), "aggregate_request_invalid")
    blocks, receipts, sources = [], [], {}
    state = broker.store.get_harness_state(run_id)
    for request in requests:
        ref = request["evidence_ref"]
        if ref not in sources:
            sources[ref] = source(broker, run_id, ref)
        block, proof = calculate(request, sources[ref])
        proof.update(run_id=run_id, contract=state["report_contract"]["digest"],
                     version="sapba.numeric-aggregation/1")
        receipts.append({**proof, "calculation_ref": "qty_" + digest(proof).split(":")[-1]})
        blocks.append(block)
    return blocks, receipts
