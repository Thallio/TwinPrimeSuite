"""Windows PRST process lifetime and console control."""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
        ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t), ("active_process_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
        ("process_memory_limit", ctypes.c_size_t), ("job_memory_limit", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t),
    ]


def _checked(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


class WorkerJob:
    """Clean up Windows PRST workers if their orchestrator is terminated."""

    def __init__(self):
        kernel = self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = _checked(kernel.CreateJobObjectW(None, None))
        limits = _ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        try:
            _checked(kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        except OSError:
            self.close()
            raise

    def add(self, pid: int) -> None:
        process = _checked(self.kernel.OpenProcess(0x0101, False, pid))  # SET_QUOTA | TERMINATE
        try:
            _checked(self.kernel.AssignProcessToJobObject(self.handle, process))
        finally:
            self.kernel.CloseHandle(process)

    def close(self) -> None:
        handle, self.handle = self.handle, None
        if handle:
            self.kernel.CloseHandle(handle)


def private_console_options() -> dict:
    # CREATE_NEW_PROCESS_GROUP disables Ctrl+C. Give each worker its own hidden console instead.
    startup = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE)
    return {"creationflags": subprocess.CREATE_NEW_CONSOLE, "startupinfo": startup}


def request_ctrl_c(pid: int) -> None:
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(pid)], creationflags=subprocess.DETACHED_PROCESS,
        stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=5,
    )


def _signal_private_console(pid: int) -> None:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _checked(kernel.AttachConsole(pid))
    processes = (wintypes.DWORD * 3)()
    count = kernel.GetConsoleProcessList(processes, len(processes))
    if count != 2 or set(processes[:count]) != {os.getpid(), pid}:
        raise RuntimeError("Refusing to send Ctrl+C to a console shared with other processes.")
    _checked(kernel.SetConsoleCtrlHandler(None, True))
    _checked(kernel.GenerateConsoleCtrlEvent(0, 0))
    time.sleep(0.15)  # Keep the helper attached until Windows dispatches the event.


if __name__ == "__main__":
    _signal_private_console(int(sys.argv[1]))
