"""Apply a release pushed by the master: ``python -I updater.py <plan.json>``.

Standard library only, and run from a copy outside the package, so it can replace
the installed ``ovcm`` (and its dependencies) without anything it imports being
in use. Steps: wait for the agent to exit, install the hash-pinned dependency
lock, install the wheel, check the new version runs, roll back to the cached
previous wheel if not, write the outcome, start the agent again.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def _python(plan: dict) -> str:
    exe = Path(plan["python"])
    if exe.name.lower() == "pythonw.exe":  # pip and checks want a console interpreter
        exe = exe.with_name("python.exe")
    return str(exe)


def _wait_for_exit(pid: int, timeout: float) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if sys.platform == "win32":
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
            if str(pid) not in out:
                return
        else:
            try:
                os.kill(pid, 0)
            except OSError:
                return
        time.sleep(1)


def _run(log, *cmd: str) -> int:
    log.write(f"$ {' '.join(cmd)}\n")
    log.flush()
    return subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT).returncode


def _version_ok(py: str, version: str) -> bool:
    r = subprocess.run([py, "-I", "-m", "ovcm", "--version"], capture_output=True, text=True)
    return r.returncode == 0 and f"ovcm {version} " in r.stdout + " "


def _start_agent(py: str, home: str) -> None:
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED | NEW_GROUP | NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen([py, "-m", "ovcm", "--home", home, "start", "--detach"], **kwargs)


def main(plan_path: str) -> int:
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    home = Path(plan["home"])
    py = _python(plan)
    result = {"version": plan["version"], "from": plan["from_version"], "ok": False, "at": None, "error": None}
    with open(home / "logs" / "update.log", "a", encoding="utf-8") as log:
        log.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} update {plan['from_version']} -> {plan['version']}\n")
        _wait_for_exit(int(plan["agent_pid"]), 180)
        pip = [py, "-m", "pip", "install", "--disable-pip-version-check", "--no-input"]
        rc = _run(log, *pip, "--require-hashes", "--only-binary=:all:", "-r", plan["lock"])
        if rc == 0:
            rc = _run(log, *pip, "--no-deps", "--force-reinstall", plan["wheel"])
        if rc == 0 and _version_ok(py, plan["version"]):
            result["ok"] = True
        else:
            result["error"] = f"install failed (exit {rc})" if rc else "new version did not start"
            prev = plan.get("previous_wheel")
            if prev and Path(prev).exists():
                _run(log, *pip, "--no-deps", "--force-reinstall", prev)
                result["error"] += f"; rolled back to {plan['from_version']}"
            else:
                result["error"] += "; no cached previous wheel to roll back to"
        result["at"] = time.time()
        log.write(f"result: {json.dumps(result)}\n")
    (home / "run" / "update.json").write_text(json.dumps(result), encoding="utf-8")
    if not plan.get("no_restart"):
        _start_agent(py, str(home))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
