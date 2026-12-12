from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

from lib.policy_tree import PolicyContext, load_policy_context

FRONT = "---\nversion: 1\n---\n"
SECTION = "Never touch prod.\n### sub\nKeep this.\n##Foo stays\n"
DOC = f"{FRONT}# Title\n\n## RISK & invariants\n{SECTION}## Other\nDrop this.\n"


def test_extracts_section_case_insensitive_until_next_h2():
    ctx = load_policy_context(Path("/nonexistent"), factory_md_text=DOC)
    assert ctx == PolicyContext(text=SECTION.strip(), sources=("factory.md",), truncated=False)


def test_reads_factory_md_from_repo_root_when_text_not_given(tmp_path):
    (tmp_path / "factory.md").write_text(DOC, encoding="utf-8")
    assert load_policy_context(tmp_path).text == SECTION.strip()


def test_given_text_wins_over_file(tmp_path):
    (tmp_path / "factory.md").write_text(DOC, encoding="utf-8")
    ctx = load_policy_context(tmp_path, factory_md_text="## Risk & Invariants\nfrom text\n")
    assert ctx.text == "from text"


def test_heading_with_suffix_is_not_matched():
    text = "## Risk & Invariants (draft)\nbody\n"
    assert load_policy_context(Path("/nonexistent"), factory_md_text=text) == PolicyContext()


def test_symlinked_factory_md_is_skipped(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "real.md"
    target.write_text(DOC, encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "factory.md").symlink_to(target)
    assert load_policy_context(repo) == PolicyContext()


def test_directory_named_factory_md_is_skipped(tmp_path):
    (tmp_path / "factory.md").mkdir()
    assert load_policy_context(tmp_path) == PolicyContext()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs mkfifo")
@pytest.mark.timeout(10)
def test_fifo_factory_md_is_skipped_without_blocking(tmp_path):
    os.mkfifo(tmp_path / "factory.md")
    assert load_policy_context(tmp_path) == PolicyContext()


def test_budget_clips_at_utf8_boundary_and_marks_truncated():
    text = "## Risk & Invariants\nabcé…€\n"
    full = len("abcé…€".encode())
    ctx = load_policy_context(Path("/nonexistent"), factory_md_text=text, max_bytes=full - 1)
    assert len(ctx.text.encode()) <= full - 1
    assert ctx.text == "abcé…"
    assert ctx.truncated is True
    assert ctx.sources == ("factory.md",)


def test_budget_cut_inside_first_multibyte_char():
    ctx = load_policy_context(Path("/nonexistent"), factory_md_text="## Risk & Invariants\n€\n", max_bytes=2)
    assert ctx == PolicyContext(text="", sources=(), truncated=True)


def test_exact_fit_is_not_truncated():
    ctx = load_policy_context(
        Path("/nonexistent"), factory_md_text="## Risk & Invariants\nabcé\n", max_bytes=len("abcé".encode())
    )
    assert ctx == PolicyContext(text="abcé", sources=("factory.md",), truncated=False)


def test_zero_budget_with_section_is_truncated_and_sourceless():
    ctx = load_policy_context(Path("/nonexistent"), factory_md_text=DOC, max_bytes=0)
    assert ctx == PolicyContext(text="", sources=(), truncated=True)


def test_negative_max_bytes_raises():
    with pytest.raises(ValueError):
        load_policy_context(Path("/nonexistent"), factory_md_text=DOC, max_bytes=-1)


def test_no_section_returns_empty():
    assert load_policy_context(Path("/nonexistent"), factory_md_text=f"{FRONT}## Other\nx\n") == PolicyContext()


def test_empty_section_returns_empty():
    text = "## Risk & Invariants\n\n## Other\nx\n"
    assert load_policy_context(Path("/nonexistent"), factory_md_text=text) == PolicyContext()


def test_missing_factory_md_returns_empty(tmp_path):
    assert load_policy_context(tmp_path) == PolicyContext()


def test_nonexistent_repo_root_returns_empty(tmp_path):
    assert load_policy_context(tmp_path / "missing") == PolicyContext()


def test_non_utf8_factory_md_returns_empty(tmp_path):
    (tmp_path / "factory.md").write_bytes(b"## Risk & Invariants\n\xff\xfe\n")
    assert load_policy_context(tmp_path) == PolicyContext()


def test_text_without_front_matter_still_parses():
    ctx = load_policy_context(Path("/nonexistent"), factory_md_text="## Risk & Invariants\nrule\n")
    assert ctx.text == "rule"


def test_module_is_pure():
    source = Path(__file__).resolve().parents[1] / "lib" / "policy_tree.py"
    names = []
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
    banned = ("lib.dashboard", "lib.dispatch", "urllib", "http", "socket", "requests", "subprocess")
    assert names
    assert not [name for name in names if name.startswith(banned)]


def test_heading_inside_fenced_code_does_not_start_section():
    text = "## Context\n~~~md\n## Risk & Invariants\nExample only\n~~~\n"
    assert load_policy_context(Path("/nonexistent"), factory_md_text=text) == PolicyContext()


def test_real_section_after_fenced_example_heading_is_used():
    text = "## Context\n```md\n## Risk & Invariants\nExample only\n```\n## Risk & Invariants\nKeep backups.\n"
    assert load_policy_context(Path("/nonexistent"), factory_md_text=text).text == "Keep backups."


def test_heading_inside_fenced_code_does_not_end_section():
    body = "Run this:\n```sh\n## not a heading\necho ok\n```\nAfter."
    text = f"## Risk & Invariants\n{body}\n## Other\nDrop.\n"
    assert load_policy_context(Path("/nonexistent"), factory_md_text=text).text == body


def test_heading_inside_blockquote_or_indented_code_is_ignored():
    text = "> ## Risk & Invariants\n> quoted\n\n    ## Risk & Invariants\n    code\n"
    assert load_policy_context(Path("/nonexistent"), factory_md_text=text) == PolicyContext()


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_setext_heading_does_not_end_section(tmp_path, newline):
    body = "Keep backups.\n\nRestore checks\n---\nRequire restore tests."
    text = f"## Risk & Invariants\n{body}\n## Next\nIgnore\n"
    assert load_policy_context(Path("/nonexistent"), factory_md_text=text).text == body
    (tmp_path / "factory.md").write_bytes(text.replace("\n", newline).encode("utf-8"))
    assert load_policy_context(tmp_path).text == body


def test_setext_heading_does_not_start_section():
    text = "Risk & Invariants\n---\nNot a policy.\n"
    assert load_policy_context(Path("/nonexistent"), factory_md_text=text) == PolicyContext()
