from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.brief import render_brief
from lib.brief.skills import pinned_paths
from lib.queue import JobRequest
from lib.update_check import RebaseScope, RetargetDelta
from tests.merge_queue_support import sha
from lib.factory_md import parse_factory_context
from tests.regenerate_brief_snapshots import BOX_FACTORY_ROOT, FACTORY_MD, HEAD, _job
from tests.test_dispatcher import comment
from tests.test_lifecycle import HEADS, Flow, outcome
from tests.test_rebase_review import capped_at_cap, newest_review, rebase_then_ready
from tests.test_stack_retarget_transition import ONTO, land, ready_on, rebases, wired
from tests.test_ticket_base_branch import STACK_REPO, polled_child, stack_poll_errors

FROM_HEAD = sha(3)
PARENT_HEAD = sha(4)
NEW_HEAD = sha(8)
NEW_BASE = sha(6)
EDITED = RetargetDelta("before", "after", frozenset({"lib/a.py"}), frozenset({"lib/b.py"}))


class Delta:
    def __init__(self, result: RetargetDelta | Exception) -> None:
        self.result = result
        self.calls: list[tuple] = []

    def __call__(self, repo, base, onto_from, from_head, parent_head, head) -> RetargetDelta:
        self.calls.append((repo, base, onto_from, from_head, parent_head, head))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def retargeted(tmp_path: Path, delta: RetargetDelta | Exception, exclusive: tuple[str, ...] = ()):
    queue, github, dispatcher = wired(tmp_path, state="review")
    queue.enqueue(
        JobRequest(
            repo=STACK_REPO, ticket_id="501", action="review", recipient="codex",
            source_comment_id="ready-1", timeout_seconds=600, head=FROM_HEAD,
            detail=json.dumps({"action": "review", "round": "1/3"}),
        ),
        dedupe_key="review-r1",
    )
    review = queue.claim("codex")
    queue.finish(review.id, owner="codex", handoff_comment_id="verdict-1")
    dispatcher.rebase_classifier = lambda repo, base, last, head: RebaseScope(last, sha(5), NEW_BASE)
    dispatcher.retarget_delta = Delta(delta)
    land(github)
    dispatcher.process(polled_child(tmp_path, github))
    (rebase,) = rebases(queue)
    assert (rebase["rebase"]["onto_from"], rebase["rebase"]["parent_head"]) == (ONTO, PARENT_HEAD)
    fix = queue.claim("claude")
    queue.finish(fix.id, owner="claude", handoff_comment_id="ready-9")

    def ready():
        ticket = ready_on(tmp_path, github, NEW_HEAD)
        return replace(ticket, factory=replace(ticket.factory, exclusive_paths=exclusive))

    dispatcher.process(ready())
    dispatcher.process(ready())
    return queue, dispatcher


def reviews(queue) -> list:
    return [job for job in queue.outstanding() if job.request.action == "review"]


def review_round(queue) -> int:
    with queue.connect() as connection:
        return connection.execute("SELECT review_round FROM ticket_state").fetchone()[0]


def cap_extra(queue) -> int:
    with queue.connect() as connection:
        return connection.execute("SELECT cap_extra FROM ticket_state").fetchone()[0]


def test_an_edited_child_gets_one_rebase_review_ranged_from_onto_from(tmp_path: Path) -> None:
    queue, dispatcher = retargeted(tmp_path, EDITED)

    (review,) = reviews(queue)
    detail = json.loads(review.request.detail)
    assert (review.request.head, detail["source"], detail["round"]) == (NEW_HEAD, "rebase", "2/3")
    assert detail["rebase"] == {
        "last_reviewed_head": FROM_HEAD,
        "reviewed_base": ONTO,
        "base": NEW_BASE,
        "overlap": [],
        "retarget": True,
    }
    assert review_round(queue) == 1, "the retarget review spends no round"
    assert dispatcher.retarget_delta.calls == [
        (STACK_REPO, "main", ONTO, FROM_HEAD, PARENT_HEAD, NEW_HEAD)
    ]


