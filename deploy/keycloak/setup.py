"""Generate the local files of the Keycloak trial stack (docs/pilot-setup.md, "Trial with Keycloak").

Everything secret is made here, on the machine that runs the stack, and written to `deploy/keycloak/generated/`
(git-ignored): a self-signed TLS certificate for Keycloak, the realm (clients, users, claim mappers), the Streamlit
`secrets.toml` for the UI sign-in button, a CA bundle the containers trust, and the credentials the smoke test uses.
Nothing here is committed and nothing is a default: running it twice without `--force` keeps what exists.

    python deploy/keycloak/setup.py [--keycloak-port 8443] [--ui-port 8501] [--force]

The ports must be the ones the stack is started with (KEYCLOAK_PORT and UI_PORT, docker-compose.keycloak.yml): the
issuer of a token and the redirect URL of the UI are part of what the provider signs and checks.
"""
from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import secrets
import ssl
import sys
from pathlib import Path
from typing import Any, Dict, List

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

OUT_DIR = Path(__file__).resolve().parent / "generated"
REALM = "pilot"
API_AUDIENCE = "document-platform-api"           # AUTH_AUDIENCE
UI_CLIENT = "document-platform-ui"               # the sign-in button (authorization code flow)
SMOKE_CLIENT = "document-platform-smoke"         # public client with the password grant, for the smoke test only
INTERNAL_URL = "https://keycloak:8443"           # how the containers reach Keycloak (the service name)

# user -> (role, tenant). `other-admin` exists to show that one company cannot see another's documents.
USERS: Dict[str, tuple] = {
    "pilot-admin": ("admin", "pilot"),
    "pilot-viewer": ("viewer", "pilot"),
    "other-admin": ("admin", "other"),
}
ROLES = ("admin", "rsga", "auditor", "viewer")


def _password() -> str:
    return secrets.token_urlsafe(18)


