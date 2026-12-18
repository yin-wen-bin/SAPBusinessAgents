"""Reference-only reads of the configured publication repositories. No draft keys."""
import json
import re

from .agent_feedback_context import safe_context
from .publication_evidence import agent_receipts


def _safe(value):
    return safe_context(value, schema_keys=True, limit=None, collection_limit=None, max_depth=None)


def _entries(state, kind, stop):
    if kind not in (None, "agent", "workflow"):
        raise ValueError("work_catalog_kind_invalid")
    if not any(getattr(state, k+"s", None) for k in ([kind] if kind else ["agent", "workflow"])):
        raise ValueError("work_catalog_unavailable")
    if kind != "workflow" and (agents := getattr(state, "agents", None)):
        receipts = agent_receipts(agents.publication_store) if agents.publication_store is not None else None
        for obj in agents.list_all():
            if stop:
                stop()
            yield "agent", obj["slug"], obj, (agents.publication_evidence(obj, receipts)
                  if receipts is not None else "needs_review")
    if kind != "agent" and (flows := getattr(state, "workflows", None)):
        for row in flows.catalog("all"):
            if stop:
                stop()
            obj = flows.get_version(row["id"], row["version"])
            yield "workflow", row["id"], obj, row["publication"].get("evidence", "needs_review")


def related_terms(obj):
    """Index shared components, interface names and purpose, not draft inputs or their values."""
    def words(value):
        text = json.dumps(value, ensure_ascii=False).casefold()
        terms = set(re.findall(r"[a-z][a-z0-9_-]+|[\u3400-\u9fff]{2,}",text))
        # Retain short component codes and overlap between unsegmented Chinese names.
        for word in re.findall(r"[\u3400-\u9fff]{3,}", text):
            terms.update(word[i:i+2] for i in range(len(word)-1))
        return terms
    identifiers = set(re.findall(r"\b(?:API_|A_|I_|C_)[\w-]+",
                                   json.dumps(obj.get("execution",{}),ensure_ascii=False),re.I))
    return (set(x.casefold() for x in identifiers),
            words(obj.get("sapModules")), words([obj.get(k,"") for k in ("title","name","summary","owner")]))


def references(state, args, stop=None, *, related=()):
    query = args.get("query", "")
    if not isinstance(query, str):
        raise ValueError("work_catalog_query_invalid")
    query = query.strip().casefold()
    tokens = set(re.findall(r"[^\s,，、;；/]+",query))
    ranked = []
    for kind, key, obj, status in _entries(state, args.get("kind"), stop):
        safe = _safe(obj)
        full = json.dumps(safe,ensure_ascii=False).casefold()
        if query not in full and (not tokens or not all(word in full for word in tokens)):
            continue
        row = {"kind":kind, "id":key, "version":obj.get("version"), "publication":status,
               **{k:safe[k] for k in ("name","title","description","summary","owner","module","sapModules") if k in safe}}
        brief = json.dumps(row,ensure_ascii=False).casefold()
        interface, components, purpose = related_terms(safe)
        shared = tuple(len(a & b) for a,b in zip(related,(interface,components,purpose)))
        hits = [k for k in ("id","title","name","summary","description","owner","module","sapModules")
                if k in row and any(t in json.dumps(row[k],ensure_ascii=False).casefold() for t in tokens)]
        if interface & tokens:
            hits.append("interface")
        if hits:
            row["matchedBy"] = hits
        if any(shared):
            row["shared"] = [k for k,n in zip(("interface","component","purpose"),shared) if n]
        rank = (key.casefold()==query, query in components, query in interface,
                sum(t in brief for t in tokens), shared, query in full)
        ranked.append((rank,row))
    # Stable order within the same rank preserves catalogue ordering and page boundaries.
    for _,row in sorted(ranked,key=lambda item:item[0],reverse=True):
        yield row


def definition(state, args, stop=None):
    kind, key, version = args.get("kind"), args.get("id"), args.get("version")
    if kind not in ("agent", "workflow") or not isinstance(key,str) or (
            version is not None and (not isinstance(version,str) or not re.fullmatch(r"\d+\.\d+\.\d+", version))):
        raise ValueError("work_catalog_identity_invalid")
    for _, identity, current, status in _entries(state, kind, stop):
        if identity != key:
            continue
        selected = version or current["version"]
        extra = {}
        if kind == "agent":
            repo = state.agents
            with repo.read_transaction():
                root = repo.agents_root.resolve()
                directory = repo._path(identity).parent
                if directory.resolve() != directory or not directory.is_relative_to(root):
                    raise ValueError("work_catalog_path_invalid")
                versions = [current["version"], *(p.parent.name for p in sorted(directory.glob("versions/*/agent.json"))
                           if p.resolve() == p and re.fullmatch(r"\d+\.\d+\.\d+",p.parent.name))]
                if selected not in versions or repo.get(identity) != current:
                    raise ValueError("work_catalog_version_changed")
                folder = directory if selected == current["version"] else directory / "versions" / selected
                for file in (folder / "agent.json", folder / "rules.py"):
                    if file.resolve() != file or (file.exists() and file.stat().st_nlink != 1):
                        raise ValueError("work_catalog_path_invalid")
                package = repo.package(identity, selected)
                obj = package["manifest"]
                extra = {"rules":package.get("rules_source")}
        else:
            repo = state.workflows
            versions = [r["version"] for r in repo.versions(identity)]
            obj = repo.get_version(identity, selected)
        if (obj.get("slug" if kind == "agent" else "id") != identity or obj.get("version") != selected
                or selected == current["version"] and obj != current):
            raise ValueError("work_catalog_version_changed")
        return _safe({"kind":kind,"id":identity,"version":selected,"versions":versions,
                      "publication":status if selected == current["version"] else "archived_reference",
                      "reference_only":True,"definition":obj, **extra})
    raise ValueError("work_catalog_entry_not_found")
