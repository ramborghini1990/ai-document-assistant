"""Layering guards for Prep Step 5 (ADR 0001): services are free of presentation and model SDKs, and only
`adapters.py` reaches the legacy model / vector / SQLite helpers. Source scans: they need no Streamlit and no network."""
import ast
import subprocess
import sys
from pathlib import Path
from typing import List, Set

import pytest

ROOT = Path(__file__).resolve().parent.parent
SERVICES = ROOT / "app" / "services"
UI_FILE = ROOT / "app" / "ui" / "streamlit_app.py"

PRESENTATION_AND_SDKS = ("streamlit", "fastapi", "celery", "google", "openai", "httpx", "ollama", "chromadb",
                         "app.ui", "worker")
ADAPTER_ONLY = ("app.ai.gemini", "app.rag.vectorstore", "app.rag.retriever", "app.rag.embeddings",
                "app.rag.loader", "app.database", "app.extraction.extractor")


def imported_modules(path: Path) -> Set[str]:
    out: Set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.add(node.module)
            out.update(f"{node.module}.{alias.name}" for alias in node.names)
    return out


def _matches(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


def service_files() -> List[Path]:
    return sorted(p for p in SERVICES.glob("*.py"))


@pytest.mark.offline
def test_services_import_no_presentation_or_model_sdk():
    offenders = [f"{p.name}: {m}" for p in service_files() for m in imported_modules(p)
                 if any(_matches(m, bad) for bad in PRESENTATION_AND_SDKS)]
    assert offenders == []


@pytest.mark.offline
def test_only_adapters_reach_the_legacy_model_vector_and_sqlite_helpers():
    composition = {"adapters.py", "bootstrap.py"}          # bootstrap is the composition root (runs init_db)
    offenders = [f"{p.name}: {m}" for p in service_files() if p.name not in composition
                 for m in imported_modules(p) if any(_matches(m, bad) for bad in ADAPTER_ONLY)]
    assert offenders == []


@pytest.mark.offline
def test_services_do_not_import_ui():
    offenders = [p.name for p in service_files() if any(_matches(m, "app.ui") for m in imported_modules(p))]
    assert offenders == []


@pytest.mark.offline
def test_importing_services_loads_neither_streamlit_nor_a_model_or_vector_sdk():
    code = "\n".join([
        "import sys, importlib, pkgutil, app.services as s",
        "for m in pkgutil.iter_modules(s.__path__):",
        "    importlib.import_module('app.services.' + m.name)",
        "print(sorted(n for n in ('streamlit', 'google.genai', 'chromadb') if n in sys.modules))",
    ])
    res = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "[]"


# ----------------------------------------------------------------------------- the Streamlit module
UI_ALLOWED_PREFIXES = ("app.ui", "app.services", "app.logging_config")
LEGACY_SESSION_KEYS = ("extracted_data", "reviewed_data", "indexed_documents", "company_profile", "routing_plan",
                       "platform_xlsx", "platform_docx")


@pytest.mark.offline
def test_the_ui_imports_only_ui_and_services():
    offenders = sorted(f"{p.name}: {m}" for p in UI_FILE.parent.glob("*.py") for m in imported_modules(p)
                       if m.split(".")[0] == "app" and not any(_matches(m, ok) for ok in UI_ALLOWED_PREFIXES))
    assert offenders == []


@pytest.mark.offline
def test_the_ui_verifies_no_token_itself():
    """Signature and claim checks stay in `app/auth` behind `app/services/auth` (ADR 0013)."""
    offenders = [p.name for p in UI_FILE.parent.glob("*.py")
                 if any(_matches(m, bad) for m in imported_modules(p) for bad in ("jwt", "authlib"))]
    assert offenders == []


@pytest.mark.offline
def test_streamlit_app_keeps_no_working_state_in_the_session():
    src = UI_FILE.read_text(encoding="utf-8")
    assert [k for k in LEGACY_SESSION_KEYS if k in src] == []
    for forbidden in ("sqlite3", "chromadb", "google.genai", "dataframe_to_records", "run_batch_extraction"):
        assert forbidden not in src
