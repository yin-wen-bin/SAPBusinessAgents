"""Indexed WorkBuddy input resumes: synthetic workers only, no SDK/SAP/auth."""
import asyncio
import copy
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import workbuddy_job_index as journal
from sap_business_agents_platform.workbuddy_environment import WorkBuddyError, digest, atomic_json
from tests.test_workbuddy_isolation import supervisor


TOKEN = 'input_' + 'a' * 32
NEXT_TOKEN = 'input_' + 'b' * 32


def clearance():
    return {'all_writers_checked': True, 'old_writers': [], 'active_jobs': [],
            'cleanup_pending': [], 'checked_at': time.time()}


def paused(tmp_path, monkeypatch, change=None):
    owner, snapshot = supervisor(tmp_path, monkeypatch)
    journal.rebuild(owner.environment, clearance=clearance)
    root = owner.environment.root
    binding = {'protocol': 'sapba.workbuddy.worker/1', 'task_id': 'same-run', 'attempt_id': '1' * 32,
               'operation': 'free_query', 'environment_digest': snapshot['environment_digest'],
               'runtime_digest': digest(snapshot), 'deadline': time.time() + 30}
    journal.claim(root, binding, deadline=time.monotonic() + 10)
    path = root / 'jobs' / (digest(binding['task_id']) + '.json')
    prior = {**binding, 'status': 'interrupted', 'cleanup_complete': True,
             'control_event': 'waiting_input', 'failure_code': 'runtime_input_requested',
             'input_request_id': TOKEN, **(change or {})}
    atomic_json(path, prior)
    return owner, snapshot, binding, path, prior


def next_binding(prior):
    return {**{k: prior[k] for k in ('protocol', 'task_id', 'operation', 'environment_digest', 'runtime_digest')},
            'attempt_id': '2' * 32, 'deadline': time.time() + 20}


def claim_resume(root, binding, token=TOKEN):
    return journal.claim(root, binding, deadline=time.monotonic() + 10,
                         input_resume={'input_request_id': token, 'generation': 1})


def test_resume_keeps_exact_prior_bytes_and_claims_new_attempt_once(tmp_path, monkeypatch):
    owner, _, _, path, prior = paused(tmp_path, monkeypatch)
    raw = path.read_bytes()
    current = next_binding(prior)
    continuation = claim_resume(owner.environment.root, current)
    archive = owner.environment.root / continuation['parent_record_path']
    assert archive.read_bytes() == raw
    assert continuation['parent_record_sha256'] == hashlib.sha256(raw).hexdigest()
    assert continuation['parent_attempt_id'] == prior['attempt_id']
    after = path.read_bytes()
    with pytest.raises(WorkBuddyError, match='task_busy'):
        claim_resume(owner.environment.root, {**current, 'attempt_id': '3' * 32})
    assert path.read_bytes() == after and archive.read_bytes() == raw


@pytest.mark.parametrize('change', [
    {'cleanup_complete': False, 'status': 'cleanup_pending'},
    {'control_event': None}, {'failure_code': 'other_failure'}, {'input_request_id': NEXT_TOKEN},
    {'input_request_id': None}, {'status': 'completed'},
])
def test_only_exact_clean_input_pause_can_resume(tmp_path, monkeypatch, change):
    owner, _, _, path, prior = paused(tmp_path, monkeypatch, change)
    root = owner.environment.root
    raw = path.read_bytes()
    with pytest.raises(WorkBuddyError, match='task_busy'):
        claim_resume(root, next_binding(prior))
    assert path.read_bytes() == raw


def test_binding_changes_and_missing_source_stay_blocked(tmp_path, monkeypatch):
    owner, _, _, path, prior = paused(tmp_path, monkeypatch)
    for key in ('environment_digest', 'runtime_digest', 'operation'):
        with pytest.raises(WorkBuddyError, match='task_busy'):
            claim_resume(owner.environment.root, {**next_binding(prior), key: 'changed'})
    with pytest.raises(WorkBuddyError, match='resume_source_missing'):
        claim_resume(owner.environment.root, {**next_binding(prior), 'task_id': 'foreign'})


def test_legacy_unindexed_resume_does_not_overwrite_or_migrate(tmp_path, monkeypatch):
    owner, snapshot = supervisor(tmp_path, monkeypatch)
    root = owner.environment.root
    path = root / 'jobs' / (digest('legacy-run') + '.json')
    prior = {'task_id': 'legacy-run', 'attempt_id': '1' * 32, 'status': 'interrupted',
             'cleanup_complete': True, 'control_event': 'waiting_input'}
    atomic_json(path, prior)
    raw = path.read_bytes()
    with pytest.raises(WorkBuddyError, match='resume_index_required'):
        claim_resume(root, {'task_id': 'legacy-run', 'attempt_id': '2' * 32})
    assert path.read_bytes() == raw and not journal.marker(root).exists()


