"""Disk pool, worker side: a folder of encrypted chunks plus the task loop that fills it.

The worker only ever holds ciphertext it cannot read (the key stays on the master);
every chunk is checked against its SHA-256 name when it arrives and when it is sent
back. The worker refuses to store anything that would leave its disk with less than
``DISK_FLOOR_MIB`` free, whatever quota the master asks for.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import threading
import time
from pathlib import Path

import httpx

log = logging.getLogger("ovcm.pool")

DISK_FLOOR_MIB = 10 * 1024
INVENTORY_EVERY_S = 30 * 60
MAX_BLOB = 8 * 1024 * 1024 + 64


def _valid(cid: str) -> bool:
    return isinstance(cid, str) and len(cid) == 64 and all(c in "0123456789abcdef" for c in cid)


class PoolStore:
    def __init__(self, root: Path):
        self.root = root
        self._used: int | None = None
        self._lock = threading.Lock()

    def path(self, cid: str) -> Path:
        return self.root / cid[:2] / cid

    def inventory(self) -> list[str]:
        out, total = [], 0
        if self.root.is_dir():
            for d in self.root.iterdir():
                if not d.is_dir():
                    continue
                for p in d.iterdir():
                    if p.name.endswith(".part"):
                        p.unlink(missing_ok=True)  # interrupted download
                    elif _valid(p.name):
                        out.append(p.name)
                        total += p.stat().st_size
        with self._lock:
            self._used = total
        return out

    def used_bytes(self) -> int:
        if self._used is None:
            self.inventory()
        return self._used or 0

    def free_mib(self) -> int:
        self.root.mkdir(parents=True, exist_ok=True)
        return shutil.disk_usage(self.root).free // (1024 * 1024)

    def put(self, cid: str, data: bytes) -> None:
        if hashlib.sha256(data).hexdigest() != cid:
            raise ValueError("chunk failed its SHA-256 check")
        if self.free_mib() - len(data) // (1024 * 1024) < DISK_FLOOR_MIB:
            raise OSError(f"disk would drop below {DISK_FLOOR_MIB // 1024} GiB free")
        target = self.path(cid)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(cid + ".part")
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        existed = target.exists()
        os.replace(tmp, target)
        with self._lock:
            if self._used is not None and not existed:
                self._used += len(data)

    def get(self, cid: str) -> bytes | None:
        p = self.path(cid)
        if not p.is_file():
            return None
        data = p.read_bytes()
        if hashlib.sha256(data).hexdigest() != cid:
            log.error("pool chunk %s is corrupt on this disk; deleting it", cid[:12])
            self.delete(cid)
            return None
        return data

    def delete(self, cid: str) -> None:
        p = self.path(cid)
        try:
            size = p.stat().st_size
        except OSError:
            return
        p.unlink(missing_ok=True)
        with self._lock:
            if self._used is not None:
                self._used = max(0, self._used - size)


class PoolWorker:
    """Long-polls the master for pool tasks and carries them out, one at a time."""

    def __init__(self, agent, store: PoolStore):
        self.agent = agent
        self.store = store
        self.last_inventory = 0.0

    def enabled(self) -> bool:
        return bool(self.agent.w.pool_enabled)

    def heartbeat_info(self) -> dict:
        try:
            free = self.store.free_mib()
        except OSError:
            free = 0
        return {"enabled": self.enabled(), "used_bytes": self.store.used_bytes(), "free_mib": free,
                "floor_mib": DISK_FLOOR_MIB, "dir": str(self.store.root)}

    def run(self) -> None:
        a = self.agent
        backoff = 1.0
        while not a.stop.is_set():
            if not a.connected:
                a.stop.wait(1.0)
                continue
            try:
                if time.time() - self.last_inventory > INVENTORY_EVERY_S:
                    ids = self.store.inventory()
                    r = a.client.post("/v1/pool/inventory", json={"chunks": ids}, timeout=120)
                    r.raise_for_status()
                    self.last_inventory = time.time()
                    if any(r.json().get(k) for k in ("lost", "adopted", "orphans")):
                        log.info("pool inventory reconciled: %s", r.json())
                r = a.client.post("/v1/pool/tasks", timeout=httpx.Timeout(40, connect=5))
                if r.status_code == 404:  # master older than 0.5.0
                    a.stop.wait(300)
                    continue
                r.raise_for_status()
                for task in r.json().get("tasks", []):
                    if a.stop.is_set():
                        break
                    self._do(task)
                backoff = 1.0
            except (httpx.HTTPError, OSError, ValueError) as e:
                log.debug("pool loop: %s", e)
                a.stop.wait(backoff)
                backoff = min(backoff * 2, 30)

    def _report(self, **body) -> None:
        self.agent.client.post("/v1/pool/report", json=body, timeout=30).raise_for_status()

    def _do(self, task: dict) -> None:
        op, cid = task.get("op"), task.get("chunk")
        if not _valid(cid):
            return
        c = self.agent.client
        try:
            if op == "store":
                if not self.enabled():
                    raise OSError("pool is turned off on this worker")
                with c.stream("GET", f"/v1/pool/chunks/{cid}", timeout=300) as r:
                    r.raise_for_status()
                    data = bytearray()
                    for part in r.iter_bytes():
                        data += part
                        if len(data) > MAX_BLOB:
                            raise ValueError("chunk too large")
                self.store.put(cid, bytes(data))
                self._report(stored=[cid])
            elif op == "delete":
                self.store.delete(cid)
                self._report(deleted=[cid])
            elif op == "send":
                data = self.store.get(cid)
                if data is None:
                    self._report(failed=[{"op": op, "chunk": cid, "error": "not on this worker", "missing": True}])
                    return
                r = c.put(f"/v1/pool/chunks/{cid}", content=data, timeout=300)
                if r.status_code == 422:
                    self.store.delete(cid)
                r.raise_for_status()
        except (httpx.HTTPError, OSError, ValueError) as e:
            log.warning("pool %s of %s failed: %s", op, cid[:12], e)
            try:
                self._report(failed=[{"op": op, "chunk": cid, "error": str(e)[:300]}])
            except httpx.HTTPError:
                pass
