"""Child records in the exports (ADR 0016): shared row helper, Word section table, Excel sheets, deadlines sheet.

Backward compatibility is part of the contract: a record stored before child sets existed (no `children` key, the
conditions in one flat text field) still renders, and a flat schema's workbook gains no sheet.
"""
import io
from datetime import date, datetime
from typing import Any, Dict, List, Optional

import openpyxl
import pytest
from docx import Document

from app.extraction.registry import resolve_schema
from app.reporting.common import child_rows
from app.reporting.excel_exporter import create_styled_excel_report
from app.reporting.platform_excel_exporter import (
    build_deadlines_from_payload,
    create_platform_excel_report,
    write_child_sheets,
)
from app.reporting.word_exporter import create_styled_word_report
from child_support import PERMIT_SET, child, fv

MODULE, SCHEMA = "iso_14001", "regulatory_authorization"
CDEF = resolve_schema(SCHEMA, MODULE).children[PERMIT_SET]
WORD_HEADERS = ["N.", "Prescrizione / Condizione", "Scadenza / Termine", "Data Scadenza", "Responsabile", "Documento Fonte"]
SHEET = "Prescrizioni con Scadenza"


def _record(kids: Optional[List[Dict[str, Any]]], doc: str = "a.pdf", flat: Optional[str] = None, **extra) -> Dict[str, Any]:
    fields: Dict[str, Any] = {"numero_atto_protocollo": fv("104-2531"), "ente_rilascio": fv("Provincia")}
    if flat is not None:
        fields[PERMIT_SET] = fv(flat)
    rec: Dict[str, Any] = {"source_document": doc, "source_document_id": f"id-{doc}", "source_page": 1,
                           "record_key": "p1-r1", "fields": fields, "warnings": [], **extra}
    if kids is not None:
        rec["children"] = {PERMIT_SET: kids}
    return rec


def _kids() -> List[Dict[str, Any]]:
    return [child("c1", "Installare il misuratore", "2026-12-31", "entro il 31/12/2026", "Ing. Rossi", page=4),
            child("c2", "Inviare il piano", None, "entro 90 giorni dal rilascio", "Resp. ambiente", page=1)]


def _payload(*records: Dict[str, Any]) -> Dict[str, Any]:
    return {SCHEMA: {"total_records": len(records), "records": list(records)}}


def _word(*records: Dict[str, Any]) -> Document:
    data = create_styled_word_report(_payload(*records), sorted({r["source_document"] for r in records}),
                                     company_profile={"company_name": "Acme S.r.l."}, module_id=MODULE)
    return Document(io.BytesIO(data))


def _section_table(doc: Document):
    tables = [t for t in doc.tables if [c.text for c in t.rows[0].cells][:2] == ["N.", "Prescrizione / Condizione"]]
    assert len(tables) == 1
    return tables[0]


def _rows(table) -> List[List[str]]:
    return [[c.text for c in row.cells] for row in table.rows]


def _platform(*records: Dict[str, Any]) -> openpyxl.Workbook:
    out = create_platform_excel_report(
        documents=[{"filename": r["source_document"]} for r in records],
        extracted_data_all_modules={MODULE: _payload(*records)}, company_profile={"company_name": "Acme S.r.l."})
    return openpyxl.load_workbook(io.BytesIO(out))


def _sheet_rows(ws) -> List[List[Any]]:
    return [[c.value for c in row] for row in ws.iter_rows()]


# ----------------------------------------------------------------------------- the shared row helper
@pytest.mark.offline
def test_child_rows_returns_the_stored_children_in_order():
    rows = child_rows(_record(_kids()), CDEF)
    assert [k["child_key"] for k in rows] == ["c1", "c2"]


@pytest.mark.offline
def test_child_rows_never_falls_back_to_the_flat_field_once_children_exist():
    assert child_rows(_record([], flat="Vecchio || entro 30 giorni"), CDEF) == []
    rec = _record(None, flat="x")
    rec["children"] = {"altro": []}
    assert child_rows(rec, CDEF) == []
    assert child_rows(_record(None), CDEF) == []                      # a legacy record with no flat value


