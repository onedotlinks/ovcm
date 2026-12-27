# Operating OVCM

## Everyday commands (on the master PC)

| Command | What it does |
|---|---|
| `ovcm nodes` | every node, state (online / stale / drained / revoked / never-seen), live free RAM, budgets in use |
| `ovcm jobs [--status running]` | recent jobs, newest first |
| `ovcm result <job-id> [--download DIR]` | attempts, which node, timing, scheduler rationale, verification, artifacts (hash-checked on download) |
| `ovcm submit --manifest FILE [--wait]` | queue a job; `--wait` prints the result |
| `ovcm cancel <job-id>` | stop a job; a running process tree is terminated on the worker |
| `ovcm drain <node>` / `--undo` | stop giving a node new work (running jobs finish) |
| `ovcm revoke <node>` | refuse that node's credential from now on; it must re-enrol with a new invite |
| `ovcm allow-compute <node> on/off` | let a worker that runs on the master PC itself take jobs (off by default) |
| `ovcm benchmark [--trials 3] [--save report.json]` | cpu / disk / network benchmark on each online compute node |
| `ovcm doctor` | checks configuration, certificate, master health, artifact store, node freshness |
| `ovcm audit` | enrolment, revocation, submissions, results, policy changes |
| `ovcm --json <command>` | machine-readable output for scripts |

Exit codes: `0` ok, `1` error / job not succeeded, `2` usage, `3` preflight refused, `4` worker was revoked.

## On a worker: pause, stop, restart, cancel, leave

| Command (run on the worker) | Effect |
|---|---|
| `ovcm status` | running?, paused?, connected master, jobs running here, auto-start |
| `ovcm pause` / `ovcm resume` | finish current jobs, take no new work / take work again (the master shows `paused`) |
| `ovcm stop` / `ovcm stop --drain` | stop now (running jobs go back to the master and are retried elsewhere) / let them finish first |
| `ovcm restart [--drain]` | stop, then start in the background |
| `ovcm work` | jobs running on this machine |
| `ovcm work cancel <job-id or all>` | stop that work here; the master retries it on another worker (if idempotent) |
| `ovcm work clean` | delete finished job folders from scratch now |
| `ovcm leave --yes` | unenrol from the master (removes the credential and auto-start; needs a new invite to rejoin) |
| `ovcm autoupdate on/off` | accept or refuse releases pushed by the master |

## On the master: remove a worker

`ovcm node remove <name>`, or the **Remove** button on the dashboard: the worker's credential is refused from
then on (its agent stops), its running work is retried elsewhere, its history stays in the offload monitor,
and its name is free to enrol again with a new invite. `ovcm revoke` refuses the credential but keeps the
node listed. `ovcm rename <name>` renames the master (or a worker's local name).

## Pushing new releases to workers

```powershell
ovcm release publish C:\path\OneDot-OVCM-v0.3.1.zip   # copies wheel + locks, verified against the bundle's SHA256SUMS
ovcm release push 0.3.1 --all                           # or --node laptop1 --node laptop2
ovcm release                                            # who runs what, pushed version, status
ovcm release cancel [--node laptop1]
```
Also on the dashboard (Releases panel). Each worker that accepts pushes: stops taking work, lets its jobs
finish, downloads the wheel and its OS lock from the master over its authenticated connection, checks both
SHA-256s, hands over to a standalone updater, stops, and is restarted by the updater on the new version.
The updater installs the hash-pinned dependencies (from PyPI, so workers need internet access), then the
wheel, then checks that `ovcm --version` reports the new version. If not, it reinstalls the previous wheel
when one is cached from an earlier push. The result shows up as the worker's status (`updated to …` or
`update to … failed: …`), and the log is `%LOCALAPPDATA%\ovcm\logs\update.log` on the worker.

* Workers on 0.2.0 or older do not understand pushes: upgrade them once with Setup.cmd from the new bundle.
* The master itself is upgraded with Setup.cmd on the master (`ovcm stop` → install → `ovcm start`).
* The first push to a worker has no cached previous wheel, so a failed install cannot roll back; the
  worker then needs Setup.cmd. Later pushes can roll back.