def make_certificate(directory: Path) -> None:
    """A self-signed certificate that is its own trust anchor, valid for the names a browser, the host and the
    containers use. It is marked as a CA so that strict verifiers accept it once it is in a trust bundle."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "keycloak-trial")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=True, key_cert_sign=True,
                                     content_commitment=False, data_encipherment=False, key_agreement=False,
                                     crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName([
            x509.DNSName("localhost"), x509.DNSName("keycloak"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    (directory / "tls.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file = directory / "tls.key"
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    key_file.chmod(0o644)               # Keycloak runs as another user inside the container; the folder is git-ignored


def make_ca_bundle(directory: Path) -> None:
    """The public roots plus the trial certificate. `SSL_CERT_FILE` replaces the default roots of a process, so the
    containers (which also call the model provider over TLS) must get both."""
    try:
        import certifi
        roots = Path(certifi.where()).read_text(encoding="ascii")
    except ImportError:
        cafile = ssl.get_default_verify_paths().cafile
        if not cafile:
            sys.exit("No public CA bundle found: install certifi (pip install certifi).")
        roots = Path(cafile).read_text(encoding="ascii")
    (directory / "ca-bundle.pem").write_text(roots.rstrip("\n") + "\n" + (directory / "tls.crt").read_text(),
                                             encoding="ascii")


def _mappers() -> List[Dict[str, Any]]:
    """The claims the platform reads (ADR 0009): `aud`, `tenant_id`; roles come from `realm_access.roles`."""
    return [
        {"name": "api-audience", "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper",
         "config": {"included.custom.audience": API_AUDIENCE, "access.token.claim": "true",
                    "id.token.claim": "false", "introspection.token.claim": "true"}},
        {"name": "tenant-id", "protocol": "openid-connect", "protocolMapper": "oidc-usermodel-attribute-mapper",
         "config": {"user.attribute": "tenant_id", "claim.name": "tenant_id", "jsonType.label": "String",
                    "access.token.claim": "true", "id.token.claim": "true", "introspection.token.claim": "true",
                    "userinfo.token.claim": "true"}},
    ]


def make_realm(ui_url: str, ui_secret: str, passwords: Dict[str, str]) -> Dict[str, Any]:
    users = []
    for username, (role, tenant) in USERS.items():
        users.append({
            "username": username, "enabled": True, "emailVerified": True,
            "email": f"{username}@pilot.invalid", "firstName": username.split("-")[0].title(),
            "lastName": role.title(), "attributes": {"tenant_id": [tenant]},
            "credentials": [{"type": "password", "value": passwords[username], "temporary": False}],
            "realmRoles": [role], "requiredActions": [],
        })
    profile = {"unmanagedAttributePolicy": "ENABLED"}       # lets `tenant_id` live on the user without a profile edit
    return {
        "realm": REALM, "enabled": True, "sslRequired": "external", "registrationAllowed": False,
        "loginWithEmailAllowed": False, "accessTokenLifespan": 900,
        "roles": {"realm": [{"name": role} for role in ROLES]},
        "components": {"org.keycloak.userprofile.UserProfileProvider": [{
            "providerId": "declarative-user-profile",
            "config": {"kc.user.profile.config": [json.dumps(profile)]}}]},
        "clients": [
            {"clientId": UI_CLIENT, "name": "Document platform (web UI)", "enabled": True, "protocol": "openid-connect",
             "publicClient": False, "secret": ui_secret, "standardFlowEnabled": True,
             "directAccessGrantsEnabled": False, "serviceAccountsEnabled": False,
             "redirectUris": [f"{ui_url}/oauth2callback"], "webOrigins": [ui_url],
             "attributes": {"post.logout.redirect.uris": f"{ui_url}/*"}, "protocolMappers": _mappers()},
            {"clientId": SMOKE_CLIENT, "name": "Smoke test (password grant, trial only)", "enabled": True,
             "protocol": "openid-connect", "publicClient": True, "standardFlowEnabled": False,
             "directAccessGrantsEnabled": True, "protocolMappers": _mappers()},
        ],
        "users": users,
    }


def make_ui_secrets(ui_url: str, ui_secret: str) -> str:
    return "\n".join([
        "# Generated by deploy/keycloak/setup.py. Never commit it.",
        "[auth]",
        f'redirect_uri = "{ui_url}/oauth2callback"',
        f'cookie_secret = "{secrets.token_urlsafe(48)}"',
        f'client_id = "{UI_CLIENT}"',
        f'client_secret = "{ui_secret}"',
        f'server_metadata_url = "{INTERNAL_URL}/realms/{REALM}/.well-known/openid-configuration"',
        'expose_tokens = ["access", "id"]',
        "",
    ])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--keycloak-port", type=int, default=8443, help="host port of Keycloak (KEYCLOAK_PORT)")
    parser.add_argument("--ui-port", type=int, default=8501, help="host port of the UI (UI_PORT)")
    parser.add_argument("--force", action="store_true", help="replace what exists (new secrets, new certificate)")
    args = parser.parse_args()

    if (OUT_DIR / "realm-pilot.json").exists() and not args.force:
        sys.exit(f"{OUT_DIR} already holds a trial setup; keep it, or pass --force to replace it.")
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    keycloak_url = f"https://localhost:{args.keycloak_port}"
    ui_url = f"http://localhost:{args.ui_port}"
    passwords = {name: _password() for name in USERS}
    ui_secret = secrets.token_urlsafe(32)

    make_certificate(OUT_DIR)
    make_ca_bundle(OUT_DIR)
    (OUT_DIR / "realm-pilot.json").write_text(json.dumps(make_realm(ui_url, ui_secret, passwords), indent=2),
                                              encoding="utf-8")
    (OUT_DIR / "secrets.toml").write_text(make_ui_secrets(ui_url, ui_secret), encoding="utf-8")
    (OUT_DIR / "keycloak.env").write_text(
        f"KC_BOOTSTRAP_ADMIN_USERNAME=admin\nKC_BOOTSTRAP_ADMIN_PASSWORD={_password()}\n", encoding="utf-8")
    (OUT_DIR / "pilot.json").write_text(json.dumps({
        "keycloak_url": keycloak_url, "realm": REALM, "ui_url": ui_url, "audience": API_AUDIENCE,
        "smoke_client_id": SMOKE_CLIENT, "ca_file": str(OUT_DIR / "tls.crt"),
        "users": {name: {"password": passwords[name], "role": role, "tenant": tenant}
                  for name, (role, tenant) in USERS.items()},
    }, indent=2), encoding="utf-8")

    print(f"Written to {OUT_DIR}")
    print(f"Issuer: {keycloak_url}/realms/{REALM}   UI: {ui_url}")
    print("Start with the same ports:")
    print(f"  KEYCLOAK_PORT={args.keycloak_port} UI_PORT={args.ui_port} "
          "docker compose -f docker-compose.yml -f docker-compose.keycloak.yml up -d --build")
    print(f"Test users and passwords: {OUT_DIR / 'pilot.json'}")


if __name__ == "__main__":
    main()
