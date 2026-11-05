"""Deployment-reviewed business definitions, never candidate self-approval.

Local proofs bind exact owned reads, historical policy applicability and review
material. This module performs no SDK/SAP calls and grants no read permission.
An empty registry deliberately leaves invoice-universe questions unproved.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import date
from pathlib import Path

from .source_semantics import digest

ROOT = Path(__file__).resolve().parents[2]
PATH = ROOT / "config/business-definitions.json"
VERSION = "sapba.business-definitions/1"
PROOF_VERSION = "sapba.business-definition-proof/1"
INPUT = "business_definition_proofs"


def requirements(manifest):
    values = ((manifest.get("execution") or {}).get("acceptance") or {}).get("businessDefinitions", [])
    if (not isinstance(values, list) or len(values) > 20
            or any(not isinstance(v, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", v) for v in values)
            or len(set(values)) != len(values)):
        raise ValueError("business_definition_requirements_invalid")
    return values


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("business_definition_date_invalid")
    date.fromisoformat(value)
    return value


def _file(root, relative, expected):
    if not isinstance(relative, str) or not relative or not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{64}", expected):
        raise ValueError("business_definition_review_required")
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()) or path.is_absolute() and Path(relative).is_absolute():
        raise ValueError("business_definition_review_path_invalid")
    if any(p.is_symlink() for p in (path, *path.parents) if p.is_relative_to(root)):
        raise ValueError("business_definition_review_path_invalid")
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError("business_definition_review_changed")


def catalog(path=None, *, root=None):
    root = Path(root or ROOT)
    path = Path(path or (root / "config/business-definitions.json"))
    if path.is_symlink():
        raise ValueError("business_definition_registry_invalid")
    value = json.loads(path.read_bytes())
    if (not isinstance(value, dict) or set(value) != {"version", "definitions"}
            or value["version"] != VERSION or not isinstance(value["definitions"], list)):
        raise ValueError("business_definition_registry_invalid")
    ids = set()
    for record in value["definitions"]:
        expected = {"id", "requirement", "source_id", "system_context_digest", "company_codes", "valid_from", "valid_to",
                    "date_field", "company_field", "exhaustive", "review_reference", "review_sha256", "rules"}
        if (not isinstance(record, dict) or set(record) != expected or record.get("id") in ids
                or any(not isinstance(record.get(k), str) or not record[k].strip()
                       for k in ("id", "requirement", "source_id", "date_field", "company_field"))
                or not re.fullmatch("[0-9a-f]{64}", str(record["system_context_digest"]))
                or record["exhaustive"] is not True or not isinstance(record["company_codes"], list)
                or not record["company_codes"] or len(set(record["company_codes"])) != len(record["company_codes"])
                or any(not isinstance(v, str) or not v for v in record["company_codes"])
                or _day(record["valid_from"]) > _day(record["valid_to"])):
            raise ValueError("business_definition_registry_invalid")
        _file(root, record["review_reference"], record["review_sha256"])
        rules = record["rules"]
        if not isinstance(rules, list) or not rules or len(rules) > 100:
            raise ValueError("business_definition_rules_invalid")
        for rule in rules:
            if (not isinstance(rule, dict) or set(rule) != {"when", "classification"}
                    or rule["classification"] not in {"included", "excluded"}
                    or not isinstance(rule["when"], dict) or not rule["when"]
                    or any(not isinstance(k, str) or not k.isidentifier() or not isinstance(v, list) or not v
                           or any(type(x) not in (str, int, bool) for x in v) for k, v in rule["when"].items())):
                raise ValueError("business_definition_rules_invalid")
        ids.add(record["id"])
    body = {**value, "implementation_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    return {**copy.deepcopy(body), "digest": digest(body)}


def preflight_issues(manifest):
    try:
        required = requirements(manifest)
        if not required:
            return []
        frozen = catalog()
        missing = sorted(set(required) - {d["requirement"] for d in frozen["definitions"]})
        return [{"code": "business_definition_review_required", "path": "/execution/acceptance/businessDefinitions",
                 "requirements": missing,
                 "message": {"zh": "完整业务定义缺少可追溯的审核材料；可保存草稿，不能据此启动正式验收。",
                             "en": "The exhaustive business definition has no traceable review; the draft may be saved but formal acceptance is blocked."}}] if missing else []
    except (ValueError, OSError, TypeError, KeyError) as exc:
        return [{"code": str(exc) if isinstance(exc, ValueError) else "business_definition_review_unavailable",
                 "path": "/execution/acceptance/businessDefinitions",
                 "message": {"zh": "业务定义证明无法核对，不能将观察到的类型当作完整范围。",
                             "en": "Business-definition evidence cannot be verified; observed types do not establish exhaustive scope."}}]


def compile_definition(manifest):
    required = requirements(manifest)
    if not required:
        return {}  # Preserve the complete legacy compiled representation.
    frozen = catalog()
    return {"business_definition_requirements": required, "business_definition_digest": frozen["digest"],
            "business_definition_policies": [copy.deepcopy(p) for p in frozen["definitions"] if p["requirement"] in required]}


def context_digest(settings):
    path = getattr(settings, "sap_env_file", None)
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() if path and Path(path).is_file() and not Path(path).is_symlink() else None


def input_reads(value, owned):
    refs = set()
    def walk(item):
        if isinstance(item, dict):
            if "evidence_binding" in item:
                refs.add(item["evidence_ref"])
            else:
                for child in item.values(): walk(child)
        elif isinstance(item, list):
            for child in item: walk(child)
    walk(value)
    if not refs <= owned.keys():
        raise ValueError("business_definition_input_unowned")
    return {k: v for k, v in owned.items() if k in refs}


def _rows(payload):
    data = payload.get("data")
    complete = payload.get("source_complete") is True and payload.get("ok") is True
    for node in (payload, data, *(payload.get("step_results") or {}).values()):
        if isinstance(node, dict) and (node.get("source_complete") is False or node.get("paging_complete") is False
                or any(node.get(k) for k in ("source_truncated", "truncated", "has_more", "bounded", "restricted_artifact_ref", "__next", "@odata.nextLink"))):
            complete = False
    rows = data.get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        return [], False
    if "row_count" in payload and (type(payload["row_count"]) is not int or payload["row_count"] != len(rows)):
        complete = False
    statistics = payload.get("statistics") or {}
    if "total_count" in statistics and (type(statistics["total_count"]) is not int or statistics["total_count"] != len(rows)):
        complete = False
    return rows, complete


def make_proofs(owned, *, run_id, required, frozen, system_context):
    """Called only after owned_reads/verify_inputs, not with a candidate registry."""
    if digest({k: v for k, v in frozen.items() if k != "digest"}) != frozen.get("digest"):
        raise ValueError("business_definition_binding_changed")
    result = []
    for requirement in required:
        for ref, payload in sorted(owned.items()):
            rows, complete = _rows(payload)
            semantics = payload.get("source_semantics") or []
            assessment = semantics[0] if len(semantics) == 1 else {}
            keys = assessment.get("technical_key") or []
            source_id = assessment.get("source_id")
            records, gaps, used, seen = [], [], set(), set()
            if not complete or not source_id or not keys or assessment.get("source_complete") is not True or assessment.get("row_count") != len(rows):
                gaps.append("business_definition_source_unproved")
            for row in rows:
                key = [row.get(k) for k in keys]
                classification, policies = "unknown", []
                if not keys or any(type(v) not in (str, int) or str(v) == "" for v in key) or digest(key) in seen:
                    gaps.append("business_definition_key_invalid")
                else:
                    seen.add(digest(key))
                    for policy in frozen["definitions"]:
                        if (policy["requirement"] != requirement or policy["source_id"] != source_id
                                or not system_context or policy["system_context_digest"] != system_context
                                or row.get(policy["company_field"]) not in policy["company_codes"]):
                            continue
                        from .source_semantics import day as source_day
                        parsed = source_day(row.get(policy["date_field"]))
                        if parsed is None:
                            continue
                        day = parsed.isoformat()
                        if policy["valid_from"] <= day <= policy["valid_to"]:
                            policies.append(policy)
                    if len(policies) == 1:
                        policy = policies[0]
                        matches = [rule for rule in policy["rules"] if all(field in row and
                            any(type(row[field]) is type(v) and row[field] == v for v in values)
                            for field, values in rule["when"].items())]
                        if len(matches) == 1:
                            classification = matches[0]["classification"]
                            used.add(policy["id"])
                if classification == "unknown":
                    gaps.append("business_definition_record_unproved")
                records.append({"source_key": key, "row_digest": digest(row), "classification": classification})
            # Empty read alone cannot approve an absent definition.
            if not any(p["requirement"] == requirement for p in frozen["definitions"]):
                gaps.append("business_definition_review_required")
            if not rows:
                plan = (payload.get("evidence_binding") or {}).get("source_plan") or {}
                applicable = []
                for policy in frozen["definitions"]:
                    filters = plan.get("filters") or []
                    companies = [f.get("value") for f in filters if f.get("field") == policy["company_field"] and f.get("operator", "eq") == "eq"]
                    cutoffs = [f.get("value") for f in filters if f.get("field") == policy["date_field"] and f.get("operator") == "le"]
                    if (policy["requirement"] != requirement or policy["source_id"] != source_id
                            or policy["system_context_digest"] != system_context or len(companies) != 1
                            or companies[0] not in policy["company_codes"] or len(cutoffs) != 1):
                        continue
                    try:
                        cutoff = _day(cutoffs[0])
                    except ValueError:
                        continue
                    if policy["valid_from"] <= cutoff <= policy["valid_to"]:
                        applicable.append(policy)
                if len(applicable) != 1:
                    gaps.append("business_definition_empty_scope_unproved")
                else:
                    used.add(applicable[0]["id"])
            body = {"version": PROOF_VERSION, "run_id": run_id, "requirement": requirement,
                    "registry_digest": frozen["digest"], "system_context_digest": system_context,
                    "source_ref": ref, "source_digest": digest(payload), "source_id": source_id,
                    "technical_key": keys, "records": records, "definition_ids": sorted(used),
                    "review_references": [p["review_reference"] for p in frozen["definitions"] if p["id"] in used],
                    "evidence_gap_codes": sorted(set(gaps)), "verified": not gaps}
            result.append({**body, "evidence_ref": "ev_definition_" + digest(body).split(":")[-1]})
    return result


def verify_saved(proofs, *, owned, run_id, required, frozen, system_context):
    refs = {p.get("source_ref") for p in proofs if isinstance(p, dict)}
    if not refs <= owned.keys() or proofs != make_proofs({k: v for k, v in owned.items() if k in refs},
            run_id=run_id, required=required, frozen=frozen, system_context=system_context):
        raise ValueError("business_definition_proof_binding_mismatch")


def verify_completion(output, proofs, required):
    """A local rule cannot turn absent approval into a complete business claim."""
    from .deterministic_result import completion
    if completion(output)["business_complete"] is True:
        for requirement in required:
            relevant = [p for p in proofs if p.get("requirement") == requirement]
            if not relevant or any(p.get("verified") is not True for p in relevant):
                raise ValueError("business_definition_complete_unproved")


def projection_issues(broker, run_id, spec, projection, contexts, reassessment):
    """The same reviewed predicates check independent SDK report facts.

    No candidate rules or trial outputs are consulted, and no read is issued.
    Only an owned full primary (or proved population receipt) can define the
    denominator. SDK-specific response formats never decide invoice scope.
    """
    required = spec.get("business_definition_requirements") or []
    if not required:
        return []
    def problem(code, path="/acceptance_projection"):
        return {"code": code, "path": path, "constraint": "reviewed_business_definition",
                "repair_action": "Use the frozen reviewed definition and complete owned primary population. Keep unknowns and evidence gaps; never infer an exhaustive invoice universe from observed document types."}
    try:
        frozen = catalog()
        if frozen["digest"] != spec.get("business_definition_digest"):
            return [problem("business_definition_binding_changed")]
        calls = [c for c in broker.store.list_harness_tool_calls(run_id)
                 if c.get("status") == "completed" and c.get("tool_name") == "sap_query_execute"]
        population = reassessment.get("population") or {}
        primary = next((c for c in calls if c.get("call_id") == population.get("primary_call_id")), None)
        if primary is None and len(calls) == 1:
            primary = calls[0]
        if primary is None or len(contexts) != 1:
            return [problem("business_definition_primary_unproved")]
        from .report_verification import evidence
        call, rows = evidence(broker, run_id, primary["evidence_ref"])
        from .source_semantics import assess
        state = broker.store.get_harness_state(run_id)
        details = assess(call["safe_input"]["plan"], rows, state["source_semantics_catalog"], source_complete=True,
                         configurations=broker._configuration_proofs(run_id), definition=spec.get("source_semantics"))
        if (details is None or details["source_id"] != contexts[0].get("source_id")
                or details["technical_key"] != contexts[0].get("technical_key")):
            return [problem("business_definition_source_unproved")]
        ref = call["evidence_ref"]
        payload = {"ok": True, "source_complete": True, "row_count": len(rows),
                   "data": {"results": rows}, "source_semantics": [details],
                   "evidence_binding": {"source_plan": call["safe_input"]["plan"]}}
        proofs = make_proofs({ref: payload}, run_id=run_id, required=required, frozen=frozen,
                             system_context=context_digest(broker.settings))
        if any(not p["verified"] for p in proofs) or not proofs:
            return [problem("business_definition_record_unproved")]
        if not isinstance(projection, dict) or not isinstance(projection.get("records"), list):
            return [problem("business_definition_projection_missing")]
        keys = spec.get("business_definition_keys") or []
        if len(keys) != len(contexts[0]["technical_key"]):
            return [problem("business_definition_key_mapping_unproved")]
        records = projection["records"]
        issues = []
        history = {tuple(str(v) for v in r["source_key"]): r for r in details["records"]}
        for proof in proofs:
            if proof["requirement"] != "supplier_invoice":
                return [problem("business_definition_projection_unsupported")]
            expected = {tuple(str(v) for v in r["source_key"]): r["classification"] for r in proof["records"]}
            actual_keys = [tuple(str(r.get(k, "")) for k in keys) for r in records]
            if len(set(actual_keys)) != len(actual_keys) or set(actual_keys) != set(expected):
                return [problem("business_definition_population_mismatch")]
            for index, (key, record) in enumerate(zip(actual_keys, records)):
                label = {"included": "invoice", "excluded": "not_invoice"}[expected[key]]
                if record.get("invoice_scope_status") != label:
                    issues.append(problem("business_definition_classification_mismatch", f"/acceptance_projection/records/{index}/invoice_scope_status"))
            contributors = [key for key, classification in expected.items() if classification == "included"]
            count = (sum(history[k]["historical_status"] == "open_at_cutoff" for k in contributors)
                     if all(history.get(k, {}).get("historical_status") in {"open_at_cutoff", "cleared_at_cutoff", "not_applicable"}
                            and history[k].get("record_kind") != "unknown" for k in contributors) else None)
            actual_count = (projection.get("metrics") or {}).get("open_invoice_count")
            if type(actual_count) is not type(count) or actual_count != count:
                issues.append(problem("business_definition_metric_mismatch", "/acceptance_projection/metrics/open_invoice_count"))
        return issues
    except (ValueError, OSError, TypeError, KeyError):
        return [problem("business_definition_evidence_unavailable")]
