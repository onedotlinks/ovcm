"""End-to-end over real HTTPS on loopback: enrolment, execution, failure handling."""

import hashlib
import json
import time

import httpx
import psutil
import pytest

from ovcm.agent.agent import join
from conftest import WorkerHandle, cpu_manifest, wait_for


def test_enroll_run_and_verify(master, make_worker):
    w = make_worker("laptop1")
    job_id = master.submit(cpu_manifest())
    job = master.wait_job(job_id)
    assert job["status"] == "succeeded", job
    assert "recomputed and matched" in job["result"]["verification"]
    attempt = job["attempts_detail"][0]
    assert attempt["node"] == "laptop1"
    assert attempt["rationale"]["chosen"] == "laptop1"
    node = next(n for n in master.nodes() if n["name"] == "laptop1")
    assert node["telemetry"]["memory_available_mib"] > 0 and node["facts"]["cpu_logical"] > 0


def test_io_and_network_benchmarks(master, make_worker):
    make_worker("w1")
    io_job = master.submit({"handler": "benchmark.io", "parameters": {"size_mib": 8},
                            "resources": {"scratch_mib": 32}})
    net_job = master.submit({"handler": "benchmark.network", "parameters": {"size_mib": 4, "pings": 3}})
    io_r, net_r = master.wait_job(io_job), master.wait_job(net_job)
    assert io_r["status"] == "succeeded", io_r
    assert io_r["result"]["value"]["ok"] is True
    assert net_r["status"] == "succeeded", net_r
    assert net_r["result"]["value"]["integrity_ok"] is True


def test_batch_map_spreads_and_keeps_order(master, make_worker):
    make_worker("w1", cpu_slots=1)
    make_worker("w2", cpu_slots=1)
    items = [{"blocks": 4, "rounds": 30000 + i, "seed": i} for i in range(6)]
    job_id = master.submit({"handler": "batch.map", "parameters": {"handler": "benchmark.cpu", "items": items}})
    job = master.wait_job(job_id, timeout=120)
    assert job["status"] == "succeeded", job
    value = job["result"]["value"]
    assert [i["index"] for i in value["items"]] == list(range(6))
    assert value["failed_indices"] == []
    kids = master.admin.get("/admin/v1/jobs", params={"parent": job_id, "limit": 100}).json()
    nodes_used = {master.job(k["id"])["attempts_detail"][0]["node"] for k in kids}
    assert nodes_used == {"w1", "w2"}


def test_batch_reports_failed_items(master, make_worker):
    make_worker("w1")
    # Second item has a 1s timeout and far too much work, so it fails; the first succeeds.
    job_id = master.submit({"handler": "batch.map",
                            "parameters": {"handler": "benchmark.cpu",
                                           "items": [{"blocks": 1, "rounds": 10}, {"blocks": 4096, "rounds": 10_000_000}]},
                            "policy": {"timeout_seconds": 2, "max_attempts": 1}})
    job = master.wait_job(job_id, timeout=60)
    assert job["status"] == "failed"
    assert job["result"]["value"]["failed_indices"] == [1], json.dumps(job["result"]["value"]["items"])[:1500]
    assert job["result"]["value"]["items"][0]["status"] == "succeeded"


# ------------------------------------------------------------------ auth negatives

def test_invalid_reused_and_expired_invites(master, tmp_path):
    w = WorkerHandle(tmp_path, master, "intruder")
    bad = dict(master.invite(), token="not-a-real-token")
    with pytest.raises(SystemExit, match="invalid invite"):
        w.join(bad)
    inv = master.invite()
    w.join(inv)
    w2 = WorkerHandle(tmp_path, master, "second")
    with pytest.raises(SystemExit, match="already used"):
        w2.join(inv)
    # Expire an invite in the ledger, then try it.
    inv3 = master.invite()
    from ovcm.master.db import Database
    from ovcm.master.server import ledger_path

    db = Database(ledger_path(master.home))
    with db.tx() as c:
        c.execute("UPDATE invites SET expires_at=? WHERE id=?", (time.time() - 1, inv3["invite_id"]))
    db.close()
    inv3["expires_at"] = time.time() + 600  # the file claims validity; the master must not trust it
    w3 = WorkerHandle(tmp_path, master, "third")
    with pytest.raises(SystemExit, match="expired"):
        w3.join(inv3)
    events = [a["event"] for a in master.admin.get("/admin/v1/audit").json()]
    assert events.count("enroll.rejected") >= 3


