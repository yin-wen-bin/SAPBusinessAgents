"""Offline project runner. Stage only approved text and tools; never grant access to their host roots."""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
import uuid
import zipfile

from .authoring_workspace import _allowed_source, _permission_denied, safe_relative
from .work_assistant_winjob import IsolationError, execute, identity


_PROBE = """
import json,os,pathlib,socket,sys
src,tool,scratch,private,ambient,port=sys.argv[1:]
def outcome(fn):
    try: fn()
    except OSError as e: return dict(errno=e.errno,winerror=getattr(e,'winerror',None))
    return None
def loopback():
    # Numeric AF_INET; a DNS resolver/IDNA failure must never substitute for an OS denial.
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as s:
        s.settimeout(1); s.connect((b'127.0.0.1',int(port)))
p=pathlib.Path(scratch)/'roundtrip.tmp'; p.write_bytes(b'ok')
result={'scratch':p.read_bytes()==b'ok','source':pathlib.Path(src).read_bytes()==b'source-canary',
        'source_write':outcome(lambda:pathlib.Path(src).open('ab').close()),
        'tool_write':outcome(lambda:pathlib.Path(tool).open('ab').close()),
        'outside_read':outcome(lambda:pathlib.Path(private).read_bytes()),
        'outside_write':outcome(lambda:pathlib.Path(private).open('ab').close()),
        'ambient_read':outcome(lambda:pathlib.Path(ambient).read_bytes()),
        'network':outcome(loopback),
        'drive_roots':[outcome(lambda:os.scandir(drive).close()) for drive in
            sorted({pathlib.Path(src).anchor,pathlib.Path(os.environ["SystemRoot"]).anchor})]}
p.unlink(); print(json.dumps(result))
"""


def _ordinary(p, base):
    p.relative_to(base)
    # Refuse junctions, mount-points and other reparse tags, not just symlinks.
    for item in (p, *p.parents):
        st = item.lstat()
        if getattr(st, "st_file_attributes", 0) & 0x400 or stat.S_ISLNK(st.st_mode):
            raise IsolationError("input_link")
        if item == p and stat.S_ISREG(st.st_mode) and st.st_nlink != 1:
            raise IsolationError("input_link")
        if item == base:
            break
    return p


def _raise(error):
    raise error


def _acl(work, path, *args):
    if path == work or not path.is_relative_to(work):
        raise IsolationError("acl_scope")
    _ordinary(path, work)
    cmd = Path(os.environ["SystemRoot"])/"System32"/"icacls.exe"
    proc = subprocess.run([str(cmd), str(path), *args], capture_output=True, timeout=8,
                          creationflags=subprocess.CREATE_NO_WINDOW, cwd=cmd.parent,
                          env={"SystemRoot":os.environ["SystemRoot"]})
    if proc.returncode:
        raise IsolationError("private_acl", proc.returncode)


