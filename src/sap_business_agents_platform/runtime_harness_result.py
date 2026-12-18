"""One run-scoped evidence and report finalizer for all Runtime drivers."""
import time
from .models import RunPresentation


def safe_runtime_failure(value):
    """Only platform error identifiers, never exception text or provider logs."""
    from .runtime_diagnostics import _STAGE_CODES
    value = value if isinstance(value, dict) else {}
    known = _STAGE_CODES | {
        'workbuddy_task_busy', 'workbuddy_job_already_closed',
        'workbuddy_job_index_recovery_required', 'workbuddy_attempt_mismatch',
        'workbuddy_resume_not_authorized', 'workbuddy_resume_source_missing',
        'workbuddy_resume_index_required', 'workbuddy_resume_archive_invalid',
        'runtime_execution_failed', 'harness_deadline_exceeded',
    }
    code = value.get('code')
    code = code if isinstance(code, str) and code in known else 'runtime_execution_failed'
    phase = value.get('phase')
    phase = phase if isinstance(phase, str) and phase in {
        'dispatch', 'resume_dispatch', 'execution', 'sdk_initialize', 'thread_start',
        'thread_resume', 'turn_start', 'message_stream', 'terminal_output', 'final_handoff',
    } else 'execution'
    category = ('runtime_task_conflict' if code in {'workbuddy_task_busy', 'workbuddy_attempt_mismatch'}
                else 'runtime_resume_blocked' if code.startswith('workbuddy_resume_') else 'runtime_execution')
    result = {'code': code, 'phase': phase, 'category': category}
    if isinstance(value.get('provider_id'), str) and value['provider_id'] in {'codex', 'workbuddy'}:
        result['provider_id'] = value['provider_id']
    source = value.get('source_error')
    if (isinstance(source, dict) and source.get('code') == 'sap_read_http_error'
            and source.get('http_status') == 401):
        result['source_error'] = {'code': 'sap_read_http_error', 'http_status': 401,
                                  'category': 'sap_authentication'}
    return result


def interruption_summary(failure, *, has_evidence, time_exhausted=False):
    failure = safe_runtime_failure(failure)
    if time_exhausted:
        zh, en = '已达到运行时间上限。', 'The runtime limit was reached. '
    elif failure['code'] == 'report_final_submission_missing':
        zh = '只收到了报告草稿或文本，没有收到明确提交的最终稿。'
        en = 'No final report was explicitly submitted; a preview or text alone cannot be delivered. '
    elif failure['code'].startswith('report_delivery_'):
        zh = '最终稿与本次任务、证据或运行回执未能通过交付核对。'
        en = 'The final report could not be bound to this run, its evidence and its read receipts. '
    elif failure['code'] == 'workbuddy_task_busy':
        if failure['phase'] == 'resume_dispatch':
            zh = '补充答案已收到，但恢复执行遇到任务占用冲突；需要核对执行记录。'
            en = 'Your answer was received, but resuming execution hit a task ownership conflict; execution records need review. '
        else:
            zh = '任务执行遇到占用冲突；需要核对执行记录。'
            en = 'Execution hit a task ownership conflict; execution records need review. '
    elif failure['code'] == 'workbuddy_resume_not_authorized':
        zh = '补参恢复所需的任务归属或清理确认不完整，未继续执行。'
        en = 'Input resumption lacks confirmed task ownership or cleanup; execution did not continue. '
    elif failure['code'] == 'workbuddy_resume_source_missing':
        zh = '补参对应的原执行记录缺失，未继续执行。'
        en = 'The original execution record for this answer is missing; execution did not continue. '
    elif failure['code'] == 'workbuddy_resume_index_required':
        zh = '当前执行记录缺少安全恢复索引，需要维护核对后才能继续。'
        en = 'The execution journal lacks the safe resumption index; maintenance review is required. '
    elif failure['code'] == 'workbuddy_resume_archive_invalid':
        zh = '原执行记录的路径或归档完整性核对未通过，已阻止补参恢复。'
        en = 'The original execution path or archive integrity check failed; input resumption was blocked. '
    elif failure['code'] == 'workbuddy_attempt_mismatch':
        zh = '执行记录归属不一致，已阻止本次执行记录写入。'
        en = 'Execution attempt ownership does not match; the record write was blocked. '
    else:
        zh = f"运行环境执行中断（{failure['code']}）。"
        en = f"Runtime execution was interrupted ({failure['code']}). "
    if has_evidence:
        zh += '已保留已取得的只读证据，尚未形成完整业务结论。'
        en += 'Collected read-only evidence was retained; it is not a complete business conclusion.'
    else:
        zh += '尚未取得可用业务数据，已保留工具调用与失败诊断。'
        en += 'No usable business data was obtained; tool calls and failure diagnostics were retained.'
    if failure.get('source_error'):
        zh += '另有 SAP HTTP 401 登录认证失败，需要单独核对连接。'
        en += ' SAP also returned HTTP 401 authentication failure; its connection needs separate review.'
    return {'zh': zh, 'en': en}


