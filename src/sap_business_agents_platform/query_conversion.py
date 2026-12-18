"""Compile only final, bound, independently replayable facts into a draft.

The receipts are provenance. Only a versioned recipe (never saved rows, an
old total, a model formula or an authorization token) is executable.
"""
from __future__ import annotations

import hashlib
import json
import re

from . import converted_query as fixed, numeric_aggregation as numeric
from .harness import HarnessToolBroker, _public_skill_contract
from .report_scope import refs_in_report
from .source_semantics import digest

MESSAGES = {
    "unverified_source": "缺少可重放的最终报告、口径或证据回执，请核实来源。",
    "source_changed": "报告、执行计划或证据与已确认的记录不一致，请重新确认查询。",
    "evidence_incomplete": "来源记录或业务证据不完整，需补齐后重新核对。",
    "reinterpretation": "结果引用前一轮读取，需复核本轮解释与原口径是否一致。",
    "dependency_missing": "最终结果引用的读取无法唯一对应到已完成的只读调用。",
    "source_relation": "存在跨来源取值、配置证明或前置依赖，需补充可执行的关联规则。",
    "skill_contract": "缺少可核对的只读 Skill 契约或受保护的参数，需重新绑定。",
    "skill_projection": "已保留 Skill 调用，需定义公开输出与业务字段的映射，禁止引用受限原文。",
    "calculation": "计算回执不能用当前确定性规则复算，需明确操作、分组、数量字段和单位。",
    "money": "金额、币种或财务分类证明需要专用规则，不能当作普通数量汇总。",
    "scope": "来源范围、筛选参数或业务分类无法安全转换，请补充口径。",
    "projection": "报告中存在未转换的业务判断、叙述或未绑定的明细列，请定义输出规则。",
    "equivalence": "同证据回放与原始计算或明细不一致，禁止沿用原结论。",
    "clarification": "仍有待回答的业务澄清问题。",
    "input_binding": "参数化后无法还原原始请求，请检查输入与固定筛选条件。",
}


def scope_receipt(run):
    presentation = run.result.presentation if run.result else None
    verification = getattr(presentation, "verification", None) or getattr(run.result, "verification", None)
    return getattr(verification, "scope_receipt", None) or {}


def dependencies(run):
    """Include transitive proof roles, never silently promote exploration."""
    receipt = scope_receipt(run)
    roles = receipt.get("roles") or {}
    refs = {k for k, role in roles.items() if role in ("final", "prerequisite", "configuration")}
    presentation = getattr(run.result, "presentation", None)
    if presentation:
        from .harness import _presentation_evidence_refs
        refs.update(_presentation_evidence_refs(presentation))
        if getattr(presentation, "schema_version", "") == "2.0":
            refs.update(refs_in_report(presentation))
    refs.update(receipt.get("covering_evidence_refs") or [])
    for proof in receipt.get("aggregations") or []:
        if isinstance(proof, dict):
            refs.add((proof.get("request") or {}).get("evidence_ref"))
    return {ref for ref in refs if ref and roles.get(ref) != "exploration"}


def safe_skill_input(value):
    """Omit runtime secrets entirely, including masked placeholders."""
    if isinstance(value, dict):
        return {k: safe_skill_input(v) for k, v in value.items()
                if not re.search(r"password|secret|token|cookie|authorization|api_?key|receipt_reference|credential", k, re.I)
                and v not in ("[REDACTED]", "<redacted>")}
    if isinstance(value, list):
        return [safe_skill_input(item) for item in value]
    return value


def skill_matches(step, skill):
    pin = step.get("sourceContractDigest")
    return not pin or digest(_public_skill_contract(skill)) == pin


