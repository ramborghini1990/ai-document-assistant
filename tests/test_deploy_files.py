"""The container stack (ADR 0006, ADR 0008), checked by reading its files: no Docker needed. That the stack really starts is a
manual smoke test (`worker/CLAUDE.md`)."""
import re
from pathlib import Path

import pytest
import yaml

from app.config import get_database_url
from app.storage.pg_schema import STATEMENTS

ROOT = Path(__file__).resolve().parent.parent
APP_SERVICES = ("ui", "api", "worker", "beat")
BACKING_SERVICES = ("postgres", "redis")
ROLE_SCRIPT = "deploy/postgres/10-app-role.sh"


def _text(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def compose():
    return yaml.safe_load(_text("docker-compose.yml"))


@pytest.fixture(scope="module")
def services(compose):
    return compose["services"]


def _lines(name: str):
    return [line.strip() for line in _text(name).splitlines() if line.strip() and not line.strip().startswith("#")]


@pytest.mark.offline
def test_the_stack_has_exactly_the_six_services(services):
    assert set(services) == set(APP_SERVICES + BACKING_SERVICES)


@pytest.mark.offline
def test_every_long_running_service_has_a_healthcheck_and_restarts(services):
    for name, service in services.items():
        assert service["healthcheck"]["test"], name
        assert service["restart"] == "unless-stopped", name


@pytest.mark.offline
def test_services_start_in_dependency_order(services):
    healthy = {"condition": "service_healthy"}
    assert services["api"]["depends_on"] == {name: healthy for name in BACKING_SERVICES}
    for name in ("ui", "worker"):                      # the API sets up the schemas first: no concurrent first start
        assert services[name]["depends_on"]["api"] == healthy, name


@pytest.mark.offline
def test_database_and_broker_ports_are_not_published(services):
    for name in BACKING_SERVICES + ("worker", "beat"):
        assert "ports" not in services[name], name


@pytest.mark.offline
def test_ui_and_api_bind_to_localhost_by_default(services):
    for name in ("ui", "api"):
        (port,) = services[name]["ports"]
        assert port.startswith("${BIND_ADDRESS:-127.0.0.1}:"), name       # `:-`: a blank value stays on localhost


def _required(variable: str):
    return re.compile(r"\$\{" + variable + r":\?[^}]*\}")


@pytest.mark.offline
def test_compose_has_no_literal_secret_and_requires_both_database_passwords(services):
    postgres = services["postgres"]["environment"]
    assert _required("POSTGRES_PASSWORD").fullmatch(postgres["POSTGRES_PASSWORD"])
    assert _required("POSTGRES_APP_PASSWORD").fullmatch(postgres["POSTGRES_APP_PASSWORD"])
    for name in APP_SERVICES:
        environment = services[name]["environment"]
        assert _required("POSTGRES_APP_PASSWORD").fullmatch(environment["PGPASSWORD"]), name
        url = re.sub(r"\$\{[^}]*\}", "x", environment["DATABASE_URL"])
        assert re.fullmatch(r"postgresql://x@postgres:5432/x", url), name     # no password in the URL
        for key, value in environment.items():
            if key == "POSTGRES_PASSWORD":
                assert value == "", name                                      # blanked: see the superuser test
            elif re.search(r"PASSWORD|TOKEN|SECRET|API_KEY", key):
                assert str(value).startswith("${"), f"{name}: literal {key}"


@pytest.mark.offline
def test_the_application_never_connects_as_the_database_superuser(services):
    """Row-level security does not apply to a superuser (ADR 0010): `POSTGRES_USER` is one, the application is not."""
    postgres = services["postgres"]["environment"]
    for name in APP_SERVICES:
        environment = services[name]["environment"]
        assert environment["DATABASE_URL"].startswith("postgresql://" + postgres["POSTGRES_APP_USER"] + "@"), name
        assert environment["POSTGRES_PASSWORD"] == "", name            # `.env` would hand over the administrator's
    default = re.compile(r"\$\{\w+:-(\w+)\}")
    assert default.fullmatch(postgres["POSTGRES_APP_USER"]).group(1) != default.fullmatch(
        postgres["POSTGRES_USER"]).group(1)
    assert f"./{ROLE_SCRIPT}:/docker-entrypoint-initdb.d/10-app-role.sh:ro" in services["postgres"]["volumes"]


@pytest.mark.offline
def test_the_role_script_creates_a_role_that_cannot_bypass_row_security():
    script = _text(ROLE_SCRIPT)
    (attributes,) = re.findall(r'ALTER ROLE :"app_user" WITH ([A-Z ]+) PASSWORD', script)
    assert {"LOGIN", "NOSUPERUSER", "NOBYPASSRLS", "NOCREATEROLE", "NOCREATEDB", "NOREPLICATION"} <= set(
        attributes.split())
    assert "CREATE EXTENSION IF NOT EXISTS vector" in script                      # the role itself may not
    assert 'GRANT USAGE, CREATE ON SCHEMA public TO :"app_user"' in script
    assert '"$POSTGRES_APP_USER" = "$POSTGRES_USER"' in script                    # never turns the admin into the app
    assert "\\getenv app_password POSTGRES_APP_PASSWORD" in script                  # not on a command line
    assert "$POSTGRES_APP_PASSWORD" not in script.replace("${POSTGRES_APP_PASSWORD:?", "")


@pytest.mark.offline
def test_the_role_script_hands_over_only_the_applications_tables():
    """Run by hand on an existing database, it must not take over whatever else lives in `public`."""
    (listed,) = re.findall(r"tablename IN \(([^)]*)\)", _text(ROLE_SCRIPT))
    assert set(re.findall(r"'(\w+)'", listed)) == set(
        re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", "\n".join(STATEMENTS)))


@pytest.mark.offline
def test_the_role_script_has_unix_line_endings():
    """A CRLF script does not run in the container, and this repository is also checked out on Windows."""
    assert b"\r" not in (ROOT / ROLE_SCRIPT).read_bytes()
    assert "*.sh text eol=lf" in _lines(".gitattributes")


@pytest.mark.offline
def test_app_services_share_the_data_volume_and_backend_settings(services, monkeypatch):
    environments = [services[name]["environment"] for name in APP_SERVICES]
    assert environments[0] == environments[1] == environments[2]
    environment = environments[0]
    for name in APP_SERVICES:
        assert "app_data:/data" in services[name]["volumes"], name
    assert environment["ASSISTANT_DB_PATH"].startswith("/data/") and environment["JOB_STAGING_DIR"].startswith("/data/")
    assert environment["JOB_BACKEND"] == "celery" and environment["CELERY_BROKER_URL"] == "redis://redis:6379/0"
    monkeypatch.setenv("DATABASE_URL", re.sub(r"\$\{[^:}]*:-([^}]*)\}", r"\1", environment["DATABASE_URL"]))
    assert get_database_url().endswith("@postgres:5432/app")               # the application accepts the value
    assert "CHROMA_SERVER_URL" not in environment                          # vectors live in the database (ADR 0008)


@pytest.mark.offline
def test_backing_services_keep_their_data_on_named_volumes(compose, services):
    mounts = {"postgres": "postgres_data:/var/lib/postgresql/data", "redis": "redis_data:/data"}
    for name, mount in mounts.items():
        named = [v for v in services[name]["volumes"] if not v.startswith("./")]
        assert named == [mount], name
    assert set(compose["volumes"]) == {"app_data", "postgres_data", "redis_data"}
    assert "--appendonly" in services["redis"]["command"]


@pytest.mark.offline
def test_compose_leaves_concurrency_to_the_configuration(services):
    """`CELERY_WORKER_CONCURRENCY` (ADR 0011): an option on the command line would silently override it."""
    command = services["worker"]["command"]
    assert command[:4] == ["celery", "-A", "worker.celery_app", "worker"]
    assert not any(part == "-c" or part.startswith(("--concurrency", "--autoscale")) for part in command)
    assert "CELERY_WORKER_CONCURRENCY" not in services["worker"]["environment"]      # `.env` decides, via `env_file`
    assert "`CELERY_WORKER_CONCURRENCY`" in _text("README.md")


@pytest.mark.offline
def test_only_beat_schedules_alerts_and_the_environment_file_decides_when(services):
    """ADR 0012. One scheduler, writing its state where the container may write; the time comes from `.env` only, so the
    stack sends nothing by itself until it is set."""
    command = services["beat"]["command"]
    assert command[:4] == ["celery", "-A", "worker.celery_app", "beat"]
    assert "--schedule=/data/celerybeat-schedule" in command
    assert not any("beat" in s["command"] or "-B" in s["command"] for n, s in services.items()
                   if n != "beat" and "command" in s)
    assert not any("app.alerts.run" in str(s.get("command", "")) for s in services.values())
    assert all("ALERT_DISPATCH_TIME" not in s.get("environment", {}) for s in services.values())
    assert "`ALERT_DISPATCH_TIME`" in _text("README.md")


@pytest.mark.offline
def test_images_are_pinned_and_no_chroma_server_is_started(services):
    assert re.fullmatch(r"redis:7[.\w-]*", services["redis"]["image"])
    assert not any("chroma" in str(s.get("image", "")) for s in services.values())
    assert "psycopg-pool==3.3.3" in _lines("requirements.txt")


@pytest.mark.offline
def test_the_database_image_provides_pgvector(services):
    assert services["postgres"]["image"] == "pgvector/pgvector:pg16"           # PostgreSQL 16 with the extension


@pytest.mark.offline
def test_the_image_runs_as_a_non_root_user():
    lines = _lines("Dockerfile")
    assert lines[0] == "FROM python:3.12-slim"
    users = [line.split()[1] for line in lines if line.startswith("USER ")]
    assert users and users[-1] not in ("root", "0")
    assert not any(re.search(r"(API_KEY|PASSWORD|TOKEN|SECRET)\s*=", line) for line in lines)


@pytest.mark.offline
def test_dockerignore_excludes_secrets_and_local_data():
    """An allow list: everything is excluded unless named, so a new local file can never enter the image."""
    lines = _lines(".dockerignore")
    assert lines[0] == "*"
    allowed = {line[1:] for line in lines if line.startswith("!")}
    assert allowed == {"requirements.txt", "app", "api", "worker", "schemas", ".streamlit/config.toml"}
    last_allowed = max(i for i, line in enumerate(lines) if line.startswith("!"))
    for pattern in ("**/__pycache__", "**/.env*", "**/*.db*", "**/secrets.toml"):
        assert pattern in lines[last_allowed + 1:], pattern                  # re-excluded inside the allowed folders


@pytest.mark.offline
def test_every_compose_variable_is_documented_in_the_readme(services):
    text = _text("docker-compose.yml")
    names = set(re.findall(r"(?<!\$)\$\{([A-Z_]+)", text))
    for service in services.values():
        names.update(service.get("environment", {}))
    readme = _text("README.md")
    assert {"POSTGRES_PASSWORD", "POSTGRES_APP_USER", "POSTGRES_APP_PASSWORD", "BIND_ADDRESS"} <= names
    for name in sorted(names | {"DB_POOL_MIN_SIZE", "DB_POOL_MAX_SIZE", "DB_POOL_TIMEOUT_SECONDS", "GEMINI_API_KEY"}):
        assert f"`{name}`" in readme, f"{name} is not documented in README.md"


@pytest.mark.offline
def test_every_auth_variable_is_documented_in_the_readme():
    names = set(re.findall(r'"(AUTH_[A-Z_]+)"', _text("app/config.py")))
    assert {"AUTH_MODE", "AUTH_ISSUER", "AUTH_STATIC_TENANT_ID", "AUTH_LEEWAY_SECONDS"} <= names
    readme = _text("README.md")
    for name in sorted(names):
        assert f"`{name}`" in readme, f"{name} is not documented in README.md"


@pytest.mark.offline
def test_the_token_libraries_are_pinned():
    assert {"PyJWT[crypto]==2.15.1", "cryptography==50.0.1"} <= set(_lines("requirements.txt"))
