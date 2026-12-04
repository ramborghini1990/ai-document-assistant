"""Liveness and readiness. Public: neither needs a token, a tenant or a reviewer."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from api.deps import get_base_context
from api.schemas import HealthOut, ReadyOut
from app.services import health as health_service
from app.services.context import ServiceContext

router = APIRouter(prefix="/health", tags=["health"])


@router.get("")
def liveness() -> HealthOut:
    """The process is up. Touches no database and no model."""
    return HealthOut()


@router.get("/ready", response_model=ReadyOut)
def readiness(base: Annotated[ServiceContext, Depends(get_base_context)]) -> JSONResponse:
    """The database answers and the schema registry is loaded: 200, otherwise 503. Calls no model."""
    report = health_service.check_readiness(base)
    body = ReadyOut(status="ready" if report.ready else "not_ready", database=report.database,
                    modules=report.modules, schemas=report.schemas)
    return JSONResponse(status_code=200 if report.ready else 503, content=body.model_dump())
