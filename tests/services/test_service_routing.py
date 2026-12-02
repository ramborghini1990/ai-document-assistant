"""Routing service: the deterministic plan is the pipeline's, a user choice is validated and never guessed."""
import pytest

from app.extraction.pipeline import RouteDecision, classify_document
from app.extraction.registry import list_modules
from app.services.errors import AmbiguousDocumentNames, UnknownRoute
from app.services.ingestion import list_workspace
from app.services.routing import list_route_options, plan_routes, reconcile_routes

BILL = "Fattura energia elettrica fornitore eVISO consumo kwh codice pod"
ENERGY = ("energy_utility", "energy_bill")


def _docs(ctx, upload, *specs):
    ids = [upload(name, text).document_id for name, text in specs]
    return list_workspace(ctx, ids)


@pytest.mark.offline
def test_plan_equals_the_pipeline_classification_per_document(ctx, upload):
    docs = _docs(ctx, upload, ("bolletta.pdf", BILL), ("note.pdf", "testo generico senza parole chiave"))
    plan = plan_routes(docs, "iso_14001")
    assert set(plan) == {d.document_id for d in docs}                    # keyed by upload id, not by name
    for d in docs:
        expected = classify_document(d.name, [dict(p) for p in d.pages], "iso_14001")
        assert plan[d.document_id] == expected
    assert plan[docs[0].document_id].route == ENERGY


@pytest.mark.offline
def test_same_name_documents_cannot_be_planned_together(ctx, upload):
    docs = _docs(ctx, upload, ("a.pdf", BILL), ("a.pdf", BILL))
    with pytest.raises(AmbiguousDocumentNames):
        plan_routes(docs, None)


@pytest.mark.offline
def test_route_options_come_only_from_the_registry():
    options = list_route_options()
    registry = {(m.module_id, s) for m in list_modules() for s in m.schemas}
    assert {(o.module_id, o.schema_name) for o in options} == registry
    assert all(o.schema_name in o.label for o in options)


def _plan(route):
    return {"doc-1": RouteDecision("a.pdf", route, 5.0, None, "matched")}


@pytest.mark.offline
def test_choice_equal_to_the_plan_is_no_override_and_a_different_valid_choice_is_one():
    other = next((o.module_id, o.schema_name) for o in list_route_options() if (o.module_id, o.schema_name) != ENERGY)
    same = reconcile_routes(_plan(ENERGY), {"doc-1": ENERGY})
    assert same.effective == {"doc-1": ENERGY} and same.overrides == {}
    changed = reconcile_routes(_plan(ENERGY), {"doc-1": other})
    assert changed.effective == {"doc-1": other} and changed.overrides == {"doc-1": other}


@pytest.mark.offline
def test_excluding_a_document_is_an_override_to_none():
    out = reconcile_routes(_plan(ENERGY), {"doc-1": None})
    assert out.effective == {"doc-1": None} and out.overrides == {"doc-1": None}


@pytest.mark.offline
def test_unrouted_document_stays_unrouted_unless_the_user_picks_a_route():
    assert reconcile_routes(_plan(None), {"doc-1": None}).effective == {"doc-1": None}
    assert reconcile_routes(_plan(None), {"doc-1": None}).overrides == {}


@pytest.mark.offline
def test_unknown_route_is_rejected_not_remapped():
    with pytest.raises(UnknownRoute):
        reconcile_routes(_plan(ENERGY), {"doc-1": ("energy_utility", "no_such_schema")})
    with pytest.raises(UnknownRoute):
        reconcile_routes(_plan(ENERGY), {"doc-1": ("no_module", "energy_bill")})


@pytest.mark.offline
def test_choice_for_a_document_outside_the_plan_is_rejected():
    with pytest.raises(UnknownRoute, match="doc-2"):
        reconcile_routes(_plan(ENERGY), {"doc-2": ENERGY})
