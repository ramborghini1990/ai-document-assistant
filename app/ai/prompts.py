import os
from dataclasses import dataclass
from typing import List, Dict, Any, Iterable, Optional, Tuple
from app.config import RAG_CONTEXT_NOTE_ALLOWANCE, RAG_STRUCTURED_MIN_CHARS
from app.extraction.registry import SchemaDef, resolve_schema
from app.rag.context_merge import format_pages, pack_pages


class ContextPageOutOfRange(ValueError):
    """The requested context page does not exist for these sources and this budget."""


@dataclass(frozen=True)
class ChatStructuredContext:
    """کانتکست ساختاریافته چت: متن داده‌ها (DOCUMENT CONTEXT) و راهنمای دامنه (دستورالعمل) به‌صورت جدا."""
    text: str = ""
    guidelines: Tuple[str, ...] = ()


_STRUCTURED_HEADER = "--- DATI ESTRATTI E METADATI DEL DOCUMENTO ---"
_STRUCTURED_FOOTER = "-" * 47
_OMITTED_RECORDS_ROOM = 320          # characters kept free for the note of the records left out


@dataclass(frozen=True)
class _RecordGroup:
    lines: Tuple[str, ...]
    items: int                       # how many field lines the record produced
    citation: Optional[str]          # "doc.pdf pag. 3": what to name when the record is left out


def _citation(rec: Any) -> Optional[str]:
    if not isinstance(rec, dict):
        return None
    doc, page = rec.get("source_document"), rec.get("source_page")
    parts = [str(doc)] if doc else []
    if page:
        parts.append(f"pag. {page}")
    return " ".join(parts) or None


def _omitted_records_note(left: List[_RecordGroup]) -> str:
    """Names the records left out of the context, by document and page, within `_OMITTED_RECORDS_ROOM` characters."""
    head = f"[{len(left)} record non inclusi per limite di contesto"
    named: List[str] = []
    used = len(head) + 40
    for group in left:
        if group.citation is None:
            continue
        if used + len(group.citation) + 2 > _OMITTED_RECORDS_ROOM:
            break
        named.append(group.citation)
        used += len(group.citation) + 2
    unnamed = len(left) - len(named)
    text = head + (": " + "; ".join(named) if named else "")
    if named and unnamed:
        text += f"; e altri {unnamed}"
    return text + "]"


