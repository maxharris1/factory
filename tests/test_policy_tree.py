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


def _policy(root: Path, rel: str, text: str) -> None:
    path = root / rel / "POLICY.md" if rel else root / "POLICY.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_policy_files_root_to_leaf_deduplicated_after_root_section(tmp_path):
    (tmp_path / "factory.md").write_text("## Risk & Invariants\nroot rule\n", encoding="utf-8")
    for rel in ("", "lib", "lib/b", "lib/a", "docs", "lib/a/deep"):
        _policy(tmp_path, rel, f"{rel or 'top'} rule\n")
    changed = ["lib/b/x.py", "lib/a/deep/y.py", "./lib/a/z.py", "docs/readme.md", "lib/b/x.py"]
    ctx = load_policy_context(tmp_path, changed)
    assert ctx.sources == (
        "factory.md",
        "POLICY.md",
        "docs/POLICY.md",
        "lib/POLICY.md",
        "lib/a/POLICY.md",
        "lib/b/POLICY.md",
        "lib/a/deep/POLICY.md",
    )
    assert ctx.text == "\n\n".join(
        ["root rule", "top rule", "docs rule", "lib rule", "lib/a rule", "lib/b rule", "lib/a/deep rule"]
    )
    assert ctx.truncated is False
    assert load_policy_context(tmp_path, list(reversed(changed))) == ctx


def test_sibling_and_descendant_policy_not_on_ancestry_is_ignored(tmp_path):
    for rel in ("lib", "lib/sub", "other"):
        _policy(tmp_path, rel, f"{rel} rule\n")
    ctx = load_policy_context(tmp_path, ["lib/x.py"])
    assert ctx == PolicyContext(text="lib rule", sources=("lib/POLICY.md",), truncated=False)


def test_no_changed_files_reads_no_policy_files(tmp_path):
    _policy(tmp_path, "", "top rule\n")
    assert load_policy_context(tmp_path) == PolicyContext()


def test_rejects_dotdot_absolute_and_empty_paths(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _policy(tmp_path, "", "outside rule\n")
    _policy(tmp_path, "sib", "sibling rule\n")
    _policy(repo, "lib", "lib rule\n")
    changed = [
        "../x.py",
        "../sib/x.py",
        "lib/../../sib/x.py",
        f"{tmp_path}/sib/x.py",
        "/x.py",
        "",
        "lib/\0x.py",
        "lib/ok.py",
    ]
    ctx = load_policy_context(repo, changed)
    assert ctx == PolicyContext(text="lib rule", sources=("lib/POLICY.md",), truncated=False)


def test_symlinked_policy_file_outside_root_is_skipped(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("outside rule\n", encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / "lib").mkdir(parents=True)
    (repo / "lib" / "POLICY.md").symlink_to(outside / "secret.md")
    (repo / "POLICY.md").symlink_to(outside / "secret.md")
    assert load_policy_context(repo, ["lib/x.py"]) == PolicyContext()


def test_symlinked_directory_is_not_traversed(tmp_path):
    outside = tmp_path / "outside"
    _policy(outside, "", "outside rule\n")
    _policy(outside, "inner", "inner rule\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "linked").symlink_to(outside, target_is_directory=True)
    assert load_policy_context(repo, ["linked/x.py", "linked/inner/y.py"]) == PolicyContext()


@pytest.mark.parametrize("payload", [b"bin\x00ary rule\n", b"bad \xff\xfe utf8\n"])
def test_binary_or_non_utf8_policy_is_skipped(tmp_path, payload):
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "POLICY.md").write_bytes(payload)
    _policy(tmp_path, "lib/a", "a rule\n")
    ctx = load_policy_context(tmp_path, ["lib/a/x.py"])
    assert ctx == PolicyContext(text="a rule", sources=("lib/a/POLICY.md",), truncated=False)


def test_non_regular_policy_and_missing_dirs_are_skipped(tmp_path):
    (tmp_path / "lib" / "POLICY.md").mkdir(parents=True)
    assert load_policy_context(tmp_path, ["lib/x.py", "gone/dir/y.py"]) == PolicyContext()


def test_budget_fills_root_section_then_shallowest_and_clips_at_utf8_boundary(tmp_path):
    (tmp_path / "factory.md").write_text("## Risk & Invariants\nroot\n", encoding="utf-8")
    _policy(tmp_path, "a", "shallow\n")
    _policy(tmp_path, "a/b", "deep é€\n")
    _policy(tmp_path, "a/b/c", "deepest\n")
    full = load_policy_context(tmp_path, ["a/b/c/x.py"])
    assert full.text == "root\n\nshallow\n\ndeep é€\n\ndeepest"
    limit = len("root\n\nshallow\n\ndeep é€".encode()) - 1
    ctx = load_policy_context(tmp_path, ["a/b/c/x.py"], max_bytes=limit)
    assert ctx == PolicyContext(
        text="root\n\nshallow\n\ndeep é",
        sources=("factory.md", "a/POLICY.md", "a/b/POLICY.md"),
        truncated=True,
    )
    assert len(ctx.text.encode()) <= limit


def test_budget_ending_on_separator_drops_next_source(tmp_path):
    (tmp_path / "factory.md").write_text("## Risk & Invariants\nroot\n", encoding="utf-8")
    _policy(tmp_path, "a", "shallow\n")
    ctx = load_policy_context(tmp_path, ["a/x.py"], max_bytes=len("root\n\n"))
    assert ctx == PolicyContext(text="root", sources=("factory.md",), truncated=True)


def test_budget_exact_fit_across_files_is_not_truncated(tmp_path):
    _policy(tmp_path, "", "top\n")
    _policy(tmp_path, "a", "é\n")
    ctx = load_policy_context(tmp_path, ["a/x.py"], max_bytes=len("top\n\né".encode()))
    assert ctx == PolicyContext(text="top\n\né", sources=("POLICY.md", "a/POLICY.md"), truncated=False)


def test_no_section_and_no_policy_returns_empty(tmp_path):
    (tmp_path / "factory.md").write_text(f"{FRONT}## Other\nx\n", encoding="utf-8")
    (tmp_path / "lib").mkdir()
    assert load_policy_context(tmp_path, ["lib/x.py", "missing/y.py", "z.py"]) == PolicyContext()
    assert load_policy_context(tmp_path / "absent", ["lib/x.py"]) == PolicyContext()
