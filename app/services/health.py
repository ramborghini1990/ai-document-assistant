"""Readiness probe: can the process serve requests? Reads the registry and touches the database; calls no model."""
from __future__ import annotations

import logging
from dataclasses import dataclass

from app.services.catalog import modules
from app.services.context import ServiceContext

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Readiness:
    database: bool
    modules: int
    schemas: int

    @property
    def ready(self) -> bool:
        return self.database and self.modules > 0


def check_readiness(ctx: ServiceContext) -> Readiness:
    """`database` is False when a repository read fails (the error is logged, never raised); the registry counts come
    from `schemas/*.json`."""
    registry = modules()
    try:
        ctx.repos.documents.list_documents(tenant_id=ctx.tenant_id)
        database = True
    except Exception:  # noqa: BLE001 - any failure means "not ready"
        logger.warning("readiness_database_failed", exc_info=True)
        database = False
    return Readiness(database=database, modules=len(registry), schemas=sum(len(m.schemas) for m in registry))
