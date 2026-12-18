"""Read-only migration preflight. Never stage, clean, reset or switch the operator's checkout."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

from .agent_publication import PublicationInfrastructureError, validate_publication_root


def _git(root, *args):
    result = subprocess.run(["git", "--no-optional-locks", "-C", str(root), *args], capture_output=True)
    if result.returncode:
        raise PublicationInfrastructureError("Could not inspect the Git worktree.", code="publication_migration_unconfirmed")
    return result.stdout


def inventory(dev: Path) -> dict:
    root = dev.resolve()
    status = _git(root, "status", "--porcelain=v1", "--no-renames", "--untracked-files=all", "-z")
    index = _git(root, "ls-files", "--stage", "-z")
    digest = hashlib.sha256(index + b"\0" + status)
    catalog_changes = []
    for item in status.split(b"\0"):
        if not item:
            continue
        name = os.fsdecode(item[3:]) if os.name != "nt" else item[3:].decode("utf-8")
        path = root / name
        digest.update(item + b"\0")
        if name.startswith(("agents/", "workflows/")):
            catalog_changes.append(name)
        if path.is_symlink() or path.resolve() != path:
            raise PublicationInfrastructureError("Linked change requires manual verification.", code="publication_migration_link")
        if path.is_file():
            with path.open("rb") as f:
                digest.update(hashlib.file_digest(f, "sha256").digest())
        elif path.exists():
            raise PublicationInfrastructureError("Cannot prove contents of changed path.", code="publication_migration_unconfirmed")
    return {"head": _git(root, "rev-parse", "HEAD").decode().strip(), "worktree_and_index": digest.hexdigest(),
            "catalog_changes": sorted(catalog_changes)}


def _runnable_differences(dev, state_db):
    """Conservative: never turn an existing runnable package into just a sample unnoticed."""
    from .manifests import is_agent_executable
    from .publication_evidence import agent_status, agent_receipts_from_connection, runtime_eligible, workflow_status
    receipts, drafts = {}, []
    if state_db.is_file():
        from contextlib import closing
        with closing(sqlite3.connect(state_db.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            connection.execute("PRAGMA query_only=ON")
            receipts = agent_receipts_from_connection(connection)
            drafts = [SimpleNamespace(status="published", workflow=json.loads(w), validation=json.loads(v), validation_run_id=r)
                      for w,v,r in connection.execute("SELECT workflow_json,validation_json,validation_run_id FROM workflow_drafts WHERE status='published'")]
    differences = []
    for folder, filename in (("agents","agent.json"), ("workflows","workflow.json")):
        for path in sorted((dev / folder).glob("*/*/" + filename)):
            manifest = json.loads(path.read_bytes())
            publication = path.parent / "publication.json"
            lifecycle = json.loads(publication.read_bytes()) if publication.is_file() else {}
            if lifecycle.get("lifecycle_state", lifecycle.get("state", "active")) != "active":
                continue
            if folder == "agents":
                if not is_agent_executable(manifest):
                    continue
                status = agent_status(dev, path.relative_to(dev), manifest, receipts)
            else:
                status = workflow_status(dev, path.relative_to(dev), manifest, drafts)
            if not (runtime_eligible(status) if folder == "agents" else status == "published"):
                differences.append({"path":path.relative_to(dev).as_posix(), "version":manifest.get("version"), "publication_evidence":status})
    return differences


def _reviewed_test(dev, name, proof, head):
    """Honor an operator's byte-specific review, never exempt a directory by name."""
    if not isinstance(proof, dict) or proof.get("head") != head:
        return False
    p = PurePosixPath(name)
    if (len(p.parts) != 5 or p.parts[0] != "agents" or p.parts[3] != "tests"
            or not p.name.startswith("test_") or p.suffix != ".py" or p.as_posix() != name):
        return False
    path = dev / name
    if not path.is_file() or path != path.resolve():
        return False
    tree = _git(dev, "ls-tree", "-z", head, "--", name)
    index = _git(dev, "ls-files", "--stage", "-z", "--", name)
    if not (tree.startswith(b"100644 blob ") and tree.count(b"\0") == 1
            and index.startswith(b"100644 ") and index.count(b"\0") == 1 and b" 0\t" in index):
        return False
    return all(hashlib.sha256(raw).hexdigest() == proof.get(label) for label, raw in (
        ("base_sha256", _git(dev, "cat-file", "blob", head + ":" + name)),
        ("index_sha256", _git(dev, "cat-file", "blob", ":" + name)), ("worktree_sha256", path.read_bytes())))


