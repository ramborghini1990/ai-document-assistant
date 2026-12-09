import pytest
from app.extraction.registry import resolve_schema, reload_registry
from app.extraction.extractor import finalize_record
from app.ai.prompts import (
    ChatStructuredContext,
    build_chat_structured_context,
    build_document_structured_context,
    build_rag_prompt,
)


@pytest.fixture(autouse=True)
def fresh_registry():
    reload_registry()


@pytest.mark.offline
def test_build_document_structured_context_extracted_and_calculated():
    schema = resolve_schema("training_certificate", "hr_training")
    assert schema is not None

    record = {
        "source_document": "attestato_preposto_mario_rossi.pdf",
        "source_page": 1,
        "fields": {
            "nominativo_dipendente": {
                "raw_value": "Mario Rossi",
                "normalized_value": "Mario Rossi",
                "status": "EXTRACTED",
            },
            "titolo_corso": {
                "raw_value": "Corso di formazione per Preposti",
                "normalized_value": "Corso di formazione per Preposti",
                "status": "EXTRACTED",
            },
            "data_emissione": {
                "raw_value": "2024-05-15",
                "normalized_value": "2024-05-15",
                "status": "EXTRACTED",
            },
            "data_scadenza": {
                "raw_value": "2026-05-15 (24 mesi · preposto)",
                "normalized_value": "2026-05-15",
                "status": "CALCULATED",
            },
        },
    }

    context = build_document_structured_context(schema, [record])

    # Header and footer verification
    assert "--- DATI ESTRATTI E METADATI DEL DOCUMENTO ---" in context
    assert "-----------------------------------------------" in context

    # EXTRACTED field check
    assert "• Dipendente / Lavoratore: Mario Rossi (Stato: EXTRACTED)" in context
    assert "• Data Rilascio Attestato: 2024-05-15 (Stato: EXTRACTED)" in context

    # CALCULATED field check (must contain the 24 months, preposto rule id and CALCULATED status)
    assert "• Data Scadenza / Rinnovo: 2026-05-15 (24 mesi · preposto) (Stato: CALCULATED)" in context


@pytest.mark.offline
def test_build_document_structured_context_with_live_calculation():
    schema = resolve_schema("training_certificate", "hr_training")

    # A record before calculation
    record = {
        "source_document": "attestato_carrello.pdf",
        "source_page": 1,
        "fields": {
            "nominativo_dipendente": {"normalized_value": "Giulia Neri", "status": "EXTRACTED"},
            "titolo_corso": {"normalized_value": "Abilitazione Guida Carrelli Elevatori", "status": "EXTRACTED"},
            "ruolo_corso": {"normalized_value": "Carrellista", "status": "EXTRACTED"},
            "data_emissione": {"normalized_value": "2024-02-29", "status": "EXTRACTED"},
            "data_scadenza": {"raw_value": None, "normalized_value": None, "status": "MISSING"},
        },
    }

    # Step A: Perform deterministic calculation
    finalize_record(schema, record["fields"])
    assert record["fields"]["data_scadenza"]["status"] == "CALCULATED"
    assert "60 mesi · attrezzature" in record["fields"]["data_scadenza"]["raw_value"]

    # Step B: Build structured context
    context = build_document_structured_context(schema, [record])

    assert "• Dipendente / Lavoratore: Giulia Neri (Stato: EXTRACTED)" in context
    assert "• Data Scadenza / Rinnovo: 2029-02-28 (60 mesi · attrezzature) (Stato: CALCULATED)" in context


@pytest.mark.offline
def test_build_document_structured_context_empty_and_edge_cases():
    schema = resolve_schema("training_certificate", "hr_training")

    # 1. Empty records list
    assert build_document_structured_context(schema, []) == ""
    assert build_document_structured_context(schema, None) == ""

    # 2. None schema
    assert build_document_structured_context(None, [{"fields": {}}]) == ""

    # 3. Record with only MISSING or empty fields
    record_missing = {
        "fields": {
            "nominativo_dipendente": {"raw_value": None, "normalized_value": None, "status": "MISSING"},
            "titolo_corso": {"raw_value": "", "normalized_value": "", "status": "MISSING"},
        }
    }
    assert build_document_structured_context(schema, [record_missing]) == ""