def build_document_structured_context(
    schema: Optional[SchemaDef],
    records: Optional[List[Any]],
    max_chars: Optional[int] = None,
) -> str:
    """
    Build the structured context from the extracted / calculated data and metadata of a document.
    The function is fully dynamic: it walks the fields declared in schema.fields and schema.computed. For calculated
    values it prefers raw_value (which carries the rule description and the months); for the other fields it uses
    normalized_value or raw_value, together with the official label and the field status.
    Returns an empty string when there is no record or no field has a value.

    `max_chars` (optional) bounds the result: when everything fits it changes nothing, otherwise the records are kept
    whole, in order, up to the budget, and a note names the records left out (document and page). A record is never
    cut in the middle and never dropped without that note. It must be at least `RAG_STRUCTURED_MIN_CHARS`.
    """
    if max_chars is not None and max_chars < RAG_STRUCTURED_MIN_CHARS:
        raise ValueError(f"max_chars must be at least {RAG_STRUCTURED_MIN_CHARS} (got {max_chars}).")
    if not records or not isinstance(records, list):
        return ""
    if not schema or not getattr(schema, "fields", None):
        return ""

    groups: List[_RecordGroup] = []

    for idx, rec in enumerate(records):
        fields = rec.get("fields") if (isinstance(rec, dict) and isinstance(rec.get("fields"), dict)) else rec
        if not isinstance(fields, dict):
            continue

        lines: List[str] = []
        items = 0
        if len(records) > 1:
            doc_info = rec.get("source_document") if isinstance(rec, dict) else None
            page_info = rec.get("source_page") if isinstance(rec, dict) else None
            suffix = []
            if doc_info:
                suffix.append(str(doc_info))
            if page_info:
                suffix.append(f"pag. {page_info}")
            tag = f" — {', '.join(suffix)}" if suffix else ""
            lines.append(f"[Record {idx + 1}{tag}]")

        # fully dynamic walk over the fields declared in schema.fields
        for fname, fdef in schema.fields.items():
            fdata = fields.get(fname)
            if fdata is None:
                continue

            if isinstance(fdata, dict):
                status = fdata.get("status") or "EXTRACTED"
                if status == "MISSING":
                    continue
                raw_val = fdata.get("raw_value")
                norm_val = fdata.get("normalized_value")
                if status == "CALCULATED" and raw_val:
                    val = raw_val
                elif raw_val and "(" in str(raw_val):
                    val = raw_val
                elif norm_val is not None and str(norm_val).strip() != "":
                    val = norm_val
                elif raw_val is not None and str(raw_val).strip() != "":
                    val = raw_val
                else:
                    val = None
            else:
                val = fdata
                status = "EXTRACTED"

            if val is None or str(val).strip() == "" or str(val).strip().lower() in ("null", "none"):
                continue

            label = fdef.label if fdef and hasattr(fdef, "label") and fdef.label else fname
            lines.append(f"• {label}: {str(val).strip()} (Stato: {status})")
            items += 1

        # computed fields declared in schema.computed
        if hasattr(schema, "computed") and schema.computed:
            for cname, cdef in schema.computed.items():
                cdata = fields.get(cname)
                if cdata is None:
                    continue

                if isinstance(cdata, dict):
                    status = cdata.get("status") or "CALCULATED"
                    if status == "MISSING":
                        continue
                    raw_val = cdata.get("raw_value")
                    norm_val = cdata.get("normalized_value")
                    val = raw_val if (raw_val is not None and str(raw_val).strip() != "") else norm_val
                else:
                    val = cdata
                    status = "CALCULATED"

                if val is None or str(val).strip() == "" or str(val).strip().lower() in ("null", "none"):
                    continue

                clabel = cdef.label if cdef and hasattr(cdef, "label") and cdef.label else cname
                lines.append(f"• {clabel}: {str(val).strip()} (Stato: {status})")
                items += 1

        # child records declared in schema.children (ADR 0016): one numbered line per child, in order; a field that
        # is MISSING is left out, and the status is named only when it is not EXTRACTED
        kid_sets = rec.get("children") if isinstance(rec, dict) and isinstance(rec.get("children"), dict) else {}
        for set_name, child_def in (getattr(schema, "children", None) or {}).items():
            entries: List[str] = []
            for kid in kid_sets.get(set_name) if isinstance(kid_sets.get(set_name), list) else []:
                kid_fields = kid.get("fields") if isinstance(kid, dict) else None
                if not isinstance(kid_fields, dict):
                    continue
                parts: List[str] = []
                for kname, kdef in child_def.fields.items():
                    kdata = kid_fields.get(kname)
                    if not isinstance(kdata, dict) or kdata.get("status") == "MISSING":
                        continue
                    kval = kdata.get("normalized_value")
                    if kval is None or str(kval).strip() == "":
                        kval = kdata.get("raw_value")
                    if kval is None or str(kval).strip() == "" or str(kval).strip().lower() in ("null", "none"):
                        continue
                    kstatus = kdata.get("status") or "EXTRACTED"
                    parts.append(f"{kdef.label}: {str(kval).strip()}" + ("" if kstatus == "EXTRACTED" else f" (Stato: {kstatus})"))
                if parts:
                    entries.append("; ".join(parts))
            if entries:
                lines.append(f"• {child_def.label}:")
                lines.extend(f"  {n}. {text}" for n, text in enumerate(entries, start=1))
                items += len(entries)

        groups.append(_RecordGroup(tuple(lines), items, _citation(rec)))

    if sum(g.items for g in groups) == 0:
        return ""

    def assemble(chosen: List[_RecordGroup], note: Optional[str] = None) -> str:
        out = [_STRUCTURED_HEADER]
        for group in chosen:
            out.extend(group.lines)
        if note:
            out.append(note)
        out.append(_STRUCTURED_FOOTER)
        return "\n".join(out)

    whole = assemble(groups)
    if max_chars is None or len(whole) <= max_chars:
        return whole

    room = max_chars - len(_STRUCTURED_HEADER) - len(_STRUCTURED_FOOTER) - 2 - _OMITTED_RECORDS_ROOM
    candidates = [g for g in groups if g.items]
    chosen: List[_RecordGroup] = []
    used = 0
    for group in candidates:
        size = sum(len(line) + 1 for line in group.lines)
        if used + size > room:
            break
        chosen.append(group)
        used += size
    return assemble(chosen, _omitted_records_note(candidates[len(chosen):]))


