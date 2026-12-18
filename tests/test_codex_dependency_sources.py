"""Replay the mixed-source Codex lock. All package bytes, processes and HTTP are simulated."""
import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

import httpx
import pytest

from sap_business_agents_platform import codex_activation, runtime_environment as env
from sap_business_agents_platform.codex_dependency_sources import (
    SOURCE_ERROR, public_source_detail, stage_wheels, verify_codex_base,
)
from sap_business_agents_platform.codex_environment_update import CodexEnvironmentUpdate
from sap_business_agents_platform.sdk_manager import SDKManagerError
from sap_business_agents_platform.sdk_update import failure
from tests.test_runtime_artifact_proof import attach, rebind
from tests.test_runtime_environment_activation import fake_environment
from tests.test_sdk_update import StagedAdapter, managed, pipeline


VENDOR, VERSION, TARGET = 'codebuddy-agent-sdk', '0.3.247', '0.174.0'
PINS = {VENDOR: VERSION, 'openai-codex':'0.163.0', 'openai-codex-cli-bin':'0.163.0', 'existing-dependency':'9.0.0'}
def silent(**kw): pass
def forbidden(*a,**kw): pytest.fail('unexpected network, install or dispatch')


@pytest.fixture
def reviewed_base(tmp_path, monkeypatch):
    binding = fake_environment(tmp_path/'base', PINS)
    info = Path(binding['site'])/'codebuddy_agent_sdk-0.3.247.dist-info'
    wheel = tmp_path/'codebuddy_agent_sdk-0.3.247-py3-none-any.whl'
    with zipfile.ZipFile(wheel, 'w') as archive:
        for p in info.iterdir(): archive.write(p, info.name+'/'+p.name)
    monkeypatch.setattr(env, 'REVIEWED_ARTIFACTS', {(VENDOR,VERSION):env.sha(wheel)})
    return attach(binding, wheel), wheel


def updater(tmp_path, binding, package, **options):
    source = tmp_path/'archive/source'; source.mkdir(parents=True)
    (source/'pyproject.toml').write_text('[project]\ndependencies=["openai-codex>=0.147.0","codebuddy-agent-sdk==0.3.247"]\n')
    return CodexEnvironmentUpdate(tmp_path, {'environment':binding,'archive':str(source.parent)}, 'update_'+'a'*32,
                                  pipeline=package, **options)


@pytest.mark.parametrize('pipeline',[TARGET],indirect=True)
def test_codex_source_aware_lock_through_candidate_install(tmp_path, pipeline, reviewed_base):
    package,calls,urls,_ = pipeline
    binding,wheel = reviewed_base
    commands=[]; candidate={}
    class Owned:
        def __init__(self,python): self.python=str(python)
        def run(self,args,**kw):
            commands.append((self.python,args,kw['phase']))
            if kw['phase']=='environment_creation':
                candidate.update(fake_environment(Path(kw['command'][-1]), {
                    **PINS,'openai-codex':TARGET,'openai-codex-cli-bin':TARGET}))
    update=updater(tmp_path,binding,package,owned_factory=Owned,capture=lambda path:dict(candidate))
    lock=update.prepare(TARGET,silent);files=lock['packages']
    assert set(files)==set(PINS)
    assert files[VENDOR]==dict(filename=wheel.name,version=VERSION,sha256=env.sha(wheel),size=wheel.stat().st_size,source='reviewed_vendor')
    assert all(r['source']=='pypi' for n,r in files.items() if n!=VENDOR)
    assert all(VENDOR not in u and 'codebuddy_agent_sdk' not in u for u in urls)
    assert all('pypi.org' in u for u in urls)
    assert len([a for a,_ in calls if a[0]=='download' and '-r' in a])==1
    assert (update.area/'public-requirements.txt').read_text().split()[0]=='existing-dependency==9.0.0'
    assert len((update.area/'public-requirements.txt').read_text().splitlines())==1
    assert VENDOR+'=='+VERSION in (update.area/'resolved.txt').read_text()
    receipt=update.install(lock,silent)
    assert not receipt['activated'] and receipt['cleanup_complete']
    assert receipt['environment']['artifact_proofs']==binding['artifact_proofs']
    assert receipt['environment']['packages'][VENDOR]==VERSION
    assert env.verify(receipt['environment']) and env.verify(binding)
    assert commands[0][0]==binding['python'] and all(c[0]!=binding['python'] for c in commands[1:])
    assert {'--no-index','--no-deps','--require-hashes'}<=set(commands[1][1])
    assert not (tmp_path/'.local-data/startup-api-current.json').exists()


@pytest.mark.parametrize('fault,reason',[('missing','not_found'),('changed','integrity_mismatch'),
    ('no-proof','missing_proof'),('wrong-proof','missing_proof'),('duplicate','missing_proof'),('wrong-tag','no_matching_wheel')])
def test_vendor_never_falls_back_to_public_lookup(tmp_path,pipeline,reviewed_base,fault,reason):
    binding,wheel=reviewed_base
    if fault=='missing': wheel.unlink()
    if fault=='changed': wheel.write_bytes(wheel.read_bytes()+b'changed')
    if fault=='no-proof': binding['artifact_proofs']=[]
    if fault=='wrong-proof': binding['artifact_proofs'][0]['sha256']='f'*64
    if fault=='duplicate': binding['artifact_proofs']*=2
    if fault=='wrong-tag':
        other=wheel.with_name(wheel.name.replace('py3-none-any','cp27-cp27m-any'));wheel.rename(other)
        binding['artifact_proofs'][0]['path']=str(other)
    update=updater(tmp_path,rebind(binding),pipeline[0],owned_factory=forbidden)
    with pytest.raises(SDKManagerError) as exc: update.prepare(TARGET,silent)
    assert exc.value.code==SOURCE_ERROR
    assert public_source_detail(exc.value.detail)==dict(package=VENDOR,version=VERSION,source='reviewed_vendor',reason=reason)
    assert not pipeline[1] and not pipeline[2] and not update.area.exists()


