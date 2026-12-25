"""Platform-mediated tools. Model arguments are selectors, never commands, SQL or arbitrary URLs."""
from __future__ import annotations

from .work_assistant_sources import capabilities, conversation, imported_source

import base64
import ctypes
from ctypes import wintypes as w
from dataclasses import dataclass
import difflib
import hashlib
import json
import os
import queue
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import quote

from .agent_feedback_context import safe_context
from .work_assistant_docs import Documents, PUBLIC_HOSTS
from urllib.parse import urlsplit
from .startup_control import admission
from .workbuddy_job import WindowsJob


TEST_BROWSER = "test_browser"
TEST_BROWSER_DESCRIPTION = ("Test an isolated copy of the actual SAPBusinessAgents frontend with synthetic API data. "
    "open_frontend(route) e.g. /zh/settings/?section=history, /zh/agent-management/?draft=preview&step=purpose, /en/workflows/?view=create&draft=preview&step=review, /zh/run/?run=preview; read lists visible controls, status, and source files. "
    "scroll(delta) moves the isolated page; screenshot records its viewport. code and component take file, optional find or offset (continue at next_offset). edit(file,sha256,find,replace) applies one unique change "
    "in this session only. Reopen the same route to run the changed code. input(control,text), press(control) "
    "use native browser input; use exact control names returned by read. To rebuild actual Astro/TSX source: "
    "components(find?), component(file,find?), component_edit(file,sha256,find,replace), build, then open_frontend(route). "
    "The compiled view cannot be opened before a successful isolated build. Do not mix published-file edits with "
    "component edits. handoff explicitly shares the copy briefly "
    "with the next turn on the same target; close discards it. The original open/read/click test fixture "
    "remains available. No personal tab, host paths, external URLs, real writes or business evidence.")


TOOLS = {
    TEST_BROWSER: TEST_BROWSER_DESCRIPTION,
    "catalog_search": "Reference catalog, not draft rules. Multiple terms (any order): ID, purpose, domain, SAP component, interface. Omit query to browse. Optional kind agent/workflow, cursor and offset.",
    "catalog_read": "Reference by kind,id,version?; path? JSON pointer e.g. /definition/sapModules or /rules. Continue with offset, limit and expected_sha256.",
    "capability_use": "Use an approved local plugin: agent_version(id,version) or skill_validate_input(id,inputs). Never runs a skill or accesses SAP.",
    "capability_search": "Local approved registry, kind skill/plugin (omit for both), query? or id for one input contract, offset?, limit?. No execution.",
    "investigate": "Optional independent read-only branches: reads:[{name,args},...]. Compare object_read/revision_compare/revision_read/run_read (not receipts/relations)/source_search/document_search/catalog_search/catalog_read/capability_search/page_status requests. Keep batches within the response budget.",
    "object_search": "Find saved agent or workflow drafts or runs by ID/name. query (literal fragment), kind agent/workflow/run; returns read-only discovered ids. Use owner_id with read tools, never switches the edit target.",
    "object_read": "Read bound draft file/index. path?, offset?, limit?, owner? (target/page).",
    "revision_read": "Read historical saved draft revision: revision, offset?, limit?, owner?.",
    "revision_compare": "Compare two saved revisions: before, after, offset?, limit?, owner?.",
    "offline_check": "Check a hypothesis without editing. For a bound agent/workflow draft: checks list of {kind:field_equals,path,expected} or Agent {kind:rule_output_equals,inputs,path,expected} with synthetic input only. Not a live trial.",
    "related_runs": "Frozen recent trial/run IDs for target and page; newest first. For Agent acceptance use via='campaign' and optional campaign_id to inspect saved cases and follow their baseline/free-query/fixed-agent runs. No SAP reads.",
    "run_read": "Saved bound run: run_id, section (summary/conversation/events/report/definition/receipts/relations), offset?, limit?. Use after for next events.",
    "evidence_read": "Verified public evidence preview: run_id, evidence_ref from run receipts.",
    "source_search": "Find literal text in API Python source: query, optional run_id for that run's bound archive, offset?, limit?. Without run_id this is serving API source only.",
    "source_read": "Read observed path; same run_id if historical. Use line (1-based) OR offset (characters), not both; limit?, expected_sha256?.",
    "document_search": "Search official document catalog locally: query. No business terms sent externally.",
    "public_search": "Prefer applicable official sources. For gaps or unavailable material, search curated public topics locally, generic query only.",
    "document_read": "Read indexed document by id, offset?, limit?. Returns linked doc IDs; not local proof.",
    "project_status": "Read Git base commit and isolated working-copy status, offset?, limit?. Does not inspect the host checkout.",
    "project_search": "Search the isolated engineering copy for literal query. Never searches .env or production data.",
    "project_read": "Read an isolated project file by path, offset?, limit?. Includes its exact edit guard and source basis.",
    "project_edit": "Edit only the isolated file: path, expected_sha256 (null to create), and either full text or a unique exact find/replace pair. No production effects.",
    "project_diff": "Show exact pending engineering changes in this task workspace, offset?, limit?.",
    "project_output": "Read redacted output of this task's command/test by attempt, offset?, limit? in characters.",
    "project_check": "Check the syntax of one workspace Python/JSON file by path, without executing its code; not a runtime test.",
    "project_command": "Run a workspace Python or Node script by path, runner python/node, optional string argv. Isolated terminal only; no host, credentials or network.",
    "project_test": "Run pytest or node_test on the isolated copy. Use the dedicated test_browser tool for supported UI checks.",
    "project_propose": "Export the isolated diff. After a passing test on that exact diff, handoff engineering_review (no arguments). Never applies or deploys it.",
    "proposal_read": "Read the original draft proposal retained in this task, path? (JSON pointer), offset?, limit?.",
    "candidate_check": "Diagnose the retained proposed edits. Optional alternative checks; no candidate or save receipt is issued.",
    "page_status": "Read saved settings/plugin status for the current page and current default; no probes, installation or login.",
}


def dumped(value, *, preserve_order=False):
    return json.dumps(value, ensure_ascii=False, sort_keys=not preserve_order, separators=(",", ":"), allow_nan=False)



def cursor(args):
    start = args.get("cursor", 0)
    if type(start) is not int or not 0 <= start < 2**63:
        raise ValueError("invalid_result_cursor")
    return start


def page_of(rows, args, size):
    return {**bounded(rows[:size], args),
            "next_cursor": cursor(args) + size if len(rows)>size else None}


def history_page(history, args):
    start = cursor(args)
    if args.get("turn_id"):
        history = [item for item in history if item["turnId"] == args["turn_id"]]
    fields = ("turnId", "createdAt", "message", "answer", "assistantResponse", "target", "status", "editOutcome",
              "error", "failedAtStage", "lastIssue", "references", "decisions", "coverage","supplements", "candidateDiagnostics")
    rows = [{k:t[k] for k in fields if k in t} for t in history[::-1][start:start+13]]
    for row in rows:
        if "answer" in row or "assistantResponse" in row:
            row["answerRole"] = "assistant statement; verify against current evidence, not a user decision"
    return page_of(safe_context(rows, limit=None, collection_limit=None, max_depth=None, schema_keys=True),args,12)


def bounded(value, args):
    text = value if isinstance(value, str) else dumped(value)
    offset, limit = args.get("offset", 0), args.get("limit", 6000)
    if type(offset) is not int or offset < 0 or type(limit) is not int or limit < 1:
        raise ValueError("invalid_page")
    limit = min(limit, 12000)
    digest = hashlib.sha256(text.encode()).hexdigest()
    if args.get("expected_sha256") is not None and args["expected_sha256"] != digest:
        raise ValueError("work_read_content_changed")
    return {"text":text[offset:offset+limit], "offset":offset, "length":len(text),
            "next_offset":offset+limit if offset+limit<len(text) else None, "sha256":digest}


class RevisionChanged(ValueError):
    def __init__(self, requested, actual, role):
        super().__init__("work_target_revision_changed")
        self.conflict = {"requested": requested, "actual": actual, "role": role}


def target_version(state, target, *, role="target"):
    item = dict(target)
    if item["kind"] in ("agent", "workflow"):
        actual = (state.store.get_agent_authoring_draft(item["id"])["revision"] if item["kind"] == "agent"
                  else state.store.get_workflow_draft(item["id"]).revision)
        if item.get("revision") is not None and item["revision"] != actual:
            raise RevisionChanged(item["revision"], actual, role)
        item["revision"] = actual
    return item


