# Troubleshooting

Start with `ovcm doctor` on the machine that misbehaves. Logs: `<home>/logs/master.log` or
`worker.log` (home = `%LOCALAPPDATA%\ovcm` on Windows, `~/Library/Application Support/ovcm` on macOS).

| Symptom | Likely cause | Fix |
|---|---|---|
| `ovcm selftest` prints `SELFTEST FAILED: <step>` | this install or machine cannot run OVCM; the failing step and its output say why | fix that step (rows below), then re-run it; if it persists, open an issue with the whole output |
| `selftest`: `home_filesystem` / exFAT | the temporary folder is on a FAT/exFAT drive (common when TEMP is on a USB disk) | `ovcm selftest --dir <folder on an NTFS/APFS/ext4 drive>` |
| `PREFLIGHT FAIL system_volume` | < 5 GiB free on C: / `/` | free space yourself (Disk Cleanup, `npm cache clean --force`, Docker prune, smaller pagefile). OVCM never deletes files |
| `PREFLIGHT FAIL home_filesystem` | OVCM home on FAT/exFAT | use the default home on the internal disk; only `--data-dir` may point at the USB disk |
| worker `preflight`: `master_reachable FAIL … timed out` | master PC firewall / Public network profile, wrong IP, different Wi-Fi | INSTALL.md §2 firewall step; `ipconfig` on the master PC; same SSID on both |
| `join`: `enrolment refused (401): invite expired / already used` | invites are single-use, 15 min by default | `ovcm invite --expires 30m` again |
| `join`: `ConnectError … CERTIFICATE_VERIFY_FAILED` | the `--master` address is not in the certificate, or the invite is from another master | use an address listed by `ovcm network` on the master PC, or add it there with `ovcm network add <ip>` |
| `join`: `… does not match its fingerprint` | invite file altered or corrupted in transit | create a fresh invite |
| `join`: `409 a node named … is already enrolled` | re-enrolling under the same name | `ovcm revoke <name>` on the master PC first, or pick a new name |
| node shows `stale` | worker stopped, asleep, or off the network | check the worker terminal / log; it reconnects by itself |
| master log: `none of the advertised addresses … is on this machine` | the master PC is on a network OVCM does not know | `ovcm network add <ip> --label <name>` while on that network |
| worker: `could not reach the master at any of …` / doctor: every master address `not reachable` | worker and master PC on different networks, master PC's IP changed, or office Wi-Fi blocks device-to-device traffic | same Wi-Fi for both; `ovcm network` on the master PC; ask IT about client isolation |
| job stays `queued`, note `waiting: …` | the note lists every node's reason | e.g. `drained` → `ovcm drain <n> --undo`; `only N MiB really available` → close apps or lower `resources.memory_mib`; `master host excluded` → add a worker or `ovcm allow-compute` |
| job `failed: timed out after Ns` | `policy.timeout_seconds` too low for that node | raise it in the manifest |
| job `failed: memory limit exceeded` | the process tree used more than `resources.memory_mib` | raise the request (must still fit the node budget) |
| job `failed: result verification failed` | the worker returned a result that does not match the reference computation | run `ovcm benchmark` on that node; suspect hardware/overclock instability |
| upload error `507 artifact store unavailable` | `--data-dir` volume unplugged or full | reconnect / free space; `ovcm doctor` |
| worker exits with code 4 | it was revoked | re-enrol with a new invite if intended |
| `ovcm` not found after install | PATH not refreshed | open a new terminal, or call `%LOCALAPPDATA%\ovcm-runtime\bin\ovcm.cmd` |
| `master is not running` from admin commands | master stopped or a different `--home` | `ovcm start`; check `ovcm --home …` consistency |
| `Address already in use` / `listen_port FAIL` | something else on 8443/8444, or a master already running | `ovcm stop`, or `ovcm init … --port 9443 --force` (workers must then use that port) |

Reset a worker completely (it will need a new invite):
`ovcm stop` → delete `<home>\secrets\node.json` → `ovcm init --role worker … --force` → `ovcm join …`.