def outcome_errors(outcome):
    """Transport failure is not an empty SAP result or a business-evidence gap."""
    if outcome.status == 'completed':
        return []
    if getattr(outcome, 'runtime_failure', None):
        failure = safe_runtime_failure(outcome.runtime_failure)
        result = [{**{k: v for k, v in failure.items() if k != 'source_error'},
                   'message': 'Runtime execution did not finish; this is not an empty SAP business result.',
                   'missing_evidence': outcome.missing_evidence}]
        if failure.get('source_error'):
            result.append({**failure['source_error'], 'phase': 'source_access',
                           'message': 'SAP returned HTTP 401; connection authentication requires review.'})
        return result
    if outcome.stop_reason == 'terminal_handoff_failed':
        code = next((c for c in outcome.missing_evidence if c in {
            'runtime_structured_output_missing', 'runtime_structured_output_invalid',
            'runtime_terminal_correction_stalled'}), 'runtime_terminal_handoff_failed')
        return [{'code': code, 'category': 'runtime_terminal_handoff', 'phase': 'final_handoff',
                 'message': 'The final structured result handoff did not complete; retained evidence is not a completed result.',
                 'missing_evidence': outcome.missing_evidence}]
    return [{'code': 'harness_inconclusive',
             'message': 'The Agent Runtime could not establish a complete conclusion.',
             'missing_evidence': outcome.missing_evidence}]