## Offload monitor (dashboard)

Shows what has been done on workers instead of the master: work running now (worker, job, how long),
per-worker busy time (all time and last 24 h), share of the total, succeeded / failed / lost / cancelled,
and recently finished work. Busy time = wall time of succeeded attempts. It is the compute the master did
not have to do, **not** a measured speed-up of the master (see BENCHMARKS.md for that method).
API: `GET /admin/v1/offload`.

## Job lifecycle

`queued → leased → running → succeeded | failed | cancelled | lost`

* The scheduler reserves CPU slots, memory and scratch on the chosen node **before**
  assignment, and records why it chose that node (visible in `ovcm result`).
* A worker renews its lease with every heartbeat (~5 s). If the master hears nothing for
  the lease period (60 s by default), the attempt is `lost`. Idempotent jobs go back to
  `queued` (up to `max_attempts`); non-idempotent jobs stay `lost` for you to decide.
* A late result from a lost or superseded attempt is refused (fencing by lease token
  and current-attempt check) and recorded as `attempt.result_rejected` in the audit log.
* Delivery is at-least-once: an idempotent job can run twice, and its side effects can happen twice.

## Master restart

Stop and start at any time (`ovcm stop`, `ovcm start`). The ledger is SQLite in WAL mode,
synchronous=FULL, on the internal disk. On start the master extends active leases by one
lease period so live workers can reconnect, and results they report are accepted once.
Workers retry the connection with backoff and keep their jobs running in the meantime.

The master is a single point of failure. There is no high availability. While it is down,
no new work is scheduled.

## Several networks (home / office) and IP changes

The master holds a list of its addresses, one per network. Its worker listener runs on
every listed IP the master PC has right now and follows Wi-Fi changes within ~10 s.

| Situation | Command |
|---|---|
| see addresses, which network you are on, what is listening | `ovcm network` (master) / `ovcm network` (worker: known master URLs) |
| new network, or the master PC got a new IP | `ovcm network add <ip> --label <name>` on the master PC: certificate re-issued, picked up immediately, no restart |
| retire an old address | `ovcm network remove <ip>` |
| worker that was offline when an address was added | `ovcm network add https://<ip>:8443` on the worker, then restart it |

Connected workers receive the master's current list with every heartbeat and save it, so
they normally need nothing. A worker tries the address that worked last, then the others,
and backs off only after a full round. A new address is only used if it presents a
certificate from the master's CA. Workers trust the CA, not the individual certificate,
so re-issuing it never requires re-enrolment.

## Disk and storage

* Worker scratch: `<home>/scratch/jobs/<attempt-id>/`, deleted 24 h after the job (on agent start).
* Artifacts: `<data-dir>/artifacts/<job-id>/<attempt-id>/…` on the master. Limits: 64 MiB per
  file and 256 MiB per attempt (configurable in `config.json`).
* If the artifact volume (e.g. an external disk) is unplugged or full, uploads fail with HTTP 507,
  the attempt fails cleanly, and `ovcm doctor` reports `artifact_store FAIL`.
* Nothing automatically deletes artifacts. Remove old `artifacts/<job-id>` folders yourself
  when you no longer need them.

## Disk pool (0.5.0)

One store made of free space on several machines. It holds data you put into it; it is not a
drive that programs run from, and every read and write travels over Wi-Fi through the master PC.

```
ovcm pool dir <drive>:\ovcm-pool          # the master PC's share: a folder on a larger drive (once)
ovcm pool                            # holders, quotas, usage, copy health
ovcm pool put C:\data\big.zip backups/big.zip
ovcm pool put C:\data\photos       # a folder: every file under photos/
ovcm pool ls                         # path, size, copies (2/2), which machines, readable now?
ovcm pool get backups/big.zip C:\restore\big.zip   # SHA-256 checked before the file appears
ovcm pool rm backups                 # a file or a whole folder
ovcm pool quota laptop1 30           # GB this worker gives; also on the dashboard (Save)
ovcm pool disable master             # move everything off the master PC's share (copy first, then delete)
```