class _SavedReport(HarnessToolBroker):
    """Read-only historical check. No SDK session, handoff, reissue or new approval."""

    def source_reassessment(self, run_id, *, for_handoff=False):
        # A closed run cannot issue a reassessment. Only literal row proofs
        # without any classification, population or configuration dependency
        # can be independently verified here.
        calls = self.store.list_harness_tool_calls(run_id)
        for call in calls:
            output = call.get("output") or {}
            proof = output.get("_source_reassessment") or {}
            if (output.get("source_semantics") or proof.get("receipts") or proof.get("population")
                    or call["tool_name"] == "sap_financial_classification_read"):
                raise ValueError("source_relation")
        numeric.require(not self._configuration_proofs(run_id), "source_relation")
        return {}, {"receipts": []}

    def report_contract(self, run_id):
        from .runtime_report_contract import contract_file, freeze, MAX_CONTRACT_BYTES
        state = self.store.get_harness_state(run_id)
        run = self.store.get_run(run_id)
        contract = state["report_contract"]
        meta = state["report_contract_file"]
        path = contract_file(self.settings.data_root, run_id)
        numeric.require(not path.is_symlink() and path.resolve().is_relative_to(self.settings.data_root.resolve()),
                        "source_changed")
        with path.open("rb") as stream:
            raw = stream.read(MAX_CONTRACT_BYTES + 1)
        numeric.require(len(raw) <= MAX_CONTRACT_BYTES and hashlib.sha256(raw).hexdigest() == meta["sha256"]
                        and contract == json.loads(raw) and contract["digest"] == meta["digest"]
                        and contract["digest"] == digest({k: v for k, v in contract.items() if k != "digest"}),
                        "source_changed")
        runtime = run.result.runtime or run.runtime
        expected = freeze(run_id, self._run_request_digest(run_id, state),
                          runtime.model_dump(mode="json") if runtime else None, platform_delivery=True)
        # A prior checker build is historical provenance only. Require the same
        # schema, request, runtime, policy and delivery protocol, then re-verify
        # every claim and receipt below using the *current* checker.
        def body(value):
            return {k: v for k, v in value.items() if k not in ("checker_binding", "digest")}
        numeric.require(bool(contract.get("checker_binding")), "source_changed")
        changed = {k for k in set(expected["checker_binding"]) | set(contract["checker_binding"])
                   if expected["checker_binding"].get(k) != contract["checker_binding"].get(k)}
        # Verified historical inventory reports before preview-resubmission support.
        # Only these exact predecessor files may differ; _verify rechecks all proofs.
        previous = {"report_verification.py": "4bf2a66a90606049f459cf7197d7a5e657e3935116265b33b4bd9bc325f37489"}
        numeric.require(all(k == "models.py" or (k in previous and contract["checker_binding"].get(k) == previous[k])
                            for k in changed), "source_changed")
        numeric.require(body(expected) == body(contract), "source_changed")
        return contract


def _verify(broker, run):
    from .runtime_report_delivery import bound_payload
    from .report_verification import verify
    from .runtime_money import monetary_request
    report = run.result.presentation
    payload = bound_payload(broker, run.run_id)
    numeric.require(payload["status"] == "completed" and payload["business_complete"]
                    and payload["source_complete"] and not payload["missing_evidence"], "evidence_incomplete")
    numeric.require(payload["presentation"] == report.model_dump(mode="json")
                    and report.verification == run.result.verification, "source_changed")
    errors, _, checked = verify(broker, run.run_id, report, required=monetary_request(run.query))
    numeric.require(not errors and checked == report.verification, "source_changed")
    numeric.require(checked.coverage.status == checked.business_facts.status == "verified"
                    and not checked.scope_receipt["issues"], "evidence_incomplete")
    return checked.scope_receipt


def _rules(proofs, by_ref):
    result, counts = [], {"sum": 0, "count": 0}
    for proof in proofs:
        spec = proof["request"]
        ref = spec["evidence_ref"]
        numeric.require(numeric.VALIDATOR.is_valid([spec]) and ref in by_ref, "calculation")
        request = {k: v for k, v in spec.items() if k != "evidence_ref"}
        op = spec["operation"]
        metric, unit, suffix = None, None, ""
        if not spec["group_by"]:
            counts[op] += 1
            suffix = "" if counts[op] == 1 else "_" + str(counts[op])
            metric = ("total_quantity" if op == "sum" else "record_count") + suffix
            unit = "unit" + suffix if op == "sum" else None
        result.append({"request": request, "operation": op, "step": by_ref[ref]["id"],
                       "metric": metric, "unit_metric": unit, "suffix": suffix})
    return result


def _columns(block):
    # The validator has already proven every displayed value and full row set.
    # Keep only uniform direct bindings; row-specific formulas require review.
    numeric.require(block.type == "table" and block.rows and not block.display_truncated
                    and not block.row_set_binding and not block.fact_rule, "projection")
    refs, columns = set(), []
    for column in block.columns:
        bindings = [r.value_bindings.get(column.key) for r in block.rows]
        numeric.require(all(b and b.kind == "source" and b.source_field and not b.currency_field
                            and b.source_field == bindings[0].source_field for b in bindings), "projection")
        refs.update(b.evidence_ref for b in bindings)
        columns.append({"key": bindings[0].source_field, "label": column.label.model_dump(mode="json"),
                        "format": column.format})
    numeric.require(len(refs) == 1 and columns, "projection")
    return next(iter(refs)), columns


