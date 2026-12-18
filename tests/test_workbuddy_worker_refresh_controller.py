"""Private refresh controller: isolated files and fake installer/auth/model only."""
import asyncio
import copy
import importlib.util
import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT=Path(__file__).resolve().parents[1]


@pytest.fixture
def controller(tmp_path,monkeypatch):
    import sap_business_agents_platform.workbuddy_sdk_update as updating
    import sap_business_agents_platform.workbuddy_online_update as online
    import sap_business_agents_platform.workbuddy_job as jobs
    import sap_business_agents_platform.workbuddy_auth_context as context
    from sap_business_agents_platform.sdk_manager import SDKManager
    spec=importlib.util.spec_from_file_location('refresh_controller_under_test',ROOT/'scripts/refresh-workbuddy-worker.py')
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    p=SimpleNamespace(module=m,root=tmp_path/'repo',calls=[],behavior={},cleanup=True,closed=0,activity=False,held_locks=set())
    p.area=p.root/'.local-data/refresh';p.archive=p.root/'.local-data/startup-releases/target'
    p.area.mkdir(parents=True);(p.archive/'source').mkdir(parents=True)
    def save(path,value):
        path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps(copy.deepcopy(value)),encoding='utf-8')
    p.save=save
    bootstrap=p.root/'bootstrap.exe';bootstrap.write_bytes(b'fake bootstrap')
    p.state_path=p.root/'.local-data/runtimes/workbuddy/state.json'
    p.auth_path=p.root/'.local-data/sdk-runtimes/authentication.json'
    state={'environment_digest':'a'*64,'enabled':True,'default_model_id':'saved-model','service_site':'china',
           'authentication_revision':9,'installation':{'python':str(bootstrap),'python_sha256':m.sha(bootstrap)}}
    save(p.state_path,state);save(p.auth_path,{'accounts':{'workbuddy':{'revision':9}},'operations':{}})
    p.plan={'operation_id':'update_'+'f'*32,'request_id':'refresh-test','sdk_version':'0.3.299','cli_version':'2.180.0',
            'base':{'source_digest':'base','listener_identity':{'ProcessId':12}},'base_site':{'pid':13},
            'target':{'source_digest':'b'*64}}
    save(p.root/'.local-data/startup-api-current.json',p.plan['base'])
    save(p.root/'.local-data/site-builds/current.json',p.plan['base_site'])
    save(p.root/'.local-data/sdk-runtimes/default.json',{'provider':'codex'})
    with sqlite3.connect(p.root/'.local-data/platform.sqlite3') as db:
        for table in ('agent_acceptance_campaigns','agent_acceptance_cases','agent_acceptance_events',
                      'agent_validation_attempts','agent_published_identities','free_query_history_settings',
                      'integration_bindings','integration_connections'):
            db.execute(f'CREATE TABLE {table} (id TEXT, status TEXT)')
            db.execute(f'INSERT INTO {table} VALUES (?,?)',('saved','PASS'))
    (p.root/'.env').write_text('isolated-test-value')
    p.protected=[p.state_path,p.auth_path,p.root/'.env',p.root/'.local-data/sdk-runtimes/default.json']
    p.before={str(path):path.read_bytes() for path in p.protected}
    p.anchor={'backend':{'old_state':state},'source_binding':updating.source_binding(state),
              'protected':m.protected(p.root),'authentication_sha256':m.sha(p.auth_path),
              'worker_state_sha256':m.sha(p.state_path)}
    save(p.area/'source-anchor.json',p.anchor)
    p.record_path=p.root/'.local-data/sdk-update-jobs/workbuddy'/(p.plan['operation_id']+'.json')
    p.marker=p.root/'.local-data/startup-maintenance.json'
    @contextmanager
    def lock(path,*args,**kwargs):
        key=str(path)
        if key in p.held_locks:raise ValueError('synthetic_owner_busy')
        p.held_locks.add(key)
        p.calls.append(('lock',str(path)))
        try:yield
        finally:p.held_locks.remove(key)
    @contextmanager
    def maintenance(*args,**kwargs):
        p.calls.append(('maintenance',))
        yield
    control=SimpleNamespace(atomic=save,file_lock=lock,mcp_maintenance=maintenance,activity=lambda data:p.activity)
    p.boot={'control':control,'jobs_pending':lambda root,owner=None:False,
            'assert_writers':lambda root,pids:p.calls.append(('writers',tuple(pids)))}
    async def close_auth():p.calls.append(('registry_auth_close',))
    async def close_supervisor():p.calls.append(('registry_supervisor_close',))
    p.environment=SimpleNamespace(state=lambda:m.read(p.state_path),state_path=p.state_path)
    p.registry=SimpleNamespace(workbuddy=SimpleNamespace(environment=p.environment,supervisor=SimpleNamespace(close=close_supervisor)),
                               authentication_service=SimpleNamespace(path=p.auth_path,close=close_auth))
    p.registry._await_update=lambda awaitable:SDKManager._await_update(p.registry,awaitable)
    monkeypatch.setattr(m,'registry_for',lambda root:p.registry)
    monkeypatch.setattr(jobs,'process_identity',lambda pid:'test-process-creation')
    monkeypatch.setattr(context,'source_signature',lambda root:'wrong-source' if p.behavior.get('auth_source_drift') and Path(root)==p.root else 'same-source')
    p.cache=p.root/'.local-data/sdk-update-cache/workbuddy/cache'
    save(p.cache/'verified.json',{'target':'0.3.299','package':'codebuddy-agent-sdk'})
    class Updater:
        def __init__(self,*a,**kw):p.calls.append(('updater',))
        def _cache(self,target):assert target=='0.3.299';return p.cache
        def _verify_files(self,*a):p.calls.append(('verify_cache',))
        def worker_refresh_binding(self,source,binding,bundle):
            assert source==p.plan['target']['source_digest'] and binding==p.anchor['source_binding']
            return {'proof':'frozen'}
        def prepare_candidate(self,bundle,binding,emit,**kw):
            p.calls.append(('prepare',));emit(phase='installation')
            if p.behavior.get('prepare_blocked'):
                p.thread_started.set()
                if not p.thread_release.wait(5):raise ValueError('synthetic_thread_not_released')
                p.thread_finished.set()
            if p.behavior.get('prepare_fail'):raise ValueError('synthetic_prepare_failure')
            if p.behavior.get('binding_drift'):
                changed=m.read(p.state_path);changed['default_model_id']='external-change';save(p.state_path,changed)
            if p.behavior.get('source_drift_after_prepare'):p.behavior['auth_source_drift']=True
            return {'environment_digest':'c'*64,'sdk_version':'0.3.299','cli_version':'2.180.0','activated':False}
    class Backend:
        def __init__(self,registry,record,*,anchor):
            p.backend=self;p.calls.append(('backend',));self.record=record
            self.session=SimpleNamespace(authentication=SimpleNamespace(_account=lambda provider:{'revision':9,'identity':'same'}),
                environment=SimpleNamespace(state=lambda:{'environment_digest':'c'*64}))
        async def verify(self,receipt,emit,claim_model,*,claim_auth):
            p.calls.append(('verify',));claim_auth()
            assert m.read(p.record_path)['auth_submitted'] is True
            p.calls.append(('official_auth',));emit(phase='authentication_verification')
            if p.behavior.get('concurrent_attempt'):
                with pytest.raises(ValueError,match='owner_busy'):
                    await m.prepare_and_verify(p.root,p.area,p.plan,p.archive,p.boot)
            if p.behavior.get('cancel_during_auth'):raise asyncio.CancelledError()
            if p.behavior.get('auth_fail'):raise ValueError('synthetic_auth_failure')
            if p.behavior.get('claim_auth_twice'):claim_auth()
            claim_model()
            assert m.read(p.record_path)['model_submitted'] is True
            p.calls.append(('model',));emit(phase='model_verification')
            if p.behavior.get('model_fail'):raise ValueError('synthetic_model_failure')
            if p.behavior.get('claim_model_twice'):claim_model()
            if p.behavior.get('cleanup_pending'):p.cleanup=False
            if p.behavior.get('marker_replaced'):save(p.marker,{'pid':999,'operation':'foreign'})
            return SimpleNamespace(certificate={'id':'target-cert'},model_check={'compatible':True},snapshot={'environment_digest':'c'*64})
        def cleanup_complete(self):return p.cleanup
        async def close(self):
            p.closed+=1;p.calls.append(('backend_close',))
            if p.behavior.get('close_cleanup_pending'):p.cleanup=False
    monkeypatch.setattr(updating,'WorkBuddyPackageUpdate',Updater)
    monkeypatch.setattr(online,'UpdateBackend',Backend)
    p.run=lambda:asyncio.run(m.prepare_and_verify(p.root,p.area,p.plan,p.archive,p.boot))
    p.count=lambda name:sum(call[0]==name for call in p.calls)
    return p


