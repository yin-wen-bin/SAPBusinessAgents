"""Versioned local executor for verified free-query recipes. No historical values at runtime."""
from __future__ import annotations

from . import numeric_aggregation as numeric
from .deterministic_evidence import owned_reads
from .source_semantics import digest

OPERATION = "replay_verified_query_v1"
VERSION = "sapba.query-conversion/1"
RULE = "evaluate_query"
require = numeric.require


def _field_type(edm):
    if edm == "Edm.Boolean":
        return "boolean"
    if edm in {"Edm.Byte", "Edm.SByte", "Edm.Int16", "Edm.Int32"}:
        return "integer"
    # OData V2 decimal, Int64 and identifiers retain their lossless wire text.
    return "string"


def acceptance_definition(recipe, reads):
    """Derive the comparison from the same parameterized read and rules as the executor."""
    import json
    specs = recipe["sources"]
    keys = list(dict.fromkeys(k for s in specs for k in s["keys"]))
    fields = list(dict.fromkeys(k for s in specs for k in s["projection"]))
    quantities = [r for r in recipe["calculations"] if r["operation"] == "sum"]
    decimals = sorted({k for s in specs for k in s["projection"]
                       if s["fields"][k]["data_type"] == "Edm.Decimal"})
    labels = {c["key"]: c["label"]["zh"] for s in specs for c in s["columns"]}
    definitions = {k: f"{labels.get(k, k)}，取自 " + "、".join(
        f'{s["identity"][2]}.{k}' for s in specs if k in s["projection"]) for k in fields}
    metrics, invariants = {}, {}
    for rule in recipe["calculations"]:
        name, req = rule["metric"], rule["request"]
        if not name:
            continue
        text = "按完整业务行键核对唯一性，重复或证据不足时结果未知，不能按零计算。"
        if rule["operation"] == "sum":
            metrics[name] = f"同物料、同 {req['unit_field']} 的 {req['field']} 精确求和，保留零和负数。" + text
            invariants[name] = {"operation": "sum", "field": req["field"], "unitField": req["unit_field"]}
        else:
            metrics[name] = "计数范围内全部明细行。" + text
            invariants[name] = {"operation": "count_records"}
    scope = []
    for s, step in zip(specs, reads, strict=True):
        filters = step["request"]["plan"].get("filters", [])
        policy = {"all_stock_including_special": "全部库存类型，含特殊库存",
                  "single_class": "仅单一库存类别，混合类别须重新确认",
                  "all_matching_rows": "全部匹配行"}[s["policy"]]
        scope.append(" / ".join(s["identity"]) + " " + json.dumps(filters, ensure_ascii=False, sort_keys=True) + "，" + policy)
    blank = {"Batch", "StorageLocation", "Supplier", "Customer", "WBSElementInternalID", "SDDocument",
             "SDDocumentItem", "InventorySpecialStockType"} if all(
                 tuple(s["identity"]) == numeric.STOCK for s in specs) else set()
    return dict(recordScope="records", businessKeys=keys, facts=fields, metrics=list(metrics),
                recordDefinition="每条明细对应 SAP 的一条原始业务行，联合行键为 " + "、".join(keys) + "。允许为空的维度保留原始空字符串。",
                scopeDefinition="完整分页，不截断、不重复计入探索读取。" + "。".join(scope),
                businessStatusDefinition="confirmed 表示取数完整且已核对口径、行键和计算。inconclusive 表示证据不足，合计未知。",
                factDefinitions=definitions, metricDefinitions=metrics, decimalFields=decimals,
                decimalMetricIds=[r["metric"] for r in quantities if r["metric"]],
                unitFields=sorted({r["request"]["unit_field"] for r in quantities}),
                metricInvariants=invariants, blankBusinessKeyFields=[k for k in keys if k in blank])


def signature(execution):
    # Exclude presentation and lifecycle policy, which can change during import.
    return digest({k: execution.get(k) for k in ("steps", "inputSchema", "outputSchema", "outputMapping")})


