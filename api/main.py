"""Application factory. `uvicorn api.main:app` serves it.

Importing this module builds nothing heavy: the `ServiceContext` (repositories, model and vector adapters) is created on
the first request that needs it, and the SDK-backed adapters import their SDK lazily (ADR 0001, Prep Step 5).
"""
from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager
from typing import AsyncIterator, Callable, Optional

from fastapi import Depends, FastAPI

from api.deps import get_principal
from api.errors import install_error_handlers
from api.limits import UploadSizeLimitMiddleware
from api.routers import (alerts, catalog, chat, dashboard, deadlines, documents, extraction, health, jobs, profile,
                         reports, review, routing)
from app.logging_config import configure_logging
from app.services.auth import Authenticator, build_authenticator
from app.services.bootstrap import build_default_context, ensure_schema, open_database_pool, shutdown_context
from app.services.context import ServiceContext

logger = logging.getLogger(__name__)

API_PREFIX = "/v1"


def create_app(context_factory: Optional[Callable[[], ServiceContext]] = None) -> FastAPI:
    """`context_factory` builds the process-wide base context (tests inject fakes; the default wires the real
    repositories and adapters). The per-request tenant and reviewer are applied on top of it by `api.deps`."""
    factory = context_factory or build_default_context
    lock = threading.Lock()
    cache: list[ServiceContext] = []

    def base_context() -> ServiceContext:
        with lock:
            if not cache:
                cache.append(factory())
            return cache[0]

    authenticators: list[Authenticator] = []

    def authenticator() -> Authenticator:
        with lock:
            if not authenticators:
                authenticators.append(build_authenticator())     # AUTH_* (ADR 0009); raises when half-configured
            return authenticators[0]

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        configure_logging()                                # idempotent: one stderr handler on the "app" logger
        authenticator()                                    # bad auth settings stop the start, before any database work
        ensure_schema()                                    # idempotent; also stamps legacy rows with the default tenant
        open_database_pool()                               # PostgreSQL mode only (ADR 0006)
        try:
            yield
        finally:
            with lock:
                context = cache.pop() if cache else None   # its job queue stops: a later start builds a new one
                authenticators.clear()
            shutdown_context(context)

    app = FastAPI(title="Document Intelligence & Compliance Platform API", version="1", lifespan=lifespan)
    app.state.base_context = base_context
    app.state.authenticator = authenticator
    install_error_handlers(app)
    app.add_middleware(UploadSizeLimitMiddleware, path=(f"{API_PREFIX}/documents", f"{API_PREFIX}/jobs/ingestion"))
    app.include_router(health.router)
    for module in (catalog, documents, routing, extraction, jobs, review, reports, deadlines, dashboard, alerts, chat,
                   profile):
        # every /v1 route authenticates, also one that forgets its permission (a test lists them all)
        app.include_router(module.router, prefix=API_PREFIX, dependencies=[Depends(get_principal)])
    return app


app = create_app()