def _compile(broker, run, by_ref, receipt):
    proofs = receipt.get("aggregations", [])
    numeric.require(not receipt["answer_scope"]["categories"], "scope")
    rules = _rules(proofs, by_ref)
    tables = {}
    for block in run.result.presentation.blocks[len(proofs):]:
        ref, columns = _columns(block)
        numeric.require(ref not in tables and ref in by_ref, "projection")
        tables[ref] = columns
    numeric.require(set(tables) | {p["request"]["evidence_ref"] for p in proofs} == set(by_ref), "projection")
    specs, reads, plans = [], {}, {}
    for ref, step in by_ref.items():
        plan, rows, profile, decision = numeric.source(broker, run.run_id, ref)
        raw, _ = broker._read_evidence(run.run_id, ref)
        numeric.require(plan == step["plan"] and digest(raw) == receipt["evidence_digests"][ref]
                        and raw.get("data", {}).get("results") == rows, "source_changed")
        numeric.require(not raw.get("source_semantics") and set(profile["technical_key"]) <= set(plan["select_fields"]),
                        "scope")
        key = step["id"]
        policy = ("single_class" if decision == "single_class" else "all_stock_including_special"
                  if numeric.identity(plan) == numeric.STOCK else "all_matching_rows")
        columns = tables.get(ref, [])
        fields = [c["key"] for c in columns] + profile["technical_key"]
        for r in rules:
            if r["step"] == key and r["operation"] == "sum":
                fields += [r["request"]["field"], r["request"]["unit_field"], "Material"]
        fields = list(dict.fromkeys(fields))
        numeric.require(set(fields) <= set(plan["select_fields"]), "projection")
        specs.append({"step": key, "identity": list(numeric.identity(plan)), "keys": profile["technical_key"],
                      "fields": {k: {"data_type": profile["fields"][k].get("data_type")} for k in fields},
                      "policy": policy, "columns": columns, "projection": fields})
        reads[key] = {**raw, "evidence_ref": ref}
        plans[key] = plan
    recipe = {"version": fixed.VERSION, "sources": specs, "calculations": rules,
              "material": len(specs) == 1 and "Material" in specs[0]["keys"] and
                          any(f["field"] == "Material" for f in next(iter(plans.values())).get("filters", []))}
    replay = fixed.evaluate(recipe, reads, plans)
    out = replay["workflow_output"]
    numeric.require(replay["business_complete"], "equivalence")
    numeric.require([{k: p[k] for k in ("request", "groups", "source_rows", "technical_key", "plan_digest")}
                     for p in proofs] ==
                    [{k: p[k] for k in ("request", "groups", "source_rows", "technical_key", "plan_digest")}
                     for p in out.get("calculations", [])], "equivalence")
    for ref, columns in tables.items():
        spec = next(s for s in specs if s["step"] == by_ref[ref]["id"])
        block = next(b for b in run.result.presentation.blocks[len(proofs):] if _columns(b)[0] == ref)
        expected = {tuple(row.value_bindings[block.columns[0].key].source_key[k] for k in spec["keys"])
                    for row in block.rows}
        actual = {numeric.key(r, spec["keys"]) for r in out["records"] if r["source_step"] == spec["step"]}
        numeric.require(expected == actual and len(expected) == len(block.rows), "equivalence")
    return recipe


def _gap(info, code, target=""):
    message = MESSAGES[code] + (f" [{target}]" if target else "")
    issue = {"code": "conversion_" + code, "message": message, "path": "/manifest/authoring/conversion"}
    if issue not in info["gaps"]:
        info["gaps"].append(issue)


def _skill_contract(calls, step):
    entries = [s for c in calls if c["status"] == "completed" and c["tool_name"] == "list_all_approved_skills"
               if (c.get("output") or {}).get("ok") is True
               for s in c["output"].get("skills", []) if s.get("skill_id") == step["skill_id"]]
    if not entries or any(s != entries[0] for s in entries):
        return None
    skill = entries[0]
    if not all(skill.get(k) is True for k in ("read_only", "validated", "available")):
        return None
    from jsonschema import Draft202012Validator
    if not isinstance(skill.get("input_schema"), dict) or not Draft202012Validator(skill["input_schema"]).is_valid(step["input"]):
        return None
    return digest(skill)


