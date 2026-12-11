"""Backup and restore of the PostgreSQL install with `pg_dump`, `pg_restore` and `psql` (ADR 0019).

This is a second way into the database next to `pg_connection.py`, and it is not the application's: it runs the PostgreSQL
client programs as the **administrator** (`BACKUP_DATABASE_URL`), never as the application role of `DATABASE_URL`. That
matters for row-level security (ADR 0010): the policies bind the application role, so a dump taken as that role would hold
only the rows of the tenant it was bound to, or none, and look complete. A backup therefore refuses any role that is not a
superuser or `BYPASSRLS`, and never passes `--enable-row-security`. The dump holds every tenant, with owners and grants, and
is restored as a whole: there is no per-tenant restore.

- The connection is given to the programs in `PG*` environment variables. A password or URL is never on a command line, and
  the environment of the caller (an application container has `PGPASSWORD` of the application role) is not inherited.
- The programs run on the host, or inside the `postgres` container of the compose stack (`Launcher(docker_service=...)`:
  `docker compose exec -T`, which also guarantees matching versions). The dump travels over stdout, the restore over stdin.
- A restore goes into an empty database (`create_target` makes one), or replaces the objects of the dump (`replace`), in a
  single transaction that stops at the first error. Afterwards `verify_row_security` must find row-level security enabled and
  forced on every table, both policies, the `vector` extension and no table owned by a role that bypasses the policies;
  a restore that fails that check says so and the application must not be started on it.
- `pg_restore` may print the row it could not load, which is stored data: its messages are logged at DEBUG only.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from app.config import POSTGRES_SCHEMES
from app.storage import backup
from app.storage.backup import ArchiveInfo, BackupConfigError, BackupError
from app.storage.clock import Clock, system_clock
from app.storage.pg_schema import COUNT_POLICY, PROTECTED_TABLES, TENANT_POLICY

logger = logging.getLogger(__name__)

DUMP_MEMBER = "postgres/dump.pgc"
DUMP_MAGIC = b"PGDMP"
DATABASE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")
#: The connection options a URL may carry, and the variable each becomes. Anything else is refused, never ignored.
OPTION_VARIABLES: Mapping[str, str] = {"sslmode": "PGSSLMODE", "sslrootcert": "PGSSLROOTCERT", "sslcert": "PGSSLCERT",
                                       "sslkey": "PGSSLKEY", "connect_timeout": "PGCONNECT_TIMEOUT"}
MAX_STDERR = 400


class Completed(NamedTuple):
    returncode: int
    stdout: bytes
    stderr: str


Runner = Callable[..., Completed]


def run_process(argv: Sequence[str], env: Mapping[str, str], stdin: Optional[BinaryIO] = None,
                stdout: Optional[BinaryIO] = None) -> Completed:
    """Run one program. Output goes to `stdout` when it is given (a dump), otherwise it is returned."""
    try:
        done = subprocess.run(list(argv), env=dict(env), stdin=stdin, stdout=stdout if stdout is not None else subprocess.PIPE,
                              stderr=subprocess.PIPE, check=False)
    except FileNotFoundError:
        raise BackupConfigError(f"{argv[0]!r} was not found: install the PostgreSQL client programs, or run the backup inside "
                                "the container with --docker-service postgres") from None
    return Completed(done.returncode, done.stdout or b"", done.stderr.decode("utf-8", errors="replace"))


@dataclass(frozen=True)
class PgAccount:
    """What the URL of the administrator says."""

    user: str
    password: Optional[str]
    host: str
    port: Optional[int]
    database: str
    options: Mapping[str, str] = field(default_factory=dict)


def parse_url(url: str) -> PgAccount:
    """The parts of a `postgresql://user:password@host:port/database?sslmode=...` URL. A refusal never quotes the URL."""
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname
    except ValueError:
        raise BackupConfigError("the administrator's URL (BACKUP_DATABASE_URL) is not a valid URL") from None
    database = unquote(parts.path.lstrip("/"))
    if not url.startswith(POSTGRES_SCHEMES) or not parts.username or not host or not database or "/" in database:
        raise BackupConfigError("the administrator's URL (BACKUP_DATABASE_URL) must be "
                                "postgresql://user[:password]@host[:port]/database")
    options = dict(parse_qsl(parts.query, keep_blank_values=True))
    unknown = sorted(set(options) - set(OPTION_VARIABLES))
    if unknown:
        raise BackupConfigError("the administrator's URL has options this tool does not pass on: " + ", ".join(unknown))
    return PgAccount(user=unquote(parts.username), password=None if parts.password is None else unquote(parts.password),
                     host=host, port=port, database=database, options=options)


@dataclass(frozen=True)
class Launcher:
    """Where the programs run: on this machine, in a service of a compose project (`docker compose exec -T`), or in a named
    container (`docker exec -i`). Inside a container they reach that container's own server."""

    docker_service: Optional[str] = None
    compose_files: Tuple[str, ...] = ()
    docker_container: Optional[str] = None

    def __post_init__(self) -> None:
        if self.docker_service is not None and self.docker_container is not None:
            raise BackupConfigError("name a compose service or a container to run the PostgreSQL programs in, not both")

    @property
    def in_container(self) -> bool:
        return self.docker_service is not None or self.docker_container is not None