@pytest.mark.offline
def test_build_document_structured_context_multiple_records():
    schema = resolve_schema("training_certificate", "hr_training")

    records = [
        {
            "source_document": "doc1.pdf",
            "source_page": 1,
            "fields": {
                "nominativo_dipendente": {"normalized_value": "Dipendente 1", "status": "EXTRACTED"},
            },
        },
        {
            "source_document": "doc2.pdf",
            "source_page": 2,
            "fields": {
                "nominativo_dipendente": {"normalized_value": "Dipendente 2", "status": "EXTRACTED"},
            },
        },
    ]

    context = build_document_structured_context(schema, records)
    assert "[Record 1 — doc1.pdf, pag. 1]" in context
    assert "[Record 2 — doc2.pdf, pag. 2]" in context
    assert "• Dipendente / Lavoratore: Dipendente 1 (Stato: EXTRACTED)" in context
    assert "• Dipendente / Lavoratore: Dipendente 2 (Stato: EXTRACTED)" in context


@pytest.mark.offline
def test_build_rag_prompt_with_structured_context_and_provenance_rules():
    schema = resolve_schema("training_certificate", "hr_training")
    record = {
        "source_document": "attestato_mario_rossi.pdf",
        "source_page": 1,
        "fields": {
            "nominativo_dipendente": {"normalized_value": "Mario Rossi", "status": "EXTRACTED"},
            "titolo_corso": {"normalized_value": "Corso Preposti", "status": "EXTRACTED"},
            "data_emissione": {"normalized_value": "2024-05-15", "status": "EXTRACTED"},
            "data_scadenza": {
                "raw_value": "2026-05-15 (24 mesi · preposto)",
                "normalized_value": "2026-05-15",
                "status": "CALCULATED",
            },
        },
    }
    struct_ctx = build_document_structured_context(schema, [record])
    chunks = [
        {
            "text": "Si attesta che Mario Rossi ha superato la prova finale del corso.",
            "page_number": 1,
            "document_name": "attestato_mario_rossi.pdf",
        }
    ]

    prompt = build_rag_prompt("Qual è la data di scadenza del corso?", chunks, structured_context=struct_ctx)

    # 1. Structured context block is present in prompt
    assert "--- DATI ESTRATTI E METADATI DEL DOCUMENTO ---" in prompt
    assert "• Data Scadenza / Rinnovo: 2026-05-15 (24 mesi · preposto) (Stato: CALCULATED)" in prompt

    # 2. Structured context is positioned before chunks
    struct_pos = prompt.find("--- DATI ESTRATTI E METADATI DEL DOCUMENTO ---")
    chunk_pos = prompt.find("Si attesta che Mario Rossi ha superato la prova finale del corso.")
    assert struct_pos != -1
    assert chunk_pos != -1
    assert struct_pos < chunk_pos

    # 3. Provenance guidelines are present in prompt
    assert "REGOLE DI TRASPARENZA SULLA PROVENIENZA DEI DATI:" in prompt
    assert "(Stato: CALCULATED)" in prompt
    assert "calcolato deterministicamente dal sistema applicando le normative di settore vigenti" in prompt
    assert "(Stato: EXTRACTED)" in prompt

    # 4. Generic prompt carries no domain-specific wording
    assert "LINEE GUIDA SPECIFICHE DEL DOMINIO:" not in prompt
    assert "Se un corso risulta senza scadenza" not in prompt

    # 5. Domain guidelines come from the schema (chat.guidelines) and sit before DOCUMENT CONTEXT
    guided = build_rag_prompt("Qual è la data di scadenza del corso?", chunks,
                              structured_context=struct_ctx, domain_guidelines=schema.chat_guidelines)
    assert "LINEE GUIDA SPECIFICHE DEL DOMINIO:" in guided
    assert "Se un corso risulta senza scadenza" in guided
    assert "non è soggetta ad aggiornamento periodico" in guided
    assert guided.find("LINEE GUIDA SPECIFICHE DEL DOMINIO:") < guided.find("DOCUMENT CONTEXT:")

    # 6. Backward compatibility without structured_context
    simple_prompt = build_rag_prompt("Qual è il nome?", chunks)
    assert "REGOLE DI TRASPARENZA SULLA PROVENIENZA DEI DATI:" in simple_prompt
    assert "Si attesta che Mario Rossi ha superato la prova finale del corso." in simple_prompt


