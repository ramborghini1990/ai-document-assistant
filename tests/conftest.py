"""
Pytest global configuration and fixtures.
Ensures clean database isolation and project root path injection.
"""
import os
import sys
import tempfile
from pathlib import Path
import pytest

# تضمین قرارگیری ریشه پروژه در sys.path
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.database.database import init_db
from app.alerts.store import ensure_alert_tables


@pytest.fixture(autouse=True)
def clean_auth_env(monkeypatch):
    """`AUTH_*` from the shell or `.env` must never decide how the suite authenticates (ADR 0009)."""
    for name in [n for n in os.environ if n.startswith("AUTH_")]:
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def no_project_env_file(monkeypatch, tmp_path):
    """The backup tool refuses to start when the project's `.env` holds a backup secret (ADR 0019, 0022): a developer's own `.env`
    must not decide a test, so the tool looks at a file that does not exist unless a test points it somewhere else."""
    from app.storage import backup_cli

    monkeypatch.setattr(backup_cli, "ENV_FILE", tmp_path / "no-such.env")


@pytest.fixture(autouse=True)
def isolated_database(monkeypatch):
    """
    فیکسچر خودکار: برای تمام تست‌ها یک پایگاه داده موقت و ایزوله در حافظه/تمپ می‌سازد
    تا دیتابیس اصلی پروژه (assistant.db) هرگز دستکاری یا آلوده نشود.
    """
    from app.storage.schema import ensure_storage_tables   # local import: keeps the legacy E402 count unchanged

    temp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    temp_db.close()

    monkeypatch.setenv("ASSISTANT_DB_PATH", temp_db.name)
    # a DATABASE_URL from the shell or `.env` must never point the suite at a real server
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("CHROMA_SERVER_URL", raising=False)      # nor at a real vector server
    for name in ("BACKUP_ENCRYPTION_KEY", "BACKUP_ENCRYPTION_KEY_FILE", "BACKUP_RETENTION_DAYS", "BACKUP_RETENTION_COUNT",
                 "BACKUP_OFFSITE_REMOTE"):                      # a backup setting of the shell must not decide a test (ADR 0022)
        monkeypatch.delenv(name, raising=False)
    init_db()
    ensure_alert_tables()
    ensure_storage_tables()

    yield temp_db.name

    if os.path.exists(temp_db.name):
        try:
            os.remove(temp_db.name)
        except PermissionError:
            pass