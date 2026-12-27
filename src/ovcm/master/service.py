"""Master business logic shared by the worker API and the admin API."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from .. import API_VERSION, __version__
from ..artifacts import ArtifactStore
from ..contracts import Manifest
from ..registry import HANDLERS
from ..security import hash_token, new_token, token_matches
from . import releases, sizing
from .db import Database, audit

TERMINAL = ("succeeded", "failed", "cancelled", "lost")
PERF_ALPHA = 0.3


class ServiceError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _j(v: Any) -> str:
    return json.dumps(v, default=str)


# Project snapshots (one per run, ~25 MiB for a mid-size repo) are only needed until the run's job
# finishes: workers fetch them at start (and again on a retry). Older, unused ones are deleted.
BUNDLE_KEEP_S = 6 * 3600
_SHA = re.compile(r"[0-9a-f]{64}")


def prune_bundles(root: Path, active_manifests: list[str], keep_s: float = BUNDLE_KEEP_S,
                  now: float | None = None, dry_run: bool = False) -> tuple[int, int]:
    """Delete snapshot files older than ``keep_s`` that no listed (unfinished) job's manifest names.

    Returns (files, bytes) deleted, or that would be deleted with ``dry_run``."""
    now = now or time.time()
    keep = {sha for m in active_manifests for sha in _SHA.findall(m)}
    files = size = 0
    for f in Path(root).glob("*.tar.gz") if Path(root).is_dir() else []:
        st = f.stat()
        if f.name[:-len(".tar.gz")] in keep or now - st.st_mtime < keep_s:
            continue
        if not dry_run:
            try:
                f.unlink()
            except OSError:
                continue  # being served right now: next pass
        files, size = files + 1, size + st.st_size
    return files, size


class MasterService:
    def __init__(self, db: Database, store: ArtifactStore, *, heartbeat_interval_s: float,
                 heartbeat_timeout_s: float, lease_seconds: float, headroom_mib: int,
                 node_headroom_mib: dict[str, int] | None = None,
                 max_artifact_bytes: int, max_attempt_artifact_bytes: int):
        self.db = db
        self.store = store
        self.heartbeat_interval_s = heartbeat_interval_s
        self.heartbeat_timeout_s = heartbeat_timeout_s
        self.lease_seconds = lease_seconds
        self.headroom_mib = headroom_mib
        self.node_headroom_mib = dict(node_headroom_mib or {})
        self.max_artifact_bytes = max_artifact_bytes
        self.max_attempt_artifact_bytes = max_attempt_artifact_bytes
        self.releases_root = store.root.parent / "releases"
        self.bundles_root = store.root.parent / "bundles"
        self.projects = lambda: {}  # set by the server: registered projects from the master config

    # ------------------------------------------------------------ enrolment

    def create_invite(self, expires_s: int, master_urls: list[str], ca_pem: str, ca_fingerprint: str) -> dict:
        if not 60 <= expires_s <= 24 * 3600:
            raise ServiceError(400, "invite lifetime must be between 1 minute and 24 hours")
        token = new_token(32)
        invite_id = "i_" + new_token(9)
        now = time.time()
        with self.db.tx() as c:
            c.execute("INSERT INTO invites (id, token_hash, created_at, expires_at) VALUES (?,?,?,?)",
                      (invite_id, hash_token(token), now, now + expires_s))
            audit(c, "admin", "invite.created", invite_id, expires_at=now + expires_s)
        return {
            "ovcm_invite": 1,
            "invite_id": invite_id,
            "master_urls": master_urls,
            "token": token,
            "ca_fingerprint_sha256": ca_fingerprint,
            "ca_pem": ca_pem,
            "expires_at": now + expires_s,
            "api_version": API_VERSION,
        }

    def enroll(self, token: str, body: dict, ip: str | None) -> dict:
        if body.get("api_version") != API_VERSION:
            raise ServiceError(426, f"agent speaks API v{body.get('api_version')}, master speaks v{API_VERSION}")
        now = time.time()
        th = hash_token(token)
        name = body["name"]
        with self.db.tx() as c:
            inv = c.execute("SELECT * FROM invites WHERE token_hash=?", (th,)).fetchone()
            reject = None
            if inv is None:
                reject = "invalid invite"
            elif inv["used_at"] is not None:
                reject = "invite already used"
            elif inv["expires_at"] < now:
                reject = "invite expired"
            if reject:
                # Committed (not raised inside the transaction) so the rejection is audited.
                audit(c, "anonymous", "enroll.rejected", inv["id"] if inv else None, reason=reject, ip=ip, name=name)
        if reject:
            raise ServiceError(401, reject)
        with self.db.tx() as c:
            inv = c.execute("SELECT * FROM invites WHERE token_hash=?", (th,)).fetchone()
            if c.execute("SELECT 1 FROM nodes WHERE name=?", (name,)).fetchone():
                raise ServiceError(409, f"a node named {name!r} is already enrolled; remove it on the master "
                                        f"(ovcm node remove {name}) or pick another name")
            node_id = "n_" + new_token(9)
            credential = new_token(32)
            # Consume atomically: the WHERE clause makes a concurrent second use a no-op.
            cur = c.execute("UPDATE invites SET used_at=?, used_by_node=? WHERE id=? AND used_at IS NULL AND expires_at >= ?",
                            (now, node_id, inv["id"], now))
            if cur.rowcount != 1:
                raise ServiceError(401, "invite already used")
            facts = body.get("facts") or {}
            c.execute(
                "INSERT INTO nodes (id, name, token_hash, is_master_host, os, architecture, agent_version, "
                "api_version, facts, handlers, cpu_slots, memory_mib, scratch_mib, last_ip, enrolled_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (node_id, name, hash_token(credential), int(bool(body.get("is_master_host"))),
                 facts.get("os"), facts.get("architecture"), body.get("agent_version"), API_VERSION,
                 _j(facts), _j(body.get("handlers") or []), int(body["cpu_slots"]),
                 int(body["memory_mib"]), int(body["scratch_mib"]), ip, now),
            )
            audit(c, f"node:{node_id}", "node.enrolled", node_id, name=name, invite=inv["id"], ip=ip,
                  os=facts.get("os"), cpu_slots=body["cpu_slots"], memory_mib=body["memory_mib"])
        return {"node_id": node_id, "credential": credential, "api_version": API_VERSION,
                "heartbeat_interval_s": self.heartbeat_interval_s, "master_version": __version__}

    def authenticate(self, authorization: str | None) -> dict:
        if not authorization or not authorization.startswith("Bearer "):
            raise ServiceError(401, "missing node credential")
        try:
            node_id, credential = authorization[7:].split(".", 1)
        except ValueError:
            raise ServiceError(401, "malformed node credential") from None
        node = self.db.one("SELECT * FROM nodes WHERE id=?", (node_id,))
        if node is None or not token_matches(credential, node["token_hash"]):
            raise ServiceError(401, "invalid node credential")
        if node["status"] != "active":
            raise ServiceError(403, f"node {node['status']}")
        return node

    # ------------------------------------------------------------ heartbeat

    def heartbeat(self, node: dict, body: dict, ip: str | None) -> dict:
        now = time.time()
        cancel: list[str] = []
        with self.db.tx() as c:
            c.execute(
                "UPDATE nodes SET telemetry=?, last_heartbeat=?, last_ip=?, agent_version=COALESCE(?, agent_version), "
                "handlers=COALESCE(?, handlers), cpu_slots=COALESCE(?, cpu_slots), memory_mib=COALESCE(?, memory_mib), "
                "scratch_mib=COALESCE(?, scratch_mib), facts=COALESCE(?, facts), paused=?, "
                "update_status=COALESCE(?, update_status), auto_update=COALESCE(?, auto_update), "
                "pool=COALESCE(?, pool) WHERE id=?",
                (_j(body.get("telemetry") or {}), now, ip, body.get("agent_version"),
                 _j(body["handlers"]) if body.get("handlers") else None,
                 body.get("cpu_slots"), body.get("memory_mib"), body.get("scratch_mib"),
                 _j(body["facts"]) if body.get("facts") else None, int(bool(body.get("paused"))),
                 body.get("update_status"), None if body.get("auto_update") is None else int(bool(body["auto_update"])),
                 _j(body["pool"]) if isinstance(body.get("pool"), dict) else None, node["id"]),
            )
            for item in body.get("running") or []:
                a = c.execute(
                    "SELECT a.*, j.cancel_requested, j.current_attempt_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
                    "WHERE a.id=? AND a.node_id=?", (item.get("attempt_id"), node["id"]),
                ).fetchone()
                if a is None or a["lease_token"] != item.get("lease_token"):
                    cancel.append(item.get("attempt_id"))
                    continue
                if a["status"] not in ("leased", "running") or a["current_attempt_id"] != a["id"] or a["cancel_requested"]:
                    cancel.append(a["id"])
                    continue
                c.execute("UPDATE attempts SET lease_expires=? WHERE id=?", (now + self.lease_seconds, a["id"]))
        reply = {"cancel": cancel, "drained": bool(node["drained"]), "server_time": now,
                 "heartbeat_interval_s": self.heartbeat_interval_s}
        offer = self._update_offer(node, body.get("agent_version") or node["agent_version"])
        if offer:
            reply["update"] = offer
        return reply

    # ------------------------------------------------------------ release push

    def _update_offer(self, node: dict, running_version: str | None) -> dict | None:
        target = node.get("target_version")
        if not target or target == running_version:
            return None
        m = releases.get(self.releases_root, target)
        lock = (m or {}).get("files", {}).get(f"lock_{node.get('os')}")
        if m is None or lock is None:
            return None
        return {"version": target, "wheel": m["files"]["wheel"], "lock": lock}

    def release_file(self, node: dict, version: str, name: str):
        if node.get("target_version") != version:
            raise ServiceError(404, "no release pushed to this node")
        try:
            return releases.file_path(self.releases_root, version, name)
        except (FileNotFoundError, releases.ReleaseError):
            raise ServiceError(404, "no such release file") from None

    def push_release(self, version: str, node_ids: list[str] | None, actor: str = "admin") -> dict:
        if releases.get(self.releases_root, version) is None:
            raise ServiceError(404, f"release {version} is not published on this master (ovcm release publish <zip>)")
        with self.db.tx() as c:
            if node_ids:
                ids = []
                for n in node_ids:
                    r = c.execute("SELECT id FROM nodes WHERE (id=? OR name=?) AND status='active'", (n, n)).fetchone()
                    if r is None:
                        raise ServiceError(404, f"no active node {n!r}")
                    ids.append(r["id"])
            else:
                ids = [r["id"] for r in c.execute("SELECT id FROM nodes WHERE status='active'")]
            for i in ids:
                c.execute("UPDATE nodes SET target_version=?, update_status=? WHERE id=?",
                          (version, f"pushed {version}", i))
            audit(c, actor, "release.pushed", version, nodes=ids)
        return {"version": version, "nodes": ids}

    def cancel_push(self, node_ids: list[str] | None, actor: str = "admin") -> None:
        with self.db.tx() as c:
            if node_ids:
                for n in node_ids:
                    c.execute("UPDATE nodes SET target_version=NULL WHERE id=? OR name=?", (n, n))
            else:
                c.execute("UPDATE nodes SET target_version=NULL")
            audit(c, actor, "release.push_cancelled", None, nodes=node_ids or "all")

    def release_status(self) -> dict:
        published = releases.list_releases(self.releases_root)
        nodes = [{"id": r["id"], "name": r["name"], "agent_version": r["agent_version"],
                  "target_version": r["target_version"], "update_status": r["update_status"],
                  "auto_update": None if r["auto_update"] is None else bool(r["auto_update"]), "os": r["os"]}
                 for r in self.db.all("SELECT * FROM nodes WHERE status='active' ORDER BY name")]
        return {"master_version": __version__, "published": published, "nodes": nodes}

    def assignments(self, node: dict) -> list[dict]:
        rows = self.db.all(
            "SELECT a.id, a.lease_token, a.job_id, a.number, j.manifest FROM attempts a JOIN jobs j ON j.id=a.job_id "
            "WHERE a.node_id=? AND a.status='leased' AND j.current_attempt_id=a.id AND j.cancel_requested=0 "
            "ORDER BY a.created_at", (node["id"],),
        )
        out = []
        for r in rows:
            m = json.loads(r["manifest"])
            out.append({
                "attempt_id": r["id"], "lease_token": r["lease_token"], "job_id": r["job_id"],
                "attempt_number": r["number"], "handler": m["handler"], "parameters": m["parameters"],
                "resources": m["resources"], "timeout_seconds": m["policy"]["timeout_seconds"],
            })
        return out

    def _fenced(self, c, node: dict, attempt_id: str, lease_token: str, states: tuple[str, ...]) -> dict:
        a = c.execute(
            "SELECT a.*, j.current_attempt_id, j.cancel_requested, j.manifest FROM attempts a "
            "JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (attempt_id,),
        ).fetchone()
        if a is None or a["node_id"] != node["id"]:
            raise ServiceError(404, "no such attempt for this node")
        if not token_matches(lease_token or "", hash_token(a["lease_token"])):
            raise ServiceError(409, "lease token does not match")
        if a["current_attempt_id"] != a["id"] or a["status"] not in states:
            raise ServiceError(409, f"stale attempt (status {a['status']})")
        return dict(a)

    def start_attempt(self, node: dict, attempt_id: str, lease_token: str) -> dict:
        now = time.time()
        with self.db.tx() as c:
            a = self._fenced(c, node, attempt_id, lease_token, ("leased",))
            if a["cancel_requested"]:
                raise ServiceError(409, "job cancelled")
            c.execute("UPDATE attempts SET status='running', started_at=?, lease_expires=? WHERE id=?",
                      (now, now + self.lease_seconds, attempt_id))
            c.execute("UPDATE jobs SET status='running', updated_at=? WHERE id=?", (now, a["job_id"]))
            audit(c, f"node:{node['id']}", "attempt.started", a["job_id"], attempt=attempt_id)
        return {"ok": True}

    def check_upload(self, node: dict, attempt_id: str, lease_token: str) -> str:
        with self.db.tx() as c:
            a = self._fenced(c, node, attempt_id, lease_token, ("running",))
            used = c.execute("SELECT COALESCE(SUM(size),0) FROM artifacts WHERE attempt_id=?", (attempt_id,)).fetchone()[0]
        if used >= self.max_attempt_artifact_bytes:
            raise ServiceError(413, "attempt artifact quota exhausted")
        return a["job_id"]

    def record_artifact(self, node: dict, attempt_id: str, lease_token: str, job_id: str, rel: str, sha: str, size: int) -> None:
        with self.db.tx() as c:
            self._fenced(c, node, attempt_id, lease_token, ("running",))
            used = c.execute("SELECT COALESCE(SUM(size),0) FROM artifacts WHERE attempt_id=? AND path != ?",
                             (attempt_id, rel)).fetchone()[0]
            if used + size > self.max_attempt_artifact_bytes:
                raise ServiceError(413, "attempt artifact quota exceeded")
            c.execute("INSERT OR REPLACE INTO artifacts VALUES (?,?,?,?,?,?)",
                      (attempt_id, job_id, rel, sha, size, time.time()))

    # ------------------------------------------------------------ completion

    def complete(self, node: dict, attempt_id: str, body: dict) -> dict:
        try:
            return self._complete(node, attempt_id, body)
        except ServiceError as e:
            if e.status == 409:
                # Stale (fenced) result: the transaction rolled back, so record it separately.
                with self.db.tx() as c:
                    audit(c, f"node:{node['id']}", "attempt.result_rejected", None,
                          attempt=attempt_id, reason=e.message)
            raise

    def _complete(self, node: dict, attempt_id: str, body: dict) -> dict:
        now = time.time()
        status = body.get("status")
        if status not in ("succeeded", "failed", "cancelled"):
            raise ServiceError(400, "status must be succeeded, failed or cancelled")
        # Reference verification can take a while, so it runs before taking the ledger
        # lock. It depends only on the manifest and the reported result; fencing is
        # re-checked inside the transaction below.
        verified: tuple[bool, str] | None = None
        if status == "succeeded":
            row = self.db.one("SELECT j.manifest FROM attempts a JOIN jobs j ON j.id=a.job_id "
                              "WHERE a.id=? AND a.node_id=?", (attempt_id, node["id"]))
            if row:
                m0 = json.loads(row["manifest"])
                spec0 = HANDLERS[m0["handler"]]
                if spec0.verify is not None:
                    try:
                        verified = spec0.verify(m0["parameters"], body.get("result") or {})
                    except Exception as e:  # noqa: BLE001
                        verified = (False, f"verification crashed: {e}")
        with self.db.tx() as c:
            prior = c.execute("SELECT status, lease_token, node_id FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            # Idempotent re-delivery of an already-accepted result (e.g. after a timeout on the reply).
            if prior and prior["node_id"] == node["id"] and prior["status"] in ("succeeded", "failed", "cancelled") \
                    and token_matches(body.get("lease_token") or "", hash_token(prior["lease_token"])):
                return {"accepted": True, "duplicate": True, "status": prior["status"]}
            a = self._fenced(c, node, attempt_id, body.get("lease_token"), ("running", "leased"))
            m = json.loads(a["manifest"])
            result = body.get("result")
            error = body.get("error")
            metrics = body.get("metrics") or {}
            note = None

            if status == "succeeded":
                declared = {x["path"]: x for x in body.get("artifacts") or []}
                stored = {r["path"]: r for r in c.execute("SELECT * FROM artifacts WHERE attempt_id=?", (attempt_id,))}
                for path, d in declared.items():
                    s = stored.get(path)
                    if s is None or s["sha256"] != d.get("sha256") or s["size"] != d.get("size"):
                        status, error = "failed", f"artifact {path} missing or hash/size mismatch"
                        break
                if status == "succeeded" and verified is not None:
                    ok, note = verified
                    if not ok:
                        status, error = "failed", f"result verification failed: {note}"

            c.execute(
                "UPDATE attempts SET status=?, result=?, error=?, metrics=?, finished_at=? WHERE id=?",
                (status, _j(result) if result is not None else None, error, _j(metrics), now, attempt_id),
            )
            job_status = status
            if status == "failed" and body.get("retryable", True) is not False:
                job = c.execute("SELECT attempts, max_attempts, idempotent, cancel_requested FROM jobs WHERE id=?",
                                (a["job_id"],)).fetchone()
                if job["idempotent"] and job["attempts"] < job["max_attempts"] and not job["cancel_requested"]:
                    job_status = "queued"
            if job_status == "queued":
                c.execute("UPDATE jobs SET status='queued', current_attempt_id=NULL, error=?, updated_at=? WHERE id=?",
                          (error, now, a["job_id"]))
            else:
                final_result = {"value": result, "verification": note} if status == "succeeded" else None
                c.execute(
                    "UPDATE jobs SET status=?, result=?, error=?, updated_at=?, finished_at=? WHERE id=?",
                    (job_status, _j(final_result) if final_result else None, error, now, now, a["job_id"]),
                )
            if status == "succeeded":
                self._update_perf(c, node["id"], m, result or {}, a, now)
            audit(c, f"node:{node['id']}", f"attempt.{status}", a["job_id"], attempt=attempt_id,
                  error=error, verification=note, requeued=job_status == "queued")
        return {"accepted": True, "status": status, "verification": note}

    def _update_perf(self, c, node_id: str, m: dict, result: dict, a: dict, now: float) -> None:
        spec = HANDLERS[m["handler"]]
        units = spec.work_units(m["parameters"])
        elapsed = result.get("elapsed_s") or (now - (a["started_at"] or now))
        if not units or not elapsed or elapsed <= 0:
            return
        spu = elapsed / units
        row = c.execute("SELECT sec_per_unit, samples FROM perf WHERE node_id=? AND handler=?",
                        (node_id, spec.name)).fetchone()
        if row:
            spu = PERF_ALPHA * spu + (1 - PERF_ALPHA) * row["sec_per_unit"]
            c.execute("UPDATE perf SET sec_per_unit=?, samples=samples+1, updated_at=? WHERE node_id=? AND handler=?",
                      (spu, now, node_id, spec.name))
        else:
            c.execute("INSERT INTO perf VALUES (?,?,?,1,?)", (node_id, spec.name, spu, now))

    # ------------------------------------------------------------ maintenance

    def prune_bundles(self, keep_s: float = BUNDLE_KEEP_S, now: float | None = None) -> tuple[int, int]:
        """Delete project snapshots that no unfinished job needs (see ``prune_bundles``)."""
        rows = self.db.all("SELECT manifest FROM jobs WHERE status IN ('queued','running')")
        return prune_bundles(self.bundles_root, [r["manifest"] for r in rows], keep_s, now)

    def reap(self, now: float | None = None) -> None:
        """Expire leases, requeue idempotent work, and finish batch parents."""
        now = now or time.time()
        with self.db.tx() as c:
            expired = c.execute(
                "SELECT a.id, a.job_id, a.node_id, j.attempts, j.max_attempts, j.idempotent, j.cancel_requested "
                "FROM attempts a JOIN jobs j ON j.id=a.job_id "
                "WHERE a.status IN ('leased','running') AND a.lease_expires < ?", (now,),
            ).fetchall()
            for e in expired:
                self._lose_attempt(c, dict(e), now, "lease expired (worker silent)")
            self._finish_batches(c, now)

    def _lose_attempt(self, c, e: dict, now: float, reason: str) -> None:
        c.execute("UPDATE attempts SET status='lost', error=?, finished_at=? WHERE id=?", (reason, now, e["id"]))
        if e["cancel_requested"]:
            new = "cancelled"
        elif e["idempotent"] and e["attempts"] < e["max_attempts"]:
            new = "queued"
        else:
            new = "lost"
        if new == "queued":
            c.execute("UPDATE jobs SET status='queued', current_attempt_id=NULL, updated_at=? WHERE id=? AND current_attempt_id=?",
                      (now, e["job_id"], e["id"]))
        else:
            c.execute("UPDATE jobs SET status=?, error=?, updated_at=?, finished_at=? WHERE id=? AND current_attempt_id=?",
                      (new, reason if new == "lost" else None, now, now, e["job_id"], e["id"]))
        audit(c, "master", "attempt.lost", e["job_id"], attempt=e["id"], node=e["node_id"], reason=reason, job_status=new)

    def _finish_batches(self, c, now: float) -> None:
        parents = c.execute("SELECT id, cancel_requested FROM jobs WHERE handler='batch.map' AND status IN ('queued','running')").fetchall()
        for p in parents:
            kids = c.execute("SELECT id, item_index, status, result, error FROM jobs WHERE parent_id=? ORDER BY item_index",
                             (p["id"],)).fetchall()
            if any(k["status"] not in TERMINAL for k in kids):
                if any(k["status"] in ("leased", "running", "succeeded") for k in kids):
                    c.execute("UPDATE jobs SET status='running', updated_at=? WHERE id=? AND status='queued'", (now, p["id"]))
                continue
            items = [{"index": k["item_index"], "job_id": k["id"], "status": k["status"],
                      "result": (json.loads(k["result"])["value"] if k["result"] else None), "error": k["error"]}
                     for k in kids]
            failed = [i["index"] for i in items if i["status"] != "succeeded"]
            status = "cancelled" if p["cancel_requested"] else ("succeeded" if not failed else "failed")
            summary = {"value": {"items": items, "succeeded": len(items) - len(failed), "failed_indices": failed},
                       "verification": "per-item verification recorded on each child job"}
            c.execute("UPDATE jobs SET status=?, result=?, error=?, updated_at=?, finished_at=? WHERE id=?",
                      (status, _j(summary), f"{len(failed)} item(s) did not succeed" if failed else None, now, now, p["id"]))
            audit(c, "master", f"batch.{status}", p["id"], failed=len(failed), total=len(items))

    def reconcile_on_start(self) -> dict:
        """After a master restart, give live workers time to reconnect before leases expire."""
        now = time.time()
        grace = now + max(self.lease_seconds, self.heartbeat_timeout_s)
        with self.db.tx() as c:
            n = c.execute("UPDATE attempts SET lease_expires=MAX(lease_expires, ?) WHERE status IN ('leased','running')",
                          (grace,)).rowcount
            audit(c, "master", "master.started", None, active_attempts=n, version=__version__)
        return {"active_attempts": n}

    # ------------------------------------------------------------ admin

    def submit(self, manifest: dict, actor: str = "admin", internal: bool = False) -> dict:
        if manifest.get("handler") == "project.run" and not internal:
            raise ServiceError(400, "project jobs are created from a registered project: use `ovcm run` "
                                    "(POST /admin/v1/projects/<name>/run), never a raw manifest")
        try:
            m = Manifest.model_validate(manifest).checked(allow_project_batch=internal)
        except ValueError as e:
            raise ServiceError(400, f"invalid manifest: {e}") from None
        now = time.time()
        job_id = "j_" + new_token(9)
        children = []
        md = m.model_dump()
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO jobs (id, handler, manifest, status, priority, max_attempts, idempotent, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (job_id, m.handler, _j(md), "queued", m.policy.priority, m.policy.max_attempts,
                 int(m.policy.idempotent), now, now),
            )
            if m.handler == "batch.map":
                for i, item in enumerate(m.parameters["items"]):
                    child = dict(md, handler=m.parameters["handler"], parameters=item)
                    cid = "j_" + new_token(9)
                    c.execute(
                        "INSERT INTO jobs (id, parent_id, item_index, handler, manifest, status, priority, max_attempts, "
                        "idempotent, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (cid, job_id, i, child["handler"], _j(child), "queued", m.policy.priority,
                         m.policy.max_attempts, int(m.policy.idempotent), now, now),
                    )
                    children.append(cid)
            audit(c, actor, "job.submitted", job_id, handler=m.handler, children=len(children))
        return {"job_id": job_id, "children": children}

    # ------------------------------------------------------------ projects (Gate 5)

    def run_project(self, name: str, body: dict, actor: str = "admin") -> dict:
        from ..projects import Project, check_paths

        raw = self.projects().get(name)
        if raw is None:
            raise ServiceError(404, f"no registered project {name!r} (ovcm project add)")
        project = Project.model_validate(raw)
        try:
            steps = project.resolve(list(body.get("select") or []))
        except ValueError as e:
            raise ServiceError(400, str(e)) from None
        bundle = body.get("bundle") or {}
        sha = str(bundle.get("sha256", ""))
        if len(sha) != 64 or not (self.bundles_root / f"{sha}.tar.gz").is_file():
            raise ServiceError(400, "snapshot not found on the master (ovcm run creates it)")
        constraints: dict = {"runtimes": project.runtimes or None}
        if body.get("nodes"):
            constraints["nodes"] = list(body["nodes"])
        shards = int(body.get("shards") or 1)
        if not 1 <= shards <= 64:
            raise ServiceError(400, "shards must be between 1 and 64")
        paths = None
        if body.get("paths") is not None:
            takers = [s for s in steps if s.path_args]
            if not takers:
                raise ServiceError(400, f"none of {[s.name for s in steps]} accepts paths: give a step `path_args` "
                                        "(allowed prefixes, e.g. [\"src/\"]) in the project file")
            if shards > 1:
                raise ServiceError(400, "paths and shards cannot be combined")
            try:
                for s in takers:
                    paths = check_paths(body["paths"], s.path_args)
            except ValueError as e:
                raise ServiceError(400, f"paths refused: {e}") from None
        base = {
            "project": project.name,
            "steps": [{"name": s.name, "argv": s.argv + (paths if paths and s.path_args else []), "kind": s.kind}
                      for s in steps],
            "bundle": {k: bundle.get(k) for k in ("sha256", "size", "files", "bytes")},
            "artifacts": project.artifacts, "cache_key_files": project.cache_key_files,
            "runtimes": project.runtimes, "git": bundle.get("git") or {},
        }
        parameters: dict = base
        handler = "project.run"
        if shards > 1 and not any(s.shard_args for s in steps):
            raise ServiceError(400, f"none of {[s.name for s in steps]} can be split: give a step `shard_args` "
                                    "in the project file (e.g. vitest: [\"--\", \"--shard={index}/{total}\"])")

        def make_items(n: int) -> list[dict]:
            """The steps that cannot be split (typecheck, lint, build, ...) as their own part, then n test parts:
            each part is sized and placed on its own, so the light test parts never wait for the heavy one."""
            whole = [s for s in steps if s.kind == "install" or not s.shard_args]
            items = []
            if any(s.kind != "install" for s in whole):
                items.append(dict(base, steps=[{"name": s.name, "argv": s.argv, "kind": s.kind} for s in whole],
                                  shard=None, artifacts=project.artifacts))
            for i in range(1, n + 1):
                chosen = []
                for s in steps:
                    if s.kind == "install":
                        chosen.append({"name": s.name, "argv": s.argv, "kind": s.kind})
                    elif s.shard_args:
                        extra = [a.replace("{index}", str(i)).replace("{total}", str(n)) for a in s.shard_args]
                        chosen.append({"name": s.name, "argv": s.argv + extra, "kind": s.kind})
                items.append(dict(base, steps=chosen, shard={"index": i, "total": n},
                                  artifacts=[] if items else project.artifacts))
            return items

        # Memory: learned from what the same steps actually peaked at (sizing.py), else configured.
        configured = project.reservation_mib(steps, paths)
        requested = shards
        part_mem: list[int] = []
        if shards > 1:
            sized = [sizing.run_mib(self.db, project, it["steps"], configured, paths)
                     for it in make_items(shards) if it.get("shard")]
            # Never more test parts than the workers could hold at once (counted at a typical part's size):
            # extra parts only queue behind the others.
            typical = sorted(m for m, _ in sized)[len(sized) // 2]
            shards = max(1, min(shards, self._workers_that_fit(typical, project)))
            if shards > 1:
                items = make_items(shards)
                handler, parameters = "batch.map", {"handler": "project.run", "items": items}
                per = [sizing.run_mib(self.db, project, it["steps"], configured, paths) for it in items]
                part_mem = [m for m, _ in per]
                mem, why = max(part_mem), [w for _, ws in per for w in ws]
        if shards == 1:
            mem, why = sizing.run_mib(self.db, project, base["steps"], configured, paths)
        manifest = {
            "handler": handler,
            "parameters": parameters,
            "resources": {"cpu_slots": project.cpu_slots, "memory_mib": mem,
                          "memory_limit_mib": max(project.memory_limit_mib, mem), "scratch_mib": project.scratch_mib},
            "constraints": constraints,
            "policy": {"timeout_seconds": project.timeout_seconds, "max_attempts": 2, "idempotent": True,
                       "start_within_s": project.queue_timeout_s},
        }
        out = self.submit(manifest, actor, internal=True)
        if part_mem:  # each part reserves its own need (the batch manifest carries the largest)
            with self.db.tx() as c:
                for cid, m in zip(out["children"], part_mem):
                    row = c.execute("SELECT manifest FROM jobs WHERE id=?", (cid,)).fetchone()
                    man = json.loads(row["manifest"])
                    man["resources"]["memory_mib"] = m
                    c.execute("UPDATE jobs SET manifest=? WHERE id=? AND status='queued'", (json.dumps(man), cid))
            out["part_memory_mib"] = part_mem
        out["steps"] = [s.name for s in steps]
        out["shards"] = shards
        out["shards_requested"] = requested
        out["memory_mib"] = mem
        out["sizing"] = why
        out["paths"] = paths  # echoed so the CLI can tell this master applied them (older ones ignore paths)
        return out

    def _workers_that_fit(self, mem: int, project) -> int:
        """Parts of size ``mem`` the online workers allowed to run project code can hold at once (budget-wise)."""
        from ..projects import runtime_satisfied
        from .scheduler import load_nodes

        now = time.time()
        with self.db.tx() as c:
            nodes = load_nodes(c)
        n = 0
        for v in nodes:
            if (v.status != "active" or v.drained or v.paused or v.last_heartbeat is None
                    or now - v.last_heartbeat > self.heartbeat_timeout_s
                    or (v.is_master_host and not v.allow_compute)
                    or not any(h["name"] == "project.run" for h in v.handlers)
                    or v.memory_mib < mem):
                continue
            if all(runtime_satisfied(want, (v.facts.get("runtimes") or {}).get(rt))
                   for rt, want in (project.runtimes or {}).items()):
                n += max(1, min(v.cpu_slots // max(1, project.cpu_slots), v.memory_mib // max(1, mem)))
        return n

    def expire_queued(self, now: float | None = None) -> int:
        """Cancel jobs that were not started within their policy's start_within_s (no endless queues)."""
        now = now or time.time()
        n = 0
        with self.db.tx() as c:
            for r in c.execute("SELECT id, manifest, created_at FROM jobs WHERE status='queued' AND parent_id IS NULL "
                               "AND cancel_requested=0").fetchall():
                limit = (json.loads(r["manifest"]).get("policy") or {}).get("start_within_s")
                if not limit or now - r["created_at"] < limit:
                    continue
                why = f"not started within {limit}s (no worker could take it)"
                ids = [r["id"]] + [x["id"] for x in c.execute("SELECT id FROM jobs WHERE parent_id=?", (r["id"],))]
                for jid in ids:
                    c.execute("UPDATE jobs SET status='cancelled', error=?, finished_at=?, updated_at=? "
                              "WHERE id=? AND status='queued'", (why, now, now, jid))
                audit(c, "scheduler", "job.expired", r["id"], start_within_s=limit, affected=len(ids))
                n += 1
        return n

    def bundle_path(self, node: dict, sha: str):
        """A snapshot file, only for a node that holds an active attempt needing it."""
        if len(sha) != 64 or not all(c in "0123456789abcdef" for c in sha):
            raise ServiceError(404, "no such snapshot")
        rows = self.db.all(
            "SELECT j.manifest FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.node_id=? "
            "AND a.status IN ('leased','running') AND j.handler='project.run'", (node["id"],))
        if not any(json.loads(r["manifest"])["parameters"]["bundle"]["sha256"] == sha for r in rows):
            raise ServiceError(404, "no such snapshot for this node")
        p = self.bundles_root / f"{sha}.tar.gz"
        if not p.is_file():
            raise ServiceError(404, "snapshot missing on the master")
        return p

    def cancel(self, job_id: str, actor: str = "admin") -> dict:
        now = time.time()
        with self.db.tx() as c:
            job = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                raise ServiceError(404, "no such job")
            if job["status"] in TERMINAL:
                return {"job_id": job_id, "status": job["status"]}
            ids = [job_id] + [r["id"] for r in c.execute("SELECT id FROM jobs WHERE parent_id=?", (job_id,))]
            for jid in ids:
                c.execute("UPDATE jobs SET cancel_requested=1, updated_at=? WHERE id=?", (now, jid))
                c.execute("UPDATE jobs SET status='cancelled', finished_at=? WHERE id=? AND status='queued'", (now, jid))
            audit(c, actor, "job.cancel_requested", job_id, affected=len(ids))
        return {"job_id": job_id, "status": "cancel_requested"}

    def set_drained(self, node_id: str, drained: bool, actor: str = "admin") -> None:
        with self.db.tx() as c:
            if c.execute("UPDATE nodes SET drained=? WHERE (id=? OR name=?) AND status != 'removed'",
                         (int(drained), node_id, node_id)).rowcount != 1:
                raise ServiceError(404, "no such node")
            audit(c, actor, "node.drained" if drained else "node.undrained", node_id)

    def set_allow_compute(self, node_id: str, allow: bool, actor: str = "admin") -> None:
        with self.db.tx() as c:
            if c.execute("UPDATE nodes SET allow_compute=? WHERE (id=? OR name=?) AND status != 'removed'",
                         (int(allow), node_id, node_id)).rowcount != 1:
                raise ServiceError(404, "no such node")
            audit(c, actor, "policy.allow_compute", node_id, allow=allow)

    def revoke(self, node_id: str, actor: str = "admin") -> None:
        self._retire(node_id, actor, remove=False)

    def remove(self, node_id: str, actor: str = "admin") -> None:
        """Revoke the node and take it off the roster.

        The row stays (jobs and the offload history point at it) but its name is
        released, so the same machine can re-enrol under that name with a new invite.
        """
        self._retire(node_id, actor, remove=True)

    def leave(self, node: dict) -> None:
        """A worker unenrolling itself (``ovcm leave``)."""
        self._retire(node["id"], f"node:{node['id']}", remove=True, reason="worker left")

    def _retire(self, node_id: str, actor: str, *, remove: bool, reason: str | None = None) -> None:
        now = time.time()
        with self.db.tx() as c:
            node = c.execute("SELECT id, name, status FROM nodes WHERE (id=? OR name=?) AND status != 'removed'",
                             (node_id, node_id)).fetchone()
            if node is None:
                raise ServiceError(404, "no such node")
            if remove:
                c.execute("UPDATE nodes SET status='removed', removed_at=?, revoked_at=COALESCE(revoked_at, ?), "
                          "name=? WHERE id=?", (now, now, f"{node['name']}~removed~{node['id']}", node["id"]))
            else:
                c.execute("UPDATE nodes SET status='revoked', revoked_at=? WHERE id=?", (now, node["id"]))
            active = c.execute(
                "SELECT a.id, a.job_id, a.node_id, j.attempts, j.max_attempts, j.idempotent, j.cancel_requested "
                "FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.node_id=? AND a.status IN ('leased','running')",
                (node["id"],),
            ).fetchall()
            why = reason or ("node removed" if remove else "node revoked")
            for e in active:
                self._lose_attempt(c, dict(e), now, why)
            audit(c, actor, "node.removed" if remove else "node.revoked", node["id"],
                  name=node["name"], lost_attempts=len(active), reason=why)

    def nodes(self, include_removed: bool = False) -> list[dict]:
        now = time.time()
        rows = self.db.all("SELECT * FROM nodes" + ("" if include_removed else " WHERE status != 'removed'")
                           + " ORDER BY name")
        reserved = {r["node_id"]: r for r in self.db.all(
            "SELECT node_id, SUM(cpu_slots) c, SUM(memory_mib) m, SUM(scratch_mib) s, COUNT(*) n FROM attempts "
            "WHERE status IN ('leased','running') GROUP BY node_id")}
        out = []
        for r in rows:
            age = now - r["last_heartbeat"] if r["last_heartbeat"] else None
            if r["status"] != "active":
                state = r["status"]  # revoked | removed
            elif age is None:
                state = "never-seen"
            elif age > self.heartbeat_timeout_s:
                state = "stale"
            elif r["paused"]:
                state = "paused"  # switched off on the worker itself
            else:
                state = "drained" if r["drained"] else "online"
            res = reserved.get(r["id"]) or {}
            out.append({
                "id": r["id"], "name": r["name"], "state": state, "os": r["os"], "architecture": r["architecture"],
                "agent_version": r["agent_version"], "is_master_host": bool(r["is_master_host"]),
                "allow_compute": bool(r["allow_compute"]), "drained": bool(r["drained"]), "paused": bool(r["paused"]),
                "cpu_slots": r["cpu_slots"], "memory_mib": r["memory_mib"], "scratch_mib": r["scratch_mib"],
                "headroom_mib": self.node_headroom_mib.get(r["name"], self.headroom_mib),
                "reserved_cpu": res.get("c") or 0, "reserved_memory_mib": res.get("m") or 0,
                "reserved_scratch_mib": res.get("s") or 0,
                "active_attempts": res.get("n") or 0,
                "facts": json.loads(r["facts"]), "telemetry": json.loads(r["telemetry"]) if r["telemetry"] else None,
                "heartbeat_age_s": age, "last_ip": r["last_ip"], "enrolled_at": r["enrolled_at"],
            })
        return out

    def overview(self) -> dict:
        nodes = self.nodes()
        online = [n for n in nodes if n["state"] in ("online", "drained", "paused")]
        computing = [n for n in online if n["state"] == "online" and (not n["is_master_host"] or n["allow_compute"])]
        installed = sum((n["facts"].get("memory_total_mib") or 0) for n in nodes if n["state"] != "revoked")
        counts = {r["status"]: r["n"] for r in self.db.all(
            "SELECT status, COUNT(*) n FROM jobs WHERE parent_id IS NULL GROUP BY status")}
        return {
            "nodes_total": len([n for n in nodes if n["state"] != "revoked"]),
            "nodes_online": len(online),
            "installed_memory_mib": installed,
            "schedulable_memory_mib": sum(n["memory_mib"] - n["reserved_memory_mib"] for n in computing),
            "schedulable_cpu_slots": sum(n["cpu_slots"] - n["reserved_cpu"] for n in computing),
            "cpu_threads_online": sum((n["facts"].get("cpu_logical") or 0) for n in online),
            "jobs": counts,
            "artifact_store_available": self.store.available(),
            "note": "A single process runs within one node's RAM; `ovcm run ... --shards N` splits divisible work "
                    "(e.g. a test suite) across nodes so their memory is used together.",
        }

    def offload(self, recent: int = 30) -> dict:
        """What has been offloaded to each worker: live work, totals, recent history."""
        now = time.time()
        day = now - 86400
        names = {r["id"]: r for r in self.db.all("SELECT id, name, status, is_master_host FROM nodes")}

        def display(node_id: str) -> str:
            r = names.get(node_id)
            return r["name"].split("~removed~")[0] + (" (removed)" if r and r["status"] == "removed" else "") if r else node_id

        totals = self.db.all(
            "SELECT node_id, COUNT(*) attempts, "
            "SUM(status='succeeded') succeeded, SUM(status='failed') failed, SUM(status='lost') lost, "
            "SUM(status='cancelled') cancelled, SUM(status IN ('leased','running')) active, "
            "SUM(CASE WHEN status='succeeded' THEN finished_at - started_at ELSE 0 END) busy_s, "
            "SUM(CASE WHEN status='succeeded' AND finished_at >= ? THEN finished_at - started_at ELSE 0 END) busy_24h_s, "
            "SUM(CASE WHEN status='succeeded' AND finished_at >= ? THEN 1 ELSE 0 END) succeeded_24h, "
            "MAX(COALESCE(finished_at, started_at, created_at)) last_activity "
            "FROM attempts GROUP BY node_id", (day, day))
        per_node = []
        for t in totals:
            row = dict(t)
            row["node"] = display(t["node_id"])
            row["is_master_host"] = bool((names.get(t["node_id"]) or {}).get("is_master_host"))
            for k in ("busy_s", "busy_24h_s"):
                row[k] = round(row[k] or 0.0, 2)
            per_node.append(row)
        per_node.sort(key=lambda r: (-r["busy_s"], r["node"]))
        running = self.db.all(
            "SELECT a.id attempt_id, a.job_id, a.node_id, a.status, a.number, a.cpu_slots, a.memory_mib, "
            "a.created_at, a.started_at, j.handler, j.parent_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
            "WHERE a.status IN ('leased','running') ORDER BY a.created_at")
        for r in running:
            r["node"] = display(r["node_id"])
            r["elapsed_s"] = round(now - (r["started_at"] or r["created_at"]), 1)
        history = self.db.all(
            "SELECT a.id attempt_id, a.job_id, a.node_id, a.status, a.number, a.started_at, a.finished_at, a.error, "
            "j.handler, j.parent_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
            "WHERE a.status NOT IN ('leased','running') ORDER BY COALESCE(a.finished_at, a.created_at) DESC LIMIT ?",
            (max(1, min(recent, 200)),))
        for r in history:
            r["node"] = display(r["node_id"])
            r["duration_s"] = round(r["finished_at"] - r["started_at"], 2) if r["finished_at"] and r["started_at"] else None
        offloaded = sum(r["busy_s"] for r in per_node if not r["is_master_host"])
        return {
            "generated_at": now,
            "offloaded_busy_s": round(offloaded, 2),
            "offloaded_busy_24h_s": round(sum(r["busy_24h_s"] for r in per_node if not r["is_master_host"]), 2),
            "per_node": per_node, "running": running, "recent": history,
            "note": "busy time = wall time of succeeded attempts on that worker (compute the master did not do); "
                    "it is not a measured speed-up of the master.",
        }

    def jobs(self, status: str | None, limit: int, before: float | None, parent: str | None) -> list[dict]:
        limit = max(1, min(limit, 500))
        sql = ("SELECT id, parent_id, item_index, handler, status, attempts, max_attempts, scheduler_note, error, "
               "created_at, updated_at, finished_at, json_extract(manifest, '$.resources.memory_mib') memory_mib, "
               "json_extract(manifest, '$.policy.start_within_s') start_within_s, "
               "json_extract(manifest, '$.parameters.project') project FROM jobs WHERE 1=1")
        args: list[Any] = []
        if parent:
            sql += " AND parent_id=?"
            args.append(parent)
        else:
            sql += " AND parent_id IS NULL"
        if status:
            sql += " AND status=?"
            args.append(status)
        if before:
            sql += " AND created_at < ?"
            args.append(before)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        return self.db.all(sql, tuple(args))

    def sizing_report(self) -> list[dict]:
        """What each registered project's steps reserve now, per kind of run (learned or configured)."""
        from ..projects import Project

        out = []
        for name, raw in self.projects().items():
            pr = Project.model_validate(raw)
            got = sizing.peaks(self.db, pr.model_dump())
            for st in pr.steps:
                configured = st.memory_mib or pr.memory_mib
                for b in ("full", "shard", "files<=5", "files<=40", "files>40", "folder"):
                    xs = got.get((st.name, b), [])
                    if not xs and b != "full":
                        continue
                    mib, why = sizing.step_mib(self.db, pr, st, [], configured) if b == "full" and not xs else (None, None)
                    if xs:
                        extra = {"shard": ["--shard=1/2"], "files<=5": ["a.x"], "files<=40": ["a.x"] * 6,
                                 "files>40": ["a.x"] * 41, "folder": ["src"]}.get(b, [])
                        mib, why = sizing.step_mib(self.db, pr, st, extra, configured)
                    out.append({"project": name, "step": st.name, "kind": b, "runs": len(xs),
                                "p90_mib": round(sorted(xs)[max(0, -(-9 * len(xs) // 10) - 1)]) if xs else None,
                                "max_mib": round(max(xs)) if xs else None, "reserve_mib": mib,
                                "learned": len(xs) >= sizing.MIN_SAMPLES, "configured_mib": configured})
        return out

    def job(self, job_id: str) -> dict:
        job = self.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if job is None:
            raise ServiceError(404, "no such job")
        job["manifest"] = json.loads(job["manifest"])
        job["result"] = json.loads(job["result"]) if job["result"] else None
        attempts = self.db.all(
            "SELECT a.id, a.number, a.status, a.node_id, n.name node, a.rationale, a.result, a.error, a.metrics, "
            "a.created_at, a.started_at, a.finished_at FROM attempts a JOIN nodes n ON n.id=a.node_id "
            "WHERE a.job_id=? ORDER BY a.number", (job_id,))
        for a in attempts:
            for k in ("rationale", "result", "metrics"):
                a[k] = json.loads(a[k]) if a[k] else None
            a["artifacts"] = self.db.all("SELECT path, sha256, size FROM artifacts WHERE attempt_id=? ORDER BY path", (a["id"],))
        job["attempts_detail"] = attempts
        if job["handler"] == "batch.map":
            job["children"] = self.db.all(
                "SELECT status, COUNT(*) n FROM jobs WHERE parent_id=? GROUP BY status", (job_id,))
        return job

    def audit_log(self, limit: int) -> list[dict]:
        rows = self.db.all("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (max(1, min(limit, 1000)),))
        for r in rows:
            r["detail"] = json.loads(r["detail"]) if r["detail"] else None
        return rows
