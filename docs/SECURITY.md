# Security model

OVCM is for a few **trusted machines owned by one person on a private LAN**, running
**trusted, allowlisted workloads**. It is not a sandbox for hostile code and not safe
to expose to the internet.

## Network surfaces

| Listener | Bound to | Protocol | Who | Routes |
|---|---|---|---|---|
| Worker API | each advertised LAN IP the machine currently has (e.g. home and office Wi-Fi), port 8443; follows network changes | HTTPS (TLS ≥ 1.2) | enrolled workers | health, enroll, heartbeat, lease, start, artifact upload, complete, ping, network benchmark |
| Admin API + dashboard | `127.0.0.1` only, port 8444 | HTTP (loopback) | the owner on the master PC | everything administrative, OpenAPI docs at `/docs` |

Admin routes do not exist on the worker listener (tested: 404). The admin listener also
rejects any non-loopback client address. No UPnP, no port forwarding, and OVCM never
changes firewall settings itself.

## Trust establishment

1. `ovcm init --role master` creates a local CA (ECDSA P-256) and a server certificate
   whose SANs are the advertised addresses plus localhost.
2. `ovcm invite` creates a random 256-bit single-use token with an expiry (default 15 min).
   Only its SHA-256 hash is stored. The invite **file** carries the token, the CA certificate
   and the CA's SHA-256 fingerprint. The file is written with owner-only permissions and is
   never passed as a command-line argument.
3. `ovcm join` checks the CA against the fingerprint, then connects with **only that CA
   trusted** (system roots are not loaded; hostname verification on; `verify=False` appears
   nowhere in the code). The invite is consumed atomically (`UPDATE … WHERE used_at IS NULL
   AND expires_at >= now`), so a replay or a race loses. Failed attempts are audited and
   rate-limited (10 per IP per 10 minutes).
4. The master returns a per-node random 256-bit credential. The worker stores it owner-only.
   The master stores only its hash.

Discovery (mDNS) is not implemented. Enrolment is always manual with an invite.

**Several networks.** The master can list addresses on more than one network (home, office).
The list reaches workers only inside authenticated heartbeat replies over the pinned-CA
connection, and a worker uses a newly learned address only if it presents a certificate
from the master's CA. An address that answers with any other certificate is skipped, never
trusted. An office Wi-Fi shared with many people is a weaker setting than the private home
LAN the design assumes; see INSTALL.md §3b.

## Request authentication and authorisation

* Every worker request carries `Bearer <node-id>.<credential>`. On **every** request the
  master looks up the node, compares the hash in constant time, and refuses revoked nodes
  (403). Revocation takes effect on the next request; the agent then stops itself.
* Job access is bound to the node and the lease: start, upload and complete require the
  attempt to belong to the calling node (else 404), the lease token to match, and the
  attempt to still be current (else 409, the fencing that rejects stale results). A worker
  cannot list or read other jobs, create jobs, or reach admin routes.
* Admin requests need the admin token (separate from all node credentials), sent as a
  header, never a cookie. Cross-site pages therefore cannot ride on a login. Mutating
  requests with a foreign `Origin` are refused anyway. The dashboard escapes all data
  (`textContent` only), sends CSP and `X-Frame-Options: DENY`.

### Decision: bearer credential instead of mTLS (ADR-002)

mTLS client certificates would be a stronger choice. uvicorn (0.54, checked in its source) can
*require* a client certificate but does not expose which certificate was presented to the
application. So the app could not bind a request to a node or check revocation per
request, which is the property that matters. MVP therefore uses server-authenticated TLS
with a pinned CA plus a per-node 256-bit credential checked against the registry on every
request. Revisit when the server stack exposes peer certificates (or by terminating TLS in
a small custom layer).

## Job execution

* Only allowlisted handlers (`ovcm.registry`) run: `benchmark.cpu`, `benchmark.io`,
  `benchmark.network`, `batch.map`. Manifests with unknown handlers, unknown fields or
  out-of-range parameters are rejected at submission (pydantic, `extra="forbid"`).
  There is no shell string, no pickle, no code upload, no package install.
