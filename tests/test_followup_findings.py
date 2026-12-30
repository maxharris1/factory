from __future__ import annotations

import copy
import json
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from markdown_it import MarkdownIt

from lib.brief import render_brief
from lib.dispatcher import CIResult, Dispatcher, TrackedTicket
from lib.factory_md import load_factory_md, parse_factory_context, parse_factory_md
from lib.feeder import parse_intake
from lib.feeder_gates import GateLines, Holds, github_ref, parse_gate_lines
from lib.orch_yml import Intake, Project
from lib.followups import (
    SPLIT_LIMIT,
    SplitPart,
    approved_design_refs,
    followup_findings,
    followup_issue,
    has_marker,
    split_comment,
    split_dependencies,
    split_issue,
    split_link_marker,
    split_marker,
    split_parent,
    split_parts,
    unapproved_design_refs,
)
from tests import regenerate_brief_snapshots as snapshots
from tests.merge_queue_support import Board, sha
from tests.test_hooks import FakeBot
from tests.test_dispatcher import (
    TRUSTED_LOGINS,
    VERDICT,
    FakeReviewActions,
    comment,
    handled_outcome,
    seed_review_job,
    setup,
    ticket,
)

VALID = {
    "base_branch": "main",
    "tickets": "github",
    "builder": {"harness": "claude"},
    "reviewer": {"harness": "codex"},
    "review": {"rounds": {"low": 1, "high": 3}, "verify": "none"},
    "ship": "merge",
    "skills": [],
}
ROOT = Path(__file__).resolve().parents[1]
BAD_ROUND = "review.followup_from_round must be an integer of at least 2"


def factory_text(followup: object = None, **top: object) -> str:
    data = copy.deepcopy(VALID)
    data.update(top)
    if followup is not None:
        data["review"]["followup_from_round"] = followup
    return f"---\n{yaml.safe_dump(data, sort_keys=False)}---\n"


def test_followup_from_round_accepts_an_integer_of_at_least_two() -> None:
    config, findings = parse_factory_md(factory_text(4))
    assert findings == []
    assert config is not None and config.followup_from_round == 4

    absent, absent_findings = parse_factory_md(factory_text())
    assert absent_findings == []
    assert absent is not None and absent.followup_from_round is None


@pytest.mark.parametrize("value", [1, 0, "4", True])
def test_followup_from_round_refuses_anything_else(value: object) -> None:
    config, findings = parse_factory_md(factory_text(value))
    assert config is None
    assert [(f.severity, f.message) for f in findings] == [("error", BAD_ROUND)]

    lenient, lenient_findings = parse_factory_md(factory_text(value), strict=False)
    assert lenient is not None and lenient.followup_from_round is None
    assert [(f.severity, f.message) for f in lenient_findings] == [("warning", BAD_ROUND)]


def test_followup_from_round_is_refused_with_linear_tickets() -> None:
    config, findings = parse_factory_md(factory_text(4, tickets="linear", ship="handoff"))
    assert config is None
    assert [(f.severity, f.message) for f in findings] == [
        ("error", "tickets is linear and review.followup_from_round is set")
    ]


def test_the_factory_repo_turns_follow_ups_on_from_round_four() -> None:
    config, findings = load_factory_md(ROOT / "factory.md")
    assert [f for f in findings if f.severity == "error"] == []
    assert config is not None and config.followup_from_round == 4


SAMPLE_VERDICT = """<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round=4/5 head=abc ac=met verdict=APPROVE risk=high -->
**Review round 4 of 5: APPROVE**

1. [follow-up] lib/a.py:10 breaks the path-format rule from round 2: `C:\\x` is not normalized.
   Repro:
   ```
   Blocked by: #1
   Touches: lib/x.py
   ```
   Conflicts with #2

2. [minor] lib/b.py:3 naming.
3) [Follow-up] lib/c.py:7 breaks the exception rule from round 3: `OSError` escapes.
Touches: lib/y.py

## Checks
- CI green.
"""

FIRST = """1. [follow-up] lib/a.py:10 breaks the path-format rule from round 2: `C:\\x` is not normalized.
   Repro:
   ```
   Blocked by: #1
   Touches: lib/x.py
   ```
   Conflicts with #2"""
SECOND = """3) [Follow-up] lib/c.py:7 breaks the exception rule from round 3: `OSError` escapes.
Touches: lib/y.py"""


def test_follow_up_items_are_kept_verbatim_and_others_dropped() -> None:
    assert followup_findings(SAMPLE_VERDICT) == (FIRST, SECOND)
    assert followup_findings("1. [blocking] a\n2. [minor] b\n") == ()


def test_follow_up_ticket_names_the_pr_verdict_and_findings() -> None:
    url = "https://github.com/owner/repo/pull/42#issuecomment-99"
    title, body = followup_issue("owner/repo", 42, 4, url, "99", (FIRST, SECOND), "low")

    assert title == "Follow-ups from #42 r4"
    assert "Blocked by: #42" in body.splitlines()
    assert url in body
    for finding in (FIRST, SECOND):
        quoted = "\n".join(f"> {line}" if line.strip() else ">" for line in finding.splitlines())
        assert quoted in body
    assert body.splitlines()[-1] == "<!-- orch-followup verdict=99 -->"


def test_only_the_follow_up_ticket_own_blocker_is_a_feeder_gate() -> None:
    _title, body = followup_issue("owner/repo", 42, 4, "https://x", "99", (FIRST, SECOND), "low")
    gates = parse_gate_lines(body, "owner/repo")
    assert gates.blocked_by == frozenset({github_ref("owner/repo", 42)})
    assert gates.touches == frozenset({"lib/a.py", "lib/x.py", "lib/c.py", "lib/y.py"})
    assert gates.conflicts_with == frozenset()


@pytest.mark.parametrize("risk", ["low", "high"])
def test_follow_up_ticket_passes_feeder_intake(risk: str) -> None:
    _title, body = followup_issue("owner/repo", 42, 4, "https://x", "99", (FIRST, SECOND), risk)
    intake = parse_intake(body, labels=("factory:ready", "urgent"))
    assert intake.defects == ()
    assert intake.risk == risk
    assert intake.plan_first is False
    assert intake.depends_on == "#42"
    assert len(intake.criteria) == 2
    assert "item 1" in intake.criteria[0] and "item 3" in intake.criteria[1]


@pytest.mark.parametrize(
    "path",
    [
        "bin/orch",
        "deploy/orch-poll.service",
        "deploy/orch-waiter@.service",
        ".gitignore",
        ".gitattributes",
        "lib/a.py",
        "factory.md",
    ],
)
@pytest.mark.parametrize("citation", ["{}:10", "[source]({}#L3)", "[source]({}#L3-L5)"])
def test_every_cited_file_is_touched_and_collides_with_its_holder(path: str, citation: str) -> None:
    finding = (
        f"1. [follow-up] {citation.format(path)} drops the exit status (round 4/5, owner/repo#7, "
        "https://github.com/owner/repo/pull/7, /home/bot/x.py, lib.followups)."
    )
    _title, body = followup_issue("owner/repo", 42, 4, "https://x", "99", (finding,), "low")
    gates = parse_gate_lines(body, "owner/repo")
    holds = Holds()
    holds.take(github_ref("owner/repo", 100), (), GateLines(touches=frozenset({path})))

    assert gates.touches == frozenset({path})
    assert holds.collision(github_ref("owner/repo", 101), gates) is not None