def validate(manifest):
    from .manifests import ManifestError
    execution = manifest["execution"]
    authoring = manifest.get("authoring")
    info = authoring.get("conversion", {}) if isinstance(authoring, dict) else {}
    if (not isinstance(info, dict) or (info and (
            info.get("version") != VERSION or info.get("status") not in {"converted", "needs_review"}
            or not isinstance(info.get("gaps"), list)
            or any(not isinstance(g, dict) or not isinstance(g.get("code"), str)
                   or not isinstance(g.get("message"), str) for g in info["gaps"])
            or (info["status"] == "needs_review" and not info["gaps"])))):
        raise ManifestError("Invalid free-query conversion review.", issue_code="conversion_review_invalid")
    steps = [s for s in execution["steps"] if s.get("operation") == OPERATION]
    if not steps and info.get("status") != "converted":
        return
    if (len(steps) != 1 or steps[0] != execution["steps"][-1] or steps[0].get("executor") != "rule"
            or info.get("version") != VERSION or info.get("status") != "converted" or info.get("gaps")
            or info.get("signature") != signature(execution)
            or not isinstance(steps[0].get("recipe"), dict)
            or steps[0]["recipe"].get("version") != VERSION):
        raise ManifestError("转换的来源、计算规则或输出映射已变化，请重新核对业务口径。 "
                            "Converted query contract changed. Review the scope and rules.",
                            issue_code="conversion_contract_changed", path="/manifest/execution")
    try:
        recipe = steps[0]["recipe"]
        reads = execution["steps"][:-1]
        require(reads and steps[0]["id"] == RULE and not steps[0].get("when"), "conversion_rule_required")
        require(len(reads) == len(recipe["sources"]) == len(info["dependencies"]), "conversion_source_count")
        for spec, read, dep in zip(recipe["sources"], reads, info["dependencies"]):
            plan = read["request"]["plan"]
            selected = set(plan["select_fields"])
            require(read["executor"] == "sap_read" and read["operation"] == "execute_plan"
                    and not read.get("when") and spec["step"] == read["id"] == dep["step"]
                    and dep["role"] == "final" and spec["identity"] == list(numeric.identity(plan)) == dep["identity"]
                    and set(spec["keys"]) <= set(spec["projection"]) <= selected
                    and {c["key"] for c in spec["columns"]} <= set(spec["projection"]), "conversion_source_invalid")
        require(len(recipe["calculations"]) == len(info["calculations"]), "conversion_calculation_count")
        owners = {d["step"]: d["evidence_ref"] for d in info["dependencies"]}
        for rule, request in zip(recipe["calculations"], info["calculations"]):
            require(numeric.VALIDATOR.is_valid([request]) and rule["operation"] == request["operation"]
                    and {**rule["request"], "evidence_ref": owners[rule["step"]]} == request, "conversion_rule_invalid")
        props = output_properties(recipe)
        require(set(execution["outputSchema"]["properties"]) == set(props)
                and execution["outputMapping"] == {k: "{{steps." + RULE + ".output.workflow_output." + k + "}}" for k in props},
                "conversion_outputs_invalid")
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ManifestError("Converted inputs, sources, rules or outputs are inconsistent.",
                            issue_code="conversion_proof_changed", path="/manifest/execution") from exc