@pytest.mark.offline
def test_child_rows_ignores_malformed_children():
    for bad in ("x", ["x"], {PERMIT_SET: "x"}, {PERMIT_SET: ["x", 3, {"fields": "x"}]}):
        rec = _record(None)
        rec["children"] = bad
        assert child_rows(rec, CDEF) == []


@pytest.mark.offline
def test_child_rows_converts_a_legacy_flat_record_without_parsing_the_deadline():
    rec = _record(None, flat="Trasmissione collaudo || entro 60 giorni\n- Rinnovo fideiussione || 31/12/2026\n-\nSolo testo\n"
                             "Con || due || separatori")
    rows = child_rows(rec, CDEF)
    texts = [(k["fields"]["testo"]["normalized_value"], k["fields"]["scadenza_testo"]["normalized_value"]) for k in rows]
    assert texts == [("Trasmissione collaudo", "entro 60 giorni"), ("Rinnovo fideiussione", "31/12/2026"),
                     ("Solo testo", None), ("Con", "due || separatori")]
    assert [k["child_key"] for k in rows] == ["legacy1", "legacy2", "legacy3", "legacy4"]
    for k in rows:                                                    # a date is never inferred from the text
        assert k["fields"]["scadenza"]["status"] == "MISSING" and k["fields"]["responsabile"]["status"] == "MISSING"
    assert rows[0]["source_page"] == 1


@pytest.mark.offline
def test_a_child_set_without_a_legacy_declaration_has_no_fallback():
    import dataclasses
    bare = dataclasses.replace(CDEF, legacy_flat=None)
    assert child_rows(_record(None, flat="a || b"), bare) == []


# ----------------------------------------------------------------------------- Word
@pytest.mark.offline
def test_word_child_section_is_a_table_with_one_row_per_condition():
    doc = _word(_record(_kids()))
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "3. Prescrizioni con Scadenza" in text and "4. Prescrizioni Tecnico-Gestionali e Discorsive" in text
    table = _section_table(doc)
    assert _rows(table) == [
        WORD_HEADERS,
        ["1", "Installare il misuratore", "entro il 31/12/2026", "2026-12-31", "Ing. Rossi", "a.pdf"],
        ["2", "Inviare il piano", "entro 90 giorni dal rilascio", "-", "Resp. ambiente", "a.pdf"]]


@pytest.mark.offline
def test_word_omits_a_column_that_is_empty_in_every_row():
    kids = [child("c1", "Una", None, "entro 30 giorni"), child("c2", "Due", None, "annuale")]
    assert _rows(_section_table(_word(_record(kids))))[0] == [
        "N.", "Prescrizione / Condizione", "Scadenza / Termine", "Documento Fonte"]


@pytest.mark.offline
def test_word_shows_an_unreadable_date_as_written_never_hides_it():
    kid = child("c1", "Verifica", None, None)
    kid["fields"]["scadenza"] = {"raw_value": "31/02/2026", "normalized_value": None, "status": "UNCERTAIN"}
    header, row = _rows(_section_table(_word(_record([kid]))))[:2]
    assert header == ["N.", "Prescrizione / Condizione", "Data Scadenza", "Documento Fonte"]
    assert row[header.index("Data Scadenza")] == "31/02/2026"


@pytest.mark.offline
def test_word_lists_the_conditions_of_every_document_without_merging_equal_ones():
    same = [child("c1", "Stessa condizione", "2026-12-31", "31/12/2026")]
    rows = _rows(_section_table(_word(_record(same, doc="a.pdf"), _record(same, doc="b.pdf"))))
    assert [(r[0], r[1], r[-1]) for r in rows[1:]] == [("1", "Stessa condizione", "a.pdf"), ("2", "Stessa condizione", "b.pdf")]


@pytest.mark.offline
def test_word_empty_child_set_says_so_and_ignores_a_stale_flat_value():
    doc = _word(_record([], flat="Vecchio || entro 30 giorni"))
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "3. Prescrizioni con Scadenza" in text and "Nessuna prescrizione rilevata." in text
    assert all("Vecchio" not in c.text for t in doc.tables for row in t.rows for c in row.cells)


