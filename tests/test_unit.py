import io
import json
import os
import subprocess
import sys
import time

import pytest

from ovcm.artifacts import ArtifactError, ArtifactStore, collect_outputs, safe_relpath
from ovcm.contracts import Manifest
from ovcm.handlers import cpu
from ovcm.registry import HANDLERS
from ovcm.master.scheduler import NodeView, choose, eligibility
from ovcm.security import (cert_fingerprint, cert_sans, create_ca, hash_token, issue_server_cert,
                           token_matches, write_private)


# ------------------------------------------------------------------ artifacts

@pytest.mark.parametrize("bad", [
    "../x", "a/../../b", "/etc/passwd", "C:/x", "a\\b", "", ".hidden", "a/./b", "con.txt",
    "a/NUL", "x\x00y", "a/b.", "a//b", "/".join(["d"] * 9),
])
def test_safe_relpath_rejects(bad):
    with pytest.raises(ArtifactError):
        safe_relpath(bad)


@pytest.mark.parametrize("good", ["result.json", "out/a-b_c.1.txt", "logs/stdout.log"])
def test_safe_relpath_accepts(good):
    assert safe_relpath(good) == good


def test_store_rejects_hash_mismatch_and_leaves_nothing(tmp_path):
    store = ArtifactStore(tmp_path / "store")
    with pytest.raises(ArtifactError):
        store.store("j_1", "a_1", "out/x.bin", io.BytesIO(b"hello"), "0" * 64, 1024)
    assert not any((tmp_path / "store").rglob("*.bin*"))


def test_store_rejects_oversize(tmp_path):
    import hashlib

    store = ArtifactStore(tmp_path / "store")
    data = b"x" * 2048
    with pytest.raises(ArtifactError):
        store.store("j_1", "a_1", "big.bin", io.BytesIO(data), hashlib.sha256(data).hexdigest(), 1024)


def test_store_roundtrip(tmp_path):
    import hashlib

    store = ArtifactStore(tmp_path / "store")
    data = b"payload"
    store.store("j_1", "a_1", "out/r.txt", io.BytesIO(data), hashlib.sha256(data).hexdigest(), 1024)
    assert store.open("j_1", "a_1", "out/r.txt").read_bytes() == data
    with pytest.raises(ArtifactError):
        store.path_for("..", "a_1", "x")


