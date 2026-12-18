"""Private, explicit same-version worker maintenance; never called by GET/start.

Run from a reviewed frozen source with --plan and one phase. The plan binds the
old API and exact candidate source; preparation is cache-only. Each official
authentication/model allowance is durably consumed before dispatch. Failures
are not retried, and verification does not change the live runtime binding.
"""
from __future__ import annotations
import argparse
import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from types import SimpleNamespace


def read(path):
    return json.loads(Path(path).read_bytes())


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def constrain_mcp_participants(boot):
    """Reject non-Python PIDs before touching stale MCP registration handles.

    This applies the protocol's existing executable predicate earlier, not an
    exemption: assert_writers still examines the complete OS inventory. A PID
    reused by a protected Windows process cannot inherit an old MCP lease.
    """
    control = boot['control']
    original = control.mcp_quiescent_pids
    control.mcp_quiescent_pids = lambda root, rows, source: original(root,
        [row for row in rows if row.get('Name', '').lower() in {'python.exe', 'pythonw.exe', 'python', 'python3'}], source)


def load(plan_path, phase):
    plan = read(plan_path)
    root = Path(plan['root']).resolve(strict=True)
    area = Path(plan_path).resolve().parent
    if not area.is_relative_to(root / '.local-data'):
        raise ValueError('maintenance_plan_location_invalid')
    chosen = plan['base'] if phase in {'capture', 'restore'} else plan['target']
    archive = root / '.local-data/startup-releases' / chosen['source_digest']
    if archive.resolve() != archive or str(archive) != chosen['archive']:
        raise ValueError('maintenance_archive_invalid')
    manifest = read(archive / 'manifest.json')
    digest = lambda v: hashlib.sha256(json.dumps(v, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if digest({k: v for k, v in manifest.items() if k != 'digest'}) != chosen['source_digest']:
        raise ValueError('maintenance_manifest_invalid')
    for name in ('scripts/service-startup.py', 'src/sap_business_agents_platform/startup_control.py',
                 'src/sap_business_agents_platform/runtime_environment.py'):
        if sha(archive / 'source' / name) != manifest['files'][name]:
            raise ValueError('maintenance_source_invalid')
    boot = runpy.run_path(str(archive / 'source/scripts/service-startup.py'))
    boot['bind_frozen_imports'](archive, manifest)
    constrain_mcp_participants(boot)
    if phase not in {'capture', 'restore'} and Path(__file__).resolve() != archive / 'source/scripts/refresh-workbuddy-worker.py':
        raise ValueError('maintenance_controller_not_frozen')
    return root, area, plan, archive, boot


def registry_for(root):
    from sap_business_agents_platform.workbuddy_manager import WorkBuddyManager
    from sap_business_agents_platform.runtime_authentication import RuntimeAuthenticationService
    from sap_business_agents_platform.runtime_authentication_adapters import OfficialAuthenticationAdapter
    from sap_business_agents_platform.sdk_manager import SDKManager
    manager = WorkBuddyManager(root)
    auth_path = root / '.local-data/sdk-runtimes/authentication.json'
    # Build a read-only service view: the normal constructor reconciles pending
    # operations, so it must never be pointed at the live file by this tool.
    auth = RuntimeAuthenticationService(root / '.local-data/sdk-update-jobs/workbuddy/read-only-view',
        {'workbuddy': OfficialAuthenticationAdapter(root, 'workbuddy', manager)})
    auth.state = copy.deepcopy(read(auth_path))
    auth.path = auth_path
    registry = SimpleNamespace(repository_root=root, workbuddy=manager, authentication_service=auth,
        selection_path=root / '.local-data/sdk-runtimes/default.json')
    registry._await_update = lambda value: SDKManager._await_update(registry, value)
    return registry


def assert_base(root, plan, boot, *, owner=None):
    data = root / '.local-data'
    if read(data / 'startup-api-current.json') != plan['base'] or read(data / 'site-builds/current.json') != plan['base_site']:
        raise ValueError('maintenance_running_combination_changed')
    if boot['control'].activity(data) or boot['jobs_pending'](root, owner):
        raise ValueError('maintenance_activity_or_cleanup_pending')
    if (data / 'startup/pending-switch.json').exists():
        raise ValueError('maintenance_switch_pending')


def protected(root):
    paths = {root / '.env', root / '.local-data/site-builds/current.json'}
    paths.update((root / 'config').rglob('*'))
    paths.update((root / '.local-data/sdk-runtimes').glob('*.json'))
    paths.discard(root / '.local-data/sdk-runtimes/authentication.json')
    for path in (root / 'agents').rglob('agent.json'):
        paths.update((path, path.parent / 'publication.json'))
    result = {str(path): sha(path) for path in sorted(paths) if path.is_file()}
    with sqlite3.connect((root / '.local-data/platform.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
        db.execute('BEGIN')
        for table in ('agent_acceptance_campaigns', 'agent_acceptance_cases', 'agent_acceptance_events',
                      'agent_validation_attempts', 'agent_published_identities', 'free_query_history_settings',
                      'integration_bindings', 'integration_connections'):
            rows = sorted(json.dumps(row, ensure_ascii=False, default=str) for row in db.execute(f'SELECT * FROM {table}'))
            result['sqlite:' + table] = hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    account = read(root / '.local-data/sdk-runtimes/authentication.json')['accounts'].get('codex')
    result['codex_authentication'] = hashlib.sha256(json.dumps(account, sort_keys=True).encode()).hexdigest()
    return result


def assert_auth_source(root, archive):
    from sap_business_agents_platform.workbuddy_auth_context import source_signature
    if source_signature(root) != source_signature(archive / 'source'):
        raise ValueError('maintenance_authentication_source_changed')


def assert_offline_tests(area, plan):
    proof = read(area / 'offline-proof.json')
    report = area / 'frozen-tests.xml'
    if (proof.get('source_digest') != plan['target']['source_digest'] or proof.get('exit_code') != 0
            or proof.get('report_sha256') != sha(report)):
        raise ValueError('maintenance_offline_tests_not_confirmed')
    cases = ET.parse(report).findall('.//testcase')
    required = {'test_workbuddy_worker_refresh_prepare', 'test_workbuddy_worker_refresh_verification',
        'test_workbuddy_worker_activation', 'test_workbuddy_worker_refresh_controller',
        'test_workbuddy_worker_refresh_activation', 'test_workbuddy_command_line_transport',
        'test_workbuddy_isolation', 'test_workbuddy_three_layers'}
    if (not required <= {c.get('classname', '').split('.')[-1] for c in cases}
            or any(any(c.find(tag) is not None for tag in ('failure', 'error', 'skipped')) for c in cases)):
        raise ValueError('maintenance_offline_tests_not_confirmed')


def capture(root, area, plan, archive, boot):
    from sap_business_agents_platform.workbuddy_online_update import UpdateBackend
    from sap_business_agents_platform.workbuddy_sdk_update import source_binding
    assert_base(root, plan, boot)
    registry = registry_for(root)
    backend = UpdateBackend(registry, {'operation_id': plan['operation_id']})
    value = {'backend': {name: copy.deepcopy(getattr(backend, name)) for name in (
        'old_account', 'old_state', 'old_snapshot', 'old_certificates', 'old_operations', 'old_certificate', 'old_check')},
        'source_binding': source_binding(backend.old_state), 'protected': protected(root),
        'authentication_sha256': sha(registry.authentication_service.path),
        'worker_state_sha256': sha(registry.workbuddy.environment.state_path)}
    path = area / 'source-anchor.json'
    if path.exists():
        if read(path) != value: raise ValueError('maintenance_anchor_changed')
    else: boot['control'].atomic(path, value)
    print(json.dumps({'phase': 'source_captured', 'source': plan['base']['source_digest'],
        'model': backend.old_state['default_model_id'], 'environment': backend.old_state['environment_digest']}), flush=True)


async def prepare_and_verify(root, area, plan, archive, boot):
    path = root / '.local-data/sdk-update-jobs/workbuddy' / (plan['operation_id'] + '.owner.lock')
    with boot['control'].file_lock(path):
        return await _prepare_and_verify(root, area, plan, archive, boot)


async def _prepare_and_verify(root, area, plan, archive, boot):
    from sap_business_agents_platform.workbuddy_sdk_update import WorkBuddyPackageUpdate, source_binding
    from sap_business_agents_platform.workbuddy_online_update import UpdateBackend
    from sap_business_agents_platform.workbuddy_environment import digest
    from sap_business_agents_platform.workbuddy_job import process_identity
    control = boot['control']
    assert_base(root, plan, boot)
    assert_auth_source(root, archive)
    anchor = read(area / 'source-anchor.json')
    registry = registry_for(root)
    env = registry.workbuddy.environment
    if env.state() != anchor['backend']['old_state'] or sha(registry.authentication_service.path) != anchor['authentication_sha256']:
        raise ValueError('maintenance_source_binding_changed')
    record_path = root / '.local-data/sdk-update-jobs/workbuddy' / (plan['operation_id'] + '.json')
    if record_path.exists():
        raise ValueError('maintenance_operation_already_recorded_no_retry')
    record = {'version': 1, 'operation_id': plan['operation_id'], 'request_id': plan['request_id'],
        'maintenance_kind': 'worker_refresh', 'status': 'running', 'phase': 'preparing',
        'source_binding': anchor['source_binding'], 'target_source_digest': plan['target']['source_digest'],
        'source_environment_digest': anchor['source_binding']['environment_digest'],
        'started_at': time.time(), 'deadline_at': time.time() + 3600,
        'auth_submitted': False, 'model_submitted': False, 'cleanup_complete': True,
        'owner_pid': os.getpid(), 'owner_identity': process_identity(os.getpid())}
    def emit(**change):
        record.update(change)
        control.atomic(record_path, record)
        print(json.dumps({k: record[k] for k in ('phase', 'status', 'auth_submitted', 'model_submitted', 'cleanup_complete')}, ensure_ascii=True), flush=True)
    emit()
    def fence():
        assert_auth_source(root, archive)
        if source_binding(env.state()) != anchor['source_binding'] or protected(root) != anchor['protected']:
            raise ValueError('maintenance_source_binding_changed')
        if sha(registry.authentication_service.path) != anchor['authentication_sha256']:
            raise ValueError('maintenance_account_changed')
    def claim(kind):
        fence()
        if not marker.exists() or read(marker) != marker_owner:
            raise ValueError('maintenance_barrier_changed')
        with control.file_lock(record_path.with_suffix('.lock')):
            actual = read(record_path)
            if actual != record or actual[kind + '_submitted']:
                raise ValueError('maintenance_probe_allowance_consumed')
            emit(**{kind + '_submitted': True})
    backend = UpdateBackend(registry, record, anchor=anchor)
    marker = root / '.local-data/startup-maintenance.json'
    marker_owner = {'pid': os.getpid(), 'operation': plan['operation_id'], 'kind': 'worker_refresh_verification'}
    try:
        inputs = env.state()['installation']
        if sha(inputs['python']) != inputs['python_sha256']:
            raise ValueError('maintenance_bootstrap_changed')
        updater = WorkBuddyPackageUpdate(root / '.local-data/sdk-update-cache/workbuddy', repository=root,
            python=inputs['python'], worker=archive / 'source/src/sap_business_agents_platform/workbuddy_worker.py')
        # Exact, already verified cache only. No software-source lookup/download.
        bundle = read(updater._cache(plan['sdk_version']) / 'verified.json')
        bundle['directory'] = str(updater._cache(plan['sdk_version']))
        updater._verify_files(Path(bundle['directory']), bundle)
        refresh = updater.worker_refresh_binding(plan['target']['source_digest'], anchor['source_binding'], bundle)
        receipt = await registry._await_update(asyncio.to_thread(updater.prepare_candidate, bundle, anchor['source_binding'], emit,
            operation_id=plan['operation_id'], worker_refresh=refresh))
        control.atomic(area / 'candidate-receipt.json', receipt)
        fence()
        if (receipt['sdk_version'], receipt['cli_version']) != (plan['sdk_version'], plan['cli_version']):
            raise ValueError('maintenance_version_changed')
        # Block concurrent auth watchers/dispatch during the one authorized
        # official check and memory-only model check. No business task is killed.
        with control.mcp_maintenance(root, activity_root=root / '.local-data', timeout=60), \
             control.file_lock(root / '.local-data/deployment.lock'), \
             control.file_lock(root / '.local-data/startup-admission.lock'):
            assert_base(root, plan, boot)
            boot['assert_writers'](root, [plan['base']['listener_identity']['ProcessId'], plan['base_site']['pid']])
            if marker.exists(): raise ValueError('maintenance_barrier_already_present')
            control.atomic(marker, marker_owner)
            try:
                # An already queued automatic check must settle before allowance.
                assert_base(root, plan, boot)
                fence()
                audit = await backend.verify(receipt, emit, lambda: claim('model'), claim_auth=lambda: claim('auth'))
                fence()
                target_audit = {
                    'certificate': audit.certificate, 'check': audit.model_check, 'snapshot': audit.snapshot,
                    'account': backend.session.authentication._account('workbuddy'),
                    'candidate_state': backend.session.environment.state(),
                    'receipt_sha256': sha(area / 'candidate-receipt.json'), 'source_anchor_sha256': sha(area / 'source-anchor.json'),
                    'target_source_digest': plan['target']['source_digest']}
                await backend.close()
                if not backend.cleanup_complete(): raise ValueError('maintenance_cleanup_unconfirmed')
                if not marker.exists() or read(marker) != marker_owner:
                    raise ValueError('maintenance_barrier_changed')
                control.atomic(area / 'target-audit.json', target_audit)
                emit(status='needs_review', phase='ready_for_paired_activation', cleanup_complete=True)
            finally:
                await backend.close()
                if backend.cleanup_complete() and marker.exists() and read(marker) == marker_owner:
                    marker.unlink()
    except BaseException as exc:
        await backend.close()
        emit(status='failed' if backend.cleanup_complete() else 'cleanup_pending',
             error={'code': getattr(exc, 'code', str(exc) if isinstance(exc, ValueError) else type(exc).__name__), 'phase': record['phase']},
             cleanup_complete=backend.cleanup_complete())
        raise
    finally:
        await registry.authentication_service.close()
        await registry.workbuddy.supervisor.close()


def restore(root, area, plan, archive, boot):
    """Restore original execution/account facts, not a qualification ledger.

    Original observations are retained verbatim: an external cache change
    remains check_required. This phase must never perform a second auth check.
    """
    from sap_business_agents_platform.workbuddy_manager import WorkBuddyManager
    from sap_business_agents_platform.workbuddy_environment import digest
    from sap_business_agents_platform.workbuddy_sdk_update import source_binding
    from sap_business_agents_platform import workbuddy_integration as integration
    anchor, reviewed = read(area / 'source-anchor.json'), read(area / 'target-audit.json')
    pending = read(root / '.local-data/startup/pending-switch.json')
    marker = read(root / '.local-data/startup-maintenance.json')
    owner = pending['owner_pid']
    if (marker['pid'] != owner or pending.get('operation_id') != plan['operation_id']
            or pending.get('phase') not in {'starting', 'health', 'committed'}
            or pending.get('previous', {}).get('source_digest') != plan['base']['source_digest']
            or pending.get('target', {}).get('source_digest') != plan['target']['source_digest']
            or pending.get('previous', {}).get('archive') != plan['base']['archive']
            or pending.get('target', {}).get('archive') != plan['target']['archive']):
        raise ValueError('maintenance_restore_owner_unconfirmed')
    if not boot['listener_belongs_to'](os.getpid(), boot['identity'](owner, root), root):
        raise ValueError('maintenance_restore_owner_unconfirmed')
    if (reviewed['source_anchor_sha256'] != sha(area / 'source-anchor.json')
            or reviewed['receipt_sha256'] != sha(area / 'candidate-receipt.json')
            or reviewed['target_source_digest'] != plan['target']['source_digest']):
        raise ValueError('maintenance_target_audit_changed')
    if boot['port_open'](plan['base']['api_port']):
        raise ValueError('maintenance_restore_api_not_stopped')
    old = anchor['backend']['old_state']
    manager = WorkBuddyManager(root)
    env = manager.environment
    current = env.state()
    allowed = {old['environment_digest'], reviewed['candidate_state']['environment_digest']}
    if current['environment_digest'] not in allowed or protected(root) != anchor['protected']:
        raise ValueError('maintenance_restore_binding_changed')
    expected_binding = {**anchor['source_binding'], 'environment_digest': current['environment_digest']}
    if source_binding(current) != expected_binding:
        raise ValueError('maintenance_restore_binding_changed')
    release = env.release(old['environment_digest'])
    for certificate in anchor['backend']['old_certificates']:
        if integration.audit(env, release, certificate['evidence']) != certificate:
            raise ValueError('maintenance_restore_evidence_invalid')
    check = anchor['backend']['old_check']
    from sap_business_agents_platform.workbuddy_sdk_target_audit import target_model_origin
    if not target_model_origin(env, check, old['default_model_id']):
        raise ValueError('maintenance_restore_model_origin_invalid')
    path = root / '.local-data/sdk-runtimes/authentication.json'
    value = read(path)
    if value['accounts']['workbuddy'] not in (reviewed['account'], anchor['backend']['old_account']):
        raise ValueError('maintenance_restore_account_changed')
    def change(state):
        if state != current: raise ValueError('maintenance_restore_binding_changed')
        state.setdefault('model_check_history', []).append(copy.deepcopy(state['models'][old['default_model_id']]))
        state['models'][old['default_model_id']] = copy.deepcopy(check)
        state.setdefault('environment_switch_history', []).append({'from': state['environment_digest'],
            'to': old['environment_digest'], 'operation_id': plan['operation_id'], 'kind': 'worker_refresh_rollback'})
        for key in ('environment_digest', 'authentication_environment', 'authenticated', 'authentication_revision',
                    'authentication_identity_digest', 'authentication_site'):
            if key in old: state[key] = copy.deepcopy(old[key])
            else: state.pop(key, None)
    if current['environment_digest'] != old['environment_digest']: env.mutate(change)
    value['accounts']['workbuddy'] = copy.deepcopy(anchor['backend']['old_account'])
    boot['control'].atomic(path, value)
    boot['control'].atomic(area / 'worker-rollback.json', {'restored': True, 'model_calls': 0, 'auth_calls': 0,
        'environment': old['environment_digest'], 'historical_records_preserved': True})


def activate(root, area, plan, archive, boot):
    from sap_business_agents_platform.workbuddy_manager import WorkBuddyManager
    from sap_business_agents_platform.runtime_authentication import RuntimeAuthenticationService
    from sap_business_agents_platform.runtime_authentication_adapters import OfficialAuthenticationAdapter
    from sap_business_agents_platform.workbuddy_sdk_target_audit import TargetAdmissionAudit
    from sap_business_agents_platform.workbuddy_sdk_update import activate_candidate, source_binding
    from sap_business_agents_platform.workbuddy_worker_activation import paired_worker_activation
    from sap_business_agents_platform.workbuddy_environment import digest
    from sap_business_agents_platform import workbuddy_integration as integration
    control = boot['control']
    record_path = root / '.local-data/sdk-update-jobs/workbuddy' / (plan['operation_id'] + '.json')
    record = read(record_path)
    if (record.get('phase') != 'ready_for_paired_activation' or record.get('status') != 'needs_review'
            or record.get('cleanup_complete') is not True or record.get('auth_submitted') is not True
            or record.get('model_submitted') is not True):
        raise ValueError('maintenance_verification_not_complete')
    assert_base(root, plan, boot)
    assert_auth_source(root, archive)
    anchor, reviewed, receipt = (read(area / name) for name in ('source-anchor.json', 'target-audit.json', 'candidate-receipt.json'))
    if (reviewed['source_anchor_sha256'] != sha(area / 'source-anchor.json')
            or reviewed['receipt_sha256'] != sha(area / 'candidate-receipt.json')
            or reviewed['target_source_digest'] != plan['target']['source_digest']):
        raise ValueError('maintenance_target_audit_changed')
    registry = registry_for(root)
    env = registry.workbuddy.environment
    candidate = WorkBuddyManager(root / '.local-data/sdk-update-jobs/workbuddy' / plan['operation_id'] / 'candidate')
    candidate.environment.release = lambda key=None: env.release(key or receipt['environment_digest'])
    adapter = OfficialAuthenticationAdapter(root, 'workbuddy', candidate)
    auth = RuntimeAuthenticationService(root / '.local-data/sdk-update-jobs/workbuddy' / plan['operation_id'] / 'candidate/authentication', {'workbuddy': adapter})
    # The same candidate job, observation and account; never reconstruct probes.
    if candidate.environment.state() != reviewed['candidate_state'] or auth._account('workbuddy') != reviewed['account']:
        raise ValueError('maintenance_candidate_binding_changed')
    audit = TargetAdmissionAudit(auth, reviewed['certificate'], reviewed['check'], reviewed['snapshot'])
    def idle():
        if control.activity(root / '.local-data') or boot['jobs_pending'](root, plan['operation_id']):
            raise ValueError('maintenance_activity_or_cleanup_pending')
        if registry.workbuddy.supervisor.pending() or candidate.supervisor.pending():
            raise ValueError('maintenance_cleanup_pending')
    def fence():
        assert_auth_source(root, archive)
        if protected(root) != anchor['protected']:
            raise ValueError('maintenance_protected_state_changed')
    def stopped(_root, _archive):
        idle()
        if boot['port_open'](plan['base']['api_port']) or plan['base']['api_port'] in boot['listeners']():
            raise ValueError('maintenance_api_not_stopped')
        boot['assert_writers'](root, [plan['base_site']['pid']])
    def clearance():
        idle()
        boot['assert_writers'](root, [plan['base_site']['pid']])
        import subprocess
        inventory = subprocess.check_output(['powershell.exe', '-NoProfile', '-Command',
            'Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,CreationDate,Name | ConvertTo-Json -Compress'], text=True)
        return {'all_writers_checked': True, 'old_writers': [], 'active_jobs': [], 'cleanup_pending': [],
            'state_digest': digest(env.state()), 'process_inventory_digest': digest(inventory), 'checked_at': time.time()}
    def preview(_root, _archive, _original):
        idle(); fence()
        if source_binding(env.state()) != anchor['source_binding'] or sha(registry.authentication_service.path) != anchor['authentication_sha256']:
            raise ValueError('maintenance_source_binding_changed')
        result = audit(env.release(receipt['environment_digest']), env.state())
        if integration.audit(env, env.release(receipt['environment_digest']), result['certificate']['evidence']) != result['certificate']:
            raise ValueError('maintenance_candidate_evidence_changed')
    def commit(_root, _archive, _original):
        preview(_root, _archive, _original)
        activate_candidate(env, receipt, verify_target=audit, clearance=clearance)
        value = read(registry.authentication_service.path)
        if sha(registry.authentication_service.path) != anchor['authentication_sha256']:
            raise ValueError('maintenance_account_changed')
        value['accounts']['workbuddy'] = copy.deepcopy(reviewed['account'])
        control.atomic(registry.authentication_service.path, value)
    def rollback(_root, _archive, _original):
        subprocess.run([sys.executable, '-I', '-B', str(Path(__file__)), '--plan', str(area / 'plan.json'), 'restore'],
            check=True, timeout=120, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    def health(_root, _archive):
        fence(); idle()
        if env.state()['environment_digest'] != receipt['environment_digest']:
            raise ValueError('maintenance_target_not_active')
        audit(env.release(), env.state())
        value = boot['request'](f"http://127.0.0.1:{plan['base']['api_port']}/api/health", timeout=8)
        if not boot['valid_binding'](value, plan['target']['source_digest']):
            raise ValueError('maintenance_api_binding_invalid')
    handoff = {'base': plan['base'], 'base_site': plan['base_site'], 'target': plan['target'],
        'tested_source_digest': plan['target']['source_digest']}
    control.atomic(area / 'handoff.json', handoff)
    args = argparse.Namespace(root=root, port=plan['base']['api_port'], site_port=plan['base']['site_port'],
        timeout=120, no_browser=True, restart=False, rebuild=False, dev=False, reuse_only=False, site_only=False,
        target_record=area / 'handoff.json', operation=plan['operation_id'])
    paired = root / '.local-data/sdk-update-jobs/workbuddy' / plan['operation_id'] / 'paired-activation.json'
    with paired_worker_activation(boot, root=root, source_archive=Path(plan['base']['archive']), target_archive=archive,
            source_digest=plan['base']['source_digest'], target_digest=plan['target']['source_digest'],
            operation_id=plan['operation_id'], journal_path=paired, preview=preview, commit=commit,
            restore=rollback, verify_stopped=stopped, target_health=health):
        result = boot['activate_code'](args)
    control.atomic(area / 'activation.json', result)
    record_path = root / '.local-data/sdk-update-jobs/workbuddy' / (plan['operation_id'] + '.json')
    record = read(record_path)
    record.update(status='completed', phase='completed', activated=True, cleanup_complete=True,
                  observed_versions={'sdk': receipt['sdk_version'], 'cli': receipt['cli_version']})
    control.atomic(record_path, record)
    print(json.dumps({'phase': 'activated', 'api_source': plan['target']['source_digest'],
        'worker_environment': receipt['environment_digest'], 'frontend_unchanged': True}), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('phase', choices=['capture', 'verify', 'activate', 'restore'])
    args = parser.parse_args()
    root, area, plan, archive, boot = load(args.plan, args.phase)
    if args.phase in {'verify', 'activate'}: assert_offline_tests(area, plan)
    if args.phase == 'capture': capture(root, area, plan, archive, boot)
    elif args.phase == 'verify': asyncio.run(prepare_and_verify(root, area, plan, archive, boot))
    elif args.phase == 'activate': activate(root, area, plan, archive, boot)
    else: restore(root, area, plan, archive, boot)


if __name__ == '__main__':
    main()
