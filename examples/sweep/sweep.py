"""A parameter sweep that OVCM can split across machines: one small quantum circuit on a grid.

Each grid point is independent, so any number of machines can each take a slice. The circuit
is two qubits: RY(a) on qubit 0, RY(b) on qubit 1, then a CNOT; the sweep records the
expectation value of Z (x) Z for every (a, b). It is pure Python so it runs on any old laptop
with no extra packages. Swap `evaluate()` for your own function (a Qiskit/Cirq/PennyLane circuit,
a model evaluation, a simulation) and keep the rest.

Run it alone:        python examples/sweep/sweep.py
Run slice 2 of 4:    python examples/sweep/sweep.py --shard 2/4
Through OVCM:        ovcm run sweep sweep --shards 4 --wait   (see docs/PROJECTS.md)
Results are written to results/shard-<i>-of-<n>.json (OVCM returns the results/ folder).
"""

import argparse
import json
import math
import os
from pathlib import Path


def evaluate(a: float, b: float) -> float:
    """<Z x Z> after RY(a) x RY(b) then CNOT(0 -> 1), by exact state-vector arithmetic."""
    ca, sa, cb, sb = math.cos(a / 2), math.sin(a / 2), math.cos(b / 2), math.sin(b / 2)
    # amplitudes of |q0 q1> = |00>, |01>, |10>, |11> after the two rotations
    psi = [ca * cb, ca * sb, sa * cb, sa * sb]
    # CNOT with control q0, target q1: swaps |10> and |11>
    psi[2], psi[3] = psi[3], psi[2]
    signs = [1, -1, -1, 1]  # eigenvalue of Z x Z on 00, 01, 10, 11
    return sum(s * x * x for s, x in zip(signs, psi))


def parse_shard(text: str | None) -> tuple[int, int]:
    if not text:
        return int(os.environ.get("OVCM_SHARD_INDEX", "1")), int(os.environ.get("OVCM_SHARD_TOTAL", "1"))
    i, n = text.split("/")
    return int(i), int(n)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--shard", help="i/n: do only slice i of n (1-based)")
    ap.add_argument("--steps", type=int, default=48, help="grid points per angle (default 48, so 2304 circuits)")
    ap.add_argument("--out", default="results")
    args = ap.parse_args()
    index, total = parse_shard(args.shard)
    if not 1 <= index <= total:
        raise SystemExit(f"bad shard {index}/{total}")

    grid = [(2 * math.pi * i / args.steps, 2 * math.pi * j / args.steps)
            for i in range(args.steps) for j in range(args.steps)]
    mine = [(k, a, b) for k, (a, b) in enumerate(grid) if k % total == index - 1]
    rows = [{"point": k, "a": a, "b": b, "zz": evaluate(a, b)} for k, a, b in mine]
    best = min(rows, key=lambda r: r["zz"])

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"shard-{index}-of-{total}.json").write_text(json.dumps({"shard": [index, total], "rows": rows}))
    print(f"shard {index}/{total}: {len(rows)} of {len(grid)} points; lowest <ZZ> = {best['zz']:.4f} "
          f"at a={best['a']:.3f}, b={best['b']:.3f}")


if __name__ == "__main__":
    main()
