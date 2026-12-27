"""Disk pool: chunked, encrypted, replicated storage across the master's folder and workers.

Simulated workers on one machine (loopback): this proves the protocol and the
bookkeeping, not Wi-Fi throughput or real multi-machine behaviour.
"""

import hashlib
import os
from pathlib import Path

import pytest

from conftest import wait_for

MIB = 1024 * 1024


@pytest.fixture(autouse=True)
def no_disk_floor(monkeypatch):
    # The real floor (5 GiB free) would make these tests depend on this PC's free space.
    import ovcm.agent.pool_store as ps
    import ovcm.master.pool as mp

    monkeypatch.setattr(ps, "DISK_FLOOR_MIB", 0)
    monkeypatch.setattr(mp, "DISK_FLOOR_MIB", 0)


def set_pool_dir(master, path):
    cfg = master.home.load()
    cfg.master.pool_dir = None if path is None else str(path)
    master.home.save(cfg)


def put(master, path, data, **params):
    r = master.admin.put(f"/admin/v1/pool/files/{path}", content=data, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def get(master, path) -> bytes:
    r = master.admin.get(f"/admin/v1/pool/files/{path}", timeout=120)
    assert r.status_code == 200, r.text
    assert r.headers["x-ovcm-sha256"] == hashlib.sha256(r.content).hexdigest()
    return r.content


def info(master, path) -> dict:
    return next(f for f in master.admin.get("/admin/v1/pool/files").json() if f["path"] == path)


def chunk_files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file() and len(p.name) == 64] if root.exists() else []


def worker_pool(w) -> Path:
    return Path(w.home.load().worker.data_dir) / "pool"


def holder(master, name) -> dict:
    return next(h for h in master.admin.get("/admin/v1/pool").json()["holders"] if h["name"] == name)


def test_put_get_replicate_encrypt_drain_and_delete(master, make_worker, tmp_path):
    drive = tmp_path / "D-drive" / "OVCM-pool"
    set_pool_dir(master, drive)
    w1, w2 = make_worker("w1"), make_worker("w2")
    wait_for(lambda: len(master.admin.get("/admin/v1/pool").json()["holders"]) == 3, msg="three holders")
    data = os.urandom(20 * MIB + 123)                       # 3 chunks
    r = put(master, "datasets/sample.bin", data)
    assert r["size"] == len(data) and r["chunks"] == 3 and r["copies"] >= 1
    wait_for(lambda: info(master, "datasets/sample.bin")["copies"] == 2, msg="two copies of every chunk")
    assert get(master, "datasets/sample.bin") == data

    # Holders only ever see ciphertext.
    stored = chunk_files(drive) + chunk_files(worker_pool(w1)) + chunk_files(worker_pool(w2))
    assert stored and not any(data[:4096] in p.read_bytes() for p in stored)
    assert all(hashlib.sha256(p.read_bytes()).hexdigest() == p.name for p in stored)

    # Disable the master's share: every chunk is copied to the workers first, then removed from D:.
    master.admin.post("/admin/v1/pool/holders/master", json={"enabled": False}).raise_for_status()
    wait_for(lambda: not chunk_files(drive) and info(master, "datasets/sample.bin")["held_on"] == ["w1", "w2"],
             timeout=60, msg="data moved off the master")
    assert info(master, "datasets/sample.bin")["copies"] == 2
    assert get(master, "datasets/sample.bin") == data       # read back from the workers over the task channel

    # Re-enable the master and give w2 no space: w2's chunks move to the master, then w2 is emptied.
    master.admin.post("/admin/v1/pool/holders/master", json={"enabled": True}).raise_for_status()
    master.admin.post("/admin/v1/pool/holders/w2", json={"quota_gib": 0}).raise_for_status()
    wait_for(lambda: not chunk_files(worker_pool(w2)) and info(master, "datasets/sample.bin")["held_on"] == ["master", "w1"],
             timeout=60, msg="data moved off w2")
    assert holder(master, "w2")["quota_bytes"] == 0

    # Overwrite, then delete: old and new copies disappear from every holder.
    put(master, "datasets/sample.bin", b"v2", overwrite="true")
    assert get(master, "datasets/sample.bin") == b"v2"
    assert master.admin.put("/admin/v1/pool/files/datasets/sample.bin", content=b"x").status_code == 409
    master.admin.delete("/admin/v1/pool/files/datasets").raise_for_status()
    wait_for(lambda: not (chunk_files(drive) or chunk_files(worker_pool(w1)) or chunk_files(worker_pool(w2))),
             timeout=60, msg="all copies deleted")
    assert master.admin.get("/admin/v1/pool/files").json() == []


