"""Publication provenance projection. Neither a PASS generator nor an execution permission."""
import hashlib
import json
import re
import subprocess
from pathlib import PurePosixPath

from .manifests import is_agent_executable
from . import publication_continuity as continuity
from .workflows import agent_digest, workflow_digest


def committed(root, sha, relative, value):
    if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40,64}", sha):
        return False
    if subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", sha, "main"], capture_output=True).returncode:
        return False
    stored = subprocess.run(["git", "-C", str(root), "cat-file", "blob", f"{sha}:{relative}"], capture_output=True)
    try:
        return stored.returncode == 0 and json.loads(stored.stdout) == value
    except ValueError:
        return False


def agent_receipts(store):
    with store._connect() as connection:
        return agent_receipts_from_connection(connection)


class _Receipts(dict):
    pass


def agent_receipts_from_connection(connection):
    rows = connection.execute("SELECT agent_id,to_version,agent_hash,commit_sha,action,branch FROM agent_management_events WHERE action IN ('published','activated')")
    result = _Receipts()
    result.continuity_roots = continuity.approved_roots(connection)
    for row in rows:
        key = (row[0], row[1], row[2])
        if row[4] == "published":
            result.setdefault(key, []).append(row[3])
        else:
            # Kept separate. Operation recovery must never mistake activation for a publish POST.
            result.setdefault((*key, "activated"), []).append((row[3], row[5]))
    return result


