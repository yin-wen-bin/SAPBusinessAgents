"""Private controller activation/restore with synthetic processes and evidence.

The real paired lifecycle is exercised; authentication, model execution, SAP,
process inventory and subprocess execution are all replaced with local fakes.
"""
import copy
import importlib.util
import json
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from sap_business_agents_platform.startup_control import atomic
from sap_business_agents_platform.workbuddy_sdk_update import source_binding


@pytest.fixture
def activation(tmp_path, monkeypatch):
    import sap_business_agents_platform.workbuddy_manager as managers
    import sap_business_agents_platform.runtime_authentication as authentication
    import sap_business_agents_platform.runtime_authentication_adapters as adapters
    import sap_business_agents_platform.workbuddy_sdk_target_audit as audits
    import sap_business_agents_platform.workbuddy_sdk_update as updating
    import sap_business_agents_platform.workbuddy_integration as integration

    script = Path(__file__).resolve().parents[1] / 'scripts/refresh-workbuddy-worker.py'
    spec = importlib.util.spec_from_file_location('refresh_activation_under_test', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    p = SimpleNamespace(module=module, root=tmp_path.resolve(), events=[], behavior={}, stopped=False)
    p.data = p.root / '.local-data'
    p.area = p.data / 'refresh'
    p.operation = 'update_' + 'e' * 32
    p.source_digest, p.target_digest = 'a' * 64, 'b' * 64
    p.source = p.data / 'startup-releases' / p.source_digest
    p.target = p.data / 'startup-releases' / p.target_digest
    p.candidate_area = p.data / 'sdk-update-jobs/workbuddy' / p.operation / 'candidate'
    p.paired_path = p.candidate_area.parent / 'paired-activation.json'
    p.record_path = p.data / 'sdk-update-jobs/workbuddy' / (p.operation + '.json')
    p.state_path = p.data / 'runtimes/workbuddy/state.json'
    p.auth_path = p.data / 'sdk-runtimes/authentication.json'
    p.pending_path = p.data / 'startup/pending-switch.json'
    p.marker = p.data / 'startup-maintenance.json'
    p.old_account = {'revision': 9, 'authenticated': True, 'status': 'authenticated',
                     'authentication_observation': {'cache_digest': 'original-observation'}}
    p.new_account = {**copy.deepcopy(p.old_account),
                     'authentication_observation': {'cache_digest': 'candidate-observation'}}
    p.old_check = {'source_job_id': 'old-model-check', 'check_digest': 'old-check'}
    p.new_check = {'source_job_id': 'only-candidate-model-check', 'check_digest': 'candidate-check'}
    p.old_certificate = {'id': 'old-cert', 'evidence': {'kind': 'old'}}
    p.new_certificate = {'id': 'new-cert', 'evidence': {'kind': 'candidate'}}
    p.old_state = {'environment_digest': '1' * 64, 'authentication_environment': '1' * 64,
                   'authenticated': True, 'enabled': True, 'default_model_id': 'hy4free',
                   'configuration_revision': 3, 'authentication_revision': 9,
                   'authentication_identity_digest': 'same-account', 'service_site': 'china',
                   'service_site_revision': 2, 'service_site_digest': 'same-site',
                   'authentication_site': {'service_site': 'china'},
                   'models': {'hy4free': p.old_check}, 'model_check_history': [{'retained': 'history'}],
                   'sdk_integration_records': {'old-cert': p.old_certificate},
                   'untouched_quality': {'accepted': 'historical-record'}}
    p.candidate_state = {**copy.deepcopy(p.old_state), 'environment_digest': '2' * 64,
                         'authentication_environment': '2' * 64,
                         'models': {'hy4free': p.new_check},
                         'sdk_integration_records': {'old-cert': p.old_certificate, 'new-cert': p.new_certificate}}
    atomic(p.state_path, p.old_state)
    atomic(p.auth_path, {'version': 1, 'accounts': {'workbuddy': p.old_account,
                                                   'codex': {'retained': 'codex-account'}}, 'operations': {}})
    p.candidate_state_path = p.candidate_area / '.local-data/runtimes/workbuddy/state.json'
    p.candidate_auth_path = p.candidate_area / 'authentication/authentication.json'
    atomic(p.candidate_state_path, p.candidate_state)
    atomic(p.candidate_auth_path, {'version': 1, 'accounts': {'workbuddy': p.new_account}, 'operations': {}})
    p.plan = {'root': str(p.root), 'operation_id': p.operation,
              'base': {'archive': str(p.source), 'source_digest': p.source_digest,
                       'api_port': 8765, 'site_port': 4321, 'environment': {'digest': 'api-python'},
                       'listener_identity': {'ProcessId': 31}},
              'target': {'archive': str(p.target), 'source_digest': p.target_digest,
                         'environment': {'digest': 'api-python'}},
              'base_site': {'pid': 32, 'fingerprint': 'same-site'},
              'sdk_version': '0.3.299', 'cli_version': '2.180.0'}
    atomic(p.area / 'plan.json', p.plan)
    atomic(p.data / 'startup-api-current.json', p.plan['base'])
    atomic(p.data / 'site-builds/current.json', p.plan['base_site'])
    p.anchor = {'backend': {'old_state': p.old_state, 'old_account': p.old_account,
                            'old_certificates': [p.old_certificate], 'old_check': p.old_check},
                'source_binding': source_binding(p.old_state), 'protected': {'unchanged': 'protected'},
                'authentication_sha256': module.sha(p.auth_path)}
    atomic(p.area / 'source-anchor.json', p.anchor)
    p.receipt = {'environment_digest': '2' * 64, 'sdk_version': p.plan['sdk_version'],
                 'cli_version': p.plan['cli_version'], 'source_binding': source_binding(p.old_state)}
    atomic(p.area / 'candidate-receipt.json', p.receipt)
    p.reviewed = {'certificate': p.new_certificate, 'check': p.new_check,
                  'snapshot': {'environment_digest': '2' * 64}, 'account': p.new_account,
                  'candidate_state': p.candidate_state,
                  'source_anchor_sha256': module.sha(p.area / 'source-anchor.json'),
                  'receipt_sha256': module.sha(p.area / 'candidate-receipt.json'),
                  'target_source_digest': p.target_digest}
    atomic(p.area / 'target-audit.json', p.reviewed)
    atomic(p.record_path, {'operation_id': p.operation, 'status': 'needs_review',
                          'phase': 'ready_for_paired_activation', 'cleanup_complete': True,
                          'auth_submitted': True, 'model_submitted': True,
                          'target_source_digest': p.target_digest,
                          'source_binding': p.anchor['source_binding']})

    class Environment:
        def __init__(self, area):
            self.root = Path(area) / '.local-data/runtimes/workbuddy'
            self.state_path = self.root / 'state.json'
            # Deliberately no repository_root: real WorkBuddyEnvironment does
            # not have that property. Auth belongs to candidate_area/authentication.
        def state(self):
            return module.read(self.state_path)
        def release(self, key=None):
            return {'environment_digest': key or self.state()['environment_digest'],
                    'sdk_version': '0.3.299', 'cli_version': '2.180.0'}
        def mutate(self, change):
            state = self.state()
            change(state)
            atomic(self.state_path, state)
            p.events.append('environment_mutated')
        @contextmanager
        def maintenance(self):
            yield

    class Manager:
        def __init__(self, area):
            self.environment = Environment(area)
            self.supervisor = SimpleNamespace(pending=lambda: p.behavior.get('cleanup_pending', False))
        async def check_model(self, *args, **kwargs):
            pytest.fail('activation/restore must not dispatch a model')

    class Authentication:
        def __init__(self, auth_root, _adapters):
            p.events.append(('candidate_auth_root', Path(auth_root)))
            assert Path(auth_root) == p.candidate_area / 'authentication'
            self.path = Path(auth_root) / 'authentication.json'
            self.state = module.read(self.path)
        def _account(self, provider):
            return self.state['accounts'][provider]
        async def check(self, *args, **kwargs):
            pytest.fail('activation/restore must not authenticate')

    class Audit:
        def __init__(self, auth, certificate, check, snapshot):
            self.certificate, self.check, self.snapshot = certificate, check, snapshot
        def __call__(self, release, state):
            p.events.append('target_audit')
            if p.behavior.get('audit_fail'):
                raise ValueError('synthetic_target_audit_failed')
            assert release['environment_digest'] == '2' * 64
            return {'certificate': self.certificate, 'model_check': self.check, 'snapshot': self.snapshot}

    p.environment = Environment(p.root)
    p.registry = SimpleNamespace(workbuddy=Manager(p.root),
                                 authentication_service=SimpleNamespace(path=p.auth_path))
    monkeypatch.setattr(managers, 'WorkBuddyManager', Manager)
    monkeypatch.setattr(authentication, 'RuntimeAuthenticationService', Authentication)
    monkeypatch.setattr(adapters, 'OfficialAuthenticationAdapter', lambda *args: object())
    monkeypatch.setattr(audits, 'TargetAdmissionAudit', Audit)
    monkeypatch.setattr(audits, 'target_model_origin', lambda *args: True)
    monkeypatch.setattr(integration, 'audit', lambda env, release, evidence:
                        p.old_certificate if evidence['kind'] == 'old' else p.new_certificate)
    monkeypatch.setattr(module, 'registry_for', lambda root: p.registry)
    monkeypatch.setattr(module, 'protected', lambda root: {'unchanged': 'protected'})
    monkeypatch.setattr(module, 'assert_auth_source', lambda *args: None)
    monkeypatch.setattr(module.subprocess, 'check_output', lambda *args, **kwargs: 'mock inventory')

    def activate_candidate(env, receipt, *, verify_target, clearance):
        p.events.append('commit_worker')
        assert p.stopped
        verify_target(env.release(receipt['environment_digest']), env.state())
        clearance()
        def change(state):
            state.update(environment_digest=receipt['environment_digest'],
                         authentication_environment=receipt['environment_digest'])
            state['models']['hy4free'] = copy.deepcopy(p.new_check)
            state['sdk_integration_records']['new-cert'] = copy.deepcopy(p.new_certificate)
        env.mutate(change)
    monkeypatch.setattr(updating, 'activate_candidate', activate_candidate)

    namespace = {}
    exec('def activate_code(args):\n    return orchestrate(args)\n', namespace)
    p.boot = namespace
    control = SimpleNamespace(atomic=atomic, activity=lambda _: False)
    p.boot.update(control=control, jobs_pending=lambda root, owner=None: False,
                  settings_for=lambda root: SimpleNamespace(data_root=p.data),
                  port_open=lambda port: not p.stopped,
                  listeners=lambda: {} if p.stopped else {8765: 31},
                  identity=lambda pid, root: {'ProcessId': pid, 'CreationDate': 'synthetic-creation'},
                  listener_belongs_to=lambda pid, owner, root: not p.behavior.get('ancestry_mismatch', False),
                  assert_writers=lambda root, pids: p.events.append('writers_checked'),
                  request=lambda *args, **kwargs: {'source_digest': 'wrong' if p.behavior.get('health_fail') else p.target_digest},
                  valid_binding=lambda value, source: value['source_digest'] == source)
    def admission(root, archive):
        side = 'target' if Path(archive) == p.target else 'source'
        p.events.append('admission_' + side)
        assert p.environment.state()['environment_digest'] == ('2' * 64 if side == 'target' else '1' * 64)
    def launch(root, archive, port, log):
        side = 'target' if Path(archive) == p.target else 'source'
        p.events.append('launch_' + side)
        p.stopped = False
        return SimpleNamespace(pid=41 if side == 'target' else 42)
    def wait(*args):
        p.events.append('wait_api')
    p.boot.update(check_admission=admission, launch_api=launch, wait_api=wait)
    p.originals = {key: p.boot[key] for key in ('check_admission', 'launch_api', 'wait_api')}

    def marker():
        atomic(p.marker, {'pid': os.getpid(), 'source_digest': p.target_digest})
        atomic(p.pending_path, {'owner_pid': os.getpid(), 'operation_id': p.operation,
                               'phase': 'starting', 'api_changed': True,
                               'previous': p.plan['base'], 'target': p.plan['target']})
    p.make_marker = marker
    def released():
        p.pending_path.unlink()
        p.marker.unlink()
    def orchestrate(args):
        assert args.operation == p.operation
        p.boot['check_admission'](p.root, p.target)
        marker()
        p.stopped = True
        try:
            process = p.boot['launch_api'](p.root, p.target, args.port, p.area)
            pending = module.read(p.pending_path)
            pending['phase'] = 'health'
            atomic(p.pending_path, pending)
            p.boot['wait_api']('local', p.target_digest, process, args.timeout)
        except BaseException:
            p.stopped = True
            process = p.boot['launch_api'](p.root, p.source, args.port, p.area)
            p.boot['wait_api']('local', p.source_digest, process, args.timeout)
            released()
            raise
        released()
        return {'status': 'completed', 'source_digest': p.target_digest}
    p.boot['orchestrate'] = orchestrate
    monkeypatch.setattr(module.os, 'getppid', lambda: os.getpid())
    def rollback_process(command, **kwargs):
        p.events.append('restore_subprocess')
        assert command[-1] == 'restore' and command[-2] == str(p.area / 'plan.json')
        assert kwargs['check'] is True and kwargs['timeout'] <= 120
        if p.behavior.get('restore_fail'):
            raise ValueError('synthetic_restore_failed')
        module.restore(p.root, p.area, p.plan, p.source, p.boot)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(module.subprocess, 'run', rollback_process)
    p.run = lambda: module.activate(p.root, p.area, p.plan, p.target, p.boot)
    return p


def test_activate_uses_saved_candidate_auth_and_paired_live_admission(activation):
    p = activation
    protected = copy.deepcopy(p.old_state['untouched_quality'])
    p.run()
    assert ('candidate_auth_root', p.candidate_area / 'authentication') in p.events
    assert p.events.index('commit_worker') < p.events.index('admission_target') < p.events.index('launch_target')
    assert 'restore_subprocess' not in p.events
    assert p.environment.state()['untouched_quality'] == protected
    assert p.module.read(p.auth_path)['accounts']['codex'] == {'retained': 'codex-account'}
    assert p.module.read(p.auth_path)['accounts']['workbuddy'] == p.new_account
    assert p.module.read(p.record_path)['status'] == 'completed'
    assert p.module.read(p.paired_path)['status'] == 'completed'
    assert {key: p.boot[key] for key in p.originals} == p.originals


def test_target_health_failure_restores_worker_before_old_admission_and_launch(activation):
    p = activation
    p.behavior['health_fail'] = True
    with pytest.raises(ValueError, match='api_binding_invalid'):
        p.run()
    assert p.events.index('restore_subprocess') < p.events.index('admission_source') < p.events.index('launch_source')
    state = p.environment.state()
    assert state['environment_digest'] == p.old_state['environment_digest']
    assert state['models']['hy4free'] == p.old_check
    assert state['untouched_quality'] == p.old_state['untouched_quality']
    assert state['sdk_integration_records']['new-cert'] == p.new_certificate
    assert state['model_check_history'][0] == {'retained': 'history'}
    assert p.module.read(p.auth_path)['accounts']['workbuddy'] == p.old_account
    assert p.module.read(p.paired_path)['status'] == 'rolled_back'
    assert not p.marker.exists() and not p.pending_path.exists()
    assert {key: p.boot[key] for key in p.originals} == p.originals


def test_restore_failure_keeps_barrier_and_never_launches_old_api(activation):
    p = activation
    p.behavior.update(health_fail=True, restore_fail=True)
    with pytest.raises(ValueError, match='restore_failed'):
        p.run()
    assert 'admission_source' not in p.events and 'launch_source' not in p.events
    assert p.marker.exists() and p.pending_path.exists()
    assert p.module.read(p.paired_path)['status'] == 'needs_review'
    assert p.module.read(p.record_path)['status'] != 'completed'
    assert {key: p.boot[key] for key in p.originals} == p.originals


@pytest.mark.parametrize('change', ['candidate_state', 'candidate_account', 'audit_hash', 'source_account'])
def test_changed_saved_binding_blocks_before_worker_commit(activation, change):
    p = activation
    if change == 'candidate_state':
        value = p.module.read(p.candidate_state_path)
        value['default_model_id'] = 'different-model'
        atomic(p.candidate_state_path, value)
    elif change == 'candidate_account':
        value = p.module.read(p.candidate_auth_path)
        value['accounts']['workbuddy']['revision'] = 10
        atomic(p.candidate_auth_path, value)
    elif change == 'audit_hash':
        value = p.module.read(p.area / 'target-audit.json')
        value['receipt_sha256'] = 'changed'
        atomic(p.area / 'target-audit.json', value)
    else:
        value = p.module.read(p.auth_path)
        value['accounts']['workbuddy']['revision'] = 10
        atomic(p.auth_path, value)
    with pytest.raises(ValueError, match='changed'):
        p.run()
    assert 'commit_worker' not in p.events and 'launch_target' not in p.events
    assert p.environment.state() == p.old_state


def prepare_direct_restore(p):
    atomic(p.state_path, p.candidate_state)
    auth = p.module.read(p.auth_path)
    auth['accounts']['workbuddy'] = p.new_account
    atomic(p.auth_path, auth)
    p.make_marker()
    p.stopped = True


def test_restore_rejects_changed_account_before_any_worker_mutation(activation):
    p = activation
    prepare_direct_restore(p)
    value = p.module.read(p.auth_path)
    value['accounts']['workbuddy'] = {'revision': 10, 'authenticated': True}
    atomic(p.auth_path, value)
    before = p.state_path.read_bytes(), p.auth_path.read_bytes()
    with pytest.raises(ValueError, match='account_changed'):
        p.module.restore(p.root, p.area, p.plan, p.source, p.boot)
    assert (p.state_path.read_bytes(), p.auth_path.read_bytes()) == before


@pytest.mark.parametrize('field', ['owner', 'target', 'previous', 'phase'])
def test_restore_rejects_unbound_startup_transaction_without_mutation(activation, field):
    p = activation
    prepare_direct_restore(p)
    pending = p.module.read(p.pending_path)
    if field == 'owner':
        pending['owner_pid'] += 1
    elif field in {'target', 'previous'}:
        pending[field]['source_digest'] = 'f' * 64
    else:
        pending['phase'] = 'unrelated'
    atomic(p.pending_path, pending)
    before = p.state_path.read_bytes(), p.auth_path.read_bytes()
    with pytest.raises(ValueError, match='unconfirmed|changed|invalid'):
        p.module.restore(p.root, p.area, p.plan, p.source, p.boot)
    assert (p.state_path.read_bytes(), p.auth_path.read_bytes()) == before


def test_restore_rejects_unconfirmed_process_ancestry_before_mutation(activation):
    p = activation
    prepare_direct_restore(p)
    p.behavior['ancestry_mismatch'] = True
    before = p.state_path.read_bytes(), p.auth_path.read_bytes()
    with pytest.raises(ValueError, match='owner_unconfirmed'):
        p.module.restore(p.root, p.area, p.plan, p.source, p.boot)
    assert (p.state_path.read_bytes(), p.auth_path.read_bytes()) == before


@pytest.mark.parametrize('field,value', [('status', 'failed'), ('phase', 'model_verification'),
                                        ('cleanup_complete', False), ('auth_submitted', False),
                                        ('model_submitted', False)])
def test_activation_requires_completed_original_verification(activation, field, value):
    p = activation
    record = p.module.read(p.record_path)
    record[field] = value
    atomic(p.record_path, record)
    before = p.state_path.read_bytes(), p.auth_path.read_bytes()
    with pytest.raises(ValueError, match='verification_not_complete'):
        p.run()
    assert 'commit_worker' not in p.events
    assert (p.state_path.read_bytes(), p.auth_path.read_bytes()) == before


@pytest.mark.parametrize('field,value', [('default_model_id', 'externally-changed-model'),
                                        ('configuration_revision', 4), ('service_site_digest', 'different-site'),
                                        ('authentication_revision', 10)])
def test_restore_rejects_unrelated_runtime_binding_drift(activation, field, value):
    p = activation
    prepare_direct_restore(p)
    state = p.module.read(p.state_path)
    state[field] = value
    atomic(p.state_path, state)
    before = p.state_path.read_bytes(), p.auth_path.read_bytes()
    with pytest.raises(ValueError, match='binding_changed'):
        p.module.restore(p.root, p.area, p.plan, p.source, p.boot)
    assert (p.state_path.read_bytes(), p.auth_path.read_bytes()) == before