class Toolbox:
    def __init__(self, state, target, context, *, documents=None, as_of=None):
        self.state, self.target, self.context = state, target, context
        self.related_terms = ()
        self.as_of = as_of
        self.docs = documents or Documents()
        self.sources = []
        self.run_index = []
        self.run_ids = set()
        self.source_root = Path(__file__).resolve().parent
        self.source_paths = {}
        self.evidence = set()
        self.aliases = {}
        self.discovered = {}
        self.archives = {}
        self.run_index = list(self.linked_runs(0, 50))
        self.run_ids.update(r["run_id"] for r in self.run_index)

    def linked_runs(self, start, count):
        state, target, context, as_of = self.state, self.target, self.context, self.as_of
        seen = set()
        for owner in (target, context):
            if seen and target == context:
                continue
            kind, oid = owner["kind"], owner["id"]
            if kind == "run":
                run = state.store.get_run(oid)
                rows = [{"run_id": oid, "status": run.status, "created_at": run.created_at}]
            elif kind in {"agent", "workflow"}:
                table = "agent_run_snapshots" if kind == "agent" else "workflow_run_snapshots"
                def records():
                    with state.store._connect() as db:
                        rows = db.execute(
                            f"""SELECT r.run_id,r.created_at,r.status,s.validation_revision AS revision
                                FROM {table} s JOIN runs r ON r.run_id=s.run_id
                                WHERE s.validation_draft_id=? AND s.validation_revision=? AND (? IS NULL OR r.created_at<=?)
                                ORDER BY r.created_at DESC,r.run_id DESC""", (oid, owner.get("revision"),as_of,as_of))
                        if kind == "agent" and (source := imported_source(db, oid, as_of)):
                            yield source
                        yield from rows
                rows = records()
            else:
                rows = []
            for row in rows:
                if row["run_id"] in seen:
                    continue
                seen.add(row["run_id"])
                if len(seen) > start:
                    yield {**row, "owner": owner}
                    if len(seen) >= start + count:
                        return

    def source_archive(self, rid):
        if rid is None:
            return self.source_root, None, "serving-api"
        if rid not in self.run_ids:
            raise ValueError("run_not_linked_to_context")
        if rid not in self.archives:
            from .startup_control import digest
            with self.state.store._connect() as db:
                key = db.execute("SELECT platform_source_digest FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
            if not isinstance(key,str) or not re.fullmatch("[a-f0-9]{64}",key):
                raise ValueError("historical_platform_source_unproven")
            archive = Path(self.state.settings.data_root).resolve() / "startup-releases" / key
            manifest_file = archive / "manifest.json"
            if manifest_file.resolve() != manifest_file or not manifest_file.is_file():
                raise ValueError("historical_platform_archive_unavailable")
            manifest = json.loads(manifest_file.read_bytes())
            if manifest.pop("digest",None) != key or digest(manifest) != key:
                raise ValueError("historical_platform_manifest_mismatch")
            prefix = "src/sap_business_agents_platform/"
            base = archive / "source/src/sap_business_agents_platform"
            if base.resolve() != base:
                raise ValueError("historical_platform_archive_unavailable")
            files = {path[len(prefix):]:sha for path,sha in manifest["files"].items()
                     if path.startswith(prefix) and re.fullmatch(r"[A-Za-z0-9_]+\.py",path[len(prefix):])}
            self.archives[rid] = base,files,key
        return self.archives[rid]

    def selectors(self):
        """Checkpoint discovery, not credentials. Source paths are re-derived and checked on use."""
        return {"evidence":[list(v) for v in sorted(self.evidence)],
                "aliases":[[list(k),list(v)] for k,v in self.aliases.items()],
                "discovered":self.discovered, "source_paths":[list(v) for v in self.source_paths]}

    def restore_selectors(self, saved):
        self.discovered = dict(saved.get("discovered",{}))
        self.evidence = {tuple(v) for v in saved.get("evidence",[]) if v[0] in self.run_ids}
        self.aliases = {tuple(k):tuple(v) for k,v in saved.get("aliases",[]) if tuple(k) in self.evidence}
        # Only names, never persisted absolute paths. source_read still validates the bound archive.
        for source_id, filename in saved.get("source_paths",[]):
            if re.fullmatch(r"[A-Za-z0-9_]+\.py",filename):
                self.source_paths[(source_id,filename)] = filename

    @staticmethod
    def source_text(path, root, files):
        if path.resolve() != root / path.name:
            raise ValueError("source_path_not_observed")
        content = path.read_bytes()
        if files is not None and hashlib.sha256(content).hexdigest() != files.get(path.name):
            raise ValueError("historical_platform_file_mismatch")
        return content.decode("utf-8-sig")

    def read_owner(self, args):
        owner = self.context if args.get("owner") == "page" else self.target
        if "owner_id" in args:
            owner = self.discovered.get(args["owner_id"])
            if not owner:
                raise ValueError("unknown_read_owner")
        return owner

    def read(self, name, args, *, stop_check=None):
        if name not in TOOLS or not isinstance(args, dict):
            raise ValueError("unknown_work_tool")
        if name == "investigate":
            # Parallel, isolated read capabilities, never live execution or a second work scheduler.
            from concurrent.futures import ThreadPoolExecutor
            branches = args.get("reads")
            allowed = {"object_read","revision_read","revision_compare","run_read","source_search",
                       "document_search","capability_search","catalog_search","catalog_read","page_status"}
            if (not isinstance(branches,list) or not branches or any(
                    not isinstance(b,dict) or b.get("name") not in allowed or not isinstance(b.get("args"),dict)
                    or b["args"].get("section") in ("relations","receipts") for b in branches)):
                raise ValueError("work_parallel_reads_only")
            def inspect(b):
                if stop_check: stop_check()
                import copy
                worker=copy.copy(self)
                worker.sources=[]
                worker.source_paths={}
                worker.archives=dict(self.archives)
                worker.run_ids=set(self.run_ids)
                try:
                    result = worker.read(b["name"],b["args"],stop_check=stop_check)
                except (ValueError,OSError,KeyError,RuntimeError) as exc:
                    from .work_assistant import safe_error
                    result = {"error":safe_error(exc),"tool":b["name"]}
                return result,worker.sources,worker.source_paths
            with ThreadPoolExecutor(max_workers=2) as pool:
                reports=list(pool.map(inspect,branches))
            for _,sources,paths in reports:
                self.sources.extend(sources)
                self.source_paths.update(paths)
            return {"source":"parallel_read","material":[r[0] for r in reports]}
        if name == TEST_BROWSER:
            if not getattr(self, "browser_scope", None):
                raise ValueError("work_test_browser_session_missing")
            sessions, key, tid = self.browser_scope
            self.browser_used = True
            try:
                page = sessions.use(key, tid, args, stop_check,fixtures=getattr(self,"preview_fixtures",None))
            finally:
                if isinstance(sessions, BrowserSessions):
                    self.browser_revision = sessions.revision(key)
            if isinstance(page,dict) and "_viewport" in page:
                image = page.pop("_viewport")
                storage = self.state.agent_lifecycle
                page["attachmentId"] = storage.store_assistant_image("work:"+self.task.key,image)["image_id"]
            ref = f"test-page:{tid}:{len(self.sources)}"
            self.sources.append({"ref": ref, "label": "隔离测试页 / Isolated test page", "text": dumped(page)})
            return {"source": ref, "material": page}
        owner = self.read_owner(args)
        kind, oid = owner["kind"], owner["id"]
        ref, label, url = name, name, None
        if name.startswith("project_"):
            if not getattr(self, "task", None):
                raise ValueError("work_workspace_unavailable")
            page = self.task.engineering(name, args, stop_check)
            ref = f"workspace:{self.task.key}:{name}:{args.get('path','')}"
        elif name in {"candidate_check", "proposal_read"}:
            from .work_assistant_candidates import prepare, _pointer, _safe
            proposal = self.task.get("proposal.json") if getattr(self,"task",None) else None
            if proposal is None:
                raise ValueError("work_proposal_unavailable")
            if name == "candidate_check":
                if set(args) - {"checks"}:
                    raise ValueError("work_invalid_check")
                checked = prepare(self.state,self.target,{**proposal,**args},stop_check=stop_check)
                page = {"basis":"candidate","diagnostic_only":True,"candidate_digest":checked["candidate_digest"],"verification":checked["verification"]}
            else:
                public = _safe(proposal)
                page = bounded(_pointer(public,args["path"]) if args.get("path") else public,args)
            ref = f"candidate:{self.task.key}:{name}"
        elif name == "catalog_search":
            from .work_assistant_catalog import references
            from itertools import islice
            start = cursor(args)
            matches = references(self.state, args, stop_check, related=self.related_terms)
            rows = list(islice(matches, start, start + 21))
            page = page_of(rows, args, 20)
            if not rows:
                page["hint"] = "No matches on this page. Omit query and cursor to browse; filter by kind (agent/workflow), ID, name, domain, component or interface."
            ref = "catalog:search:" + page["sha256"]
        elif name == "catalog_read":
            from .work_assistant_catalog import definition
            obj = definition(self.state, args, stop_check)
            if "path" in args:
                from .work_assistant_candidates import _pointer
                page = bounded(_pointer(obj,args["path"]), args)
                page.update({k:obj[k] for k in ("kind","id","version","publication","reference_only")})
                page["path"] = args["path"]
            else:
                page = bounded(obj, args)
            ref = f"catalog:{obj['kind']}:{obj['id']}@{obj['version']}:{page['sha256']}"
            label = f"{obj['id']} · {obj['version']} · {obj['publication']}"
        elif name=="capability_use":
            from .work_assistant_sources import use_capability
            page = bounded(use_capability(self.state,args),args)
            ref = "plugin:"+args["operation"]+":"+page["sha256"]
        elif name=="capability_search":
            page = bounded(capabilities(self.state,args),args)
            ref = "registry:"+args.get("kind","all")+":"+page["sha256"]
        elif name == "page_status":
            # Read only the explicitly public saved projection. In particular do not
            # invoke sdk-runtimes/full, which may schedule background inspections.
            from .work_assistant_runtime import saved_provider
            page = {"page":self.context, "default_runtime":saved_provider(self.state),
                    "last_dispatch":getattr(self,"dispatch_info",None),"live_check":False}
            pm = getattr(self.state,"plugin_manager",None)
            if pm is not None and "plugin" in self.context["id"]:
                page["plugins"] = [{k:i[k] for k in ("plugin_id","id","enabled","status","version") if k in i}
                                   for i in pm.list()]
            ref = "page:"+self.context["id"]
        elif name == "object_search":
            query, scope = args.get("query"), args.get("kind")
            if not isinstance(query,str) or not 2 <= len(query.strip()) <= 160 or scope not in ("agent","workflow","run"):
                raise ValueError("work_search_query_or_kind_required")
            # Literal substring, fixed query per resource, bounded public projection.
            sql = {
                "agent": "SELECT draft_id AS id,agent_id AS label,revision FROM agent_authoring_drafts WHERE instr(lower(draft_id||' '||agent_id),lower(?))>0 ORDER BY updated_at DESC,id DESC LIMIT 21 OFFSET ?",
                "workflow":"SELECT draft_id AS id,json_extract(workflow_json,'$.title') AS label,revision FROM workflow_drafts WHERE instr(lower(draft_id||' '||coalesce(json_extract(workflow_json,'$.title'),'')),lower(?))>0 ORDER BY updated_at DESC,id DESC LIMIT 21 OFFSET ?",
                "run":"SELECT run_id AS id,status AS label FROM runs WHERE instr(lower(run_id),lower(?))>0 ORDER BY created_at DESC,id DESC LIMIT 21 OFFSET ?",
            }[scope]
            with self.state.store._connect() as db:
                found = [dict(row) for row in db.execute(sql,(query.strip(),cursor(args)))]
            for record in found[:20]:
                self.discovered[record["id"]] = {"kind":scope,"id":record["id"],**({"revision":record["revision"]} if scope != "run" else {})}
                if scope == "run":
                    self.run_ids.add(record["id"])
            page = page_of(found,args,20)
        elif name == "related_runs":
            if args.get("via") == "campaign" and kind == "agent":
                campaign = args.get("campaign_id")
                with self.state.store._connect() as db:
                    cases = [dict(r) for r in db.execute("""SELECT c.campaign_id,c.revision,c.status AS campaign_status,
                        c.phase AS campaign_phase,k.case_id,k.case_order,k.phase,k.status,k.baseline_run_id,
                        k.free_query_run_id,k.fixed_agent_run_id FROM agent_acceptance_campaigns c
                        LEFT JOIN agent_acceptance_cases k ON k.campaign_id=c.campaign_id
                        WHERE c.draft_id=? AND c.revision=? AND (? IS NULL OR c.campaign_id=?)
                        AND (? IS NULL OR c.created_at<=?) ORDER BY c.created_at DESC,c.campaign_id DESC,k.case_order LIMIT 101 OFFSET ?""",
                        (oid,owner.get("revision"),campaign,campaign,self.as_of,self.as_of,cursor(args)))]
                self.run_ids.update(row[key] for row in cases[:100] for key in ("baseline_run_id","free_query_run_id","fixed_agent_run_id") if row[key])
                ref = "campaign:" + str(campaign or oid)
                page = page_of(cases,args,100)
            elif "owner_id" in args and kind in ("agent","workflow"):
                table = "agent_run_snapshots" if kind == "agent" else "workflow_run_snapshots"
                with self.state.store._connect() as db:
                    discovered_runs = [dict(r) for r in db.execute(
                        f"SELECT r.run_id,r.status,s.validation_revision AS revision,r.created_at FROM {table} s JOIN runs r ON r.run_id=s.run_id WHERE s.validation_draft_id=? AND (? IS NULL OR r.created_at<=?) ORDER BY r.created_at DESC,r.run_id DESC LIMIT 51 OFFSET ?", (oid,self.as_of,self.as_of,cursor(args)))]
                self.run_ids.update(r["run_id"] for r in discovered_runs[:50])
                page = page_of(discovered_runs,args,50)
            else:
                rows = list(self.linked_runs(cursor(args),51))
                self.run_ids.update(r["run_id"] for r in rows[:50])
                page = page_of(rows,args,50)
        elif name == "offline_check":
            from .work_assistant_candidates import verify_only
            page = verify_only(self.state, owner, args.get("checks"),stop_check=stop_check)
            ref = f"offline:{kind}:{oid}@{owner.get('revision')}"
        elif name in {"object_read", "revision_read", "revision_compare"}:
            if kind not in {"agent", "workflow"}:
                if name != "object_read":
                    raise ValueError("draft_required")
                page = bounded(owner, args)
            else:
                ref = f"{kind}:{oid}@{owner.get('revision')}"
                url = ("/zh/agent-management/?draft=" if kind == "agent" else "/zh/workflows/?view=create&draft=") + quote(oid, safe="")
                if name == "object_read":
                    from .work_assistant_candidates import context as read_context
                    page = read_context(self.state, owner, path=args.get("path"), offset=args.get("offset", 0),
                                        limit=args.get("limit", 6000))
                else:
                    from .work_assistant_candidates import public_revision
                    def material(rev):
                        if type(rev) is not int or not 0 < rev <= owner["revision"]:
                            raise ValueError("unknown_draft_revision")
                        return json.dumps(public_revision(self.state, {**owner, "revision":rev}),
                                          ensure_ascii=False, sort_keys=True, indent=2)
                    if name == "revision_read":
                        revision = args.get("revision")
                        page = bounded(material(revision), args)
                        ref = f"{kind}:{oid}@{revision}"
                    else:
                        left, right = args.get("before"), args.get("after")
                        diff = difflib.unified_diff(material(left).splitlines(), material(right).splitlines(),
                                                    str(left), str(right), lineterm="")
                        page = bounded("\n".join(diff), args)
                        ref = f"{kind}:{oid}@{left}..{right}"
        elif name in {"run_read", "evidence_read"}:
            rid = args.get("run_id")
            if rid not in self.run_ids:
                raise ValueError("run_not_linked_to_context")
            url = "/zh/run/?run=" + quote(rid, safe="")
            section = args.get("section", "summary")
            ref = f"run:{rid}/{section}"
            run = self.state.store.get_run(rid)
            if name == "evidence_read":
                ev = args.get("evidence_ref")
                if (rid, ev) not in self.evidence:
                    raise ValueError("unobserved_evidence_reference")
                from .harness import _bounded_preview
                source_run, source_ref = self.aliases.get((rid,ev), (rid,ev))
                raw, meta = self.state.harness_broker._read_evidence(source_run, source_ref)
                if raw.get("restricted") or raw.get("raw_rows_restricted") or raw.get("rows_redacted") or raw.get("restricted_artifact_ref"):
                    raise ValueError("restricted_evidence_preview")
                value = safe_context({"source": meta, "source_run_id":source_run, "source_ref":source_ref,"preview": _bounded_preview(raw)})
                ref = f"run:{rid}/evidence:{ev}"
            elif section == "summary":
                value = {"run_id": rid, "status": run.status, "created_at": run.created_at, "mode": run.mode,
                         "completed_at": run.completed_at, "error": safe_context(run.error)}
            elif section == "conversation":
                with self.state.store._connect() as db:
                    value = conversation(db, rid)
            elif section == "events":
                start = args.get("after", 0)
                if type(start) is not int or start < 0:
                    raise ValueError("invalid_event_sequence")
                with self.state.store._connect() as db:
                    batch = db.execute("SELECT sequence,event_type,created_at,data_json FROM events WHERE run_id=? AND sequence>? ORDER BY sequence LIMIT 30", (rid, start)).fetchall()
                value = {"events": [{"sequence": r[0], "type": r[1], "time": r[2],
                                     "detail": safe_context({k:v for k,v in json.loads(r[3]).items() if k in {
                                         "code","error","error_code","reason","message","stage","step_id","status","rule_id",
                                         "evidence_ref","evidence_refs","phase","result","child_run_id","path","input_request_id"}})}
                                     for r in batch], "next_after": batch[-1][0] if len(batch) == 30 else None}
                with self.state.store._connect() as db:
                    decisions = {d["id"]:d for d in conversation(db, rid).get("decisions", [])}
                for event in value["events"]:
                    if event["type"] in ("waiting_input", "input_request_consumed"):
                        event["clarification"] = decisions.get(event["detail"].get("input_request_id"))
            elif section == "receipts":
                with self.state.store._connect() as db:
                    rows = db.execute("SELECT tool_name,status,evidence_ref,completed_at FROM harness_tool_calls WHERE run_id=? ORDER BY created_at", (rid,)).fetchall()
                value = [dict(r) for r in rows]
                self.evidence.update((rid, r["evidence_ref"]) for r in rows if r["evidence_ref"])
                for link in self.state.store.list_free_query_evidence_links(rid):
                    value.append({**link,"type":"historical_alias"})
                    self.evidence.add((rid,link["evidence_ref"]))
                    self.aliases[(rid,link["evidence_ref"])] = (link["source_run_id"],link["source_evidence_ref"])
            elif section == "relations":
                with self.state.store._connect() as db:
                    rows = db.execute("SELECT run_id,node_id,status FROM runs WHERE parent_run_id=? ORDER BY created_at", (rid,)).fetchall()
                value = [dict(row) for row in rows]
                self.run_ids.update(row["run_id"] for row in rows)
            elif section == "definition":
                if run.mode == "agent":
                    snap = self.state.store.get_agent_run_snapshot(rid)
                    value = safe_context({k:snap.get(k) for k in ("agent_id","agent_digest","manifest","rules_source","validation_draft_id","validation_revision")},
                                         schema_keys=True,limit=None,collection_limit=None,max_depth=None)
                elif run.mode == "workflow":
                    value = safe_context(self.state.store.get_workflow_snapshot(rid),schema_keys=True,
                                         limit=None,collection_limit=None,max_depth=None)
                else:
                    raise ValueError("frozen_definition_unavailable")
            elif section == "report":
                from .trial_review import projection
                try:
                    snap = self.state.store.get_agent_run_snapshot(rid)
                    report = self.state.store.get_agent_validation_attempt(snap["validation_draft_id"], rid)["report"]
                except KeyError:
                    report = {}
                # Input scope is not needed here; don't expose values without an input schema.
                value = projection(run, report, sensitive_fields=set(run.input))
            else:
                raise ValueError("unknown_run_section")
            page = bounded(value, args)
        elif name == "source_search":
            query = args.get("query")
            if not isinstance(query, str) or not 2 <= len(query.strip()) <= 160:
                raise ValueError("source_query_required")
            matches, skipped = [], []
            skip = cursor(args)
            root, files, source_id = self.source_archive(args.get("run_id"))
            for path in (sorted(root.glob("*.py")) if files is None else (root / n for n in sorted(files))):
                if stop_check:
                    stop_check()
                if files is None and (path.is_symlink() or path.resolve().parent != root):
                    continue
                if path.resolve()!=root / path.name:
                    raise ValueError("source_path_not_observed")
                # Stage this file's hits until we have verified every byte of the archive entry.
                hasher, hits, remaining = hashlib.sha256(), [], skip
                try:
                    with path.open("rb") as stream:
                        for line_no, data in enumerate(stream,1):
                            if line_no%512==0 and stop_check:
                                stop_check()
                            hasher.update(data)
                            if len(matches)+len(hits)>60:
                                if files is None:
                                    break
                                continue
                            line = data.decode("utf-8-sig" if line_no==1 else "utf-8")
                            if query.casefold() in line.casefold():
                                if remaining:
                                    remaining -= 1
                                else:
                                    hits.append({"path":path.name,"line":line_no,"excerpt":line.strip()[:300]})
                except (UnicodeError,OSError) as exc:
                    if isinstance(exc,TimeoutError) or files is not None:
                        raise
                    skipped.append(path.name)
                    continue
                if files is not None and hasher.hexdigest()!=files.get(path.name):
                    raise ValueError("historical_platform_file_mismatch")
                skip = remaining
                if hits:
                    self.source_paths[(source_id,path.name)] = path
                    matches.extend(hits)
                if len(matches) > 60:
                    break
            page = bounded({"matches": matches[:60], "limit": 60, "source":source_id,"skipped":skipped}, args)
            page["next_cursor"] = cursor(args)+60 if len(matches)>60 else None
        elif name == "source_read":
            root, files, source_id = self.source_archive(args.get("run_id"))
            path = self.source_paths.get((source_id,args.get("path")))
            if not path:
                raise ValueError("source_path_not_observed")
            path = root / Path(path).name
            body = self.source_text(path,root,files)
            if "line" in args:
                line = args["line"]
                lines = body.splitlines(keepends=True)
                if type(line) is not int or not 1 <= line <= len(lines) or "offset" in args:
                    raise ValueError("invalid_page")
                args = {**args, "offset":sum(map(len,lines[:line-1]))}
            page = bounded(body, args)
            ref = f"{source_id}:{path.name}@{page['sha256']}"
        elif name in {"public_search","document_search"}:
            public = name == "public_search"
            search = self.docs.public_search if public else self.docs.search
            rows = search(args.get("query",""))[cursor(args):]
            page = page_of(rows,args,12)
            page.update(scope="curated_public" if public else "official_catalog",read_status="index_only")
            if not rows:
                page["hint"] = "No matches on this local page. Try other terms, browse without query/cursor, or use another available source."
        else:
            key = str(args.get("id", ""))
            url, body, links = self.docs.read(key)
            page = {**bounded(body, args), "linked_doc_ids": links, "read_status":"body", "source_type":"public_reference" if urlsplit(url).hostname in PUBLIC_HOSTS else "official_general_reference"}
            ref, label = url, self.docs.pages[key][0]
        source = {"ref": ref, "label": label if label != name else f"{name} · {ref}",
                  "text": dumped(page), **({"url":url} if url else {}),
                  **({"readStatus":"body","sourceType":page["source_type"]} if name=="document_read" else
                     {"readStatus":"index_only","sourceType":page["scope"]} if name in {"public_search","document_search"} else {})}
        self.sources.append(source)
        return {"source": ref, "material": page}


# The test browser below is a platform tool, not a native SDK tool and not a
# general script runner. Its COMPLETE implementation lives in this existing
# per-operation evidence unit. Do not add it to the all-runtime dependency group.

# Offline test-only distribution: pinned release, full tree and explicit provisioning.
TEST_BROWSER_VERSION = "158.0.8127.107"
BROWSER_ARCHIVE_SHA = "8d16d67cab7cd6a45a90af8cb56446c02afad7e5d6f2e3741f026054607b7de8"
BROWSER_TREE_SHA = "10e56f359e7ad137c4f374fedeaa1340294de4c450aabe5ce5c156fca910dd87"


def _verified_browser_files(root):
    if root != root.resolve() or not root.is_dir():
        raise ValueError("work_test_browser_not_installed")
    files, dirs = {}, set()
    for p in root.rglob("*"):
        # lstat detects Windows reparse points on Python 3.11 as well.
        if (p != p.resolve() or p.is_symlink()
                or getattr(p.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("work_test_browser_asset_unverified")
        name = p.relative_to(root).as_posix()
        if p.is_dir():
            dirs.add(name)
        elif p.is_file():
            with p.open("rb") as stream:
                files[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        else:
            raise ValueError("work_test_browser_asset_unverified")
    expected_dirs = {str(d).replace("\\", "/") for n in files for d in Path(n).parents if str(d) != "."}
    digest = hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if digest != BROWSER_TREE_SHA or dirs != expected_dirs:
        raise ValueError("work_test_browser_asset_unverified")
    return root / "chrome-headless-shell.exe"


def test_browser_executable(asset_root):
    return _verified_browser_files(Path(asset_root) / BROWSER_ARCHIVE_SHA)


def stage_test_browser(archive, asset_root):
    """Explicit offline provisioning only, never called by a work turn or GET."""
    root = Path(asset_root).absolute()
    if root != root.resolve():
        raise ValueError("work_test_browser_asset_unverified")
    target = root / BROWSER_ARCHIVE_SHA
    if target.exists():
        return test_browser_executable(root)
    root.mkdir(parents=True, exist_ok=True)
    with Path(archive).open("rb") as raw, tempfile.TemporaryDirectory(dir=root) as tmp:
        if hashlib.file_digest(raw, "sha256").hexdigest() != BROWSER_ARCHIVE_SHA:
            raise ValueError("work_test_browser_archive_unverified")
        raw.seek(0)
        staging = Path(tmp) / "bundle"
        with zipfile.ZipFile(raw) as z:
            for entry in z.infolist():
                parts = entry.filename.split("/")
                if (parts[0] != "chrome-headless-shell-win64" or len(parts) < 2
                        or any(x in ("", ".", "..") or ":" in x or "\\" in x for x in parts)
                        or stat.S_ISLNK(entry.external_attr >> 16)):
                    raise ValueError("work_test_browser_archive_unverified")
                dest = staging.joinpath(*parts[1:])
                dest.parent.mkdir(exist_ok=True, parents=True)
                with z.open(entry) as src, dest.open("xb") as out:
                    shutil.copyfileobj(src, out)
        _verified_browser_files(staging)
        staging.rename(target)
    return test_browser_executable(root)


# Windows transport: two inherited private pipes, atomic Job membership, no CDP port.
class _Startup(ctypes.Structure):
    _fields_ = [("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR),
                ("title", w.LPWSTR), *[(n, w.DWORD) for n in
                ("x", "y", "cx", "cy", "cols", "rows", "fill", "flags")],
                ("show", w.WORD), ("size", w.WORD), ("bytes", ctypes.c_void_p),
                ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE)]


class _Extended(ctypes.Structure):
    _fields_ = [("startup", _Startup), ("attributes", ctypes.c_void_p)]


class _Process(ctypes.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


def _spawn_private_chromium(job, profile, rd, wr, exe):
    import msvcrt
    k = job.kernel
    ptr, size = ctypes.c_void_p, ctypes.c_size_t
    k.InitializeProcThreadAttributeList.argtypes = [ptr, w.DWORD, w.DWORD, ctypes.POINTER(size)]
    k.UpdateProcThreadAttribute.argtypes = [ptr, w.DWORD, size, ptr, size, ptr, ptr]
    k.DeleteProcThreadAttributeList.argtypes = [ptr]
    k.CreateProcessW.argtypes = [w.LPCWSTR, w.LPWSTR, ptr, ptr, w.BOOL, w.DWORD, ptr,
                                 w.LPCWSTR, ctypes.POINTER(_Extended), ctypes.POINTER(_Process)]
    length = size()
    k.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(length))
    buf = ctypes.create_string_buffer(length.value)
    def checked(ok):
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
    checked(k.InitializeProcThreadAttributeList(buf, 2, 0, ctypes.byref(length)))
    null = None
    try:
        null = os.open(os.devnull, os.O_RDWR)
        handles = (w.HANDLE * 3)(msvcrt.get_osfhandle(null), msvcrt.get_osfhandle(rd), msvcrt.get_osfhandle(wr))
        jobs = (w.HANDLE * 1)(job.handle)
        for key, values in ((0x20002, handles), (0x2000D, jobs)):  # HANDLE_LIST, JOB_LIST
            checked(k.UpdateProcThreadAttribute(buf, 0, key, values, ctypes.sizeof(values), None, None))
        si, pi = _Extended(), _Process()
        si.startup.cb, si.attributes = ctypes.sizeof(si), ctypes.addressof(buf)
        # Chromium's portable pipe transport uses CRT fds 3/4. Without the CRT
        # table a Windows child may start normally but never service the pipe.
        si.startup.flags = 0x100
        si.startup.stdin = si.startup.stdout = si.startup.stderr = handles[0]
        packed = struct.pack("<I", 5) + bytes((65, 65, 65, 9, 9)) + struct.pack("5P", *([handles[0]]*3), *handles[1:])
        crt = ctypes.create_string_buffer(packed)
        si.startup.size, si.startup.bytes = len(packed), ctypes.addressof(crt)
        flags = ["--headless", "--disable-gpu", "--remote-debugging-pipe", "--enable-automation",
                 f"--user-data-dir={profile / 'profile'}", "--no-first-run", "--no-default-browser-check",
                 "--disable-background-networking", "--disable-component-update", "--disable-sync",
                 "--disable-extensions", "--disable-breakpad", "--disable-crash-reporter",
                 "--disable-default-apps", "--disable-domain-reliability", "--disable-client-side-phishing-detection",
                 "--disable-features=MediaRouter,OptimizationHints", "--no-pings", "--proxy-server=127.0.0.1:9",
                 "--host-resolver-rules=MAP * ~NOTFOUND", "--proxy-bypass-list=<-loopback>",
                 "--force-webrtc-ip-handling-policy=disable_non_proxied_udp", "--disable-quic", "about:blank"]
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "SystemDrive") if k in os.environ}
        env.update({k: str(profile) for k in ("TMP", "TEMP", "LOCALAPPDATA", "APPDATA", "USERPROFILE")})
        block = ctypes.create_unicode_buffer("\0".join(f"{k}={v}" for k, v in sorted(env.items())) + "\0")
        cmd = ctypes.create_unicode_buffer(subprocess.list2cmdline([str(exe), *flags]))
        for h in handles:
            os.set_handle_inheritable(h, True)
        checked(k.CreateProcessW(str(exe), cmd, None, None, True, 0x08080400, block, str(profile),
                                 ctypes.byref(si), ctypes.byref(pi)))
        k.CloseHandle(pi.thread)
        k.CloseHandle(pi.process)
    finally:
        k.DeleteProcThreadAttributeList(buf)
        if null is not None:
            os.close(null)


class PrivateChromium:
    def __init__(self, asset_root):
        if os.name != "nt":
            raise ValueError("work_test_browser_not_supported")
        self.exe = test_browser_executable(asset_root)
        self.job = WindowsJob()
        self.profile = self.writer = self.reader = None
        self.results, self.sequence = queue.Queue(16), 0
        self.broker = None
        self.send_lock = threading.Lock()
        self._closing = threading.Event()

    def start(self):
        self.profile = tempfile.TemporaryDirectory(prefix="sapba-private-browser-")
        fds = []
        try:
            fds.extend(os.pipe())
            fds.extend(os.pipe())
            _spawn_private_chromium(self.job, Path(self.profile.name), fds[0], fds[3], self.exe)
            self.writer = os.fdopen(fds[1], "wb", buffering=0)
            fds[1] = None
            reader = os.fdopen(fds[2], "rb", buffering=0)
            fds[2] = None
            self.reader = threading.Thread(target=self._receive, args=(reader,), daemon=True)
            self.reader.start()
        finally:
            for fd in fds:
                if fd is not None:
                    os.close(fd)

    def _receive(self, reader):
        try:
            with reader:
                # On Windows EOF can lag behind an empty job. Read only
                # available bytes so close can also wake an idle pipe reader.
                import msvcrt
                handle = w.HANDLE(msvcrt.get_osfhandle(reader.fileno()))
                peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
                available = w.DWORD()
                buffer = b""
                while not self._closing.is_set():
                    if not peek(handle, None, 0, None, ctypes.byref(available), None):
                        break
                    if not available.value:
                        self._closing.wait(.01)
                        continue
                    chunk = reader.read(min(16384, available.value))
                    if not chunk:
                        break
                    frames = (buffer + chunk).split(b"\0")
                    buffer = frames.pop()
                    if len(buffer) > 262144:
                        break
                    for frame in frames:
                        obj = json.loads(frame)
                        if obj.get("method") == "Fetch.requestPaused" and self.broker:
                            # Negative command IDs are acknowledgements to the private
                            # fetch broker, never replies to an assistant command.
                            self._send(self.broker(obj))
                        elif obj.get("id", 0) > 0:
                            self.results.put_nowait(obj)
        except (OSError, ValueError, queue.Full):
            pass
        finally:
            try:
                self.results.put_nowait(None)
            except queue.Full:
                pass

    def _send(self, msg):
        raw = memoryview(json.dumps(msg, separators=(",", ":")).encode() + b"\0")
        with self.send_lock:
            while raw:
                n = self.writer.write(raw)
                if not n: raise OSError("private browser pipe closed")
                raw = raw[n:]

    def call(self, method, params=None, *, session=None, check=None):
        self.sequence += 1
        msg = {"id": self.sequence, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        self._send(msg)
        until = time.monotonic() + 10
        while time.monotonic() < until:
            if check:
                check()
            try:
                msg = self.results.get(timeout=.05)
            except queue.Empty:
                continue
            if not msg or msg.get("id") != self.sequence or "error" in msg:
                raise RuntimeError("work_test_browser_protocol_failed")
            return msg["result"]
        raise RuntimeError("work_test_browser_no_response")

    def close(self):
        self._closing.set()
        if self.job.handle:
            if not self.job.empty():
                self.job.terminate()
            end = time.monotonic() + 4
            while not self.job.empty():
                if time.monotonic() >= end:
                    raise RuntimeError("work_test_browser_cleanup_unconfirmed")
                time.sleep(.04)
            self.job.close()
        if self.reader:
            self.reader.join(1)
            if self.reader.is_alive():
                raise RuntimeError("work_test_browser_cleanup_unconfirmed")
        if self.writer:
            self.writer.close()
            self.writer = None
        if self.profile:
            # Windows can briefly retain profile file locks after the last job
            # member exits. Never release the maintenance barrier on a timeout.
            until = time.monotonic() + 3
            while True:
                try:
                    self.profile.cleanup()
                    break
                except PermissionError:
                    if time.monotonic() >= until:
                        raise
                    time.sleep(.05)
            self.profile = None


# Fixed page and conversation-bound lease. No user-supplied scripts or addresses.
_SCRIPT = """
const nonce=()=>Array.from(crypto.getRandomValues(new Uint8Array(16)),x=>x.toString(16).padStart(2,'0')).join('');
const out=document.querySelector('output');
out.dataset.session=nonce();
document.querySelector('button').addEventListener('click',e=>{
  out.textContent=String(Number(out.textContent)+1);
  out.dataset.receipt=nonce(); out.dataset.trusted=String(e.isTrusted);
});
"""
_HASH = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
_HTML = (f"""<!doctype html><meta http-equiv="Content-Security-Policy" content="default-src 'none'; """
         f"""script-src 'sha256-{_HASH}'; base-uri 'none'; form-action 'none'">"""
         f"<title>Work assistant test</title><button>Record click</button><output>0</output><script>{_SCRIPT}</script>")
_READ = """(()=>{const o=document.querySelector('output');return {url:location.href,
 session:o.dataset.session,count:Number(o.textContent),receipt:o.dataset.receipt||null,trusted:o.dataset.trusted==='true'}})()"""
_BOX = """(()=>{const r=document.querySelector('button').getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()"""


class TestPage:
    def __init__(self, asset_root):
        self.chrome = PrivateChromium(asset_root)
        self.session = None

    def call(self, method, params, check):
        return self.chrome.call(method, params, session=self.session, check=check)

    def start(self, check):
        self.start_target(check)
        frame = self.call("Page.getFrameTree", {}, check)["frameTree"]["frame"]["id"]
        self.call("Page.setDocumentContent", {"frameId": frame, "html": _HTML}, check)

    def start_target(self, check):
        self.chrome.start()
        ctx = self.call("Target.createBrowserContext", {"disposeOnDetach": True}, check)["browserContextId"]
        self.call("Browser.setDownloadBehavior", {"behavior": "deny", "browserContextId": ctx}, check)
        target = self.call("Target.createTarget", {"url": "about:blank", "browserContextId": ctx}, check)["targetId"]
        self.session = self.call("Target.attachToTarget", {"targetId": target, "flatten": True}, check)["sessionId"]
        self.call("Network.enable", {}, check)
        self.call("Network.setBlockedURLs", {"urls": ["*"]}, check)
        self.call("Network.emulateNetworkConditions",
                  {"offline": True, "latency": 0, "downloadThroughput": 0, "uploadThroughput": 0}, check)

    def observe(self, check):
        data = self.evaluate(_READ, check)
        if (data.get("url") != "about:blank" or not re.fullmatch("[a-f0-9]{32}", data.get("session", ""))
                or type(data.get("count")) is not int or data["count"] < 0
                or (data["count"] == 0 and (data["receipt"] is not None or data["trusted"] is not False))
                or (data["count"] and (not re.fullmatch("[a-f0-9]{32}", data.get("receipt") or "")
                                       or data["trusted"] is not True))):
            raise RuntimeError("work_test_browser_dom_unverified")
        return {"source_type": "isolated_test_page", **{k: v for k, v in data.items() if k != "url"}}

    def evaluate(self, fixed, check):
        reply = self.call("Runtime.evaluate", {"expression": fixed, "returnByValue": True}, check)
        if "exceptionDetails" in reply or "value" not in reply["result"]:
            raise RuntimeError("work_test_browser_dom_unverified")
        return reply["result"]["value"]

    def click(self, check):
        before = self.observe(check)
        point = self.evaluate(_BOX, check)
        for event, buttons in (("mousePressed", 1), ("mouseReleased", 0)):
            self.call("Input.dispatchMouseEvent", {**point, "type": event, "button": "left",
                                                   "buttons": buttons, "clickCount": 1}, check)
        after = self.observe(check)
        if (before["session"] != after["session"] or before["receipt"] == after["receipt"]
                or after["count"] != before["count"] + 1):
            raise RuntimeError("work_test_browser_click_unconfirmed")
        return after

    def close(self):
        self.chrome.close()


# The profile, file namespace and in-memory API below belong to ONE lease.
# The preview never starts an editable node script or forwards an HTTP request.
FRONTEND_ARCHIVE_SHA = "434b4b6c61ae19619d26386e5b0f375681d52bc5ad353abd5767b68ddfde7fe4"
FRONTEND_SITE = "bd376480acff861f7ec28348755cf2d707edc9975f1816454d05da699e731316"
FRONT_SOURCE_SHA = "09a599361859bcc63c8d36de75da7152cb34b23ad4baad17daa2c89b53ade976"
FRONT_COMPILER_SHA = "0cc1654dfab66ebac84151c14b959f657ed2293b379acef4739ff086dba05ef9"
FRONT_BROKER_SHA = "e66adcf9e26a8a7aa078154eb3e7a75d4acce208d4fa04a3fde22cf9e35b9dce"
_FRONT_ORIGIN = "https://sapba-preview.invalid"
_FRONT_API = b"http://127.0.0.1:8765"
_FRONT_CSP = ("sandbox allow-scripts allow-same-origin allow-forms; default-src 'none'; "
              "script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
              "font-src 'self'; connect-src 'self'; frame-src 'none'; worker-src 'none'; object-src 'none'; "
              "base-uri 'none'; form-action 'none'; frame-ancestors 'none'; webrtc 'block'")
_FRONT_SCRIPT = re.compile(rb"<script\b(?=[^>]*\bis:inline\b)[^>]*>(.*?)</script>", re.S)
_FRONT_ROUTE = re.compile(r"/(?:zh|en)/(?:[a-zA-Z0-9_-]+/)*(?:\?(?:section=(?:history|runtime)(?:&provider=(?:codex|workbuddy))?|run=preview|view=create&draft=preview&step=review|draft=preview(?:&step=(?:purpose|compose|logic|io))?))?\Z")


def _front_sha(b):
    return hashlib.sha256(b).hexdigest()

def _build_verified_front(root,snapshot,check):
    """Load fixed, hash-bound platform code only. Component bytes are *data*
    here; only the low-privilege compiler subprocess can execute them."""
    import io
    import types
    p=root/("broker-"+FRONT_BROKER_SHA+".zip")
    if p.resolve()!=p.absolute() or not p.is_file() or p.stat().st_size>128*1024:
        raise ValueError("work_frontend_build_broker_unavailable")
    raw=p.read_bytes()
    if _front_sha(raw)!=FRONT_BROKER_SHA:raise ValueError("work_frontend_build_broker_unverified")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if sorted(z.namelist())!=["broker.py","build.mjs","winjob.py"]:raise ValueError("work_frontend_build_broker_unverified")
        compiler_entry=z.read("build.mjs")
        fixed=[]
        for name in ("winjob.py","broker.py"):
            module=types.ModuleType("sapba_sealed_"+name[:-3])
            exec(compile(z.read(name),"<verified-build-tool>/"+name,"exec"),module.__dict__)
            fixed.append(module)
    native,broker=fixed
    return broker.build(native,root/("compiler-"+FRONT_COMPILER_SHA+".zip"),FRONT_COMPILER_SHA,snapshot,check,compiler_entry)

def _verified_site(data_root):
    """Materialize a private preview from the same immutable pair as site activation.
    No path, file, or project script is selected by the model. A former test zip
    is never a production fallback, even if it happens to be on disk.
    """
    from . import publication_site as site
    from .site_release import SiteReleaseError
    data = Path(data_root).absolute()
    try:
        key, proof, bundle, _ = site.approved_inputs(data, data.parent)
        dist = data/"site-builds"/key/"dist"
        raw = {}
        hashes = {}
        for p in dist.rglob("*"):
            if p.is_file():
                name = p.relative_to(dist).as_posix()
                value = site._safe(dist,name).read_bytes()
                hashes[name] = _front_sha(value)
                if re.fullmatch(r"(?:en|zh)/(?:[a-zA-Z0-9_-]+/)*index\.html|_astro/[\w.-]+\.(?:js|css|woff2|svg)",name):
                    raw["dist/"+name] = value
        if site._digest(hashes)!=proof["dist_digest"]:
            raise ValueError("work_frontend_active_build_mismatch")
        needed = {"site/astro.config.mjs","site/tsconfig.json","site/package.json","site/package-lock.json",
                  "site/scripts/agent-presentation.mjs","config/agent-presentation-contract.json",
                  "site/src/generated/agents.ts","site/src/components/WorkAssistant.tsx"}
        sources = {}
        for name,h in proof["inputs"].items():
            if name not in needed and not name.startswith(("site/src/","site/lib/")):
                continue
            value = site._safe(bundle,name).read_bytes()
            if _front_sha(value)!=h:
                raise ValueError("work_frontend_build_source_unverified")
            sources[name] = value
            if re.fullmatch(r"site/src/components/[\w-]+\.astro",name):
                for block in _FRONT_SCRIPT.findall(value.replace(b"\r\n",b"\n")):
                    if len(block.strip())>40 and any(block.strip() in body for k,body in raw.items() if k.endswith(".html")):
                        raw[name] = value
                        break
        if not needed <= sources.keys() or not all(f"dist/{lang}/settings/index.html" in raw for lang in ("zh","en")):
            raise ValueError("work_frontend_build_source_unavailable")
        if site._active(data)[0]!=key:
            raise ValueError("work_frontend_active_build_mismatch")
        return key,proof["dist_digest"],proof["bundle"],raw,sources
    except (KeyError,OSError,TypeError,SiteReleaseError,json.JSONDecodeError) as exc:
        raise ValueError("work_frontend_site_binding_unavailable") from exc


class FrontCopy:
    def __init__(self, root, *, verified=None):
        self.asset_root=Path(root)
        self.inputs=None
        self.component_changes={}
        self.compiled=None
        self.build_receipt=None
        if verified:
            self.site,self.build_sha,self.input_sha,self.base,self.inputs = verified
        else:
            # Explicit offline fixtures only; production always passes verified inputs.
            self.build_sha,self.input_sha = FRONTEND_ARCHIVE_SHA,FRONT_SOURCE_SHA
            archive = Path(root) / ("frontend-" + FRONTEND_ARCHIVE_SHA + ".zip")
            if not archive.is_file() or archive.resolve() != archive.absolute() or archive.stat().st_size > 24*1024**2:
                raise ValueError("work_frontend_verified_build_unavailable")
            with archive.open("rb") as f:
                if hashlib.file_digest(f,"sha256").hexdigest() != FRONTEND_ARCHIVE_SHA:
                    raise ValueError("work_frontend_archive_unverified")
                f.seek(0)
                with zipfile.ZipFile(f) as z:
                    manifest=json.loads(z.read("manifest.json"))
                    if manifest.get("site")!=FRONTEND_SITE or set(z.namelist()) != set(manifest["files"]) | {"manifest.json"}:
                        raise ValueError("work_frontend_archive_unverified")
                    self.base={k:z.read(k) for k in manifest["files"]}
                    if any(_front_sha(v)!=manifest["files"][k] for k,v in self.base.items()):
                        raise ValueError("work_frontend_archive_unverified")
            self.site = manifest["site"]
        self.changed = {}
        self.served = {}
        self.route = self.rendered = None
        self.retention = 30
        self.receipts = []
        self.missing = set()

    def get(self, k):
        return self.changed[k] if k in self.changed else self.base[k]

    def inputs_for_build(self):
        if self.inputs is None:
            import io
            p=self.asset_root/("source-"+FRONT_SOURCE_SHA+".zip")
            if p.resolve()!=p.absolute() or not p.is_file() or p.stat().st_size>16*1024**2:
                raise ValueError("work_frontend_build_source_unavailable")
            raw=p.read_bytes()
            if _front_sha(raw)!=FRONT_SOURCE_SHA:raise ValueError("work_frontend_build_source_unverified")
            with zipfile.ZipFile(io.BytesIO(raw)) as z:self.inputs={k:z.read(k) for k in z.namelist()}
        return self.inputs

    def component(self,args):
        sources=self.inputs_for_build()
        files=sorted(k for k in sources if re.fullmatch(r"site/src/components/[\w-]+\.(?:astro|tsx)",k))
        if args["action"]=="components":
            return {"source_type":"isolated_component_index","files":[k for k in files if args.get("find","").lower() in k.lower()]}
        k=args["file"]
        if k not in files: raise ValueError("work_frontend_component_not_packaged")
        raw=self.component_changes.get(k,sources[k]);sha=_front_sha(raw)
        if args["action"]=="component":
            return {"source_type":"isolated_component_code",**_code_page(k,raw,args)}
        if self.changed:raise ValueError("work_frontend_mixed_edit_modes")
        if sha!=args["sha256"]:raise ValueError("work_frontend_edit_stale")
        old,new=args["find"].encode(),args["replace"].encode()
        if not old or old==new or raw.count(old)!=1:raise ValueError("work_frontend_edit_not_unique")
        data=raw.replace(old,new);changes=dict(self.component_changes)
        if data==sources[k]:changes.pop(k,None)
        else:changes[k]=data
        if sum(map(len,changes.values()))>2*1024**2:raise ValueError("work_frontend_edit_budget")
        self.component_changes=changes;self.compiled=self.build_receipt=self.rendered=None
        return {"source_type":"isolated_component_edit","file":k,"sha256":_front_sha(data),"requires_build":bool(changes)}

    def rebuild(self, check):
        if not self.component_changes or self.changed:raise ValueError("work_frontend_no_component_candidate")
        if self.build_receipt:return self.build_receipt
        snapshot={**self.inputs_for_build(),**self.component_changes}
        source_digest=_front_sha(dumped([self.input_sha,sorted((k,_front_sha(v)) for k,v in self.component_changes.items())]).encode())
        dist,proof=_build_verified_front(self.asset_root,snapshot,check)
        required={k for k in self.base if k.endswith("/index.html")}
        if not required or not required<=dist.keys() or not any(k.endswith(".js") for k in dist):
            raise ValueError("work_frontend_build_incomplete")
        output_digest=_front_sha(dumped(sorted((k,_front_sha(v)) for k,v in dist.items())).encode())
        if check:check()
        self.compiled=dist
        self.build_receipt={"source_type":"isolated_frontend_build","compiler":FRONT_COMPILER_SHA,"site":self.site,
            "source_digest":source_digest,"output_digest":output_digest,"pages":len(required),"changed":sorted(self.component_changes),**proof}
        return self.build_receipt

    def revision(self):
        if self.build_receipt:return _front_sha(dumped(self.build_receipt).encode())
        return _front_sha(dumped([self.build_sha, sorted((k,_front_sha(v)) for k,v in self.changed.items())]).encode())

    def select(self, route):
        if self.component_changes and self.compiled is None:raise ValueError("work_frontend_component_build_required")
        if not _FRONT_ROUTE.fullmatch(route) or self.document(route) not in (self.compiled if self.compiled is not None else self.base):
            raise ValueError("work_frontend_route_not_packaged")
        self.missing.clear()
        self.route, self.served = route, self.changed.copy()

    @staticmethod
    def document(route):
        return "dist" + route.split("?")[0] + "index.html"

    def code(self, args):
        k = args["file"]
        if self.component_changes:raise ValueError("work_frontend_mixed_edit_modes")
        if k not in self.base or not k.endswith((".astro",".js",".css",".html")):
            raise ValueError("work_frontend_file_not_packaged")
        raw = self.get(k)
        if args["action"] == "code":
            return _code_page(k,raw,args)
        if self.component_changes:raise ValueError("work_frontend_mixed_edit_modes")
        if args["sha256"] != _front_sha(raw): raise ValueError("work_frontend_edit_stale")
        before, after = args["find"].encode(), args["replace"].encode()
        if not before or before==after or raw.count(before)!=1: raise ValueError("work_frontend_edit_not_unique")
        edits={k:raw.replace(before,after)}
        if k.endswith(".astro"):
            if b"</script" in after.lower() or b"\r" in after:
                raise ValueError("work_frontend_source_requires_build")
            fragment=next((m[1].strip() for m in _FRONT_SCRIPT.finditer(raw.replace(b"\r\n",b"\n"))
                           if before in m[1].strip()), None)
            if not fragment: raise ValueError("work_frontend_source_requires_build")
            for dest in self.base:
                if dest.endswith(".html") and fragment in self.get(dest):
                    edits[dest]=self.get(dest).replace(fragment,fragment.replace(before,after))
            if self.document(self.route) not in edits: raise ValueError("work_frontend_source_requires_build")
        merged={k:v for k,v in {**self.changed,**edits}.items() if v!=self.base[k]}
        if sum(map(len,merged.values()))>6*1024**2:
            raise ValueError("work_frontend_edit_budget")
        self.changed=merged; self.rendered=None
        return {"file":k,"sha256":_front_sha(edits[k]),"changed":sorted(edits),"revision":self.revision(),"reopen_required":True}

    def sources(self):
        if self.compiled is not None:return [self.document(self.route),*sorted(self.component_changes)]
        doc=self.document(self.route); html=self.get(doc)
        return [doc]+[k for k in self.base if (
            k.endswith(".astro") and any(m[1].strip() in html for m in _FRONT_SCRIPT.finditer(self.get(k).replace(b"\r\n",b"\n")))
            or k.startswith("dist/_astro/") and k[4:].encode() in html)]

    def response(self, url, method, data, resource):
        # No network fallback, even for unavailable API fixtures. No cookies, live
        # data, credentials, CORS reflection or user-controlled filesystem paths.
        if not self.route or not url.startswith(_FRONT_ORIGIN+"/"): return None
        if self.component_changes and self.compiled is None:return None
        path=url[len(_FRONT_ORIGIN):]
        if resource in ("Fetch","XHR") and method=="GET" and re.fullmatch(r"/api/work-assistant/sessions/[A-Za-z0-9_-]{1,100}",path):
            return 404,"application/json",b'{"detail":"no saved synthetic session"}'
        if path == "/api/system/free-query-history" and resource in ("Fetch","XHR") and method in ("GET","PUT"):
            if method == "PUT":
                try:
                    obj=json.loads(data) if len(data)<=96 else None
                    if (not isinstance(obj,dict) or set(obj)!={"retention_days"} or
                        type(obj["retention_days"]) is not int or not 1<=obj["retention_days"]<=2**31-1): raise ValueError()
                except (TypeError,ValueError):
                    return 400,"application/json",b'{"detail":"invalid synthetic input"}'
                self.retention=obj["retention_days"]
                self.receipts=(self.receipts+[self.retention])[-8:]
            return 200,"application/json",dumped({"retention_days":self.retention}).encode()
        if (method=="PUT" and resource in ("Fetch","XHR") and path=="/api/authoring/agents/preview/ui-state"
                and path in getattr(self,"fixtures",{})):
            try:
                body = json.loads(data)
                if set(body) != {"lastStep"} or body["lastStep"] not in ("purpose","io","logic","trial","acceptance","publish"):
                    raise ValueError
            except (TypeError,ValueError,KeyError):
                return 400,"application/json",b'{"detail":"invalid synthetic step"}'
            self.fixtures[path] = {"lastStep":body["lastStep"]}
            return 200,"application/json",dumped(self.fixtures[path]).encode()
        if method=="GET" and resource in ("EventSource","XHR","Fetch") and path.partition("?")[0] in (
                "/api/runs/preview/events", "/api/authoring/agents/preview/conversation/events"):
            # A terminal preview has no live SSE writer. 204 prevents reconnection.
            return 204,"text/event-stream",b""
        if method=="GET" and resource in ("Fetch","XHR") and path.partition("?")[0] in getattr(self,"fixtures",{}):
            return 200,"application/json",dumped(self.fixtures[path.partition("?")[0]]).encode()
        if path.startswith("/api/"):
            # Path only (no query, submitted content or credentials).
            bare=path.partition("?")[0]
            if len(self.missing)<12 and re.fullmatch(r"/api/[A-Za-z0-9_/-]{1,100}",bare):
                self.missing.add(bare)
            return 503,"application/json",b'{"detail":"synthetic fixture unavailable"}'
        if method!="GET": return None
        if resource=="Document":
            if path!=self.route: return None
            key=self.document(path)
        else:
            if not re.fullmatch(r"/_astro/[\w.-]+\.(?:js|css|woff2|svg)",path): return None
            key="dist"+path
        store=self.compiled if self.compiled is not None else self.base
        if key not in store: return None
        ext=key.rsplit(".",1)[1]
        body=store[key] if self.compiled is not None else self.served.get(key,store[key])
        if ext in ("html","js"): body=body.replace(_FRONT_API,_FRONT_ORIGIN.encode())
        return 200,{"html":"text/html; charset=utf-8","js":"text/javascript; charset=utf-8",
                    "css":"text/css; charset=utf-8","woff2":"font/woff2","svg":"image/svg+xml"}[ext],body


_FRONT_SCENE = """(op,key)=>{
  const clean=t=>(t||'').replace(/\\s+/g,' ').trim().slice(0,160);
  const shown=e=>e.checkVisibility({visibilityProperty:true,opacityProperty:true}) && e.getClientRects().length && !e.closest('[inert]');
  const items=[...document.querySelectorAll('button,input,textarea,a[href],select')].filter(e=>shown(e)&&
    (!e.matches('input')||['text','search','number','button','submit'].includes(e.type))&&
    !/pass(word)?|secret|token|credential/i.test((e.id||'')+' '+(e.name||'')+' '+(e.getAttribute('autocomplete')||'')));
  const keyOf=e=>e.localName+':'+clean(e.id||e.getAttribute('aria-label')||
    e.closest('[data-draft-ref]')?.dataset.draftRef||e.closest('[data-workflow-ref]')?.dataset.workflowRef||
    e.innerText||e.name||e.getAttribute('placeholder'));
  if(!globalThis.__sapbaReceipt){
    const r=globalThis.__sapbaReceipt={clicks:0,inputs:0};
    for(const [evt,name] of [['click','clicks'],['input','inputs']]){
      addEventListener(evt,e=>{if(e.isTrusted){r[name]++;r[name+'Key']=keyOf(e.target.closest('button,input,textarea,a,select')||e.target);}},true);
    }
  }
  if(op==='read')return {url:location.href,title:document.title,ready:document.readyState,
    hydrating:document.querySelectorAll('astro-island[client="load"][ssr]').length,
    controls:items.slice(0,80).map(e=>({control:keyOf(e),disabled:!!e.disabled,...(e.matches('input,textarea,select')?{value:e.value.slice(0,180)}:{})})),
    status:[...document.querySelectorAll('[role=status],[role=alert],output,[aria-live]')].filter(shown).map(e=>clean(e.innerText)).filter(Boolean).slice(0,12),
    text:document.body.innerText.replace(/\\s+/g,' ').slice(0,800), events:{...globalThis.__sapbaReceipt}};
  const matches=items.filter(e=>keyOf(e)===key);
  if(matches.length!==1||matches[0].disabled)return null;
  const e=matches[0];if(op==='input'&&(!e.matches('input:not([type=button]):not([type=submit]),textarea')||e.readOnly))return null;
  e.scrollIntoView({block:'center',behavior:'instant'});const r=e.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;
  if(!e.contains(document.elementFromPoint(x,y)))return null;
  if(op==='input')e.focus();
  return {x,y};
}"""


class FrontendPage(TestPage):
    def __init__(self, asset_root, *, verified=None):
        self.copy=FrontCopy(asset_root,verified=verified)
        super().__init__(asset_root)
        self.world=None; self.requests=0; self.actions=0

    def intercept(self, event):
        p=event["params"]; req=p["request"]; self.requests+=1
        msg={"id":-self.requests,"sessionId":event["sessionId"],"method":"Fetch.failRequest",
             "params":{"requestId":p["requestId"],"errorReason":"BlockedByClient"}}
        if self.requests>3500 or self.session!=event["sessionId"]: return msg
        reply=self.copy.response(req.get("url",""),req.get("method",""),req.get("postData",""),p.get("resourceType"))
        if reply:
            status,mime,raw=reply
            headers={"Content-Type":mime,"Cache-Control":"no-store","Content-Security-Policy":_FRONT_CSP,
                     "X-Content-Type-Options":"nosniff","Referrer-Policy":"no-referrer",
                     "Permissions-Policy":"camera=(), microphone=(), geolocation=(), usb=(), serial=(), display-capture=()"}
            msg.update(method="Fetch.fulfillRequest",params={"requestId":p["requestId"],"responseCode":status,
                       "responseHeaders":[{"name":k,"value":v} for k,v in headers.items()],"body":base64.b64encode(raw).decode()})
        return msg

    def start(self, check):
        self.start_target(check)
        self.chrome.broker=self.intercept
        self.call("Fetch.enable",{"patterns":[{"urlPattern":"*","requestStage":"Request"}]},check)
        # Offline emulation stays on. Fulfilment is exclusively via inherited
        # pipes. Even localhost is neither a direct address nor a proxy bypass.
        self.call("Network.setBlockedURLs",{"urls":["http:*","file:*","ftp:*","ws:*","wss:*","filesystem:*"]},check)
        self.call("Network.setBypassServiceWorker",{"bypass":True},check)
        self.call("Page.enable",{},check)
        self.call("Page.setInterceptFileChooserDialog",{"enabled":True},check)
        self.call("Page.setLifecycleEventsEnabled",{"enabled":True},check)
        self.call("Emulation.setDeviceMetricsOverride",{"width":1000,"height":840,"deviceScaleFactor":1,"mobile":False},check)

    def scene(self, op, control, check):
        params={"expression":"("+_FRONT_SCENE+")("+json.dumps(op)+","+json.dumps(control)+")","contextId":self.world,
                "returnByValue":True}
        r=self.call("Runtime.evaluate",params,check)
        if "exceptionDetails" in r or "value" not in r["result"]: raise RuntimeError("work_frontend_dom_unverified")
        return r["result"]["value"]

    def navigate(self, route, check):
        requested = route
        # The settings router adds its selected provider on BOTH tabs.
        # Pin that exact synthetic address before loading; reject any other redirect.
        if route.endswith(("/settings/?section=runtime","/settings/?section=history")):
            sdk = getattr(self.copy,"fixtures",{}).get("/api/system/sdk-runtimes",{})
            if sdk.get("default_provider_id") in ("codex","workbuddy"):
                route += "&provider=" + sdk["default_provider_id"]
        self.copy.select(route); self.copy.rendered=None
        self.requested_route = requested
        url=_FRONT_ORIGIN+route
        reply=self.call("Page.navigate",{"url":url},check)
        if reply.get("errorText") or not reply.get("frameId"): raise RuntimeError("work_frontend_navigation_failed")
        until=time.monotonic()+8
        while time.monotonic()<until:
            if check: check()
            frame=self.call("Page.getFrameTree",{},check)["frameTree"]["frame"]
            if frame.get("url")==url:
                self.world=self.call("Page.createIsolatedWorld",{"frameId":frame["id"],"worldName":"sapba-inspector"},check)["executionContextId"]
                scene=self.scene("read","",check)
                if scene and scene["ready"]=="complete" and scene["title"] and (
                        not self.copy.build_receipt or not scene["hydrating"]):
                    self.copy.rendered=self.copy.revision()
                    return self.observe(check)
            time.sleep(.03)
        raise RuntimeError("work_frontend_page_not_ready")

    def observe(self, check):
        if self.copy.rendered is None: raise ValueError("work_frontend_reopen_after_edit")
        s=self.scene("read","",check)
        if s.pop("url",None)!=_FRONT_ORIGIN+self.copy.route: raise RuntimeError("work_frontend_navigation_changed")
        return {"source_type":"isolated_sapba_frontend","site":self.copy.site,"build":self.copy.build_sha,
                "route":self.requested_route,"rendered_route":self.copy.route,"revision":self.copy.rendered,"files":self.copy.sources(),
                **({"compiled":self.copy.build_receipt} if self.copy.build_receipt else {}),
                "synthetic_history_writes":list(self.copy.receipts),"missing_fixtures":sorted(self.copy.missing),**s}

    def perform(self, args, check):
        a=args["action"]
        if a=="open_frontend": return self.navigate(args["route"],check)
        if a in ("component","components","component_edit"):return self.copy.component(args)
        if a=="build":return self.copy.rebuild(check)
        if a in ("code","edit"): return {"source_type":"isolated_frontend_code",**self.copy.code(args)}
        before=self.observe(check)
        if a in ("read","handoff"): return before
        if a == "scroll":
            self.call("Input.dispatchMouseEvent",{"type":"mouseWheel","x":100,"y":100,
                      "deltaX":0,"deltaY":args["delta"]},check)
            return self.observe(check)
        if a == "screenshot":
            capture = self.call("Page.captureScreenshot",{"format":"jpeg","quality":80,
                                "captureBeyondViewport":False},check)
            data = base64.b64decode(capture["data"], validate=True)
            if len(data)>1_000_000 or not data.startswith(b"\xff\xd8\xff"):
                raise ValueError("work_browser_image_invalid")
            return {**before,"image_sha256":hashlib.sha256(data).hexdigest(),
                    "_viewport":"data:image/jpeg;base64,"+capture["data"]}
        if a not in ("input","press"): raise ValueError("work_test_browser_action_not_allowed")
        self.actions+=1
        control=args["control"];point=self.scene(a,control,check)
        if not point: raise ValueError("work_frontend_control_unavailable")
        counter="inputs" if a=="input" else "clicks"
        if a=="input":
            for typ in ("rawKeyDown","keyUp"):
                self.call("Input.dispatchKeyEvent",{"type":typ,"key":"a","code":"KeyA","windowsVirtualKeyCode":65,"modifiers":2},check)
            self.call("Input.insertText",{"text":args["text"]},check)
        else:
            for typ,buttons in (("mousePressed",1),("mouseReleased",0)):
                self.call("Input.dispatchMouseEvent",{**point,"type":typ,"button":"left","buttons":buttons,"clickCount":1},check)
        after=self.observe(check)
        if (after["events"][counter]<=before["events"][counter] or after["events"].get(counter+"Key")!=control):
            raise RuntimeError("work_frontend_native_event_unconfirmed")
        return after


def _code_page(k,raw,args):
    text=raw.decode()
    pos=text.find(args.get("find",""))
    if pos<0: raise ValueError("work_frontend_text_not_found")
    page=bounded(text,{"offset":args.get("offset",max(0,pos-180)), "limit":3200})
    return {"file":k,**page}


def _browser_action(args):
    if not isinstance(args,dict) or not isinstance(args.get("action"),str): return False
    a=args["action"]
    if a=="scroll": return set(args)=={"action","delta"} and type(args["delta"]) is int and abs(args["delta"])<2**31
    if a in ("open","read","click","handoff","close","build","screenshot"): return set(args)=={"action"}
    signatures={"open_frontend":({"route"},),"code":({"file"},{"file","find"}),"edit":({"file","sha256","find","replace"},),
                "components":(set(),{"find"}),"component":({"file"},{"file","find"}),
                "component_edit":({"file","sha256","find","replace"},),"input":({"control","text"},),"press":({"control"},)}
    if a in ("component","code") and "offset" in args:
        if type(args["offset"]) is not int or args["offset"]<0 or "find" in args: return False
        args={k:v for k,v in args.items() if k!="offset"}
    if set(args)-{"action"} not in signatures.get(a,()): return False
    caps={"route":160,"file":280,"control":200,"text":512,"find":3200,"replace":6400,"sha256":64}
    return all(isinstance(v,str) and len(v)<=caps[k] and "\0" not in v for k,v in args.items() if k!="action") and (
        a!="open_frontend" or bool(_FRONT_ROUTE.fullmatch(args["route"])))


@dataclass
class Lease:
    page: TestPage
    barrier: object
    owner: str | None
    expires: float
    timer: threading.Timer | None = None
    handoff: bool = False
    closing: bool = False
    build_stop: threading.Event | None = None
    build_done: threading.Event | None = None
    cleanup_uncertain: bool = False


class BrowserSessions:
    """One conversation + page/target revision per lease, never provider- or PID-addressable."""
    def __init__(self, data_root, *, asset_root=None):
        self.data_root = data_root
        self.check_active_front = asset_root is None
        self.asset_root = asset_root or (Path(data_root) / "work-assistant-browser" if data_root else None)
        self.sessions = {}
        self.lock = threading.RLock()

    @staticmethod
    def key(sid, target, context):
        return (sid, *((obj["kind"], obj["id"], obj.get("revision")) for obj in (target, context)))

    def revision(self,key):
        with self.lock:
            lease = self.sessions.get(key)
            copy = getattr(lease.page,"copy",None) if lease else None
            if copy:
                return [copy.site,sorted((k,_front_sha(v)) for k,v in
                        {**copy.changed,**copy.component_changes}.items())]

    def _idle(self,key,lease):
        lease.expires=time.monotonic()+300
        self._timer(key,lease,300)

    def _timer(self, key, lease, delay):
        if lease.timer:
            lease.timer.cancel()
        def expire():
            with self.lock:
                if self.sessions.get(key) is lease and lease.timer is timer:
                    try:
                        self._close(key, lease)
                    except RuntimeError:  # barrier retained, retry cleanup only, never a browser action
                        pass
        timer = lease.timer = threading.Timer(delay, expire)
        timer.daemon = True
        timer.start()

    def _close(self, key, lease):
        lease.closing = True
        if lease.timer:
            lease.timer.cancel()
        if lease.build_stop is not None:
            lease.build_stop.set()
            return  # the builder confirms its native job cleanup before releasing admission
        try:
            lease.page.close()
            if lease.cleanup_uncertain:
                raise RuntimeError("work_frontend_build_cleanup_unconfirmed")
            lease.barrier.__exit__(None, None, None)
        except Exception as exc:
            if not lease.cleanup_uncertain:self._timer(key, lease, 5)
            raise RuntimeError("work_test_browser_cleanup_unconfirmed") from exc
        del self.sessions[key]

    def use(self, key, tid, args, check=None, *, fixtures=None):
        if not _browser_action(args):
            raise ValueError("work_test_browser_action_not_allowed")
        action = args["action"]
        if action=="build":
            return self._build(key,tid,check)
        with self.lock:
            if check:
                check()
            lease = self.sessions.get(key)
            if lease and (lease.closing or time.monotonic() >= lease.expires):
                self._close(key, lease)
                raise ValueError("work_test_browser_session_expired")
            if lease and lease.owner not in (tid, None):
                raise ValueError("work_test_browser_session_busy")
            if lease and lease.build_stop is not None:
                raise ValueError("work_test_browser_session_busy")
            if not lease:
                if action not in ("open","open_frontend"):
                    raise ValueError("work_test_browser_session_missing")
                if len(self.sessions) >= 2:
                    raise ValueError("work_test_browser_capacity")
                barrier = admission(self.data_root)
                barrier.__enter__()
                try:
                    cls = FrontendPage if action=="open_frontend" else TestPage
                    if cls is FrontendPage and self.check_active_front:
                        # No editable source root or "latest" directory fallback. A
                        # later site activation needs its own verified preview pack.
                        pointer=Path(self.data_root)/"site-builds"/"current.json"
                        if pointer.resolve()!=pointer.absolute() or not pointer.is_file() or pointer.stat().st_size>32768:
                            raise ValueError("work_frontend_site_binding_unavailable")
                        if not re.fullmatch("[a-f0-9]{64}",str(json.loads(pointer.read_bytes()).get("fingerprint"))):
                            raise ValueError("work_frontend_active_build_mismatch")
                        page = cls(self.asset_root,verified=_verified_site(self.data_root))
                    else:
                        page = cls(self.asset_root)
                    if cls is FrontendPage:
                        page.copy.fixtures = fixtures or {}
                    lease = Lease(page, barrier, tid, time.monotonic() + 300)
                except BaseException:
                    barrier.__exit__(None, None, None)
                    raise
                self.sessions[key] = lease
                try:
                    lease.page.start(check)
                except BaseException:
                    self._close(key, lease)
                    raise
            lease.owner, lease.handoff = tid, action == "handoff"
            if action == "close":
                self._close(key, lease)
                return {"source_type": "isolated_test_page", "closed": True}
            try:
                if isinstance(lease.page,FrontendPage):
                    if action=="open_frontend":
                        if self.check_active_front:
                            from .publication_site import _active
                            if _active(Path(self.data_root).absolute())[0]!=lease.page.copy.site:
                                raise ValueError("work_frontend_active_build_mismatch")
                        lease.page.copy.fixtures = fixtures or {}
                    state=lease.page.perform(args,check)
                elif action in ("read","open","handoff","click"):
                    state = lease.page.click(check) if action == "click" else lease.page.observe(check)
                else: raise ValueError("work_test_browser_action_not_allowed")
            except ValueError:
                # A failed selector/optimistic edit is not a native input. Keep
                # the original copy for correction; never repeat an input.
                raise
            except BaseException:  # ambiguous clicks are never repeated
                self._close(key, lease)
                raise
            finally:
                if not lease.closing and self.sessions.get(key) is lease:
                    self._idle(key,lease)
            return {**state, **({"handoff": True} if lease.handoff else {})}

    def _build(self,key,tid,check):
        with self.lock:
            if check:check()
            lease=self.sessions.get(key)
            if not lease:raise ValueError("work_test_browser_session_missing")
            if lease.closing or time.monotonic()>=lease.expires:
                self._close(key,lease)
                raise ValueError("work_test_browser_session_expired")
            if lease.owner not in (tid,None) or lease.build_stop is not None:
                raise ValueError("work_test_browser_session_busy")
            if not isinstance(lease.page,FrontendPage):raise ValueError("work_test_browser_action_not_allowed")
            lease.owner,lease.handoff=tid,False
            stop=lease.build_stop=threading.Event()
            done=lease.build_done=threading.Event()
            if lease.timer:
                lease.timer.cancel()
                lease.timer=None
        def check_build():
            if stop.is_set():raise ValueError("work_frontend_build_interrupted")
            if check:check()
        try:
            return lease.page.perform({"action":"build"},check_build)
        except BaseException as exc:
            if "cleanup_unconfirmed" in str(exc):
                with self.lock:lease.cleanup_uncertain=lease.closing=True
            raise
        finally:
            with self.lock:
                lease.build_stop=lease.build_done=None
                try:
                    if lease.closing:self._close(key,lease)
                    else:self._idle(key,lease)
                finally:done.set()

    def finish(self, key, tid, completed):
        with self.lock:
            lease = self.sessions.get(key)
            if lease and lease.owner == tid:
                if completed and lease.handoff and not lease.closing:
                    lease.owner = None
                    lease.expires = min(lease.expires, time.monotonic() + 60)
                    self._timer(key, lease, max(.01, lease.expires - time.monotonic()))
                else:
                    self._close(key, lease)

    def stop(self):
        waits=[]
        with self.lock:
            for key, lease in tuple(self.sessions.items()):
                if lease.build_done is not None:waits.append(lease.build_done)
                self._close(key, lease)
        for done in waits:
            if not done.wait(timeout=15):raise RuntimeError("work_test_browser_cleanup_unconfirmed")
        with self.lock:
            if any(lease.cleanup_uncertain for lease in self.sessions.values()):
                raise RuntimeError("work_test_browser_cleanup_unconfirmed")
