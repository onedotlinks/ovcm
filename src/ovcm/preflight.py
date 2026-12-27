"""Read-only preflight checks. Nothing here changes the machine."""

from __future__ import annotations

import ipaddress
import os
import shutil
import socket
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

import psutil

from . import telemetry

MIN_SYSTEM_FREE_BYTES = 5 * 1024**3  # below this much free space on the system drive OVCM refuses to start
RECOMMENDED_SYSTEM_FREE_BYTES = 40 * 1024**3
UNSAFE_SECRET_FS = {"fat", "fat32", "vfat", "exfat", "msdos"}


@dataclass
class Check:
    name: str
    status: str  # pass | warn | fail | info
    detail: str


def system_volume() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("SystemDrive", "C:") + "\\")
    return Path("/")


def filesystem_type(path: Path) -> str | None:
    target = str(path.resolve()).lower()
    best, best_len = None, -1
    for part in psutil.disk_partitions(all=False):
        mp = part.mountpoint.lower()
        if target.startswith(mp) and len(mp) > best_len:
            best, best_len = part.fstype.lower(), len(mp)
    return best


def _existing_parent(path: Path) -> Path:
    p = path.resolve()
    while not p.exists() and p.parent != p:
        p = p.parent
    return p


def _gib(n: float) -> str:
    return f"{n / 1024**3:.1f} GiB"


def private_ipv4() -> list[str]:
    out = []
    for addrs in psutil.net_if_addrs().values():
        for a in addrs:
            if a.family == socket.AF_INET:
                ip = ipaddress.ip_address(a.address)
                if ip.is_private and not ip.is_loopback and not ip.is_link_local:
                    out.append(a.address)
    return sorted(set(out))


def windows_network_profiles() -> list[tuple[str, str]]:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "Get-NetConnectionProfile | ForEach-Object { $_.InterfaceAlias + '|' + $_.NetworkCategory }"],
            capture_output=True, text=True, timeout=20,
        ).stdout
    except Exception:  # noqa: BLE001
        return []
    rows = []
    for line in out.splitlines():
        if "|" in line:
            alias, cat = line.strip().split("|", 1)
            rows.append((alias, cat))
    return rows


def run(
    home: Path,
    data_dir: Path | None = None,
    role: str | None = None,
    advertise: str | None = None,
    port: int | None = None,
    master_urls: list[str] | None = None,
) -> list[Check]:
    checks: list[Check] = []
    add = lambda *a: checks.append(Check(*a))  # noqa: E731

    v = sys.version_info
    add("python", "pass" if v >= (3, 11) else "fail",
        f"{sys.version.split()[0]} at {sys.executable} (requires 3.11+, tested on 3.14)")

    f = telemetry.facts()
    os_ok = f["os"] in ("windows", "darwin") and f["architecture"] == "x86_64"
    add("platform", "pass" if os_ok else "warn",
        f"{f['os']} {f['os_release']} ({f['os_version']}) {f['architecture']}"
        + ("" if os_ok else " - only x86-64 Windows/macOS are tested"))
    add("cpu", "info", f"{f['cpu_model'] or 'unknown model'}: {f['cpu_physical']} cores / {f['cpu_logical']} threads")
    vm = psutil.virtual_memory()
    add("memory", "info", f"{_gib(vm.total)} installed, {_gib(vm.available)} available now")

    sysvol = system_volume()
    free = shutil.disk_usage(sysvol).free
    if free < MIN_SYSTEM_FREE_BYTES:
        add("system_volume", "fail",
            f"{sysvol} has {_gib(free)} free; OVCM refuses to install or start below "
            f"{_gib(MIN_SYSTEM_FREE_BYTES)}. Free space manually; OVCM never deletes files.")
    elif free < RECOMMENDED_SYSTEM_FREE_BYTES:
        add("system_volume", "warn",
            f"{sysvol} has {_gib(free)} free (minimum {_gib(MIN_SYSTEM_FREE_BYTES)}, "
            f"{_gib(RECOMMENDED_SYSTEM_FREE_BYTES)}+ recommended before installing development tools)")
    else:
        add("system_volume", "pass", f"{sysvol} has {_gib(free)} free")

    home_fs = filesystem_type(_existing_parent(home))
    if home_fs in UNSAFE_SECRET_FS:
        add("home_filesystem", "fail",
            f"{home} is on {home_fs}, which cannot restrict file permissions; keys and "
            "credentials need an NTFS/APFS/HFS+ volume")
    else:
        add("home_filesystem", "pass", f"{home} on {home_fs or 'unknown'}")

    if data_dir is not None:
        base = _existing_parent(data_dir)
        dfs = filesystem_type(base)
        dfree = shutil.disk_usage(base).free
        removable = any(
            "removable" in p.opts.lower()
            for p in psutil.disk_partitions(all=False)
            if str(base).lower().startswith(p.mountpoint.lower())
        )
        status = "pass"
        note = ""
        if dfs in UNSAFE_SECRET_FS or removable:
            status = "warn"
            note = " - external/FAT-family volume: fine for bulk artifacts and scratch, keep the ledger on an internal disk"
        if dfree < 2 * 1024**3:
            status, note = "fail", " - less than 2 GiB free"
        add("data_dir", status, f"{data_dir} on {dfs or 'unknown'}, {_gib(dfree)} free{note}")

    ips = private_ipv4()
    add("lan_addresses", "info" if ips else "warn", ", ".join(ips) or "no private IPv4 address found")

    if sys.platform == "win32":
        for alias, cat in windows_network_profiles():
            if cat.lower() == "public" and role == "master":
                add("network_profile", "warn",
                    f"'{alias}' is a Public network; Windows Firewall will block workers "
                    "until the owner marks it Private or adds a scoped rule (see docs/SECURITY.md)")
            else:
                add("network_profile", "info", f"'{alias}' is {cat}")

    if role == "master" and advertise and port:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind((advertise, port))
            add("listen_port", "pass", f"{advertise}:{port} is free")
        except OSError as e:
            add("listen_port", "fail", f"cannot bind {advertise}:{port}: {e}")
        finally:
            s.close()

    if master_urls:
        from urllib.parse import urlparse

        results = []
        for url in master_urls:
            u = urlparse(url)
            try:
                with socket.create_connection((u.hostname, u.port or 443), timeout=5):
                    results.append((url, None))
            except OSError as e:
                results.append((url, e))
        any_ok = any(e is None for _, e in results)
        for url, e in results:
            add("master_reachable", "pass" if e is None else ("info" if any_ok else "fail"),
                f"{url}: " + ("TCP connection succeeded" if e is None else f"not reachable from this network ({e})"))

    return checks


def blocking(checks: list[Check]) -> list[Check]:
    return [c for c in checks if c.status == "fail"]


def as_dicts(checks: list[Check]) -> list[dict]:
    return [asdict(c) for c in checks]