def test_join_refuses_tampered_ca(master, tmp_path):
    from ovcm.security import create_ca

    inv = master.invite()
    inv["ca_pem"] = create_ca("evil")[1].decode()
    w = WorkerHandle(tmp_path, master, "w")
    with pytest.raises(SystemExit, match="fingerprint"):
        w.join(inv)
    # Matching fingerprint but a CA that did not sign the server: TLS verification fails.
    inv2 = master.invite()
    inv2["ca_pem"] = create_ca("evil2")[1].decode()
    from ovcm.security import cert_fingerprint

    inv2["ca_fingerprint_sha256"] = cert_fingerprint(inv2["ca_pem"])
    with pytest.raises(httpx.ConnectError):
        w.join(inv2)


def test_credentials_and_scoping(master, make_worker):
    a = make_worker("a", start=False)
    b = make_worker("b", start=False)
    with a.raw_client() as c:
        c.headers.pop("Authorization")
        assert c.post("/v1/heartbeat", json={}).status_code == 401
        c.headers["Authorization"] = f"Bearer {a.node_id}.wrong"
        assert c.post("/v1/heartbeat", json={}).status_code == 401
    # Admin routes do not exist on the worker listener at all.
    with a.raw_client() as c:
        assert c.get("/admin/v1/nodes").status_code == 404
        assert c.post("/admin/v1/jobs", json=cpu_manifest()).status_code == 404
        assert c.get("/docs").status_code == 404
    # Admin API needs the admin token.
    assert httpx.get(str(master.admin.base_url) + "/admin/v1/nodes").status_code == 401
    assert master.admin.post("/admin/v1/jobs", json=cpu_manifest(), headers={"Origin": "http://evil.example"}).status_code == 403
    # A job pinned to b; a cannot start it, upload to it or complete it.
    job_id = master.submit(cpu_manifest(constraints={"nodes": ["b"]}))
    with b.raw_client() as cb:
        cb.post("/v1/heartbeat", json={"telemetry": {"memory_available_mib": 4000, "scratch": {"free_mib": 50000}}})
    attempt = wait_for(lambda: master.job(job_id)["attempts_detail"], msg="assignment")[0]
    with b.raw_client() as cb:
        token = cb.post("/v1/lease").json()["assignments"][0]["lease_token"]
    with a.raw_client() as ca:
        assert ca.post("/v1/lease").json()["assignments"] == []
        assert ca.post(f"/v1/attempts/{attempt['id']}/start", json={"lease_token": token}).status_code == 404
        assert ca.post(f"/v1/attempts/{attempt['id']}/complete",
                       json={"lease_token": token, "status": "succeeded"}).status_code == 404


def test_revoked_node_is_refused_and_agent_stops(master, make_worker):
    w = make_worker("w")
    assert master.admin.post(f"/admin/v1/nodes/{w.node_id}/revoke").status_code == 200
    wait_for(lambda: w.agent.revoked, msg="agent notices revocation")
    w.thread.join(timeout=10)
    with w.raw_client() as c:
        assert c.post("/v1/heartbeat", json={}).status_code == 403
    assert next(n for n in master.nodes() if n["name"] == "w")["state"] == "revoked"


