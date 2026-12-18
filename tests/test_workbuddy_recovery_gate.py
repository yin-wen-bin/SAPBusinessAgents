"""Saved compatibility evidence, never a live SDK call."""
import asyncio
import copy
import json

import pytest

from sap_business_agents_platform import workbuddy_model_protocol as protocol, workbuddy_update_recovery as recovery
from sap_business_agents_platform.sdk_manager import SDKManagerError
from sap_business_agents_platform.workbuddy_environment import digest
from sap_business_agents_platform.workbuddy_integration import protocol_digest
from sap_business_agents_platform.workbuddy_site import binding, make_configuration


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding='utf-8')


def seed(registry,parent):
    op=parent['operation_id'];root=registry.online_update.root;src=parent['source_binding'];model=src['default_model_id']
    key=parent['candidate_environment_digest']; env=root/op/'candidate/.local-data/runtimes/workbuddy';task='model_check_'+digest(op)
    # The in-memory tool returns synchronously, also when the surrounding test
    # owns an event loop. Use its actual receipt rather than inventing one.
    echo=protocol.Challenge();call=echo.handle(protocol.TOOL,{'challenge':echo.challenge})
    with pytest.raises(StopIteration) as returned:call.send(None)
    response=returned.value.value
    output={**response,'status':'ok','optional':None,'count':1,'nested':{'kind':'echo'}}
    out=digest(json.dumps(output));site=binding(src)
    bind={'environment_digest':key,'authentication_revision':src['authentication_revision'],**site}
    job={**bind,'task_id':task,'operation':'model_check','runtime_model':model,'status':'completed','cleanup_complete':True,
          'result_metadata':{'structured_terminal':True,'output_format':'native_json_schema','actual_model':model,'identity_source':'assistant_message','output_sha256':out}}
    check={**bind,'status':'compatible','model_id':model,'actual_model':model,'model_identity_source':'assistant_message','source_job_id':task,
           'compatible':True,'identity_known':True,'probe_contract':protocol.CONTRACT,'model_protocol_digest':protocol_digest(),
           'schema_sha256':digest(protocol.SCHEMA),'proof':echo.verify(output),'probe_diagnostics':echo.diagnostics(output),
           'output_sha256':out,'source_job_digest':digest(job)}
    check['check_digest']=digest(check)
    state={**bind,'enabled':True,'default_model_id':model,'models':{model:check},
           'model_check_requests':{op:{**bind,'job_id':task,'status':'completed','result':check}}}
    jp=env/'jobs'/(digest(task)+'.json');sp=env/'state.json';write(jp,job);write(sp,state)
    rp=registry.repository_root/'.local-data/sdk-update-cache/workbuddy'/('candidate-'+op)/'result.json'
    write(rp,{'operation_id':op,'environment_digest':key,'sdk_version':parent['target_version'],'source_binding':src,'activated':False,'cleanup_complete':True})
    return sp,jp,rp


@pytest.fixture
def saved(tmp_path,monkeypatch):
    from tests.test_workbuddy_update_recovery import setup,PARENT
    m,active,events,p,raw=setup(tmp_path,monkeypatch)
    parent=json.loads(raw);folder=m.online_update.root/PARENT/'candidate/.local-data/runtimes/workbuddy'
    return m,parent,active,folder/'state.json',next((folder/'jobs').glob('*.json')),events


@pytest.mark.parametrize('change,reason',[
    ('unchanged',None),('failed','workbuddy_recovery_final_missing'),('missing_job','workbuddy_recovery_evidence_unavailable'),
    ('missing_receipt','workbuddy_recovery_receipt_invalid'),('forged_receipt','workbuddy_recovery_receipt_invalid'),
    ('mismatched_output','workbuddy_recovery_receipt_invalid'),('missing_install_receipt','workbuddy_recovery_evidence_unavailable'),
    ('unknown_model','workbuddy_recovery_model_not_verified'),('foreign_job','workbuddy_recovery_evidence_unavailable'),
    ('not_native','workbuddy_recovery_final_missing'),('missing_echo_observation','workbuddy_recovery_receipt_invalid'),
    ('cleanup','workbuddy_recovery_cleanup_unconfirmed'),('auth','sdk_update_binding_changed'),
    ('site','sdk_update_binding_changed'),('stale_protocol','workbuddy_recovery_protocol_changed')])
