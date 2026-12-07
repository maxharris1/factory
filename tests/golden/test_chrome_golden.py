from __future__ import annotations

import importlib
from pathlib import Path
from types import ModuleType
from unittest import mock

import pytest

from lib.dashboard_pages import mc_shell, shell
from tests.golden.pages import PAGE_FILES, render, sha, snapshots, split

CHROME = (
    (shell, "_topbar"),
    (shell, "_band"),
    (shell, "_attention_strip"),
    (mc_shell, "_statusline"),
)


def moved_files(root: Path, mod: ModuleType, name: str) -> set[str]:
    cases = snapshots(root)
    real = getattr(mod, name)
    moved = set()
    with mock.patch.object(mod, name, lambda *args: real(*args) + "<i>changed</i>"):
        for case, snapshot in cases.items():
            pages = render(snapshot)
            for page, stem in PAGE_FILES.items():
                html = pages[page]
                golden = importlib.import_module(f"tests.golden.{stem}").GOLDEN
                if sha(split(html)["chrome"]) != golden[f"{case}/chrome"]:
                    moved.add(stem)
    return moved


@pytest.mark.parametrize(("mod", "name"), CHROME, ids=[name for _, name in CHROME])
def test_a_shell_chrome_change_moves_every_page_golden_file(tmp_path: Path, mod: ModuleType, name: str) -> None:
    assert moved_files(tmp_path, mod, name) == set(PAGE_FILES.values())
