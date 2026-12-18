"""Isolated API archives only. Never address local production services or SAP."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from tests.test_startup_versioning import launcher

retention = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/release_retention.py'))
ctl = launcher.control


def load(path):
    return json.loads(path.read_bytes())


@pytest.fixture
def store(tmp_path):
    data = tmp_path / '.local-data'
    releases = data / 'startup-releases'
    attempt = data / 'startup/test'
    attempt.mkdir(parents=True)

    def create(text):
        content = text.encode()
        value = {'files': {'scripts/tool.py': hashlib.sha256(content).hexdigest()}, 'dependencies': {}}
        key = ctl.digest(value)
        folder = releases / key
        (folder / 'source/scripts').mkdir(parents=True)
        (folder / 'source/scripts/tool.py').write_bytes(content)
        ctl.atomic(folder / 'manifest.json', {**value, 'digest': key})
        return dict(source_digest=key, archive=str(folder))

    new, old, unused = map(create, ('new', 'old', 'unused'))
    ctl.atomic(data / 'startup-api-current.json', new)
    ctl.atomic(data / 'startup-api-previous.json', old)
    with closing(sqlite3.connect(data / 'platform.sqlite3')) as db:
        db.execute('CREATE TABLE runs (platform_source_digest TEXT, status TEXT)')
        db.execute('CREATE TABLE work_assistant_turns (payload_json TEXT, status TEXT)')
        db.commit()

    def clean(idle=lambda: None):
        retention['retire'](tmp_path, attempt, new, old, {}, ctl, launcher.verify_archive, idle)
        return load(attempt / 'retention.json')

    return SimpleNamespace(**locals())


def test_only_unreferenced_releases_retire_with_verifiable_local_backup(store):
    other = store.create('other')
    before = {k: (store.data / k).read_bytes() for k in ('startup-api-current.json', 'startup-api-previous.json')}
    extra = store.releases / ('d' * 64 + '.tmp')
    extra.mkdir()
    report = store.clean()
    assert report['status'] == 'completed'
    assert set(report['removed']) == {store.unused['source_digest'], other['source_digest']}
    assert report['released_bytes'] > 0 and extra.is_dir()
    assert all((store.data / name).read_bytes() == raw for name, raw in before.items())
    for r in (store.new, store.old):
        folder = Path(r['archive'])
        launcher.verify_archive(folder, load(folder / 'manifest.json'))
    with ZipFile(store.attempt / 'releases.zip') as backup:
        for key in report['removed']:
            assert not (store.releases / key).exists()
            manifest = json.loads(backup.read(key + '/manifest.json'))
            assert manifest['digest'] == key
            for sha in manifest['files'].values():
                assert hashlib.sha256(backup.read('objects/' + sha)).hexdigest() == sha


@pytest.mark.parametrize('reference', [
    'runs', 'work_assistant_turns', 'startup/verified-update.json', 'sdk-update-jobs/codex/update.json',
    'sdk-update-jobs/workbuddy/job/paired-activation.json', 'runtimes/workbuddy/state.json',
    'work-assistant/session/engineering-base.json', 'staging/rollout/handoff.json', 'archive-store',
    'work-assistant-native.json', 'site-builds/previous.json'])
def test_references_survive(store, reference):
    key = store.unused['source_digest']
    if reference == 'archive-store':
        directory = store.data / reference
        directory.mkdir()
        with closing(sqlite3.connect(directory / 'index.sqlite3')) as db:
            db.execute('create table files(path text)')
            db.execute('insert into files values (?)', ('.local-data/startup-releases/' + key + '/manifest.json',))
            db.commit()
    elif reference in ('runs', 'work_assistant_turns'):
        with closing(sqlite3.connect(store.data / 'platform.sqlite3')) as db:
            db.execute('INSERT INTO ' + reference + ' VALUES (?, ?)', (key if reference == 'runs' else json.dumps(store.unused), 'completed'))
            db.commit()
    else:
        ctl.atomic(store.data / reference, {'nested': [store.unused['archive']]})
    report = store.clean()
    assert key in report['keep'] and report['removed'] == []
    assert Path(store.unused['archive']).is_dir()


@pytest.mark.parametrize('case', ['changed', 'unknown', 'empty_dir', 'hardlink', 'missing', 'invalid', 'incomplete'])
def test_unsafe_or_partial_directories_are_not_deleted(store, case):
    p = Path(store.unused['archive'])
    source = p / 'source/scripts/tool.py'
    if case == 'changed':
        source.write_text('tampered')
    elif case == 'unknown':
        (p / 'extra').write_text('do not remove')
    elif case == 'empty_dir':
        (p / 'empty').mkdir()
    elif case == 'hardlink':
        os.link(source, store.data / 'external')
    elif case == 'missing':
        source.unlink()
    elif case == 'invalid':
        (p / 'manifest.json').write_text('{')
    elif case == 'incomplete':
        (p / 'manifest.json').unlink()
    assert not store.clean()['removed']
    assert p.is_dir()


@pytest.mark.parametrize('case', ['ref', 'pointer', 'activity', 'archive', 'backup'])
def test_second_check_before_retirement(store, case):
    def inject():
        if case == 'ref':
            ctl.atomic(store.data / 'startup/pending-target.json', store.unused)
        elif case == 'pointer':
            ctl.atomic(store.data / 'startup-api-previous.json', store.unused)
        elif case == 'activity':
            raise RuntimeError('busy')
        elif case == 'archive':
            (Path(store.unused['archive']) / 'source/scripts/tool.py').write_text('new')
        elif case == 'backup':
            (store.attempt / 'releases.zip').write_bytes(b'corrupt')
    if case == 'ref':
        report = store.clean(inject)
        assert store.unused['source_digest'] in report['skipped']
    else:
        with pytest.raises((RuntimeError, ValueError, ctl.StartupBlocked)):
            store.clean(inject)
    assert Path(store.unused['archive']).is_dir()


@pytest.mark.parametrize('cause', ['backup', 'corrupt_state', 'missing_database', 'locked'])
def test_uncertain_maintenance_leaves_original(store, cause):
    if cause == 'backup':
        (store.attempt / 'releases.zip').touch()
    elif cause == 'corrupt_state':
        (store.data / 'startup/verified-update.json').write_text('{')
    elif cause == 'missing_database':
        (store.data / 'platform.sqlite3').unlink()
    if cause == 'locked':
        with ctl.file_lock(store.data / 'deployment.lock'), pytest.raises(ctl.StartupBlocked):
            store.clean()
    else:
        with pytest.raises((OSError, ValueError)):
            store.clean()
    assert Path(store.unused['archive']).exists()


@pytest.mark.parametrize('mode', ['committed', 'busy', 'failed', 'reused', 'same_source', 'changed_module'])
def test_explicit_activation_hook_is_post_commit_only(store, monkeypatch, mode):
    root = store.tmp_path
    name = 'scripts/release_retention.py'
    new, old = store.new, store.old
    folder = Path(new['archive'])
    code = (Path(__file__).resolve().parents[1] / name).read_bytes()
    module = folder / 'source' / name
    module.write_bytes(code)
    manifest = load(folder / 'manifest.json')
    manifest.pop('digest')
    manifest['files'][name] = hashlib.sha256(code).hexdigest()
    key = ctl.digest(manifest)
    manifest['digest'] = key
    ctl.atomic(folder / 'manifest.json', manifest)
    destination = store.releases / key
    assert folder.resolve().parent == destination.resolve().parent == store.releases
    folder.rename(destination)
    new.update(archive=str(destination), source_digest=key)
    module = destination / 'source' / name
    if mode == 'changed_module':
        module.write_bytes(b'raise SystemExit(2)')
    new['environment'] = old['environment'] = {'digest': 'test'}
    ctl.atomic(store.data / 'startup-api-current.json', new)
    ctl.atomic(store.data / 'startup-api-previous.json', old)
    site = {'fingerprint': 'f' * 64, 'dist_path': str(store.data / 'site-builds' / ('f' * 64) / 'dist')}
    args = SimpleNamespace(root=root, attempt=store.attempt, target_record=store.data / 'test-operation.json')
    target = old if mode == 'same_source' else new
    ctl.atomic(args.target_record, dict(base=old, target=target, tested_source_digest=target['source_digest']))
    active = [old]
    monkeypatch.setattr(launcher, 'active_records', lambda *_: (active[0], site, manifest))
    monkeypatch.setattr(launcher, 'jobs_pending', lambda *_: mode == 'busy')
    monkeypatch.setattr(launcher, 'check_retention_idle', lambda *_: None)

    def switch(_):
        assert Path(store.unused['archive']).is_dir()
        if mode == 'failed':
            raise RuntimeError('not committed')
        active[0] = target
        return dict(status='completed', api_reused=mode == 'reused', source_digest=target['source_digest'],
                    site_fingerprint=site['fingerprint'])

    monkeypatch.setattr(launcher, 'ensure', switch)
    if mode == 'failed':
        with pytest.raises(RuntimeError, match='not committed'):
            launcher.activate_code(args)
    else:
        assert launcher.activate_code(args)['status'] == 'completed'
    assert Path(store.unused['archive']).exists() == (mode != 'committed')
