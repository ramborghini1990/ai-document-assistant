"""The Streamlit pages must show a model quota refusal as a message, never as a crashed script (ADR 0021)."""
import ast
from pathlib import Path

import pytest

UI = Path(__file__).resolve().parent.parent / "app" / "ui" / "streamlit_app.py"
EXTRACTION_CALLS = {"run_manual_extraction", "run_pipeline_extraction"}


def _calls(node):
    return {n.func.id for n in ast.walk(node) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}


@pytest.mark.offline
def test_every_extraction_call_of_the_ui_handles_a_quota_refusal():
    tree = ast.parse(UI.read_text(encoding="utf-8"))
    guarded = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        used = set().union(*(_calls(stmt) for stmt in node.body)) & EXTRACTION_CALLS
        names = {n.id for h in node.handlers if h.type is not None for n in ast.walk(h.type) if isinstance(n, ast.Name)}
        if used and ("QuotaExceeded" in names or "Exception" in names):
            guarded |= used
    assert guarded == EXTRACTION_CALLS
