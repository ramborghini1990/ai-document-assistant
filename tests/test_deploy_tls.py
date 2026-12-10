"""The optional TLS overlay (`docker-compose.tls.yml`, `deploy/proxy/Caddyfile`; ADR 0019), checked by reading its files: no Docker
and no network. That the proxy really terminates TLS and forwards the client address is a manual check
(`docs/pilot-setup.md`), as for the rest of the stack."""
import copy
import ipaddress
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CADDYFILE = "deploy/proxy/Caddyfile"
LIST_KEYS = ("ports", "volumes", "env_file")          # lists that Compose concatenates when files are merged


def _text(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _defaults(value: str) -> str:
    """`${NAME:-default}` as Compose reads it when `NAME` is unset."""
    return re.sub(r"\$\{[A-Z0-9_]+:-([^}]*)\}", r"\1", value)


def merge(base: dict, override: dict) -> dict:
    """What `docker compose -f a -f b config` does, as far as these files need: mappings merge, ports / volumes / env_file
    are concatenated, anything else is replaced."""
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = merge(merged[key], value)
        elif key in merged and key in LIST_KEYS and isinstance(merged[key], list) and isinstance(value, list):
            merged[key] = merged[key] + copy.deepcopy(value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


@pytest.fixture(scope="module")
def main_file():
    return yaml.safe_load(_text("docker-compose.yml"))


@pytest.fixture(scope="module")
def overlay():
    return yaml.safe_load(_text("docker-compose.tls.yml"))


@pytest.fixture(scope="module")
def keycloak():
    return yaml.safe_load(_text("docker-compose.keycloak.yml"))


@pytest.fixture(scope="module")
def proxy(overlay):
    return overlay["services"]["proxy"]


# ----------------------------------------------------------------------------- the overlay
@pytest.mark.offline
def test_the_overlay_adds_only_the_proxy_and_the_api_command(overlay):
    assert set(overlay["services"]) == {"proxy", "api"}
    assert set(overlay["services"]["api"]) == {"command"}                  # no port, no environment, no secret


@pytest.mark.offline
def test_the_proxy_is_published_on_its_own_address_that_defaults_to_loopback(proxy):
    assert proxy["ports"] == ["${PROXY_BIND_ADDRESS:-127.0.0.1}:${PROXY_HTTPS_PORT:-443}:443",
                              "${PROXY_BIND_ADDRESS:-127.0.0.1}:${PROXY_HTTP_PORT:-80}:80"]       # `:-`: blank stays on loopback
    assert "BIND_ADDRESS}" not in " ".join(proxy["ports"]).replace("PROXY_BIND_ADDRESS", "")      # not tied to the plain ports


@pytest.mark.offline
def test_exposing_the_proxy_does_not_expose_the_plain_ports(main_file, overlay, keycloak):
    stack = merge(merge(main_file, overlay), keycloak)
    for name, service in stack["services"].items():
        for port in service.get("ports", []):
            assert port.startswith(("${BIND_ADDRESS:-127.0.0.1}:", "${PROXY_BIND_ADDRESS:-127.0.0.1}:")), (name, port)
    plain = [p for n in ("ui", "api") for p in stack["services"][n]["ports"]]
    assert all(p.startswith("${BIND_ADDRESS:-127.0.0.1}:") for p in plain)        # the overlay left them on BIND_ADDRESS


@pytest.mark.offline
def test_no_two_services_publish_the_same_host_port_in_the_full_stack(main_file, overlay, keycloak):
    stack = merge(merge(main_file, overlay), keycloak)
    published = [tuple(_defaults(p).split(":")[:2]) for s in stack["services"].values() for p in s.get("ports", [])]
    assert len(published) == len(set(published)), published


@pytest.mark.offline
def test_the_proxy_image_is_pinned_and_it_is_restarted_and_watched(proxy):
    image = proxy["image"]
    assert re.fullmatch(r"caddy:2\.\d+(\.\d+)?-alpine", image), image              # pinned to a version, not `latest` or `2`
    assert proxy["restart"] == "unless-stopped"
    assert proxy["healthcheck"]["test"]
    assert proxy["depends_on"] == {"api": {"condition": "service_healthy"}, "ui": {"condition": "service_healthy"}}


@pytest.mark.offline
def test_the_proxy_holds_no_secret_and_gets_no_environment_file(proxy):
    assert "env_file" not in proxy                                          # `.env` holds the database and model secrets
    for key, value in proxy["environment"].items():
        assert not re.search(r"PASSWORD|TOKEN|SECRET|API_KEY|DATABASE", key), key
        assert str(value).startswith("${"), f"literal {key}"
    assert re.fullmatch(r"\$\{PUBLIC_HOST:\?[^}]+\}", proxy["environment"]["PUBLIC_HOST"])       # required, never guessed


@pytest.mark.offline
def test_the_proxy_runs_with_the_least_it_needs(proxy):
    assert proxy["read_only"] is True and "/tmp" in proxy["tmpfs"]
    assert proxy["cap_drop"] == ["ALL"] and sorted(proxy["cap_add"]) == ["DAC_READ_SEARCH", "NET_BIND_SERVICE"]
    assert "no-new-privileges:true" in proxy["security_opt"]
    mounts = proxy["volumes"]
    assert "./deploy/proxy/Caddyfile:/etc/caddy/Caddyfile:ro" in mounts and "./deploy/proxy/certs:/certs:ro" in mounts
    assert not any("docker.sock" in m for m in mounts)


@pytest.mark.offline
def test_the_api_trusts_forwarded_headers_only_from_the_proxys_fixed_address(overlay):
    command = overlay["services"]["api"]["command"]
    assert command[:4] == ["python", "-m", "uvicorn", "api.main:app"] and "--proxy-headers" in command
    allowed = command[command.index("--forwarded-allow-ips") + 1]
    assert allowed == overlay["services"]["proxy"]["networks"]["default"]["ipv4_address"]       # the proxy, not a range
    assert "*" not in allowed and "/" not in allowed and "," not in allowed
    assert not any(part == "--workers" for part in command)                  # the limiter's buckets live in one process


@pytest.mark.offline
def test_the_proxys_address_lies_in_the_subnet_the_overlay_fixes(overlay):
    subnet = _defaults(overlay["networks"]["default"]["ipam"]["config"][0]["subnet"])
    address = _defaults(overlay["services"]["proxy"]["networks"]["default"]["ipv4_address"])
    assert ipaddress.ip_address(address) in ipaddress.ip_network(subnet)
    assert ipaddress.ip_address(address) != ipaddress.ip_network(subnet).network_address + 1      # not the gateway


@pytest.mark.offline
def test_the_overlay_leaves_identity_and_database_settings_to_the_other_files(main_file, overlay, keycloak):
    for service in overlay["services"].values():
        assert "environment" not in service or not any(
            re.match(r"AUTH_|DATABASE_URL|PGPASSWORD|POSTGRES", key) for key in service["environment"])
    stack = merge(merge(main_file, overlay), keycloak)
    assert stack["services"]["api"]["environment"]["AUTH_MODE"] == "jwt"         # the keycloak file still applies
    assert stack["services"]["api"]["environment"]["PGPASSWORD"].startswith("${POSTGRES_APP_PASSWORD:?")
    assert set(stack["services"]) == set(main_file["services"]) | {"proxy", "keycloak"}


@pytest.mark.offline
def test_the_proxys_state_lives_on_named_volumes(overlay, proxy):
    named = [v for v in proxy["volumes"] if not v.startswith("./")]
    assert sorted(named) == ["caddy_config:/config", "caddy_data:/data"]
    assert set(overlay["volumes"]) == {"caddy_config", "caddy_data"}


# ----------------------------------------------------------------------------- the proxy's configuration
@pytest.mark.offline
def test_the_caddyfile_routes_the_api_and_the_ui_and_nothing_else_to_the_api():
    text = _text(CADDYFILE)
    assert "reverse_proxy api:8000" in text and "reverse_proxy ui:8501" in text
    (matcher,) = re.findall(r"@api path ([^\n]+)", text)
    assert sorted(matcher.split()) == ["/health", "/health/*", "/v1/*"]         # no /docs, no /openapi.json on the public name


@pytest.mark.offline
def test_the_caddyfile_overwrites_what_a_client_says_about_itself():
    text = _text(CADDYFILE)
    assert text.count("header_up X-Forwarded-For {remote_host}") == 1           # replaced, not appended to
    assert "header_up X-Forwarded-Proto {scheme}" in text and "header_up X-Real-IP {remote_host}" in text
    assert "trusted_proxies" not in text                                          # nothing in front of this proxy is trusted


@pytest.mark.offline
def test_the_caddyfile_terminates_tls_for_one_named_host_with_a_default_that_pins_nothing():
    text = _text(CADDYFILE)
    assert "{$PUBLIC_HOST}" in text and "tls {$PROXY_TLS:internal}" in text
    assert "http://" not in text and "auto_https off" not in text and "auto_https disable_redirects" not in text
    assert 'Strict-Transport-Security "{$PROXY_HSTS:max-age=0}"' in text       # HSTS on `localhost` would break plain http there
    assert "X-Content-Type-Options nosniff" in text and "-Server" in text
    assert re.search(r"max_size \{\$PROXY_MAX_BODY:\d+MB\}", text)


@pytest.mark.offline
def test_the_caddyfile_and_the_certificate_folder_are_handled_by_git_as_intended():
    assert "deploy/proxy/certs/" in _text(".gitignore").splitlines()            # a private key never gets committed
    assert "backups/" in _text(".gitignore").splitlines()
    assert b"\r" not in (ROOT / CADDYFILE).read_bytes()
    assert "deploy/proxy/Caddyfile text eol=lf" in [line.strip() for line in _text(".gitattributes").splitlines()]
    dockerignore = [line.strip() for line in _text(".dockerignore").splitlines() if line.strip() and not line.startswith("#")]
    assert "deploy" not in " ".join(line for line in dockerignore if line.startswith("!"))    # never part of the image


@pytest.mark.offline
def test_every_overlay_variable_is_documented_in_the_readme(overlay):
    text = _text("docker-compose.tls.yml") + _text(CADDYFILE)
    names = set(re.findall(r"(?<!\$)\$\{([A-Z0-9_]+)", text)) | set(re.findall(r"\{\$([A-Z0-9_]+)", text))
    names.update(overlay["services"]["proxy"]["environment"])
    assert {"PUBLIC_HOST", "PROXY_BIND_ADDRESS", "PROXY_TLS", "PROXY_HSTS", "PROXY_IPV4", "PROXY_SUBNET"} <= names
    readme = _text("README.md")
    for name in sorted(names):
        assert f"`{name}`" in readme, f"{name} is not documented in README.md"