def test_unit_templates_and_root_dotfiles_appear_exactly_in_touches() -> None:
    finding = (
        "1. [follow-up] deploy/orch-waiter@.service:3 and .gitignore miss the new path; "
        "so does .gitattributes."
    )
    _title, body = followup_issue("owner/repo", 42, 4, "https://x", "99", (finding,), "low")
    assert "Touches: deploy/orch-waiter@.service, .gitignore, .gitattributes" in body.splitlines()


def test_follow_up_ticket_without_cited_files_has_no_touches_line() -> None:
    _title, body = followup_issue("owner/repo", 42, 4, "https://x", "99", ("1. [follow-up] rename it",), "low")
    assert parse_intake(body, labels=()).defects == ()
    assert parse_gate_lines(body, "owner/repo").touches == frozenset()


def test_follow_up_ticket_body_fits_github_limit() -> None:
    huge = tuple(f"{n}. [follow-up] " + "x" * 9000 for n in range(1, 11))
    _title, body = followup_issue("owner/repo", 42, 4, "https://x", "99", huge, "low")
    assert len(body) <= 65536
    assert "Blocked by: #42" in body.splitlines()
    assert body.splitlines()[-1] == "<!-- orch-followup verdict=99 -->"


def test_many_follow_ups_keep_their_checks_with_their_evidence_at_the_size_limit() -> None:
    findings = tuple(f"{n}. [follow-up] f-{n}. Case {n} fails." for n in range(1, 801))
    _title, body = followup_issue("owner/repo", 42, 4, "https://x", "99", findings, "low")
    assert len(body) <= 65536
    assert "cut to fit" in body
    assert body.splitlines()[-1] == "<!-- orch-followup verdict=99 -->"
    intake = parse_intake(body, ())
    assert intake.defects == ()
    assert 0 < len(intake.criteria) < len(findings)
    quoted = tuple(line[2:] for line in body.splitlines() if line.startswith("> "))
    assert quoted == findings[:len(intake.criteria)]


def review_brief(round_text: str, followup: int | None, *, block_on: str | None = None) -> str:
    action, recipient, attempt, head, extra = snapshots.CASES["review"]
    job = snapshots._job(action, recipient, attempt, head, {**extra, "round": round_text})
    text = snapshots.FACTORY_MD
    if followup is not None:
        text = text.replace("  verify: verify-cleffy\n", f"  verify: verify-cleffy\n  followup_from_round: {followup}\n")
    if block_on is not None:
        text = text.replace("review:\n", f"review:\n  block_on: {block_on}\n")
    context, findings = parse_factory_context(text)
    assert context is not None, findings
    assert context.config.followup_from_round == followup
    return render_brief(
        job, bot="codex-bot", context=context, context_ref="dev", factory_root=snapshots.BOX_FACTORY_ROOT
    )


FOLLOWUP_STEP = "Mark a finding `[follow-up]` instead of `[blocking]`"
VERDICT_STEP = "Pick `ac` and the verdict"
VARIANT_PHRASE = "a rule an earlier round already raised"
NEW_FAILURE_BLOCKS = "A real new failure still blocks at any round."
FOLLOWUP_RULES = (
    "- A verdict whose only findings are `[follow-up]` or `[minor]` is `APPROVE` with `ac=met`; "
    "the poller files the `[follow-up]` findings as one ticket. Builders do not fix `[follow-up]` findings.",
)


def test_review_brief_without_the_key_is_the_snapshot() -> None:
    snapshot = (snapshots.SNAPSHOTS / "review.txt").read_text(encoding="utf-8")
    box = snapshot.split("===== box =====\n", 1)[1].split("===== remote", 1)[0]
    assert review_brief("1/3", None) == box
    assert review_brief("1/3", 4) == box


def test_review_brief_before_the_follow_up_round_is_unchanged() -> None:
    before = review_brief("3/5", 4)
    assert before == review_brief("3/5", None)
    assert "[follow-up]" not in before
    assert NEW_FAILURE_BLOCKS not in before


def step_number(brief: str, step: str) -> int:
    match = re.search(rf"^(\d+)\. {re.escape(step)}", brief, re.MULTILINE)
    assert match, step
    return int(match.group(1))


@pytest.mark.parametrize(("round_text", "followup"), [("2/3", 2), ("4/5", 4), ("5/5", 4)])
def test_review_brief_from_the_follow_up_round_defines_the_tag(round_text: str, followup: int) -> None:
    brief = review_brief(round_text, followup)
    assert step_number(brief, VERDICT_STEP) == step_number(brief, FOLLOWUP_STEP) + 1
    assert "`[blocking]`, `[follow-up]` or `[minor]`" in brief
    method = brief.split("\n## Method\n", 1)[1].split("\n## ", 1)[0]
    rules = brief.split("\n## Review rules", 1)[1].split("\n## ", 1)[0]
    assert method.count(VARIANT_PHRASE) == 1
    assert rules.count(VARIANT_PHRASE) == 0
    assert method.count(NEW_FAILURE_BLOCKS) == 1
    assert rules.count(NEW_FAILURE_BLOCKS) == 0
    assert "variants of an already-raised rule" not in brief
    for rule in FOLLOWUP_RULES:
        assert rule in brief.splitlines()


def test_user_impact_review_brief_states_the_variant_rule_only_from_followup_round() -> None:
    before = review_brief("3/5", 4, block_on="user-impact")
    assert VARIANT_PHRASE not in before
    assert NEW_FAILURE_BLOCKS not in before
    assert "variants of an already-raised rule" not in before

    at_round = review_brief("4/5", 4, block_on="user-impact")
    method = at_round.split("\n## Method\n", 1)[1].split("\n## ", 1)[0]
    rules = at_round.split("\n## Review rules", 1)[1].split("\n## ", 1)[0]
    assert method.count(VARIANT_PHRASE) == 1
    assert rules.count(VARIANT_PHRASE) == 0
    assert NEW_FAILURE_BLOCKS not in at_round
    assert "variants of an already-raised rule" not in at_round


HEAD = "a" * 40
VERDICT_ID = f"verdict-{HEAD}"
FOLLOWUP_A = "1. [follow-up] lib/a.py:10 breaks the path-format rule from round 2.\n   Repro: `x`."
FOLLOWUP_B = "2. [follow-up] lib/c.py:7 breaks the exception rule from round 3."
MINOR = "3. [minor] lib/b.py:3 naming."


