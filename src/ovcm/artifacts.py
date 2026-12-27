"""Artifact naming, validation and verified storage.

Artifacts are addressed as ``ovcm://artifacts/<job-id>/<attempt-id>/<relative-path>``
and only ever reached through the API. Relative paths are restricted to a small,
portable character set so that no upload can escape its directory on either OS.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path
from typing import BinaryIO, Iterator

_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
MAX_DEPTH = 8
CHUNK = 1024 * 1024


class ArtifactError(ValueError):
    pass


def safe_relpath(rel: str) -> str:
    """Return ``rel`` if it is a safe, normalised relative path, else raise."""
    if not rel or len(rel) > 512 or "\x00" in rel or "\\" in rel:
        raise ArtifactError(f"invalid artifact path {rel!r}")
    parts = rel.split("/")
    if len(parts) > MAX_DEPTH:
        raise ArtifactError(f"artifact path too deep: {rel!r}")
    for part in parts:
        if not _COMPONENT.match(part) or part.endswith("."):
            raise ArtifactError(f"invalid artifact path component {part!r}")
        if part.split(".")[0].lower() in _WINDOWS_RESERVED:
            raise ArtifactError(f"reserved name in artifact path: {part!r}")
    return rel


def uri(job_id: str, attempt_id: str, rel: str) -> str:
    return f"ovcm://artifacts/{job_id}/{attempt_id}/{rel}"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


class ArtifactStore:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def path_for(self, job_id: str, attempt_id: str, rel: str) -> Path:
        for ident in (job_id, attempt_id):
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", ident):
                raise ArtifactError("invalid identifier")
        p = (self.root / job_id / attempt_id / safe_relpath(rel)).resolve()
        if not p.is_relative_to(self.root):
            raise ArtifactError("artifact path escapes the store")
        return p

    def available(self) -> bool:
        try:
            return self.root.is_dir() and os.access(self.root, os.W_OK)
        except OSError:
            return False

    def store(self, job_id: str, attempt_id: str, rel: str, src: BinaryIO,
              expected_sha256: str, max_bytes: int) -> int:
        """Stream ``src`` to the store, verifying size and hash before publishing."""
        dest = self.path_for(job_id, attempt_id, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        h = hashlib.sha256()
        size = 0
        try:
            with open(tmp, "wb") as out:
                while chunk := src.read(CHUNK):
                    size += len(chunk)
                    if size > max_bytes:
                        raise ArtifactError(f"artifact exceeds {max_bytes} bytes")
                    h.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            if h.hexdigest() != expected_sha256.lower():
                raise ArtifactError("artifact hash mismatch")
            os.replace(tmp, dest)
        finally:
            if tmp.exists():
                tmp.unlink()
        return size

    def open(self, job_id: str, attempt_id: str, rel: str) -> Path:
        p = self.path_for(job_id, attempt_id, rel)
        if not p.is_file():
            raise FileNotFoundError(rel)
        return p


def collect_outputs(outdir: Path, max_file_bytes: int, max_total_bytes: int) -> Iterator[tuple[str, Path, str, int]]:
    """Yield (relpath, path, sha256, size) for regular files under ``outdir``.

    Symlinks and anything resolving outside ``outdir`` are rejected rather than
    followed, so a job cannot exfiltrate files from elsewhere on the worker.
    """
    root = outdir.resolve()
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for d in list(dirnames):
            if os.path.islink(os.path.join(dirpath, d)):
                raise ArtifactError(f"symlinked directory in outputs: {d}")
        for name in sorted(filenames):
            p = Path(dirpath) / name
            st = os.lstat(p)
            if not stat.S_ISREG(st.st_mode):
                raise ArtifactError(f"non-regular file in outputs: {name}")
            if not p.resolve().is_relative_to(root):
                raise ArtifactError(f"output escapes job directory: {name}")
            rel = safe_relpath(p.relative_to(root).as_posix())
            if st.st_size > max_file_bytes:
                raise ArtifactError(f"output {rel} exceeds {max_file_bytes} bytes")
            total += st.st_size
            if total > max_total_bytes:
                raise ArtifactError(f"outputs exceed {max_total_bytes} bytes in total")
            yield rel, p, sha256_file(p), st.st_size
