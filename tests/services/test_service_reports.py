"""Report service: Excel and Word are built from the persisted records of the workspace, one snapshot per request."""
import io
from datetime import datetime

import openpyxl
import pytest

from app.services import profile
from app.services.catalog import module
from app.services.extraction import run_manual_extraction
from app.services.reports import build_module_exports, build_platform_report
from app.services.review import review_grid, save_review_grid
from svc_support import MODULE, ROUTE, SCHEMA


def _xlsx_text(data: bytes) -> str:
    wb = openpyxl.load_workbook(io.BytesIO(data))
    return "\n".join(str(c.value) for ws in wb for row in ws.iter_rows() for c in row if c.value is not None)


@pytest.fixture
def two(ctx, upload):
    a, b = upload("a.pdf", "alfa"), upload("b.pdf", "beta")
    run_manual_extraction(ctx, [a.document_id, b.document_id], MODULE, SCHEMA)
    return a, b


@pytest.mark.offline
def test_platform_report_is_one_snapshot_with_the_injected_timestamp(ctx, two):
    a, b = two
    bundle = build_platform_report(ctx, [a.document_id, b.document_id], {a.document_id: ROUTE, b.document_id: ROUTE},
                                   MODULE, {})
    assert bundle.generated_at == datetime(2026, 12, 2, 10, 30, 0)
    assert bundle.xlsx[:2] == b"PK" and bundle.docx[:2] == b"PK"
    assert bundle.docx_prefix == module(MODULE).report.get("filename_prefix", "REPORT")
    text = _xlsx_text(bundle.xlsx)
    assert "a.pdf" in text and "b.pdf" in text


@pytest.mark.offline
def test_reports_include_only_the_workspace_documents(ctx, two):
    a, b = two
    bundle = build_platform_report(ctx, [a.document_id], {a.document_id: ROUTE}, MODULE, {})
    text = _xlsx_text(bundle.xlsx)
    assert "a.pdf" in text and "b.pdf" not in text


@pytest.mark.offline
def test_reports_use_the_persisted_reviewed_records(ctx, two):
    a, b = two
    ids = [a.document_id, b.document_id]
    df = review_grid(ctx, ids, MODULE, SCHEMA)
    df.loc[0, "nominativo_dipendente"] = "Giulia Verdi"
    save_review_grid(ctx, ids, MODULE, SCHEMA, df)
    exports = build_module_exports(ctx, ids, MODULE, {})
    assert "Giulia Verdi" in _xlsx_text(exports.xlsx) and exports.prefix == module(MODULE).report.get("filename_prefix", "REPORT")
    assert "Giulia Verdi" in _xlsx_text(build_platform_report(ctx, ids, {}, MODULE, {}).xlsx)


@pytest.mark.offline
def test_word_report_targets_the_module_that_holds_records(ctx, two):
    a, b = two
    bundle = build_platform_report(ctx, [a.document_id, b.document_id], {}, "energy_utility", {})
    assert bundle.docx_prefix == module(MODULE).report.get("filename_prefix", "REPORT")      # preferred one is empty


@pytest.mark.offline
def test_an_empty_workspace_still_builds_well_formed_reports(ctx):
    bundle = build_platform_report(ctx, [], {}, MODULE, {})
    assert bundle.xlsx[:2] == b"PK" and bundle.docx[:2] == b"PK"
    assert bundle.docx_prefix == module(MODULE).report.get("filename_prefix", "REPORT")


@pytest.mark.offline
def test_selected_fields_limit_the_module_export(ctx, two):
    a, b = two
    ids = [a.document_id, b.document_id]
    from app.services.catalog import module as get_module
    labels = get_module(MODULE).schemas[SCHEMA].all_labels()
    exports = build_module_exports(ctx, ids, MODULE, {SCHEMA: ["nominativo_dipendente"]})
    text = _xlsx_text(exports.xlsx)
    assert labels["nominativo_dipendente"] in text and labels["corso_descrizione"] not in text


@pytest.mark.offline
def test_company_profile_is_read_from_the_database(ctx, two):
    a, b = two
    profile.save_profile(ctx, "Azienda di Prova S.r.l.")
    text = _xlsx_text(build_platform_report(ctx, [a.document_id], {}, MODULE, {}).xlsx)
    assert "Azienda di Prova S.r.l." in text


@pytest.mark.offline
def test_a_report_embeds_only_the_callers_profile(ctx, other_tenant, two):
    a, _ = two
    profile.save_profile(ctx, "Azienda di casa")
    profile.save_profile(other_tenant, "Azienda estranea")
    text = _xlsx_text(build_platform_report(ctx, [a.document_id], {}, MODULE, {}).xlsx)
    assert "Azienda di casa" in text and "Azienda estranea" not in text
