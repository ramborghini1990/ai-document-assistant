"""Documents, pages, extraction results and users: the behaviour both backends must share."""
import threading
import uuid

import pytest

from app.storage.errors import DocumentIdConflict, NotFound
from contract_support import edit, record, result
from app.domain.models import ExtractionResult


def _doc(backend, tenant="a", name="doc.pdf"):
    return backend.repos.documents.add(backend.user(tenant), name, tenant_id=tenant).document_id


@pytest.mark.offline
def test_created_user_ids_are_uuids_and_can_own_documents(backend):
    user = backend.user("a")
    assert str(uuid.UUID(user)) == user
    assert backend.repos.documents.add(user, "x.pdf", tenant_id="a").user_id == user


@pytest.mark.offline
def test_ensure_user_is_idempotent_and_rejects_a_blank_id(backend):
    backend.repos.users.ensure("reviewer@azienda", tenant_id="a")
    backend.repos.users.ensure("reviewer@azienda", tenant_id="a")
    assert backend.repos.documents.add("reviewer@azienda", "x.pdf", tenant_id="a")
    for blank in ("", "  ", None):
        with pytest.raises(ValueError, match="user_id"):
            backend.repos.users.ensure(blank, tenant_id="a")


@pytest.mark.offline
def test_a_user_of_one_tenant_in_another(backend):
    """PostgreSQL scopes users per tenant; the legacy SQLite `users` table has no tenant column (ADR 0004)."""
    user = backend.user("a")
    if backend.users_are_tenant_scoped:
        with pytest.raises(NotFound):
            backend.repos.documents.add(user, "x.pdf", tenant_id="b")
    else:
        assert backend.repos.documents.add(user, "x.pdf", tenant_id="b").tenant_id == "b"


@pytest.mark.offline
def test_add_document_for_an_unknown_user_is_not_found(backend):
    with pytest.raises(NotFound):
        backend.repos.documents.add("nessuno", "x.pdf", tenant_id="a")
    assert backend.repos.documents.list_documents(tenant_id="a") == []


@pytest.mark.offline
def test_document_id_conflict_across_tenants_leaves_the_row_untouched(backend):
    original = backend.repos.documents.add(backend.user("a"), "a.pdf", document_id="doc-1", tenant_id="a")
    for tenant in ("a", "b"):
        with pytest.raises(DocumentIdConflict):
            backend.repos.documents.add(backend.user(tenant), "b.pdf", document_id="doc-1", tenant_id=tenant)
    assert backend.repos.documents.get("doc-1", tenant_id="a") == original


@pytest.mark.offline
def test_documents_list_in_upload_order_even_with_equal_timestamps(backend):
    user = backend.user("a")
    ids = [backend.repos.documents.add(user, f"{n}.pdf", document_id=n, tenant_id="a").document_id
           for n in ("zeta", "alfa", "mid")]
    assert [d.document_id for d in backend.repos.documents.list_documents(tenant_id="a")] == ids


@pytest.mark.offline
def test_page_text_round_trips_exactly_including_nul_and_unicode(backend):
    doc = _doc(backend)
    pages = [{"page_number": 2, "text": "perché \u0000 € 𝔘 \r\n fine", "is_scanned": True},
             {"page_number": 1, "text": ""}]
    backend.repos.documents.save_pages(doc, pages, tenant_id="a")
    assert list(backend.repos.documents.get_pages(doc, tenant_id="a")) == pages
    backend.repos.documents.save_pages(doc, pages[:1], tenant_id="a")
    assert list(backend.repos.documents.get_pages(doc, tenant_id="a")) == pages[:1]


@pytest.mark.offline
def test_save_result_replaces_the_set_and_round_trips(backend):
    doc = _doc(backend)
    repo = backend.repos.extractions
    repo.save_result(doc, result(doc, "p1-r1", "p1-r2"), tenant_id="a")
    replacement = ExtractionResult(schema="schema_x", module_id="module_x", records=(record(doc, "p2-r1"),),
                                   errors={"altro.pdf": "illeggibile"}, processed_documents=("doc.pdf",))
    repo.save_result(doc, replacement, tenant_id="a")
    assert repo.load_result(doc, "schema_x", tenant_id="a") == replacement
    assert repo.list_schemas(doc, tenant_id="a") == ["schema_x"]
    assert repo.delete_for_document(doc, tenant_id="a") == 1
    assert repo.load_result(doc, "schema_x", tenant_id="a") is None


