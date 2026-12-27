"""Run one handler in a child process and police it.

Limits are enforced by polling (timeout, process-tree RSS, scratch usage) and by
terminating the whole process tree. This is best-effort supervision of trusted
code, not kernel-level isolation.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import psutil

POLL_S = 0.25
MEMORY_STRIKES = 3


@dataclass
class Outcome:
    status: str  # succeeded | failed | cancelled
    result: dict | None = None
    error: str | None = None
    metrics: dict = field(default_factory=dict)
    # False for a definitive failure (e.g. a test step failed): retrying elsewhere would fail the same way.
    retryable: bool = True


def child_env(job_dir: Path, cpu_slots: int) -> dict[str, str]:
    """A minimal environment: no inherited credentials or tokens."""
    tmp = job_dir / "tmp"
    tmp.mkdir(exist_ok=True)
    env = {
        "TEMP": str(tmp), "TMP": str(tmp), "TMPDIR": str(tmp),
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1",
    }
    for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
                "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
        env[var] = str(cpu_slots)
    if sys.platform == "win32":
        for var in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"):
            if var in os.environ:
                env[var] = os.environ[var]
        env["PATH"] = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32")
        env["USERPROFILE"] = str(job_dir)
    else:
        env["PATH"] = "/usr/bin:/bin"
        env["HOME"] = str(job_dir)
    return env


def kill_tree(proc: psutil.Process, grace_s: float = 3.0) -> None:
    try:
        procs = proc.children(recursive=True) + [proc]
    except psutil.NoSuchProcess:
        return
    for p in procs:
        with _quiet():
            p.terminate()
    _, alive = psutil.wait_procs(procs, timeout=grace_s)
    for p in alive:
        with _quiet():
            p.kill()
    psutil.wait_procs(alive, timeout=grace_s)


class _quiet:
    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        return et is not None and issubclass(et, (psutil.NoSuchProcess, psutil.AccessDenied))


def tree_rss(proc: psutil.Process) -> int:
    total = 0
    try:
        procs = [proc] + proc.children(recursive=True)
    except psutil.NoSuchProcess:
        return 0
    for p in procs:
        with _quiet():
            total += p.memory_info().rss
    return total


def dir_size(path: Path, cap: int) -> int:
    total = 0
    for dirpath, _, files in os.walk(path, followlinks=False):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
            if total > cap:
                return total
    return total


def run_subprocess(job_dir: Path, assignment: dict, cancel: threading.Event) -> Outcome:
    res = assignment["resources"]
    (job_dir / "input.json").write_text(json.dumps({
        "handler": assignment["handler"], "parameters": assignment["parameters"], "resources": res,
    }), encoding="utf-8")
    mem_limit = (res.get("memory_limit_mib") or res["memory_mib"]) * 1024 * 1024
    scratch_limit = max(res["scratch_mib"], 1) * 1024 * 1024
    timeout = assignment["timeout_seconds"]
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True

    t0 = time.monotonic()
    peak = strikes = 0
    reason = None
    with open(job_dir / "stdout.log", "wb") as out, open(job_dir / "stderr.log", "wb") as err:
        popen = subprocess.Popen(
            [sys.executable, "-I", "-m", "ovcm.handlers.run", str(job_dir)],
            cwd=job_dir, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
            env=child_env(job_dir, res["cpu_slots"]), shell=False, **kwargs,
        )
        proc = psutil.Process(popen.pid)
        last_disk = 0.0
        while popen.poll() is None:
            if cancel.is_set():
                reason = "cancelled"
            elif time.monotonic() - t0 > timeout:
                reason = f"timed out after {timeout}s"
            else:
                rss = tree_rss(proc)
                peak = max(peak, rss)
                strikes = strikes + 1 if rss > mem_limit else 0
                if strikes >= MEMORY_STRIKES:
                    reason = f"memory limit exceeded ({rss // 2**20} MiB > {mem_limit // 2**20} MiB)"
                elif time.monotonic() - last_disk > 2:
                    last_disk = time.monotonic()
                    if dir_size(job_dir / "work", scratch_limit) > scratch_limit:
                        reason = f"scratch limit exceeded ({res['scratch_mib']} MiB)"
            if reason:
                kill_tree(proc)
                break
            time.sleep(POLL_S)
        popen.wait()
    wall = time.monotonic() - t0
    metrics = {"wall_s": round(wall, 4), "peak_rss_mib": round(peak / 2**20, 1), "exit_code": popen.returncode}
    if reason == "cancelled":
        return Outcome("cancelled", error="cancelled by request", metrics=metrics)
    if reason:
        return Outcome("failed", error=reason, metrics=metrics)
    if popen.returncode == 0 and (job_dir / "result.json").exists():
        return Outcome("succeeded", result=json.loads((job_dir / "result.json").read_text(encoding="utf-8")), metrics=metrics)
    detail = None
    if (job_dir / "error.json").exists():
        detail = json.loads((job_dir / "error.json").read_text(encoding="utf-8")).get("error")
    return Outcome("failed", error=detail or f"handler exited with code {popen.returncode}", metrics=metrics)


def run_supervised(argv: list[str], cwd: Path, env: dict, log_path: Path, cancel: threading.Event,
                   deadline: float, mem_limit: int, watch_dir: Path | None, watch_limit: int) -> tuple[int | None, str | None, int]:
    """Run one command under the same limits as handlers. Returns (exit code, stop reason, peak RSS)."""
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    peak = strikes = 0
    reason = None
    last_disk = 0.0
    with open(log_path, "wb") as log:
        popen = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                 env=env, shell=False, **kwargs)
        proc = psutil.Process(popen.pid)
        while popen.poll() is None:
            if cancel.is_set():
                reason = "cancelled"
            elif time.monotonic() > deadline:
                reason = "timed out"
            else:
                rss = tree_rss(proc)
                peak = max(peak, rss)
                strikes = strikes + 1 if rss > mem_limit else 0
                if strikes >= MEMORY_STRIKES:
                    reason = f"memory limit exceeded ({rss // 2**20} MiB > {mem_limit // 2**20} MiB)"
                elif watch_dir is not None and time.monotonic() - last_disk > 5:
                    last_disk = time.monotonic()
                    if dir_size(watch_dir, watch_limit) > watch_limit:
                        reason = f"scratch limit exceeded ({watch_limit // 2**20} MiB)"
            if reason:
                kill_tree(proc)
                break
            time.sleep(POLL_S)
        popen.wait()
    return (None if reason else popen.returncode), reason, peak


def remove_links(root: Path) -> None:
    """Remove directory junctions/symlinks under ``root`` (the links only, never their targets).

    Project runs link node_modules to a shared cache; deleting a job folder must
    not delete through that link (a known Windows junction trap).
    """
    if not root.exists():
        return
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            try:
                is_junction = getattr(e, "is_junction", lambda: False)()
                if is_junction or e.is_symlink():
                    if e.is_dir(follow_symlinks=True) or is_junction:
                        os.rmdir(e.path)
                    else:
                        os.unlink(e.path)
                elif e.is_dir(follow_symlinks=False):
                    stack.append(Path(e.path))
            except OSError:
                pass


def cleanup_scratch(jobs_root: Path, retention_s: float, keep: set[str]) -> int:
    """Delete job directories older than the retention period (only inside ``jobs_root``)."""
    if not jobs_root.is_dir():
        return 0
    removed = 0
    cutoff = time.time() - retention_s
    for d in jobs_root.iterdir():
        if d.is_dir() and not d.is_symlink() and d.name not in keep and d.stat().st_mtime < cutoff:
            remove_links(d)
            shutil.rmtree(d, ignore_errors=True)
            removed += 1
    return removed