def quote_identifier(name: str) -> str:
    if not DATABASE_NAME.fullmatch(name):
        raise BackupError("not a valid database name: use 1 to 63 letters, digits and underscores, not starting with a digit")
    return '"' + name + '"'


class PgTools:
    """The three client programs, called for one administrator account."""

    def __init__(self, account: PgAccount, launcher: Optional[Launcher] = None, runner: Optional[Runner] = None) -> None:
        self.account = account
        self.launcher = launcher if launcher is not None else Launcher()
        self._runner = runner

    # ---- building a call
    def _environment(self, database: str) -> Dict[str, str]:
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PG")}
        env["PGUSER"], env["PGDATABASE"] = self.account.user, database
        if self.account.password is not None:
            env["PGPASSWORD"] = self.account.password
        if not self.launcher.in_container:                   # in a container the programs reach their own server
            env["PGHOST"] = self.account.host
            if self.account.port is not None:
                env["PGPORT"] = str(self.account.port)
            for option, value in self.account.options.items():
                env[OPTION_VARIABLES[option]] = value
        return env

    def _command(self, tool: str, args: Sequence[str]) -> List[str]:
        if not self.launcher.in_container:
            return [tool, *args]
        forwarded = ["-e", "PGUSER", "-e", "PGDATABASE"]
        if self.account.password is not None:
            forwarded += ["-e", "PGPASSWORD"]                # by name: Docker takes the value from this process
        if self.launcher.docker_container is not None:
            return ["docker", "exec", "-i", *forwarded, self.launcher.docker_container, tool, *args]
        command = ["docker", "compose"]
        for compose_file in self.launcher.compose_files:
            command += ["-f", compose_file]
        return [*command, "exec", "-T", *forwarded, str(self.launcher.docker_service), tool, *args]

    def _scrub(self, text: str) -> str:
        secret = self.account.password
        if secret:
            for form in {secret, quote(secret, safe=""), quote(secret)}:
                text = text.replace(form, "***")
        return text.strip()[:MAX_STDERR]

    def _run(self, tool: str, args: Sequence[str], database: Optional[str], stdin: Optional[BinaryIO] = None,
             stdout: Optional[BinaryIO] = None, show_errors: bool = True) -> Completed:
        runner = self._runner if self._runner is not None else run_process
        done: Completed = runner(self._command(tool, args), self._environment(database or self.account.database),
                                 stdin=stdin, stdout=stdout)
        if done.returncode != 0:
            logger.debug("%s_messages %s", tool, self._scrub(done.stderr))
            if show_errors:
                said = self._scrub(done.stderr)
                raise BackupError(f"{tool} failed (exit {done.returncode})" + (f": {said}" if said else ""))
            raise BackupError(f"{tool} failed (exit {done.returncode}); its messages may quote stored data, so they are "
                              "logged at DEBUG only (LOG_LEVEL=DEBUG)")
        return done

    # ---- the programs
    def psql(self, sql: str, database: Optional[str] = None) -> List[str]:
        """The non-empty output lines of one statement (fields joined with `|`)."""
        done = self._run("psql", ["--no-psqlrc", "--no-password", "--set=ON_ERROR_STOP=1", "--tuples-only", "--no-align",
                                  "--field-separator=|", f"--command={sql}"], database)
        return [line.strip() for line in done.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()]

    def dump(self, out: BinaryIO) -> None:
        self._run("pg_dump", ["--format=custom", "--no-password"], None, stdout=out)

    def restore(self, dump: BinaryIO, database: str, replace: bool) -> None:
        args = ["--no-password", f"--dbname={database}", "--single-transaction", "--exit-on-error"]
        if replace:
            args += ["--clean", "--if-exists"]
        self._run("pg_restore", args, database, stdin=dump, show_errors=False)


# ----------------------------------------------------------------------------- checks
def require_administrator(tools: PgTools) -> None:
    """Refuse a role that row-level security would bind: its dump would hold only what its policies show."""
    answer = tools.psql("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user")
    if answer != ["t"]:
        raise BackupError(f"the role {tools.account.user!r} is bound by row-level security (it is neither a superuser nor "
                          "BYPASSRLS): a backup or restore as that role would be partial. Use the database administrator "
                          "in BACKUP_DATABASE_URL, never the application's role")


def server_major(tools: PgTools) -> int:
    answer = tools.psql("SHOW server_version_num")
    if len(answer) != 1 or not answer[0].isdigit():
        raise BackupError("the server did not report its version")
    return int(answer[0]) // 10000