def test_lost_worker_and_lost_chunk_are_recopied(master, make_worker, tmp_path):
    set_pool_dir(master, None)                               # workers only
    w1, w2, w3 = make_worker("w1"), make_worker("w2"), make_worker("w3")
    wait_for(lambda: len(master.admin.get("/admin/v1/pool").json()["holders"]) == 3, msg="three holders")
    data = os.urandom(9 * MIB)                               # 2 chunks
    put(master, "a.bin", data)
    wait_for(lambda: info(master, "a.bin")["copies"] == 2, msg="two copies")
    first = info(master, "a.bin")["held_on"]

    # A worker is removed from the master: its copies are forgotten and made again elsewhere.
    gone = next(w for w in (w1, w2, w3) if w.home.load().name in first)
    gone.stop()
    master.admin.post(f"/admin/v1/nodes/{gone.node_id}/remove").raise_for_status()
    wait_for(lambda: info(master, "a.bin")["copies"] == 2 and gone.home.load().name not in info(master, "a.bin")["held_on"],
             timeout=60, msg="re-copied after removal")
    assert get(master, "a.bin") == data

    # A chunk file deleted behind OVCM's back is noticed at the worker's next inventory.
    survivors = [w for w in (w1, w2, w3) if w is not gone]
    victim = next(w for w in survivors if chunk_files(worker_pool(w)))
    lost = chunk_files(worker_pool(victim))[0]
    lost.unlink()
    victim.stop()
    victim.start()                                           # inventory is sent at agent start
    wait_for(lambda: info(master, "a.bin")["copies"] == 2 and len(chunk_files(worker_pool(victim))) >= 1,
             timeout=60, msg="lost chunk re-copied")
    assert get(master, "a.bin") == data


def test_holding_area_while_master_drive_is_absent(master, make_worker, tmp_path):
    blocker = tmp_path / "not-a-drive"
    blocker.write_text("a file where the drive folder should be")
    set_pool_dir(master, blocker / "OVCM-pool")              # cannot be created: like an unplugged drive
    w1 = make_worker("w1")
    wait_for(lambda: any(h["name"] == "w1" for h in master.admin.get("/admin/v1/pool").json()["holders"]), msg="holder")
    st = master.admin.get("/admin/v1/pool").json()
    assert st["master_pool_available"] is False
    data = os.urandom(3 * MIB)
    put(master, "b.bin", data)
    wait_for(lambda: info(master, "b.bin")["copies"] == 1, msg="first copy on w1")
    assert master.admin.get("/admin/v1/pool").json()["staging_bytes"] > 0   # kept until a 2nd copy exists
    assert get(master, "b.bin") == data
    make_worker("w2")
    wait_for(lambda: info(master, "b.bin")["copies"] == 2, msg="second copy on w2")
    wait_for(lambda: master.admin.get("/admin/v1/pool").json()["staging_bytes"] == 0, msg="holding area emptied")
    assert get(master, "b.bin") == data


def test_a_different_drive_on_the_same_letter_is_not_used(master, tmp_path):
    drive = tmp_path / "D" / "OVCM-pool"
    (drive / "chunks" / "ab").mkdir(parents=True)
    (drive / "chunks" / "ab" / ("ab" * 32)).write_bytes(b"someone else's pool")
    (drive / "ovcm-pool.json").write_text('{"pool_id": "another-pool"}')
    set_pool_dir(master, drive)
    st = master.admin.get("/admin/v1/pool").json()
    assert st["master_pool_available"] is False


def test_pool_refuses_bad_requests(master, make_worker, tmp_path):
    set_pool_dir(master, tmp_path / "Dpool")
    w = make_worker("w1")
    for bad in ("../escape.bin", "a/../../b", "C:/abs", "x" * 600):
        r = master.admin.put(f"/admin/v1/pool/files/{bad}", content=b"x")
        assert r.status_code in (400, 404), (bad, r.status_code)
    put(master, "ok.bin", b"hello")
    cid = chunk_files(tmp_path / "Dpool")[0].name
    with w.raw_client() as c:
        assert c.get(f"/v1/pool/chunks/{cid}").status_code == 404        # not assigned to this worker
        assert c.put(f"/v1/pool/chunks/{cid}", content=b"x").status_code == 404   # never requested
        assert c.get("/v1/pool/chunks/..%2f..%2fsecrets").status_code == 404
    import httpx
    anon = httpx.Client(base_url=str(master.admin.base_url))
    assert anon.get("/admin/v1/pool").status_code == 401
    assert anon.put("/admin/v1/pool/files/x.bin", content=b"x").status_code == 401


def test_missing_chunks_on_the_master_drive_are_noticed_and_recopied(master, make_worker, tmp_path, monkeypatch):
    import ovcm.master.pool as mp

    monkeypatch.setattr(mp, "MASTER_INVENTORY_EVERY_S", 1)   # instead of every 30 minutes
    drive = tmp_path / "D" / "OVCM-pool"
    set_pool_dir(master, drive)
    make_worker("w1")
    wait_for(lambda: len(master.admin.get("/admin/v1/pool").json()["holders"]) == 2, msg="two holders")
    data = os.urandom(17 * MIB)                              # 3 chunks
    put(master, "c.bin", data)
    wait_for(lambda: info(master, "c.bin")["copies"] == 2, msg="two copies")
    gone = chunk_files(drive)
    assert len(gone) == 3
    for p in gone:
        p.unlink()                                           # deleted on the drive behind OVCM's back
    wait_for(lambda: sorted(p.name for p in chunk_files(drive)) == sorted(p.name for p in gone),
             timeout=60, msg="copied back to the master's drive from w1")
    assert info(master, "c.bin")["held_on"] == ["master", "w1"]
    assert get(master, "c.bin") == data
