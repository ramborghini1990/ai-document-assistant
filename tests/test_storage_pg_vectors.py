"""The PostgreSQL chunk store (ADR 0008), offline: validation before any transaction, statement shape and tenant
filters. Real search behaviour is proved by `tests/storage_contract/` with `TEST_DATABASE_URL`."""
import re
from contextlib import contextmanager

import pytest

from app.storage.errors import EmbeddingDimensionMismatch, NotFound
from app.storage.factory import build_postgres_repositories
from app.storage.pg_vectors import PostgresChunkStore

MODEL = "modello-a"
LIVE = {"removed_at": None}


def _chunk(document_id="d1", text="testo", page=1, **extra):
    return {"document_id": document_id, "page_number": page, "text": text, **extra}


class Cursor:
    def __init__(self, one=None, many=()):
        self._one, self._many, self.rowcount = one, list(many), 0

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._many


#: The statement that binds a transaction to its tenant (ADR 0010). The doubles record it apart from the SQL under test.
BIND = "SELECT set_config(%s, %s, true)"


class Session:
    def __init__(self, *cursors):
        self.statements = []
        self.settings = []
        self._cursors = list(cursors)

    def execute(self, query, params=()):
        if query == BIND:
            self.settings.append(tuple(params))
            return Cursor()
        self.statements.append((query, tuple(params)))
        return self._cursors.pop(0) if self._cursors else Cursor()

    def executemany(self, query, rows):
        self.statements.append((query, tuple(rows)))


def _connect(session, opened):
    @contextmanager
    def connect():
        opened.append(1)
        yield session

    return connect


def _never():
    raise AssertionError("a connection was opened")


INVALID = {
    "missing id": ([{"page_number": 1, "text": "x"}], [[1.0, 0.0]]),
    "blank id": ([_chunk(" ")], [[1.0, 0.0]]),
    "page is text": ([_chunk(page="1")], [[1.0, 0.0]]),
    "page is bool": ([_chunk(page=True)], [[1.0, 0.0]]),
    "text missing": ([{"document_id": "d1", "page_number": 1}], [[1.0, 0.0]]),
    "text empty": ([_chunk(text="")], [[1.0, 0.0]]),
    "text unencodable": ([_chunk(text="\ud800")], [[1.0, 0.0]]),
    "chunk not a mapping": (["testo"], [[1.0, 0.0]]),
    "fewer vectors": ([_chunk(), _chunk()], [[1.0, 0.0]]),
    "vectors without chunks": ([], [[1.0, 0.0]]),
    "empty vector": ([_chunk()], [[]]),
    "vector is text": ([_chunk()], ["[1,0]"]),
    "component is text": ([_chunk()], [["1", 0.0]]),
    "component is bool": ([_chunk()], [[True, 0.0]]),
    "not finite": ([_chunk()], [[float("nan"), 1.0]]),
    "infinite": ([_chunk()], [[float("inf"), 1.0]]),
    "all zero": ([_chunk()], [[0.0, 0.0]]),
    "ragged": ([_chunk(), _chunk()], [[1.0, 0.0], [1.0, 0.0, 0.0]]),
}


@pytest.mark.offline
@pytest.mark.parametrize("case", sorted(INVALID))
def test_invalid_chunks_open_no_connection(case):
    chunks, vectors = INVALID[case]
    with pytest.raises(ValueError):
        PostgresChunkStore(_never).save(chunks, vectors, model=MODEL)


CALLS = {
    "save": lambda s, **kw: s.save([_chunk()], [[1.0, 0.0]], **kw),
    "remove_document": lambda s, **kw: s.remove_document("d1", tenant_id=kw["tenant_id"]),
    "count": lambda s, **kw: s.count("d1", **kw),
    "unindexed": lambda s, **kw: s.unindexed(["d1"], **kw),
    "search": lambda s, **kw: s.search([1.0, 0.0], ["d1"], 4, **kw),
    "scan_text": lambda s, **kw: s.scan_text(["d1"], limit=50, **kw),
    "fetch_matches": lambda s, **kw: s.fetch_matches([1.0, 0.0], [("d1", 0)], **kw),
}


