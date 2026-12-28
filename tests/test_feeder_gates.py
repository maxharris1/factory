"""Feeder gates (issue #156): Blocked by, Touches and Conflicts with lines.

Parsing and gate decisions are pure (lib/feeder_gates.py). The feeder tests
use the fakes from tests/test_feeder.py; nothing reaches a real tracker.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.types import BaseCheck
from lib.evidence.ci import main_red
from lib.feeder import FEEDER_TABLE, Feeder, ensure_tables, feeder_counts, feeder_items, plan_mode_for
from lib.feeder_gates import (
    GateLines,
    Holds,
    Progress,
    Ref,
    RefStatus,
    Wait,
    blocker_waits,
    github_ref,
    line_stop,
    linear_status,
    parse_gate_lines,
    paths_collide,
    stacked_lines,
    visible_gate_entries,
)
from lib.ticket_check import preview_ticket
from tests.test_feeder import (
    FACTORY_MD,
    GITHUB_ORCH,
    LINEAR_FACTORY_MD,
    LINEAR_ORCH,
    REQUIRED_MD,
    TEMPLATE,
    FakeGitHub,
    FakeLinear,
    dispatcher_for,
    issue,
    linear_issue,
    make_feeder,
    rows,
)
from tests.test_feeder_template import body, go_and_brief, wakes
from tests.test_plan_size import estimated, size_wakes
from tests.test_split_child_risk import RiskSplitFlow

HOME = "owner/app"
OPEN = RefStatus(Progress.OPEN)
DONE = RefStatus(Progress.DONE)
MERGED = RefStatus(Progress.DONE, is_pull=True)
OPEN_PULL = RefStatus(Progress.OPEN, is_pull=True)
CLOSED_PULL = RefStatus(Progress.UNFINISHED, is_pull=True, detail="closed without merge")
NOT_PLANNED = RefStatus(Progress.UNFINISHED, detail="closed as not planned")


def ref(number: int, repo: str = HOME) -> Ref:
    return github_ref(repo, number)


def blocked(*numbers: int) -> GateLines:
    return GateLines(blocked_by=frozenset(ref(n) for n in numbers))


def states(tmp_path: Path) -> dict[str, tuple[str, str | None]]:
    return {key: (row["state"], row["waiting_reason"]) for key, row in rows(tmp_path / "orch.db").items()}


def flags(tmp_path: Path) -> set[tuple[str, str, str]]:
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        return set(connection.execute("SELECT repo, ticket_id, reason FROM needs_attention"))


def fed_heads(github: FakeGitHub, report) -> list[str]:
    return [github.pulls[(HOME, int(item.ticket_id))]["head"] for item in report.fed]


# --- parsing ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "numbers"),
    [
        ("Blocked by #4", {4}),
        ("Blocked by: #4", {4}),
        ("**Blocked by:** #4 and #5", {4, 5}),
        ("**Blocked by**: #4", {4}),
        ("Blocked by #4, PR #9, open PR #10", {4, 9, 10}),
        ("- blocked BY: #4", {4}),
        ("1. Blocked by #7 (#8 too)", {7, 8}),
        ("Blocked by https://github.com/owner/app/issues/12 and https://github.com/owner/app/pull/13", {12, 13}),
    ],
)
def test_parse_blocked_by_forms(line: str, numbers: set[int]) -> None:
    assert parse_gate_lines(line, "Owner/App").blocked_by == {ref(n) for n in numbers}


def test_parse_cross_repo_blockers() -> None:
    lines = parse_gate_lines(
        "Blocked by other/repo#3, https://github.com/Third/lib.js/pull/40 and #2", HOME
    )
    assert lines.blocked_by == {ref(3, "other/repo"), ref(40, "third/lib.js"), ref(2)}
    assert ref(3, "other/repo").label(HOME) == "other/repo#3"
    assert ref(2).label(HOME) == "#2"


def test_parse_real_chain_lines() -> None:
    # The gate lines of #138, #141, #145, #147, #150 and #151 as they read on 2026-11-13.
    bodies = {
        138: "**Blocked by:** #137, PR #111, PR #116.\n**Touches:** lib/dashboard_page.py\n\n"
             "Open PRs #111 and #116 should be landed or closed first.",
        141: "**Blocked by:** #140 and #152 (per-project ship mode and round cap data).",
        145: "**Blocked by:** #144, PR #113, PR #131.\n"
             "**Touches:** lib/dashboard.py, lib/dashboard_flow.py",
        147: "**Blocked by:** #137. Does not touch `lib/dashboard_page.py`; may run beside "
             "the Mission Control chain.",
        150: "**Blocked by:** #145 and open PR #113 (ticket lifecycle; same transition code). "
             "Does not touch `lib/dashboard_page.py`.",
        151: "**Blocked by:** #137.\n**Touches:** lib/dashboard.py\n**Conflicts with:** #152",
    }
    parsed = {number: parse_gate_lines(body, "maxharris1/factory") for number, body in bodies.items()}

    def numbers(refs) -> set[int]:
        return {int(item.key) for item in refs}

    assert numbers(parsed[138].blocked_by) == {137, 111, 116}
    assert parsed[138].touches == {"lib/dashboard_page.py"}
    assert numbers(parsed[141].blocked_by) == {140, 152}
    assert numbers(parsed[145].blocked_by) == {144, 113, 131}
    assert parsed[145].touches == {"lib/dashboard.py", "lib/dashboard_flow.py"}
    assert numbers(parsed[147].blocked_by) == {137} and not parsed[147].touches
    assert numbers(parsed[150].blocked_by) == {145, 113} and not parsed[150].touches
    assert parsed[151].touches == {"lib/dashboard.py"}
    assert numbers(parsed[151].conflicts_with) == {152}


def test_parse_ignores_prose_backticks_and_fences() -> None:
    body = "\n".join(
        [
            "This ticket is blocked by nothing yet.",
            "Open PRs #111 and #116 should land first.",
            "`Blocked by #N` / `Blocked by: #N` are examples.",
            "- `Touches: path, path`",
            "```",
            "Blocked by #5",
            "Touches: lib/x.py",
            "```",
            "Touches the dashboard, lib/y.py",
            "Blocked by: none",
        ]
    )
    assert not parse_gate_lines(body, HOME)


@pytest.mark.parametrize(
    "body",
    [
        "~~~~markdown\n```\n~~~~\nDepends on: #300",
        "````markdown\n```\nDepends on: #999\n```\n````\nDepends on: #300",
        "```\n```python\nDepends on: #999\n```\nDepends on: #300",
        "```foo``` bar\nDepends on: #300",
        "```\n~~~~\nDepends on: #999\n```\nDepends on: #300",
        "~~~~\n~~~\nDepends on: #999\n~~~~\nDepends on: #300",
        "~~~~markdown\r\n```\r\n~~~~\r\nDepends on: #300\r\n",
    ],
)
def test_parse_gate_lines_respects_commonmark_fence_rules(body: str) -> None:
    assert parse_gate_lines(body, HOME).blocked_by == frozenset({ref(300)})


@pytest.mark.parametrize(
    "body",
    [
        "\u00a0\nDepends on: a",
        "Intro\n\n\u00a0\n\u2003\nDepends on: a\nmore",
        "- \u00a0\n  Depends on: a",
        "<div>\n\u00a0\nDepends on: a <!-- x -->\n</div>",
        "Setext\n\n\u00a0\nDepends on: a\n---",
        "- Notes\n\tmore\n Depends on: a",
        "- Notes\n\tmore\n  Depends on: a",
        "-\tDepends on: a",
        ">\tquote\n\nDepends on: a",
        "x\0y\nDepends on: a",
    ],
)
def test_visible_gate_entries_index_the_raw_source_line(body: str) -> None:
    lines = body.split("\n")
    gates = [(index, text) for index, text, _hidden in visible_gate_entries(body) if "Depends on" in text]
    assert len(gates) == 1
    index, text = gates[0]
    assert index is not None and "Depends on: a" in lines[index]
    assert text.strip().startswith("Depends on: a")


def test_visible_gate_entries_report_the_comment_columns_of_the_line() -> None:
    body = "<div>\nDepends on: a <!-- x --> <!-- y\nz -->\n</div>"
    entries = {index: hidden for index, text, hidden in visible_gate_entries(body) if "Depends" in text}
    line = body.split("\n")[1]
    assert "".join(line[column] for column in entries[1]) == "<!-- x --><!-- y"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "<!-- template example\n```\nDepends on: #999\n```\n-->\nDepends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "<!--\nDepends on: #999\nBlocked by: #998\nConflicts with: #997\n"
            "Touches: lib/hidden.py\n-->\nDepends on: #300\nBlocked by: #301\n"
            "Conflicts with: #302\nTouches: lib/live.py",
            GateLines(
                blocked_by=frozenset({ref(300), ref(301)}),
                conflicts_with=frozenset({ref(302)}),
                touches=frozenset({"lib/live.py"}),
            ),
        ),
        (
            "<!-- Depends on: #999 -->\nDepends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "Depends on: #300 <!-- Depends on: #999 -->",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "<!-- note --> Depends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "Depends on: #300 <!-- hidden\n#999\n--> and #301",
            GateLines(blocked_by=frozenset({ref(300), ref(301)})),
        ),
        (
            "<!-- a -->\n<!-- b\nDepends on: #999\n-->\nDepends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "<!-- a --> <!-- b -->\nDepends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "<!-- a --> <!-- b\nDepends on: #999\n-->\nDepends on: #300",
            GateLines(),
        ),
        (
            "<!--> Depends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "<!---> Depends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            'See [comment syntax](https://example.org "Start with <!--").\n\nDepends on: #300',
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "See [comment syntax](https://example.org 'Start with <!--').\n\nDepends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "See [comment syntax](https://example.org (Start with <!--)).\n\nDepends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "See [comment syntax](https://example.org/<!--foo).\n\nDepends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            '[ref]: https://example.org "Start with <!--"\n\nDepends on: #300',
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            'See ![img](https://example.org/a.png "Start with <!--").\n\nDepends on: #300',
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            '<span title="<!--">ok</span>\nDepends on: #300',
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            '<div title="<!--">\nDepends on: #300\n</div>',
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "Write <!-- to start a comment.\n\nDepends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "<textarea><!--</textarea>\nDepends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            '<script>const s = "<!--";</script>\nDepends on: #300',
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "<script>\nDepends on: #999\n</script>\n\nDepends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "<style>/* <!-- */</style>\nDepends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            'See [a](https://example.org "<!--").\n\nDepends on: #300\n\nSee [b](https://example.org "-->").',
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "```\n<!--\n```\nDepends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "Use `<!--` to start a comment.\nDepends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "\\<!--\nDepends on: #300\n-->",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "Depends on: #300\n<!-- unclosed\nDepends on: #999",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "- <!-- hidden\n  Depends on: #999\n  -->\n- Depends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
        (
            "> <!-- hidden\n> Depends on: #999\n> -->\nDepends on: #300",
            GateLines(blocked_by=frozenset({ref(300)})),
        ),
    ],
)
def test_parse_gate_lines_ignores_html_comments_while_respecting_code_and_escapes(
    body: str, expected: GateLines
) -> None:
    assert parse_gate_lines(body, HOME) == expected


def test_feeder_ignores_fenced_depends_on_inside_html_comment_example(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [
        issue(
            7,
            body="<!-- template example\n```\nDepends on: #999\n```\n-->\nDepends on: #300",
        )
    ]
    github.statuses = {ref(300): DONE, ref(999): OPEN}
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-7"]
    assert states(tmp_path)["7"] == ("fed", None)


def test_feeder_preserves_depends_on_after_link_title_comment_delimiter(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [
        issue(
            7,
            body='See [comment syntax](https://example.org "Start with <!--").\n\nDepends on: #300',
        )
    ]
    github.statuses = {ref(300): OPEN}
    assert feeder.feed_once().fed == ()
    assert states(tmp_path)["7"] == ("waiting-blocked", "waiting on #300")


def test_parse_touches_and_conflicts() -> None:
    body = (
        "Touches: `lib/a.py`, ./lib/b.py and docs/,  .github/workflows/ci.yml.\n"
        "* **Conflicts with:** #8, other/repo#9\n"
        "Conflicts with https://github.com/owner/app/pull/12"
    )
    lines = parse_gate_lines(body, HOME)
    assert lines.touches == {"lib/a.py", "lib/b.py", "docs/", ".github/workflows/ci.yml"}
    assert lines.conflicts_with == {ref(8), ref(9, "other/repo"), ref(12)}
    assert not lines.blocked_by


def test_parse_touches_ignores_parentheticals_and_prose_words() -> None:
    body = (
        "Touches: `src/index.css` (around line 700), `src/features/library/LibraryShell.tsx:580` "
        "(around line 580), Makefile, and the existing clearance test if one covers this width.\n"
    )
    lines = parse_gate_lines(body, HOME)
    assert lines.touches == {
        "src/index.css",
        "src/features/library/LibraryShell.tsx",
        "Makefile",
    }


def test_read_only_anchors_leave_preview_and_feed_building(tmp_path: Path) -> None:
    draft = body(extra="Touches: lib/a.py, ./lib/b.py")
    anchored = draft + (
        "\n## Context & Anchors\n"
        "See docs/guide.md and README.md. Compare `lib/c.py:42`, lib/d.py and lib/e.py.\n"
    )
    before = preview_ticket(draft, repo=HOME)
    after = preview_ticket(anchored, repo=HOME)
    assert before.paths == after.paths == ("lib/a.py", "lib/b.py")
    assert before.plan_mode == after.plan_mode == "none"
    assert before.start_state == after.start_state == "building"

    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=anchored, template=False)]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert go["state"] == after.start_state
    assert "- Start: building (2 expected writes, 2 in production code)" in head
    assert "- Plan mode:" not in head


@pytest.mark.parametrize(
    ("text", "mode", "reason"),
    [
        (body(risk="Risk: high", extra="Touches: lib/a.py"), "full", "high risk"),
        (body(plan="Plan first: yes", extra="Touches: lib/a.py"), "full", "Plan first: yes"),
        (body(extra="Touches: lib/a.py, lib/b.py, lib/c.py, lib/d.py, lib/e.py"), "full", "5 expected writes"),
        (body(extra="Touches: lib/a.py, lib/b.py, tests/test_a.py, docs/a.md"), "light",
         "4 expected writes, 2 in production code"),
        (body(extra="Touches: lib/a.py, lib/b.py, lib/c.py\nSee lib/d.py and lib/e.py."), "light", "3 expected writes"),
        (body(extra="Update lib/a.py, lib/b.py and lib/c.py."), "light", "3 paths in the ticket"),
    ],
    ids=["high-risk", "plan-first", "five-production", "four-total", "three-production-with-anchors", "legacy"],
)
def test_planning_routes_survive_write_scoping(tmp_path: Path, text: str, mode: str, reason: str) -> None:
    preview = preview_ticket(text, repo=HOME)
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=text, template=False)]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert preview.start_state == go["state"] == "planning"
    assert preview.plan_mode == mode
    assert f"- Plan mode: {mode}" in head
    assert reason in head


@pytest.mark.parametrize(
    "header",
    ["", "Touches: none", "Touches: N/A", "Touches: lib/", "Touches: lib/*.py", "Touches: ../other.py"],
)
def test_uncertain_writes_keep_prose_routing(header: str) -> None:
    assert plan_mode_for(header + "\nUpdate lib/a.py, lib/b.py and lib/c.py.") == "light"
    assert plan_mode_for(header + "\nUpdate lib/a.py, lib/b.py, lib/c.py, lib/d.py and lib/e.py.") == "full"


@pytest.mark.parametrize(
    ("first", "second", "collide"),
    [
        ("lib/a.py", "lib/a.py", True),
        ("lib/", "lib/a.py", True),
        ("lib/a.py", "lib/", True),
        ("lib/a.py", "lib/b.py", False),
        ("lib", "lib/a.py", False),
        ("lib/a.py", "lib/a.pyc", False),
    ],
)
def test_paths_collide_on_equal_or_folder(first: str, second: str, collide: bool) -> None:
    assert paths_collide(first, second) is collide


# --- gate decisions (pure) ----------------------------------------------------


def test_pr_blocker_done_only_when_merged() -> None:
    gated = {ref(5): blocked(4)}
    assert blocker_waits(gated, {ref(4): MERGED}) == {}
    assert blocker_waits(gated, {ref(4): OPEN_PULL})[ref(5)].reason == "waiting on #4"
    closed = blocker_waits(gated, {ref(4): CLOSED_PULL})[ref(5)]
    assert closed.reason == "waiting on #4 (closed without merge)"
    assert closed.attention == "blocker-closed"


def test_issue_blocker_done_when_closed_completed() -> None:
    gated = {ref(5): blocked(4)}
    assert blocker_waits(gated, {ref(4): DONE}) == {}
    assert blocker_waits(gated, {ref(4): OPEN})[ref(5)].attention is None


def test_a_blocker_closed_not_planned_or_missing_is_flagged() -> None:
    gated = {ref(5): blocked(4, 6, 7)}
    wait = blocker_waits(
        gated, {ref(4): NOT_PLANNED, ref(6): RefStatus(Progress.MISSING), ref(7): OPEN}
    )[ref(5)]
    assert wait.reason == "waiting on #4 (closed as not planned), #6 (not found), #7"
    assert wait.attention == "blocker-closed"
    missing = blocker_waits({ref(5): blocked(6)}, {ref(6): RefStatus(Progress.MISSING)})
    assert missing[ref(5)].attention == "blocker-missing"


def test_an_unread_blocker_waits_without_a_flag() -> None:
    wait = blocker_waits({ref(5): blocked(4)}, {})[ref(5)]
    assert wait.reason == "waiting on #4 (status unreadable)"
    assert wait.attention is None


def test_cycle_detection_two_and_three_long_and_self() -> None:
    gated = {
        ref(1): blocked(2),
        ref(2): blocked(1),
        ref(3): blocked(4),
        ref(4): blocked(5),
        ref(5): blocked(3),
        ref(6): blocked(6),
        ref(7): blocked(1),  # waits on a cycle member, but is not in one
    }
    waits = blocker_waits(gated, {r: OPEN for r in map(ref, range(1, 8))})
    assert {r.key for r, w in waits.items() if w.attention == "blocker-cycle"} == {
        "1", "2", "3", "4", "5", "6"
    }
    assert waits[ref(1)].reason == "waiting on a blocker cycle: #1 -> #2 -> #1"
    assert waits[ref(4)].reason == "waiting on a blocker cycle: #4 -> #5 -> #3 -> #4"
    assert waits[ref(6)].reason == "waiting on a blocker cycle: #6 -> #6"
    assert waits[ref(7)].reason == "waiting on #1" and waits[ref(7)].attention is None


def test_a_done_ticket_breaks_a_cycle() -> None:
    waits = blocker_waits({ref(1): blocked(2), ref(2): blocked(1)}, {ref(1): OPEN, ref(2): DONE})
    assert set(waits) == {ref(2)}
    assert waits[ref(2)].attention is None


def test_linear_status_types() -> None:
    assert linear_status("completed").progress is Progress.DONE
    assert linear_status("canceled").progress is Progress.UNFINISHED
    assert linear_status("started").progress is Progress.OPEN
    assert linear_status(None).progress is Progress.OPEN


def test_holds_collide_on_paths_and_conflicts_with_either_side() -> None:
    holds = Holds()
    holds.take(ref(8), (ref(501),), GateLines(touches=frozenset({"lib/"})))
    holds.take(ref(9), (), GateLines(conflicts_with=frozenset({ref(11)})))
    path = holds.collision(ref(10), GateLines(touches=frozenset({"lib/x.py"})))
    assert path is not None and path.reason == "waiting on file lib/x.py held by #8"
    by_pr = holds.collision(ref(12), GateLines(conflicts_with=frozenset({ref(501)})))
    assert by_pr is not None and by_pr.reason == "waiting on #8 (conflicts with it)"
    named = holds.collision(ref(11), GateLines())
    assert named is not None and named.reason == "waiting on #9 (conflicts with it)"
    assert holds.collision(ref(8), GateLines(touches=frozenset({"lib/x.py"}))) is None
    assert holds.collision(ref(13), GateLines(touches=frozenset({"docs/a.md"}))) is None



def test_holds_scope_paths_to_the_repo_and_keep_cross_repo_conflicts() -> None:
    holds = Holds()
    holds.take(ref(1), (), GateLines(touches=frozenset({"lib/x.py"})))
    holds.take(ref(9, "owner/lib"), (), GateLines(conflicts_with=frozenset({ref(5)})))
    assert holds.collision(ref(2, "owner/other-app"), GateLines(touches=frozenset({"lib/x.py"}))) is None
    same = holds.collision(ref(3), GateLines(touches=frozenset({"lib/"})))
    assert same is not None and same.reason == "waiting on file lib/x.py held by #1"
    across = holds.collision(ref(5), GateLines())
    assert across is not None and across.reason == "waiting on owner/lib#9 (conflicts with it)"
    named = holds.collision(ref(4, "owner/other-app"), GateLines(conflicts_with=frozenset({ref(1)})))
    assert named is not None and named.reason == "waiting on owner/app#1 (conflicts with it)"


def test_equal_paths_in_distinct_repos_feed_together(tmp_path: Path) -> None:
    orch = GITHUB_ORCH + (
        "  - repo: owner/other-app\n    factory_ref: main\n"
        "    intake:\n      label: factory:ready\n"
    )
    feeder, _, github, _ = make_feeder(tmp_path, orch=orch, box=3)
    github.issues[HOME] = [issue(1, body="Touches: lib/x.py", created_at=1)]
    github.issues["owner/other-app"] = [
        replace(issue(2, body="Touches: lib/x.py", created_at=2), repo="owner/other-app")
    ]
    report = feeder.feed_once()
    assert sorted(item.repo for item in report.fed) == ["owner/app", "owner/other-app"]
    assert report.blocked == 0

# --- the blocked-by gate in the feed loop -------------------------------------


def test_a_blocked_ticket_is_not_fed_until_every_blocker_is_done(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [issue(5, body="Blocked by #3, PR #4 and other/lib#9")]
    github.statuses = {ref(3): DONE, ref(4): OPEN_PULL, ref(9, "other/lib"): OPEN}
    assert feeder.feed_once().fed == ()
    assert states(tmp_path)["5"] == ("waiting-blocked", "waiting on #4, other/lib#9")
    github.statuses[ref(4)] = MERGED
    assert feeder.feed_once().fed == ()
    assert states(tmp_path)["5"] == ("waiting-blocked", "waiting on other/lib#9")
    github.statuses[ref(9, "other/lib")] = DONE
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-5"]
    assert states(tmp_path)["5"] == ("fed", None)


def test_dependent_is_fed_on_the_poll_after_its_blocker_merges(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [issue(1, created_at=1.0), issue(2, created_at=2.0, body="Blocked by #1")]
    github.statuses = {ref(1): OPEN}
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-1"]
    assert states(tmp_path)["2"] == ("waiting-blocked", "waiting on #1")
    assert feeder.feed_once().fed == ()  # #1's PR is still open
    # #1's PR (501) merges and closes #1. No relabel, no handoff.
    github.statuses[ref(1)] = DONE
    github.statuses[ref(501)] = MERGED
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-2"]


def test_issue_blocker_done_when_its_feeder_pr_merged(tmp_path: Path) -> None:
    # #1's PR merged into a non-default base, so GitHub left #1 open.
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [issue(1, created_at=1.0), issue(2, created_at=2.0, body="Blocked by #1")]
    github.statuses = {ref(1): OPEN, ref(501): OPEN_PULL}
    feeder.feed_once()
    assert feeder.feed_once().fed == ()
    github.statuses[ref(501)] = MERGED
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-2"]
    assert ref(501) in github.status_reads[-1]


def test_a_blocked_ticket_takes_no_room(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=1)
    github.issues[HOME] = [
        issue(1, created_at=1.0, body="Blocked by #40"),
        issue(2, created_at=2.0),
    ]
    github.statuses = {ref(40): OPEN}
    report = feeder.feed_once()
    assert fed_heads(github, report) == ["factory/issue-2"]
    assert report.blocked == 1 and report.waiting == 0
    assert states(tmp_path)["1"] == ("waiting-blocked", "waiting on #40")


def test_a_cycle_flags_every_participant_and_feeds_none(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [issue(4, body="Blocked by #5"), issue(5, body="Blocked by: #4")]
    github.statuses = {ref(4): OPEN, ref(5): OPEN}
    assert feeder.feed_once().fed == ()
    assert flags(tmp_path) == {(HOME, "4", "blocker-cycle"), (HOME, "5", "blocker-cycle")}
    assert states(tmp_path)["4"] == ("waiting-blocked", "waiting on a blocker cycle: #4 -> #5 -> #4")


def test_a_blocker_closed_unmerged_flags_needs_attention(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body="Blocked by open PR #6")]
    github.statuses = {ref(6): CLOSED_PULL}
    assert feeder.feed_once().fed == ()
    assert flags(tmp_path) == {(HOME, "7", "blocker-closed")}
    assert states(tmp_path)["7"] == ("waiting-blocked", "waiting on #6 (closed without merge)")


def test_a_blocker_closed_not_planned_flags_needs_attention(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body="Blocked by #6")]
    github.statuses = {ref(6): NOT_PLANNED}
    feeder.feed_once()
    assert flags(tmp_path) == {(HOME, "7", "blocker-closed")}


def test_attention_clears_when_the_cause_is_gone(tmp_path: Path) -> None:
    now = [10_000.0]
    feeder, _, github, _ = make_feeder(tmp_path, now=now)
    github.issues[HOME] = [issue(7, body="Blocked by #6"), issue(8, body="Blocked by #9")]
    github.statuses = {ref(6): NOT_PLANNED, ref(9): RefStatus(Progress.MISSING)}
    feeder.feed_once()
    assert flags(tmp_path) == {(HOME, "7", "blocker-closed"), (HOME, "8", "blocker-missing")}
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        raised = dict(connection.execute("SELECT ticket_id, raised_at FROM needs_attention"))
    now[0] += 60
    feeder.feed_once()  # still flagged: raised_at is kept, not bumped
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        assert dict(connection.execute("SELECT ticket_id, raised_at FROM needs_attention")) == raised
    github.statuses[ref(6)] = DONE  # reopened and completed
    github.issues[HOME] = [issue(7, body="Blocked by #6")]  # #8 lost its label
    now[0] += 60
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-7"]
    assert flags(tmp_path) == set()


def test_flags_of_a_project_whose_intake_read_failed_are_kept(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body="Blocked by #6")]
    github.statuses = {ref(6): NOT_PLANNED}
    feeder.feed_once()

    def broken(repo: str, label: str):
        raise RuntimeError("GitHub is down")

    github.github_intake = broken  # type: ignore[method-assign]
    feeder.feed_once()
    assert flags(tmp_path) == {(HOME, "7", "blocker-closed")}


def test_an_unreadable_status_fails_closed_without_a_flag(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body="Blocked by #6")]
    github.statuses = {ref(6): NOT_PLANNED}
    feeder.feed_once()
    github.fail["statuses"] = 1
    report = feeder.feed_once()
    assert report.fed == () and report.errors == 1
    assert states(tmp_path)["7"] == ("waiting-blocked", "waiting on #6 (status unreadable)")
    assert flags(tmp_path) == {(HOME, "7", "blocker-closed")}  # kept, not flapped


def test_linear_relation_blocker_waits_until_completed(tmp_path: Path) -> None:
    linear = FakeLinear()
    blocked_issue = replace(linear_issue("AUT-8"), blocked_by=(("AUT-7", "started"),))
    linear.issues = [blocked_issue]
    feeder, _, github, _ = make_feeder(tmp_path, orch=LINEAR_ORCH, linear=linear,
                                       factory_text=LINEAR_FACTORY_MD)
    assert feeder.feed_once().fed == ()
    assert states(tmp_path)["AUT-8"] == ("waiting-blocked", "waiting on AUT-7")
    assert github.status_reads == []  # Linear's relation came with the intake read
    linear.issues = [replace(blocked_issue, blocked_by=(("AUT-7", "canceled"),))]
    feeder.feed_once()
    assert flags(tmp_path) == {("acme/linear-app", "AUT-8", "blocker-closed")}
    linear.issues = [replace(blocked_issue, blocked_by=(("AUT-7", "completed"),))]
    assert [item.ticket_id for item in feeder.feed_once().fed] == ["AUT-8"]
    assert flags(tmp_path) == set()


def test_linear_description_blocked_by_line_resolves_on_the_project_repo(tmp_path: Path) -> None:
    linear = FakeLinear()
    linear.issues = [replace(linear_issue("AUT-8"), body="Blocked by #12" + TEMPLATE)]
    feeder, _, github, _ = make_feeder(tmp_path, orch=LINEAR_ORCH, linear=linear,
                                       factory_text=LINEAR_FACTORY_MD)
    github.statuses = {ref(12, "acme/linear-app"): OPEN_PULL}
    assert feeder.feed_once().fed == ()
    assert states(tmp_path)["AUT-8"] == ("waiting-blocked", "waiting on #12")
    github.statuses[ref(12, "acme/linear-app")] = MERGED
    assert [item.ticket_id for item in feeder.feed_once().fed] == ["AUT-8"]


def test_feeder_reads_statuses_once_per_poll_for_a_long_chain(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [issue(100, created_at=100.0)] + [
        issue(n, created_at=float(n), body=f"**Blocked by:** #{n - 1}") for n in range(101, 115)
    ]
    github.statuses = {ref(n): OPEN for n in range(100, 115)}
    for _ in range(3):
        feeder.feed_once()
    assert len(github.status_reads) == 3
    assert {ref(n) for n in range(100, 114)} <= github.status_reads[0]
    assert sum(1 for state, _ in states(tmp_path).values() if state == "waiting-blocked") == 14


def test_no_gate_lines_reads_only_the_fed_pr(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=1)
    github.issues[HOME] = [issue(1, created_at=1.0), issue(2, created_at=2.0)]
    feeder.feed_once()
    assert github.status_reads == []
    feeder.feed_once()
    assert github.status_reads == [frozenset({ref(501)})]
    assert states(tmp_path)["2"] == ("waiting-capacity", None)


def test_a_waiting_blocked_ticket_that_loses_its_label_is_forgotten(tmp_path: Path) -> None:
    now = [10_000.0]
    feeder, _, github, _ = make_feeder(tmp_path, now=now)
    github.issues[HOME] = [issue(2, body="Blocked by #1")]
    github.statuses = {ref(1): OPEN}
    feeder.feed_once()
    github.issues[HOME] = []
    now[0] += 60
    feeder.feed_once()
    assert "2" not in rows(tmp_path / "orch.db")


def test_existing_database_gains_the_new_columns(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"
    with sqlite3.connect(db) as connection:
        connection.execute(
            f"""CREATE TABLE {FEEDER_TABLE} (
                repo TEXT NOT NULL, issue TEXT NOT NULL, tracker TEXT NOT NULL,
                title TEXT NOT NULL, harness TEXT NOT NULL, state TEXT NOT NULL,
                urgent INTEGER NOT NULL DEFAULT 0, bug INTEGER NOT NULL DEFAULT 0,
                risk TEXT NOT NULL, issue_created_at REAL NOT NULL, branch TEXT,
                pr_number TEXT, ticket_id TEXT, brief_comment_id TEXT, go_comment_id TEXT,
                first_seen_at REAL NOT NULL, seen_at REAL NOT NULL, fed_at REAL, error TEXT,
                PRIMARY KEY (repo, issue))"""
        )
        connection.execute(
            f"INSERT INTO {FEEDER_TABLE} (repo, issue, tracker, title, harness, state, risk, "
            "issue_created_at, first_seen_at, seen_at, pr_number) "
            "VALUES ('owner/app', '3', 'github', 't', 'claude', 'done', 'low', 1, 1, 1, '77')"
        )
        ensure_tables(connection)
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({FEEDER_TABLE})")}
        assert {"waiting_reason", "touches", "conflicts", "released"} <= columns
        assert connection.execute(f"SELECT released FROM {FEEDER_TABLE}").fetchone() == (0,)
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(4)]
    assert len(feeder.feed_once().fed) == 1


# --- the file-conflict gate ---------------------------------------------------


@pytest.mark.parametrize(
    ("tickets", "winner"),
    [
        ([issue(9, created_at=1.0), issue(10, created_at=1.0)], "9"),
        ([issue(2, created_at=1.0), issue(3, created_at=5.0, labels=("factory:ready", "bug"))], "3"),
        ([issue(2, created_at=1.0, labels=("factory:ready", "bug")),
          issue(3, created_at=5.0, labels=("factory:ready", "urgent"))], "3"),
        ([issue(5, created_at=2.0), issue(6, created_at=1.0)], "6"),
    ],
)
def test_collision_keeps_urgent_then_bug_then_oldest_then_lower_number(
    tmp_path: Path, tickets, winner: str
) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [replace(item, body="Touches: lib/x.py" + TEMPLATE) for item in tickets]
    report = feeder.feed_once()
    assert fed_heads(github, report) == [f"factory/issue-{winner}"]
    (loser,) = {item.key for item in tickets} - {winner}
    assert states(tmp_path)[loser] == ("waiting-blocked", f"waiting on file lib/x.py held by #{winner}")


def test_two_tickets_sharing_a_path_are_not_selected_in_one_poll(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [
        issue(1, created_at=1.0, body="Touches: lib/"),
        issue(2, created_at=2.0, body="Touches: lib/feeder.py"),
        issue(3, created_at=3.0, body="Touches: docs/a.md"),
    ]
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-1", "factory/issue-3"]
    assert states(tmp_path)["2"] == ("waiting-blocked", "waiting on file lib/feeder.py held by #1")


def test_a_fed_ticket_with_an_open_pr_holds_its_paths(tmp_path: Path) -> None:
    now = [10_000.0]
    feeder, _, github, _ = make_feeder(tmp_path, box=3, now=now)
    github.issues[HOME] = [issue(1, body="Touches: lib/x.py")]
    feeder.feed_once()  # #1 is fed as PR 501
    github.statuses = {ref(501): OPEN_PULL}
    github.issues[HOME] = [issue(2, body="Touches: lib/x.py")]  # #1's label is gone
    now[0] += 60
    assert feeder.feed_once().fed == ()
    assert states(tmp_path)["2"] == ("waiting-blocked", "waiting on file lib/x.py held by #1")


@pytest.mark.parametrize("ended", [MERGED, CLOSED_PULL])
def test_a_holder_releases_when_its_pr_merges_or_closes(tmp_path: Path, ended) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [issue(1, created_at=1.0, body="Touches: lib/x.py"),
                           issue(2, created_at=2.0, body="Touches: lib/x.py")]
    github.statuses = {ref(501): OPEN_PULL}
    feeder.feed_once()
    assert feeder.feed_once().fed == ()
    github.statuses[ref(501)] = ended
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-2"]
    assert rows(tmp_path / "orch.db")["1"]["released"] == 1
    github.statuses[ref(501)] = OPEN_PULL
    feeder.feed_once()
    assert rows(tmp_path / "orch.db")["1"]["released"] == 1
    assert states(tmp_path)["2"][0] == "fed"


def test_conflicts_with_is_symmetric_and_matches_issue_or_pr_number(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [
        issue(1, created_at=1.0, body="Conflicts with #3"),
        issue(2, created_at=2.0),
        issue(3, created_at=3.0),
    ]
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-1", "factory/issue-2"]
    assert states(tmp_path)["3"] == ("waiting-blocked", "waiting on #1 (conflicts with it)")
    github.statuses = {ref(501): OPEN_PULL}
    github.issues[HOME].append(issue(4, created_at=4.0, body="Conflicts with: #502"))
    feeder.feed_once()  # #2 is fed as PR 502, which #4 names
    assert states(tmp_path)["3"] == ("waiting-blocked", "waiting on #1 (conflicts with it)")
    assert states(tmp_path)["4"] == ("waiting-blocked", "waiting on #2 (conflicts with it)")


def test_conflicts_with_an_open_pr_outside_the_feeder_waits(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(1, body="Conflicts with PR #113")]
    github.statuses = {ref(113): OPEN_PULL}
    assert feeder.feed_once().fed == ()
    assert states(tmp_path)["1"] == ("waiting-blocked", "waiting on #113 (conflicts with it)")
    github.statuses[ref(113)] = MERGED
    assert len(feeder.feed_once().fed) == 1


def test_a_conflicting_ticket_takes_no_room(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=2)
    github.issues[HOME] = [
        issue(1, created_at=1.0, body="Touches: lib/x.py"),
        issue(2, created_at=2.0, body="Touches: lib/x.py"),
        issue(3, created_at=3.0),
    ]
    report = feeder.feed_once()
    assert fed_heads(github, report) == ["factory/issue-1", "factory/issue-3"]
    assert report.blocked == 1 and report.waiting == 0


# --- visibility -----------------------------------------------------------------


def waiting_chain(tmp_path: Path):
    feeder, queue, github, _ = make_feeder(tmp_path, box=3)
    dispatcher_for(tmp_path, queue)
    github.issues[HOME] = [
        issue(1, created_at=1.0, body="Touches: lib/dashboard.py"),
        issue(2, created_at=2.0, body="Blocked by #1"),
        issue(3, created_at=3.0, body="Touches: lib/dashboard.py"),
        issue(4, created_at=4.0, body="Blocked by #5"),
        issue(5, created_at=5.0, body="Blocked by #4"),
    ]
    github.statuses = {ref(n): OPEN for n in range(1, 6)}
    feeder.feed_once()
    return feeder


def test_feeder_counts_and_items_carry_waiting_reasons(tmp_path: Path) -> None:
    waiting_chain(tmp_path)
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        assert feeder_counts(connection) == {
            "eligible": 5, "fed": 1, "waiting_capacity": 0, "waiting_blocked": 4
        }
        reasons = {item["issue"]: item["waiting_reason"] for item in feeder_items(connection)}
    assert reasons["1"] is None
    assert reasons["2"] == "waiting on #1"
    assert reasons["3"] == "waiting on file lib/dashboard.py held by #1"


def test_orch_status_shows_waiting_reasons(tmp_path: Path) -> None:
    from lib.status import SQLiteStatusReader, build_status, render

    waiting_chain(tmp_path)
    reader = SQLiteStatusReader(tmp_path / "orch.db")
    text = render(build_status(reader, reader, clock=lambda: 20_000.0,
                               feeder=reader.feeder(), attention=reader.attention()))
    assert ("Feeder — eligible 5, fed 1, waiting for capacity 0, "
            "waiting on blockers or files 4") in text
    assert "owner/app#2 waiting on #1" in text
    assert "owner/app#3 waiting on file lib/dashboard.py held by #1" in text


def test_status_and_dashboard_list_the_blocker_flags(tmp_path: Path) -> None:
    from lib.dashboard import collect_snapshot
    from lib.status import SQLiteStatusReader, build_status, render

    waiting_chain(tmp_path)
    reader = SQLiteStatusReader(tmp_path / "orch.db")
    text = render(build_status(reader, reader, clock=lambda: 20_000.0,
                               feeder=reader.feeder(), attention=reader.attention()))
    assert "owner/app#4 blocker-cycle: waiting on a blocker cycle: #4 -> #5 -> #4" in text
    snapshot = collect_snapshot(tmp_path / "orch.db", tmp_path / "none.log", now=20_000.0)
    flagged = {(item["ticket_id"], item["detail"]) for item in snapshot["attention"]["items"]
               if item["kind"] == "needs-attention"}
    assert flagged == {
        ("4", "blocker-cycle: waiting on a blocker cycle: #4 -> #5 -> #4"),
        ("5", "blocker-cycle: waiting on a blocker cycle: #5 -> #4 -> #5"),
    }


def test_dashboard_snapshot_shows_waiting_reasons(tmp_path: Path) -> None:
    from lib.dashboard import collect_snapshot

    waiting_chain(tmp_path)
    snapshot = collect_snapshot(tmp_path / "orch.db", tmp_path / "none.log", now=20_000.0)
    assert snapshot["feeder"]["waiting_blocked"] == 4
    items = {item["issue"]: item for item in snapshot["feeder"]["items"]}
    assert items["2"]["state"] == "waiting-blocked"
    assert items["2"]["reason"] == "waiting on #1"
    assert items["1"]["reason"] is None


def test_dashboard_page_renders_the_feeder_reason(tmp_path: Path) -> None:
    from lib.dashboard import collect_snapshot, render_pages

    waiting_chain(tmp_path)
    page = render_pages(
        collect_snapshot(tmp_path / "orch.db", tmp_path / "none.log", now=20_000.0)
    )["backlog.html"]
    assert '<ul class="gates">' in page
    assert 'data-counter="gated"><span class="bl-n">4</span>' in page
    dep_row = re.search(r'<li class="gate" data-gate="owner/app#1">.*?</li>', page, re.S)
    assert dep_row
    assert ">app#1</a>" in dep_row.group(0)
    assert '<b class="gate-n">1</b><span class="tk">app#2</span>' in dep_row.group(0)
    file_row = re.search(r'<li class="gate" data-gate="owner/app#1 lib/dashboard\.py">.*?</li>', page, re.S)
    assert file_row
    assert '<b class="m">lib/dashboard.py</b>' in file_row.group(0)
    assert "app#1 · lib/dashboard.py" in file_row.group(0)
    assert '<b class="gate-n">1</b><span class="tk">app#3</span>' in file_row.group(0)


def test_a_released_blocker_still_counts_through_its_merged_pr(tmp_path: Path) -> None:
    # #1 holds lib/x.py; its PR merges into a non-default base, so #1 stays open.
    feeder, _, github, _ = make_feeder(tmp_path, box=1)
    github.issues[HOME] = [issue(1, created_at=1.0, body="Touches: lib/x.py"),
                           issue(2, created_at=2.0, body="Blocked by #1")]
    github.statuses = {ref(1): OPEN, ref(501): MERGED}
    feeder.feed_once()  # #1 fed as PR 501; #2 waits on #1
    feeder.feed_once()  # 501 merged: #1 released; #2 unblocked but the box is full
    assert rows(tmp_path / "orch.db")["1"]["released"] == 1
    assert states(tmp_path)["2"] == ("waiting-capacity", None)
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        connection.execute(f"UPDATE {FEEDER_TABLE} SET fed_at = 0 WHERE issue = '1'")
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-2"]


# --- #157 review round 1 --------------------------------------------------------


def test_an_unreadable_external_conflict_keeps_the_ticket_waiting(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(1, body="Conflicts with PR #113")]
    github.statuses = {ref(113): OPEN_PULL}
    assert not feeder.feed_once().fed
    github.fail["statuses"] = 1
    report = feeder.feed_once()
    assert not report.fed
    assert states(tmp_path)["1"] == ("waiting-blocked", "waiting on #113 (status unreadable)")


def test_a_held_conflict_matches_the_candidates_existing_pr(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.pulls[(HOME, 113)] = {"head": "factory/issue-2", "state": "closed"}
    github.issues[HOME] = [issue(1, body="Conflicts with PR #113")]
    github.statuses = {ref(113): CLOSED_PULL}
    assert len(feeder.feed_once().fed) == 1
    github.pulls[(HOME, 113)]["state"] = "open"
    github.statuses = {ref(113): OPEN_PULL, ref(501): OPEN_PULL}
    github.issues[HOME].append(issue(2, created_at=2000))
    report = feeder.feed_once()
    assert not report.fed
    assert report.blocked == 1
    assert states(tmp_path)["2"] == ("waiting-blocked", "waiting on #1 (conflicts with it)")


def test_linear_cycle_across_projects_flags_both(tmp_path: Path) -> None:
    class CrossProject:
        def linear_intake(self, project_ids: frozenset[str], state: str, assignees) -> list:
            if project_ids == frozenset({"proj-1"}):
                return [replace(linear_issue("AUT-1"), blocked_by=(("AUT-2", "started"),))]
            return [replace(linear_issue("AUT-2"), repo="acme/other-app",
                            blocked_by=(("AUT-1", "started"),))]

    orch = LINEAR_ORCH + (
        "  - repo: acme/other-app\n"
        "    factory_ref: dev\n"
        "    linear_project_id: proj-2\n"
        "    intake:\n"
        "      linear_state: In Progress\n"
    )
    feeder, queue, _, _ = make_feeder(tmp_path, orch=orch, factory_text=LINEAR_FACTORY_MD,
                                      linear=CrossProject())
    report = feeder.feed_once()
    with queue.connect() as connection:
        flags = sorted(tuple(row) for row in connection.execute(
            "SELECT repo, ticket_id, reason FROM needs_attention"))
    assert (len(report.fed), report.blocked) == (0, 2)
    assert flags == [
        ("acme/linear-app", "AUT-1", "blocker-cycle"),
        ("acme/other-app", "AUT-2", "blocker-cycle"),
    ]


def test_linear_blocker_in_flight_in_another_project_counts_through_its_pr(
    tmp_path: Path,
) -> None:
    class CrossProject(FakeLinear):
        def __init__(self) -> None:
            super().__init__()
            self.second: list = []

        def linear_intake(self, project_ids: frozenset[str], state: str, assignees) -> list:
            return self.issues if project_ids == frozenset({"proj-1"}) else self.second

    orch = LINEAR_ORCH + (
        "  - repo: acme/other-app\n"
        "    factory_ref: dev\n"
        "    linear_project_id: proj-2\n"
        "    intake:\n"
        "      linear_state: In Progress\n"
    )
    linear = CrossProject()
    linear.issues = [linear_issue("AUT-1")]
    now = [10_000.0]
    feeder, _, github, _ = make_feeder(tmp_path, orch=orch, factory_text=LINEAR_FACTORY_MD,
                                       linear=linear, now=now)
    assert len(feeder.feed_once().fed) == 1
    pull = int(rows(tmp_path / "orch.db")["AUT-1"]["pr_number"])
    linear.second = [replace(linear_issue("AUT-2"), repo="acme/other-app",
                             blocked_by=(("AUT-1", "started"),))]
    github.statuses = {github_ref("acme/linear-app", pull): MERGED}
    now[0] += 60
    assert [item.ticket_id for item in feeder.feed_once().fed] == ["AUT-2"]


def test_readers_accept_the_feeder_schema_before_migration(tmp_path: Path) -> None:
    from lib.dashboard import collect_snapshot
    from lib.status import SQLiteStatusReader

    db = tmp_path / "old.db"
    with sqlite3.connect(db) as connection:
        ensure_tables(connection)
        for column in ("waiting_reason", "touches", "conflicts", "released"):
            connection.execute(f"ALTER TABLE {FEEDER_TABLE} DROP COLUMN {column}")
        connection.execute(
            f"INSERT INTO {FEEDER_TABLE} (repo, issue, tracker, title, harness, state, risk, "
            "issue_created_at, first_seen_at, seen_at) "
            "VALUES ('owner/app', '3', 'github', 't', 'claude', 'eligible', 'low', 1, 1, 10000)"
        )
        connection.execute("INSERT INTO feeder_poll(id, at) VALUES (1, 10000)")
    state = SQLiteStatusReader(db).feeder()
    assert state is not None and [item.reason for item in state.items] == [None]
    collect_snapshot(db, tmp_path / "none.log", now=10000)


@pytest.mark.parametrize("reused", [True, False])
def test_a_ticket_selected_this_poll_holds_under_its_pr_number(tmp_path: Path, reused) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    number = 113 if reused else 501
    if reused:
        github.pulls[(HOME, 113)] = {"head": "factory/issue-1", "base": "main", "state": "open"}
        github.statuses = {ref(113): CLOSED_PULL}
    github.issues[HOME] = [
        issue(1, created_at=1000),
        issue(2, created_at=2000, body=f"Conflicts with PR #{number}"),
    ]
    report = feeder.feed_once()
    assert [item.ticket_id for item in report.fed] == [str(number)]
    assert report.blocked == 1
    assert states(tmp_path)["2"] == ("waiting-blocked", "waiting on #1 (conflicts with it)")


def test_a_resumed_feed_whose_pr_closed_releases_its_hold_this_poll(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [issue(1, body="Touches: lib/a.py")]
    github.fail["labels"] = 1
    assert feeder.feed_once().errors == 1
    github.pulls[(HOME, 501)]["state"] = "closed"
    github.statuses = {ref(501): CLOSED_PULL}
    github.issues[HOME].append(issue(2, created_at=2000, body="Touches: lib/a.py"))
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-2"]


RED_SHA = "c0ffee12" + "0" * 32
MAIN = (HOME, "main")


def check(name: str, conclusion: str | None, run_id: str = "900", head: str = RED_SHA) -> BaseCheck:
    return BaseCheck(name, conclusion, run_id, "1", head)


def test_a_red_required_check_stops_the_line_at_the_newest_red_head() -> None:
    red = main_red(
        {
            "test (2/3)": check("test (2/3)", "failure", "901"),
            "test (1/3)": check("test (1/3)", "cancelled", "900", "f" * 40),
            "test (3/3)": check("test (3/3)", "success"),
            "lint": check("lint", "failure"),
        },
        ("test (*)",),
    )
    assert red is not None
    assert line_stop(red.wait, ("factory:ready",)) == Wait(
        "main is red at c0ffee12: test (1/3), test (2/3)"
    )


@pytest.mark.parametrize(
    ("checks", "required"),
    [
        ({"lint": check("lint", "failure")}, ("test (*)",)),
        ({"test (1/3)": check("test (1/3)", "success")}, ("test (*)",)),
        ({"test (1/3)": check("test (1/3)", None)}, ("test (*)",)),
        ({"test (1/3)": check("test (1/3)", "failure")}, ()),
        ({}, ("test (*)",)),
    ],
)
def test_main_is_not_red_without_a_red_required_check(checks, required) -> None:
    assert main_red(checks, required) is None


def test_a_main_fix_ticket_passes_a_stopped_line() -> None:
    red = main_red({"test (1/3)": check("test (1/3)", "failure")}, ("test (*)",))
    assert red is not None
    assert line_stop(red.wait, ("factory:ready", "Factory:Main-Fix")) is None


def test_a_red_main_starts_only_its_main_fix_but_finishes_one_in_flight(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, factory_text=REQUIRED_MD, box=4)
    github.issues[HOME] = [issue(1, created_at=1000)]
    github.fail["pull"] = 1
    assert feeder.feed_once().fed == ()
    assert states(tmp_path)["1"][0] == "error"
    github.main_checks[MAIN] = {"test (2/3)": check("test (2/3)", "failure")}
    github.issues[HOME] += [issue(2, created_at=2000), issue(3, created_at=3000)]
    github.check_reads.clear()

    report = feeder.feed_once()

    assert fed_heads(github, report) == ["factory/issue-1", "factory/issue-900"]
    assert report.blocked == 2
    stopped = ("waiting-blocked", "main is red at c0ffee12: test (2/3)")
    assert [states(tmp_path)[key] for key in ("2", "3")] == [stopped, stopped]
    assert github.check_reads == [MAIN]
    github.main_checks[MAIN] = {"test (2/3)": check("test (2/3)", "success", "902")}
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-2", "factory/issue-3"]


def test_a_main_fix_ticket_is_fed_while_main_is_red(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, factory_text=REQUIRED_MD)
    github.main_checks[MAIN] = {"test (1/3)": check("test (1/3)", "failure")}
    github.issues[HOME] = [issue(1), issue(2, labels=("factory:ready", "factory:main-fix"))]
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-2", "factory/issue-900"]


def test_an_unreadable_main_ci_keeps_the_line_stopped(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, factory_text=REQUIRED_MD)
    github.issues[HOME] = [issue(1)]
    github.fail["base_checks"] = 1
    report = feeder.feed_once()
    assert (report.fed, report.errors) == ((), 1)
    assert states(tmp_path)["1"] == ("waiting-blocked", "main CI unreadable for main")
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-1"]


def test_a_project_without_required_checks_never_reads_main_ci(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.main_checks[MAIN] = {"test (1/3)": check("test (1/3)", "failure")}
    github.issues[HOME] = [issue(1)]
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-1"]
    assert github.check_reads == []


def test_a_red_main_stops_a_ticket_whose_failed_feed_never_began(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, factory_text=REQUIRED_MD)
    github.issues[HOME] = [issue(1)]
    github.fail["branch_sha"] = 1
    assert feeder.feed_once().errors == 1
    row = rows(tmp_path / "orch.db")["1"]
    assert (row["state"], row["branch"], row["pr_number"]) == ("error", None, None)
    github.main_checks[MAIN] = {"test (1/3)": check("test (1/3)", "failure")}
    github.check_reads.clear()

    report = feeder.feed_once()

    assert (fed_heads(github, report), report.blocked) == (["factory/issue-900"], 1)
    assert github.check_reads == [MAIN]
    assert states(tmp_path)["1"] == ("waiting-blocked", "main is red at c0ffee12: test (1/3)")


def test_a_red_main_lets_a_begun_feed_finish_after_a_stack_hold(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, factory_text=REQUIRED_MD)
    github.issues[HOME] = [issue(1)]
    github.fail["labels"] = 1
    assert feeder.feed_once().errors == 1
    assert rows(tmp_path / "orch.db")["1"]["pr_number"] == "501"
    shared = "a" * 40
    github.branch_commits[(HOME, "factory/issue-1")] = (shared, "c" * 40)
    github.branches[(HOME, "factory/issue-108")] = shared
    github.branch_commits[(HOME, "factory/issue-108")] = (shared,)
    github.pulls[(HOME, 113)] = {"head": "factory/issue-108", "base": "main", "title": "t",
                                 "body": "", "draft": True}
    feeder.feed_once()
    assert states(tmp_path)["1"][0] == "waiting-blocked"
    github.pulls[(HOME, 113)]["state"] = "closed"
    github.main_checks[MAIN] = {"test (1/3)": check("test (1/3)", "failure")}

    report = feeder.feed_once()

    assert [ref.ticket_id for ref in report.fed] == ["501", "502"]
    assert rows(tmp_path / "orch.db")["1"]["state"] == "fed"


# --- stacked targets (#1449) --------------------------------------------------


def test_stacked_lines_drops_only_the_parent() -> None:
    lines = GateLines(blocked_by=frozenset({ref(6), ref(9)}), touches=frozenset({"lib/x.py"}))

    stacked = stacked_lines(lines, frozenset({ref(6), ref(113)}))

    assert stacked == GateLines(blocked_by=frozenset({ref(9)}), touches=frozenset({"lib/x.py"}))


def test_stacked_lines_is_none_when_no_blocker_names_the_parent() -> None:
    assert stacked_lines(blocked(9), frozenset({ref(6), ref(113)})) is None
    assert stacked_lines(GateLines(), frozenset({ref(113)})) is None


PARENT_HEAD = "factory/issue-6"


def child(number: int, depends: str, *, target: bool = True) -> object:
    extra = f"Target branch: {PARENT_HEAD}" if target else ""
    return issue(number, created_at=float(number), body=body(depends=depends, extra=extra), template=False)


def with_open_parent(tmp_path: Path):
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [issue(6, created_at=6.0)]
    assert fed_heads(github, feeder.feed_once()) == [PARENT_HEAD]
    github.statuses = {ref(6): OPEN, ref(501): OPEN_PULL, ref(9): OPEN}
    return feeder, github


def test_a_stacked_github_child_feeds_while_its_parent_pr_is_open(tmp_path: Path) -> None:
    feeder, github = with_open_parent(tmp_path)
    github.issues[HOME] = [child(7, "Depends on: #6"), child(8, "Depends on: #6", target=False)]

    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-7"]

    assert github.pulls[(HOME, 502)]["base"] == PARENT_HEAD
    assert states(tmp_path)["7"] == ("fed", None)
    assert states(tmp_path)["8"] == ("waiting-blocked", "waiting on #6")


def test_a_child_naming_the_parent_pr_feeds_while_it_is_open(tmp_path: Path) -> None:
    feeder, github = with_open_parent(tmp_path)
    github.issues[HOME] = [child(7, "Depends on: PR #501")]

    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-7"]


def test_the_same_child_without_a_target_waits_on_its_open_parent(tmp_path: Path) -> None:
    feeder, github = with_open_parent(tmp_path)
    github.issues[HOME] = [child(7, "Depends on: #6", target=False)]

    assert feeder.feed_once().fed == ()

    assert states(tmp_path)["7"] == ("waiting-blocked", "waiting on #6")


def test_a_second_open_blocker_still_holds_a_stacked_child(tmp_path: Path) -> None:
    feeder, github = with_open_parent(tmp_path)
    github.issues[HOME] = [child(7, "Depends on: #6, #9")]

    assert feeder.feed_once().fed == ()

    assert states(tmp_path)["7"] == ("waiting-blocked", "waiting on #9")
    github.statuses[ref(9)] = DONE
    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-7"]


@pytest.mark.parametrize("depends", ["Depends on: none", "Depends on: #9"])
def test_a_stacked_target_without_depends_on_the_parent_is_refused(tmp_path: Path, depends: str) -> None:
    feeder, github = with_open_parent(tmp_path)
    github.issues[HOME] = [child(7, depends)]

    report = feeder.feed_once()
    feeder.feed_once()

    assert report.fed == () and report.refused == 1
    state, reason = states(tmp_path)["7"]
    assert state == "refused-intake"
    assert reason == (
        f"`Target branch: {PARENT_HEAD}` is the head of open PR #501, "
        "but no `Depends on` line names #501 or its ticket"
    )
    assert [json.loads(wake["detail"])["defects"] for wake in wakes(tmp_path)] == [["stack-without-depends"]]


def test_a_target_whose_pr_merged_gates_as_usual(tmp_path: Path) -> None:
    feeder, github = with_open_parent(tmp_path)
    github.pulls[(HOME, 501)]["merged"] = True
    github.pulls[(HOME, 501)]["state"] = "closed"
    github.statuses[ref(501)] = MERGED
    github.issues[HOME] = [child(7, "Depends on: none")]

    assert fed_heads(github, feeder.feed_once()) == ["factory/issue-7"]


def test_an_unread_stack_parent_holds_the_child(tmp_path: Path) -> None:
    feeder, github = with_open_parent(tmp_path)
    github.issues[HOME] = [child(7, "Depends on: none")]
    github.fail["find_pull"] = 1

    report = feeder.feed_once()

    assert report.fed == () and report.errors == 1
    assert states(tmp_path)["7"] == (
        "waiting-blocked", f"open PR on target branch {PARENT_HEAD} was not read"
    )
    feeder.feed_once()
    assert states(tmp_path)["7"][0] == "refused-intake"


def test_a_stacked_linear_child_feeds_while_its_parent_is_agent_reviewed(tmp_path: Path) -> None:
    linear = FakeLinear()
    linear.issues = [linear_issue("AUT-6")]
    feeder, _, github, _ = make_feeder(tmp_path, orch=LINEAR_ORCH, linear=linear,
                                       factory_text=LINEAR_FACTORY_MD)
    assert [item.ticket_id for item in feeder.feed_once().fed] == ["AUT-6"]
    parent_head = linear_issue("AUT-6").branch
    stacked = replace(
        linear_issue("AUT-7"),
        body=body(extra=f"Target branch: {parent_head}"),
        blocked_by=(("AUT-6", "started"),),
    )
    unstacked = replace(linear_issue("AUT-8"), blocked_by=(("AUT-6", "started"),))
    linear.issues = [stacked, unstacked]

    assert [item.ticket_id for item in feeder.feed_once().fed] == ["AUT-7"]

    (pull,) = [pull for pull in github.pulls.values() if pull["head"] == stacked.branch]
    assert pull["base"] == parent_head
    assert states(tmp_path)["AUT-8"] == ("waiting-blocked", "waiting on AUT-6")


# --- trusted split lineage (issue #6454) ----------------------------------------

SPLIT = "owner/repo"
OTHER = "other/repo"
PARENT, PARENT_PR = 4874, 42
LINEAGE_ORCH = GITHUB_ORCH.replace("owner/app", SPLIT) + (
    f"  - repo: {OTHER}\n    factory_ref: main\n    intake:\n      label: factory:ready\n"
)
LINEAGE_MD = FACTORY_MD.replace("max_holders_per_path: 1", "max_holders_per_path: 2")
SPLIT_RISK = "Risk: high\nPlan first: yes\nDepends on: none\n\n## Acceptance criteria\n"
SPLIT_TOUCHES = "Touches: lib/dispatch/qa.py, lib/dispatch/gate.py, lib/dispatch/plan.py\n"
SPLIT_PARENT = (
    SPLIT_TOUCHES + SPLIT_RISK
    + "- Gate honors the check.\n- Gate logs the check.\n- Worker honors the check.\n"
)
SPLIT_PLAN = (
    "## Plan\n- ac-1: Gate honors it.\n- ac-2: Gate logs it.\n- ac-3: Worker honors it.\n\n"
    "## Proposed split\n\n"
    "### Gate\n- ac-1: review: lib/dispatch/qa.py honors it.\n"
    "- ac-2: review: lib/dispatch/gate.py logs it.\n\nEstimate: 140\n\n"
    "### Worker\n- ac-3: review: lib/dispatch/plan.py honors it.\n\nEstimate: 160\n"
)
NESTED_PLAN = (
    "## Plan\n- ac-1: Gate honors it.\n- ac-2: Gate logs it.\n\n"
    "## Proposed split\n\n"
    "### Check\n- ac-1: review: lib/dispatch/qa.py honors it.\n\nEstimate: 140\n\n"
    "### Log\n- ac-2: review: lib/dispatch/gate.py logs it.\n\nEstimate: 160\n"
)
SIBLING_PARENT = (
    "Touches: lib/dispatch/qa.py\n" + SPLIT_RISK
    + "- Gate honors the check.\n- Gate logs the check.\n- Gate counts the check.\n"
)
SIBLING_PLAN = (
    "## Plan\n- ac-1: Gate honors it.\n- ac-2: Gate logs it.\n- ac-3: Gate counts it.\n\n"
    "## Proposed split\n\n"
    + "".join(
        f"### Part {n}\n- ac-{n}: review: lib/dispatch/qa.py {verb} it.\nDepends on: none\n\nEstimate: 100\n\n"
        for n, verb in ((1, "honors"), (2, "logs"), (3, "counts"))
    )
)


def auto_split(path: Path, parent_body: str, plan: str = SPLIT_PLAN, *, parent: int = PARENT,
               filed: tuple[int, ...] = (), fail_at: int = 0):
    path.mkdir()
    flow = RiskSplitFlow(path, risk="high", issue_body=parent_body, fail_at=fail_at)
    flow.parent_number = parent
    flow.actions.issues.update({number: ("earlier", "", ()) for number in filed})
    assert flow.plan("500", "ac=met", estimated(300, plan)) == "auto-split"
    return flow


def lineage_of(flow) -> list[tuple[str, int, int, int]]:
    with flow.queue.connect() as connection:
        return [tuple(row) for row in connection.execute("SELECT * FROM split_lineage ORDER BY child_issue")]


def children(flow, *numbers: int):
    return {
        number: issue(number, repo=SPLIT, title=title, body=text, labels=labels, template=False,
                      created_at=float(number))
        for number, (title, text, labels) in flow.actions.issues.items()
        if not numbers or number in numbers
    }


def peer(number: int, conflicts: str = "", *, repo: str = SPLIT, created_at: float = 1.0):
    line = f"Conflicts with {conflicts}\n" if conflicts else ""
    return issue(number, repo=repo, body=f"{line}Touches: docs/peer-{number}.md", created_at=created_at)


def lineage_feeder(tmp_path: Path, *flows):
    path = tmp_path / f"feeder-{len(list(tmp_path.glob('feeder-*')))}"
    path.mkdir()
    feeder, _, github, _ = make_feeder(path, orch=LINEAGE_ORCH, factory_text=LINEAGE_MD, box=6)
    with sqlite3.connect(path / "orch.db") as connection:
        for flow in flows:
            with flow.queue.connect() as source:
                (schema,) = source.execute(
                    "SELECT sql FROM sqlite_master WHERE name = 'split_lineage'"
                ).fetchone()
            connection.execute(schema.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS"))
            connection.executemany(
                "INSERT OR IGNORE INTO split_lineage VALUES (?, ?, ?, ?)", lineage_of(flow)
            )
    github.statuses.update({ref(PARENT, SPLIT): OPEN, ref(PARENT_PR, SPLIT): CLOSED_PULL})
    return feeder, github, path


def feed(feeder, github, *tickets) -> list[str]:
    github.issues = {}
    for item in tickets:
        github.issues.setdefault(item.repo, []).append(item)
    return [f"{item.repo}#{item.ticket_id}" for item in feeder.feed_once().fed]


def state_of(path: Path, item) -> tuple[str, str | None]:
    with sqlite3.connect(path / "orch.db") as connection:
        return connection.execute(
            f"SELECT state, waiting_reason FROM {FEEDER_TABLE} WHERE repo = ? AND issue = ?",
            (item.repo.lower(), item.key),
        ).fetchone()


def fed_pull(path: Path, item) -> Ref:
    with sqlite3.connect(path / "orch.db") as connection:
        (number,) = connection.execute(
            f"SELECT pr_number FROM {FEEDER_TABLE} WHERE repo = ? AND issue = ?",
            (item.repo.lower(), item.key),
        ).fetchone()
    return ref(int(number), item.repo)


def assert_excluded(tmp_path: Path, flows, first, second, statuses=()) -> None:
    """first is fed alone; second, added on the next poll, waits on it."""
    feeder, github, path = lineage_feeder(tmp_path, *flows)
    github.statuses.update(dict(statuses))
    assert feed(feeder, github, first) == [f"{first.repo}#{fed_pull(path, first).key}"]
    assert feed(feeder, github, first, second) == []
    label = f"#{first.key}" if first.repo == second.repo else f"{first.repo}#{first.key}"
    assert state_of(path, second) == ("waiting-blocked", f"waiting on {label} (conflicts with it)")


def assert_together(tmp_path: Path, flows, *tickets, statuses=()) -> None:
    feeder, github, path = lineage_feeder(tmp_path, *flows)
    github.statuses.update(dict(statuses))
    fed = feed(feeder, github, *tickets)
    assert len(fed) == len(tickets), [state_of(path, item) for item in tickets]


def test_holds_lineage_widens_conflict_identity_but_never_self_identity() -> None:
    ancestors = frozenset({ref(PARENT), ref(PARENT_PR)})
    holds = Holds(lineage={ref(300): ancestors, ref(301): ancestors})
    holds.take(ref(300), (ref(501),), GateLines(touches=frozenset({"lib/x.py"})))
    assert holds.conflict_aliases(ref(300)) == ancestors
    assert holds.conflict_aliases(ref(900)) == frozenset()
    sibling = holds.collision(ref(301), GateLines(touches=frozenset({"lib/x.py"})))
    assert sibling is not None and sibling.reason == "waiting on file lib/x.py held by #300"
    names_parent = GateLines(conflicts_with=frozenset({ref(PARENT)}))
    assert holds.collision(ref(301), names_parent) is None
    for named in (ref(PARENT), ref(PARENT_PR)):
        wait = holds.collision(ref(900), GateLines(conflicts_with=frozenset({named})))
        assert wait is not None and wait.reason == "waiting on #300 (conflicts with it)"
    holds.drop(ref(300))
    holds.take(ref(900), (), names_parent)
    wait = holds.collision(ref(301), GateLines())
    assert wait is not None and wait.reason == "waiting on #900 (conflicts with it)"
    assert Holds().collision(ref(301), GateLines()) is None
    holds.drop(ref(900))
    holds.take(ref(PARENT_PR), (), GateLines())
    direct = holds.collision(ref(301), GateLines(conflicts_with=frozenset({ref(PARENT_PR)})))
    assert direct is not None and direct.reason == f"waiting on #{PARENT_PR} (conflicts with it)"


@pytest.mark.parametrize("order", ["child-first", "peer-first"])
def test_lineage_parent_exclusion_holds_children_in_either_order(tmp_path: Path, order: str) -> None:
    parent_body = f"Conflicts with #900, {OTHER}#77\n" + SPLIT_PARENT
    flow = auto_split(tmp_path / "split", parent_body)
    filed = children(flow)
    assert list(filed) == [300, 301]
    assert lineage_of(flow) == [(SPLIT, 300, PARENT, PARENT_PR), (SPLIT, 301, PARENT, PARENT_PR)]

    previews = {number: preview_ticket(item.body, repo=SPLIT, labels=item.labels) for number, item in filed.items()}
    assert {number: p.risk for number, p in previews.items()} == {300: "high", 301: "high"}
    assert set(previews[300].paths) == {"lib/dispatch/qa.py", "lib/dispatch/gate.py"}
    assert previews[301].paths == ("lib/dispatch/plan.py",)
    criteria = [found for item in filed.values() for found in re.findall(r"^- (ac-\d+):", item.body, re.M)]
    assert sorted(criteria) == ["ac-1", "ac-2", "ac-3"]
    assert (previews[300].dependencies, previews[301].dependencies) == ((), (ref(300, SPLIT),))
    for p in previews.values():
        assert set(p.conflicts) == {ref(900, SPLIT), ref(77, OTHER)}

    business = peer(900, created_at=1.0)
    child = filed[300]
    first, second = (child, business) if order == "child-first" else (business, child)
    assert_excluded(tmp_path, [flow], first, second)

    feeder, github, path = lineage_feeder(tmp_path, flow)
    github.statuses[ref(300, SPLIT)] = DONE
    for item in filed.values():
        github.issues = {SPLIT: [item]}
        feeder.feed_once()
        with sqlite3.connect(path / "orch.db") as connection:
            touches, conflicts = connection.execute(
                f"SELECT touches, conflicts FROM {FEEDER_TABLE} WHERE issue = ?", (item.key,)
            ).fetchone()
        preview = previews[int(item.key)]
        assert set(json.loads(touches)) == set(preview.paths)
        assert {Ref(*found) for found in json.loads(conflicts)} == set(preview.conflicts)


@pytest.mark.parametrize("named", [f"#{PARENT}", f"PR #{PARENT_PR}"], ids=["parent-issue", "parent-pr"])
@pytest.mark.parametrize("order", ["child-first", "peer-first"])
def test_lineage_peer_naming_parent_excludes_each_child(tmp_path: Path, named: str, order: str) -> None:
    flow = auto_split(tmp_path / "split", SPLIT_PARENT)
    filed = children(flow)
    assert all(not parse_gate_lines(item.body, SPLIT).conflicts_with for item in filed.values())
    business = peer(900, named)
    for child in filed.values():
        first, second = (child, business) if order == "child-first" else (business, child)
        assert_excluded(tmp_path, [flow], first, second, {ref(300, SPLIT): DONE})


@pytest.mark.parametrize("parent_body", [SPLIT_PARENT, SPLIT_PARENT.removeprefix(SPLIT_TOUCHES)],
                         ids=["touches", "no-touches"])
def test_lineage_peer_filed_after_the_split_waits_on_the_fed_child(tmp_path: Path, parent_body: str) -> None:
    flow = auto_split(tmp_path / "split", parent_body)
    child = children(flow)[300]
    assert bool(parse_gate_lines(child.body, SPLIT)) == (parent_body == SPLIT_PARENT)
    feeder, github, path = lineage_feeder(tmp_path, flow)
    assert feed(feeder, github, child) == [f"{SPLIT}#{fed_pull(path, child).key}"]
    late = peer(950, f"{SPLIT}#{PARENT}", created_at=5_000.0)
    assert feed(feeder, github, late) == []
    assert state_of(path, late) == ("waiting-blocked", "waiting on #300 (conflicts with it)")


def test_lineage_nested_split_inherits_grandparent(tmp_path: Path) -> None:
    flow = auto_split(tmp_path / "split", SPLIT_PARENT)
    nested = auto_split(tmp_path / "nested", children(flow)[300].body, NESTED_PLAN, parent=300, filed=(300, 301))
    grandchildren = children(nested, 302, 303)
    assert lineage_of(nested) == [(SPLIT, 302, 300, PARENT_PR), (SPLIT, 303, 300, PARENT_PR)]
    business = peer(900, f"#{PARENT}")
    assert_excluded(tmp_path, [flow, nested], grandchildren[302], business)
    assert_excluded(tmp_path, [flow, nested], business, grandchildren[302])
    assert_excluded(tmp_path, [flow, nested], business, grandchildren[303], {ref(302, SPLIT): DONE})


def test_lineage_same_number_in_other_repo_is_not_an_ancestor(tmp_path: Path) -> None:
    flow = auto_split(tmp_path / "split", SPLIT_PARENT)
    child = children(flow)[300]
    elsewhere = peer(901, f"#{PARENT}", repo=OTHER)
    namesake = issue(300, repo=OTHER, body="Touches: docs/namesake.md", created_at=2.0)
    assert_together(tmp_path, [flow], child, elsewhere, namesake, statuses={ref(PARENT, OTHER): OPEN})
    assert_together(tmp_path, [flow], namesake, peer(900, f"#{PARENT}"))
    assert_excluded(tmp_path, [flow], child, peer(902, f"{SPLIT}#{PARENT}", repo=OTHER))


def test_lineage_resumed_split_files_no_duplicates(tmp_path: Path) -> None:
    flow = auto_split(tmp_path / "split", SPLIT_PARENT, fail_at=2)
    assert list(flow.actions.issues) == [300]
    assert lineage_of(flow) == [(SPLIT, 300, PARENT, PARENT_PR)]
    flow.poll()
    flow.poll()
    assert flow.actions.creates == 2
    assert list(flow.actions.issues) == [300, 301]
    assert lineage_of(flow) == [(SPLIT, 300, PARENT, PARENT_PR), (SPLIT, 301, PARENT, PARENT_PR)]
    business = peer(900, f"#{PARENT}")
    for child in children(flow).values():
        assert_excluded(tmp_path, [flow], business, child, {ref(300, SPLIT): DONE})


def test_lineage_partial_split_child_waits_until_its_lineage_is_recorded(tmp_path: Path) -> None:
    flow = RiskSplitFlow(tmp_path, risk="high", issue_body=SPLIT_PARENT)
    (tmp_path / "orch.db").symlink_to(flow.queue.path)
    feeder, _, github, _ = make_feeder(tmp_path, orch=LINEAGE_ORCH, factory_text=LINEAGE_MD, box=6)
    flow.actions.crash_after_create = True
    with pytest.raises(SystemExit):
        flow.plan("500", "ac=met", estimated(300, SPLIT_PLAN))
    assert list(flow.actions.issues) == [300]
    github.statuses.update({ref(PARENT, SPLIT): OPEN, ref(PARENT_PR, SPLIT): OPEN_PULL})
    child, business, unrelated = children(flow)[300], peer(900, f"#{PARENT}"), peer(901)
    forged = replace(unrelated, key="902", body=child.body.replace(SPLIT_TOUCHES, "Touches: docs/forged.md\n"))

    fed = feed(feeder, github, child, business, unrelated, forged)

    assert state_of(tmp_path, child) == ("waiting-blocked", "waiting on its split lineage record")
    assert state_of(tmp_path, forged) == ("waiting-blocked", "waiting on its split lineage record")
    assert len(fed) == 2 and state_of(tmp_path, business)[0] == state_of(tmp_path, unrelated)[0] == "fed"
    flow.actions.crash_after_create = False
    flow.poll()
    assert flow.actions.creates == 2
    assert lineage_of(flow) == [(SPLIT, 300, PARENT, PARENT_PR), (SPLIT, 301, PARENT, PARENT_PR)]
    feed(feeder, github, child, business, unrelated, forged)
    assert state_of(tmp_path, child)[0] == "waiting-blocked"
    assert state_of(tmp_path, child)[1].startswith(f"waiting on #")
    assert state_of(tmp_path, forged)[0] == "fed"


@pytest.mark.parametrize("rejected", ["depth-limit", "intake-label-gone", "contract-edited"])
def test_lineage_partial_split_child_keeps_its_exclusion_when_the_retry_is_rejected(
    tmp_path: Path, rejected: str
) -> None:
    flow = RiskSplitFlow(tmp_path, risk="high", issue_body=SPLIT_PARENT)
    (tmp_path / "orch.db").symlink_to(flow.queue.path)
    feeder, _, github, _ = make_feeder(tmp_path, orch=LINEAGE_ORCH, factory_text=LINEAGE_MD, box=6)
    flow.actions.crash_after_create = True
    with pytest.raises(SystemExit):
        flow.plan("500", "ac=met", estimated(300, SPLIT_PLAN))
    flow.actions.crash_after_create = False
    github.statuses.update({ref(PARENT, SPLIT): OPEN, ref(PARENT_PR, SPLIT): OPEN_PULL})
    child, business, unrelated = children(flow)[300], peer(900, f"#{PARENT}"), peer(901)
    if rejected == "depth-limit":
        flow.factory = replace(flow.factory, split_max_depth=0)
    elif rejected == "intake-label-gone":
        flow.intake_label = None
    else:
        flow.issue_body = SPLIT_PARENT + "- (req: req-audit) Audit records the check.\n"

    flow.poll()

    assert flow.state()["workflow_state"] == "waiting-max"
    assert flow.actions.creates == 1
    assert lineage_of(flow) == [(SPLIT, 300, PARENT, PARENT_PR)]
    [wake] = size_wakes(flow)
    assert "parts already filed: #300" in wake["detail"].splitlines()[0]
    feed(feeder, github, business, unrelated)
    feed(feeder, github, child, business, unrelated)
    assert state_of(tmp_path, child) == ("waiting-blocked", "waiting on #900 (conflicts with it)")
    assert state_of(tmp_path, business)[0] == state_of(tmp_path, unrelated)[0] == "fed"


@pytest.mark.parametrize(
    ("filed", "author"),
    [("part-before-the-cap", "split-bot"), ("part-before-the-cap", "maxharris1"), ("part-by-hand", "maxharris1")],
)
def test_lineage_partial_split_parent_stays_open_until_its_pr_ends(tmp_path: Path, filed: str, author: str) -> None:
    flow = RiskSplitFlow(tmp_path, risk="high", issue_body=SPLIT_PARENT)
    (tmp_path / "orch.db").symlink_to(flow.queue.path)
    with flow.queue.connect() as connection:
        connection.execute(
            "CREATE TABLE split_lineage (repo TEXT NOT NULL, child_issue INTEGER NOT NULL, "
            "parent_issue INTEGER NOT NULL, parent_pr INTEGER NOT NULL, PRIMARY KEY (repo, child_issue))"
        )
        connection.execute("INSERT INTO split_lineage VALUES (?, ?, 10, 9)", (SPLIT, PARENT))
    clock = [10_000.0]
    feeder, _, github, _ = make_feeder(tmp_path, orch=LINEAGE_ORCH, factory_text=LINEAGE_MD, box=6, now=clock)
    github.clock = lambda: clock[0]
    parent = github.filed[(SPLIT, PARENT)] = {
        "title": "Parent", "body": SPLIT_PARENT, "state": "open", "labels": ("factory:ready",),
    }
    feeder.feed_once()

    def poll() -> None:
        clock[0] += 200
        feeder.feed_once()

    if filed == "part-by-hand":
        flow.factory = replace(flow.factory, split_max_depth=1)
        assert flow.plan("500", "ac=met", estimated(300, SPLIT_PLAN)) == "waiting-max-size"
        assert flow.actions.issues == {}
        github.filed[(SPLIT, 300)] = {
            "title": "Gate", "body": f"Split from #{PARENT}\n\n## Acceptance criteria\n- ac-1: Gate honors the check.\n",
            "state": "open", "labels": (), "author": author,
        }
    else:
        flow.actions.crash_after_create = True
        with pytest.raises(SystemExit):
            flow.plan("500", "ac=met", estimated(300, SPLIT_PLAN))
        flow.actions.crash_after_create = False
        flow.factory = replace(flow.factory, split_max_depth=1)
        flow.poll()
        assert list(flow.actions.issues) == [300]
        for number, (title, text, labels) in flow.actions.issues.items():
            github.filed[(SPLIT, number)] = {
                "title": title, "body": text, "state": "open", "labels": labels, "author": author,
            }
    assert flow.state()["workflow_state"] == "waiting-max"

    clock[0] += 60
    github.close_issue(SPLIT, 300, completed=True)
    poll()
    assert parent["state"] == "open"
    with flow.queue.connect() as connection:
        connection.execute("UPDATE ticket_state SET workflow_state = 'building'")
    poll()
    assert parent["state"] == "open"
    assert (SPLIT, PARENT) not in github.posted

    flow.closed = True
    flow.poll()
    assert flow.state()["workflow_state"] == "abandoned"
    poll()
    assert (parent["state"], parent["reason"]) == ("closed", "completed")


def test_lineage_prose_alone_establishes_nothing(tmp_path: Path) -> None:
    flow = auto_split(tmp_path / "split", SPLIT_PARENT)
    child = children(flow)[300]
    claimed = issue(
        310, repo=SPLIT, created_at=2.0,
        body=f"Split from #{PARENT} (plan https://github.com/{SPLIT}/pull/{PARENT_PR}#issuecomment-500).\n"
        "Touches: docs/claimed.md",
    )
    assert_together(tmp_path, [flow], claimed, peer(900, f"#{PARENT}"))
    edited = replace(child, body=child.body.replace(f"Split from #{PARENT}", "Split from #777"))
    assert edited.body != child.body
    assert_together(tmp_path, [flow], edited, peer(900, "#777"))
    assert_excluded(tmp_path, [flow], edited, peer(901, f"#{PARENT}"))


def test_lineage_control_and_siblings_keep_capacity(tmp_path: Path) -> None:
    flow = auto_split(tmp_path / "split", SPLIT_PARENT)
    assert_together(tmp_path, [flow], children(flow)[300], peer(900))

    siblings = auto_split(tmp_path / "siblings", "Conflicts with #900\n" + SIBLING_PARENT, SIBLING_PLAN)
    parts = children(siblings)
    assert list(parts) == [300, 301, 302]
    assert all("Depends on: none" in item.body for item in parts.values())
    feeder, github, path = lineage_feeder(tmp_path, siblings)
    assert feed(feeder, github, *parts.values()) == [
        f"{SPLIT}#{fed_pull(path, parts[300]).key}", f"{SPLIT}#{fed_pull(path, parts[301]).key}"
    ]
    assert state_of(path, parts[302]) == (
        "waiting-blocked", "waiting on file lib/dispatch/qa.py held by #300, #301"
    )


def test_lineage_conflict_adds_no_dependency(tmp_path: Path) -> None:
    flow = auto_split(tmp_path / "split", SPLIT_PARENT)
    child = children(flow)[300]
    business = peer(900, f"#{PARENT}")
    feeder, github, path = lineage_feeder(tmp_path, flow)
    feed(feeder, github, child)
    feed(feeder, github, child, business)
    assert state_of(path, business) == ("waiting-blocked", "waiting on #300 (conflicts with it)")
    assert flags(path) == set()


@pytest.mark.parametrize("ended", [MERGED, CLOSED_PULL], ids=["merged", "closed"])
def test_lineage_exclusion_releases_when_holder_ends(tmp_path: Path, ended) -> None:
    flow = auto_split(tmp_path / "split", SPLIT_PARENT)
    child = children(flow)[300]
    business = peer(900, f"#{PARENT}")
    feeder, github, path = lineage_feeder(tmp_path, flow)
    feed(feeder, github, child)
    assert feed(feeder, github, business) == []
    github.statuses[fed_pull(path, child)] = ended
    assert feed(feeder, github, business) == [f"{SPLIT}#{fed_pull(path, business).key}"]


def test_lineage_keeps_blocked_dependencies(tmp_path: Path) -> None:
    flow = auto_split(tmp_path / "split", SPLIT_PARENT)
    filed = children(flow)
    feeder, github, path = lineage_feeder(tmp_path, flow)
    github.statuses[ref(300, SPLIT)] = OPEN
    assert feed(feeder, github, *filed.values()) == [f"{SPLIT}#{fed_pull(path, filed[300]).key}"]
    assert state_of(path, filed[301]) == ("waiting-blocked", "waiting on #300")


def test_lineage_rollout_leaves_pre_existing_work(tmp_path: Path) -> None:
    flow = auto_split(tmp_path / "split", SPLIT_PARENT)
    child, business = children(flow)[300], peer(900, f"#{PARENT}")
    feeder, github, path = lineage_feeder(tmp_path)
    assert len(feed(feeder, github, child, business)) == 2
    pulls = (fed_pull(path, child), fed_pull(path, business))
    with sqlite3.connect(path / "orch.db") as connection, flow.queue.connect() as source:
        (schema,) = source.execute("SELECT sql FROM sqlite_master WHERE name = 'split_lineage'").fetchone()
        connection.execute(schema)
        connection.executemany("INSERT INTO split_lineage VALUES (?, ?, ?, ?)", lineage_of(flow))
    feed(feeder, github, child, business)
    assert (state_of(path, child)[0], state_of(path, business)[0]) == ("fed", "fed")
    assert (fed_pull(path, child), fed_pull(path, business)) == pulls


def test_a_long_blank_run_is_read_promptly() -> None:
    started = time.process_time()
    lines = parse_gate_lines("a\n" + "\t" * 30_000 + "x\n\n- ** Blocked by: #7\n", HOME)
    assert time.process_time() - started < 2
    assert lines.blocked_by == {ref(7)}


@pytest.mark.parametrize(
    "line",
    ["Requires: docker", "- **Requires:** `Docker`", "requires: docker (local Supabase)", "Requires: docker, bun"],
)
def test_a_requires_line_names_the_host_capabilities_the_factory_knows(line: str) -> None:
    lines = parse_gate_lines(f"Goal text\n\n{line}\n", HOME)
    assert lines == GateLines(requires=frozenset({"docker"}))
    assert lines


@pytest.mark.parametrize(
    "body",
    [
        "Requires docker to be installed.",
        "Requires: a running web server",
        "```\nRequires: docker\n```",
        "> Requires: docker",
        "<!-- Requires: docker -->",
        "Touches: supabase/config.toml",
    ],
)
def test_prose_and_hidden_text_require_no_capability(body: str) -> None:
    assert parse_gate_lines(body, HOME).requires == frozenset()
