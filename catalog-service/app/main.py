"""FastAPI application: lifespan wiring, uniform error envelope, routers.

Run (dev):   uvicorn app.main:app --reload
Run (prod):  uvicorn app.main:app --uds /run/dvw-catalog/catalog.sock --workers 1
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager, suppress

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import __version__
from .activity import ActivityObserver
from .activity_history import ActivityHistory
from .blueprint_store import BlueprintStore
from .expected_mounts import ExpectedMountsCache
from .latest_image import LatestImageCache
from .config import get_settings
from .deps import invalidate_resolve_cache, require_auth
from .docker_inspect import DockerInspector
from .routers import (
    blueprint,
    catalog,
    containers,
    defaults,
    health,
    repos,
    workspaces,
)
from .stopper import Stopper
from .store import CatalogStore

log = logging.getLogger("dvw-catalog")


@asynccontextmanager
async def lifespan(app: FastAPI):
    import fcntl

    settings = get_settings()
    app.state.settings = settings
    logging.basicConfig(
        level=logging.getLevelNamesMapping().get(settings.log_level.upper(), logging.INFO),
        format="%(levelname)s %(name)s %(message)s",
    )

    # The atomic-write safety relies on a single writer process. Enforce it
    # (don't just document it): an exclusive, non-blocking flock means a second
    # uvicorn worker fails fast instead of silently racing the catalog file.
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    wlock = open(settings.data_dir / ".writer.lock", "w")
    try:
        fcntl.flock(wlock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        raise RuntimeError(
            "another dvw-catalog writer holds the lock — run with --workers 1"
        ) from e
    app.state._writer_lock = wlock  # keep the fd alive for the process lifetime

    app.state.store = CatalogStore(settings.catalog_path)
    app.state.blueprint_store = BlueprintStore(
        effective_path=settings.blueprint_path,
        custom_path=settings.blueprint_custom_path,
        meta_path=settings.blueprint_meta_path,
        legacy_backup_path=settings.blueprint_legacy_backup_path,
    )
    app.state.latest_image = LatestImageCache(
        settings.latest_image, settings.latest_image_ttl)
    app.state.expected_mounts = ExpectedMountsCache(
        settings.canonical_repo, settings.canonical_devcontainer_url,
        settings.canonical_devcontainer_ttl)
    # Docker client is created here, not at import time, so the module imports
    # (and tests) don't require a running daemon.
    app.state.inspector = DockerInspector(settings)
    log.info(
        "dvw-catalog %s started: catalog=%s docker_host=%s",
        __version__,
        settings.catalog_path,
        settings.docker_host or "<local socket>",
    )
    history_path = settings.activity_history_path
    app.state.activity_history = (
        ActivityHistory(history_path, settings.activity_history_max_bytes)
        if history_path else None
    )
    app.state.activity_observer = ActivityObserver(
        history=app.state.activity_history, enforce=settings.activity_enforce)
    app.state.stopper = Stopper(
        app.state.activity_observer, app.state.inspector,
        enforce=settings.activity_enforce, grace=settings.activity_stop_grace,
        invalidate=invalidate_resolve_cache,
        wait_timeout=settings.docker_timeout + settings.activity_stop_grace + 5,
        still_listed=lambda ws_id: ws_id in app.state.store.workspace_ids())
    t3_root = settings.t3_envs_root
    if t3_root is not None and not os.path.isdir(t3_root):
        log.warning("CATALOG_T3_ENVS_DIR %s is missing or unreadable: "
                    "a workspace with T3 enabled but down cannot be recognised", t3_root)
    log.info("automatic idle stop: %s", "ON" if settings.activity_enforce else "off (observation only)")
    activity_task = asyncio.create_task(app.state.activity_observer.run(
        app.state.store, app.state.inspector, after_pass=app.state.stopper.run_pass))
    fleet_task = None
    if settings.fleet_proof_file is not None:
        from .fleet import FleetPublisher
        app.state.fleet_publisher = FleetPublisher(
            settings.fleet_proof_file, ttl=settings.fleet_proof_ttl,
            interval=settings.fleet_interval, watch_interval=settings.fleet_watch_interval)
        fleet_task = asyncio.create_task(app.state.fleet_publisher.run(app.state.inspector))
    try:
        yield
    finally:
        activity_task.cancel()
        with suppress(asyncio.CancelledError):
            await activity_task
        if fleet_task is not None:
            fleet_task.cancel()
            with suppress(asyncio.CancelledError):
                await fleet_task
            # Nobody refreshes or watches the proof once this process stops.
            app.state.fleet_publisher.shutdown()
        wlock.close()


def _error(status: int, code: str, message: str, details=None) -> JSONResponse:
    body = {"error": {"code": code, "message": message}}
    if details is not None:
        body["error"]["details"] = details
    return JSONResponse(status_code=status, content=body)


def create_app() -> FastAPI:
    app = FastAPI(
        title="dvw-catalog",
        version=__version__,
        summary="DevPod workspace catalog + authoritative container resolver",
        lifespan=lifespan,
    )

    @app.exception_handler(HTTPException)
    async def _http_exc(request: Request, exc: HTTPException):
        code = {
            400: "bad_request",
            401: "unauthorized",
            404: "not_found",
            409: "conflict",
        }.get(exc.status_code, "error")
        return _error(exc.status_code, code, str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def _validation_exc(request: Request, exc: RequestValidationError):
        return _error(422, "validation_error", "request validation failed", exc.errors())

    # /v1, all guarded by the (no-op-unless-configured) auth dependency.
    v1 = [
        health.router,
        catalog.router,
        workspaces.router,
        repos.router,
        defaults.router,
        blueprint.router,
        containers.router,
    ]
    for r in v1:
        app.include_router(r, prefix="/v1", dependencies=[Depends(require_auth)])

    return app


app = create_app()
