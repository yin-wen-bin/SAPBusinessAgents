"""Fixed host broker for the sealed offline Astro compiler, not a project entry point.

The package verifier supplies the reviewed winjob module, never a workspace module.
Only Node under the verified low-privilege token runs component/server-side code.
"""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import zipfile


def safe_file(p, base):
    if not p.is_relative_to(base):
        raise ValueError("work_frontend_build_path")
    st=p.lstat()
    if st.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or (not (stat.S_ISDIR(st.st_mode) or
            stat.S_ISREG(st.st_mode) and st.st_nlink==1)):
        raise ValueError("work_frontend_build_nonregular")
    return st


def checked_tree(folder):
    safe_file(folder,folder)
    def fail(exc):raise exc
    for parent,dirs,files in os.walk(folder,followlinks=False,onerror=fail):
        for n in dirs+files:
            p=Path(parent)/n
            yield p,safe_file(p,folder)


def acl(root,path,*args):
    if path==root or not path.is_relative_to(root):raise ValueError("work_frontend_build_acl_scope")
    safe_file(path,root)
    subprocess.run([Path(os.environ["SystemRoot"])/"System32/icacls.exe",path,*args],stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL,check=True,timeout=15,creationflags=subprocess.CREATE_NO_WINDOW)


def installed_lock(site):
    """Vite searches ancestors for npm's *installed* lock, not package-lock.json.
    Describe the physical sealed copy, never consult an account-global installation.
    The complete project lock including platform optionals is untouched."""
    lock=json.loads((site/"package-lock.json").read_bytes());installed={}
    if lock.get("lockfileVersion")!=3:raise ValueError("work_frontend_dependency_lock_unverified")
    for rel,entry in lock["packages"].items():
        if not rel:continue
        if not rel.startswith("node_modules/") or "\\" in rel or ":" in rel or any(p in ("",".","..") for p in rel.split("/")):
            raise ValueError("work_frontend_dependency_lock_unverified")
        descriptor=site/rel/"package.json"
        if not descriptor.is_file():continue  # platform optional not present in this compiler
        if json.loads(descriptor.read_bytes()).get("version")!=entry.get("version"):
            raise ValueError("work_frontend_dependency_lock_unverified")
        installed[rel]=entry
    if not {"node_modules/astro","node_modules/@astrojs/react","node_modules/esbuild","node_modules/@esbuild/win32-x64"}<=installed.keys():
        raise ValueError("work_frontend_dependency_lock_unverified")
    record={k:v for k,v in lock.items() if k in ("name","version","lockfileVersion","requires")}
    with (site/"node_modules/.package-lock.json").open("xb") as f:
        f.write(json.dumps({**record,"packages":installed},sort_keys=True,separators=(",",":")).encode())


_PROBE=r"""
const fs=require('node:fs'),net=require('node:net'),p=require('node:path');
const [source,tool,tmp,hidden,ambient,port]=process.argv.slice(1);
const deny=f=>{try{f();return false}catch(e){return ['EPERM','EACCES'].includes(e.code)}};
async function probe(){
  const scratch=p.join(tmp,'proof.txt');fs.writeFileSync(scratch,'ok');
  const r={source:fs.readFileSync(source,'utf8')==='original',scratch:fs.readFileSync(scratch,'utf8')==='ok',
   source_ro:deny(()=>fs.openSync(source,'a')),tool_ro:deny(()=>fs.openSync(tool,'a')),
   private:deny(()=>fs.readFileSync(hidden)),ambient:deny(()=>fs.readFileSync(ambient)),
   roots:[...new Set([p.parse(source).root,p.parse(process.env.SystemRoot).root])].every(x=>deny(()=>fs.readdirSync(x)))};
  r.network=await new Promise(resolve=>{const s=net.connect({host:'127.0.0.1',port:Number(port)});s.setTimeout(1500);
    s.once('connect',()=>{s.destroy();resolve(false)});s.once('timeout',()=>{s.destroy();resolve(false)});
    s.once('error',e=>resolve(['EACCES','EPERM'].includes(e.code)));});
  console.log(JSON.stringify(r));process.exit(Object.values(r).every(x=>x===true)?0:2);
}probe().catch(()=>process.exit(3));
"""