def test_artifact_path_traversal_rejected(master, make_worker):
    w = make_worker("w", start=False)
    job_id = master.submit(cpu_manifest())
    with w.raw_client() as c:
        c.post("/v1/heartbeat", json={"telemetry": {"memory_available_mib": 4000, "scratch": {"free_mib": 50000}}})
        a = wait_for(lambda: c.post("/v1/lease").json()["assignments"], msg="lease")[0]
        assert c.post(f"/v1/attempts/{a['attempt_id']}/start", json={"lease_token": a["lease_token"]}).status_code == 200
        data = b"evil"
        sha = hashlib.sha256(data).hexdigest()
        for bad in ("..%2F..%2Fescape.txt", "out/..%2F..%2Fx", "out/con.txt", "out/%2Fabs"):
            r = c.put(f"/v1/attempts/{a['attempt_id']}/artifacts/{bad}", content=data,
                      headers={"X-OVCM-Lease": a["lease_token"], "X-OVCM-SHA256": sha})
            assert r.status_code in (400, 404), (bad, r.status_code, r.text)
        r = c.put(f"/v1/attempts/{a['attempt_id']}/artifacts/out/ok.txt", content=data,
                  headers={"X-OVCM-Lease": a["lease_token"], "X-OVCM-SHA256": "0" * 64})
        assert r.status_code == 400  # hash mismatch
    store = master.home.root.parent / "master-data" / "artifacts"
    assert not any(p.name in ("escape.txt", "x") for p in store.parent.rglob("*"))


# ------------------------------------------------------------------ resilience

def test_stale_result_is_fenced(master, make_worker):
    w = make_worker("w", start=False)
    job_id = master.submit(cpu_manifest())
    with w.raw_client() as c:
        c.post("/v1/heartbeat", json={"telemetry": {"memory_available_mib": 4000, "scratch": {"free_mib": 50000}}})
        a = wait_for(lambda: c.post("/v1/lease").json()["assignments"], msg="lease")[0]
        c.post(f"/v1/attempts/{a['attempt_id']}/start", json={"lease_token": a["lease_token"]})
        # Wrong lease token: refused.
        r = c.post(f"/v1/attempts/{a['attempt_id']}/complete", json={"lease_token": "forged", "status": "succeeded"})
        assert r.status_code == 409
        # Let the lease expire (no heartbeats), so the attempt is lost and the job requeued.
        wait_for(lambda: master.job(job_id)["attempts_detail"][0]["status"] == "lost", timeout=15, msg="lease expiry")
        r = c.post(f"/v1/attempts/{a['attempt_id']}/complete",
                   json={"lease_token": a["lease_token"], "status": "succeeded", "result": {}})
        assert r.status_code == 409
    assert master.job(job_id)["status"] in ("queued", "leased")
    events = [e["event"] for e in master.admin.get("/admin/v1/audit").json()]
    assert "attempt.result_rejected" in events


def test_worker_loss_requeues_to_another_worker(master, make_worker):
    a = make_worker("a-first", cpu_slots=1)
    job_id = master.submit(cpu_manifest(parameters={"blocks": 64, "rounds": 400000, "seed": 1},
                                        constraints={"nodes": ["a-first", "b-second"]}))
    wait_for(lambda: master.job(job_id)["status"] == "running", msg="running on a")
    a.kill()
    b = make_worker("b-second", cpu_slots=1)
    job = master.wait_job(job_id, timeout=120)
    assert job["status"] == "succeeded", job
    nodes = [(x["node"], x["status"]) for x in job["attempts_detail"]]
    assert nodes[0] == ("a-first", "lost") and nodes[-1] == ("b-second", "succeeded")


def test_non_idempotent_job_is_not_retried(master, make_worker):
    a = make_worker("a", cpu_slots=1)
    job_id = master.submit(cpu_manifest(parameters={"blocks": 64, "rounds": 400000, "seed": 1},
                                        policy={"timeout_seconds": 120, "max_attempts": 3, "idempotent": False}))
    wait_for(lambda: master.job(job_id)["status"] == "running", msg="running")
    a.kill()
    job = master.wait_job(job_id, timeout=30)
    assert job["status"] == "lost" and job["attempts"] == 1


