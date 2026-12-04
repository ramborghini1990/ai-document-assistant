"""Signature and claim checks for bearer tokens (ADR 0009). The only module that imports `jwt`.

Only asymmetric algorithms exist here, so a public key can never be used as a shared secret. Keys come from one source:
a PEM file read at start (`StaticKeySource`) or the identity provider's JWKS (`JwksKeySource`). Anything that cannot be
checked is refused; unavailable keys are reported as such and never let a token through.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Protocol, Sequence, Tuple
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization import load_pem_public_key

logger = logging.getLogger(__name__)

SUPPORTED_ALGORITHMS = ("RS256", "RS384", "RS512", "ES256", "ES384")
REQUIRED_CLAIMS = ("exp", "iss", "aud", "sub")
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
MAX_TOKEN_CHARS = 16 * 1024
MAX_JWKS_BYTES = 1024 * 1024
FETCH_TIMEOUT_SECONDS = 5.0
JWKS_TTL_SECONDS = 300.0                # a key the provider removed stops working within this
JWKS_COOLDOWN_SECONDS = 30.0            # unknown key ids and a failing server cannot trigger more requests than this
_CURVES = {"ES256": "secp256r1", "ES384": "secp384r1"}


class TokenRejected(Exception):
    """The token does not verify. The message never contains the token or its claims."""


class KeysUnavailable(Exception):
    """The verification keys cannot be obtained, so no token can be judged."""


class KeySource(Protocol):
    def key_for(self, header: Mapping[str, Any]) -> Any:
        """The public key for a token with this (unverified) header. Raises `TokenRejected` or `KeysUnavailable`."""


def check_algorithms(algorithms: Sequence[str]) -> Tuple[str, ...]:
    if not algorithms or any(a not in SUPPORTED_ALGORITHMS for a in algorithms):
        raise ValueError(f"token algorithms must be some of {', '.join(SUPPORTED_ALGORITHMS)}")
    return tuple(algorithms)


def _fits(key: object, algorithm: str) -> bool:
    if algorithm.startswith("RS"):
        return isinstance(key, rsa.RSAPublicKey)
    return isinstance(key, ec.EllipticCurvePublicKey) and key.curve.name == _CURVES.get(algorithm)


class StaticKeySource:
    """One public key from a PEM file, for installs whose identity provider cannot be reached over the network."""

    def __init__(self, path: Path, algorithms: Sequence[str]) -> None:
        try:
            key = load_pem_public_key(Path(path).read_bytes())
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError(f"cannot read a PEM public key from {path} ({type(exc).__name__})") from None
        wrong = [a for a in check_algorithms(algorithms) if not _fits(key, a)]
        if wrong:
            raise ValueError(f"the public key in {path} cannot verify {', '.join(wrong)}")
        self._key = key

    def key_for(self, header: Mapping[str, Any]) -> Any:
        return self._key


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None                                       # the redirect surfaces as an HTTPError


def fetch_url(url: str) -> bytes:
    """GET with a timeout, a size cap and no redirects (a redirect could leave https)."""
    opener = urllib.request.build_opener(_NoRedirects)
    with opener.open(urllib.request.Request(url, headers={"Accept": "application/json"}),
                     timeout=FETCH_TIMEOUT_SECONDS) as response:
        body: bytes = response.read(MAX_JWKS_BYTES + 1)
    if len(body) > MAX_JWKS_BYTES:
        raise OSError("the key set is too large")
    return body


def check_jwks_url(url: str) -> str:
    """`https://`, or `http://` on this machine only. No credentials in the URL."""
    try:
        parts = urlsplit(url)
        host, _ = parts.hostname, parts.port
    except ValueError:
        host = None
    if (not host or parts.username is not None or parts.password is not None
            or not (parts.scheme == "https" or (parts.scheme == "http" and host in LOOPBACK_HOSTS))):
        raise ValueError("the JWKS URL must be https:// (http:// only for localhost), without credentials")
    return url


def _parse_jwks(body: bytes) -> Dict[str, Tuple[Any, Optional[str]]]:
    """kid -> (public key, the algorithm the entry declares). Entries that are not public RSA / EC signing keys with a
    key id are left out."""
    document = json.loads(body.decode("utf-8"))
    entries = document.get("keys") if isinstance(document, dict) else None
    if not isinstance(entries, list):
        raise ValueError("not a key set")
    found: Dict[str, Tuple[Any, Optional[str]]] = {}
    for entry in entries:
        if (not isinstance(entry, dict) or entry.get("kty") not in ("RSA", "EC") or "d" in entry
                or entry.get("use", "sig") != "sig"):
            continue
        kid, declared = entry.get("kid"), entry.get("alg")
        if not isinstance(kid, str) or not kid or not (declared is None or isinstance(declared, str)):
            continue
        try:
            found[kid] = (jwt.PyJWK.from_dict(entry).key, declared)
        except (jwt.PyJWTError, ValueError, TypeError, KeyError):
            logger.warning("jwks_entry_unusable")
    if not found:
        raise ValueError("the key set holds no usable signing key")
    return found


class JwksKeySource:
    """The identity provider's key set, fetched on first use, kept for `JWKS_TTL_SECONDS`, and fetched again early only
    for an unknown key id (rotation). Expired keys are never used while the provider is down."""

    def __init__(self, url: str, *, fetch: Callable[[str], bytes] = fetch_url,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._url = check_jwks_url(url)
        self._fetch = fetch
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: Dict[str, Tuple[Any, Optional[str]]] = {}
        self._loaded_at: Optional[float] = None
        self._tried_at: Optional[float] = None

    def key_for(self, header: Mapping[str, Any]) -> Any:
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise TokenRejected("the token names no key id")
        with self._lock:
            now = self._clock()
            fresh = self._loaded_at is not None and now - self._loaded_at < JWKS_TTL_SECONDS
            cooling = self._tried_at is not None and now - self._tried_at < JWKS_COOLDOWN_SECONDS
            if (not fresh or kid not in self._keys) and not cooling:
                self._load(now)
                fresh = True
            if not fresh:
                raise KeysUnavailable("the verification keys could not be fetched")
            if kid not in self._keys:
                raise TokenRejected("unknown key id")
            key, declared = self._keys[kid]
        if declared is not None and declared != header.get("alg"):
            raise TokenRejected("the key is not meant for this algorithm")
        return key

    def _load(self, now: float) -> None:
        self._tried_at = now
        try:
            keys = _parse_jwks(self._fetch(self._url))
        except Exception as exc:  # noqa: BLE001 - network, TLS, HTTP or content: all mean "no keys"
            logger.warning("jwks_fetch_failed error=%s", type(exc).__name__)
            raise KeysUnavailable("the verification keys could not be fetched") from None
        self._keys, self._loaded_at = keys, now


class TokenVerifier:
    def __init__(self, keys: KeySource, *, issuer: str, audience: str, algorithms: Sequence[str],
                 leeway_seconds: int) -> None:
        if not issuer or not audience:
            raise ValueError("issuer and audience are required")
        self._keys = keys
        self._issuer = issuer
        self._audience = audience
        self._algorithms = check_algorithms(algorithms)
        self._leeway = leeway_seconds

    def verify(self, token: str) -> Mapping[str, Any]:
        """The claims of a token whose signature, algorithm, issuer, audience and validity window all check out."""
        if not token or len(token) > MAX_TOKEN_CHARS:
            raise TokenRejected("not a token")
        try:
            header = jwt.get_unverified_header(token)
            algorithm = header.get("alg")
            if algorithm not in self._algorithms:
                raise TokenRejected("algorithm not allowed")
            claims: Dict[str, Any] = jwt.decode(
                token, self._keys.key_for(header), algorithms=[algorithm], audience=self._audience,
                issuer=self._issuer, leeway=self._leeway, options={"require": list(REQUIRED_CLAIMS)})
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError) as exc:
            raise TokenRejected(type(exc).__name__) from None
        return claims