class FollowupActions(FakeReviewActions):
    def __init__(self) -> None:
        super().__init__()
        self.issues: dict[int, tuple[str, str, tuple[str, ...]]] = {}
        self.issue_comments: dict[int, list[str]] = {}
        self.closed: set[int] = set()
        self.pr_comments: list[str] = []
        self.creates = 0
        self.posts = 0
        self.additions = 0
        self.crash_after_create = False
        self.crash_after_post = False
        self.crash_after_addition = False
        self.fail_before_addition = False
        self.pulls_closed: list[str] = []

    def close_pull(self, ticket) -> None:
        if ticket.ticket_id not in self.pulls_closed:
            self.pulls_closed.append(ticket.ticket_id)

    def file_issue(self, ticket, title, body, labels, marker, since) -> int:
        del ticket, since
        for number, (_title, existing, _labels) in self.issues.items():
            if marker in existing.splitlines():
                return number
        number = 300 + len(self.issues)
        self.issues[number] = (title, body, labels)
        self.creates += 1
        if self.crash_after_create:
            raise SystemExit("crash after the issue was created")
        return number

    def marked_issues(self, repo, marker, since) -> tuple[int, ...]:
        del repo, since
        return tuple(number for number, (_, body, _) in self.issues.items() if marker in body.splitlines())

    def comment_once(self, ticket, body, marker) -> None:
        if marker.startswith("<!-- orch-wake-skip "):
            super().comment_once(ticket, body, marker)
            return
        if any(marker in existing.splitlines() for existing in self.pr_comments):
            return
        self.pr_comments.append(body)
        self.posts += 1
        if self.crash_after_post:
            raise SystemExit("crash after the link comment was posted")

    def open_issue_labels(self, ticket, number) -> tuple[str, ...] | None:
        del ticket
        return None if number in self.closed else self.issues[number][2]

    def issue_has_marker(self, repo, number, marker) -> bool:
        del repo
        return any(marker in text.splitlines() for text in self.issue_comments.get(number, ()))

    def comment_on_issue_once(self, ticket, number, body, marker) -> None:
        if self.fail_before_addition:
            self.fail_before_addition = False
            raise RuntimeError("the comment never reached the issue")
        if self.issue_has_marker(ticket.repo, number, marker):
            return
        self.issue_comments.setdefault(number, []).append(body)
        self.additions += 1
        if self.crash_after_addition:
            raise SystemExit("crash after the follow-ups were added to the issue")


def at_round(tmp_path: Path, actions: FollowupActions, review_round: int):
    dispatcher, queue = setup(tmp_path, review_actions=actions)
    seed_review_job(dispatcher, queue, HEAD)
    with queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET review_round = ?, cap_extra = 2 WHERE ticket_id = '42'",
            (review_round - 1,),
        )
    return dispatcher, queue


def verdict_ticket(
    verdict: str,
    round_number: int,
    findings: tuple[str, ...],
    *,
    followup: int | None = 4,
    author: str = "codex-login",
    head: str = HEAD,
    risk: str = "high",
    verdict_id: str = VERDICT_ID,
) -> TrackedTicket:
    body = (
        VERDICT.format(round=f"{round_number}/5", head=head, verdict=verdict, risk=risk)
        + "\n".join(findings)
        + "\n"
    )
    base = ticket(
        comment(verdict_id, body, author=author, url="https://github.com/owner/repo/pull/42#issuecomment-9"),
        head=HEAD,
        ci={HEAD: CIResult("success")},
    )
    return replace(
        base,
        factory=replace(base.factory, followup_from_round=followup),
        intake_label="factory:ready",
    )


def filings(queue) -> list[tuple]:
    with queue.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT comment_id, round, status, issue_number FROM followup_filings"
            )
        ]


def test_approve_with_follow_ups_ships_as_before_and_files_one_ticket(tmp_path: Path) -> None:
    plain = FollowupActions()
    plain_dispatcher, plain_queue = at_round(tmp_path / "plain", plain, 4)
    plain_dispatcher.process(verdict_ticket("APPROVE", 4, (MINOR,)))

    actions = FollowupActions()
    dispatcher, queue = at_round(tmp_path / "followup", actions, 4)
    approve = verdict_ticket("APPROVE", 4, (FOLLOWUP_A, MINOR, FOLLOWUP_B), risk="low")
    assert approve.risk == "high"
    dispatcher.process(approve)

    assert handled_outcome(queue, VERDICT_ID) == handled_outcome(plain_queue, VERDICT_ID) == "merged"
    assert actions.merges == plain.merges == [(True, HEAD)]
    assert actions.states == plain.states
    assert plain.issues == {} and plain.pr_comments == []
    [(title, body, labels)] = actions.issues.values()
    assert title == "Follow-ups from #42 r4"
    assert labels == ()
    assert "Blocked by: #42" in body.splitlines()
    assert "> 1. [follow-up] lib/a.py:10 breaks the path-format rule from round 2." in body
    assert "> 2. [follow-up] lib/c.py:7 breaks the exception rule from round 3." in body
    assert "[minor]" not in body
    intake = parse_intake(body, ("factory:ready",))
    assert intake.defects == ()
    assert intake.risk == "low"
    assert "Touches: lib/a.py, lib/c.py" in body.splitlines()
    assert actions.pr_comments == [
        "Follow-ups from review round 4 are parked on #300; they do not block this PR."
        f"\n\n<!-- orch-followup-link verdict={VERDICT_ID} -->"
    ]

    for _ in range(3):
        dispatcher.process(approve)
    restarted, _queue = setup(tmp_path / "followup", review_actions=actions)
    restarted.process(approve)

    assert (actions.creates, actions.posts) == (1, 1)
    assert filings(queue) == [(VERDICT_ID, 4, "commented", 300)]


def test_runtime_follow_up_keeps_one_source_and_a_focused_check(tmp_path: Path) -> None:
    actions = FollowupActions()
    dispatcher, _queue = at_round(tmp_path, actions, 4)
    finding = (
        "2. [follow-up] f-7. Rule: a retry must reuse the pending export.\n"
        "   Verified at `lib/export.py:81` by retrying after a timeout.\n"
        "   Observed: two exports ran. Impact: the customer was billed twice.\n"
        "   Expected: one export and one charge."
    )
    duplicate = finding.replace("2. [follow-up]", "3) [Follow-up]")
    items = ("1. [minor] rename the export.", finding, duplicate, "\n## Checks\nCI green.")
    approve = verdict_ticket("APPROVE", 4, items, risk="low")
    original = "Risk: high\nDepends on: #80\nTouches: old.py\nTarget branch: release\nTeam: accounting"
    dispatcher.process(replace(approve, issue_body=original))

    [(_title, body, labels)] = actions.issues.values()
    assert labels == ()
    assert approve.comments[0].url in body
    assert "> " + finding.replace("\n", "\n> ") in body
    assert body.count("the customer was billed twice") == 1
    assert "CI green" not in body and "[minor]" not in body
    assert all(line not in body for line in original.splitlines())
    assert parse_gate_lines(body, "owner/repo") == GateLines(
        blocked_by=frozenset({github_ref("owner/repo", 42)}), touches=frozenset({"lib/export.py"})
    )
    intake = parse_intake(body, ("factory:ready",))
    assert intake.defects == ()
    assert (intake.risk, intake.depends_on) == ("low", "#42")
    [check] = intake.criteria
    assert "f-7" in check and "verify the expected result with the same input" in check
    assert body.splitlines()[-1] == f"<!-- orch-followup verdict={VERDICT_ID} -->"


def test_unsupported_observation_stays_unverified_until_reproduced(tmp_path: Path) -> None:
    actions = FollowupActions()
    dispatcher, _queue = at_round(tmp_path, actions, 4)
    finding = "1. [follow-up] f-9. Unsupported observation: a retry might lose the export."
    dispatcher.process(verdict_ticket("APPROVE", 4, (finding,)))

    [(_title, body, _labels)] = actions.issues.values()
    assert f"> {finding}" in body
    assert "unverified" in body.lower()
    assert "Touches:" not in body
    intake = parse_intake(body, ())
    assert intake.defects == ()
    [check] = intake.criteria
    assert "f-9" in check and "If confirmed" in check


