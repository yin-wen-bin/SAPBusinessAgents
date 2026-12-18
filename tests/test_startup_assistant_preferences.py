"""Only synthetic local services and isolated startup records; no SDK or SAP calls."""
import json
import os
from pathlib import Path

import pytest

from tests.test_startup_versioning import launcher, orchestrator

BASE, NEXT = 'a' * 64, 'b' * 64
FLAGS = {'codex': True, 'workbuddy': False}
CODEX, BUDDY = 'SAPBA_WORK_ASSISTANT_CODEX_NATIVE', 'SAPBA_WORK_ASSISTANT_WORKBUDDY_NATIVE'
atomic = launcher.control.atomic


def read(path):
    return json.loads(path.read_bytes())


@pytest.fixture
def opted_in(orchestrator, monkeypatch):
    args, state, manifest, data = orchestrator
    manifest['digest'] = NEXT
    base = data / 'startup-api-current.json'
    atomic(base, {**read(base), 'source_digest': BASE})
    path = data / 'work-assistant-native.json'
    atomic(path, dict(source_digest=BASE, **FLAGS))
    monkeypatch.delenv(CODEX, raising=False)
    monkeypatch.delenv(BUDDY, raising=False)
    state.starts = []
    state.journals = []
    original = launcher.launch_api

    def launch(*a):
        state.journals.append(read(data / 'startup/pending-switch.json'))
        state.starts.append(launcher.assistant_binding({**launcher._api_defaults.get(), **os.environ}))
        return original(*a)

    def ready(url, key, process, timeout):
        return {'startup_binding': {'source_digest': key, 'work_assistant_native': state.starts[-1]}}

    monkeypatch.setattr(launcher, 'launch_api', launch)
    monkeypatch.setattr(launcher, 'wait_api', ready)
    return args, state, data, path


def test_activation_carries_both_preferences_not_environment(opted_in, monkeypatch):
    args, state, data, path = opted_in
    original = read(path)
    monkeypatch.setenv(CODEX, '0')
    monkeypatch.setenv(BUDDY, '1')
    launcher.ensure(args)
    assert state.starts == [dict(codex=False, workbuddy=True)]
    assert read(path) == dict(source_digest=NEXT, **FLAGS, previous=original)
    assert read(data / 'startup-api-previous.json')['source_digest'] == BASE
    assert launcher._api_defaults.get() is None
    assert os.environ[CODEX] == '0' and os.environ[BUDDY] == '1'
    assert state.ports[4321] == 200


def test_explicit_rollback_uses_old_versions_distinct_flags(opted_in):
    args, state, data, path = opted_in
    previous = dict(source_digest=NEXT, codex=False, workbuddy=True)
    original = read(path)
    atomic(path, dict(original, previous=previous))
    launcher.ensure(args)
    assert state.starts == [dict(codex=False, workbuddy=True)]
    assert read(path) == dict(previous, previous=original)


@pytest.mark.parametrize('failure', ['health', 'write', 'mismatch'])
def test_failed_activation_restores_source_and_both_flags(opted_in, monkeypatch, failure):
    args, state, data, path = opted_in
    before = {**read(path), 'previous': dict(source_digest=NEXT, codex=False, workbuddy=True)}
    atomic(path, before)
    real_wait = launcher.wait_api

    def ready(url, key, *a):
        if key == NEXT:
            if failure == 'health':
                raise launcher.control.StartupBlocked('synthetic failure')
            if failure == 'mismatch':
                return {'startup_binding': {'work_assistant_native': FLAGS}}
        return real_wait(url, key, *a)

    def write(p, value):
        if failure == 'write' and p.name == 'startup-api-current.json' and value['source_digest'] == NEXT:
            assert read(path)['source_digest'] == NEXT
            raise launcher.control.StartupBlocked('synthetic failure')
        atomic(p, value)

    monkeypatch.setattr(launcher, 'wait_api', ready)
    monkeypatch.setattr(launcher.control, 'atomic', write)
    with pytest.raises(launcher.control.StartupBlocked, match='synthetic failure|assistant_binding_mismatch'):
        launcher.ensure(args)
    assert state.starts == [dict(codex=False, workbuddy=True), FLAGS]
    assert read(path) == before
    assert read(data / 'startup-api-current.json')['source_digest'] == BASE
    assert not (data / 'startup/pending-switch.json').exists()