def analyze(settings, store, run, plan, *, incomplete=False, clarification=False):
    receipt = scope_receipt(run)
    info = {"version": fixed.VERSION, "status": "needs_review", "dependencies": [],
            "gaps": [], "scope_receipt": receipt.get("receipt_ref"), "source_run": run.run_id,
            "calculation_refs": [p.get("calculation_ref") for p in receipt.get("aggregations", []) if isinstance(p, dict)]}
    if incomplete:
        _gap(info, "evidence_incomplete")
    if clarification:
        _gap(info, "clarification")
    if plan.get("kind") != "sap_business_agents_harness":
        _gap(info, "unverified_source")
        return info, None
    if plan.get("source_run_id") != run.run_id:
        _gap(info, "reinterpretation")
    calls = store.list_harness_tool_calls(plan["source_run_id"])
    refs = dependencies(run)
    roles = receipt.get("roles") or {}
    by_ref = {}
    if not receipt or not refs or not receipt.get("receipt_ref"):
        _gap(info, "unverified_source")
    info["calculations"] = []
    for proof in receipt.get("aggregations") or []:
        request = proof.get("request") if isinstance(proof, dict) else None
        if not numeric.VALIDATOR.is_valid([request]):
            _gap(info, "calculation")
        else:
            info["calculations"].append(request)
    for step in plan["steps"]:
        ref = step.get("source_evidence_ref")
        owners = [c for c in calls if c["status"] == "completed" and c.get("evidence_ref") == ref
                  and (c.get("output") or {}).get("ok") is True
                  and c["tool_name"] in ("sap_query_execute", "sap_skill_execute")]
        entry = {"step": step["id"], "role": roles.get(ref, "unverified"), "evidence_ref": ref}
        if len(owners) != 1 or ref in by_ref or ref not in refs:
            _gap(info, "dependency_missing", step["id"])
        else:
            entry["call_id"] = owners[0]["call_id"]
        by_ref[ref] = step
        if step["tool"] == "skill":
            pin = _skill_contract(calls, step)
            entry.update(skill_id=step["skill_id"], contract_digest=pin, input_digest=digest(step["input"]))
            if (not pin or len(owners) != 1 or owners[0]["tool_name"] != "sap_skill_execute"
                    or owners[0]["safe_input"].get("skill_id") != step["skill_id"]
                    or owners[0]["safe_input"].get("input") != step["input"]):
                _gap(info, "skill_contract", step["id"])
            _gap(info, "skill_projection", step["skill_id"])
        else:
            entry.update(identity=list(numeric.identity(step["plan"])), plan_digest=digest(step["plan"]))
            if step["plan"].get("scope_relation_ref") or step["plan"].get("steps"):
                _gap(info, "source_relation", step["id"])
            if len(owners) == 1 and (owners[0]["tool_name"] != "sap_query_execute"
                    or owners[0]["safe_input"].get("plan") != step["plan"]):
                _gap(info, "source_changed", step["id"])
        info["dependencies"].append(entry)
    for ref in sorted(refs - by_ref.keys()):
        _gap(info, "dependency_missing", ref if re.fullmatch(r"ev_[a-f0-9]{24}", ref) else "")
    if any(role not in ("final", "exploration") for role in roles.values()):
        _gap(info, "source_relation")
    verification = getattr(run.result, "verification", None)
    if verification and any(d.status != "not_requested" for d in (verification.summary_amounts, verification.detail_amounts)):
        _gap(info, "money")
    if verification and verification.business_facts.status in ("needs_evidence", "failed"):
        _gap(info, "projection")
    if verification and verification.coverage.status in ("needs_evidence", "failed"):
        _gap(info, "scope")
    if not info["gaps"]:
        try:
            broker = _SavedReport(settings, store, None, None)
            checked = _verify(broker, run)
            numeric.require(checked == receipt, "source_changed")
            recipe = _compile(broker, run, by_ref, checked)
            info.update(status="converted", equivalent_on_saved_evidence=True,
                        answer_scope_digest=digest(checked["answer_scope"]),
                        decision_digests=[p.get("decision") for p in checked.get("aggregations", [])])
            return info, recipe
        except (ValueError, RuntimeError, OSError, KeyError, IndexError, AttributeError, TypeError) as exc:
            code = str(exc)
            if code.startswith(("aggregate_", "quantity_")):
                _gap(info, "calculation", code if code.isidentifier() else "")
            else:
                _gap(info, code if code in MESSAGES else "unverified_source")
    return info, None


