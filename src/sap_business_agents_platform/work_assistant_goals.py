"""Task-local, deterministic scope and candidate coverage. No grants from page hints."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from .agent_feedback_context import safe_context
from .authoring_harness import content_digest
from .work_assistant_sources import conversation

Short = Annotated[str, Field(max_length=180)]


class Page(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step: Short = ""
    title: Short = ""
    fields: list[Short] = Field(default_factory=list, max_length=200)
    actions: list[Short] = Field(default_factory=list, max_length=20)
    issues: list[Short] = Field(default_factory=list, max_length=16)
    annotation: Short = ""
    selected: Short = ""
    hasLocalChanges: bool = False
    includeLocal: bool = False
    local: dict[Short, Annotated[str, Field(max_length=4096)]] = Field(default_factory=dict, max_length=8)


PURPOSE = {
    "/manifest/title/zh": ("中文名称","Chinese name"),
    "/manifest/title/en": ("英文名称","English name"),
    "/manifest/summary/zh": ("中文说明","Chinese summary"),
    "/manifest/summary/en": ("英文说明","English summary"),
    "/manifest/owner": ("业务域","Business domain"),
    "/manifest/sapModules": ("SAP 业务组件","SAP business components"),
    "/manifest/module": ("目录归类","Catalog grouping"),
    "/manifest/slug": ("技术 ID","Technical ID"),
}
SEPARATE = {"/manifest/module":"catalog", "/manifest/slug":"technical-identity"}
PURPOSE_HELP = {
    "/manifest/module": "平台目录归类，仅影响导航；不是 SAP 组件词表。Catalog grouping only.",
    "/manifest/slug": "技术身份，需单独检查可用性并确认。Technical ID; separate confirmation required.",
    "/manifest/owner": "业务领域，不是人员或目录代码。Business domain, not a person or a catalog code.",
    "/manifest/sapModules": "SAP 应用组件列表，可用细分组件；不受目录枚举限制。SAP components, including subcomponents.",
}


def decision_fields(goal, decisions):
    """A user decision protects its fields, not every temporary test in the task."""
    paths = set()
    for decision in decisions:
        text = str(decision.get("question",""))+" "+str(decision.get("answer",""))
        for field in goal.get("fields",[]):
            if any(field[k].casefold() in text.casefold() for k in ("zh","en","path")):
                paths.add(field["path"])
    return sorted(paths)


def field_policy(group, message):
    """Derive restrictions from the user's words and server fields, not the tool's claimed intent."""
    scope = group.get("scope", [])
    required, fixed, preserve = [], {}, []
    if "expected" in group and len(scope) == 1:
        fixed[scope[0]] = group["expected"]
    for field in group["fields"]:
        path = field["path"]
        if path not in scope:
            continue
        alias = {"/manifest/slug": r"技术\s*ID|technical\s*id",
                 "/manifest/sapModules": r"SAP\s*(?:业务)?组件|sapModules"}.get(path, "")
        pattern = "|".join(filter(None,[alias, *(re.escape(field[k]) for k in ("zh","en","path"))]))
        clauses = [c for c in re.split(r"[,，；;。\n]",message) if re.search(pattern,c,re.I)]
        if any(re.search(r"保留原|保持|不变|无需修改|不要改|不得改|不修改|不改|unchanged|do not change|\bkeep\b",c,re.I) for c in clauses):
            preserve.append(path)
        for c in clauses:
            match = re.search(r"(?:"+pattern+r")\s*(?:改为|改成|设置为|设为|指定为|为|\bto\b|=)\s*"
                              r"(?:[“「\"]([^”」\"]+)[”」\"]|([A-Za-z0-9_-]+)$)",c.strip(),re.I)
            if match and not re.fullmatch(r"(?:appropriate|suitable|better|reasonable)",match[2] or "",re.I):
                fixed[path] = match[1] or match[2]
        if path in SEPARATE and path not in preserve and (path in fixed or
                (not group["all"] or any(EDIT.search(c) for c in clauses)) and
                not any(re.search(r"建议|推荐|仅供|suggest|recommend",c,re.I) for c in clauses)):
            required.append(path)
    if isinstance(fixed.get("/manifest/sapModules"),str):
        fixed["/manifest/sapModules"] = [fixed["/manifest/sapModules"]]
    group.update(requiredActions=required, fixedValues=fixed, preserve=preserve)

TECHNICAL = {"status", "source_complete", "successful_source_count", "error", "errors", "source_count"}
ALL = re.compile(r"(?:全部|所有|每一?个|各个|逐一|逐个|各项).{0,8}(?:字段|栏位|内容|项目|表单)|(?:字段|栏位).{0,6}(?:都|全部)|\b(?:all|every|each)\b.{0,30}\bfields?\b", re.I)
EDIT = re.compile(r"修改|(?:^|请|帮我)修订|改为|改成|修复|调整|更新|完善|填[写充好]|设置|设为|优化|写入|补齐|翻译|重写|更改|改一下|\b(?:change|update|set|fix|edit|replace|fill|rename|rewrite|improve)\b", re.I)
READ = re.compile(r"不(?!变[，,。；;])(?:要|做|用|允许|必)?.{0,4}(?:改|设置|保存|调整)|仅(?:分析|检查|查看)|(?:^|请)(?:分析|解释|比较|查看|诊断|检查原因)|怎么|如何|为什么|\b(?:why|how|do not|don't|read.only)\b", re.I)


def _field(path, labels, value):
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return {"path":path, "zh":labels[0], "en":labels[1], "action":SEPARATE.get(path,"edit"),
            "saved":value if len(text) <= 1400 else {"read_with":"object_read", "chars":len(text)}}


def _path(name):
    return name.replace("~", "~0").replace("/", "~1")


def _business_fields(material, draft, step):
    m = material["manifest"]
    if step == "purpose":
        result = []
        for path, label in PURPOSE.items():
            value = m
            for part in path.split("/")[2:]:
                value = value.get(part) if isinstance(value, dict) else None
            if path == "/manifest/module":
                value = draft.get("catalog_module") or draft.get("metadata",{}).get("catalog_module") or value
            field = _field(path, label, value)
            field.update(valueType="string[]" if path == "/manifest/sapModules" else "string",
                         editable=path not in SEPARATE, meaning=PURPOSE_HELP.get(path,label[1]))
            result.append(field)
        return result
    execution = m.get("execution",{})
    if step == "io":
        from .security import sensitive_input_properties
        schema = execution.get("inputSchema",{})
        private = set(sensitive_input_properties(schema))
        return [_field("/manifest/execution/inputSchema/properties/"+_path(key),
                       (key,key), spec if key not in private else {"protected":True})
                for key,spec in schema.get("properties",{}).items() if not spec.get("x-sapba-server-default")]
    if step == "logic":
        return [_field("/manifest/execution/"+k,(k,k),v) for k,v in execution.items() if k != "inputSchema"]
    return []


def describe(state, target, page, runs, message, *, catalogue=None):
    """The browser may narrow focus, never supply authoritative fields, records or privileges."""
    hint = (page or Page()).model_dump(exclude={"local","includeLocal"}, exclude_defaults=True)
    step = hint.get("step","")
    kind = target["kind"]
    group = {"step":step, "view":safe_context(hint), "fields":[], "followUps":[],
             "limits":"Page hints only. Use tools to check saved records; form values not supplied."}
    if kind == "run":
        with state.store._connect() as db:
            group["query"] = conversation(db, target["id"])
        group["run"] = next((x for x in runs if x["run_id"]==target["id"]),None)
    if kind not in ("agent","workflow"):
        return group
    instruction = edit_instruction(message)
    all_fields = bool(ALL.search(instruction))
    request = re.sub(r"(?:暂时?|先)?(?:不|别|勿|无需|不要)(?:自动)?(?:保存|落盘|提交|应用|写入)|(?:do not|don't) save", "", message, flags=re.I)
    # Wording is a scope hint only. A staged edit + native handover decides delivery.
    request = edit_instruction(request)
    group["edit"] = bool(EDIT.search(request) and not READ.search(request))
    group["all"] = all_fields
    if not step and kind == "agent" and (all_fields or any(p in message for p in PURPOSE)):
        if not any(p in message for p in PURPOSE):
            group["missingPage"] = True
            return group
        step = group["step"] = "purpose"
    if not step and not page:
        if all_fields:
            group["missingPage"] = True
        return group
    from .work_assistant_candidates import _snapshot, _visible_material
    _, draft, _, raw = _snapshot(state, target)
    material = _visible_material(kind,draft,raw)
    if kind == "agent":
        fields = _business_fields(material,draft,step)
        meta = draft.get("metadata",{})
        if catalogue is not None:
            from .work_assistant_catalog import related_terms
            catalogue.related_terms = related_terms(material["manifest"])
        group["object"] = {"status":draft.get("status"),"revision":draft.get("revision"),
                           "identity":safe_context(meta.get("identity") or {}),
                           "trial":draft.get("validation_run_id"),"pendingReview":bool(meta.get("pending_review"))}
        manifest = material["manifest"]
        execution = manifest.get("execution",{})
        params = (manifest.get("authoring") or {}).get("parameterization",{})
        group["inputs"] = list(execution.get("inputSchema",{}).get("properties",{}))
        group["outputs"] = list(execution.get("outputSchema",{}).get("properties",{}))
        if execution and not set(group["outputs"])-TECHNICAL:
            group["followUps"].append("technical_outputs_only")
        source = next((r for r in runs if r.get("relation")=="imported_query" and r["owner"]==target),None)
        if source:
            with state.store._connect() as db:
                group["sourceRun"] = source["run_id"]
                group["query"] = conversation(db, source["run_id"])
        hashes = {k:v for k,v in params.get("sample_value_hashes",{}).items() if k in group["inputs"]}
        if hashes:
            group["sampleHashes"] = hashes
    else:
        from .workflow_candidate import ROOT_FIELDS
        labels = {"title":"工作流名称","description":"工作流描述","nodes":"节点","connections":"连接",
                  "inputSchema":"输入参数","outputSchema":"输出参数","outputs":"输出映射","policies":"策略"}
        fields = [_field("/"+_path(k), (labels.get(k,k),k), v) for k,v in material.items() if k in ROOT_FIELDS]
        if page and page.selected and not all_fields and page.selected.count("/") > 1:
            from .work_assistant_candidates import _pointer
            from .runtime_contract import RuntimeContractError
            if any(under(page.selected,f["path"]) for f in fields):
                try:
                    value = _pointer(material,page.selected)
                except (RuntimeContractError, ValueError, TypeError):
                    group["missingPage"] = True
                else:
                    fields.append(_field(page.selected,(page.selected,page.selected),value))
    group["fields"] = fields
    if fields:
        group["limits"] = "Saved field index. Load large objects by path; separate actions require the original controls."
    if page and page.includeLocal and page.local:
        group["unsavedReferenceOnly"] = safe_context({k:v for k,v in page.local.items() if k in PURPOSE
                                                     and any(f["path"]==k for f in fields)})
    if all_fields and not fields:
        group["missingPage"] = True
    explicit = [f for f in fields if any(v.casefold() in instruction.casefold() for v in (f["path"],f["zh"],f["en"]))]
    if kind == "agent" and step=="purpose":
        for match, path in ((r"名称|标题|\btitles?\b", "/manifest/title/"),(r"说明|描述|summar(?:y|ies)", "/manifest/summary/"),
                            (r"业务域|\bowner\b","/manifest/owner"), (r"SAP\s*(?:业务)?组件|sapModules","/manifest/sapModules"),
                            (r"技术\s*ID|technical id","/manifest/slug")):
            if explicit and path.endswith("/"):
                continue
            if re.search(match, instruction, re.I) and not any(f["path"].startswith(path) for f in explicit):
                explicit.extend(f for f in fields if f["path"].startswith(path))
    selected = [f for f in fields if f["path"]==hint.get("selected")]
    if kind == "workflow" and selected and selected[0]["path"] in instruction:
        # A pointer such as /nodes/0/title/zh must not also match the root
        # /title and /nodes fields simply because their names are substrings.
        remainder = instruction.replace(selected[0]["path"], "")
        explicit = selected + [f for f in explicit if f not in selected and f["path"] in remainder]
    if not all_fields and page and page.selected and not selected and not explicit:
        group["missingPage"] = True
    if selected and explicit and all(under(selected[0]["path"], f["path"]) for f in explicit):
        explicit = selected
    group["scope"] = [f["path"] for f in (fields if all_fields else explicit or selected)]
    if len(group["scope"])==1 and group["edit"]:
        exact = EXACT_VALUE.search(message)
        if not exact and kind == "agent" and step == "purpose" and group["scope"][0] != "/manifest/sapModules":
            exact = re.search(r'(?:改为|改成|设置为|设为|业务域为|名称为|说明为|\bto\s+)\s*([^，。；,;\s"“”「」]{1,60})[。!！ ]*$',message,re.I)
            if exact and re.search(r"合适|合理|更好|适当|恰当|适合|并|以及",exact[1]):
                exact = None
        if exact:
            group["expected"]=exact[1]
    if group["edit"]:
        group["specifiedValues"] = explicit_values(message)
        field_policy(group, message)
    if all_fields and not group["edit"] and group["scope"] and (
            READ.search(request) or PREVIEW.search(request) or re.search(r"检查|核对|审阅|评估|\b(?:check|review|inspect)\b", request, re.I)):
        group["inspection"] = True
    return group


def inspect_fields(goal, args):
    """Non-mutating assessment. An inspection cannot produce a saveable candidate."""
    if not goal.get("inspection") or goal.get("edit"):
        raise ValueError("work_goal_inspection_only")
    rows = args.get("items")
    scope = set(goal["scope"])
    if not isinstance(rows, list) or len(rows) != len(scope):
        raise ValueError("work_goal_review_incomplete")
    fields = {f["path"]:f for f in goal["fields"]}
    assessed = []
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("path"), str) or row["path"] not in scope
                or row.get("status") not in ("retained", "separate", "needs_confirmation", "blocked", "recommend")
                or not isinstance(row.get("reason",""), str)):
            raise ValueError("work_goal_review_mismatch")
        field = fields[row["path"]]
        scope.remove(row["path"])
        assessed.append({**{k:field[k] for k in ("path","zh","en")}, "status":row["status"],
                         "reason":safe_context(row.get("reason",""))})
    return {"review":"inspected", "items":assessed, "issues":[],
            "followUps":goal.get("followUps",[])}


def preview_responses(kind, fields=(), candidate=None):
    """Only public purpose fields from the pinned revision. All IDs, actions and histories are synthetic."""
    m = {"slug":"preview-agent","title":{"zh":"隔离示例","en":"Isolated sample"},
         "summary":{"zh":"测试数据","en":"Synthetic data"},"module":"MM","version":"0.1.0",
         "sapModules":[],"owner":"","execution":{"inputSchema":{"type":"object","properties":{}},
            "steps":[],"outputSchema":{"type":"object","properties":{}}}}
    if kind=="agent":
        overrides = {e["path"]:e.get("value") for e in (candidate or {}).get("proposal",{}).get("edits",[])}
        for f in fields:
            p=f["path"]
            if p in SEPARATE or p not in PURPOSE:
                continue
            value = safe_context(overrides.get(p,f["saved"]))
            key,*lang = p.split("/")[2:]
            if lang and isinstance(value,str):
                m[key][lang[0]]=value
            elif isinstance(value,(str,list)):
                m[key]=value
    sample = {"draft_id":"preview","agent_id":"preview-agent","revision":1,"status":"draft",
              "target_version":"0.1.0","catalog_module":"MM","technical_identity":{"kind":"new_agent","locked":False},
              "package":{"manifest":m,"rules":"","readme":"","files":{}},"validation":{},"metadata":{}}
    schema = {"type":"object","properties":{},"required":[]}
    flow = {"draft_id":"preview","revision":1,"status":"draft","workflow":{"id":"preview","version":"0.1.0",
            "nodes":[],"connections":[],"title":{"zh":"隔离工作流","en":"Preview workflow"},
            "description":{"zh":"模拟检查","en":"Synthetic inspection"},
            "inputSchema":schema,"outputSchema":schema,"outputs":{},"policies":{}},
            "validation":{},"composition":{}}
    sdks = [{"provider_id":provider,"sdk_id":provider+"-preview","selected":provider=="codex",
             "name":{"zh":name+"（模拟）","en":name+" (synthetic)"},
             "enabled":True,"installed":True,"platform_supported":True,"selectable":False,
             "current_version":"preview","cli_version":"preview","check_status":"not_checked",
             "authentication":{"status":"not_checked","authenticated":None,"capabilities":{},"blockers":[]}}
            for provider,name in (("codex","Codex"),("workbuddy","WorkBuddy"))]
    run = {"run_id":"preview","mode":"free_query","query":"示例 / Synthetic","status":"completed",
           "input":{},"result":None,"events":[],"created_at":"2026-01-01T00:00:00Z"}
    return {"/api/system/sdk-runtimes":{"items":sdks,"default_provider_id":"codex"},
            **{"/api/system/sdk-runtimes/"+s["provider_id"]+"/models":{"items":[]} for s in sdks},
            "/api/agents":[],"/api/agents/catalog":[],"/api/workflows/catalog":[],
            "/api/plugins":{"items":[]},"/api/plugins/catalog":{"items":[],"next_offset":None},
            "/api/plugins/setup-options":{"items":[]},"/api/plugins/connections":{"items":[]},
            "/api/plugins/runtime-adapters":{"items":[]}, "/api/runs/preview":run,
            "/api/authoring/agents/preview/ui-state":{},
            "/api/authoring/agents/preview/acceptance-campaigns":[],
            "/api/authoring/agents/preview":sample, "/api/authoring/agents":{"drafts":[sample]},
            "/api/authoring/workflows/preview":flow, "/api/authoring/workflows":{"drafts":[flow]},
            "/api/authoring/workflows/preview/conversation":{"turns":[],"current_turn":0,"revision":1}}


def explicit_values(text):
    return re.findall(r'(?:改为|改成|设置为|设为|指定|确认使用|保留|\buse\b|\bto\b)\s*["“「]([^"”」]+)["”」]',text,re.I)


def narrow(goal, answer):
    """A reply only changes the checklist when the user explicitly names a subset."""
    if goal.get("scope"):
        reply = {"fields":goal.get("fields",[]),"scope":goal["scope"],"all":True}
        field_policy(reply,answer)
        goal = {**goal, "fixedValues":{**goal.get("fixedValues",{}),**reply["fixedValues"]},
                "preserve":sorted(set(goal.get("preserve",[])+reply["preserve"])),
                "requiredActions":sorted(set(goal.get("requiredActions",[])+reply["requiredActions"]))}
    if values := explicit_values(answer):
        goal = {**goal,"specifiedValues":[*goal.get("specifiedValues",[]),*values]}
    if not re.search(r"只(?:需|要)?(?:改|处理|修改|保留|完善)|仅(?:改|处理|修改|保留|完善)|\bonly\b",answer,re.I):
        return goal
    allowed = set(goal.get("scope",[]))
    fields = [f["path"] for f in goal.get("fields",[]) if f["path"] in allowed and any(
        name.casefold() in answer.casefold() for name in (f["zh"],f["en"],f["path"]))]
    if not fields or len(fields)>=len(allowed):
        return goal
    return {**goal,"all":False,"scope":fields,"scopeChange":answer}


def transient_safe(observation):
    # Resume never re-sends unsaved references or claims a now absent screenshot.
    result = {**observation}
    for key in ("page","reference_page"):
        if key in result:
            result[key]=portable(result[key])
    if "screenshot" in result:
        result["screenshot"]="Original attachment not replayed; ask for a new reference if needed."
    return result


def portable(goal):
    return {k:v for k,v in goal.items() if k!="unsavedReferenceOnly"}


def unknown(message):
    return bool(re.fullmatch(r"(?:暂时|我|目前|我暂时)?(?:不知道|不清楚|无法确认|不确定|没有依据|unknown|unsure|not sure|i don['’]?t know)[！!。.\s]*",message.strip(),re.I))


def _sample_in(text, hashes):
    for token in re.findall(r"[a-zA-Z0-9][a-zA-Z0-9._/-]*", text):
        digest = hashlib.sha256(json.dumps(token,ensure_ascii=False).encode()).hexdigest()
        if "sha256:"+digest in hashes:
            return True
    return False


def under(path, root):
    return path == root or path.startswith(root + "/")


def summary_scope(goal):
    """Only flag a concrete restriction independently supported by the saved title pair and description."""
    path = "/manifest/summary/en"
    if (not goal.get("all") or not goal.get("edit") or goal.get("step") != "purpose"
            or path not in goal.get("scope", []) or path in goal.get("preserve", [])
            or path in goal.get("fixedValues", {})):
        return None
    fields = {f["path"]: f["saved"] for f in goal["fields"] if isinstance(f.get("saved"), str)}
    title = fields.get("/manifest/title/en", "")
    match = re.search(r"\b(?:specified|selected|given|particular|individual|single)\s+([a-z]+(?:[ -][a-z]+){0,2})\s*$", title, re.I)
    if not match:
        return None
    zh = fields.get("/manifest/title/zh", "")
    description = fields.get("/manifest/summary/zh", "")
    if not any(marker in zh and marker in description for marker in ("指定", "选定", "所选", "单个")):
        return None
    return match.group()


def _summary_covers(value, restriction):
    # Allow changes in word order and common paraphrases. An uncertain result
    # requires review, never a replacement inferred from the field text.
    if not isinstance(value, str):
        return False
    qualifiers = r"\b(?:specifi\w*|select\w*|given|particular|individual|single|chosen|requested|provided|one|input|entered|supplied|designated|target)\b"
    nouns = re.findall(r"[a-z]+", restriction.casefold())[1:]
    return bool(re.search(qualifiers, value, re.I) and all(
        re.search(r"\b" + re.escape(noun) + r"s?\b", value, re.I) for noun in nouns))


def evaluate(goal, candidate, message, *, keep=(), recommendations=None, actual=None, previous=None):
    """Derive all dispositions from a verified diff. Never trust a model-reported change."""
    scope = goal.get("scope", [])
    changes = {d["path"]:d for d in candidate["diff"]}
    def current(path,saved):
        if actual is not None and path not in SEPARATE:
            from .work_assistant_candidates import _pointer, RuntimeContractError
            try:
                return _pointer(actual,path)
            except RuntimeContractError:
                return None
        return changes.get(path,{}).get("after",saved)

    issues = []
    advice = []
    if goal.get("missingPage"):
        issues.append("page_scope_unknown")
    fixed = goal.get("fixedValues", {})
    if "expected" in goal and not fixed and len(scope)==1:
        fixed = {scope[0]:goal["expected"]}
    for path, expected in fixed.items():
        if path in scope and path not in SEPARATE:
            saved = next((f["saved"] for f in goal.get("fields",[]) if f["path"]==path),None)
            if current(path,saved)!=expected:
                issues.append("requested_value_mismatch")
            elif not changes and len(scope)==1:
                keep = scope
    for path in goal.get("preserve",[]):
        if any(under(p,path) or under(path,p) for p in changes):
            issues.append("keep_value_required:"+path)
    if scope and goal.get("inspection") and goal.get("all"):
        issues.append("inspection_only")
    if scope:
        for path in set(changes) | {edit["path"] for edit in candidate["proposal"]["edits"]}:
            if not any(under(path,p) for p in scope if p not in SEPARATE):
                issues.append("outside_scope:"+path)
    rows = []
    recommendations = dict(recommendations or {})
    keep = set(keep)
    restriction = summary_scope(goal)
    for row in (previous or {}).get("items",[]):
        if row["path"] not in scope: continue
        if row["status"]=="retained":
            keep.add(row["path"])
        elif row["status"]=="separate" and row.get("reason"):
            recommendations.setdefault(row["path"],row["reason"])
    for field in goal.get("fields",[]):
        path = field["path"]
        if path not in scope:
            continue
        changed = [p for p in changes if under(p,path)]
        value = current(path,field["saved"])
        row = {"path": path, "zh": field["zh"], "en": field["en"]}
        if path in SEPARATE:
            row.update(status="separate", action=SEPARATE[path], current=field["saved"])
            if path in recommendations:
                row["reason"] = safe_context(recommendations[path])
                row["suggested"] = row["reason"]
            if path in goal.get("requiredActions",scope if not goal.get("all") else []):
                row["required"] = True
                issues.append("separate_action_required:" + path)
            elif not row.get("reason") and path not in goal.get("preserve",[]):
                issues.append("separate_suggestion_missing:" + path)
            elif path in goal.get("preserve",[]):
                row["status"] = "retained"
        else:
            row["status"] = "changed" if changed else "retained" if path in keep else "untouched"
            if path == "/manifest/summary/en" and restriction and not _summary_covers(value, restriction):
                issues.append("summary_scope_missing:" + path)
            if changed and path in PURPOSE and isinstance(value,(str,list)):
                row.update(before=safe_context(field["saved"]), after=safe_context(value))
            if not changed and path not in keep and goal.get("edit"):
                issues.append("not_addressed:" + path)
            if goal.get("edit") and path in PURPOSE and (goal.get("all") or "expected" not in goal):
                if value in ("", None, []):
                    issues.append("unresolved_placeholder:" + path)
                elif value in (["Common"], '["Common"]', "Unassigned") or (
                        path.startswith("/manifest/summary/") and re.search(
                        r"由已验证的自由 SAP 查询生成|generated from a validated free SAP query", str(value), re.I)):
                    advice.append("review_default:" + path)
                if path.startswith(("/manifest/title/", "/manifest/summary/")):
                    if _sample_in(str(value), goal.get("sampleHashes", {}).values()):
                        if str(value) not in goal.get("specifiedValues",[]):
                            issues.append("runtime_input_in_name:" + path)
                    if path.startswith("/manifest/title/") and re.search(r"[?？]\s*$", str(value)):
                        advice.append("question_as_name:" + path)
            if any(issue.endswith(":" + path) and not issue.startswith("not_addressed:") for issue in issues):
                row["status"] = "needs_correction"
            if "runtime_input_in_name:"+path in issues:
                row["status"] = "needs_confirmation"
        rows.append(row)
    if not rows:
        rows = [{"path":path,"status":"changed"} for path in changes]
    if not candidate["changed"] and not rows:
        issues.append("no_effect")
    return {"digest":candidate["digest"], "items":rows, "issues":sorted(set(issues)), "advice":advice,
            "followUps":goal.get("followUps",[]), "review":"required" if issues else "direct"}


# An opt-in client policy cannot turn a question, a negative instruction or
# untrusted page data into permission to write.
PREVIEW = re.compile(
    r"(?:先|暂|请|仍)?(?:不(?!变[，,。；;])|别|勿|无需|禁止|避免).{0,10}(?:保存|落盘|提交|应用|生效|写入)|"
    r"预览|仅供|建议|方案|解释|说明一下|分析一下|是否|能否|可否|可不可以|为什么|原因|上次.*改|改了什么|怎么|请问|只看|吗|[?？]\s*$|"
    r"\b(?:preview|plan|suggest(?:ion)?s?|recommend(?:ation)?s?|without saving|no save|explain|advice|diagnos(?:e|is)|what|can we|could we|should)\b", re.I)


EXACT_VALUE = re.compile(r'(?:改为|改成|设置为|设为|为|\bto\s+)["“「]([^"“”「」\n]+)["”」][。.!！ ]*$', re.I)


def edit_instruction(message):
    """A trailing quoted replacement is field data. Keep all surrounding instructions."""
    match = EXACT_VALUE.search(message)
    if match and EDIT.search(message[:match.start(1)]):
        left, right = message[match.start(1)-1], message[match.end(1)]
        if (left, right) in {('"','"'), ('“','”'), ('「','」')}:
            return message[:match.start(1)] + message[match.end(1):]
    return message


def staging_guide(goal):
    """Describe this page's candidate contract. Values are suggestions only, never a grant."""
    scope = set(goal.get("scope", []))
    editable = [f["path"] for f in goal.get("fields", []) if f["path"] in scope - SEPARATE.keys()]
    suggestions = {f["path"]:f["saved"] for f in goal.get("fields", []) if f["path"] in scope & SEPARATE.keys()
                   and f["path"] not in goal.get("preserve", []) and isinstance(f.get("saved"),str)}
    guide = {"tool":"prepare", "reviewPaths":editable,
             "instruction":"Use the saved fields above. Stage a full proposal directly with prepare. Omit base. "
             "Use edits for changed paths, keep for unchanged paths. Check NEW values in prepare.checks, "
             "not offline_check (which reads the OLD revision). " + VERIFIED_HANDOFF}
    if suggestions:
        guide.update(recommendations=suggestions, instruction=guide["instruction"] +
            " 逐项核对独立控件。全页编辑中建议沿用的独立控件必须把路径列入 keep，"
            "建议更改的独立控件在 recommendations 提交原始建议值。首次请省略 base。"
            " In the SAME call, include each reviewed separate path once. For full-page edits include "
            "unchanged recommendations in keep and submit new suggestions as raw values in recommendations. "
            "Omit unused optional fields entirely. Once verified, finish without restaging the same changes.")
        if goal.get("all"):
            guide["reviewPaths"] += list(suggestions)
    if goal.get("step")=="purpose" and goal.get("all"):
        guide["instruction"] += (" Check that the English and Chinese summaries describe the same scope "
                                 "and restrictions. Correct omissions. No catalog research is needed for wording.")
        if restriction := summary_scope(goal):
            guide["summaryScope"] = {"path": "/manifest/summary/en", "savedTitleRestriction": restriction}
            guide["instruction"] += (" Preserve the scope identified in summaryScope in the English summary. "
                                     "A punctuation-only change cannot repair a missing restriction.")
    return guide


VERIFIED_HANDOFF = (
    "你的任务是核验候选。仅在明确要求编辑、全部要求均已核实且允许保存时，以 outcome=complete "
    "提交候选供平台保存一次。平台负责后续保存及读回，无需其他工具。不要声称已经保存。"
    "For verified, authorized edits finish with complete. The platform handles persistence and readback "
    "after your response. There is intentionally no save tool. For unresolved work use clarify or blocked."
)


def can_save(message):
    instruction = edit_instruction(message)
    return not PREVIEW.search(instruction) and not READ.search(instruction) and not re.search(
        r"^(?:请)?(?:仅|只)(?:分析|检查|查看|评估)|\b(?:read.only|analysis only|inspect only)\b", instruction, re.I)