def output_properties(recipe):
    props = {}

    def add(key, kind, zh, en):
        props[key] = {"type": kind, "title": {"zh": zh, "en": en}}
        if kind == "array":
            props[key]["items"] = {"type": "object"}

    if recipe.get("material"):
        add("material", ["string", "null"], "物料", "Material")
    for request in recipe["calculations"]:
        name = request["metric"]
        if not name:
            continue
        if request["operation"] == "sum":
            add(name, ["string", "null"], "数量合计" + request["suffix"], "Total quantity" + request["suffix"])
            add(request["unit_metric"], ["string", "null"], "计量单位" + request["suffix"], "Unit" + request["suffix"])
        else:
            add(name, ["integer", "null"], "记录数" + request["suffix"], "Record count" + request["suffix"])
    add("records", "array", "业务明细", "Business records")
    if recipe.get("typed_records"):
        row = {k: {"type": _field_type(s["fields"][k]["data_type"])}
               for s in recipe["sources"] for k in s["projection"]}
        row.update(source_step={"type": "string"}, evidence_refs={"type": "array", "minItems": 1,
                   "items": {"type": "string", "minLength": 1}})
        props["records"]["items"] = {"type": "object", "properties": row, "required": list(row),
                                     "additionalProperties": False}
        add("business_status", "string", "业务状态", "Business status")
        props["business_status"]["enum"] = ["confirmed", "inconclusive"]
        props["business_status"]["x-sapba-display"] = {"format": "status", "labels": {
            "confirmed": {"zh": "已核实", "en": "Confirmed"},
            "inconclusive": {"zh": "证据不足", "en": "Inconclusive"}}}
        add("evidence_complete", "boolean", "证据完整", "Evidence complete")
    if recipe["calculations"]:
        add("calculations", "array", "分组计算及依据", "Calculations and supporting evidence")
    add("scope", "object", "查询口径", "Query scope")
    add("business_report", "object", "业务报告", "Business report")
    add("source_complete", "boolean", "数据源完整", "Source complete")
    add("business_complete", "boolean", "业务证据完整", "Business evidence complete")
    add("missing_evidence", "array", "证据缺口", "Missing evidence")
    props["missing_evidence"]["items"] = {"type": "string"}
    return props


def _read(spec, raw, plan):
    """Re-evaluate current-read invariants before either totals or detail are exposed."""
    data = raw.get("data")
    require(raw.get("ok") is True and raw.get("source_complete") is True
            and isinstance(data, dict) and data.get("source_complete") is not False
            and not raw.get("rows_redacted") and not raw.get("restricted_artifact_ref"),
            "aggregate_incomplete_read")
    rows = data.get("results")
    require(isinstance(rows, list) and rows and all(isinstance(r, dict) for r in rows),
            "aggregate_complete_keyed_rows_required")
    for envelope in (raw, data):
        page = envelope.get("pagination") or {}
        require(not envelope.get("source_truncated") and not envelope.get("failed_filter_values")
                and not envelope.get("has_next") and not page.get("has_next")
                and (not page.get("total_count_known") or page.get("total_count") == len(rows))
                and envelope.get("row_count", len(rows)) == len(rows), "aggregate_incomplete_read")
    if raw.get("step_results"):
        from .runtime_report_delivery import executed_reads
        require(len(raw["step_results"]) == 1, "aggregate_read_receipt_invalid")
        step = next(iter(raw["step_results"].values()))
        require(step.get("ok") is not False and step.get("source_complete") is not False
                and not step.get("source_truncated") and not step.get("failed_filter_values")
                and step.get("results", rows) == rows and step.get("result_count", len(rows)) == len(rows),
                "aggregate_incomplete_read")
        require(len(executed_reads(raw, {"safe_input": {"plan": plan}, "evidence_ref": raw["evidence_ref"]})) == 1,
                "aggregate_read_receipt_invalid")
    require(numeric.identity(plan) == tuple(spec["identity"]) and plan.get("http_method", "GET") == "GET"
            and not plan.get("steps") and not plan.get("function_parameters") and not plan.get("scope_relation_ref")
            and plan.get("plan_kind", "direct") == "direct" and not plan.get("top"), "aggregate_exact_scope_required")
    keys = spec["keys"]
    require(keys and set(keys) <= set(plan["select_fields"]), "aggregate_source_key_missing")
    require(len({numeric.key(row, keys) for row in rows}) == len(rows), "aggregate_duplicate_source_key")
    for f in plan.get("filters", []):
        require(f.get("operator", "eq") == "eq" and f.get("value") is not None
                and all(r.get(f["field"]) is not None and str(r[f["field"]]) == str(f["value"]) for r in rows),
                "aggregate_row_outside_scope")
    if numeric.identity(plan) == numeric.STOCK:
        require({"InventoryStockType", "InventorySpecialStockType", "Material"} <= set(keys)
                and all(r["InventoryStockType"] and r["Material"] for r in rows),
                "aggregate_stock_dimensions_missing")
        classes = {(r["InventoryStockType"], r["InventorySpecialStockType"]) for r in rows}
        require(spec["policy"] == "all_stock_including_special" or
                (spec["policy"] == "single_class" and len(classes) == 1),
                "aggregate_stock_scope_clarification_required")
    return plan, rows, {"technical_key": keys, "fields": spec["fields"]}, spec["policy"]


