"""Controller-owned task journal and isolated engineering copy. Neither is an execution credential."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

from .agent_feedback_context import safe_context
from .authoring_harness import content_digest
from .authoring_workspace import AuthoringWorkspace, _allowed_source, _PROTECTED, safe_relative
from .runtime_changesets import RuntimeChangeSets


def clean_path(root, path):
    """Do not follow any link out of, or within, a private workspace (including Windows junctions)."""
    path.relative_to(root)
    for item in [path, *path.parents]:
        if item == root.parent:
            break
        if item.is_symlink() or getattr(item, "is_junction", lambda: False)() or (
                item.is_file() and item.stat().st_nlink != 1):
            raise ValueError("work_workspace_link_rejected")
    if path.resolve() != path:
        raise ValueError("work_workspace_link_rejected")
    return path


def _public(value):
    return safe_context(value, limit=None, collection_limit=None, max_depth=None, schema_keys=True)


def object_identity(target):
    return {k: target[k] for k in ("kind", "id", "revision") if k in target}


_RUNNER_FILES = {"work_assistant_task.py","work_assistant_execution.py","work_assistant_winjob.py"}


_PARSE_ONLY = """import ast,json,sys
try:
    text=sys.stdin.buffer.read().decode('utf-8-sig')
    if sys.argv[1]=='python': ast.parse(text)
    else: json.loads(text, parse_constant=lambda v: (_ for _ in ()).throw(ValueError()))
except (ValueError,SyntaxError,RecursionError) as exc:
    print(json.dumps({'valid':False,'line':getattr(exc,'lineno',None),'column':getattr(exc,'offset',None) or getattr(exc,'colno',None)}))
