"""Real shared Harness handling with synthetic records and no SDK/SAP calls."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from sap_business_agents_platform.harness_diagnostics import run_diagnostics
from sap_business_agents_platform.runtime_harness import run as harness_run
from sap_business_agents_platform.runtime_harness_result import outcome_errors, safe_runtime_failure
from tests.test_runtime_report_contract import make_broker


def saved_call(store, run, name='sap_schema_get', *, status='failed', output=None, suffix='1'):
    call = 'synthetic-' + suffix
    store.begin_harness_tool_call(call_id=call, run_id=run, tool_name=name, request_hash=suffix,
        safe_input={'service_name': 'OFFLINE_SERVICE', 'odata_version': '2.0', 'entity_sets': ['Rows']})
    store.complete_harness_tool_call(call, status=status, output=output or {'ok': False, 'code': 'sap_read_http_error'})


def failure_run(tmp_path, provider='workbuddy', code='workbuddy_task_busy', *, resume=True,
                evidence=False, http401=False, nested401=False, resolved401=False, detail=None):
    broker, store, run, _ = make_broker(tmp_path, runtime={'provider_id': provider,
        'sdk_id': 'offline', 'model': 'offline-model', 'configuration_digest': 'offline-frozen'})
    output = {'ok': False, 'code': 'sap_read_http_error'}
    if http401:
        output['detail'] = {'http_status': 401, 'service_path': 'https://private-host/secret',
                           'sap_error': {'message': '<html>private-login-body</html>'}}
    if nested401:
        output = {'ok': False, 'status': 'rejected', 'validation_issues': [
            {'code': 'sap_read_http_error', 'detail': {'http_status': 401, 'message': 'private-password'}}]}
    name = 'sap_query_validate' if nested401 else 'sap_schema_get'
    saved_call(store, run, name, output=output)
    if resolved401:
        saved_call(store, run, name, status='completed', output={'ok': True}, suffix='2')
    if resume:
        store.update_harness_state(run, {'input_control': {'id': 'input_offline', 'status': 'consumed',
            'resolution': 'processing', 'question': 'Choose a scope.', 'answer': 'Use the original scope.'}})
    if evidence:
        ref = broker._save_evidence(run, 'sap_live', {'ok': True, 'source_complete': True,
            'results': [{'Document': 'SYNTHETIC'}]})
        store.begin_harness_tool_call(call_id='synthetic-evidence', run_id=run,
            tool_name='sap_query_execute', request_hash='evidence', safe_input={})
        store.complete_harness_tool_call('synthetic-evidence', status='completed', output={'ok': True,
            'evidence_ref': ref, 'source_type': 'sap_live', 'source_complete': True,
            'claim_scope': 'customer_business_fact', 'row_count': 1}, evidence_ref=ref)
    before = store.list_harness_tool_calls(run)
    class Failure(RuntimeError):
        pass
    class Driver:
        provider_id = provider
        engineering_copy = False
        def binding(self, *_):
            return store.get_run(run).runtime.model_dump(mode='json')
        async def harness_turn(self, request, context):
            error = Failure('private exception text / token=private-token')
            error.code = code
            error.detail = detail or {'message': 'private-error-body'}
            raise error
        async def cleanup(self, run_id, context):
            context['cleanup_state']['complete'] = True
    owner = SimpleNamespace(settings=broker.settings, store=store, broker=broker)
    result = asyncio.run(harness_run(owner, Driver(), run, 'Synthetic offline query'))
    assert store.list_harness_tool_calls(run) == before
    return result, store, run


def test_resume_conflict_preserves_actual_cause_and_no_evidence_claim(tmp_path):
    result, store, run = failure_run(tmp_path, http401=True)
    assert result.status == 'inconclusive' and not result.business_complete
    assert not result.source_complete and result.evidence == []
    assert result.missing_evidence == ['workbuddy_task_busy']
    assert result.runtime_failure['phase'] == 'resume_dispatch'
    assert '恢复执行遇到任务占用冲突' in result.summary['zh']
    assert '尚未取得可用业务数据' in result.summary['zh']
    assert '已保留本次只读查询证据' not in result.summary['zh']
    assert '401' in result.summary['zh']
    errors = outcome_errors(result)
    assert errors[0]['code'] == 'workbuddy_task_busy'
    assert errors[0]['category'] == 'runtime_task_conflict'
    assert errors[1]['code'] == 'sap_read_http_error' and errors[1]['http_status'] == 401
    diagnostic = run_diagnostics(store, run)
    assert diagnostic['last_error_code'] == 'workbuddy_task_busy'
    assert diagnostic['last_tool_error_code'] == 'sap_read_http_error'
    assert diagnostic['last_tool_http_status'] == 401
    assert diagnostic['runtime_failure'] == result.runtime_failure
    diagnostic_events = [event.data for event in store.events_after(run, 0) if event.type == 'harness_runtime_degraded']
    assert diagnostic_events[0]['phase'] == 'resume_dispatch'
    rendered = json.dumps([errors, diagnostic, result.summary, diagnostic_events])
    for secret in ('private-host', 'private-login-body', 'private-error-body', 'private-token'):
        assert secret not in rendered


@pytest.mark.parametrize('provider,code', [
    ('workbuddy', 'workbuddy_upstream_error'), ('codex', 'runtime_native_transport_closed')])
def test_shared_provider_failures_keep_safe_code_and_phase(tmp_path, provider, code):
    result, store, run = failure_run(tmp_path, provider, code, detail={'phase': 'message_stream',
        'message': 'private-host', 'password': 'private-password'})
    assert result.runtime_failure['code'] == code
    assert result.runtime_failure['phase'] == 'message_stream'
    assert result.runtime_failure['provider_id'] == provider
    assert outcome_errors(result)[0]['code'] == code
    assert not result.business_complete and not result.evidence
    assert 'private-' not in json.dumps(result.runtime_failure)


def test_available_evidence_is_retained_without_business_success(tmp_path):
    result, _, _ = failure_run(tmp_path, evidence=True)
    assert result.evidence and '已保留已取得的只读证据' in result.summary['zh']
    assert '尚未取得可用业务数据' not in result.summary['zh']
    assert not result.business_complete and result.status == 'inconclusive'
    assert result.presentation is None and result.evidence_refs == []


def test_initial_busy_does_not_claim_an_answer_was_received(tmp_path):
    result, _, _ = failure_run(tmp_path, resume=False)
    assert result.runtime_failure['phase'] == 'dispatch'
    assert '补充答案' not in result.summary['zh']


def test_plan_validation_401_is_preserved_without_raw_response(tmp_path):
    result, _, _ = failure_run(tmp_path, nested401=True)
    assert result.runtime_failure['source_error']['http_status'] == 401
    assert 'private-password' not in json.dumps(outcome_errors(result))


def test_resolved_source_failure_is_not_reported_as_current_blocker(tmp_path):
    result, _, _ = failure_run(tmp_path, http401=True, resolved401=True)
    assert 'source_error' not in result.runtime_failure
    assert '401' not in result.summary['zh']


@pytest.mark.parametrize('value', [None, [], {'code': 'private-password'},
    {'code': 'workbuddy_task_busy', 'phase': ['private'], 'provider_id': {'private': True}}])
def test_diagnostic_projection_is_bounded_and_value_free(value):
    safe = safe_runtime_failure(value)
    assert safe['code'] in {'runtime_execution_failed', 'workbuddy_task_busy'}
    assert safe['phase'] == 'execution'
    assert 'private' not in json.dumps(safe)


def test_old_outcomes_keep_compatible_error_projection():
    old = SimpleNamespace(status='inconclusive', stop_reason='capability_unavailable',
                          missing_evidence=['harness_runtime_unavailable'])
    assert outcome_errors(old)[0]['code'] == 'harness_inconclusive'
    assert outcome_errors(SimpleNamespace(status='completed')) == []


@pytest.mark.parametrize('code,phrase', [
    ('workbuddy_resume_not_authorized', '归属或清理确认不完整'),
    ('workbuddy_resume_source_missing', '原执行记录缺失'),
    ('workbuddy_resume_index_required', '缺少安全恢复索引'),
    ('workbuddy_resume_archive_invalid', '归档完整性核对未通过'),
    ('workbuddy_attempt_mismatch', '执行记录归属不一致'),
])
def test_resume_safety_blockers_are_not_hidden_by_generic_runtime_error(tmp_path, code, phrase):
    result, _, _ = failure_run(tmp_path, code=code)
    assert result.missing_evidence == [code]
    assert phrase in result.summary['zh']
    assert outcome_errors(result)[0]['code'] == code
    assert not result.business_complete and result.presentation is None
