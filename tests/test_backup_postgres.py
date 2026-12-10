"""PostgreSQL backup and restore without a server (ADR 0019): the commands that would run, the roles and databases that are
refused, and the row-level-security check after a restore, against a fake that answers `psql`, `pg_dump` and `pg_restore`.
That a real server round-trips is `tests/storage_contract/test_live_backup_restore.py` (opt-in, `TEST_DATABASE_URL`)."""
import logging
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import pytest

from app.config import get_backup_database_url
from app.storage import backup, backup_cli, pg_backup
from app.storage.backup import BackupConfigError, BackupError
from app.storage.pg_backup import Completed, Launcher, PgTools, parse_url
from app.storage.pg_schema import COUNT_POLICY, PROTECTED_TABLES, TENANT_POLICY

PASSWORD = "s3cret/pass:word"
URL = "postgresql://admin:s3cret%2Fpass%3Aword@db.internal:5544/app?sslmode=require"
MOMENT = datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)
DUMP = b"PGDMP\x01\x0e\x00" + b"table data" * 20


def clock() -> datetime:
    return MOMENT


class FakePostgres:
    """Answers the tools the way a healthy server would; a test changes one fact to break one thing."""

    def __init__(self) -> None:
        self.calls: List[dict] = []
        self.can_bypass = "t"
        self.version_num = "160004"
        self.databases = {"app"}
        self.relations = "0"
        self.force_missing: set = set()
        self.policies_missing: set = set()
        self.privileged_owner: Optional[str] = None
        self.extension = True
        self.dump_returncode = 0
        self.restore_returncode = 0
        self.restore_stderr = ""
        self.dump_body = DUMP

    # ---- the runner
    def __call__(self, argv, env, stdin=None, stdout=None) -> Completed:
        tool = next(part for part in argv if part in ("psql", "pg_dump", "pg_restore"))
        self.calls.append({"tool": tool, "argv": list(argv), "env": dict(env),
                           "stdin": None if stdin is None else stdin.read()})
        if tool == "pg_dump":
            if stdout is not None and self.dump_returncode == 0:
                stdout.write(self.dump_body)
            return Completed(self.dump_returncode, b"", "pg_dump: error: boom" if self.dump_returncode else "")
        if tool == "pg_restore":
            return Completed(self.restore_returncode, b"", self.restore_stderr)
        return Completed(0, self._psql(" ".join(argv)).encode(), "")

    def _psql(self, command: str) -> str:
        if "current_user" in command:
            return self.can_bypass + "\n"
        if "server_version_num" in command:
            return self.version_num + "\n"
        if "FROM pg_database" in command:
            return "".join(f"{name}\n" for name in sorted(self.databases))
        if "relowner" in command:
            return "" if self.privileged_owner is None else f"documents|{self.privileged_owner}\n"
        if "relrowsecurity" in command:
            return "".join(f"{t}|t|{'f' if t in self.force_missing else 't'}\n" for t in PROTECTED_TABLES)
        if "FROM pg_policy" in command:
            rows = [(t, TENANT_POLICY) for t in PROTECTED_TABLES] + [("deadlines", COUNT_POLICY)]
            return "".join(f"{t}|{p}\n" for t, p in rows if (t, p) not in self.policies_missing)
        if "FROM pg_extension" in command:
            return "1\n" if self.extension else ""
        if "FROM pg_class" in command:
            return self.relations + "\n"
        return ""

    # ---- what a test looks at
    def tools(self, tool: str) -> List[dict]:
        return [c for c in self.calls if c["tool"] == tool]

    def sql(self) -> str:
        return "\n".join(" ".join(c["argv"]) for c in self.tools("psql"))


@pytest.fixture
def fake() -> FakePostgres:
    return FakePostgres()


@pytest.fixture
def pg(fake) -> PgTools:
    return PgTools(parse_url(URL), Launcher(), fake)


@pytest.fixture
def archive(tmp_path, pg) -> Path:
    out = tmp_path / "pg.tar.gz"
    pg_backup.backup_postgres(out, pg, clock=clock)
    return out