def test_late_writer_and_spawn_updates_cannot_take_new_attempt(tmp_path, monkeypatch):
    owner, _, binding, path, prior = paused(tmp_path, monkeypatch)
    claim_resume(owner.environment.root, next_binding(prior))
    raw = path.read_bytes()
    for action in (
        lambda: atomic_json(path, prior),
        lambda: journal.spawning(owner.environment.root, binding, deadline=time.monotonic() + 5),
        lambda: journal.owned(owner.environment.root, binding, 123, 'birth', deadline=time.monotonic() + 5),
    ):
        with pytest.raises(WorkBuddyError, match='attempt_mismatch'):
            action()
        assert path.read_bytes() == raw


def test_concurrent_resume_claims_have_one_winner(tmp_path, monkeypatch):
    owner, _, _, path, prior = paused(tmp_path, monkeypatch)
    def claim(index):
        try:
            return claim_resume(owner.environment.root, {**next_binding(prior), 'attempt_id': str(index) * 32})
        except WorkBuddyError as error:
            assert error.code == 'workbuddy_task_busy'
            return None
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(claim, (2, 3)))
    assert sum(result is not None for result in results) == 1
    assert len(list((owner.environment.root / 'job-attempts').rglob('*.json'))) == 1


def test_archive_tamper_does_not_replace_source(tmp_path, monkeypatch):
    owner, _, _, path, prior = paused(tmp_path, monkeypatch)
    archive = owner.environment.root / 'job-attempts' / digest(prior['task_id']) / (prior['attempt_id'] + '.json')
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b'not-original-evidence')
    raw = path.read_bytes()
    with pytest.raises(WorkBuddyError, match='resume_archive_invalid'):
        claim_resume(owner.environment.root, next_binding(prior))
    assert path.read_bytes() == raw and archive.read_bytes() == b'not-original-evidence'


def test_source_link_is_not_followed_for_resume(tmp_path, monkeypatch):
    owner, _, _, path, prior = paused(tmp_path, monkeypatch)
    original = journal._linked
    monkeypatch.setattr(journal, '_linked', lambda item: item == path or original(item))
    raw = path.read_bytes()
    with pytest.raises(WorkBuddyError, match='job_import_invalid'):
        claim_resume(owner.environment.root, next_binding(prior))
    assert path.read_bytes() == raw


def test_second_clarification_archives_both_attempts(tmp_path, monkeypatch):
    owner, _, _, path, prior = paused(tmp_path, monkeypatch)
    first_raw = path.read_bytes()
    second = next_binding(prior)
    continuation = claim_resume(owner.environment.root, second)
    second_record = {**second, 'input_resume': continuation, 'status': 'interrupted', 'cleanup_complete': True,
        'control_event': 'waiting_input', 'failure_code': 'runtime_input_requested', 'input_request_id': NEXT_TOKEN}
    atomic_json(path, second_record)
    second_raw = path.read_bytes()
    third = {**next_binding(prior), 'attempt_id': '3' * 32}
    metadata = journal.claim(owner.environment.root, third, deadline=time.monotonic() + 10,
                            input_resume={'input_request_id': NEXT_TOKEN, 'generation': 2})
    assert (owner.environment.root / metadata['parent_record_path']).read_bytes() == second_raw
    assert (owner.environment.root / continuation['parent_record_path']).read_bytes() == first_raw
    assert metadata['parent_attempt_id'] == second['attempt_id']


def test_archive_then_job_write_crash_stays_blocked_without_losing_prior(tmp_path, monkeypatch):
    owner, _, _, path, prior = paused(tmp_path, monkeypatch)
    raw = path.read_bytes()
    import sap_business_agents_platform.workbuddy_environment as environment
    original = environment._atomic_json_owned
    def crash(target, value, **kwargs):
        if target == path and value['attempt_id'] != prior['attempt_id']:
            raise OSError('synthetic crash after preserving the old attempt')
        return original(target, value, **kwargs)
    monkeypatch.setattr(environment, '_atomic_json_owned', crash)
    with pytest.raises(OSError):
        claim_resume(owner.environment.root, next_binding(prior))
    assert path.read_bytes() == raw
    archives = list((owner.environment.root / 'job-attempts').rglob('*.json'))
    assert len(archives) == 1 and archives[0].read_bytes() == raw
    with pytest.raises(WorkBuddyError, match='job_index_recovery_required'):
        journal.paths(owner.environment.root)
    with pytest.raises(WorkBuddyError, match='job_index_recovery_required'):
        claim_resume(owner.environment.root, next_binding(prior))


