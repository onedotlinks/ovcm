"""HTTP surfaces of the master.

Two separate ASGI apps on two listeners:

* ``worker_app`` - HTTPS on the advertised LAN address. Enrolment, heartbeat,
  leases, artifact upload, completion. No admin routes exist on this listener.
* ``admin_app``  - plain HTTP bound to 127.0.0.1 only. Dashboard, admin API and
  OpenAPI docs, protected by the admin token. Auth is a header (never a cookie),
  so cross-site requests cannot carry it; mutations also check ``Origin``.
"""

from __future__ import annotations

import collections
import hashlib
import ipaddress
import time
from importlib import resources

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from .. import API_VERSION, __version__
from ..artifacts import ArtifactError
from ..security import token_matches
from .service import MasterService, ServiceError

MAX_JSON_BYTES = 4 * 1024 * 1024


def _err(e: ServiceError) -> HTTPException:
    return HTTPException(status_code=e.status, detail=e.message)


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


class _EnrollLimiter:
    """At most ``limit`` failed enrolment attempts per client IP per window."""

    def __init__(self, limit: int = 10, window_s: float = 600):
        self.limit, self.window = limit, window_s
        self.failures: dict[str, collections.deque] = collections.defaultdict(collections.deque)

    def blocked(self, ip: str) -> bool:
        q = self.failures[ip]
        while q and q[0] < time.time() - self.window:
            q.popleft()
        return len(q) >= self.limit

    def fail(self, ip: str) -> None:
        self.failures[ip].append(time.time())


def _deterministic_stream(size: int):
    block = hashlib.sha256(b"ovcm-net").digest() * 32768  # 1 MiB
    sent = 0
    while sent < size:
        n = min(len(block), size - sent)
        yield block[:n]
        sent += n


def expected_net_sha(size: int) -> str:
    h = hashlib.sha256()
    for chunk in _deterministic_stream(size):
        h.update(chunk)
    return h.hexdigest()


