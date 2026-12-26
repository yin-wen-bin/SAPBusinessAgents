"""Offline handoff receipts. The optional Windows child only acknowledges a ticket."""
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import Mock

import pytest

from sap_business_agents_platform import sdk_activation_handoff as h
from sap_business_agents_platform.codex_activation import CodexActivation
from sap_business_agents_platform.sdk_manager import SDKManagerError


def fixture():
    env={'python':r'C:\bound\Scripts\python.exe','base_python':r'C:\Python\python.exe'}
    def row(pid,parent,birth,cmd,image):
        return dict(pid=pid,parent=parent,birth=birth,command=cmd,sid='same-user',image=image)
    shim=row(10,0,'001','service',env['python'])
    api=row(11,10,'002','service',env['base_python'])
    launcher=row(20,0,'003','new-ticket',env['python'])
    worker=row(21,20,'004','new-ticket',env['base_python'])
    return env,api,launcher,worker,dict(sid='same-user',processes=[shim,api,launcher,worker])


def identity(row):
    return {k:row[k] for k in ('pid','birth','sid','command')}


@pytest.mark.parametrize('fault',[None,'direct','foreign_parent','reused_launcher','different_worker','foreign_sid',
                        'wrong_command','forged_ready','old_worker','api_sibling','api_child','wrong_image'])
def test_only_the_created_process_or_its_proven_redirected_child(fault):
    env,api,launcher,worker,rows=fixture()
    created=dict(launcher);ready={'identity':identity(worker)}
    if fault=='direct':ready={'identity':identity(launcher)}
    if fault=='foreign_parent':worker['parent']=0
    if fault=='reused_launcher':launcher['birth']='003a'
    if fault=='different_worker':worker['image']=env['python']
    if fault=='foreign_sid':worker['sid']='other'
    if fault=='wrong_command':worker['command']='another-ticket'
    if fault=='forged_ready':ready['identity']['birth']='old'
    if fault=='old_worker':worker['birth']='002'
    if fault=='api_sibling':launcher['parent']=10
    if fault=='api_child':launcher['parent']=11
    if fault=='wrong_image':launcher['image']=r'C:\other\python.exe'
    if fault in (None,'direct'):
        assert h.verify_ready(rows,created,ready,api,'new-ticket',env)==ready['identity']
    else:
        with pytest.raises(SDKManagerError) as err:h.verify_ready(rows,created,ready,api,'new-ticket',env)
        assert err.value.detail['reason'] in ('identity','ancestry')


@pytest.mark.parametrize('case',['single_space','double_space','changed_ticket','different_executable',
                                'different_image','no_parent','changed_parent','wrong_sid','reused_pid',
                                'extra_flag','api_sibling','unbound'])
def test_windows_redirector_preserves_the_entire_bound_invocation(case):
    env,api,launcher,worker,rows=fixture()
    args=r'-I -B -X sapba_handoff=abc "C:\archive dir\service-startup.py" activate-sdk --root C:\project'
    command=launcher['command']=env['python']+' '+args
    created=dict(launcher)
    worker['command']='"'+env['base_python']+'"'+('  ' if case=='double_space' else ' ')+args
    if case=='changed_ticket':worker['command']=worker['command'].replace('abc','xyz')
    if case=='different_executable':worker['command']=worker['command'].replace('Python','Other')
    if case=='different_image':worker['image']=r'C:\other\python.exe'
    if case=='no_parent':worker['parent']=0
    if case=='changed_parent':launcher['command']='unrelated'
    if case=='wrong_sid':launcher['sid']='other'
    if case=='reused_pid':launcher['birth']='005'
    if case=='extra_flag':worker['command']+=' --extra'
    if case=='api_sibling':
        api['command']='service with rewritten argv0'
        launcher['parent']=created['parent']=api['parent']
    def check():
        candidate=h.verify_executor(rows,worker['pid'],api['pid'],api,command,
                                    environment=None if case=='unbound' else env)
        return h.verify_ready(rows,created,{'identity':candidate},api,command,env)
    if case in ('single_space','double_space'):
        assert check()==identity(worker)
    else:
        with pytest.raises(SDKManagerError):check()


@pytest.mark.parametrize('stale',[False,True])
def test_no_acceptance_for_missing_or_previous_attempt(tmp_path,monkeypatch,stale):
    env,api,launcher,worker,rows=fixture()
    rec={'operation_id':'update_test','configuration':{},'base':{'environment':env,'archive':'archive','api_port':8,'site_port':9},'target':{}}
    area=tmp_path/'.local-data/sdk-update-jobs/codex/update_test'
    def create(*args):
        if stale:h.atomic(area/'executor-ready.json',{'ticket_digest':'expired','identity':identity(worker)})
        return launcher
    ticks=[0]
    monkeypatch.setattr(h,'inventory',lambda *a,**k:rows);monkeypatch.setattr(h,'create_executor',create)
    if os.name!='nt':pytest.skip('Windows handoff only')
    with pytest.raises(SDKManagerError) as err:
        h._handoff(tmp_path,rec,api['pid'],clock=lambda:ticks[0],sleep=lambda _:ticks.__setitem__(0,ticks[0]+45))
    assert err.value.detail['reason']==('ticket' if stale else 'timeout')
    assert not (area/'executor-accepted.json').exists()


