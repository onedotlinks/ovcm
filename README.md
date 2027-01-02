# OVCM: a pool of your old computers

**OVCM** (OneDot Virtual Compute Machine) turns the laptops and desktops you already own, old or
new, Windows or macOS, into one pool of compute that you control from a single machine. It is built
for students, solo founders and researchers who have a few weak computers and want to run more
experiments (parameter sweeps, batch evaluation, many small simulations, test suites) without
renting cloud machines or throwing hardware away.

Made by **OneDot Links Inc**. Licensed under [Apache-2.0](LICENSE).

**[Watch the 3-minute demo](https://ovcm.onedotlinks.com/demo/)**: two workers lend different CPU and memory, and the master places 24 jobs by what each can take.

```
        one machine you sit at                      your other computers
   +---------------------------------+        +------------------------+
   |  master: job list, scheduler,   | <----- |  worker: pulls a job,  |
   |  dashboard, secure API          |  HTTPS |  runs it, returns the  |
   +---------------------------------+        |  result (verified)     |
                                              +------------------------+
```

> [!TIP]
> **Where OVCM helps.** Running **many independent runs on spare machines**: hyperparameter sweeps,
> batch evaluation or embedding of a dataset, regression and prompt tests over many cases, and many
> small simulations or quantum circuits. It also **offloads test suites and builds from your main
> machine**, which suits teams using coding agents.
>
> It does not train or serve one large model across machines, and it does not use GPUs.

## Try it in one minute

You need Python 3.14.

```
python -m pip install .                  # from a clone of this repository
ovcm selftest                            # a throw-away master + worker on this machine run a job
```

`ovcm selftest` starts a master and a worker on loopback, enrols the worker with a real invite, runs
a job the master verifies by recomputing a sample, then stops and deletes everything. It takes about
half a minute and touches no network beyond your own machine. If it prints `SELFTEST PASSED`, the
install works. If it fails it says which step and what to do next.

On Linux, or to try a master and two workers on one computer, use Docker:
`docker compose up -d --build` ([docs/DOCKER.md](docs/DOCKER.md)).

## Use it on your own machines

On the machine you sit at (the master):

```
ovcm init --role master --name master --advertise <this-computer's-LAN-IP>
ovcm start --detach
ovcm invite --out invite.json                 # a one-time secret: carry it by USB stick, not chat
```

On each other computer (a worker):

```
python -m pip install .
ovcm init --role worker --name laptop1 --master https://<master-LAN-IP>:8443
ovcm join --invite-file invite.json
ovcm start --detach
```

Back on the master:

```
ovcm nodes                                    # who is online and how much each can take
ovcm submit --manifest examples/batch.json --wait
ovcm dashboard                                # how to open the control panel
```

Step-by-step, with the Windows firewall step and starting at sign-in: [docs/INSTALL.md](docs/INSTALL.md).

## What it is good at

* **Many independent jobs.** A parameter sweep, a batch of model evaluations, thousands of small
  quantum circuits, a test suite split into parts. Each job runs on one machine, so slow Wi-Fi
  does not hurt. See [docs/PROJECTS.md](docs/PROJECTS.md) and `examples/sweep/`.
* **Not disturbing the people using the machines.** A worker looks at its own free memory, CPU and
  battery before accepting work and declines when the machine is busy. It never evicts your work.
* **Mixed, aging hardware.** Windows and Intel macOS today; one install per machine, no
  administrator rights for OVCM itself.
* **Keeping data safe.** Machines enrol with single-use invites, talk over TLS with a private
  certificate authority, workers open no ports, and an optional disk pool stores 2 encrypted copies
  of your files on different machines.

## What it is not

* It does not make several computers behave like one bigger computer. A job runs on one machine,
  and memory is not pooled.
* It does not make one program faster. Parallelism comes from many jobs.
* It does not isolate hostile code. Run only code you trust on machines you own
  ([docs/SECURITY.md](docs/SECURITY.md)).
* It has one master and no failover. If the master is off, nothing new starts.

## Status

Early software (version 0.6.x). The core (enrolment, scheduling, result checks, project runs, disk
pool) works and is covered by an automated suite, and has been used on real laptops over Wi-Fi and a
direct cable. Linux runs in Docker ([docs/DOCKER.md](docs/DOCKER.md)) and is tested there, but has no
native installer and has not been used on real Linux machines. Read [docs/STATUS.md](docs/STATUS.md) for exactly what is tested
and what is not.

## Documents

| | |
|---|---|
| [docs/INSTALL.md](docs/INSTALL.md) | exact steps per machine, firewall, autostart |
| [docs/PROJECTS.md](docs/PROJECTS.md) | run your own scripts and test suites on the pool, including sweeps |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | commands, job lifecycle, updates, backup, rollback, disk pool |
| [docs/SECURITY.md](docs/SECURITY.md) | trust model, what is and is not protected |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | design, scheduler, decision log |
| [docs/STATUS.md](docs/STATUS.md) | what is tested, simulated, untested |
| [docs/BENCHMARKS.md](docs/BENCHMARKS.md) | how to measure your own pool |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | symptom, cause, fix |
| [CONTRIBUTING.md](CONTRIBUTING.md) | development setup and the checks to run before a pull request |

## Development

```
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"      # Windows: .venv\Scripts\python
.venv/bin/python -m pytest                       # about 4 minutes
.venv/bin/python scripts/build_release.py        # release bundle for pushing updates to workers
```
