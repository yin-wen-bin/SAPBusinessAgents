"""Small Win32 boundary for assistant project code. Never start it with the host token.

The parent owns the job and pipes. A fresh package SID, no network capabilities, LPAC
opt-out and atomic job assignment also apply to a project's child processes.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
from contextlib import ExitStack, contextmanager
import os
import subprocess
import time
import uuid


class IsolationError(ValueError):
    def __init__(self, stage, code=None):
        self.stage, self.winerror = stage, code
        self.code = "work_isolation_" + stage
        self.detail={"stage":stage}
        if code is not None:
            kind = ("process_exit" if stage in {"browser_start_blocked","preflight_interpreter"}
                    else "hresult" if stage in {"identity","profile_cleanup_unconfirmed"} else "win32")
            self.detail[kind]=code
        super().__init__(self.code + (f":{kind}_{code}" if code is not None else ""))


P, U, D, H = C.c_void_p, C.c_size_t, W.DWORD, W.HANDLE


class Capabilities(C.Structure):
    _fields_ = [("sid", P), ("groups", P), ("count", D), ("reserved", D)]


class Group(C.Structure):
    _fields_ = [("sid", P), ("flags", D)]


class Startup(C.Structure):
    _fields_ = [("cb", D), ("reserved", P), ("desktop", P), ("title", P),
                *((n, D) for n in ("x","y","cx","cy","xc","yc","fill","flags")),
                ("show", W.WORD), ("reserved2", W.WORD), ("reserved_ptr", P),
                ("stdin", H), ("stdout", H), ("stderr", H), ("attributes", P)]


class Process(C.Structure):
    _fields_ = [("process", H), ("thread", H), ("pid", D), ("tid", D)]


class BasicLimits(C.Structure):
    _fields_ = [("process_time", C.c_int64), ("job_time", C.c_int64), ("flags", D),
                ("min_ws", U), ("max_ws", U), ("processes", D), ("affinity", U),
                ("priority", D), ("scheduling", D)]


class Limits(C.Structure):
    _fields_ = [("basic", BasicLimits), ("io", C.c_uint64 * 6), ("process_memory", U),
                ("job_memory", U), ("peak_process", U), ("peak_job", U)]


class Accounting(C.Structure):
    _fields_ = [("timers", C.c_int64 * 4), ("faults", D), ("total", D), ("active", D), ("done", D)]


class Win:
    def __init__(self):
        if os.name != "nt":
            raise IsolationError("platform_unsupported")
        kernel = C.WinDLL("kernel32", use_last_error=True)
        adv = C.WinDLL("advapi32", use_last_error=True)
        user = C.WinDLL("userenv", use_last_error=True)
        secbase = C.WinDLL("kernelbase", use_last_error=True)
        def f(dll, name, result, *args):
            fn = getattr(dll, name)
            fn.argtypes, fn.restype = args, result
            setattr(self, name, fn)
        f(user, "CreateAppContainerProfile", C.c_long, W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, P, D, C.POINTER(P))
        f(user, "DeleteAppContainerProfile", C.c_long, W.LPCWSTR)
        f(adv, "FreeSid", P, P)
        f(secbase, "DeriveCapabilitySidsFromName", W.BOOL, W.LPCWSTR, C.POINTER(P), C.POINTER(D),
          C.POINTER(P), C.POINTER(D))
        f(adv, "ConvertSidToStringSidW", W.BOOL, P, C.POINTER(P))
        f(adv, "EqualSid", W.BOOL, P, P)
        f(adv, "OpenProcessToken", W.BOOL, H, D, C.POINTER(H))
        f(adv, "GetTokenInformation", W.BOOL, H, D, P, D, C.POINTER(D))
        f(kernel, "LocalFree", P, P)
        f(kernel, "CreateJobObjectW", H, P, W.LPCWSTR)
        f(kernel, "SetInformationJobObject", W.BOOL, H, D, P, D)
        f(kernel, "QueryInformationJobObject", W.BOOL, H, D, P, D, P)
        f(kernel, "IsProcessInJob", W.BOOL, H, H, C.POINTER(W.BOOL))
        f(kernel, "TerminateJobObject", W.BOOL, H, D)
        f(kernel, "CloseHandle", W.BOOL, H)
        f(kernel, "InitializeProcThreadAttributeList", W.BOOL, P, D, D, C.POINTER(U))
        f(kernel, "DeleteProcThreadAttributeList", None, P)
        f(kernel, "UpdateProcThreadAttribute", W.BOOL, P, D, U, P, U, P, P)
        f(kernel, "CreateProcessW", W.BOOL, W.LPCWSTR, W.LPWSTR, P, P, W.BOOL, D, P,
          W.LPCWSTR, C.POINTER(Startup), C.POINTER(Process))
        f(kernel, "ResumeThread", D, H)
        f(kernel, "WaitForSingleObject", D, H, D)
        f(kernel, "GetExitCodeProcess", W.BOOL, H, C.POINTER(D))
        f(kernel, "PeekNamedPipe", W.BOOL, H, P, D, P, C.POINTER(D), P)


def check(value, stage):
    if not value:
        raise IsolationError(stage, C.get_last_error())
    return value


@contextmanager
def identity():
    win, sid, text = Win(), P(), P()
    name = "sapba.work." + uuid.uuid4().hex
    hr = win.CreateAppContainerProfile(name, name, "Transient offline project test", None, 0, C.byref(sid))
    if hr or not sid:
        raise IsolationError("identity", hr)
    try:
        check(win.ConvertSidToStringSidW(sid, C.byref(text)), "identity")
        # Needed by the Windows DLL loader and Winsock initialization; this is
        # SID-scoped access to OS keys marked for registryRead, not an ACL grant
        # to HKCU/HKLM, a filesystem grant, network access or credential access.
        with ExitStack() as cap_cleanup:
            group, cap, ng, nc = P(), P(), D(), D()
            check(win.DeriveCapabilitySidsFromName("registryRead", C.byref(group), C.byref(ng),
                                                  C.byref(cap), C.byref(nc)), "os_capability")
            for ptr, count in ((group,ng.value),(cap,nc.value)):
                cap_cleanup.callback(win.LocalFree,ptr)
                if ptr:
                    for v in C.cast(ptr,C.POINTER(P))[:count]:
                        cap_cleanup.callback(win.LocalFree,v)
            if nc.value != 1:
                raise IsolationError("os_capability")
            yield win, sid, C.wstring_at(text), C.cast(cap,C.POINTER(P))[0]
    finally:
        if text:
            win.LocalFree(text)
        win.FreeSid(sid)
        hr = win.DeleteAppContainerProfile(name)
        if hr:
            raise IsolationError("profile_cleanup_unconfirmed", hr)


def _verify(win, pi, job, expected_sid, os_cap):
    member, token = W.BOOL(), H()
    check(win.IsProcessInJob(pi.process, job, C.byref(member)) and member.value, "job_membership")
    check(win.OpenProcessToken(pi.process, 8, C.byref(token)), "token_open")
    try:
        def info(kind):
            buf, used = C.create_string_buffer(512), D()
            check(win.GetTokenInformation(token, kind, buf, len(buf), C.byref(used)), "token_query")
            return buf
        groups = info(30)
        group_offset = C.alignment(Group)
        if (D.from_buffer(info(29)).value != 1 or D.from_buffer(groups).value != 1 or
                not win.EqualSid(Group.from_buffer(groups,group_offset).sid,os_cap) or
                not win.EqualSid(P.from_buffer(info(31)), expected_sid)):
            raise IsolationError("token_mismatch")
    finally:
        win.CloseHandle(token)


def execute(identity_tuple, argv, cwd, env, stop, *, limit=2*1024*1024):
    """Only caller-constructed argv/environment. 'stop' raises at the original deadline or cancellation."""
    import msvcrt
    win, sid, _, os_cap = identity_tuple
    with ExitStack() as stack:
        job = check(win.CreateJobObjectW(None, None), "job_create")
        stack.callback(win.CloseHandle, job)
        limits = Limits()
        limits.basic.flags = 0x2000 | 0x8 | 0x200  # kill on close; concurrent processes; total commit
        limits.basic.processes, limits.job_memory = 32, 1536*1024*1024
        check(win.SetInformationJobObject(job, 9, C.byref(limits), C.sizeof(limits)), "job_limits")
        # Explicit inheritance allowlist. No host file, account, desktop or service handle.
        stdin_fd, stdin_write = os.pipe()
        os.close(stdin_write)  # EOF
        stdout_fd, stdout_write = os.pipe()
        for fd in (stdin_fd, stdout_fd):
            stack.callback(os.close, fd)
        pipes = (H * 2)(msvcrt.get_osfhandle(stdin_fd), msvcrt.get_osfhandle(stdout_write))
        with ExitStack() as launching:
            launching.callback(os.close, stdout_write)
            for fd in (stdin_fd, stdout_write):
                os.set_handle_inheritable(msvcrt.get_osfhandle(fd), True)
                launching.callback(os.set_handle_inheritable, msvcrt.get_osfhandle(fd), False)
            size = U()
            win.InitializeProcThreadAttributeList(None, 4, 0, C.byref(size))
            if not size.value:
                raise IsolationError("attribute_size", C.get_last_error())
            attrs = C.create_string_buffer(size.value)
            check(win.InitializeProcThreadAttributeList(attrs, 4, 0, C.byref(size)), "attributes")
            launching.callback(win.DeleteProcThreadAttributeList, attrs)
            allowed = (Group * 1)(Group(os_cap,4))
            sec, deny_ambient, jobs = Capabilities(sid, C.addressof(allowed), 1, 0), D(1), (H * 1)(job)
            for key, value in ((0x20009, sec), (0x2000f, deny_ambient), (0x2000d, jobs), (0x20002, pipes)):
                check(win.UpdateProcThreadAttribute(attrs, 0, key, C.byref(value), C.sizeof(value),
                                                    None, None), "attribute_" + hex(key))
            si, pi = Startup(), Process()
            si.cb, si.flags = C.sizeof(si), 0x101  # USESHOWWINDOW | USESTDHANDLES
            si.stdin, si.stdout, si.stderr, si.attributes = pipes[0], pipes[1], pipes[1], C.addressof(attrs)
            block = C.create_unicode_buffer("\0".join(f"{k}={v}" for k,v in sorted(env.items())) + "\0\0")
            line = C.create_unicode_buffer(subprocess.list2cmdline([str(s) for s in argv]))
            stop()
            check(win.CreateProcessW(str(argv[0]), line, None, None, True,
                  0x00080000 | 0x400 | 4 | 0x08000000, block, str(cwd),
                  C.byref(si), C.byref(pi)), "process_create")
        stack.callback(win.CloseHandle, pi.process)
        stack.callback(win.CloseHandle, pi.thread)
        try:
            _verify(win, pi, job, sid,os_cap)
            if win.ResumeThread(pi.thread) != 1:
                raise IsolationError("process_resume", C.get_last_error())
            data = bytearray()
            while True:
                try:
                    stop()
                except IsolationError as exc:
                    # Not part of the public error. Only fixed offline fixtures
                    # may examine their own bounded, unfinished diagnostics.
                    exc.diagnostic = bytes(data[-2048:])
                    raise
                avail = D()
                connected = win.PeekNamedPipe(msvcrt.get_osfhandle(stdout_fd), None, 0, None, C.byref(avail), None)
                if not connected and C.get_last_error() != 109:  # ERROR_BROKEN_PIPE
                    raise IsolationError("output_pipe", C.get_last_error())
                if avail.value:
                    data.extend(os.read(stdout_fd, min(avail.value, 65536)))
                    if len(data) > limit:
                        raise IsolationError("output_limit")
                    continue
                waited = win.WaitForSingleObject(pi.process, 15)
                if waited == 0:
                    # Recheck after the process signalled: its final write may have raced the peek.
                    if win.PeekNamedPipe(msvcrt.get_osfhandle(stdout_fd), None, 0, None, C.byref(avail), None) and avail.value:
                        continue
                    break
                if waited != 258:
                    raise IsolationError("process_wait", C.get_last_error())
            code = D()
            check(win.GetExitCodeProcess(pi.process, C.byref(code)), "process_exit")
            return code.value, bytes(data), b""
        finally:
            # An exited shell is not proof that its descendants have exited.
            check(win.TerminateJobObject(job, 1), "cleanup_unconfirmed")
            until = time.monotonic()+4
            while True:
                info = Accounting()
                check(win.QueryInformationJobObject(job, 1, C.byref(info), C.sizeof(info), None), "cleanup_unconfirmed")
                if info.active == 0:
                    break
                if time.monotonic() >= until:
                    raise IsolationError("cleanup_unconfirmed")
                time.sleep(.025)
