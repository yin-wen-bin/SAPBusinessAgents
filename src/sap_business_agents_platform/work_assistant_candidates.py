"""Draft adapters for tool-driven conversations. Preparing a candidate never saves a draft."""
from __future__ import annotations


import copy
import hashlib
import json
import re
import sys
import time
from pathlib import Path

from .agent_authoring import apply_checked_edits, apply_package_edits, package_changes
from .agent_feedback_context import safe_context
from .authoring_harness import content_digest
from .draft_prompt_material import reject_projection_artifacts
from .managed_rules import ManagedRuleError, execute_managed_rule, source_digest
from .manifests import ManifestError
from .runtime_contract import RuntimeContractError
from .workflow_assistant import apply_checked_draft, checked_draft_change
from .workflow_candidate import ROOT_FIELDS, change_paths, pointer_parts
from .work_assistant_diagnostics import contract_digest, schema_orders, display_state


def _fail(code, issues=None):
    raise RuntimeContractError("work_assistant_" + code, issues)


def _identity(target):
    if not isinstance(target, dict) or target.get("kind") not in ("agent", "workflow") or not isinstance(target.get("id"), str) or not target["id"]:
        _fail("target_invalid")
    revision = target.get("revision")
    if revision is not None and (type(revision) is not int or revision < 1):
        _fail("revision_invalid")
    return {"kind": target["kind"], "id": target["id"]}


def _snapshot(coordinator, target, *, historical=False):
    key = _identity(target)
    kind, obj = key["kind"], key["id"]
    if kind == "agent":
        service = coordinator.agent_lifecycle
        draft = service.store.get_agent_authoring_draft(obj)
        rev = draft["revision"]
    else:
        service = coordinator.workflow_drafts
        draft = service.store.get_workflow_draft(obj)
        rev = draft.revision
    requested = target.get("revision") or rev
    if requested != rev and not historical:
        _fail("revision_conflict")
    if kind == "agent":
        material = service.store.get_agent_authoring_revision(obj, requested)["package"]
    else:
        material = draft.workflow if requested == rev else service.store.get_workflow_revision(obj, requested)["workflow"]
    return service, draft, requested, material


def _pointer(value, path):
    try:
        for token in pointer_parts(path):
            if isinstance(value, list):
                if not token.isascii() or not token.isdigit() or str(int(token)) != token:
                    _fail("path_invalid")
                value = value[int(token)]
            else:
                value = value[token]
        return value
    except (KeyError, IndexError, TypeError):
        _fail("path_unavailable")


def _safe(material):
    return safe_context(material, limit=None, collection_limit=None, max_depth=None, schema_keys=True)


def _visible_material(kind, draft, material):
    if kind == "agent":
        private = set(draft.get("metadata", {}).get("private_source_files") or ())
        material = {**{k: material[k] for k in ("manifest", "readme", "rules") if k in material},
                    "files": {k: v for k, v in (material.get("files") or {}).items() if k not in private}}
    return _safe(material)


def public_revision(coordinator, target):
    """Full public material for server-side references/comparison, not an implicit model payload."""
    _, draft, _, material = _snapshot(coordinator, target, historical=True)
    return _visible_material(target["kind"], draft, material)


def context(coordinator, target, *, path=None, offset=0, limit=8000):
    """An index first, then bounded reads of a full public field/file; never private attachments."""
    if type(offset) is not int or offset < 0 or type(limit) is not int or limit < 1:
        _fail("page_invalid", [{"offset":"non-negative integer","limit":"positive integer"}])
    limit = min(limit,32_000)
    _, draft, revision, material = _snapshot(coordinator, target, historical=True)
    material = _visible_material(target["kind"], draft, material)
    target = {**_identity(target), "revision": revision}
    if path is None:
        paths = ["/" + key for key in material if key != "files"]
        paths += ["/files/" + name.replace("~", "~0").replace("/", "~1") for name in material.get("files", {})]
        return {"target": target, "paths": paths[offset:offset + min(limit, 200)],
                "next_offset": offset + min(limit, 200) if offset + min(limit, 200) < len(paths) else None}
    value = _pointer(material, path)
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return {"target": target, "path": path, "format": "text" if isinstance(value, str) else "json",
            "text": text[offset:offset + limit], "offset": offset, "total": len(text),
            "next_offset": offset + limit if offset + limit < len(text) else None}


