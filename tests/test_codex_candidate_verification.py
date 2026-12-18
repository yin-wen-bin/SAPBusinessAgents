"""Offline replay: real production bridge, SDK thread wrapper and lifecycle; no network."""
import asyncio
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import re
import runpy
from types import SimpleNamespace as NS

import pytest
from sap_business_agents_platform import codex_activation as active, codex_update_proof as proof
from sap_business_agents_platform import codex_update_recovery as recovery
from sap_business_agents_platform import startup_control as ctl
from sap_business_agents_platform.codex_environment_update import stable_target
from sap_business_agents_platform.sdk_manager import SDKManagerError
from tests.test_sdk_update import managed, StagedAdapter

USER='user@example.invalid'
PROFILE={'model':'fixture-model','effort':'high','account':hashlib.sha256(USER.encode()).hexdigest(),
         'site':{'provider':'openai','configuration_sha256':'x'},'revision':0}
OP='update_'+ctl.digest('original')[:32]

class FakeSDK:
    def __init__(self,fault=None):
        self.fault=fault;self.closed=False;self.turns=0
        self.sync=NS(request=self.request,_approval_handler=lambda *a:{'decision':'decline'})
        self._client=NS(_sync=self.sync)
    async def __aenter__(self):return self
    async def close(self):self.closed=True
    async def account(self,*,refresh_token):
        assert refresh_token is False
        return NS(account=NS(root=NS(email='other' if self.fault=='account' else USER)))
    def request(self,method,params,*args):
        assert method=='thread/start'
        tools=params['dynamicTools'];assert [[t['name'] for t in ns['tools']] for ns in tools]==[[proof.TOOL]]
        return NS(thread=NS(id='thread'),model='other' if self.fault=='model' else PROFILE['model'],model_provider='openai')
    async def thread_start(self,**options):
        assert options['ephemeral'] and options['model']==PROFILE['model']
        self.id=(await asyncio.to_thread(self.sync.request,'thread/start',{})).thread.id
        return self
    async def run(self,prompt,*,effort,output_schema):
        assert effort==PROFILE['effort'];self.turns+=1
        nonce=re.search('challenge=([0-9a-f]+)',prompt)[1]
        params={'threadId':self.id,'turnId':'turn','namespace':'sapba_broker','tool':proof.TOOL,'callId':'c1','arguments':{'challenge':nonce}}
        if self.fault=='foreign':params['threadId']='foreign'
        if self.fault=='tool':params['tool']='unavailable_tool'
        if self.fault=='timeout':raise TimeoutError()
        data=({'challenge':nonce,'receipt':'guessed'} if self.fault=='guess' else json.loads(
            (await asyncio.to_thread(self.sync._approval_handler,'item/tool/call',params))['contentItems'][0]['text']))
        if self.fault=='duplicate':await asyncio.to_thread(self.sync._approval_handler,'item/tool/call',params)
        return NS(final_response=json.dumps(data),error=None,status='interrupted' if self.fault=='terminal' else 'completed')

@pytest.mark.parametrize('fault',[None,'account','model','foreign','tool','duplicate','guess','terminal','timeout'])
def test_native_roundtrip(tmp_path,fault):
    native=FakeSDK(fault);check=proof.roundtrip(PROFILE,tmp_path,factory=lambda _:native)
    if fault:
        with pytest.raises(Exception):asyncio.run(check)
    else:
        result=asyncio.run(check)
        assert result['terminal']=='completed' and result['tool_calls']==1 and result['cleanup_complete']
    assert native.closed and native.turns==(0 if fault in {'model','account'} else 1)

def original():
    env={'packages':{'openai-codex':'0.163.0','openai-codex-cli-bin':'0.163.0'},'digest':'old'}
    return {'operation_id':OP,'request_id':'original','request_fingerprint':ctl.digest({'sdk_id':'codex-python-sdk','target_version':'0.174.0'}),
            'status':'needs_review','phase':'awaiting_review','cleanup_complete':True,'before_version':'0.163.0',
            'target_version':'0.174.0','base':{'environment':env},'error':{'code':'sdk_target_evidence_required','phase':'preparing'}}

@pytest.mark.parametrize('fault',[None,'cleanup','candidate','handoff','switch','writer','active','binding','receipt'])
def test_conditional_close_preserves_original(tmp_path,monkeypatch,fault):
    root=tmp_path;d=root/'.local-data';area=d/'sdk-update-jobs/codex';rec=original()
    path=area/(OP+'.json');ctl.atomic(area/'current.json',{'operation_id':OP})
    if fault=='cleanup':rec['cleanup_complete']=False
    if fault=='candidate':(d/'api-environments'/OP).mkdir(parents=True)
    if fault=='switch':ctl.atomic(d/'startup/pending-switch.json',{})
    if fault=='handoff':ctl.atomic(area/OP/'handoff.json',{})
    if fault=='receipt':rec['request_fingerprint']='other'
    ctl.atomic(path,rec);raw=path.read_bytes()
    env=rec['base']['environment']
    api={'api_port':8765,'site_port':4321,'environment':dict(env,digest='bad') if fault=='binding' else env,'source_digest':'f','listener_identity':'owner'}
    def writers(*a):
        if fault=='writer':raise RuntimeError('old writer')
    boot={'control':ctl,'constrain_mcp_participants':lambda _:None,'settings_for':lambda _:NS(data_root=d),'active_records':lambda _:(api,{'pid':2,'fingerprint':'ui'},{}),
          'listeners':lambda:{8765:1,4321:2},'identity':lambda *a:'owner','jobs_pending':lambda _:False,
          'request':lambda url:{'ok':True,'fingerprint':'ui','startup_binding':{'pid':1,'environment_digest':'old'}},
          'valid_health':lambda _:True,'valid_binding':lambda *a:True,'assert_writers':writers}
    monkeypatch.setattr(recovery.runpy,'run_path',lambda *a:boot)
    monkeypatch.setattr(recovery.environments,'verify',lambda *a,**kw:None)
    monkeypatch.setattr(ctl,'mcp_maintenance',lambda *a,**kw:nullcontext())
    monkeypatch.setattr(ctl,'has_startup_dispatch_work',lambda *a:False)
    monkeypatch.setattr(ctl,'activity',lambda *a:fault=='active')
    close=lambda:recovery.keep_current(root,OP,'0.174.0','my-action',expected_original='original')
    if fault:
        with pytest.raises(RuntimeError):close()
        assert raw==path.read_bytes()
    else:
        result=close()
        assert result['outcome']=='not_installed' and result['error']==rec['error'] and result==close()
        assert raw==(area/(OP+'.pre-closure.json')).read_bytes()