def test_a_crash_after_each_tracker_write_never_writes_twice(tmp_path: Path) -> None:
    actions = FollowupActions()
    dispatcher, queue = at_round(tmp_path, actions, 4)
    approve = verdict_ticket("APPROVE", 4, (FOLLOWUP_A,))
    actions.crash_after_create = True
    with pytest.raises(SystemExit):
        dispatcher.process(approve)
    assert filings(queue) == [(VERDICT_ID, 4, "pending", None)]

    actions.crash_after_create = False
    actions.crash_after_post = True
    restarted, _queue = setup(tmp_path, review_actions=actions)
    with pytest.raises(SystemExit):
        restarted.process(approve)
    assert filings(queue) == [(VERDICT_ID, 4, "filed", 300)]

    actions.crash_after_post = False
    again, _queue = setup(tmp_path, review_actions=actions)
    again.process(approve)

    assert (actions.creates, actions.posts) == (1, 1)
    assert list(actions.issues) == [300]
    assert filings(queue) == [(VERDICT_ID, 4, "commented", 300)]


FOLLOWUP_C = "1. [follow-up] lib/e.py:2 breaks the path-format rule from round 2 again."
LATER_ID = f"verdict-r5-{HEAD}"


def two_rounds(tmp_path: Path, actions: FollowupActions):
    dispatcher, queue = at_round(tmp_path, actions, 4)
    dispatcher.process(verdict_ticket("REVISE", 4, (FOLLOWUP_A,)))
    later = verdict_ticket("REVISE", 5, (FOLLOWUP_C,), verdict_id=LATER_ID)
    with queue.connect() as connection:
        dispatcher.followups.record(connection, later, later.comments[0], 5)
        connection.commit()
    return dispatcher, queue, later


def test_a_later_round_adds_its_follow_ups_to_the_parked_issue(tmp_path: Path) -> None:
    actions = FollowupActions()
    dispatcher, queue, later = two_rounds(tmp_path, actions)
    dispatcher.process(later)

    assert list(actions.issues) == [300]
    [addition] = actions.issue_comments[300]
    assert "> 1. [follow-up] lib/e.py:2 breaks the path-format rule from round 2 again." in addition
    assert "round 5 review verdict on owner/repo#42" in addition
    assert addition.splitlines()[-1] == f"<!-- orch-followup verdict={LATER_ID} -->"
    assert actions.pr_comments == [
        "Follow-ups from review round 4 are parked on #300; they do not block this PR."
        f"\n\n<!-- orch-followup-link verdict={VERDICT_ID} -->",
        "Follow-ups from review round 5 are parked on #300; they do not block this PR."
        f"\n\n<!-- orch-followup-link verdict={LATER_ID} -->",
    ]
    assert filings(queue) == [
        (VERDICT_ID, 4, "commented", 300),
        (LATER_ID, 5, "commented", 300),
    ]


@pytest.mark.parametrize(("assignees", "issues"), [(("Alice",), [300]), (("alice", "bob"), [300, 301])])
def test_a_parked_issue_that_someone_else_has_gets_no_more_follow_ups(
    tmp_path: Path, assignees: tuple[str, ...], issues: list[int]
) -> None:
    actions = FollowupActions()
    actions.read_followup_issue = lambda repo, number: SimpleNamespace(assignees=assignees)
    dispatcher, _queue, later = two_rounds(tmp_path, actions)
    dispatcher.followups.port.wake_routes = {
        "owner/repo": Project("owner/repo", shared_repo=True, intake=Intake(github_assignees=frozenset({"alice"}))),
    }
    dispatcher.followups.park(later)
    assert list(actions.issues) == issues and actions.additions == (len(issues) == 1)


def test_a_crash_after_each_write_of_an_addition_never_writes_twice(tmp_path: Path) -> None:
    actions = FollowupActions()
    dispatcher, queue, later = two_rounds(tmp_path, actions)
    actions.crash_after_addition = True
    with pytest.raises(SystemExit):
        dispatcher.process(later)
    assert filings(queue)[1] == (LATER_ID, 5, "pending", 300)

    actions.crash_after_addition = False
    actions.closed.add(300)
    actions.crash_after_post = True
    restarted, _queue = setup(tmp_path, review_actions=actions)
    with pytest.raises(SystemExit):
        restarted.process(later)
    assert filings(queue)[1] == (LATER_ID, 5, "filed", 300)

    actions.crash_after_post = False
    again, _queue = setup(tmp_path, review_actions=actions)
    again.process(later)

    assert (actions.creates, actions.additions, actions.posts) == (1, 1, 2)
    assert list(actions.issues) == [300]
    assert filings(queue)[1] == (LATER_ID, 5, "commented", 300)


@pytest.mark.parametrize("left", ["closed", "promoted"])
def test_a_later_round_files_a_new_issue_once_the_last_one_left_the_park(
    tmp_path: Path, left: str
) -> None:
    actions = FollowupActions()
    dispatcher, queue, later = two_rounds(tmp_path, actions)
    if left == "closed":
        actions.closed.add(300)
    else:
        title, body, _labels = actions.issues[300]
        actions.issues[300] = (title, body, ("factory:ready",))
    dispatcher.process(later)

    assert list(actions.issues) == [300, 301]
    assert actions.issue_comments == {}
    assert actions.issues[301][0] == "Follow-ups from #42 r5"
    assert actions.issues[301][2] == ()
    assert filings(queue)[1] == (LATER_ID, 5, "commented", 301)


def test_a_retried_addition_that_never_posted_files_a_new_issue_once_the_last_one_closed(tmp_path: Path) -> None:
    actions = FollowupActions()
    dispatcher, queue, later = two_rounds(tmp_path, actions)
    actions.fail_before_addition = True
    dispatcher.process(later)
    assert filings(queue)[1] == (LATER_ID, 5, "pending", 300)

    actions.closed.add(300)
    dispatcher.process(later)

    assert list(actions.issues) == [300, 301]
    assert actions.issue_comments == {}
    assert filings(queue)[1] == (LATER_ID, 5, "commented", 301)


def test_the_done_wake_names_the_parked_issue(tmp_path: Path) -> None:
    actions = FollowupActions()
    dispatcher, queue = at_round(tmp_path, actions, 4)
    dispatcher.process(verdict_ticket("APPROVE", 4, (FOLLOWUP_A,)))

    [wake] = [job for job in FakeBot(queue, "grok").drain() if job.request.action == "done"]
    assert json.loads(str(wake.request.detail))["followup_issue"] == 300

    plain = FollowupActions()
    plain_dispatcher, plain_queue = at_round(tmp_path / "plain", plain, 4)
    plain_dispatcher.process(verdict_ticket("APPROVE", 4, (MINOR,)))
    # With nothing parked, a done is a PR notice, not a Grok wake (issue #543).
    assert [
        job for job in FakeBot(plain_queue, "grok").drain() if job.request.action == "done"
    ] == []


def test_a_user_impact_minor_only_approve_files_nothing_and_wakes_no_one(tmp_path: Path) -> None:
    assert followup_findings("1. [minor] a\n2. [minor] b\n") == ()
    actions = FollowupActions()
    dispatcher, queue = at_round(tmp_path, actions, 1)
    approve = verdict_ticket("APPROVE", 1, (MINOR, "4. [minor] tests/test_b.py: no mutation test."), followup=None)
    dispatcher.process(replace(approve, factory=replace(approve.factory, block_on="user-impact")))

    assert handled_outcome(queue, VERDICT_ID) == "merged"
    assert filings(queue) == []
    assert actions.issues == {}
    assert [job for job in FakeBot(queue, "grok").drain() if job.request.action == "done"] == []