def test_projection_is_safe_and_does_not_guess_a_reason_for_legacy(tmp_path):
    registry=Mock(repository_root=tmp_path);job=CodexActivation(registry)
    rec={'status':'needs_review','phase':'waiting_maintenance','outcome':'candidate_prepared',
         'target':{'environment':{'digest':'bound'}},'candidate_environment_digest':'bound',
         'cleanup_complete':True,'operation_id':'old','target_version':'0.175.0'}
    for detail,wanted in [({},{}),({'reason':'ticket'},{'reason':'ticket'}),({'reason':'arbitrary-private-value'},{})]:
        data=job.projection({**rec,'error':{'code':h.HANDOFF_CODE,'raw':'private',**detail}})
        assert data['error']=={'code':h.HANDOFF_CODE,'phase':'activation_handoff',**wanted}
        assert data['available_actions']==['continue']


def test_stale_non_python_lease_does_not_exempt_a_writer(tmp_path,monkeypatch):
    from tests.test_startup_versioning import launcher
    rows=[{'ProcessId':42,'ParentProcessId':0,'Name':'svchost.exe','CommandLine':None},
          {'ProcessId':43,'ParentProcessId':0,'Name':'python.exe','CommandLine':'participant'},
          {'ProcessId':44,'ParentProcessId':0,'Name':'node.exe','CommandLine':f'node "{tmp_path}/writer.js"'}]
    def leases(root,participants,source):
        assert [p['ProcessId'] for p in participants]==[43]
        return {43}
    monkeypatch.setattr(launcher.control,'mcp_quiescent_pids',leases)
    monkeypatch.setattr(launcher.subprocess,'check_output',lambda *a,**kw:json.dumps(rows))
    with pytest.raises(launcher.control.StartupBlocked,match='startup_other_writers_active:44'):
        launcher.assert_writers(tmp_path,[])
    rows.pop();launcher.assert_writers(tmp_path,[])


@pytest.mark.skipif(os.name!='nt' or os.getenv('SAPBA_TEST_WINDOWS_HANDOFF')!='1',
                    reason='requires local Windows CIM; no SDK or service changes')
def test_real_windows_venv_handoff_to_harmless_child(tmp_path):
    assert sys.executable!=sys._base_executable
    archive=tmp_path/'archive';script=archive/'source/scripts/service-startup.py'
    script.parent.mkdir(parents=True)
    # Same independent, frozen-executor side of the wire protocol; the only
    # final action is writing an acknowledgement inside this temporary directory.
    script.write_text(
        'import sys,os,json,time\nfrom pathlib import Path\n'
        + 'sys.path.insert(0,'+repr(str(Path(h.__file__).resolve().parents[1]))+')\n'
        + 'from sap_business_agents_platform.sdk_activation_handoff import inventory,verify_executor,atomic\n'
        + 'area=Path(sys.argv[sys.argv.index("--root")+1])/".local-data/sdk-update-jobs/codex/fixture"\n'
        + 't=json.loads((area/"handoff.json").read_bytes()); me=os.getpid()\n'
        + 'i=verify_executor(inventory(pids=[me,os.getppid(),t["api"]["pid"]]),me,t["api"]["pid"],t["api"],t["command"],environment=t["base"]["environment"])\n'
        + 'env={"ticket_digest":t["digest"],"identity":i};atomic(area/"executor-ready.json",env)\n'
        + 'while time.time()<t["expires_at"]:\n'
        + ' if (area/"executor-accepted.json").exists():\n'
        + '  assert json.loads((area/"executor-accepted.json").read_bytes())==env\n'
        + '  atomic(area/"done.json",{"worker":me,"parent":os.getppid()});break\n'
        + ' time.sleep(.05)\n',encoding='utf-8')
    env={'python':sys.executable,'base_python':str(Path(sys._base_executable).resolve())}
    rec={'operation_id':'fixture','base':{'archive':str(archive),'environment':env,'api_port':1,'site_port':2},
         'configuration':{},'target':{}}
    result=h.handoff(tmp_path,rec)
    done=tmp_path/'.local-data/sdk-update-jobs/codex/fixture/done.json'
    for _ in range(80):
        if done.exists():break
        time.sleep(.05)
    report=json.loads(done.read_bytes())
    assert result['pid']==report['worker']!=report['parent']!=os.getpid()