def preflight(dev: Path, official: Path, *, state_db: Path | None = None, reviewed_tests: dict | None = None):
    dev = dev.resolve()
    facts = inventory(dev)
    blockers = []
    if not official.is_absolute() or official.resolve() != official or official.parent != dev.parent or official.exists():
        blockers.append("publication_migration_target_invalid")
    if _git(dev, "branch", "--show-current").strip() != b"main" or _git(dev, "branch", "--list", "codex/development").strip():
        blockers.append("publication_migration_branch_conflict")
    reviews = reviewed_tests or {}
    if (set(reviews) - set(facts["catalog_changes"]) or
            any(not _reviewed_test(dev, path, reviews.get(path), facts["head"]) for path in facts["catalog_changes"])):
        blockers.append("verify_catalog_differences")
    state_db = (state_db or (dev / ".local-data/platform.sqlite3")).resolve()
    differences = _runnable_differences(dev, state_db)
    if differences:
        blockers.append("runnable_publication_evidence_differs")
    site_fingerprint = None
    if (dev / "site/package.json").is_file() or (state_db.parent / "site-builds/current.json").exists():
        from .publication_site import approved_inputs, _safe
        from .site_release import SiteReleaseError
        try:
            site_fingerprint, proof, bundle, _ = approved_inputs(state_db.parent, dev)
            if any(hashlib.sha256(_safe(bundle, name).read_bytes()).hexdigest() != digest for name,digest in proof["inputs"].items()):
                blockers.append("site_publication_base_changed")
        except (SiteReleaseError, OSError, ValueError, TypeError, KeyError):
            blockers.append("site_publication_base_changed")
    if any(Path(_git(dev, "rev-parse", "--path-format=absolute", "--git-path", marker).decode().strip()).exists()
           for marker in ("MERGE_HEAD","CHERRY_PICK_HEAD","REVERT_HEAD","rebase-apply","rebase-merge","index.lock")):
        blockers.append("git_operation_in_progress")
    return {**facts, **({"reviewed_tests": reviews} if reviews else {}), "development":str(dev), "publication_root":str(official), "state_database":str(state_db),
            "runnable_differences":differences, "site_fingerprint":site_fingerprint, "blockers":blockers}


def split_at_snapshot(dev: Path, official: Path, expected: dict, *, maintenance_guard, site_origins=None):
    """One-shot step under the operator's maintenance fence; no standalone live apply command.

    The caller also checks catalog eligibility and the independently verified live UI baseline
    before granting the fence. On interruption leave the evidence/branches for reconciliation.
    """
    with maintenance_guard():
        current = preflight(dev, official, state_db=Path(expected["state_database"]), reviewed_tests=expected.get("reviewed_tests"))
        if current != expected or current["blockers"]:
            raise PublicationInfrastructureError("Migration preflight changed or is blocked.", code="publication_migration_blocked")
        if current["site_fingerprint"]:
            from .site_release import SiteReleaseManager
            SiteReleaseManager(dev, Path(current["state_database"]).parent, site_origins=site_origins).verify_serving_base(current["site_fingerprint"])
        _git(dev, "switch", "-c", "codex/development", current["head"])
        if inventory(dev) != {key:current[key] for key in ("head","worktree_and_index","catalog_changes")}:
            raise PublicationInfrastructureError("Development changes differ after branch switch.", code="publication_migration_unconfirmed")
        _git(dev, "worktree", "add", str(official), "main")
        validate_publication_root(dev, official)
        if inventory(dev)["worktree_and_index"] != current["worktree_and_index"] or _git(official, "rev-parse", "HEAD").decode().strip() != current["head"] or _git(official, "status", "--porcelain"):
            raise PublicationInfrastructureError("Worktree migration did not reconcile.", code="publication_migration_unconfirmed")
        return current["head"]