def evaluate(recipe, reads, plans):
    properties = output_properties(recipe)
    output = {k: None for k in properties}
    sources, scope, columns, metrics, records, calculations = {}, {}, {}, [], [], []
    missing = []
    try:
        for spec in recipe["sources"]:
            step = spec["step"]
            raw = reads[step]
            plan, rows, profile, decision = _read(spec, raw, plans[step])
            sources[step] = plan, rows, profile, decision
            scope[step] = {"filters": plan.get("filters", []), "policy": decision,
                           "evidence_refs": [raw["evidence_ref"]], "technical_key": spec["keys"]}
            for column in spec["columns"]:
                columns.setdefault(column["key"], column)
            if recipe.get("material"):
                output["material"] = rows[0]["Material"]
            for row in rows:
                require(all(k in row for k in spec["projection"]), "query_detail_field_missing")
                records.append({**{k: row[k] for k in spec["projection"]},
                                "source_step": step, "evidence_refs": [raw["evidence_ref"]]})
        for rule in recipe["calculations"]:
            step = rule["step"]
            ref = reads[step]["evidence_ref"]
            request = {**rule["request"], "evidence_ref": ref}
            _, proof = numeric.calculate(request, sources[step])
            calculations.append({**proof, "evidence_refs": [ref], "step": step})
            name = rule["metric"]
            for index, group in enumerate(proof["groups"]):
                label = " · ".join(f"{k}={v}" for k, v in group["group"].items())
                value = int(group["value"]) if request["operation"] == "count" else group["value"]
                if name:
                    output[name] = value
                    if rule.get("unit_metric"):
                        output[rule["unit_metric"]] = group["unit"]
                zh, en = ("记录数", "Record count") if request["operation"] == "count" else ("数量合计", "Total quantity")
                metrics.append({"id": name or f"group_{len(calculations)}_{index}",
                                "label": {"zh": f"{zh} {label}".strip(), "en": f"{en} {label}".strip()},
                                "value": value, "unit": group["unit"], "evidence_refs": [ref]})
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        code = str(exc)
        missing = [code if isinstance(exc, ValueError) and code.isidentifier() else "query_evidence_invalid"]
        # No partial totals, sample answers, fallbacks to exploratory reads or implicit zero.
        output = {k: None for k in properties}
        metrics, records, calculations = [], [], []
    complete = not missing
    title = ({"zh": "已按确认口径核对本次查询", "en": "Checked against the confirmed scope"} if complete
             else {"zh": "证据不足，无法确定结果", "en": "Insufficient evidence for a result"})
    all_stock = any(s["policy"] == "all_stock_including_special" for s in recipe["sources"])
    overview = ({"zh": "包含所选范围的全部库存类型及特殊库存。", "en": "All stock types including special stock within the selected scope."}
                if complete and all_stock else title)
    report = {"headline": title, "summary": title, "overview": overview, "tone": "success" if complete else "warning",
              "record_columns": list(columns.values()), "records": records, "metrics": metrics,
              "missing_evidence": missing, "source_complete": complete, "business_complete": complete,
              "limitations": ["source_completeness_not_overstated"]}
    if recipe.get("typed_records"):
        output.update(business_status="confirmed" if complete else "inconclusive", evidence_complete=complete)
    output.update(records=records, business_report=report, scope=scope, source_complete=complete,
                  business_complete=complete, missing_evidence=missing)
    if recipe["calculations"]:
        output["calculations"] = calculations
    return {"rule_id": OPERATION, "summary": title, "business_report": report, "workflow_output": output,
            "business_complete": complete, "source_complete": complete, "missing_evidence": missing}


