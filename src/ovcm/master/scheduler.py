"""Placement: filter eligible nodes, then score by predicted completion time.

Pure functions (``eligibility``, ``predict_seconds``, ``choose``) are separated from
the transactional pass (``schedule_once``) so the policy can be unit-tested.
No learning model and no LLM: just measured throughput with a deterministic fallback.
"""

from __future__ import annotations

import json
import statistics
import time
from dataclasses import dataclass, field

from ..projects import runtime_satisfied
from ..registry import HANDLERS, OPT_IN
from ..security import new_token
from .db import audit

ACTIVE = ("leased", "running")
MASTER_HOST_PENALTY = 1.5
NOMINAL_SEC_PER_UNIT = 1e-6
SCRATCH_DISK_HEADROOM_MIB = 1024
# Parts of one run started in the same second on one worker collided over its shared dependency
# cache (WinError 32 "file in use"; the parts then stalled until the 60 min job timeout). A node gets at most one new attempt per this many seconds.
START_STAGGER_S = 60.0


@dataclass
class NodeView:
    id: str
    name: str
    status: str
    drained: bool
    is_master_host: bool
    allow_compute: bool
    os: str | None
    architecture: str | None
    handlers: list[dict]
    cpu_slots: int
    memory_mib: int
    scratch_mib: int
    telemetry: dict | None
    last_heartbeat: float | None
    paused: bool = False
    facts: dict = field(default_factory=dict)
    reserved_cpu: int = 0
    reserved_mem: int = 0
    reserved_scratch: int = 0
    # Memory reserved by attempts that have not started yet, so it is not yet
    # visible in the node's own available-memory reading.
    pending_mem: int = 0
    perf: dict[str, float] = field(default_factory=dict)
    headroom_mib: int | None = None  # per-node override of the master's headroom
    last_start: float | None = None  # newest leased/running attempt on this node (start staggering)
    stagger_s: float = START_STAGGER_S

    @classmethod
    def from_row(cls, row: dict) -> "NodeView":
        return cls(
            id=row["id"], name=row["name"], status=row["status"], drained=bool(row["drained"]),
            paused=bool(row.get("paused", 0)),
            is_master_host=bool(row["is_master_host"]), allow_compute=bool(row["allow_compute"]),
            os=row["os"], architecture=row["architecture"], handlers=json.loads(row["handlers"]),
            facts=json.loads(row.get("facts") or "{}"),
            cpu_slots=row["cpu_slots"], memory_mib=row["memory_mib"], scratch_mib=row["scratch_mib"],
            telemetry=json.loads(row["telemetry"]) if row["telemetry"] else None,
            last_heartbeat=row["last_heartbeat"],
        )


