"""Deterministic routing of documents to a (module, schema) and validation of the user's corrections.

The scoring itself stays in `app.extraction.pipeline` (rules declared in `schemas/*.json`); this module keys the plan by
upload id and refuses any route that is not in the registry.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence

from app.domain.models import DocumentRef
from app.extraction.pipeline import RouteDecision, build_routing_plan
from app.extraction.registry import list_modules
from app.services.errors import UnknownRoute
from app.services.ingestion import ids_by_name
from app.services.results import Route

__all__ = ["RouteChoices", "RouteDecision", "RouteOption", "list_route_options", "plan_routes", "reconcile_routes"]


@dataclass(frozen=True)
class RouteOption:
    module_id: str
    schema_name: str
    label: str

    @property
    def route(self) -> Route:
        return (self.module_id, self.schema_name)


@dataclass(frozen=True)
class RouteChoices:
    """`effective`: the route each document will be extracted with (None = excluded from the analysis).
    `overrides`: only the choices that differ from the automatic plan."""

    effective: Dict[str, Optional[Route]]
    overrides: Dict[str, Optional[Route]]


def list_route_options() -> List[RouteOption]:
    """Every (module, schema) of the registry with its display label."""
    out: List[RouteOption] = []
    for module in list_modules():
        short = module.label.split("—")[0].strip()
        for schema_name, schema in module.schemas.items():
            out.append(RouteOption(module.module_id, schema_name, f"{short} › {schema.label} ({schema_name})"))
    return out


def plan_routes(docs: Sequence[DocumentRef], preferred_module: Optional[str]) -> Dict[str, RouteDecision]:
    """Automatic decision per document id. Exact ties go to `preferred_module`, then registry order."""
    by_name = ids_by_name(docs)                                   # also rejects duplicate display names
    plan = build_routing_plan({d.name: [dict(p) for p in d.pages] for d in docs}, preferred_module)
    return {by_name[name]: decision for name, decision in plan.items()}


def reconcile_routes(plan: Mapping[str, RouteDecision], chosen: Mapping[str, Optional[Route]]) -> RouteChoices:
    """Validate the grid choices (document id -> route or None) against the plan and the registry.

    Raises `UnknownRoute` for a document that is not in the plan or a route that is not in the registry; a choice
    is never remapped. Documents missing from `chosen` keep the automatic route.
    """
    valid = {o.route for o in list_route_options()}
    for document_id, route in chosen.items():
        if document_id not in plan:
            raise UnknownRoute(f"Documento non presente nel piano di instradamento: {document_id}")
        if route is not None and tuple(route) not in valid:
            raise UnknownRoute(f"Instradamento non valido: {route[0]}::{route[1]}")
    effective: Dict[str, Optional[Route]] = {}
    overrides: Dict[str, Optional[Route]] = {}
    for document_id, decision in plan.items():
        route = chosen.get(document_id, decision.route)
        effective[document_id] = None if route is None else (route[0], route[1])
        if route != decision.route:
            overrides[document_id] = effective[document_id]
    return RouteChoices(effective=effective, overrides=overrides)
