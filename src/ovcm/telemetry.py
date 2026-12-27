"""Hardware facts and live resource telemetry.

Only machine-level numbers are collected: no usernames, process lists, file names
or network peers.
"""

from __future__ import annotations

import platform
import shutil
import socket
import sys
import time
from pathlib import Path

import psutil


def os_name() -> str:
    return {"win32": "windows", "darwin": "darwin"}.get(sys.platform, sys.platform)


def architecture() -> str:
    m = platform.machine().lower()
    return {"amd64": "x86_64", "x64": "x86_64", "arm64": "arm64", "aarch64": "arm64"}.get(m, m)


def facts() -> dict:
    """Static facts reported at enrolment and refreshed on agent start."""
    vm = psutil.virtual_memory()
    return {
        "hostname": socket.gethostname(),
        "os": os_name(),
        "os_release": platform.release(),
        "os_version": platform.version() if sys.platform == "win32" else platform.mac_ver()[0] or platform.version(),
        "architecture": architecture(),
        "python": platform.python_version(),
        "cpu_model": _cpu_model(),
        "cpu_physical": psutil.cpu_count(logical=False),
        "cpu_logical": psutil.cpu_count(logical=True),
        "memory_total_mib": vm.total // (1024 * 1024),
    }


def _cpu_model() -> str:
    name = platform.processor()
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                name = winreg.QueryValueEx(k, "ProcessorNameString")[0].strip() or name
        except OSError:
            pass
    elif sys.platform == "darwin":
        try:
            import subprocess

            name = subprocess.run(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                capture_output=True, text=True, timeout=5,
            ).stdout.strip() or name
        except Exception:  # noqa: BLE001 - best effort only
            pass
    return name


def runtimes() -> dict:
    """Versions of build runtimes on PATH (used to place project jobs)."""
    import shutil
    import subprocess

    out = {}
    for name, args in (("node", ["--version"]), ("npm", ["--version"]), ("git", ["--version"])):
        exe = shutil.which(name)
        if not exe:
            continue
        try:
            v = subprocess.run([exe, *args], capture_output=True, text=True, timeout=20).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            continue
        out[name] = v.split()[-1].lstrip("v") if v else None
    return out


def disk(path: Path) -> dict:
    path.mkdir(parents=True, exist_ok=True)
    du = shutil.disk_usage(path)
    return {"total_mib": du.total // (1024 * 1024), "free_mib": du.free // (1024 * 1024)}


def sample(scratch_dir: Path) -> dict:
    """Live telemetry sent with every heartbeat."""
    vm = psutil.virtual_memory()
    battery = None
    try:
        b = psutil.sensors_battery()
        if b is not None:
            battery = {"percent": b.percent, "plugged": b.power_plugged}
    except Exception:  # noqa: BLE001 - not all platforms expose a battery
        pass
    return {
        "ts": time.time(),
        "cpu_percent": psutil.cpu_percent(interval=None),
        "cpu_logical": psutil.cpu_count(logical=True),
        "load_avg": list(psutil.getloadavg()) if hasattr(psutil, "getloadavg") else None,
        "memory_total_mib": vm.total // (1024 * 1024),
        "memory_available_mib": vm.available // (1024 * 1024),
        "scratch": disk(scratch_dir),
        "battery": battery,
    }
