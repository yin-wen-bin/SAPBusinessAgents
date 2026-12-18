"""Question-bound coverage receipts. Narrower reads cannot redefine a question."""
import re

from .models import VerificationDimension
from .source_semantics import digest


def confirmed_scope(run):
    value = (run.input or {}).get("answer_scope")
    if value is None:
        return {"filters": [], "categories": []}
    if (not isinstance(value, dict) or set(value) - {"filters", "categories"}
            or not isinstance(value.get("filters", []), list) or not isinstance(value.get("categories", []), list)):
        raise ValueError("answer_scope_invalid")
    from .source_semantics import KINDS
    if any(c not in KINDS for c in value.get("categories", [])):
        raise ValueError("answer_scope_category_invalid")
    filters = []
    for f in value.get("filters", []):
        if (not isinstance(f, dict) or set(f) != {"field", "operator", "value"}
                or not isinstance(f["field"], str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", f["field"])
                or f["operator"] not in {"eq", "le", "ge"} or isinstance(f["value"], (dict, list, bool))
                or f["value"] is None):
            raise ValueError("answer_scope_filter_invalid")
        filters.append(dict(f))
    return {"filters": filters, "categories": list(value.get("categories", []))}


def refs_in_report(presentation):
    refs = set()
    for b in presentation.blocks:
        refs.update(b.evidence_refs)
        for item in [*b.entries, *b.metrics, *b.rows]:
            refs.update(item.evidence_refs)
        for binding in [*b.value_bindings.values(), *(v for r in b.rows for v in r.value_bindings.values())]:
            if binding.evidence_ref:
                refs.add(binding.evidence_ref)
    return refs


def same_filters(plan, read_scope, question, answer, frozen=None):
    """Only exact authorized dimensions plus an explicitly confirmed subset."""
    filters = plan.get("filters") or []
    actual = [(f.get("field"), f.get("operator", "eq"), str(f.get("value"))) for f in filters]
    expected = []
    for names, values in read_scope.constraints:
        if len(values) != 1:
            return False
        candidates = [(n, "eq", values[0]) for n in names if (n, "eq", values[0]) in actual]
        if not candidates:
            return False
        expected.append(candidates[0])
    bounds = [(b["fields"][0], b["operator"], b["day"].isoformat()) for b in read_scope.bounds]
    if not bounds:
        match = re.search(r"(?:截至|截止|cutoff|as of)[^0-9]{0,15}(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", question, re.I)
        if match:
            from datetime import date
            try:
                bounds = [("PostingDate", "le", date(*map(int, match.groups())).isoformat())]
            except ValueError:
                return False
    for field, op, day in bounds:
        candidates = [(field, op, v) for v in (day, day + "T00:00:00") if (field, op, v) in actual]
        if not candidates:
            return False
        expected.append(candidates[0])
    expected.extend((f["field"], f["operator"], str(f["value"])) for f in answer["filters"])
    # Deployment-reviewed role semantics can explain an existing predicate;
    # they never insert a filter or authorize any other narrowing dimension.
    if frozen is not None:
        from .source_semantics import profile
        p = profile(plan, frozen)
        confirmed = {name for names, values in read_scope.constraints for name in names if len(values) == 1}
        for role in (p or {}).get('scope_predicates', []):
            predicate = role['predicate']
            item = (predicate['field'], predicate['operator'], str(predicate['value']))
            if (role.get('review_reference') and role['anchor_field'] in confirmed
                    and any(all(term.casefold() in question.casefold() for term in terms)
                            for terms in role['question_terms'].values())
                    and not any(term.casefold() in question.casefold()
                                for term in role.get('excluded_question_terms', []))
                    and item in actual and item not in expected):
                expected.append(item)
    # Additional predicates, limits and unverified joins cannot prove full scope.
    return (set(actual) == set(expected) and len(actual) == len(set(actual))
            and not plan.get("top") and not plan.get("tuple_filters") and not plan.get("filter_from_previous"))


def scope_for_run(broker,run_id):
    from .runtime_query_contract import ReadScope
    run = broker.store.get_run(run_id)
    answer = confirmed_scope(run)
    supplied = {k: v for k, v in (run.input or {}).items() if k != "answer_scope"}
    scope = broker._read_scopes.get(run_id) or ReadScope(run.query or "", supplied)
    saved = broker.store.get_harness_state(run_id).get('read_scope_binding')
    if run_id not in broker._read_scopes and saved:
        from types import SimpleNamespace
        from datetime import date
        scope = SimpleNamespace(constraints=saved['constraints'], unresolved=saved['unresolved'],
                                bounds=[{**b, 'day': date.fromisoformat(b['day'])} for b in saved['bounds']])
    return run,answer,scope


def assess_coverage(broker, run_id, presentation, prior_issues=(), *, aggregations=()):
    run,answer,scope=scope_for_run(broker,run_id)
    used = refs_in_report(presentation)
    calls = broker.store.list_harness_tool_calls(run_id)
    # A late verified proof is append-only. Coverage must use the same fresh
    # reassessment as money and handoff, while retaining the original read.
    _, reassessment = broker.source_reassessment(run_id, for_handoff=True)
    fresh = {r['source_evidence_ref']: r['after'] for r in reassessment['receipts']}
    frozen = broker.store.get_harness_state(run_id)['source_semantics_catalog']
    sources = [c for c in calls if c.get("tool_name") in {"sap_query_execute", "sap_skill_execute"}
               and c.get("status") == "completed" and c.get("evidence_ref")]
    issues = list(prior_issues)
    covers, roles, digests = [], {}, {}
    proof_refs = {p['evidence_ref'] for p in broker._configuration_proofs(run_id)}
    for c in sources:
        if c['evidence_ref'] in proof_refs:
            continue
        ref, output = c["evidence_ref"], c.get("output") or {}
        roles[ref] = "final" if ref in used else "exploration"
        if ref not in used:
            continue
        raw, meta = broker._read_evidence(run_id, ref)
        digests[ref] = digest(raw)
        if (output.get("ok") is not True or output.get("source_complete") is not True
                or meta.get("source_complete") is not True):
            issues.append({"code": "source_scope_incomplete", "evidence_ref": ref})
        contexts = fresh.get(ref, output.get("source_semantics") or [])
        plan = (c.get("safe_input") or {}).get("plan") or {}
        from .numeric_aggregation import STOCK, identity, stock_decision
        from .harness import _extract_rows
        if (identity(plan) == STOCK and broker.store.get_harness_state(run_id).get("report_delivery_protocol")
                and re.search(r"库存|\bstock\b|\binventory\b", run.query or "", re.I)):
            if not stock_decision(run, broker.store.get_harness_state(run_id), _extract_rows(raw)):
                issues.append({"code": "answer_scope_clarification_required", "evidence_ref": ref,
                               "repair_action": "Confirm the stock categories to include. Do not assume all records."})
        if not contexts:
            from .source_semantics import assess, public_assessment
            from .harness import _extract_rows
            assessment = assess(plan, _extract_rows(raw),
                broker.store.get_harness_state(run_id)['source_semantics_catalog'],
                source_complete=output.get('source_complete') is True,
                configurations=broker._configuration_proofs(run_id))
            if assessment is not None:
                contexts = [public_assessment(assessment)]
            else:
                from .technical_record_proof import technical_profile
                from .runtime_money import monetary_request
                # Literal record facts need live keys and exact question scope.
                # They do not establish ledger categories or monetary semantics.
                if answer["categories"] or monetary_request(run.query) or technical_profile(broker, run_id, c) is None:
                    issues.append({"code": "source_business_completeness_unproven", "evidence_ref": ref})
        if any(ctx.get("business_complete") is not True or ctx.get("issues") for ctx in contexts):
            issues.append({"code": "source_business_completeness_unproven", "evidence_ref": ref})
        if answer["categories"] and any(set(ctx.get("record_kind_counts", {})) and any(
                count and kind not in answer["categories"] for kind, count in ctx["record_kind_counts"].items()) for ctx in contexts):
            issues.append({"code": "source_categories_outside_answer_scope", "evidence_ref": ref})
        if c["tool_name"] == "sap_query_execute" and same_filters(plan, scope, run.query or "", answer, frozen):
            covers.append(ref)
        elif plan.get('scope_relation_ref'):
            proof = (broker.store.get_harness_state(run_id).get('scope_relations') or {}).get(plan['scope_relation_ref'])
            if proof:
                from .runtime_relations import check
                try:
                    check(broker, run_id, plan)
                except ValueError:
                    issues.append({'code':'source_relation_proof_changed','evidence_ref':ref})
                    continue
                # A permitted partial batch is not full answer coverage.
                if (plan.get('tuple_filters') != [{'fields':proof['fields'],'values':proof['tuples']}]
                        or plan.get('filters') or plan.get('top') or plan.get('filter_from_previous')):
                    continue
                source = next((s for s in sources if s['evidence_ref'] == proof['source_ref']), None)
                if source:
                    source_plan = (source.get('safe_input') or {}).get('plan') or {}
                    source_contexts = fresh.get(source['evidence_ref'], (source.get('output') or {}).get('source_semantics') or [])
                    source_raw, source_meta = broker._read_evidence(run_id, proof['source_ref'])
                    from .harness import _extract_rows
                    if (digest(_extract_rows(source_raw)) == proof['source_digest']
                            and source_meta.get('source_complete') is True
                            and (source.get('output') or {}).get('source_complete') is True
                            and all(ctx.get('business_complete') is True and not ctx.get('issues') for ctx in source_contexts)
                            and same_filters(source_plan, scope, run.query or '', answer, frozen)):
                        roles[proof['source_ref']] = 'prerequisite'
                        digests[proof['source_ref']] = digest(source_raw)
                        covers.append(ref)
    # Registered configuration proofs support classification; they never stand
    # in for a business source or count as full question coverage. Recompute
    # their owned immutable proof before recognizing the reference.
    configuration_refs = {p['evidence_ref'] for p in broker._configuration_proofs(run_id)}
    for ref in used & configuration_refs:
        raw, meta = broker._read_evidence(run_id, ref)
        if meta.get('source_complete') is True:
            roles[ref] = 'configuration'
            digests[ref] = digest(raw)
        else:
            issues.append({'code': 'source_configuration_evidence_incomplete', 'evidence_ref': ref})
    missing = used - {c["evidence_ref"] for c in sources} - configuration_refs
    if missing:
        issues.append({"code": "source_scope_evidence_not_owned"})
    if used and not covers:
        issues.append({"code": "answer_scope_coverage_unproven", "path": "/verification/coverage",
                       "repair_action": "Prove the full confirmed scope, or request an explicit user scope clarification; a narrower read does not close earlier gaps."})
    if scope.unresolved:
        issues.append({"code": "answer_scope_clarification_required"})
    state = broker.store.get_harness_state(run_id)
    receipt = {"version": "sapba.answer-scope/1", "run_id": run_id,
               "question_digest": digest({"query": run.query, "input": run.input}),
               "binding": state["report_contract"]["digest"], "answer_scope": answer,
               "roles": roles, "covering_evidence_refs": sorted(covers), "evidence_digests": digests,
               "issues": issues}
    if aggregations:
        receipt["aggregations"] = aggregations
    receipt["receipt_ref"] = "scope_" + digest(receipt).split(":")[-1]
    dimension = VerificationDimension(status="needs_evidence" if issues else "verified" if used else "not_requested",
                                      verified_paths=["/answer_scope"] if used and not issues else [],
                                      issues=issues, evidence_refs=sorted(used))
    return dimension, receipt
