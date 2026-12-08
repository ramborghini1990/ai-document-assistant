"""Service additions that the FastAPI adapter needs (Phase 2): tenant listing, user identity, JSON review rows, audit
listing. Everything is additive: the existing functions keep their behaviour (characterization tests below)."""
from types import SimpleNamespace

import pytest

from app.domain.models import FieldStatus
from app.services import errors
from app.services.errors import ReviewRejected
from app.services.extraction import load_records, run_manual_extraction
from app.services.identity import ensure_user
from app.services.ingestion import ingest_document, list_tenant_documents, remove_document
from app.services.review import list_audit_events, review_grid, review_rows, save_review_grid, save_review_rows
from app.storage.errors import DeadlineIdConflict, DocumentIdConflict, NotFound
from svc_support import MODULE, SCHEMA


@pytest.fixture
def two(ctx, upload):
    a, b = upload("a.pdf", "alfa"), upload("b.pdf", "beta")
    ids = [a.document_id, b.document_id]
    run_manual_extraction(ctx, ids, MODULE, SCHEMA)
    return a, b, ids


# ----------------------------------------------------------------------------- tenant listing
@pytest.mark.offline
def test_list_tenant_documents_is_tenant_scoped_and_skips_removed(ctx, other_tenant, upload):
    kept, gone = upload("kept.pdf"), upload("gone.pdf")
    foreign = upload("foreign.pdf", context=ensure_and_for(other_tenant))
    remove_document(ctx, gone.document_id)
    assert [d.document_id for d in list_tenant_documents(ctx)] == [kept.document_id]
    assert [d.document_id for d in list_tenant_documents(other_tenant)] == [foreign.document_id]


def ensure_and_for(context):
    ensure_user(context, "u-other")
    return context.for_user("u-other")


# ----------------------------------------------------------------------------- identity
@pytest.mark.offline
def test_ensure_user_is_idempotent_and_lets_ingest_succeed(ctx, fakes):
    ensure_user(ctx, "reviewer-1")
    ensure_user(ctx, "reviewer-1")
    context = ctx.for_user("reviewer-1")
    file = SimpleNamespace(name="x.pdf", pages=[{"page_number": 1, "text": "ciao", "is_scanned": False}])
    result = ingest_document(context, file, "x.pdf")
    assert ctx.repos.documents.get(result.document_id).user_id == "reviewer-1"


@pytest.mark.offline
def test_ingest_with_unknown_user_still_raises_notfound(ctx):
    file = SimpleNamespace(name="x.pdf", pages=[{"page_number": 1, "text": "ciao", "is_scanned": False}])
    with pytest.raises(NotFound):
        ingest_document(ctx.for_user("never-registered"), file, "x.pdf")


@pytest.mark.offline
@pytest.mark.parametrize("blank", ["", "   "])
def test_ensure_user_refuses_a_blank_id(ctx, blank):
    with pytest.raises(ValueError):
        ensure_user(ctx, blank)


# ----------------------------------------------------------------------------- audit listing
@pytest.mark.offline
def test_list_audit_events_unknown_or_foreign_document_raises_notfound(ctx, other_tenant, upload):
    doc = upload("a.pdf")
    with pytest.raises(NotFound):
        list_audit_events(ctx, "no-such-id")
    with pytest.raises(NotFound):
        list_audit_events(other_tenant, doc.document_id)


@pytest.mark.offline
def test_list_audit_events_works_for_removed_document_and_filters(ctx, two):
    a, b, ids = two
    df = review_grid(ctx, ids, MODULE, SCHEMA)
    df.loc[0, "corso_descrizione"] = "Antincendio"
    save_review_grid(ctx, ids, MODULE, SCHEMA, df)
    remove_document(ctx, a.document_id)
    events = list_audit_events(ctx, a.document_id)
    assert [e.field_name for e in events] == ["corso_descrizione"]
    assert list_audit_events(ctx, a.document_id, schema_name="other") == []
    assert list_audit_events(ctx, a.document_id, record_key="p1-r1") == events


# ----------------------------------------------------------------------------- review rows
@pytest.mark.offline
def test_review_rows_matches_review_grid(ctx, two):
    _, _, ids = two
    grid = review_grid(ctx, ids, MODULE, SCHEMA)
    rows = review_rows(ctx, ids, MODULE, SCHEMA)
    assert rows == grid.to_dict(orient="records")
    assert list(rows[0])[:3] == ["_rid", "source_document", "source_page"]
    assert all(isinstance(v, str) for row in rows for v in row.values())


@pytest.mark.offline
def test_save_review_rows_equals_save_review_grid_events(ctx, two):
    a, b, ids = two
    rows = review_rows(ctx, ids, MODULE, SCHEMA)
    rows[0]["corso_descrizione"] = "Antincendio"
    out = save_review_rows(ctx, ids, MODULE, SCHEMA, rows)
    assert (out.changed, out.saved_documents, out.events) == (True, 1, 1)
    stored = next(r for r in load_records(ctx, ids, MODULE, SCHEMA) if r["source_document"] == "a.pdf")
    assert stored["fields"]["corso_descrizione"]["status"] == FieldStatus.EDITED.value
    (event,) = ctx.repos.reviews.list_events(a.document_id, tenant_id=ctx.tenant_id)
    assert event.reviewer_id == ctx.reviewer_id