def finalize(settings, store, broker, run_id, payload, *, thread_id, turn_count, run_started):
    from .harness import (HarnessOutcome, _persistent_harness_counts, _budgeted_tool_call_count,
        _evidence_sources_complete, _effective_missing_evidence, _validated_presentation_snapshot)
    state = store.get_harness_state(run_id)
    calls, evidence = broker.snapshot(run_id)
    raw_calls = store.list_harness_tool_calls(run_id)
    verified_rule_results = [
        dict(call["output"]["rule_result"])
        for call in raw_calls
        if call.get("status") == "completed"
        and isinstance(call.get("output"), dict)
        and isinstance(call["output"].get("rule_result"), dict)
    ]
    web_search_count, discovered, activated = _persistent_harness_counts(
        store, run_id
    )
    status = str(payload.get("status") or "inconclusive")
    source_complete = (
        _evidence_sources_complete(evidence)
        if evidence
        else payload.get("source_complete") is True
    )
    business_complete = payload.get("business_complete") is True
    missing_evidence = _effective_missing_evidence(
        payload.get("missing_evidence"), raw_calls
    )
    # A complete transport read does not prove a complete financial conclusion.
    # Both SDKs consume the same host-owned evidence envelope; model claims
    # cannot turn an unproved source classification/grain into business success.
    from .source_semantics import contexts_from_run
    source_contexts = contexts_from_run({"run_id":run_id, "result": {"tool_calls": calls}})
    if any(context.get("business_complete") is False or context.get("issues") for context in source_contexts):
        business_complete = False
        missing_evidence.append("source_business_completeness_unproven")
    known_evidence = {
        str(item.get("evidence_ref")) for item in evidence if item.get("evidence_ref")
    }
    evidence_refs = [
        str(item) for item in payload.get("evidence_refs") or [] if str(item) in known_evidence
    ]
    acceptance_projection = None
    if state.get("acceptance_spec"):
        # Only the exact, successfully validated report/projection pair is
        # accepted. A later model final answer cannot replace either one.
        for call in reversed(raw_calls):
            output = call.get("output") or {}
            if (call.get("tool_name") == "sap_final_report_validate"
                    and call.get("status") == "completed" and output.get("ok") is True
                    and output.get("_validated_acceptance_projection") is not None):
                acceptance_projection = output["_validated_acceptance_projection"]
                break
        if acceptance_projection is None:
            missing_evidence.append("acceptance_projection_not_validated")
    execute_evidence = {
        str(call.get("evidence_ref"))
        for call in calls
        if call.get("tool") == "sap_query_execute"
        and call.get("status") == "completed"
        and call.get("evidence_ref")
    }
    executed_plans = [
        item
        for item in payload.get("executed_plans") or []
        if isinstance(item, dict) and str(item.get("evidence_ref") or "") in execute_evidence
    ]
    presentation: RunPresentation | None = None
    presentation_error: str | None = None
    if payload.get("presentation") is not None:
        try:
            presentation = RunPresentation.model_validate(payload.get("presentation"))
        except Exception:
            presentation_error = "presentation_schema_invalid"
    final_report_validated = False
    if presentation is not None and presentation.validation_ref:
        submission = state.get("submitted_report") if state.get("report_delivery_protocol") else None
        snapshot_calls = ([c for c in raw_calls if c["call_id"] == submission["call_id"]]
                          if submission else raw_calls)
        validated_snapshot = _validated_presentation_snapshot(
            presentation.validation_ref, snapshot_calls
        )
        if validated_snapshot is not None:
            presentation = validated_snapshot
            final_report_validated = True
    try:
        broker.assert_source_reassessment_current(run_id,
            validation_ref=presentation.validation_ref if presentation else None)
    except Exception as exc:
        # Match the report actually handed off, never borrow a newer report's
        # receipt. An old terminal cannot acquire the latest proof generation.
        if getattr(exc, 'code', None) != 'source_reassessment_required':
            raise
        business_complete = False
        missing_evidence.append('source_reassessment_required')
    if presentation is not None and presentation.schema_version == '2.0' and final_report_validated:
        from .report_verification import verify
        from .runtime_money import monetary_request
        required = monetary_request(store.get_run(run_id).query) or any(
            m.currency for b in presentation.blocks for m in b.metrics) or any(
            c.format == 'currency' for b in presentation.blocks for c in b.columns)
        proof_errors, _, proof = verify(broker, run_id, presentation, required=required)
        if proof_errors or presentation.verification != proof:
            business_complete = False
            missing_evidence.append('report_verification_receipt_changed')
        else:
            # Only a committed, freshly reverified v2 receipt may classify a
            # superseded exploratory read as audit-only. Unknown refs fail closed.
            roles = proof.scope_receipt.get("roles", {})
            if (state.get("submitted_report") and state.get("report_delivery_protocol")
                    and proof.coverage.status == "verified" and proof.scope_receipt.get("run_id") == run_id
                    and roles and all(item.get("evidence_ref") in roles for item in evidence)
                    and set(evidence_refs) == {ref for ref, role in roles.items()
                                               if role in ("final", "prerequisite", "configuration")}):
                source_complete = _evidence_sources_complete(
                    [item for item in evidence if item.get("evidence_ref") in roles
                     and roles[item["evidence_ref"]] != "exploration"])
            missing_evidence = [g for g in missing_evidence if g not in {
                'source_business_completeness_unproven', 'monetary_claims_unverified'}]
            business_complete = any(d.status == 'verified' for d in (
                proof.summary_amounts, proof.detail_amounts, proof.business_facts))
            for name, gap in (('summary_amounts', 'monetary_claims_unverified'),
                              ('detail_amounts', 'monetary_claims_unverified'),
                              ('business_facts', 'business_claims_unverified'),
                              ('coverage', 'source_business_completeness_unproven')):
                if getattr(proof, name).status in {'needs_evidence', 'failed'}:
                    business_complete = False
                    missing_evidence.append(gap)
    elif presentation is not None and presentation.financial_verification == 'unverified':
        business_complete = False
        missing_evidence.append('monetary_claims_unverified')
    if presentation is not None:
        calculations = state.get('money_calculations') or {}
        refs = {m.calculation_ref for b in presentation.blocks for m in b.metrics if m.calculation_ref}
        if any((calculations.get(ref) or {}).get('business_complete') is not True for ref in refs):
            business_complete = False
            missing_evidence.append('money_business_semantics_unproven')
    if (state.get('plan_convergence') or {}).get('terminal'):
        business_complete = False
        missing_evidence.append('query_plan_correction_stalled')
    if len(evidence_refs) != len(payload.get("evidence_refs") or []):
        missing_evidence.append("unknown_evidence_reference_rejected")
    if len(executed_plans) != len(payload.get("executed_plans") or []):
        missing_evidence.append("unexecuted_plan_claim_rejected")
    if presentation_error:
        missing_evidence.append(presentation_error)
    if status != "waiting_input" and not final_report_validated:
        missing_evidence.append("final_report_validation_missing")
        presentation = None
        safe_summary = {
            "zh": "最终业务结论未通过运行内证据引用校验，未展示未经验证的业务事实。",
            "en": "The final business conclusion did not pass run-scoped evidence-reference validation; unvalidated business facts were withheld.",
        }
    else:
        safe_summary = {
            "zh": str((payload.get("summary") or {}).get("zh") or "查询未得出结论。"),
            "en": str((payload.get("summary") or {}).get("en") or "The query was inconclusive."),
        }
    if state.get("report_delivery_protocol") and payload.get("status") != "waiting_input":
        # A fresh proof may supersede a previous assessment, never the final submitter's stated limits.
        missing_evidence.extend(payload.get("missing_evidence") or [])
        source_complete = source_complete and payload.get("source_complete") is True
        business_complete = business_complete and source_complete and not missing_evidence and status == "completed"
        if not business_complete:
            status = "inconclusive"
            if not missing_evidence:
                missing_evidence.append("business_claims_unverified")
    if status == "completed" and (not source_complete or missing_evidence):
        status = "inconclusive"
    missing_evidence = list(dict.fromkeys(missing_evidence))
    stop_reason = "waiting_input" if status == "waiting_input" else "completed"
    budgeted_call_count = _budgeted_tool_call_count(calls)
    limit_kind: str | None = None
    if (
        status == "inconclusive"
        and settings.max_tool_calls is not None
        and budgeted_call_count >= settings.max_tool_calls
    ):
        stop_reason = "limit_reached"
        limit_kind = "tool_calls"
    store.update_harness_state(
        run_id,
        {"thread_id": thread_id, "turn_count": turn_count, "active_turn_id": None},
    )
    budget = broker.budget_snapshot(run_id)
    from .runtime_input_control import finish_answer
    finish_answer(store, run_id, report_validated=final_report_validated and status != "waiting_input")
    return HarnessOutcome(
        thread_id=thread_id,
        turn_count=turn_count,
        status=status,
        stop_reason=stop_reason,
        summary=safe_summary,
        source_complete=source_complete,
        business_complete=business_complete,
        missing_evidence=missing_evidence,
        evidence_refs=evidence_refs,
        executed_plans=executed_plans,
        clarification_question=str(payload.get("clarification_question") or ""),
        input_kind=str(payload.get("input_kind") or "") or None,
        input_field=str(payload.get("input_field") or "") or None,
        tool_calls=calls,
        evidence=evidence,
        web_search_count=web_search_count,
        discovered_tool_count=discovered,
        activated_tool_count=activated,
        presentation=presentation,
        acceptance_projection=acceptance_projection,
        verified_rule_results=verified_rule_results,
        budgeted_tool_call_count=budgeted_call_count,
        elapsed_seconds=int(time.monotonic() - run_started),
        limit_kind=limit_kind,
        hard_limit_seconds=budget["hard_limit_seconds"],
        query_seconds_granted=budget["query_seconds_granted"],
        finalization_seconds_reserved=budget["finalization_seconds_reserved"],
        extension_count=budget["extension_count"],
        extension_reasons=budget["extension_reasons"],
        deadline_phase="completed",
    )
