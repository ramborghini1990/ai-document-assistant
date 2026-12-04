"""Dependencies point down only (CLAUDE.md §3): the domain and storage packages never import the services."""
import ast
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parent.parent / "app"
LOWER_LAYERS = ("domain", "auth", "storage", "extraction", "alerts", "reporting", "rag")
#: Entry points that live in a lower package and therefore go through the services (ADR 0004).
ENTRY_POINTS = {"alerts/run.py"}


def _imports(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


@pytest.mark.offline
def test_only_the_declared_entry_points_import_the_services():
    found = {path.relative_to(APP).as_posix()
             for layer in LOWER_LAYERS for path in (APP / layer).rglob("*.py")
             if any(name == "app.services" or name.startswith("app.services.") for name in _imports(path))}
    assert found == ENTRY_POINTS
