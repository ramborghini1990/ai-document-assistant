"""PostgreSQL chunk store (ADR 0008): the text chunks of the documents with their vectors, searched by cosine distance
(`pgvector`). SQLite installs have no counterpart: they keep vectors in Chroma.

- Vectors arrive already computed: nothing here calls a model. They are sent as text and cast to `vector`, so no adapter
  library is needed.
- `model` names the collection: chunks of different embedding models are never compared, and one model holds one
  dimension per tenant.
- The search is exact. It is always restricted to a tenant and a list of document ids, and the HNSW / IVFFlat indexes
  accept at most 2000 dimensions of the `vector` type.
"""
from __future__ import annotations

from typing import Any, List, Mapping, Optional, Sequence, Tuple

from app.storage import prepare, rows
from app.storage.errors import EmbeddingDimensionMismatch
from app.storage.pg_connection import Connect, connection, tenant_session
from app.storage.pg_documents import require_live
from app.storage.protocols import ChunkMatch
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


class PostgresChunkStore:
    def __init__(self, connect: Connect = connection) -> None:
        self._connect = connect

    def save(self, chunks: Sequence[Mapping[str, Any]], embeddings: Sequence[Sequence[float]], *, model: str,
             tenant_id: Optional[str] = None) -> int:
        """Replace, for every document named by the chunks, its chunks of this model; all in one transaction. Returns how
        many were stored. `NotFound` for a document that is unknown, removed or of another tenant;
        `EmbeddingDimensionMismatch` when the tenant already holds this model in another dimension."""
        tenant = resolve_tenant(tenant_id)
        require_text("save", "model", model)
        dimension, prepared = prepare.chunks(chunks, embeddings)
        if not prepared:
            return 0
        documents = sorted({row[0] for row in prepared})               # one lock order for concurrent writers
        with tenant_session(self._connect, tenant) as db:
            for document_id in documents:
                require_live(db, document_id, tenant)
            for document_id in documents:
                db.execute("DELETE FROM document_chunks WHERE document_id = %s AND tenant_id = %s "
                           "AND embedding_model = %s", (document_id, tenant, model))
            # check-then-insert: one writer at a time per (tenant, model), held until commit (READ COMMITTED then shows
            # the previous writer's rows). A hash collision only makes two unrelated writers wait for each other.
            db.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))", (tenant, model))
            found = db.execute("SELECT vector_dims(embedding) AS dimension FROM document_chunks "
                               "WHERE tenant_id = %s AND embedding_model = %s LIMIT 1", (tenant, model)).fetchone()
            if found is not None and found["dimension"] != dimension:
                raise EmbeddingDimensionMismatch(
                    f"model {model!r} is stored with {found['dimension']} dimensions, the new vectors have {dimension}")
            db.executemany(
                "INSERT INTO document_chunks (tenant_id, document_id, embedding_model, chunk_index, page_number, "
                "text_utf8, embedding) VALUES (%s, %s, %s, %s, %s, %s, %s::vector)",
                [(tenant, document_id, model, index, page, text, literal)
                 for document_id, index, page, text, literal in prepared])
        return len(prepared)

    def remove_document(self, document_id: str, *, tenant_id: Optional[str] = None) -> None:
        """Delete the chunks of this upload id, of every model. A no-op for an unknown or another tenant's id."""
        tenant = resolve_tenant(tenant_id)
        require_text("remove_document", "document_id", document_id)
        with tenant_session(self._connect, tenant) as db:
            db.execute("DELETE FROM document_chunks WHERE document_id = %s AND tenant_id = %s", (document_id, tenant))

    def count(self, document_id: str, *, model: str, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        require_text("count", "document_id", document_id)
        require_text("count", "model", model)
        with tenant_session(self._connect, tenant) as db:
            found = db.execute("SELECT count(*) AS found FROM document_chunks WHERE document_id = %s "
                               "AND tenant_id = %s AND embedding_model = %s", (document_id, tenant, model)).fetchone()
        return 0 if found is None else int(found["found"])

    def unindexed(self, document_ids: Sequence[str], *, model: str,
                  tenant_id: Optional[str] = None) -> Tuple[str, ...]:
        """The live documents of the tenant among `document_ids` that have no chunk of this model. Unknown, removed and
        foreign ids are not reported: they are simply not there."""
        tenant = resolve_tenant(tenant_id)
        require_text("unindexed", "model", model)
        scope = prepare.scope_ids("unindexed", "document_ids", document_ids)
        if not scope:
            return ()
        with tenant_session(self._connect, tenant) as db:
            found = db.execute(
                "SELECT d.id AS id FROM documents d WHERE d.tenant_id = %s AND d.id = ANY(%s) AND d.removed_at IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM document_chunks c WHERE c.tenant_id = d.tenant_id "
                "AND c.document_id = d.id AND c.embedding_model = %s) ORDER BY d.id", (tenant, scope, model)).fetchall()
        return tuple(str(r["id"]) for r in found)

    def search(self, embedding: Sequence[float], document_ids: Sequence[str], top_k: int, *, model: str,
               tenant_id: Optional[str] = None) -> List[ChunkMatch]:
        """The `top_k` chunks of these live documents closest to `embedding`, nearest first (ties by document id and
        position). An empty id list returns nothing and opens no connection."""
        tenant = resolve_tenant(tenant_id)
        require_text("search", "model", model)
        scope = prepare.scope_ids("search", "document_ids", document_ids)
        limit = prepare.list_limit(top_k)
        _, literal = prepare.vector("search.embedding", embedding)
        if not scope:
            return []
        with tenant_session(self._connect, tenant) as db:
            found = db.execute(
                "SELECT c.document_id, d.filename, c.page_number, c.chunk_index, c.text_utf8, "
                "c.embedding <=> %s::vector AS distance FROM document_chunks c "
                "JOIN documents d ON d.tenant_id = c.tenant_id AND d.id = c.document_id "
                "WHERE c.tenant_id = %s AND c.embedding_model = %s AND c.document_id = ANY(%s) AND d.removed_at IS NULL "
                "ORDER BY distance, c.document_id, c.chunk_index LIMIT %s",
                (literal, tenant, model, scope, limit)).fetchall()
        return [rows.to_chunk_match(r, bytes(r["text_utf8"]).decode("utf-8")) for r in found]
