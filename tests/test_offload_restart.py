"""`ovcm offload` keeps waiting for its job while the master restarts (e.g. to load new code)."""

import httpx

from ovcm import cli


class FakeClient:
    def __init__(self, failures):
        self.failures = failures
        self.http = self

    def get(self, path):
        if self.failures:
            self.failures -= 1
            raise httpx.ConnectError("master restarting")
        return httpx.Response(200, json={"id": "j1", "status": "succeeded"})

    def call(self, method, path):
        return self.get(path)


def test_offload_waits_out_a_master_restart(monkeypatch):
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    assert cli.wait_job(FakeClient(failures=3), "j1", timeout=60)["status"] == "succeeded"


def test_snapshots_of_finished_runs_are_deleted(tmp_path):
    import os
    import time

    from ovcm.master.service import prune_bundles

    now = time.time()
    def snap(name, age_h):
        f = tmp_path / f"{name * 64}.tar.gz"
        f.write_bytes(b"x" * 10)
        os.utime(f, (now - age_h * 3600, now - age_h * 3600))
        return f
    done, queued, fresh = snap("a", 30), snap("b", 30), snap("c", 1)
    manifest = '{"parameters": {"bundle": {"sha256": "' + "b" * 64 + '"}}}'
    assert prune_bundles(tmp_path, [manifest], 6 * 3600, now, dry_run=True) == (1, 10)
    assert done.exists()
    assert prune_bundles(tmp_path, [manifest], 6 * 3600, now) == (1, 10)
    assert not done.exists() and queued.exists() and fresh.exists()
