"""benchmark.io - bounded write/read test inside the job's own scratch directory.

Creates one file under the job directory, never touches anything else, and
deletes the file when done.
"""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path


def run(params: dict, workdir: Path, outdir: Path) -> dict:
    size = params["size_mib"] * 1024 * 1024
    block = params["block_kib"] * 1024
    # Deterministic, incompressible-enough payload.
    pattern = hashlib.sha256(b"ovcm-io").digest() * (block // 32 + 1)
    pattern = pattern[:block]
    target = workdir / "io-test.bin"
    written = hashlib.sha256()
    t0 = time.perf_counter()
    with open(target, "wb") as fh:
        remaining = size
        while remaining > 0:
            chunk = pattern[: min(block, remaining)]
            fh.write(chunk)
            written.update(chunk)
            remaining -= len(chunk)
        fh.flush()
        os.fsync(fh.fileno())
    t_write = time.perf_counter() - t0

    read = hashlib.sha256()
    t1 = time.perf_counter()
    with open(target, "rb") as fh:
        while chunk := fh.read(block):
            read.update(chunk)
    t_read = time.perf_counter() - t1
    target.unlink()

    mib = size / (1024 * 1024)
    return {
        "size_mib": params["size_mib"],
        "write_mib_s": mib / t_write if t_write > 0 else None,
        # Reads straight after a write are usually served from the OS cache.
        "read_mib_s_cached": mib / t_read if t_read > 0 else None,
        "sha256_written": written.hexdigest(),
        "sha256_read": read.hexdigest(),
        "ok": written.hexdigest() == read.hexdigest(),
    }


def verify(params: dict, result: dict) -> tuple[bool, str]:
    if not result.get("ok") or result.get("sha256_written") != result.get("sha256_read"):
        return False, "read-back hash differs from written hash"
    if result.get("size_mib") != params["size_mib"]:
        return False, "size mismatch"
    return True, "read-back hash matched"
