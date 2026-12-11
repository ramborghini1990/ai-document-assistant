"""Personal data: export, erasure and the masking of erased reviewers (ADR 0020).

A subject is named exactly: a user id, or a recipient channel and address. Nothing is matched by guess: a string found in
document content is only reported (`search_candidates`), never erased by match; the way to remove content is to remove
the document. Roles are checked by the adapter (`Permission.PRIVACY_MANAGE`), not here.

The pseudonym of an erased subject is a keyed hash (`ERASURE_KEY`, `app.domain.privacy.subject_alias`). The audit trail
`review_events` is never changed: `mask_reviewers` replaces an erased reviewer's id by the alias when the trail is read.
Logs hold the alias and counts, never the subject.
"""
from __future__ import annotations

import dataclasses
import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from app.config import get_erasure_key
from app.domain.models import FieldValue, Record
from app.domain.privacy import (RETAINED, RETENTION_NOTICE, SubjectKind, subject_alias)
from app.services.context import ServiceContext
from app.services.errors import ErasureBlocked, ErasureNotConfigured, NotFound
from app.services.ingestion import require_live_documents
from app.services.results import Candidate, ErasureReceipt, PersonalDataExport
from app.storage.protocols import Footprint, ReviewEvent
from app.storage.tenancy import resolve_tenant

logger = logging.getLogger(__name__)

#: A shorter search string matches almost anything: it is refused, never widened or guessed.
MIN_SEARCH_CHARS = 3
_ERASABLE = (SubjectKind.USER, SubjectKind.RECIPIENT)


def _key() -> bytes:
    try:
        key = get_erasure_key()
    except ValueError:
        key = None
    if key is None:
        raise ErasureNotConfigured("La cancellazione dei dati personali non è configurata (ERASURE_KEY).")
    return key


def _kind(value: object, *, allowed: Sequence[SubjectKind]) -> SubjectKind:
    try:
        kind = SubjectKind(value)
    except ValueError:
        raise ValueError("kind must be one of " + ", ".join(k.value for k in allowed)) from None
    if kind not in allowed:
        raise ValueError("kind must be one of " + ", ".join(k.value for k in allowed))
    return kind