@pytest.mark.parametrize('use_base',[True,False])
def test_no_public_fallback_for_unreviewed_vendor_version(tmp_path,pipeline,reviewed_base,use_base):
    binding,_=reviewed_base
    reviewed=verify_codex_base(binding) if use_base else {}
    with pytest.raises(SDKManagerError) as exc: stage_wheels(tmp_path,{VENDOR:'0.3.299'},reviewed,{},pipeline[0],lambda:12,silent)
    assert exc.value.detail==dict(phase='local_resolution',package=VENDOR,version='0.3.299',source='reviewed_vendor',reason='version_changed')
    assert not pipeline[1] and not pipeline[2]


@pytest.mark.parametrize('pipeline',[TARGET],indirect=True)
@pytest.mark.parametrize('fault,reason',[('missing','not_found'),('changed','integrity_mismatch'),('extra',None)])
def test_lock_checked_again_before_environment_creation(tmp_path,pipeline,reviewed_base,fault,reason):
    binding,wheel=reviewed_base;update=updater(tmp_path,binding,pipeline[0],owned_factory=forbidden)
    lock=update.prepare(TARGET,silent);staged=update.area/'wheels'/wheel.name
    if fault=='missing': staged.unlink()
    elif fault=='changed': staged.write_bytes(b'replaced fixture')
    else: staged.with_name('unrelated.whl').write_bytes(b'extra')
    with pytest.raises(SDKManagerError) as exc: update.install(lock,silent)
    if reason: assert exc.value.detail==dict(phase='installation',package=VENDOR,version=VERSION,source='reviewed_vendor',reason=reason)
    else: assert exc.value.code=='sdk_download_integrity_failed'
    assert not update.environment.exists() and env.verify(binding)


@pytest.mark.parametrize('case,reason',[('404','not_found'),('503','unavailable'),('yanked','no_matching_wheel'),
    ('python','no_matching_wheel'),('bad-metadata','integrity_mismatch'),('bad-bytes','integrity_mismatch'),('omitted','incomplete')])
def test_public_wheels_keep_exact_official_hash_and_clear_failures(tmp_path,case,reason):
    name,version='example-dep','1.2'
    filename='example_dep-1.2-py3-none-any.whl';raw=b'fixture';urls=[];downloads=[]
    def respond(request):
        urls.append(str(request.url))
        if case in ('404','503'):return httpx.Response(int(case))
        row=dict(filename=filename,size=len(raw),digests={'sha256':'bad' if case=='bad-metadata' else hashlib.sha256(raw).hexdigest()},
                 yanked=case=='yanked',requires_python='>999' if case=='python' else '>=3')
        return httpx.Response(200,json={'urls':[row]})
    def run(args,**kw):
        downloads.append(args)
        assert case in ('bad-bytes','omitted') and '--require-hashes' in args and args[args.index('--retries')+1]=='0'
        if case=='bad-bytes': (tmp_path/'wheels'/filename).write_bytes(b'INVALID')
    fake=SimpleNamespace(client_factory=lambda:httpx.Client(transport=httpx.MockTransport(respond)),run=run,idle_seconds=60)
    with pytest.raises(SDKManagerError) as exc: stage_wheels(tmp_path,{name:version},{},{},fake,lambda:10,silent)
    assert exc.value.code==SOURCE_ERROR and public_source_detail(exc.value.detail)==dict(package=name,version=version,source='pypi',reason=reason)
    assert urls==['https://pypi.org/pypi/example-dep/1.2/json'] and len(downloads)==int(case in ('bad-bytes','omitted'))
    assert not (tmp_path/'dependency-lock.json').exists()


def test_source_error_survives_worker_restart_without_leaks_or_retry(tmp_path,monkeypatch):
    registry=managed(tmp_path,StagedAdapter());job=registry.codex_activation;calls=[]
    base={'environment':{'packages':PINS},'source_digest':'synthetic'}
    monkeypatch.setattr(codex_activation,'read_base',lambda root:base)
    safe=dict(package=VENDOR,version=VERSION,source='reviewed_vendor',reason='not_found')
    def prepare(target,progress):
        calls.append(target);raise failure(SOURCE_ERROR,'verification',**safe,raw_log='sensitive',path='private/file',url='private/url')
    job.installer=lambda *args: SimpleNamespace(prepare=prepare,install=forbidden)
    async def run():
        definition=registry._get_sdk('codex-python-sdk')
        original=await job.submit(definition,TARGET,'explicit-1');await job.task
        again=await job.submit(definition,TARGET,'explicit-1')
        assert original['operation_id']==again['operation_id']
    asyncio.run(run())
    restarted=codex_activation.CodexActivation(registry)
    assert restarted.status()['status']=='failed' and restarted.read()['error']=={'code':SOURCE_ERROR,'phase':'verification',**safe}
    assert restarted.status()['error']==restarted.read()['error'] and calls==[TARGET] and not restarted.task
    malformed={**restarted.read(),'error':{'code':SOURCE_ERROR,'phase':'private/path','reason':'secret','package':'private/file'}}
    assert restarted.projection(malformed)['error']=={'code':SOURCE_ERROR}