# ----------------------------------------------------------------------------- how the tools are called
@pytest.mark.offline
def test_the_url_is_taken_apart_and_the_password_is_decoded():
    account = parse_url(URL)
    assert (account.user, account.password, account.host, account.port, account.database) == (
        "admin", PASSWORD, "db.internal", 5544, "app")
    assert account.options == {"sslmode": "require"}


@pytest.mark.offline
@pytest.mark.parametrize("url", ["mysql://a@h/db", "postgresql://h/db", "postgresql://a@h", "postgresql://a@/db"])
def test_a_url_without_scheme_user_host_or_database_is_refused_without_quoting_it(url):
    with pytest.raises(BackupConfigError) as caught:
        parse_url(url)
    assert url not in str(caught.value)


@pytest.mark.offline
def test_commands_carry_no_password_and_use_the_environment_only(fake, pg, monkeypatch, tmp_path):
    monkeypatch.setenv("PGPASSWORD", "the-application-password")          # what an app container has: must never be used
    monkeypatch.setenv("PGSERVICE", "inherited")
    monkeypatch.setenv("PGUSER", "document_app")
    pg_backup.backup_postgres(tmp_path / "b.tar.gz", pg, clock=clock)
    assert fake.calls
    for call in fake.calls:
        text = " ".join(call["argv"])
        assert PASSWORD not in text and "s3cret" not in text and "://" not in text and "admin:" not in text
        env = call["env"]
        assert env["PGPASSWORD"] == PASSWORD and env["PGUSER"] == "admin" and env["PGHOST"] == "db.internal"
        assert env["PGPORT"] == "5544" and env["PGDATABASE"] == "app" and env["PGSSLMODE"] == "require"
        assert "PGSERVICE" not in env


@pytest.mark.offline
def test_backup_uses_the_custom_format_and_never_asks_for_a_partial_dump(fake, pg, tmp_path):
    pg_backup.backup_postgres(tmp_path / "b.tar.gz", pg, clock=clock)
    (dump,) = fake.tools("pg_dump")
    assert "--format=custom" in dump["argv"] and "--no-password" in dump["argv"]
    forbidden = ("--enable-row-security", "--no-owner", "--no-privileges", "--schema", "--table", "--exclude-table",
                 "--exclude-table-data", "--section")
    assert not any(arg.startswith(forbidden) for arg in dump["argv"])      # all of it, every tenant, owners and grants


@pytest.mark.offline
def test_backup_refuses_a_role_that_row_level_security_would_bind(fake, pg, tmp_path):
    """A restricted role dumps only the rows its policies show: a partial backup that looks complete."""
    fake.can_bypass = "f"
    with pytest.raises(BackupError, match="row-level security"):
        pg_backup.backup_postgres(tmp_path / "b.tar.gz", pg, clock=clock)
    assert not fake.tools("pg_dump") and not list(tmp_path.iterdir())


@pytest.mark.offline
def test_backup_writes_a_postgres_archive_with_only_versions_in_its_manifest(archive):
    info = backup.verify_archive(archive, "postgres")
    assert (info.kind, info.files) == ("postgres", 1)
    with tarfile.open(archive) as tar:
        manifest = tar.extractfile("manifest.json").read().decode()
    for forbidden in ("admin", "db.internal", "5544", "s3cret", "://", "tenant"):
        assert forbidden not in manifest, forbidden
    assert '"server_major": 16' in manifest


@pytest.mark.offline
@pytest.mark.parametrize("body", [b"", b"-- plain sql, not a custom archive\n", b"PGDM"])
def test_a_dump_that_is_not_a_custom_format_archive_leaves_no_backup(fake, pg, tmp_path, body):
    fake.dump_body = body
    with pytest.raises(BackupError, match="not a pg_dump custom-format archive"):
        pg_backup.backup_postgres(tmp_path / "b.tar.gz", pg, clock=clock)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.offline
def test_a_failing_pg_dump_leaves_no_backup_and_says_why(fake, pg, tmp_path):
    fake.dump_returncode = 1
    with pytest.raises(BackupError, match="pg_dump failed .*boom"):
        pg_backup.backup_postgres(tmp_path / "b.tar.gz", pg, clock=clock)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.offline
