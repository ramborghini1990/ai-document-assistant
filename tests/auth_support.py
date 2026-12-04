"""Keys and tokens for the authentication tests (ADR 0009). Keys are generated when the tests run, never stored in the
repository. Everything is offline."""
import functools
import json
import time
from pathlib import Path
from typing import Any, Dict, Optional

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

ISSUER = "https://idp.example.test/realms/platform"
AUDIENCE = "document-platform"


@functools.lru_cache(maxsize=None)
def rsa_key(name: str = "main") -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@functools.lru_cache(maxsize=None)
def ec_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def public_pem(key: Any = None) -> bytes:
    return (key or rsa_key()).public_key().public_bytes(serialization.Encoding.PEM,
                                                        serialization.PublicFormat.SubjectPublicKeyInfo)


def private_pem(key: Any = None) -> bytes:
    return (key or rsa_key()).private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption())


def write_public_key(folder: Path, key: Any = None) -> Path:
    path = folder / "auth_public.pem"
    path.write_bytes(public_pem(key))
    return path


def claims(**changes: Any) -> Dict[str, Any]:
    """A valid claim set; a value of `...` removes that claim."""
    now = int(time.time())
    base: Dict[str, Any] = {"iss": ISSUER, "aud": AUDIENCE, "sub": "ana", "tenant_id": "default", "role": "admin",
                            "iat": now, "exp": now + 600}
    base.update(changes)
    return {k: v for k, v in base.items() if v is not ...}


def token(key: Any = None, algorithm: str = "RS256", kid: Optional[str] = None, **changes: Any) -> str:
    headers = None if kid is None else {"kid": kid}
    return jwt.encode(claims(**changes), key or rsa_key(), algorithm=algorithm, headers=headers)


def bearer(**changes: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token(**changes)}"}


def jwk(kid: str, key: Any = None, **extra: Any) -> Dict[str, Any]:
    data: Dict[str, Any] = jwt.algorithms.RSAAlgorithm.to_jwk((key or rsa_key()).public_key(), as_dict=True)
    data.update({"kid": kid, "use": "sig", "alg": "RS256", **extra})
    return data


def jwks(*keys: Dict[str, Any]) -> bytes:
    return json.dumps({"keys": list(keys)}).encode("utf-8")