def verify_trial(manifest, result):
    """Recalculate from owned evidence, including row/metric ownership in the rendered output."""
    from .engine import _default_presentation
    from .models import RunResult
    execution = manifest["execution"]
    recipe = execution["steps"][-1]["recipe"]
    reads = owned_reads(result["evidence"], run_id=result["run_id"])
    by_step = {v["evidence_binding"]["step_id"]: v for v in reads.values()}
    require(len(reads) == len(by_step) == len(recipe["sources"]), "conversion_read_count")
    plans = {k: v["evidence_binding"]["source_plan"] for k, v in by_step.items()}
    expected = evaluate(recipe, by_step, plans)["workflow_output"]
    require(expected["business_complete"] and result["workflow_output"] == expected,
            "conversion_business_result_changed")
    require([r["business_report"] for r in result["rule_results"] if r.get("business_report")]
            == [expected["business_report"]], "conversion_business_report_changed")
    rendered = _default_presentation(RunResult.model_validate(result), output_schema=execution["outputSchema"])
    require(rendered.model_dump(mode="json") == result["presentation"], "conversion_presentation_changed")
    for block in rendered.blocks:
        if block.type in ("table", "metrics", "key_value"):
            for item in (*block.rows, *block.metrics, *block.entries):
                require(bool(item.evidence_refs) and set(item.evidence_refs) <= reads.keys(),
                        "conversion_display_reference_missing")
    # GET /runs and its paged table rebuild the display from saved records.
    # Validate that second projection as well as the persisted presentation.
    from .business_result_display import project, table_page
    view = project(result, execution["outputSchema"])
    for index, block in enumerate(view["result"]["presentation"]["blocks"]):
        for kind in ("metrics", "entries", "rows"):
            for item in block.get(kind, []):
                refs = item.get("evidence_refs")
                require(bool(refs) and set(refs) <= reads.keys(), "conversion_display_reference_missing")
        if index in view["sources"]:
            records = expected["records"]
            require(view["sources"][index]["rows"] == records, "conversion_projection_changed")
            for offset in range(0, len(records), 200):
                page = table_page(view, index, offset=offset, limit=200)
                require([row.get("evidence_refs") for row in page["rows"]] ==
                        [row["evidence_refs"] for row in records[offset:offset+200]],
                        "conversion_display_reference_missing")


def execute(store, run_id, step, normalizer):
    # Only actual platform-owned reads from this immutable run. Never accept a
    # self-signed envelope or a historical evidence reference in rule arguments.
    from .engine import _render_template
    from .deterministic_projection import retain_account_item_dimensions
    record = store.get_run(run_id)
    manifest = store.get_agent_run_snapshot(run_id)["manifest"]
    validate(manifest)
    steps = manifest["execution"]["steps"]
    require(steps[-1] == step, "conversion_step_mismatch")
    reads = owned_reads(record.result.evidence, run_id=run_id)
    selected = {v["evidence_binding"]["step_id"]: v for v in reads.values()}
    plans = {}
    for source in steps[:-1]:
        plan = _render_template(source["request"], {"input": record.input})["plan"]
        plan = retain_account_item_dimensions(normalizer.normalize_plan(plan))
        name = source["id"]
        require(name in selected and selected[name]["evidence_binding"]["source_plan"] == plan,
                "conversion_read_plan_mismatch")
        plans[name] = plan
    require(len(reads) == len(plans) and list(plans) == [s["step"] for s in step["recipe"]["sources"]],
            "conversion_read_owner_mismatch")
    return evaluate(step["recipe"], selected, plans)
