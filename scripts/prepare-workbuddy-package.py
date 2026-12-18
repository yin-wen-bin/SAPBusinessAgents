"""Owned, offline pip candidate builder. Never reads or writes active state."""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time


def sha(path):
    with Path(path).open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()


def stable(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


def _inventory(directory,files,*,exclude=()):
    """Strict immutable inventory; a refresh is not an ignore-list exception."""
    entries=list(directory.rglob('*'))
    if (directory.resolve()!=directory or any(p.is_symlink() or (hasattr(p,'is_junction') and p.is_junction())
            for p in [directory,*entries])):
        raise ValueError('workbuddy_refresh_inventory_invalid')
    if not isinstance(files,dict) or not files:
        raise ValueError('workbuddy_refresh_inventory_invalid')
    actual={p.relative_to(directory).as_posix() for p in entries if p.is_file()}-set(exclude)
    if actual!=set(files):raise ValueError('workbuddy_refresh_inventory_invalid')
    for name,expected in files.items():
        path=directory/name
        if (not isinstance(name,str) or Path(name).is_absolute() or '..' in Path(name).parts
                or path.resolve()!=path or not path.resolve().is_relative_to(directory)
                or not isinstance(expected,str) or not re.fullmatch(r'[a-f0-9]{64}',expected)):
            raise ValueError('workbuddy_refresh_inventory_invalid')
        info=path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or sha(path)!=expected:
            raise ValueError('workbuddy_refresh_inventory_invalid')


def validate_worker_refresh(request):
    """Private, source-bound same-version maintenance proof, never SDK admission."""
    proof=request.get('worker_refresh')
    required={'contract','source_digest','source_manifest_sha256','source_environment_digest',
              'environment_manifest_sha256','worker_sha256','source_binding_digest'}
    if (not isinstance(proof,dict) or set(proof)!=required
            or proof['contract']!='sapba.workbuddy.worker-refresh/1'
            or any(not isinstance(proof[k],str) or not re.fullmatch(r'[a-f0-9]{64}',proof[k])
                   for k in required-{'contract'})):
        raise ValueError('workbuddy_refresh_binding_invalid')
    root=Path(request['repository']).resolve();binding=request['source_binding']
    if (binding.get('environment_digest')!=proof['source_environment_digest']
            or stable(binding)!=proof['source_binding_digest']):
        raise ValueError('workbuddy_refresh_binding_invalid')
    archive=root/'.local-data/startup-releases'/proof['source_digest']
    manifest_path=archive/'manifest.json'
    if archive.resolve()!=archive or manifest_path.is_symlink() or sha(manifest_path)!=proof['source_manifest_sha256']:
        raise ValueError('workbuddy_refresh_source_changed')
    manifest=json.loads(manifest_path.read_bytes())
    if (manifest.get('digest')!=proof['source_digest']
            or stable({k:v for k,v in manifest.items() if k!='digest'})!=proof['source_digest']):
        raise ValueError('workbuddy_refresh_source_changed')
    _inventory(archive/'source',manifest['files'])
    relative='src/sap_business_agents_platform/workbuddy_worker.py'
    worker=Path(request['worker'])
    if (worker!=archive/'source'/relative or worker.resolve()!=worker
            or manifest['files'].get(relative)!=proof['worker_sha256']
            or request['worker_sha256']!=proof['worker_sha256']):
        raise ValueError('workbuddy_worker_source_invalid')
    old=root/'.local-data/runtimes/workbuddy/releases'/proof['source_environment_digest']
    old_path=old/'environment.json'
    if old.resolve()!=old or old_path.is_symlink() or sha(old_path)!=proof['environment_manifest_sha256']:
        raise ValueError('workbuddy_refresh_environment_changed')
    release=json.loads(old_path.read_bytes())
    if (release.get('environment_digest')!=proof['source_environment_digest']
            or stable({k:v for k,v in release.items() if k!='environment_digest'})!=proof['source_environment_digest']):
        raise ValueError('workbuddy_refresh_environment_changed')
    _inventory(old,release['files'],exclude={'environment.json'})
    bundle=request['bundle'];files=bundle['files']
    sdk=[v for v in files.values() if v['name']=='codebuddy-agent-sdk']
    lock=old/'workbuddy-requirements.lock'
    lines=[f"{v['name']}=={v['version']} --hash=sha256:{v['sha256']}" for v in files.values()]
    if (bundle['target']!=release['sdk_version'] or len(sdk)!=1
            or sdk[0]['sha256']!=release.get('sdk_wheel_digest')
            or bundle['cli_binding'].get('sha256')!=release['files'].get(release['cli'])
            or request['python_sha256']!=release.get('python_bootstrap_digest')
            or sha(lock)!=release.get('dependency_lock_digest') or lock.read_text(encoding='utf-8').splitlines()!=lines):
        raise ValueError('workbuddy_refresh_versions_changed')
    return release


def prepare(path,expected,*,run=subprocess.run,clock=time.monotonic):
    if sha(path)!=expected:raise ValueError('workbuddy_candidate_request_changed')
    request=json.loads(path.read_bytes());root=Path(request['repository']).resolve()
    python=Path(request['python']).resolve(strict=True)
    if python.is_relative_to(root/'.venv') or Path(sys.executable).resolve()!=python or sha(python)!=request['python_sha256']:
        raise ValueError('workbuddy_bootstrap_changed')
    bundle=request['bundle'];directory=Path(bundle['directory']).resolve(strict=True)
    if not directory.is_relative_to(root/'.local-data/sdk-update-cache/workbuddy'):
        raise ValueError('workbuddy_package_cache_invalid')
    if bundle['package']!='codebuddy-agent-sdk' or bundle['cli_binding']['kind']!='bundled':
        raise ValueError('workbuddy_package_invalid')
    files=bundle['files'];lines=[]
    if not files or len(files)>128:raise ValueError('workbuddy_package_invalid')
    for name,info in files.items():
        f=directory/name
        if (Path(name).name!=name or f.is_symlink() or f.resolve().parent!=directory
                or f.stat().st_size!=info['size'] or sha(f)!=info['sha256']
                or not re.fullmatch(r'[a-zA-Z0-9_.-]+',info['name'])
                or not re.fullmatch(r'[a-zA-Z0-9_.+!-]+',info['version'])
                or not re.fullmatch(r'[a-f0-9]{64}',info['sha256'])):
            raise ValueError('workbuddy_package_changed')
        lines.append(f"{info['name']}=={info['version']} --hash=sha256:{info['sha256']}")
    refresh=validate_worker_refresh(request) if 'worker_refresh' in request else None
    runtime=root/'.local-data/runtimes/workbuddy';releases=runtime/'releases';releases.mkdir(parents=True,exist_ok=True)
    building=Path(tempfile.mkdtemp(prefix='preparing-pip-',dir=runtime));started=clock()
    def call(command,limit,*,capture=False):
        remaining=700-(clock()-started)
        if remaining<=0:raise TimeoutError('workbuddy_candidate_timeout')
        return run(command,check=True,timeout=min(limit,remaining),stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,stderr=subprocess.PIPE if capture else subprocess.DEVNULL,
            text=True,env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1','PIP_CONFIG_FILE':os.devnull,'PIP_NO_INPUT':'1'})
    call([str(python),'-I','-B','-m','venv',str(building)],60)
    executable=building/'Scripts/python.exe';lock=building/'workbuddy-requirements.lock'
    lock.write_text('\n'.join(lines)+'\n',encoding='utf-8')
    call([str(executable),'-I','-B','-m','pip','install','--no-index','--find-links',str(directory),
          '--only-binary=:all:','--require-hashes','--no-deps','--no-compile','--disable-pip-version-check','-r',str(lock)],300)
    worker=Path(request['worker']).resolve(strict=True)
    source_key=request['source_binding'].get('environment_digest')
    if source_key is not None and not re.fullmatch(r'[a-f0-9]{64}',source_key):raise ValueError('workbuddy_source_binding_invalid')
    allowed_worker=root/'.local-data/runtimes/workbuddy/releases'/source_key if source_key else root/'src/sap_business_agents_platform'
    if refresh is not None:
        validate_worker_refresh(request)
    elif not worker.is_relative_to(allowed_worker):raise ValueError('workbuddy_worker_source_invalid')
    if sha(worker)!=request['worker_sha256']:raise ValueError('workbuddy_worker_changed')
    shutil.copyfile(worker,building/'worker.py')
    cli=building/'Lib/site-packages'/bundle['cli_binding']['member']
    if not cli.resolve().is_relative_to(building) or sha(cli)!=bundle['cli_binding']['sha256']:
        raise ValueError('workbuddy_cli_changed')
    call([str(executable),'-I','-B','-m','pip','check'],30)
    tree=ast.parse(worker.read_text(encoding='utf-8'));modules={};fields=set()
    for node in ast.walk(tree):
        if isinstance(node,ast.ImportFrom) and node.module and node.module.startswith('codebuddy_agent_sdk'):
            modules.setdefault(node.module,set()).update(n.name for n in node.names)
        if isinstance(node,ast.Call) and isinstance(node.func,ast.Name) and node.func.id=='CodeBuddyAgentOptions':
            fields.update(k.arg for k in node.keywords if k.arg)
    surface=("import importlib,inspect,json;import codebuddy_agent_sdk as sdk;"
        +f"modules={repr({k:sorted(v) for k,v in modules.items()})};fields={repr(sorted(fields))};"
        +"assert all(hasattr(importlib.import_module(module),name) for module,names in modules.items() for name in names),'workbuddy_worker_contract_unsupported';"
        +"params=inspect.signature(sdk.CodeBuddyAgentOptions).parameters;"
        +"assert any(p.kind==inspect.Parameter.VAR_KEYWORD for p in params.values()) or set(fields)<=set(params),'workbuddy_worker_contract_unsupported';"
        +"print(json.dumps({'worker_surface':True}))")
    surface_result=json.loads(call([str(executable),'-I','-B','-c',surface],15,capture=True).stdout)
    if surface_result!={'worker_surface':True}:raise ValueError('workbuddy_worker_contract_unsupported')
    inspect="import importlib.metadata as m,json;print(json.dumps({'sdk_version':m.version('codebuddy-agent-sdk'),'dependencies':{d.metadata['Name']:d.version for d in m.distributions()}}))"
    info=json.loads(call([str(executable),'-I','-B','-c',inspect],15,capture=True).stdout)
    if info['sdk_version']!=bundle['target']:raise ValueError('workbuddy_sdk_version_mismatch')
    for record in files.values():
        versions={k.lower().replace('_','-'):v for k,v in info['dependencies'].items()}
        if versions.get(record['name'])!=record['version']:raise ValueError('workbuddy_dependency_version_mismatch')
    raw=call([str(cli),'--version'],15,capture=True).stdout.strip()
    match=re.fullmatch(r'(?:CodeBuddy(?: Code)?\s+)?v?(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?)',raw)
    if not match:raise ValueError('workbuddy_cli_version_unconfirmed')
    if refresh is not None:
        normalize=lambda values:{re.sub(r'[-_.]+','-',k).lower():v for k,v in values.items()}
        if (match[1]!=refresh['cli_version'] or normalize(info['dependencies'])!=normalize(refresh['dependencies'])
                or sha(lock)!=refresh['dependency_lock_digest']):
            raise ValueError('workbuddy_refresh_versions_changed')
    manifest={'schema_version':'1.0',**info,'cli_version':match[1],'python':'Scripts/python.exe',
              'cli':cli.relative_to(building).as_posix(),'worker':'worker.py','service_site_contract':'1',
              'dependency_lock_digest':sha(lock),'sdk_wheel_digest':next(v['sha256'] for v in files.values() if v['name']=='codebuddy-agent-sdk'),
              'python_bootstrap_digest':request['python_sha256'],'worker_surface_checked':True,
              'files':{p.relative_to(building).as_posix():sha(p) for p in building.rglob('*') if p.is_file()}}
    if refresh is not None:manifest['worker_refresh']=request['worker_refresh']
    key=stable(manifest);manifest['environment_digest']=key;destination=releases/key
    if destination.exists():raise ValueError('workbuddy_release_already_exists')
    (building/'environment.json').write_text(json.dumps(manifest,indent=2),encoding='utf-8');building.rename(destination)
    # Verify actual final paths after moving, without import side effects.
    final=json.loads(call([str(destination/manifest['python']),'-I','-B','-c',inspect],15,capture=True).stdout)
    if final!=info:raise ValueError('workbuddy_relocated_environment_invalid')
    call([str(destination/manifest['python']),'-I','-B','-m','pip','check'],30)
    if any(sha(destination/name)!=value for name,value in manifest['files'].items()):raise ValueError('workbuddy_candidate_changed')
    if refresh is not None:validate_worker_refresh(request)
    result={'environment_digest':key,'sdk_version':info['sdk_version'],'cli_version':manifest['cli_version'],
            'source_binding':request['source_binding'],'operation_id':request['operation_id'],'activated':False,'cleanup_complete':True}
    if refresh is not None:result['worker_refresh']=request['worker_refresh']
    (path.parent/'result.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--request',type=Path,required=True);p.add_argument('--request-sha256',required=True)
    args=p.parse_args();prepare(args.request,args.request_sha256)
