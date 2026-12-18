import asyncio
import copy
import json
from pathlib import Path

import pytest

from sap_business_agents_platform.workbuddy_environment import WorkBuddyError, digest, file_hash
from sap_business_agents_platform.workbuddy_model_protocol import Challenge, SCHEMA, TOOL
from sap_business_agents_platform.workbuddy_model_probe import DataEnvelopeProbe
from sap_business_agents_platform.workbuddy_online_update import model_failure_detail
from tests.test_workbuddy_three_layers import fixture


def exchange():
    c = Challenge()
    echo = asyncio.run(c.handle(TOOL, {'challenge': c.challenge}))
    return c, {'data':{**echo,'status':'ok','count':1,'optional':None,'nested':{'kind':'echo'}}}


@pytest.mark.parametrize('case,reason', [
    ('flat','probe_data_outer'),('double','probe_data_outer'),('string','probe_data_outer'),
    ('sibling','probe_data_outer'),('extra','probe_data_fields'),('missing','probe_data_fields'),
    ('boolean','probe_data_fields'),('null_string','probe_data_fields'),('wrong_receipt','probe_echo_mismatch'),
    ('wrong_challenge','probe_echo_mismatch')])
def test_never_repairs_bad_fields_or_invents_receipts(case,reason):
    c, wire = exchange()
    value = copy.deepcopy(wire)
    if case == 'flat': value = value['data']
    if case == 'double': value = {'data':value}
    if case == 'string': value = {'data':json.dumps(value['data'])}
    if case == 'sibling': value['extra'] = 'wrong'
    if case == 'extra': value['data']['extra'] = 1
    if case == 'missing': del value['data']['optional']
    if case == 'boolean': value['data']['count'] = True
    if case == 'null_string': value['data']['optional'] = 'null'
    if case == 'wrong_receipt': value['data']['receipt'] = c.challenge
    if case == 'wrong_challenge': value['data']['challenge'] = c.receipt
    handler = DataEnvelopeProbe(c)
    for phase,origin in [('native_candidate','formatter_hook'),('native_terminal','native_terminal')]:
        reply = handler.check(value,phase=phase,origin=origin,submission_id='a'*64)['repair_feedback']
        assert not reply['terminal_validated'] and reply['probe_reason']==reason and reply['instruction']
        assert c.receipt not in json.dumps(reply) and c.challenge not in json.dumps(reply)
    with pytest.raises(WorkBuddyError):
        handler.result({'text':json.dumps(value),'output_format':'native_json_schema'})


@pytest.mark.parametrize('model,success',[('verified-model',True),('no-terminal',False),('spoofed-terminal',False)])
def test_supervised_native_probe_to_model_check(tmp_path,monkeypatch,model,success):
    manager, release = fixture(tmp_path,monkeypatch)
    worker=Path(release['directory'])/release['worker']
    worker.write_bytes((Path(__file__).parent/'fixtures/workbuddy_envelope_worker.py').read_bytes())
    release.update(sdk_version='0.3.310',cli_version='2.190.0')
    release['files'][release['worker']] = file_hash(worker)
    op='update_'+'d'*32
    out=asyncio.run(manager.check_model(model,request_id=op))['check']
    assert out['compatible'] is success and out['identity_known'] is success
    job=json.loads((manager.environment.root/'jobs'/(digest(out['source_job_id'])+'.json')).read_bytes())
    assert job['cleanup_complete'] and job['probe_semantic_schema_sha256']==digest(SCHEMA)
    if success:
        assert out['actual_model']==model and out['proof']['tool_calls']==1
        assert job['result_metadata']['structured_terminal']
        assert job['result_metadata']['native_wire_output_sha256']!=job['result_metadata']['output_sha256']==out['output_sha256']
    else:
        assert 'proof' not in out and 'result_metadata' not in job


def test_version_pair_is_explicit_and_no_case_matching_by_version_only():
    for pair in [('0.3.299','2.180.0'),('0.3.310','other'),('future','2.190.0')]:
        assert not DataEnvelopeProbe.matches(dict(zip(('sdk_version','cli_version'),pair)))


def test_legacy_failure_projection_is_owned_and_read_only(tmp_path):
    op='update_'+'a'*32;task='model_check_'+digest(op)
    path=tmp_path/op/'candidate/.local-data/runtimes/workbuddy/jobs'/(digest(task)+'.json')
    path.parent.mkdir(parents=True)
    rec={'operation_id':op,'phase':'model_verification','model_submitted':True,'candidate_environment_digest':'env',
         'source_binding':{'default_model_id':'m','authentication_revision':2,'service_site_digest':'site'}}
    job={'task_id':task,'operation':'model_check','status':'timed_out','cleanup_complete':True,'environment_digest':'env',
         'runtime_model':'m','authentication_revision':2,'service_site_digest':'site','failure_code':'workbuddy_deadline_exceeded',
         'last_output_check':{'phase':'native_candidate','schema_sha256':digest(SCHEMA),'schema_valid':False,
             'root_fields':{k:{'present':False} for k in SCHEMA['required']},'validation_issues':[
                 {'constraint':'required','path':'/'+k} for k in SCHEMA['required']]+[{'constraint':'additionalProperties','path':'/'}]}}
    path.write_text(json.dumps(job)); original=path.read_bytes()
    assert model_failure_detail(tmp_path,rec)=={'reason':'probe_root_fields_missing','ended_by':'workbuddy_deadline_exceeded'}
    assert path.read_bytes()==original
    assert model_failure_detail(tmp_path,{**rec,'candidate_environment_digest':'another'})=={}
    job['last_output_check']['validation_issues'].pop()
    path.write_text(json.dumps(job));assert model_failure_detail(tmp_path,rec)=={}
    job.update(probe_wire_contract=DataEnvelopeProbe.version,probe_semantic_schema_sha256=digest(SCHEMA),
               failure_diagnostic={'probe_output_reason':'probe_data_outer'})
    path.write_text(json.dumps(job));assert model_failure_detail(tmp_path,rec)['reason']=='probe_data_outer'
    job.update(failure_code='workbuddy_authentication_required')
    path.write_text(json.dumps(job));assert not model_failure_detail(tmp_path,rec)
