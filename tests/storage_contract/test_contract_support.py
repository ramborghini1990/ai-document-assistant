"""The safety rules of the opt-in PostgreSQL leg (no server needed)."""
import pytest

from contract_support import refusal_reason, with_credentials, with_search_path

LIVE = "postgresql://app:s3cret@db.internal:5432/prod"


@pytest.mark.offline
@pytest.mark.parametrize("test_url", [LIVE, "postgresql://other:pw@db.internal:5432/prod",
                                      "postgresql://app@db.internal/prod?sslmode=require"])
def test_the_leg_refuses_the_database_of_database_url(test_url):
    reason = refusal_reason(test_url, LIVE)
    assert reason and "same database" in reason and "s3cret" not in reason


@pytest.mark.offline
def test_a_separate_database_is_accepted():
    assert refusal_reason("postgresql://t:t@127.0.0.1:55432/contract", LIVE) is None
    assert refusal_reason("postgresql://t:t@127.0.0.1:55432/contract", None) is None


@pytest.mark.offline
@pytest.mark.parametrize("url", ["sqlite:///x.db", "postgresql://h/db?options=-csearch_path%3Dpublic"])
def test_unsupported_test_urls_are_refused(url):
    assert refusal_reason(url, None)


@pytest.mark.offline
def test_the_schema_is_selected_through_the_url_options():
    assert with_search_path("postgresql://h/db", "s1") == "postgresql://h/db?options=-csearch_path%3Ds1"
    assert with_search_path("postgresql://h/db?sslmode=disable", "s1").endswith(
        "?sslmode=disable&options=-csearch_path%3Ds1")


@pytest.mark.offline
def test_the_search_path_includes_the_extension_schema():
    """The throw-away schema stays first (tables are created there); the pgvector type must still be visible."""
    assert with_search_path("postgresql://h/db", "s1", "ext") == "postgresql://h/db?options=-csearch_path%3Ds1%2Cext"


@pytest.mark.offline
@pytest.mark.parametrize("url", ["postgresql://admin:s3cret@db.internal:5433/contract?sslmode=disable",
                                 "postgresql://db.internal:5433/contract?user=admin&sslmode=disable&password=s3cret"])
def test_the_restricted_url_replaces_the_credentials_and_keeps_the_target(url):
    """The live legs connect as a throw-away role: nothing of the administrator's credentials may survive."""
    assert with_credentials(url, "role_x", "p@ss/word") == (
        "postgresql://role_x:p%40ss%2Fword@db.internal:5433/contract?sslmode=disable")
