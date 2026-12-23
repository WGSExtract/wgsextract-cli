"""Own a Windows subprocess tree independently of its launcher."""

import ctypes
import json
import logging
import subprocess
import sys
import threading
import weakref
from ctypes import wintypes
from typing import NamedTuple, cast

_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_MEMORY_USAGE_INFORMATION = 28
_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x100
_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x200
_JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK = 0x1000
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000

_WinDLL = getattr(ctypes, "WinDLL", None)
if _WinDLL is not None:
    _kernel32 = _WinDLL("kernel32", use_last_error=True)
    _create = _kernel32.CreateJobObjectW
    _create.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _create.restype = wintypes.HANDLE
    _set_info = _kernel32.SetInformationJobObject
    _set_info.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _set_info.restype = wintypes.BOOL
    _assign = _kernel32.AssignProcessToJobObject
    _assign.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _assign.restype = wintypes.BOOL
    _query = _kernel32.QueryInformationJobObject
    _query.argtypes = [*_set_info.argtypes, ctypes.POINTER(wintypes.DWORD)]
    _query.restype = wintypes.BOOL
    _in_job = _kernel32.IsProcessInJob
    _in_job.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    _in_job.restype = wintypes.BOOL
    _open_process = _kernel32.OpenProcess
    _open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _open_process.restype = wintypes.HANDLE
    _terminate = _kernel32.TerminateJobObject
    _terminate.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _terminate.restype = wintypes.BOOL
    _close = _kernel32.CloseHandle
    _close.argtypes = [wintypes.HANDLE]
    _close.restype = wintypes.BOOL
    _get_process_times = _kernel32.GetProcessTimes
    _get_process_times.argtypes = [
        wintypes.HANDLE,
        *([ctypes.POINTER(wintypes.FILETIME)] * 4),
    ]
    _get_process_times.restype = wintypes.BOOL


def process_exit_time(handle: int | None) -> int | None:
    """Kernel exit time for a terminated Windows process whose handle is open."""
    if _WinDLL is not None and handle is not None:
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if _get_process_times(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return (
                int(exited.dwHighDateTime) << 32 | int(exited.dwLowDateTime)
            ) or None
    return None


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]
    LimitFlags: int


def _windows_error() -> OSError:
    win_error = getattr(ctypes, "WinError", None)
    last_error = getattr(ctypes, "get_last_error", None)
    assert win_error is not None and last_error is not None
    return cast(OSError, win_error(last_error()))


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]
    BasicLimitInformation: _BasicLimits
    ProcessMemoryLimit: int
    JobMemoryLimit: int


class _MemoryUsage(ctypes.Structure):
    _fields_ = [
        ("JobMemory", ctypes.c_uint64),
        ("PeakJobMemoryUsed", ctypes.c_uint64),
    ]
    JobMemory: int


class _AppMemoryInformation(ctypes.Structure):
    _fields_ = [
        ("AvailableCommit", ctypes.c_uint64),
        ("PrivateCommitUsage", ctypes.c_uint64),
        ("PeakPrivateCommitUsage", ctypes.c_uint64),
        ("TotalCommitUsage", ctypes.c_uint64),
    ]
    AvailableCommit: int


def _launcher_commit() -> int | None:
    """Check the live launcher chain for a job obscured by a cleanup wrapper."""
    import psutil

    if _WinDLL is None:
        return None
    query = getattr(_kernel32, "GetProcessInformation", None)
    if query is None:
        return None
    query.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    query.restype = wintypes.BOOL
    allowances = []
    try:
        for parent in psutil.Process().parents():
            handle = _open_process(
                0x1000, False, parent.pid
            )  # QUERY_LIMITED_INFORMATION
            if not handle:
                break
            try:
                member = wintypes.BOOL()
                if not _in_job(handle, None, ctypes.byref(member)) or not member.value:
                    break
                info = _AppMemoryInformation()
                # ProcessAppMemoryInfo gives the remaining shared charge,
                # including other members of that launcher's immediate job.
                if query(handle, 2, ctypes.byref(info), ctypes.sizeof(info)):
                    allowances.append(info.AvailableCommit)
            finally:
                _close(handle)
    except psutil.Error:
        pass
    return min(allowances, default=None)


