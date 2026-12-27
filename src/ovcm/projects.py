"""Registered projects (Gate 5): reviewed command templates + content-hashed snapshots.

A project is registered once on the master with fixed argv templates (no shell
strings) grouped into pipelines. ``ovcm run <project> <pipeline>`` snapshots the
repository's git-tracked files *as they are in the working tree* (uncommitted
edits included, untracked and ignored files excluded, ``.env`` files always
excluded), stores the snapshot on the master by SHA-256, and submits one job.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

NAME = r"^[a-z0-9][a-z0-9-]{0,39}$"
MAX_BUNDLE_BYTES = 512 * 1024 * 1024


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=NAME)
    argv: list[str] = Field(min_length=1, max_length=64)
    # "install" steps (e.g. `npm ci`) are skipped when the worker has a cached
    # node_modules for the same lockfile + runtime.
    kind: Literal["run", "install"] = "run"
    # Arguments appended when the run is split with `--shards N`, with {index} and {total}
    # filled in (e.g. vitest: ["--", "--shard={index}/{total}"]). Each shard runs on its own
    # worker, within that worker's RAM. Steps without shard_args run in shard 1 only.
    shard_args: list[str] | None = Field(None, max_length=16)
    # Path prefixes (e.g. ["src/"]) under which a run may name files or folders to append to this
    # step (e.g. vitest: only these tests). Only plain relative paths are accepted, never options.
    path_args: list[str] | None = Field(None, max_length=8)
    # Memory to reserve while this step is part of a run (default: the project's memory_mib).
    # A run reserves the largest of its steps, so light steps (lint one file, an audit script)
    # fit on workers too small for the heaviest step (e.g. the test suite).
    memory_mib: int | None = Field(None, ge=64)
    # Smaller reservations when the run names only a few FILES for this step (path_args), as
    # [[max_files, mib], ...]: the first tier whose max_files covers the count applies. A folder
    # among the paths, or more files than any tier, falls back to memory_mib.
    paths_memory_mib: list[tuple[int, int]] | None = Field(None, max_length=8)


MAX_PATH_ARGS = 200


def _all_files(paths: list[str]) -> bool:
    """Every path names a file (has an extension), not a folder that could hold any number of tests."""
    return all("." in p.rstrip("/").rsplit("/", 1)[-1] for p in paths)
_PATH_ARG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.@+/-]{0,239}$")


def check_paths(paths: list, prefixes: list[str]) -> list[str]:
    """Paths a run may append to a step: relative, under one of ``prefixes``, no options,
    no "..", no absolute or drive paths. Backslashes are taken as "/". Raises ValueError."""
    if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_PATH_ARGS:
        raise ValueError(f"give 1 to {MAX_PATH_ARGS} paths")
    out = []
    for raw in paths:
        p = str(raw).replace("\\", "/")
        while p.startswith("./"):
            p = p[2:]
        parts = p.rstrip("/").split("/")
        if not _PATH_ARG.match(p) or "//" in p or any(x in ("", ".", "..") for x in parts):
            raise ValueError(f"{raw!r} is not a plain relative path")
        if not any(p == pre.rstrip("/") or p.startswith(pre if pre.endswith("/") else pre + "/") for pre in prefixes):
            raise ValueError(f"{raw!r} is not under {', '.join(prefixes)}")
        out.append(p)
    return out


class Project(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=NAME)
    path: str
    snapshot: Literal["tracked", "tracked+untracked"] = "tracked"
    # With "tracked+untracked": only untracked files under these folders are included (required,
    # so a stray client document in the repo folder is never shipped by accident).
    untracked_paths: list[str] = Field(default_factory=list)
    # Never included, tracked or not (in addition to .env files).
    exclude_paths: list[str] = Field(default_factory=list)
    runtimes: dict[str, str] = Field(default_factory=dict)  # e.g. {"node": ">=24"}
    steps: list[Step] = Field(min_length=1)
    pipelines: dict[str, list[str]] = Field(default_factory=dict)
    artifacts: list[str] = Field(default_factory=list)  # relative dirs returned as zips, e.g. ["dist"]
    cache_key_files: list[str] = Field(default_factory=lambda: ["package-lock.json"])
    timeout_seconds: int = Field(2400, ge=60, le=6 * 3600)
    cpu_slots: int = Field(1, ge=1, le=64)
    memory_mib: int = Field(768, ge=64)          # reserved at admission
    memory_limit_mib: int = Field(3072, ge=64)   # process-tree RSS that gets the run stopped
    scratch_mib: int = Field(4096, ge=64)
    # A run no worker has started this long after submission is cancelled, never queued for hours.
    queue_timeout_s: int = Field(2700, ge=60, le=24 * 3600)

    @field_validator("pipelines")
    @classmethod
    def _pipelines_reference_steps(cls, v, info):
        names = {s.name for s in info.data.get("steps", [])}
        for p, steps in v.items():
            if not re.match(NAME, p):
                raise ValueError(f"bad pipeline name {p!r}")
            unknown = [s for s in steps if s not in names]
            if unknown:
                raise ValueError(f"pipeline {p!r} references unknown steps {unknown}")
        return v

    def reservation_mib(self, steps: list[Step], paths: list[str] | None = None) -> int:
        """Memory a run of ``steps`` reserves: the largest step's need (``paths``: files named for path_args steps)."""
        def need(s: Step) -> int:
            base = s.memory_mib or self.memory_mib
            if paths and s.path_args and s.paths_memory_mib and _all_files(paths):
                tier = next((mib for n, mib in sorted(s.paths_memory_mib) if len(paths) <= n), None)
                if tier is not None:
                    return min(tier, base)
            return base
        return max((need(s) for s in steps), default=self.memory_mib)

    def resolve(self, selection: list[str]) -> list[Step]:
        """Pipeline name(s) or step name(s) -> ordered steps, in registration order."""
        if not selection:
            raise ValueError(f"choose a pipeline {sorted(self.pipelines)} or steps {[s.name for s in self.steps]}")
        wanted: list[str] = []
        for sel in selection:
            if sel in self.pipelines:
                wanted += self.pipelines[sel]
            elif sel in {s.name for s in self.steps}:
                wanted.append(sel)
            else:
                raise ValueError(f"{sel!r} is neither a pipeline nor a step of {self.name}")
        chosen = set(wanted)
        return [s for s in self.steps if s.name in chosen]  # registration order, no duplicates


