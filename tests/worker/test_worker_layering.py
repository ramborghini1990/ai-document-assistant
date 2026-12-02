"""Layering guards for `worker/` (CLAUDE.md §3, ADR 0003): it reaches the system only through `app.services`, and only
`worker/` may import Celery. Source scans: they need no broker."""
import ast
import sys
from pathlib import Path
from typing import List, Set

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
WORKER = ROOT / "worker"
ALLOWED_APP = ("app.services", "app.logging_config")
ALLOWED_THIRD_PARTY = {"celery", "kombu"}
SCANNED_OUTSIDE = [ROOT / "api", ROOT / "app"]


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
    return sorted(WORKER.rglob("*.py"))


def _under(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


@pytest.mark.offline
def test_the_worker_package_exists_with_its_modules():
    assert {p.name for p in _files()} >= {"__init__.py", "celery_app.py", "queue.py", "tasks.py"}


@pytest.mark.offline
def test_worker_imports_only_services_logging_config_stdlib_celery_and_itself():
    stdlib = set(sys.stdlib_module_names)
    offenders = []
    for path in _files():
        for module in _imports(path):
            top = module.split(".")[0]
            if top == "app":
                ok = any(_under(module, allowed) for allowed in ALLOWED_APP)
            else:
                ok = top in stdlib or top in ALLOWED_THIRD_PARTY or top in {"worker", "__future__"}
            if not ok:
                offenders.append(f"{path.relative_to(ROOT)}: {module}")
    assert offenders == []


@pytest.mark.offline
def test_worker_has_no_repository_sql_or_model_access():
    src = "\n".join(p.read_text(encoding="utf-8") for p in _files())
    for forbidden in (".repos.", ".index.", ".embedder", ".answers.", ".extract_fn", "sqlite", "chroma", "genai"):
        assert forbidden not in src, forbidden


@pytest.mark.offline
def test_nothing_outside_worker_imports_celery_or_worker_statically():
    offenders = []
    for base in SCANNED_OUTSIDE:
        for path in sorted(base.rglob("*.py")):
            for module in _imports(path):
                if _under(module, "celery") or _under(module, "kombu") or _under(module, "redis") or _under(module, "worker"):
                    offenders.append(f"{path.relative_to(ROOT)}: {module}")
    assert offenders == []


@pytest.mark.offline
def test_bootstrap_loads_the_worker_only_by_name_and_only_for_the_celery_backend():
    src = (ROOT / "app" / "services" / "bootstrap.py").read_text(encoding="utf-8")
    assert src.count('import_module("worker.queue")') == 1
    assert 'if backend == "celery":' in src