def eligibility(m: dict, node: NodeView, now: float, heartbeat_timeout: float, headroom_mib: int) -> tuple[bool, str]:
    res, con = m["resources"], m["constraints"]
    if node.status != "active":
        return False, "revoked"
    if node.drained:
        return False, "drained"
    if node.paused:
        return False, "paused on the worker"
    if node.last_heartbeat is None or node.telemetry is None:
        return False, "no telemetry yet"
    age = now - node.last_heartbeat
    if age > heartbeat_timeout:
        return False, f"stale heartbeat ({age:.0f}s old)"
    if node.is_master_host and not node.allow_compute:
        return False, "master host excluded from compute (owner has not opted in)"
    if con.get("nodes") and node.id not in con["nodes"] and node.name not in con["nodes"]:
        return False, "not in the job's node list"
    if con.get("os") and node.os not in con["os"]:
        return False, f"os {node.os} not allowed"
    if con.get("architecture") and node.architecture != con["architecture"]:
        return False, f"architecture {node.architecture} not allowed"
    spec = HANDLERS[m["handler"]]
    if not any(h["name"] == spec.name and h["version"] == spec.version for h in node.handlers):
        return False, (f"handler {spec.name} v{spec.version} not supported"
                       + (" (worker has not opted in: `ovcm projects on` there)" if spec.name in OPT_IN else ""))
    for rt, want in (con.get("runtimes") or {}).items():
        have = (node.facts.get("runtimes") or {}).get(rt)
        if not runtime_satisfied(want, have):
            return False, f"needs {rt} {want}, worker has {have or 'none'}"
    if node.stagger_s and node.last_start is not None and now - node.last_start < node.stagger_s:
        return False, f"staggering starts ({now - node.last_start:.0f}s since its last job started)"
    if node.reserved_cpu + res["cpu_slots"] > node.cpu_slots:
        return False, f"cpu slots {node.reserved_cpu}/{node.cpu_slots} reserved"
    if node.reserved_mem + res["memory_mib"] > node.memory_mib:
        return False, f"memory budget {node.reserved_mem}/{node.memory_mib} MiB reserved"
    avail = node.telemetry.get("memory_available_mib", 0) - node.pending_mem
    if node.headroom_mib is not None:
        headroom_mib = node.headroom_mib
    if avail - res["memory_mib"] < headroom_mib:
        return False, f"only {avail} MiB really available (needs {res['memory_mib']} + {headroom_mib} headroom)"
    if node.reserved_scratch + res["scratch_mib"] > node.scratch_mib:
        return False, f"scratch budget {node.reserved_scratch}/{node.scratch_mib} MiB reserved"
    disk_free = (node.telemetry.get("scratch") or {}).get("free_mib", 0)
    if disk_free - res["scratch_mib"] < SCRATCH_DISK_HEADROOM_MIB:
        return False, f"scratch disk has {disk_free} MiB free"
    return True, "eligible"


def predict_seconds(m: dict, node: NodeView, fleet: list[NodeView]) -> tuple[float, str]:
    """Predicted run time on ``node`` from measured throughput, else a scaled fallback."""
    spec = HANDLERS[m["handler"]]
    units = spec.work_units(m["parameters"])
    if spec.name in node.perf:
        spu, basis = node.perf[spec.name], "measured on this node"
    else:
        cpu_all = [n.perf["benchmark.cpu"] for n in fleet if "benchmark.cpu" in n.perf]
        ratio = 1.0
        if "benchmark.cpu" in node.perf and cpu_all:
            ratio = node.perf["benchmark.cpu"] / statistics.median(cpu_all)
        others = [n.perf[spec.name] for n in fleet if spec.name in n.perf]
        if others:
            spu, basis = statistics.median(others) * ratio, "fleet median scaled by cpu benchmark"
        else:
            spu, basis = NOMINAL_SEC_PER_UNIT * ratio, "nominal (no measurements yet)"
    seconds = units * spu
    # Contention from the owner's own activity on that machine.
    cpu_pct = (node.telemetry or {}).get("cpu_percent") or 0.0
    seconds *= 1.0 + 0.5 * min(cpu_pct, 100.0) / 100.0
    # Work OVCM already placed there (not yet visible in cpu_percent): spreads shards of one run.
    if node.reserved_cpu:
        seconds *= 1.0 + node.reserved_cpu / max(1, node.cpu_slots)
        basis += f"; {node.reserved_cpu} slot(s) already busy"
    if node.is_master_host:
        seconds *= MASTER_HOST_PENALTY
        basis += "; master-host penalty"
    return seconds, basis


def choose(m: dict, nodes: list[NodeView], now: float, heartbeat_timeout: float, headroom_mib: int) -> tuple[NodeView | None, dict]:
    candidates = []
    best: tuple[float, str, NodeView] | None = None
    for n in nodes:
        ok, reason = eligibility(m, n, now, heartbeat_timeout, headroom_mib)
        entry: dict = {"node": n.name, "eligible": ok, "reason": reason}
        if ok:
            secs, basis = predict_seconds(m, n, nodes)
            entry.update(predicted_s=round(secs, 4), basis=basis)
            key = (secs, n.name, n)
            if best is None or key[:2] < best[:2]:
                best = key
        candidates.append(entry)
    rationale = {"at": now, "candidates": candidates,
                 "chosen": best[2].name if best else None,
                 "rule": "lowest predicted completion time; ties broken by node name"}
    return (best[2] if best else None), rationale