@pytest.mark.offline
def test_word_legacy_flat_record_renders_the_four_column_table_it_always_did():
    doc = _word(_record(None, flat="Trasmissione collaudo || entro 60 giorni\nRinnovo fideiussione || 31/12/2026"))
    assert _rows(_section_table(doc)) == [
        ["N.", "Prescrizione / Condizione", "Scadenza / Termine", "Documento Fonte"],
        ["1", "Trasmissione collaudo", "entro 60 giorni", "a.pdf"],
        ["2", "Rinnovo fideiussione", "31/12/2026", "a.pdf"]]


@pytest.mark.offline
def test_word_list_section_of_the_same_schema_is_unchanged():
    rec = _record(_kids())
    rec["fields"]["prescrizioni_tecnico_gestionali"] = fv("Mantenere pavimentazione\nDivieto miscelazione")
    text = "\n".join(p.text for p in _word(rec).paragraphs)
    assert "1. Mantenere pavimentazione (a.pdf)" in text and "2. Divieto miscelazione (a.pdf)" in text


# ----------------------------------------------------------------------------- Excel: platform workbook
@pytest.mark.offline
def test_platform_child_sheet_has_one_row_per_condition_with_real_dates():
    wb = _platform(_record(_kids()))
    assert SHEET in wb.sheetnames
    rows = _sheet_rows(wb[SHEET])
    assert rows[0] == ["Documento Fonte", "Pagina Fonte", "Prescrizione / Condizione", "Scadenza / Termine",
                       "Data Scadenza", "Responsabile"]                    # hide_status_column: no Stato column
    assert rows[1][:4] == ["a.pdf", "Pagina 4", "Installare il misuratore", "entro il 31/12/2026"]
    assert isinstance(rows[1][4], (date, datetime)) and (rows[1][4].date() if isinstance(rows[1][4], datetime) else rows[1][4]) == date(2026, 12, 31)
    assert rows[1][5] == "Ing. Rossi"
    assert rows[2][:6] == ["a.pdf", "Pagina 1", "Inviare il piano", "entro 90 giorni dal rilascio", "-", "Resp. ambiente"]
    assert len(rows) == 3


@pytest.mark.offline
def test_platform_parent_sheet_has_no_child_blob_column_and_the_flat_value_is_ignored():
    wb = _platform(_record(_kids(), flat="Vecchio || entro 30 giorni"))
    parent = [c.value for c in wb["Dettagli File"][1]]
    assert "Prescrizioni con scadenza" not in parent
    assert all("Vecchio" not in str(c.value) for ws in wb.worksheets for row in ws.iter_rows() for c in row)


@pytest.mark.offline
def test_platform_child_sheet_is_omitted_when_no_record_has_a_child():
    for rec in (_record([]), _record(None)):
        assert SHEET not in _platform(rec).sheetnames


@pytest.mark.offline
def test_platform_child_sheet_title_is_unique_and_valid():
    wb = openpyxl.Workbook()
    wb.create_sheet(SHEET)
    schema = resolve_schema(SCHEMA, MODULE)
    write_child_sheets(wb, schema, [_record(_kids())])
    write_child_sheets(wb, schema, [_record(_kids())])
    titles = [t for t in wb.sheetnames if t.startswith("Prescrizioni")]
    assert titles == [SHEET, f"{SHEET} 2", f"{SHEET} 3"] and all(len(t) <= 31 for t in titles)


@pytest.mark.offline
def test_platform_legacy_flat_record_gets_a_child_sheet_with_text_only():
    wb = _platform(_record(None, flat="Trasmissione collaudo || entro 60 giorni"))
    rows = _sheet_rows(wb[SHEET])
    assert rows[0] == ["Documento Fonte", "Pagina Fonte", "Prescrizione / Condizione", "Scadenza / Termine",
                       "Data Scadenza", "Responsabile"]
    assert rows[1] == ["a.pdf", "Pagina 1", "Trasmissione collaudo", "entro 60 giorni", "-", "-"]


