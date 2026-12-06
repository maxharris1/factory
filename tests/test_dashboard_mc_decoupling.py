from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGES = ROOT / "lib" / "dashboard_pages"

LEGACY = {"report": ("efficiency", "evals")}

FRESH_IMPORTS = (
    "lib.dashboard_pages.report",
    "lib.dashboard_pages.evals",
    "lib.dashboard_pages.efficiency",
    "lib.dashboard_page",
)


def _imported_pages(module: str) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse((PAGES / f"{module}.py").read_text())):
        if isinstance(node, ast.ImportFrom) and node.module == "lib.dashboard_pages":
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("lib.dashboard_pages."):
            found.add(node.module.rsplit(".", 1)[1])
        elif isinstance(node, ast.Import):
            found |= {alias.name.rsplit(".", 1)[1] for alias in node.names
                      if alias.name.startswith("lib.dashboard_pages.")}
    return found


@pytest.mark.parametrize(("module", "legacy"), LEGACY.items())
def test_a_mission_control_module_imports_no_legacy_page(module: str, legacy: tuple[str, ...]) -> None:
    assert _imported_pages(module) & set(legacy) == set()


@pytest.mark.parametrize("module", FRESH_IMPORTS)
def test_each_page_module_imports_in_a_fresh_interpreter(module: str) -> None:
    result = subprocess.run([sys.executable, "-c", f"import {module}"], cwd=ROOT,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
