import uuid

import pytest
from app.database.database import (
    get_db_connection,
    create_user,
    create_document,
    create_conversation,
    save_message,
    get_conversation_history,
    get_company_profile,
    update_company_profile
)


@pytest.mark.offline
def test_database_lifecycle():
    user_id = create_user()
    assert user_id

    doc_id = create_document(user_id=user_id, filename="doc.pdf")
    assert doc_id

    conv_id = create_conversation(user_id=user_id, document_id=doc_id)
    assert conv_id

    save_message(conv_id, "user", "Hello")
    save_message(conv_id, "assistant", "World")

    history = get_conversation_history(conv_id)
    assert len(history) == 2
    assert history[0]["role"] == "user"
    assert history[0]["content"] == "Hello"
    assert "id" in history[0]


def _document_rows():
    conn = get_db_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT id, filename FROM documents ORDER BY filename, id")]
    finally:
        conn.close()


@pytest.mark.offline
def test_create_document_default_id_is_a_fresh_uuid_per_upload():
    user_id = create_user()
    first = create_document(user_id, "fattura.pdf")
    second = create_document(user_id, "fattura.pdf")             # same file name: still a distinct identity
    assert first != second and str(uuid.UUID(first)) == first and str(uuid.UUID(second)) == second
    assert sorted(r["id"] for r in _document_rows()) == sorted([first, second])


@pytest.mark.offline
def test_create_document_accepts_the_id_generated_for_the_vector_index():
    user_id = create_user()
    doc_id = str(uuid.uuid4())
    assert create_document(user_id, "fattura.pdf", document_id=doc_id) == doc_id
    assert _document_rows() == [{"id": doc_id, "filename": "fattura.pdf"}]


@pytest.mark.offline
@pytest.mark.parametrize("bad", ["", "  "])
def test_create_document_rejects_a_blank_id(bad):
    with pytest.raises(ValueError, match="document_id"):
        create_document(create_user(), "fattura.pdf", document_id=bad)
    assert _document_rows() == []


@pytest.mark.offline
def test_company_profile():
    prof = get_company_profile()
    assert "company_name" in prof

    update_company_profile(company_name="ACME Corp", vat_number="IT12345678901")
    updated = get_company_profile()
    assert updated["company_name"] == "ACME Corp"
    assert updated["vat_number"] == "IT12345678901"