@pytest.mark.offline
def test_save_review_rows_unchanged_writes_nothing(ctx, two, monkeypatch):
    _, _, ids = two
    monkeypatch.setattr(ctx.repos.extractions, "replace_results", lambda *a, **k: pytest.fail("rewritten"))
    out = save_review_rows(ctx, ids, MODULE, SCHEMA, review_rows(ctx, ids, MODULE, SCHEMA))
    assert (out.changed, out.events) == (False, 0)


@pytest.mark.offline
def test_save_review_rows_blank_reviewer_writes_nothing(ctx, two):
    a, b, ids = two
    rows = review_rows(ctx, ids, MODULE, SCHEMA)
    rows[0]["corso_descrizione"] = "Antincendio"
    anonymous = ctx.for_user("")
    with pytest.raises(ReviewRejected):
        save_review_rows(anonymous, ids, MODULE, SCHEMA, rows)
    assert ctx.repos.reviews.list_events(a.document_id, tenant_id=ctx.tenant_id) == []


@pytest.mark.offline
def test_save_review_rows_unknown_column_is_rejected_not_ignored(ctx, two):
    _, _, ids = two
    rows = review_rows(ctx, ids, MODULE, SCHEMA)
    rows[0]["colonna_inventata"] = "x"
    with pytest.raises(ReviewRejected, match="colonna_inventata"):
        save_review_rows(ctx, ids, MODULE, SCHEMA, rows)


@pytest.mark.offline
def test_save_review_rows_existing_row_must_carry_every_column(ctx, two):
    """A partial existing row would silently blank the missing cells: refuse it."""
    a, _, ids = two
    rows = review_rows(ctx, ids, MODULE, SCHEMA)
    del rows[0]["corso_descrizione"]
    with pytest.raises(ReviewRejected, match="corso_descrizione"):
        save_review_rows(ctx, ids, MODULE, SCHEMA, rows)
    assert ctx.repos.reviews.list_events(a.document_id, tenant_id=ctx.tenant_id) == []


@pytest.mark.offline
def test_save_review_rows_new_row_needs_only_the_cells_it_sets(ctx, two):
    a, _, ids = two
    rows = review_rows(ctx, ids, MODULE, SCHEMA)
    rows.append({"source_document": "a.pdf", "nominativo_dipendente": "Anna Bianchi"})
    out = save_review_rows(ctx, ids, MODULE, SCHEMA, rows)
    assert out.changed and out.saved_documents == 1
    names = [r["fields"]["nominativo_dipendente"]["normalized_value"] for r in load_records(ctx, ids, MODULE, SCHEMA)]
    assert "Anna Bianchi" in names


@pytest.mark.offline
def test_save_review_rows_new_row_with_unknown_document_is_rejected(ctx, two):
    a, _, ids = two
    rows = review_rows(ctx, ids, MODULE, SCHEMA)
    rows.append({"source_document": "ghost.pdf", "nominativo_dipendente": "X"})
    with pytest.raises(ReviewRejected):
        save_review_rows(ctx, ids, MODULE, SCHEMA, rows)
    assert ctx.repos.reviews.list_events(a.document_id, tenant_id=ctx.tenant_id) == []


# ----------------------------------------------------------------------------- errors
@pytest.mark.offline
def test_storage_conflicts_reexported_from_services_errors():
    assert errors.DocumentIdConflict is DocumentIdConflict
    assert errors.DeadlineIdConflict is DeadlineIdConflict


# ----------------------------------------------------------------------------- tenants, conversations
@pytest.mark.offline
def test_profile_recipients_and_conversations_serve_every_tenant_separately(ctx, other_tenant):
    from app.services import alerts, chat, profile
    seen = {}
    for context, name in ((ctx, "casa"), (other_tenant, "ospite")):
        profile.save_profile(context, name)
        alerts.add_recipient(context, "email", f"{name}@azienda.it")
        seen[name] = (context, chat.new_conversation(context))
    for name, (context, conversation) in seen.items():
        assert profile.load_profile(context)["company_name"] == name
        assert [r["address"] for r in alerts.list_recipients(context)] == [f"{name}@azienda.it"]
        chat.require_conversation(context, conversation)
    with pytest.raises(NotFound):
        chat.require_conversation(other_tenant, seen["casa"][1])