def install(manifest, info, recipe, *, inputs=None):
    """Attach the recipe before storage; unresolved conversions remain editable."""
    from .manifests import derive_output_display
    manifest["authoring"]["conversion"] = info
    execution = manifest["execution"]
    reads = execution["steps"][:-1]
    if recipe:
        from .engine import _render_template
        try:
            for step, dependency in zip(reads, info["dependencies"], strict=True):
                rendered = _render_template(step["request"], {"input": inputs or {}})
                numeric.require(digest(rendered["plan"]) == dependency["plan_digest"], "input_binding")
        except (KeyError, TypeError, ValueError):
            _gap(info, "input_binding")
            info.update(status="needs_review", equivalent_on_saved_evidence=False)
            recipe = None
    if not recipe:
        for step, dependency in zip(reads, info["dependencies"]):
            if dependency.get("contract_digest"):
                step["sourceContractDigest"] = dependency["contract_digest"]
        for locale, prefix in (("zh", "待补齐的转换项"), ("en", "Unresolved conversion")):
            manifest["guardrails"][locale].extend(
                f"{prefix} · {issue['message'] if locale == 'zh' else issue['code']}" for issue in info["gaps"])
        return
    recipe["typed_records"] = True
    properties = fixed.output_properties(recipe)
    if not inputs:
        # A fixed scope is not a free-text input. Do not imply users can
        # change it with a natural language prompt ignored by the executor.
        execution["inputSchema"].update(properties={}, required=[])
        manifest["inputs"] = {"zh": [], "en": []}
    execution.update(steps=[*reads, {"id": fixed.RULE, "executor": "rule", "operation": fixed.OPERATION,
                                   "recipe": recipe}],
                     outputSchema={"type": "object", "properties": properties, "required": list(properties),
                                   "additionalProperties": False},
                     outputMapping={k: "{{steps." + fixed.RULE + ".output.workflow_output." + k + "}}" for k in properties})
    specs = recipe["sources"]
    execution["acceptance"].update(fixed.acceptance_definition(recipe, reads))
    manifest["outputs"] = derive_output_display(execution["outputSchema"])
    manifest["tables"] = []
    module = manifest["module"]
    domains = {"MM": "Materials Management", "SD": "Sales and Distribution", "FI": "Financial Accounting",
               "CO": "Controlling", "PP": "Production Planning"}
    if module in domains:
        manifest.update(owner=domains[module], sapModules=[module])
    stock = len(specs) == 1 and tuple(specs[0]["identity"]) == numeric.STOCK
    if stock and "total_quantity" in properties:
        manifest["title"] = {"zh": "物料库存总量查询", "en": "Material stock total"}
    operations = [" · ".join(s["identity"]) for s in specs]
    manifest["workflow"][0]["operations"] = {
        "zh": ["按已确认的筛选条件只读查询 " + s for s in operations],
        "en": ["Read using the confirmed filters for " + s for s in operations]}
    zh = ["核对当前读取、筛选范围、完整分页和唯一业务行键。证据不足时不输出部分合计。"]
    en = ["Verify the current reads, filters, complete pages and unique row keys. Withhold unproved totals."]
    if any(s["policy"] == "all_stock_including_special" for s in specs):
        zh.append("包含所选范围内全部库存类型及特殊库存。")
        en.append("Include all stock types and special stock in the selected scope.")
    if any(s["policy"] == "single_class" for s in specs):
        zh.append("仅能在单一库存类别内计算，遇到混合类别需重新确认。")
        en.append("Require a single stock class. Mixed classes need clarification.")
    for rule in recipe["calculations"]:
        request = rule["request"]
        fields = ", ".join(request["group_by"])
        label = (request.get("field") or "") + " / " + (request.get("unit_field") or "")
        zh.append(("仅对同物料同单位的数量精确求和 " + label if rule["operation"] == "sum" else "统计记录数")
                  + ("，分组字段 " + fields if fields else "，范围为全部匹配记录。"))
        en.append(("Sum exact quantities for one material and unit " + label if rule["operation"] == "sum" else "Count rows")
                  + (" grouped by " + fields if fields else " across all matching records."))
    manifest["workflow"][1].update(
        title={"zh": "核对证据并生成业务结果", "en": "Verify evidence and compute business results"},
        executionStepIds=[fixed.RULE], operations={"zh": zh, "en": en},
        tools=[{"name": fixed.OPERATION, "kind": "Local deterministic rule",
                "purpose": {"zh": "按已确认的口径计算并展示结果。", "en": "Apply the confirmed business rules."}}])
    manifest["guardrails"]["zh"].extend(zh)
    manifest["guardrails"]["en"].extend(en)
    info["signature"] = fixed.signature(execution)
    return recipe