def _rec(doc, name, page=1):
    return {
        "source_document": doc,
        "source_page": page,
        "fields": {"nominativo_dipendente": {"normalized_value": name, "status": "EXTRACTED"}},
    }


@pytest.mark.offline
def test_build_chat_structured_context_filters_active_documents_and_collects_guidelines():
    payload = {
        "hr_training": {"training_certificate": {"records": [
            _rec("attestato_a.pdf", "Anna Bianchi"),
            _rec("C:/uploads/attestato_b.pdf", "Bruno Verdi"),   # basename match
            _rec("rimosso.pdf", "Carlo Neri"),                   # not active
        ]}},
        "iso_14001": {"personnel_training": {"records": [
            _rec("attestato_a.pdf", "Anna Bianchi"),
        ]}},
    }
    ctx = build_chat_structured_context(payload, ["attestato_a.pdf", "attestato_b.pdf"])

    assert isinstance(ctx, ChatStructuredContext)
    assert "Anna Bianchi" in ctx.text
    assert "Bruno Verdi" in ctx.text
    assert "Carlo Neri" not in ctx.text
    assert ctx.text.count("--- DATI ESTRATTI E METADATI DEL DOCUMENTO ---") == 2
    # Same guideline declared by both schemas is deduplicated
    assert len(ctx.guidelines) == 1
    assert "Se un corso risulta senza scadenza" in ctx.guidelines[0]


@pytest.mark.offline
def test_build_chat_structured_context_edge_cases():
    # Empty / missing payload
    assert build_chat_structured_context(None) == ChatStructuredContext()
    assert build_chat_structured_context({}, ["x.pdf"]) == ChatStructuredContext()

    # No active documents -> all records are used
    payload = {"hr_training": {"training_certificate": {"records": [_rec("x.pdf", "Dario Gialli")]}}}
    assert "Dario Gialli" in build_chat_structured_context(payload, []).text

    # Active filter excludes everything -> empty context and no guidelines
    assert build_chat_structured_context(payload, ["altro.pdf"]) == ChatStructuredContext()

    # Schema without chat.guidelines contributes data but no guidelines
    energy = {"energy_utility": {"energy_bill": {"records": [{
        "source_document": "bolletta.pdf", "source_page": 1,
        "fields": {"fornitore": {"normalized_value": "eVISO", "status": "EXTRACTED"}},
    }]}}}
    ctx = build_chat_structured_context(energy, ["bolletta.pdf"])
    assert "eVISO" in ctx.text
    assert ctx.guidelines == ()

    # Unknown module/schema (e.g. removed after hot reload) is skipped, not raised
    ghost = {"ghost_module": {"ghost_schema": {"records": [_rec("x.pdf", "Ezio")]}}}
    assert build_chat_structured_context(ghost, ["x.pdf"]) == ChatStructuredContext()




# ----------------------------------------------------------------------------- large-document prompts (ADR 0015)
import hashlib  # noqa: E402

from app.config import RAG_CONTEXT_NOTE_ALLOWANCE  # noqa: E402

GOLDEN_SHA256 = "47f9d42f5eb7ea8b9ef2af2f150cedbbcf1168cd0e0a0b3c1bdac3cbfc040bbe"      # of the prompt before ADR 0015


def _source(i, page=None, doc="manuale.pdf", size=300, pages=None):
    chunk = {"text": f"contenuto {i} " + "x" * size, "page_number": page if page is not None else i,
             "document_name": doc, "document_id": f"id-{doc}"}
    if pages is not None:
        chunk["pages"] = pages
    return chunk


