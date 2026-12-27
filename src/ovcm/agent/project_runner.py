"""Run a registered project's steps on this worker (handler ``project.run``).

1. Fetch the snapshot from the master (cached by SHA-256), verify, unpack with
   tarfile's "data" filter (no links, devices, absolute paths or ``..``).
2. Restore ``node_modules`` from the worker's cache when the lockfile and runtime
   match (the "install" step is then skipped); otherwise run it and cache the result.
3. Run each step as an argv list (no shell) with a clean environment: no inherited
   secrets, and HOME/APPDATA pointing into the job folder so the owner's ~/.npmrc
   tokens are never visible to the build.
4. Stop at the first failing step, as CI does. Step logs and the configured
   artifact folders (zipped) are returned to the master.
"""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import sys
import tarfile
import threading
import time
import zipfile
from pathlib import Path

from .runner import Outcome, remove_links, run_supervised

MAX_MEMBERS = 200_000
# argv[0] placeholder for the worker's own runtime Python: its install path differs per user profile.
PYTHON_TOKEN = "@python"


def worker_python() -> str | None:
    """The console Python next to the interpreter running this agent (autostart runs pythonw)."""
    exe = Path(sys.executable)
    for name in ("python.exe", "python3", "python") if exe.stem.lower() == "pythonw" else (exe.name,):
        if (exe.parent / name).is_file():
            return str(exe.parent / name)
    return None


def _link_dir(target: Path, link: Path) -> None:
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))  # no admin rights needed, unlike symlinks
    else:
        os.symlink(target, link, target_is_directory=True)


def _env(job_dir: Path, cache_root: Path, cpu_slots: int) -> dict:
    home = job_dir / "home"
    tmp = job_dir / "tmp"
    for d in (home, tmp):
        d.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", ""),  # the build tools (node, npm, git) are found via PATH
        "CI": "true", "NO_UPDATE_NOTIFIER": "1", "NPM_CONFIG_UPDATE_NOTIFIER": "false",
        "NPM_CONFIG_FUND": "false", "NPM_CONFIG_AUDIT": "false",
        "npm_config_cache": str(cache_root / "npm-cache"),
        "TEMP": str(tmp), "TMP": str(tmp), "TMPDIR": str(tmp),
        "HOME": str(home), "USERPROFILE": str(home), "APPDATA": str(home / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(home / "AppData" / "Local"),
        "UV_THREADPOOL_SIZE": str(max(4, cpu_slots)),
    }
    if sys.platform == "win32":
        for var in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS",
                    "PROCESSOR_ARCHITECTURE", "ProgramFiles", "ProgramFiles(x86)", "CommonProgramFiles"):
            if var in os.environ:
                env[var] = os.environ[var]
    return env


def _safe_extract(bundle: Path, dest: Path, max_bytes: int) -> int:
    with tarfile.open(bundle, "r:gz") as tar:
        members = tar.getmembers()
        if len(members) > MAX_MEMBERS:
            raise ValueError("snapshot has too many files")
        if sum(m.size for m in members) > max_bytes:
            raise ValueError("snapshot would exceed the scratch limit")
        for m in members:
            if not (m.isfile() or m.isdir()):
                raise ValueError(f"snapshot contains a non-regular entry: {m.name}")
        tar.extractall(dest, filter="data")
    return len(members)


def _cache_key(src: Path, files: list[str], node_version: str | None) -> str | None:
    h = hashlib.sha256()
    found = False
    for f in files:
        p = src / f
        if p.is_file():
            h.update(f.encode() + b"\0" + p.read_bytes())
            found = True
    if not found:
        return None
    h.update(f"{node_version}|{sys.platform}|{platform.machine()}".encode())
    return h.hexdigest()[:32]


def _zip_dir(folder: Path, zip_path: Path, max_bytes: int) -> int:
    total = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(folder.rglob("*")):
            if p.is_symlink() or not p.is_file():
                continue
            total += p.stat().st_size
            if total > max_bytes:
                raise ValueError(f"{folder.name} exceeds {max_bytes // 2**20} MiB")
            z.write(p, p.relative_to(folder).as_posix())
    return total


