"""Disk pool, master side: one store made of the free space of several machines.

A file put into the pool is split into 8 MiB chunks. Each chunk is encrypted on the
master (AES-256-GCM, key in the master's secrets) and named by the SHA-256 of the
encrypted bytes, so workers and the exFAT drive only ever hold ciphertext, and any
copy can be checked without the key.

Each chunk is kept on ``replicas`` different *holders* (default 2):

* ``master`` - a folder on the master machine (e.g. a folder on an external drive),
  available only while that drive is present;
* every worker that runs 0.5.0+ and has not turned the pool off (``ovcm pool off``).

Workers never listen on a port. The master hands them tasks over the same outbound
HTTPS connection they already use (a long poll): *store* a chunk (fetch it from the
master), *send* one back (for a read or a re-copy), or *delete* one. A background pass
(``tick``) keeps every chunk at the target number of copies: it places missing
copies, moves data off holders that are over quota or disabled (copy elsewhere
first, then delete), and forgets copies on removed workers.

What this is not: a live drive. Reads and writes go over Wi-Fi through the master,
and the master's ledger is the only index of what is where.
"""

from __future__ import annotations

import collections
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Callable, Iterator

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..security import new_token, write_private
from .db import Database, audit
from .service import ServiceError

log = logging.getLogger("ovcm.pool")

MIB = 1024 * 1024
CHUNK_BYTES = 8 * MIB
MAX_BLOB = CHUNK_BYTES + 64
MASTER = "master"
AAD = b"ovcm-pool-v1:"
DISK_FLOOR_MIB = 10 * 1024            # never fill a disk below this much free space
PENDING_TIMEOUT_S = 15 * 60           # a copy that was never confirmed is planned again
HANDOUT_RETRY_S = 5 * 60              # a task handed out but not reported is handed out again
MAX_PENDING_PER_HOLDER = 8            # chunks in flight per worker
MAX_MASTER_COPIES_PER_TICK = 32
ABANDONED_UPLOAD_S = 3600
CACHE_TTL_S = 30 * 60
FAILURE_BACKOFF_S = 120
SEND_WAIT_S = 45                      # per holder, when reading a chunk back from a worker
READ_TIMEOUT_S = 240
PREFETCH = 4
MASTER_INVENTORY_EVERY_S = 30 * 60    # check the master's own pool folder against the ledger
ORPHAN_MIN_AGE_S = 3600               # never delete an unlisted chunk file younger than this
PATH_RE = re.compile(r"^[^\x00-\x1f\\:*?\"<>|]+$")


def _cpath(root: Path, cid: str) -> Path:
    return root / cid[:2] / cid


def valid_chunk_id(cid: str) -> bool:
    return len(cid) == 64 and all(c in "0123456789abcdef" for c in cid)