def _is_active_document(source_document: Any, active_documents: set) -> bool:
    src = str(source_document or "").strip()
    return any(src == a or os.path.basename(src) == os.path.basename(a) for a in active_documents)


_OMITTED_SCHEMAS_ROOM = 120          # characters kept free for the note of the records of schemas left out


def build_chat_structured_context(
    payload: Optional[Dict[str, Dict[str, Any]]],
    active_documents: Optional[Iterable[str]] = None,
    max_chars: Optional[int] = None,
) -> ChatStructuredContext:
    """
    Pure function: build the structured chat context from the records payload (the output of collect_payload).
    Only the records of the active documents are used (all records when the list of active documents is empty).
    Domain guidelines are collected only from schema.chat_guidelines of the schemas actually present in the context.
    Unknown schemas (for example after a hot reload) are ignored.

    `max_chars` (optional) bounds `text` as a whole: the blocks share it in order, each one cut by whole records
    (`build_document_structured_context`), and a closing note counts the records of the blocks that did not fit.
    Without it, or when everything fits, the result is exactly the unbounded one.
    """
    active = {str(a).strip() for a in (active_documents or [])}
    blocks: List[str] = []
    guidelines: List[str] = []
    remaining = None if max_chars is None else max_chars - _OMITTED_SCHEMAS_ROOM
    left_out = 0

    for mid, schemas in (payload or {}).items():
        for sname, sdata in (schemas or {}).items():
            recs = (sdata or {}).get("records") or []
            if active:
                recs = [r for r in recs if isinstance(r, dict) and _is_active_document(r.get("source_document"), active)]
            if not recs:
                continue
            try:
                schema = resolve_schema(sname, mid)
            except ValueError:
                continue
            if remaining is not None and remaining < RAG_STRUCTURED_MIN_CHARS:
                if build_document_structured_context(schema, recs):
                    left_out += len(recs)
                continue
            block = build_document_structured_context(schema, recs, max_chars=remaining)
            if not block:
                continue
            blocks.append(block)
            if remaining is not None:
                remaining -= len(block) + 2
            for g in schema.chat_guidelines:
                if g not in guidelines:
                    guidelines.append(g)

    if left_out:
        blocks.append(f"[{left_out} record di altri tipi di documento non inclusi per limite di contesto]")
    return ChatStructuredContext("\n\n".join(blocks), tuple(guidelines))


def _chunk_page_label(chunk: Dict[str, Any]) -> str:
    """"Page: 3", or "Pages: 41-43" for a source that merges several pages (`pages` holds the exact ones)."""
    meta = chunk.get("metadata", {}) if isinstance(chunk.get("metadata"), dict) else {}
    pages = chunk.get("pages")
    if isinstance(pages, (list, tuple)) and len(pages) > 1 and all(isinstance(n, int) for n in pages):
        return f"Pages: {format_pages(pages)}"
    return f"Page: {chunk.get('page_number') or meta.get('page_number') or 'N/A'}"