MINOR_CITING_THE_TAG = (
    "1. [minor] f-1. Rule: `[follow-up]` excludes test-coverage gaps. tests/test_block_on.py:131. "
    "A mutation-test case could be kept in the PR."
)


@pytest.mark.parametrize(
    "item",
    [
        MINOR_CITING_THE_TAG,
        "1. [blocking] f-2. Rule: not a [follow-up]. lib/a.py:1.",
        "1. [closed] f-3. Was [follow-up] material; fixed.",
        "1. f-4. Untagged, mentions [follow-up] later.",
    ],
)
def test_only_a_leading_follow_up_tag_makes_a_finding(item: str) -> None:
    assert followup_findings(item + "\n") == ()
    assert followup_findings(f"{item}\n2. [Follow-up] lib/c.py:7 crashes.\n") == ("2. [Follow-up] lib/c.py:7 crashes.",)


def test_a_user_impact_minor_citing_the_follow_up_tag_files_nothing_and_wakes_no_one(tmp_path: Path) -> None:
    actions = FollowupActions()
    dispatcher, queue = at_round(tmp_path, actions, 1)
    approve = verdict_ticket("APPROVE", 1, (MINOR_CITING_THE_TAG,), followup=None)
    dispatcher.process(replace(approve, factory=replace(approve.factory, block_on="user-impact")))

    assert handled_outcome(queue, VERDICT_ID) == "merged"
    assert filings(queue) == []
    assert actions.issues == {}
    assert [job for job in FakeBot(queue, "grok").drain() if job.request.action == "done"] == []


class FailingCreates(FollowupActions):
    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures

    def file_issue(self, *args) -> int:
        if self.failures:
            self.failures -= 1
            raise RuntimeError("transient GitHub failure")
        return super().file_issue(*args)


@pytest.mark.parametrize("failures", [1, 2])
def test_the_done_wake_waits_for_a_failed_filing_and_names_its_issue(
    tmp_path: Path, failures: int
) -> None:
    actions = FailingCreates(failures)
    dispatcher, queue = at_round(tmp_path, actions, 4)
    approve = verdict_ticket("APPROVE", 4, (FOLLOWUP_A,))
    dispatcher.process(approve)
    bot = FakeBot(queue, "grok")
    if failures == 2:
        assert [job for job in bot.drain() if job.request.action == "done"] == []
        assert filings(queue) == [(VERDICT_ID, 4, "pending", None)]
        dispatcher.process(approve)
    dispatcher.process(approve)

    [wake] = [job for job in bot.drain() if job.request.action == "done"]
    assert list(actions.issues) == [300]
    detail = json.loads(str(wake.request.detail))
    assert (detail["outcome"], detail["followup_issue"]) == ("merged", 300)
    assert handled_outcome(queue, VERDICT_ID) == "merged"


def test_a_crash_after_filing_a_new_issue_never_adds_to_a_reopened_one(
    tmp_path: Path,
) -> None:
    actions = FollowupActions()
    dispatcher, queue, later = two_rounds(tmp_path, actions)
    actions.closed.add(300)
    actions.crash_after_create = True
    with pytest.raises(SystemExit):
        dispatcher.process(later)
    assert list(actions.issues) == [300, 301]

    actions.closed.clear()
    actions.crash_after_create = False
    restarted, _queue = setup(tmp_path, review_actions=actions)
    restarted.process(later)

    assert actions.issue_comments == {}
    assert actions.creates == 2
    assert filings(queue)[1] == (LATER_ID, 5, "commented", 301)


def test_a_pending_row_from_before_the_park_files_an_unlabelled_issue(
    tmp_path: Path,
) -> None:
    actions = FollowupActions()
    dispatcher, queue = at_round(tmp_path, actions, 4)
    approve = verdict_ticket("APPROVE", 4, (FOLLOWUP_A,))
    with queue.connect() as connection:
        dispatcher.followups.record(connection, approve, approve.comments[0], 4)
        connection.execute(
            "UPDATE followup_filings SET labels = ?",
            (json.dumps(["factory:ready", "urgent"]),),
        )
        connection.execute("ALTER TABLE followup_filings DROP COLUMN addition")
    restarted, _queue = setup(tmp_path, review_actions=actions)
    restarted.process(approve)

    assert actions.issues[300][2] == ()
    assert filings(queue) == [(VERDICT_ID, 4, "commented", 300)]


@pytest.mark.parametrize(
    ("review_round", "kwargs", "outcome"),
    [
        (4, {"followup": None}, "merged"),
        (3, {}, "merged"),
        (4, {"author": "grok-login"}, "rejected-approve-author"),
        (4, {"head": "b" * 40}, "stale-approve"),
    ],
    ids=["key-absent", "before-round", "untrusted", "stale-head"],
)
def test_no_filing_without_an_accepted_verdict_from_the_follow_up_round(
    tmp_path: Path, review_round: int, kwargs: dict, outcome: str
) -> None:
    actions = FollowupActions()
    dispatcher, queue = at_round(tmp_path, actions, review_round)
    dispatcher.process(verdict_ticket("APPROVE", review_round, (FOLLOWUP_A, FOLLOWUP_B), **kwargs))

    assert handled_outcome(queue, VERDICT_ID) == outcome
    assert filings(queue) == []
    assert actions.issues == {} and actions.pr_comments == []


def test_revise_with_a_blocking_finding_still_queues_the_same_fix(tmp_path: Path) -> None:
    blocking = "1. [blocking] lib/d.py:4 a new failure: crashes on empty input."
    follow_up = "2. [follow-up] lib/a.py:10 breaks the path-format rule from round 2."

    plain = FollowupActions()
    plain_dispatcher, plain_queue = at_round(tmp_path / "plain", plain, 4)
    plain_dispatcher.process(verdict_ticket("REVISE", 4, (blocking, follow_up), followup=None))

    actions = FollowupActions()
    dispatcher, queue = at_round(tmp_path / "followup", actions, 4)
    dispatcher.process(verdict_ticket("REVISE", 4, (blocking, follow_up)))

    assert handled_outcome(queue, VERDICT_ID) == "queued-review-fix"
    assert handled_outcome(plain_queue, VERDICT_ID) == "queued-review-fix"
    fix = queue.claim("claude")
    plain_fix = plain_queue.claim("claude")
    assert fix is not None and plain_fix is not None
    assert fix.request == plain_fix.request
    assert filings(plain_queue) == []
    assert filings(queue) == [(VERDICT_ID, 4, "commented", 300)]
    [(_title, body, _labels)] = actions.issues.values()
    assert "> 2. [follow-up] lib/a.py:10" in body
    assert "[blocking]" not in body


NESTED = (
    "1. [follow-up] lib/a.py:10 repeats the round 2 path rule.\n"
    "   Repro:\n"
    "   1. Write a Windows path.\n"
    "   2. Run the parser.\n"
    "   ```\n"
    "   1. not a finding\n"
    "   ## not a heading\n"
    "   ```\n"
    "   Expected: normalized path. Actual: ValueError."
)


def test_nested_steps_and_fenced_lines_stay_in_their_finding() -> None:
    body = f"{NESTED}\n\n2. [minor] lib/b.py:3 naming.\n   1. [follow-up] nested, not its own.\n"
    assert followup_findings(body) == (NESTED,)