def _context_of(prompt):
    return prompt.split("DOCUMENT CONTEXT:\n", 1)[1].split("\n---\n\nUSER QUESTION:", 1)[0]


@pytest.mark.offline
def test_the_default_prompt_is_byte_identical_to_the_one_before_the_budget_existed():
    chunks = [{"text": " Prima fonte. ", "page_number": 3, "document_name": "a.pdf"},
              {"text": "Seconda fonte.", "metadata": {"page_number": 7, "document_name": "unknown"}}]
    prompt = build_rag_prompt("Qual è la scadenza?", chunks, structured_context="DATI",
                              domain_guidelines=["g1", " ", "g2"])
    assert hashlib.sha256(prompt.encode("utf-8")).hexdigest() == GOLDEN_SHA256
    assert "[Source 1 | Page: 3 | Doc: a.pdf]:\nPrima fonte." in prompt and "[Source 2 | Page: 7]:" in prompt


@pytest.mark.offline
def test_a_context_page_without_a_budget_is_refused_not_ignored():
    with pytest.raises(ValueError, match="max_context_chars"):
        build_rag_prompt("domanda", [_source(1)], context_page=2)


@pytest.mark.offline
def test_a_merged_source_shows_its_exact_page_range():
    prompt = build_rag_prompt("domanda", [_source(1, page=41, pages=[41, 42, 43]), _source(2, page=9, pages=[9])],
                              max_context_chars=20_000)
    assert "[Source 1 | Pages: 41-43 | Doc: manuale.pdf]:" in prompt and "[Source 2 | Page: 9 | Doc: manuale.pdf]:" in prompt


@pytest.mark.offline
def test_a_budget_that_holds_everything_changes_nothing_but_the_wording_of_nothing():
    chunks = [_source(1), _source(2)]
    assert build_rag_prompt("domanda", chunks, max_context_chars=20_000) == build_rag_prompt("domanda", chunks)


@pytest.mark.offline
def test_the_context_never_exceeds_the_budget_on_any_page():
    chunks = [_source(i, doc=f"d{i % 3}.pdf") for i in range(1, 41)]
    budget = RAG_CONTEXT_NOTE_ALLOWANCE + 2500
    sizes = []
    for page in range(1, 100):
        try:
            prompt = build_rag_prompt("domanda", chunks, structured_context="DATI " * 40, max_context_chars=budget,
                                      context_page=page)
        except ValueError:
            break
        sizes.append(len(_context_of(prompt)))
    assert len(sizes) >= 3 and max(sizes) <= budget


@pytest.mark.offline
def test_the_sources_left_out_are_listed_by_exact_document_and_pages_never_silently():
    chunks = [_source(i, page=10 + i, doc="manuale.pdf" if i % 2 else "norma.pdf") for i in range(1, 31)]
    budget = RAG_CONTEXT_NOTE_ALLOWANCE + 2500
    prompt = build_rag_prompt("domanda", chunks, max_context_chars=budget)
    context = _context_of(prompt)
    included = {n for n in range(1, 31) if f"[Source {n} |" in context}
    assert 0 < len(included) < 30
    note = context.split("FONTI NON INCLUSE", 1)[1]
    for n in set(range(1, 31)) - included:                       # every omitted source is named by its document and page
        doc = "manuale.pdf" if n % 2 else "norma.pdf"
        assert doc in note and str(10 + n) in note
    assert "pagina 1 di" in note


@pytest.mark.offline
def test_a_later_context_page_is_disjoint_from_the_first_and_together_they_cover_every_source():
    chunks = [_source(i) for i in range(1, 31)]
    budget = RAG_CONTEXT_NOTE_ALLOWANCE + 2500
    pages = []
    for number in (1, 2, 3, 4, 5, 6, 7, 8):
        try:
            pages.append(_context_of(build_rag_prompt("domanda", chunks, max_context_chars=budget, context_page=number)))
        except ValueError:
            break
    seen = [set(n for n in range(1, 31) if f"[Source {n} |" in page.split("FONTI NON INCLUSE")[0]) for page in pages]
    assert len(seen) >= 3 and set().union(*seen) == set(range(1, 31))
    assert sum(len(s) for s in seen) == 30                      # no source on two pages


