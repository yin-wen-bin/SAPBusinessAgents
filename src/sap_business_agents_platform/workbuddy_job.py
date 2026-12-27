"""Owned Windows Job Object; never terminate a process solely by PID."""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes as w


class WindowsJob:
    def __init__(self):
        self.handle = None
        self._exit_handles = []
        if os.name != "nt":
            return
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
        kernel.CreateJobObjectW.restype = w.HANDLE
        kernel.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        kernel.SetInformationJobObject.restype = w.BOOL
        kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        kernel.AssignProcessToJobObject.restype = w.BOOL
        kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        kernel.OpenProcess.restype = w.HANDLE
        kernel.CloseHandle.argtypes = [w.HANDLE]
        kernel.CloseHandle.restype = w.BOOL
        kernel.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
        kernel.TerminateJobObject.restype = w.BOOL
        kernel.QueryInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p]
        kernel.QueryInformationJobObject.restype = w.BOOL
        self.kernel = kernel
        class Basic(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                        ("flags", w.DWORD), ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t),
                        ("processes", w.DWORD), ("affinity", ctypes.c_size_t),
                        ("priority", w.DWORD), ("scheduling", w.DWORD)]
        class IO(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in
                        ("reads", "writes", "other", "read_bytes", "write_bytes", "other_bytes")]
        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", IO), ("process_memory", ctypes.c_size_t),
                        ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t),
                        ("peak_job", ctypes.c_size_t)]
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObject")
        limits = Extended()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.close()
            raise OSError(ctypes.get_last_error(), "SetInformationJobObject")

    def attach(self, pid: int) -> None:
        if self.handle is None:
            return
        process = self.kernel.OpenProcess(0x0100 | 0x0001 | 0x0400, False, pid)
        if not process:
            raise OSError(ctypes.get_last_error(), "OpenProcess")
        try:
            if not self.kernel.AssignProcessToJobObject(self.handle, process):
                raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject")
        finally:
            self.kernel.CloseHandle(process)

    def close(self) -> None:
        for handle in self._exit_handles:
            self.kernel.CloseHandle(handle)
        self._exit_handles.clear()
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None

    def _member_pids(self):
        class Members(ctypes.Structure):
            _fields_ = [('assigned', w.DWORD), ('count', w.DWORD), ('pids', ctypes.c_size_t * 256)]
        members = Members()
        if not self.kernel.QueryInformationJobObject(self.handle, 3, ctypes.byref(members), ctypes.sizeof(members), None):
            raise OSError(ctypes.get_last_error(), 'job_members_unavailable')
        if members.count > 256:
            raise OSError('job_members_limit')
        return members.pids[:members.count]

    def track_exits(self) -> None:
        """Pin current members before termination. Job accounting can reach
        zero before Windows has signalled the individual process objects."""
        if self.handle is None:
            return
        kernel = self.kernel
        kernel.IsProcessInJob.argtypes = [w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL)]
        kernel.IsProcessInJob.restype = w.BOOL
        for pid in self._member_pids():
            handle = kernel.OpenProcess(0x100000 | 0x0400, False, pid)  # synchronize + query only
            if not handle:
                error = ctypes.get_last_error()
                if error == 87:  # process object already gone
                    continue
                raise OSError(error, "job_exit_handle_unavailable")
            member = w.BOOL()
            try:
                if not kernel.IsProcessInJob(handle, self.handle, ctypes.byref(member)):
                    raise OSError(ctypes.get_last_error(), "job_membership_unconfirmed")
                if member.value:
                    self._exit_handles.append(handle)
                    handle = None
            finally:
                if handle:
                    kernel.CloseHandle(handle)

    def cli_processes(self, cli_path):
        """Only matching images inside this exact Job Object; no global scan."""
        if self.handle is None:
            return {}
        self.kernel.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
        self.kernel.QueryFullProcessImageNameW.restype = w.BOOL
        result = {}
        for pid in self._member_pids():
            handle = self.kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                continue
            try:
                size = w.DWORD(32768)
                name = ctypes.create_unicode_buffer(size.value)
                if self.kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)) and os.path.normcase(os.path.abspath(name.value)) == os.path.normcase(os.path.abspath(cli_path)):
                    identity = process_identity(pid)
                    if identity not in {None, 'unknown'}:
                        result[int(pid)] = identity
            finally:
                self.kernel.CloseHandle(handle)
        return result

    def terminate(self) -> None:
        if self.handle and not self.kernel.TerminateJobObject(self.handle, 1):
            raise OSError(ctypes.get_last_error(), "TerminateJobObject")

    def empty(self) -> bool:
        if self.handle is None:
            return True
        class Accounting(ctypes.Structure):
            _fields_ = [("total_user", ctypes.c_int64), ("total_kernel", ctypes.c_int64),
                        ("period_user", ctypes.c_int64), ("period_kernel", ctypes.c_int64),
                        ("faults", w.DWORD), ("total", w.DWORD), ("active", w.DWORD), ("terminated", w.DWORD)]
        value = Accounting()
        if not self.kernel.QueryInformationJobObject(self.handle, 1, ctypes.byref(value), ctypes.sizeof(value), None):
            return False
        return value.active == 0 and all(_signalled(self.kernel, handle) is True for handle in self._exit_handles)


def _signalled(kernel, handle) -> bool | None:
    kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    kernel.WaitForSingleObject.restype = w.DWORD
    status = kernel.WaitForSingleObject(handle, 0)
    return True if status == 0 else False if status == 258 else None


def process_identity(pid: int) -> str | None:
    """Creation time, not process name, protects reconciliation against PID reuse."""
    if os.name != "nt":
        from pathlib import Path
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            return None if fields[0] == "Z" else fields[19]
        except (OSError, IndexError):
            return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.GetProcessTimes.argtypes = [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4
    handle = kernel.OpenProcess(0x100000 | 0x1000, False, pid)
    if not handle:
        # Access denied cannot be treated as absence.
        if ctypes.get_last_error() == 5:
            return "unknown"
        return None
    values = [w.FILETIME() for _ in range(4)]
    try:
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in values)):
            return "unknown"
        # A retained handle can keep the PID and birth time visible after exit.
        exited = _signalled(kernel, handle)
        if exited is not False:
            return None if exited else "unknown"
        return str((values[0].dwHighDateTime << 32) | values[0].dwLowDateTime)
    finally:
        kernel.CloseHandle(handle)