def test_cancel_kills_process_tree(master, make_worker):
    w = make_worker("w")
    job_id = master.submit(cpu_manifest(parameters={"blocks": 4096, "rounds": 1_000_000, "seed": 1}))
    wait_for(lambda: master.job(job_id)["status"] == "running", msg="running")

    def handler_procs():
        return [p for p in psutil.process_iter(["cmdline"]) if p.info["cmdline"] and "ovcm.handlers.run" in " ".join(p.info["cmdline"])
                and any(master.job(job_id)["attempts_detail"][0]["id"] in part for part in p.info["cmdline"])]

    assert wait_for(handler_procs, msg="handler process")
    master.admin.post(f"/admin/v1/jobs/{job_id}/cancel")
    job = master.wait_job(job_id, timeout=30)
    assert job["status"] == "cancelled"
    wait_for(lambda: not handler_procs(), timeout=10, msg="handler process gone")


def test_timeout_enforced(master, make_worker):
    make_worker("w")
    job_id = master.submit(cpu_manifest(parameters={"blocks": 4096, "rounds": 1_000_000, "seed": 1},
                                        policy={"timeout_seconds": 2, "max_attempts": 1}))
    job = master.wait_job(job_id, timeout=30)
    assert job["status"] == "failed" and "timed out" in job["error"]


def test_drain_stops_new_assignments(master, make_worker):
    w = make_worker("w")
    master.admin.post(f"/admin/v1/nodes/{w.node_id}/drain", json={"drained": True})
    job_id = master.submit(cpu_manifest())
    time.sleep(2)
    j = master.job(job_id)
    assert j["status"] == "queued" and "drained" in j["scheduler_note"]
    master.admin.post(f"/admin/v1/nodes/{w.node_id}/drain", json={"drained": False})
    assert master.wait_job(job_id)["status"] == "succeeded"


def test_master_restart_keeps_running_job_and_accepts_result_once(master, make_worker):
    w = make_worker("w")
    job_id = master.submit(cpu_manifest(parameters={"blocks": 32, "rounds": 300000, "seed": 3}))
    wait_for(lambda: master.job(job_id)["status"] == "running", msg="running")
    master.shutdown()
    time.sleep(1.5)
    master.start()  # same ledger, same ports
    job = master.wait_job(job_id, timeout=120)
    assert job["status"] == "succeeded", job
    assert job["attempts"] == 1 and len(job["attempts_detail"]) == 1
    succeeded = [e for e in master.admin.get("/admin/v1/audit", params={"limit": 500}).json()
                 if e["event"] == "attempt.succeeded" and e["subject"] == job_id]
    assert len(succeeded) == 1


def test_master_host_excluded_until_opted_in(master, tmp_path):
    from ovcm.config import Config, WorkerConfig

    w = WorkerHandle(tmp_path, master, "master-worker")
    cfg = w.home.load()
    cfg.worker.is_master_host = True
    w.home.save(cfg)
    w.join()
    w.start()
    try:
        job_id = master.submit(cpu_manifest())
        time.sleep(2)
        assert "master host excluded" in master.job(job_id)["scheduler_note"]
        master.admin.post("/admin/v1/nodes/master-worker/allow-compute", json={"allow": True})
        assert master.wait_job(job_id)["status"] == "succeeded"
    finally:
        w.stop()


def test_dashboard_served_with_security_headers(master):
    r = httpx.get(str(master.admin.base_url) + "/")
    assert r.status_code == 200 and "OVCM" in r.text
    assert r.headers["x-frame-options"] == "DENY"
    ov = master.admin.get("/admin/v1/overview").json()
    assert "installed_memory_mib" in ov and "schedulable_memory_mib" in ov
