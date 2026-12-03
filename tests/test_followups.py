from __future__ import annotations

from pathlib import Path

import pytest

from lib.brief import render_brief
from lib.factory_md import parse_factory_context
from tests import regenerate_brief_snapshots as snapshots

ROOT = Path(__file__).resolve().parents[1]

PERMITTED_CATEGORIES = (
    "concrete non-blocking bug",
    "missing edge-case test",
    "architectural debt worth scheduling",
)
OMISSION_PHRASE = "Omit cosmetic naming, docstring and style-preference nits."
FORBIDDEN_CATCHALLS = (
    "Mark every other finding",
    "everything else goes in a follow-up",
    "is `[follow-up]` unless",
    "tag it `[follow-up]`.",
    "is also `[follow-up]`.",
    "tag it `[minor]`, or `[follow-up]`.",
)

USER_IMPACT_CRITERIA = (
    "an unmet acceptance criterion",
    "a failed gate (a test, check or build that fails on this head)",
    "a bug a user or the factory would hit in normal operation on a path this PR changed",
    "a shipped doc this PR made wrong",
)
BASE_PROBLEM_RULE = "A problem the base already has does not block unless the PR copies it or newly reaches it."
USER_IMPACT_APPROVE = "A verdict whose only findings are `[follow-up]` is `APPROVE` with `ac=met`;"
ANY_FAILURE_APPROVE = "A verdict whose only findings are `[follow-up]` or `[minor]` is `APPROVE` with `ac=met`;"
NEW_FAILURE_BLOCKS = "A real new failure still blocks at any round."
VARIANT_RULE = "a rule an earlier round already raised"


def _factory_md(block_on: str, followup_from: int | None = None) -> str:
    lines = ["review:", f"  block_on: {block_on}"]
    if followup_from is not None:
        lines.append(f"  followup_from_round: {followup_from}")
    return snapshots.FACTORY_MD.replace("review:\n", "\n".join(lines) + "\n", 1)


def _render_review(
    case: str,
    *,
    block_on: str,
    followup_from: int | None = None,
    round_text: str | None = None,
) -> str:
    action, recipient, attempt, head, extra = snapshots.CASES[case]
    detail = dict(extra)
    if round_text is not None:
        detail["round"] = round_text
    job = snapshots._job(action, recipient, attempt, head, detail)
    context, findings = parse_factory_context(_factory_md(block_on, followup_from))
    assert context is not None, findings
    return render_brief(
        job,
        bot=f"{recipient}-bot",
        context=context,
        context_ref="dev",
        factory_root=snapshots.BOX_FACTORY_ROOT,
    )


FILING_ENABLED_CASES = [
    pytest.param("review-user-impact", "user-impact", None, "1/3", "full", id="user-impact-r1-full"),
    pytest.param("review-user-impact-round-2", "user-impact", None, "2/3", "fix-check", id="user-impact-r2-fix-check"),
    pytest.param("review-rebased", "user-impact", None, "2/3", "full", id="user-impact-r2-force-pushed-full"),
    pytest.param("review-update", "user-impact", None, "1/3", "update-check", id="user-impact-r1-update-check"),
    pytest.param("review-update", "user-impact", None, "2/3", "update-check", id="user-impact-r2-update-check"),
    pytest.param("review-user-impact-round-2", "user-impact", 4, "4/5", "fix-check", id="user-impact-f4-r4-fix-check"),
    pytest.param("review-update", "user-impact", 4, "4/5", "update-check", id="user-impact-f4-r4-update-check"),
    pytest.param("review-followups", "any-failure", 2, "3/3", "full", id="any-failure-f2-r3-full"),
    pytest.param("review-round-2-evidence", "any-failure", 2, "2/3", "fix-check", id="any-failure-f2-r2-fix-check"),
    pytest.param("review-update", "any-failure", 2, "2/3", "update-check", id="any-failure-f2-r2-update-check"),
]