@pytest.mark.offline
@pytest.mark.parametrize("method", sorted(CALLS))
def test_a_blank_tenant_is_refused(method):
    with pytest.raises(ValueError, match="tenant_id"):
        CALLS[method](PostgresChunkStore(_never), model=MODEL, tenant_id="  ")


@pytest.mark.offline
@pytest.mark.parametrize("method", sorted(set(CALLS) - {"remove_document"}))
def test_a_blank_model_is_refused(method):
    with pytest.raises(ValueError, match="model"):
        CALLS[method](PostgresChunkStore(_never), model=" ", tenant_id="t")


@pytest.mark.offline
@pytest.mark.parametrize("call", [
    lambda s: s.search([1.0], ["d1", ""], 4, model=MODEL), lambda s: s.search([1.0], "d1", 4, model=MODEL),
    lambda s: s.search([1.0], ["d1"], 0, model=MODEL), lambda s: s.search([0.0], ["d1"], 4, model=MODEL),
    lambda s: s.remove_document(" "), lambda s: s.count("", model=MODEL),
    lambda s: s.unindexed([None], model=MODEL),
    # hybrid retrieval (ADR 0017): the scan and the fetch validate everything before a transaction
    lambda s: s.scan_text(["d1", ""], limit=5, model=MODEL), lambda s: s.scan_text("d1", limit=5, model=MODEL),
    lambda s: s.scan_text(["d1"], limit=0, model=MODEL), lambda s: s.scan_text(["d1"], limit=1001, model=MODEL),
    lambda s: s.scan_text(["d1"], limit=True, model=MODEL),
    lambda s: s.scan_text(["d1"], limit=5, after="d1", model=MODEL),
    lambda s: s.scan_text(["d1"], limit=5, after=("", 0), model=MODEL),
    lambda s: s.scan_text(["d1"], limit=5, after=("d1", -1), model=MODEL),
    lambda s: s.scan_text(["d1"], limit=5, after=("d1", True), model=MODEL),
    lambda s: s.scan_text(["d1"], limit=5, after=("d1", 0, 1), model=MODEL),
    lambda s: s.fetch_matches([0.0], [("d1", 0)], model=MODEL), lambda s: s.fetch_matches([1.0], "d1", model=MODEL),
    lambda s: s.fetch_matches([1.0], [("d1", -1)], model=MODEL), lambda s: s.fetch_matches([1.0], [("", 0)], model=MODEL),
    lambda s: s.fetch_matches([1.0], [("d1", "0")], model=MODEL), lambda s: s.fetch_matches([1.0], [None], model=MODEL),
    lambda s: s.fetch_matches([1.0], [("d1", i) for i in range(1001)], model=MODEL)])
def test_an_invalid_scope_or_query_opens_no_connection(call):
    with pytest.raises(ValueError):
        call(PostgresChunkStore(_never))


@pytest.mark.offline
def test_an_empty_scope_opens_no_connection():
    store = PostgresChunkStore(_never)
    assert store.search([1.0], [], 4, model=MODEL) == [] and store.unindexed([], model=MODEL) == ()
    assert store.save([], [], model=MODEL) == 0
    assert store.scan_text([], limit=50, model=MODEL) == [] and store.fetch_matches([1.0], [], model=MODEL) == []


# ----------------------------------------------------------------------------- scan and fetch (ADR 0017)
def _chunk_row(document_id="d1", index=0, text="testo", **extra):
    return {"document_id": document_id, "filename": "fattura.pdf", "page_number": 2, "chunk_index": index,
            "text_utf8": text.encode("utf-8"), **extra}