@pytest.mark.parametrize(
    ("child", "parent", "exclusive", "overlap"),
    [
        ({"lib/a.py", "lib/b.py"}, {"lib/b.py", "lib/c.py"}, (), ["lib/b.py"]),
        (
            {"lib/a.py", "db/migrations/002.sql"},
            {"db/migrations/001.sql"},
            ("db/migrations/",),
            ["db/migrations/002.sql"],
        ),
        ({"types/gen.ts"}, {"types/other.ts"}, ("types/*.ts",), ["types/gen.ts"]),
        ({"db/migrations/002.sql"}, {"lib/c.py"}, ("db/migrations/",), []),
    ],
    ids=["same-file", "exclusive-dir", "exclusive-glob", "exclusive-one-side"],
)
def test_the_parent_overlap_queues_one_scoped_review_naming_it(
    tmp_path: Path, child, parent, exclusive, overlap
) -> None:
    delta = RetargetDelta("same", "same", frozenset(child), frozenset(parent))
    queue, _dispatcher = retargeted(tmp_path, delta, exclusive)

    (review,) = reviews(queue)
    detail = json.loads(review.request.detail)
    assert detail["source"] == "rebase"
    assert detail["rebase"]["reviewed_base"] == ONTO
    assert detail["rebase"]["overlap"] == overlap
    assert review_round(queue) == 1


def test_the_retarget_review_brief_names_the_overlap_and_the_onto_from_range(
    tmp_path: Path,
) -> None:
    delta = RetargetDelta(
        "same", "same", frozenset({"lib/a.py", "lib/b.py"}), frozenset({"lib/b.py"})
    )
    queue, _dispatcher = retargeted(tmp_path, delta)
    (review,) = reviews(queue)

    text = render_brief(
        review, bot="codex-bot", context=None, context_note="no factory.md",
        factory_root=BOX_FACTORY_ROOT,
    )

    assert f"`git range-diff {ONTO}..{FROM_HEAD} {NEW_BASE}..{NEW_HEAD}`" in text
    assert "`lib/b.py`" in text
    assert "`lib/a.py`" not in text
    assert "Mode: `fix-check`" in text


def _mode(round_text: str, rebase: dict | None, source: str | None) -> str:
    context, _ = parse_factory_context(Path("factory.md").read_text())
    extra: dict[str, object] = {"round": round_text}
    if source is not None:
        extra["source"] = source
    if rebase is not None:
        extra["rebase"] = rebase
    text = render_brief(
        _job("review", "codex", 1, HEAD, extra), bot="codex-bot", context=context,
        factory_root=BOX_FACTORY_ROOT,
    )
    return next(line for line in text.splitlines() if line.startswith("Mode:"))


SCOPE = {"last_reviewed_head": sha(1), "reviewed_base": sha(2), "base": sha(3)}


@pytest.mark.parametrize("round_text", ["1/3", "2/3"])
@pytest.mark.parametrize("source", ["rebase", None])
def test_a_retarget_review_is_a_fix_check_at_the_reused_round(
    round_text: str, source: str | None
) -> None:
    rebase = {**SCOPE, "overlap": ["shared.py"], "retarget": True}

    assert _mode(round_text, rebase, source).startswith("Mode: `fix-check`")