class JobMemory(NamedTuple):
    limit: int | None = None
    used: int | None = None
    process: int | None = None
    unknown: bool = False
    launcher: int | None = None

    @property
    def remaining(self) -> int | None:
        if self.limit is None or self.used is None:
            return self.launcher
        return max(0, self.limit - self.used)


def memory_limits(*, probe_child: bool = True) -> JobMemory:
    """Read the limits inherited by the pipeline children, not just this launcher."""
    job = _inherited_limits(probe_child)
    if probe_child and job.unknown:
        return job._replace(launcher=_launcher_commit())
    return job


def _inherited_limits(probe_child: bool) -> JobMemory:
    if _WinDLL is None:
        return JobMemory()
    limits = _ExtendedLimits()
    if not _query(
        None,
        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(limits),
        ctypes.sizeof(limits),
        None,
    ):
        member = wintypes.BOOL()
        known = _in_job(-1, None, ctypes.byref(member))
        return JobMemory(unknown=not known or bool(member.value))
    flags = limits.BasicLimitInformation.LimitFlags
    if probe_child and flags & _JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK:
        # uv's cleanup job is not inherited by normal children. Ask a small
        # child which job it actually inherits, just as BWA and sort will.
        try:
            output = subprocess.check_output(
                [sys.executable, "-I", "-S", __file__],
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                stderr=subprocess.DEVNULL,
            )
            return JobMemory(*json.loads(output))
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            return JobMemory(unknown=True)
    process = (
        limits.ProcessMemoryLimit if flags & _JOB_OBJECT_LIMIT_PROCESS_MEMORY else None
    )
    if not flags & _JOB_OBJECT_LIMIT_JOB_MEMORY:
        # A null handle sees only the immediate job. A cleanup-only job
        # may hide an enclosing limit that Windows won't let us inspect.
        return JobMemory(process=process, unknown=process is None)
    # Class 28 reports *current* charge for all members, including siblings.
    # ExtendedLimitInformation has only a historical high-water mark.
    usage = _MemoryUsage()
    known = _query(
        None,
        _JOB_OBJECT_MEMORY_USAGE_INFORMATION,
        ctypes.byref(usage),
        ctypes.sizeof(usage),
        None,
    )
    return JobMemory(
        limits.JobMemoryLimit, usage.JobMemory if known else None, process, not known
    )


class _BasicAccounting(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", ctypes.c_uint32),
        ("TotalProcesses", ctypes.c_uint32),
        ("ActiveProcesses", ctypes.c_uint32),
        ("TotalTerminatedProcesses", ctypes.c_uint32),
    ]
    ActiveProcesses: int


class WindowsJob:
    def __init__(self, process_handle: int) -> None:
        if _WinDLL is not None:
            self._lock = threading.RLock()
            self._terminating = False
            handle = _create(None, None)
            if not handle:
                raise _windows_error()
            self._handle = handle
            self._close = weakref.finalize(self, _close, handle)
            self._close.atexit = False  # The registry terminates live jobs at exit.
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = (
                _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            )
            try:
                if not _set_info(
                    handle,
                    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                    ctypes.byref(limits),
                    ctypes.sizeof(limits),
                ):
                    raise _windows_error()
                if not _assign(handle, process_handle):
                    raise _windows_error()
            except BaseException:
                self.close()
                raise
        else:
            raise OSError("Windows Job Objects are unavailable on this platform")

    def has_processes(self) -> bool:
        if _WinDLL is not None:
            with self._lock:
                if self._close.alive:
                    info = _BasicAccounting()
                    if _query(
                        self._handle,
                        _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
                        ctypes.byref(info),
                        ctypes.sizeof(info),
                        None,
                    ):
                        return info.ActiveProcesses != 0
                    if self._close.alive:
                        logging.warning(
                            "Could not query the Windows job: %s",
                            _windows_error(),
                        )
        return False

    def close(self) -> None:
        """Close the only handle, terminating all remaining members."""
        if _WinDLL is not None:
            with self._lock:
                self._close()

    def terminate(self) -> None:
        if _WinDLL is not None:
            with self._lock:
                # On success, the caller keeps the handle to wait for descendants.
                if not self._close.alive or self._terminating:
                    return
                self._terminating = True
                if not _terminate(self._handle, 1):
                    if self._close.alive:
                        logging.warning(
                            "Could not terminate the Windows job: %s",
                            _windows_error(),
                        )
                    self._close()


if __name__ == "__main__":
    print(json.dumps(memory_limits(probe_child=False)))