FENCED_FINDING = "2. [follow-up] lib/a.py:10 repeats the round 2 path rule.\n   Repro: run parser with C:\\x."


@pytest.mark.parametrize(
    "minor",
    [
        "1. [minor] docs/example.md:1 spelling.\n\n   ````markdown\n   ```\n   ````",
        "1. [minor] docs/example.md:1 spelling.\n\n   ~~~\n   ```\n   ~~~",
        "1. [minor] docs/example.md:1 spelling.\n\n   ```\n   ~~~\n   ```",
        "1. [minor] docs/example.md:1 spelling.\n\n   ```\n   ``` not a close\n   ```",
        "1. [minor] docs/example.md:1 spelling.\n\n   ```\n   left open",
        "1. [minor] docs/example.md:1 spelling.\n\n```\n```",
    ],
)
def test_a_follow_up_after_any_valid_code_block_survives(minor: str) -> None:
    body = f"{minor}\n\n{FENCED_FINDING}\n"
    assert MarkdownIt("commonmark").render(body).count("<li>") == 2
    assert followup_findings(body) == (FENCED_FINDING,)


def test_a_follow_up_inside_a_code_block_is_not_a_finding() -> None:
    body = f"1. [minor] spelling.\n\n````\n{FENCED_FINDING}\n```\n````\n"
    assert followup_findings(body) == ()


@pytest.mark.parametrize("fail_at", ["file", "link"])
@pytest.mark.parametrize("left_as", ["merged", "done", "abandoned"])
def test_a_failed_filing_retries_after_the_ticket_leaves_the_loop(
    tmp_path: Path, fail_at: str, left_as: str
) -> None:
    board = Board(tmp_path, ship="handoff", finish_line="merge")
    board.factory = replace(board.factory, followup_from_round=4)
    pr = board.open("42", sha(1))
    calls = {"file": 0, "link": 0}
    issues: list[int] = []
    links: list[str] = []

    def file_issue(*args) -> int:
        calls["file"] += 1
        if fail_at == "file" and calls["file"] == 1:
            raise RuntimeError("transient issue API failure")
        issues.append(300)
        return 300

    def comment_once(ticket, body, marker) -> None:
        calls["link"] += 1
        if fail_at == "link" and calls["link"] == 1:
            raise RuntimeError("transient comment API failure")
        links.append(body)

    board.actions.file_issue = file_issue
    board.actions.comment_once = comment_once
    board.go(pr, "go")
    board.poll()
    board.finish("claude")
    board.ready(pr, pr.head)
    board.poll()
    board.finish("codex")
    with board.queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET review_round = 3, cap_extra = 2 WHERE ticket_id = '42'"
        )
    body = VERDICT.format(round="4/5", head=pr.head, verdict="APPROVE", risk="high")
    board.post(pr, "verdict-4", body + FOLLOWUP_A + "\n", "codex-login")
    board.poll()
    assert board.state("42")["workflow_state"] == "merged"
    with board.queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET workflow_state = ? WHERE ticket_id = '42'", (left_as,)
        )
    board.dispatcher = Dispatcher(
        tmp_path / "d.db",
        board.queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=board.actions,
        grok_delivery=board.grok,
    )
    for _ in range(3):
        board.poll()

    assert filings(board.queue) == [("verdict-4", 4, "commented", 300)]
    assert issues == [300]
    assert len(links) == 1
    assert board.last_refs == ()


@pytest.mark.parametrize("separator", [" ", "\x0c", "\x1c", "\x85"])
def test_a_follow_up_after_unusual_line_separators_survives(separator: str) -> None:
    body = f"1. [minor] a{separator}b{separator}c\r\n\r\n{FENCED_FINDING}\r\n"
    assert followup_findings(body) == (FENCED_FINDING,)


SPLIT_PLAN = """Estimate: 425

## Plan
- ac-1: the whole thing.

## Proposed split

### #1052a: feat(followups): parse the split
- ac-1a: `split_parts` returns the parts.
- ac-1b: `split_issue` renders the body with its `Depends on:` line.

Estimate: 155. Depends on: none.

### #1052b: feat(dispatch): file the split
- ac-1: the dispatcher files the parts.

Estimate: 270
Depends on: part 1

## Throughput checkpoint
- ac-9: not a part's criterion.
"""


def test_a_split_with_two_titled_parts_parses_each_part() -> None:
    assert split_parts(SPLIT_PLAN) == (
        SplitPart(
            title="#1052a: feat(followups): parse the split",
            criteria=("ac-1a: `split_parts` returns the parts.", "ac-1b: `split_issue` renders the body with its `Depends on:` line."),
            estimate=155,
            depends=(),
        ),
        SplitPart(
            title="#1052b: feat(dispatch): file the split",
            criteria=("ac-1: the dispatcher files the parts.",),
            estimate=270,
            depends=(1,),
        ),
    )


def test_a_part_title_keeps_a_trailing_hash_that_is_not_a_closing_sequence() -> None:
    plan = (
        "## Proposed split ##\n### Support C#\n- ac-1: Parse source.\n### Port F# ###\n- ac-2: Port.\n"
        "### Add tests #\n- ac-3: Verify parsing.\n### ##\n- ac-4: Untitled.\n"
    )
    assert [part.title for part in split_parts(plan)] == ["Support C#", "Port F#", "Add tests", ""]


def test_fewer_than_two_parts_is_no_split() -> None:
    one = SPLIT_PLAN.split("### #1052b")[0]
    assert split_parts(one) == ()
    assert split_parts("Estimate: 500\n\n## Plan\n- ac-1: x.\n") == ()
    numbered = "## Proposed split\n1. `brief half` (ac-1, ac-2): about 200 lines.\n2. `dispatch half` (ac-3): 300.\n"
    assert split_parts(numbered) == ()


def test_a_part_without_criteria_is_dropped() -> None:
    plan = "## Proposed split\n### A\n- ac-1: a.\n### Notes\nJust prose.\n### B\n- ac-2: b.\nDepends on: part 1\n"
    assert [part.title for part in split_parts(plan)] == ["A", "B"]
    assert split_parts("## Proposed split\n### A\n- ac-1: a.\n### Notes\nJust prose.\n") == ()


def test_depends_on_reads_none_earlier_parts_or_the_previous_part() -> None:
    plan = (
        "## Proposed split\n### A\n- ac-1: a.\nDepends on: none\n### B\n- ac-2: b.\n"
        "### C\n- ac-3: c.\nDepends on: part 1\n### D\n- ac-4: d.\nDepends on: parts 1 and 3\n"
        "### E\n- ac-5: e.\nDepends on: part 7\n### F\n- ac-6: f.\nDepends on: whatever lands first\n"
    )
    assert [part.depends for part in split_parts(plan)] == [(), None, (1,), (1, 3), None, None]


def test_a_split_issue_passes_the_intake_parse() -> None:
    first, second = split_parts(SPLIT_PLAN)
    plan_url = "https://github.com/o/r/pull/1114#issuecomment-77"
    title, body = split_issue("1052", plan_url, "77", 2, second, "high", (1201,))
    assert title == "#1052b: feat(dispatch): file the split"
    assert body.startswith(f"Split from #1052 (plan {plan_url}).\n")
    assert "Estimate: 270" in body
    assert body.rstrip().endswith(split_marker("77", 2))
    assert has_marker(body, "<!-- orch-split plan=77 part=2 -->")
    intake = parse_intake(body, ("factory:ready",))
    assert intake.defects == ()
    assert (intake.risk, intake.plan_first, intake.depends_on) == ("high", False, "#1201")
    assert intake.criteria == second.criteria
    assert parse_gate_lines(body, "o/r") == GateLines(blocked_by=frozenset({github_ref("o/r", "1201")}))
    _, body = split_issue("1052", plan_url, "77", 1, first, "low", ())
    assert parse_intake(body, ()).depends_on == "none"
    assert "## Scope" not in body


