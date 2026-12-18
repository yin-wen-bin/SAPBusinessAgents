"""Synthetic frozen-launcher lifecycle; no SDK, model, authentication or SAP."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from sap_business_agents_platform.startup_control import atomic
from sap_business_agents_platform.workbuddy_worker_activation import paired_worker_activation


def rig(tmp_path, *, fail_health=False, fail_restore=False, fail_commit=False):
    root = tmp_path.resolve()
    source_digest, target_digest = 'a' * 64, 'b' * 64
    source = root / '.local-data/startup-releases' / source_digest
    target = root / '.local-data/startup-releases' / target_digest
    operation = 'update_' + 'c' * 32
    path = root / '.local-data/sdk-update-jobs/workbuddy' / operation / 'paired-activation.json'
    data = root / '.local-data'
    events, state = [], {'worker': 'source', 'stopped': False}
    namespace = {}
    exec('def activate_code(args): pass', namespace)

    def admission(_root, archive):
        side = 'target' if Path(archive) == target else 'source'
        events.append('admit_' + side)
        assert state['worker'] == side

    def launch(_root, archive, _port, _log):
        side = 'target' if Path(archive) == target else 'source'
        events.append('launch_' + side)
        return side

    def wait(_url, fingerprint, _process, _timeout):
        events.append('wait_' + ('target' if fingerprint == target_digest else 'source'))

    namespace.update(check_admission=admission, launch_api=launch, wait_api=wait,
                     settings_for=lambda _: SimpleNamespace(data_root=data))

    def preview(_root, _archive, _original):
        events.append('preview')
        assert state['worker'] == 'source'

    def stopped(_root, archive):
        events.append('verify_stopped_' + ('target' if archive == target else 'source'))
        assert state['stopped'], 'owned old process still live'

    def commit(_root, _archive, _original):
        events.append('commit')
        assert json.loads(path.read_bytes())['phase'] == 'commit_intent'
        state['worker'] = 'target'
        if fail_commit:
            raise RuntimeError('commit failed after publication')

    def restore(_root, _archive, _original):
        events.append('restore')
        assert json.loads(path.read_bytes())['phase'] == 'restore_intent'
        if fail_restore:
            raise RuntimeError('restore failed')
        state['worker'] = 'source'

    def health(_root, _archive):
        events.append('target_health')
        if fail_health:
            raise RuntimeError('target health failed')

    kwargs = dict(root=root, source_archive=source, target_archive=target,
                  source_digest=source_digest, target_digest=target_digest,
                  operation_id=operation, journal_path=path, preview=preview,
                  commit=commit, restore=restore, verify_stopped=stopped, target_health=health)

    def barrier():
        atomic(data / 'startup-maintenance.json', {'pid': os.getpid(), 'source_digest': target_digest})
        atomic(data / 'startup/pending-switch.json', {
            'owner_pid': os.getpid(), 'operation_id': operation, 'phase': 'starting',
            'api_changed': True, 'previous': {'archive': str(source), 'source_digest': source_digest},
            'target': {'archive': str(target), 'source_digest': target_digest}})

    return SimpleNamespace(boot=namespace, kwargs=kwargs, events=events, state=state,
                           path=path, root=root, source=source, target=target,
                           source_digest=source_digest, target_digest=target_digest,
                           barrier=barrier, originals=dict(namespace))


def target_launch(rig):
    rig.boot['check_admission'](rig.root, rig.target)
    rig.barrier()
    rig.state['stopped'] = True
    return rig.boot['launch_api'](rig.root, rig.target, 8765, rig.root / 'log')


def target_wait(rig, process):
    rig.boot['wait_api']('http://127.0.0.1:8765', rig.target_digest, process, 90)


def release_startup(rig):
    # Only the simulated original launcher releases its own barrier/journal.
    (rig.root / '.local-data/startup/pending-switch.json').unlink()
    (rig.root / '.local-data/startup-maintenance.json').unlink()


def source_rollback(rig):
    process = rig.boot['launch_api'](rig.root, rig.source, 8765, rig.root / 'rollback')
    rig.boot['wait_api']('http://127.0.0.1:8765', rig.source_digest, process, 90)
    release_startup(rig)


def test_preview_is_nonmutating_and_hooks_are_restored(tmp_path):
    r = rig(tmp_path)
    with pytest.raises(RuntimeError, match='stop before switch'):
        with paired_worker_activation(r.boot, **r.kwargs):
            r.boot['check_admission'](r.root, r.target)
            r.boot['check_admission'](r.root, r.target)
            assert r.state['worker'] == 'source' and r.events == ['preview', 'preview']
            raise RuntimeError('stop before switch')
    assert r.boot == r.originals
    saved = json.loads(r.path.read_bytes())
    assert saved['status'] == 'failed' and saved['cleanup_complete'] is True
    assert saved['commit_started'] is False


@pytest.mark.parametrize('barrier,stopped', [(False, True), (True, False)])
def test_commit_requires_owned_barrier_and_verified_stop(tmp_path, barrier, stopped):
    r = rig(tmp_path)
    with pytest.raises(Exception):
        with paired_worker_activation(r.boot, **r.kwargs):
            r.boot['check_admission'](r.root, r.target)
            if barrier:
                r.barrier()
            r.state['stopped'] = stopped
            r.boot['launch_api'](r.root, r.target, 8765, tmp_path)
    assert 'commit' not in r.events and r.state['worker'] == 'source'


def test_success_runs_live_admission_after_commit_and_health_before_completion(tmp_path):
    r = rig(tmp_path)
    with paired_worker_activation(r.boot, **r.kwargs):
        target_wait(r, target_launch(r))
        assert json.loads(r.path.read_bytes())['status'] == 'running'
        release_startup(r)
    assert r.events == ['preview', 'verify_stopped_target', 'commit', 'admit_target',
                        'launch_target', 'wait_target', 'target_health']
    assert json.loads(r.path.read_bytes())['status'] == 'completed'
    assert r.boot == r.originals


@pytest.mark.parametrize('commit_fails', [False, True])
def test_failure_restores_before_original_old_admission_and_launch(tmp_path, commit_fails):
    r = rig(tmp_path, fail_commit=commit_fails, fail_health=not commit_fails)
    with pytest.raises(RuntimeError):
        with paired_worker_activation(r.boot, **r.kwargs):
            try:
                target_wait(r, target_launch(r))
            except RuntimeError:
                source_rollback(r)
                raise
    assert r.events.index('restore') < r.events.index('admit_source') < r.events.index('launch_source')
    assert r.events.count('commit') == r.events.count('restore') == 1
    assert r.state['worker'] == 'source'
    assert json.loads(r.path.read_bytes())['status'] == 'rolled_back'


def test_restore_failure_blocks_old_launch_and_preserves_pending(tmp_path):
    r = rig(tmp_path, fail_health=True, fail_restore=True)
    with pytest.raises(RuntimeError, match='restore failed'):
        with paired_worker_activation(r.boot, **r.kwargs):
            try:
                target_wait(r, target_launch(r))
            except RuntimeError:
                source_rollback(r)
    assert 'admit_source' not in r.events and 'launch_source' not in r.events
    saved = json.loads(r.path.read_bytes())
    assert saved['status'] == 'needs_review' and saved['cleanup_complete'] is False
    assert (r.root / '.local-data/startup/pending-switch.json').exists()
    assert (r.root / '.local-data/startup-maintenance.json').exists()


def test_second_commit_is_blocked_without_callback_replay(tmp_path):
    r = rig(tmp_path)
    with pytest.raises(Exception) as caught:
        with paired_worker_activation(r.boot, **r.kwargs):
            target_launch(r)
            r.boot['launch_api'](r.root, r.target, 8765, tmp_path)
    assert caught.value.code == 'workbuddy_worker_activation_commit_consumed'
    assert r.events.count('commit') == 1


@pytest.mark.parametrize('action', ['admission', 'launch', 'wait'])
def test_unknown_archive_or_health_binding_is_blocked(tmp_path, action):
    r = rig(tmp_path)
    with pytest.raises(Exception) as caught:
        with paired_worker_activation(r.boot, **r.kwargs):
            if action == 'admission':
                r.boot['check_admission'](r.root, tmp_path / 'unknown')
            elif action == 'launch':
                r.boot['launch_api'](r.root, tmp_path / 'unknown', 8765, tmp_path)
            else:
                r.boot['wait_api']('url', 'd' * 64, None, 90)
    assert caught.value.code in {'workbuddy_worker_activation_archive_unbound',
                                  'workbuddy_worker_activation_health_unbound'}
    assert r.events == []


def test_interrupted_commit_is_not_replayed_and_hooks_restore(tmp_path):
    r = rig(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        with paired_worker_activation(r.boot, **r.kwargs):
            target_launch(r)
            raise KeyboardInterrupt()
    saved = r.path.read_bytes()
    assert json.loads(saved)['status'] == 'needs_review'
    assert json.loads(saved)['cleanup_complete'] is False
    assert r.boot == r.originals
    with pytest.raises(Exception) as caught:
        with paired_worker_activation(r.boot, **r.kwargs):
            pytest.fail('interrupted operation must not be entered again')
    assert caught.value.code == 'workbuddy_worker_activation_already_recorded'
    assert r.path.read_bytes() == saved and r.events.count('commit') == 1


def test_success_without_target_health_is_not_completed(tmp_path):
    r = rig(tmp_path)
    with pytest.raises(Exception) as caught:
        with paired_worker_activation(r.boot, **r.kwargs):
            target_launch(r)
    assert caught.value.code == 'workbuddy_worker_activation_incomplete'
    assert json.loads(r.path.read_bytes())['status'] == 'needs_review'


def test_health_without_startup_barrier_release_is_not_completed(tmp_path):
    r = rig(tmp_path)
    with pytest.raises(Exception) as caught:
        with paired_worker_activation(r.boot, **r.kwargs):
            target_wait(r, target_launch(r))
    assert caught.value.code == 'workbuddy_worker_activation_incomplete'
    assert json.loads(r.path.read_bytes())['cleanup_complete'] is False


def test_failed_stop_check_relaunches_unchanged_source_without_restore(tmp_path):
    r = rig(tmp_path)
    with pytest.raises(AssertionError, match='still live'):
        with paired_worker_activation(r.boot, **r.kwargs):
            r.boot['check_admission'](r.root, r.target)
            r.barrier()
            try:
                r.boot['launch_api'](r.root, r.target, 8765, tmp_path)
            except AssertionError:
                r.state['stopped'] = True
                source_rollback(r)
                raise
    assert 'commit' not in r.events and 'restore' not in r.events
    assert r.events[-3:] == ['admit_source', 'launch_source', 'wait_source']
    assert json.loads(r.path.read_bytes())['status'] == 'rolled_back'


def test_process_handle_returns_before_next_journal_boundary(tmp_path):
    r = rig(tmp_path)
    with pytest.raises(RuntimeError, match='after handle delivered'):
        with paired_worker_activation(r.boot, **r.kwargs) as lifecycle:
            process = target_launch(r)
            assert process == 'target'
            assert lifecycle.record['phase'] == 'target_launch_intent'
            raise RuntimeError('after handle delivered')


def test_original_startup_failure_after_stop_before_target_hook_relaunches_source(tmp_path):
    r = rig(tmp_path)
    with pytest.raises(OSError, match='starting journal failed'):
        with paired_worker_activation(r.boot, **r.kwargs):
            r.boot['check_admission'](r.root, r.target)
            r.barrier()
            pending_path = r.root / '.local-data/startup/pending-switch.json'
            pending = json.loads(pending_path.read_bytes())
            pending['phase'] = 'stopping'
            atomic(pending_path, pending)
            r.state['stopped'] = True
            try:
                # ensure has stopped the old API, but its next phase write
                # fails before it calls the wrapped target launch at all.
                raise OSError('starting journal failed')
            except OSError:
                source_rollback(r)
                raise
    assert 'commit' not in r.events and 'restore' not in r.events
    assert r.events[-3:] == ['admit_source', 'launch_source', 'wait_source']
    assert json.loads(r.path.read_bytes())['status'] == 'rolled_back'
