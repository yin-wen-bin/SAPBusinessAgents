"""Create offline, content-addressable compiler and frontend source packs from a reviewed release."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import zipfile


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write_pack(dest, files):
    with zipfile.ZipFile(dest,"x") as z:
        for name,path,expected in sorted(files):
            if path.resolve()!=path or path.is_symlink() or path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("non-regular pack input: "+name)
            raw=path.read_bytes()
            if expected and sha(raw)!=expected:
                raise ValueError("release input changed: "+name)
            i=zipfile.ZipInfo(name,(2020,1,1,0,0,0));i.create_system=0;i.external_attr=0x20
            z.writestr(i,raw,compress_type=zipfile.ZIP_DEFLATED,compresslevel=1)
    print(dest.name,len(files),sha(dest.read_bytes()),flush=True)


def source_pack(src,index,output):
    proof=json.loads(index.read_bytes())
    fixed={"site/astro.config.mjs","site/tsconfig.json","site/package.json","site/package-lock.json",
           "site/scripts/agent-presentation.mjs","config/agent-presentation-contract.json"}
    files=[(k,src/k,h) for k,h in proof.items() if k.startswith(("site/src/","site/lib/")) or
           k in fixed]
    if not (fixed|{"site/src/generated/agents.ts","site/src/components/WorkAssistant.tsx","site/src/components/QueryHistorySettings.astro"})<=set(k for k,_,_ in files):
        raise ValueError("incomplete build source proof")
    output.mkdir(parents=True,exist_ok=True)
    write_pack(output/"build-source.zip",files)
    return proof

def package(src,index,kit,node,output):
    proof=source_pack(src,index,output);lock=json.loads((src/"site/package-lock.json").read_bytes())
    assert sha((kit/"package-lock.json").read_bytes())==proof["site/package-lock.json"]
    deps=[("node.exe",node,None)]
    modules=kit/"node_modules"
    for name,entry in lock["packages"].items():
        if not name:continue
        folder=kit/name
        if not folder.is_dir():continue
        if not name.startswith("node_modules/") or ".." in name.split("/") or folder.resolve()!=folder:
            raise ValueError("unsafe package")
        if json.loads((folder/"package.json").read_bytes())["version"]!=entry["version"]:
            raise ValueError("unlocked package: "+name)
        for directory,dirs,names in os.walk(folder, followlinks=False):
            d=Path(directory)
            if any((d/n).is_symlink() or (d/n).lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT for n in dirs):
                raise ValueError("package link")
            dirs[:]=[n for n in dirs if n!="node_modules" and n not in {".git",".cache"}]
            for n in names:
                if n.startswith(".env") or n in {".npmrc",".yarnrc"}:raise ValueError("unexpected private package material")
                p=d/n
                deps.append((p.relative_to(kit).as_posix(),p,None))
    if not any(k=="node_modules/astro/bin/astro.mjs" for k,_,_ in deps): raise ValueError("missing astro")
    write_pack(output/"build-tools.zip",deps)

def broker(output):
    root=Path(__file__).resolve().parents[1]
    write_pack(output/"build-broker.zip",[
        ("build.mjs",(root/"scripts/work-assistant-astro-build.mjs").resolve(),None),
        ("broker.py",(root/"scripts/work-assistant-preview-build.py").resolve(),None),
        ("winjob.py",(root/"src/sap_business_agents_platform/work_assistant_winjob.py").resolve(),None)])

if __name__=="__main__":
    import sys
    if len(sys.argv)==3 and sys.argv[1]=="--broker":
        broker(Path(sys.argv[2]).resolve());sys.exit(0)
    if len(sys.argv)==5 and sys.argv[1]=="--source-only":
        source_pack(*(Path(p).resolve() for p in sys.argv[2:]));sys.exit(0)
    ap=argparse.ArgumentParser()
    for k in ("source","index","kit","node","output"):ap.add_argument("--"+k,type=Path,required=True)
    a=ap.parse_args();package(*(p.resolve() for p in (a.source,a.index,a.kit,a.node,a.output)))
