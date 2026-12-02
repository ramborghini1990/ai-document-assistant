"""Deadline sync and registry through the tenant-scoped repository (ported from the stale-sync and removal tests of the
old UI module). Every write goes through `repos.deadlines`: rows written by the legacy writers have no tenant."""
import pytest

from app.alerts.store import log_alert_result
from app.domain.models import ExtractionResult
from app.services.deadlines import clear_registry, sync_deadlines
from app.services.extraction import run_manual_extraction
from app.services.ingestion import remove_document
from app.storage.connection import connection
from app.storage.errors import DeadlineIdConflict
from svc_support import MODULE, SCHEMA


def _prepare(ctx, upload, name, text, due=None, fakes=None):
    doc = upload(name, text)
    if due:
        fakes.extractor.due[name] = due
    run_manual_extraction(ctx, [doc.document_id], MODULE, SCHEMA)
    return doc


def _active(ctx):
    return {d.source_document_id: d for d in ctx.repos.deadlines.list_active(tenant_id=ctx.tenant_id)}


@pytest.mark.offline
def test_sync_writes_tenant_stamped_rows_the_repository_can_see(ctx, fakes, upload):
    a = _prepare(ctx, upload, "a.pdf", "alfa", "2027-01-31", fakes)
    b = _prepare(ctx, upload, "b.pdf", "beta", "2027-06-30", fakes)
    assert sync_deadlines(ctx, [a.document_id, b.document_id]) == 2
    active = _active(ctx)
    assert {k: v.due_date for k, v in active.items()} == {a.document_id: "2027-01-31", b.document_id: "2027-06-30"}
    assert all(d.tenant_id == "default" for d in active.values())          # never the NULL-tenant legacy rows


@pytest.mark.offline
def test_stale_sync_of_one_workspace_does_not_deactivate_the_others_deadlines(ctx, fakes, upload):
    a = _prepare(ctx, upload, "fattura.pdf", "alfa", "2027-01-31", fakes)
    b = _prepare(ctx, upload, "fattura.pdf", "beta", "2027-06-30", fakes)   # same display name, other upload
    sync_deadlines(ctx, [a.document_id])
    sync_deadlines(ctx, [b.document_id])
    ctx.repos.extractions.save_result(a.document_id, ExtractionResult(schema=SCHEMA, module_id=MODULE,
                                                                      processed_documents=("fattura.pdf",)))
    assert sync_deadlines(ctx, [a.document_id]) == 0                         # A's records are gone
    assert list(_active(ctx)) == [b.document_id]


@pytest.mark.offline
def test_sync_with_an_empty_workspace_deactivates_nothing(ctx, fakes, upload):
    a = _prepare(ctx, upload, "a.pdf", "alfa", None, fakes)
    sync_deadlines(ctx, [a.document_id])
    assert sync_deadlines(ctx, []) == 0
    assert list(_active(ctx)) == [a.document_id]


@pytest.mark.offline
def test_removing_a_document_deactivates_only_its_deadlines_by_id(ctx, fakes, upload):
    a = _prepare(ctx, upload, "fattura.pdf", "alfa", "2027-01-31", fakes)
    b = _prepare(ctx, upload, "fattura.pdf", "beta", "2027-06-30", fakes)
    sync_deadlines(ctx, [a.document_id])
    sync_deadlines(ctx, [b.document_id])
    remove_document(ctx, a.document_id)
    assert list(_active(ctx)) == [b.document_id]


@pytest.mark.offline
def test_a_deadline_id_owned_by_another_tenant_raises_and_the_row_is_untouched(ctx, fakes, upload):
    a = _prepare(ctx, upload, "a.pdf", "alfa", "2027-01-31", fakes)
    sync_deadlines(ctx, [a.document_id])
    with connection() as conn:
        conn.execute("UPDATE deadlines SET tenant_id = 'tenant-b', due_date = '2099-01-01'")
    with pytest.raises(DeadlineIdConflict):
        sync_deadlines(ctx, [a.document_id])
    with connection() as conn:
        assert conn.execute("SELECT due_date FROM deadlines").fetchone()["due_date"] == "2099-01-01"


@pytest.mark.offline
def test_clearing_the_registry_is_tenant_scoped_and_keeps_the_alert_log(ctx, other_tenant, fakes, upload):
    a = _prepare(ctx, upload, "a.pdf", "alfa", "2027-01-31", fakes)
    sync_deadlines(ctx, [a.document_id])
    other_tenant.repos.deadlines.upsert("theirs", "m", "s", "f", "x", "2027-02-02", [30], tenant_id="tenant-b")
    log_alert_result("log-1", "theirs", "2027-02-02", 30, "email", "x@y.it", "sent")
    assert clear_registry(ctx) == 1
    assert _active(ctx) == {} and len(other_tenant.repos.deadlines.list_active(tenant_id="tenant-b")) == 1
    with connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM alert_log").fetchone()["n"] == 1
