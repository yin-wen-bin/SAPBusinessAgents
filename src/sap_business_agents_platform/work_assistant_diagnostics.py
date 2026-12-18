"""Order-aware representation proofs and read-only, value-free stage diagnostics."""
from __future__ import annotations

import hashlib
import json


def schema_orders(value):
    """Only Schema property order is semantic; ordinary object key order is not."""
    result = {}
    def walk(node, path):
        if isinstance(node, dict):
            properties = node.get("properties")
            if isinstance(properties, dict):
                result[path + "/properties"] = list(properties)
            for key in sorted(node):
                walk(node[key], path + "/" + key.replace("~", "~0").replace("/", "~1"))
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, path + "/" + str(index))
    walk(value, "")
    return result


def contract_digest(value):
    raw = json.dumps([value, schema_orders(value)], ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def display_state(package):
    """No rules, input values, source rows, attachments or credentials are included."""
    manifest = package.get("manifest", package)
    result = {"available": True, "status": "passed", "fields": {}}
    for kind in ("input", "output"):
        schema = (manifest.get("execution") or {}).get(kind + "Schema") or {}
        properties = schema.get("properties")
        if not isinstance(properties, dict):
            result["status"] = "failed"
            result["fields"][kind] = {"status": "unavailable"}
            continue
        visible = {k:v for k,v in properties.items() if not (kind == "input" and isinstance(v,dict)
                    and (v.get("x-sapba-workflow-only") is True or v.get("x-sapba-internal") is True))}
        titles = {lang:[str((v.get("title") or {}).get(lang) or "") if isinstance(v,dict) else ""
                        for v in visible.values()] for lang in ("zh", "en")}
        declared = manifest.get(kind + "s")
        valid = all(all(labels) for labels in titles.values()) and declared == titles
        result["fields"][kind] = {"keys":list(visible), "expected_titles":titles,
                                  "declared_titles":declared, "status":"passed" if valid else "failed"}
        if not valid:
            result["status"] = "failed"
    return result


def verify_manifest_storage(expected, actual):
    """Check the actual staged JSON, before the revision CAS or live-file replacement."""
    from .manifests import ManifestError, validate_execution
    def issues(manifest):
        try:
            validate_execution(manifest)
        except ManifestError as exc:
            return [exc.public_issue()]
        return []
    before, after = issues(expected), issues(actual)
    if contract_digest(expected) != contract_digest(actual) or before != after:
        raise ValueError("agent_storage_contract_changed")
    return {"status":"passed", "definition_status":"failed" if after else "passed", "issues":after}