# ------------------------------------------------------------ transactional pass

def load_nodes(conn) -> list[NodeView]:
    nodes = {r["id"]: NodeView.from_row(dict(r)) for r in conn.execute("SELECT * FROM nodes")}
    for r in conn.execute(
        "SELECT node_id, status, SUM(cpu_slots) c, SUM(memory_mib) m, SUM(scratch_mib) s "
        "FROM attempts WHERE status IN ('leased','running') GROUP BY node_id, status"
    ):
        n = nodes.get(r["node_id"])
        if n:
            n.reserved_cpu += r["c"]
            n.reserved_mem += r["m"]
            n.reserved_scratch += r["s"]
            if r["status"] == "leased":
                n.pending_mem += r["m"]
    for r in conn.execute("SELECT node_id, handler, sec_per_unit FROM perf"):
        if r["node_id"] in nodes:
            nodes[r["node_id"]].perf[r["handler"]] = r["sec_per_unit"]
    for r in conn.execute("SELECT node_id, MAX(created_at) t FROM attempts WHERE status IN ('leased','running') "
                          "GROUP BY node_id"):
        if r["node_id"] in nodes:
            nodes[r["node_id"]].last_start = r["t"]
    return list(nodes.values())


def schedule_once(db, *, heartbeat_timeout: float, headroom_mib: int, lease_seconds: float, now: float | None = None,
                  node_headroom: dict[str, int] | None = None,
                  start_stagger_s: float = START_STAGGER_S) -> list[str]:
    """Assign queued jobs to nodes. Returns created attempt ids."""
    now = now or time.time()
    created: list[str] = []
    with db.tx() as conn:
        jobs = conn.execute(
            "SELECT id, manifest, attempts FROM jobs WHERE status='queued' AND cancel_requested=0 "
            "AND handler != 'batch.map' ORDER BY priority DESC, created_at, id LIMIT 500"
        ).fetchall()
        if not jobs:
            return created
        nodes = load_nodes(conn)
        for n in nodes:
            n.headroom_mib = (node_headroom or {}).get(n.name)
            n.stagger_s = start_stagger_s
        for job in jobs:
            m = json.loads(job["manifest"])
            node, rationale = choose(m, nodes, now, heartbeat_timeout, headroom_mib)
            if node is None:
                reasons = sorted({c["reason"] for c in rationale["candidates"]}) or ["no enrolled workers"]
                conn.execute("UPDATE jobs SET scheduler_note=? WHERE id=?",
                             ("waiting: " + "; ".join(reasons), job["id"]))
                continue
            attempt_id = "a_" + new_token(9)
            number = job["attempts"] + 1
            res = m["resources"]
            conn.execute(
                "INSERT INTO attempts (id, job_id, number, node_id, lease_token, status, cpu_slots, "
                "memory_mib, scratch_mib, lease_expires, rationale, created_at) "
                "VALUES (?,?,?,?,?,'leased',?,?,?,?,?,?)",
                (attempt_id, job["id"], number, node.id, new_token(24), res["cpu_slots"],
                 res["memory_mib"], res["scratch_mib"], now + lease_seconds, json.dumps(rationale), now),
            )
            conn.execute(
                "UPDATE jobs SET status='leased', attempts=?, current_attempt_id=?, scheduler_note=?, "
                "updated_at=? WHERE id=?",
                (number, attempt_id, f"assigned to {node.name}", now, job["id"]),
            )
            node.reserved_cpu += res["cpu_slots"]
            node.reserved_mem += res["memory_mib"]
            node.reserved_scratch += res["scratch_mib"]
            node.pending_mem += res["memory_mib"]
            node.last_start = now
            audit(conn, "scheduler", "job.assigned", job["id"], attempt=attempt_id, node=node.name)
            created.append(attempt_id)
    return created