def test_only_the_replay_child_owns_the_progress_bar_in_its_scope() -> None:
    plan = """## Plan
Whole plan details.

## Proposed split
### Browser stage
- ac-2: Show frame expired on 404.
Scope:
- Draw the key-moment thumbnail strip.

### Sign-in lane replay
- ac-1: Click replay on lane 1.
Estimate: 160
Depends on: part 1

Scope:
- A click on a Plan scenario seeks the scrubber to that scenario's first frame.
- The header's per-scenario progress bar.

Generated footer.

## Throughput checkpoint
Plan-wide notes.
"""
    stage, replay = split_parts(plan)
    _, stage_body = split_issue("4454", "url", "77", 1, stage, "low", ())
    _, body = split_issue("4454", "url", "77", 2, replay, "low", (4589,))
    assert "thumbnail strip" in stage_body and "progress bar" not in stage_body
    assert "## Scope" in body
    assert "seeks the scrubber" in body
    assert "The header's per-scenario progress bar." in body
    for unrelated in ("Whole plan", "thumbnail strip", "frame expired", "Generated footer", "Plan-wide notes"):
        assert unrelated not in body
    intake = parse_intake(body, ())
    assert intake.defects == ()
    assert intake.criteria == ("ac-1: Click replay on lane 1.",)


def test_a_long_scope_is_bounded_without_cutting_the_criteria_or_next_part() -> None:
    plan = (
        "## Proposed split\n### Replay\n#### Scope\n\n- Show the progress bar.\n\n"
        f"- {'x' * SPLIT_LIMIT} straggler\n"
        "- ac-1: Play the lane.\n### Stage\n- ac-2: Render the stage.\n"
    )
    replay, stage = split_parts(plan)
    _, body = split_issue("4454", "url", "77", 1, replay, "low", ())
    assert "Show the progress bar." in body
    assert "read the rest in the plan" in body and "straggler" not in body
    assert parse_intake(body, ()).criteria == ("ac-1: Play the lane.",)
    assert stage.criteria == ("ac-2: Render the stage.",)


def test_fenced_examples_and_nested_scope_items_cannot_schedule_a_split() -> None:
    plan = """## Proposed split
### Stage
- ac-2: Render the stage.
- Example metadata
  - Risk: high
  - Depends on: none
  Estimate: 999
### Replay
- ac-1: Play the lane.
Scope:
- Show the progress bar.
  - Risk: high
  - Depends on: none
  - Blocked by: #900
  - Conflicts with: #901
  - Touches: example.py
  - Features: new:example
~~~markdown
### Example
- ac-3: Do not file this.
Estimate: 999
Risk: high
Depends on: none
~~~
Estimate: 160
Risk: low
Depends on: part 1
"""
    stage, replay = split_parts(plan)
    assert (stage.estimate, stage.risk, stage.depends) == (None, None, None)
    assert (replay.estimate, replay.risk, replay.depends) == (160, "low", (1,))
    _, body = split_issue("4454", "url", "77", 2, replay, "low", (4589,))
    assert "Show the progress bar." in body
    assert "Do not file this" not in body
    assert parse_gate_lines(body, "o/r") == GateLines(blocked_by=frozenset({github_ref("o/r", "4589")}))
    intake = parse_intake(body, ())
    assert (intake.risk, intake.depends_on, intake.journeys) == ("low", "#4589", ())
    assert intake.criteria == ("ac-1: Play the lane.",)


def test_the_split_comment_links_every_part_once_by_marker() -> None:
    text = split_comment("77", (1201, 1202))
    assert "#1201" in text and "#1202" in text
    assert has_marker(text, split_link_marker("77"))
    assert split_link_marker("77") != split_marker("77", 1)


def test_split_parent_reads_the_parent_of_an_auto_split_part() -> None:
    part = SplitPart("Adapter", ("ac-1: a.",), 150, None)
    body = split_issue("1253", "https://example.test/plan", "77", 1, part, "high", ())[1]
    assert split_parent(body) == 1253


def test_split_parent_reads_a_hand_written_follow_up() -> None:
    body = "Context first.\n\nSplit from #135\n\n## Acceptance criteria\n\n- ac-1: x.\n"
    assert split_parent(body) == 135


@pytest.mark.parametrize(
    "body",
    [
        "```\nSplit from #135\n```\n",
        "~~~markdown\nSplit from #135 (plan url).\n~~~\n",
        "Example:\n\n    Split from #135\n",
        "We may later say Split from #135 here.\n",
        "Split from #abc\n",
        "",
    ],
    ids=["backtick-fence", "tilde-fence", "indented-code", "mid-line", "no-number", "empty"],
)
def test_split_parent_is_none_without_an_unfenced_split_line(body: str) -> None:
    assert split_parent(body) is None


def test_split_parent_never_reads_a_prefix_of_the_parent_number() -> None:
    assert split_parent("Split from #123 (plan url).\n") == 123
    assert split_parent("Split from #123.\n") != 12
    assert split_parent("Split from #12\n") == 12


def test_a_part_without_a_depends_line_depends_on_the_previous_part() -> None:
    parts = tuple(SplitPart("x", ("ac-1: x.",), None, depends) for depends in (None, (), None, (1,)))
    assert split_dependencies(parts) == ((), (), (2,), (1,))


def test_an_untitled_part_is_named_for_its_number_and_a_long_title_is_cut() -> None:
    untitled = SplitPart("", ("ac-2: b.",), None, None)
    assert split_issue("1052", "url", "77", 2, untitled, "high", ())[0] == "Part 2 of #1052"
    long = SplitPart("t" * 300, ("ac-1: a.",), None, None)
    assert split_issue("1052", "url", "77", 1, long, "high", ())[0] == "t" * 256


@pytest.mark.parametrize(
    "block",
    [
        "- ac-1: Parse values.\n  Invalid inputs must return HTTP 400.\n",
        "- ac-1: Parse values.\nInvalid inputs must return HTTP 400.\n",
        "- ac-1: Parse values.\n\n  Invalid inputs must return HTTP 400.\n",
        "* ac-1: Parse values.\n    Invalid inputs must\n    return HTTP 400.\n",
        "- ac-1: Parse values.\n  - Invalid inputs must return HTTP 400.\n",
    ],
    ids=["indented", "lazy", "indented-after-blank", "two-lines", "nested-item"],
)
def test_a_wrapped_criterion_keeps_every_line(block: str) -> None:
    plan = f"## Proposed split\n### A\n{block}Estimate: 100\nDepends on: none\n### B\n- ac-2: Use it.\n"
    first, second = split_parts(plan)
    assert "".join(first.criteria).replace(" - ", " ") == "ac-1: Parse values. Invalid inputs must return HTTP 400."
    assert (first.estimate, first.depends, second.criteria) == (100, (), ("ac-2: Use it.",))
    _, body = split_issue("1052", "url", "77", 1, first, "high", ())
    assert parse_intake(body, ("factory:ready",)).criteria == first.criteria


