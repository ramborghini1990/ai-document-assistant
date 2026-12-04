"""Read-only view of the declarative modules and schemas (`schemas/*.json`). The system prompt is never exposed."""
from __future__ import annotations

from typing import List

from fastapi import APIRouter

from api.deps import allow
from api.schemas import CatalogModule, RouteOptionOut
from app.services.auth import Permission
from app.services import catalog as catalog_service
from app.services import routing as routing_service

router = APIRouter(prefix="/catalog", tags=["catalog"])


@router.get("/modules", dependencies=[allow(Permission.READ)])
def list_modules() -> List[CatalogModule]:
    return [CatalogModule.model_validate(m) for m in catalog_service.modules()]


@router.get("/modules/{module_id}", dependencies=[allow(Permission.READ)])
def get_module(module_id: str) -> CatalogModule:
    return CatalogModule.model_validate(catalog_service.require_module(module_id))


@router.get("/routes", dependencies=[allow(Permission.READ)])
def list_routes() -> List[RouteOptionOut]:
    """Every (module, schema) a document can be routed to, with its display label."""
    return [RouteOptionOut.model_validate(o) for o in routing_service.list_route_options()]
