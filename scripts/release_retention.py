"""Retention of immutable API releases, only after an explicit successful switch.

No wildcard deletes. A digest is eligible only when unreferenced, verified and
recoverable. Partial archives belong to the separate historical archive store.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from contextlib import closing
from zipfile import ZipFile, ZIP_DEFLATED


_KEY = re.compile(r'[0-9a-f]{64}')
_DIGEST = re.compile(rb'[a-fA-F0-9]{64}')


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def plain(path, *, folder=False):
    info = path.lstat()
    check(not (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
          and (stat.S_ISDIR(info.st_mode) if folder else stat.S_ISREG(info.st_mode)),
          'retention_link_or_special_file')
    return info


def child(parent, name):
    path = parent / name
    check(path.parent == parent and path.resolve(strict=True) == path, 'retention_path_changed')
    plain(path, folder=True)
    return path


def state_files(data):
    # Deployment inputs, not historical startup/<attempt>/result.json receipts.
    for spec in ('*.json', 'startup/*.json', 'site-builds/*.json',
                 'site-builds/*/publication-source.json', 'api-environments/*/*.json',
                 'sdk-update-jobs/**/*.json', 'sdk-runtimes/**/*.json',
                 'runtimes/workbuddy/*.json', 'runtimes/workbuddy/jobs/*.json',
                 'runtimes/workbuddy/releases/*/*.json', 'work-assistant/**/*.json',
                 'work-assistant-browser/*/*.json', '*/handoff*.json', '*/*/handoff*.json'):
        yield from data.glob(spec)
    for directory in ('config', '.prototype'):
        yield from (data.parent / directory).rglob('*.json')


def references(data, keys):
    """A hit is protective, even if the SDK job or the original run finished."""
    pins = {}

    def scan(raw, kind):
        for match in _DIGEST.finditer(raw):
            key = match[0].decode('ascii').lower()
            if key in keys:
                pins.setdefault(key, set()).add(kind)

    for path in set(state_files(data)):
        check(path.resolve(strict=True) == path, 'retention_reference_redirected')
        plain(path)
        raw = path.read_bytes()
        state = json.loads(raw)
        scan(raw, path.relative_to(data.parent).parts[1] if data in path.parents else 'configuration')
        if path == data / 'sdk-runtimes/authentication.json':
            for operation in state['operations'].values():
                check(operation['status'] in {'completed', 'failed', 'expired', 'cancelled'}
                      and operation.get('cleanup_complete') is not False, 'retention_auth_busy')

    for path in (data / 'platform.sqlite3', data / 'archive-store/index.sqlite3'):
        if path.name == 'index.sqlite3' and not path.exists():
            continue
        check(path.resolve(strict=True) == path, 'retention_database_redirected')
        plain(path)
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            db.text_factory = bytes
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            if path.name == 'index.sqlite3':
                for name, in db.execute("SELECT path FROM files WHERE path LIKE '%startup-releases%'"):
                    scan(name, 'archive-store')
                continue
            tables = [row[0].decode() for row in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            check('runs' in tables, 'retention_run_history_missing')
            for table in tables:
                for row in db.execute('SELECT * FROM "' + table.replace('"', '""') + '"'):
                    for value in row:
                        if isinstance(value, bytes) and len(value) >= 64:
                            scan(value, 'database')
    return {k: sorted(v) for k, v in pins.items()}


def pair(data, current, previous):
    releases = child(data, 'startup-releases')
    check(current != previous, 'retention_no_version_change')
    for role, key in (('current', current), ('previous', previous)):
        path = data / ('startup-api-' + role + '.json')
        plain(path)
        record = json.loads(path.read_bytes())
        check(_KEY.fullmatch(key) and key == record['source_digest']
              and Path(record['archive']) == child(releases, key), 'retention_binding_changed')
    return releases


def inventory(folder, verify):
    """Require exactly the manifest and the listed regular files; no extra dirs."""
    source = child(folder, 'source')
    manifest = folder / 'manifest.json'
    plain(manifest)
    raw = manifest.read_bytes()
    value = json.loads(raw)
    check(value['digest'] == folder.name and value['files'], 'retention_manifest_unbound')
    files = {}
    dirs = []
    def visit(path):
        for entry in path.iterdir():
            if entry.is_dir():
                plain(entry, folder=True)
                visit(entry)
            else:
                info = plain(entry)
                check(info.st_nlink == 1, 'retention_shared_file')
                files[entry.relative_to(folder).as_posix()] = info.st_size
        if path != folder:
            dirs.append(path)
    visit(folder)
    check(set(files) == {'manifest.json', *('source/' + n for n in value['files'])}
          and set(dirs) == {d for name in files for d in (folder / name).parents if source == d or source in d.parents},
          'retention_inventory_mismatch')
    verify(folder, value)
    return raw, value['files'], sum(files.values()), dirs


def plan(data, current, previous, verify):
    releases = pair(data, current, previous)
    keys = {item.name for item in releases.iterdir() if _KEY.fullmatch(item.name)}
    pins = references(data, keys)
    check({current, previous} <= pins.keys(), 'retention_pointers_missing')
    keep = {}
    eligible = {}
    for key in sorted(keys):
        try:
            folder = child(releases, key)
            if not (folder / 'manifest.json').exists():
                keep[key] = ['partial_archive']
            elif key in pins:
                keep[key] = pins[key]
            else:
                raw, _, size, _ = inventory(folder, verify)
                eligible[key] = {'manifest': hashlib.sha256(raw).hexdigest(), 'bytes': size}
        except Exception as exc:
            keep[key] = ['unverified', type(exc).__name__]
    return {'current': current, 'previous': previous, 'keep': keep, 'eligible': eligible}


def backup(releases, eligible, destination):
    """One local ZIP per nonempty batch. Identical source bytes are stored once."""
    objects = {}
    with destination.open('xb') as stream:
        with ZipFile(stream, 'w', compression=ZIP_DEFLATED) as bundle:
            for key, record in eligible.items():
                folder = child(releases, key)
                raw = (folder / 'manifest.json').read_bytes()
                check(hashlib.sha256(raw).hexdigest() == record['manifest'], 'retention_manifest_changed')
                bundle.writestr(key + '/manifest.json', raw)
                for name, expected in json.loads(raw)['files'].items():
                    if expected not in objects:
                        path = folder / 'source' / name
                        check(path.resolve(strict=True) == path and path.is_relative_to(folder / 'source'),
                              'retention_source_redirected')
                        plain(path)
                        content = path.read_bytes()
                        check(hashlib.sha256(content).hexdigest() == expected, 'retention_source_changed')
                        objects[expected] = 'objects/' + expected
                        bundle.writestr(objects[expected], content)
        stream.flush()
        os.fsync(stream.fileno())
    with ZipFile(destination) as bundle:
        for key, record in eligible.items():
            check(hashlib.sha256(bundle.read(key + '/manifest.json')).hexdigest() == record['manifest'],
                  'retention_backup_manifest_failed')
        for sha, name in objects.items():
            check(hashlib.sha256(bundle.read(name)).hexdigest() == sha, 'retention_backup_failed')

def remove_verified(folder, staging, record, verify):
    # Detach one exact digest by rename. Recheck the detached contents before
    # unlinking only allowlisted files. Never recursively delete a user tree.
    dest = staging / folder.name
    check(not os.path.lexists(dest) and dest.resolve() == dest, 'retention_staging_conflict')
    folder.rename(dest)
    try:
        raw, files, _, dirs = inventory(child(staging, folder.name), verify)
        check(hashlib.sha256(raw).hexdigest() == record['manifest'], 'retention_release_changed')
    except Exception:
        if not os.path.lexists(folder):
            dest.rename(folder)
        raise
    for name in files:
        path = dest / 'source' / name
        check(path.resolve(strict=True) == path and path.is_relative_to(dest / 'source'), 'retention_path_changed')
        plain(path)
        path.unlink()
    for path in dirs:
        path.rmdir()
    (dest / 'manifest.json').unlink()
    dest.rmdir()


def retire(root, attempt, api, previous, site, control, verify, idle):
    data = child(root, '.local-data')
    check(attempt.parent == child(data, 'startup') and child(attempt.parent, attempt.name) == attempt,
          'retention_attempt_invalid')
    current, old = api['source_digest'], previous['source_digest']
    releases = pair(data, current, old)
    check(json.loads((data / 'startup-api-previous.json').read_bytes()) == previous,
          'retention_rollback_changed')
    for key in (current, old):
        archive = child(releases, key)
        plain(archive / 'manifest.json')
        manifest = json.loads((archive / 'manifest.json').read_bytes())
        check(manifest['digest'] == key, 'retention_pointer_unverified')
        verify(archive, manifest)
    report = plan(data, current, old, verify)
    eligible = report['eligible']
    receipt = attempt / 'retention.json'
    report.update(status='planned', removed=[], skipped={})
    control.atomic(receipt, report)
    if not eligible:
        control.atomic(receipt, {**report, 'status': 'nothing_to_clean'})
        return
    bundle = attempt / 'releases.zip'
    backup(releases, eligible, bundle)
    report.update(status='backed_up', backup_sha256=control.sha(bundle), backup_bytes=bundle.stat().st_size)
    control.atomic(receipt, report)
    staging = attempt / 'retiring'
    staging.mkdir()
    child(attempt, staging.name)
    with (control.mcp_maintenance(root, activity_root=data, timeout=2),
          control.file_lock(data / 'deployment.lock'), control.file_lock(data / 'startup-admission.lock'),
          control.file_lock(releases / 'release.lock')):
        idle()
        check(pair(data, current, old) == releases and control.sha(bundle) == report['backup_sha256']
              and json.loads((data / 'startup-api-previous.json').read_bytes()) == previous,
              'retention_preparation_changed')
        pinned = references(data, set(eligible))
        idle()
        for key, record in eligible.items():
            check(_KEY.fullmatch(key) and key not in (current, old), 'retention_forbidden_target')
            if key in pinned:
                report['skipped'][key] = pinned[key]
                continue
            report.update(status='retiring', in_progress=key)
            control.atomic(receipt, report)
            remove_verified(child(releases, key), staging, record, verify)
            report['removed'].append(key)
            report.pop('in_progress')
            control.atomic(receipt, report)
    staging.rmdir()
    report.update(status='completed', released_bytes=sum(eligible[key]['bytes'] for key in report['removed']))
    control.atomic(receipt, report)
    print('[SAPBusinessAgents] Unreferenced API archives retired:', len(report['removed']), flush=True)
