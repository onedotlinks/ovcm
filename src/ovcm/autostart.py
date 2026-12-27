"""Start OVCM automatically when the owner signs in (no administrator rights).

* Windows: a value under ``HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run``
  that runs ``pythonw.exe -m ovcm --home <home> start`` (no console window).
* macOS: a per-user LaunchAgent in ``~/Library/LaunchAgents`` (untested on hardware).

Only the current user's sign-in is affected. ``ovcm autostart disable`` removes it.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def entry_name(role: str) -> str:
    # Overridable so tests never touch the owner's real sign-in entries.
    return os.environ.get("OVCM_AUTOSTART_NAME", f"OVCM {role}")


def _gui_python() -> str:
    exe = Path(sys.executable)
    if sys.platform == "win32":
        w = exe.with_name("pythonw.exe")
        return str(w if w.exists() else exe)
    return str(exe)


def command(home: Path) -> list[str]:
    return [_gui_python(), "-m", "ovcm", "--home", str(home), "start"]


def _plist_path(role: str) -> Path:
    label = entry_name(role).lower().replace(" ", ".")
    return Path.home() / "Library" / "LaunchAgents" / f"com.onedot.{label}.plist"


def enable(home: Path, role: str) -> str:
    cmd = command(home)
    if sys.platform == "win32":
        import winreg

        line = " ".join(f'"{c}"' for c in cmd)
        # CreateKeyEx, not OpenKey: a brand-new Windows profile may not have a Run key yet.
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, entry_name(role), 0, winreg.REG_SZ, line)
        return f"HKCU\\{RUN_KEY}\\{entry_name(role)} = {line}"
    if sys.platform == "darwin":
        p = _plist_path(role)
        p.parent.mkdir(parents=True, exist_ok=True)
        args = "".join(f"<string>{c}</string>" for c in cmd)
        p.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            f'<plist version="1.0"><dict><key>Label</key><string>{p.stem}</string>'
            f"<key>ProgramArguments</key><array>{args}</array>"
            "<key>RunAtLoad</key><true/></dict></plist>\n", encoding="utf-8")
        subprocess.run(["launchctl", "load", "-w", str(p)], capture_output=True)
        return str(p)
    raise SystemExit("autostart is implemented for Windows and macOS only")


def disable(role: str) -> bool:
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, entry_name(role))
            return True
        except FileNotFoundError:
            return False
    if sys.platform == "darwin":
        p = _plist_path(role)
        if p.exists():
            subprocess.run(["launchctl", "unload", "-w", str(p)], capture_output=True)
            p.unlink()
            return True
        return False
    return False


def status(role: str) -> str | None:
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
                return winreg.QueryValueEx(k, entry_name(role))[0]
        except FileNotFoundError:
            return None
    if sys.platform == "darwin":
        p = _plist_path(role)
        return str(p) if p.exists() else None
    return None
