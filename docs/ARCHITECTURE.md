# Architecture

```
master PC (master)                                          workers (laptops, an Intel Mac, optionally the master PC itself)
┌──────────────────────────────────────────────┐       ┌───────────────────────────────────────┐
│ CLI ──┐                                      │       │ ovcm agent (user-level)               │
│ browser ─► admin API + dashboard 127.0.0.1:8444       │  heartbeat thread  ── every ~5 s ──┐   │
│            │                                 │       │  lease poll loop   ── every ~1 s ──┤   │
│            ▼                                 │ HTTPS │  job threads → child process       │   │
│   MasterService ◄── worker API LAN:8443 ◄────┼───────┼── (pinned CA, node credential) ◄───┘   │
│     │   scheduler thread (1 s)               │       │  per-job dir: input.json work/ out/   │
│     ▼                                        │       │  limits: timeout, tree RSS, scratch    │
│   SQLite ledger (WAL)    artifact store      │       └───────────────────────────────────────┘
│   nodes invites jobs     <data-dir>/artifacts│
│   attempts artifacts perf audit              │
└──────────────────────────────────────────────┘
```

* **Pull model.** Workers only make outbound HTTPS calls; the master never connects to a worker.
* **One ledger.** All state (registry, invites, jobs, attempts, artifact index, throughput
  history, audit) lives in one SQLite file on the master PC's internal disk. Writes are serialised
  through one connection with `BEGIN IMMEDIATE` transactions.
* **Central scheduling.** The master decides placement and writes the assignment (an attempt
  with a lease token) in the same transaction that reserves resources. A worker's lease
  poll just collects what was assigned to it.

## Source map

| Module | Role |
|---|---|
| `ovcm/cli.py` | the `ovcm` command |
| `ovcm/config.py` | home layout, role config (pydantic) |
| `ovcm/preflight.py` | read-only checks; 5 GiB system-volume gate |
| `ovcm/security.py` | tokens, CA/server certs (cryptography), owner-only files |
| `ovcm/telemetry.py` | psutil facts and samples |
| `ovcm/contracts.py` | job manifest v1 |
| `ovcm/registry.py` | handler allowlist, parameter schemas, work-unit and verify functions |
| `ovcm/handlers/` | handler implementations (no third-party imports, so job processes start in ~0.2 s) |
| `ovcm/artifacts.py` | path validation, verified atomic store, output collection |
| `ovcm/master/db.py` + `migrations/` | ledger and migrations |
| `ovcm/master/scheduler.py` | eligibility, prediction, choice, transactional assignment |
| `ovcm/master/service.py` | enrolment, heartbeat, leases, fencing, completion, retries, batch, admin ops |
| `ovcm/master/app.py` | the two FastAPI apps |
| `ovcm/master/server.py` | init, certificates, running both listeners and the scheduler loop |
| `ovcm/agent/agent.py` | enrolment client and worker loop |
| `ovcm/agent/runner.py` | child process supervision |
| `ovcm/dashboard/index.html` | static dashboard (no build chain) |

## Scheduler

1. **Filter**: active, not drained, heartbeat fresh (< 30 s), telemetry present, not a
   master-host node unless the owner opted in, OS/architecture/node-list constraints,
   handler name and version supported, CPU slots / memory budget / scratch budget not
   exceeded by reservations, **real** available memory minus not-yet-started reservations
   minus the request ≥ headroom (1 GiB), scratch disk free ≥ request + 1 GiB.
