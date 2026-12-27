"""Worker controls (pause / cancel / leave), node removal, offload monitor, release push, auto-start."""

import hashlib
import json
import subprocess
import sys
import time
import uuid
import zipfile
from pathlib import Path

import pytest

from conftest import WorkerHandle, cpu_manifest, wait_for
from ovcm.master import releases

LONG = {"blocks": 64, "rounds": 400000, "seed": 1}


def node_state(master, name):
    return next((n for n in master.nodes() if n["name"] == name), {}).get("state")


def test_pause_and_resume_on_the_worker(master, make_worker):
    w = make_worker("w1")
    (w.home.run / "worker.paused").write_text("x")
    wait_for(lambda: node_state(master, "w1") == "paused", msg="paused state reaches master")
    job_id = master.submit(cpu_manifest())
    time.sleep(2)
    j = master.job(job_id)
    assert j["status"] == "queued" and "paused on the worker" in j["scheduler_note"]
    (w.home.run / "worker.paused").unlink()
    assert master.wait_job(job_id)["status"] == "succeeded"


def test_owner_cancel_on_worker_moves_job_elsewhere(master, make_worker):
    a = make_worker("a-first", cpu_slots=1)
    job_id = master.submit(cpu_manifest(parameters=LONG, constraints={"nodes": ["a-first", "b-second"]}))
    wait_for(lambda: master.job(job_id)["status"] == "running", msg="running on a")
    b = make_worker("b-second", cpu_slots=1)
    (a.home.run / "worker.paused").write_text("x")  # so it is not handed straight back
    (a.home.run / "cancel").mkdir(exist_ok=True)
    (a.home.run / "cancel" / job_id).write_text("cancel")
    job = master.wait_job(job_id, timeout=120)
    assert job["status"] == "succeeded", job
    first, last = job["attempts_detail"][0], job["attempts_detail"][-1]
    assert first["node"] == "a-first" and first["error"] == "cancelled on the worker by its owner"
    assert last["node"] == "b-second"


def test_worker_status_file_lists_running_work(master, make_worker):
    w = make_worker("w1")
    job_id = master.submit(cpu_manifest(parameters=LONG))
    wait_for(lambda: master.job(job_id)["status"] == "running", msg="running")
    st = wait_for(lambda: (p := w.home.run / "worker.status.json").exists() and json.loads(p.read_text())["running"] and
                  json.loads(p.read_text()), msg="status file")
    assert st["running"][0]["job_id"] == job_id and st["connected"] is True
    master.admin.post(f"/admin/v1/jobs/{job_id}/cancel")


def test_remove_node_keeps_history_and_frees_name(master, make_worker, tmp_path):
    w = make_worker("laptop1")
    assert master.wait_job(master.submit(cpu_manifest()))["status"] == "succeeded"
    assert master.admin.post("/admin/v1/nodes/laptop1/remove").status_code == 200
    wait_for(lambda: w.agent.revoked, msg="worker notices removal")
    assert "laptop1" not in [n["name"] for n in master.nodes()]
    off = master.admin.get("/admin/v1/offload").json()
    assert any(r["node"] == "laptop1 (removed)" and r["succeeded"] == 1 for r in off["per_node"])
    # The same name can enrol again with a fresh invite.
    again = WorkerHandle(tmp_path, master, "laptop1")
    again.join()
    assert "laptop1" in [n["name"] for n in master.nodes()]


def test_worker_leave_unenrols_itself(master, make_worker):
    w = make_worker("w1", start=False)
    with w.raw_client() as c:
        assert c.post("/v1/leave").status_code == 200
        assert c.post("/v1/heartbeat", json={}).status_code == 403
    assert "w1" not in [n["name"] for n in master.nodes()]
    events = [e["event"] for e in master.admin.get("/admin/v1/audit").json()]
    assert "node.removed" in events


def test_offload_monitor(master, make_worker):
    make_worker("laptop1")
    job_id = master.submit(cpu_manifest(parameters=LONG))
    wait_for(lambda: master.admin.get("/admin/v1/offload").json()["running"], msg="running shows up")
    live = master.admin.get("/admin/v1/offload").json()["running"][0]
    assert live["node"] == "laptop1" and live["job_id"] == job_id and live["elapsed_s"] >= 0
    master.wait_job(job_id, timeout=120)
    off = master.admin.get("/admin/v1/offload").json()
    row = next(r for r in off["per_node"] if r["node"] == "laptop1")
    assert row["succeeded"] == 1 and row["busy_s"] > 0
    assert off["offloaded_busy_s"] == row["busy_s"]
    assert off["recent"][0]["job_id"] == job_id and off["recent"][0]["duration_s"] > 0


# ------------------------------------------------------------------ release push

def make_bundle(tmp_path: Path, version="9.9.9", corrupt=False) -> Path:
    files = {f"ovcm-{version}-py3-none-any.whl": b"fake wheel " + version.encode(),
             "requirements-windows.lock": b"# empty lock\n", "requirements-macos.lock": b"# empty lock\n"}
    sums = "".join(f"{hashlib.sha256(d).hexdigest()}  {n}\n" for n, d in files.items())
    if corrupt:
        files[f"ovcm-{version}-py3-none-any.whl"] = b"tampered"
    z = tmp_path / f"OneDot-OVCM-v{version}.zip"
    with zipfile.ZipFile(z, "w") as zf:
        for n, d in files.items():
            zf.writestr(f"OneDot-OVCM-v{version}/{n}", d)
        zf.writestr(f"OneDot-OVCM-v{version}/SHA256SUMS.txt", sums)
    return z