async def _json_body(request: Request, limit: int) -> dict:
    import json as _json

    data = bytearray()
    async for part in request.stream():
        data += part
        if len(data) > limit:
            raise HTTPException(413, "request body too large")
    try:
        body = _json.loads(bytes(data) or b"{}")
    except ValueError:
        raise HTTPException(400, "invalid JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "expected a JSON object")
    return body


def _limit_body(app: FastAPI) -> None:
    @app.middleware("http")
    async def limit(request: Request, call_next):
        path = request.url.path
        # Streamed bodies are size-checked by their own handlers.
        if "/artifacts/" not in path and "/pool/" not in path and path != "/v1/net/upload":
            cl = request.headers.get("content-length")
            if cl and cl.isdigit() and int(cl) > MAX_JSON_BYTES:
                return JSONResponse({"detail": "request body too large"}, status_code=413)
        return await call_next(request)


# =================================================================== worker API

def build_worker_app(svc: MasterService, master_urls=lambda: []) -> FastAPI:
    app = FastAPI(title="OVCM worker API", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    _limit_body(app)
    limiter = _EnrollLimiter()

    def node_auth(request: Request, authorization: str | None = Header(None),
                  x_ovcm_api: str | None = Header(None)) -> dict:
        if x_ovcm_api is not None and x_ovcm_api != str(API_VERSION):
            raise HTTPException(426, f"agent speaks API v{x_ovcm_api}, master speaks v{API_VERSION}")
        try:
            return svc.authenticate(authorization)
        except ServiceError as e:
            raise _err(e) from None

    @app.get("/v1/health")
    def health():
        return {"ok": True, "api_version": API_VERSION, "version": __version__}

    @app.post("/v1/enroll")
    def enroll(request: Request, body: dict = Body(...)):
        ip = _client_ip(request) or "?"
        if limiter.blocked(ip):
            raise HTTPException(429, "too many failed enrolment attempts; wait and use a fresh invite")
        token = body.pop("token", None)
        for k in ("name", "cpu_slots", "memory_mib", "scratch_mib"):
            if k not in body:
                raise HTTPException(400, f"missing {k}")
        if not isinstance(token, str) or not token:
            limiter.fail(ip)
            raise HTTPException(401, "invalid invite")
        try:
            return svc.enroll(token, body, ip)
        except ServiceError as e:
            if e.status == 401:
                limiter.fail(ip)
            raise _err(e) from None

    @app.post("/v1/heartbeat")
    def heartbeat(request: Request, body: dict = Body(...), node: dict = Depends(node_auth)):
        reply = svc.heartbeat(node, body, _client_ip(request))
        # Every address the master can be reached at (home, office, ...), so workers can
        # fail over when the master's laptop moves between networks.
        reply["master_urls"] = master_urls()
        return reply

    @app.post("/v1/lease")
    def lease(node: dict = Depends(node_auth)):
        if node["drained"]:
            return {"assignments": [], "drained": True}
        return {"assignments": svc.assignments(node), "drained": False}

    @app.post("/v1/attempts/{attempt_id}/start")
    def start(attempt_id: str, body: dict = Body(...), node: dict = Depends(node_auth)):
        try:
            return svc.start_attempt(node, attempt_id, body.get("lease_token", ""))
        except ServiceError as e:
            raise _err(e) from None

    @app.put("/v1/attempts/{attempt_id}/artifacts/{path:path}")
    async def upload(attempt_id: str, path: str, request: Request,
                     x_ovcm_lease: str = Header(...), x_ovcm_sha256: str = Header(...),
                     node: dict = Depends(node_auth)):
        try:
            job_id = svc.check_upload(node, attempt_id, x_ovcm_lease)
            cl = request.headers.get("content-length")
            if cl and cl.isdigit() and int(cl) > svc.max_artifact_bytes:
                raise ServiceError(413, "artifact too large")
            # Buffer to a spooled temp file so the store can stream-verify it.
            import tempfile

            with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as spool:
                total = 0
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > svc.max_artifact_bytes:
                        raise ServiceError(413, "artifact too large")
                    spool.write(chunk)
                spool.seek(0)
                size = svc.store.store(job_id, attempt_id, path, spool, x_ovcm_sha256, svc.max_artifact_bytes)
            svc.record_artifact(node, attempt_id, x_ovcm_lease, job_id, path, x_ovcm_sha256.lower(), size)
            return {"stored": path, "size": size}
        except ServiceError as e:
            raise _err(e) from None
        except ArtifactError as e:
            raise HTTPException(400, str(e)) from None
        except OSError as e:
            raise HTTPException(507, f"artifact store unavailable: {e.strerror or e}") from None

    @app.post("/v1/attempts/{attempt_id}/complete")
    def complete(attempt_id: str, body: dict = Body(...), node: dict = Depends(node_auth)):
        try:
            return svc.complete(node, attempt_id, body)
        except ServiceError as e:
            raise _err(e) from None

    @app.get("/v1/bundles/{sha}")
    def bundle(sha: str, node: dict = Depends(node_auth)):
        try:
            p = svc.bundle_path(node, sha)
        except ServiceError as e:
            raise _err(e) from None
        return FileResponse(p, media_type="application/gzip", filename=f"{sha}.tar.gz")

    @app.get("/v1/release/{version}/{name}")
    def release_file(version: str, name: str, node: dict = Depends(node_auth)):
        try:
            p = svc.release_file(node, version, name)
        except ServiceError as e:
            raise _err(e) from None
        return FileResponse(p, media_type="application/octet-stream", filename=name)

    @app.post("/v1/leave")
    def leave(node: dict = Depends(node_auth)):
        svc.leave(node)
        return {"ok": True}

    @app.get("/v1/ping")
    def ping(node: dict = Depends(node_auth)):
        return {"t": time.time()}

    # ---- disk pool: the master hands out tasks over the worker's own outbound connection

    @app.post("/v1/pool/tasks")
    def pool_tasks(node: dict = Depends(node_auth)):
        return {"tasks": svc.pool.take_tasks(node)}

    @app.post("/v1/pool/report")
    async def pool_report(request: Request, node: dict = Depends(node_auth)):
        body = await _json_body(request, MAX_JSON_BYTES)
        return await run_in_threadpool(svc.pool.report, node, body)

    @app.post("/v1/pool/inventory")
    async def pool_inventory(request: Request, node: dict = Depends(node_auth)):
        body = await _json_body(request, 32 * 1024 * 1024)
        return await run_in_threadpool(svc.pool.inventory, node, list(body.get("chunks") or []))

    @app.get("/v1/pool/chunks/{cid}")
    def pool_chunk_get(cid: str, node: dict = Depends(node_auth)):
        try:
            p = svc.pool.serve_chunk(node, cid)
        except ServiceError as e:
            raise _err(e) from None
        return FileResponse(p, media_type="application/octet-stream")

    @app.put("/v1/pool/chunks/{cid}")
    async def pool_chunk_put(cid: str, request: Request, node: dict = Depends(node_auth)):
        from .pool import MAX_BLOB

        data = bytearray()
        async for part in request.stream():
            data += part
            if len(data) > MAX_BLOB:
                raise HTTPException(413, "chunk too large")
        try:
            await run_in_threadpool(svc.pool.receive_chunk, node, cid, bytes(data))
        except ServiceError as e:
            raise _err(e) from None
        return {"ok": True}

    @app.get("/v1/net/download")
    def net_download(size_mib: int = Query(..., ge=1, le=256), node: dict = Depends(node_auth)):
        size = size_mib * 1024 * 1024
        return StreamingResponse(_deterministic_stream(size), media_type="application/octet-stream",
                                 headers={"content-length": str(size)})

    @app.post("/v1/net/upload")
    async def net_upload(request: Request, node: dict = Depends(node_auth)):
        h = hashlib.sha256()
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > 256 * 1024 * 1024:
                raise HTTPException(413, "upload too large")
            h.update(chunk)
        return {"bytes": total, "sha256": h.hexdigest()}

    return app


# ==================================================================== admin API

def build_admin_app(svc: MasterService, *, admin_token_hash: str, invite_factory, shutdown, admin_port: int,
                    network_status=lambda: {}, network_resync=lambda: None, master_name=lambda: "master") -> FastAPI:
    app = FastAPI(title="OVCM admin API", version=__version__)
    _limit_body(app)
    allowed_origins = {f"http://127.0.0.1:{admin_port}", f"http://localhost:{admin_port}"}

    def admin(request: Request, authorization: str | None = Header(None), origin: str | None = Header(None)) -> str:
        ip = _client_ip(request)
        try:
            if ip is None or not ipaddress.ip_address(ip).is_loopback:
                raise HTTPException(403, "admin API is loopback-only")
        except ValueError:
            raise HTTPException(403, "admin API is loopback-only") from None
        if request.method not in ("GET", "HEAD") and origin is not None and origin not in allowed_origins:
            raise HTTPException(403, "cross-origin request refused")
        if not authorization or not authorization.startswith("Bearer ") or \
                not token_matches(authorization[7:], admin_token_hash):
            raise HTTPException(401, "admin token required")
        return "admin"

    def wrap(fn, *a, **k):
        try:
            return fn(*a, **k)
        except ServiceError as e:
            raise _err(e) from None

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def dashboard():
        html = resources.files("ovcm.dashboard").joinpath("index.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers={
            "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'",
            "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
        })

    @app.get("/admin/v1/health")
    def health(_: str = Depends(admin)):
        return {"ok": True, "version": __version__, "api_version": API_VERSION,
                "artifact_store_available": svc.store.available()}

    @app.get("/admin/v1/overview")
    def overview(_: str = Depends(admin)):
        return svc.overview()

    @app.get("/admin/v1/nodes")
    def nodes(include_removed: bool = False, _: str = Depends(admin)):
        return svc.nodes(include_removed)

    @app.post("/admin/v1/nodes/{node_id}/remove")
    def remove(node_id: str, actor: str = Depends(admin)):
        wrap(svc.remove, node_id, actor)
        return {"ok": True}

    @app.get("/admin/v1/projects")
    def projects(_: str = Depends(admin)):
        return svc.projects()

    @app.post("/admin/v1/projects/{name}/run")
    def project_run(name: str, body: dict = Body(...), actor: str = Depends(admin)):
        return wrap(svc.run_project, name, body, actor)

    @app.get("/admin/v1/releases")
    def release_status(_: str = Depends(admin)):
        return svc.release_status()

    @app.post("/admin/v1/releases/push")
    def release_push(body: dict = Body(...), actor: str = Depends(admin)):
        return wrap(svc.push_release, str(body.get("version", "")), body.get("nodes") or None, actor)

    @app.post("/admin/v1/releases/cancel")
    def release_cancel(body: dict = Body(default={}), actor: str = Depends(admin)):
        wrap(svc.cancel_push, body.get("nodes") or None, actor)
        return {"ok": True}

    @app.get("/admin/v1/offload")
    def offload(recent: int = 30, _: str = Depends(admin)):
        return svc.offload(recent)

    # ---- disk pool

    @app.get("/admin/v1/pool")
    def pool_status(_: str = Depends(admin)):
        return svc.pool.status()

    @app.get("/admin/v1/pool/files")
    def pool_files(prefix: str | None = None, limit: int = 500, _: str = Depends(admin)):
        return wrap(svc.pool.files, prefix, limit)

    @app.put("/admin/v1/pool/files/{path:path}")
    async def pool_put(path: str, request: Request, overwrite: bool = False, actor: str = Depends(admin)):
        import hashlib as _h

        from .pool import CHUNK_BYTES

        cl = request.headers.get("content-length")
        try:
            fid = await run_in_threadpool(svc.pool.begin, path, int(cl) if cl and cl.isdigit() else 0, overwrite, actor)
        except ServiceError as e:
            raise _err(e) from None
        try:
            buf, idx, total, digest = bytearray(), 0, 0, _h.sha256()
            async for part in request.stream():
                buf += part
                total += len(part)
                digest.update(part)
                while len(buf) >= CHUNK_BYTES:
                    piece = bytes(buf[:CHUNK_BYTES])
                    del buf[:CHUNK_BYTES]
                    await run_in_threadpool(svc.pool.add_chunk, fid, idx, piece)
                    idx += 1
            if buf:
                await run_in_threadpool(svc.pool.add_chunk, fid, idx, bytes(buf))
                idx += 1
            if cl and cl.isdigit() and int(cl) != total:
                raise ServiceError(400, f"upload ended early ({total} of {cl} bytes)")
            return await run_in_threadpool(svc.pool.finish, fid, total, digest.hexdigest(), idx, actor)
        except ServiceError as e:
            await run_in_threadpool(svc.pool.abort, fid)
            raise _err(e) from None
        except BaseException:
            await run_in_threadpool(svc.pool.abort, fid)
            raise

    @app.get("/admin/v1/pool/files/{path:path}")
    def pool_get(path: str, _: str = Depends(admin)):
        f, chunks = wrap(svc.pool.open_file, path)
        return StreamingResponse(svc.pool.iter_file(f, chunks), media_type="application/octet-stream", headers={
            "content-length": str(f["size"]), "x-ovcm-sha256": f["sha256"] or "",
            "content-disposition": f'attachment; filename="{f["path"].rsplit("/", 1)[-1]}"'})

    @app.delete("/admin/v1/pool/files/{path:path}")
    def pool_delete(path: str, actor: str = Depends(admin)):
        return wrap(svc.pool.delete, path, actor)

    @app.post("/admin/v1/pool/holders/{holder}")
    def pool_holder(holder: str, body: dict = Body(...), actor: str = Depends(admin)):
        q = body.get("quota_mib")
        if q is None and body.get("quota_gib") is not None:
            q = round(float(body["quota_gib"]) * 1024)
        return wrap(svc.pool.set_holder, holder, None if q is None else int(q),
                    None if body.get("enabled") is None else bool(body["enabled"]), actor)

    @app.get("/admin/v1/master")
    def master_info(_: str = Depends(admin)):
        return {"name": master_name(), "version": __version__, "headroom_mib": svc.headroom_mib}

    @app.get("/admin/v1/sizing")
    def sizing_report(_: str = Depends(admin)):
        return svc.sizing_report()

    @app.post("/admin/v1/nodes/{node_id}/drain")
    def drain(node_id: str, body: dict = Body(default={"drained": True}), actor: str = Depends(admin)):
        wrap(svc.set_drained, node_id, bool(body.get("drained", True)), actor)
        return {"ok": True}

    @app.post("/admin/v1/nodes/{node_id}/allow-compute")
    def allow_compute(node_id: str, body: dict = Body(...), actor: str = Depends(admin)):
        wrap(svc.set_allow_compute, node_id, bool(body.get("allow")), actor)
        return {"ok": True}

    @app.post("/admin/v1/nodes/{node_id}/revoke")
    def revoke(node_id: str, actor: str = Depends(admin)):
        wrap(svc.revoke, node_id, actor)
        return {"ok": True}

    @app.post("/admin/v1/invites")
    def invite(body: dict = Body(default={}), _: str = Depends(admin)):
        return wrap(invite_factory, int(body.get("expires_s", 900)))

    @app.post("/admin/v1/jobs")
    def submit(manifest: dict = Body(...), actor: str = Depends(admin)):
        return wrap(svc.submit, manifest, actor)

    @app.get("/admin/v1/jobs")
    def jobs(status: str | None = None, limit: int = 50, before: float | None = None,
             parent: str | None = None, _: str = Depends(admin)):
        return svc.jobs(status, limit, before, parent)

    @app.get("/admin/v1/jobs/{job_id}")
    def job(job_id: str, _: str = Depends(admin)):
        return wrap(svc.job, job_id)

    @app.post("/admin/v1/jobs/{job_id}/cancel")
    def cancel(job_id: str, actor: str = Depends(admin)):
        return wrap(svc.cancel, job_id, actor)

    @app.get("/admin/v1/jobs/{job_id}/artifacts/{attempt_id}/{path:path}")
    def artifact(job_id: str, attempt_id: str, path: str, _: str = Depends(admin)):
        row = svc.db.one("SELECT 1 FROM artifacts WHERE job_id=? AND attempt_id=? AND path=?", (job_id, attempt_id, path))
        if row is None:
            raise HTTPException(404, "no such artifact")
        try:
            p = svc.store.open(job_id, attempt_id, path)
        except (ArtifactError, FileNotFoundError):
            raise HTTPException(404, "artifact file missing from store") from None
        return FileResponse(p, filename=p.name, media_type="application/octet-stream")

    @app.get("/admin/v1/network")
    def network(_: str = Depends(admin)):
        return network_status()

    @app.post("/admin/v1/network/resync")
    def network_resync_now(_: str = Depends(admin)):
        # Re-read the address list now instead of at the next periodic check.
        network_resync()
        return {"ok": True}

    @app.get("/admin/v1/audit")
    def audit_log(limit: int = 100, _: str = Depends(admin)):
        return svc.audit_log(limit)

    @app.post("/admin/v1/shutdown")
    def stop(_: str = Depends(admin)):
        shutdown()
        return {"ok": True}

    return app