def _agent_at(root, sha, recorded, current, manifest):
    if not committed(root, sha, recorded.as_posix(), manifest):
        return False
    # A manifest alone cannot attest executable Python or its business data contract.
    names = ("rules.py", "src/rules.py", "docs/data-contract.json")
    paths = [(recorded.parent / name).as_posix() for name in names]
    tree = subprocess.run(["git", "-C", str(root), "ls-tree", "-z", sha, "--", *paths], capture_output=True)
    if tree.returncode:
        return False
    blobs = {}
    for entry in tree.stdout.split(b"\0"):
        if entry:
            header, path = entry.split(b"\t", 1)
            mode, kind, oid = header.split()
            if kind != b"blob" or mode not in (b"100644", b"100755"):
                return False
            blobs[path.decode("utf-8")] = oid.decode("ascii")
    for name, saved in zip(names, paths):
        path = root / current.parent / name
        if path.is_symlink() or path.resolve() != path or path.exists() != (saved in blobs):
            return False
        if saved in blobs:
            raw = path.read_bytes()
            expected = blobs[saved]
            def oid(data):
                return hashlib.new("sha256" if len(expected) == 64 else "sha1", b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
            if expected not in (oid(raw), oid(raw.replace(b"\r\n", b"\n"))):
                return False
    return True


def _activated_legacy_candidate(root, relative, current, key, sha, branch):
    """Legacy activation delivered a validated pending candidate; merely being active proves nothing."""
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        return False
    slug, version, digest = key
    if not isinstance(branch, str) or not re.fullmatch(
        r"codex/agent-" + re.escape(slug) + "-activate-v" + re.escape(version) + r"-[0-9a-f]+", branch
    ):
        return False
    def blob(ref, name):
        proc = subprocess.run(["git", "-C", str(root), "cat-file", "blob", f"{ref}:{name.as_posix()}"], capture_output=True)
        return proc.stdout if proc.returncode == 0 else b""
    package = relative.parent
    meta_path = package / "publication.json"
    if root / meta_path != (root / meta_path).resolve():
        return False
    result = subprocess.run(["git", "-C", str(root), "show", "-s", "--format=%s", sha, "--"], capture_output=True)
    if result.returncode or result.stdout.decode("utf-8").strip() != f"Activate {slug} v{version}":
        return False
    try:
        before, after = (json.loads(blob(ref, meta_path)) for ref in (sha+"^", sha))
        actual = json.loads((root / meta_path).read_bytes())
        if not (before.get("agent_id") == slug and before.get("latest_version") == version and before.get("active_version") != version
                and after.get("activated_at") and after.get("git_branch") == branch and after.get("agent_id") == slug
                and after.get("lifecycle_state") == "active" and after.get("active_version") == version and after.get("active_digest") == digest
                and all(actual.get(k) == after.get(k) for k in ("activated_at","agent_id","git_branch","lifecycle_state","active_version","active_digest"))):
            return False
        saved = json.loads(blob(sha, relative))
        if not (is_agent_executable(saved) and agent_digest(saved) == digest and _agent_at(root, sha, relative, relative, saved)):
            return False
        v = saved["validation"]
        if saved != current:
            # The old non-enum scope was corrected to bounded only. This is not a way to
            # widen scope, change a model/verdict, or drop any validation or execution facts.
            if not (v.get("evidenceScope") == "direct_sap_baseline_fixed_agent_frontend" and
                    {**saved,"validation":{**v,"evidenceScope":"bounded"}} == current):
                return False
            tip = subprocess.run(["git","-C",str(root),"log","-1","--format=%H","main","--",relative.as_posix()],capture_output=True)
            correction = tip.stdout.decode("ascii").strip()
            if (tip.returncode or not committed(root, correction, relative.as_posix(), current)
                    or subprocess.run(["git","-C",str(root),"merge-base","--is-ancestor",sha,correction],capture_output=True).returncode
                    or json.loads(blob(correction+"^",relative)) != saved):
                return False
            paths = subprocess.run(["git","-C",str(root),"diff","--no-renames","--name-only","-z",correction+"^",correction],capture_output=True)
            allowed = {relative.as_posix(), (package / "versions" / version / "agent.json").as_posix()}
            if paths.returncode or any(name.decode("utf-8") not in allowed for name in paths.stdout.split(b"\0") if name):
                return False
            for name in paths.stdout.split(b"\0"):
                if not name:
                    continue
                path = PurePosixPath(name.decode("utf-8"))
                if json.loads(blob(correction+"^",path)) != saved or json.loads(blob(correction,path)) != current:
                    return False
        report = PurePosixPath(v["reportPath"])
        if (report.as_posix() != v["reportPath"] or len(report.parts) < 2 or report.parts[0] != "docs"
                or ".." in report.parts or "\\" in str(report) or ":" in str(report)):
            return False
        def same_file(name):
            f = root / name
            old = blob(sha, name)
            if not old or f != f.resolve():
                return False
            now = f.read_bytes()
            return now == old or now.replace(b"\r\n", b"\n") == old
        if not same_file(package / report) or not same_file(package / "validation.json"):
            return False
        approval = json.loads(blob(sha, package / "validation.json"))
        if not (v.get("candidateLifecycleState") == approval.get("candidateLifecycleState") == "validated_pending_activation"
                and all(approval.get(k) == v[k] for k in ("testedAt","verdict","executable","acceptanceMode","fixedAgentComparison","freeQueryComparison","blockingLimitations"))):
            return False
        from .acceptance import agent_execution_digest
        rules = root / package / "rules.py"
        accepted = agent_execution_digest(current, rules.read_text(encoding="utf-8") if rules.is_file() else None)
        return approval.get("agentExecutionDigest") == accepted or (
            bool(v.get("campaignCertificationDigest")) and v["campaignCertificationDigest"] == approval.get("campaignCertificationDigest")
            and accepted.encode() in blob(sha, package / report) and v["campaignCertificationDigest"].encode() in blob(sha, package / report))
    except (OSError, ValueError, TypeError, KeyError):
        return False


def agent_status(root, relative, agent, receipts):
    key = (agent.get("slug"), agent.get("version"), agent_digest(agent))
    if is_agent_executable(agent):
        for sha in receipts.get(key, ()):
            if _agent_at(root, sha, relative, relative, agent) or _agent_at(root, sha, relative.parent / "versions" / key[1] / "agent.json", relative, agent):
                return "published"
        for sha, branch in receipts.get((*key, "activated"), ()):
            if _activated_legacy_candidate(root, relative, agent, key, sha, branch):
                return "published"
        # Historical installations sometimes retained the Git publication record but not
        # the SQLite event. Require its own publication commit, ancestry and exact manifest.
        metadata_path = relative.parent / "publication.json"
        if (root / metadata_path).is_file():
            meta = json.loads((root / metadata_path).read_bytes())
            branch = meta.get("git_branch") or ""
            if (meta.get("agent_id") == key[0] and meta.get("active_version") == key[1]
                    and meta.get("active_digest") == key[2] and meta.get("published_at")
                    and isinstance(branch, str) and re.fullmatch(r"codex/[A-Za-z0-9._/-]+", branch)):
                history = subprocess.run(["git", "-C", str(root), "log", "main", "--format=%H%x09%s",
                                          "--", metadata_path.as_posix()], capture_output=True)
                for line in history.stdout.decode("utf-8").splitlines():
                    sha, _, subject = line.partition("\t")
                    if subject != f"Publish {key[0]} v{key[1]}":
                        continue
                    saved = subprocess.run(["git", "-C", str(root), "show", f"{sha}:{metadata_path.as_posix()}"], capture_output=True)
                    record = json.loads(saved.stdout) if saved.returncode == 0 else {}
                    if (record.get("git_branch") == branch and record.get("active_digest") == key[2]
                            and record.get("agent_id") == key[0] and record.get("active_version") == key[1]
                            and _agent_at(root, sha, relative, relative, agent)):
                        return "published"
        if continuity.retained(root, relative, agent, getattr(receipts, "continuity_roots", ())):
            return continuity.STATE
    return "needs_review" if (receipts.get(key) or is_agent_executable(agent) or agent.get("status") == "Published") else "template"


def runtime_eligible(status):
    return status in {"published", continuity.STATE}


def workflow_status(root, relative, workflow, drafts):
    proof = workflow.get("validation") or {}
    ack = proof.get("acknowledgement") or {}
    expected = workflow_digest(workflow)
    valid = bool(proof.get("run_id") and proof.get("report_digest") and (
        proof.get("status") == "pass" or (proof.get("status") == "inconclusive"
        and ack.get("validation_run_id") == proof["run_id"] and ack.get("validation_report_digest") == proof["report_digest"]
        and sorted(ack.get("accepted_gap_codes") or []) == sorted(proof.get("evidence_gap_codes") or []))))
    if valid:
        for draft in drafts:
            v = draft.validation
            if not (draft.status == "published" and draft.workflow.get("id") == workflow.get("id") and
                    v.get("published_version", draft.workflow.get("version")) == workflow["version"] and v.get("published_workflow_hash") == expected and
                    (proof.get("status") == "pass" or v.get("acknowledgement") == ack) and
                    draft.validation_run_id == proof["run_id"] and workflow_digest(draft.workflow) == expected):
                continue
            # Older local workflow publications have no commit in the receipt. Require the exact saved
            # reviewed and published bytes in main, not merely a similarly named file.
            sha = v.get("commit_sha")
            if not sha:
                sha = subprocess.check_output(["git", "-C", str(root), "rev-parse", "main"]).decode().strip()
            if committed(root, sha, relative.as_posix(), workflow):
                return "published"
    return "needs_review" if proof or workflow.get("status") == "Published" else "template"
