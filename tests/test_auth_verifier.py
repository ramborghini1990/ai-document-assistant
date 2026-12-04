"""Bearer token verification (`app/auth`, ADR 0009). Offline: static keys, or a JWKS behind a fake fetcher and clock."""
import base64
import hashlib
import hmac
import json
import time

import pytest

from app.auth.verifier import (JwksKeySource, KeysUnavailable, StaticKeySource, TokenRejected, TokenVerifier,
                               fetch_url)
from auth_support import (AUDIENCE, ISSUER, claims, ec_key, jwk, jwks, private_pem, public_pem, rsa_key, token,
                          write_public_key)

URL = "https://idp.example.test/certs"


class Fetcher:
    """Serves the current `body`; an exception instance is raised instead."""

    def __init__(self, body):
        self.body = body
        self.calls = 0

    def __call__(self, url):
        assert url == URL
        self.calls += 1
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def verifier(source, algorithms=("RS256",), leeway=0):
    return TokenVerifier(source, issuer=ISSUER, audience=AUDIENCE, algorithms=algorithms, leeway_seconds=leeway)


@pytest.fixture
def static(tmp_path):
    return verifier(StaticKeySource(write_public_key(tmp_path), ("RS256",)))


def remote(fetcher, clock=None):
    return verifier(JwksKeySource(URL, fetch=fetcher, clock=clock or Clock()))


@pytest.mark.offline
def test_valid_token_returns_its_claims(static):
    found = static.verify(token(sub="ana", tenant_id="acme", role="rsga"))
    assert (found["sub"], found["tenant_id"], found["role"]) == ("ana", "acme", "rsga")


@pytest.mark.offline
def test_an_audience_list_containing_ours_is_accepted(static):
    assert static.verify(token(aud=["other", AUDIENCE]))["sub"] == "ana"


@pytest.mark.offline
@pytest.mark.parametrize("changes", [{"exp": int(time.time()) - 120}, {"nbf": int(time.time()) + 600}])
def test_expired_or_not_yet_valid_token_is_rejected(static, changes):
    with pytest.raises(TokenRejected):
        static.verify(token(**changes))


@pytest.mark.offline
def test_the_leeway_covers_only_a_small_clock_difference(tmp_path):
    lenient = verifier(StaticKeySource(write_public_key(tmp_path), ("RS256",)), leeway=60)
    assert lenient.verify(token(exp=int(time.time()) - 20))
    with pytest.raises(TokenRejected):
        lenient.verify(token(exp=int(time.time()) - 120))


@pytest.mark.offline
@pytest.mark.parametrize("missing", ["exp", "iss", "aud", "sub"])
def test_missing_exp_iss_aud_or_sub_is_rejected(static, missing):
    with pytest.raises(TokenRejected):
        static.verify(token(**{missing: ...}))


@pytest.mark.offline
@pytest.mark.parametrize("changes", [{"iss": "https://evil.example.test"}, {"iss": ISSUER + "/"},
                                     {"aud": "another-service"}, {"sub": 5}])
def test_wrong_issuer_audience_or_subject_type_is_rejected(static, changes):
    with pytest.raises(TokenRejected):
        static.verify(token(**changes))


@pytest.mark.offline
def test_a_token_signed_with_another_key_is_rejected(static):
    with pytest.raises(TokenRejected):
        static.verify(token(key=rsa_key("intruder")))


@pytest.mark.offline
@pytest.mark.parametrize("value", ["", "abc", "a.b.c", "a" * 20000, "Bearer x"])
def test_garbage_is_rejected(static, value):
    with pytest.raises(TokenRejected):
        static.verify(value)


def _segment(data):
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


@pytest.mark.offline
def test_alg_none_and_hmac_signed_with_the_public_key_are_rejected(static):
    unsigned = f"{_segment({'alg': 'none', 'typ': 'JWT'})}.{_segment(claims())}."
    signing = f"{_segment({'alg': 'HS256', 'typ': 'JWT'})}.{_segment(claims())}"
    mac = hmac.new(public_pem(), signing.encode(), hashlib.sha256).digest()
    forged = f"{signing}.{base64.urlsafe_b64encode(mac).rstrip(b'=').decode()}"
    for value in (unsigned, forged):
        with pytest.raises(TokenRejected):
            static.verify(value)


@pytest.mark.offline
def test_an_algorithm_outside_the_configured_list_is_rejected(static):
    with pytest.raises(TokenRejected):
        static.verify(token(algorithm="RS512"))


@pytest.mark.offline
@pytest.mark.parametrize("algorithms", [(), ("HS256",), ("none",), ("RS256", "HS512")])
def test_a_verifier_cannot_be_built_with_symmetric_or_no_algorithms(tmp_path, algorithms):
    source = StaticKeySource(write_public_key(tmp_path), ("RS256",))
    with pytest.raises(ValueError):
        verifier(source, algorithms=algorithms)


@pytest.mark.offline
def test_an_elliptic_curve_key_verifies_es256(tmp_path):
    source = StaticKeySource(write_public_key(tmp_path, ec_key()), ("ES256",))
    assert verifier(source, ("ES256",)).verify(token(key=ec_key(), algorithm="ES256"))["sub"] == "ana"


@pytest.mark.offline
@pytest.mark.parametrize("content,algorithms", [
    (b"not a key", ("RS256",)), (b"", ("RS256",)), ("private", ("RS256",)), ("rsa", ("ES256",)), ("ec", ("RS256",)),
    ("ec", ("ES384",))])