@pytest.mark.offline
@pytest.mark.parametrize("foreign", [None, "another-upload"])
def test_save_result_rejects_a_missing_or_foreign_source_document_id_and_writes_nothing(backend, foreign):
    doc = _doc(backend)
    repo = backend.repos.extractions
    kept = result(doc)
    repo.save_result(doc, kept, tenant_id="a")
    bad = ExtractionResult(schema="schema_x", module_id="module_x", records=(record(doc), record(foreign, "p1-r2")))
    with pytest.raises(ValueError, match="source_document_id"):
        repo.save_result(doc, bad, tenant_id="a")
    assert repo.load_result(doc, "schema_x", tenant_id="a") == kept


@pytest.mark.offline
def test_a_corrupt_extraction_record_raises_naming_the_row(backend):
    doc = _doc(backend)
    backend.repos.extractions.save_result(doc, result(doc), tenant_id="a")
    backend.sql("UPDATE extraction_records SET record_json = ?", ("{broken",))
    with pytest.raises(ValueError, match="extraction_records"):
        backend.repos.extractions.load_result(doc, "schema_x", tenant_id="a")


@pytest.mark.offline
def test_mark_removed_deletes_pages_and_results_but_keeps_review_events(backend):
    doc = _doc(backend)
    r = backend.repos
    r.documents.save_pages(doc, [{"page_number": 1, "text": "t"}], tenant_id="a")
    r.extractions.save_result(doc, result(doc), tenant_id="a")
    r.reviews.record_edits(doc, [edit()], reviewer_id="rev", tenant_id="a")
    r.documents.mark_removed(doc, tenant_id="a")
    r.documents.mark_removed(doc, tenant_id="a")                                       # idempotent
    assert r.documents.get(doc, tenant_id="a") is None
    assert r.documents.get(doc, tenant_id="a", include_removed=True).removed_at is not None
    assert r.documents.get_pages(doc, tenant_id="a") == ()
    assert r.extractions.list_schemas(doc, tenant_id="a") == []
    assert len(r.reviews.list_events(doc, tenant_id="a")) == 1
    for write in (lambda: r.documents.save_pages(doc, [{"page_number": 1, "text": "t"}], tenant_id="a"),
                  lambda: r.extractions.save_result(doc, result(doc), tenant_id="a"),
                  lambda: r.reviews.record_edits(doc, [edit()], reviewer_id="rev", tenant_id="a")):
        with pytest.raises(NotFound):
            write()


@pytest.mark.offline
def test_the_schema_can_be_ensured_again_on_a_populated_database_also_concurrently(backend):
    """Every process start does this, possibly several at once."""
    doc = _doc(backend)
    backend.repos.reviews.record_edits(doc, [edit()], reviewer_id="rev", tenant_id="a")
    before = (backend.repos.documents.get(doc, tenant_id="a"), backend.repos.reviews.list_events(doc, tenant_id="a"))
    failures = []

    def ensure():
        try:
            backend.ensure_schema()
        except BaseException as exc:  # noqa: BLE001 - reported by the assertion below
            failures.append(exc)

    ensure()
    # SQLite's additive migration is guarded per step, not locked: only PostgreSQL promises concurrent starts
    if backend.name.startswith("postgres"):
        threads = [threading.Thread(target=ensure) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
    assert failures == []
    assert (backend.repos.documents.get(doc, tenant_id="a"),
            backend.repos.reviews.list_events(doc, tenant_id="a")) == before
    for attack in backend.append_only_attacks:                               # the triggers are still in place
        with pytest.raises(backend.database_error, match="append-only"):
            backend.sql(attack)
