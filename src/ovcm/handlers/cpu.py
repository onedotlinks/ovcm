"""benchmark.cpu - deterministic SHA-256 chain workload with reference verification.

The work is ``blocks`` independent chains. Chain ``i`` starts at
``sha256(f"{seed}:{i}")`` and is hashed ``rounds`` more times. The result lists
every chain's final digest plus a digest over all of them, so the master can
recompute a sample of chains and the aggregate cheaply instead of redoing the job.
"""

from __future__ import annotations

import hashlib
import random
import time
from pathlib import Path

# Cap master-side verification cost (number of SHA-256 evaluations). About 0.5 s
# on the master PC (measured ~0.5 M hashes/s per core), so the coordinator stays light.
VERIFY_BUDGET = 250_000


def chain(seed: int, index: int, rounds: int) -> bytes:
    h = hashlib.sha256(f"{seed}:{index}".encode()).digest()
    for _ in range(rounds):
        h = hashlib.sha256(h).digest()
    return h


def aggregate(digests: list[str]) -> str:
    return hashlib.sha256("".join(digests).encode()).hexdigest()


def run(params: dict, workdir: Path, outdir: Path) -> dict:
    t0 = time.perf_counter()
    digests = [chain(params["seed"], i, params["rounds"]).hex() for i in range(params["blocks"])]
    elapsed = time.perf_counter() - t0
    hashes = params["blocks"] * (params["rounds"] + 1)
    return {
        "block_digests": digests,
        "digest": aggregate(digests),
        "elapsed_s": elapsed,
        "hashes_per_s": hashes / elapsed if elapsed > 0 else None,
    }


def verify(params: dict, result: dict) -> tuple[bool, str]:
    digests = result.get("block_digests")
    if not isinstance(digests, list) or len(digests) != params["blocks"]:
        return False, "wrong number of block digests"
    if aggregate(digests) != result.get("digest"):
        return False, "aggregate digest does not match block digests"
    samples = max(0, min(3, VERIFY_BUDGET // (params["rounds"] + 1), params["blocks"]))
    rng = random.Random(result["digest"])
    picked = sorted(rng.sample(range(params["blocks"]), samples))
    for i in picked:
        if chain(params["seed"], i, params["rounds"]).hex() != digests[i]:
            return False, f"block {i} does not match the reference computation"
    if samples == 0:
        return True, "aggregate consistent; chains too long to spot-check within budget"
    return True, f"aggregate consistent; blocks {picked} recomputed and matched"