def test_status_rechecks_saved_evidence_without_actions(saved,change,reason):
    m,parent,active,sp,jp,events=saved; op=parent['operation_id']
    assert m.maintenance_status('workbuddy')['recovery']['available']
    state=json.loads(sp.read_bytes());job=json.loads(jp.read_bytes());check=state['models'][active['default_model_id']]
    if change=='failed':job.update(status='timed_out');job.pop('result_metadata')
    if change=='not_native':job['result_metadata']['output_format']='text'
    if change=='foreign_job':job['task_id']='other-attempt'
    if change=='cleanup':job['cleanup_complete']=False
    if change=='missing_receipt':check.pop('proof')
    if change=='missing_echo_observation':check.pop('probe_diagnostics')
    if change=='forged_receipt':check['proof']['receipt_digest']='f'*64
    if change=='mismatched_output':check['output_sha256']='0'*64
    if change=='unknown_model':check['identity_known']=False
    if change=='stale_protocol':check['model_protocol_digest']='1'*64
    if change=='auth':active['authentication_revision']+=1
    if change=='site':active.update(make_configuration('international',10))
    check['check_digest']=digest({k:v for k,v in check.items() if k!='check_digest'})
    state['model_check_requests'][op]['result']=copy.deepcopy(check);write(sp,state);write(jp,job)
    if change=='missing_job':jp.unlink()
    if change=='missing_install_receipt':(m.repository_root/'.local-data/sdk-update-cache/workbuddy'/('candidate-'+op)/'result.json').unlink()
    offered=m.maintenance_status('workbuddy')['recovery']
    assert offered.get('blocked_reason')==reason and offered['available'] is (reason is None)
    assert not events


def test_invalid_source_rejected_before_creating_any_operation(saved):
    m,parent,_,sp,jp,events=saved;job=json.loads(jp.read_bytes());job.pop('result_metadata');job.update(status='timed_out');write(jp,job)
    old=(m.online_update.root/(parent['operation_id']+'.json')).read_bytes()
    with pytest.raises(SDKManagerError) as caught:
        asyncio.run(m.recover_update('codebuddy-agent-sdk',parent['operation_id'],expected_target_version=parent['target_version']))
    assert caught.value.code=='workbuddy_update_recovery_unavailable' and caught.value.detail['reason']=='workbuddy_recovery_final_missing'
    assert not list(m.online_update.root.glob('recovery_*.json')) and not events and m.online_update.task is None
    assert (m.online_update.root/(parent['operation_id']+'.json')).read_bytes()==old


def test_child_cannot_display_cached_or_other_parents_proof(saved):
    m,p,_,_,jp,_=saved;root=m.online_update.root;op=p['operation_id']
    child={**p,'operation_id':'recovery_'+'c'*32,'parent_operation_id':op,'phase':'recovery_verification',
           'parent_digest':recovery.file_hash(root/(op+'.json')),'recovery':{'available':True},'model_check_limit':0}
    job=json.loads(jp.read_bytes());job.update(status='timed_out');job.pop('result_metadata');write(jp,job)
    child_path=root/(child['operation_id']+'.json');write(child_path,child);m.online_update.record=child;m.online_update.publish()
    old=child_path.read_bytes()
    assert m.maintenance_status('workbuddy')['recovery']['blocked_reason']=='workbuddy_recovery_final_missing'
    assert child_path.read_bytes()==old and child['recovery']=={'available':True}
    child['parent_digest']='0'*64;write(child_path,child)
    assert m.maintenance_status('workbuddy')['recovery']['blocked_reason']=='workbuddy_recovery_evidence_unavailable'
    write(child_path,[])
    assert m.maintenance_status('workbuddy')['recovery']=={'available':False,'blocked_reason':'workbuddy_recovery_evidence_unavailable'}
