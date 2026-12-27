"""Master initialisation and the long-running master process."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import signal
import socket
import threading
import time
from pathlib import Path

import psutil
import uvicorn

from .. import __version__
from ..artifacts import ArtifactStore
from ..config import Config, Home, MasterConfig
from ..security import (cert_fingerprint, cert_not_after, create_ca, hash_token, issue_server_cert, new_token)
from . import scheduler
from .app import build_admin_app, build_worker_app
from .db import Database
from .service import MasterService

log = logging.getLogger("ovcm.master")


def ledger_path(home: Home) -> Path:
    # The ledger always lives in the home directory (internal disk); only bulk
    # artifacts go to the configurable data directory.
    return home.root / "ledger.sqlite"


def init_master(home: Home, name: str, advertise: list[str], data_dir: Path, port: int, admin_port: int) -> Config:
    home.ensure_dirs()
    if not (home.secrets / "ca.key").exists():
        ca_key, ca_pem = create_ca(f"OVCM CA ({name})")
        home.write_secret("ca.key", ca_key)
        home.write_secret("ca.pem", ca_pem)
    issue_server_certificate(home, advertise)
    if not (home.secrets / "admin_token").exists():
        home.write_secret("admin_token", new_token(32))
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config(role="master", name=name, master=MasterConfig(
        advertise=advertise, port=port, admin_port=admin_port, data_dir=str(data_dir)))
    home.save(cfg)
    Database(ledger_path(home)).close()  # create and migrate the ledger now
    return cfg


def issue_server_certificate(home: Home, advertise: list[str]) -> None:
    ca_key = (home.secrets / "ca.key").read_bytes()
    ca_pem = (home.secrets / "ca.pem").read_bytes()
    key, pem = issue_server_cert(ca_key, ca_pem, advertise)
    home.write_secret("server.key", key)
    home.write_secret("server.pem", pem)


def master_urls(cfg: MasterConfig) -> list[str]:
    return [f"https://{h}:{cfg.port}" for h in cfg.advertise]


def is_ip(addr: str) -> bool:
    try:
        ipaddress.ip_address(addr)
        return True
    except ValueError:
        return False


def local_addresses() -> set[str]:
    """IP addresses currently assigned to this machine (changes with the Wi-Fi network)."""
    out = set()
    for addrs in psutil.net_if_addrs().values():
        for a in addrs:
            if a.family in (socket.AF_INET, socket.AF_INET6):
                out.add(a.address.split("%")[0])
    return out


def bindable(addr: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in addr else socket.AF_INET
    s = socket.socket(family, socket.SOCK_STREAM)
    try:
        s.bind((addr, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def listen_targets(cfg: MasterConfig, present: set[str]) -> list[str]:
    """Advertised IPs this machine has right now. Hostnames are never bind targets."""
    return [a for a in cfg.advertise if is_ip(a) and a in present]


class _Server(uvicorn.Server):
    # Signals are handled once for both listeners in ``run_master``.
    @contextlib.contextmanager
    def capture_signals(self):
        yield


def pool_settings(home: Home, fallback: MasterConfig):
    """Pool settings re-read from the config file (`ovcm pool dir ...` needs no restart)."""
    def read() -> dict:
        try:
            m = home.load().master or fallback
        except Exception:  # noqa: BLE001 - keep the last good values
            m = fallback
        return {"pool_dir": m.pool_dir, "replicas": m.pool_replicas, "staging_mib": m.pool_staging_mib,
                "worker_quota_mib": m.pool_worker_quota_mib, "master_quota_mib": m.pool_master_quota_mib}
    return read


def build_service(home: Home, cfg: MasterConfig) -> MasterService:
    from .pool import PoolService

    db = Database(ledger_path(home))
    store = ArtifactStore(Path(cfg.data_dir) / "artifacts")
    svc = MasterService(
        db, store, heartbeat_interval_s=cfg.heartbeat_interval_s, heartbeat_timeout_s=cfg.heartbeat_timeout_s,
        lease_seconds=cfg.lease_seconds, headroom_mib=cfg.headroom_mib, node_headroom_mib=cfg.node_headroom_mib,
        max_artifact_bytes=cfg.max_artifact_bytes, max_attempt_artifact_bytes=cfg.max_attempt_artifact_bytes,
    )
    svc.pool = PoolService(db, Path(cfg.data_dir), home.secrets / "pool.key", pool_settings(home, cfg),
                           cfg.heartbeat_timeout_s)
    return svc


def run_master(home: Home, *, ready: threading.Event | None = None, stop_event: threading.Event | None = None) -> None:
    cfg_all = home.load()
    cfg = cfg_all.master
    assert cfg is not None
    svc = build_service(home, cfg)
    svc.projects = lambda: (home.load().master.projects or {})  # re-read: `ovcm project add` needs no restart
    info = svc.reconcile_on_start()
    log.info("master %s starting; %s active attempt(s) given reconnect grace", __version__, info["active_attempts"])

    ca_pem = (home.secrets / "ca.pem").read_text(encoding="ascii")
    fingerprint = cert_fingerprint(ca_pem)
    stop = stop_event or threading.Event()
    stop_file = home.run / "master.stop"
    stop_file.unlink(missing_ok=True)

    # The advertised address list can change while running (`ovcm network add`), so
    # it is re-read from the config file on every network check.
    current = {"cfg": cfg}
    resync = threading.Event()  # set by `ovcm network add/remove` through the admin API
    served: dict[str, tuple[_Server, asyncio.Task]] = {}

    def current_urls() -> list[str]:
        return master_urls(current["cfg"])

    def invite_factory(expires_s: int) -> dict:
        return svc.create_invite(expires_s, current_urls(), ca_pem, fingerprint)

    def network_status() -> dict:
        c = current["cfg"]
        present = local_addresses()
        return {"advertise": c.advertise, "labels": c.labels, "port": c.port,
                "present": [a for a in c.advertise if a in present],
                "listening": sorted(served), "urls": current_urls()}

    worker_app = build_worker_app(svc, master_urls=current_urls)
    admin_app = build_admin_app(
        svc, admin_token_hash=hash_token(home.read_secret("admin_token").strip()),
        invite_factory=invite_factory, shutdown=stop.set, admin_port=cfg.admin_port,
        network_status=network_status, network_resync=resync.set,
        master_name=lambda: home.load().name,
    )
    admin_server = _Server(uvicorn.Config(admin_app, host="127.0.0.1", port=cfg.admin_port, lifespan="off",
                                          log_level="warning", access_log=False, timeout_graceful_shutdown=5))

    def worker_server(addr: str) -> _Server:
        return _Server(uvicorn.Config(worker_app, host=addr, port=cfg.port, lifespan="off",
                                      ssl_keyfile=str(home.secrets / "server.key"),
                                      ssl_certfile=str(home.secrets / "server.pem"),
                                      log_level="warning", access_log=False, timeout_graceful_shutdown=5))

    async def serve_worker(addr: str, server: _Server) -> None:
        try:
            await server.serve()
        except (SystemExit, Exception):  # uvicorn exits the process on bind errors; contain it
            log.warning("worker listener on %s:%s stopped unexpectedly", addr, cfg.port)
        finally:
            if served.get(addr, (None,))[0] is server:
                served.pop(addr, None)

    def sync_listeners() -> None:
        try:
            fresh = home.load().master
            if fresh is not None:
                current["cfg"] = fresh
        except Exception:  # noqa: BLE001 - keep the last good config
            log.warning("could not re-read config; keeping the previous address list")
        targets = listen_targets(current["cfg"], local_addresses())
        for addr in targets:
            if addr not in served:
                if not bindable(addr, cfg.port):
                    log.warning("cannot listen on %s:%s (port in use?)", addr, cfg.port)
                    continue
                s = worker_server(addr)
                served[addr] = (s, asyncio.get_running_loop().create_task(serve_worker(addr, s)))
                label = current["cfg"].labels.get(addr)
                log.info("worker API listening on https://%s:%s%s", addr, cfg.port, f" ({label})" if label else "")
        for addr in list(served):
            if addr not in targets:
                log.info("address %s left this machine (network change); closing its listener", addr)
                served.pop(addr)[0].should_exit = True
        if not targets:
            log.warning("none of the advertised addresses %s is on this machine right now; "
                        "workers cannot connect until it joins one of those networks "
                        "(add this network with `ovcm network add <ip> --label <name>`)",
                        current["cfg"].advertise)

    def pool_loop() -> None:
        while not stop.is_set():
            try:
                svc.pool.tick()
            except Exception:  # noqa: BLE001 - keep the loop alive, but say so
                log.exception("pool pass failed")
            stop.wait(max(0.2, min(2.0, cfg.scheduler_interval_s * 2)))

    def background() -> None:
        pool_thread = threading.Thread(target=pool_loop, name="ovcm-pool", daemon=True)
        pool_thread.start()
        last_prune = 0.0
        while not stop.is_set():
            try:
                svc.reap()
                if svc.expire_queued():
                    log.info("cancelled queued jobs no worker started in time")
                if time.monotonic() - last_prune >= 600:
                    last_prune = time.monotonic()
                    n, size = svc.prune_bundles()
                    if n:
                        log.info("deleted %d finished runs' snapshots (%.0f MiB)", n, size / 2**20)
                scheduler.schedule_once(svc.db, heartbeat_timeout=cfg.heartbeat_timeout_s,
                                        headroom_mib=cfg.headroom_mib, lease_seconds=cfg.lease_seconds,
                                        node_headroom=cfg.node_headroom_mib,
                                        start_stagger_s=cfg.start_stagger_s)
            except Exception:  # noqa: BLE001 - keep the loop alive, but say so
                log.exception("scheduler pass failed")
            if stop_file.exists():
                stop.set()
            stop.wait(cfg.scheduler_interval_s)
        svc.pool.close()
        pool_thread.join(timeout=10)

    async def main() -> None:
        loop_thread = threading.Thread(target=background, name="ovcm-scheduler", daemon=True)
        loop_thread.start()

        async def watch() -> None:
            last = time.monotonic()  # the first sync runs just before gather below
            while not stop.is_set():
                if resync.is_set() or time.monotonic() - last >= current["cfg"].network_poll_s:
                    resync.clear()
                    sync_listeners()
                    last = time.monotonic()
                await asyncio.sleep(0.25)
            log.info("stopping: closing listeners")
            svc.pool.close()  # release workers' long polls
            admin_server.should_exit = True
            for s, _ in list(served.values()):
                s.should_exit = True
            await asyncio.gather(*(t for _, t in list(served.values())), return_exceptions=True)

        async def announce() -> None:
            # Ready once the dashboard is up and every listener started in the first pass is up.
            await asyncio.sleep(0)
            while not (admin_server.started and all(s.started for s, _ in served.values())):
                if stop.is_set():
                    return
                await asyncio.sleep(0.05)
            log.info("dashboard on http://127.0.0.1:%s", cfg.admin_port)
            (home.run / "master.ready").write_text(str(time.time()), encoding="ascii")
            if ready:
                ready.set()

        sync_listeners()
        await asyncio.gather(watch(), announce(), admin_server.serve())
        stop.set()
        loop_thread.join(timeout=15)

    def on_signal(signum, frame):  # noqa: ARG001
        stop.set()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, on_signal)
        signal.signal(signal.SIGTERM, on_signal)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, on_signal)
    try:
        asyncio.run(main())
    finally:
        (home.run / "master.ready").unlink(missing_ok=True)
        stop_file.unlink(missing_ok=True)
        svc.db.close()
        log.info("master stopped")


def certificate_status(home: Home) -> dict:
    pem = (home.secrets / "server.pem").read_bytes()
    from ..security import cert_sans

    return {"sans": cert_sans(pem), "not_after": cert_not_after(pem).isoformat(),
            "ca_fingerprint_sha256": cert_fingerprint((home.secrets / "ca.pem").read_bytes())}
