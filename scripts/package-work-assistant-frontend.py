"""Pack a previously verified Astro build for offline browser previews. No builds, I/O to services or project execution."""
import argparse
import hashlib
import json
import re
import zipfile
from pathlib import Path


def package(dist, source_root, files, inputs, fingerprint, output):
    digest = lambda data: hashlib.sha256(data).hexdigest()
    entries = {}
    def take(name, file, expected, root):
        if file.resolve() != file.absolute() or not file.is_relative_to(root) or not re.fullmatch(r"[A-Za-z0-9_./@-]+", name):
            raise ValueError("unsafe frontend package member")
        raw = file.read_bytes()
        if digest(raw) != expected:
            raise ValueError("frontend proof mismatch: " + name)
        entries[name] = raw
    for p in sorted(dist.rglob("*")):
        if p.is_file():
            key = p.relative_to(dist).as_posix()
            if re.fullmatch(r"(?:en|zh)/(?:[a-zA-Z0-9_-]+/)*index\.html|_astro/[\w.-]+\.(?:js|css|woff2|svg)", key):
                take("dist/" + key, p, files.get(key), dist)
    # Exact client-side inline script regions can also be edited in their authoring
    # sources. Only ship reviewed frontend components with an exact rendered match.
    for key, expected in sorted(inputs.items()):
        if re.fullmatch(r"site/src/components/[\w-]+\.astro", key):
            p = source_root / key
            raw = p.read_bytes()
            regions = re.findall(rb"<script\b(?=[^>]*\bis:inline\b)[^>]*>(.*?)</script>", raw.replace(b"\r\n", b"\n"), re.S)
            if any(len(r.strip()) > 40 and any(r.strip() in data for path, data in entries.items() if path.endswith(".html")) for r in regions):
                take(key, p, expected, source_root)
    if "site/src/components/QueryHistorySettings.astro" not in entries or not all("dist/"+s+"/settings/index.html" in entries for s in ("zh","en")):
        raise ValueError("missing authored settings and bilingual routes")
    entries["manifest.json"] = json.dumps({"format":1,"site":fingerprint,"files":{k:digest(v) for k,v in sorted(entries.items())}},
                                          sort_keys=True,separators=(",",":")).encode()
    # Stable bytes across machines (no compressor version, host modes or wall clock).
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output,"x",compression=zipfile.ZIP_STORED) as z:
        for k, v in sorted(entries.items()):
            info = zipfile.ZipInfo(k, (2020, 1, 1, 0, 0, 0)); info.create_system=0; info.external_attr=0x20
            z.writestr(info,v)
    print(digest(output.read_bytes()), len(entries)-1, output)


if __name__ == "__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    for name in ("dist","source-root","site-proof","source-proof","output"):
        ap.add_argument("--"+name,type=Path,required=True)
    a=ap.parse_args()
    proof=json.loads(a.site_proof.read_bytes())
    package(a.dist.resolve(),a.source_root.resolve(),proof["files"],json.loads(a.source_proof.read_bytes()),proof["fingerprint"],a.output)
