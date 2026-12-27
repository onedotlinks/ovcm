"""Shared fixtures: a real master and real agents over HTTPS on 127.0.0.1.

These are simulated workers on one machine - integration tests, not hardware
acceptance (see docs/STATUS.md).
"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest

from ovcm.agent.agent import Agent, join
from ovcm.config import Config, Home, WorkerConfig
from ovcm.master.server import init_master, run_master


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(pred, timeout=20.0, interval=0.1, msg="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {msg}")


class MasterHandle:
    def __init__(self, root: Path, advertise: list[str] | None = None):
        self.home = Home(root / "master")
        port, admin = free_port(), free_port()
        cfg = init_master(self.home, "TestMaster", advertise or ["127.0.0.1"], root / "master-data", port, admin)
        m = cfg.master
        # A lease must outlive the stale-heartbeat timeout (as in production: 30 s vs 60 s), or a
        # lost job can be handed straight back to the dead worker before it is marked stale.
        m.heartbeat_interval_s, m.heartbeat_timeout_s, m.lease_seconds, m.scheduler_interval_s = 0.5, 2.0, 4.0, 0.2
        m.headroom_mib = 256
        m.start_stagger_s = 0.0  # tests start several jobs on one worker at once
        m.network_poll_s = 0.5
        self.home.save(cfg)
        self.cfg = cfg
        self.url = f"https://127.0.0.1:{port}"
        self.thread: threading.Thread | None = None
        self.stop: threading.Event | None = None
        self.admin = httpx.Client(base_url=f"http://127.0.0.1:{admin}", timeout=30,
                                  headers={"Authorization": f"Bearer {self.home.read_secret('admin_token').strip()}"})

    def start(self):
        self.stop = threading.Event()
        ready = threading.Event()
        self.thread = threading.Thread(target=run_master, args=(self.home,),
                                       kwargs={"ready": ready, "stop_event": self.stop}, daemon=True)
        self.thread.start()
        assert ready.wait(20), "master did not start"

    def shutdown(self):
        if self.stop:
            self.stop.set()
            self.thread.join(timeout=20)
            self.stop = None

    def invite(self, expires_s=900) -> dict:
        r = self.admin.post("/admin/v1/invites", json={"expires_s": expires_s})
        r.raise_for_status()
        return r.json()

    def submit(self, manifest: dict) -> str:
        r = self.admin.post("/admin/v1/jobs", json=manifest)
        assert r.status_code == 200, r.text
        return r.json()["job_id"]

    def job(self, job_id: str) -> dict:
        return self.admin.get(f"/admin/v1/jobs/{job_id}").json()

    def wait_job(self, job_id: str, timeout=60, states=("succeeded", "failed", "cancelled", "lost")) -> dict:
        return wait_for(lambda: (j := self.job(job_id))["status"] in states and j, timeout, msg=f"job {job_id}")

    def nodes(self) -> list[dict]:
        return self.admin.get("/admin/v1/nodes").json()


class WorkerHandle:
    def __init__(self, root: Path, master: MasterHandle, name: str, cpu_slots=2, memory_mib=2048):
        self.home = Home(root / name)
        self.home.ensure_dirs()
        self.home.save(Config(role="worker", name=name, worker=WorkerConfig(
            master_url=master.url, data_dir=str(root / f"{name}-scratch"),
            cpu_slots=cpu_slots, memory_mib=memory_mib, scratch_mib=2048)))
        self.master = master
        self.agent: Agent | None = None
        self.thread: threading.Thread | None = None

    def join(self, invite: dict | None = None):
        path = self.home.root / "invite.json"
        path.write_text(json.dumps(invite or self.master.invite()), encoding="utf-8")
        return join(self.home, path)

    def start(self):
        self.agent = Agent(self.home)
        self.thread = threading.Thread(target=self.agent.run, daemon=True)
        self.thread.start()
        name = self.home.load().name
        wait_for(lambda: any(n["name"] == name and n["state"] == "online" for n in self.master.nodes()),
                 msg=f"{name} online")

    def kill(self):
        """Simulate a crash: stop heartbeating and abandon work without reporting."""
        a = self.agent
        a.client.close = lambda: None
        a._complete = lambda *x, **k: None
        a.stop.set()
        self.thread.join(timeout=20)

    def stop(self):
        if self.agent:
            self.agent.stop.set()
            self.thread.join(timeout=30)
            self.agent = None

    @property
    def node_id(self) -> str:
        return self.home.load().worker.node_id

    def credential_header(self) -> dict:
        c = self.home.read_secret_json("node.json")
        return {"Authorization": f"Bearer {c['node_id']}.{c['credential']}"}

    def raw_client(self) -> httpx.Client:
        from ovcm.agent.agent import ssl_context

        return httpx.Client(base_url=self.master.url, verify=ssl_context(self.home.read_secret("ca.pem")),
                            headers=self.credential_header(), timeout=30)


@pytest.fixture
def master(tmp_path):
    m = MasterHandle(tmp_path)
    m.start()
    yield m
    m.shutdown()


@pytest.fixture
def make_worker(tmp_path, master):
    workers: list[WorkerHandle] = []

    def make(name: str, start=True, **kw) -> WorkerHandle:
        w = WorkerHandle(tmp_path, master, name, **kw)
        w.join()
        if start:
            w.start()
        workers.append(w)
        return w

    yield make
    for w in workers:
        w.stop()


def cpu_manifest(**over) -> dict:
    m = {"handler": "benchmark.cpu", "parameters": {"blocks": 8, "rounds": 2000, "seed": 7},
         "resources": {"cpu_slots": 1, "memory_mib": 256, "scratch_mib": 16},
         "policy": {"timeout_seconds": 120, "max_attempts": 2, "idempotent": True}}
    for k, v in over.items():
        m[k] = v
    return m
