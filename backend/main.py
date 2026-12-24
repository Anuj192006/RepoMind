"""The FastAPI application: wiring only.

``settings``      environment variables, typed and validated
``routes``        the public API
``index_jobs``    indexing a local checkout by path (off by default)
``repo_service``  loads the demo, indexes uploads, picks the retrieval config
``repos``         per-visitor repositories and their shared memory budget
``uploads``       size limits and safe unpacking
``indexer``       walks a repository and produces chunks
``search_index``  BM25 and vector scoring
``groq_client``   optional LLM reranking
``request_log``   JSON logs with request IDs and stage timings
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import index_jobs
import routes
from request_log import REQUEST_ID_HEADER, CleanErrors, RequestLog, configure_logging
from repo_service import RepoService
from safe_paths import PathEscapesRoot, is_regular_file, resolve_inside
from settings import PROJECT_ROOT, Settings
from uploads import UploadBodyLimit, UploadLimits

FRONTEND_DIST_DIR = PROJECT_ROOT / "dist"
# The Vercel frontend calls the API without the /api prefix; the bundled one uses it.
API_PREFIXES = ("/api", "")


def create_app(settings: Optional[Settings] = None, *, upload_limits: Optional[UploadLimits] = None) -> FastAPI:
    settings = settings or Settings()
    service = RepoService(settings, upload_limits=upload_limits)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await run_in_threadpool(service.load_demo)
        if settings.enable_index_jobs:
            app.state.index_queue = index_jobs.create_queue(service)
            await app.state.index_queue.start()
        yield
        if settings.enable_index_jobs:
            await app.state.index_queue.stop()
        service.close()

    app = FastAPI(title="RepoMind", lifespan=lifespan)
    app.state.service = service
    app.add_exception_handler(RequestValidationError, invalid_request)
    # Middleware runs in reverse order of being added: RequestLog sees everything, and
    # CORS wraps every response, including errors made by the two inside it. The early 413 for a declared
    # Content-Length is sent by this middleware itself; outside CORS it would carry no
    # CORS headers and the cross-origin frontend would see a network error instead.
    app.add_middleware(
        UploadBodyLimit,
        paths={f"{prefix}/upload-repo" for prefix in API_PREFIXES},
        max_bytes=lambda: service.upload_limits.max_zip_bytes,
    )
    app.add_middleware(CleanErrors)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[REQUEST_ID_HEADER],
    )
    app.add_middleware(RequestLog)
    for prefix in API_PREFIXES:
        app.include_router(routes.router, prefix=prefix)
        # Not registered at all when off, so a public server has no such route.
        if settings.enable_index_jobs:
            app.include_router(index_jobs.router, prefix=prefix)
    return app


async def invalid_request(request: Request, exc: Exception) -> JSONResponse:
    """A 422 whose ``detail`` is text, like every other error, not FastAPI's list."""
    assert isinstance(exc, RequestValidationError)
    first = exc.errors()[0]
    field = first["loc"][-1] if first["loc"] else "request"
    return JSONResponse(status_code=422, content={"detail": f"{field}: {first['msg']}"})


def mount_frontend(target: FastAPI, dist_dir: Path) -> None:
    """Serve the built SPA from ``dist_dir``. Registered last so API routes win."""
    assets_dir = dist_dir / "assets"
    if assets_dir.exists():
        target.mount("/assets", StaticFiles(directory=str(assets_dir)), name="frontend-assets")

    @target.get("/")
    async def serve_frontend_root() -> FileResponse:
        return FileResponse(dist_dir / "index.html")

    @target.get("/{full_path:path}")
    async def serve_frontend_app(full_path: str) -> FileResponse:
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not found")
        try:
            requested_path = resolve_inside(dist_dir, full_path)
        except PathEscapesRoot as exc:
            raise HTTPException(status_code=404, detail="Not found") from exc
        if is_regular_file(requested_path):
            return FileResponse(requested_path)
        return FileResponse(dist_dir / "index.html")


_settings = Settings()
configure_logging(_settings.log_level)
app = create_app(_settings)
if FRONTEND_DIST_DIR.exists():
    mount_frontend(app, FRONTEND_DIST_DIR)