def test_a_server_that_cannot_be_reached_is_reported_without_the_password(tmp_path):
    def unreachable(argv, env, stdin=None, stdout=None):
        return Completed(2, b"", f"psql: error: connection to server failed: password authentication failed {PASSWORD}")

    with pytest.raises(BackupError) as caught:
        pg_backup.backup_postgres(tmp_path / "b.tar.gz", PgTools(parse_url(URL), Launcher(), unreachable), clock=clock)
    assert "password authentication failed" in str(caught.value) and PASSWORD not in str(caught.value)


# ----------------------------------------------------------------------------- restore
@pytest.mark.offline
def test_restore_runs_in_one_transaction_stops_at_the_first_error_and_checks_row_security(fake, pg, archive):
    fake.calls.clear()
    pg_backup.restore_postgres(archive, pg, target_database="scratch", create_target=True, replace=False)
    (restore,) = fake.tools("pg_restore")
    assert "--single-transaction" in restore["argv"] and "--exit-on-error" in restore["argv"]
    assert "--dbname=scratch" in restore["argv"] and "--no-password" in restore["argv"]
    assert "--clean" not in restore["argv"] and restore["stdin"] == DUMP
    assert 'CREATE DATABASE "scratch"' in fake.sql()
    assert "relrowsecurity" in fake.sql() and "pg_policy" in fake.sql()                  # verified after the restore


@pytest.mark.offline
def test_restore_refuses_a_database_that_holds_tables_unless_replace(fake, pg, archive):
    fake.relations = "16"
    fake.calls.clear()
    with pytest.raises(BackupError, match="--replace"):
        pg_backup.restore_postgres(archive, pg, target_database="app", create_target=False, replace=False)
    assert not fake.tools("pg_restore")
    pg_backup.restore_postgres(archive, pg, target_database="app", create_target=False, replace=True)
    (restore,) = fake.tools("pg_restore")
    assert "--clean" in restore["argv"] and "--if-exists" in restore["argv"]


@pytest.mark.offline
def test_restore_refuses_to_create_a_database_that_exists_and_a_missing_one_without_create(fake, pg, archive):
    with pytest.raises(BackupError, match="already exists"):
        pg_backup.restore_postgres(archive, pg, target_database="app", create_target=True, replace=False)
    with pytest.raises(BackupError, match="does not exist"):
        pg_backup.restore_postgres(archive, pg, target_database="nowhere", create_target=False, replace=False)
    assert not fake.tools("pg_restore")


@pytest.mark.offline
@pytest.mark.parametrize("name", ['x"; DROP DATABASE app; --', "with space", "", "a" * 64, "1abc", "semi;colon"])
def test_a_database_name_that_could_carry_sql_is_refused(fake, pg, archive, name):
    with pytest.raises(BackupError, match="database name"):
        pg_backup.restore_postgres(archive, pg, target_database=name, create_target=True, replace=False)
    assert "DROP" not in fake.sql()


@pytest.mark.offline
def test_restore_refuses_a_role_that_cannot_create_the_objects_with_their_owners(fake, pg, archive):
    fake.can_bypass = "f"
    with pytest.raises(BackupError, match="row-level security"):
        pg_backup.restore_postgres(archive, pg, target_database="app", create_target=False, replace=True)
    assert not fake.tools("pg_restore")


@pytest.mark.offline
def test_restore_refuses_a_dump_taken_on_a_newer_server(fake, pg, archive):
    fake.version_num = "150009"
    with pytest.raises(BackupError, match="PostgreSQL 16.*15"):
        pg_backup.restore_postgres(archive, pg, target_database="app", create_target=False, replace=True)
    assert not fake.tools("pg_restore")