@pytest.mark.parametrize('v',['0.174.0rc1','0.174.0.dev1','0.174.0+local','https://example.invalid/pkg',None])
def test_nonstable_refused(v):
    with pytest.raises(SDKManagerError):stable_target(v)
    assert str(stable_target('0.174.0'))=='0.174.0'

def test_gate_replay_and_proof_ownership(tmp_path,monkeypatch):
    manager=managed(tmp_path,StagedAdapter());job=manager.codex_activation;area=job.root/OP;area.mkdir(parents=True)
    record=original();record.update(target={'archive':str(tmp_path/'frozen'),'source_digest':'src','environment':{
        'digest':'frozen','dependency_lock_digest':'wheels','packages':{'openai-codex':'0.174.0','openai-codex-cli-bin':'0.174.0'}}},
        configuration=active.configuration_binding(manager),candidate_environment_digest='frozen',outcome='candidate_prepared')
    ctl.atomic(job.root/'current.json',{'operation_id':OP})
    monkeypatch.setattr(proof,'profile',lambda *a:PROFILE)
    monkeypatch.setattr(active,'check_candidate',lambda *a:{'check_admission':lambda *a:None})
    monkeypatch.setattr(active.environments,'verify',lambda *a,**k:None)
    sent=[];handed=[]
    def verify(root,rec,emit):
        sent.append(1);result=asyncio.run(proof.roundtrip(PROFILE,tmp_path,factory=lambda _:FakeSDK()))
        ctl.atomic(area/'echo-result.json',{**result,'scope_digest':ctl.digest(proof.scope(rec))})
        runner=NS(run=lambda *a,**k:None)
        return proof.verify_once(root,rec,emit,runner=runner)
    record['target']['environment']['python']='fixture'; record['base']['archive']=str(tmp_path/'old')
    job.verifier=verify;job.handoff=lambda *a:handed.append(1)
    class Auth:
        lock=__import__('threading').RLock();state={'accounts':{}}
        def bind(self,*a):return {}
        def use(self,*a):return nullcontext()
    manager.authentication_service=Auth()
    async def scenario():
        await job.finish(record)
        assert job.status()['available_actions']==['verify_once'] and sent==handed==[]
        await job.recover(None,OP,'0.174.0')  # legacy recovery never authorizes a model
        await job.task
        await job.recover(None,OP,'0.174.0',action='continue',request_id='recheck')
        await job.task
        assert not sent and job.status()['last_action_request_id']=='recheck'
        await job.recover(None,OP,'0.174.0',action='verify_once',request_id='consent')
        await job.task
        assert sent==handed==[1] and proof.proof_valid(job.read(),area)
        assert job.status()['last_action_request_id']=='consent'
        await job.recover(None,OP,'0.174.0',action='verify_once',request_id='consent')
        with pytest.raises(SDKManagerError):await job.recover(None,OP,'0.174.0',action='verify_once',request_id='other')
        assert sent==[1]
        altered=job.read();altered['verification_profile']={**PROFILE,'model':'other'}
        assert not proof.proof_valid(altered,area)
    asyncio.run(scenario())

def test_owned_command_gate_only_allows_operation_bound_candidate(tmp_path):
    helper=tmp_path/'.local-data/startup-releases'/'a'/'source/scripts/sdk-package-helper.py'
    gate=runpy.run_path(str(Path(__file__).resolve().parents[1]/'scripts/sdk-package-helper.py'))['codex_command']
    area=tmp_path/'.local-data/sdk-update-jobs/codex'/OP;env=tmp_path/'.local-data/api-environments'/OP
    python=env/'Scripts/python.exe';checker=str(helper.with_name('verify-codex-update.py'))
    base=str(tmp_path/'old/Scripts/python.exe')
    ctl.atomic(area.with_suffix('.json'),{'operation_id':OP,'base':{'archive':str(helper.parents[2]),'environment':{'python':base}},
           'target':{'environment':{'python':str(python)}},'verification_attempt':{'status':'dispatched'}})
    assert gate([base,'-I','-B','-m','venv',str(env)],helper)
    assert gate([str(python),'-I','-B',checker,'--origins'],helper)
    assert gate([str(python),'-I','-B',checker,'--probe',str(area)],helper)
    for cmd in [[base,'-I','-B',checker,'--probe',str(area)], [str(python),'-I','-B','-c','print(1)'],
                [base,'-I','-B','-m','venv',str(tmp_path/'old')]]:
        assert not gate(cmd,helper)
