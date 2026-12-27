"""Memory a project run reserves, learned from the peaks its earlier runs actually reached.

Each finished project.run attempt records every step's peak RSS. For a new run, each step is put
in a bucket by what was appended to its registered argv (nothing = the full step, a vitest shard,
a few named files, many files, a folder), and reserves the 90th-percentile peak of the same step
in the same bucket over the last week, plus a margin. Too few samples: the configured value.
"""

from __future__ import annotations

import json
import math
import threading
import time

WINDOW_S = 7 * 24 * 3600
MIN_SAMPLES = 8
# One part of a split can hold a heavy test file the others lack (e.g. one part ~3 GB, the rest
# ~1.5 GB), and vitest assigns files to parts stably for a given count: learn each "part i of N" too.
MIN_PART_SAMPLES = 1
MARGIN = 1.15          # on top of the 90th percentile
FLOOR_MIB = 256
CACHE_S = 300

_cache: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()


def bucket(extra: list[str]) -> str:
    """What a run added to a step's registered argv."""
    if any(a.startswith("--shard=") for a in extra):
        return "shard"
    paths = [a for a in extra if not a.startswith("-")]
    if not paths:
        return "full"
    if not all("." in p.rstrip("/").rsplit("/", 1)[-1] for p in paths):
        return "folder"
    return "files<=5" if len(paths) <= 5 else "files<=40" if len(paths) <= 40 else "files>40"


def part_key(extra: list[str]) -> str | None:
    """"shard 2/6" for a run with --shard=2/6 appended, else None."""
    for a in extra:
        if a.startswith("--shard="):
            return "shard " + a.split("=", 1)[1]
    return None


def _p90(xs: list[float]) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, math.ceil(0.9 * len(xs)) - 1)]


def peaks(db, project: dict) -> dict:
    """{(step, bucket): [peak MiB, ...]} for the project's recent attempts (cached a few minutes)."""
    name = project["name"]
    with _lock:
        hit = _cache.get(name)
        if hit and time.time() - hit[0] < CACHE_S:
            return hit[1]
    base = {s["name"]: s["argv"] for s in project["steps"]}
    out: dict = {}
    rows = db.all("SELECT result FROM attempts WHERE finished_at > ? AND result LIKE ?",
                  (time.time() - WINDOW_S, f'%"project": "{name}"%'))
    for r in rows:
        try:
            steps = json.loads(r["result"]).get("steps") or []
        except (TypeError, ValueError):
            continue
        for s in steps:
            argv, peak = s.get("argv") or [], s.get("peak_rss_mib")
            reg = base.get(s.get("name"))
            if not peak or reg is None or argv[:len(reg)] != reg:
                continue  # never measured, or the step's command has changed since
            extra = argv[len(reg):]
            out.setdefault((s["name"], bucket(extra)), []).append(float(peak))
            if part_key(extra):
                out.setdefault((s["name"], part_key(extra)), []).append(float(peak))
    with _lock:
        _cache[name] = (time.time(), out)
    return out


def step_mib(db, project, step, extra: list[str], configured: int) -> tuple[int, str]:
    """(MiB to reserve, why) for one step run with ``extra`` appended to its argv."""
    b = bucket(extra)
    got = peaks(db, project.model_dump())
    xs = got.get((step.name, b), [])
    part = part_key(extra)
    if part and len(got.get((step.name, part), [])) >= MIN_PART_SAMPLES:
        b, xs = part, got[(step.name, part)]
    elif len(xs) < MIN_SAMPLES:
        return configured, f"{step.name} [{b}]: configured {configured} ({len(xs)} measured runs)"
    mib = max(FLOOR_MIB, int(math.ceil(_p90(xs) * MARGIN / 128) * 128))
    mib = min(mib, project.memory_limit_mib)
    return mib, f"{step.name} [{b}]: p90 {_p90(xs):.0f} of {len(xs)} runs +15% = {mib}"


def run_mib(db, project, steps_argv: list[dict], configured: int,
            paths: list[str] | None = None) -> tuple[int, list[str]]:
    """Reservation for a run whose steps are ``[{"name", "argv"}]``: the largest step's learned need."""
    by_name = {s.name: s for s in project.steps}
    best, why = 0, []
    for s in steps_argv:
        st = by_name[s["name"]]
        reg = st.argv
        own = project.reservation_mib([st], paths)  # configured, incl. a named-files tier
        mib, w = step_mib(db, project, st, s["argv"][len(reg):], own)
        why.append(w)
        best = max(best, mib)
    return (best or configured), why