* Handlers run as the logged-in user in a child process: `python -I -m ovcm.handlers.run`,
  `shell=False`, argv list, working directory = per-job folder, **minimal environment**
  (no inherited variables, so no tokens or cloud credentials; TEMP/HOME point into the job
  folder; BLAS/OpenMP thread counts = reserved CPU slots).
* Timeouts, cancellation and memory/scratch limits are enforced by polling and terminating
  the whole process tree. This is best-effort supervision, **not** kernel isolation. Only
  run code you trust.
* Outputs are collected from the job's `out/` folder only. Symlinks, non-regular files and
  paths outside the folder are refused. Names are limited to a portable character set
  (no `..`, absolute paths, drive letters, backslashes or Windows reserved names). Files are
  SHA-256 hashed, size-capped, re-hashed by the master and stored atomically. No archives
  are extracted in v0.1, so archive bombs cannot reach the system.

## Release push (ADR-013)

Pushing a release means the master installs software on the workers, so whoever controls the master
controls the workers. That was already largely true (the master assigns their work), but a push goes
beyond the handler allowlist. Safeguards:

* Only an owner on the master can publish (`ovcm release publish`, which reads a local bundle) and push
  (admin API, loopback + admin token). Both are audited (`release.pushed`, worker-reported outcomes).
* Publishing checks each file against the bundle's `SHA256SUMS.txt`. The worker fetches only from its
  pinned-CA, authenticated connection, only files the master pushed **to that node**, and checks each
  SHA-256 again before installing. Dependencies install with `--require-hashes --only-binary=:all:`.
* Each worker can refuse pushes: `ovcm autoupdate off`.
* Bundles are not code-signed. Integrity rests on the hashes, and authenticity on who can reach the
  master's admin API. Signing releases with an owner key is a possible next step.

## Disk pool (ADR-017)

* Chunks are encrypted on the master with AES-256-GCM (random nonce, the file id and chunk index as
  associated data) before they leave it. Workers and the pool drive hold ciphertext only; the key
  (`secrets/pool.key`) never leaves the master. exFAT/FAT cannot hold file permissions, so this is what
  protects pool data on such a drive.
* Chunk names are the SHA-256 of the encrypted bytes; the master and the workers check every chunk
  when it arrives, so a corrupted or swapped copy is detected and dropped.
* A worker can fetch only chunks it was asked to store, and upload only chunks it was asked to send.
  Worker endpoints are on the existing authenticated LAN listener; workers open no port.
* Pool upload, download, delete and quota changes are admin-only (loopback + admin token) and audited.
* What this does not hide: file sizes, chunk counts and timing are visible to a holder. Paths live in
  the master's ledger only.

## Secrets at rest

`<home>/secrets/`: `ca.key`, `server.key`, `admin_token`, `pool.key` (master), `node.json` (worker).
On Windows each file gets a **protected DACL with a single entry for the current user**
(set through `SetFileSecurityW`). This also strips the explicit SYSTEM/Administrators
entries Python 3.14 copies from private folders, which `icacls /inheritance:r` would leave.
On macOS the mode is 0600. Preflight refuses an OVCM home on FAT/exFAT, which cannot hold
permissions. Tokens and keys are never logged.

## Audit

The ledger's `audit` table records: invite created, enrolment accepted/rejected (with
reason and IP), node drained/undrained/revoked, compute policy changes, job submitted /
assigned / started / succeeded / failed / cancelled / lost, rejected stale results, batch
completion, master start. Telemetry contains machine-level numbers only (CPU %, memory,
scratch disk, battery). No usernames, process lists or file names.

## Rotation

* Server certificate: `ovcm cert renew` (397-day validity; renew yearly). `ovcm network add/remove` re-issues it
  automatically when an address changes. Workers trust the CA, so no re-enrolment is needed.
* CA (10 years): to rotate, back up and remove `secrets/ca.key` and `secrets/ca.pem`, re-run
  `ovcm init --role master … --force`, restart, then re-enrol each worker with a new invite.
* Admin token: delete `secrets/admin_token`, re-run `init --force`, restart.
* A lost or stolen worker: `ovcm revoke <node>`.

## Not covered (known limits)

Hostile code on a worker, a compromised master PC user account, physical access, a hostile LAN
attacker who can also steal an invite file in transit, and denial of service.
