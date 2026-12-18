"""Materialize the exact Codex candidate lock, not the WorkBuddy worker environment."""
from pathlib import Path
import re
import shutil
import sys
from urllib.parse import quote

import httpx
from packaging.specifiers import SpecifierSet
from packaging.tags import sys_tags
from packaging.utils import parse_wheel_filename

from . import runtime_environment as environments
from .sdk_update import failure, sha


SOURCE_ERROR = 'sdk_dependency_source_failed'
_REASONS = {'missing_proof', 'not_found', 'version_changed', 'integrity_mismatch',
            'unavailable', 'no_matching_wheel', 'incomplete'}


def public_source_detail(detail):
    """Only these four safe fields may leave the updater; never paths, URLs or pip output."""
    if not isinstance(detail, dict):
        return {}
    name, version = detail.get('package'), detail.get('version')
    if (not isinstance(name, str) or len(name) > 128 or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', name)
            or not isinstance(version, str) or not re.fullmatch(r'[0-9][A-Za-z0-9.+!_-]{0,79}', version)
            or detail.get('source') not in ('reviewed_vendor', 'pypi')
            or not isinstance(detail.get('reason'), str) or detail['reason'] not in _REASONS):
        return {}
    return {k: detail[k] for k in ('package', 'version', 'source', 'reason')}


def _blocked(name, version, source, reason, phase):
    return failure(SOURCE_ERROR, phase, **public_source_detail(
        dict(package=name, version=version, source=source, reason=reason)))


def locked_file_error(name, record, reason):
    if record.get('source') in ('pypi', 'reviewed_vendor'):
        return _blocked(name, record['version'], record['source'], reason, 'installation')
    return failure('sdk_download_integrity_failed', 'installation')  # pre-source locks


def _reviewed(binding, *, diagnose=False):
    """A registered hash alone is not authority: require this base's matching proof."""
    result = {}
    for (name, version), expected in environments.REVIEWED_ARTIFACTS.items():
        if binding['packages'].get(name) != version:
            continue
        def block(reason):
            return _blocked(name, version, 'reviewed_vendor', reason, 'preparing')
        proofs = [p for p in binding.get('artifact_proofs', ()) if isinstance(p, dict) and p.get('distribution') == name]
        if len(proofs) != 1 or proofs[0].get('version') != version or proofs[0].get('sha256') != expected:
            raise block('missing_proof')
        try:
            path = Path(proofs[0]['path'])
            if not path.is_absolute() or path.resolve() != path or not path.name.endswith('.whl'):
                raise block('integrity_mismatch')
            pkg, ver, _, tags = parse_wheel_filename(path.name)
            if pkg != name or str(ver) != version or tags.isdisjoint(sys_tags()):
                raise block('no_matching_wheel')
            if not path.is_file():
                raise block('not_found')
            size = path.stat().st_size
            if not 0 < size <= 1024**3 or diagnose and sha(path) != expected:
                raise block('integrity_mismatch')
        except OSError:
            raise block('unavailable') from None
        except (KeyError, TypeError, ValueError, RuntimeError) as exc:
            if getattr(exc, 'code', None) == SOURCE_ERROR:
                raise
            raise block('integrity_mismatch') from None
        result[name] = (path, {'filename': path.name, 'version': version, 'size': size,
                              'sha256': expected, 'source': 'reviewed_vendor'})
    return result


def verify_codex_base(binding):
    try:
        environments.verify(binding)  # original inventory, per-file and official artifact verification
    except environments.EnvironmentError:
        if binding.get('digest') == environments.digest({k: v for k, v in binding.items() if k != 'digest'}):
            _reviewed(binding, diagnose=True)  # attribute only a demonstrably broken bound artifact
        raise failure('sdk_update_binding_changed', 'preparing') from None
    return _reviewed(binding)


def _public_wheels(client, name, version, tags, timeout):
    """One official metadata read per public pin. Let pip choose among approved wheels."""
    def block(reason):
        return _blocked(name, version, 'pypi', reason, 'verification')
    try:
        reply = client.get(f'https://pypi.org/pypi/{quote(name,safe="")}/{quote(version,safe="")}/json', timeout=timeout)
        if reply.status_code == 404:
            raise block('not_found')
        reply.raise_for_status()
        allowed = {}
        for row in reply.json()['urls']:
            filename = row['filename']
            if row.get('yanked') or not filename.endswith('.whl'):
                continue
            pkg, ver, _, wheel_tags = parse_wheel_filename(filename)
            if pkg != name or str(ver) != version or tags.isdisjoint(wheel_tags):
                continue
            if row.get('requires_python') and '.'.join(map(str, sys.version_info[:3])) not in SpecifierSet(row['requires_python']):
                continue
            digest, size = row['digests']['sha256'], row['size']
            if (filename in allowed or not re.fullmatch(r'[A-Za-z0-9_.+!-]+\.whl', filename)
                    or not re.fullmatch(r'[a-f0-9]{64}', digest) or type(size) is not int or size <= 0):
                raise block('integrity_mismatch')
            allowed[filename] = dict(filename=filename, version=version, sha256=digest, size=size, source='pypi')
    except (httpx.HTTPError, OSError):
        raise block('unavailable') from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise block('integrity_mismatch') from None
    if not allowed:
        raise block('no_matching_wheel')
    return allowed


