"""The backup secrets stay out of the stack (ADR 0022), checked by reading the files: no Docker, no network. The scheduler is the
host's (cron, a systemd timer, Task Scheduler), so no compose file may carry the encryption key, the administrator's URL, an
off-host credential or a service that would need them; `.env.example` and the docs name the right place instead."""
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILES = sorted(p.name for p in ROOT.glob("docker-compose*.yml"))
SECRET_SETTING = re.compile(r"BACKUP_(ENCRYPTION|DATABASE|OFFSITE)|RCLONE_|AWS_(ACCESS|SECRET|SESSION)|ERASURE_KEY", re.IGNORECASE)


@pytest.mark.offline
def test_there_are_compose_files_to_check():
    assert {"docker-compose.yml", "docker-compose.tls.yml"} <= set(COMPOSE_FILES)


@pytest.mark.offline
@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_no_compose_file_defines_or_forwards_a_backup_or_off_host_secret(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))      # comments may name them
    assert not SECRET_SETTING.search(code), SECRET_SETTING.search(code).group(0)


@pytest.mark.offline
def test_no_service_runs_the_backup_tool_or_mounts_the_docker_socket():
    for name in COMPOSE_FILES:
        document = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
        for service, definition in (document.get("services") or {}).items():
            flat = repr(definition)
            assert "backup_cli" not in flat and "docker.sock" not in flat, f"{name}: {service}"


@pytest.mark.offline
def test_the_base_stack_is_still_the_six_services_of_adr_0006():
    document = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert sorted(document["services"]) == ["api", "beat", "postgres", "redis", "ui", "worker"]


@pytest.mark.offline
def test_the_docker_build_context_cannot_carry_a_backup_or_a_key_file():
    ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert not any(line.strip().startswith("!") and "backup" in line.lower() for line in ignored.splitlines())
    assert any(line.strip() == "**/*.key" for line in ignored.splitlines()), "a key file inside an allowed folder must not be copied"
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert re.search(r"^backups/\s*$", gitignore, re.MULTILINE)
    assert re.search(r"^\*\.key\s*$", gitignore, re.MULTILINE), "a key file in the project folder must never be committed"
