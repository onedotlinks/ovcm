# Running your own work on the pool: projects

A **project** is a git repository registered once on the master with a fixed list of **reviewed
commands** (argument lists, no shell) grouped into **pipelines**. Only registered projects and their
steps can run. A raw manifest cannot create a project job, and a client cannot send its own commands.

Two ready-made examples live in `examples/projects/`:

| File | For |
|---|---|
| `python-sweep.json` | a Python script run over many parameters at once (AI evaluation, simulations, quantum circuits) |
| `node-app.json` | a Node.js app's lint, test and build |

## Example: a parameter sweep split across machines

`examples/sweep/sweep.py` evaluates a two-qubit circuit on a 48 x 48 grid of angles (2304 circuits).
Every grid point is independent, so a slice of the grid can run on each machine.

```
# on the master, once (use the full path to your repository; it must be a git repository with the file committed)
ovcm project add sweep --file examples/projects/python-sweep.json --path "<full path to your repository>"

# on each worker, once: allow it to run registered project code (read the warning it prints)
ovcm projects on

# any time, on the master: split into 4 slices on up to 4 workers
ovcm run sweep sweep --shards 4 --wait
```

Each slice writes `results/shard-<i>-of-<n>.json`; OVCM returns the `results` folder as a zip
(`ovcm result <job-id> --download <folder>`). To sweep your own function, copy the script and replace
`evaluate()`; the slicing code stays the same. A step receives its slice as `--shard=<i>/<n>` (from
`shard_args`) and as the environment variables `OVCM_SHARD_INDEX` and `OVCM_SHARD_TOTAL`.

## What happens on `ovcm run`

1. **Snapshot (on the master):** every git-tracked file as it is in the working tree, uncommitted
   edits included. Untracked and git-ignored files are excluded (a project may list
   `untracked_paths` to include some), and `.env` / `.env.*` files are **always** excluded, even if
   tracked (`.env.example` is kept). The archive is deterministic and stored on the master by its
   SHA-256. Nothing in the repository is modified.
2. **Placement:** only workers that opted in (`ovcm projects on`) and have the project's runtimes
   are eligible. The reason a job is waiting is shown in its note.
3. **On the worker:** the snapshot is fetched over the authenticated connection (only by the worker
   the job is assigned to), checked against its SHA-256 and cached. It is unpacked with tarfile's
   `data` filter (no links, devices, absolute paths, `..`), with a size cap. The steps run in order
   with a **clean environment**: only PATH and system variables, `CI=true`, and HOME / APPDATA /
   USERPROFILE pointing into the job folder, so the machine owner's tokens and other projects'
   files are not exposed. It stops at the first failing step.
4. **Back on the master:** a per-step table (status, exit code, time, peak memory), each step's log,
   and the configured `artifacts` folders zipped. A failing step is **final**: it is not retried on
   another worker. Worker loss or a timeout is retried.

## Worker requirements

* OVCM installed and enrolled (docs/INSTALL.md).
* `ovcm projects on`: an explicit opt-in. **This runs the project's own code, and anything it
  installs, on that machine as the logged-in user, without a sandbox.** It cannot read `.env` files
  or tokens through the environment, but a malicious dependency could still read that user's files.
  Opt in only on machines and repositories you trust.
* The project's runtimes on PATH (for example Node for `node-app.json`), and internet access if its
  install step downloads packages.

## Registering another project

Copy an example and edit it: `path`, `steps` (`name`, `argv`, optional `"kind": "install"`),
`pipelines`, `runtimes`, `artifacts`, `cache_key_files` and resources (`cpu_slots`, `memory_mib`
reserved when the job is placed, `memory_limit_mib` at which the run is stopped, `scratch_mib`,
`timeout_seconds`). Then `ovcm project add <name> --file <file> --path <repo folder>`. Review the
printed commands: they are exactly what will run on workers.

* `"shard_args": ["--shard={index}/{total}"]` on a step lets `ovcm run <project> <pipeline> --shards N`
  split it into N parts on different workers.
* `"path_args": ["src/"]` lets a run name files or folders under those prefixes to append to the step:
  `ovcm run <project> test --paths src/a.test.ts`. Only plain relative paths are accepted (no
  options, no `..`), so a worker runs nothing but the reviewed command plus file names.
* A first argument of `@python` runs the worker's own OVCM runtime Python, whose path differs per
  machine, so never write an absolute path to it.
* Reservations are learned: after enough runs the master reserves the 90th-percentile peak memory it
  measured (plus a margin) instead of your configured `memory_mib`, so small jobs stop blocking
  weak machines.

`ovcm offload` runs a registered project's pipeline from the folder you are in (including a git
worktree) on a free worker and falls back to a local command if none is free, which suits coding
agents and editors that would otherwise load your main machine.
