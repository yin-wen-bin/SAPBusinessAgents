"""Evidence for the Codex candidate only. No business or WorkBuddy qualification."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
import tomllib
from types import SimpleNamespace

from .sdk_update import OwnedPip, failure
from .startup_control import atomic, digest, sha

CONTRACT = 'sapba.codex.candidate-echo/1'
SECONDS = 90
TOOL = 'compatibility_echo'
INPUT = {'type':'object','properties':{'challenge':{'type':'string'}},
         'required':['challenge'],'additionalProperties':False}
SCHEMA = {'type':'object','properties':{'challenge':{'type':'string'},'receipt':{'type':'string'}},
          'required':['challenge','receipt'],'additionalProperties':False}


def require(ok, code='sdk_candidate_proof_invalid'):
    if not ok:
        raise failure(code, 'candidate_verification')


def site_profile():
    # Match the existing isolated Codex launcher. Never inherit an unexamined
    # alternate home with additional MCP servers or a different account.
    home = Path.home()/'.codex'
    require(Path(os.environ.get('CODEX_HOME') or home).resolve() == home.resolve(),
            'sdk_update_binding_changed')
    path = home/'config.toml'
    raw = path.read_bytes() if path.exists() else b''
    settings = tomllib.loads(raw.decode('utf-8-sig'))
    return {'provider':settings.get('model_provider', 'openai'),
            'configuration_sha256':hashlib.sha256(raw).hexdigest()}


def profile(registry):
    auth = registry.authentication_service
    require(auth is not None, 'runtime_authentication_check_required')
    with auth.lock:
        auth.assert_binding('codex', auth.bind('codex', {}))
        account = auth._account('codex')
        identity = (account.get('confirmed_binding') or {}).get('identity_digest')
        require(account.get('authenticated') is True and account.get('status') == 'authenticated'
                and re.fullmatch(r'[a-f0-9]{64}', identity or ''), 'runtime_authentication_check_required')
        revision = account['revision']
    model = registry._provider_runtime_state(registry._get_provider('codex')).get('default_model_id')
    effort, _ = registry.reasoning_configuration('codex', model)
    return {'model':model, 'effort':effort, 'account':identity, 'revision':revision, 'site':site_profile()}


def scope(record):
    target = record['target']
    env = target['environment']
    return {'contract':CONTRACT,'provider':'codex','source':target['source_digest'],
            'environment':env['digest'],'lock':env['dependency_lock_digest'],
            'sdk':env['packages']['openai-codex'],'cli':env['packages']['openai-codex-cli-bin'],
            'profile':record['verification_profile'],'schema':digest([TOOL, INPUT, SCHEMA])}


def proof_valid(record, area):
    try:
        saved = json.loads((area/'verified-echo.json').read_bytes())
        attempt = record['verification_attempt']
        require(saved['digest'] == record['proof_digest'] == digest({k:v for k,v in saved.items() if k!='digest'}))
        require(saved['operation_id'] == record['operation_id'] and saved['request_id'] == attempt['request_id']
                and saved['scope'] == scope(record) and saved['cleanup_complete'] is True)
        result = saved['result']
        require(result == json.loads((area/'echo-result.json').read_bytes())
                and result['scope_digest'] == digest(saved['scope']) and result['terminal'] == 'completed'
                and result['model'] == saved['scope']['profile']['model'] and result['tool_calls'] == 1
                and result['cleanup_complete'] is True
                and all(re.fullmatch(r'[a-f0-9]{64}',result[k]) for k in ('challenge_digest','receipt_digest')))
        return True
    except (KeyError, OSError, ValueError, TypeError, RuntimeError):
        return False


async def roundtrip(frozen_profile, workspace, *, factory=None):
    from .codex_driver import CodexClient, CodexSDKDriver, native_output_schema
    from .codex_planner import _agent_authoring_codex
    from .runtime_codex_broker import NativeBrokerTools
    from .runtime_contract import ApprovalMode, Sandbox, deadline_scope
    from .runtime_diagnostics import checked_output

    model, effort = frozen_profile['model'], frozen_profile['effort']
    challenge, receipt = secrets.token_hex(24), secrets.token_hex(24)
    calls, rejected, identity = [], [], {}
    deadline = time.monotonic()+SECONDS
    class Echo:
        async def handle(self, run, capability, name, arguments):
            args = dict(arguments)
            call_id = args.pop('tool_call_id', None)
            if calls or not call_id or name != TOOL or args != {'challenge':challenge}:
                rejected.append(True)
                return {'ok':False,'code':'invalid_echo'}
            calls.append(call_id)
            return {'challenge':challenge,'receipt':receipt}
    class EchoTools(NativeBrokerTools):
        def handle(self, method, params):
            result = super().handle(method, params)
            if method != 'item/tool/call' or result.get('success') is not True:
                rejected.append(True)
            return result
    client = CodexClient(CodexSDKDriver(SimpleNamespace(model=model, current_operation='sdk_compatibility')),
                         (factory or _agent_authoring_codex)(workspace))
    with deadline_scope(deadline):
        async with asyncio.timeout(SECONDS), client:
            account = await client.active.account(refresh_token=False)
            email = getattr(getattr(account.account, 'root', account.account), 'email', None)
            require(isinstance(email,str) and hashlib.sha256(email.encode()).hexdigest()==frozen_profile['account'],
                    'sdk_update_binding_changed')
            bridge = EchoTools(client.active, Echo(), challenge, challenge, deadline=deadline, tools=[
                {'name':TOOL,'description':'Return a single memory-only test receipt.', 'inputSchema':INPUT}])
            previous = bridge.previous_request
            def observed(method, params, *args, **kwargs):
                response = previous(method, params, *args, **kwargs)
                if method == 'thread/start':
                    identity.update(model=getattr(response,'model',None), provider=getattr(response,'model_provider',None))
                return response
            bridge.previous_request = observed
            bridge.install()
            try:
                thread = await client.thread_start(model=model,cwd=str(workspace),ephemeral=True,
                    sandbox=Sandbox.read_only,approval_mode=ApprovalMode.deny_all,
                    developer_instructions='Use only compatibility_echo. No other tools, files, shell, network or SAP.')
                require(identity == {'model':model,'provider':frozen_profile['site']['provider']},
                        'sdk_update_binding_changed')
                result = await thread.native.run(f'Call compatibility_echo exactly once with challenge={challenge}. '
                    'Return its challenge and receipt as the final JSON.',effort=effort,output_schema=native_output_schema(SCHEMA))
                require(getattr(result.status,'value',result.status)=='completed' and result.error is None,
                        'sdk_candidate_terminal_invalid')
                value = checked_output(result.final_response,SCHEMA,operation='sdk_compatibility',output_format='native_json_schema')
                require(len(calls)==1 and not rejected and value=={'challenge':challenge,'receipt':receipt},
                        'sdk_candidate_echo_invalid')
            finally:
                await bridge.aclose()
                bridge.client.request = previous
    require(client.cleanup_state.get('complete') is True,'runtime_cleanup_incomplete')
    return {'model':model,'terminal':'completed','tool_calls':1,'cleanup_complete':True,
            'challenge_digest':digest(challenge),'receipt_digest':digest(receipt)}


def verify_once(root, record, progress, *, runner=None):
    area = Path(root)/'.local-data/sdk-update-jobs/codex'/record['operation_id']
    # The helper attaches its child to an owned Windows Job before permitting
    # startup. The independent process runs with the verified target interpreter.
    python = record['target']['environment']['python']
    worker = Path(record['base']['archive'])/'source/scripts/verify-codex-update.py'
    command = [python,'-I','-B',str(worker),'--probe',str(area)]
    (runner or OwnedPip(python=python)).run([],command=command,phase='candidate_verification',
                    seconds=SECONDS+10,progress=progress)
    result = json.loads((area/'echo-result.json').read_bytes())
    require(result.get('scope_digest')==digest(scope(record)) and result.get('cleanup_complete') is True)
    saved={'operation_id':record['operation_id'],'request_id':record['verification_attempt']['request_id'],
           'scope':scope(record),'result':result,'cleanup_complete':True}
    saved['digest']=digest(saved)
    atomic(area/'verified-echo.json', saved)
    return saved['digest']


def child(area):
    import sys
    area = Path(area).resolve(strict=True)
    record = json.loads(area.with_suffix('.json').read_bytes())
    require(area.name == record['operation_id'] and record['verification_attempt']['status']=='dispatched')
    target = record['target']
    require(Path(sys.executable).resolve()==Path(target['environment']['python']).resolve()
            and Path(__file__).resolve().is_relative_to(Path(target['archive']).resolve()/'source')
            and record['verification_profile']['site']==site_profile())
    # Even an API restart or a second copy of the worker cannot bill twice.
    with (area/'echo-claimed').open('x',encoding='ascii') as claim:
        claim.write(digest(scope(record)))
    with tempfile.TemporaryDirectory(prefix='sapba-codex-echo-') as ws:
        result=asyncio.run(roundtrip(record['verification_profile'], Path(ws)))
    atomic(area/'echo-result.json',{**result,'scope_digest':digest(scope(record))})