@pytest.mark.offline
def test_platform_child_status_column_appears_for_schemas_that_show_status():
    import dataclasses
    schema = resolve_schema(SCHEMA, MODULE)
    shown = dataclasses.replace(schema, layout={**schema.layout, "hide_status_column": False})
    wb = openpyxl.Workbook()
    kids = _kids()
    kids[1]["fields"]["testo"]["status"] = "EDITED"
    write_child_sheets(wb, shown, [_record(kids)])
    rows = _sheet_rows(wb[SHEET])
    assert rows[0][-1] == "Stato" and [r[-1] for r in rows[1:]] == ["Estratto", "Modificato"]


@pytest.mark.offline
def test_platform_deadlines_sheet_lists_each_dated_condition_with_its_own_responsible():
    wb = _platform(_record(_kids()))
    rows = _sheet_rows(wb["Scadenze & Azioni"])
    dated = [r for r in rows[1:] if r[0] == "a.pdf"]
    assert len(dated) == 1                                                  # c2 has no explicit date: no deadline
    assert dated[0][1] == "Installare il misuratore — Ing. Rossi" and dated[0][5] == "Ing. Rossi"


@pytest.mark.offline
def test_build_deadlines_takes_the_responsible_from_the_child_not_the_record():
    rec = _record(_kids())
    rec["fields"]["responsabile"] = fv("Direttore")
    (deadline,) = build_deadlines_from_payload({MODULE: _payload(rec)})
    assert deadline["responsabile"] == "Ing. Rossi" and deadline["child_key"] == "c1"
    kids = _kids()
    kids[0]["fields"]["responsabile"] = fv(None)
    rec2 = _record(kids)
    rec2["fields"]["responsabile"] = fv("Direttore")
    (fallback,) = build_deadlines_from_payload({MODULE: _payload(rec2)})
    assert fallback["responsabile"] == "Direttore"                          # no child responsible: the record's, as before


@pytest.mark.offline
def test_document_registry_due_date_includes_the_child_deadlines():
    wb = _platform(_record(_kids()))
    rows = _sheet_rows(wb["Registro Documenti"])
    due = rows[1][9]
    assert (due.date() if isinstance(due, datetime) else due) == date(2026, 12, 31)


@pytest.mark.offline
def test_flat_schema_workbook_gains_no_sheet():
    payload = {"fleet_fuel_expenses": {"fuel_expense": {"total_records": 1, "records": [{
        "source_document": "f.xlsx", "source_page": 1, "record_key": "p1-r1", "warnings": [],
        "fields": {"targa": fv("AB123CD"), "litri": fv("40", norm=40.0)}}]}}}
    wb = openpyxl.load_workbook(io.BytesIO(create_platform_excel_report(
        documents=[{"filename": "f.xlsx"}], extracted_data_all_modules=payload, company_profile={"company_name": "A"})))
    assert not [t for t in wb.sheetnames if t.startswith("Prescrizioni")]


# ----------------------------------------------------------------------------- Excel: legacy workbook
@pytest.mark.offline
def test_legacy_excel_report_has_the_child_sheet_too():
    data = create_styled_excel_report(_payload(_record(_kids())), ["a.pdf"], module_id=MODULE)
    wb = openpyxl.load_workbook(io.BytesIO(data))
    rows = _sheet_rows(wb[SHEET])
    assert rows[0][:3] == ["Documento Fonte", "Pagina Fonte", "Prescrizione / Condizione"]
    assert [r[2] for r in rows[1:]] == ["Installare il misuratore", "Inviare il piano"]
    assert "Prescrizioni con scadenza" not in [c.value for c in wb["Dettagli File"][1]]


@pytest.mark.offline
def test_legacy_excel_report_of_a_legacy_record_and_of_an_empty_set():
    wb = openpyxl.load_workbook(io.BytesIO(create_styled_excel_report(
        _payload(_record(None, flat="Trasmissione collaudo || entro 60 giorni")), ["a.pdf"], module_id=MODULE)))
    assert _sheet_rows(wb[SHEET])[1][2:4] == ["Trasmissione collaudo", "entro 60 giorni"]
    empty = openpyxl.load_workbook(io.BytesIO(create_styled_excel_report(_payload(_record([])), ["a.pdf"], module_id=MODULE)))
    assert SHEET not in empty.sheetnames
