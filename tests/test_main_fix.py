from __future__ import annotations

import sys
from dataclasses import replace

import pytest

from lib.dispatch.types import BaseCheck, FailedCheck
from lib.evidence.ci import MainRed, ci_evidence, main_green
from lib.feeder import BODY_LIMIT, parse_intake
from lib.feeder_gates import MAIN_FIX_LABEL, GateLines, parse_gate_lines
from lib.followups import has_marker
from lib.main_fix import (
    Close,
    Comment,
    File,
    MainFixRow,
    MainRead,
    Resume,
    Overdue,
    Retire,
    VERIFY_SECONDS,
    decide,
    head_comment,
    head_marker,
    issue_body,
    issue_title,
    marked_issue_fate,
    close_comment,
    close_marker,
    covered_run,
    verified,
    marker,
)

REPO = "owner/app"
HEAD = "c0ffee12" + "0" * 32
LABELS = ("factory:ready", MAIN_FIX_LABEL)
CHECKS = tuple(
    BaseCheck(f"test ({n}/4)", "failure", "900", str(10 + n), HEAD) for n in range(1, 5)
)
RED = MainRed(HEAD, CHECKS)
FAILED = MainRead(None, True)
RED_READ = MainRead(RED, False)
GREEN = MainRead(None, False, green_run=950, green_head="d" * 40)
UNKNOWN = MainRead(None, False)
FILING = MainFixRow(REPO, "main", "m", "filing", None, HEAD, 1.0, "t", "b")
OPEN = MainFixRow(REPO, "main", "m", "open", 7, HEAD, 1.0, "t", "b")
CLOSING = MainFixRow(REPO, "main", "m", "closing", 7, HEAD, 1.0, "t", "b")
LATER = MainRed("d" * 40, CHECKS)
LATER_READ = MainRead(LATER, False)


@pytest.mark.parametrize(
    ("row", "read", "issue_open", "actions"),
    [
        (FILING, FAILED, None, ()),
        (FILING, RED_READ, None, (Resume(FILING),)),
        (FILING, RED_READ, False, (Resume(FILING),)),
        (FILING, GREEN, None, (Retire(FILING),)),
        (None, FAILED, None, ()),
        (OPEN, FAILED, False, ()),
        (None, RED_READ, None, (File(RED),)),
        (None, GREEN, None, ()),
        (OPEN, RED_READ, True, ()),
        (OPEN, RED_READ, False, (Retire(OPEN), File(RED))),
        (OPEN, RED_READ, None, ()),
        (OPEN, LATER_READ, True, (Comment(OPEN, LATER),)),
        (OPEN, LATER_READ, None, ()),
        (OPEN, LATER_READ, False, (Retire(OPEN), File(LATER))),
        (FILING, LATER_READ, True, (Resume(FILING),)),
        (OPEN, GREEN, True, (Close(OPEN),)),
        (OPEN, GREEN, False, (Retire(OPEN),)),
        (OPEN, GREEN, None, ()),
        (CLOSING, GREEN, None, (Close(CLOSING),)),
        (CLOSING, GREEN, False, (Close(CLOSING),)),
        (CLOSING, RED_READ, True, (Close(CLOSING),)),
        (CLOSING, FAILED, True, ()),
    ],
)
def test_decide(row, read, issue_open, actions) -> None:
    assert decide(row, read, issue_open=issue_open, feed_begun=False) == actions


@pytest.mark.parametrize(
    ("row", "read", "issue_open", "actions"),
    [
        (OPEN, GREEN, True, (Retire(OPEN),)),
        (OPEN, GREEN, False, (Retire(OPEN),)),
        (OPEN, GREEN, None, (Retire(OPEN),)),
        (FILING, GREEN, None, (Retire(FILING),)),
        (OPEN, LATER_READ, True, (Comment(OPEN, LATER),)),
        (OPEN, FAILED, True, ()),
    ],
)
def test_decide_leaves_an_issue_whose_feed_began_open(row, read, issue_open, actions) -> None:
    assert decide(row, read, issue_open=issue_open, feed_begun=True) == actions


