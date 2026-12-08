"""Tests for scripts/codemods/rewrite_imports.py."""

from __future__ import annotations

from pathlib import Path

from scripts.codemods.rewrite_imports import main, rewrite_source


def test_rewrites_whole_from_import_preserving_aliases_and_comments() -> None:
    src = (
        "# keep header\n"
        "from lib.dashboard import redact as r, redact_key_blocks  # inline\n"
        "x = r('a')\n"
    )
    out, changed = rewrite_source(src, old_module="lib.dashboard", new_module="lib.redact")
    assert changed is True
    assert "from lib.redact import redact as r, redact_key_blocks  # inline" in out
    assert "# keep header" in out


def test_splits_partial_from_import_moving_only_selected_names() -> None:
    src = "from lib.dashboard import DashboardError, redact\n"
    out, changed = rewrite_source(
        src, old_module="lib.dashboard", new_module="lib.redact", names=["redact"]
    )
    assert changed is True
    assert out == "from lib.dashboard import DashboardError\nfrom lib.redact import redact\n"


def test_leaves_unrelated_imports_and_strings_untouched() -> None:
    src = 'MSG = "from lib.dashboard import redact"\nfrom lib.other import redact\n'
    out, changed = rewrite_source(src, old_module="lib.dashboard", new_module="lib.redact")
    assert changed is False
    assert out == src


def test_cli_dry_run_check_and_apply(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text("from lib.old import foo, bar\n", encoding="utf-8")
    assert main(["--from", "lib.old", "--to", "lib.new", "--names", "foo", "--check", str(sample)]) == 1
    assert sample.read_text(encoding="utf-8") == "from lib.old import foo, bar\n"
    assert main(["--from", "lib.old", "--to", "lib.new", "--names", "foo", "--apply", str(sample)]) == 0
    assert sample.read_text(encoding="utf-8") == "from lib.old import bar\nfrom lib.new import foo\n"
    assert main(["--from", "lib.old", "--to", "lib.new", "--names", "foo", "--check", str(sample)]) == 0


def test_move_check_unused_exports_reports_zero_and_test_only_callers(tmp_path: Path, capsys) -> None:
    import subprocess
    from scripts.move_check import report_unused_exports

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "lib").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "lib" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "lib" / "core.py").write_text("A = 1\nB = 2\nC = 3\n", encoding="utf-8")
    (tmp_path / "lib" / "facade.py").write_text("from lib.core import A, B, C\n", encoding="utf-8")
    (tmp_path / "lib" / "prod.py").write_text("from lib.facade import A\n_ = A\n", encoding="utf-8")
    (tmp_path / "tests" / "test_facade.py").write_text("from lib.facade import B\n_ = B\n", encoding="utf-8")
    assert report_unused_exports(tmp_path, "lib.facade") is True
    out = capsys.readouterr().out
    assert "unused-export (no callers): lib.facade.C" in out
    assert "unused-export (tests only): lib.facade.B" in out
    assert "lib.facade.A" not in out
    assert "3 re-exports, 1 unreferenced, 1 test-only" in out