def test_cancel_during_preparation_does_not_claim_or_spawn_resume(tmp_path, monkeypatch):
    owner, snapshot, _, path, _ = paused(tmp_path, monkeypatch)
    raw = path.read_bytes()
    entered, released = asyncio.Event(), asyncio.Event()
    async def prepare(*args, **kwargs):
        entered.set()
        await released.wait()
        from sap_business_agents_platform.workbuddy_site import make_configuration
        return make_configuration('china', 1), owner.environment.release(), None, 'fixture'
    monkeypatch.setattr('sap_business_agents_platform.workbuddy_dispatch_admission.prepare', prepare)
    async def no_spawn(*args, **kwargs):
        pytest.fail('Cancelled resume launched a worker')
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', no_spawn)
    async def execute():
        task = asyncio.create_task(owner.run(task_id='same-run', snapshot=snapshot, operation='free_query',
            payload={}, seconds=10, input_resume={'input_request_id': TOKEN, 'generation': 1}))
        await entered.wait()
        assert await owner.cancel('same-run')
        released.set()
        with pytest.raises(WorkBuddyError, match='workbuddy_cancelled'):
            await task
    asyncio.run(execute())
    assert path.read_bytes() == raw


def test_cancel_during_spawn_cleans_child_without_sending_sdk_request(tmp_path, monkeypatch):
    owner, snapshot, _, path, _ = paused(tmp_path, monkeypatch)
    entered, released = asyncio.Event(), asyncio.Event()
    original = asyncio.create_subprocess_exec
    children, requests = [], []
    async def spawn(*args, **kwargs):
        process = await original(*args, **kwargs)
        children.append(process)
        write = process.stdin.write
        def capture(value):
            requests.append(value)
            return write(value)
        process.stdin.write = capture
        entered.set()
        await released.wait()
        return process
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    async def execute():
        task = asyncio.create_task(owner.run(task_id='same-run', snapshot=snapshot, operation='free_query',
            payload={}, seconds=15, input_resume={'input_request_id': TOKEN, 'generation': 1}))
        await entered.wait()
        assert await owner.cancel('same-run')
        released.set()
        with pytest.raises(WorkBuddyError, match='workbuddy_cancelled'):
            await task
    asyncio.run(execute())
    assert len(children) == 1 and children[0].returncode is not None and requests == []
    assert json.loads(path.read_bytes())['cleanup_complete'] is True
    assert not owner.active and not owner.pending()


def test_failed_claim_does_not_spawn_or_replace_old_record(tmp_path, monkeypatch):
    owner, snapshot, _, path, _ = paused(tmp_path, monkeypatch)
    raw = path.read_bytes()
    async def forbidden(*args, **kwargs):
        pytest.fail('A rejected claim must not launch a worker')
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', forbidden)
    with pytest.raises(WorkBuddyError, match='task_busy'):
        asyncio.run(owner.run(task_id='same-run', snapshot=snapshot, operation='free_query',
                             payload={}, seconds=10))
    assert path.read_bytes() == raw and not owner.active and not owner.pending()


