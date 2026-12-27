"""Worker agent: enrol once, then heartbeat, pull leases, run, upload, complete.

All connections are outbound HTTPS to the master, verified against the CA pinned
at enrolment (never ``verify=False``). The agent runs as the logged-in user and
needs no administrator rights.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

from .. import API_VERSION, __version__, telemetry
from ..artifacts import ArtifactError, collect_outputs
from ..config import Home
from ..registry import HANDLERS, worker_handlers
from ..security import cert_fingerprint
from .runner import Outcome, cleanup_scratch, run_subprocess

log = logging.getLogger("ovcm.agent")

MAX_OUTPUT_FILE = 64 * 1024 * 1024
MAX_OUTPUT_TOTAL = 256 * 1024 * 1024
MAX_LOG_BYTES = 1024 * 1024


class Revoked(Exception):
    pass


def pick_preferred(current: str, preferred: list[str], answers) -> str:
    """The master address to use: the first in the master's order of preference that answers.

    Only addresses ranked above the current one are tried (``answers(url) -> bool``), so a
    healthy preferred link costs nothing; the current one is kept when none of them answers,
    and an address the master no longer lists ranks last.
    """
    rank = preferred.index(current) if current in preferred else len(preferred)
    for url in preferred[:rank]:
        if answers(url):
            return url
    return current


def ssl_context(ca_pem: str) -> ssl.SSLContext:
    # Only the pinned OVCM CA is trusted; system roots are not loaded.
    ctx = ssl.create_default_context(cadata=ca_pem)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def join(home: Home, invite_path: Path) -> dict:
    cfg = home.load()
    if cfg.role != "worker" or cfg.worker is None:
        raise SystemExit("this machine is not initialised as a worker (`ovcm init --role worker ...`)")
    invite = json.loads(invite_path.read_text(encoding="utf-8"))
    if invite.get("ovcm_invite") != 1:
        raise SystemExit("not an OVCM invite file")
    if invite.get("api_version") != API_VERSION:
        raise SystemExit(f"invite is for API v{invite.get('api_version')}, this agent speaks v{API_VERSION}")
    if cert_fingerprint(invite["ca_pem"]) != invite["ca_fingerprint_sha256"]:
        raise SystemExit("invite CA does not match its fingerprint; refusing to trust it")
    if invite["expires_at"] < time.time():
        raise SystemExit("invite has expired; ask for a new one with `ovcm invite` on the master")
    # Try the addresses given to `ovcm init` first, then any others the invite lists
    # (the master may be on its home or office address right now).
    candidates = list(dict.fromkeys([*cfg.worker.all_urls(), *invite["master_urls"]]))
    body = {
        "token": invite["token"], "name": cfg.name, "facts": {**telemetry.facts(), "runtimes": telemetry.runtimes()},
        "handlers": worker_handlers(cfg.worker.allow_projects),
        "cpu_slots": cfg.worker.cpu_slots, "memory_mib": cfg.worker.memory_mib,
        "scratch_mib": cfg.worker.scratch_mib, "is_master_host": cfg.worker.is_master_host,
        "agent_version": __version__, "api_version": API_VERSION,
    }
    ctx = ssl_context(invite["ca_pem"])
    r, url, unreachable, untrusted = None, None, [], []
    for url in candidates:
        try:
            with httpx.Client(base_url=url, verify=ctx, timeout=httpx.Timeout(30, connect=5)) as c:
                r = c.post("/v1/enroll", json=body)
            break
        except httpx.ConnectError as e:
            # A certificate failure means something answered that is NOT this master
            # (another device on that IP, or interception). Never trust it; try the next.
            (untrusted if "CERTIFICATE_VERIFY_FAILED" in str(e) else unreachable).append((url, e))
        except httpx.TimeoutException as e:
            unreachable.append((url, e))
    if r is None and untrusted:
        raise untrusted[0][1]
    if r is None:
        unreachable = [u for u, _ in unreachable]
        raise SystemExit(f"could not reach the master at any of {unreachable}. Are both machines on the same "
                         "network, and is the master running? (`ovcm preflight --master <url>`)")
    if r.status_code != 200:
        raise SystemExit(f"enrolment refused ({r.status_code}): {r.json().get('detail', r.text)}")
    data = r.json()
    home.write_secret("ca.pem", invite["ca_pem"])
    home.write_secret("node.json", json.dumps({"node_id": data["node_id"], "credential": data["credential"]}))
    cfg.worker.node_id = data["node_id"]
    cfg.worker.master_url = url
    cfg.worker.master_urls = candidates
    home.save(cfg)
    return data


class Agent:
    def __init__(self, home: Home, stop_event: threading.Event | None = None):
        self.home = home
        cfg = home.load()
        if cfg.role != "worker" or cfg.worker is None:
            raise SystemExit("not a worker configuration")
        if not cfg.worker.node_id or not (home.secrets / "node.json").exists():
            raise SystemExit("this worker has not joined a master yet (`ovcm join --invite-file ...`)")
        self.cfg = cfg
        self.w = cfg.worker
        cred = home.read_secret_json("node.json")
        self.scratch = Path(self.w.data_dir)
        self.jobs_root = self.scratch / "jobs"
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.urls = self.w.all_urls()
        self.url_index = 0
        self.verify = ssl_context(home.read_secret("ca.pem"))
        self.headers = {"Authorization": f"Bearer {cred['node_id']}.{cred['credential']}",
                        "X-OVCM-API": str(API_VERSION), "User-Agent": f"ovcm-agent/{__version__}"}
        self.client = httpx.Client(
            base_url=self.urls[0], verify=self.verify,
            timeout=httpx.Timeout(30, connect=5), headers=self.headers,
        )
        self.preferred = list(self.w.preferred_urls)  # the master's order: first = preferred
        self.last_prefer_check = 0.0  # first check right after connecting
        self.stop = stop_event or threading.Event()
        self.stop_file = home.run / "worker.stop"
        self.running: dict[str, dict] = {}  # attempt_id -> {"assignment", "cancel", "thread"}
        self.lock = threading.Lock()
        self.heartbeat_interval = 5.0
        self.connected = False
        self.revoked = False
        # Local controls written by the `ovcm` CLI on this machine (files in <home>/run).
        self.pause_file = home.run / "worker.paused"
        self.cancel_dir = home.run / "cancel"
        self.status_file = home.run / "worker.status.json"
        self.local_cancel: set[str] = set()
        self.updating: dict | None = None     # release offer being applied
        self.update_refused: set[str] = set()  # versions that failed to download/verify this run
        self.update_status = self._take_update_result()
        self.runtimes = telemetry.runtimes()
        self.updater_launched = False
        from .pool_store import PoolStore, PoolWorker

        self.pool = PoolWorker(self, PoolStore(Path(self.w.pool_dir) if self.w.pool_dir else self.scratch / "pool"))

    # ------------------------------------------------------------ transport

    def _post(self, path: str, **kw) -> httpx.Response:
        r = self.client.post(path, **kw)
        if r.status_code == 403:
            raise Revoked(r.json().get("detail", "forbidden"))
        return r

    def heartbeat(self, first: bool = False) -> dict:
        with self.lock:
            running = [{"attempt_id": k, "lease_token": v["assignment"]["lease_token"]} for k, v in self.running.items()]
        try:  # `ovcm autoupdate` / `ovcm projects` take effect without a restart
            fresh = self.home.load().worker
            self.w.auto_update, self.w.allow_projects = fresh.auto_update, fresh.allow_projects
            self.w.pool_enabled = fresh.pool_enabled
        except Exception:  # noqa: BLE001
            pass
        body = {"telemetry": telemetry.sample(self.scratch), "running": running,
                "paused": self.paused, "auto_update": self.w.auto_update,
                "handlers": worker_handlers(self.w.allow_projects), "pool": self.pool.heartbeat_info()}
        sent_status = self.update_status
        if sent_status:
            body["update_status"] = sent_status
        if first:
            body.update(facts={**telemetry.facts(), "runtimes": self.runtimes}, agent_version=__version__,
                        cpu_slots=self.w.cpu_slots, memory_mib=self.w.memory_mib, scratch_mib=self.w.scratch_mib)
        r = self._post("/v1/heartbeat", json=body)
        r.raise_for_status()
        data = r.json()
        self.heartbeat_interval = float(data.get("heartbeat_interval_s", 5.0))
        self._remember_urls(data.get("master_urls") or [])
        if self.update_status == sent_status:
            self.update_status = None  # delivered (unless it changed while this request was in flight)
        offer = data.get("update")
        if offer and self.updating is None and offer["version"] not in self.update_refused:
            if self.w.auto_update:
                log.info("master pushed release %s; finishing current jobs, then updating", offer["version"])
                self.updating = offer
                self.update_status = f"updating to {offer['version']} (waiting for jobs to finish)"
            else:
                self.update_status = f"release {offer['version']} offered; auto-update is off on this worker"
        with self.lock:
            for aid in data.get("cancel", []):
                if aid in self.running:
                    log.info("master asked to stop attempt %s", aid)
                    self.running[aid]["cancel"].set()
        return data

    @property
    def current_url(self) -> str:
        return self.urls[self.url_index]

    def _failover(self) -> bool:
        """Switch to the next known master address. True once every address was tried."""
        if len(self.urls) < 2:
            return True
        self.url_index = (self.url_index + 1) % len(self.urls)
        self.client.base_url = self.current_url
        return self.url_index == 0

    def _answers(self, url: str) -> bool:
        """Does the master answer, authenticated, at this address (same CA pin and credential)?"""
        try:
            with httpx.Client(base_url=url, verify=self.verify, headers=self.headers,
                              timeout=httpx.Timeout(3, connect=2)) as c:
                c.get("/v1/ping").raise_for_status()
            return True
        except (httpx.HTTPError, OSError):
            return False

    def _prefer_first(self) -> None:
        """Move to the master's preferred address once it answers (back to the cable after a failover)."""
        self.last_prefer_check = time.monotonic()
        cur = self.current_url
        best = pick_preferred(cur, self.preferred, self._answers)
        if best == cur:
            return
        log.info("switching master address %s -> %s (preferred by the master, answering)", cur, best)
        if best not in self.urls:
            self.urls.append(best)
        self.url_index = self.urls.index(best)
        self.client.base_url = best
        self._remember_urls([])  # persist the new address as the one to try first

    def _remember_urls(self, advertised: list[str]) -> None:
        """Adopt the master's current address list and remember which one works.

        The list arrives over the pinned-CA connection from the authenticated master,
        and any new address must still present a certificate from that CA.
        """
        cur = self.current_url
        if advertised and advertised != self.preferred:
            self.preferred = list(advertised)
            self.w.preferred_urls = list(advertised)
            try:
                cfg = self.home.load()
                cfg.worker.preferred_urls = list(advertised)
                self.home.save(cfg)
            except Exception:  # noqa: BLE001 - persistence is a convenience
                log.warning("could not save the master's address preference")
        merged = list(dict.fromkeys([cur, *advertised])) if advertised else self.urls
        if merged != self.urls:
            log.info("master addresses now %s", merged)
            self.urls, self.url_index = merged, 0
        if self.w.master_url != cur or (advertised and self.w.master_urls != merged):
            self.w.master_url, self.w.master_urls = cur, merged
            try:
                cfg = self.home.load()
                cfg.worker.master_url, cfg.worker.master_urls = cur, merged
                self.home.save(cfg)
            except Exception:  # noqa: BLE001 - persistence is a convenience
                log.warning("could not save the updated master address list")

    # ------------------------------------------------------------ local controls

    @property
    def paused(self) -> bool:
        return self.pause_file.exists()

    def _take_update_result(self) -> str | None:
        """Outcome of an update the updater applied before this agent started."""
        p = self.home.run / "update.json"
        if not p.exists():
            return None
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
            p.unlink()
        except (OSError, ValueError):
            return None
        return f"updated to {r['version']}" if r.get("ok") else f"update to {r['version']} failed: {r.get('error')}"

    def _process_local_cancels(self) -> None:
        if not self.cancel_dir.is_dir():
            return
        for f in self.cancel_dir.iterdir():
            target = f.name
            with self.lock:
                hits = [aid for aid, v in self.running.items()
                        if target in ("all", aid, v["assignment"]["job_id"])]
                for aid in hits:
                    log.info("owner cancelled %s on this worker; the master will reassign it", aid)
                    self.local_cancel.add(aid)
                    self.running[aid]["cancel"].set()
            f.unlink(missing_ok=True)

    def _write_status(self) -> None:
        with self.lock:
            running = [{"attempt_id": k, "job_id": v["assignment"]["job_id"], "handler": v["assignment"]["handler"],
                        "started": v.get("started")} for k, v in self.running.items()]
        status = {"pid": os.getpid(), "ts": time.time(), "connected": self.connected, "master_url": self.current_url,
                  "paused": self.paused, "updating": (self.updating or {}).get("version"), "running": running}
        try:
            tmp = self.status_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(status), encoding="utf-8")
            os.replace(tmp, self.status_file)
        except OSError:
            pass

    # ------------------------------------------------------------ release update

    def _fetch(self, version: str, f: dict, dest: Path) -> Path:
        target = dest / f["name"]
        h = hashlib.sha256()
        with self.client.stream("GET", f"/v1/release/{version}/{f['name']}", timeout=300) as r:
            r.raise_for_status()
            with open(target, "wb") as out:
                for chunk in r.iter_bytes():
                    h.update(chunk)
                    out.write(chunk)
        if h.hexdigest() != f["sha256"]:
            target.unlink(missing_ok=True)
            raise ValueError(f"{f['name']} failed its SHA-256 check")
        return target

    def _apply_update(self) -> None:
        offer = self.updating
        version = offer["version"]
        updates = self.home.root / "updates"
        dest = updates / version
        try:
            dest.mkdir(parents=True, exist_ok=True)
            wheel = self._fetch(version, offer["wheel"], dest)
            lock = self._fetch(version, offer["lock"], dest)
        except (httpx.HTTPError, OSError, ValueError) as e:
            log.error("release %s not applied: %s", version, e)
            self.update_status = f"update to {version} failed: {e}"
            self.update_refused.add(version)
            self.updating = None
            return
        prev = next(iter(sorted((updates / __version__).glob("ovcm-*.whl"))), None) if (updates / __version__).is_dir() else None
        # Copy the updater out of the package: it must not run from files it replaces.
        script = updates / "updater.py"
        shutil.copy2(Path(__file__).resolve().parent.parent / "updater.py", script)
        plan = {"home": str(self.home.root), "python": sys.executable, "version": version, "from_version": __version__,
                "wheel": str(wheel), "lock": str(lock), "previous_wheel": str(prev) if prev else None,
                "agent_pid": os.getpid()}
        plan_path = dest / "plan.json"
        plan_path.write_text(json.dumps(plan, indent=2), encoding="utf-8")
        self.update_status = f"installing {version}"
        try:
            self.heartbeat()  # tell the master before going quiet
        except Exception:  # noqa: BLE001
            pass
        log.info("release %s verified; handing over to the updater and stopping", version)
        self.launch_updater(script, plan_path)
        self.updater_launched = True
        self.stop.set()

    def _fetch_bundle(self, sha: str, cache_dir: Path) -> Path:
        """Project snapshot by SHA-256: from the local cache if intact, else from the master."""
        cache_dir.mkdir(parents=True, exist_ok=True)
        target = cache_dir / f"{sha}.tar.gz"
        if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() == sha:
            return target
        part = target.with_suffix(".part")
        h = hashlib.sha256()
        with self.client.stream("GET", f"/v1/bundles/{sha}", timeout=600) as r:
            r.raise_for_status()
            with open(part, "wb") as out:
                for chunk in r.iter_bytes():
                    h.update(chunk)
                    out.write(chunk)
        if h.hexdigest() != sha:
            part.unlink(missing_ok=True)
            raise ValueError("project snapshot failed its SHA-256 check")
        os.replace(part, target)
        return target

    def launch_updater(self, script: Path, plan_path: Path) -> None:
        kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen([sys.executable, "-I", str(script), str(plan_path)], **kwargs)

    # ------------------------------------------------------------ main loop

    def run(self) -> None:
        self.stop_file.unlink(missing_ok=True)
        removed = cleanup_scratch(self.jobs_root, self.w.scratch_retention_s, keep=set())
        if removed:
            log.info("removed %d expired job directories from scratch", removed)
        hb = threading.Thread(target=self._heartbeat_loop, name="ovcm-heartbeat", daemon=True)
        hb.start()
        pool = threading.Thread(target=self.pool.run, name="ovcm-pool", daemon=True)
        pool.start()
        backoff = 1.0
        try:
            while not self.stop.is_set():
                if self.stop_file.exists():
                    break
                self._process_local_cancels()
                self._write_status()
                if self.updating is not None:
                    with self.lock:
                        busy = bool(self.running)
                    if not busy:
                        self._apply_update()
                        continue
                    self.stop.wait(1.0)
                    continue
                if not self.connected or self.paused:
                    self.stop.wait(0.5)
                    continue
                try:
                    r = self._post("/v1/lease")
                    r.raise_for_status()
                    for a in r.json().get("assignments", []):
                        self._start(a)
                    backoff = 1.0
                except Revoked as e:
                    self._revoked(e)
                    break
                except httpx.HTTPError as e:
                    log.warning("lease poll failed: %s", e)
                    self.stop.wait(backoff)
                    backoff = min(backoff * 2, 30)
                    continue
                self.stop.wait(1.0)
        finally:
            self.stop.set()
            self._shutdown_jobs()
            hb.join(timeout=5)
            pool.join(timeout=5)
            self.client.close()
            self.status_file.unlink(missing_ok=True)

    def _heartbeat_loop(self) -> None:
        first, backoff = True, 1.0
        while not self.stop.is_set():
            try:
                self.heartbeat(first=first)
                if not self.connected:
                    log.info("connected to master %s", self.current_url)
                first, self.connected, backoff = False, True, 1.0
                if self.w.prefer_check_s and time.monotonic() - self.last_prefer_check >= self.w.prefer_check_s:
                    self._prefer_first()
                self.stop.wait(self.heartbeat_interval)
            except Revoked as e:
                self._revoked(e)
                return
            except (httpx.HTTPError, OSError) as e:
                if self.connected:
                    log.warning("master unreachable at %s (%s); jobs keep running, retrying", self.current_url, e)
                self.connected, first = False, True
                # Try the master's other addresses (e.g. office vs home Wi-Fi) straight
                # away; back off only after a full round.
                if self._failover():
                    self.stop.wait(backoff)
                    backoff = min(backoff * 2, 30)
                else:
                    self.stop.wait(0.2)

    def _revoked(self, e: Exception) -> None:
        log.error("this node was revoked by the master (%s); stopping", e)
        self.revoked = True
        self.stop.set()

    def _start(self, a: dict) -> None:
        with self.lock:
            if a["attempt_id"] in self.running:
                return
        r = self._post(f"/v1/attempts/{a['attempt_id']}/start", json={"lease_token": a["lease_token"]})
        if r.status_code != 200:
            log.info("attempt %s not started: %s", a["attempt_id"], r.text)
            return
        cancel = threading.Event()
        t = threading.Thread(target=self._execute, args=(a, cancel), name=f"job-{a['attempt_id']}", daemon=True)
        with self.lock:
            self.running[a["attempt_id"]] = {"assignment": a, "cancel": cancel, "thread": t, "started": time.time()}
        log.info("running %s (%s) attempt %s", a["job_id"], a["handler"], a["attempt_id"])
        t.start()

    def _shutdown_jobs(self) -> None:
        with self.lock:
            items = list(self.running.values())
        for item in items:
            item["cancel"].set()
        for item in items:
            item["thread"].join(timeout=15)

    # ------------------------------------------------------------ execution

    def _execute(self, a: dict, cancel: threading.Event) -> None:
        job_dir = self.jobs_root / a["attempt_id"]
        job_dir.mkdir(parents=True, exist_ok=True)
        try:
            spec = HANDLERS.get(a["handler"])
            if spec is None or spec.kind == "master":
                outcome = Outcome("failed", error=f"handler {a['handler']} is not runnable on a worker")
            elif a["handler"] == "project.run":
                if not self.w.allow_projects:
                    outcome = Outcome("failed", error="this worker does not run project code (ovcm projects on)")
                else:
                    from .project_runner import run_project

                    outcome = run_project(job_dir, a, cancel, self._fetch_bundle, self.scratch / "cache", self.runtimes)
            elif spec.kind == "agent":
                outcome = self._run_agent_handler(a, cancel)
            else:
                outcome = run_subprocess(job_dir, a, cancel)
            if outcome.status == "cancelled" and a["attempt_id"] in self.local_cancel:
                # Cancelled by this machine's owner, not by the master: report it as a
                # failure so an idempotent job is retried on another worker.
                outcome = Outcome("failed", error="cancelled on the worker by its owner", metrics=outcome.metrics)
            elif self.stop.is_set() and outcome.status == "cancelled" and not self.revoked:
                outcome = Outcome("failed", error="agent stopped while the job was running", metrics=outcome.metrics)
            artifacts = []
            if outcome.status == "succeeded":
                try:
                    artifacts = self._upload_outputs(a, job_dir)
                except (ArtifactError, httpx.HTTPError) as e:
                    outcome = Outcome("failed", error=f"artifact upload failed: {e}", metrics=outcome.metrics)
            elif outcome.status == "failed" and a["handler"] == "project.run":
                try:  # a failed build is when its step logs matter most
                    artifacts = self._upload_outputs(a, job_dir)
                except (ArtifactError, httpx.HTTPError) as e:
                    log.warning("could not upload logs of failed project run %s: %s", a["attempt_id"], e)
            self._upload_logs(a, job_dir, outcome)
            self._complete(a, outcome, artifacts)
        except Revoked as e:
            self._revoked(e)
        except Exception as e:  # noqa: BLE001
            log.exception("attempt %s crashed in the agent", a["attempt_id"])
            try:
                self._complete(a, Outcome("failed", error=f"agent error: {e}"), [])
            except Exception:  # noqa: BLE001
                pass
        finally:
            with self.lock:
                self.running.pop(a["attempt_id"], None)
            self.local_cancel.discard(a["attempt_id"])

    def _put(self, a: dict, rel: str, path: Path, sha: str) -> None:
        with open(path, "rb") as fh:
            r = self.client.put(
                f"/v1/attempts/{a['attempt_id']}/artifacts/{rel}", content=fh,
                headers={"X-OVCM-Lease": a["lease_token"], "X-OVCM-SHA256": sha,
                         "Content-Length": str(path.stat().st_size)},
                timeout=300,
            )
        if r.status_code == 403:
            raise Revoked("revoked")
        if r.status_code != 200:
            raise ArtifactError(f"upload of {rel} refused ({r.status_code}): {r.text}")

    def _upload_outputs(self, a: dict, job_dir: Path) -> list[dict]:
        out = job_dir / "out"
        if not out.exists():
            return []
        uploaded = []
        for rel, path, sha, size in collect_outputs(out, MAX_OUTPUT_FILE, MAX_OUTPUT_TOTAL):
            self._put(a, f"out/{rel}", path, sha)
            uploaded.append({"path": f"out/{rel}", "sha256": sha, "size": size})
        return uploaded

    def _upload_logs(self, a: dict, job_dir: Path, outcome: Outcome) -> None:
        if outcome.status == "cancelled":
            return
        for name in ("stdout.log", "stderr.log"):
            p = job_dir / name
            if not p.exists() or p.stat().st_size == 0:
                continue
            if p.stat().st_size > MAX_LOG_BYTES:  # keep the tail only
                with open(p, "rb") as fh:
                    fh.seek(-MAX_LOG_BYTES, os.SEEK_END)
                    tail = fh.read()
                p = job_dir / f"{name}.tail"
                p.write_bytes(tail)
            sha = hashlib.sha256(p.read_bytes()).hexdigest()
            try:
                self._put(a, f"logs/{name}", p, sha)
            except (ArtifactError, httpx.HTTPError) as e:
                log.warning("could not upload %s for %s: %s", name, a["attempt_id"], e)

    def _complete(self, a: dict, outcome: Outcome, artifacts: list[dict]) -> None:
        body = {"lease_token": a["lease_token"], "status": outcome.status, "result": outcome.result,
                "error": outcome.error, "metrics": outcome.metrics, "artifacts": artifacts,
                "retryable": outcome.retryable}
        delay = 1.0
        deadline = time.monotonic() + 600
        while True:
            try:
                r = self._post(f"/v1/attempts/{a['attempt_id']}/complete", json=body)
                if r.status_code == 200:
                    log.info("attempt %s reported %s -> %s", a["attempt_id"], outcome.status, r.json().get("status"))
                    return
                if r.status_code in (404, 409):
                    log.warning("result for %s refused as stale: %s", a["attempt_id"], r.text)
                    return
                log.warning("complete for %s failed (%s): %s", a["attempt_id"], r.status_code, r.text)
            except httpx.HTTPError as e:
                log.warning("complete for %s failed: %s; will retry", a["attempt_id"], e)
            if time.monotonic() > deadline:
                log.error("giving up reporting %s; the master will expire the lease", a["attempt_id"])
                return
            time.sleep(delay)
            delay = min(delay * 2, 30)

    def _run_agent_handler(self, a: dict, cancel: threading.Event) -> Outcome:
        if a["handler"] != "benchmark.network":
            return Outcome("failed", error="unknown agent handler")
        p = a["parameters"]
        t0 = time.monotonic()
        rtts = []
        for _ in range(p["pings"]):
            s = time.perf_counter()
            self.client.get("/v1/ping").raise_for_status()
            rtts.append((time.perf_counter() - s) * 1000)
            if cancel.is_set():
                return Outcome("cancelled")
        size = p["size_mib"] * 1024 * 1024
        h = hashlib.sha256()
        got = 0
        s = time.perf_counter()
        with self.client.stream("GET", "/v1/net/download", params={"size_mib": p["size_mib"]}, timeout=300) as r:
            r.raise_for_status()
            for chunk in r.iter_bytes():
                h.update(chunk)
                got += len(chunk)
                if cancel.is_set():
                    return Outcome("cancelled")
        down_s = time.perf_counter() - s
        block = hashlib.sha256(b"ovcm-up").digest() * 32768

        def gen():
            sent = 0
            while sent < size:
                n = min(len(block), size - sent)
                yield block[:n]
                sent += n

        s = time.perf_counter()
        r = self.client.post("/v1/net/upload", content=gen(), timeout=300)
        r.raise_for_status()
        up_s = time.perf_counter() - s
        rtts.sort()
        from ..master.app import expected_net_sha  # same deterministic payload definition

        ok = got == size and h.hexdigest() == expected_net_sha(size) and r.json()["bytes"] == size
        result = {
            "size_mib": p["size_mib"], "rtt_ms_median": rtts[len(rtts) // 2], "rtt_ms_min": rtts[0],
            "download_mbit_s": size * 8 / down_s / 1e6 if down_s else None,
            "upload_mbit_s": size * 8 / up_s / 1e6 if up_s else None,
            "integrity_ok": ok, "elapsed_s": time.monotonic() - t0,
        }
        if not ok:
            return Outcome("failed", result=result, error="network payload integrity check failed")
        return Outcome("succeeded", result=result, metrics={"wall_s": round(time.monotonic() - t0, 4)})