def test_a_wrong_static_key_file_stops_the_start(tmp_path, content, algorithms):
    path = tmp_path / "key.pem"
    named = {"private": private_pem(), "rsa": public_pem(), "ec": public_pem(ec_key())}
    path.write_bytes(named[content] if isinstance(content, str) else content)
    with pytest.raises(ValueError):
        StaticKeySource(path, algorithms)


@pytest.mark.offline
def test_a_missing_static_key_file_stops_the_start(tmp_path):
    with pytest.raises(ValueError):
        StaticKeySource(tmp_path / "absent.pem", ("RS256",))


@pytest.mark.offline
def test_jwks_key_is_selected_by_kid_and_cached():
    fetcher = Fetcher(jwks(jwk("k1"), jwk("k2", rsa_key("second"))))
    subject = remote(fetcher)
    assert subject.verify(token(kid="k1"))["sub"] == "ana"
    assert subject.verify(token(key=rsa_key("second"), kid="k2"))["sub"] == "ana"
    assert fetcher.calls == 1


@pytest.mark.offline
def test_a_token_without_kid_is_rejected_with_jwks():
    with pytest.raises(TokenRejected):
        remote(Fetcher(jwks(jwk("k1")))).verify(token())


@pytest.mark.offline
def test_unknown_kid_refetches_once_within_the_cooldown():
    fetcher, clock = Fetcher(jwks(jwk("k1"))), Clock()
    subject = remote(fetcher, clock)
    subject.verify(token(kid="k1"))
    rotated = token(key=rsa_key("second"), kid="k2")
    for _ in range(3):
        with pytest.raises(TokenRejected):
            subject.verify(rotated)
    assert fetcher.calls == 1                                # inside the cooldown of the first fetch
    fetcher.body = jwks(jwk("k1"), jwk("k2", rsa_key("second")))
    clock.now += 31
    assert subject.verify(rotated)["sub"] == "ana" and fetcher.calls == 2


@pytest.mark.offline
@pytest.mark.parametrize("body", [
    OSError("unreachable"), b"<html>", b"[]", b"{}", b'{"keys": []}', b'{"keys": "no"}',
    jwks({"kty": "oct", "kid": "k1", "k": "c2VjcmV0"})])
def test_jwks_failure_or_garbage_raises_unavailable(body):
    with pytest.raises(KeysUnavailable):
        remote(Fetcher(body)).verify(token(kid="k1"))


@pytest.mark.offline
def test_a_failed_fetch_is_not_repeated_on_every_request():
    fetcher, clock = Fetcher(OSError("down")), Clock()
    subject = remote(fetcher, clock)
    for _ in range(3):
        with pytest.raises(KeysUnavailable):
            subject.verify(token(kid="k1"))
    assert fetcher.calls == 1
    fetcher.body = jwks(jwk("k1"))
    clock.now += 31
    assert subject.verify(token(kid="k1"))["sub"] == "ana"


@pytest.mark.offline
def test_expired_cached_keys_are_not_used_while_the_server_is_down():
    fetcher, clock = Fetcher(jwks(jwk("k1"))), Clock()
    subject = remote(fetcher, clock)
    subject.verify(token(kid="k1"))
    fetcher.body = OSError("down")
    clock.now += 301
    with pytest.raises(KeysUnavailable):
        subject.verify(token(kid="k1"))


@pytest.mark.offline
def test_a_key_dropped_by_the_server_stops_working_after_the_cache_expires():
    fetcher, clock = Fetcher(jwks(jwk("k1"))), Clock()
    subject = remote(fetcher, clock)
    subject.verify(token(kid="k1"))
    fetcher.body = jwks(jwk("k9", rsa_key("second")))
    clock.now += 301
    with pytest.raises(TokenRejected):
        subject.verify(token(kid="k1"))


@pytest.mark.offline
@pytest.mark.parametrize("entry", [
    {"use": "enc"}, {"alg": "RS512"}, {"d": "AQAB"}])
def test_a_jwks_entry_that_is_not_a_matching_public_signing_key_is_not_used(entry):
    fetcher = Fetcher(jwks(jwk("k1", **entry), jwk("other", rsa_key("second"))))
    with pytest.raises(TokenRejected):
        remote(fetcher).verify(token(kid="k1"))


@pytest.mark.offline
@pytest.mark.parametrize("url", ["http://idp.example.test/certs", "ftp://idp.example.test/certs", "file:///etc/keys",
                                 "https://user:pw@idp.example.test/certs", "idp.example.test/certs", "https://"])
def test_non_https_jwks_url_is_refused_except_loopback(url):
    with pytest.raises(ValueError):
        JwksKeySource(url, fetch=Fetcher(b""))


@pytest.mark.offline
@pytest.mark.parametrize("url", ["https://idp.example.test/certs", "http://localhost:8080/certs",
                                 "http://127.0.0.1/certs", "http://[::1]:8080/certs"])
def test_https_and_loopback_jwks_urls_are_accepted(url):
    JwksKeySource(url, fetch=Fetcher(b""))                  # building fetches nothing


@pytest.mark.offline
def test_the_default_fetcher_does_not_follow_redirects(monkeypatch):
    """A redirect could leave https; the real opener is exercised on a local server."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/elsewhere")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        with pytest.raises(OSError, match="302"):
            fetch_url(f"http://127.0.0.1:{server.server_port}/certs")
    finally:
        server.shutdown()
        server.server_close()