def run_project(job_dir: Path, a: dict, cancel: threading.Event, fetch_bundle, cache_root: Path,
                runtimes: dict) -> Outcome:
    p = a["parameters"]
    res = a["resources"]
    t0 = time.monotonic()
    deadline = t0 + a["timeout_seconds"]
    mem_limit = (res.get("memory_limit_mib") or res["memory_mib"]) * 2**20
    scratch_limit = max(res["scratch_mib"], 64) * 2**20
    out = job_dir / "out"
    logs = out / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    src = job_dir / "src"
    steps_done: list[dict] = []
    result = {"project": p["project"], "git": p.get("git"), "runtimes": runtimes, "steps": steps_done,
              "cache": None, "bundle_sha256": p["bundle"]["sha256"]}
    linked = None
    try:
        # 1. snapshot
        bundle = fetch_bundle(p["bundle"]["sha256"], cache_root / "bundles")
        result["files"] = _safe_extract(bundle, src, scratch_limit)
        # 2. dependency cache
        key = _cache_key(src, p.get("cache_key_files") or [], runtimes.get("node"))
        cached_nm = cache_root / "node_modules" / key / "node_modules" if key else None
        env = _env(job_dir, cache_root, res["cpu_slots"])
        if p.get("shard"):
            env["OVCM_SHARD_INDEX"], env["OVCM_SHARD_TOTAL"] = str(p["shard"]["index"]), str(p["shard"]["total"])
            result["shard"] = p["shard"]
        # 3. steps
        for i, step in enumerate(p["steps"], 1):
            entry = {"name": step["name"], "argv": step["argv"], "status": None, "exit_code": None, "duration_s": 0.0}
            steps_done.append(entry)
            if step.get("kind") == "install" and cached_nm is not None and cached_nm.is_dir():
                _link_dir(cached_nm, src / "node_modules")
                linked = src / "node_modules"
                entry["status"], result["cache"] = "cached", "hit"
                continue
            exe = worker_python() if step["argv"][0] == PYTHON_TOKEN else shutil.which(step["argv"][0], path=env["PATH"])
            if exe is None:
                entry["status"] = "failed"
                return Outcome("failed", result=result, error=f"step {step['name']}: {step['argv'][0]!r} not found on this worker")
            s0 = time.monotonic()
            code, reason, peak = run_supervised([exe, *step["argv"][1:]], src, env, logs / f"{i:02d}-{step['name']}.log",
                                                cancel, deadline, mem_limit, None, scratch_limit)
            entry.update(duration_s=round(time.monotonic() - s0, 2), exit_code=code, peak_rss_mib=round(peak / 2**20, 1))
            if reason == "cancelled":
                entry["status"] = "cancelled"
                return Outcome("cancelled", result=result, error="cancelled")
            if reason or code != 0:
                entry["status"] = "failed"
                why = reason or f"exit code {code}"
                return Outcome("failed", result=result, error=f"step {step['name']} failed: {why}",
                               metrics={"wall_s": round(time.monotonic() - t0, 2)},
                               retryable=reason is not None and reason.startswith("memory"))
            entry["status"] = "ok"
            if step.get("kind") == "install" and cached_nm is not None and (src / "node_modules").is_dir():
                result["cache"] = "miss (stored)"
                try:  # keep the installed modules for the next run with the same lockfile
                    cached_nm.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(src / "node_modules", cached_nm)
                    _link_dir(cached_nm, src / "node_modules")
                    linked = src / "node_modules"
                except OSError:
                    result["cache"] = "miss (not stored)"
        # 4. artifacts
        returned = []
        for rel in p.get("artifacts") or []:
            folder = (src / rel).resolve()
            if folder.is_dir() and folder.is_relative_to(src.resolve()):
                size = _zip_dir(folder, out / f"{Path(rel).name}.zip", 64 * 2**20)
                returned.append({"folder": rel, "bytes": size})
        result["artifacts"] = returned
        result["elapsed_s"] = round(time.monotonic() - t0, 2)
        return Outcome("succeeded", result=result, metrics={"wall_s": result["elapsed_s"]})
    except (OSError, ValueError, tarfile.TarError) as e:
        return Outcome("failed", result=result, error=f"{type(e).__name__}: {e}")
    finally:
        # Remove the link to the shared cache before anything deletes this job folder.
        if linked is not None:
            try:
                os.rmdir(linked)
            except OSError:
                pass
        remove_links(job_dir)
