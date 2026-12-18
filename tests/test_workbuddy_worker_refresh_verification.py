"""Single-probe worker maintenance uses the existing complete target audit."""
import asyncio
from types import SimpleNamespace

import pytest

from sap_business_agents_platform.workbuddy_online_update import UpdateBackend


@pytest.mark.parametrize('outcome', ['auth_failed', 'auth_unknown', 'model_failed', 'context_changed', 'complete'])
def test_refresh_never_dispatches_second_authentication(monkeypatch, outcome):
    calls = []
    account = {'revision': 9, 'confirmed_binding': {'identity_digest': 'account'}}
    class Session:
        def __init__(self, *_):
            self.authentication = SimpleNamespace(
                _account=lambda _: account,
                view=lambda _: {'authentication_context_status': 'changed' if outcome == 'context_changed' else 'current'},
                bind=lambda *_: {'bound': True})
            self.manager = SimpleNamespace(check_model=self.check_model, runtime_snapshot=lambda **_: {})
            self.environment = SimpleNamespace(mutate=lambda _: calls.append('certificate'))
        async def authenticate(self):
            calls.append('auth')
            if outcome in {'auth_failed', 'auth_unknown'}:
                raise TimeoutError('official check not confirmed')
        async def check_model(self, *_, **__):
            calls.append('model')
            return {'check': {'compatible': outcome != 'model_failed', 'identity_known': True}}
    class Audit:
        def __init__(self, *_): calls.append('audit')
        def __call__(self, *_): calls.append('audit_validated')
    async def wait(value): return await value
    monkeypatch.setattr('sap_business_agents_platform.workbuddy_online_update.CandidateSession', Session)
    monkeypatch.setattr('sap_business_agents_platform.workbuddy_online_evidence.infrastructure', lambda *_: calls.append('infra'))
    monkeypatch.setattr('sap_business_agents_platform.workbuddy_online_evidence.certificate', lambda *_, **__: {'id': 'new'})
    monkeypatch.setattr('sap_business_agents_platform.workbuddy_online_evidence.copy_evidence', lambda *_: calls.append('publish'))
    monkeypatch.setattr('sap_business_agents_platform.workbuddy_sdk_target_audit.TargetAdmissionAudit', Audit)
    registry = SimpleNamespace(_await_update=wait, workbuddy=SimpleNamespace(environment=SimpleNamespace(release=lambda _: {})))
    backend = UpdateBackend(registry, {'operation_id': 'update_test'}, anchor={'backend': {
        'old_account': account, 'old_state': {'default_model_id': 'hy4free'},
        'old_certificate': {}, 'old_operations': {}, 'old_certificates': []}})
    backend.preflight = lambda: calls.append('cleanup')
    def claim_auth(): calls.append('auth_claim')
    def claim_model(): calls.append('model_claim')
    operation = backend.verify({'environment_digest': 'new'}, lambda **_: None, claim_model, claim_auth=claim_auth)
    if outcome == 'complete':
        asyncio.run(operation)
        assert calls[-1] == 'publish' and 'audit_validated' in calls
    else:
        with pytest.raises(Exception): asyncio.run(operation)
        assert 'publish' not in calls
    assert calls.count('auth') == calls.count('auth_claim') == 1
    assert calls.index('auth_claim') < calls.index('auth')
    assert calls.count('model') == (0 if outcome.startswith('auth_') else 1)
    if 'model' in calls: assert calls.index('model_claim') < calls.index('model')


def test_consumed_auth_allowance_prevents_dispatch(monkeypatch):
    calls = []
    class Session:
        def __init__(self, *_): pass
        async def authenticate(self): calls.append('auth')
    monkeypatch.setattr('sap_business_agents_platform.workbuddy_online_update.CandidateSession', Session)
    backend = UpdateBackend(None, {}, anchor={'backend': {}})
    def claim(): raise ValueError('already consumed')
    with pytest.raises(ValueError, match='already consumed'):
        asyncio.run(backend.verify({'environment_digest': 'new'}, lambda **_: None, lambda: None, claim_auth=claim))
    assert not calls