REPAIRED = 100.0
COVERING = replace(
    OPEN,
    last_head="b" * 40,
    body=(
        f"x\n## Red checks\n\n- `a`: https://github.com/{REPO}/actions/runs/880\n"
        f"- `b`: https://github.com/{REPO}/actions/runs/900\n\n## Logs\n"
    ),
)
NEW = BaseCheck("test (1/4)", "failure", "920", "21", "e" * 40)
FRESH = MainRed(NEW.head_sha, (NEW, CHECKS[1]))
VERIFIED = MainRead(None, False, green_run=950, green_head="d" * 40)
OLDER = MainRead(None, False, green_run=880, green_head="d" * 40)
RERUN = MainRead(None, False, green_run=950, green_head=HEAD)
NO_HEAD = MainRead(None, False, green_run=950)


@pytest.mark.parametrize(
    ("row", "read", "issue_open", "repaired_at", "now", "actions"),
    [
        (OPEN, RED_READ, False, REPAIRED, REPAIRED + 1, ()),
        (OPEN, RED_READ, False, REPAIRED, REPAIRED + VERIFY_SECONDS - 1, ()),
        (OPEN, VERIFIED, False, REPAIRED, REPAIRED + 1, (Retire(OPEN),)),
        (OPEN, UNKNOWN, False, REPAIRED, REPAIRED + 1, ()),
        (OPEN, UNKNOWN, False, REPAIRED, REPAIRED + VERIFY_SECONDS - 1, ()),
        (OPEN, UNKNOWN, False, REPAIRED, REPAIRED + VERIFY_SECONDS, (Overdue(OPEN),)),
        (COVERING, OLDER, False, REPAIRED, REPAIRED + 1, ()),
        (COVERING, OLDER, False, REPAIRED, REPAIRED + VERIFY_SECONDS, (Overdue(COVERING),)),
        (COVERING, VERIFIED, False, REPAIRED, REPAIRED + 1, (Retire(COVERING),)),
        (OPEN, RERUN, False, REPAIRED, REPAIRED + 1, ()),
        (COVERING, replace(RERUN, green_head="b" * 40), False, REPAIRED, REPAIRED + 1, ()),
        (OPEN, NO_HEAD, False, REPAIRED, REPAIRED + 1, ()),
        (OPEN, RERUN, False, REPAIRED, REPAIRED + VERIFY_SECONDS, (Overdue(OPEN),)),
        (OPEN, FAILED, False, REPAIRED, REPAIRED + VERIFY_SECONDS, (Overdue(OPEN),)),
        (OPEN, FAILED, None, REPAIRED, REPAIRED + VERIFY_SECONDS, ()),
        (OPEN, FAILED, False, None, OPEN.filed_at + VERIFY_SECONDS, (Overdue(OPEN),)),
        (OPEN, MainRead(FRESH, False), False, REPAIRED, REPAIRED + 1,
         (Retire(OPEN), File(MainRed(NEW.head_sha, (NEW,))))),
        (COVERING, RED_READ, False, REPAIRED, REPAIRED + 1, ()),
        (COVERING, MainRead(FRESH, False), False, REPAIRED, REPAIRED + 1,
         (Retire(COVERING), File(MainRed(NEW.head_sha, (NEW,))))),
        (OPEN, RED_READ, False, REPAIRED, REPAIRED + VERIFY_SECONDS, (Retire(OPEN), File(RED))),
        (OPEN, FAILED, False, REPAIRED, REPAIRED + 1, ()),
        (OPEN, RED_READ, None, REPAIRED, REPAIRED + 1, ()),
        (OPEN, RED_READ, False, None, REPAIRED + 1, (Retire(OPEN), File(RED))),
        (OPEN, RERUN, True, None, REPAIRED + 1, (Retire(OPEN),)),
        (COVERING, MainRead(None, False, green_run=900, green_head="b" * 40), True, None, REPAIRED + 1, (Retire(COVERING),)),
        (OPEN, RERUN, False, None, REPAIRED + 1, (Retire(OPEN),)),
        (OPEN, RERUN, None, None, REPAIRED + 1, ()),
        (COVERING, replace(OLDER, green_head="b" * 40), True, None, REPAIRED + 1, ()),
        (OPEN, RERUN, True, REPAIRED, REPAIRED + 1, ()),
        (OPEN, UNKNOWN, False, None, REPAIRED + 1, ()),
        (OPEN, UNKNOWN, False, None, OPEN.filed_at + VERIFY_SECONDS, (Overdue(OPEN),)),
        (OPEN, UNKNOWN, None, None, OPEN.filed_at + VERIFY_SECONDS, ()),
        (COVERING, OLDER, None, None, REPAIRED + 1, ()),
        (FILING, UNKNOWN, None, None, REPAIRED + 1, ()),
    ],
)
def test_decide_holds_a_closed_issue_while_its_merged_repair_is_verified(
    row, read, issue_open, repaired_at, now, actions
) -> None:
    assert decide(
        row, read, issue_open=issue_open, feed_begun=True, repaired_at=repaired_at, now=now
    ) == actions