def test_publish_rejects_corrupted_bundle(tmp_path):
    with pytest.raises(releases.ReleaseError, match="does not match"):
        releases.publish(make_bundle(tmp_path, corrupt=True), tmp_path / "rel")
    m = releases.publish(make_bundle(tmp_path), tmp_path / "rel")
    assert m["version"] == "9.9.9" and releases.list_releases(tmp_path / "rel")[0]["version"] == "9.9.9"


# Release bundles carry dependency locks for Windows and macOS only (releases.LOCKS), so pushing a
# release to a Linux worker is not supported yet.
needs_release_locks = pytest.mark.skipif(sys.platform not in ("win32", "darwin"),
                                         reason="release push has no Linux dependency lock yet")


@needs_release_locks
def test_release_push_downloads_verifies_and_hands_over(master, make_worker, tmp_path):
    root = Path(master.cfg.master.data_dir) / "releases"
    releases.publish(make_bundle(tmp_path), root)
    w = make_worker("w1")
    launched = {}
    w.agent.launch_updater = lambda script, plan: launched.update(script=script, plan=json.loads(Path(plan).read_text()))
    r = master.admin.post("/admin/v1/releases/push", json={"version": "9.9.9", "nodes": ["w1"]})
    assert r.status_code == 200 and len(r.json()["nodes"]) == 1
    wait_for(lambda: launched, timeout=30, msg="updater launched")
    plan = launched["plan"]
    assert plan["version"] == "9.9.9" and Path(plan["wheel"]).read_bytes() == b"fake wheel 9.9.9"
    assert Path(launched["script"]).name == "updater.py"
    wait_for(lambda: not w.thread.is_alive(), timeout=15, msg="agent stops for the update")
    st = next(n for n in master.admin.get("/admin/v1/releases").json()["nodes"] if n["name"] == "w1")
    assert st["target_version"] == "9.9.9" and st["update_status"] == "installing 9.9.9"
    events = [e["event"] for e in master.admin.get("/admin/v1/audit").json()]
    assert "release.pushed" in events


@needs_release_locks
def test_release_push_refuses_tampered_file(master, make_worker, tmp_path):
    root = Path(master.cfg.master.data_dir) / "releases"
    releases.publish(make_bundle(tmp_path), root)
    (root / "9.9.9" / "ovcm-9.9.9-py3-none-any.whl").write_bytes(b"swapped after publishing")
    w = make_worker("w1")
    w.agent.launch_updater = lambda *a: pytest.fail("must not install a file that fails its hash")
    master.admin.post("/admin/v1/releases/push", json={"version": "9.9.9", "nodes": ["w1"]})
    wait_for(lambda: "failed" in (next(n for n in master.admin.get("/admin/v1/releases").json()["nodes"])["update_status"] or ""),
             timeout=30, msg="failure reported")
    assert w.thread.is_alive()  # keeps working on its current version


@needs_release_locks
def test_auto_update_off_refuses_push(master, make_worker, tmp_path):
    releases.publish(make_bundle(tmp_path), Path(master.cfg.master.data_dir) / "releases")
    w = make_worker("w1")
    cfg = w.home.load()
    cfg.worker.auto_update = False
    w.home.save(cfg)
    w.agent.launch_updater = lambda *a: pytest.fail("auto-update is off")
    master.admin.post("/admin/v1/releases/push", json={"version": "9.9.9"})
    wait_for(lambda: "auto-update is off" in (master.admin.get("/admin/v1/releases").json()["nodes"][0]["update_status"] or ""),
             timeout=30, msg="refusal reported")


def test_updater_failure_path_reports_and_keeps_old_version(tmp_path):
    home = tmp_path / "home"
    (home / "logs").mkdir(parents=True)
    (home / "run").mkdir()
    bad = tmp_path / "ovcm-9.9.9-py3-none-any.whl"
    bad.write_bytes(b"not a zip")
    lock = tmp_path / "lock.txt"
    lock.write_text("# nothing\n")
    plan = {"home": str(home), "python": sys.executable, "version": "9.9.9", "from_version": "0.3.0",
            "wheel": str(bad), "lock": str(lock), "previous_wheel": None, "agent_pid": 999999, "no_restart": True}
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    script = Path(__file__).resolve().parents[1] / "src" / "ovcm" / "updater.py"
    r = subprocess.run([sys.executable, "-I", str(script), str(tmp_path / "plan.json")], capture_output=True, text=True, timeout=300)
    assert r.returncode == 1
    res = json.loads((home / "run" / "update.json").read_text())
    assert res["ok"] is False and "install failed" in res["error"] and "no cached previous wheel" in res["error"]
    assert "update 0.3.0 -> 9.9.9" in (home / "logs" / "update.log").read_text()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sign-in entry")
def test_autostart_enable_status_disable(tmp_path, monkeypatch):
    from ovcm import autostart

    monkeypatch.setenv("OVCM_AUTOSTART_NAME", f"OVCM test {uuid.uuid4().hex[:8]}")
    try:
        line = autostart.enable(tmp_path / "home", "worker")
        st = autostart.status("worker")
        assert st and "pythonw.exe" in st.lower() and str(tmp_path / "home") in st and st.endswith('"start"')
        assert "-m\" \"ovcm\"" in line.replace("'", '"')
    finally:
        assert autostart.disable("worker") is True
    assert autostart.status("worker") is None
