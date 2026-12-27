"""Run a command-line tool with a time limit that also ends what it started.

npm installs a tool as a script shim (claude.cmd, codex.cmd): cmd.exe starts
node, and node inherits the output pipe. On a timeout subprocess.run() kills
only cmd.exe and then waits, with no limit, for that pipe to close, so a hung
node kept the caller waiting and stayed behind once the caller gave up.
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
from contextlib import contextmanager

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# After the tree is ended the pipe closes at once; this only bounds a failure.
DRAIN_TIMEOUT = 2.0
# Every Claude Code the widget starts that may refresh the shared OAuth login
# takes this named mutex first. Claude Code rotates its refresh token on use,
# so two processes refreshing the same expired login at once can sign the
# user out (anthropics/claude-code#91708). Tests set the environment variable
# to a name of their own so they never wait on a running widget.
CLAUDE_LOCK_ENV = "AIUSAGE_CLAUDE_LOCK"
CLAUDE_LOCK_NAME = "Local\\AIUsageWidget.ClaudeCode"


def kill_tree(process: subprocess.Popen) -> None:
    """End `process` and every process it started, then reap it."""
    if process.poll() is not None:
        return
    try:
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        process.kill()
        process.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        pass


def run(args, *, timeout: float, input: bytes | None = None, cwd=None,
        stderr: bool = False) -> subprocess.CompletedProcess:
    """Like subprocess.run() with captured bytes, safe for a shim.

    Raises subprocess.TimeoutExpired once `timeout` has passed, after the
    whole process tree has been ended. stderr is discarded unless asked for.
    """
    process = subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if stderr else subprocess.DEVNULL,
        cwd=cwd, creationflags=NO_WINDOW,
    )
    try:
        out, err = process.communicate(input, timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(process)
        try:
            process.communicate(timeout=DRAIN_TIMEOUT)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
        raise
    return subprocess.CompletedProcess(args, process.returncode, out or b"", err if stderr else None)


# -- Windows bindings, set up once on first use --------------------------
# Structures live at module level: ctypes keeps every pointer type it makes
# for the life of the process (see tests/test_win32_calls.py).
class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _BasicLimit(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32), ("SchedulingClass", ctypes.c_uint32),
    ]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit), ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_KERNEL32 = None
_KERNEL32_LOCK = threading.Lock()
_EXTENDED_LIMIT_INFORMATION = 9
_KILL_ON_JOB_CLOSE = 0x2000
_WAIT_OBJECT_0, _WAIT_ABANDONED, _WAIT_TIMEOUT = 0x0, 0x80, 0x102


def _kernel32():
    global _KERNEL32
    with _KERNEL32_LOCK:
        if _KERNEL32 is None:
            from ctypes import wintypes
            api = ctypes.WinDLL("kernel32", use_last_error=True)
            api.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            api.CreateMutexW.restype = wintypes.HANDLE
            api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            api.WaitForSingleObject.restype = wintypes.DWORD
            api.ReleaseMutex.argtypes = [wintypes.HANDLE]
            api.ReleaseMutex.restype = wintypes.BOOL
            api.CloseHandle.argtypes = [wintypes.HANDLE]
            api.CloseHandle.restype = wintypes.BOOL
            api.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            api.CreateJobObjectW.restype = wintypes.HANDLE
            api.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            api.SetInformationJobObject.restype = wintypes.BOOL
            api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            api.AssignProcessToJobObject.restype = wintypes.BOOL
            api.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            api.TerminateJobObject.restype = wintypes.BOOL
            api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            api.OpenProcess.restype = wintypes.HANDLE
            api.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            api.GetExitCodeProcess.restype = wintypes.BOOL
            api.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
            api.GetProcessTimes.restype = wintypes.BOOL
            api.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                       ctypes.POINTER(wintypes.DWORD)]
            api.QueryFullProcessImageNameW.restype = wintypes.BOOL
            _KERNEL32 = api
        return _KERNEL32


_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


@contextmanager
def _running(pid):
    """A query handle to `pid` while it is running, else None.

    Opening a process also works after it has ended, for as long as anyone
    (its parent, an antivirus) still holds a handle to it. Only the exit code
    tells the two apart, and this access right is granted for any process.
    """
    api = _kernel32()
    handle = api.OpenProcess(_QUERY_LIMITED_INFORMATION, False, int(pid)) if int(pid) > 0 else None
    try:
        code = ctypes.c_ulong()
        alive = bool(handle) and api.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == _STILL_ACTIVE
        yield handle if alive else None
    finally:
        if handle:
            api.CloseHandle(handle)


def process_started(pid) -> int | None:
    """FILETIME at which the running process `pid` started, or None once it has ended."""
    from ctypes import wintypes
    with _running(pid) as handle:
        times = [wintypes.FILETIME() for _ in range(4)]
        if handle is None or not _kernel32().GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime


def process_image(pid) -> str:
    """Path of the program the running process `pid` runs, or '' when unknown."""
    from ctypes import wintypes
    with _running(pid) as handle:
        size = wintypes.DWORD(1024)
        path = ctypes.create_unicode_buffer(size.value)
        if handle is None or not _kernel32().QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
            return ""
        return path.value


def claude_lock_name() -> str:
    return os.environ.get(CLAUDE_LOCK_ENV) or CLAUDE_LOCK_NAME


@contextmanager
def claude_lock(wait: float):
    """Hold the widget's Claude Code turn; yields False if `wait` seconds passed first.

    A named mutex rather than a lock file: Windows releases it when its holder
    dies, so a killed worker can never leave the next query locked out. When
    the mutex cannot be made at all the caller runs as before (yields True).
    """
    if sys.platform != "win32":
        yield True
        return
    api = _kernel32()
    handle = api.CreateMutexW(None, False, claude_lock_name())
    if not handle:
        yield True
        return
    acquired = False
    try:
        result = api.WaitForSingleObject(handle, max(0, int(wait * 1000)))
        acquired = result in (_WAIT_OBJECT_0, _WAIT_ABANDONED)
        yield acquired
    finally:
        if acquired:
            api.ReleaseMutex(handle)
        api.CloseHandle(handle)


class ProcessJob:
    """A started process and everything it starts, ended together.

    A quota worker runs `claude.cmd`, which starts cmd.exe and then node.
    Killing only the worker on a timeout left node running on its own, still
    able to refresh the Claude login, and invisible to the activity monitor's
    own-process check. A Windows job object holds the whole tree: one call ends
    it at once without starting taskkill, and closing the job (also when the
    widget itself exits) ends whatever is left.
    """

    def __init__(self, process: subprocess.Popen):
        self.process = process
        self._handle = None
        self._lock = threading.Lock()
        if sys.platform != "win32":
            return
        try:
            api = _kernel32()
            job = api.CreateJobObjectW(None, None)
            if not job:
                return
            info = _ExtendedLimit()
            info.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
            if (api.SetInformationJobObject(job, _EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info))
                    and api.AssignProcessToJobObject(job, int(process._handle))):
                self._handle = job
            else:
                api.CloseHandle(job)
        except (AttributeError, OSError, TypeError, ValueError):
            self._handle = None

    @property
    def grouped(self) -> bool:
        return self._handle is not None

    def kill(self) -> None:
        """End the process and every process it started."""
        with self._lock:
            grouped = self._handle is not None
            if grouped:
                _kernel32().TerminateJobObject(self._handle, 1)
        if not grouped and sys.platform == "win32":
            # No job (the process could not join one): end the tree by pid,
            # off the caller's thread, since taskkill can take seconds. The
            # process itself goes last, or taskkill /T can no longer find
            # its children.
            threading.Thread(target=kill_tree, args=(self.process,), daemon=True,
                             name="kill-tree").start()
            return
        try:
            self.process.kill()
        except OSError:
            pass

    def close(self) -> None:
        with self._lock:
            handle, self._handle = self._handle, None
        if handle is not None:
            _kernel32().CloseHandle(handle)
