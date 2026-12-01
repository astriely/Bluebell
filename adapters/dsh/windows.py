"""Windows process detection using the native Tool Help API."""

import ctypes
from ctypes import wintypes


class ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("usage", wintypes.DWORD),
        ("pid", wintypes.DWORD),
        ("default_heap", ctypes.c_size_t),
        ("module_id", wintypes.DWORD),
        ("threads", wintypes.DWORD),
        ("parent_pid", wintypes.DWORD),
        ("base_priority", wintypes.LONG),
        ("flags", wintypes.DWORD),
        ("exe", wintypes.WCHAR * 260),
    ]


def process_entries():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snapshot = kernel32.CreateToolhelp32Snapshot
    snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    snapshot.restype = wintypes.HANDLE
    close = kernel32.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    first = kernel32.Process32FirstW
    next_entry = kernel32.Process32NextW
    for read in (first, next_entry):
        read.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
        read.restype = wintypes.BOOL

    th32cs_snapprocess = 0x00000002
    handle = snapshot(th32cs_snapprocess, 0)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = ProcessEntry()
        entry.size = ctypes.sizeof(entry)
        read = first
        while read(handle, ctypes.byref(entry)):
            yield entry.pid, entry.parent_pid, entry.exe
            read = next_entry
        error_no_more_files = 18
        error = ctypes.get_last_error()
        if error != error_no_more_files:
            raise ctypes.WinError(error)
    finally:
        close(handle)


def is_process_running(process_name):
    expected = process_name.casefold()
    with_processes = process_entries()
    try:
        return any(name.casefold() == expected for _, _, name in with_processes)
    finally:
        with_processes.close()
