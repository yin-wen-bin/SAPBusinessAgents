"""Private paired worker/API lifecycle inside the existing startup transaction.

The callbacks are trusted maintenance code, not request-supplied approvals.
Preview must run the real target validators against isolated candidate state.
Commit and restore must validate and persist their exact worker/account binding;
they never authenticate or dispatch a model. This module owns neither process
termination nor the startup barrier: the frozen launcher retains both.
"""
from __future__ import annotations

import copy
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

from .sdk_update import failure
from .startup_control import atomic, file_lock


class _PairedActivation:
    def __init__(self, boot, *, root, source_archive, target_archive, source_digest,
                 target_digest, operation_id, journal_path, preview, commit,
                 restore, verify_stopped, target_health):
        self.root = Path(root).resolve()
        self.source = Path(source_archive).resolve()
        self.target = Path(target_archive).resolve()
        self.path = Path(journal_path).resolve()
        self.operation_id = operation_id
        self.source_digest, self.target_digest = source_digest, target_digest
        if (not re.fullmatch(r'update_[a-f0-9]{32}', operation_id)
                or any(not re.fullmatch(r'[a-f0-9]{64}', value)
                       for value in (source_digest, target_digest))
                or source_digest == target_digest
                or self.source != self.root / '.local-data/startup-releases' / source_digest
                or self.target != self.root / '.local-data/startup-releases' / target_digest
                or not self.path.is_relative_to(self.root / '.local-data/sdk-update-jobs/workbuddy' / operation_id)
                or self.path.suffix != '.json'):
            raise failure('workbuddy_worker_activation_binding_invalid', 'switching')
        self.namespace = boot['activate_code'].__globals__
        self.original = {name: self.namespace[name]
                         for name in ('check_admission', 'launch_api', 'wait_api')}
        callbacks = (preview, commit, restore, verify_stopped, target_health)
        if not all(callable(value) for value in (*self.original.values(), *callbacks)):
            raise failure('workbuddy_worker_activation_callback_required', 'switching')
        self.preview, self.commit, self.restore = preview, commit, restore
        self.verify_stopped, self.target_health = verify_stopped, target_health
        self.activity_root = Path(boot['settings_for'](self.root).data_root).resolve()
        self.pending_path = self.root / '.local-data/startup/pending-switch.json'
        self.record = None
        self.hooks = {'check_admission': self.admission, 'launch_api': self.launch,
                      'wait_api': self.wait}

    def _write(self, **change):
        if self.record is not None and json.loads(self.path.read_bytes()) != self.record:
            raise failure('workbuddy_worker_activation_journal_changed', 'reconciliation')
        value = {**copy.deepcopy(self.record or {}), **change}
        atomic(self.path, value)
        self.record = value

    def start(self):
        # Even a completed operation is consumed. Recovery is explicit, never a
        # second run of a possibly interrupted commit/restore callback.
        if self.path.exists():
            raise failure('workbuddy_worker_activation_already_recorded', 'reconciliation')
        self._write(version=1, operation_id=self.operation_id, status='running',
                    phase='prepared', owner_pid=os.getpid(), cleanup_complete=True,
                    source_archive=str(self.source), target_archive=str(self.target),
                    source_digest=self.source_digest, target_digest=self.target_digest,
                    target_launch_started=False, commit_started=False, restore_started=False)
        self.namespace.update(self.hooks)

    def _chosen(self, root, archive):
        chosen = Path(archive).resolve()
        if Path(root).resolve() != self.root or chosen not in (self.source, self.target):
            raise failure('workbuddy_worker_activation_archive_unbound', 'switching')
        return chosen

    def _barrier(self, *, target):
        """Require this launcher's durable ownership before either mutation."""
        try:
            pending = json.loads(self.pending_path.read_bytes())
            marker = json.loads((self.activity_root / 'startup-maintenance.json').read_bytes())
            previous, requested = pending['previous'], pending['target']
            valid = (pending['owner_pid'] == marker['pid'] == os.getpid()
                     and pending.get('operation_id') == self.operation_id
                     and Path(previous['archive']).resolve() == self.source
                     and previous['source_digest'] == self.source_digest
                     and Path(requested['archive']).resolve() == self.target
                     and requested['source_digest'] == self.target_digest
                     and pending.get('api_changed') is True
                     and pending['phase'] in ({'starting'} if target else
                         {'starting', 'health', 'committed'} if self.record['commit_started'] else
                         {'stopping', 'starting', 'health', 'committed'}))
        except (OSError, ValueError, KeyError, TypeError):
            valid = False
        if not valid:
            raise failure('workbuddy_worker_activation_barrier_unconfirmed', 'switching')

    def admission(self, root, archive):
        chosen = self._chosen(root, archive)
        if chosen == self.source:
            if self.record['commit_started'] and self.record['phase'] not in {
                    'restored', 'source_launch_intent', 'source_health_intent', 'source_healthy', 'rolled_back'}:
                raise failure('workbuddy_worker_activation_restore_required', 'rollback')
            return self.original['check_admission'](root, archive)
        if self.record['commit_started']:
            raise failure('workbuddy_worker_activation_preview_consumed', 'switching')
        # No live-state write and no call to commit: the supplied preview must
        # consume the isolated session's real certificate/model evidence.
        result = self.preview(root, archive, self.original['check_admission'])
        self._write(phase='previewed')
        return result

    def launch(self, root, archive, port, log):
        chosen = self._chosen(root, archive)
        if chosen == self.target:
            if self.record['target_launch_started'] or self.record['phase'] != 'previewed':
                raise failure('workbuddy_worker_activation_commit_consumed', 'switching')
            self._barrier(target=True)
            self._write(phase='target_stop_verification', target_launch_started=True)
            self.verify_stopped(root, archive)
            self._write(phase='commit_intent', commit_started=True, cleanup_complete=False)
            self.commit(root, archive, self.original['check_admission'])
            self._write(phase='committed')
            # Always rerun the original live-state validator after publication.
            self.original['check_admission'](root, archive)
            self._write(phase='target_launch_intent')
            # Do not put a fallible journal write between process creation and
            # returning its handle to the launcher's existing ownership logic.
            return self.original['launch_api'](root, archive, port, log)
        if (self.record['restore_started'] or not self.record['target_launch_started']
                and self.record['phase'] != 'previewed'):
            raise failure('workbuddy_worker_activation_restore_consumed', 'rollback')
        self._barrier(target=False)
        self.verify_stopped(root, archive)
        self._write(phase='restore_intent', restore_started=True, cleanup_complete=False)
        # A failure propagates before original admission/launch. The launcher
        # therefore retains its pending-switch journal and maintenance marker.
        if self.record['commit_started']:
            self.restore(root, archive, self.original['check_admission'])
        self._write(phase='restored')
        self.original['check_admission'](root, archive)
        self._write(phase='source_launch_intent')
        return self.original['launch_api'](root, archive, port, log)

    def wait(self, url, fingerprint, process, timeout):
        if fingerprint == self.target_digest and self.record['phase'] == 'target_launch_intent':
            self._write(phase='target_health_intent')
            result = self.original['wait_api'](url, fingerprint, process, timeout)
            # Runs inside ensure's rollback-protected region, after it has
            # captured the target process identity. Never do this inside launch.
            self.target_health(self.root, self.target)
            self._write(phase='target_healthy')
            return result
        if fingerprint == self.source_digest and self.record['phase'] == 'source_launch_intent':
            self._write(phase='source_health_intent')
            result = self.original['wait_api'](url, fingerprint, process, timeout)
            self._write(phase='source_healthy')
            return result
        raise failure('workbuddy_worker_activation_health_unbound', 'health_check')

    def finish(self, error):
        changed = any(self.namespace.get(name) is not value for name, value in self.hooks.items())
        for name, value in self.hooks.items():
            if self.namespace.get(name) is value:
                self.namespace[name] = self.original[name]
        if changed:
            self._write(status='needs_review', cleanup_complete=False,
                        error={'code': 'workbuddy_worker_activation_hooks_changed'})
            raise failure('workbuddy_worker_activation_hooks_changed', 'reconciliation')
        released = (not self.pending_path.exists()
                    and not (self.activity_root / 'startup-maintenance.json').exists())
        if self.record['phase'] == 'source_healthy' and released:
            self._write(status='rolled_back', phase='rolled_back', cleanup_complete=True)
            return
        if error is None and self.record['phase'] == 'target_healthy' and released:
            # The body must encompass activate_code so its final consistency,
            # pointer commit and barrier release precede this terminal record.
            self._write(status='completed', phase='completed', cleanup_complete=True)
            return
        uncertain = self.record['target_launch_started'] or self.record['restore_started']
        self._write(status='needs_review' if uncertain else 'failed',
                    cleanup_complete=not uncertain,
                    error={'code': 'workbuddy_worker_activation_interrupted' if error is not None
                           else 'workbuddy_worker_activation_incomplete'})
        if error is None:
            raise failure('workbuddy_worker_activation_incomplete', 'reconciliation')


@contextmanager
def paired_worker_activation(boot, **kwargs):
    """Wrap one frozen ``activate_code`` call; never replay an existing journal.

    Callback signatures: preview/commit/restore(root, archive, original_admission),
    verify_stopped(root, archive), target_health(root, archive). Every callback
    must raise on failure. ``verify_stopped`` proves the old API is gone for a
    target launch, and that the failed target is gone for a source rollback.
    The caller sets startup ``args.operation`` to the bound operation_id.
    """
    lifecycle = _PairedActivation(boot, **kwargs)
    with file_lock(lifecycle.path.with_suffix('.lock'), wait=0):
        lifecycle.start()
        try:
            yield lifecycle
        except BaseException as error:
            lifecycle.finish(error)
            raise
        else:
            lifecycle.finish(None)