def build(native, pack, expected, snapshot, check, compiler_entry):
    if os.name!="nt":raise ValueError("work_frontend_build_unsupported")
    started=time.monotonic()
    until=started+115
    elapsed={}
    def mark(phase):
        elapsed[phase]=round((time.monotonic()-started)*1000)
    def stop():
        if check:check()
        if time.monotonic()>=until:raise native.IsolationError("deadline")
    def safe_member(name):
        if (not name or '\\' in name or ':' in name or any(n in {'.','..',''} or n.endswith((' ','.')) for n in name.split('/'))):
            raise ValueError("work_frontend_build_invalid_member")
        return name
    # Task root has no inherited grant to the build identity. It receives only
    # read/execute on inputs, and modify rights on disposable output/cache.
    w=Path(tempfile.mkdtemp(prefix="sapba-frontend-build-")).resolve()
    uncertain=False
    try:
        with native.identity() as ident:
            tool=w/"tool";src=w/"source";scratch=w/"scratch"
            sid="*"+ident[2]
            for p in (tool,src,scratch):
                p.mkdir();acl(w,p,"/grant",sid+":(OI)(CI)"+("M" if p==scratch else "RX"))
            acl(w,scratch,"/setintegritylevel","(OI)(CI)L")
            site=src/"site"
            for name,raw in snapshot.items():
                if not name.startswith("site/") and name!="config/agent-presentation-contract.json":
                    raise ValueError("work_frontend_build_invalid_member")
                f=src/safe_member(name);f.parent.mkdir(parents=True,exist_ok=True)
                with f.open("xb") as out:out.write(raw)
            if pack.resolve()!=pack.absolute() or not pack.is_file():raise ValueError("work_frontend_compiler_unavailable")
            with pack.open("rb") as f:
                if hashlib.file_digest(f,"sha256").hexdigest()!=expected:raise ValueError("work_frontend_compiler_unverified")
                f.seek(0)
                with zipfile.ZipFile(f) as z:
                    # Members are from one pre-hashed kit, not user input. Never share
                    # a writable tree between builds. Join all writers before granting execution.
                    entries=[]
                    directories=set()
                    for i,info in enumerate(z.infolist()):
                        if i%64==0:stop()
                        name=safe_member(info.filename)
                        if name=="node.exe":dest=tool/name
                        elif name.startswith("node_modules/"):dest=site/name
                        else:raise ValueError("work_frontend_compiler_unverified")
                        # Keep Astro's type generation templates: sync reads them at runtime.
                        # Only omit non-runtime declarations/maps in this disposable tool copy;
                        # archive, project sources and installed version checks are unchanged.
                        if not name.startswith(("node_modules/astro/","node_modules/@astrojs/")) and name.endswith((".d.ts",".d.mts",".d.cts",".js.map",".cjs.map",".mjs.map",".d.ts.map",".d.mts.map",".d.cts.map")):
                            continue
                        if dest.parent not in directories:
                            dest.parent.mkdir(parents=True,exist_ok=True)
                            directories.add(dest.parent)
                        entries.append((info,dest))
                    mark("directories")
                    def extract(batch):
                        for index,(item,path) in enumerate(batch):
                            if index%16==0:stop()
                            with z.open(item) as stream,path.open("xb") as out:
                                shutil.copyfileobj(stream,out)
                    with ThreadPoolExecutor(max_workers=4) as pool:
                        for start in range(0,len(entries),256):
                            stop()
                            batch=entries[start:start+256]
                            list(pool.map(extract,[batch[n::4] for n in range(4)]))
                    mark("extracted")
            installed_lock(site)
            outdir=site/"dist"
            caches=[outdir,site/".astro",*(site/"node_modules"/n for n in (".astro",".vite",".vite-temp"))]
            for p in caches:
                p.mkdir(exist_ok=True);acl(w,p,"/grant",sid+":(OI)(CI)M");acl(w,p,"/setintegritylevel","(OI)(CI)L")
            env={k:os.environ[k] for k in ("SystemRoot","WINDIR","SystemDrive","ProgramFiles","ProgramFiles(x86)","ProgramW6432","ProgramData") if k in os.environ}
            env.update({k:str(scratch) for k in ("APPDATA","LOCALAPPDATA","HOME","USERPROFILE","TMP","TEMP","TMPDIR")})
            env.update(PATH=str(tool)+os.pathsep+str(Path(env["SystemRoot"])/"System32"),CI="1",NODE_ENV="production",
                       PUBLIC_SITE_BASE="/",ASTRO_TELEMETRY_DISABLED="1",NO_UPDATE_NOTIFIER="1",RAYON_NUM_THREADS="2")
            argv=[tool/"node.exe","--preserve-symlinks","--preserve-symlinks-main"]
            public=src/"input-proof";fixed=tool/"tool-proof";private=w/"private-proof";ambient=w/"ambient-proof"
            for p in (public,fixed,private,ambient):p.write_text("original",encoding="ascii")
            acl(w,ambient,"/grant","*S-1-15-2-1:R")
            with socket.socket() as server:
                server.bind(("127.0.0.1",0));server.listen(1)
                code,raw,_=native.execute(ident,argv+["-e",_PROBE,public,fixed,scratch,private,ambient,
                                            str(server.getsockname()[1])],site,env,stop)
            if code or json.loads(raw)!={k:True for k in ("source","scratch","source_ro","tool_ro","private","ambient","roots","network")}:
                raise ValueError("work_frontend_build_boundary_unconfirmed")
            mark("boundary")
            next_check=0.
            def bounded():
                nonlocal next_check
                stop()
                if time.monotonic()<next_check:return
                next_check=time.monotonic()+1
                count=size=0
                for folder in [scratch,*caches]:
                    if not folder.exists():continue
                    for _,st in checked_tree(folder):
                        count+=1;size+=st.st_size
                        if count>6500 or size>96*1024**2:raise ValueError("work_frontend_build_output_limit")
            entry=site/"sapba-sealed-build.mjs"
            with entry.open("xb") as out:out.write(compiler_entry)
            code,raw,_=native.execute(ident,argv+[entry],site,env,bounded)
            if code:
                # Only static compiler categories or filename/line, never raw output from editable SSR.
                matches=re.findall(rb"([\w-]+\.(?:astro|tsx)):(\d{1,7})(?::(\d{1,7}))?",raw)
                suffix=":"+b":".join(c for c in matches[-1] if c).decode("ascii") if matches else ""
                error=ValueError("work_frontend_compile_failed"+suffix)
                error.code="work_frontend_compile_failed"
                error.detail={"phase_ms":elapsed, "diagnostic":suffix,
                              "elapsed_ms":round((time.monotonic()-started)*1000)}
                raise error
            mark("compiled")
            result={};generated_pages=0
            for p,st in checked_tree(outdir):
                if not stat.S_ISREG(st.st_mode):continue
                rel=p.relative_to(outdir).as_posix()
                if rel.endswith(".html"):generated_pages+=1
                if re.fullmatch(r"(?:zh|en)/(?:[\w-]+/)*index\.html|_astro/[\w.-]+\.(?:js|css|woff2|svg)",rel):
                    if st.st_size>2*1024**2:raise ValueError("work_frontend_build_output_limit")
                    result["dist/"+rel]=p.read_bytes()
            if sum(map(len,result.values()))>24*1024**2:raise ValueError("work_frontend_build_output_limit")
            return result,{"phase_ms":elapsed,"isolation":"windows_lpac","exit_code":0,"generated_pages":generated_pages,"cleanup":"confirmed"}
    except native.IsolationError as exc:
        uncertain="cleanup_unconfirmed" in exc.stage
        error=ValueError("work_frontend_build_"+exc.stage)
        error.detail={"phase_ms":elapsed, "elapsed_ms":round((time.monotonic()-started)*1000)}
        raise error from exc
    finally:
        if not uncertain:
            try:
                # The private temporary root is generated here. No user-supplied
                # delete target. Reject links in every *writable* subtree, never
                # follow one while cleaning up after executing component code.
                for p,_ in checked_tree(w):pass
                shutil.rmtree(w)
                mark("cleanup")
            except (OSError,ValueError) as exc:raise RuntimeError("work_frontend_build_cleanup_unconfirmed") from exc