@pytest.mark.offline
def test_a_context_page_past_the_last_is_an_error():
    chunks = [_source(i) for i in range(1, 31)]
    with pytest.raises(ValueError, match="context_page"):
        build_rag_prompt("domanda", chunks, max_context_chars=RAG_CONTEXT_NOTE_ALLOWANCE + 2500, context_page=99)
    with pytest.raises(ValueError, match="context_page"):
        build_rag_prompt("domanda", chunks, max_context_chars=RAG_CONTEXT_NOTE_ALLOWANCE + 2500, context_page=0)


@pytest.mark.offline
def test_a_source_too_long_for_the_budget_is_listed_as_left_out_not_cut_or_overflowed():
    chunks = [_source(1, size=50_000), _source(2)]
    budget = RAG_CONTEXT_NOTE_ALLOWANCE + 2500
    context = _context_of(build_rag_prompt("domanda", chunks, max_context_chars=budget))
    assert len(context) <= budget and "[Source 2 |" in context and "[Source 1 |" not in context
    assert "FONTI NON INCLUSE" in context and "manuale.pdf" in context


@pytest.mark.offline
def test_the_provenance_rules_and_the_question_survive_a_tight_budget():
    chunks = [_source(i) for i in range(1, 31)]
    prompt = build_rag_prompt("Quando scade?", chunks, structured_context="DATI", max_context_chars=4_500,
                              domain_guidelines=["regola di dominio"])
    assert "REGOLE DI TRASPARENZA SULLA PROVENIENZA DEI DATI:" in prompt and "regola di dominio" in prompt
    assert prompt.rstrip().endswith("ANSWER:") and "Quando scade?" in prompt


@pytest.mark.offline
def test_a_structured_context_that_alone_exceeds_the_budget_is_refused():
    with pytest.raises(ValueError, match="structured"):
        build_rag_prompt("domanda", [_source(1)], structured_context="D" * 6000, max_context_chars=5000)


def _many_records(n, doc="registro.pdf"):
    return [{"source_document": doc, "source_page": i + 1, "fields": {
        "nominativo_dipendente": {"normalized_value": f"Persona {i}", "status": "EXTRACTED"},
        "titolo_corso": {"normalized_value": f"Corso {i}", "status": "EXTRACTED"}}} for i in range(n)]


@pytest.mark.offline
def test_a_structured_context_without_a_budget_is_unchanged_and_a_roomy_one_too():
    schema = resolve_schema("training_certificate", "hr_training")
    records = _many_records(5)
    plain = build_document_structured_context(schema, records)
    assert build_document_structured_context(schema, records, max_chars=100_000) == plain
    assert build_document_structured_context(schema, records, max_chars=None) == plain


@pytest.mark.offline
def test_a_structured_context_over_the_budget_is_cut_by_whole_records_and_says_what_is_left_out():
    schema = resolve_schema("training_certificate", "hr_training")
    records = _many_records(60)
    text = build_document_structured_context(schema, records, max_chars=1500)
    assert len(text) <= 1500 and text.startswith("--- DATI ESTRATTI") and text.endswith("-" * 47)
    kept = [i for i in range(60) if f"Persona {i} (Stato: EXTRACTED)" in text]
    assert 0 < len(kept) < 60 and kept == list(range(len(kept)))             # a prefix of whole records
    for i in kept:                                                            # a kept record is complete
        assert f"Corso {i} (Stato: EXTRACTED)" in text
    left = 60 - len(kept)
    assert f"{left} record non inclusi" in text and "registro.pdf pag. " in text
    assert f"pag. {len(kept) + 1}" in text                                   # the first omitted record is named


@pytest.mark.offline
def test_a_structured_budget_below_the_minimum_is_refused():
    schema = resolve_schema("training_certificate", "hr_training")
    with pytest.raises(ValueError, match="max_chars"):
        build_document_structured_context(schema, _many_records(3), max_chars=50)