@pytest.mark.offline
def test_scan_text_first_page_is_scoped_ordered_and_never_reads_the_embedding():
    session = Session(Cursor(many=[_chunk_row("d1", 0, "uno"), _chunk_row("d1", 1, "due\x00x")]))
    found = PostgresChunkStore(_connect(session, [])).scan_text(["d1", "d2"], limit=50, model=MODEL, tenant_id="t")
    ((query, params),) = session.statements
    assert params == ("t", MODEL, ["d1", "d2"], 50)
    assert "c.tenant_id = %s" in query and "c.embedding_model = %s" in query and "c.document_id = ANY(%s)" in query
    assert "d.removed_at IS NULL" in query and "ORDER BY c.document_id, c.chunk_index LIMIT %s" in query
    assert ">" not in query and not re.search(r"c\.embedding\b", query) and "<=>" not in query
    assert [(c.document_id, c.chunk_index, c.page_number, c.filename, c.text) for c in found] == [
        ("d1", 0, 2, "fattura.pdf", "uno"), ("d1", 1, 2, "fattura.pdf", "due\x00x")]


@pytest.mark.offline
def test_scan_text_next_page_continues_after_the_given_key():
    session = Session(Cursor())
    PostgresChunkStore(_connect(session, [])).scan_text(["d1"], limit=50, after=("d1", 7), model=MODEL, tenant_id="t")
    ((query, params),) = session.statements
    assert "(c.document_id, c.chunk_index) > (%s, %s)" in query and query.count("%s") == len(params)
    assert params == ("t", MODEL, ["d1"], "d1", 7, 50)


@pytest.mark.offline
def test_fetch_matches_asks_for_exactly_the_given_keys_of_this_tenant_with_their_distance():
    session = Session(Cursor(many=[_chunk_row("d1", 3, "tre", distance=0.25)]))
    found = PostgresChunkStore(_connect(session, [])).fetch_matches([1.0, 0.0], [("d1", 3), ("d2", 0)], model=MODEL,
                                                                    tenant_id="t")
    ((query, params),) = session.statements
    assert "unnest(%s::text[], %s::integer[])" in query and "c.embedding <=> %s::vector AS distance" in query
    assert "d.removed_at IS NULL" in query and "c.tenant_id = %s" in query and "c.embedding_model = %s" in query
    assert params == ("[1.0,0.0]", "t", MODEL, ["d1", "d2"], [3, 0])
    assert [(m.document_id, m.chunk_index, m.text, m.distance) for m in found] == [("d1", 3, "tre", 0.25)]


@pytest.mark.offline
@pytest.mark.parametrize("method", sorted(CALLS))
def test_every_statement_filters_by_tenant(method):
    session = Session(Cursor(one=LIVE if method == "save" else {"found": 0}))
    CALLS[method](PostgresChunkStore(_connect(session, [])), **({"tenant_id": "t"} if method == "remove_document"
                                                               else {"tenant_id": "t", "model": MODEL}))
    assert session.statements
    for query, params in session.statements:
        if query.startswith("INSERT"):
            assert all(row[0] == "t" for row in params)
        elif "pg_advisory_xact_lock" in query:
            assert params == ("t", MODEL)
        else:
            assert "tenant_id = %s" in query and "t" in params and query.count("%s") == len(params), query


@pytest.mark.offline
@pytest.mark.parametrize("row", [None, {"removed_at": "2026-12-04T10:00:00+00:00"}])
def test_saving_for_a_missing_or_removed_document_writes_nothing(row):
    session = Session(Cursor(one=row))
    with pytest.raises(NotFound):
        PostgresChunkStore(_connect(session, [])).save([_chunk()], [[1.0, 0.0]], model=MODEL, tenant_id="t")
    assert [q for q, _ in session.statements if not q.startswith("SELECT")] == []


@pytest.mark.offline
def test_a_dimension_that_differs_from_the_stored_one_inserts_nothing():
    session = Session(Cursor(one=LIVE), Cursor(), Cursor(), Cursor(one={"dimension": 3}))
    with pytest.raises(EmbeddingDimensionMismatch, match="3.*2|2.*3"):
        PostgresChunkStore(_connect(session, [])).save([_chunk()], [[1.0, 0.0]], model=MODEL)
    assert not any(q.startswith("INSERT") for q, _ in session.statements)