def _chunk_document_name(chunk: Dict[str, Any]) -> Optional[str]:
    meta = chunk.get("metadata", {}) if isinstance(chunk.get("metadata"), dict) else {}
    return chunk.get("document_name") or meta.get("document_name")


def _source_block(i: int, chunk: Dict[str, Any]) -> str:
    header = f"Source {i} | {_chunk_page_label(chunk)}"
    doc_name = _chunk_document_name(chunk)
    if doc_name and doc_name != "unknown":
        header += f" | Doc: {doc_name}"
    return f"[{header}]:\n{chunk.get('text', '').strip()}"


def _cited_pages(chunk: Dict[str, Any]) -> List[int]:
    meta = chunk.get("metadata", {}) if isinstance(chunk.get("metadata"), dict) else {}
    pages = chunk.get("pages")
    if isinstance(pages, (list, tuple)) and pages and all(isinstance(n, int) for n in pages):
        return list(pages)
    page = chunk.get("page_number") or meta.get("page_number")
    return [page] if isinstance(page, int) and not isinstance(page, bool) else []


def _left_out_note(chunks: List[Dict[str, Any]], left: List[int], page: int, pages: int) -> str:
    """The sources that are not in this context page, by document and exact pages. Within the note allowance; what does
    not fit the list is counted, never hidden."""
    head = (f"FONTI NON INCLUSE IN QUESTA PAGINA DI CONTESTO (limite di contesto, pagina {page} di {pages}):")
    tail = ("Queste fonti non sono visibili qui: non dedurre il loro contenuto. Se la domanda potrebbe riguardarle, "
            "dillo all'utente e indica i documenti e le pagine elencati.")
    per_document: Dict[str, Tuple[str, set, int]] = {}
    for i in left:
        key = str(chunks[i].get("document_id") or _chunk_document_name(chunks[i]) or "")
        name = _chunk_document_name(chunks[i]) or "documento senza nome"
        _, known, count = per_document.get(key, (name, set(), 0))
        per_document[key] = (name, known | set(_cited_pages(chunks[i])), count + 1)
    room = RAG_CONTEXT_NOTE_ALLOWANCE - 2 - len(head) - len(tail) - 2 - 70
    lines: List[str] = []
    unlisted = 0
    for name, known, count in per_document.values():
        line = f"- {name}: pag. {format_pages(sorted(known))}"
        if len(line) + 1 > room or unlisted:
            unlisted += count
            continue
        room -= len(line) + 1
        lines.append(line)
    if unlisted:
        lines.append(f"- e altre {unlisted} fonti non elencate")
    return "\n".join([head, *lines, tail])


def _budgeted_context(structured: str, chunks: List[Dict[str, Any]], max_chars: int, page: int) -> str:
    """The document context of one context page: the structured data, then the sources of that page in rank order,
    then, when other sources exist, the note naming them. The result never exceeds `max_chars`."""
    available = max_chars - len(structured)
    if available < 1:
        raise ValueError("the structured context alone exceeds max_context_chars")
    blocks = [_source_block(i, c) for i, c in enumerate(chunks, 1)]
    sizes = [len(b) + 2 for b in blocks]                        # each block follows a "\n\n" separator
    whole = [i for i, size in enumerate(sizes) if size <= available]
    pages = [[whole[j] for j in group] for group in pack_pages([sizes[i] for i in whole], available)] if whole else []
    if len(whole) < len(blocks) or len(pages) > 1:
        cap = available - RAG_CONTEXT_NOTE_ALLOWANCE
        if cap < 1:
            raise ValueError("max_context_chars leaves no room for the sources and the note of the omitted ones")
        fit = [i for i, size in enumerate(sizes) if size <= cap]
        pages = [[fit[j] for j in group] for group in pack_pages([sizes[i] for i in fit], cap)] if fit else []
        multiple = True
    else:
        multiple = False
    count = max(1, len(pages))
    if not 1 <= page <= count:
        raise ContextPageOutOfRange(f"context_page must be between 1 and {count} (got {page}).")
    chosen = pages[page - 1] if pages else []
    parts = [structured] if structured else []
    parts.extend(blocks[i] for i in chosen)
    if multiple:
        left = [i for i in range(len(blocks)) if i not in set(chosen)]
        parts.append(_left_out_note(chunks, left, page, count))
    text = "\n\n".join(parts)
    if len(text) > max_chars:                                   # pragma: no cover - the accounting above forbids it
        raise ValueError("the document context exceeds max_context_chars")
    return text