@pytest.mark.offline
def test_the_chat_structured_context_shares_one_budget_across_schemas_and_never_exceeds_it():
    payload = {"hr_training": {"training_certificate": {"records": _many_records(80)}}}
    whole = build_chat_structured_context(payload, None)
    cut = build_chat_structured_context(payload, None, max_chars=2000)
    assert len(whole.text) > 2000 and 0 < len(cut.text) <= 2000
    assert cut.guidelines == whole.guidelines
    assert build_chat_structured_context(payload, None, max_chars=100_000) == whole


# ----------------------------------------------------------------------------- child records (ADR 0016)
def _permit_record(kids, doc="a.pdf", page=1):
    from child_support import fv
    rec = {"source_document": doc, "source_page": page, "warnings": [],
           "fields": {"numero_atto_protocollo": fv("104-2531"), "ente_rilascio": fv("Provincia")}}
    if kids is not None:
        rec["children"] = {"prescrizioni_con_scadenza": kids}
    return rec


@pytest.mark.offline
def test_structured_context_lists_the_child_records_after_the_record_fields():
    from app.extraction.registry import resolve_schema
    from child_support import child
    schema = resolve_schema("regulatory_authorization", "iso_14001")
    kids = [child("c1", "Installare il misuratore", "2026-12-31", "entro il 31/12/2026", "Ing. Rossi"),
            child("c2", "Inviare il piano", None, "entro 90 giorni dal rilascio", None)]
    kids[1]["fields"]["scadenza"] = {"raw_value": "boh", "normalized_value": None, "status": "UNCERTAIN"}
    kids[1]["fields"]["testo"]["status"] = "EDITED"
    context = build_document_structured_context(schema, [_permit_record(kids)])
    lines = context.splitlines()
    assert "• N. Atto / Protocollo: 104-2531 (Stato: EXTRACTED)" in lines
    at = lines.index("• Prescrizioni con scadenza:")
    assert lines[at + 1] == ("  1. Prescrizione / Condizione: Installare il misuratore; "
                             "Scadenza / Termine: entro il 31/12/2026; Data Scadenza: 2026-12-31; Responsabile: Ing. Rossi")
    assert lines[at + 2] == ("  2. Prescrizione / Condizione: Inviare il piano (Stato: EDITED); "
                             "Scadenza / Termine: entro 90 giorni dal rilascio; Data Scadenza: boh (Stato: UNCERTAIN)")


@pytest.mark.offline
def test_structured_context_skips_empty_children_and_a_legacy_record_has_none():
    from app.extraction.registry import resolve_schema
    from child_support import child
    schema = resolve_schema("regulatory_authorization", "iso_14001")
    empty = child("c1", None)
    for rec in (_permit_record([]), _permit_record([empty]), _permit_record(None)):
        assert "Prescrizioni con scadenza" not in build_document_structured_context(schema, [rec])


@pytest.mark.offline
def test_a_record_with_only_children_still_counts_and_a_budget_keeps_it_whole():
    from app.config import RAG_STRUCTURED_MIN_CHARS
    from app.extraction.registry import resolve_schema
    from child_support import child
    schema = resolve_schema("regulatory_authorization", "iso_14001")
    only_kids = {"source_document": "a.pdf", "source_page": 1, "fields": {},
                 "children": {"prescrizioni_con_scadenza": [child("c1", "Solo condizione", "2026-12-31")]}}
    assert "Solo condizione" in build_document_structured_context(schema, [only_kids])
    many = [_permit_record([child(f"c{i}", f"Condizione {i}", "2026-12-31", "31/12/2026") for i in range(1, 40)],
                           doc=f"d{n}.pdf", page=n) for n in range(1, 4)]
    one = len(build_document_structured_context(schema, many[:1]))
    cut = build_document_structured_context(schema, many, max_chars=max(RAG_STRUCTURED_MIN_CHARS, int(one * 2.2) + 400))
    assert "record non inclusi per limite di contesto" in cut
    kept = cut.count("Condizione 39;")
    assert 1 <= kept < 3 and cut.count("Condizione 1;") == kept                  # records are kept whole, never cut inside
