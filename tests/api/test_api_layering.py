"""Layering guards for the API adapter (ADR 0002): `api/` talks to `app.services` and nothing else of `app`, and importing
it loads no model SDK, no vector store, no Streamlit and builds no context. Source scans plus one subprocess."""
import ast
import subprocess
import sys
from pathlib import Path
from typing import List, Set

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
API = ROOT / "api"
ALLOWED_APP_PREFIXES = ("app.services", "app.logging_config")
FORBIDDEN_THIRD_PARTY = ("streamlit", "google", "openai", "chromadb", "ollama", "celery", "sqlite3", "pandas", "worker")


def _imports(path: Path) -> Set[str]:
    out: Set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.add(node.module)
            out.update(f"{node.module}.{alias.name}" for alias in node.names)
    return out


def _files() -> List[Path]:
    return sorted(API.rglob("*.py"))


def _under(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


@pytest.mark.offline
def test_api_package_exists_with_routers():
    assert (API / "__init__.py").is_file() and (API / "routers" / "__init__.py").is_file()
    assert len(_files()) >= 10


@pytest.mark.offline
def test_api_imports_only_services_and_logging_config_from_app():
    offenders = [f"{p.relative_to(ROOT)}: {m}" for p in _files() for m in _imports(p)
                 if m.split(".")[0] == "app" and not any(_under(m, ok) for ok in ALLOWED_APP_PREFIXES)]
    assert offenders == []


@pytest.mark.offline
def test_api_has_no_repository_or_model_sdk_import():
    offenders = [f"{p.relative_to(ROOT)}: {m}" for p in _files() for m in _imports(p)
                 if any(_under(m, bad) for bad in FORBIDDEN_THIRD_PARTY)]
    assert offenders == []


@pytest.mark.offline
def test_routers_never_reach_repositories_or_the_vector_index():
    src = "\n".join(p.read_text(encoding="utf-8") for p in (API / "routers").glob("*.py"))
    for forbidden in (".repos.", ".index.", ".embedder", ".answers.", ".extract_fn", "sqlite", "chroma"):
        assert forbidden not in src, forbidden


@pytest.mark.offline
def test_importing_api_main_loads_no_sdk_and_builds_no_context():
    code = "\n".join([
        "import sys, api.main as m",
        "print(sorted(n for n in ('streamlit', 'google.genai', 'chromadb') if n in sys.modules))",
        "print(m.app.state.base_context.__name__)",
    ])
    res = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r})\n{code}"],
                         cwd=str(ROOT), capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert res.stdout.split("\n")[0].strip() == "[]"


@pytest.mark.offline
def test_field_status_literal_equals_the_domain_enum():
    from typing import get_args

    from api.schemas import FieldStatusName
    from app.domain.models import FieldStatus
    assert set(get_args(FieldStatusName)) == {s.value for s in FieldStatus}
