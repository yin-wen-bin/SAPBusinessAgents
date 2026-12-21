"""SDK tool descriptors; concrete authorization stays in the receiving tool."""
PAGE = " offset limit repeat_full"
REF = " owner owner_id"
SCHEMA = {
    "object_search":"!kind !query cursor"+PAGE, "object_read":"path"+REF+PAGE,
    "capability_use":"!operation !id inputs version"+PAGE,
    "capability_search":"kind query id"+PAGE, "catalog_search":"kind query cursor"+PAGE,
    "catalog_read":"!kind !id version path expected_sha256"+PAGE, "investigate":"!reads",
    "revision_read":"!revision"+REF+PAGE,"revision_compare":"!before !after"+REF+PAGE,
    "related_runs":"via campaign_id cursor"+REF+PAGE, "run_read":"!run_id section after"+PAGE,
    "evidence_read":"!run_id !evidence_ref"+PAGE, "source_search":"!query run_id cursor"+PAGE,
    "source_read":"!path line run_id expected_sha256"+PAGE, "document_search":"query cursor"+PAGE,
    "public_search":"query cursor"+PAGE, "document_read":"!id expected_sha256"+PAGE, "native_search":"!query",
    "history_read":"turn_id cursor"+PAGE, "previous_source":"!turn_id !index repeat_full",
    "project_search":"!query cursor"+PAGE, "project_read":"!path"+PAGE,
    "project_edit":"!path !expected_sha256 text find replace", "project_diff":PAGE, "project_status":PAGE, "project_output":"!attempt"+PAGE,
    "project_command":"!path !runner argv", "project_test":"!path !runner", "project_check":"!path",
    "proposal_read":"path"+PAGE, "candidate_check":"checks", "offline_check":"!checks"+REF,
    "prepare":"!edits checks keep recommendations base reason", "inspect_fields":"!items",
    "handoff":"!kind question inputs", "page_status":"", "project_propose":"",
    "test_browser":"!action route file sha256 find replace control text offset delta",
    "message_read":PAGE,
}
ENUM = {("capability_use","operation"):["agent_version","skill_validate_input"],
        ("capability_search","kind"):["plugin","skill"], ("object_search","kind"):["agent","workflow","run"],
        ("catalog_read","kind"):["agent","workflow"], ("catalog_search","kind"):["agent","workflow"],
        ("project_test","runner"):["pytest","node_test"], ("project_command","runner"):["python","node"]}
RECORDS = {"reads":("name args","name args"), "edits":("op path value","op path"),
           "checks":("kind inputs path expected","kind path expected"), "items":("path status reason","path status")}


def field(name, key):
    if key in ("expected","value"):
        return {}
    if key == "expected_sha256":
        return {"type":["string","null"]}
    if key in RECORDS:
        keys, required = RECORDS[key]
        return {"type":"array","items":{"type":"object","properties":{k:field(name,k) for k in keys.split()},
                                        "required":required.split(),"additionalProperties":False}}
    if key == "op":
        return {"type":"string","enum":["add","replace","remove"]}
    if key == "kind" and name in ("prepare","candidate_check","offline_check"):
        return {"type":"string","enum":["field_equals","rule_output_equals"]}
    if key == "keep":
        return {"type":"array","items":{"type":"string"},"description":"Reviewed JSON pointers to retain. Include /manifest/module and /manifest/slug if reviewed and retained in a full-page Agent edit."}
    if name == "prepare" and key == "base":
        return {"type":"string","description":"Omit for a full proposal, including the first call. Only for extending a previous candidate by its exact digest. Never use a revision or an empty string."}
    if key == "recommendations":
        from .work_assistant_goals import SEPARATE
        return {"type":"object","additionalProperties":False,
                "properties":{p:{"type":"string","minLength":1} for p in SEPARATE},
                "description":"Raw suggested values only, not explanations or edits."}
    if key == "argv":
        return {"type":"array","items":{"type":"string"}}
    if key in ("args","inputs"):
        return {"type":"object"}
    if key == "limit":
        return {"type":"integer","minimum":1}
    if key in ("offset","cursor","line","index"):
        spec = {"type":"integer","minimum":int(key=="line")}
        if key=="cursor":
            spec["maximum"]=2**63-1
        if key=="line":
            spec["description"]="1-based; omit offset."
        return spec
    if key in ("after","before","revision","delta"):
        return {"type":"integer"}
    if key=="repeat_full":
        return {"type":"boolean"}
    return {"type":"string", **({"enum":ENUM[name,key]} if (name,key) in ENUM else {})}


def argument_error(problem):
    """Return structural facts only; jsonschema messages can include the entire submitted draft."""
    path = list(problem.absolute_path)
    spec = problem.schema
    expected = {k:spec[k] for k in ("type","minimum","maximum","minLength","enum","required") if k in spec}
    if problem.validator == "additionalProperties":
        expected["allowed"] = list(spec.get("properties", {}))
    field = path[0] if path else None
    hints = {
        "recommendations":'Use an object of raw strings, e.g. {"/manifest/module":"MM","/manifest/slug":"example-query"}.',
        "keep":"Use an array of reviewed JSON pointers, not values.",
        "checks":"field_equals: kind,path,expected. rule_output_equals additionally needs inputs (Agent only).",
        "edits":"Use op, path and value (omit value for remove). Use [] with keep for review only.",
    }
    return {"ok":False, "code":"work_tool_invalid_arguments","field":path,"rule":problem.validator,
            "actualType":type(problem.instance).__name__, "expected":expected,
            **({"validation":{"validation_issues":[{"field":field,"code":"work_tool_invalid_arguments"}]}}
               if field in hints else {}),
            **({"hint":hints[field]} if field in hints else {})}


def schema(name):
    keys = SCHEMA.get(name,"").split()
    return {"type":"object","properties":{k.lstrip("!"):field(name,k.lstrip("!")) for k in keys},
            "required":[k[1:] for k in keys if k.startswith("!")],"additionalProperties":False}
