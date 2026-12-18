"""Close only a demonstrably unstarted legacy update; never cancel a process."""
import json
import os
from pathlib import Path
import re
import runpy

from . import runtime_environment as environments
from .sdk_update import failure
from .startup_control import atomic, digest, file_lock, sha


def preinstall_block(record):
    return (record.get('status')=='needs_review' and record.get('phase')=='awaiting_review'
            and record.get('error')=={'code':'sdk_target_evidence_required','phase':'preparing'}
            and record.get('cleanup_complete') is True and not any(record.get(k) is not None for k in
                ('target','outcome','candidate_environment_digest','observed_versions','switch_intent',
                 'downloaded_bytes','filename','process_id','process_identity','verification_attempt')))


def keep_current(root, operation, target, request_id, *, expected_original=None, before_close=None):
    from datetime import datetime, timezone
    root=Path(root).resolve()
    data=root/'.local-data'; directory=data/'sdk-update-jobs/codex'
    def need(ok):
        if not ok:raise failure('sdk_update_closure_unconfirmed','recovery')
    need(re.fullmatch(r'update_[a-f0-9]{32}',operation) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}',request_id or ''))
    boot=runpy.run_path(str(Path(__file__).resolve().parents[2]/'scripts/service-startup.py'))
    ctl=boot['control']
    hook=Path(__file__).resolve().parents[2]/'scripts/refresh-workbuddy-worker.py'
    if hook.is_file():
        # Same positive identity checks as the existing maintenance launcher.
        runpy.run_path(str(hook))['constrain_mcp_participants'](boot)
    activity=boot['settings_for'](root).data_root
    with ctl.mcp_maintenance(root,activity_root=activity,timeout=30), file_lock(activity/'deployment.lock'), \
            file_lock(activity/'startup-admission.lock',wait=10), file_lock(directory/'operation.lock'):
        path=directory/(operation+'.json')
        need(path.resolve()==path and path.is_file() and json.loads((directory/'current.json').read_bytes())['operation_id']==operation)
        record=json.loads(path.read_bytes())
        need(operation==record['operation_id']=='update_'+digest(record['request_id'])[:32] and
             target==record['target_version'] and record.get('request_fingerprint')==digest({'sdk_id':'codex-python-sdk','target_version':target})
             and (expected_original is None or expected_original==record['request_id']))
        if record.get('outcome')=='not_installed' and record.get('closure_request_id')==request_id:return record
        need(preinstall_block(record) and not os.path.lexists(directory/operation)
             and not os.path.lexists(data/'api-environments'/operation)
             and not os.path.lexists(data/'startup/pending-switch.json') and not os.path.lexists(data/'startup-maintenance.json'))
        need(not ctl.activity(activity) and not ctl.has_startup_dispatch_work(activity/'platform.sqlite3') and not boot['jobs_pending'](root))
        active,site,_=boot['active_records'](root)
        env=active['environment']
        need(record['base']['environment']==env and record['before_version']==env['packages']['openai-codex'])
        environments.verify(env,deep=True)
        ports=boot['listeners'](); api_port=active['api_port']; site_port=active['site_port']
        health=boot['request'](f'http://127.0.0.1:{api_port}/api/health')
        need(boot['valid_health'](health) and boot['valid_binding'](health,active['source_digest'])
             and health['startup_binding'].get('environment_digest')==env['digest']
             and health['startup_binding'].get('pid')==ports.get(api_port)
             and boot['identity'](ports[api_port],root)==active.get('listener_identity')
             and site['pid']==ports.get(site_port)
             and boot['request'](f'http://127.0.0.1:{site_port}/sapba-build.json')['fingerprint']==site['fingerprint'])
        boot['assert_writers'](root,[ports[api_port],ports[site_port]])
        if before_close is not None:before_close()
        # Archive the exact original bytes before terminalizing. Safe to resume
        # after losing the process between backup and atomic replacement.
        original=path.read_bytes(); backup=directory/(operation+'.pre-closure.json')
        if not backup.exists():
            with backup.open('xb') as stream:
                stream.write(original);stream.flush();os.fsync(stream.fileno())
        need(backup.read_bytes()==original and json.loads(original)==record)
        record.update(status='failed',phase='preparing',outcome='not_installed',closure_request_id=request_id,
                      original_receipt_sha256=sha(backup),updated_at=datetime.now(timezone.utc).isoformat())
        atomic(path,record)
        return record
