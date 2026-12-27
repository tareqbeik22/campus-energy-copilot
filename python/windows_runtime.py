"""Windows resource sampling and temporary sleep prevention using the standard library."""
import ctypes as ct
import os
from contextlib import contextmanager

DWORD = ct.c_uint32
SIZE_T = ct.c_size_t
HANDLE = ct.c_void_p


class MEMORYSTATUSEX(ct.Structure):
    _fields_ = [('length', DWORD), ('load', DWORD)] + [
        (name, ct.c_uint64) for name in ('total', 'available', 'total_page', 'available_page',
                                      'total_virtual', 'available_virtual', 'extended')]


class PROCESSENTRY32W(ct.Structure):
    _fields_ = [('dwSize', DWORD), ('cntUsage', DWORD), ('pid', DWORD), ('heap', SIZE_T),
                ('module', DWORD), ('threads', DWORD), ('ppid', DWORD),
                ('priority', ct.c_int32), ('flags', DWORD), ('name', ct.c_wchar * 260)]


class PROCESS_MEMORY_COUNTERS_EX(ct.Structure):
    _fields_ = [('cb', DWORD), ('faults', DWORD)] + [(name, SIZE_T) for name in (
        'peak_working_set', 'working_set', 'peak_paged', 'paged', 'peak_nonpaged',
        'nonpaged', 'pagefile', 'peak_pagefile', 'private')]


def descendant_pids(root_pid, relationships):
    selected = {root_pid}
    while True:
        more = {pid for pid, parent in relationships if parent in selected}
        updated = selected | more
        if updated == selected:
            return sorted(selected)
        selected = updated


class WindowsResources:
    def __init__(self):
        if os.name != 'nt':
            raise RuntimeError('Windows is required for this runtime')
        self.kernel = ct.WinDLL('kernel32', use_last_error=True)
        self.psapi = ct.WinDLL('psapi', use_last_error=True)
        self.kernel.GlobalMemoryStatusEx.argtypes = [ct.POINTER(MEMORYSTATUSEX)]
        self.kernel.GlobalMemoryStatusEx.restype = ct.c_int
        self.kernel.CreateToolhelp32Snapshot.argtypes = [DWORD, DWORD]
        self.kernel.CreateToolhelp32Snapshot.restype = HANDLE
        for name in ('Process32FirstW', 'Process32NextW'):
            fn = getattr(self.kernel, name)
            fn.argtypes = [HANDLE, ct.POINTER(PROCESSENTRY32W)]
            fn.restype = ct.c_int
        self.kernel.CloseHandle.argtypes = [HANDLE]
        self.kernel.CloseHandle.restype = ct.c_int
        self.kernel.OpenProcess.argtypes = [DWORD, ct.c_int, DWORD]
        self.kernel.OpenProcess.restype = HANDLE
        self.psapi.GetProcessMemoryInfo.argtypes = [HANDLE, ct.POINTER(PROCESS_MEMORY_COUNTERS_EX), DWORD]
        self.psapi.GetProcessMemoryInfo.restype = ct.c_int
        self.kernel.SetThreadExecutionState.argtypes = [DWORD]
        self.kernel.SetThreadExecutionState.restype = DWORD

    def memory(self):
        item = MEMORYSTATUSEX()
        item.length = ct.sizeof(item)
        if not self.kernel.GlobalMemoryStatusEx(ct.byref(item)):
            raise OSError('GlobalMemoryStatusEx failed')
        return {'total_bytes': item.total, 'available_bytes': item.available}

    def tree_memory(self, root_pid):
        snap = self.kernel.CreateToolhelp32Snapshot(2, 0)
        if snap in (None, ct.c_void_p(-1).value):
            raise OSError('Process snapshot failed')
        relationships = []
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ct.sizeof(entry)
            has_item = self.kernel.Process32FirstW(snap, ct.byref(entry))
            while has_item:
                relationships.append((entry.pid, entry.ppid))
                has_item = self.kernel.Process32NextW(snap, ct.byref(entry))
        finally:
            self.kernel.CloseHandle(snap)
        pids = descendant_pids(root_pid, relationships)
        working, private, sampled = 0, 0, 0
        for pid in pids:
            handle = self.kernel.OpenProcess(0x0400 | 0x0010, False, pid)
            if not handle:
                continue
            try:
                data = PROCESS_MEMORY_COUNTERS_EX()
                data.cb = ct.sizeof(data)
                if self.psapi.GetProcessMemoryInfo(handle, ct.byref(data), data.cb):
                    working += data.working_set
                    private += data.private
                    sampled += 1
            finally:
                self.kernel.CloseHandle(handle)
        return {'tree_process_count': len(pids), 'sampled_process_count': sampled,
                'sum_working_set_bytes': working, 'sum_private_bytes': private}

    @contextmanager
    def prevent_sleep(self):
        previous = self.kernel.SetThreadExecutionState(0x80000001)
        if not previous:
            raise OSError('Temporary system sleep prevention failed')
        try:
            yield
        finally:
            if not self.kernel.SetThreadExecutionState(previous | 0x80000000):
                raise OSError('Restoring the previous execution state failed')
