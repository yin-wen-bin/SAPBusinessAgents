"""Bind catalog-only builds to audited inputs of the UI actually serving traffic."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path, PurePosixPath

from .site_release import SiteReleaseError
from .startup_control import atomic


def _require(value):
    if not value:
        raise SiteReleaseError("Cannot prove the serving frontend inputs; no switch was made.",
                               code="site_publication_base_changed", phase="checking_site")


def _read(path):
    return json.loads(path.read_bytes())


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _digest(values):
    return _hash(json.dumps(values, sort_keys=True, separators=(",", ":")).encode())


def _safe(root, name):
    parts = PurePosixPath(name).parts
    _require(parts and "/".join(parts) == name and not name.startswith("/") and
             not any(v in (".", "..", ".git", "node_modules") or ":" in v or "\\" in v for v in parts))
    dest = root.joinpath(*parts)
    _require(dest.resolve() == dest and dest.is_relative_to(root))
    return dest


def _fp(value):
    _require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value))
    return value


def _dist(files):
    _require(files.is_dir() and files.resolve() == files)
    result = {}
    for path in files.rglob("*"):
        _require(path.resolve() == path)
        if path.is_file():
            result[path.relative_to(files).as_posix()] = _hash(path.read_bytes())
    return result


def _active(data):
    p = _read(data / "site-builds/current.json")
    key = _fp(p["fingerprint"])
    dist = data / "site-builds" / key / "dist"
    _require(Path(p["dist_path"]).resolve() == dist and _read(dist / "sapba-build.json")["fingerprint"] == key)
    return key, dist


def _build_tools(site, lock_sha):
    _require(site.is_absolute() and site.resolve() == site)
    raw = (site / "package-lock.json").read_bytes()
    _require(_hash(raw) == lock_sha)
    expected = json.loads(raw)["packages"]
    installed = _read(site / "node_modules/.package-lock.json")["packages"]
    _require("node_modules/astro" in installed and "node_modules/astro" in expected)
    for name, meta in expected.items():
        if name and not meta.get("optional"):
            _require(name in installed)
    for name, meta in installed.items():
        target = site / name
        _require(name in expected and name.startswith("node_modules/") and target.resolve() == target
                 and target.is_relative_to(site / "node_modules") and ".." not in target.parts and
                 all(expected[name].get(k) == meta.get(k) for k in ("version", "integrity")) and
                 _read(target / "package.json").get("version") == meta.get("version"))
    return {"site":str(site), "installed":_digest(installed)}


def register_source(data, source, index_path, index_sha, proof_path, proof_sha, *, build_site=None):
    """Explicit maintenance only. Pin independently approved receipts, never hash a dev tree to grant trust."""
    key, dist = _active(data)
    raw_proof, raw_index = proof_path.read_bytes(), index_path.read_bytes()
    _require(_hash(raw_proof) == _fp(proof_sha) and _hash(raw_index) == _fp(index_sha))
    proof, index = json.loads(raw_proof), json.loads(raw_index)
    _require(key == proof["fingerprint"] and proof["files"] == _dist(dist))
    inputs = {k:v for k,v in index.items() if k.startswith(("site/", "config/"))}
    _require({"site/package.json","site/package-lock.json","site/astro.config.mjs"} <= inputs.keys())
    bundle = data / "site-releases" / "ui-inputs" / _digest(inputs)
    for name, expected in inputs.items():
        origin = _safe(source.resolve(), name)
        raw = origin.read_bytes()
        _require(_hash(raw) == _fp(expected))
        dest = _safe(bundle, name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            _require(_hash(dest.read_bytes()) == expected)
        else:
            with dest.open("xb") as out:
                out.write(raw)
    record = {"fingerprint":key, "inputs":inputs, "bundle":bundle.name, "dist_digest":_digest(proof["files"])}
    if build_site is not None:
        record["build_tools"] = _build_tools(Path(build_site), inputs["site/package-lock.json"])
    marker = dist.parent / "publication-source.json"
    _require(not marker.exists() or _read(marker) == record)
    atomic(marker, record)
    return key


def prepare_bound(manager, source_root, **kwargs):
    try:
        return _bound(manager, source_root, **kwargs)
    except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError) as exc:
        raise SiteReleaseError("Cannot prove the serving frontend inputs; no switch was made.",
                               code="site_publication_base_changed", phase="checking_site") from exc


def approved_inputs(data, development):
    """Read-only. No regeneration, installation, pointer write or fallback to main."""
    key, dist = _active(data)
    proof = _read(dist.parent / "publication-source.json")
    inputs = proof["inputs"]
    _require(proof["fingerprint"] == key and proof["bundle"] == _digest(inputs)
             and proof["dist_digest"] == _digest(_dist(dist)))
    bundle = data / "site-releases" / "ui-inputs" / proof["bundle"]
    tool_record = proof.get("build_tools")
    tools_site = Path(tool_record["site"]) if tool_record else development / "site"
    actual_tools = _build_tools(tools_site, inputs["site/package-lock.json"])
    _require(tool_record is None or actual_tools == tool_record)
    return key, proof, bundle, tools_site


def _bound(manager, source_root, **kwargs):
    key, proof, bundle, tools_site = approved_inputs(manager.data_root, manager.repository_root)
    manager.verify_serving_base(key)
    inputs = proof["inputs"]
    source_root = source_root.resolve()
    names = subprocess.check_output(["git", "-C", str(source_root), "ls-files", "-z", "--cached", "--others",
                                     "--exclude-standard"]).decode("utf-8").split("\0")
    with tempfile.TemporaryDirectory(prefix="publication-build-", dir=manager.log_root) as tmp:
        stage = Path(tmp).resolve()
        support = {}
        for name in names:
            if not name or not (name.startswith(("agents/", "workflows/", "docs/")) or name in {"scripts/documentation.py","README.md"}):
                continue
            origin = _safe(source_root, name)
            if origin.is_file():
                raw = origin.read_bytes()
                dest = _safe(stage, name)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
                support[name] = _hash(raw)
        for name, expected in inputs.items():
            raw = _safe(bundle, name).read_bytes()
            _require(_hash(raw) == expected)
            dest = _safe(stage, name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        result = manager._prepare(stage, **kwargs, documentation_root=source_root, modules=tools_site / "node_modules",
                                  ui_digest=_digest([proof["bundle"], support, kwargs["expected_state"]]))
    _require(_active(manager.data_root)[0] == key)
    manager.verify_serving_base(key)
    new_dist = Path(result["dist_path"])
    next_record = {**proof, "fingerprint":result["fingerprint"], "dist_digest":_digest(_dist(new_dist))}
    marker = new_dist.parent / "publication-source.json"
    _require(not marker.exists() or _read(marker) == next_record)
    atomic(marker, next_record)
    return {**result, "base_site":key}