def test_a_criterion_under_any_list_marker_is_kept() -> None:
    plan = (
        "## Proposed split\n### A\n- ac-1: a.\n1. ac-2: b.\n- [ ] ac-3: c.\n2) AC-4: d.\n- Notes: not one.\n"
        "### B\n- ac-5: e.\n"
    )
    assert split_parts(plan)[0].criteria == ("ac-1: a.", "ac-2: b.", "ac-3: c.", "AC-4: d.")


def test_a_paragraph_after_a_blank_line_ends_the_criterion() -> None:
    plan = "## Proposed split\n### A\n- ac-1: a.\n\nSome notes.\n### B\n- ac-2: b.\n"
    assert split_parts(plan)[0].criteria == ("ac-1: a.",)


@pytest.mark.parametrize(
    ("line", "risk"),
    [
        ("Risk: low\n", "low"),
        ("Risk: high\n", "high"),
        ("- **Risk:** Low.\n", "low"),
        ("Risk: medium\n", None),
        ("", None),
    ],
    ids=["low", "high", "bold-item", "unrecognized", "omitted"],
)
def test_a_split_part_reads_its_optional_risk_line(line: str, risk: str | None) -> None:
    plan = f"## Proposed split\n### A\n- ac-1: a.\n{line}Estimate: 100\n### B\n- ac-2: b.\n"
    first, second = split_parts(plan)
    assert (first.risk, first.criteria, first.estimate, second.risk) == (risk, ("ac-1: a.",), 100, None)


def test_a_risk_line_ends_a_wrapped_criterion_unless_indented() -> None:
    plan = (
        "## Proposed split\n### A\n- ac-1: a\n  continued.\nRisk: low\n"
        "### B\n- ac-2: b\n  Risk: low stays in the criterion.\n"
    )
    first, second = split_parts(plan)
    assert (first.criteria, first.risk) == (("ac-1: a continued.",), "low")
    assert (second.criteria, second.risk) == (("ac-2: b Risk: low stays in the criterion.",), None)


def test_bold_fields_end_a_wrapped_criterion_and_the_scope() -> None:
    fields = "**Risk:** high\n**Touches:** lib/api.py\nEstimate: 5\n"
    plan = f"## Proposed split\n### A\n- ac-1: a\n  continued.\n{fields}### B\nScope: Only B.\n{fields}- ac-1: b\n"
    first, second = split_parts(plan)
    assert (first.criteria, first.risk, first.touches) == (("ac-1: a continued.",), "high", ("lib/api.py",))
    assert (second.scope, second.risk, second.touches) == ("Only B.", "high", ("lib/api.py",))


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Design ref: docs/a.html\n", ("docs/a.html",)),
        ("- **Design ref:** `docs/a.html`, `docs/b.html`\n", ("docs/a.html", "docs/b.html")),
        ("**Design ref**: docs/a.html\n", ("docs/a.html",)),
        ("Design ref: none\n", ()),
        ("Design ref: None\n", ()),
        ("", None),
    ],
    ids=["plain", "bold-bullet-backticks", "bold-label", "none", "none-title", "omitted"],
)
def test_a_split_part_reads_its_optional_design_ref_line(
    line: str, expected: tuple[str, ...] | None
) -> None:
    plan = f"## Proposed split\n### A\n- ac-1: a.\n{line}Estimate: 100\n### B\n- ac-2: b.\n"
    first, second = split_parts(plan)
    assert (first.design_refs, first.criteria, first.estimate, second.design_refs) == (
        expected,
        ("ac-1: a.",),
        100,
        None,
    )


def test_design_ref_line_ends_wrapped_criterion_and_ignores_indented_scope_and_fences() -> None:
    plan = """## Proposed split
### A
- ac-1: a
  continued.
**Design ref:** `docs/a.html`
Scope:
- Keep note.
  - Design ref: docs/ignored.html
```markdown
Design ref: docs/fenced.html
```
### B
- ac-2: b
  Design ref: docs/indented.html
"""
    first, second = split_parts(plan)
    assert (first.criteria, first.design_refs) == (("ac-1: a continued.",), ("docs/a.html",))
    assert (second.criteria, second.design_refs) == (
        ("ac-2: b Design ref: docs/indented.html",),
        None,
    )
    _, body = split_issue("4454", "url", "77", 1, first, "low", (), (), ("docs/a.html", "docs/b.html"))
    assert sum(line.startswith("Design ref:") for line in body.splitlines()) == 1
    assert parse_intake(body, ()).design_refs == ("docs/a.html",)


def test_approved_and_unapproved_design_refs_enforce_strict_contract() -> None:
    approved = approved_design_refs(
        (
            "https://claude.ai/artifact/ShVtSkNkaqwoEug8yY9keL",
            "docs/design/a.html",
            "docs/design/a.html",
            "https://example.com/a,b",
            "http://insecure.example/mock",
            "../outside.png",
            "/etc/passwd",
            "javascript:alert(1)",
            "docs/my mock.png",
            "none",
            "None",
        )
    )
    assert approved == (
        "https://claude.ai/artifact/ShVtSkNkaqwoEug8yY9keL",
        "docs/design/a.html",
    )
    omitted = SplitPart("A", ("ac-1: a.",), 100, None)
    opted_out = SplitPart("B", ("ac-2: b.",), 100, None, design_refs=())
    scoped = SplitPart("C", ("ac-3: c.",), 100, None, design_refs=("docs/design/a.html",))
    bad = SplitPart("D", ("ac-4: d.",), 100, None, design_refs=("docs/design/a.html", "../outside.png", "docs/other.png"))
    assert unapproved_design_refs(omitted, approved) == ()
    assert unapproved_design_refs(opted_out, approved) == ()
    assert unapproved_design_refs(scoped, approved) == ()
    assert unapproved_design_refs(bad, approved) == ("../outside.png", "docs/other.png")


def test_split_parts_reads_part_goal_and_touches_fields() -> None:
    plan = (
        "## Proposed split\n"
        "### A\n- ac-1: a\n  continued.\nGoal: Lanes refuse stale handles.\n"
        "Touches: `lib/a.py`, tests/test_a.py\nEstimate: 100\n"
        "### B\n- ac-2: b\nTouches: lib/b.py\n"
        "### C\n- ac-3: c.\n"
    )
    first, second, third = split_parts(plan)
    assert (first.criteria, first.goal, first.touches, first.estimate) == (
        ("ac-1: a continued.",),
        "Lanes refuse stale handles.",
        ("lib/a.py", "tests/test_a.py"),
        100,
    )
    assert (second.criteria, second.goal, second.touches) == (("ac-2: b",), None, ("lib/b.py",))
    assert (third.goal, third.touches) == (None, None)


def test_part_goal_overrides_parent_goal() -> None:
    plan = "## Proposed split\n### A\n- ac-1: a.\nGoal: Only the handle.\n### B\n- ac-2: b.\n"
    first, second = split_parts(plan)
    parent_goal = ("A tester repeats a journey on disposable data.",)
    _, own = split_issue("4874", "url", "77", 1, first, "low", (), goal=parent_goal)
    _, inherited = split_issue("4874", "url", "77", 2, second, "low", (), goal=parent_goal)
    assert parse_intake(own, ()).goal == ("Only the handle.",)
    assert parse_intake(inherited, ()).goal == parent_goal
    _, bare = split_issue("4874", "url", "77", 2, second, "low", ())
    assert "## Goal" not in bare