else: print('{"valid":true}')
"""


def engineering_source(name):
    # Apply the same private-name, directory and text filters to script sources.
    relative = name.removeprefix("scripts/") if name.startswith("scripts/") else None
    return _allowed_source(name) or bool(relative and relative.endswith((".py",".js",".ts",".mjs"))
                                        and _allowed_source("src/"+relative))


class ReviewCopy(AuthoringWorkspace):
    """Disposable LPAC inputs only. Never change ordinary authoring or host tool policy."""
    allowed_source = staticmethod(engineering_source)
    file_budget = 50 * 1024 * 1024  # aggregate workspace budget remains enforced

    @staticmethod
    def editable_source(name):
        rel = safe_relative(name)
        return (engineering_source(name) and rel.name.casefold() not in _RUNNER_FILES and
                (rel.name.casefold() not in _PROTECTED or rel.parent.as_posix()=="src/sap_business_agents_platform"))


class ReviewChanges(RuntimeChangeSets):
    # Exports are not applicable: base.require_applicable still denies all host writes.
    _allowed_change = staticmethod(ReviewCopy.editable_source)


class WorkTask:
    def __init__(self, state, sid, target):
        self.state, self.target = state, dict(target)
        self.data = Path(state.settings.data_root).resolve()
        self.key = content_digest([sid, object_identity(self.target)])
        self.root = clean_path(self.data, self.data / "work-assistant" / self.key)
        self.root.mkdir(parents=True, exist_ok=True)
        self._ws = None

    def _file(self, name):
        return clean_path(self.data, self.root / name)

    def put(self, name, value):
        dest = self._file(name)
        tmp = self._file(name + "." + uuid.uuid4().hex + ".tmp")
        with tmp.open("x", encoding="utf-8") as out:
            json.dump({"task": self.key, "hash": content_digest(value), "value": value}, out, ensure_ascii=False,
                      allow_nan=False, separators=(",", ":"))
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, dest)

    def get(self, name):
        path = self._file(name)
        if not path.exists():
            return None
        record = json.loads(path.read_bytes())
        if record["task"] != self.key or record["hash"] != content_digest(record["value"]):
            raise ValueError("work_checkpoint_changed")
        return record["value"]

    def workspace(self):
        if self._ws is not None:
            return self._ws
        from .database import _serving_source_digest
        from .startup_control import digest
        repo = Path(self.state.settings.repository_root).resolve()
        if not (repo / ".git").exists() and (self.data.parent / ".git").exists():
            repo = self.data.parent
        base = self.get("engineering-base.json")
        if base is None:
            # Only committed source is imported from Git. Overlay independently verified
            # serving-archive files where available; never call the checkout the running version.
            # A failed initialization is never adopted on the next request. The base pointer
            # becomes visible only after all inputs have been verified, without moving a worktree.
            directory = "engineering-" + uuid.uuid4().hex
            ws = ReviewCopy(repo, self._file(directory))
            ws.prepare(None)
            serving = _serving_source_digest()
            archived = []
            if serving:
                folder = clean_path(self.data, self.data / "startup-releases" / serving)
                manifest = json.loads(clean_path(self.data, folder / "manifest.json").read_bytes())
                if manifest.pop("digest", None) != serving or digest(manifest) != serving:
                    raise ValueError("work_source_manifest_changed")
                for name, expected in manifest["files"].items():
                    if not engineering_source(name):
                        continue
                    rel = safe_relative(name)
                    raw = clean_path(self.data, folder / "source" / rel).read_bytes()
                    if hashlib.sha256(raw).hexdigest() != expected:
                        raise ValueError("work_source_file_changed")
                    to = clean_path(self.data, ws.source / rel)
                    to.parent.mkdir(parents=True, exist_ok=True)
                    to.write_bytes(raw)
                    ws.base_files[name] = raw.decode("utf-8")
                    archived.append(name)
            base = {"directory":directory, "commit": ws.base_commit, "files": ws.base_files, "serving": serving, "archived": archived}
            self.put("engineering-base.json", base)
        else:
            name = base.get("directory", "engineering")
            if name != "engineering" and not re.fullmatch("engineering-[0-9a-f]{32}", name):
                raise ValueError("work_workspace_directory_invalid")
            ws = ReviewCopy(repo, self._file(name))
            if not ws.source.is_dir():
                raise ValueError("work_workspace_unavailable")
            ws.base_files = base["files"]
            ws.base_commit = base["commit"]
        ws.base_digest = content_digest(ws.base_files)
        self._basis = {"commit": base["commit"], "serving": base["serving"], "archived": set(base["archived"])}
        self._ws = ws
        return ws

    def _program_path(self, name, *, write=False):
        rel = safe_relative(name) if isinstance(name, str) else None
        if rel is None or not engineering_source(name) or (write and not ReviewCopy.editable_source(name)):
            raise ValueError("work_workspace_path_not_editable")
        return clean_path(self.data, self.workspace().source / rel)

    def review(self, *, stop_check=None):
        """Verify the receipt against this working copy; no activation operation is exposed."""
        saved = self.get("change-set.json")
        if not saved:
            raise ValueError("work_workspace_no_changes")
        record = RuntimeChangeSets(self._file("changesets")).get(saved["id"])
        if (record["digest"] != saved["digest"] or record["source_id"] != self.key
                or record["candidate_digest"] != content_digest(self.workspace().platform_changes())):
            raise ValueError("work_workspace_candidate_changed")
        if test := saved.get("test"):
            latest=self.get("last-test.json") or {}
            if (latest.get("status") != "executed" or test.get("attempt") != latest.get("attempt")
                    or latest.get("candidate") != saved["candidate"] or latest.get("exit_code") != test.get("exit_code")):
                raise ValueError("work_workspace_test_receipt_changed")
        if not test or test.get("exit_code") != 0:
            raise ValueError("work_workspace_passing_test_required")
        if stop_check:
            stop_check()
        return saved

    def engineering(self, name, args, stop_check):
        from .work_assistant_tools import bounded, cursor
        if name == "project_output":
            attempt = args.get("attempt")
            if not isinstance(attempt,str) or not re.fullmatch(r"[a-f0-9]{32}",attempt):
                raise ValueError("work_output_unavailable")
            record = self.get(f"output-{attempt}.json")
            if not record or record["attempt"] != attempt:
                raise ValueError("work_output_unavailable")
            return {**bounded(record["text"],args),"attempt":attempt,"candidate":record["candidate"]}
        ws = self.workspace()
        if stop_check:
            stop_check()
        if name == "project_status":
            return bounded({"base_commit":ws.base_commit,"serving":self._basis["serving"],
                            "files":[{"path":item["path"],"status":"added" if item["before"] is None else
                                      "deleted" if item["after"] is None else "modified"} for item in ws.platform_changes()]},args)
        if name == "project_search":
            query = args.get("query")
            if not isinstance(query, str) or not query.strip():
                raise ValueError("work_search_query_required")
            matches, skipped = [], []
            skip = cursor(args)
            for path in sorted(ws.source.rglob("*")):
                rel = path.relative_to(ws.source).as_posix()
                if not path.is_file() or not engineering_source(rel):
                    continue
                if stop_check:
                    stop_check()
                path = self._program_path(rel)
                try:
                    with path.open(encoding="utf-8") as stream:
                        for i,line in enumerate(stream,1):
                            if i % 512 == 0 and stop_check:
                                stop_check()
                            if query.casefold() in line.casefold():
                                if skip:
                                    skip -= 1
                                    continue
                                if len(matches)==100:
                                    return {**bounded(_public({"matches": matches, "more": True,"skipped":skipped}),args),
                                            "next_cursor":cursor(args)+100}
                                matches.append({"file":rel,"line":i,"excerpt":line.rstrip()[:260]})
                except TimeoutError:
                    raise
                except (OSError,UnicodeError):
                    skipped.append(rel)
            return {**bounded(_public({"matches":matches,"more":False,"skipped":skipped}),args),"next_cursor":None}
        if name in {"project_read", "project_edit"}:
            rel = args.get("path")
            path = self._program_path(rel, write=name == "project_edit")
            if path.exists() and (not path.is_file() or path.stat().st_size > ReviewCopy.file_budget):
                raise ValueError("work_workspace_resource_limit")
            raw = path.read_bytes() if path.exists() else None
            current = hashlib.sha256(raw).hexdigest() if raw is not None else None
            if name == "project_read":
                if raw is None:
                    raise ValueError("work_workspace_file_missing")
                baseline=ws.base_files.get(rel)
                prior_hash=hashlib.sha256(baseline.encode()).hexdigest() if baseline is not None else None
                return {**bounded(_public(raw.decode("utf-8")), args), "file_sha256": current,
                        "modified":current!=prior_hash,"base_file_sha256":prior_hash,
                        "base": self._basis["serving"] if rel in self._basis["archived"] else self._basis["commit"],
                        "base_kind": "serving_archive" if rel in self._basis["archived"] else "git_commit"}
            if "expected_sha256" not in args or args["expected_sha256"] != current:
                raise ValueError("work_workspace_file_changed")
            text = args.get("text")
            if "find" in args or "replace" in args:
                find, replacement = args.get("find"), args.get("replace")
                if ("text" in args or not isinstance(find,str) or not find or not isinstance(replacement,str)
                        or raw is None or raw.count(find.encode())!=1):
                    raise ValueError("work_workspace_unique_edit_required")
                text = raw.decode("utf-8").replace(find,replacement,1)
            if not isinstance(text, str) or len(text.encode()) > ReviewCopy.file_budget or _public(text) != text:
                raise ValueError("work_workspace_edit_invalid")
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary=self._file("file-"+uuid.uuid4().hex+".tmp")
            with temporary.open("xb") as output:
                output.write(text.encode())
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary,path)
            return {"file": rel, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "saved_to_production": False}
        if name == "project_diff":
            return bounded(_public(ws.platform_changes()), args)
        if name == "project_check":
            from .authoring_workspace import isolated_environment
            # A fixed parser receives file bytes, never a command, import name or project
            # search path. This is not a fallback for executing an untrusted test.
            rel=args.get("path")
            path=self._program_path(rel)
            mode={".py":"python",".json":"json"}.get(path.suffix)
            if not mode or not path.is_file() or path.stat().st_size>2*1024*1024:
                raise ValueError("work_static_check_unsupported")
            raw=path.read_bytes()
            remaining=stop_check() if stop_check else None
            proc=subprocess.run([sys.executable,"-I","-S","-B","-c",_PARSE_ONLY,mode],
                cwd=sys.base_prefix,env=isolated_environment(),input=raw,capture_output=True,timeout=min(remaining or 5,5))
            if proc.returncode:
                raise ValueError("work_static_parser_unavailable")
            detail=json.loads(proc.stdout)
            result={"file":rel,"runner":mode+"_syntax","candidate":content_digest(ws.platform_changes()),
                    "file_sha256":hashlib.sha256(raw).hexdigest(),"exit_code":0 if detail["valid"] else 1,
                    "basis":"isolated_work_copy","detail":detail,"executed_project_code":False,"business_pass":False}
            self.put("static-check.json",result)
            return result
        if name == "project_propose":
            changes = ws.platform_changes()
            if not changes:
                raise ValueError("work_workspace_no_changes")
            key = content_digest(changes)
            saved = self.get("change-set.json")
            if saved is None or saved["candidate"] != key:
                record = ReviewChanges(self._file("changesets")).create(ws, source_id=self.key, candidate_digest=key)
                saved = {"candidate": key, "id": record["change_set_id"], "digest": record["digest"]}
                self.put("change-set.json", saved)
            test = self.get("last-test.json")
            syntax = self.get("static-check.json")
            evidence = {"base_commit": ws.base_commit, "serving": self._basis["serving"],
                        "paths": [c["path"] for c in changes], "status": "awaiting_independent_verification",
                        "test": {k:test[k] for k in ("runner","file","exit_code","candidate","attempt")}
                                if test and test.get("status")=="executed" and test["candidate"]==key else None,
                        "static_check": {k:syntax[k] for k in ("runner","file","exit_code")} if syntax and syntax["candidate"]==key else None,
                        "applied": False}
            self.put("change-set.json", {**saved, **evidence})
            return {**saved, **evidence}
        if name not in {"project_test","project_command"}:
            raise ValueError("unknown_work_tool")
        from .work_assistant_execution import run_engineering
        mode, rel = args.get("runner"), args.get("path")
        path = self._program_path(rel)
        if not path.is_file():
            raise ValueError("work_workspace_file_missing")
        arguments = args.get("argv", []) if name == "project_command" else []
        if not isinstance(arguments,list) or any(not isinstance(a,str) or "\x00" in a for a in arguments):
            raise ValueError("work_isolated_command_invalid")
        modes = {"python","node"} if name=="project_command" else {"pytest","node_test"}
        if mode not in modes or path.suffix not in ({".py"} if mode in {"python","pytest"} else {".js",".mjs",".cjs"}):
            raise ValueError("work_isolated_runner_unavailable")
        before = content_digest(ws.platform_changes())
        attempt={"attempt":uuid.uuid4().hex,"runner":mode,"file":rel,"candidate":before}
        if name=="project_test":
            self.put("last-test.json",{**attempt,"status":"started"})
        try:
            code, out, err = run_engineering(ws, mode, rel, arguments, stop_check)
        except Exception as exc:
            if name=="project_test":
                self.put("last-test.json",{**attempt,"status":"not_verified","error":getattr(exc,"code","work_test_interrupted")})
            raise
        after = content_digest(ws.platform_changes())
        if stop_check:
            stop_check()
        if name == "project_test" and before != after:
            raise ValueError("work_workspace_changed_during_test")
        output = _public((out + b"\n" + err).decode("utf-8", "replace"))
        self.put("output-"+attempt["attempt"]+".json",{**attempt,"candidate":after,"text":output})
        result = {**attempt, "status":"executed", "exit_code": code, "candidate": after, "changed":before != after,
                  "basis": "isolated_work_copy",
                  "output":output[-8000:],"output_length":len(output),
                  "output_sha256":hashlib.sha256(output.encode()).hexdigest(),"business_pass":False}
        if name == "project_test":
            self.put("last-test.json", result)
        return result
