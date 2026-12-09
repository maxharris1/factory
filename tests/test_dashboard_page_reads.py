"""The System, Efficiency, Evals and Settings page tests read one page with render_page.

render_pages(snapshot)[name] breaks once a page leaves lib.dashboard_page.PAGES, so these
tests and the shared helpers that render a named page must not index the full page set.
"""

import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parent
FILES = (
    "dashboard_test_support.py",
    "test_dashboard_routing_editor.py",
    "test_dashboard_routing_panel.py",
    "test_dashboard_efficiency.py",
    "test_dashboard_telemetry.py",
    "test_dashboard_report.py",
    "test_dashboard_settings.py",
    "test_dashboard_mc_accounts.py",
    "test_settings_apply.py",
)
PAGES = {"health.html", "efficiency.html", "evals.html", "settings.html"}
NAMED_PAGE_HELPERS = {"_run_page", "_assert_slot_telemetry", "_page_with_status_stub", "settings_run"}


def _is_render_pages(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "render_pages"


def test_named_pages_are_not_read_from_render_pages():
    hits = []
    for name in FILES:
        tree = ast.parse((TESTS / name).read_text(), filename=name)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Subscript)
                and _is_render_pages(node.value)
                and isinstance(node.slice, ast.Constant)
                and node.slice.value in PAGES
            ):
                hits.append(f"{name}:{node.lineno}")
    assert hits == []


def test_named_page_helpers_render_one_page():
    tree = ast.parse((TESTS / "dashboard_test_support.py").read_text())
    helpers = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in NAMED_PAGE_HELPERS}
    assert set(helpers) == NAMED_PAGE_HELPERS
    hits = [f"{name}:{node.lineno}" for name, fn in helpers.items() for node in ast.walk(fn) if _is_render_pages(node)]
    assert hits == []
