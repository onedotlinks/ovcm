# Measuring your own pool

OVCM ships its own benchmark, so you measure your machines instead of trusting anyone's numbers.

```
ovcm benchmark --trials 3                 # on the master; runs on every online compute node
ovcm benchmark --trials 3 --save report.json
```

Each node runs one warm-up and then `--trials` measured runs of three handlers. The table shows the
median and the population standard deviation (`+/-`).

| Column | Handler | Measures |
|---|---|---|
| CPU MH/s (1 slot) | `benchmark.cpu` | SHA-256 hashing speed of one core, which the master spot-checks by recomputing part of the result |
| DISK WRITE MiB/s | `benchmark.io` | writing a file and forcing it to disk, in the worker's scratch folder |
| NET DOWN Mbit/s, RTT ms | `benchmark.network` | downloading data from the master over TLS, and a round trip |

How to read it:

* CPU numbers per slot let you see which machines are worth giving big jobs. A thermally limited
  laptop or one busy with other programs scores low, and the scheduler already prefers faster nodes.
* A loopback "network" number (master and worker on one machine) measures TLS and Python
  overhead, not your Wi-Fi. Measure with workers on the real network.
* Run it when the machines are idle and again while you work on them to see how much headroom you
  really have.

## Does the pool help your workload?

1. Time one job alone on one worker: `ovcm submit --manifest <your job> --wait` and note its wall time.
2. Submit the same job as a `batch.map` of N items (see `examples/batch.json`) and note the wall time
   from the first start to the last finish.
3. Compare N x (single time) with the batch time. Items that are small relative to scheduling and
   upload cost (a few seconds) show less gain; jobs of tens of seconds or more scale close to the
   number of free slots.

Whatever number you get, whether it is better or worse than you hoped, it is the number to trust.