@pytest.mark.offline
def test_restore_never_starts_for_a_damaged_archive(fake, pg, archive):
    data = archive.read_bytes()
    archive.write_bytes(data[: len(data) // 2])                      # cut in the middle of the dump
    fake.calls.clear()
    with pytest.raises(BackupError):
        pg_backup.restore_postgres(archive, pg, target_database="app", create_target=False, replace=True)
    assert fake.calls == []


@pytest.mark.offline
def test_a_sqlite_archive_is_refused_by_the_postgres_restore(fake, pg, tmp_path):
    import sqlite3
    source = tmp_path / "s.db"
    sqlite3.connect(source).execute("CREATE TABLE t (x)").connection.close()
    lite = tmp_path / "lite.tar.gz"
    backup.backup_sqlite(lite, source=source, chroma_dir=None)
    with pytest.raises(BackupError, match="sqlite backup"):
        pg_backup.restore_postgres(lite, pg, target_database="app", create_target=False, replace=True)


@pytest.mark.offline
def test_the_restore_error_does_not_quote_what_pg_restore_printed(fake, pg, archive, caplog):
    """pg_restore reports a failing COPY with the row it could not load: that is stored data."""
    fake.restore_returncode = 1
    fake.restore_stderr = 'pg_restore: error: COPY failed for table "documents": row "Mario Rossi, 12345"'
    with pytest.raises(BackupError) as caught:
        pg_backup.restore_postgres(archive, pg, target_database="app", create_target=False, replace=True)
    assert "Mario Rossi" not in str(caught.value) and "pg_restore failed" in str(caught.value)
    assert "Mario Rossi" not in caplog.text
    with caplog.at_level(logging.DEBUG, logger="app"):
        with pytest.raises(BackupError):
            pg_backup.restore_postgres(archive, pg, target_database="app", create_target=False, replace=True)
    assert "Mario Rossi" in caplog.text                                    # only at DEBUG, as documented


# ----------------------------------------------------------------------------- row-level security after a restore
@pytest.mark.offline
def test_a_restore_that_leaves_row_security_intact_passes_the_check(fake, pg):
    assert pg_backup.verify_row_security(pg, "app") == []


@pytest.mark.offline
@pytest.mark.parametrize("breakage, expected", [
    (lambda f: f.force_missing.add("documents"), "documents: row-level security is not enabled and forced"),
    (lambda f: f.policies_missing.add(("messages", TENANT_POLICY)), f"messages: policy {TENANT_POLICY} is missing"),
    (lambda f: f.policies_missing.add(("deadlines", COUNT_POLICY)), f"deadlines: policy {COUNT_POLICY} is missing"),
    (lambda f: setattr(f, "privileged_owner", "postgres"), "documents is owned by postgres"),
    (lambda f: setattr(f, "extension", False), "extension vector"),
])
def test_the_check_names_what_is_missing(fake, pg, breakage, expected):
    breakage(fake)
    problems = pg_backup.verify_row_security(pg, "app")
    assert any(expected in problem for problem in problems), problems


@pytest.mark.offline
def test_a_restore_whose_row_security_check_fails_says_not_to_start_the_application(fake, pg, archive):
    fake.force_missing.add("documents")
    with pytest.raises(BackupError, match="do not start the application"):
        pg_backup.restore_postgres(archive, pg, target_database="app", create_target=False, replace=True)


# ----------------------------------------------------------------------------- tools inside the container
@pytest.mark.offline
def test_docker_mode_forwards_the_password_by_name_and_never_names_a_server(fake, tmp_path):
    tools = PgTools(parse_url(URL), Launcher(docker_service="postgres", compose_files=("a.yml", "b.yml")), fake)
    pg_backup.backup_postgres(tmp_path / "b.tar.gz", tools, clock=clock)
    for call in fake.calls:
        argv = call["argv"]
        assert argv[:8] == ["docker", "compose", "-f", "a.yml", "-f", "b.yml", "exec", "-T"]
        assert PASSWORD not in " ".join(argv)
        pairs = [(argv[i], argv[i + 1]) for i in range(len(argv) - 1) if argv[i] == "-e"]
        assert ("-e", "PGPASSWORD") in pairs and ("-e", "PGUSER") in pairs
        assert argv.index("postgres") < argv.index(call["tool"])                   # the service, then the tool
        assert call["env"]["PGPASSWORD"] == PASSWORD and "PGHOST" not in call["env"]      # the container's own server


@pytest.mark.offline
def test_a_named_container_is_used_with_docker_exec_and_never_together_with_a_service(fake, tmp_path):
    tools = PgTools(parse_url(URL), Launcher(docker_container="my-postgres"), fake)
    pg_backup.backup_postgres(tmp_path / "b.tar.gz", tools, clock=clock)
    for call in fake.calls:
        argv = call["argv"]
        assert argv[:3] == ["docker", "exec", "-i"] and "my-postgres" in argv and "compose" not in argv
        assert ("-e", "PGPASSWORD") in [(argv[i], argv[i + 1]) for i in range(len(argv) - 1)]
        assert PASSWORD not in " ".join(argv) and "PGHOST" not in call["env"]
    with pytest.raises(BackupConfigError, match="not both"):
        Launcher(docker_service="postgres", docker_container="my-postgres")


# ----------------------------------------------------------------------------- the command line
@pytest.fixture
def cli_env(monkeypatch, fake):
    monkeypatch.setenv("BACKUP_DATABASE_URL", URL)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(pg_backup, "run_process", fake)
    return fake


@pytest.mark.offline
def test_the_backup_url_setting_is_read_per_call_and_refused_when_wrong(monkeypatch):
    monkeypatch.delenv("BACKUP_DATABASE_URL", raising=False)
    assert get_backup_database_url() is None
    monkeypatch.setenv("BACKUP_DATABASE_URL", "")
    with pytest.raises(ValueError, match="BACKUP_DATABASE_URL"):
        get_backup_database_url()


@pytest.mark.offline
def test_cli_backup_verify_restore_and_row_security_check(cli_env, tmp_path):
    out_dir = tmp_path / "backups"
    assert backup_cli.main(["postgres", "backup", "--output-dir", str(out_dir)]) == 0
    (archive,) = list(out_dir.glob("postgres-*.tar.gz"))
    assert backup_cli.main(["postgres", "verify", str(archive)]) == 0
    assert backup_cli.main(["postgres", "restore", str(archive), "--target-database", "scratch", "--create-target"]) == 0
    assert backup_cli.main(["postgres", "verify-rls", "--database", "scratch"]) == 0
    cli_env.force_missing.add("users")
    assert backup_cli.main(["postgres", "verify-rls"]) == 1


@pytest.mark.offline
def test_cli_never_uses_the_applications_own_url_as_the_administrator(cli_env, monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", URL)                                # the same value: no separate administrator
    assert backup_cli.main(["postgres", "backup", "--output-dir", str(tmp_path / "b")]) == 2
    assert not cli_env.calls


@pytest.mark.offline
@pytest.mark.parametrize("line, refused", [("BACKUP_DATABASE_URL=postgresql://a:b@h/d", True),
                                           ("export BACKUP_DATABASE_URL = postgresql://a:b@h/d", True),
                                           ("  BACKUP_DATABASE_URL=postgresql://a:b@h/d", True),
                                           ("# BACKUP_DATABASE_URL=postgresql://a:b@h/d", False),
                                           ("OTHER_BACKUP_DATABASE_URL=x", False)])
def test_cli_refuses_an_administrator_url_that_compose_would_pass_to_the_application(cli_env, monkeypatch, tmp_path, caplog,
                                                                                     line, refused):
    env_file = tmp_path / ".env"
    env_file.write_text("GEMINI_API_KEY=x\n" + line + "\n", encoding="utf-8")
    monkeypatch.setattr(backup_cli, "ENV_FILE", env_file)
    code = backup_cli.main(["postgres", "backup", "--output-dir", str(tmp_path / "b")])
    assert code == (2 if refused else 0)
    assert (not cli_env.calls) == refused
    assert "postgresql://a:b" not in caplog.text and "s3cret" not in caplog.text


@pytest.mark.offline
def test_cli_needs_the_administrators_url(cli_env, monkeypatch, tmp_path):
    monkeypatch.delenv("BACKUP_DATABASE_URL")
    assert backup_cli.main(["postgres", "backup", "--output-dir", str(tmp_path / "b")]) == 2
    assert not cli_env.calls


@pytest.mark.offline
def test_cli_restore_names_what_to_do_with_the_services_afterwards(cli_env, tmp_path, caplog):
    out_dir = tmp_path / "backups"
    assert backup_cli.main(["postgres", "backup", "--output-dir", str(out_dir)]) == 0
    (archive,) = list(out_dir.glob("postgres-*.tar.gz"))
    caplog.set_level(logging.INFO, logger="app")
    assert backup_cli.main(["postgres", "restore", str(archive), "--target-database", "scratch",
                            "--create-target"]) == 0
    assert "beat" in caplog.text and "dry-run" in caplog.text