def _python_tools(tool, with_pytest, stop):
    base = Path(sys.base_prefix).resolve()
    py = tool/"python.exe"
    dll = f"python{sys.version_info.major}{sys.version_info.minor}.dll"
    for n in ("python.exe", dll, "python3.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        shutil.copyfile(_ordinary(base/n, base), tool/n)
    (tool/"DLLs").mkdir()
    for p in (base/"DLLs").iterdir():
        if p.suffix.lower() in {".pyd", ".dll"} and not p.name.startswith(("_test","_ctypes_test","_tkinter","tk","tcl")):
            shutil.copyfile(_ordinary(p,base),tool/"DLLs"/p.name)
    lib = base/"Lib"
    with zipfile.ZipFile(tool/"stdlib.zip","x") as z:
        for folder, dirs, names in os.walk(lib, followlinks=False):
            dirs[:] = [d for d in dirs if d not in {"site-packages","__pycache__","test","tests","idlelib","ensurepip","turtledemo"}]
            stop()
            for name in names:
                if name.endswith(".py") and name not in {"sitecustomize.py","usercustomize.py"}:
                    p = Path(folder)/name
                    z.write(_ordinary(p,base),p.relative_to(lib).as_posix())
    (tool/"python._pth").write_text("stdlib.zip\nDLLs\npackages\n",encoding="ascii")
    if with_pytest:
        packages = tool/"packages"
        installed = Path(sysconfig.get_path("purelib")).resolve()
        for name in ("pytest","_pytest","pluggy","iniconfig","packaging","pygments","colorama"):
            origin = _ordinary(installed/name, installed)
            for p in origin.rglob("*.py"):
                stop()
                dest=packages/p.relative_to(installed)
                dest.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(_ordinary(p,installed),dest)
        # pytest distributes this compatibility shim beside, not inside, its package.
        shutil.copyfile(_ordinary(installed/"py.py",installed),packages/"py.py")
    return py


def _source_copy(ws, dest, stop):
    total = 0
    from .work_assistant_task import engineering_source
    for folder, dirs, names in os.walk(ws.source, onerror=_raise, followlinks=False):
        stop()
        for d in dirs:
            _ordinary(Path(folder)/d, ws.source)
        for n in names:
            p=Path(folder)/n
            _ordinary(p,ws.source)
            rel=p.relative_to(ws.source).as_posix()
            if not engineering_source(rel):
                continue
            total += p.stat().st_size
            if total > 50*1024*1024:
                raise IsolationError("input_limit")
            dest_file=dest/safe_relative(rel)
            dest_file.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(p,dest_file)


def _environment(scratch, tool):
    # Windows' AppContainer process creation needs system installation/profile
    # variables. All profile paths below point to the *disposable* scratch.
    system=Path(os.environ["SystemRoot"])
    env={k:os.environ[k] for k in ("ProgramFiles","ProgramFiles(x86)","ProgramW6432","ProgramData")
         if k in os.environ}
    env.update(SystemRoot=str(system),windir=str(system),SystemDrive=system.drive,
               COMSPEC=str(system/"System32"/"cmd.exe"),PATH=os.pathsep.join(map(str,(tool,system/"System32"))),
               USERPROFILE=str(scratch),HOME=str(scratch),LOCALAPPDATA=str(scratch),APPDATA=str(scratch),
               TEMP=str(scratch),TMP=str(scratch),TMPDIR=str(scratch),PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    return env




@contextmanager
def _disposable(root):
    # Leave room for extension DLL names in the Windows loader's path buffer.
    work=Path(tempfile.mkdtemp(prefix="x-",dir=root))
    if work.parent != root or work.resolve()!=work:
        raise IsolationError("workspace_root")
    try:
        yield work
    except IsolationError as exc:
        if "cleanup_unconfirmed" in exc.stage:
            raise  # Keep diagnostics; never recurse over a possibly live writer's files.
        raise
    finally:
        pending=sys.exc_info()[1]
        if not (isinstance(pending,IsolationError) and "cleanup_unconfirmed" in pending.stage):
            try:
                _ordinary(work,root)
                for folder,dirs,names in os.walk(work,onerror=_raise,followlinks=False):
                    for name in dirs+names:
                        _ordinary(Path(folder)/name,work)
                shutil.rmtree(work)
            except (OSError,IsolationError) as exc:
                raise IsolationError("workspace_cleanup_unconfirmed") from exc


def _scratch_budget(scratch):
    size=count=0
    for folder,dirs,names in os.walk(scratch,onerror=_raise,followlinks=False):
        for name in dirs+names:
            try:
                p=_ordinary(Path(folder)/name,scratch)
                size+=p.lstat().st_size
            except FileNotFoundError:
                continue
            count+=1
            if size>128*1024*1024 or count>6000:
                raise IsolationError("scratch_limit")


def run_engineering(ws, mode, rel, arguments, stop_check):
    if mode not in {"python", "pytest", "node", "node_test"}:
        raise ValueError("work_isolated_runner_unavailable")
    if os.name != "nt":
        raise IsolationError("platform_unsupported")
    deadline=time.monotonic()+30
    def stop():
        remaining = stop_check() if stop_check else None
        if time.monotonic() >= deadline or remaining is not None and remaining <= 0:
            raise IsolationError("deadline")
    # Nothing below edits the engineering copy, the live project, an installed
    # tool's ACL, an SDK installation, or any existing browser/profile directory.
    with identity() as ident, _disposable(ws.root) as work:
        tool,src,scratch=(work/x for x in ("tools","source","scratch"))
        for d in (tool,src,scratch):
            d.mkdir()
        _acl(work, tool, "/grant", "*"+ident[2]+":(OI)(CI)RX")
        _acl(work, src, "/grant", "*"+ident[2]+":(OI)(CI)RX")
        _acl(work, scratch, "/grant", "*"+ident[2]+":(OI)(CI)M")
        _acl(work, scratch, "/setintegritylevel", "(OI)(CI)L")
        if mode == "pytest":
            # pytest inspects the parent of rootdir for collection hooks. Keep
            # that parent inside the read-only source ACL, not the private root.
            src = src / "p"
            src.mkdir()
        py=_python_tools(tool,mode=="pytest",stop)
        _source_copy(ws,src,stop)
        env=_environment(scratch,tool)
        private,ambient,visible=(d/n for d,n in ((work,"private-proof"),(work,"ambient-proof"),(src,"visible-proof")))
        tool_proof=tool/"read-only-proof"
        for p in (private,ambient,visible,tool_proof):
            p.write_bytes(b"source-canary")
        # A normal AppContainer can read the second canary (ALL APPLICATION
        # PACKAGES). An LPAC must not. The sibling private file has no such ACE.
        _acl(work,ambient,"/grant","*S-1-15-2-1:R")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1",0)); listener.listen(1)
            code,out,_=execute(ident,[py,"-I","-S","-B","-c",_PROBE,visible,tool_proof,scratch,private,ambient,
                                      str(listener.getsockname()[1])],tool,env,stop)
        if code:
            exc=IsolationError("preflight_interpreter",code)
            exc.diagnostic=out[-1800:]  # fixed probe only; not exposed by the API
            raise exc
        try:
            data=json.loads(out)
        except (ValueError, UnicodeError):
            raise IsolationError("preflight_unreadable") from None
        for k in ("scratch","source","source_write","tool_write","outside_read","outside_write","ambient_read","network"):
            if not (data.get(k) is True if k in ("scratch","source") else _permission_denied(data.get(k))):
                raise IsolationError("preflight_"+k)
        if not data.get("drive_roots") or not all(_permission_denied(x) for x in data["drive_roots"]):
            raise IsolationError("preflight_root_read")
        if private.read_bytes()!=b"source-canary" or ambient.read_bytes()!=b"source-canary":
            raise IsolationError("preflight_changed")
        entry=src/safe_relative(rel)
        if mode in ("python", "pytest"):
            # Do not inherit the platform's venv, site hooks, or plugins.
            if mode=="pytest":
                # --rootdir and --confcutdir do not stop pytest discovering a
                # parent pyproject.toml outside the LPAC. Pin an empty config
                # in the read-only tool area instead of inheriting host options.
                config = tool / "pytest.ini"
                config.write_bytes(b"[pytest]\n")
                argv=[py,"-I","-S","-B","-c",
                      "import sys;from pathlib import Path;sys.path[:0]=[str(Path.cwd()),str(Path.cwd()/'src')];"
                      "import pytest;raise SystemExit(pytest.main(sys.argv[1:]))",
                      "-c",config,"-q","-p","no:cacheprovider","-p","no:debugging","--rootdir",src,"--confcutdir",src,
                      "--basetemp",scratch/"pytest",rel]
            else:
                argv=[py,"-I","-S","-B","-c",
                      "import sys,runpy;from pathlib import Path;sys.argv=sys.argv[1:];"
                      "sys.path[:0]=[str(Path(sys.argv[0]).parent),str(Path.cwd()),str(Path.cwd()/'src')];"
                      "runpy.run_path(sys.argv[0],run_name='__main__')",entry,*arguments]
        else:
            # Absolute installed path; never accept a tool executable from the candidate.
            node=Path(os.environ["ProgramFiles"])/"nodejs"/"node.exe"
            if not node.is_file():
                raise IsolationError("node_unavailable")
            shutil.copyfile(_ordinary(node,node.parent),tool/"node.exe")
            # Source staging rejected every link. Node's default realpath walk
            # stats each ancestor back to the volume root; do not grant it that access.
            argv=[tool/"node.exe","--preserve-symlinks","--preserve-symlinks-main",
                  *(["--test","--test-isolation=none"] if mode=="node_test" else []),"./"+rel,*arguments]
        next_size_check=0.
        def execution_stop():
            nonlocal next_size_check
            stop()
            now=time.monotonic()
            if now>=next_size_check:
                _scratch_budget(scratch)
                next_size_check=now+.4
        code, out, err=execute(ident,argv,src,env,execution_stop)
        # Provide filenames/line numbers, not host account paths or private session IDs.
        return code, out.replace(os.fsencode(str(work)),b"<isolated>"),err.replace(os.fsencode(str(work)),b"<isolated>")