def _subject(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("subject must be a non-empty string")
    return value


def _recipient(channel: Optional[str], address: str) -> Tuple[str, str]:
    if channel is None:
        raise ValueError("channel is required for a recipient")
    return channel, address.strip()


def _footprint(ctx: ServiceContext, kind: SubjectKind, subject: str, channel: Optional[str]) -> Footprint:
    if kind is SubjectKind.USER:
        return ctx.repos.privacy.user_footprint(subject, tenant_id=ctx.tenant_id)
    given_channel, address = _recipient(channel, subject)
    return ctx.repos.privacy.recipient_footprint(given_channel, address, tenant_id=ctx.tenant_id)


# ----------------------------------------------------------------------------- export
def export_subject(ctx: ServiceContext, kind: str, subject: str, *, channel: Optional[str] = None,
                   document_ids: Optional[Sequence[str]] = None) -> PersonalDataExport:
    """Everything the tenant stores about `subject`. `kind` is `user`, `recipient` (with `channel`) or `text` (with the
    `document_ids` to search). Raises `ValueError` for a blank or unknown input, `NotFound` when the tenant holds nothing
    about a user or recipient (another tenant's rows do not count) and, for a text, `NoDocuments` when none of the ids is
    a live document. Reads only."""
    what = _kind(kind, allowed=tuple(SubjectKind))
    text = _subject(subject)
    stamp = ctx.now().isoformat()
    if what is SubjectKind.TEXT:
        return PersonalDataExport(what.value, stamp, {}, search_candidates(ctx, text, document_ids))
    found = _footprint(ctx, what, text, channel)
    if found.is_empty():
        raise NotFound("Nessun dato trovato per il soggetto indicato.")
    logger.info("privacy_export kind=%s rows=%s", what.value, {n: len(r) for n, r in found.sections.items() if r})
    return PersonalDataExport(what.value, stamp, dict(found.sections))


def _contains(haystack: object, needle: str) -> int:
    return 0 if haystack is None else str(haystack).casefold().count(needle)


def _field_hits(fields: Mapping[str, FieldValue], needle: str) -> Dict[str, int]:
    hits = {name: _contains(v.raw_value, needle) + _contains(v.normalized_value, needle)
            for name, v in fields.items()}
    return {name: n for name, n in hits.items() if n}


def _record_candidates(document_id: str, schema: str, records: Sequence[Record], needle: str) -> List[Candidate]:
    found: List[Candidate] = []
    for record in records:
        where = f"{schema}/{record.record_key or '-'}"
        found += [Candidate("extraction_records", document_id, f"{where}/{name}", n)
                  for name, n in _field_hits(record.fields, needle).items()]
        for set_name, children in record.children.items():
            for child in children:
                found += [Candidate("extraction_records", document_id, f"{where}/{set_name}/{child.child_key}/{name}", n)
                          for name, n in _field_hits(child.fields, needle).items()]
    return found


def search_candidates(ctx: ServiceContext, text: str, document_ids: Optional[Sequence[str]]) -> Tuple[Candidate, ...]:
    """Where `text` occurs (case-insensitive, exact substring) in the extracted fields, the page text, the deadline
    descriptions and the file names of the given live documents, and in the company profile. It reports places, never
    content, and changes nothing: matching free text to a person is the operator's judgement, not the system's.

    `document_ids` is required: an empty list means nothing, `None` is an error (never "everything"). `NoDocuments` when
    none of the ids is live. `ValueError` for a string shorter than `MIN_SEARCH_CHARS`."""
    needle = _subject(text).strip().casefold()
    if len(needle) < MIN_SEARCH_CHARS:
        raise ValueError(f"the search text needs at least {MIN_SEARCH_CHARS} characters")
    if document_ids is None:
        raise ValueError("document_ids is required for a text search")
    found: List[Candidate] = []
    if document_ids:
        live = require_live_documents(ctx, document_ids)
        wanted = {d.document_id for d in live}
        for doc in live:
            if _contains(doc.filename, needle):
                found.append(Candidate("documents", doc.document_id, "filename", _contains(doc.filename, needle)))
            for page in ctx.repos.documents.get_pages(doc.document_id, tenant_id=ctx.tenant_id):
                if (n := _contains(page.get("text"), needle)):
                    found.append(Candidate("document_pages", doc.document_id, f"page {page['page_number']}", n))
            for schema in ctx.repos.extractions.list_schemas(doc.document_id, tenant_id=ctx.tenant_id):
                result = ctx.repos.extractions.load_result(doc.document_id, schema, tenant_id=ctx.tenant_id)
                if result is not None:
                    found += _record_candidates(doc.document_id, schema, result.records, needle)
        for deadline in ctx.repos.deadlines.list_active(tenant_id=ctx.tenant_id):
            if deadline.source_document_id in wanted and (n := _contains(deadline.description, needle)):
                found.append(Candidate("deadlines", deadline.source_document_id, deadline.deadline_id, n))
    profile = ctx.repos.profiles.get(tenant_id=ctx.tenant_id)
    if profile is not None:
        for name in ("company_name", "vat_number", "address", "rsga_name", "technical_director"):
            if (n := _contains(getattr(profile, name), needle)):
                found.append(Candidate("company_profile", None, name, n))
    return tuple(found)


# ----------------------------------------------------------------------------- erasure
def erase_subject(ctx: ServiceContext, kind: str, subject: str, *, channel: Optional[str] = None) -> ErasureReceipt:
    """Pseudonymize or delete what is mutable about `subject` in this tenant, in one transaction, and append the ledger
    entry. Raises `ErasureNotConfigured` (no key: nothing is read or changed), `ValueError` for a blank or unknown input or
    a missing audit identity, `NotFound` when the tenant holds nothing about the subject and `ErasureBlocked` while a job of
    the user is queued or running or an alert to the recipient is being sent. The receipt names what is retained."""
    what = _kind(kind, allowed=_ERASABLE)
    text = _subject(subject)
    if not ctx.reviewer_id.strip():
        raise ValueError("an erasure needs the identity of the person who asks for it")
    key = _key()
    tenant = resolve_tenant(ctx.tenant_id)
    try:
        if what is SubjectKind.USER:
            alias = subject_alias(key, tenant, SubjectKind.USER, text)
            by = alias if ctx.reviewer_id == text else ctx.reviewer_id      # an administrator erasing themselves
            entry = ctx.repos.privacy.erase_user(text, alias_for=lambda ledger_id: alias, requested_by=by,
                                                 tenant_id=ctx.tenant_id)
        else:
            given_channel, address = _recipient(channel, text)

            def make_alias(ledger_id: str) -> str:
                return subject_alias(key, tenant, SubjectKind.RECIPIENT, f"{given_channel}:{address}", nonce=ledger_id)

            entry = ctx.repos.privacy.erase_recipient(given_channel, address, alias_for=make_alias,
                                                      requested_by=ctx.reviewer_id, tenant_id=ctx.tenant_id)
    except ErasureBlocked:
        raise ErasureBlocked("Cancellazione non eseguita: un job dell'utente è in corso o un avviso al destinatario è "
                             "in invio. Riprova quando sono terminati.") from None
    logger.info("privacy_erasure kind=%s alias=%s ledger_id=%s counts=%s", what.value, entry.alias, entry.ledger_id,
                dict(entry.counts))
    return ErasureReceipt(kind=what.value, alias=entry.alias, ledger_id=entry.ledger_id, erased_at=entry.erased_at,
                          counts=dict(entry.counts), retained=RETAINED, notice=RETENTION_NOTICE)


# ----------------------------------------------------------------------------- masking
def mask_reviewers(ctx: ServiceContext, events: Sequence[ReviewEvent]) -> List[ReviewEvent]:
    """`events` with the reviewer id of an erased user replaced by the alias, for events written up to the erasure (a
    person who comes back is not masked retroactively). The stored rows never change. Without any erasure in the
    tenant this needs no key; with one and no key it raises `ErasureNotConfigured` rather than show an erased id."""
    erased: Mapping[str, str] = ctx.repos.privacy.erased_users(tenant_id=ctx.tenant_id)
    if not erased:
        return list(events)
    key = _key()
    tenant = resolve_tenant(ctx.tenant_id)
    aliases: Dict[str, Any] = {}
    out: List[ReviewEvent] = []
    for event in events:
        if event.reviewer_id not in aliases:
            aliases[event.reviewer_id] = subject_alias(key, tenant, SubjectKind.USER, event.reviewer_id)
        alias = aliases[event.reviewer_id]
        erased_at = erased.get(alias)
        if erased_at is not None and event.reviewed_at <= erased_at:
            event = dataclasses.replace(event, reviewer_id=alias)
        out.append(event)
    return out