@pytest.mark.offline
def test_the_dimension_check_runs_under_a_lock_on_tenant_and_model():
    session = Session(Cursor(one=LIVE))
    PostgresChunkStore(_connect(session, [])).save([_chunk()], [[1.0, 0.0]], model=MODEL, tenant_id="t")
    queries = [q for q, _ in session.statements]
    (lock,) = [i for i, q in enumerate(queries) if "pg_advisory_xact_lock(hashtext(%s), hashtext(%s))" in q]
    assert session.statements[lock][1] == ("t", MODEL)
    assert lock < next(i for i, q in enumerate(queries) if "vector_dims" in q)


@pytest.mark.offline
def test_chunks_are_numbered_per_document_in_input_order_and_saved_in_one_transaction():
    session, opened = Session(Cursor(one=LIVE), Cursor(one=LIVE)), []
    chunks = [_chunk("b", "uno"), _chunk("a", "due", page=2), _chunk("b", "tre\x00", page=3)]
    saved = PostgresChunkStore(_connect(session, opened)).save(chunks, [[1, 0], [0.0, 1.0], [0.5, 0.5]], model=MODEL,
                                                             tenant_id="t")
    assert saved == 3 and opened == [1]
    assert [p[0] for q, p in session.statements if "FOR UPDATE" in q] == ["a", "b"]           # one lock order
    (query, rows), = [(q, p) for q, p in session.statements if q.startswith("INSERT")]
    assert "%s::vector" in query
    assert rows == (("t", "b", MODEL, 0, 1, b"uno", "[1.0,0.0]"), ("t", "a", MODEL, 0, 2, b"due", "[0.0,1.0]"),
                    ("t", "b", MODEL, 1, 3, b"tre\x00", "[0.5,0.5]"))


@pytest.mark.offline
def test_mark_removed_deletes_chunks_in_the_same_transaction():
    session, opened = Session(Cursor(one={"removed_at": None})), []
    build_postgres_repositories(connect=_connect(session, opened)).documents.mark_removed("d1", tenant_id="t")
    (delete,) = [(q, p) for q, p in session.statements if "DELETE FROM document_chunks" in q]
    assert "WHERE document_id = %s AND tenant_id = %s" in delete[0] and delete[1] == ("d1", "t") and opened == [1]


@pytest.mark.offline
@pytest.mark.parametrize("name,call", [
    ("save", lambda s: s.save([_chunk()], [[1.0, 0.0]], model=MODEL, tenant_id="t")),
    ("remove_document", lambda s: s.remove_document("d1", tenant_id="t")),
    ("count", lambda s: s.count("d1", model=MODEL, tenant_id="t")),
    ("unindexed", lambda s: s.unindexed(["d1"], model=MODEL, tenant_id="t")),
    ("search", lambda s: s.search([1.0, 0.0], ["d1"], 3, model=MODEL, tenant_id="t")),
    ("scan_text", lambda s: s.scan_text(["d1"], limit=50, model=MODEL, tenant_id="t")),
    ("fetch_matches", lambda s: s.fetch_matches([1.0, 0.0], [("d1", 0)], model=MODEL, tenant_id="t"))])
def test_every_chunk_store_method_binds_its_tenant_first(name, call):
    """The binding is the first statement of the one transaction of the method (ADR 0010)."""
    statements = []

    class Reached(Exception):
        pass

    class FirstStatements:
        def execute(self, query, params=()):
            statements.append((query, tuple(params)))
            if len(statements) == 2:
                raise Reached
            return Cursor()

    opened = []
    with pytest.raises(Reached):
        call(PostgresChunkStore(_connect(FirstStatements(), opened)))
    assert opened == [1] and statements[0] == (BIND, ("app.tenant_id", "t"))