def _proposal(proposal):
    if (not isinstance(proposal, dict) or set(proposal) - {"edits", "checks"} or "edits" not in proposal
            or not isinstance(proposal.get("checks", []), list)):
        _fail("proposal_invalid")
    try:
        json.dumps(proposal, ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        _fail("check_invalid")


def _separate_fields(goal, edits, checks, suggestions, keep):
    """An assistant proposal cannot authorize a rename or change of catalogue."""
    from .agent_identity import validate_agent_id
    from .manifests import ALLOWED_CATALOG_MODULES
    from .work_assistant_goals import SEPARATE
    fields = {f["path"]:f["saved"] for f in goal.get("fields",[]) if f["path"] in SEPARATE}
    scoped = set(goal.get("scope",[])) & fields.keys()
    fixed = goal.get("fixedValues", {})
    advice, actions = {}, []

    def suggest(path, value):
        if path not in scoped:
            _fail("separate_control", [{"path":path, "action":SEPARATE[path]}])
        if not isinstance(value,str) or not value.strip():
            _fail("suggestion_invalid", [{"path":path}])
        value = value.strip()
        if path == "/manifest/slug":
            try:
                validate_agent_id(value)
            except ValueError:
                _fail("suggestion_invalid", [{"path":path, "format":"technical-id", "availability":"unchecked"}])
        elif value not in ALLOWED_CATALOG_MODULES:
            _fail("suggestion_invalid", [{"path":path, "allowed":sorted(ALLOWED_CATALOG_MODULES)}])
        if ((path in goal.get("preserve",[]) and value != fields[path])
                or value != fixed.get(path,value) or value != advice.get(path,value)):
            _fail("suggestion_conflict", [{"path":path, "action":SEPARATE[path]}])
        advice[path] = value

    for path, value in {**{k:v for k,v in fixed.items() if k in scoped}, **suggestions}.items():
        suggest(path,value)
    # A reviewed, explicit keep on an all-fields request is a recommendation
    # of the saved value. Validate it like any other suggestion, never an edit.
    if goal.get("all"):
        for path in sorted(scoped.intersection(keep) - set(goal.get("preserve", []))):
            if path not in goal.get("requiredActions", []):
                suggest(path, fields[path])
                actions.append({"path":path, "from":"keep", "to":"recommendation"})
    allowed, tests = [], []
    for edit in edits:
        path = edit["path"]
        if path not in SEPARATE:
            allowed.append(edit)
        elif edit.get("op") in ("replace","add") and set(edit)=={"op","path","value"}:
            suggest(path,edit["value"])
            actions.append({"path":path, "from":"edit", "to":"recommendation"})
        else:
            _fail("separate_control", [{"path":path, "action":SEPARATE[path]}])
    for check in checks:
        path = check.get("path")
        if check.get("kind")=="field_equals" and path in SEPARATE and (
                path not in fields or check["expected"]!=fields[path]):
            suggest(path,check["expected"])
            # An explicit change is still gated by the real control and receipt.
            destination = "confirmation" if path in goal.get("requiredActions",[]) else "recommendation"
            actions.append({"path":path, "from":"field_equals", "to":destination})
        else:
            tests.append(check)
    return allowed, tests, advice, actions


def _test_owner(test, goal, journal):
    # Never trust a source tag from an SDK. Only temporary value checks may be corrected.
    if test.get("kind") != "field_equals":
        return "independent"
    path = test["path"]
    if path in goal.get("fixedValues",{}) or path in goal.get("preserve",[]) or (
            "expected" in goal and path in goal.get("scope",[])):
        return "user"
    if path in goal.get("decisionFields",[]):
        return "decision"
    from .work_assistant_goals import SEPARATE
    if path in SEPARATE:
        return "control"
    return "assistant"


def _reconcile_tests(journal, goal, args, edits, checks, old):
    before = journal.original(old).get("checks",[])
    reason = args.get("reason")
    amend = bool(isinstance(reason,str) and reason.strip())
    sources = old.get("sources") or ["checkpoint"] * len(before)
    if len(sources)!=len(before):
        _fail("check_binding_invalid")
    editable = set()
    journal.protected_sources = {}
    for test, source in zip(before,sources):
        if (source=="assistant" and _test_owner(test,goal,journal)=="assistant" and
                old.get("testSource")=="assistant" and old["owner"]==journal.turn["turnId"]):
            editable.add(content_digest(test))
        elif source!="assistant":
            journal.protected_sources[content_digest(test)] = source
    editable.difference_update(journal.protected_sources)
    if amend:
        journal.correction = {"from":old["proposalDigest"], "reason":safe_context(reason),
                              "editable":editable}
    if "checks" in args and (amend or ("base" not in args and len(checks)<len(before))):
        # An explicitly revised list is complete. Protect multiplicity and every
        # immutable test, including rules, user values and independent checkpoints.
        remaining = checks.copy()
        for idx,test in enumerate(before):
            if test in remaining:
                remaining.remove(test)
            elif not amend or content_digest(test) not in editable:
                _fail("original_checks_required", [{"check_index":idx, "path":test["path"], "source":sources[idx],
                    "reason":"correction_reason_required" if content_digest(test) in editable else "protected_check"}])
        return checks
    values = {e["path"]:e.get("value") for e in edits if e.get("op") in ("add","replace")}
    kept = [{**t,"expected":values[t["path"]]} if amend and content_digest(t) in editable and
             t["path"] in values else t for t in before]
    return kept + [t for t in checks if t not in kept]


def stage(args, previous, journal, goal):
    """Coalesce a patch against the retained proposal, never against live unsaved input."""
    from .work_assistant_goals import SEPARATE
    for key, expected in (("edits",list),("checks",list),("keep",list),("recommendations",dict)):
        if (key=="edits" or key in args) and not isinstance(args.get(key),expected):
            _fail("proposal_invalid", [{"field":key,"expected":expected.__name__,
                   "actualType":type(args.get(key)).__name__ if key in args else "missing"}])
    if set(args) - {"edits","checks","base","reason","keep","recommendations"}:
        _fail("proposal_invalid", [{"allowed":["edits","checks","base","reason","keep","recommendations"]}])
    if not all(isinstance(p,str) for p in args.get("keep",[])):
        _fail("proposal_invalid", [{"field":"keep","expected":"array of reviewed paths"}])
    for path, value in args.get("recommendations",{}).items():
        if path not in SEPARATE or not isinstance(value,str) or not value.strip():
            _fail("proposal_invalid", [{"field":"recommendations","allowed":list(SEPARATE),
                   "path":path if path in SEPARATE else None, "actualType":type(value).__name__,
                   "expected":"non-empty raw string keyed by the separate field path"}])
    edits = args["edits"]
    for index, item in enumerate(edits):
        if not isinstance(item,dict) or not isinstance(item.get("path"),str):
            _fail("proposal_invalid", [{"field":"edits","index":index,"expected":"object with JSON pointer path"}])
    checks = args.get("checks", [])
    if not all(isinstance(test,dict) for test in checks):
        _fail("check_invalid")
    old = journal.turn.get("verification")
    if "base" in args:
        if not previous or args["base"] != previous["digest"]:
            _fail("candidate_mismatch")
        # Each proposal replays against the immutable original. Replacing a scalar
        # twice should not require the model to resend unrelated files.
        replace = {e["path"] for e in edits if e.get("op") == "replace"}
        edits = [e for e in previous["proposal"]["edits"] if not (
            e["path"] in replace and e.get("op") == "replace")] + edits
    kind = journal.turn["target"]["kind"]
    _specs(kind,checks)
    if kind=="agent":
        edits,checks,advice,moves = _separate_fields(goal,edits,checks,args.get("recommendations",{}),
                                                     args.get("keep", []))
        journal.advice = advice
        journal.routing = moves
    # Never journal a model guess that contradicts a value specified by the user.
    for index, test in enumerate(checks):
        path = test["path"]
        if test["kind"]!="field_equals":
            continue
        fixed = goal.get("fixedValues",{})
        if path in fixed and test["expected"]!=fixed[path]:
            _fail("check_requirement_conflict", [{"path":path,"source":"user","check_index":index}])
        if path in goal.get("preserve",[]):
            original = next(f["saved"] for f in goal["fields"] if f["path"]==path)
            if test["expected"]!=original:
                _fail("check_requirement_conflict", [{"path":path,"source":"keep","check_index":index}])
    if old:
        checks = _reconcile_tests(journal,goal,args,edits,checks,old)
    if not edits:
        if not goal.get("scope") or not (args.get("keep") or journal.advice):
            _fail("empty_edit", [{"hint":"Use keep for reviewed fields or recommendations for separate controls."}])
        journal.review_only = True
    protected = getattr(journal,"protected_sources",{})
    journal.sources = [protected.get(content_digest(test),_test_owner(test,goal,journal)) for test in checks]
    result = {"edits":edits}
    if checks or "checks" in args:
        result["checks"] = checks
    return result


def _assert_editable_projection(kind, draft, source, candidate, edits):
    # A replace/remove on an ancestor must not expose or erase a redacted descendant.
    # Verify the actual proposed values, not just path names (which may contain '~1').
    marker = object()
    def value(doc, path):
        try:
            return _pointer(doc, path)
        except RuntimeContractError:
            return marker
    for original in (source, candidate):
        public = _visible_material(kind, draft, original)
        for edit in edits:
            path = edit["path"]
            if path.endswith("/-"):
                path = path[:-2]
            if value(original, path) != value(public, path):
                _fail("private_field")


def _build(service, target, draft, material, edits):
    if target["kind"] == "agent":
        candidate = apply_package_edits(material, edits)
        reject_projection_artifacts(candidate, material)
        private = set(draft.get("metadata", {}).get("private_source_files") or ())
        if not isinstance(candidate.get("files"), dict) or any(
            (k in candidate["files"]) != (k in material["files"]) or candidate["files"].get(k) != material["files"].get(k)
            for k in private
        ):
            _fail("private_file")
        _assert_editable_projection("agent", draft, material, candidate, edits)
        if isinstance(candidate.get("rules"), str) and candidate["rules"] and candidate["rules"] != material.get("rules"):
            if isinstance(candidate["manifest"].get("managedRule"), dict):
                candidate["manifest"]["managedRule"]["sha256"] = source_digest(candidate["rules"])
        if contract_digest(candidate) == contract_digest(material):
            return candidate, []
        try:
            candidate = service._checked_authoring_package(draft, material, candidate, kind="feedback", safe_runtime=False)
        except ManifestError as exc:
            raise RuntimeContractError("work_assistant_definition_invalid", [exc.public_issue()]) from exc
        return candidate, package_changes(material, candidate)
    candidate = apply_checked_edits(material, edits,
        allowed=lambda tokens: tokens[0] in ROOT_FIELDS and tokens[0] not in {"id", "version", "schemaVersion"},
        invalid=lambda: _fail("workflow_edit_invalid"))
    reject_projection_artifacts(candidate, material)
    _assert_editable_projection("workflow", draft, material, candidate, edits)
    checked_draft_change(service, draft, candidate)
    # The generic display diff replaces arrays as a whole. Verify the actual
    # fields instead, keeping length changes scoped to the collection.
    changes = []
    for parts in change_paths(material, candidate):
        path = "/" + "/".join(part.replace("~", "~0").replace("/", "~1") for part in parts)
        change = {"path": path}
        for key, document in (("before", material), ("after", candidate)):
            try:
                change[key] = _pointer(document, path)
            except RuntimeContractError:
                pass  # Added or removed property.
        change["change"] = "remove" if "after" not in change else "replace" if "before" in change else "add"
        changes.append(change)
    return candidate, changes


def _specs(kind, tests):
    for index,spec in enumerate(tests):
        if not (isinstance(spec, dict) and (
                spec.get("kind") == "field_equals" and set(spec) == {"kind","path","expected"}
                or kind == "agent" and spec.get("kind") == "rule_output_equals"
                and set(spec) == {"kind","path","expected","inputs"} and isinstance(spec["inputs"], dict))):
            _fail("check_invalid", [{"check_index":index, "field_equals":["kind","path","expected"],
                                    **({"rule_output_equals":["kind","path","expected","inputs"]} if kind=="agent" else {})}])
        pointer_parts(spec["path"])


def _compare(public, spec, index):
    path = spec["path"]
    try:
        value = _pointer(public, path)
    except RuntimeContractError as exc:
        return {"code": exc.code, "path":path, "check_index":index}
    if content_digest(value) == content_digest(spec["expected"]):
        return None
    def diagnostic(v):
        if any(not safe_context({key: True}, schema_keys=True) for key in pointer_parts(path)):
            return "[redacted]"
        return safe_context(v,limit=1000,collection_limit=10)
    return {"code":"fixture_assertion_failed","path":path,"check_index":index,
            "expected":diagnostic(spec["expected"]),"actual":diagnostic(value)}


def _validator_binding():
    from .startup_control import startup_projection
    release = startup_projection()
    # In a frozen API this is the loaded release/environment, not today's pointer.
    # For standalone/offline use, bind the relevant code and interpreter instead.
    return content_digest([sys.executable, sys.version, release.get("source_digest"), release.get("environment_digest"), release.get("dependency_digest"),
        [hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest() for name in
         ("work_assistant_candidates.py","work_assistant.py","work_assistant_diagnostics.py","agent_authoring.py","manifests.py","managed_rules.py","agent_feedback_context.py","workflow_candidate.py")]])


def _checks(kind, draft, candidate, tests, *, stop_check=None, journal=None, start=0):
    _specs(kind, tests)
    from .runtime_policy import OPERATION_BUDGETS
    fallback = time.monotonic() + OPERATION_BUDGETS["review_agent_feedback"]
    def remaining():
        left = stop_check() if stop_check else None
        left = fallback-time.monotonic() if left is None else left
        if left <= 0:
            _fail("task_budget_exhausted")
        return left
    checked = [{"kind":s["kind"],"path":s["path"],"status":"passed"} for s in tests[:start]]
    public = None
    groups, keys, memo = {}, {}, {}
    for i, s in enumerate(tests):
        if s["kind"] == "rule_output_equals":
            key = keys[i] = content_digest(s["inputs"])
            groups.setdefault(key, []).append(i)
    for i in range(start, len(tests)):
        spec = tests[i]
        began = time.monotonic()
        if journal: journal.mark("checking", i, i)
        try:
            remaining()
            if i not in keys:
                if public is None: public = _visible_material(kind,draft,candidate)
                issue = _compare(public,spec,i)
            else:
                key = keys[i]
                if not candidate.get("rules"): _fail("check_invalid",[{"check_index":i}])
                if key not in memo:
                    saved = journal.cached(key) if journal and len(groups[key]) > 1 else None
                    if saved is None:
                        left = remaining()
                        if left < 0.1: _fail("task_budget_exhausted")
                        try:
                            result = _safe(execute_managed_rule(candidate["rules"], spec["inputs"],
                                expected_digest=(candidate["manifest"].get("managedRule") or {}).get("sha256") or source_digest(candidate["rules"]),
                                timeout_seconds=min(30.0,left)))
                        except ManagedRuleError as exc:
                            if exc.code != "managed_rule_timeout": raise
                            _fail("rule_timeout" if left >= 30 else "task_budget_exhausted",
                                  [{"check_index":i,"path":spec["path"],"input_digest":key,"limit_seconds":min(30.0,left)}])
                        remaining()
                        # Keep assertion results, never the whole fixture output. Each
                        # assertion is still committed separately and in original order.
                        saved = {str(n):_compare(result,tests[n],n) for n in groups[key]}
                        if journal and len(groups[key]) > 1: journal.cache(key,saved)
                    memo[key] = saved
                issue = memo[key][str(i)]
                if i == groups[key][-1]: del memo[key]
            remaining()
            if issue:
                _fail("candidate_check_failed",[issue])
        except (ValueError, RuntimeError, TimeoutError, OSError) as exc:
            if journal: journal.mark("blocked",i,i,time.monotonic()-began)
            raise
        checked.append({"kind":spec["kind"],"path":spec["path"],"status":"passed"})
        if journal: journal.mark("between_checks",i+1,i,time.monotonic()-began)
    remaining()
    return checked


def verify_only(coordinator, target, checks, *, stop_check=None):
    """Replay explicit synthetic assertions on a pinned snapshot; never change its validation status."""
    _proposal({"edits": [], "checks": checks})
    if not checks:
        _fail("check_required")
    _, draft, revision, material = _snapshot(coordinator, target, historical=True)
    return {"target": {**_identity(target), "revision": revision}, "digest": content_digest(material),
        "verification": {"status": "validated_offline", "fixture_checks": _checks(target["kind"], draft, material, checks, stop_check=stop_check),
                         "live_run": False, "business_acceptance": False}}


def pending_inputs(kind, before, after):
    """A new input without a consumer isn't a working filter. Never invent a mapping."""
    if kind != "agent":
        return []
    old, new = (p["manifest"]["execution"] for p in (before, after))
    names = lambda e: set(e.get("inputSchema", {}).get("properties") or {})
    # Match actual bindings, not labels, output names or filter field literals.
    requests = json.dumps([s.get("request") for s in new.get("steps") or []], ensure_ascii=False)
    consumers = set(re.findall(r"\{\{\s*input\.([A-Za-z0-9_]+)\??\s*\}\}", requests))
    if after.get("rules") and any(s.get("operation") == "managed_agent_rule" for s in new.get("steps") or []):
        import ast
        for node in ast.walk(ast.parse(after["rules"])):
            if isinstance(node, ast.Subscript):
                key = node.slice
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
                key = node.args[0]
            else:
                continue
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                consumers.add(key.value)
    return sorted(names(new) - names(old) - consumers)


def readiness(kind, service, package):
    """Execution problems are diagnostics, not draft-storage authority."""
    if kind == "workflow":
        from .workflows import validate_workflow, WorkflowError
        try:
            validate_workflow(package, service.agents, require_pins=True)
        except WorkflowError as exc:
            return [{"code": exc.code, "message": str(exc)}]
        return []
    from .manifests import validate_execution
    from .authoring_checks import candidate_input_issues, candidate_business_output_issues
    manifest = package["manifest"]
    try:
        validate_execution(manifest)
    except ManifestError as exc:
        return [exc.public_issue()]
    return candidate_input_issues(manifest) + candidate_business_output_issues(manifest)


def prepare(coordinator, target, proposal, *, stop_check=None, journal=None):
    """The returned proposal is server-only. No edit is applied, including for a valid candidate."""
    _proposal(proposal)
    tests = proposal.get("checks", [])
    _specs(target["kind"], tests)
    if journal: journal.pin(proposal)
    service, draft, revision, material = _snapshot(coordinator, target)
    if target["kind"] == "agent":
        service._assert_editable(draft)
    if journal is not None and journal.review_only and not proposal["edits"]:
        candidate,diff = material,[]
    else:
        candidate, diff = _build(service, target, draft, material, proposal["edits"])
    if journal is not None:
        # Transient only: never persist unredacted values in the diff or tool result.
        journal.evaluated = candidate
    bound = {"target": {**_identity(target), "revision": revision}, "base_revision": revision,
             "base_digest": contract_digest(material), "candidate_digest": contract_digest(candidate),
             "proposal": copy.deepcopy(proposal)}
    bound["check_binding"] = {"validator":_validator_binding(),"ordered_checks":content_digest(tests),
        "visibility":content_digest(sorted(draft.get("metadata",{}).get("private_source_files") or ()) if target["kind"]=="agent" else [])}
    start = journal.begin(content_digest(bound)) if journal else 0
    checks = _checks(target["kind"], draft, candidate, tests, stop_check=stop_check,journal=journal,start=start)
    # Exercise exactly the JSON representation used by candidate_json, not an
    # optimistic in-memory proposal. No fixtures, model or SAP calls are repeated.
    from .work_assistant_tools import dumped
    stored_proposal = json.loads(dumped(proposal, preserve_order=True))
    stored_candidate, _ = _build(service, target, draft, material, stored_proposal["edits"]) if proposal["edits"] else (candidate, [])
    if contract_digest(stored_candidate) != contract_digest(candidate):
        _fail("storage_contract_changed")
    issues = readiness(target["kind"], service, candidate) if diff else []
    existing = readiness(target["kind"], service, material) if issues else []
    verification = {"status": "draft_only" if issues else "validated_offline" if diff else "unchanged",
        "readiness": [{**issue, "existing":issue in existing} for issue in issues],
        "unmapped": pending_inputs(target["kind"], material, candidate),
        "definition_checks": (["agent_paths", "read_only", "managed_rule"] if target["kind"] == "agent"
                              else ["draft_boundary", "protected_fields"]) if diff else [],
        "fixture_checks": checks, "live_run": False, "business_acceptance": False}
    # Avoid publishing source rows, credentials or unlimited file diffs. The
    # proposal itself remains on the server for exact save-time replay.
    def preview(value):
        if value is None:
            return None
        safe = _safe(value)
        text = safe if isinstance(safe, str) else json.dumps(safe, ensure_ascii=False, sort_keys=True)
        return text if len(text) <= 1000 else text[:999] + "…"
    safe_diff = []
    for item in diff:
        entry = {"path": item["path"], "change": item.get("change") or item.get("op")}
        for key in ("before", "after", "value"):
            if key in item:
                entry[key] = preview(item[key])
        safe_diff.append(entry)
    paths = [x["path"] for x in safe_diff]
    return {**bound, "digest": content_digest(bound), "changed": bool(diff), "diff": safe_diff, "verification": verification,
            "readback": _field_proof(candidate, paths), "readback_order":schema_orders(candidate),
            "storage_diagnostics": {"version":1, "stages":{"checked":display_state(candidate), "stored":display_state(stored_candidate)},
                                    "storage_order_changed":False, "representation_check":"passed"}}


def _field_proof(material, paths, *, legacy=False):
    proof = {}
    digest = content_digest if legacy else contract_digest
    for path in paths:
        try:
            proof[path] = digest(["present",_pointer(material,path)])
        except RuntimeContractError:
            proof[path] = digest(["absent"])
    return proof


def readback(coordinator, receipt, candidate):
    """GET-only comparison. Never reinterpret a partial preview or re-apply a torn save."""
    if not candidate.get("readback"):
        return "unavailable"
    revision = receipt["resultRevision"]
    if revision!=candidate["base_revision"]+1 or any(receipt["target"].get(k)!=candidate["target"][k] for k in ("kind","id")):
        return "mismatch"
    target = {**candidate["target"],"revision":revision}
    service, _, actual, material = _snapshot(coordinator,target,historical=True)
    if actual!=revision or _field_proof(material,candidate["readback"],legacy="readback_order" not in candidate)!=candidate["readback"]:
        return "mismatch"
    if "readback_order" in candidate and schema_orders(material)!=candidate["readback_order"]:
        return "mismatch"
    if target["kind"]=="agent" and display_state(material)["status"]!="passed":
        return "mismatch"
    expected=[{k:v for k,v in issue.items() if k!="existing"} for issue in candidate.get("verification",{}).get("readiness",[])]
    if readiness(target["kind"],service,material)!=expected:
        return "mismatch"
    return "matched"


def candidate_diagnostics(coordinator, candidate, *, original=None, receipt=None):
    """Compare actual historical stages on GET. Never apply, validate live or rewrite receipts."""
    if candidate.get("target",{}).get("kind")!="agent":
        return None
    target={**candidate["target"],"revision":candidate["base_revision"]}
    _, _, _, source=_snapshot(coordinator,target,historical=True)
    def replay(c):
        value=apply_package_edits(source,c["proposal"]["edits"])
        if c.get("storage_diagnostics"):
            from .manifests import derive_input_display, derive_output_display
            for kind,derive in (("input",derive_input_display),("output",derive_output_display)):
                try:value["manifest"][kind+"s"]=derive(value["manifest"]["execution"][kind+"Schema"])
                except (ManifestError,KeyError,TypeError):pass
        return value
    stored=replay(candidate)
    before=replay(original) if original else None
    recorded=(candidate.get("storage_diagnostics") or {}).get("stages",{}).get("checked")
    stages={"checked":display_state(before) if before is not None else recorded or {"available":False,"reason":"original_stage_unavailable"},
            "stored":display_state(stored)}
    if receipt:
        saved_target={**candidate["target"],"revision":receipt["resultRevision"]}
        _,_,_,saved=_snapshot(coordinator,saved_target,historical=True)
        stages["saved"]=display_state(saved)
    changed=(schema_orders(before)!=schema_orders(stored)) if before is not None else None
    result={"version":1,"base_revision":candidate["base_revision"],"stages":stages,
            "storage_order_changed":changed,"business_acceptance":False,
            "meaning":"Representation evidence only. A prior save or matched readback does not prove current definition validity."}
    if receipt:result["saved_revision"]=receipt["resultRevision"]
    return result


def after_identity(coordinator, retained, requested, expected_id, *, stop_check=None):
    """Compare the whole package, allowing only the identity service's rename and invalidation."""
    target = retained["target"]
    bound = {k:retained[k] for k in ("target","base_revision","base_digest","candidate_digest","proposal","check_binding")}
    if (target["kind"]!="agent" or _identity(requested)!=_identity(target)
            or content_digest(bound)!=retained["digest"] or target["revision"]!=retained["base_revision"]):
        _fail("candidate_mismatch")
    service, draft, revision, current = _snapshot(coordinator,requested)
    _, _, _, original = _snapshot(coordinator,target,historical=True)
    if contract_digest(original)!=retained["base_digest"]:
        _fail("revision_conflict")
    service._assert_editable(draft)
    identity = (draft.get("metadata") or {}).get("identity") or {}
    if (not expected_id or draft["agent_id"]!=expected_id or identity.get("confirmed_agent_id")!=expected_id
            or current["manifest"]["slug"]!=expected_id):
        _fail("identity_pending")
    old_id = original["manifest"]["slug"]
    if old_id!=expected_id:
        if (identity.get("previous_agent_id")!=old_id or identity.get("validation_invalidated_revision")!=revision
                or revision!=target["revision"]+1):
            _fail("revision_conflict")
        original = copy.deepcopy(original)
        original["manifest"].update(slug=expected_id,validation=service._not_tested_identity_validation())
    elif revision!=target["revision"]:
        _fail("revision_conflict")
    if content_digest(original)!=content_digest(current):
        _fail("revision_conflict")
    proposal = retained["proposal"]
    if not proposal["edits"]:
        if proposal.get("checks"):
            verify_only(coordinator,{**target,"revision":revision},proposal["checks"],stop_check=stop_check)
        return revision, None
    checked = prepare(coordinator,{**target,"revision":revision},proposal,stop_check=stop_check)
    if (checked["check_binding"]!=retained["check_binding"] or checked["readback"]!=retained["readback"]
            or checked["changed"]!=retained["changed"]):
        _fail("candidate_verification_changed")
    return revision, checked

def apply(coordinator, target, candidate):
    """Apply exactly the server-held verified proposal. The domain CAS and receipt commit together."""
    ident = _identity(target)
    if not isinstance(candidate, dict) or not isinstance(candidate.get("target"), dict):
        _fail("candidate_invalid")
    bound = {k: candidate.get(k) for k in ("target", "base_revision", "base_digest", "candidate_digest", "proposal")}
    if "check_binding" in candidate:
        bound["check_binding"] = candidate["check_binding"]
    if (candidate.get("digest") != content_digest(bound) or _identity(bound["target"]) != ident
            or bound["target"].get("revision") != bound["base_revision"]
            or target.get("revision") not in (None, bound["base_revision"])):
        _fail("candidate_mismatch")
    receipt, revision = candidate["digest"], bound["base_revision"]
    service, draft, current_rev, material = _snapshot(coordinator, ident)
    def saved(new_revision, recovered=False, status="saved"):
        return {"target": {**ident, "revision": new_revision}, "revision": new_revision, "digest": receipt,
                "status": status, "recovered": recovered}
    def receipts(current):
        metadata = current.get("metadata", {}) if ident["kind"] == "agent" else current.composition
        return (metadata.get("work_assistant_saves") or {}).get(receipt)
    previous = receipts(draft)
    if previous is not None:
        return saved(previous, recovered=True)
    def recheck(current, rev, source):
        if rev != revision or contract_digest(source) != bound["base_digest"]:
            _fail("revision_conflict")
        if "check_binding" in bound:
            tests = bound["proposal"].get("checks",[])
            binding = {"validator":_validator_binding(),"ordered_checks":content_digest(tests),
                "visibility":content_digest(sorted(current.get("metadata",{}).get("private_source_files") or ()) if ident["kind"]=="agent" else [])}
            passed = [{"kind":s["kind"],"path":s["path"],"status":"passed"} for s in tests]
            if binding!=bound["check_binding"] or candidate.get("verification",{}).get("fixture_checks")!=passed:
                _fail("candidate_verification_changed")
        checked, diff = _build(service, ident, current, source, bound["proposal"]["edits"])
        if contract_digest(checked) != bound["candidate_digest"]:
            _fail("candidate_changed")
        return checked, diff
    if ident["kind"] == "agent":
        checked, diff = recheck(draft, current_rev, material)
        if not diff:
            return saved(revision, status="unchanged")
        op = service._reserve_operation(ident["id"], revision, "feedback")
        status = "failed"
        try:
            service._apply_package(ident["id"], revision, checked, kind="feedback", operation_id=op["operation_id"],
                safe_runtime=False, record_turn=False, work_candidate_digest=receipt)
            status = "completed"
            return saved(revision + 1)
        finally:
            service._finish_operation(ident["id"], op["operation_id"], status)
    outcome = {}
    def commit(current):
        old = receipts(current)
        if old is not None:
            outcome.update(saved(old, recovered=True))
            return None
        service._assert_assistant_idle(current)
        checked, diff = recheck(current, current.revision, current.workflow)
        if not diff:
            outcome.update(saved(revision, status="unchanged"))
            return None
        apply_checked_draft(service, current, checked)
        current.composition.setdefault("work_assistant_saves", {})[receipt] = current.revision
        outcome.update(saved(current.revision))
        return diff
    service.store.mutate_workflow_assistant(ident["id"], commit)
    if outcome["status"] == "saved":
        service.assistant.sync_projection(ident["id"])
    return outcome
