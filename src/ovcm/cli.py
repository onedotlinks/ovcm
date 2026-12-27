"""``ovcm`` command line."""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

from . import API_VERSION, __version__, preflight, telemetry
from .config import Config, Home, WorkerConfig

EXIT_PREFLIGHT = 3


# ------------------------------------------------------------------ helpers

def parse_duration(text: str) -> int:
    m = re.fullmatch(r"(\d+)\s*([smhd]?)", text.strip().lower())
    if not m:
        raise argparse.ArgumentTypeError(f"bad duration {text!r} (use e.g. 900s, 15m, 1h)")
    return int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def out(args, data, text: str | None = None) -> None:
    if args.json:
        print(json.dumps(data, indent=2, default=str))
    else:
        print(text if text is not None else json.dumps(data, indent=2, default=str))


def table(rows: list[list], headers: list[str]) -> str:
    rows = [[("" if c is None else str(c)) for c in r] for r in rows]
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    line = lambda r: "  ".join(c.ljust(w) for c, w in zip(r, widths))  # noqa: E731
    return "\n".join([line(headers), line(["-" * w for w in widths]), *(line(r) for r in rows)])


def setup_logging(home: Home, role: str, verbose: bool) -> None:
    home.logs.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fh = logging.handlers.RotatingFileHandler(home.logs / f"{role}.log", maxBytes=5 * 2**20, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.handlers[:] = [fh]
    if sys.stderr is not None:  # pythonw (auto-start) has no console
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.handlers.append(sh)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def require_preflight(home: Home, data_dir: Path | None = None) -> None:
    fails = preflight.blocking(preflight.run(home.root, data_dir))
    if fails:
        for c in fails:
            print(f"PREFLIGHT FAIL  {c.name}: {c.detail}", file=sys.stderr)
            logging.getLogger("ovcm").error("preflight refused to start: %s: %s", c.name, c.detail)
        raise SystemExit(EXIT_PREFLIGHT)


def default_budgets() -> tuple[int, int]:
    f = telemetry.facts()
    slots = max(1, (f["cpu_physical"] or 2) - 1)
    total = f["memory_total_mib"]
    mem = max(1024, min(total // 2, total - 5 * 1024))
    return slots, mem


class AdminClient:
    def __init__(self, home: Home):
        import httpx

        cfg = home.load()
        if cfg.role != "master":
            raise SystemExit("this command runs on the master")
        self.cfg = cfg
        self.http = httpx.Client(
            base_url=f"http://127.0.0.1:{cfg.master.admin_port}", timeout=60,
            headers={"Authorization": f"Bearer {home.read_secret('admin_token').strip()}"},
        )

    def call(self, method: str, path: str, **kw):
        import httpx

        try:
            r = self.http.request(method, path, **kw)
        except httpx.ConnectError:
            raise SystemExit("master is not running (start it with `ovcm start`)") from None
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
            except ValueError:
                detail = r.text
            raise SystemExit(f"error {r.status_code}: {detail}")
        return r


def _mib(v) -> str:
    return "-" if v is None else f"{v / 1024:.1f}G"


# ------------------------------------------------------------------ commands

def cmd_version(args, home):
    out(args, {"version": __version__, "api_version": API_VERSION, "python": sys.version.split()[0]},
        f"ovcm {__version__} (API v{API_VERSION}, Python {sys.version.split()[0]})")


def cmd_preflight(args, home):
    data_dir = Path(args.data_dir) if args.data_dir else None
    checks = preflight.run(home.root, data_dir, role=args.role, advertise=args.advertise,
                           port=args.port, master_urls=split_urls(args.master))
    if args.json:
        print(json.dumps(preflight.as_dicts(checks), indent=2))
    else:
        for c in checks:
            print(f"{c.status.upper():5}  {c.name:16} {c.detail}")
    if preflight.blocking(checks):
        raise SystemExit(EXIT_PREFLIGHT)


def cmd_init(args, home):
    if home.exists() and not args.force:
        cfg = home.load()
        raise SystemExit(f"{home.config_path} already configures this machine as {cfg.role} {cfg.name!r}; "
                         "re-run with --force to overwrite the configuration (secrets are kept)")
    if args.role == "master":
        if not args.advertise:
            raise SystemExit("--advertise <LAN-IP or hostname> is required for a master")
        data_dir = Path(args.data_dir) if args.data_dir else home.root / "data"
        require_preflight(home, data_dir)
        from .master.server import init_master

        # "192.168.1.10" or labelled "home=192.168.1.10,office=192.168.2.10"
        advertise, labels = [], {}
        for entry in (a.strip() for a in args.advertise.split(",")):
            if not entry:
                continue
            label, _, addr = entry.rpartition("=")
            advertise.append(addr.strip())
            if label.strip():
                labels[addr.strip()] = label.strip()
        cfg = init_master(home, args.name, advertise, data_dir, args.port, args.admin_port)
        if labels:
            cfg.master.labels = labels
            home.save(cfg)
        out(args, cfg.model_dump(), f"Initialised master {args.name!r} in {home.root}\n"
            + "".join(f"  worker API  https://{a}:{args.port}" + (f"  ({labels[a]})" if a in labels else "") + "\n"
                      for a in advertise) +
            f"  dashboard   http://127.0.0.1:{args.admin_port}  (admin token: {home.secrets / 'admin_token'})\n"
            f"  artifacts   {data_dir / 'artifacts'}\nNext: ovcm start")
    else:
        urls = split_urls(args.master)
        if not urls:
            raise SystemExit("--master https://<master-address>:<port> is required for a worker "
                             "(repeat it, or comma-separate, for the master's home and office addresses)")
        data_dir = Path(args.data_dir) if args.data_dir else home.root / "scratch"
        require_preflight(home, data_dir)
        slots, mem = default_budgets()
        home.ensure_dirs()
        prior = home.load().worker if home.exists() else None
        cfg = Config(role="worker", name=args.name, worker=WorkerConfig(
            master_url=urls[0], master_urls=urls, data_dir=str(data_dir),
            cpu_slots=args.cpu_slots or slots, memory_mib=args.memory_mib or mem,
            scratch_mib=args.scratch_mib, is_master_host=args.master_host,
            # Keep the enrolment across re-init (e.g. the master's IP changed) while the credential exists.
            node_id=prior.node_id if prior and (home.secrets / "node.json").exists() else None,
        ))
        data_dir.mkdir(parents=True, exist_ok=True)
        home.save(cfg)
        w = cfg.worker
        out(args, cfg.model_dump(), f"Initialised worker {args.name!r} in {home.root}\n"
            f"  master      {', '.join(w.all_urls())}\n  budgets     {w.cpu_slots} CPU slot(s), {w.memory_mib} MiB memory, "
            f"{w.scratch_mib} MiB scratch (upper limits; real free memory is checked per job)\n"
            f"  scratch     {data_dir}\nNext: ovcm join --invite-file <invite.json>")


def cmd_join(args, home):
    from .agent.agent import join

    data = join(home, Path(args.invite_file))
    out(args, {"node_id": data["node_id"], "master_version": data.get("master_version")},
        f"Enrolled as node {data['node_id']}. The invite is now used up; you can delete {args.invite_file}.\n"
        "Next: ovcm start")


def _pid_file(home: Home, role: str) -> Path:
    return home.run / f"{role}.pid"


def _running_pid(home: Home, role: str) -> int | None:
    p = _pid_file(home, role)
    if not p.exists():
        return None
    try:
        pid = int(p.read_text().strip())
        proc = psutil.Process(pid)
        if "ovcm" in " ".join(proc.cmdline()).lower():
            return pid
    except (ValueError, psutil.Error):
        pass
    return None


def cmd_start(args, home):
    cfg = home.load()
    role = cfg.role
    if (pid := _running_pid(home, role)) is not None:
        raise SystemExit(f"ovcm {role} is already running (pid {pid})")
    data_dir = Path(cfg.master.data_dir if role == "master" else cfg.worker.data_dir)
    if not args.detach:
        setup_logging(home, role, args.verbose)  # before preflight, so an auto-start refusal is logged
    require_preflight(home, data_dir)
    if args.detach:
        home.logs.mkdir(parents=True, exist_ok=True)
        kwargs: dict = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        with open(home.logs / f"{role}.console.log", "ab") as log_fh:
            proc = subprocess.Popen([sys.executable, "-m", "ovcm", "--home", str(home.root), "start"],
                                    stdin=subprocess.DEVNULL, stdout=log_fh, stderr=log_fh, **kwargs)
        print(f"started ovcm {role} in the background (pid {proc.pid}); logs in {home.logs}")
        return
    home.run.mkdir(parents=True, exist_ok=True)
    _pid_file(home, role).write_text(str(os.getpid()))
    try:
        if role == "master":
            from .master.server import run_master

            run_master(home)
        else:
            from .agent.agent import Agent

            agent = Agent(home)
            agent.run()
            if agent.revoked:
                raise SystemExit(4)
    finally:
        _pid_file(home, role).unlink(missing_ok=True)


def cmd_stop(args, home):
    cfg = home.load()
    role = cfg.role
    pid = _running_pid(home, role)
    if pid is None:
        print(f"ovcm {role} is not running")
        return
    if getattr(args, "drain", False) and role == "worker":
        was_paused = (home.run / "worker.paused").exists()
        (home.run / "worker.paused").write_text("paused for stop --drain")
        print("taking no new work; waiting for running jobs to finish (Ctrl+C to give up)...")
        while _worker_status(home).get("running"):
            time.sleep(1)
        if not was_paused:
            (home.run / "worker.paused").unlink(missing_ok=True)
    (home.run / f"{role}.stop").write_text("stop")
    try:
        psutil.Process(pid).wait(timeout=args.timeout)
        print(f"ovcm {role} stopped")
    except psutil.TimeoutExpired:
        print(f"ovcm {role} did not stop within {args.timeout}s; terminating pid {pid}")
        psutil.Process(pid).terminate()
    except psutil.NoSuchProcess:
        print(f"ovcm {role} stopped")


def _worker_status(home: Home) -> dict:
    p = home.run / "worker.status.json"
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return st if time.time() - st.get("ts", 0) < 30 else {}


def cmd_restart(args, home):
    cfg = home.load()
    if _running_pid(home, cfg.role) is not None:
        cmd_stop(args, home)
    args.detach = True
    cmd_start(args, home)


def cmd_status(args, home):
    cfg = home.load()
    from . import autostart

    pid = _running_pid(home, cfg.role)
    data: dict = {"role": cfg.role, "name": cfg.name, "running": pid is not None, "pid": pid,
                  "autostart": autostart.status(cfg.role)}
    lines = [f"{cfg.role} {cfg.name!r}: " + (f"running (pid {pid})" if pid else "not running"),
             f"auto-start at sign-in: {'on' if data['autostart'] else 'off'}"]
    if cfg.role == "worker":
        st = _worker_status(home)
        data.update(paused=(home.run / "worker.paused").exists(), auto_update=cfg.worker.auto_update,
                    connected=st.get("connected"), master_url=st.get("master_url"),
                    updating=st.get("updating"), jobs=st.get("running", []))
        lines += [f"paused: {'yes (no new work)' if data['paused'] else 'no'}",
                  f"accepts pushed releases: {'yes' if cfg.worker.auto_update else 'no'}",
                  f"master: {st.get('master_url') or '-'} ({'connected' if st.get('connected') else 'not connected'})"]
        if st.get("updating"):
            lines.append(f"updating to {st['updating']}")
        lines.append(f"jobs running here: {len(data['jobs'])}")
        for j in data["jobs"]:
            lines.append(f"  {j['job_id']}  {j['handler']}  attempt {j['attempt_id']}"
                         + (f"  {time.time() - j['started']:.0f}s" if j.get("started") else ""))
    out(args, data, "\n".join(lines))


def _require_worker(home: Home):
    cfg = home.load()
    if cfg.role != "worker":
        raise SystemExit("this command runs on a worker")
    return cfg


def cmd_pause(args, home):
    _require_worker(home)
    home.run.mkdir(parents=True, exist_ok=True)
    (home.run / "worker.paused").write_text("paused by owner")
    print("paused: this worker finishes its current jobs and takes no new work (ovcm resume to undo)")


def cmd_resume(args, home):
    _require_worker(home)
    (home.run / "worker.paused").unlink(missing_ok=True)
    print("resumed: this worker accepts work again")


def cmd_work(args, home):
    cfg = _require_worker(home)
    if args.action == "list":
        st = _worker_status(home)
        jobs = st.get("running", [])
        out(args, jobs, table([[j["job_id"], j["handler"], j["attempt_id"],
                                f"{time.time() - j['started']:.0f}s" if j.get("started") else "-"] for j in jobs],
                              ["JOB", "HANDLER", "ATTEMPT", "RUNNING FOR"]) if jobs else
            ("No jobs running here." if st else "The worker is not running."))
    elif args.action == "cancel":
        if not args.target:
            raise SystemExit("usage: ovcm work cancel <job-id|attempt-id|all>")
        d = home.run / "cancel"
        d.mkdir(parents=True, exist_ok=True)
        (d / args.target).write_text("cancel")
        print(f"asked the worker to stop {args.target}; the master will give the job to another worker "
              "if it can be retried")
    elif args.action == "clean":
        from .agent.runner import cleanup_scratch

        keep = {j["attempt_id"] for j in _worker_status(home).get("running", [])}
        n = cleanup_scratch(Path(cfg.worker.data_dir) / "jobs", 0, keep)
        print(f"deleted {n} finished job folder(s) from scratch ({len(keep)} running job folder(s) kept)")


def cmd_leave(args, home):
    cfg = _require_worker(home)
    if not args.yes:
        raise SystemExit("this unenrols the worker; it needs a new invite to rejoin. Re-run with --yes")
    import httpx

    from . import autostart
    from .agent.agent import ssl_context

    cred = home.read_secret_json("node.json")
    told = False
    for url in cfg.worker.all_urls():
        try:
            with httpx.Client(base_url=url, verify=ssl_context(home.read_secret("ca.pem")),
                              timeout=httpx.Timeout(15, connect=5)) as c:
                r = c.post("/v1/leave", headers={"Authorization": f"Bearer {cred['node_id']}.{cred['credential']}"})
            told = r.status_code in (200, 401, 403)
            break
        except httpx.HTTPError:
            continue
    if _running_pid(home, "worker") is not None:
        args.timeout = 30
        args.drain = False
        cmd_stop(args, home)
    (home.secrets / "node.json").unlink(missing_ok=True)
    cfg.worker.node_id = None
    home.save(cfg)
    autostart.disable("worker")
    print("left the master" + ("" if told else " (the master could not be reached: remove this node there with "
                                               "`ovcm node remove <name>`)")
          + ". OVCM is still installed; uninstall.ps1 removes it.")


def cmd_autoupdate(args, home):
    cfg = _require_worker(home)
    if args.state:
        cfg.worker.auto_update = args.state == "on"
        home.save(cfg)
    print(f"accept releases pushed by the master: {'on' if cfg.worker.auto_update else 'off'}"
          + (" (takes effect within a heartbeat)" if args.state else ""))


def cmd_autostart(args, home):
    cfg = home.load()
    from . import autostart

    if args.action == "enable":
        where = autostart.enable(home.root, cfg.role)
        print(f"OVCM {cfg.role} will start automatically when you sign in.\n  {where}")
    elif args.action == "disable":
        print("auto-start removed" if autostart.disable(cfg.role) else "auto-start was not enabled")
    else:
        st = autostart.status(cfg.role)
        out(args, {"enabled": bool(st), "entry": st}, f"auto-start: {'on: ' + st if st else 'off'}")


def cmd_node(args, home):
    client = AdminClient(home)
    if args.action == "remove":
        if not args.node:
            raise SystemExit("usage: ovcm node remove <name-or-id>")
        client.call("POST", f"/admin/v1/nodes/{args.node}/remove")
        print(f"{args.node}: removed. Its credential is refused from now on, running work goes to other workers, "
              "its history stays in the offload monitor, and the name can be enrolled again with a new invite.")
    else:
        cmd_nodes(args, home)


def cmd_rename(args, home):
    cfg = home.load()
    cfg.name = args.new_name
    home.save(cfg)
    print(f"this {cfg.role} is now named {args.new_name!r}"
          + (" (a worker's name on the master changes only when it re-enrols)" if cfg.role == "worker" else ""))


def cmd_release(args, home):
    cfg = home.load()
    if cfg.role != "master":
        raise SystemExit("releases are published and pushed from the master")
    from .master import releases

    root = Path(cfg.master.data_dir) / "releases"
    if args.action == "publish":
        if not args.arg:
            raise SystemExit("usage: ovcm release publish <OneDot-OVCM-vX.Y.Z.zip>")
        try:
            m = releases.publish(Path(args.arg), root)
        except releases.ReleaseError as e:
            raise SystemExit(f"not published: {e}") from None
        print(f"published {m['version']} (wheel + Windows/macOS locks verified against the bundle's SHA256SUMS).\n"
              f"Push it with: ovcm release push {m['version']} --all   (or --node <name>)")
        return
    client = AdminClient(home)
    if args.action == "push":
        if not args.arg:
            raise SystemExit("usage: ovcm release push <version> (--all | --node <name> ...)")
        if not args.all and not args.node:
            raise SystemExit("say which workers: --all, or --node <name> (repeatable)")
        r = client.call("POST", "/admin/v1/releases/push",
                        json={"version": args.arg, "nodes": None if args.all else args.node}).json()
        print(f"pushed {r['version']} to {len(r['nodes'])} worker(s). Each finishes its current jobs, installs, "
              "restarts and reports back: watch `ovcm release list` or the dashboard.")
        return
    if args.action == "cancel":
        client.call("POST", "/admin/v1/releases/cancel", json={"nodes": args.node or None})
        print("push cancelled for " + (", ".join(args.node) if args.node else "all workers")
              + " (a worker already installing finishes that install)")
        return
    st = client.call("GET", "/admin/v1/releases").json()
    rows = [[n["name"], n["agent_version"] or "-", n["target_version"] or "-", n["update_status"] or "-",
             {True: "yes", False: "NO", None: "?"}[n["auto_update"]]] for n in st["nodes"]]
    pub = ", ".join(m["version"] for m in st["published"]) or "none"
    out(args, st, f"master runs {st['master_version']}; published releases: {pub}\n"
        + (table(rows, ["WORKER", "RUNNING", "PUSHED", "STATUS", "ACCEPTS PUSH"]) if rows else "no workers"))


def _project_table(pr) -> str:
    steps = "\n".join(f"    {st.name:<14} {' '.join(st.argv)}" + ("   (skipped when the dependency cache matches)" if st.kind == "install" else "")
                      + (f"   (reserves {st.memory_mib} MiB)" if st.memory_mib else "")
                      for st in pr.steps)
    pipes = "\n".join(f"    {k:<14} {' -> '.join(v)}" for k, v in pr.pipelines.items()) or "    (none)"
    return (f"{pr.name}: {pr.path}\n  snapshot: git-{pr.snapshot} files from the working tree (.env files never included)\n"
            f"  runtimes: {pr.runtimes or '-'}   resources: {pr.cpu_slots} slot(s), reserve {pr.memory_mib} MiB, "
            f"stop above {pr.memory_limit_mib} MiB, timeout {pr.timeout_seconds}s\n"
            f"  steps (exact commands, no shell):\n{steps}\n  pipelines:\n{pipes}\n"
            f"  returned folders: {', '.join(pr.artifacts) or '-'}")


def cmd_project(args, home):
    cfg = home.load()
    if cfg.role != "master":
        raise SystemExit("projects are registered on the master")
    from .projects import Project

    projects = cfg.master.projects
    if args.action == "add":
        if not (args.name and args.file):
            raise SystemExit("usage: ovcm project add <name> --file <project.json> [--path <repo>]")
        data = json.loads(Path(args.file).read_text(encoding="utf-8"))
        data["name"] = args.name
        if args.path:
            data["path"] = args.path
        try:
            pr = Project.model_validate(data)
        except ValueError as e:
            raise SystemExit(f"not registered: {e}") from None
        if not (Path(pr.path) / ".git").exists():
            raise SystemExit(f"{pr.path} is not a git repository")
        projects[pr.name] = pr.model_dump()
        home.save(cfg)
        print("registered (review these commands: only they can run on workers)\n" + _project_table(pr))
    elif args.action == "remove":
        if projects.pop(args.name or "", None) is None:
            raise SystemExit(f"no project {args.name!r}")
        home.save(cfg)
        print(f"removed project {args.name}")
    elif args.action == "show":
        if args.name not in projects:
            raise SystemExit(f"no project {args.name!r}")
        out(args, projects[args.name], _project_table(Project.model_validate(projects[args.name])))
    else:
        out(args, projects, "\n\n".join(_project_table(Project.model_validate(v)) for v in projects.values())
            or "No projects registered. ovcm project add <name> --file <project.json>")


def render_project_job(job: dict) -> str:
    lines = [render_job(job).split("\nresult:")[0]]
    a = job["attempts_detail"][-1] if job["attempts_detail"] else None
    res = (job.get("result") or {}).get("value") or (a or {}).get("result")
    if res:
        g = res.get("git") or {}
        lines.append(f"snapshot: {g.get('branch')} @ {str(g.get('head'))[:10]}"
                     + (" + uncommitted changes" if g.get("uncommitted_changes") else "")
                     + f"; {res.get('files')} files; dependency cache: {res.get('cache') or '-'}; runtimes: {res.get('runtimes')}")
        rows = [[st["name"], st["status"] or "-", "" if st.get("exit_code") is None else st["exit_code"],
                 f"{st['duration_s']:.1f}s" if st.get("duration_s") else "-",
                 f"{st['peak_rss_mib']:.0f}" if st.get("peak_rss_mib") else "-"] for st in res.get("steps", [])]
        lines.append(table(rows, ["STEP", "STATUS", "EXIT", "TIME", "PEAK MiB"]))
        if res.get("elapsed_s"):
            lines.append(f"total on worker: {res['elapsed_s']:.1f}s")
    return "\n".join(lines)


_FAIL_LINE = re.compile(r"^\s*FAIL\s+(.+?)\s*$")          # vitest: " FAIL  src/x.test.ts > suite > test"
_CROSS_LINE = re.compile(r"^\s*(?:×|✗|✕)\s+(.+?)\s*$")  # the same test in the progress list (fallback)
_COUNT_LINE = re.compile(r"^\s*(Test Files|Tests)\s+(.+?)\s*$")
LOG_KEEP_DAYS = 7
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _save_logs(client, job: dict, home) -> tuple[Path, dict[str, str]]:
    """Every step log of the job's last attempt, written under <home>/logs/jobs/<job id>/; returns the folder and logs."""
    folder = home.root / "logs" / "jobs" / job["id"]
    cutoff = time.time() - LOG_KEEP_DAYS * 86400  # kept a week, so they never fill the disk
    for old in (folder.parent.iterdir() if folder.parent.is_dir() else []):
        try:
            if old.is_dir() and old.stat().st_mtime < cutoff:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass
    logs: dict[str, str] = {}
    a = job["attempts_detail"][-1] if job["attempts_detail"] else None
    for art in (a or {}).get("artifacts", []):
        if not art["path"].endswith(".log"):
            continue
        r = client.http.get(f"/admin/v1/jobs/{job['id']}/artifacts/{a['id']}/{art['path']}")
        if r.status_code != 200:
            continue
        text = r.content.decode("utf-8", errors="replace")
        name = art["path"].rsplit("/", 1)[-1]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")
        logs[name] = text
    return folder, logs


def brief_job(client, job: dict, home, label: str, tail: int = 40) -> str:
    """A few lines an agent can act on: result, where, test counts, failing test names and the end of a failing
    step's output. The whole output stays on disk (printed path)."""
    a = job["attempts_detail"][-1] if job["attempts_detail"] else {}
    res = (job.get("result") or {}).get("value") or (a or {}).get("result") or {}
    steps = res.get("steps") or []
    failed = next((st for st in steps if st.get("status") == "failed"), None)
    folder, logs = _save_logs(client, job, home)
    status = "PASSED" if job["status"] == "succeeded" else "FAILED" if failed else job["status"].upper()
    head = f"{label}: {status} on {a.get('node') or '-'} (job {job['id']}"
    head += f", {res['elapsed_s']:.0f}s)" if res.get("elapsed_s") else ")"
    out_lines = [head]
    counts, names, crosses = [], [], []
    for text in logs.values():
        for line in _ANSI.sub("", text).splitlines():
            m = _COUNT_LINE.match(line)
            if m:
                counts.append(f"{m.group(1)} {m.group(2)}")
            f = _FAIL_LINE.match(line)
            if f and f.group(1) not in names:
                names.append(f.group(1))
            x = _CROSS_LINE.match(line)
            if x and x.group(1) not in crosses:
                crosses.append(x.group(1))
    names = names or crosses
    if counts:
        out_lines.append("  " + " | ".join(dict.fromkeys(counts)))
    if failed:
        out_lines.append(f"  step {failed['name']} failed (exit code {failed.get('exit_code')})")
        if names:
            out_lines.append(f"  failing ({len(names)}):")
            out_lines += [f"    {n}" for n in names[:30]] + ([f"    ... and {len(names) - 30} more"] if len(names) > 30 else [])
        log = next((t for n, t in logs.items() if n.endswith(f"-{failed['name']}.log")), "")
        if log:
            out_lines.append(f"  last {tail} lines of {failed['name']}:")
            out_lines += ["    " + ln for ln in _ANSI.sub("", log).splitlines()[-tail:]]
    elif job["status"] != "succeeded":
        out_lines.append(f"  {job.get('error') or job.get('scheduler_note') or ''}")
    if logs:
        out_lines.append(f"  full logs: {folder}")
    return "\n".join(out_lines)


def _load_project(cfg, name: str, path: str | None):
    from .projects import Project, at_path

    raw = cfg.master.projects.get(name)
    if raw is None:
        raise SystemExit(f"no project {name!r} (ovcm project list)")
    pr = Project.model_validate(raw)
    if path:
        try:
            pr = at_path(pr, Path(path))
        except ValueError as e:
            raise SystemExit(str(e)) from None
    return pr


def _submit_project(cfg, client, pr, select, nodes, shards=1, paths=None) -> dict:
    from .projects import snapshot

    t0 = time.time()
    snap = snapshot(pr, Path(cfg.master.data_dir) / "bundles")
    g = snap["git"]
    print(f"snapshot {snap['sha256'][:12]}: {snap['files']} files, {snap['bytes'] / 2**20:.1f} MiB -> "
          f"{snap['size'] / 2**20:.1f} MiB compressed, {g['branch']} @ {str(g['head'])[:10]}"
          + (" + uncommitted changes" if g["uncommitted_changes"] else "")
          + ("" if Path(pr.path) == Path(cfg.master.projects[pr.name]["path"]) else f", from {pr.path}")
          + f" ({time.time() - t0:.1f}s)", flush=True)
    return client.call("POST", f"/admin/v1/projects/{pr.name}/run",
                       json={"select": select, "bundle": snap, "nodes": nodes, "shards": shards,
                             **({"paths": paths} if paths else {})}).json()


def cmd_run(args, home):
    cfg = home.load()
    if cfg.role != "master":
        raise SystemExit("ovcm run is used on the master")
    pr = _load_project(cfg, args.project, args.path)
    try:
        pr.resolve(args.select or ["ci"] if "ci" in pr.pipelines else args.select)
    except ValueError as e:
        raise SystemExit(str(e)) from None
    client = AdminClient(home)
    r = _submit_project(cfg, client, pr, args.select or (["ci"] if "ci" in pr.pipelines else []), args.node, args.shards,
                        args.paths)
    if args.paths and r.get("paths") is None:
        client.call("POST", f"/admin/v1/jobs/{r['job_id']}/cancel")
        raise SystemExit("this master does not support --paths (it would have run everything): upgrade it")
    print(f"submitted {r['job_id']}: {' -> '.join(r['steps'])}"
          + (f", split into {r['shards']} shards (one per worker, as RAM allows)" if r.get("shards", 1) > 1 else ""),
          flush=True)  # a log file is block-buffered: without this a long --wait run looks stuck after the snapshot
    if args.wait is None:
        print(f"follow it on the dashboard, or: ovcm result {r['job_id']}")
        return
    job = wait_job(client, r["job_id"], args.wait)
    if job["handler"] == "batch.map" and not args.full and not args.json:
        items = ((job.get("result") or {}).get("value") or {}).get("items", [])
        parts = [f"{job['id']}: {job['status'].upper()}, {len(items)} parts"]
        for item in items:
            child = client.call("GET", f"/admin/v1/jobs/{item['job_id']}").json()
            parts.append(brief_job(client, child, home, f"part {item['index'] + 1}"))
        print("\n".join(parts))
    elif job["handler"] != "batch.map" and not args.full and not args.json:
        print(brief_job(client, job, home, job["id"]))
    elif job["handler"] == "batch.map":
        parts = [render_job(job).split("\nresult:")[0]]
        for item in ((job.get("result") or {}).get("value") or {}).get("items", []):
            child = client.call("GET", f"/admin/v1/jobs/{item['job_id']}").json()
            node = child["attempts_detail"][-1]["node"] if child["attempts_detail"] else "-"
            parts.append(f"\n--- shard {item['index'] + 1} on {node}")
            parts.append(render_project_job(child))
        out(args, job, "\n".join(parts))
    else:
        out(args, job, render_project_job(job))
    if job["status"] != "succeeded":
        raise SystemExit(1)


def _step_log(client, job: dict, step: str) -> str:
    a = job["attempts_detail"][-1] if job["attempts_detail"] else None
    for art in (a or {}).get("artifacts", []):
        if art["path"].endswith(f"-{step}.log"):
            r = client.http.get(f"/admin/v1/jobs/{job['id']}/artifacts/{a['id']}/{art['path']}")
            if r.status_code == 200:
                return r.content.decode("utf-8", errors="replace")
    return ""


def cmd_offload(args, home):
    """Run a project pipeline on a free worker; if none can take it now, run the local command instead."""
    import httpx

    from .master.scheduler import SCRATCH_DISK_HEADROOM_MIB

    local = [a for a in (args.local or [])]
    if local and local[0] == "--":
        local = local[1:]

    def here(why: str):
        if not local:
            raise SystemExit(f"ovcm offload: not offloaded ({why}) and no local command given")
        print(f"ovcm offload: running here ({why})", flush=True)
        exe = shutil.which(local[0]) or local[0]
        raise SystemExit(subprocess.call([exe, *local[1:]]))

    try:
        cfg = home.load()
    except (FileNotFoundError, OSError, ValueError):
        here("OVCM is not set up on this PC")
    if cfg.role != "master":
        here("this PC is not the OVCM master")
    from .projects import project_for

    name = args.project or project_for(cfg.master.projects, Path.cwd())
    if not name or name not in cfg.master.projects:
        here("this folder is not a checkout of a registered project")
    try:
        pr = _load_project(cfg, name, str(Path.cwd()))
        steps = pr.resolve([args.pipeline])
    except (SystemExit, ValueError) as e:
        here(str(e))
    paths = None
    if args.paths:
        from .projects import check_paths

        takers = [s for s in steps if s.path_args]
        if not takers:
            here(f"pipeline {args.pipeline} takes no paths")
        try:
            for s in takers:
                paths = check_paths(args.paths, s.path_args)
        except ValueError as e:
            here(f"paths not offloadable: {e}")
    client = AdminClient(home)
    try:
        nodes = client.http.get("/admin/v1/nodes").json()
    except httpx.HTTPError:
        here("the OVCM master is not running")
    nodes = nodes.get("nodes", nodes) if isinstance(nodes, dict) else nodes
    mem = pr.reservation_mib(steps, paths)
    hr = lambda n: cfg.master.node_headroom_mib.get(n["name"], cfg.master.headroom_mib)
    free = [n for n in nodes
            if n["state"] == "online" and not n.get("paused") and not n.get("drained")
            and (not n.get("is_master_host") or n.get("allow_compute"))
            and n.get("active_attempts", 0) < n.get("cpu_slots", 1)
            and n.get("reserved_cpu", 0) + pr.cpu_slots <= n.get("cpu_slots", 1)
            and n.get("reserved_memory_mib", 0) + mem <= n.get("memory_mib", 0)
            # the same budgets the scheduler reserves (a 0.5 master does not report scratch: not checked)
            and n.get("reserved_scratch_mib", 0) + pr.scratch_mib <= n.get("scratch_mib", 0)
            # the scheduler also keeps this much of the worker's scratch disk free (a full disk never takes work)
            and ((n.get("telemetry") or {}).get("scratch") or {}).get("free_mib", 0) - pr.scratch_mib
                >= SCRATCH_DISK_HEADROOM_MIB
            and (not args.node or n["name"] in args.node)]
    if not free:
        here("no worker is online, idle and has budget left")
    roomy = [n for n in free if (n.get("telemetry") or {}).get("memory_available_mib", 0) >= mem + hr(n)]
    if not roomy:
        here(f"no idle worker has {mem} MiB + its headroom free (" + ", ".join(
            f"{n['name']} {(n.get('telemetry') or {}).get('memory_available_mib', '?')} MiB" for n in free) + ")")
    # Pin only what the caller pinned: a job tied to the worker that looked free a moment ago cannot move when
    # another frees first, and was cancelled at the start timeout ("not in the job's node list").
    r = _submit_project(cfg, client, pr, [args.pipeline], list(args.node) if args.node else None, paths=paths)
    job_id = r["job_id"]
    if paths and r.get("paths") is None:  # an older master ignores paths and would run everything
        client.call("POST", f"/admin/v1/jobs/{job_id}/cancel")
        here("this OVCM master does not support paths yet")
    deadline = time.time() + args.start_timeout
    while True:
        job = _job(client, job_id)
        if job["status"] != "queued":
            break
        if time.time() > deadline:
            client.call("POST", f"/admin/v1/jobs/{job_id}/cancel")
            here(f"no worker started it within {args.start_timeout:.0f}s: {job.get('scheduler_note') or 'queued'}")
        time.sleep(0.5)
    node = job["attempts_detail"][-1]["node"] if job["attempts_detail"] else "a worker"
    print(f"ovcm offload: {args.pipeline} of {pr.name} running on {node} (job {job_id}); waiting...", flush=True)
    job = wait_job(client, job_id, pr.timeout_seconds + 300)
    res = (job.get("result") or {}).get("value") or (job["attempts_detail"][-1].get("result")
                                                      if job["attempts_detail"] else None) or {}
    done = res.get("steps") or []
    failed = next((s for s in done if s.get("status") == "failed"), None)
    last_run = next((s for s in reversed(done) if s.get("status") == "ok"), None)
    if job["status"] == "succeeded":
        if args.full:
            if last_run:
                print("\n".join(_step_log(client, job, last_run["name"]).splitlines()[-args.tail:]))
            print(render_project_job(job))
        else:
            print(brief_job(client, job, home, f"{args.pipeline} of {pr.name}", args.tail))
        print(f"ovcm offload: passed on {node}")
        return
    real = job["status"] == "failed" and failed is not None and (
        failed.get("exit_code") not in (None, 0) or "timeout" in (job.get("error") or ""))
    if not real:
        here(f"the worker could not finish it ({job['status']}: {job.get('error') or '-'})")
    if args.full:
        print("\n".join(_step_log(client, job, failed["name"]).splitlines()[-max(args.tail, 200):]))
        print(render_project_job(job))
    else:
        print(brief_job(client, job, home, f"{args.pipeline} of {pr.name}", args.tail))
    print(f"ovcm offload: step {failed['name']} FAILED on {node} (exit code {failed.get('exit_code')}); "
          "the output above is from that machine")
    raise SystemExit(failed.get("exit_code") or 1)


def cmd_projects_optin(args, home):
    cfg = _require_worker(home)
    if args.state:
        cfg.worker.allow_projects = args.state == "on"
        home.save(cfg)
    on = cfg.worker.allow_projects
    print(f"run registered project code from the master on this PC: {'on' if on else 'off'}"
          + ("\n  This runs the project's own code and its npm packages here, as you, without a sandbox."
             "\n  It cannot see your .env files, npm login tokens or other projects' folders, but it is not isolation."
             if on else ""))


def _gb(b) -> str:
    return "-" if b is None else f"{b / 2**30:.1f} GB"


def _pool_status_text(st: dict) -> str:
    rows = []
    for h in st["holders"]:
        state = ("online" if h["online"] else "offline") + ("" if h["enabled"] else ", disabled") \
            + (", moving data off" if h["draining"] and h["used_bytes"] else "") \
            + (", pool off on worker" if h["kind"] == "worker" and h["online"] and not h["accepts"] else "")
        rows.append([h["name"], state, _gb(h["quota_bytes"]), _gb(h["used_bytes"]), _gb(h["disk_free_bytes"]),
                     h["location"] or "-"])
    ch = st["chunks"]
    lines = [f"disk pool: {st['files']} files, {_gb(st['bytes'])} stored; each chunk kept on {st['replicas']} machines "
             f"({st['encryption']})",
             f"capacity {_gb(st['capacity_bytes'])} raw = about {_gb(st['usable_bytes'])} usable at {st['replicas']} copies",
             table(rows, ["HOLDER", "STATE", "QUOTA", "USED", "DISK FREE", "FOLDER"]) if rows else
             "no holders yet: `ovcm pool dir <drive>:\\ovcm-pool` for the master's share; workers join with OVCM 0.5.0+",
             f"chunks: {ch.get('replicated', 0)} fully copied, {ch.get('under_replicated', 0)} waiting for another copy, "
             f"{ch.get('lost', 0)} lost; {ch.get('offline_now', 0)} unreadable until a holder comes online"]
    if st["staging_bytes"]:
        lines.append(f"holding area on this PC: {_gb(st['staging_bytes'])} of {_gb(st['staging_cap_bytes'])} "
                     "(chunks not yet copied to their holders)")
    if st["master_pool_dir"] and not st["master_pool_available"]:
        lines.append(f"master's pool folder {st['master_pool_dir']} is NOT available (drive unplugged?)")
    return "\n".join(lines)


def cmd_pool(args, home):
    cfg = home.load()
    a = args.action
    if cfg.role == "worker":
        if a in ("on", "off"):
            cfg.worker.pool_enabled = a == "on"
            home.save(cfg)
        elif a != "status":
            raise SystemExit("on a worker: ovcm pool [status|on|off]")
        from .agent.pool_store import DISK_FLOOR_MIB, PoolStore

        store = PoolStore(Path(cfg.worker.pool_dir) if cfg.worker.pool_dir else Path(cfg.worker.data_dir) / "pool")
        ids = store.inventory()
        print(f"give disk space to the master's pool: {'on' if cfg.worker.pool_enabled else 'off'}"
              + (" (takes effect within a heartbeat)" if a in ("on", "off") else ""))
        print(f"  folder {store.root}: {len(ids)} chunks, {_gb(store.used_bytes())}; disk free "
              f"{_gb(store.free_mib() * 2**20)}; never fills the disk below {DISK_FLOOR_MIB // 1024} GB free. "
              "The master sets how much (its dashboard).")
        if a == "off":
            print("  Data already here stays until the master has copied it elsewhere, then it is deleted.")
        return
    if a in ("on", "off"):
        raise SystemExit("on the master: ovcm pool enable|disable master (or a worker name)")
    if a == "dir":
        if not args.arg:
            print(cfg.master.pool_dir or "no pool folder on the master")
            return
        cfg.master.pool_dir = None if args.arg.lower() == "none" else str(Path(args.arg))
        home.save(cfg)
        print(f"master's pool folder: {cfg.master.pool_dir or 'none'} (used within seconds; no restart needed)")
        return
    client = AdminClient(home)
    client.http.timeout = None
    if a == "status":
        st = client.call("GET", "/admin/v1/pool").json()
        out(args, st, _pool_status_text(st))
    elif a == "ls":
        files = client.call("GET", "/admin/v1/pool/files", params={"prefix": args.arg} if args.arg else {}).json()
        rows = [[f["path"], _gb(f["size"]), f"{f['copies']}/{f['replicas_target']}", ", ".join(f["held_on"]) or "-",
                 "yes" if f["readable_now"] else "no"] for f in files]
        out(args, files, table(rows, ["PATH", "SIZE", "COPIES", "HELD ON", "READABLE NOW"]) if rows else "the pool is empty")
    elif a == "put":
        src = Path(args.arg or "")
        if not args.arg or not src.exists():
            raise SystemExit(f"{src} does not exist")
        files = [src] if src.is_file() else sorted(p for p in src.rglob("*") if p.is_file())
        base = (args.dest or src.name).replace("\\", "/").strip("/")
        for f in files:
            dest = base if src.is_file() else f"{base}/{f.relative_to(src).as_posix()}"
            t0 = time.time()
            with open(f, "rb") as fh:
                r = client.call("PUT", f"/admin/v1/pool/files/{dest}", content=fh,
                                params={"overwrite": "true"} if args.overwrite else {},
                                headers={"Content-Length": str(f.stat().st_size)}).json()
            dt = time.time() - t0
            print(f"{dest}: {_gb(r['size'])} in {dt:.1f}s; copies now {r['copies']}/{r['replicas_target']} "
                  f"on {', '.join(r['held_on']) or 'the holding area'} (more are made in the background)")
    elif a == "get":
        import hashlib

        import httpx

        if not args.arg:
            raise SystemExit("ovcm pool get <pool path> [<local file>]")
        target = Path(args.dest or args.arg.replace("\\", "/").rsplit("/", 1)[-1])
        part = target.with_name(target.name + ".part")
        h, total, t0 = hashlib.sha256(), 0, time.time()
        try:
            with client.http.stream("GET", f"/admin/v1/pool/files/{args.arg}") as r:
                if r.status_code >= 400:
                    r.read()
                    raise SystemExit(f"error {r.status_code}: {r.json().get('detail')}")
                want = r.headers.get("x-ovcm-sha256")
                with open(part, "wb") as fh:
                    for chunk in r.iter_bytes():
                        h.update(chunk)
                        total += len(chunk)
                        fh.write(chunk)
        except httpx.ConnectError:
            raise SystemExit("master is not running (start it with `ovcm start`)") from None
        except httpx.HTTPError as e:
            part.unlink(missing_ok=True)
            raise SystemExit(f"download interrupted: {e}") from None
        if not want or h.hexdigest() != want:
            part.unlink(missing_ok=True)
            raise SystemExit("download did not match the file's SHA-256; nothing written")
        os.replace(part, target)
        print(f"{target}: {_gb(total)} in {time.time() - t0:.1f}s, SHA-256 verified")
    elif a == "rm":
        if not args.arg:
            raise SystemExit("ovcm pool rm <pool path or folder>")
        r = client.call("DELETE", f"/admin/v1/pool/files/{args.arg}").json()
        print(f"deleted {r['deleted']} file(s); their copies are removed from the holders in the background")
    elif a in ("quota", "enable", "disable"):
        if not args.arg:
            raise SystemExit(f"ovcm pool {a} <master|worker name>" + (" <GB>" if a == "quota" else ""))
        body: dict = {}
        if a == "quota":
            if args.dest is None:
                raise SystemExit("ovcm pool quota <master|worker name> <GB>")
            body["quota_gib"] = float(args.dest)
        else:
            body["enabled"] = a == "enable"
        r = client.call("POST", f"/admin/v1/pool/holders/{args.arg}", json=body).json()
        print(f"{args.arg}: quota {r['quota_mib'] / 1024:.1f} GB, {'enabled' if r['enabled'] else 'disabled'}"
              " (data over the quota is copied elsewhere first, then removed)")


def cmd_invite(args, home):
    data = AdminClient(home).call("POST", "/admin/v1/invites", json={"expires_s": args.expires}).json()
    path = Path(args.out)
    from .security import write_private

    write_private(path, json.dumps(data, indent=2))
    print(f"Invite written to {path} (valid {args.expires // 60} min, single use).\n"
          f"Copy it to the worker by a trusted route (USB stick, local file share) - it contains a secret.\n"
          f"CA fingerprint (compare on the worker if in doubt): {data['ca_fingerprint_sha256']}")


def cmd_nodes(args, home):
    nodes = AdminClient(home).call("GET", "/admin/v1/nodes").json()
    rows = []
    for n in nodes:
        t = n["telemetry"] or {}
        stale = n["state"] != "online"
        rows.append([
            n["name"], n["state"], n["os"], f"{n['facts'].get('cpu_physical')}c/{n['facts'].get('cpu_logical')}t",
            f"{n['reserved_cpu']}/{n['cpu_slots']}" + ("" if not n["is_master_host"] or n["allow_compute"] else " (excluded)"),
            _mib(n["facts"].get("memory_total_mib")),
            ("stale " if stale else "") + _mib(t.get("memory_available_mib")),
            f"{n['reserved_memory_mib']}/{n['memory_mib']}",
            _mib((t.get("scratch") or {}).get("free_mib")),
            f"{n['heartbeat_age_s']:.0f}s" if n["heartbeat_age_s"] is not None else "never",
            n["id"],
        ])
    out(args, nodes, table(rows, ["NAME", "STATE", "OS", "CPU", "SLOTS", "RAM", "AVAIL", "MEM RES MiB", "SCRATCH FREE", "SEEN", "ID"])
        if rows else "No nodes enrolled yet. Create an invite with `ovcm invite`.")


def cmd_submit(args, home):
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    data = AdminClient(home).call("POST", "/admin/v1/jobs", json=manifest).json()
    if args.wait:
        job = wait_job(AdminClient(home), data["job_id"], args.wait)
        out(args, job, render_job(job))
        if job["status"] != "succeeded":
            raise SystemExit(1)
        return
    out(args, data, f"submitted {data['job_id']}" + (f" ({len(data['children'])} items)" if data["children"] else ""))


def _job(client: AdminClient, job_id: str, grace_s: float = 120.0) -> dict:
    """The job, waiting out a master restart (up to ``grace_s``) instead of giving up on the run."""
    import httpx

    deadline = time.time() + grace_s
    while True:
        try:
            r = client.http.get(f"/admin/v1/jobs/{job_id}")
            if r.status_code < 500:
                break
        except httpx.TransportError:
            pass
        if time.time() > deadline:
            break
        time.sleep(2)
    return client.call("GET", f"/admin/v1/jobs/{job_id}").json()


def wait_job(client: AdminClient, job_id: str, timeout: float) -> dict:
    deadline = time.time() + timeout
    while True:
        job = _job(client, job_id)
        if job["status"] in ("succeeded", "failed", "cancelled", "lost") or time.time() > deadline:
            return job
        time.sleep(0.5)


def cmd_prune_snapshots(args, home):
    """Delete finished runs' project snapshots now (the running master also does this every 10 minutes)."""
    import sqlite3

    from .master.server import ledger_path
    from .master.service import prune_bundles

    cfg = home.load()
    if cfg.role != "master":
        raise SystemExit("ovcm prune-snapshots is used on the master")
    con = sqlite3.connect(f"file:{ledger_path(home)}?mode=ro", uri=True)
    try:
        active = [m for (m,) in con.execute("SELECT manifest FROM jobs WHERE status IN ('queued','running')")]
    finally:
        con.close()
    n, size = prune_bundles(Path(cfg.master.data_dir) / "bundles", active, args.older_than_h * 3600,
                            dry_run=args.dry_run)
    print(f"{'would delete' if args.dry_run else 'deleted'} {n} snapshot(s), {size / 2**30:.2f} GB "
          f"(kept: those of {len(active)} unfinished job(s) and any newer than {args.older_than_h:g} h)")


def cmd_jobs(args, home):
    params = {"limit": args.limit}
    if args.status:
        params["status"] = args.status
    jobs = AdminClient(home).call("GET", "/admin/v1/jobs", params=params).json()
    rows = [[j["id"], j["handler"], j["status"], f"{j['attempts']}/{j['max_attempts']}",
             time.strftime("%H:%M:%S", time.localtime(j["created_at"])), (j["error"] or j["scheduler_note"] or "")[:60]]
            for j in jobs]
    out(args, jobs, table(rows, ["ID", "HANDLER", "STATUS", "TRIES", "CREATED", "NOTE"]) if rows else "No jobs.")


def render_job(job: dict) -> str:
    tries = "" if job["handler"] == "batch.map" else f"  attempts {job['attempts']}/{job['max_attempts']}"
    lines = [f"{job['id']}  {job['handler']}  {job['status'].upper()}{tries}"]
    if job.get("error"):
        lines.append(f"error: {job['error']}")
    if job.get("scheduler_note"):
        lines.append(f"scheduler: {job['scheduler_note']}")
    for a in job["attempts_detail"]:
        dur = f"{a['finished_at'] - a['started_at']:.2f}s" if a["finished_at"] and a["started_at"] else "-"
        lines.append(f"  attempt {a['number']} on {a['node']}: {a['status']} ({dur}) {a['error'] or ''}")
        if a["metrics"]:
            lines.append(f"    metrics: {json.dumps(a['metrics'])}")
        for art in a["artifacts"]:
            lines.append(f"    artifact ovcm://artifacts/{job['id']}/{a['id']}/{art['path']}  {art['size']} B  sha256 {art['sha256'][:16]}...")
    if job.get("children"):
        lines.append("  items: " + ", ".join(f"{c['status']}={c['n']}" for c in job["children"]))
    if job.get("result") and job["handler"] == "project.run":
        pass  # rendered by render_project_job
    elif job.get("result"):
        val = job["result"].get("value")
        if isinstance(val, dict):
            val = {k: v for k, v in val.items() if k != "block_digests"}
        lines.append("result: " + json.dumps(val, default=str)[:2000])
        if job["result"].get("verification"):
            lines.append("verification: " + str(job["result"]["verification"]))
    return "\n".join(lines)


def cmd_result(args, home):
    client = AdminClient(home)
    job = client.call("GET", f"/admin/v1/jobs/{args.job_id}").json()
    if job["handler"] == "project.run" and not args.download:
        out(args, job, render_project_job(job))
        return
    if args.download:
        dest = Path(args.download)
        for a in job["attempts_detail"]:
            for art in a["artifacts"]:
                target = dest / a["id"] / Path(*art["path"].split("/"))
                target.parent.mkdir(parents=True, exist_ok=True)
                r = client.call("GET", f"/admin/v1/jobs/{job['id']}/artifacts/{a['id']}/{art['path']}")
                target.write_bytes(r.content)
                import hashlib

                ok = hashlib.sha256(r.content).hexdigest() == art["sha256"]
                print(f"{'ok ' if ok else 'BAD'} {target}")
    out(args, job, render_job(job))


def cmd_cancel(args, home):
    out(args, AdminClient(home).call("POST", f"/admin/v1/jobs/{args.job_id}/cancel").json())


def cmd_drain(args, home):
    AdminClient(home).call("POST", f"/admin/v1/nodes/{args.node}/drain", json={"drained": not args.undo})
    print(f"{args.node}: {'accepting work again' if args.undo else 'drained (running jobs finish, no new work)'}")


def cmd_revoke(args, home):
    AdminClient(home).call("POST", f"/admin/v1/nodes/{args.node}/revoke")
    print(f"{args.node}: revoked. Its credential is now refused; re-enrol with a new invite to use it again.")


def cmd_allow_compute(args, home):
    AdminClient(home).call("POST", f"/admin/v1/nodes/{args.node}/allow-compute", json={"allow": args.state == "on"})
    print(f"{args.node}: master-host compute {'enabled' if args.state == 'on' else 'disabled'}")


def cmd_audit(args, home):
    rows = AdminClient(home).call("GET", "/admin/v1/audit", params={"limit": args.limit}).json()
    out(args, rows, table([[time.strftime("%m-%d %H:%M:%S", time.localtime(r["ts"])), r["actor"], r["event"],
                            r["subject"] or "", json.dumps(r["detail"])[:70] if r["detail"] else ""] for r in rows],
                          ["TIME", "ACTOR", "EVENT", "SUBJECT", "DETAIL"]))


def cmd_doctor(args, home):
    checks: list[tuple[str, str, str]] = []
    cfg = home.load()
    for c in preflight.run(home.root, Path(cfg.master.data_dir if cfg.role == "master" else cfg.worker.data_dir)):
        if c.status in ("fail", "warn"):
            checks.append((c.status, f"preflight.{c.name}", c.detail))
    if cfg.role == "master":
        from .master.server import certificate_status

        st = certificate_status(home)
        missing = [a for a in cfg.master.advertise if a not in st["sans"]]
        checks.append(("fail" if missing else "pass", "certificate",
                       f"SANs {st['sans']}, expires {st['not_after']}" + (f"; MISSING {missing} (run `ovcm cert renew`)" if missing else "")))
        try:
            client = AdminClient(home)
            h = client.call("GET", "/admin/v1/health").json()
            checks.append(("pass", "master", f"running, version {h['version']}"))
            checks.append(("pass" if h["artifact_store_available"] else "fail", "artifact_store", cfg.master.data_dir))
            for n in client.call("GET", "/admin/v1/nodes").json():
                state = n["state"]
                checks.append(("pass" if state in ("online", "drained") else "warn" if state != "revoked" else "info",
                               f"node.{n['name']}", f"{state}" + (f", last seen {n['heartbeat_age_s']:.0f}s ago" if n["heartbeat_age_s"] else "")))
        except SystemExit as e:
            checks.append(("fail", "master", str(e)))
    else:
        import httpx

        from .agent.agent import ssl_context

        w = cfg.worker
        if not w.node_id:
            checks.append(("fail", "enrolment", "not joined yet"))
        else:
            checks.append(("pass", "enrolment", f"node {w.node_id}"))
            ctx = ssl_context(home.read_secret("ca.pem"))
            cred = home.read_secret_json("node.json")
            reached = False
            for url in w.all_urls():
                try:
                    with httpx.Client(base_url=url, verify=ctx, timeout=httpx.Timeout(10, connect=4)) as c:
                        h = c.get("/v1/health").json()
                        r = c.get("/v1/ping", headers={"Authorization": f"Bearer {cred['node_id']}.{cred['credential']}"})
                    reached = True
                    checks.append(("pass", f"master {url}", f"verified against pinned CA; master {h['version']}"))
                    checks.append(("pass" if r.status_code == 200 else "fail", "credential",
                                   "accepted" if r.status_code == 200 else f"refused ({r.status_code}: {r.text})"))
                except (httpx.HTTPError, OSError) as e:
                    checks.append(("info", f"master {url}", f"not reachable from this network ({type(e).__name__})"))
            if not reached:
                checks.append(("fail", "master", "no known master address is reachable from this network"))
        pid = _running_pid(home, "worker")
        checks.append(("pass" if pid else "warn", "agent", f"running (pid {pid})" if pid else "not running"))
    out(args, [dict(zip(("status", "check", "detail"), c)) for c in checks],
        "\n".join(f"{s.upper():5}  {n:22} {d}" for s, n, d in checks))
    if any(s == "fail" for s, _, _ in checks):
        raise SystemExit(1)


def cmd_benchmark(args, home):
    client = AdminClient(home)
    nodes = [n for n in client.call("GET", "/admin/v1/nodes").json()
             if n["state"] == "online" and (not n["is_master_host"] or n["allow_compute"])]
    if not nodes:
        raise SystemExit("no online compute nodes")
    cpu = {"blocks": args.cpu_blocks, "rounds": args.cpu_rounds, "seed": 42}
    report: dict = {"nodes": {}, "trials": args.trials, "parameters": {"cpu": cpu, "io_mib": args.io_mib, "net_mib": args.net_mib}}
    for n in nodes:
        per: dict = {}
        plan = [("benchmark.cpu", cpu), ("benchmark.io", {"size_mib": args.io_mib}), ("benchmark.network", {"size_mib": args.net_mib})]
        for handler, params in plan:
            samples = []
            for trial in range(args.trials + 1):  # first run is warm-up
                m = {"handler": handler, "parameters": params, "constraints": {"nodes": [n["id"]]},
                     "resources": {"cpu_slots": 1, "memory_mib": 256, "scratch_mib": max(64, args.io_mib + 16)},
                     "policy": {"timeout_seconds": 900, "max_attempts": 1}}
                job = wait_job(client, client.call("POST", "/admin/v1/jobs", json=m).json()["job_id"], 1200)
                if job["status"] != "succeeded":
                    samples.append({"error": job.get("error") or job["status"]})
                    break
                if trial > 0:
                    samples.append(job["result"]["value"])
            per[handler] = samples
        report["nodes"][n["name"]] = per
        print(f"{n['name']}: done", file=sys.stderr)

    def med(xs, key):
        vals = [x[key] for x in xs if key in x and x[key] is not None]
        if not vals:
            return None, None
        return statistics.median(vals), (statistics.pstdev(vals) if len(vals) > 1 else 0.0)

    rows = []
    for name, per in report["nodes"].items():
        r = [name]
        for handler, key, scale in (("benchmark.cpu", "hashes_per_s", 1e6), ("benchmark.io", "write_mib_s", 1),
                                    ("benchmark.network", "download_mbit_s", 1), ("benchmark.network", "rtt_ms_median", 1)):
            m, sd = med(per.get(handler, []), key)
            err = next((x["error"] for x in per.get(handler, []) if "error" in x), None)
            r.append(f"ERR {err[:30]}" if err else ("-" if m is None else f"{m / scale:.1f} +/-{sd / scale:.1f}"))
        rows.append(r)
    out(args, report, table(rows, ["NODE", "CPU MH/s (1 slot)", "DISK WRITE MiB/s", "NET DOWN Mbit/s", "RTT ms"])
        + f"\nmedian +/- population stdev of {args.trials} trial(s) after 1 warm-up; measured, not estimated.")
    if args.save:
        Path(args.save).write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")


def split_urls(values) -> list[str]:
    urls: list[str] = []
    for v in values or []:
        for u in v.split(","):
            u = u.strip().rstrip("/")
            if not u:
                continue
            if not u.startswith("https://"):
                raise SystemExit(f"master address {u!r} must be an https:// URL")
            urls.append(u)
    return list(dict.fromkeys(urls))


def cmd_network(args, home):
    cfg = home.load()
    if cfg.role == "master":
        from .master.server import is_ip, issue_server_certificate, local_addresses

        m = cfg.master
        if args.action in ("add", "remove"):
            if not args.address:
                raise SystemExit(f"usage: ovcm network {args.action} <ip-or-hostname> [--label office]")
            addr = args.address.strip()
            if args.action == "add":
                if addr not in m.advertise:
                    m.advertise.append(addr)
                if args.first:
                    m.advertise.remove(addr)
                    m.advertise.insert(0, addr)
                if args.label:
                    m.labels[addr] = args.label
            else:
                if addr not in m.advertise:
                    raise SystemExit(f"{addr} is not an advertised address")
                if len(m.advertise) == 1:
                    raise SystemExit("cannot remove the last address")
                m.advertise.remove(addr)
                m.labels.pop(addr, None)
            issue_server_certificate(home, m.advertise)
            home.save(cfg)
            try:  # tell a running master to pick it up now
                AdminClient(home).call("POST", "/admin/v1/network/resync")
            except SystemExit:
                pass
            print(f"{'added' if args.action == 'add' else 'removed'} {addr}; server certificate re-issued for {m.advertise}.")
            if args.action == "add" and not is_ip(addr):
                print("note: a hostname goes into the certificate but is not a listen address; "
                      "the master listens on the advertised IPs it currently has.")
            print("A running master picks this up immediately (no restart). Connected workers "
                  "learn the new address on their next heartbeat; a worker that is offline right now needs "
                  f"`ovcm network add https://{addr}:{m.port}` run on that worker.")
        present = local_addresses()
        live = None
        try:
            live = AdminClient(home).call("GET", "/admin/v1/network").json()
        except SystemExit:
            pass
        rows = [[a, m.labels.get(a, ""), ("yes" if a in present else "no") if is_ip(a) else "hostname",
                 ("yes" if a in live["listening"] else "no") if live else "master not running"]
                for a in m.advertise]
        mine = sorted(a for a in present if "." in a and not a.startswith(("127.", "169.254.")))
        data = {"advertise": m.advertise, "labels": m.labels, "present": [a for a in m.advertise if a in present],
                "listening": live["listening"] if live else None, "this_machine": mine}
        out(args, data, table(rows, ["ADDRESS", "LABEL", "ON THIS NETWORK NOW", "LISTENING"])
            + f"\nThis machine's IPv4 addresses now: {', '.join(mine) or 'none'}"
            + "\nOn a new network: `ovcm network add <ip> --label <name>` (docs/INSTALL.md, Home and office Wi-Fi).")
        return
    w = cfg.worker
    if args.action in ("add", "remove"):
        if not args.address:
            raise SystemExit(f"usage: ovcm network {args.action} https://<master-ip>:8443")
        url = split_urls([args.address])[0]
        urls = w.all_urls()
        if args.action == "add":
            urls.append(url)
        else:
            if url not in urls or len(urls) == 1:
                raise SystemExit("not a known address, or it is the last one")
            urls.remove(url)
        w.master_urls = list(dict.fromkeys(urls))
        w.master_url = w.master_urls[0]
        home.save(cfg)
        print(f"master addresses: {w.master_urls} (if the worker is running: ovcm stop, then ovcm start)")
        return
    out(args, {"master_urls": w.all_urls()},
        "Known master addresses (tried in this order, most recently working first):\n"
        + "\n".join(f"  {u}" for u in w.all_urls()))


def cmd_cert(args, home):
    cfg = home.load()
    if cfg.role != "master":
        raise SystemExit("certificates are managed on the master")
    from .master.server import certificate_status, issue_server_certificate

    if args.action == "renew":
        advertise = [a.strip() for a in args.advertise.split(",")] if args.advertise else cfg.master.advertise
        issue_server_certificate(home, advertise)
        cfg.master.advertise = advertise
        home.save(cfg)
        print("server certificate re-issued; restart the master (`ovcm stop` then `ovcm start`). "
              "Workers keep trusting it because the CA is unchanged.")
    out(args, certificate_status(home))


def cmd_dashboard(args, home):
    cfg = home.load()
    if cfg.role != "master":
        raise SystemExit("the dashboard runs on the master")
    print(f"Dashboard: http://127.0.0.1:{cfg.master.admin_port}/\n"
          f"Paste the admin token from {home.secrets / 'admin_token'} when asked (kept for this browser tab only).\n"
          f"API docs:  http://127.0.0.1:{cfg.master.admin_port}/docs")


def cmd_selftest(args, home):  # noqa: ARG001 - runs in its own temporary home
    from .selftest import run_selftest

    raise SystemExit(run_selftest(keep=args.keep, base=args.dir))


# ------------------------------------------------------------------ parser

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ovcm", description="OneDot Virtual Compute Machine")
    p.add_argument("--home", help="OVCM home directory (default: per-user data dir, or $OVCM_HOME)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="store_true", help="print version and exit")
    sub = p.add_subparsers(dest="command", metavar="<command>")

    def add(name, fn, help_):
        sp = sub.add_parser(name, help=help_, description=help_)
        sp.set_defaults(fn=fn)
        return sp

    add("version", cmd_version, "show version")
    sp = add("preflight", cmd_preflight, "read-only checks of this machine (changes nothing)")
    sp.add_argument("--role", choices=["master", "worker"])
    sp.add_argument("--data-dir")
    sp.add_argument("--advertise")
    sp.add_argument("--port", type=int, default=8443)
    sp.add_argument("--master", action="append", help="worker: master URL(s) to test reachability")

    sp = add("init", cmd_init, "configure this machine as master or worker")
    sp.add_argument("--role", choices=["master", "worker"], required=True)
    sp.add_argument("--name", required=True)
    sp.add_argument("--advertise", help="master: this machine's LAN IP on each network it is used on, comma-separated, "
                                        "optionally labelled: home=192.168.1.10,office=192.168.2.10")
    sp.add_argument("--port", type=int, default=8443)
    sp.add_argument("--admin-port", type=int, default=8444)
    sp.add_argument("--data-dir", help="master: artifact store location; worker: scratch location")
    sp.add_argument("--master", action="append",
                    help="worker: https://<master>:<port>; repeat or comma-separate for the master's home and office addresses")
    sp.add_argument("--cpu-slots", type=int)
    sp.add_argument("--memory-mib", type=int)
    sp.add_argument("--scratch-mib", type=int, default=4096)
    sp.add_argument("--master-host", action="store_true", help="worker runs on the master's machine (excluded from compute unless allowed)")
    sp.add_argument("--force", action="store_true")

    sp = add("join", cmd_join, "worker: enrol with the master using an invite file")
    sp.add_argument("--invite-file", required=True)

    sp = add("start", cmd_start, "run the master or worker (foreground unless --detach)")
    sp.add_argument("--detach", action="store_true")
    sp = add("stop", cmd_stop, "stop the running master or worker started from this home")
    sp.add_argument("--timeout", type=float, default=30)
    sp.add_argument("--drain", action="store_true", help="worker: let running jobs finish first")
    sp = add("restart", cmd_restart, "stop, then start in the background")
    sp.add_argument("--timeout", type=float, default=30)
    sp.add_argument("--drain", action="store_true", help="worker: let running jobs finish first")
    add("status", cmd_status, "this machine: running?, paused?, jobs here, auto-start")
    add("pause", cmd_pause, "worker: finish current jobs, take no new work")
    add("resume", cmd_resume, "worker: accept work again")
    sp = add("work", cmd_work, "worker: list / cancel jobs running here, or delete finished job folders")
    sp.add_argument("action", nargs="?", choices=["list", "cancel", "clean"], default="list")
    sp.add_argument("target", nargs="?", help="cancel: job id, attempt id, or 'all'")
    sp = add("leave", cmd_leave, "worker: unenrol from the master (needs a new invite to rejoin)")
    sp.add_argument("--yes", action="store_true")
    sp = add("autoupdate", cmd_autoupdate, "worker: accept releases pushed by the master (on/off)")
    sp.add_argument("state", nargs="?", choices=["on", "off"])
    sp = add("autostart", cmd_autostart, "start OVCM automatically at sign-in (no admin rights)")
    sp.add_argument("action", nargs="?", choices=["enable", "disable", "status"], default="status")
    sp = add("node", cmd_node, "master: list workers, or remove one (ovcm node remove <name>)")
    sp.add_argument("action", nargs="?", choices=["list", "remove"], default="list")
    sp.add_argument("node", nargs="?")
    sp = add("rename", cmd_rename, "rename this machine in OVCM (e.g. the master to 'Master')")
    sp.add_argument("new_name")
    sp = add("project", cmd_project, "master: register / list / show / remove a project (reviewed build and test commands)")
    sp.add_argument("action", nargs="?", choices=["list", "add", "show", "remove"], default="list")
    sp.add_argument("name", nargs="?")
    sp.add_argument("--file", help="add: project JSON (steps, pipelines, runtimes, ...)")
    sp.add_argument("--path", help="add: repository folder (overrides the file)")
    sp = add("run", cmd_run, "master: snapshot a registered project and run a pipeline or steps on a worker")
    sp.add_argument("project")
    sp.add_argument("select", nargs="*", help="pipeline(s) or step(s); default: ci")
    sp.add_argument("--node", action="append", help="only on these workers (repeatable)")
    sp.add_argument("--wait", type=float, nargs="?", const=3600, help="wait up to N seconds and print the step results")
    sp.add_argument("--full", action="store_true",
                    help="with --wait: print every step table (default: a short summary per part; full logs on disk)")
    sp.add_argument("--shards", type=int, default=1,
                    help="split steps that have shard_args (e.g. the test suite) into N parts on different workers")
    sp.add_argument("--path", help="snapshot this checkout of the project's repository (e.g. a git worktree: --path .)")
    sp.add_argument("--paths", nargs="+", metavar="PATH",
                    help="files/folders appended to steps that allow them (path_args), e.g. only these tests")
    sp = add("offload", cmd_offload, "master: run a project pipeline from this folder (a checkout or worktree) on a "
                                     "free worker, or the local command after -- if no worker can take it now")
    sp.add_argument("-p", "--pipeline", default="test", help="pipeline or step (default: test)")
    sp.add_argument("--project", help="registered project (default: the one this folder is a checkout of)")
    sp.add_argument("--node", action="append", help="only these workers (repeatable)")
    sp.add_argument("--start-timeout", type=float, default=30,
                    help="run locally instead if no worker has started it after this many seconds (default 30)")
    sp.add_argument("--tail", type=int, default=40, help="lines of a failing step's output to show (default 40)")
    sp.add_argument("--full", action="store_true",
                    help="print the worker's output and step table as before (default: a short summary; full logs on disk)")
    sp.add_argument("--paths", nargs="+", metavar="PATH",
                    help="only these files/folders (for steps with path_args, e.g. a filtered vitest run)")
    sp.add_argument("local", nargs=argparse.REMAINDER, help="-- the command to run here instead, e.g. -- npx vitest run")
    sp = add("pool", cmd_pool, "disk pool: status | ls | put | get | rm | quota | enable | disable | dir "
                               "(on a worker: status | on | off)")
    sp.add_argument("action", nargs="?", choices=["status", "ls", "put", "get", "rm", "quota", "enable", "disable",
                                                  "dir", "on", "off"], default="status")
    sp.add_argument("arg", nargs="?", help="put: local file/folder; get/rm/ls: pool path; quota/enable/disable: "
                                           "'master' or a worker name; dir: folder or 'none'")
    sp.add_argument("dest", nargs="?", help="put: pool path; get: local file; quota: GB")
    sp.add_argument("--overwrite", action="store_true", help="put: replace an existing pool file")
    sp = add("projects", cmd_projects_optin, "worker: allow running registered project code from the master (on/off)")
    sp.add_argument("state", nargs="?", choices=["on", "off"])
    sp = add("release", cmd_release, "master: publish a release bundle and push it to workers")
    sp.add_argument("action", nargs="?", choices=["list", "publish", "push", "cancel"], default="list")
    sp.add_argument("arg", nargs="?", help="publish: bundle zip; push: version")
    sp.add_argument("--node", action="append", help="push/cancel: worker name (repeatable)")
    sp.add_argument("--all", action="store_true", help="push: every active worker")

    sp = add("invite", cmd_invite, "master: create a single-use enrolment invite file")
    sp.add_argument("--expires", type=parse_duration, default=900)
    sp.add_argument("--out", default="invite.json")

    add("nodes", cmd_nodes, "master: list nodes and live capacity")
    add("doctor", cmd_doctor, "diagnose this machine's OVCM setup")
    sp = add("selftest", cmd_selftest, "prove this install works: a throw-away master + worker on loopback run a "
                                       "verified job, then everything is removed")
    sp.add_argument("--keep", action="store_true", help="keep the temporary folder (for debugging)")
    sp.add_argument("--dir", help="create the temporary folder here (needs an NTFS/APFS/ext4 drive; default: system temp)")
    sp = add("benchmark", cmd_benchmark, "master: run cpu/io/network benchmarks on every online compute node")
    sp.add_argument("--trials", type=int, default=3)
    sp.add_argument("--cpu-blocks", type=int, default=16)
    sp.add_argument("--cpu-rounds", type=int, default=100000)
    sp.add_argument("--io-mib", type=int, default=128)
    sp.add_argument("--net-mib", type=int, default=32)
    sp.add_argument("--save", help="write the full report as JSON")

    sp = add("submit", cmd_submit, "master: submit a job manifest")
    sp.add_argument("--manifest", required=True)
    sp.add_argument("--wait", type=float, nargs="?", const=600, help="wait up to N seconds and print the result")
    sp = add("prune-snapshots", cmd_prune_snapshots, "master: delete finished runs' project snapshots now")
    sp.add_argument("--older-than-h", type=float, default=6.0)
    sp.add_argument("--dry-run", action="store_true")
    sp = add("jobs", cmd_jobs, "master: list jobs")
    sp.add_argument("--status")
    sp.add_argument("--limit", type=int, default=30)
    sp = add("result", cmd_result, "master: show a job's result, attempts and artifacts")
    sp.add_argument("job_id")
    sp.add_argument("--download", help="download artifacts into this directory (hashes verified)")
    sp = add("cancel", cmd_cancel, "master: cancel a job")
    sp.add_argument("job_id")
    sp = add("drain", cmd_drain, "master: stop assigning new work to a node")
    sp.add_argument("node")
    sp.add_argument("--undo", action="store_true")
    sp = add("revoke", cmd_revoke, "master: permanently refuse a node's credential")
    sp.add_argument("node")
    sp = add("allow-compute", cmd_allow_compute, "master: let a master-host worker take jobs")
    sp.add_argument("node")
    sp.add_argument("state", choices=["on", "off"])
    sp = add("audit", cmd_audit, "master: show the audit log")
    sp.add_argument("--limit", type=int, default=50)
    sp = add("cert", cmd_cert, "master: show or renew the server certificate")
    sp.add_argument("action", choices=["show", "renew"])
    sp.add_argument("--advertise")
    add("dashboard", cmd_dashboard, "master: how to open the dashboard")
    sp = add("network", cmd_network, "list/add/remove the master's addresses (home, office, ...)")
    sp.add_argument("action", nargs="?", choices=["list", "add", "remove"], default="list")
    sp.add_argument("address", nargs="?", help="master: IP or hostname; worker: https://<ip>:<port>")
    sp.add_argument("--label", help="master: a name for this network, e.g. home or office")
    sp.add_argument("--first", action="store_true",
                    help="master: put this address first; workers use the first address that answers "
                         "(e.g. a LAN cable before Wi-Fi) and return to it after a failover")
    return p


def _safe_console() -> None:
    """Never crash on output this console cannot encode (worker logs carry vitest's ✓ and ×; a
    Windows console or pipe is often cp1252): show "?" instead and keep the exit code."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv: list[str] | None = None) -> None:
    _safe_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        args.command, args.fn = "version", cmd_version
    if not getattr(args, "fn", None):
        parser.print_help()
        raise SystemExit(2)
    home = Home(Path(args.home)) if args.home else Home()
    try:
        args.fn(args, home)
    except FileNotFoundError as e:
        raise SystemExit(str(e)) from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
