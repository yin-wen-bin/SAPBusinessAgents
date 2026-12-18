"""No network, real SDK calls, business state or installs in these release-gate tests."""
from email.message import Message
import os
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

ROOT=Path(os.environ.get('SAPBA_TEST_FROZEN_SOURCE',Path(__file__).resolve().parents[1]))
gate=runpy.run_path(str(ROOT/'scripts/check-platform-dependencies.py'))
boot=runpy.run_path(str(ROOT/'scripts/service-startup.py'))


def dist(name,version,requires=(),extra=None):
    m=Message();m['Name']=name;m['Version']=version
    if extra:m['Provides-Extra']=extra
    return SimpleNamespace(metadata=m,version=version,requires=list(requires))


def valid_items():
    return [dist('cryptography','50.0.1'),dist('openai-codex','0.163.0',['openai-codex-cli-bin==0.163.0']),
            dist('openai-codex-cli-bin','0.163.0'),dist('api','1',['edge>=2; extra == "feature"'], 'feature'),dist('edge','2')]


def project():
    return {'requires-python':'>=3.11','dependencies':['cryptography==50.0.1','openai-codex>=0.147','api[feature]',
            'unused; python_version < "3.0"']}


def test_platform_check_uses_project_not_old_editable_metadata():
    items=valid_items();assert gate['evaluate'](project(),items,'3.14.0')['ok']
    items[0]=dist('cryptography','46.0.3')
    assert gate['evaluate'](project(),items,'3.14.0')['conflicts']==[
        {'requester':'project','package':'cryptography','required':'==50.0.1','installed':'46.0.3'}]
    # An editable distribution declaring fewer requirements cannot override project.
    items.append(dist('sap-business-agents-platform','0.1.0'))
    assert not gate['evaluate'](project(),items,'3.14.0')['ok']


@pytest.mark.parametrize(('change','who'),[('missing','openai-codex'),('extra','api'),('python','project'),('direct','project')])
def test_transitive_extras_and_python(change,who):
    p=project();items=valid_items()
    if change=='missing':del items[2]
    if change=='extra':del items[-1]
    if change=='python':p['requires-python']='>=4.0'
    if change=='direct':p['dependencies']+=['missing==9']
    assert gate['evaluate'](p,items,'3.14.0')['conflicts'][0]['requester']==who


def test_ambiguous_or_unsupported_metadata_blocks():
    items=valid_items()
    with pytest.raises(ValueError,match='duplicate_distribution'):gate['evaluate'](project(),items+items[:1],'3.14.0')
    with pytest.raises(ValueError,match='unsupported_direct_reference'):
        gate['evaluate']({'dependencies':['pkg @ https://example.invalid/test']},items,'3.14.0')


def alignment(root):
    base={'path':str(root/'old'),'kind':'legacy','base_python':'python','base_sha256':'base','digest':'old',
          'packages':{'sap-business-agents-platform':'0.1.0','openai-codex':'0.163.0','openai-codex-cli-bin':'0.163.0','cryptography':'46.0.3'}}
    key='a'*64;archive=root/'.local-data/startup-releases'/key
    source=archive/'source/pyproject.toml';source.parent.mkdir(parents=True)
    source.write_text('[project]\ndependencies=["cryptography==50.0.1"]\n')
    after={k:v for k,v in base['packages'].items() if k!='sap-business-agents-platform'};after['cryptography']='50.0.1'
    lock={'version':1,'base_source':'before','base_environment':'old','project_sha256':boot['control'].sha(source),
          'align':{'cryptography':'50.0.1'},'wheels':{k:{'version':v,'sha256':'1'*64} for k,v in after.items()}}
    lock['digest']=boot['control'].digest(lock)
    env=root/'.local-data/api-environments'/('platform-'+lock['digest'][:32])
    bound={**base,'kind':'candidate','digest':'new','packages':after,'path':str(env),
           'python':str(boot['environments'].python_path(env)),'dependency_lock_digest':lock['digest']}
    return {'dependency_lock':lock,'tested_environment_digest':'new','base':{'source_digest':'before','environment':base},
            'target':{'source_digest':key,'archive':str(archive),'environment':bound}}


@pytest.mark.parametrize('fault',[None,'sdk','cli','extra','lock','path','base','project','untested'])
def test_alignment_only_authorizes_frozen_delta(tmp_path,monkeypatch,fault):
    intent=alignment(tmp_path);env=intent['target']['environment'];verified=[]
    monkeypatch.setitem(boot['verify_dependency_alignment'].__globals__,'verify_environment',lambda b:verified.append(b['digest']))
    if fault=='sdk':env['packages']['openai-codex']='0.174.0'
    if fault=='cli':env['packages']['openai-codex-cli-bin']='0.174.0'
    if fault=='extra':env['packages']['another']='2'
    if fault=='lock':intent['dependency_lock']['align']['cryptography']='99'
    if fault=='path':env['path']=intent['base']['environment']['path']
    if fault=='base':intent['base']['source_digest']='changed'
    if fault=='project':(Path(intent['target']['archive'])/'source/pyproject.toml').write_text('[project]\ndependencies=[]\n')
    if fault=='untested':intent['tested_environment_digest']='other'
    if fault:
        with pytest.raises(boot['control'].StartupBlocked):boot['verify_dependency_alignment'](tmp_path,intent)
    else:
        boot['verify_dependency_alignment'](tmp_path,intent)
        assert verified==['old','new']


def test_new_gate_fails_closed_before_workbuddy_or_stop(tmp_path,monkeypatch):
    fn=boot['check_admission'];g=fn.__globals__;calls=[]
    monkeypatch.setitem(g,'release_environment',lambda *a:{'python':'candidate-python'})
    def run(args,**kw):
        calls.append(args)
        return SimpleNamespace(returncode=4,stdout='{"code":"startup_project_dependencies_unsatisfied","conflicts":[{"requester":"project","package":"cryptography","required":"==50.0.1","installed":"46.0.3"}]}')
    monkeypatch.setattr(g['subprocess'],'run',run)
    with pytest.raises(boot['control'].StartupBlocked,match='startup_project_dependencies_unsatisfied') as e:
        fn(tmp_path,tmp_path/'archive')
    assert calls[0][:3]==['candidate-python','-I','-B']
    assert calls[0][4].index("['enforce']")<calls[0][4].index('WorkBuddyManager')
    assert e.value.changes['dependencies'][0]['installed']=='46.0.3'


@pytest.mark.parametrize('forbidden',['openai-codex','openai-codex-cli-bin'])
def test_relocking_an_sdk_upgrade_still_cannot_make_it_a_platform_alignment(tmp_path,forbidden):
    h=alignment(tmp_path);lock=h['dependency_lock'];e=h['target']['environment']
    project=Path(h['target']['archive'])/'source/pyproject.toml'
    project.write_text('[project]\ndependencies=["cryptography==50.0.1","'+forbidden+'==0.174.0"]\n')
    lock['project_sha256']=boot['control'].sha(project)
    lock['align'][forbidden]=lock['wheels'][forbidden]['version']=e['packages'][forbidden]='0.174.0'
    lock['digest']=e['dependency_lock_digest']=boot['control'].digest({k:v for k,v in lock.items() if k!='digest'})
    folder=tmp_path/'.local-data/api-environments'/('platform-'+lock['digest'][:32]);e.update(path=str(folder),python=str(boot['environments'].python_path(folder)))
    with pytest.raises(boot['control'].StartupBlocked,match='startup_dependency_alignment_invalid'):
        boot['verify_dependency_alignment'](tmp_path,h)
