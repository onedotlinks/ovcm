"""Drive the real ``ovcm`` CLI as separate processes, the way an owner would."""

import json
import subprocess
import sys
import time

from conftest import free_port, wait_for
from ovcm import __version__ as ovcm_version


def ovcm(home, *args, check=True, timeout=120):
    r = subprocess.run([sys.executable, "-m", "ovcm", "--home", str(home), *args],
                       capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise AssertionError(f"ovcm {' '.join(args)} -> {r.returncode}\n{r.stdout}\n{r.stderr}")
    return r


def test_output_the_console_cannot_encode_does_not_crash():
    # `ovcm offload` prints worker logs with vitest's check marks; on a cp1252 console or pipe that
    # raised UnicodeEncodeError halfway through a failure report and hid which step failed.
    code = ("from ovcm.cli import _safe_console; _safe_console(); "
            "print('\\u2713 passed \\u00d7 failed \\u276f here'); print('after')")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60,
                       env={**__import__("os").environ, "PYTHONIOENCODING": "cp1252"})
    assert r.returncode == 0, r.stderr.decode(errors="replace")
    assert r.stdout.decode("cp1252").splitlines() == ["? passed × failed ? here", "after"]


def test_cli_master_worker_roundtrip(tmp_path):
    mh, wh = tmp_path / "master", tmp_path / "laptop"
    port, admin = free_port(), free_port()
    assert f"ovcm {ovcm_version}" in ovcm(mh, "--version").stdout
    ovcm(mh, "init", "--role", "master", "--name", "master", "--advertise", "127.0.0.1",
         "--port", str(port), "--admin-port", str(admin), "--data-dir", str(tmp_path / "artifacts"))
    # Re-running init without --force refuses and preserves the configuration.
    r = ovcm(mh, "init", "--role", "master", "--name", "Other", "--advertise", "127.0.0.1", check=False)
    assert r.returncode != 0 and "already configures" in (r.stderr + r.stdout)
    # The default 1 GiB headroom is checked against this machine's real free memory; on a busy
    # 8 GB laptop (e.g. when this suite itself runs on a worker) the test job would never start.
    cfg = json.loads((mh / "config.json").read_text())
    cfg["master"]["headroom_mib"] = 64
    (mh / "config.json").write_text(json.dumps(cfg))
    ovcm(mh, "start", "--detach")
    try:
        wait_for(lambda: (mh / "run" / "master.ready").exists(), msg="master ready")
        invite = tmp_path / "invite.json"
        ovcm(mh, "invite", "--expires", "5m", "--out", str(invite))
        assert json.loads(invite.read_text())["token"]

        ovcm(wh, "init", "--role", "worker", "--name", "laptop1", "--master", f"https://127.0.0.1:{port}",
             "--cpu-slots", "2", "--memory-mib", "2048")
        ovcm(wh, "join", "--invite-file", str(invite))
        r = ovcm(wh, "join", "--invite-file", str(invite), check=False)  # single use
        assert r.returncode != 0
        ovcm(wh, "start", "--detach")
        try:
            wait_for(lambda: json.loads(ovcm(mh, "--json", "nodes").stdout)[0]["state"] == "online",
                     timeout=30, msg="worker online")
            manifest = tmp_path / "m.json"
            manifest.write_text(json.dumps({"handler": "benchmark.cpu", "parameters": {"blocks": 4, "rounds": 1000}}))
            r = ovcm(mh, "submit", "--manifest", str(manifest), "--wait", "60")
            assert "SUCCEEDED" in r.stdout and "recomputed and matched" in r.stdout
            jobs = json.loads(ovcm(mh, "--json", "jobs").stdout)
            dl = tmp_path / "dl"
            ovcm(mh, "result", jobs[0]["id"], "--download", str(dl))
            assert "succeeded" in ovcm(mh, "--json", "result", jobs[0]["id"]).stdout
            assert "PASS   master" in ovcm(mh, "doctor", check=False).stdout
            assert "credential" in ovcm(wh, "doctor", check=False).stdout
            assert "node.enrolled" in ovcm(mh, "audit").stdout
            # Second (office) network: certificate re-issued, listener unchanged, worker learns it.
            assert "added 10.255.0.9" in ovcm(mh, "network", "add", "10.255.0.9", "--label", "office").stdout
            net = json.loads(ovcm(mh, "--json", "network").stdout)
            assert net["listening"] == ["127.0.0.1"] and net["labels"] == {"10.255.0.9": "office"}
            wait_for(lambda: f"https://10.255.0.9:{port}" in ovcm(wh, "network").stdout, timeout=30,
                     msg="worker learned the office address")
            # Worker-side controls and master-side management.
            assert "running" in ovcm(wh, "status").stdout
            ovcm(wh, "pause")
            wait_for(lambda: json.loads(ovcm(mh, "--json", "nodes").stdout)[0]["state"] == "paused", timeout=30,
                     msg="pause visible on master")
            ovcm(wh, "resume")
            assert "No jobs running here" in ovcm(wh, "work").stdout
            assert "master runs" in ovcm(mh, "release").stdout
            assert "now named 'Master'" in ovcm(mh, "rename", "Master").stdout
            ovcm(mh, "node", "remove", "laptop1")
            assert json.loads(ovcm(mh, "--json", "nodes").stdout) == []
        finally:
            ovcm(wh, "stop")
    finally:
        ovcm(mh, "stop")
    assert not (mh / "run" / "master.pid").exists()