def test_real_driver_pause_resume_uses_real_supervisor_and_journal(tmp_path, monkeypatch):
    from sap_business_agents_platform.workbuddy_driver import WorkBuddyHarnessDriver
    from sap_business_agents_platform.runtime_contract import RuntimeRequest
    from sap_business_agents_platform.runtime_input_control import InputPause, pending, outcome, resume
    from sap_business_agents_platform.models import RuntimeSnapshot, RunStatus
    from tests.test_runtime_report_contract import make_broker
    from pathlib import Path

    supervisor_owner, binding = supervisor(tmp_path / 'worker-root', monkeypatch)
    binding = RuntimeSnapshot(sdk_id='codebuddy-agent-sdk', model='offline-model',
                              configuration_digest='fixture', **binding).model_dump(mode='json')
    journal.rebuild(supervisor_owner.environment, clearance=clearance)
    release = supervisor_owner.environment.release()
    worker = Path(release['directory']) / release['worker']
    text = worker.read_text(encoding='utf-8').replace(
        'scenario = request["payload"].get("scenario", "success")',
        'scenario = "terminal_valid" if "Additional user information" in request["payload"]["prompt"] else "tool"')
    text = text.replace('tool="approved_fixture", arguments={"value": 1}',
                        'tool="request_query_clarification", arguments={"question": "Company?"}')
    text = text.replace('request = json.loads(sys.stdin.readline())',
                        'sys.stdin.reconfigure(encoding="utf-8")\nrequest = json.loads(sys.stdin.readline())')
    compile(text, str(worker), 'exec')
    worker.write_text(text, encoding='utf-8')
    broker, store, run_id, token = make_broker(tmp_path / 'business', runtime=binding)
    state = store.update_harness_state(run_id, {'terminal_protocol': 2})
    owner = SimpleNamespace(store=store, broker=broker, manager=SimpleNamespace(supervisor=supervisor_owner))
    driver = WorkBuddyHarnessDriver(owner)
    schema = {'type': 'object', 'properties': {'answer': {'type': 'string', 'enum': ['allowed']}},
              'required': ['answer'], 'additionalProperties': False}
    def request(prompt):
        return RuntimeRequest('workbuddy', 'free_query', 'harness', binding, prompt, schema,
            cwd=str(tmp_path), permissions={'acceptance_direct_baseline': False}, deadline=time.monotonic() + 30)
    def context(state):
        return {'run_id': run_id, 'state': state, 'capability': token, 'read_scope': None, 'turn_count': 1,
                'thread_id': None, 'cleanup_state': {}, 'report_contract': broker.report_contract(run_id)}
    async def execute():
        nonlocal token
        first_context = context(state)
        with pytest.raises(InputPause):
            await driver.harness_turn(request('offline inquiry'), first_context)
        waiting = outcome(owner, run_id, first_context, 1, time.monotonic())
        assert waiting.status == 'waiting_input' and first_context['cleanup_state']['complete']
        path = supervisor_owner.environment.root / 'jobs' / (digest(run_id) + '.json')
        first_raw = path.read_bytes()
        first = json.loads(first_raw)
        assert first['input_request_id'] == pending(store, run_id)['id']
        store.update_run(run_id, status=RunStatus.waiting_input)
        query = resume(store, run_id, request_id=first['input_request_id'], value='1710', sensitive={}, protector=None)
        token = broker.open_session(run_id)
        resumed = store.get_harness_state(run_id)
        # Restart only the process owner; the consumed question and old job remain on disk.
        from sap_business_agents_platform.workbuddy_supervisor import WorkBuddySupervisor
        owner.manager.supervisor = WorkBuddySupervisor(supervisor_owner.environment)
        result = await driver.harness_turn(request(query), context(resumed))
        assert result.output == {'answer': 'allowed'}
        current = json.loads(path.read_bytes())
        assert current['attempt_id'] != first['attempt_id']
        assert current['status'] == 'completed' and current['cleanup_complete'] is True
        assert (supervisor_owner.environment.root / current['input_resume']['parent_record_path']).read_bytes() == first_raw
        assert not supervisor_owner.pending()
        before_duplicate = path.read_bytes()
        with pytest.raises(WorkBuddyError, match='task_busy'):
            await driver.harness_turn(request(query), context(resumed))
        assert path.read_bytes() == before_duplicate
    asyncio.run(execute())


@pytest.mark.parametrize('change', [{'cleanup_confirmed_at': None}, {'run_id': 'foreign'}])
def test_driver_rejects_unconfirmed_input_resume_before_dispatch(tmp_path, change):
    from sap_business_agents_platform.workbuddy_driver import WorkBuddyHarnessDriver
    from sap_business_agents_platform.runtime_contract import RuntimeRequest
    from sap_business_agents_platform.runtime_report_contract import freeze
    async def forbidden(**kwargs):
        pytest.fail('Unconfirmed input resumed')
    binding = {'provider_id': 'workbuddy'}
    store = SimpleNamespace(get_run=lambda _: SimpleNamespace(runtime=SimpleNamespace(model_dump=lambda **_: binding)),
                            append_event=lambda *args: None)
    owner = SimpleNamespace(store=store, manager=SimpleNamespace(supervisor=SimpleNamespace(run=forbidden)), broker=object())
    schema = {'type': 'object', 'properties': {}, 'additionalProperties': False}
    req = RuntimeRequest('workbuddy', 'free_query', 'harness', binding, 'fixture', schema, cwd=str(tmp_path),
                         permissions={'acceptance_direct_baseline': False}, deadline=time.monotonic() + 30)
    control = {'status': 'consumed', 'id': TOKEN, 'generation': 1, 'run_id': 'r', 'cleanup_confirmed_at': 'saved', **change}
    context = {'run_id': 'r', 'state': {'input_control': control}, 'turn_count': 1, 'report_contract': freeze('r', 'fixture', binding)}
    with pytest.raises(WorkBuddyError, match='resume_not_authorized'):
        asyncio.run(WorkBuddyHarnessDriver(owner).harness_turn(req, context))
