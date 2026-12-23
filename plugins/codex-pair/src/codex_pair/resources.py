"""Read the host's available memory without collecting process or machine details."""

import os
import re
import subprocess
import sys
from pathlib import Path

MIB = 1024**2


def linux_free(proc=Path("/proc/meminfo"), cgroup=Path("/sys/fs/cgroup")):
    value = re.search(r"^MemAvailable:\s+([0-9]+)\s+kB", proc.read_text(), re.MULTILINE)
    if not value:
        return None
    available = int(value[1]) * 1024
    if (cgroup / "memory.max").is_file():
        limit = (cgroup / "memory.max").read_text().strip()
        if limit != "max":
            used = int((cgroup / "memory.current").read_text())
            available = min(available, max(0, int(limit) - used))
    return available // MIB


def mac_free(output):
    page = re.search(r"page size of ([0-9]+) bytes", output)
    free = re.search(r"^Pages free:\s+([0-9]+)", output, re.MULTILINE)
    inactive = re.search(r"^Pages inactive:\s+([0-9]+)", output, re.MULTILINE)
    if not (page and free and inactive):
        return None
    return (int(free[1]) + int(inactive[1])) * int(page[1]) // MIB


def windows_free():
    import ctypes as c
    from ctypes import wintypes

    class Memory(c.Structure):
        _fields_ = [
            ("length", wintypes.DWORD),
            ("load", wintypes.DWORD),
            ("total", c.c_ulonglong),
            ("available", c.c_ulonglong),
            ("remaining", c.c_ulonglong * 5),
        ]

    data = Memory()
    data.length = c.sizeof(data)
    query = c.WinDLL("kernel32").GlobalMemoryStatusEx
    query.argtypes = [c.POINTER(Memory)]
    query.restype = wintypes.BOOL
    return data.available // MIB if query(c.byref(data)) else None


def available_mib():
    try:
        if sys.platform == "linux":
            return linux_free()
        if os.name == "nt":
            return windows_free()
        if sys.platform == "darwin":
            result = subprocess.run(
                ["/usr/bin/vm_stat"],
                env={"LC_ALL": "C"},
                timeout=3,
                capture_output=True,
                text=True,
                check=True,
            )
            return mac_free(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None