def test_covered_run_reads_only_the_red_checks_list() -> None:
    assert covered_run(COVERING) == 900
    assert covered_run(replace(COVERING, body=COVERING.body.replace("## Red checks", "## Logs"))) == 0
    commented = COVERING.body + (
        f"\n## Red checks\n\n- `c`: https://github.com/{REPO}/actions/runs/920\n\n## Logs\n"
    )
    assert covered_run(replace(COVERING, body=commented)) == 920


def test_verified_needs_a_revision_no_issue_or_comment_reported_red() -> None:
    commented = replace(OPEN, body=f"`main` is red at `{HEAD}`.\n`main` is still red, now at `{'e' * 40}`.")
    assert verified(commented, VERIFIED, repaired=True)
    assert not verified(commented, replace(VERIFIED, green_head=HEAD), repaired=True)
    assert not verified(commented, replace(VERIFIED, green_head="e" * 40), repaired=True)
    assert verified(commented, replace(VERIFIED, green_head=HEAD), repaired=False)
    assert verified(commented, replace(VERIFIED, green_head="e" * 40), repaired=False)
    assert not verified(commented, NO_HEAD, repaired=False)
    assert not verified(COVERING, replace(OLDER, green_head="b" * 40), repaired=False)


def test_main_green_needs_every_required_check_at_one_revision() -> None:
    one = {
        "test (1/4)": BaseCheck("test (1/4)", "success", "920", "1", "a" * 40),
        "test (2/4)": BaseCheck("test (2/4)", "skipped", "921", "2", "a" * 40),
        "lint": BaseCheck("lint", "failure", "922", "3", "c" * 40),
    }
    assert main_green(one, ("test (*)",)) == ("a" * 40, 920)
    split = {**one, "test (2/4)": BaseCheck("test (2/4)", "success", "910", "2", "b" * 40)}
    assert main_green(split, ("test (*)",)) is None
    assert main_green(one, ("test (*)", "build")) is None


def test_close_comment_reports_only_what_the_feeder_observed() -> None:
    body = close_comment(OPEN)
    assert has_marker(body, close_marker(OPEN))
    assert body == (
        "<!-- factory-main-fix-close id=owner/app:main:1.0 -->\n\n"
        "The feeder found no reported failures for required checks on `main`. "
        "No build started on this issue, so the feeder is closing it.\n"
    )
    assert close_comment(CLOSING) == body
    assert close_marker(OPEN) != close_marker(replace(OPEN, filed_at=2.0))


@pytest.mark.parametrize(
    ("row", "number", "fate"),
    [(FILING, 7, "hold"), (OPEN, 7, "feed"), (OPEN, 8, "close")],
)
def test_marked_issue_fate(row, number, fate) -> None:
    assert marked_issue_fate(row, number) == fate


def body_for(logs: dict[str, str], checks: tuple[BaseCheck, ...] = CHECKS) -> tuple[str, str]:
    failed = [
        FailedCheck(check.name, check.run_id, check.job_id,
                    f"https://github.com/{REPO}/actions/runs/{check.run_id}")
        for check in checks
    ]
    tag = marker(REPO, "main", 1000.0)
    evidence = ci_evidence(failed=failed, logs=logs, limit=sys.maxsize)
    return issue_body(REPO, "main", ("test (*)",), MainRed(HEAD, checks), evidence, tag), tag


def big_log(n: int, tail: tuple[str, ...] = ()) -> str:
    lines = [f"PLANTED-{n} near the start"]
    lines += [f"step {i} " + "x" * 90 for i in range(400)]
    return "\n".join([*lines, *tail, f"FAILED tests/test_x.py::test_{n} - LAST-{n}"])


