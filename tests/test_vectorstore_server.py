"""Which Chroma the application talks to (ADR 0006): the local persistent client by default, a server when
`CHROMA_SERVER_URL` is set. No client is really built: the two constructors are recording doubles."""
import pytest

from app.config import get_chroma_server, is_chroma_server_set
from app.rag import vectorstore


@pytest.fixture
def clients(monkeypatch, tmp_path):
    made = []
    monkeypatch.setattr(vectorstore, "CHROMA_DATA_PATH", str(tmp_path / "chroma"))
    monkeypatch.setattr(vectorstore.chromadb, "PersistentClient", lambda **kw: made.append(("local", kw)) or "local")
    monkeypatch.setattr(vectorstore.chromadb, "HttpClient", lambda **kw: made.append(("server", kw)) or "server")
    return made


@pytest.mark.offline
def test_an_unset_chroma_url_uses_the_local_client(clients, tmp_path):
    assert get_chroma_server() is None
    assert vectorstore.get_chroma_client() == "local"
    assert clients == [("local", {"path": str(tmp_path / "chroma")})]


@pytest.mark.offline
@pytest.mark.parametrize("url,host,port,ssl", [
    ("http://chroma:8000", "chroma", 8000, False),
    ("http://127.0.0.1:9000/", "127.0.0.1", 9000, False),
    ("https://vectors.azienda.local:443", "vectors.azienda.local", 443, True),
])
def test_a_server_url_uses_the_http_client(clients, monkeypatch, tmp_path, url, host, port, ssl):
    monkeypatch.setenv("CHROMA_SERVER_URL", url)
    assert vectorstore.get_chroma_client() == "server"
    assert clients == [("server", {"host": host, "port": port, "ssl": ssl})]
    assert not (tmp_path / "chroma").exists()                          # no local directory is created in server mode


@pytest.mark.offline
@pytest.mark.parametrize("url", ["", "   ", "chroma:8000", "tcp://chroma:8000", "http://:8000", "http://chroma",
                                 "http://chroma:porta", "http://chroma:70000", "http://utente:s3cret@chroma:8000",
                                 "http://chroma:8000/api/v2", "http://chroma:8000?token=s3cret"])
def test_a_blank_or_unsupported_chroma_url_raises_and_never_uses_local_disk(clients, monkeypatch, url):
    monkeypatch.setenv("CHROMA_SERVER_URL", url)
    with pytest.raises(ValueError, match="CHROMA_SERVER_URL") as caught:
        vectorstore.get_chroma_client()
    assert clients == [] and "s3cret" not in str(caught.value)


@pytest.mark.offline
def test_an_unreachable_server_is_an_error_and_never_falls_back_to_local_disk(clients, monkeypatch):
    def refuse(**kw):
        raise ConnectionError("down")

    monkeypatch.setenv("CHROMA_SERVER_URL", "http://chroma:8000")
    monkeypatch.setattr(vectorstore.chromadb, "HttpClient", refuse)
    with pytest.raises(ConnectionError):
        vectorstore.get_or_create_collection()
    assert clients == []


@pytest.mark.offline
@pytest.mark.parametrize("value,expected", [(None, False), ("", True), ("non-valido", True),
                                            ("http://chroma:8000", True)])
def test_whether_the_server_variable_is_set_never_depends_on_its_value(monkeypatch, value, expected):
    """For the "ignored" warning of PostgreSQL installs (ADR 0008): a malformed value must not stop them."""
    if value is not None:
        monkeypatch.setenv("CHROMA_SERVER_URL", value)
    assert is_chroma_server_set() is expected
