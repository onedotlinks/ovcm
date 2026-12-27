"""``ovcm selftest``: prove this install works, on this machine, in about half a minute.

It starts a throw-away master and one worker on loopback (127.0.0.1) in a temporary folder,
enrols the worker with a real invite, runs a CPU job that the master verifies by recomputing a
sample, and then stops everything and deletes the folder. It touches nothing else: no firewall,
no network beyond loopback, no real OVCM home.

Exit status 0 means every check passed; 1 means at least one failed (the failing step and its
output are printed).
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import __version__


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Failed(Exception):
    pass


def _run(home: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "ovcm", "--home", str(home), *args],
                          capture_output=True, text=True, timeout=timeout, errors="replace")


def _wait(pred, timeout: float, what: str) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if pred():
                return
        except Exception:  # noqa: BLE001 - a poll may fail until the thing is up
            pass
        time.sleep(0.25)
    raise _Failed(f"timed out after {timeout:.0f}s waiting for {what}")


def run_selftest(keep: bool = False, base: str | None = None) -> int:
    results: list[tuple[str, bool, str]] = []
    try:
        if base:
            Path(base).mkdir(parents=True, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix="ovcm-selftest-", dir=base))
    except OSError as e:
        print(f"SELFTEST FAILED: cannot create a working folder in {base or tempfile.gettempdir()}: {e}")
        return 1
    master, worker = root / "master", root / "worker"
    started_master = started_worker = False

    def step(name: str):
        class _Ctx:
            def __enter__(self_inner):
                self_inner.t0 = time.time()
                return self_inner

            def __exit__(self_inner, et, ev, tb):
                took = time.time() - self_inner.t0
                if ev is None:
                    results.append((name, True, f"{took:.1f}s"))
                    print(f"  PASS  {name} ({took:.1f}s)", flush=True)
                    return False
                detail = str(ev) if isinstance(ev, _Failed) else f"{type(ev).__name__}: {ev}"
                results.append((name, False, detail))
                print(f"  FAIL  {name}\n        {detail}", flush=True)
                return True  # stop at the first failure, report it, then clean up

        return _Ctx()

    def need(proc: subprocess.CompletedProcess, what: str) -> subprocess.CompletedProcess:
        if proc.returncode != 0:
            tail = (proc.stdout + proc.stderr).strip().splitlines()[-6:]
            raise _Failed(f"{what} exited {proc.returncode}: " + " | ".join(tail))
        return proc

    print(f"OVCM {__version__} self-test (Python {sys.version.split()[0]}, {sys.platform})\n"
          f"working in {root}", flush=True)
    port, admin = _free_port(), _free_port()
    try:
        ok = True
        with step("set up a master on loopback"):
            need(_run(master, "init", "--role", "master", "--name", "selftest-master", "--advertise", "127.0.0.1",
                      "--port", str(port), "--admin-port", str(admin), "--data-dir", str(root / "artifacts")),
                 "ovcm init (master)")
            # The default 1 GiB memory headroom is checked against this machine's real free RAM; a
            # self-test on a nearly full laptop should still be able to run its tiny job.
            cfg = json.loads((master / "config.json").read_text())
            cfg["master"]["headroom_mib"] = 64
            (master / "config.json").write_text(json.dumps(cfg))
        ok = results[-1][1]
        if ok:
            with step("start the master"):
                need(_run(master, "start", "--detach"), "ovcm start (master)")
                started_master = True
                _wait(lambda: (master / "run" / "master.ready").exists(), 40, "the master to become ready")
            ok = results[-1][1]
        if ok:
            with step("enrol a worker with a single-use invite"):
                invite = root / "invite.json"
                need(_run(master, "invite", "--expires", "5m", "--out", str(invite)), "ovcm invite")
                need(_run(worker, "init", "--role", "worker", "--name", "selftest-worker", "--master",
                          f"https://127.0.0.1:{port}", "--cpu-slots", "1", "--memory-mib", "1024"),
                     "ovcm init (worker)")
                need(_run(worker, "join", "--invite-file", str(invite)), "ovcm join")
                if _run(worker, "join", "--invite-file", str(invite)).returncode == 0:
                    raise _Failed("the invite could be used twice; it must be single-use")
        ok = ok and results[-1][1]
        if ok:
            with step("start the worker and see it online"):
                need(_run(worker, "start", "--detach"), "ovcm start (worker)")
                started_worker = True

                def online() -> bool:
                    nodes = json.loads(_run(master, "--json", "nodes").stdout)
                    return bool(nodes) and nodes[0]["state"] == "online"

                _wait(online, 45, "the worker to report in")
            ok = results[-1][1]
        if ok:
            with step("run a job and have the master verify the result"):
                manifest = root / "job.json"
                manifest.write_text(json.dumps({"handler": "benchmark.cpu",
                                                "parameters": {"blocks": 4, "rounds": 1000}}))
                out = need(_run(master, "submit", "--manifest", str(manifest), "--wait", "90", timeout=150),
                           "ovcm submit").stdout
                if "SUCCEEDED" not in out:
                    raise _Failed("the job did not succeed: " + out.strip()[-300:])
                if "recomputed and matched" not in out:
                    raise _Failed("the job ran but the master's check of its result did not pass")
            ok = results[-1][1]
        if ok:
            with step("doctor reports the master healthy"):
                out = _run(master, "doctor").stdout
                if "PASS   master" not in out:
                    raise _Failed("ovcm doctor did not report the master as healthy:\n" + out.strip()[-400:])
            ok = results[-1][1]
    finally:
        with step("stop everything and clean up"):
            if started_worker:
                _run(worker, "stop")
            if started_master:
                _run(master, "stop")
            if keep:
                print(f"        kept {root}")
            else:
                shutil.rmtree(root, ignore_errors=True)
    failed = [r for r in results if not r[1]]
    print()
    if failed:
        hint = ""
        if "home_filesystem" in failed[0][2]:
            hint = ("\nThe temporary folder is on a drive that cannot protect key files (exFAT/FAT). "
                    "Re-run with a folder on an NTFS/APFS/ext4 drive: ovcm selftest --dir <folder>")
        print(f"SELFTEST FAILED: {failed[0][0]}{hint}\n"
              "Run `ovcm doctor` and see docs/TROUBLESHOOTING.md; if it persists, open an issue and paste this output.")
        return 1
    print("SELFTEST PASSED: a master and a worker started, enrolled, ran a verified job and stopped cleanly.\n"
          "Next: docs/INSTALL.md to add your own machines.")
    return 0
