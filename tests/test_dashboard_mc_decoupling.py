from __future__ import annotations

import ast
import importlib
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PAGES_DIR = REPO_ROOT / "lib" / "dashboard_pages"
PAGES_PKG = ("lib", "dashboard_pages")

LEGACY_MODULES = frozenset({"system", "efficiency", "settings", "evals", "ticket_detail"})
DECOUPLED_MODULES = ("machine", "story", "report")
TOUCHED_MODULES = (
    "lib.dashboard_pages.machine", "lib.dashboard_pages.system",
    "lib.dashboard_pages.story", "lib.dashboard_pages.ticket_detail",
    "lib.dashboard_pages.report", "lib.dashboard_pages.evals",
    "lib.dashboard_pages.efficiency", "lib.dashboard_page",
)
SYSTEM_REEXPORTS = (
    "_LOG_KINDS", "_log_kinds", "_ANCHOR", "_matrix_key",
    "_valid_anchor", "_BROKEN_STATES", "broken_items", "_no_waiter_text",
)
TICKET_DETAIL_REEXPORTS = ("PANELS", "_no_ticket")


def _legacy_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = tuple(alias.name.split("."))
                if parts[:2] == PAGES_PKG and len(parts) >= 3 and parts[2] in LEGACY_MODULES:
                    found.append(f"L{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = tuple(node.module.split(".")) if node.module else ()
            if node.level == 0:
                base = mod
            elif node.level - 1 <= len(PAGES_PKG):
                base = PAGES_PKG[: len(PAGES_PKG) - (node.level - 1)] + mod
            else:
                continue
            if base[:2] == PAGES_PKG and len(base) >= 3 and base[2] in LEGACY_MODULES:
                found.append(f"L{node.lineno}: from {'.' * node.level}{node.module or ''} import ...")
            elif base == PAGES_PKG:
                for alias in node.names:
                    if alias.name in LEGACY_MODULES:
                        found.append(f"L{node.lineno}: from {'.' * node.level}{node.module or ''} import {alias.name}")
    return found


@pytest.mark.parametrize("mod", DECOUPLED_MODULES)
def test_no_legacy_imports(mod: str) -> None:
    hits = _legacy_imports(PAGES_DIR / f"{mod}.py")
    assert hits == [], f"{mod}.py imports legacy modules: {hits}"


@pytest.mark.parametrize("module", TOUCHED_MODULES)
def test_fresh_import(module: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, f"import {module} failed:\n{proc.stderr}"


@pytest.mark.parametrize(("legacy_name", "owner_name", "symbols"), [
    pytest.param("system", "machine", SYSTEM_REEXPORTS, id="system-machine"),
    pytest.param("ticket_detail", "story", TICKET_DETAIL_REEXPORTS, id="ticket_detail-story"),
])
def test_reexport_identity(legacy_name: str, owner_name: str, symbols: tuple[str, ...]) -> None:
    legacy = importlib.import_module(f"lib.dashboard_pages.{legacy_name}")
    owner = importlib.import_module(f"lib.dashboard_pages.{owner_name}")
    for name in symbols:
        assert hasattr(owner, name), f"{owner_name} missing {name}"
        assert getattr(legacy, name) is getattr(owner, name), f"{legacy_name}.{name} is not {owner_name}.{name}"
