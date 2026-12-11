"""Personal data: what the platform stores about a person, how it is pseudonymized and what is kept (ADR 0020).

Pure stdlib, like the rest of `app/domain`. Three things live here:

- `INVENTORY`: every column of every table, classified. A test compares it with both schemas, so a new column cannot
  be added without deciding what happens to it when a person asks for erasure.
- `subject_alias`: the keyed pseudonym (HMAC-SHA256) that replaces a subject wherever a row must stay.
- the fixed texts of an erasure receipt.

Nothing here reads the key from the environment (`app.config.get_erasure_key`) or touches a database.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from enum import Enum
from types import MappingProxyType
from typing import Dict, Mapping, Tuple

#: A key shorter than this is refused: a short secret makes the alias of a guessable subject (an email) reversible.
MIN_KEY_BYTES = 32
ALIAS_PREFIX = "erased:"
ALIAS_HEX_LENGTH = 32
#: Replaces the description of a deadline whose document was removed (it was built from person names, ADR 0020).
REDACTED_DESCRIPTION = "[rimosso]"


class SubjectKind(str, Enum):
    USER = "user"              # an identity-provider subject: documents, conversations, jobs, review events
    RECIPIENT = "recipient"    # one alert address on one channel
    TEXT = "text"              # a string that may appear in document content (export only, never erased by match)


class Treatment(str, Enum):
    PSEUDONYMIZE = "pseudonymize"       # replaced by the alias on user erasure
    DELETE = "delete"                   # deleted on user erasure
    REDACT = "redact"                   # recipient erasure: replaced by the alias, or the row is deleted
    RETAIN_AUDIT = "retain_audit"       # append-only audit trail: never changed, masked when read
    DOCUMENT_REMOVAL = "document_removal"   # document content: leaves with the document, never matched to a person
    REPORT_ONLY = "report_only"         # the export reports where a string occurs; nothing is changed
    NOT_PERSONAL = "not_personal"


_CODES: Mapping[str, Treatment] = MappingProxyType({
    "P": Treatment.PSEUDONYMIZE, "D": Treatment.DELETE, "R": Treatment.REDACT, "A": Treatment.RETAIN_AUDIT,
    "C": Treatment.DOCUMENT_REMOVAL, "V": Treatment.REPORT_ONLY, "N": Treatment.NOT_PERSONAL})


def _table(spec: str) -> Mapping[str, Treatment]:
    """`column:CODE` pairs separated by spaces (codes above)."""
    out: Dict[str, Treatment] = {}
    for item in spec.split():
        column, _, code = item.partition(":")
        out[column] = _CODES[code]
    return MappingProxyType(out)


#: table -> column -> treatment. A column of PostgreSQL only (`seq`, `*_utf8`) is listed with the SQLite twin's code.
INVENTORY: Mapping[str, Mapping[str, Treatment]] = MappingProxyType({
    "users": _table("id:P created_at:N tenant_id:N"),
    "documents": _table("id:N tenant_id:N user_id:P filename:V uploaded_at:N removed_at:N seq:N"),
    "document_pages": _table("tenant_id:N document_id:N page_index:N page_number:N text:C text_utf8:C extra_json:C"),
    "document_chunks": _table("tenant_id:N document_id:N embedding_model:N chunk_index:N page_number:N text_utf8:C "
                              "embedding:C"),
    "extraction_results": _table("tenant_id:N document_id:N schema_name:N module_id:N errors_json:C processed_json:C "
                                 "saved_at:N"),
    "extraction_records": _table("id:N tenant_id:N document_id:N schema_name:N position:N record_key:C "
                                 "source_page:N record_json:C"),
    "review_events": _table("id:N tenant_id:N document_id:N module_id:N schema_name:N record_key:A source_page:N "
                            "field_name:N old_json:A new_json:A reviewer_id:A reviewed_at:N reason:A seq:N"),
    "deadlines": _table("id:N tenant_id:N module_id:N schema_name:N field_name:N description:C due_date:N "
                        "thresholds:N source_document:V source_page:N source_document_id:N active:N created_at:N "
                        "seq:N"),
    "jobs": _table("id:N tenant_id:N kind:N status:N requested_by:P params_json:C progress_done:N progress_total:N "
                   "result_json:C error_code:N error_message:C created_at:N started_at:N heartbeat_at:N "
                   "finished_at:N seq:N"),
    "company_profile": _table("tenant_id:N company_name:N vat_number:N address:N rsga_name:V technical_director:V "
                              "updated_at:N"),
    "conversations": _table("id:N tenant_id:N user_id:D document_id:N created_at:N seq:N"),
    "messages": _table("id:N tenant_id:N conversation_id:N role:N content:D content_utf8:D created_at:N seq:N"),
    "alert_recipients": _table("id:N tenant_id:N channel:N address:R active:N seq:N"),
    "alert_log": _table("id:N tenant_id:N deadline_id:N due_date:N threshold_days:N channel:N recipient:R status:N "
                        "error:R sent_at:N seq:N"),
    "alert_outbox": _table("id:N tenant_id:N deadline_id:N due_date:N threshold_days:N channel:N recipient:R "
                           "status:N claim_token:N claimed_at:N attempts:N last_error:R created_at:N updated_at:N"),
    "kpi_snapshots": _table("tenant_id:N month:N taken_on:N active_count:N overdue_count:N due_soon_count:N"),
    "model_usage": _table("tenant_id:N period:N kind:N used:N"),
    "erasure_ledger": _table("id:N tenant_id:N subject_kind:N alias:N requested_by:A erased_at:N counts_json:N "
                             "seq:N"),
})

#: What an erasure always leaves behind, as stable codes (the receipt carries them, ADR 0020).
RETAINED_AUDIT = "review_events"
RETAINED_BACKUPS = "backups"
RETAINED_LOGS = "logs"
RETAINED_MODEL_PROVIDER = "model_provider"
RETAINED: Tuple[str, ...] = (RETAINED_AUDIT, RETAINED_BACKUPS, RETAINED_LOGS, RETAINED_MODEL_PROVIDER)
#: Shown with every receipt. User-facing text, hence Italian.
RETENTION_NOTICE = (
    "Il registro di revisione (review_events) è un registro di audit immutabile (ISO 14001) e resta in archivio: "
    "l'identificativo del revisore è mascherato in lettura ma non cancellato dalla tabella. Le copie di backup e i "
    "log esistenti non vengono modificati, e il testo già inviato al fornitore del modello non può essere richiamato. "
    "La base giuridica della conservazione (art. 17, par. 3 GDPR) va confermata dal responsabile della protezione dei "
    "dati."
)


def check_key(key: object) -> bytes:
    """The key as bytes. Raises `ValueError` for anything that is not at least `MIN_KEY_BYTES` of bytes."""
    if not isinstance(key, (bytes, bytearray)) or len(key) < MIN_KEY_BYTES:
        raise ValueError(f"the erasure key must hold at least {MIN_KEY_BYTES} bytes")
    return bytes(key)


def subject_alias(key: bytes, tenant_id: str, kind: SubjectKind, subject: str, *, nonce: str = "") -> str:
    """`erased:<32 hex>`, the same for the same tenant, kind and subject (and `nonce`, which a recipient erasure sets to
    its ledger id so that two erasures of one address never collide on a unique key).

    HMAC-SHA256 over an unambiguous JSON encoding of the parts. The tenant is part of it, so one subject in two tenants
    has two unrelated aliases. Nothing of the subject can be read back from the alias without the key. Raises
    `ValueError` for a short key, a blank part or the kind `TEXT` (a string found in content is never a subject)."""
    secret = check_key(key)
    if kind not in (SubjectKind.USER, SubjectKind.RECIPIENT):
        raise ValueError(f"no alias exists for the subject kind {kind.value!r}")
    for name, value in (("tenant_id", tenant_id), ("subject", subject)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")
    if not isinstance(nonce, str):
        raise ValueError("nonce must be a string")
    message = json.dumps([tenant_id, kind.value, subject, nonce], ensure_ascii=True, separators=(",", ":"))
    digest = hmac.new(secret, message.encode("ascii"), hashlib.sha256).hexdigest()
    return ALIAS_PREFIX + digest[:ALIAS_HEX_LENGTH]