def assert_live_preserved(p):
    assert {str(path):path.read_bytes() for path in p.protected}==p.before


def test_success_uses_single_durable_allowance_and_preserves_live(controller):
    p=controller;p.run()
    assert p.count('official_auth')==p.count('model')==p.count('prepare')==1
    assert_live_preserved(p)
    record=p.module.read(p.record_path)
    assert record['auth_submitted'] is True and record['model_submitted'] is True
    assert record['phase']=='ready_for_paired_activation' and record['cleanup_complete'] is True
    assert not p.marker.exists() and (p.area/'target-audit.json').exists()
    with pytest.raises(ValueError,match='already_recorded_no_retry'):p.run()
    assert p.count('official_auth')==p.count('model')==p.count('prepare')==1


def test_operation_owner_lock_prevents_concurrent_duplicate_dispatch(controller):
    p=controller;p.behavior['concurrent_attempt']=True;p.run()
    assert p.count('prepare')==p.count('official_auth')==p.count('model')==1
    assert not p.held_locks and not p.marker.exists()
    assert_live_preserved(p)


def test_cancel_after_auth_dispatch_consumes_allowance_and_cleans_owned_marker(controller):
    p=controller;p.behavior['cancel_during_auth']=True
    with pytest.raises(asyncio.CancelledError):p.run()
    assert p.count('official_auth')==1 and p.count('model')==0
    record=p.module.read(p.record_path)
    assert record['auth_submitted'] is True and record['model_submitted'] is False and record['status']=='failed'
    assert not p.marker.exists() and not p.held_locks
    assert_live_preserved(p)


