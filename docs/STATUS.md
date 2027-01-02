# Status (v0.6.8)

Early software. This page says what has been checked and how, so you can judge it.

Legend. **Tested** = an automated test passes. **Tested (simulated)** = a real master and real
agents over real HTTPS, but all on one machine (integration evidence, not hardware acceptance).
**Used on real machines** = run by hand on separate physical laptops, not by an automated test.
**Untested** = code exists, never exercised. **Not built** = does not exist.

Run `ovcm selftest` to check your own install. The full suite is `python -m pytest`.

## Platforms

| Platform | State |
|---|---|
| Windows 10/11, Python 3.14 | Tested and used on real machines |
| macOS (Intel), Python 3.14 | Used on a real machine; `install.sh` and Apple-silicon builds are not tested by the suite |
| Linux (Docker) | Run it with [Docker](DOCKER.md). Tested (simulated): in a Debian 13 container with Python 3.14, `ovcm selftest` passes, and a compose stack of one master and two workers enrolled, restarted cleanly and placed 24 jobs by what each worker lends. The suite passes except release push (no Linux dependency lock yet), and two pool tests (`test_pool_refuses_bad_requests`, `test_lost_worker_and_lost_chunk_are_recopied`) sometimes fail on a slow machine. The multi-machine Docker setup, a native Linux install and start-at-sign-in are not built or not tested. Not used on real Linux machines |
| Python other than 3.14 | Unsupported: the dependency locks and tests target 3.14 |

## Capabilities

| Capability | State |
|---|---|
| Enrolment with single-use, expiring invites; per-node credentials; revocation | Tested |
| Private certificate authority, pinned-CA TLS; tampered or wrong CA refused | Tested |
| Admin API on loopback only; admin routes absent from the worker listener | Tested |
| Scheduler: capacity, free memory, scratch disk, headroom, battery and load; explains why a job waits | Tested |
| `benchmark.cpu` with the master recomputing a sample of the result | Tested |
| `batch.map` over many items, spread across workers | Tested (simulated) |
| Cancel, timeout, memory-limit stop; worker loss re-queued; stale results fenced | Tested |
| Master restart keeps running jobs and accepts each result once | Tested |
| Several master addresses (home, office, cable); workers fail over and return to the first that answers | Tested (simulated) and used on real machines |
| Registered projects: snapshot, dependency cache, pipelines, artifacts, `--shards`, `--paths`, `offload` | Tested (simulated) and used on real machines |
| Learned memory reservations (90th percentile of recent runs plus a margin) | Tested and used on real machines |
| Disk pool: 8 MiB encrypted chunks, 2 copies on different machines, re-copy after loss | Tested (simulated) and used on real machines |
| Release push to workers, with checksum verification and self-update | Tested (simulated) and used on real machines |
| Start at sign-in (Windows HKCU Run, macOS LaunchAgent) | Windows tested; macOS documented only |
| Dashboard | Served and API tested; the page's buttons are not covered by automated tests |
| Cancel on macOS; memory-limit kill on every OS | Untested |
| GPU use, containers, sandboxing of job code | Not built |
| Master high availability, multi-user accounts | Not built |
| mTLS client certificates, signed releases | Not built (see docs/SECURITY.md) |

## Known limitations

* One master, no failover; at-least-once execution (a job whose worker vanishes may run twice, so
  jobs should be safe to repeat).
* Job code is not sandboxed. A project job runs as the logged-in user on that worker (docs/PROJECTS.md).
* Wi-Fi is slow and shared: put large inputs in the pool or on the worker, and prefer many small
  jobs to one chatty one.
* Master-side verification of many results finishing at once is limited by Python's GIL
  (about 0.3 s each).
* Supervision of job processes is polling-based, not kernel isolation.
* A Windows machine on a "Public" network profile blocks workers until you add the scoped firewall rule
  in docs/INSTALL.md.
