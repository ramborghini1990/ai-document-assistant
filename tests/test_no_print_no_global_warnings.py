"""Static guards for app/: no print() calls and no blanket warning suppression.

AST based, so docstrings and comments mentioning print() never trigger a false positive.
"""
import ast
import subprocess
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
APP_DIR = ROOT_DIR / "app"


def _app_files():
    return sorted(p for p in APP_DIR.rglob("*.py") if "__pycache__" not in p.parts)


def _calls(tree):
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)]


def _is_ignore_all(call: ast.Call) -> bool:
    """warnings.filterwarnings("ignore") / simplefilter("ignore") with no category and no module."""
    func = call.func
    if not (isinstance(func, ast.Attribute) and func.attr in {"filterwarnings", "simplefilter"}):
        return False
    if not (isinstance(func.value, ast.Name) and func.value.id == "warnings"):
        return False
    action = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "action"), None)
    if not (isinstance(action, ast.Constant) and action.value == "ignore"):
        return False
    narrowed_kw = {"category", "module", "message", "lineno"}
    # any 2nd positional argument is a message (filterwarnings) or category (simplefilter): already narrowed
    return len(call.args) < 2 and not any(k.arg in narrowed_kw for k in call.keywords)


def test_app_files_are_discovered():
    assert len(_app_files()) > 20


def test_no_print_calls_in_app():
    offenders = []
    for path in _app_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders += [f"{path.relative_to(APP_DIR.parent).as_posix()}:{c.lineno}" for c in _calls(tree)
                      if isinstance(c.func, ast.Name) and c.func.id == "print"]
    assert not offenders, f"print() in app code, use logging.getLogger(__name__): {offenders}"


def test_no_blanket_warning_suppression_in_app():
    offenders = []
    for path in _app_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders += [f"{path.relative_to(APP_DIR.parent).as_posix()}:{c.lineno}" for c in _calls(tree) if _is_ignore_all(c)]
    assert not offenders, f"blanket warnings ignore (narrow it by category/module/message): {offenders}"


def test_blanket_suppression_detector_flags_the_old_pattern_and_spares_narrow_filters():
    def calls(src):
        return [c for c in _calls(ast.parse(src))]

    assert any(_is_ignore_all(c) for c in calls('import warnings\nwarnings.filterwarnings("ignore")'))
    assert any(_is_ignore_all(c) for c in calls('import warnings\nwarnings.simplefilter("ignore")'))
    assert not any(_is_ignore_all(c) for c in calls(
        'import warnings\nwarnings.filterwarnings("ignore", category=DeprecationWarning, module="chromadb")'))
    assert not any(_is_ignore_all(c) for c in calls('import warnings\nwarnings.filterwarnings("ignore", message="x")'))
    assert not any(_is_ignore_all(c) for c in calls('import warnings\nwarnings.filterwarnings("error")'))


def test_importing_gemini_does_not_mutate_warning_filters():
    """Fresh interpreter: a reload in-process cannot tell, because the filter may already be installed."""
    code = (
        "import sys, warnings; sys.path.insert(0, sys.argv[1]); before = list(warnings.filters);"
        "import app.ai.gemini; after = list(warnings.filters);"
        "added = [f for f in after if f not in before];"
        "sys.exit(1 if any(f[0] == 'ignore' and f[2] is Warning and f[3] is None for f in added) else 0)"
    )
    res = subprocess.run([sys.executable, "-c", code, str(ROOT_DIR)], capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