def test_cancelling_preparation_drains_owned_thread_before_cleanup_confirmed(controller):
    p=controller;p.behavior['prepare_blocked']=True
    p.thread_started=threading.Event();p.thread_release=threading.Event();p.thread_finished=threading.Event()
    async def scenario():
        task=asyncio.create_task(p.module.prepare_and_verify(p.root,p.area,p.plan,p.archive,p.boot))
        assert await asyncio.to_thread(p.thread_started.wait,3)
        task.cancel()
        try:
            await asyncio.sleep(.02)
            assert not task.done(), 'owned installer thread must drain before reporting cleaned cancellation'
            assert p.module.read(p.record_path)['status']=='running'
        finally:p.thread_release.set()
        with pytest.raises(asyncio.CancelledError):await task
    asyncio.run(scenario())
    assert p.thread_finished.is_set() and p.count('official_auth')==p.count('model')==0
    record=p.module.read(p.record_path)
    assert record['status']=='failed' and record['cleanup_complete'] is True
    assert_live_preserved(p)


def test_changed_maintenance_marker_never_reports_ready_or_deletes_foreign_marker(controller):
    p=controller;p.behavior['marker_replaced']=True
    with pytest.raises(ValueError,match='maintenance_'):p.run()
    assert p.module.read(p.marker)=={'pid':999,'operation':'foreign'}
    assert p.module.read(p.record_path)['status']!='needs_review'
    assert not (p.area/'target-audit.json').exists()
    assert_live_preserved(p)