@pytest.mark.parametrize('cause', ['unbound', 'type', 'changed'])
def test_bad_preferences_fail_before_stopping_services(opted_in, cause):
    args, state, data, path = opted_in
    if cause == 'unbound':
        atomic(path, dict(read(path), source_digest='c' * 64))
    elif cause == 'type':
        atomic(path, dict(read(path), workbuddy='1'))
    else:
        args.on_switch = lambda: atomic(path, dict(read(path), codex=False))
    with pytest.raises(launcher.control.StartupBlocked, match='assistant_preferences'):
        launcher.ensure(args)
    assert not state.stopped and not state.starts
    assert read(data / 'startup-api-current.json')['source_digest'] == BASE


@pytest.mark.parametrize('live', ['target', 'previous', 'offline'])
@pytest.mark.parametrize('written', [True, False])
def test_recovery_around_interrupted_pointer_write(opted_in, monkeypatch, live, written):
    args, state, data, path = opted_in
    launcher.ensure(args)
    journal = state.journals[0]
    journal.update(new_identity={'ProcessId': 101}, owner_pid=1, phase='health')
    atomic(data / 'startup/pending-switch.json', journal)
    atomic(data / 'startup-maintenance.json', {'pid': 1})
    plan = journal['assistant_preferences']
    atomic(path, plan['target' if written else 'previous'])
    state.starts.clear()
    if live == 'offline':
        state.ports.pop(8765)
    elif live == 'previous':
        state.ports[8765] = 100
    key = NEXT if live == 'target' else BASE
    health = launcher.request('http://127.0.0.1/api/health')
    health['startup_binding'].update(verified=True, source_digest=key, work_assistant_native=FLAGS)
    monkeypatch.setattr(launcher, 'request', lambda *a, **kw: health)
    monkeypatch.setattr(launcher, 'listener_belongs_to', lambda pid, owner, root: pid == owner['ProcessId'])
    monkeypatch.setattr(launcher, 'verify_archive', lambda *a: None)
    atomic(Path(journal['target']['archive']) / 'manifest.json', {})
    result = launcher.recover_switch(args)
    assert result['outcome'] == ('activated' if live == 'target' else 'rolled_back')
    assert read(path) == plan['target' if live == 'target' else 'previous']
    assert read(data / 'startup-api-current.json')['source_digest'] == key
    assert state.starts == ([FLAGS] if live == 'offline' else [])
    assert not (data / 'startup/pending-switch.json').exists()


def test_real_spawn_receives_only_named_api_defaults(tmp_path, monkeypatch):
    for name in (CODEX, BUDDY):
        monkeypatch.delenv(name, raising=False)
    envs = []
    monkeypatch.setattr(launcher, 'release_environment', lambda *_: None)
    monkeypatch.setattr(launcher.subprocess, 'Popen', lambda *a, **kw: envs.append(kw['env']))
    settings = dict(codex=True, workbuddy=True, UNTRUSTED_FLAG=True)
    switch = {'target': {'archive': str(tmp_path)}, 'assistant_preferences': {'target': settings}}
    launcher.launch_bound_api(switch, 'target', tmp_path, 8765, tmp_path)
    launcher.spawn(['node'], tmp_path, tmp_path / 'site')
    assert launcher.assistant_binding(envs[0]) == dict(codex=True, workbuddy=True)
    assert 'UNTRUSTED_FLAG' not in envs[0]
    assert CODEX not in envs[1] and BUDDY not in envs[1]


def test_site_only_does_not_touch_api_preferences(opted_in, monkeypatch):
    args, state, data, path = opted_in
    state.current = True
    args.site_only = True
    request = launcher.request

    def response(url, *a, **kw):
        value = request(url, *a, **kw)
        if 'startup_binding' in value:
            value['startup_binding']['source_digest'] = NEXT
        return value

    monkeypatch.setattr(launcher, 'request', response)
    monkeypatch.setattr(launcher, 'assistant_preferences', lambda *_: pytest.fail('unexpected preference access'))
    monkeypatch.setattr(launcher, 'probe_site', lambda *a, **kw: None)
    monkeypatch.setattr(launcher, 'switch_site', lambda *a, **kw: None)
    before = path.read_bytes()
    launcher.ensure(args)
    assert path.read_bytes() == before and not state.starts