2. **Score**: predicted seconds = work units × seconds-per-unit, where seconds-per-unit is
   the node's measured EWMA for that handler. If that is missing, it is the fleet median
   scaled by the node's relative `benchmark.cpu` speed. If nothing has been measured, a
   nominal constant (so ties fall to node name). This is multiplied by 1 + 0.5 × the node's
   current CPU use (the owner's own activity), and by 1.5 for an opted-in master-host node.
3. **Choose** the lowest prediction, ties broken by node name. The full candidate list with
   reasons is stored on the attempt as `rationale`. Jobs that fit nowhere stay queued with
   a `scheduler_note` such as `waiting: drained; stale heartbeat (41s old)`.

There is no LLM and no learned model. A single job is never split. Parallelism comes
from `batch.map` (independent items, results reassembled in stable order with failed
indices listed).

## Decision log

| # | Decision | Why |
|---|---|---|
| ADR-001 | Small pull-based agent, not Dask/Ray/HTCondor for MVP | enrolment, per-node auth, cross-platform whole-job execution and an audit trail are the product; Dask can come later as an adapter with its own leases |
| ADR-002 | Per-node bearer credential over pinned-CA TLS instead of mTLS | uvicorn 0.54 does not expose the client certificate to the app, so per-request identity binding and revocation were impossible with mTLS (see SECURITY.md) |
| ADR-003 | Python 3.14 as the single tested runtime | one version keeps the hash locks simple. All dependencies ship 3.14 wheels for win_amd64 and macOS x86_64 |
| ADR-004 | Two listeners (LAN HTTPS for workers, loopback HTTP for admin) | admin routes are absent from the network surface, not merely protected |
| ADR-005 | Ledger always in the OVCM home on the internal disk; `--data-dir` only moves artifacts | SQLite must not live on a shared or USB drive; exFAT/FAT drives cannot hold file permissions |
| ADR-006 | Handler registry moved out of `ovcm.handlers` | the child process imported pydantic through the package and took 1.1 s to start (measured); now 0.17 s |
| ADR-007 | `benchmark.cpu` verification by spot-recomputing up to 3 chains plus the aggregate | full recomputation would load the master PC as much as the job did; the spot check catches corrupted or mis-run results, not a deliberately forged one (workers are trusted) |
| ADR-008 | Master-host worker excluded unless `allow-compute on`, then penalised ×1.5 | the machine you sit at starts with a zero compute budget, plus keeping the master PC responsive when it does opt in |
| ADR-009 | `cryptography>=43,<49`, release pinned to 48.0.1 | cryptography 49.0.0–50.0.2 publish no Intel-macOS wheels (checked on PyPI 2026-11-26), so an older Intel Mac would need a Rust compiler. 48.0.1 is the last release with `macosx_10_9_universal2` wheels. Revisit when Intel-Mac support is dropped |
| ADR-011 | Multi-network master: a labelled address list, listeners managed dynamically per present IP, worker failover, address list pushed in heartbeats; since 0.6.7 the list order is a preference: workers move to the first address that answers (a LAN cable before Wi-Fi) | a laptop master is often used on home and office Wi-Fi. Binding 0.0.0.0 would also expose the port on Hyper-V/WSL virtual adapters, so OVCM binds only the listed IPs; hostnames go in the certificate but are never bind targets |
| ADR-012 | uvicorn `timeout_graceful_shutdown=5` | an idle keep-alive connection held one shutdown past the 30 s stop timeout (intermittent, seen once in the CLI test) |
| ADR-013 | Release push: master publishes verified bundle files; workers pull them only when pushed, re-verify hashes, and a stdlib-only updater (copied out of the package) installs, checks, rolls back if it can, restarts | an in-process `pip install` would replace files the running agent is using (e.g. pydantic-core's .pyd on Windows); an out-of-package updater avoids that |
| ADR-014 | Worker-side controls via files in `<home>/run` (pause flag, cancel requests, status JSON), not a local HTTP port | no extra listener on the worker; only the same OS user can control it |
| ADR-015 | Auto-start via HKCU `Run` + pythonw (Windows), LaunchAgent (macOS) | per-user, no admin. A Task Scheduler ONLOGON task can need elevation |
| ADR-016 | Removed nodes keep their row (renamed `<name>~removed~<id>`) | attempts and offload history reference them; the name becomes free for re-enrolment |
| ADR-017 | Disk pool as master-coordinated, encrypted, replicated 8 MiB chunks; workers pull tasks over a long poll | workers must not open ports (firewall approvals, attack surface); encryption on the master makes the exFAT drive and the workers' disks safe to use; the master already holds the only index (the ledger), so the pool adds no second source of truth |
| ADR-018 | "Pooled RAM" as sharded runs, not remote memory | one process cannot use another laptop's RAM over Wi-Fi at useful speed (≈ 1000× slower than local memory); splitting divisible work (test shards) uses each machine's RAM for its part |
| ADR-010 | Reference verification runs outside the ledger transaction, budget 250 k hashes | measured: verifying inside the lock serialised 8 concurrent completions and delayed the batch by 7.3 s (now 2.8 s) |