def _is_secret_file(rel: str) -> bool:
    base = rel.rsplit("/", 1)[-1].lower()
    return base == ".env" or (base.startswith(".env.") and not base.endswith((".example", ".sample", ".template")))


def _git(repo: Path, *args: str) -> bytes:
    # Drives that record no file owner (exFAT/FAT, e.g. a USB drive holding worktrees) make git refuse the
    # checkout as "dubious ownership". Trust exactly the folder being read, for this command only,
    # instead of asking for a global safe.directory entry per worktree.
    safe = Path(repo).resolve().as_posix()
    return subprocess.run(["git", "-c", f"safe.directory={safe}", "-C", str(repo), *args],
                          capture_output=True, check=True).stdout


def _common_dir(folder: Path) -> Path:
    out = _git(folder, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()
    return Path(out).resolve()


def at_path(project: Project, folder: Path) -> Project:
    """The same project snapshotted from another checkout of its repository (a git worktree).

    Only a checkout that shares the registered repository's git data is accepted, so a
    project's steps never run against an unrelated folder, and the project's snapshot rules
    (untracked allowlist, exclusions, no .env files) apply unchanged.
    """
    folder = Path(folder).resolve()
    try:
        top = Path(_git(folder, "rev-parse", "--show-toplevel").decode().strip()).resolve()
        same = _common_dir(folder) == _common_dir(Path(project.path))
    except (subprocess.CalledProcessError, OSError):
        raise ValueError(f"{folder} is not a git checkout") from None
    if not same:
        raise ValueError(f"{folder} is not a checkout (worktree) of {project.name}'s repository {project.path}")
    return project.model_copy(update={"path": str(top)})


def project_for(projects: dict, folder: Path) -> str | None:
    """The registered project whose repository ``folder`` is a checkout of, if any."""
    try:
        here = _common_dir(Path(folder))
    except (subprocess.CalledProcessError, OSError):
        return None
    for name, raw in projects.items():
        try:
            if _common_dir(Path(raw["path"])) == here:
                return name
        except (subprocess.CalledProcessError, OSError, KeyError):
            continue
    return None


def list_snapshot_files(project: Project) -> list[str]:
    repo = Path(project.path)
    files = [f.decode("utf-8") for f in _git(repo, "ls-files", "-z", "--cached").split(b"\0") if f]
    if project.snapshot == "tracked+untracked":
        prefixes = tuple(p.rstrip("/") + "/" for p in project.untracked_paths)
        if not prefixes:
            raise ValueError("snapshot 'tracked+untracked' needs untracked_paths (e.g. [\"src/\"])")
        files += [f.decode("utf-8") for f in _git(repo, "ls-files", "-z", "--others", "--exclude-standard").split(b"\0")
                  if f and f.decode("utf-8").startswith(prefixes)]
    excluded = tuple(p.rstrip("/") + "/" for p in project.exclude_paths)
    out = []
    for rel in sorted(set(files)):
        if rel.startswith("/") or ".." in rel.split("/") or "\\" in rel or _is_secret_file(rel):
            continue
        if excluded and (rel + "/").startswith(excluded):
            continue
        p = repo / rel
        if p.is_symlink() or not p.is_file():
            continue  # deleted in the working tree, or a link: never followed
        out.append(rel)
    return out


def snapshot(project: Project, dest_dir: Path) -> dict:
    """Write a deterministic .tar.gz of the project's snapshot files into ``dest_dir``."""
    repo = Path(project.path)
    files = list_snapshot_files(project)
    dest_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest_dir, suffix=".part")
    os.close(fd)
    tmp = Path(tmp_name)
    total = 0
    try:
        with open(tmp, "wb") as raw:
            # filename="" and mtime=0: otherwise gzip records the temp name and time, and the hash changes.
            with gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as gz:
                with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
                    for rel in files:
                        data = (repo / rel).read_bytes()
                        total += len(data)
                        if total > MAX_BUNDLE_BYTES:
                            raise ValueError(f"snapshot exceeds {MAX_BUNDLE_BYTES // 2**20} MiB")
                        info = tarfile.TarInfo(rel)
                        info.size, info.mtime, info.mode = len(data), 0, 0o644
                        tar.addfile(info, io.BytesIO(data))
        digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
        final = dest_dir / f"{digest}.tar.gz"
        os.replace(tmp, final)
    finally:
        tmp.unlink(missing_ok=True)
    try:
        head = _git(repo, "rev-parse", "HEAD").decode().strip()
        branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").decode().strip()
        dirty = bool(_git(repo, "status", "--porcelain", "--untracked-files=no").strip())
    except subprocess.CalledProcessError:
        head, branch, dirty = None, None, None
    return {"sha256": digest, "size": final.stat().st_size, "files": len(files), "bytes": total,
            "git": {"head": head, "branch": branch, "uncommitted_changes": dirty}, "path": str(final)}


def runtime_satisfied(spec: str, version: str | None) -> bool:
    """Supports '>=N', '>N', '==N' or 'N' on the major version (e.g. node '>=24')."""
    if not version:
        return False
    m = re.match(r"v?(\d+)", version)
    if not m:
        return False
    have = int(m.group(1))
    s = spec.strip()
    op, num = re.match(r"(>=|>|==)?\s*(\d+)", s).groups()
    want = int(num)
    return {">=": have >= want, ">": have > want, "==": have == want, None: have == want}[op]