* **Copies.** Each 8 MiB chunk is kept on 2 different machines (`pool_replicas` in config.json).
  With fewer holders than that, `ovcm pool` shows chunks "waiting for another copy" until more
  machines (or space) are available. A worker on the master PC itself never counts as a second machine.
* **Reading** needs one holder of every chunk switched on. `ovcm pool ls` shows "readable now".
* **Pool drive unplugged.** New uploads go to a holding area on the system drive (2 GB, `pool_staging_mib`) until
  workers hold the copies, then that area is emptied. The pool checks a marker file, so a
  different drive that gets the same drive letter is never written to.
* **Workers.** 0.5.0 workers join the pool automatically with a 20 GB quota (change it on the
  dashboard), store only encrypted chunks under `<scratch>\pool`, never fill their disk below
  10 GB free, and can refuse new data with `ovcm pool off` (their existing data is first copied
  elsewhere by the master PC, then deleted). Removing a worker makes the master PC re-copy its chunks from
  the other copy.
* **What must be backed up:** `secrets\pool.key` and `ledger.sqlite` on the master PC. Without the key
  the chunks cannot be decrypted; without the ledger nobody knows which chunk belongs to which file.

## Sharded runs: using several machines' RAM for one suite (0.5.0)

`ovcm run node-app test --shards 2` splits steps that declare `shard_args` (e.g. a test runner's
`--shard={index}/{total}`) into 2 jobs placed on different workers, each within that worker's RAM.
Install steps run in every shard (from each worker's dependency cache); other steps (typecheck,
build) run in shard 1 only. Shards see `OVCM_SHARD_INDEX` / `OVCM_SHARD_TOTAL`. A single process
still cannot use another machine's memory.

## Offloading from worktrees and coding agents (0.6.0)

```
ovcm run node-app test --path .                 # snapshot the worktree you are in, not the registered folder
ovcm offload -- npx vitest run                 # test pipeline on a free worker, else this command here
ovcm offload -p check -- npm run check         # another pipeline, with its local fallback
```

`ovcm offload` finds the registered project from the current folder (any git worktree of its
repository), checks that a worker is online, idle and has the project's memory plus headroom free,
and only then snapshots and submits. It prints the worker's output and exits with the step's exit
code. It runs the local command instead when OVCM is not set up, the master is not running, no
worker is free, nobody starts the job within `--start-timeout` (30 s; the job is cancelled), or the
worker could not finish for a reason other than a failing step (lost, out of memory). A failing
step on the worker is a real failure: it is not re-run locally.

A project can wrap this in its own script and tell coding agents to call it for full-suite runs, so a
handful of agents share the workers instead of each loading the master PC.

## Backup and restore (master)

Back up the whole OVCM home (`%LOCALAPPDATA%\ovcm`): `config.json`, `secrets\` (CA key!),
`ledger.sqlite*`, plus the artifact data dir if it is elsewhere. Stop the master first,
or copy `ledger.sqlite`, `ledger.sqlite-wal` and `ledger.sqlite-shm` together. Restore =
put the folder back and `ovcm start`. An external pool drive is a storage location, not a backup
of the same data.

Losing `secrets\ca.key` means every worker must re-enrol (new CA → new invites).
Losing `secrets\pool.key` or the ledger makes the disk pool unreadable (see Disk pool).

## Rollback / uninstall

1. `ovcm drain <node>` for each worker and wait until `ovcm jobs --status running` is empty.
2. On each worker: `ovcm stop`, then `uninstall.ps1` (Windows) or `sh uninstall.sh` (macOS).
3. On the master PC: `ovcm stop`, then `uninstall.ps1`.
4. Configuration, keys, ledger and artifacts are kept unless you pass `-PurgeData` /
   `--purge-data` and type `DELETE`. An artifact directory outside the OVCM home (e.g. on another drive)
   is never deleted by the script.
5. Remove the firewall rule / autostart task if you created them (see INSTALL.md).

To go back to an earlier release: keep its zip, run its `install.ps1` / `install.sh`. The
installer reinstalls that wheel into the same environment and keeps your data. Ledger
migrations only move forward, so restore a ledger backup if a newer release migrated it.