def test_overruled_stack_retarget_review_retains_fix_check_overlap_skills_and_ordinary_accounting(
    tmp_path: Path,
) -> None:
    delta = RetargetDelta(
        "before", "after", frozenset({"lib/a.py", "lib/b.py"}), frozenset({"lib/b.py"})
    )
    queue, dispatcher = retargeted(tmp_path, delta)
    github = dispatcher.review_actions.github
    any_failure_context, any_failure_findings = parse_factory_context(FACTORY_MD)
    user_impact_context, user_impact_findings = parse_factory_context(
        FACTORY_MD.replace("review:\n", "review:\n  block_on: user-impact\n")
    )
    assert any_failure_context is not None, any_failure_findings
    assert user_impact_context is not None, user_impact_findings

    initial_review = queue.claim("codex")
    assert initial_review is not None
    initial_detail = json.loads(initial_review.request.detail)
    assert initial_detail["source"] == "rebase"
    assert initial_detail["rebase"]["retarget"] is True
    for context in (user_impact_context, any_failure_context):
        initial_text = render_brief(
            initial_review, bot="codex-bot", context=context, factory_root=BOX_FACTORY_ROOT
        )
        assert "Mode: `fix-check`" in initial_text
        assert initial_text.count("The stack parent landed on `main`.") == 1
        named = pinned_paths(initial_text) or ()
        assert not any(path.endswith("/skills/interrogate/SKILL.md") for path in named)
        assert not any(path.endswith("/skills/blast-radius/SKILL.md") for path in named)

    queue.finish(initial_review.id, owner="codex", handoff_comment_id="verdict-2")
    verdict_2 = comment(
        "verdict-2",
        f"<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round=2/2 head={NEW_HEAD} "
        "ac=unmet verdict=REVISE risk=high -->\n"
        "1. [blocking] f-1. Rule: check shared file. lib/b.py:1. Fails.\n",
        author="maxharris1",
        created_at=1_700_000_001.0,
    )
    base_ticket = ready_on(tmp_path, github, NEW_HEAD)
    prior_comments = tuple(
        replace(item, created_at=1_700_000_000.0) if item.id == "ready-9" else item
        for item in base_ticket.comments
    )
    capped_factory = replace(
        base_ticket.factory, rounds_low=2, rounds_high=2, block_on="user-impact"
    )
    dispatcher.process(
        replace(base_ticket, factory=capped_factory, comments=(*prior_comments, verdict_2))
    )
    assert outcome(queue, "verdict-2") == "capped-review"

    go_overrule = comment(
        "go-overrule",
        "<!-- orch:v1 kind=go from=grok-bot role=orchestrator state=building -->\n"
        "Overrule the finding: f-1. Accepted.\n",
        author="maxharris1",
        created_at=1_700_000_002.0,
    )
    dispatcher.process(
        replace(
            base_ticket,
            factory=capped_factory,
            comments=(*prior_comments, verdict_2, go_overrule),
        )
    )
    assert outcome(queue, "go-overrule") == "overruled-finding"

    replacement = queue.claim("codex")
    assert replacement is not None
    assert replacement.request.head == NEW_HEAD
    detail = json.loads(replacement.request.detail)
    assert detail.get("source") is None
    assert detail["rebase"] == {
        "last_reviewed_head": FROM_HEAD,
        "reviewed_base": ONTO,
        "base": NEW_BASE,
        "overlap": ["lib/b.py"],
        "retarget": True,
    }
    for context in (user_impact_context, any_failure_context):
        text = render_brief(
            replacement, bot="codex-bot", context=context, factory_root=BOX_FACTORY_ROOT
        )
        assert "Mode: `fix-check`" in text
        assert "The branch was force-pushed without a stack retarget" not in text
        named = pinned_paths(text) or ()
        assert not any(path.endswith("/skills/interrogate/SKILL.md") for path in named)
        assert not any(path.endswith("/skills/blast-radius/SKILL.md") for path in named)
        assert f"git range-diff {ONTO}..{FROM_HEAD} {NEW_BASE}..{NEW_HEAD}" in text
        assert "`lib/b.py`" in text
        assert "`lib/a.py`" not in text
        assert text.count("The stack parent landed on `main`.") == 1
        assert "rebase-only fix" not in text

    queue.finish(replacement.id, owner="codex", handoff_comment_id="verdict-overruled")
    verdict_overruled = comment(
        "verdict-overruled",
        f"<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round=2/2 head={NEW_HEAD} "
        "ac=unmet verdict=REVISE risk=high -->\n"
        "1. [blocking] f-2. Rule: follow-on bug. lib/b.py:2. Fails.\n",
        author="maxharris1",
        created_at=1_700_000_003.0,
    )
    dispatcher.process(
        replace(
            base_ticket,
            factory=replace(capped_factory, auto_extra_rounds=1),
            comments=(*prior_comments, verdict_2, go_overrule, verdict_overruled),
        )
    )
    assert outcome(queue, "verdict-overruled") == "queued-review-fix"
    assert cap_extra(queue) == 1


@pytest.mark.parametrize(
    ("rebase", "source"),
    [(None, None), (SCOPE, "rebase")],
    ids=["ordinary", "plain-rebase"],
)
def test_round_one_without_a_retarget_stays_a_full_review(rebase, source) -> None:
    assert _mode("1/3", rebase, source).startswith("Mode: `full`")


def test_an_unreadable_delta_still_reviews_from_onto_from_once(tmp_path: Path) -> None:
    queue, _dispatcher = retargeted(tmp_path, ValueError("commit gone"))

    (review,) = reviews(queue)
    detail = json.loads(review.request.detail)
    assert detail["rebase"] == {
        "last_reviewed_head": FROM_HEAD,
        "reviewed_base": ONTO,
        "base": NEW_BASE,
        "retarget": True,
    }
    assert any("retarget-delta" in error for error in stack_poll_errors(tmp_path))


def test_a_plain_rebase_never_reads_the_delta(tmp_path: Path) -> None:
    flow = Flow(tmp_path)
    capped_at_cap(flow)
    flow.dispatcher.rebase_classifier = lambda repo, base, last, head: RebaseScope(
        last, HEADS[7], HEADS[8]
    )
    flow.dispatcher.retarget_delta = Delta(AssertionError("a plain rebase read the delta"))

    assert rebase_then_ready(flow, HEADS[4]) == "queued-review"

    assert flow.dispatcher.retarget_delta.calls == []
    assert newest_review(flow)["rebase"] == {
        "last_reviewed_head": HEADS[3],
        "reviewed_base": HEADS[7],
        "base": HEADS[8],
    }
