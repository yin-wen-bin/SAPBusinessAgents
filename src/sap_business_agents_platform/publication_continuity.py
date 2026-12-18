"""Local, version-exact grandfathering of *running*, not publishing, four legacy packages."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat


STATE = "legacy_runnable"
RECEIPT = "publication-runtime-continuity.json"
BASE = "9b2dd7110fd6307dd0ee4b806d7bece83249720d"
# Complete Git package trees at BASE, including rules, contracts, original evidence and tests.
# An operator must also opt in at the local state database; copies do not inherit approval.
PACKAGES = {
    "agents/FI/month-end-closing": ("0.2.1", 31, "7b5d6ea9820b9e3ed9883f3224f17b02999cffffe93545cf55fc2185119c2d8b"),
    "agents/CO/product-cost-variance": ("0.2.0", 14, "ee233b0041bbf9b659a7b886f03c2ec6d8c9e5206d94abef0fca6951699abb35"),
    "agents/MM/inventory-health-balancing": ("0.4.0", 14, "150f1175d6140f7c4bc4e0c917c0e2b4e6605427251aefec5536d621aa642c2a"),
    "agents/SD/new-sales-demand-coverage": ("0.1.0", 3, "049d78eb0bb3b64334537361e8acdcf8b6995e2b58799acf3ff917654f41c2cc"),
}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def decision(database, development, publication):
    return {"schema": 1, "permission": "retain_existing_runtime_only", "baseline": BASE,
            "package_set_sha256": digest(PACKAGES), "database": str(database),
            "development": str(development), "publication_root": str(publication)}


def approved_roots(connection):
    """Absence, corruption, relocation or another database are not permission."""
    try:
        filename = next(row[2] for row in connection.execute("PRAGMA database_list") if row[1] == "main")
        database = Path(filename)
        if not database.is_absolute() or database.resolve() != database:
            return ()
        p = database.parent / RECEIPT
        if p.resolve() != p or not p.is_file() or p.stat().st_size > 4096:
            return ()
        r = json.loads(p.read_bytes())
        dev, pub = (Path(r[k]) for k in ("development", "publication_root"))
        if (not dev.is_absolute() or dev.resolve() != dev or pub.resolve() != pub or pub == dev
                or dev.parent != pub.parent or r != decision(database, dev, pub)):
            return ()
        return dev, pub
    except (KeyError, TypeError, ValueError, OSError, StopIteration):
        return ()


def retained(root, manifest_path, agent, roots):
    entry = PACKAGES.get(manifest_path.parent.as_posix())
    if (root not in roots or not entry or manifest_path.name != "agent.json" or
            agent.get("slug") != manifest_path.parent.name or agent.get("version") != entry[0]):
        return False
    package = root / manifest_path.parent
    def reject(error): raise error
    try:
        if package.resolve() != package:
            return False
        files = {}
        for folder, dirs, names in os.walk(package, onerror=reject, followlinks=False):
            for name in dirs + names:
                p = Path(folder) / name
                s = p.lstat()
                if stat.S_ISLNK(s.st_mode) or (getattr(s, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    return False
                if stat.S_ISDIR(s.st_mode):
                    continue
                if not stat.S_ISREG(s.st_mode) or s.st_size > 1_048_576 or len(files) >= entry[1]:
                    return False
                raw = p.read_bytes()
                if p == root / manifest_path and json.loads(raw) != agent:
                    return False
                # Git text checkouts on Windows can use CRLF; binary data is byte-exact.
                files[p.relative_to(package).as_posix()] = hashlib.sha256(
                    raw if b"\0" in raw else raw.replace(b"\r\n", b"\n")).hexdigest()
        return len(files) == entry[1] and digest(files) == entry[2]
    except (ValueError, OSError):
        return False