@pytest.mark.parametrize(("case", "block_on", "followup_from", "round_text", "expected_mode"), FILING_ENABLED_CASES)
def test_filing_enabled_review_brief_narrows_followup_scope_without_catchalls(
    case: str,
    block_on: str,
    followup_from: int | None,
    round_text: str,
    expected_mode: str,
) -> None:
    brief = _render_review(case, block_on=block_on, followup_from=followup_from, round_text=round_text)
    assert f"Mode: `{expected_mode}`." in brief
    for category in PERMITTED_CATEGORIES:
        assert category in brief
    assert OMISSION_PHRASE in brief
    for forbidden in FORBIDDEN_CATCHALLS:
        assert forbidden not in brief


@pytest.mark.parametrize(
    ("case", "followup_from", "round_text"),
    [
        pytest.param("review-user-impact", None, "1/3", id="user-impact-r1"),
        pytest.param("review-user-impact-round-2", None, "2/3", id="user-impact-r2"),
        pytest.param("review-rebased", None, "2/3", id="user-impact-r2-force-pushed"),
        pytest.param("review-update", None, "1/3", id="user-impact-r1-update"),
        pytest.param("review-user-impact-round-2", 4, "4/5", id="user-impact-f4-r4-fix"),
        pytest.param("review-update", 4, "4/5", id="user-impact-f4-r4-update"),
    ],
)
def test_user_impact_brief_preserves_blocking_bar_and_drops_minor(
    case: str,
    followup_from: int | None,
    round_text: str,
) -> None:
    brief = _render_review(case, block_on="user-impact", followup_from=followup_from, round_text=round_text)
    for criterion in USER_IMPACT_CRITERIA:
        assert criterion in brief
    assert BASE_PROBLEM_RULE in brief
    assert USER_IMPACT_APPROVE in brief
    assert "[minor]" not in brief


@pytest.mark.parametrize(
    ("case", "round_text"),
    [
        pytest.param("review-followups", "3/3", id="any-failure-f2-r3-full"),
        pytest.param("review-round-2-evidence", "2/3", id="any-failure-f2-r2-fix-check"),
        pytest.param("review-update", "2/3", id="any-failure-f2-r2-update-check"),
    ],
)
def test_any_failure_followup_brief_preserves_blocking_and_round_policy(case: str, round_text: str) -> None:
    brief = _render_review(case, block_on="any-failure", followup_from=2, round_text=round_text)
    assert NEW_FAILURE_BLOCKS in brief
    assert VARIANT_RULE in brief
    assert ANY_FAILURE_APPROVE in brief


@pytest.mark.parametrize(
    ("case", "followup_from", "round_text"),
    [
        pytest.param("review", None, "1/3", id="any-failure-no-followup-r1"),
        pytest.param("review-round-2-evidence", None, "2/3", id="any-failure-no-followup-r2-fix"),
        pytest.param("review-update", None, "1/3", id="any-failure-no-followup-r1-update"),
        pytest.param("review", 4, "1/5", id="any-failure-before-followup-r1"),
        pytest.param("review-round-3", 4, "3/5", id="any-failure-before-followup-r3"),
    ],
)
def test_non_filing_review_brief_omits_followup_scope_and_tag(
    case: str,
    followup_from: int | None,
    round_text: str,
) -> None:
    brief = _render_review(case, block_on="any-failure", followup_from=followup_from, round_text=round_text)
    assert "[follow-up]" not in brief
    for category in PERMITTED_CATEGORIES:
        assert category not in brief
    assert OMISSION_PHRASE not in brief


def test_factory_md_documents_narrowed_followup_bar() -> None:
    text = (ROOT / "factory.md").read_text(encoding="utf-8")
    for category in PERMITTED_CATEGORIES:
        assert category in text
    assert "cosmetic naming, docstring and style-preference nits" in text
    assert "Every other finding is `[follow-up]`" not in text