def build_rag_prompt(
    query: str,
    retrieved_chunks: List[Dict[str, Any]],
    structured_context: str = "",
    domain_guidelines: Optional[Iterable[str]] = None,
    *,
    max_context_chars: Optional[int] = None,
    context_page: int = 1,
) -> str:
    """
    Build the engineered RAG prompt, with a strict separation of the instructions, the document context and the user
    question. It carries the strict no-guessing rule, the transparency of where the data comes from (provenance) and the
    structured metadata. Domain-specific wording enters only through domain_guidelines (schemas/*.json → chat.guidelines).

    `max_context_chars` (optional) bounds the document context (structured data + sources; the fixed instructions and the
    guidelines come on top). The sources are then packed in rank order into context pages that fit it, `context_page`
    (1-based) picks one, and a note names, by document and exact pages, every source that is not on that page: nothing
    is left out silently. A source is never cut. Without `max_context_chars` the prompt is exactly the unbounded one, and
    `context_page` must stay 1.
    """
    if max_context_chars is None and context_page != 1:
        raise ContextPageOutOfRange("context_page needs max_context_chars")
    context_parts = []
    structured = structured_context.strip() if structured_context and structured_context.strip() else ""
    if max_context_chars is not None:
        context_str = _budgeted_context(structured, list(retrieved_chunks or []), max_context_chars, context_page)
        if not context_str:
            context_str = "No relevant context found in the uploaded document."
    else:
        if structured:
            context_parts.append(structured)

        if retrieved_chunks:
            context_blocks = [_source_block(i, chunk) for i, chunk in enumerate(retrieved_chunks, 1)]
            context_parts.append("\n\n".join(context_blocks))
        elif not context_parts:
            context_parts.append("No relevant context found in the uploaded document.")

        context_str = "\n\n".join(context_parts)

    guideline_lines = [f"- {g.strip()}" for g in (domain_guidelines or []) if g and g.strip()]
    domain_section = (
        "\nLINEE GUIDA SPECIFICHE DEL DOMINIO:\n" + "\n".join(guideline_lines) + "\n"
        if guideline_lines else ""
    )

    prompt = f"""You are a helpful and precise AI Document Assistant.
Your task is to answer the user's question STRICTLY based on the provided document context below.

CRITICAL INSTRUCTIONS:
1. Answer using ONLY facts directly mentioned in the document context.
2. If the document context does not contain enough information to answer the question, clearly state:
   "The uploaded document does not provide enough information to answer this question."
3. Do NOT make assumptions, extrapolate, or fabricate information.
4. Mention the relevant page number(s) if applicable when referencing facts.

REGOLE DI TRASPARENZA SULLA PROVENIENZA DEI DATI:
- Se l'informazione richiesta deriva da un campo contrassegnato con '(Stato: CALCULATED)', specifica esplicitamente all'utente che il dato (es. data di scadenza, validità o calcolo) NON è stampato testualmente sul documento, ma è stato calcolato deterministicamente dal sistema applicando le normative di settore vigenti e le regole configurate per la tipologia di documento.
- Se l'informazione è contrassegnata con '(Stato: EXTRACTED)', indicala come dato testuale presente nel documento.
- Se l'informazione è contrassegnata con '(Stato: EDITED)', indicala come dato verificato o corretto manualmente da un operatore.
{domain_section}
---
DOCUMENT CONTEXT:
{context_str}
---

USER QUESTION:
{query}

ANSWER:"""

    return prompt