def test_three_big_logs_fit_the_body_limit_keeping_each_last_line() -> None:
    logs = {check.job_id: big_log(n) for n, check in enumerate(CHECKS, start=1)}
    assert sum(map(len, logs.values())) > 3 * 40_000

    body, tag = body_for(logs)

    assert len(body) <= BODY_LIMIT
    assert has_marker(body, tag)
    assert f"https://github.com/{REPO}/actions/runs/900" in body
    assert HEAD in body
    for n in (1, 2, 3):
        assert f"FAILED tests/test_x.py::test_{n} - LAST-{n}" in body
        assert f"PLANTED-{n}" not in body
        assert f"`tests/test_x.py::test_{n}`" in body
    assert "test (4/4)" in body
    assert "LAST-4" not in body
    assert body.count("earlier lines]") == 3
    template = parse_intake(body, LABELS)
    assert template.defects == ()
    assert (template.risk, template.plan_first, template.ticket_type) == ("high", False, "bug-fix")
    assert template.criteria == ("The required checks (`test (*)`) pass at this PR's head.",)
    assert parse_gate_lines(body, REPO) == GateLines()


def test_long_check_names_and_test_ids_leave_every_log_tail_its_last_line() -> None:
    checks = tuple(
        BaseCheck(f"test ({n}) " + "c" * 900, "failure", "900", str(n), HEAD) for n in range(400)
    )
    logs = {
        check.job_id: "\n".join(
            [*(f"FAILED tests/test_x.py::test_{check.job_id}_{i}[{'p' * 800}]" for i in range(40)),
             f"LAST-{check.job_id}"]
        )
        for check in checks[:3]
    }

    body, _ = body_for(logs, checks)

    assert len(body) <= BODY_LIMIT
    assert all(f"LAST-{n}" in body for n in range(3))
    assert "Logs are shown for the first 3 red jobs only." in body
    assert parse_intake(body, LABELS).defects == ()


def test_a_job_with_no_log_says_so() -> None:
    body, _ = body_for({"11": "FAILED tests/test_x.py::test_1"})
    assert "FAILED tests/test_x.py::test_1" in body
    assert body.count("Log unavailable.") == 2


def test_log_text_cannot_add_template_fields_or_gate_lines() -> None:
    hostile = (
        "```",
        "~~~",
        "Risk: low",
        "Plan first: yes",
        "Touches: x.py",
        "Blocked by #5",
        "Conflicts with #6",
        "## Acceptance criteria",
        "- ac-9 merges after PR #3",
        "```",
    )
    clean, _ = body_for({check.job_id: big_log(1) for check in CHECKS})
    dirty, _ = body_for({check.job_id: big_log(1, hostile) for check in CHECKS})
    assert "- ac-9 merges after PR #3" in dirty
    assert parse_intake(dirty, LABELS) == parse_intake(clean, LABELS)
    assert parse_gate_lines(dirty, REPO) == GateLines()


def test_the_title_names_the_head_and_the_red_checks() -> None:
    assert issue_title(MainRed(HEAD, CHECKS[:2])) == "Main is red at c0ffee12: test (1/4), test (2/4)"


def test_a_head_comment_carries_its_head_and_each_last_log_line_within_the_limit() -> None:
    failed = [
        FailedCheck(check.name, check.run_id, check.job_id,
                    f"https://github.com/{REPO}/actions/runs/{check.run_id}")
        for check in CHECKS
    ]
    logs = {check.job_id: big_log(n) for n, check in enumerate(CHECKS, start=1)}
    evidence = ci_evidence(failed=failed, logs=logs, limit=sys.maxsize)
    row = MainFixRow(REPO, "main", marker(REPO, "main", 1000.0), "open", 7, HEAD, 1000.0, "t", "b")
    tag = head_marker(row, LATER.head)

    comment = head_comment("main", LATER, evidence, tag)

    assert len(comment) <= BODY_LIMIT
    assert has_marker(comment, tag)
    assert not has_marker(comment, row.marker)
    assert LATER.head in comment
    for n in (1, 2, 3):
        assert f"FAILED tests/test_x.py::test_{n} - LAST-{n}" in comment
        assert f"`tests/test_x.py::test_{n}`" in comment
    assert parse_gate_lines(comment, REPO) == GateLines()


def test_each_head_of_a_streak_has_its_own_marker() -> None:
    other = MainFixRow(REPO, "main", "m2", "open", 8, HEAD, 2.0, "t", "b")
    tags = {head_marker(OPEN, HEAD), head_marker(OPEN, LATER.head), head_marker(other, HEAD)}
    assert len(tags) == 3