@pytest.mark.offline
def test_require_conversation_checks_existence_and_owner(ctx):
    from app.services import chat
    mine = chat.new_conversation(ctx)
    chat.require_conversation(ctx, mine)                                  # no error
    with pytest.raises(NotFound):
        chat.require_conversation(ctx, "no-such-conversation")
    ensure_user(ctx, "someone-else")
    with pytest.raises(NotFound):
        chat.require_conversation(ctx.for_user("someone-else"), mine)
    with pytest.raises(NotFound):
        chat.require_conversation(ctx.for_user(""), mine)


# ----------------------------------------------------------------------------- catalog, readiness
@pytest.mark.offline
def test_require_module_returns_known_and_raises_notfound_for_unknown():
    from app.services.catalog import modules, require_module
    first = modules()[0]
    assert require_module(first.module_id).module_id == first.module_id
    with pytest.raises(NotFound):
        require_module("no_such_module")


@pytest.mark.offline
def test_check_readiness_reports_database_and_registry(ctx, monkeypatch):
    from app.services.health import check_readiness
    report = check_readiness(ctx)
    assert report.ready and report.database and report.modules >= 1 and report.schemas >= report.modules

    def boom(*a, **k):
        raise RuntimeError("db gone")

    monkeypatch.setattr(ctx.repos.documents, "list_documents", boom)
    down = check_readiness(ctx)
    assert not down.ready and not down.database and down.modules == report.modules


@pytest.mark.offline
def test_require_live_documents_skips_removed_and_foreign_and_raises_when_none(ctx, other_tenant, upload):
    from app.services.errors import NoDocuments
    from app.services.ingestion import require_live_documents
    kept, gone = upload("kept.pdf"), upload("gone.pdf")
    remove_document(ctx, gone.document_id)
    assert [d.document_id for d in require_live_documents(ctx, [kept.document_id, gone.document_id])] \
        == [kept.document_id]
    with pytest.raises(NoDocuments):
        require_live_documents(ctx, [gone.document_id, "unknown"])
    with pytest.raises(NoDocuments):
        require_live_documents(other_tenant, [kept.document_id])
    with pytest.raises(NoDocuments):
        require_live_documents(ctx, [])


# ----------------------------------------------------------------------------- grid version (stale grid)
@pytest.mark.offline
def test_grid_version_is_stable_and_changes_when_a_record_changes(ctx, two):
    from app.services.review import grid_version
    _, _, ids = two
    first = grid_version(ctx, ids, MODULE, SCHEMA)
    assert first == grid_version(ctx, ids, MODULE, SCHEMA) and len(first) == 64
    rows = review_rows(ctx, ids, MODULE, SCHEMA)
    rows[0]["corso_descrizione"] = "Antincendio"
    save_review_rows(ctx, ids, MODULE, SCHEMA, rows)
    assert grid_version(ctx, ids, MODULE, SCHEMA) != first


@pytest.mark.offline
def test_save_with_the_current_version_succeeds(ctx, two):
    from app.services.review import grid_version
    _, _, ids = two
    version = grid_version(ctx, ids, MODULE, SCHEMA)
    rows = review_rows(ctx, ids, MODULE, SCHEMA)
    rows[0]["corso_descrizione"] = "Antincendio"
    assert save_review_rows(ctx, ids, MODULE, SCHEMA, rows, expected_version=version).changed


@pytest.mark.offline
def test_stale_grid_is_refused_and_nothing_is_written(ctx, two):
    from app.services.errors import StaleGrid
    from app.services.review import grid_version
    a, b, ids = two
    version = grid_version(ctx, ids, MODULE, SCHEMA)
    mine = review_rows(ctx, ids, MODULE, SCHEMA)                       # a reviewer reads the grid ...
    mine[0]["corso_descrizione"] = "Antincendio"
    other = review_rows(ctx, ids, MODULE, SCHEMA)                      # ... another one saves first
    other[0]["corso_descrizione"] = "Primo soccorso"
    save_review_rows(ctx, ids, MODULE, SCHEMA, other)
    events_before = ctx.repos.reviews.list_events(a.document_id, tenant_id=ctx.tenant_id)
    with pytest.raises(StaleGrid):
        save_review_rows(ctx, ids, MODULE, SCHEMA, mine, expected_version=version)
    assert ctx.repos.reviews.list_events(a.document_id, tenant_id=ctx.tenant_id) == events_before
    stored = next(r for r in load_records(ctx, ids, MODULE, SCHEMA) if r["source_document"] == "a.pdf")
    assert stored["fields"]["corso_descrizione"]["normalized_value"] == "Primo soccorso"


@pytest.mark.offline
def test_stale_grid_after_a_document_removal_shifts_positions(ctx, two):
    from app.services.errors import StaleGrid
    from app.services.review import grid_version
    a, b, ids = two
    version = grid_version(ctx, ids, MODULE, SCHEMA)
    rows = review_rows(ctx, ids, MODULE, SCHEMA)
    remove_document(ctx, a.document_id)                                # positions of the remaining rows shift
    with pytest.raises(StaleGrid):
        save_review_rows(ctx, ids, MODULE, SCHEMA, rows, expected_version=version)