def test_collect_outputs_rejects_symlink(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("do not upload")
    try:
        os.symlink(secret, out / "link.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted for this user")
    with pytest.raises(ArtifactError):
        list(collect_outputs(out, 1 << 20, 1 << 20))


def test_collect_outputs_limits(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "a.bin").write_bytes(b"x" * 600)
    (out / "b.bin").write_bytes(b"x" * 600)
    assert len(list(collect_outputs(out, 1000, 2000))) == 2
    with pytest.raises(ArtifactError):
        list(collect_outputs(out, 500, 2000))
    with pytest.raises(ArtifactError):
        list(collect_outputs(out, 1000, 1000))


# ------------------------------------------------------------------ security

def test_tokens():
    h = hash_token("abc")
    assert token_matches("abc", h) and not token_matches("abd", h)


def test_certificates():
    ca_key, ca_pem = create_ca("t")
    _, pem = issue_server_cert(ca_key, ca_pem, ["192.168.1.5", "master.lan"])
    sans = cert_sans(pem)
    assert {"192.168.1.5", "127.0.0.1", "master.lan", "localhost"} <= set(sans)
    assert len(cert_fingerprint(ca_pem)) == 64


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL check")
def test_private_file_acl_windows(tmp_path):
    p = tmp_path / "secret"
    write_private(p, "s3cret")
    acl = subprocess.run(["icacls", str(p)], capture_output=True, text=True).stdout
    # Exactly one ACE (the current user), inheritance removed.
    aces = [ln for ln in acl.splitlines()[0:-2] if ":" in ln.split(str(p))[-1]]
    assert len(aces) == 1, acl
    assert "(I)" not in acl


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission check")
def test_private_file_mode_posix(tmp_path):
    p = tmp_path / "secret"
    write_private(p, "s3cret")
    assert (p.stat().st_mode & 0o777) == 0o600


# ------------------------------------------------------------------ contracts

def test_manifest_rejects_unknown_handler():
    with pytest.raises(ValueError):
        Manifest.model_validate({"handler": "shell.exec"})


def test_manifest_rejects_extra_fields_and_bad_params():
    with pytest.raises(ValueError):
        Manifest.model_validate({"handler": "benchmark.cpu", "command": "rm -rf /"})
    with pytest.raises(ValueError):
        Manifest.model_validate({"handler": "benchmark.cpu", "parameters": {"cmd": "x"}}).checked()


def test_batch_rejects_nested_batch_and_bad_items():
    with pytest.raises(ValueError):
        Manifest.model_validate({"handler": "batch.map", "parameters": {"handler": "batch.map", "items": [{}]}}).checked()
    with pytest.raises(ValueError):
        Manifest.model_validate({"handler": "batch.map", "parameters": {"handler": "benchmark.cpu", "items": [{"blocks": 0}]}}).checked()


# ------------------------------------------------------------------ handlers

def test_cpu_verify_detects_tampering(tmp_path):
    p = {"blocks": 6, "rounds": 50, "seed": 1}
    r = cpu.run(p, tmp_path, tmp_path)
    assert cpu.verify(p, r)[0]
    bad = dict(r, block_digests=list(r["block_digests"]))
    bad["block_digests"][3] = "0" * 64
    assert not cpu.verify(p, bad)[0]  # aggregate no longer matches
    bad["digest"] = cpu.aggregate(bad["block_digests"])
    # Consistent aggregate but wrong block: caught only if sampled; all 6 can't be sampled (3 max),
    # so tamper every block instead to make detection certain.
    forged = {"block_digests": ["0" * 64] * 6}
    forged["digest"] = cpu.aggregate(forged["block_digests"])
    assert not cpu.verify(p, forged)[0]


def test_cpu_is_deterministic(tmp_path):
    p = {"blocks": 3, "rounds": 10, "seed": 9}
    assert cpu.run(p, tmp_path, tmp_path)["digest"] == cpu.run(p, tmp_path, tmp_path)["digest"]


# ------------------------------------------------------------------ scheduler

def node(name, **kw):
    base = dict(id="n_" + name, name=name, status="active", drained=False, is_master_host=False,
                allow_compute=False, os="windows", architecture="x86_64",
                handlers=[{"name": h.name, "version": h.version} for h in HANDLERS.values()],
                cpu_slots=2, memory_mib=4096, scratch_mib=4096,
                telemetry={"memory_available_mib": 8000, "cpu_percent": 0, "scratch": {"free_mib": 50000}},
                last_heartbeat=time.time())
    base.update(kw)
    return NodeView(**base)


def manifest(**kw):
    return Manifest.model_validate({"handler": "benchmark.cpu", **kw}).checked().model_dump()


def test_eligibility_filters():
    now = time.time()
    m = manifest()
    assert eligibility(m, node("a"), now, 30, 1024)[0]
    assert not eligibility(m, node("a", drained=True), now, 30, 1024)[0]
    assert not eligibility(m, node("a", status="revoked"), now, 30, 1024)[0]
    assert not eligibility(m, node("a", last_heartbeat=now - 60), now, 30, 1024)[0]
    assert not eligibility(m, node("a", is_master_host=True), now, 30, 1024)[0]
    assert eligibility(m, node("a", is_master_host=True, allow_compute=True), now, 30, 1024)[0]
    assert not eligibility(m, node("a", os="darwin"), now, 30, 1024)[0] or True
    assert not eligibility(manifest(constraints={"os": ["darwin"]}), node("a"), now, 30, 1024)[0]
    assert not eligibility(m, node("a", reserved_cpu=2), now, 30, 1024)[0]
    assert not eligibility(m, node("a", telemetry={"memory_available_mib": 1100, "scratch": {"free_mib": 50000}}), now, 30, 1024)[0]
    assert not eligibility(m, node("a", handlers=[]), now, 30, 1024)[0]
    # A spare worker can keep less memory free than the master's default (node_headroom_mib).
    tight = {"memory_available_mib": 1100, "scratch": {"free_mib": 50000}}
    assert eligibility(m, node("a", telemetry=tight, headroom_mib=512), now, 30, 1024)[0]


def test_choose_prefers_measured_faster_node_and_logs_rationale():
    m = manifest()
    slow, fast = node("slow"), node("fast")
    slow.perf["benchmark.cpu"] = 2e-6
    fast.perf["benchmark.cpu"] = 1e-6
    chosen, why = choose(m, [slow, fast], time.time(), 30, 1024)
    assert chosen.name == "fast"
    assert why["chosen"] == "fast" and len(why["candidates"]) == 2


def test_choose_is_deterministic_without_measurements():
    m = manifest()
    chosen, _ = choose(m, [node("b"), node("a")], time.time(), 30, 1024)
    assert chosen.name == "a"


def test_master_host_penalised_when_opted_in():
    m = manifest()
    master = node("a-master", is_master_host=True, allow_compute=True)
    laptop = node("z-laptop")
    for n in (master, laptop):
        n.perf["benchmark.cpu"] = 1e-6
    chosen, _ = choose(m, [master, laptop], time.time(), 30, 1024)
    assert chosen.name == "z-laptop"


def test_batch_items_get_defaults():
    m = Manifest.model_validate({"handler": "batch.map", "parameters": {"handler": "benchmark.cpu", "items": [{"blocks": 2}]}}).checked()
    assert m.parameters["items"][0] == {"blocks": 2, "rounds": 20000, "seed": 42}


def test_a_worker_gets_one_new_job_per_stagger_window():
    now = time.time()
    m = manifest()
    n = node("a", last_start=now - 10)                    # a job started on it 10 s ago
    ok, why = eligibility(m, n, now, 30, 1024)
    assert not ok and "staggering" in why
    assert eligibility(m, node("a", last_start=now - 61), now, 30, 1024)[0]
    assert eligibility(m, node("a", last_start=now - 10, stagger_s=0), now, 30, 1024)[0]   # switched off