def verify_row_security(tools: PgTools, database: str) -> List[str]:
    """What is wrong with the row-level security of `database` (empty: nothing). Reads the catalog only, no table."""
    problems: List[str] = []
    flags = {}
    for line in tools.psql("SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity FROM pg_class c "
                           "WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')", database):
        name, enabled, forced = line.split("|")
        flags[name] = (enabled, forced)
    policies = {tuple(line.split("|")) for line in tools.psql(
        "SELECT c.relname, p.polname FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid "
        "WHERE c.relnamespace = 'public'::regnamespace", database)}
    for table in PROTECTED_TABLES:
        if table not in flags:
            problems.append(f"{table}: the table is missing")
            continue
        if flags[table] != ("t", "t"):
            problems.append(f"{table}: row-level security is not enabled and forced")
        if (table, TENANT_POLICY) not in policies:
            problems.append(f"{table}: policy {TENANT_POLICY} is missing")
    if ("deadlines", COUNT_POLICY) not in policies:
        problems.append(f"deadlines: policy {COUNT_POLICY} is missing")
    for line in tools.psql("SELECT c.relname, r.rolname FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner "
                           "WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') "
                           "AND (r.rolsuper OR r.rolbypassrls)", database):
        table, owner = line.split("|")
        if table not in PROTECTED_TABLES:
            continue
        problems.append(f"{table} is owned by {owner}, a role that bypasses row-level security (the policies would not apply)")
    if not tools.psql("SELECT 1 FROM pg_extension WHERE extname = 'vector'", database):
        problems.append("the extension vector is not installed (the vector index needs it)")
    return problems


# ----------------------------------------------------------------------------- backup
def backup_postgres(destination: Path, tools: PgTools, clock: Clock = system_clock, *,
                    key: Optional[bytes] = None) -> ArchiveInfo:
    """Dump the whole database of the administrator's URL into a new archive, encrypted when a `key` is given (ADR 0022)."""
    require_administrator(tools)
    major = server_major(tools)
    backup.prepare_destination(destination)
    with tempfile.TemporaryDirectory(prefix=".backup-", dir=destination.parent) as work:
        dump = Path(work) / "dump.pgc"
        with dump.open("wb") as out:
            tools.dump(out)
        with dump.open("rb") as written:
            if written.read(len(DUMP_MAGIC)) != DUMP_MAGIC:
                raise BackupError("pg_dump wrote something that is not a pg_dump custom-format archive: nothing was saved")
        info = backup.write_archive(destination, "postgres", {DUMP_MEMBER: dump},
                                    {"server_major": major, "dump_format": "custom"}, clock, key=key)
    logger.info("backup_written kind=postgres archive=%s bytes=%s encrypted=%s", destination.name, info.size, info.encrypted)
    return info


# ----------------------------------------------------------------------------- restore
def restore_postgres(archive: Path, tools: PgTools, *, target_database: Optional[str], create_target: bool, replace: bool,
                     work_dir: Optional[Path] = None, key: Optional[bytes] = None, allow_unencrypted: bool = False) -> None:
    """Restore `archive` into `target_database` (default: the database of the URL). The application, the API and the workers
    must be stopped. Raises `BackupError` before anything is written for every refusal, and after the restore when row-level
    security is not intact."""
    database = tools.account.database if target_database is None else target_database
    quote_identifier(database)
    with backup.extracted_archive(archive, "postgres", work_dir, key=key, allow_unencrypted=allow_unencrypted) as ok:
        require_administrator(tools)
        dumped_on, here = int(ok.manifest.get("server_major", 0)), server_major(tools)
        if dumped_on > here:
            raise BackupError(f"the backup was taken on PostgreSQL {dumped_on} and this server is PostgreSQL {here}: a dump "
                              "is not restored to an older server")
        exists = database in tools.psql("SELECT datname FROM pg_database")
        if create_target and exists:
            raise BackupError(f"the database {database!r} already exists: nothing was changed. Name another one, or leave out "
                              "--create-target and restore into it (--replace if it holds tables)")
        if not create_target and not exists:
            raise BackupError(f"the database {database!r} does not exist: add --create-target to create it")
        if not create_target:
            held = tools.psql("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                              "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_toast%' "
                              "AND n.nspname NOT LIKE 'pg_temp%' AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')", database)
            if held != ["0"] and not replace:
                raise BackupError(f"the database {database!r} already holds tables: nothing was changed. Rehearse in a new "
                                  "database (--create-target), or add --replace to overwrite it")
        if create_target:
            tools.psql(f"CREATE DATABASE {quote_identifier(database)} TEMPLATE template0")      # a validated identifier
        with ok.path(DUMP_MEMBER).open("rb") as dump:
            tools.restore(dump, database, replace and not create_target)
    problems = verify_row_security(tools, database)
    if problems:
        raise BackupError("the data was restored but row-level security is not intact: do not start the application on it. "
                          + "; ".join(problems))
    logger.info("restore_done kind=postgres archive=%s database=%s row_security=ok", archive.name, database)