@pytest.mark.parametrize('failure,auth,model',[('prepare_fail',0,0),('auth_fail',1,0),('model_fail',1,1)])
def test_failed_preparation_or_probe_preserves_live_and_consumes_allowance(controller,failure,auth,model):
    p=controller;p.behavior[failure]=True
    with pytest.raises(ValueError,match='synthetic_'):p.run()
    assert_live_preserved(p)
    assert p.count('official_auth')==auth and p.count('model')==model
    record=p.module.read(p.record_path)
    assert record['status']=='failed' and record['cleanup_complete'] is True
    assert record['auth_submitted'] is bool(auth) and record['model_submitted'] is bool(model)
    assert not p.marker.exists() and not (p.area/'target-audit.json').exists()
    with pytest.raises(ValueError,match='already_recorded_no_retry'):p.run()
    assert p.count('prepare')==1 and p.count('official_auth')==auth and p.count('model')==model


@pytest.mark.parametrize('kind',['auth','model'])
def test_second_claim_is_refused_before_a_second_dispatch(controller,kind):
    p=controller;p.behavior['claim_'+kind+'_twice']=True
    with pytest.raises(ValueError,match='allowance_consumed'):p.run()
    assert p.count('official_auth')==1 and p.count('model')==(kind=='model')
    assert p.module.read(p.record_path)[kind+'_submitted'] is True
    assert_live_preserved(p)


@pytest.mark.parametrize('drift',['binding_drift','source_drift_after_prepare'])
def test_drift_after_preparation_blocks_auth_and_model(controller,drift):
    p=controller;p.behavior[drift]=True
    with pytest.raises(ValueError,match='changed'):p.run()
    assert p.count('official_auth')==p.count('model')==0
    assert not p.marker.exists() and not (p.area/'target-audit.json').exists()
    if drift=='binding_drift':assert p.environment.state()['default_model_id']=='external-change'
    else:assert_live_preserved(p)


def test_mismatched_auth_source_rejected_before_preparing(controller):
    p=controller;p.behavior['auth_source_drift']=True
    with pytest.raises(ValueError,match='authentication_source_changed'):p.run()
    assert p.count('prepare')==p.count('official_auth')==p.count('model')==0
    assert not p.record_path.exists();assert_live_preserved(p)


def test_activity_blocks_before_preparation(controller):
    p=controller;p.activity=True
    with pytest.raises(ValueError,match='activity_or_cleanup_pending'):p.run()
    assert p.count('prepare')==p.count('official_auth')==p.count('model')==0
    assert_live_preserved(p)


def test_cleanup_pending_keeps_barrier_and_never_publishes_ready(controller):
    p=controller;p.behavior['cleanup_pending']=True
    with pytest.raises(ValueError,match='cleanup_unconfirmed'):p.run()
    record=p.module.read(p.record_path)
    assert record['status']=='cleanup_pending' and record['cleanup_complete'] is False
    assert p.marker.exists() and not (p.area/'target-audit.json').exists()
    assert_live_preserved(p)


def test_close_must_confirm_cleanup_before_success_is_published(controller):
    p=controller;p.behavior['close_cleanup_pending']=True
    with pytest.raises(ValueError,match='cleanup_unconfirmed'):p.run()
    record=p.module.read(p.record_path)
    assert record['status']=='cleanup_pending' and record['cleanup_complete'] is False
    assert p.marker.exists() and not (p.area/'target-audit.json').exists()
    assert_live_preserved(p)
