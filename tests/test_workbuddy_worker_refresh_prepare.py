"""Worker-only maintenance through fake pip/CLI; no real vendor calls."""
import copy
import json
import os
from pathlib import Path

import pytest

from sap_business_agents_platform.sdk_manager import SDKManagerError
from sap_business_agents_platform.sdk_update import sha
from sap_business_agents_platform.workbuddy_environment import digest
from tests.test_workbuddy_sdk_update import pipeline


@pytest.fixture
def refresh(pipeline):
    p=pipeline
    p.bundle=p.updater.prepare('1.1.0',lambda **v:None)
    p.old=p.updater.prepare_candidate(p.bundle,{},lambda **v:None,operation_id='update_'+'1'*32)
    p.binding={'environment_digest':p.old['environment_digest'],'default_model_id':'same-model',
               'authentication_revision':9,'service_site':'china'}
    source={'src/sap_business_agents_platform/workbuddy_worker.py':b'refreshed_worker=True\n',
            'scripts/example.py':b'unchanged=True\n'}
    body={'version':1,'files':{k:__import__('hashlib').sha256(v).hexdigest() for k,v in source.items()},'dependencies':{}}
    p.source_digest=digest(body)
    p.archive=p.root/'.local-data/startup-releases'/p.source_digest
    for name,value in source.items():
        path=p.archive/'source'/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(value)
    (p.archive/'manifest.json').write_text(json.dumps({**body,'digest':p.source_digest}),encoding='utf-8')
    p.updater=copy.copy(p.updater)
    p.updater.worker=p.archive/'source/src/sap_business_agents_platform/workbuddy_worker.py'
    p.updater.worker_hash=sha(p.updater.worker)
    p.proof=p.updater.worker_refresh_binding(p.source_digest,p.binding,p.bundle)
    return p


def test_refresh_same_sdk_cli_dependencies_new_frozen_worker_no_network_or_activation(refresh):
    p=refresh;before=p.state.read_bytes();network=list(p.network)
    receipt=p.updater.prepare_candidate(p.bundle,p.binding,lambda **v:None,
        operation_id='update_'+'2'*32,worker_refresh=p.proof)
    new=p.updater.verify_candidate(receipt);old=p.updater.verify_candidate(p.old)
    assert p.state.read_bytes()==before and p.network==network and not receipt['activated']
    assert new['environment_digest']!=old['environment_digest']
    for field in ('sdk_version','cli_version','dependencies','dependency_lock_digest','sdk_wheel_digest'):
        assert new[field]==old[field]
    assert new['files']['worker.py']==sha(p.updater.worker)!=old['files']['worker.py']
    assert new['worker_refresh']==p.proof==receipt['worker_refresh']
    count=len(p.calls)
    assert p.updater.prepare_candidate(p.bundle,p.binding,lambda **v:None,
        operation_id='update_'+'2'*32,worker_refresh=p.proof)==receipt
    assert len(p.calls)==count


def test_normal_upgrade_cannot_take_new_worker_from_frozen_source(refresh):
    p=refresh
    with pytest.raises(ValueError,match='workbuddy_worker_source_invalid'):
        p.updater.prepare_candidate(p.bundle,p.binding,lambda **v:None)


@pytest.mark.parametrize('bad',['proof','source','extra_source','manifest','old_worker','extra_old',
                              'binding','sdk_target','cli_hash','wheel_hash','worker_path','bootstrap','lock'])
def test_refresh_proof_drift_fails_before_install(refresh,bad):
    p=refresh;before=p.state.read_bytes();count=len(p.calls)
    old=Path(p.updater.verify_candidate(p.old)['directory'])
    if bad=='proof':p.proof['extra']='not-allowed'
    if bad=='source':p.updater.worker.write_bytes(b'changed')
    if bad=='extra_source':(p.archive/'source/unknown.py').write_bytes(b'unknown')
    if bad=='manifest':(p.archive/'manifest.json').write_text('{}')
    if bad=='old_worker':(old/'worker.py').write_bytes(b'changed')
    if bad=='extra_old':(old/'unexpected.py').write_bytes(b'changed')
    if bad=='binding':p.binding['authentication_revision']=10
    if bad=='sdk_target':p.bundle['target']='1.2.0'
    if bad=='cli_hash':p.bundle['cli_binding']['sha256']='a'*64
    if bad=='wheel_hash':next(v for v in p.bundle['files'].values() if v['name']=='codebuddy-agent-sdk')['sha256']='a'*64
    if bad=='worker_path':p.updater.worker=p.worker;p.updater.worker_hash=sha(p.worker)
    if bad=='bootstrap':p.bootstrap.write_bytes(b'changed')
    if bad=='lock':(old/'workbuddy-requirements.lock').write_text('changed')
    with pytest.raises((SDKManagerError,ValueError)):
        p.updater.prepare_candidate(p.bundle,p.binding,lambda **v:None,worker_refresh=p.proof)
    assert len(p.calls)==count and p.state.read_bytes()==before


@pytest.mark.parametrize('change',['pip','new_dependency','cli','source_during_install'])
def test_refresh_installed_version_and_final_source_are_rechecked(refresh,change):
    p=refresh;before=p.state.read_bytes();original=p.runner
    def changed(command,**kwargs):
        result=original(command,**kwargs)
        if '-c' in command and 'worker_surface' not in command[-1] and change in {'pip','new_dependency'}:
            info=json.loads(result.stdout);info['dependencies']['pip' if change=='pip' else 'unexpected']='9.0.0'
            result.stdout=json.dumps(info)
        if '--version' in command and change=='cli':result.stdout='CodeBuddy Code v2.999.1'
        if 'install' in command and change=='source_during_install':p.updater.worker.write_bytes(b'changed=True\n')
        return result
    prepare=p.helper.prepare
    p.helper.prepare=lambda *a,**kw:prepare(*a,**{**kw,'run':changed})
    with pytest.raises(ValueError):
        p.updater.prepare_candidate(p.bundle,p.binding,lambda **v:None,worker_refresh=p.proof)
    assert p.state.read_bytes()==before


def test_refresh_rejects_hardlinked_frozen_source(refresh):
    p=refresh;target=p.archive/'source/scripts/example.py';original=target.read_bytes()
    target.unlink();other=p.root/'hardlink.py';other.write_bytes(original);os.link(other,target)
    with pytest.raises(SDKManagerError):
        p.updater.prepare_candidate(p.bundle,p.binding,lambda **v:None,worker_refresh=p.proof)


def test_refresh_rejects_missing_original_environment_binding(refresh):
    p=refresh
    with pytest.raises(SDKManagerError):p.updater.worker_refresh_binding(p.source_digest,{},p.bundle)
    with pytest.raises(SDKManagerError):
        p.updater.prepare_candidate(p.bundle,{},lambda **v:None,worker_refresh=p.proof)
