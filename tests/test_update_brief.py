"""#130: the update-from-main job's brief is the merge-only brief."""

from __future__ import annotations

from dataclasses import replace

from lib.brief import brief_kind, render_brief
from lib.factory_md import FactoryContext, parse_factory_context
from lib.handoff import parse_header_line
from tests.test_brief import FACTORY_MD, job

HEAD = "3f9c2ab0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6"


def update_job():
    return job("update-from-main", head=HEAD, round="2/3", risk="high")


def _context(shared_paths: tuple[str, ...]) -> FactoryContext:
    parsed, findings = parse_factory_context(FACTORY_MD)
    assert parsed is not None, findings
    return replace(parsed, config=replace(parsed.config, shared_paths=shared_paths))


def test_update_from_main_uses_the_merge_only_brief() -> None:
    assert brief_kind(update_job()) == "merge-only"


def test_update_brief_names_base_head_and_one_side_per_hunk() -> None:
    text = render_brief(update_job(), bot="claude-bot", context=None)
    assert "Bring `origin/dev` into PR #42 by a merge commit, nothing else." in text
    assert f"Check out the PR branch at {HEAD}" in text
    assert "`git merge origin/dev`: a merge commit only, no rebase, no force-push." in text
    assert "Compare each side with the merge base" in text
    assert "resolve its inputs first" in text
    assert "fail without pushing" in text
    assert "taking exactly one side" in text
    assert "keeping both sides of a hunk, one after the other and unchanged" in text
    assert "Any other edit sends the PR back to review." in text


def test_update_brief_ends_with_a_ready_naming_only_the_head() -> None:
    text = render_brief(update_job(), bot="claude-bot", context=None)
    [header] = [line for line in text.splitlines() if line.startswith("<!-- orch:v1 kind=ready")]
    assert header == (
        "<!-- orch:v1 kind=ready from=claude-bot role=builder head=<pushed-head-sha> -->"
    )
    fields = parse_header_line(header.replace("<pushed-head-sha>", HEAD))
    assert fields["kind"] == "ready"


def test_a_merge_only_fix_job_has_no_approval_line() -> None:
    text = render_brief(job("fix", head=HEAD, kind="merge-only"), bot="claude-bot", context=None)
    assert "by a merge commit, nothing else." in text
    assert "taking exactly one side" not in text


def test_update_brief_lists_configured_shared_paths_inline() -> None:
    ctx = _context(("CHANGELOG.md", "docs/index.md"))
    text = render_brief(update_job(), bot="claude-bot", context=ctx)
    assert (
        "In a file matching this project's `shared_paths` (`CHANGELOG.md`, `docs/index.md`), "
        "keeping both sides of a hunk, one after the other and unchanged, also carries the approval. "
        "Any other edit sends the PR back to review."
    ) in text
    assert "factory.md lists under `shared_paths`" not in text


def test_update_brief_omits_both_sides_note_when_shared_paths_is_empty() -> None:
    ctx = _context(())
    text = render_brief(update_job(), bot="claude-bot", context=ctx)
    assert (
        "The PR is approved. Resolve each conflict hunk by taking exactly one side when you "
        "can, and change nothing else: the poller then carries the approval to your merge "
        "commit. Any other edit sends the PR back to review."
    ) in text
    assert "keeping both sides of a hunk" not in text
    assert "`shared_paths`" not in text


def test_merge_only_fix_with_shared_paths_has_no_approval_line() -> None:
    ctx = _context(("CHANGELOG.md",))
    text = render_brief(job("fix", head=HEAD, kind="merge-only"), bot="claude-bot", context=ctx)
    assert "by a merge commit, nothing else." in text
    assert "taking exactly one side" not in text
    assert "keeping both sides of a hunk" not in text
    assert "`CHANGELOG.md`" not in text


def test_update_brief_keeps_the_one_side_contract_without_rebase_reconciliation() -> None:
    text = render_brief(update_job(), bot="claude-bot", context=None)
    assert "3. Resolve any conflict without changing behavior. Change nothing besides the merge resolution." in text
    for rebase_only in ("Keep both intended changes", "Never reinterpret what either change is for", "applies cleanly"):
        assert rebase_only not in text
