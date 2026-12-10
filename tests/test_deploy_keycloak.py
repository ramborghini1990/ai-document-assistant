"""The trial identity provider (docker-compose.keycloak.yml, deploy/keycloak/setup.py; docs/pilot-setup.md), checked by
reading and running its files: no Docker, no network. That Keycloak really issues tokens the API accepts is the e2e smoke
test (`tests/e2e`, `-m e2e`), which is not part of this suite."""
import importlib.util
import json
import ssl
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from cryptography import x509

from app.domain.auth import Role

ROOT = Path(__file__).resolve().parent.parent
OVERRIDE = ROOT / "docker-compose.keycloak.yml"


@pytest.fixture(scope="module")
def override():
    return yaml.safe_load(OVERRIDE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def setup_module_():
    spec = importlib.util.spec_from_file_location("keycloak_setup", ROOT / "deploy" / "keycloak" / "setup.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["keycloak_setup"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def generated(setup_module_, tmp_path, monkeypatch):
    """What `setup.py` writes, in a scratch folder, with the ports of the trial."""
    monkeypatch.setattr(setup_module_, "OUT_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["setup.py", "--keycloak-port", "18443", "--ui-port", "18501"])
    setup_module_.main()
    return tmp_path


@pytest.mark.offline
def test_the_override_adds_only_keycloak_and_touches_the_auth_services(override):
    assert set(override["services"]) == {"keycloak", "api", "ui"}


@pytest.mark.offline
def test_keycloak_is_pinned_published_on_localhost_and_holds_no_literal_secret(override):
    keycloak = override["services"]["keycloak"]
    image = keycloak["image"]
    assert ":" in image and not image.endswith(":latest")
    assert any(str(p).startswith("${BIND_ADDRESS:-127.0.0.1}:") for p in keycloak["ports"])
    assert "KC_BOOTSTRAP_ADMIN_PASSWORD" not in json.dumps(keycloak["environment"])   # it comes from a generated file
    assert keycloak["environment"]["KC_HTTP_ENABLED"] == "false"                       # TLS only


@pytest.mark.offline
def test_api_and_ui_verify_tokens_of_the_trial_provider_over_a_trusted_https_address(override):
    api, ui = override["services"]["api"]["environment"], override["services"]["ui"]["environment"]
    assert api == ui
    assert api["AUTH_MODE"] == "jwt"
    assert api["AUTH_JWKS_URL"].startswith("https://keycloak:")
    assert api["AUTH_ISSUER"].startswith("https://localhost:")        # `iss` is the address of the browser
    assert api["SSL_CERT_FILE"] == "/etc/platform/ca-bundle.pem"
    assert "AUTH_PUBLIC_KEY_FILE" not in api and "AUTH_STATIC_TENANT_ID" not in api    # exactly one key source and tenant source
    assert any("secrets.toml" in str(v) for v in override["services"]["ui"]["volumes"])


@pytest.mark.offline
def test_the_generated_folder_is_git_ignored():
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "deploy/keycloak/generated/" in ignored


@pytest.mark.offline
def test_the_realm_grants_the_platforms_roles_and_the_claims_the_api_reads(generated):
    realm = json.loads((generated / "realm-pilot.json").read_text(encoding="utf-8"))
    assert {r["name"] for r in realm["roles"]["realm"]} == {role.value for role in Role}
    for client in realm["clients"]:
        mappers = {m["protocolMapper"]: m["config"] for m in client["protocolMappers"]}
        assert mappers["oidc-audience-mapper"]["included.custom.audience"] == "document-platform-api"
        assert mappers["oidc-usermodel-attribute-mapper"]["claim.name"] == "tenant_id"
        assert mappers["oidc-usermodel-attribute-mapper"]["access.token.claim"] == "true"
    ui = next(c for c in realm["clients"] if c["clientId"] == "document-platform-ui")
    assert ui["redirectUris"] == ["http://localhost:18501/oauth2callback"]
    assert ui["publicClient"] is False and ui["directAccessGrantsEnabled"] is False
    tenants = {u["attributes"]["tenant_id"][0] for u in realm["users"]}
    assert len(tenants) >= 2                                           # one company must be unable to see another
    for user in realm["users"]:
        assert set(user["realmRoles"]) <= {role.value for role in Role}
        assert user["credentials"][0]["temporary"] is False


@pytest.mark.offline
def test_no_secret_is_a_default_and_each_run_makes_new_ones(setup_module_, generated, tmp_path_factory, monkeypatch):
    first = json.loads((generated / "pilot.json").read_text(encoding="utf-8"))
    passwords = [u["password"] for u in first["users"].values()]
    assert len(set(passwords)) == len(passwords) and all(len(p) >= 20 for p in passwords)
    other = tmp_path_factory.mktemp("second")
    monkeypatch.setattr(setup_module_, "OUT_DIR", other)
    setup_module_.main()
    second = json.loads((other / "pilot.json").read_text(encoding="utf-8"))
    assert {u["password"] for u in second["users"].values()}.isdisjoint(passwords)


@pytest.mark.offline
def test_a_second_run_keeps_what_exists_unless_forced(setup_module_, generated):
    before = (generated / "realm-pilot.json").read_text(encoding="utf-8")
    with pytest.raises(SystemExit):
        setup_module_.main()
    assert (generated / "realm-pilot.json").read_text(encoding="utf-8") == before


@pytest.mark.offline
def test_the_ui_secrets_file_is_valid_toml_for_streamlit_oidc(generated):
    auth = tomllib.loads((generated / "secrets.toml").read_text(encoding="utf-8"))["auth"]
    assert auth["redirect_uri"] == "http://localhost:18501/oauth2callback"
    assert auth["server_metadata_url"].startswith("https://keycloak:") and auth["server_metadata_url"].endswith(
        "/realms/pilot/.well-known/openid-configuration")
    assert auth["expose_tokens"] == ["access", "id"]
    assert len(auth["cookie_secret"]) >= 32 and len(auth["client_secret"]) >= 32


@pytest.mark.offline
def test_the_certificate_names_every_address_in_use_and_the_bundle_keeps_the_public_roots(generated):
    cert = x509.load_pem_x509_certificate((generated / "tls.crt").read_bytes())
    names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert {"localhost", "keycloak"} <= set(names.get_values_for_type(x509.DNSName))
    assert cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca        # its own trust anchor
    bundle = (generated / "ca-bundle.pem").read_text(encoding="ascii")
    assert bundle.count("BEGIN CERTIFICATE") > 50                                       # public roots, not only ours
    assert (generated / "tls.crt").read_text(encoding="ascii").strip() in bundle
    context = ssl.create_default_context(cafile=str(generated / "ca-bundle.pem"))       # the bundle loads
    assert context.verify_mode == ssl.CERT_REQUIRED