def stage_wheels(area, versions, reviewed, planned, pipeline, remaining, progress):
    """No alternate index or search directory. Copy only exact, independently proved bytes."""
    directory = area/'wheels'
    directory.mkdir(exist_ok=False)
    if directory.resolve() != directory:
        raise failure('sdk_download_integrity_failed', 'verification')
    (area/'resolved.txt').write_text(''.join(f'{n}=={v}\n' for n,v in sorted(versions.items())), encoding='utf-8')
    local, public = {}, {}
    vendor_names = {name for name, _ in environments.REVIEWED_ARTIFACTS}
    tags = set(sys_tags())
    with pipeline.client_factory() as client:
        for name, version in sorted(versions.items()):
            budget = remaining()
            if name in reviewed:
                path, record = reviewed[name]
                if version != record['version']:
                    raise _blocked(name, version, 'reviewed_vendor', 'version_changed', 'local_resolution')
                if name in planned and planned[name][1] != record['sha256']:
                    raise _blocked(name, version, 'reviewed_vendor', 'integrity_mismatch', 'verification')
                local[name] = path, record
                continue
            if name in vendor_names:
                reason = 'missing_proof' if (name, version) in environments.REVIEWED_ARTIFACTS else 'version_changed'
                raise _blocked(name, version, 'reviewed_vendor', reason, 'local_resolution')
            allowed = _public_wheels(client, name, version, tags, min(30, budget))
            if name not in planned:
                public[name] = allowed
                continue
            path, resolved_hash = planned[name]
            record = allowed.get(path.name)
            if not record or resolved_hash != record['sha256']:
                raise _blocked(name, version, 'pypi', 'integrity_mismatch', 'verification')
            local[name] = path, record

    if public:
        # This is a subset for acquisition only. resolved.txt and the final lock remain complete.
        req = area/'public-requirements.txt'
        req.write_text(''.join(f'{n}=={versions[n]} '+ ' '.join('--hash=sha256:'+h for h in sorted(
            {row['sha256'] for row in choices.values()}))+'\n' for n,choices in sorted(public.items())), encoding='utf-8')
        pipeline.run(['download','--disable-pip-version-check','--no-cache-dir','--index-url','https://pypi.org/simple',
                      '--only-binary=:all:','--require-hashes','--no-deps','--progress-bar','raw','--timeout','15',
                      '--retries','0','--resume-retries','0','--dest',str(directory),'-r',str(req)],
                     phase='downloading', seconds=remaining(), idle_seconds=pipeline.idle_seconds, progress=progress)
    files = {}
    for path in directory.iterdir():
        remaining()
        try:
            name = parse_wheel_filename(path.name)[0]
        except ValueError:
            raise failure('sdk_download_integrity_failed', 'verification') from None
        if name in files or name not in public:
            raise failure('sdk_download_integrity_failed', 'verification')
        row = public[name].get(path.name)
        if (not row or path.resolve() != path or not path.is_file()
                or path.stat().st_size != row['size'] or sha(path) != row['sha256']):
            raise _blocked(name, versions[name], 'pypi', 'integrity_mismatch', 'verification')
        files[name] = row
    if missing := sorted(public.keys()-files.keys()):
        raise _blocked(missing[0], versions[missing[0]], 'pypi', 'incomplete', 'verification')
    for name, (src, row) in local.items():
        remaining()
        target = directory/row['filename']
        try:
            if src.resolve() != src:
                raise _blocked(name, versions[name], row['source'], 'integrity_mismatch', 'verification')
            if not src.is_file():
                raise _blocked(name, versions[name], row['source'], 'not_found', 'verification')
            if src.stat().st_size != row['size']:
                raise _blocked(name, versions[name], row['source'], 'integrity_mismatch', 'verification')
            with src.open('rb') as inp, target.open('xb') as out:
                shutil.copyfileobj(inp, out, 1024*1024)
            if sha(target) != row['sha256']:
                raise _blocked(name, versions[name], row['source'], 'integrity_mismatch', 'verification')
        except FileNotFoundError:
            raise _blocked(name, versions[name], row['source'], 'not_found', 'verification') from None
        except OSError:
            raise _blocked(name, versions[name], row['source'], 'unavailable', 'verification') from None
        files[name] = row
    remaining()
    if files.keys() != versions.keys() or {p.name for p in directory.iterdir()} != {r['filename'] for r in files.values()}:
        raise failure('sdk_download_integrity_failed', 'verification')
    return files
