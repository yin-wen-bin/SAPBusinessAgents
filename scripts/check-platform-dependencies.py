"""Read-only release gate. Run with the *candidate's* isolated Python; no SDK or pip imports."""
from collections import deque
import hashlib
from importlib import metadata
import json
from pathlib import Path
import sys
import sysconfig
import tomllib


def evaluate(project, distributions, python_version):
    from packaging.requirements import Requirement
    from packaging.specifiers import SpecifierSet
    from packaging.utils import canonicalize_name
    from packaging.version import Version

    installed = {}
    for d in distributions:
        name = canonicalize_name(d.metadata['Name'], validate=True)
        if name in installed:
            raise ValueError('duplicate_distribution')
        installed[name] = d
    conflicts = []
    def check(owner, name, spec, actual):
        if actual is None or Version(actual) not in spec:
            conflicts.append(dict(requester=owner, package=name, required=str(spec), installed=actual))
    def edges(owner, strings, extra):
        for text in strings:
            r = Requirement(text)
            if r.marker and not r.marker.evaluate({'extra':extra}):
                continue
            if r.url:  # Version equality cannot establish a direct URL's origin.
                raise ValueError('unsupported_direct_reference')
            name = canonicalize_name(r.name, validate=True)
            dependency = installed.get(name)
            check(owner,name,r.specifier,dependency.version if dependency else None)
            if dependency:
                for e in r.extras:
                    if canonicalize_name(e) not in {canonicalize_name(x) for x in dependency.metadata.get_all('Provides-Extra', [])}:
                        conflicts.append(dict(requester=owner,package=name,required='extra:'+e,installed=dependency.version))
                    else:
                        queue.append((name,canonicalize_name(e)))
    if 'dependencies' not in project or not isinstance(project['dependencies'],list):
        raise ValueError('project_dependencies_missing')
    check('project','python',SpecifierSet(project.get('requires-python','')),python_version)
    queue = deque((n,'') for n in sorted(installed))
    edges('project',project['dependencies'],'')
    seen = set()
    while queue:
        name,extra = queue.popleft()
        if (name,extra) in seen:
            continue
        seen.add((name,extra));d = installed[name]
        if not extra and d.metadata.get('Requires-Python'):
            check(name,'python',SpecifierSet(d.metadata['Requires-Python']),python_version)
        edges(name,d.requires or [],extra)
    return {'ok':not conflicts,'direct':len(project['dependencies']),'distributions':len(installed),'conflicts':conflicts}


def inspect_archive(archive):
    archive=Path(archive).absolute()
    manifest=json.loads((archive/'manifest.json').read_bytes())
    project=archive/'source/pyproject.toml';raw=project.read_bytes()
    fingerprint=hashlib.sha256(raw).hexdigest()
    if (project.resolve()!=project or fingerprint!=manifest['files'].get('pyproject.toml')
            or fingerprint!=manifest['dependencies'].get('pyproject.toml')):
        raise ValueError('project_binding_changed')
    pure=Path(sysconfig.get_path('purelib')).resolve(); env=manifest['dependencies']['environment']
    if not (Path(sys.executable).resolve()==Path(env['python']) and Path(sys.prefix).resolve()==Path(env['path'])
            and pure==Path(env['site']) and pure.is_relative_to(Path(sys.prefix).resolve())):
        raise ValueError('candidate_interpreter_mismatch')
    from packaging.utils import canonicalize_name
    items=list(metadata.distributions(path=[str(pure)]))
    if {canonicalize_name(d.metadata['Name']):d.version for d in items}!=env['packages']:
        raise ValueError('candidate_inventory_mismatch')
    return evaluate(tomllib.loads(raw.decode('utf-8'))['project'],items,'.'.join(map(str,sys.version_info[:3])))


def enforce(archive):
    try:
        if not sys.flags.isolated or not sys.dont_write_bytecode:
            raise ValueError('candidate_interpreter_not_isolated')
        result=inspect_archive(archive)
    except (ImportError,KeyError,OSError,TypeError,ValueError):
        result={'ok':False,'code':'startup_project_dependencies_unverifiable'}
    if not result['ok']:
        result.setdefault('code','startup_project_dependencies_unsatisfied')
        print(json.dumps(result))
        raise SystemExit(4)
    return result


if __name__=='__main__':
    print(json.dumps(enforce(sys.argv[1])))
