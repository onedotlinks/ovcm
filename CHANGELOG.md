# Changelog

## 0.6.8 (first public release)

First public source release by OneDot Links Inc under Apache-2.0.

* `ovcm selftest`: a one-command install check (throw-away master and worker on loopback, a
  verified job, clean removal).
* `examples/sweep` and `examples/projects/python-sweep.json`: a parameter sweep that splits across
  workers with `ovcm run <project> <pipeline> --shards N`.
* Generic project examples (`node-app.json`) replace the maintainers' private ones.

Earlier development history (0.1 - 0.6.8: enrolment and TLS, scheduler, multi-network failover, release
push, disk pool, registered projects, learned memory sizing, offload) is summarised in
`docs/STATUS.md` and `docs/ARCHITECTURE.md`.