def normalise_path(path: str) -> str:
    p = path.replace("\\", "/").strip().strip("/")
    parts = p.split("/")
    if not p or len(p) > 512 or any(s in ("", ".", "..") for s in parts) or not PATH_RE.match(p):
        raise ServiceError(400, f"invalid pool path {path!r} (use folder/name, no '..', no special characters)")
    return p


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + new_token(4) + ".part")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class PoolService:
    def __init__(self, db: Database, data_root: Path, key_path: Path, settings: Callable[[], dict],
                 heartbeat_timeout_s: float):
        self.db = db
        self.root = data_root / "pool"
        self.staging = self.root / "staging"   # chunks waiting for their first copies (master drive absent)
        self.cache = self.root / "cache"       # chunks read back from workers
        self.settings = settings
        self.heartbeat_timeout_s = heartbeat_timeout_s
        if not key_path.exists():
            write_private(key_path, AESGCM.generate_key(bit_length=256).hex())
        self._aead = AESGCM(bytes.fromhex(key_path.read_text(encoding="ascii").strip()))
        self._cv = threading.Condition()
        self._queue: dict[str, dict[tuple[str, str], dict]] = collections.defaultdict(dict)
        self._handed: dict[tuple[str, str, str], float] = {}
        self._wanted: dict[str, set[str]] = collections.defaultdict(set)
        self._reading: collections.Counter = collections.Counter()
        self._fail_until: dict[str, float] = {}
        self._closing = False
        self._last_cache_sweep = 0.0
        self._last_master_inventory = 0.0
        self._master_was_available = False
        self._master_ok: tuple[float, bool] = (0.0, False)

    # ------------------------------------------------------------ settings and holders

    def _cfg(self) -> dict:
        s = {"pool_dir": None, "replicas": 2, "staging_mib": 2048,
             "worker_quota_mib": 20 * 1024, "master_quota_mib": 100 * 1024}
        s.update({k: v for k, v in (self.settings() or {}).items() if v is not None})
        return s

    @property
    def replicas(self) -> int:
        return max(1, int(self._cfg()["replicas"]))

    def master_root(self) -> Path | None:
        d = self._cfg()["pool_dir"]
        return Path(d) / "chunks" if d else None

    def master_available(self, fresh: bool = False) -> bool:
        """The master's pool folder exists and is the one this pool created (not another drive on D:)."""
        t, ok = self._master_ok
        if not fresh and time.monotonic() - t < 2.0:
            return ok
        ok = False
        root = self.master_root()
        if root is not None:
            marker = root.parent / "ovcm-pool.json"
            pool_id_file = self.root / "pool_id"
            try:
                self.root.mkdir(parents=True, exist_ok=True)
                if not pool_id_file.exists():
                    pool_id_file.write_text(new_token(12), encoding="ascii")
                pool_id = pool_id_file.read_text(encoding="ascii").strip()
                if marker.exists():
                    ok = json.loads(marker.read_text(encoding="utf-8")).get("pool_id") == pool_id
                    if not ok:
                        log.warning("%s belongs to a different pool; not using it", marker)
                elif not root.exists() or not any(root.iterdir()):
                    root.mkdir(parents=True, exist_ok=True)
                    marker.write_text(json.dumps({"pool_id": pool_id, "note": "OVCM disk pool: encrypted chunks. "
                                                  "Do not edit; remove with `ovcm pool` on the master."}),
                                      encoding="utf-8")
                    ok = True
            except OSError:
                ok = False  # drive unplugged or not writable
        self._master_ok = (time.monotonic(), ok)
        return ok

    def _ensure_holders(self, c, now: float) -> None:
        cfg = self._cfg()
        if cfg["pool_dir"]:
            c.execute("INSERT OR IGNORE INTO pool_holders VALUES (?,?,1,?)", (MASTER, int(cfg["master_quota_mib"]), now))
        for r in c.execute("SELECT id FROM nodes WHERE pool IS NOT NULL AND status='active' AND is_master_host=0 "
                           "AND id NOT IN (SELECT holder FROM pool_holders)").fetchall():
            c.execute("INSERT INTO pool_holders VALUES (?,?,1,?)", (r["id"], int(cfg["worker_quota_mib"]), now))

    def _holders(self, c, now: float) -> dict[str, dict]:
        """Every holder with its quota, usage, free disk and whether it can take or serve data now."""
        self._ensure_holders(c, now)
        used = collections.defaultdict(int)
        pending = collections.defaultdict(int)
        for r in c.execute("SELECT r.holder, r.state, SUM(k.size) b FROM pool_replicas r "
                           "JOIN pool_chunks k ON k.id=r.chunk_id GROUP BY r.holder, r.state"):
            (pending if r["state"] == "pending" else used)[r["holder"]] += r["b"] or 0
        nodes = {r["id"]: dict(r) for r in c.execute("SELECT id, name, status, last_heartbeat, pool, is_master_host FROM nodes")}
        out = {}
        for h in c.execute("SELECT * FROM pool_holders"):
            hid = h["holder"]
            info = {"holder": hid, "quota_bytes": h["quota_mib"] * MIB, "enabled": bool(h["enabled"]),
                    "used_bytes": used[hid], "pending_bytes": pending[hid]}
            if hid == MASTER:
                root = self.master_root()
                online = root is not None and self.master_available()
                free = shutil.disk_usage(root).free if online else 0
                info.update(name="master", kind="master", gone=root is None, online=online, accepts=online,
                            disk_free_bytes=free, location=str(root.parent) if root else None)
            else:
                n = nodes.get(hid)
                gone = n is None or n["status"] != "active" or bool(n["is_master_host"])
                p = json.loads(n["pool"]) if n and n["pool"] else {}
                fresh = bool(n and n["last_heartbeat"] and now - n["last_heartbeat"] <= self.heartbeat_timeout_s)
                online = not gone and fresh
                free = int(p.get("free_mib") or 0) * MIB
                info.update(name=n["name"].split("~removed~")[0] if n else hid, kind="worker", gone=gone,
                            online=online, accepts=online and bool(p.get("enabled")), disk_free_bytes=free,
                            location=p.get("dir"), worker_used_bytes=p.get("used_bytes"))
            info["room_bytes"] = max(0, min(info["quota_bytes"] - info["used_bytes"] - info["pending_bytes"],
                                            info["disk_free_bytes"] - DISK_FLOOR_MIB * MIB))
            # Draining: disabled, pool turned off on the worker, or over its (lowered) quota.
            info["draining"] = (not info["enabled"]) or (info["kind"] == "worker" and online and not info["accepts"]) \
                or info["used_bytes"] > info["quota_bytes"]
            out[hid] = info
        return out

    def set_holder(self, holder: str, quota_mib: int | None, enabled: bool | None, actor: str = "admin") -> dict:
        now = time.time()
        with self.db.tx() as c:
            self._ensure_holders(c, now)
            if holder != MASTER:
                r = c.execute("SELECT id FROM nodes WHERE (id=? OR name=?) AND status='active'", (holder, holder)).fetchone()
                if r is None:
                    raise ServiceError(404, f"no active worker {holder!r}")
                holder = r["id"]
            row = c.execute("SELECT * FROM pool_holders WHERE holder=?", (holder,)).fetchone()
            if row is None:
                raise ServiceError(404, "that machine is not a pool holder yet (master: set a pool folder with "
                                        "`ovcm pool dir <drive>:\\ovcm-pool`; worker: needs OVCM 0.5.0+ and `ovcm pool on`)")
            if quota_mib is not None and not 0 <= int(quota_mib) <= 64 * 1024 * 1024:
                raise ServiceError(400, "quota must be between 0 and 64 TiB")
            q = int(quota_mib) if quota_mib is not None else row["quota_mib"]
            e = int(bool(enabled)) if enabled is not None else row["enabled"]
            c.execute("UPDATE pool_holders SET quota_mib=?, enabled=?, updated_at=? WHERE holder=?", (q, e, now, holder))
            audit(c, actor, "pool.holder_changed", holder, quota_mib=q, enabled=bool(e))
        return {"holder": holder, "quota_mib": q, "enabled": bool(e)}

    # ------------------------------------------------------------ crypto and local copies

    def _encrypt(self, file_id: str, idx: int, plain: bytes) -> bytes:
        nonce = os.urandom(12)
        return nonce + self._aead.encrypt(nonce, plain, AAD + f"{file_id}:{idx}".encode())

    def _decrypt(self, file_id: str, idx: int, blob: bytes) -> bytes:
        return self._aead.decrypt(blob[:12], blob[12:], AAD + f"{file_id}:{idx}".encode())

    def _local(self, cid: str) -> Path | None:
        roots = [self.staging, self.cache]
        if self.master_available():
            roots.insert(0, self.master_root())
        for root in roots:
            p = _cpath(root, cid)
            if p.is_file():
                return p
        return None

    def _checked_local(self, cid: str) -> Path | None:
        """A local copy whose bytes still hash to the chunk id; a corrupt one is removed."""
        p = self._local(cid)
        if p is None:
            return None
        if hashlib.sha256(p.read_bytes()).hexdigest() == cid:
            return p
        log.error("pool chunk %s is corrupt at %s; discarding that copy", cid, p)
        p.unlink(missing_ok=True)
        root = self.master_root()
        if root is not None and p == _cpath(root, cid):
            with self.db.tx() as c:
                c.execute("DELETE FROM pool_replicas WHERE chunk_id=? AND holder=?", (cid, MASTER))
                audit(c, "master", "pool.copy_corrupt", cid, holder=MASTER)
        return self._checked_local(cid)

    # ------------------------------------------------------------ writing

    def begin(self, path: str, expected_size: int, overwrite: bool, actor: str = "admin") -> str:
        path = normalise_path(path)
        now = time.time()
        if not self.master_available(fresh=True):
            cap = int(self._cfg()["staging_mib"]) * MIB
            if self._dir_bytes(self.staging) + expected_size > cap:
                raise ServiceError(507, "the master's pool folder is not available (drive unplugged?) and the "
                                        f"{cap // MIB} MiB holding area on this PC is full; plug the drive in or wait "
                                        "until workers have taken their copies")
        with self.db.tx() as c:
            holders = self._holders(c, now)
            if not holders:
                raise ServiceError(409, "the pool has no storage yet: set the master's pool folder "
                                        "(`ovcm pool dir <drive>:\\ovcm-pool`) or connect a 0.5.0 worker")
            if not overwrite and c.execute("SELECT 1 FROM pool_files WHERE path=? AND status='ready'", (path,)).fetchone():
                raise ServiceError(409, f"{path} already exists in the pool (use --overwrite)")
            fid = "f_" + new_token(9)
            c.execute("INSERT INTO pool_files (id, path, status, created_at, updated_at) VALUES (?,?,?,?,?)",
                      (fid, path, "writing", now, now))
        return fid

    def add_chunk(self, file_id: str, idx: int, plain: bytes) -> None:
        blob = self._encrypt(file_id, idx, plain)
        cid = hashlib.sha256(blob).hexdigest()
        now = time.time()
        on_master = False
        if self.master_available():
            with self.db.tx() as c:
                h = self._holders(c, now).get(MASTER)
            on_master = bool(h and h["enabled"] and not h["draining"] and h["room_bytes"] >= len(blob))
        if on_master:
            _write_atomic(_cpath(self.master_root(), cid), blob)
        else:
            cap = int(self._cfg()["staging_mib"]) * MIB
            if self._dir_bytes(self.staging) + len(blob) > cap:
                raise ServiceError(507, f"the {cap // MIB} MiB holding area on the master is full")
            _write_atomic(_cpath(self.staging, cid), blob)
        with self.db.tx() as c:
            c.execute("INSERT INTO pool_chunks VALUES (?,?,?,?,?,?)", (cid, file_id, idx, len(blob), len(plain), now))
            if on_master:
                c.execute("INSERT INTO pool_replicas VALUES (?,?,?,?)", (cid, MASTER, "stored", now))

    def finish(self, file_id: str, size: int, sha256: str, chunks: int, actor: str = "admin") -> dict:
        now = time.time()
        with self.db.tx() as c:
            f = c.execute("SELECT * FROM pool_files WHERE id=?", (file_id,)).fetchone()
            got = [r["idx"] for r in c.execute("SELECT idx FROM pool_chunks WHERE file_id=? ORDER BY idx", (file_id,))]
            if f is None or f["status"] != "writing" or got != list(range(chunks)):
                raise ServiceError(500, "upload is incomplete")
            replaced = c.execute("SELECT id FROM pool_files WHERE path=? AND status='ready'", (f["path"],)).fetchone()
            if replaced:
                c.execute("UPDATE pool_files SET status='deleting', updated_at=? WHERE id=?", (now, replaced["id"]))
            c.execute("UPDATE pool_files SET status='ready', size=?, sha256=?, chunks=?, updated_at=? WHERE id=?",
                      (size, sha256, chunks, now, file_id))
            audit(c, actor, "pool.file_written", f["path"], size=size, chunks=chunks, replaced=bool(replaced))
        self.kick()
        return self.file_info(f["path"])

    def abort(self, file_id: str) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE pool_files SET status='deleting', updated_at=? WHERE id=? AND status='writing'",
                      (time.time(), file_id))
        self.kick()

    def delete(self, path: str, actor: str = "admin") -> dict:
        path = normalise_path(path)
        now = time.time()
        with self.db.tx() as c:
            rows = c.execute("SELECT id FROM pool_files WHERE status='ready' AND (path=? OR path LIKE ? ESCAPE '\\')",
                             (path, _like_prefix(path))).fetchall()
            if not rows:
                raise ServiceError(404, f"{path} is not in the pool")
            for r in rows:
                c.execute("UPDATE pool_files SET status='deleting', updated_at=? WHERE id=?", (now, r["id"]))
            audit(c, actor, "pool.deleted", path, files=len(rows))
        self.kick()
        return {"deleted": len(rows)}

    # ------------------------------------------------------------ reading

    def open_file(self, path: str) -> tuple[dict, list[dict]]:
        path = normalise_path(path)
        f = self.db.one("SELECT * FROM pool_files WHERE path=? AND status='ready'", (path,))
        if f is None:
            raise ServiceError(404, f"{path} is not in the pool")
        chunks = self.db.all("SELECT * FROM pool_chunks WHERE file_id=? ORDER BY idx", (f["id"],))
        with self.db.tx() as c:
            holders = self._holders(c, time.time())
            reps = collections.defaultdict(list)
            for r in c.execute("SELECT r.chunk_id, r.holder FROM pool_replicas r JOIN pool_chunks k ON k.id=r.chunk_id "
                               "WHERE k.file_id=? AND r.state IN ('stored','deleting')", (f["id"],)):
                reps[r["chunk_id"]].append(r["holder"])
        missing = set()
        for ch in chunks:
            if self._local(ch["id"]):
                continue
            serving = [h for h in reps[ch["id"]] if holders.get(h, {}).get("online")]
            if not serving:
                missing.update(holders[h]["name"] if h in holders else h for h in reps[ch["id"]])
                if not reps[ch["id"]]:
                    raise ServiceError(410, f"{path}: chunk {ch['idx']} has no copy left anywhere")
        if missing:
            raise ServiceError(503, f"{path} needs data held only by machines that are offline right now: "
                                    f"{', '.join(sorted(missing))}. Turn one of them on and retry.")
        return f, chunks

    def iter_file(self, f: dict, chunks: list[dict]) -> Iterator[bytes]:
        for ch in chunks:
            self._reading[ch["id"]] += 1
        try:
            for i, ch in enumerate(chunks):
                for nxt in chunks[i:i + PREFETCH]:
                    if self._local(nxt["id"]) is None:
                        self._request_send(nxt["id"], exclude=set())
                p = self._wait_local(ch["id"])
                yield self._decrypt(f["id"], ch["idx"], p.read_bytes())
        finally:
            for ch in chunks:
                self._reading[ch["id"]] -= 1
                if self._reading[ch["id"]] <= 0:
                    del self._reading[ch["id"]]

    def _sources(self, cid: str) -> list[str]:
        with self.db.tx() as c:
            holders = self._holders(c, time.time())
            reps = [r["holder"] for r in c.execute(
                "SELECT holder FROM pool_replicas WHERE chunk_id=? AND state IN ('stored','deleting') AND holder != ?",
                (cid, MASTER))]
        return sorted((h for h in reps if holders.get(h, {}).get("online")),
                      key=lambda h: -holders[h]["room_bytes"])

    def _request_send(self, cid: str, exclude: set[str]) -> str | None:
        with self._cv:
            asked = self._wanted.get(cid) or set()
        live = [h for h in asked if h not in exclude]
        if live:
            return live[0]
        for h in self._sources(cid):
            if h not in exclude:
                with self._cv:
                    self._wanted[cid].add(h)
                self._enqueue(h, "send", cid, force=True)
                return h
        return None

    def _wait_local(self, cid: str) -> Path:
        deadline = time.monotonic() + READ_TIMEOUT_S
        tried: set[str] = set()
        holder, since = None, time.monotonic()
        while True:
            p = self._checked_local(cid)
            if p is not None:
                return p
            if self._closing or time.monotonic() > deadline:
                raise ServiceError(504, f"chunk {cid[:12]} could not be read back in time")
            if holder is None or time.monotonic() - since > SEND_WAIT_S:
                if holder:
                    tried.add(holder)
                holder, since = self._request_send(cid, tried), time.monotonic()
                if holder is None:
                    raise ServiceError(503, f"chunk {cid[:12]}: no online machine holds a copy")
            with self._cv:
                self._cv.wait(0.5)

    # ------------------------------------------------------------ worker tasks

    def _enqueue(self, holder: str, op: str, cid: str, size: int = 0, force: bool = False) -> None:
        with self._cv:
            handed = self._handed.get((holder, op, cid))
            if not force and handed and time.time() - handed < HANDOUT_RETRY_S:
                return
            if (op, cid) not in self._queue[holder]:
                self._queue[holder][(op, cid)] = {"op": op, "chunk": cid, "size": size}
                self._cv.notify_all()

    def take_tasks(self, node: dict, wait_s: float = 15.0, limit: int = 16) -> list[dict]:
        hid = node["id"]
        deadline = time.monotonic() + wait_s
        with self._cv:
            while not self._queue[hid] and not self._closing:
                left = deadline - time.monotonic()
                if left <= 0:
                    return []
                self._cv.wait(min(left, 1.0))
            tasks = []
            q = self._queue[hid]
            for key in list(q)[:limit]:
                tasks.append(q.pop(key))
                self._handed[(hid, key[0], key[1])] = time.time()
            return tasks

    def kick(self) -> None:
        with self._cv:
            self._cv.notify_all()

    def close(self) -> None:
        self._closing = True
        self.kick()

    def serve_chunk(self, node: dict, cid: str) -> Path:
        """A chunk for a worker that was asked to store it."""
        if not valid_chunk_id(cid) or self.db.one(
                "SELECT 1 FROM pool_replicas WHERE chunk_id=? AND holder=? AND state='pending'", (cid, node["id"])) is None:
            raise ServiceError(404, "no such chunk for this node")
        p = self._checked_local(cid)
        if p is None:
            raise ServiceError(404, "chunk not on the master right now")
        return p

    def receive_chunk(self, node: dict, cid: str, data: bytes) -> None:
        """A chunk a worker was asked to send back."""
        with self._cv:
            asked = node["id"] in self._wanted.get(cid, ())
        if not valid_chunk_id(cid) or not asked:
            raise ServiceError(404, "that chunk was not requested from this node")
        if hashlib.sha256(data).hexdigest() != cid:
            with self.db.tx() as c:
                c.execute("DELETE FROM pool_replicas WHERE chunk_id=? AND holder=?", (cid, node["id"]))
                audit(c, f"node:{node['id']}", "pool.copy_corrupt", cid, holder=node["id"])
            with self._cv:
                self._wanted[cid].discard(node["id"])
            raise ServiceError(422, "chunk failed its SHA-256 check; that copy is dropped")
        _write_atomic(_cpath(self.cache, cid), data)
        with self._cv:
            self._wanted.pop(cid, None)
            self._handed.pop((node["id"], "send", cid), None)
            self._cv.notify_all()

    def report(self, node: dict, body: dict) -> dict:
        hid = node["id"]
        now = time.time()
        orphans = []
        with self.db.tx() as c:
            for cid in body.get("stored") or []:
                row = c.execute("SELECT state FROM pool_replicas WHERE chunk_id=? AND holder=?", (cid, hid)).fetchone()
                if row and row["state"] == "pending":
                    c.execute("UPDATE pool_replicas SET state='stored', updated_at=? WHERE chunk_id=? AND holder=?",
                              (now, cid, hid))
                elif row is None:
                    orphans.append(cid)
                self._handed.pop((hid, "store", cid), None)
            for cid in body.get("deleted") or []:
                c.execute("DELETE FROM pool_replicas WHERE chunk_id=? AND holder=?", (cid, hid))
                self._handed.pop((hid, "delete", cid), None)
            for item in body.get("failed") or []:
                cid, op = item.get("chunk"), item.get("op")
                if op == "store":
                    c.execute("DELETE FROM pool_replicas WHERE chunk_id=? AND holder=? AND state='pending'", (cid, hid))
                    self._fail_until[hid] = now + FAILURE_BACKOFF_S
                elif op == "send":
                    with self._cv:
                        self._wanted.get(cid, set()).discard(hid)
                    if item.get("missing"):
                        c.execute("DELETE FROM pool_replicas WHERE chunk_id=? AND holder=?", (cid, hid))
                self._handed.pop((hid, op, cid), None)
                audit(c, f"node:{hid}", "pool.task_failed", cid, op=op, error=str(item.get("error"))[:300])
        for cid in orphans:
            self._enqueue(hid, "delete", cid, force=True)
        self.kick()
        return {"ok": True}

    def inventory(self, node: dict, ids: list[str]) -> dict:
        """Reconcile what a worker really holds with the ledger (at agent start and periodically)."""
        hid = node["id"]
        have = {i for i in ids if valid_chunk_id(i)}
        now = time.time()
        lost, adopted, orphans = 0, 0, []
        with self.db.tx() as c:
            rows = {r["chunk_id"]: r["state"] for r in c.execute(
                "SELECT chunk_id, state FROM pool_replicas WHERE holder=?", (hid,))}
            for cid, state in rows.items():
                if cid not in have and state in ("stored", "deleting"):
                    c.execute("DELETE FROM pool_replicas WHERE chunk_id=? AND holder=?", (cid, hid))
                    lost += state == "stored"
                elif cid in have and state == "pending":
                    c.execute("UPDATE pool_replicas SET state='stored', updated_at=? WHERE chunk_id=? AND holder=?",
                              (now, cid, hid))
            for cid in have - set(rows):
                ok = c.execute("SELECT 1 FROM pool_chunks k JOIN pool_files f ON f.id=k.file_id "
                               "WHERE k.id=? AND f.status IN ('ready','writing')", (cid,)).fetchone()
                if ok:
                    c.execute("INSERT INTO pool_replicas VALUES (?,?,?,?)", (cid, hid, "stored", now))
                    adopted += 1
                else:
                    orphans.append(cid)
            if lost or adopted or orphans:
                audit(c, f"node:{hid}", "pool.inventory", hid, lost=lost, adopted=adopted, orphans=len(orphans))
        for cid in orphans:
            self._enqueue(hid, "delete", cid, force=True)
        self.kick()
        return {"lost": lost, "adopted": adopted, "orphans": len(orphans)}

    # ------------------------------------------------------------ the background pass

    def master_inventory(self) -> dict:
        """Reconcile the master's pool folder with the ledger, as workers do with theirs.

        A chunk file deleted or damaged on the drive behind OVCM's back is forgotten (and
        copied again by the next pass); a file the ledger does not know is adopted if it
        belongs to a live pool file, else deleted once it is old enough not to be an upload
        in progress. Runs when the folder becomes available and every 30 minutes.
        """
        root = self.master_root()
        if root is None or not self.master_available(fresh=True):
            return {}
        have: dict[str, Path] = {}
        try:
            for d in root.iterdir():
                if d.is_dir():
                    for f in d.iterdir():
                        if valid_chunk_id(f.name):
                            have[f.name] = f
        except OSError as e:
            log.warning("could not list the master's pool folder %s: %s", root, e)
            return {}
        now = time.time()
        lost, adopted, orphans = 0, 0, []
        with self.db.tx() as c:
            rows = {r["chunk_id"]: r["state"] for r in c.execute(
                "SELECT chunk_id, state FROM pool_replicas WHERE holder=?", (MASTER,))}
            for cid, state in rows.items():
                if cid not in have and state in ("stored", "deleting") and not _cpath(root, cid).is_file():
                    c.execute("DELETE FROM pool_replicas WHERE chunk_id=? AND holder=?", (cid, MASTER))
                    lost += state == "stored"
            for cid in set(have) - set(rows):
                ok = c.execute("SELECT 1 FROM pool_chunks k JOIN pool_files f ON f.id=k.file_id "
                               "WHERE k.id=? AND f.status IN ('ready','writing')", (cid,)).fetchone()
                if ok:
                    c.execute("INSERT INTO pool_replicas VALUES (?,?,?,?)", (cid, MASTER, "stored", now))
                    adopted += 1
                else:
                    orphans.append(cid)
            if lost or adopted or orphans:
                audit(c, "master", "pool.inventory", MASTER, lost=lost, adopted=adopted, orphans=len(orphans))
        removed = 0
        for cid in orphans:
            f = have[cid]
            try:
                if now - f.stat().st_mtime > ORPHAN_MIN_AGE_S:
                    f.unlink()
                    removed += 1
            except OSError:
                pass
        if lost or adopted or removed:
            log.info("master pool folder reconciled: %d missing, %d adopted, %d stray removed", lost, adopted, removed)
        return {"lost": lost, "adopted": adopted, "orphans": removed}

    def tick(self) -> dict:
        """One pass: forget dead copies, place missing ones, drain, delete, tidy up."""
        now = time.time()
        available = self.master_available()
        if available and (not self._master_was_available
                          or now - self._last_master_inventory > MASTER_INVENTORY_EVERY_S):
            self._last_master_inventory = now
            self.master_inventory()
        self._master_was_available = available
        R = self.replicas
        copies, deletes, stats = [], [], collections.Counter()
        with self.db.tx() as c:
            holders = self._holders(c, now)
            # Copies on removed/revoked workers are gone; unconfirmed ones are planned again.
            for r in c.execute("SELECT chunk_id, holder, state, updated_at FROM pool_replicas").fetchall():
                h = holders.get(r["holder"])
                if h is None or (h["gone"] and r["holder"] != MASTER):
                    c.execute("DELETE FROM pool_replicas WHERE chunk_id=? AND holder=?", (r["chunk_id"], r["holder"]))
                    stats["forgotten"] += 1
                elif r["state"] == "pending" and now - r["updated_at"] > PENDING_TIMEOUT_S:
                    c.execute("DELETE FROM pool_replicas WHERE chunk_id=? AND holder=?", (r["chunk_id"], r["holder"]))
            c.execute("UPDATE pool_files SET status='deleting', updated_at=? WHERE status='writing' AND updated_at < ?",
                      (now, now - ABANDONED_UPLOAD_S))
            c.execute("UPDATE pool_replicas SET state='deleting', updated_at=? WHERE state != 'deleting' AND chunk_id IN "
                      "(SELECT k.id FROM pool_chunks k JOIN pool_files f ON f.id=k.file_id WHERE f.status='deleting')", (now,))
            # Chunks, their copies, and which copies must move because their holder is draining.
            chunks = {r["id"]: {"size": r["size"], "status": r["status"], "reps": {}} for r in c.execute(
                "SELECT k.id, k.size, f.status FROM pool_chunks k JOIN pool_files f ON f.id=k.file_id")}
            for r in c.execute("SELECT chunk_id, holder, state FROM pool_replicas"):
                if r["chunk_id"] in chunks:
                    chunks[r["chunk_id"]]["reps"][r["holder"]] = r["state"]
            to_free = {h: (info["used_bytes"] if not info["enabled"] or (info["kind"] == "worker" and info["online"]
                                                                         and not info["accepts"])
                           else max(0, info["used_bytes"] - info["quota_bytes"]))
                       for h, info in holders.items()}
            draining: set[tuple[str, str]] = set()
            for cid, ch in chunks.items():
                for h, st in ch["reps"].items():
                    if st == "stored" and to_free.get(h, 0) > 0:
                        draining.add((cid, h))
                        to_free[h] -= ch["size"]
            room = {h: i["room_bytes"] for h, i in holders.items()}
            inflight = collections.Counter(h for ch in chunks.values() for h, st in ch["reps"].items() if st == "pending")
            master_budget = MAX_MASTER_COPIES_PER_TICK
            for cid, ch in chunks.items():
                if ch["status"] == "deleting":
                    continue
                live = [h for h, st in ch["reps"].items() if st in ("stored", "pending") and (cid, h) not in draining
                        and not holders[h]["gone"]]
                stored = [h for h, st in ch["reps"].items() if st == "stored" and not holders[h]["gone"]]
                if len(live) < R:
                    stats["under_replicated"] += 1
                    for _ in range(R - len(live)):
                        target = self._pick(holders, room, inflight, ch, now)
                        if target is None:
                            break
                        if target == MASTER:
                            if master_budget <= 0:
                                break
                            master_budget -= 1
                        src = self._local(cid)
                        if src is None:
                            # Only on workers: have one send it back first (no nested ledger transaction here).
                            senders = [h for h, st in ch["reps"].items() if st in ("stored", "deleting")
                                       and h != MASTER and holders[h]["online"]]
                            if senders:
                                with self._cv:
                                    asked = bool(self._wanted.get(cid))
                                    if not asked:
                                        self._wanted[cid].add(senders[0])
                                if not asked:
                                    self._enqueue(senders[0], "send", cid, force=True)
                            else:
                                stats["unavailable"] += 1
                            break
                        c.execute("INSERT OR REPLACE INTO pool_replicas VALUES (?,?,?,?)", (cid, target, "pending", now))
                        ch["reps"][target] = "pending"
                        room[target] -= ch["size"]
                        inflight[target] += 1
                        if target == MASTER:
                            copies.append((cid, src))
                        else:
                            self._enqueue(target, "store", cid, ch["size"])
                elif len([h for h in stored if (cid, h) not in draining]) >= R:
                    for h in stored:
                        if (cid, h) in draining:
                            c.execute("UPDATE pool_replicas SET state='deleting', updated_at=? WHERE chunk_id=? AND holder=?",
                                      (now, cid, h))
                            ch["reps"][h] = "deleting"
                            stats["moved"] += 1
                # Re-hand store tasks lost with a master restart.
                for h, st in ch["reps"].items():
                    if st == "pending" and h != MASTER and holders[h]["online"] and self._local(cid):
                        self._enqueue(h, "store", cid, ch["size"])
            # Deletions.
            for cid, ch in chunks.items():
                for h, st in list(ch["reps"].items()):
                    if st != "deleting":
                        continue
                    if h == MASTER:
                        deletes.append(cid)
                        c.execute("DELETE FROM pool_replicas WHERE chunk_id=? AND holder=?", (cid, h))
                        del ch["reps"][h]
                    elif holders[h]["online"]:
                        self._enqueue(h, "delete", cid)
                if ch["status"] == "deleting" and not ch["reps"]:
                    c.execute("DELETE FROM pool_chunks WHERE id=?", (cid,))
                    for root in (self.staging, self.cache):
                        _cpath(root, cid).unlink(missing_ok=True)
            c.execute("DELETE FROM pool_files WHERE status='deleting' AND id NOT IN (SELECT file_id FROM pool_chunks)")
            # The holding area on the master can let go of chunks that have all their copies.
            if self.staging.is_dir():
                for d in self.staging.iterdir():
                    for p in d.glob("*"):
                        if p.name.endswith(".part"):
                            continue
                        ch = chunks.get(p.name)
                        if ch is None or len([h for h, st in ch["reps"].items() if st == "stored"]) >= R:
                            p.unlink(missing_ok=True)
        root = self.master_root()
        if copies and root is not None and self.master_available():
            done = []
            for cid, src in copies:
                try:
                    data = src.read_bytes()
                    if hashlib.sha256(data).hexdigest() == cid:
                        _write_atomic(_cpath(root, cid), data)
                        done.append(cid)
                except OSError as e:
                    log.warning("could not copy pool chunk %s to %s: %s", cid[:12], root, e)
            with self.db.tx() as c:
                for cid in done:
                    c.execute("UPDATE pool_replicas SET state='stored', updated_at=? WHERE chunk_id=? AND holder=?",
                              (time.time(), cid, MASTER))
        for cid in deletes:
            if root is not None:
                try:
                    _cpath(root, cid).unlink(missing_ok=True)
                except OSError:
                    pass
        self._sweep_cache(now)
        return dict(stats)

    def _pick(self, holders: dict, room: dict, inflight: collections.Counter, ch: dict, now: float) -> str | None:
        best = None
        for h, info in holders.items():
            if h in ch["reps"] or info["gone"] or not info["accepts"] or not info["enabled"] or info["draining"]:
                continue
            if room[h] < ch["size"] or self._fail_until.get(h, 0) > now:
                continue
            if h != MASTER and inflight[h] >= MAX_PENDING_PER_HOLDER:
                continue
            if best is None or room[h] > room[best]:
                best = h
        return best

    def _sweep_cache(self, now: float) -> None:
        if now - self._last_cache_sweep < 60 or not self.cache.is_dir():
            return
        self._last_cache_sweep = now
        pending = {r["chunk_id"] for r in self.db.all("SELECT chunk_id FROM pool_replicas WHERE state='pending'")}
        for d in self.cache.iterdir():
            for p in d.glob("*"):
                try:
                    if now - p.stat().st_mtime > CACHE_TTL_S and p.name not in self._reading and p.name not in pending:
                        p.unlink(missing_ok=True)
                except OSError:
                    pass

    @staticmethod
    def _dir_bytes(d: Path) -> int:
        if not d.is_dir():
            return 0
        return sum(p.stat().st_size for p in d.rglob("*") if p.is_file())

    # ------------------------------------------------------------ status

    def status(self) -> dict:
        now = time.time()
        R = self.replicas
        with self.db.tx() as c:
            holders = self._holders(c, now)
            files = c.execute("SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM pool_files WHERE status='ready'").fetchone()
            health = collections.Counter()
            for r in c.execute(
                    "SELECT k.id, GROUP_CONCAT(CASE WHEN r.state IN ('stored','deleting') THEN r.holder END) hs "
                    "FROM pool_chunks k JOIN pool_files f ON f.id=k.file_id LEFT JOIN pool_replicas r ON r.chunk_id=k.id "
                    "WHERE f.status='ready' GROUP BY k.id"):
                hs = [h for h in (r["hs"] or "").split(",") if h and h in holders and not holders[h]["gone"]]
                staged = _cpath(self.staging, r["id"]).is_file()
                n = len(set(hs)) + (1 if staged and not hs else 0)
                health["replicated" if len(set(hs)) >= R else "under_replicated" if n else "lost"] += 1
                if not any(holders[h]["online"] for h in hs) and not staged:
                    health["offline_now"] += 1
        rows = []
        for h in sorted(holders.values(), key=lambda x: (x["kind"] != "master", x["name"])):
            if h["gone"] and h["holder"] != MASTER:
                continue
            rows.append({k: h.get(k) for k in ("holder", "name", "kind", "online", "accepts", "enabled", "draining",
                                                "quota_bytes", "used_bytes", "pending_bytes", "disk_free_bytes",
                                                "room_bytes", "location")})
        live = [h for h in rows if h["enabled"]]
        return {
            "replicas": R, "chunk_mib": CHUNK_BYTES // MIB, "encryption": "AES-256-GCM (key on the master only)",
            "files": files["n"], "bytes": files["b"],
            "capacity_bytes": sum(h["quota_bytes"] for h in live),
            "used_bytes": sum(h["used_bytes"] for h in rows),
            "usable_bytes": sum(h["quota_bytes"] for h in live) // R,
            "chunks": dict(health), "holders": rows,
            "staging_bytes": self._dir_bytes(self.staging), "staging_cap_bytes": int(self._cfg()["staging_mib"]) * MIB,
            "master_pool_dir": self._cfg()["pool_dir"], "master_pool_available": self.master_available(),
            "note": (f"Each chunk is kept on {R} different machines when that many have room. Data needs one of its "
                     "holders switched on to be read, and travels over Wi-Fi through the master."),
        }

    def files(self, prefix: str | None = None, limit: int = 500) -> list[dict]:
        now = time.time()
        args: tuple = ()
        where = "f.status='ready'"
        if prefix:
            p = normalise_path(prefix)
            where += " AND (f.path=? OR f.path LIKE ? ESCAPE '\\')"
            args = (p, _like_prefix(p))
        with self.db.tx() as c:
            holders = self._holders(c, now)
            rows = c.execute(f"SELECT f.* FROM pool_files f WHERE {where} ORDER BY f.path LIMIT ?", (*args, limit)).fetchall()
            out = []
            for f in rows:
                per_chunk = collections.defaultdict(set)
                for r in c.execute("SELECT k.id, r.holder FROM pool_chunks k LEFT JOIN pool_replicas r ON r.chunk_id=k.id "
                                   "AND r.state IN ('stored','deleting') WHERE k.file_id=?", (f["id"],)):
                    per_chunk[r["id"]]
                    if r["holder"] and r["holder"] in holders and not holders[r["holder"]]["gone"]:
                        per_chunk[r["id"]].add(r["holder"])
                copies = min((len(v) for v in per_chunk.values()), default=0)
                where_held = sorted({holders[h]["name"] for v in per_chunk.values() for h in v})
                readable = all(any(holders[h]["online"] for h in v) or _cpath(self.staging, cid).is_file()
                               for cid, v in per_chunk.items())
                out.append({"path": f["path"], "size": f["size"], "sha256": f["sha256"], "chunks": f["chunks"],
                            "copies": copies, "replicas_target": self.replicas, "held_on": where_held,
                            "readable_now": readable, "updated_at": f["updated_at"]})
        return out

    def file_info(self, path: str) -> dict:
        rows = [f for f in self.files(path) if f["path"] == path]
        if not rows:
            raise ServiceError(404, f"{path} is not in the pool")
        return rows[0]


def _like_prefix(p: str) -> str:
    return p.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"
