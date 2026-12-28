import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatcher import CIResult, ReviewShipper, RouteError, ShipError, ShipRequest
from lib.handoff import HandoffError, parse_comment
from lib.queue import SQLiteJobQueue
from tests.test_dispatcher import comment, factory, setup, ticket
from tests.merge_queue_support import Board, sha
from tests.test_rounds_and_caps import Flow

HEAD = "a" * 40


def _go(extra: str) -> str:
    return (
        "<!-- orch:v1 kind=go from=grok-bot role=orchestrator "
        f"state=building {extra}-->\nGo.\n"
    )


def _outcome(queue: SQLiteJobQueue, comment_id: str) -> str:
    with queue.connect() as connection:
        return connection.execute(
            "SELECT outcome FROM handled_comments WHERE comment_id = ?",
            (comment_id,),
        ).fetchone()[0]


def _ready(builder: str, head: str = HEAD) -> str:
    return (
        f"<!-- orch:v1 kind=ready from={builder}-bot role=builder head={head} -->\n"
        "Ready.\n"
    )


def test_go_header_parses_builder_and_reviewer() -> None:
    fields = parse_comment(_go("builder=codex reviewer=claude ")).as_dict()
    assert (fields["builder"], fields["reviewer"]) == ("codex", "claude")
    gemini = parse_comment(_go("builder=claude reviewer=gemini ")).as_dict()
    assert (gemini["builder"], gemini["reviewer"]) == ("claude", "gemini")
    with pytest.raises(HandoffError, match="bad reviewer"):
        parse_comment(_go("reviewer=unknown "))


def test_go_naming_builder_and_reviewer_queues_those(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go("builder=codex reviewer=claude "), author="grok-login")
    dispatcher.process(ticket(go))

    assert _outcome(queue, "go-1") == "queued-build"
    assert queue.claim("claude") is None
    build = queue.claim("codex")
    assert build is not None and build.request.action == "build"
    detail = json.loads(build.request.detail)
    assert detail["routing"] == {"builder": "codex", "reviewer": "claude"}
    assert detail["reviewer_harness"] == "claude"
    queue.finish(build.id, owner="codex", handoff_comment_id="ready-1")

    ready = comment("ready-1", _ready("codex"), author="codex-login", created_at=2)
    dispatcher.process(ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}))

    assert _outcome(queue, "ready-1").startswith("queued-review")
    assert queue.claim("codex") is None
    review = queue.claim("claude")
    assert review is not None and review.request.action == "review"
    assert json.loads(review.request.detail)["reviewer_harness"] == "claude"
    queue.finish(review.id, owner="claude", handoff_comment_id="verdict-1")

    verdict = comment(
        "verdict-1",
        "<!-- orch:v1 kind=verdict from=claude-bot role=reviewer "
        f"round=1/3 head={HEAD} verdict=REVISE risk=high -->\nRevise.\n",
        author="claude-login",
        created_at=3,
    )
    dispatcher.process(
        ticket(go, ready, verdict, head=HEAD, ci={HEAD: CIResult("success")})
    )

    assert _outcome(queue, "verdict-1") == "queued-review-fix"
    assert queue.claim("claude") is None
    fix = queue.claim("codex")
    assert fix is not None and fix.request.action == "fix"
    assert json.loads(fix.request.detail)["routing"] == {
        "builder": "codex",
        "reviewer": "claude",
    }


def test_ready_from_the_factory_builder_is_refused_after_routing(
    tmp_path: Path,
) -> None:
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go("builder=codex reviewer=claude "), author="grok-login")
    dispatcher.process(ticket(go))
    build = queue.claim("codex")
    assert build is not None

    ready = comment("ready-1", _ready("claude"), author="claude-login", created_at=2)
    dispatcher.process(ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}))

    assert _outcome(queue, "ready-1").startswith("rejected-")
    assert queue.claim("claude") is None


@pytest.mark.parametrize(
    "extra",
    ["builder=codex reviewer=codex ", "builder=claude reviewer=claude ", "builder=codex "],
    ids=["both-openai", "both-anthropic", "builder-matches-factory-reviewer"],
)
def test_same_family_pair_is_refused(tmp_path: Path, extra: str) -> None:
    dispatcher, queue = setup(tmp_path)
    dispatcher.process(ticket(comment("go-1", _go(extra), author="grok-login")))

    assert _outcome(queue, "go-1") == "rejected-go-same-family"
    assert queue.claim("claude") is None
    assert queue.claim("codex") is None


def test_unresolved_cursor_family_is_refused(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go("builder=cursor reviewer=claude "), author="grok-login")
    dispatcher.process(ticket(go))

    assert _outcome(queue, "go-1") == "rejected-go-same-family"
    assert queue.claim("cursor") is None


def test_factory_model_hint_resolves_a_cursor_side(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    config = replace(factory(), reviewer_harness="cursor", reviewer_model="gpt-5")
    go = comment("go-1", _go("builder=claude "), author="grok-login")
    dispatcher.process(ticket(go, factory_config=config))

    assert _outcome(queue, "go-1") == "queued-build"
    build = queue.claim("claude")
    assert build is not None
    assert json.loads(build.request.detail)["reviewer_harness"] == "cursor"


def test_unnamed_go_after_named_go_restores_factory_defaults_without_routing() -> None:
    from lib.dispatch.helpers import _route_go

    named = _route_go(ticket(), {"builder": "codex", "reviewer": "claude"})
    assert named is not None
    assert (named.factory.builder_harness, named.factory.reviewer_harness) == ("codex", "claude")

    unnamed = _route_go(named, {})
    assert unnamed is not None
    assert (unnamed.factory.builder_harness, unnamed.factory.reviewer_harness) == ("claude", "codex")


def test_go_without_routing_keeps_factory_harnesses(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    dispatcher.process(ticket(comment("go-1", _go(""), author="grok-login")))

    build = queue.claim("claude")
    assert build is not None
    detail = json.loads(build.request.detail)
    assert "routing" not in detail
    assert detail["reviewer_harness"] == "codex"


@pytest.mark.parametrize(
    ("extra", "outcome", "recipient", "routing"),
    [
        (
            "builder=codex reviewer=claude ",
            "queued-fix",
            "codex",
            {"builder": "codex", "reviewer": "claude"},
        ),
        ("builder=codex reviewer=codex ", "rejected-go-same-family", None, None),
    ],
    ids=["cross-family", "same-family"],
)
def test_go_on_a_capped_ticket_is_routed(
    tmp_path: Path,
    extra: str,
    outcome: str,
    recipient: str | None,
    routing: dict[str, str] | None,
) -> None:
    flow = Flow(tmp_path)
    flow.to_cap()

    assert flow.post("resume", _go(extra), "grok-login") == outcome
    with flow.queue.connect() as connection:
        row = connection.execute(
            "SELECT recipient, detail FROM jobs "
            "WHERE source_comment_id = 'resume' AND action = 'fix'"
        ).fetchone()
    if recipient is None:
        assert row is None
        assert flow.state()["workflow_state"] == "capped"
        return
    assert row["recipient"] == recipient
    detail = json.loads(row["detail"])
    assert detail["routing"] == routing
    assert detail["reviewer_harness"] == routing["reviewer"]


def _drifted(tmp_path: Path):
    """A ticket routed to claude / cursor(gpt-5) whose factory.md then moves
    to codex / cursor(claude-sonnet-4): each config is cross-family, the
    restored claude / cursor(claude-sonnet-4) pair is not."""
    dispatcher, queue = setup(tmp_path)
    old = replace(factory(), reviewer_harness="cursor", reviewer_model="gpt-5")
    new = replace(old, builder_harness="codex", reviewer_model="claude-sonnet-4")
    go = comment("go-1", _go("builder=claude "), author="grok-login")
    dispatcher.process(ticket(go, factory_config=old))
    build = queue.claim("claude")
    assert build is not None
    queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")
    ready = comment("ready-1", _ready("claude"), author="claude-login", created_at=2)
    return dispatcher, queue, go, ready, old, new


def _is_stuck(queue: SQLiteJobQueue) -> bool:
    with queue.connect() as connection:
        row = connection.execute(
            "SELECT stuck, stuck_reason FROM ticket_state WHERE ticket_id = '42'"
        ).fetchone()
    return bool(row["stuck"]) and row["stuck_reason"] == "route-same-family"


def test_restored_same_family_pair_queues_no_review(tmp_path: Path) -> None:
    dispatcher, queue, go, ready, _, new = _drifted(tmp_path)

    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=new)
    )

    assert queue.claim("cursor") is None
    assert _is_stuck(queue)
    wake = queue.claim("grok")
    assert wake is not None and wake.request.action == "stuck"


def test_restored_same_family_pair_does_not_ship(tmp_path: Path) -> None:
    dispatcher, queue, go, ready, old, new = _drifted(tmp_path)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=old)
    )
    review = queue.claim("cursor")
    assert review is not None
    queue.finish(review.id, owner="cursor", handoff_comment_id="verdict-1")
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    verdict = comment(
        "verdict-1",
        "<!-- orch:v1 kind=verdict from=cursor-bot role=reviewer "
        f"round=1/3 head={HEAD} ac=met verdict=APPROVE risk=high -->\nApproved.\n",
        author="cursor-login",
        created_at=3,
    )

    dispatcher.process(
        ticket(
            go, ready, verdict, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=new
        )
    )

    assert dispatcher.review_actions.merges == []
    assert _is_stuck(queue)


def test_restored_same_family_pair_is_refused_by_the_shipper(tmp_path: Path) -> None:
    dispatcher, _, go, ready, _, new = _drifted(tmp_path)
    fresh = ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=new)

    with pytest.raises(RouteError, match="same-family"):
        dispatcher._routed(fresh)
    with dispatcher.queue.connect() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO tracked_tickets VALUES (?, ?, 'github', 0)",
            (fresh.repo.lower(), fresh.ticket_id),
        )

    class Source:
        def tracked_tickets(self, wanted):
            return (fresh,)

    request = ShipRequest(fresh.repo, fresh.ticket_id, HEAD, "max", "ok-1", "verdict-1")
    with pytest.raises(ShipError, match="same-family"):
        ReviewShipper(dispatcher, Source())._ticket(request)


def test_old_builder_retry_does_not_replace_new_plan_route(tmp_path: Path) -> None:
    now = [100.0]
    dispatcher, queue = setup(tmp_path, now)
    old_go = comment(
        "old-go", _go("builder=gemini reviewer=claude "), author="grok-login", created_at=100
    )
    dispatcher.process(ticket(old_go))
    old_build = queue.claim("gemini")
    assert old_build is not None
    now[0] = 110
    new_go = comment(
        "new-go",
        _go("builder=claude reviewer=codex ").replace("state=building", "state=planning"),
        author="grok-login",
        created_at=110,
    )
    dispatcher.process(ticket(old_go, new_go))
    assert _outcome(queue, "new-go") == "queued-plan"
    plan = queue.claim("claude")
    assert plan is not None and plan.request.action == "plan"
    now[0] = 120
    queue.finish(old_build.id, owner="gemini", handoff_comment_id=None)
    dispatcher.reconcile_jobs()
    queue.finish(plan.id, owner="claude", handoff_comment_id="new-plan")
    now[0] = 130
    plan_comment = comment(
        "new-plan",
        "<!-- orch:v1 kind=plan from=claude-bot role=builder round=1/2 ac=met -->\nEstimate: 40\nGood",
        author="claude-login",
        created_at=130,
    )
    dispatcher.process(ticket(old_go, new_go, plan_comment))
    build = queue.claim("claude")
    assert build is not None and build.request.action == "build"
    assert json.loads(build.request.detail)["routing"] == {
        "builder": "claude",
        "reviewer": "codex",
    }
    queue.finish(build.id, owner="claude", handoff_comment_id="new-ready")
    now[0] = 140
    ready = comment("new-ready", _ready("claude"), author="claude-login", created_at=140)
    dispatcher.process(
        ticket(old_go, new_go, plan_comment, ready, head=HEAD, ci={HEAD: CIResult("success")})
    )

    with queue.connect() as connection:
        row = connection.execute(
            "SELECT recipient FROM jobs WHERE action = 'review' "
            "AND source_comment_id = 'new-ready'"
        ).fetchone()
    assert row is not None and row["recipient"] == "codex"


def test_obsolete_retry_created_last_cannot_build_or_review(tmp_path: Path) -> None:
    board = Board(tmp_path)
    logins = board.dispatcher.trusted_logins
    board.dispatcher.trusted_logins = {
        **logins, "github": {**logins["github"], "gemini-login": frozenset({"gemini-bot"})}
    }
    pr = board.open("42", sha(1))
    board.post(pr, "old-go", _go("builder=gemini reviewer=claude "), "grok-login")
    board.poll()
    old = board.claim("gemini")
    board.post(
        pr,
        "new-go",
        _go("builder=claude reviewer=codex ").replace("state=building", "state=planning"),
        "grok-login",
    )
    board.poll()
    board.finish("claude")
    board.post(
        pr,
        "new-plan",
        "<!-- orch:v1 kind=plan from=claude-bot role=builder round=1/2 ac=met -->\nEstimate: 40\nGood",
        "claude-login",
    )
    board.poll()
    board.finish("claude")
    board.queue.finish(old.id, owner="gemini", handoff_comment_id=None)
    board.poll()
    board.ready(pr, pr.head, "new-ready")
    board.poll()
    assert _outcome(board.queue, "new-ready") == "queued-review"
    review = board.claim("codex")
    assert review.request.action == "review" and review.request.source_comment_id == "new-ready"
    retry = board.claim("gemini")
    assert retry.request.action == "build" and retry.request.attempt == 2
    board.queue.finish(retry.id, owner="gemini", handoff_comment_id="obsolete-ready")
    pr.push(sha(2))
    board.post(pr, "obsolete-ready", _ready("gemini", pr.head), "gemini-login")
    board.poll()

    assert _outcome(board.queue, "obsolete-ready") == "rejected-ready-author"
    with board.queue.connect() as connection:
        reviews = connection.execute(
            "SELECT recipient FROM jobs WHERE action = 'review' "
            "AND source_comment_id = 'obsolete-ready'"
        ).fetchall()
    assert reviews == []
    assert not pr.merged


def _routed_board(tmp_path: Path, *, conflict: bool):
    board = Board(tmp_path)
    board.factory = replace(board.factory, reviewer_harness="cursor", reviewer_model="gpt-5")
    board.dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    pr = board.open("42", sha(1))
    if conflict:
        pr.mergeable = False
        pr.mergeable_state = "dirty"
    board.post(
        pr,
        "go-route",
        "<!-- orch:v1 kind=go from=grok-bot role=orchestrator state=building "
        "builder=claude -->\nGo.",
        "grok-login",
    )
    board.poll()
    board.finish("claude")
    board.ready(pr, pr.head)
    board.poll()
    return board, pr


def _drift(board) -> None:
    board.factory = replace(
        board.factory, builder_harness="codex", reviewer_model="claude-sonnet-4"
    )


def test_route_rejection_cancels_an_already_queued_job(tmp_path: Path) -> None:
    board, _ = _routed_board(tmp_path, conflict=False)
    assert board.jobs("review")[0]["state"] == "queued"
    _drift(board)

    board.poll()

    assert board.state("42")["stuck_reason"] == "route-same-family"
    assert board.jobs("review")[0]["state"] == "cancelled"
    assert board.queue.claim("cursor") is None


def test_closed_routed_pr_with_drift_still_ends_watch(tmp_path: Path) -> None:
    board, pr = _routed_board(tmp_path, conflict=True)
    board.finish("cursor")
    board.post(
        pr,
        "approve-route",
        "<!-- orch:v1 kind=verdict from=cursor-bot role=reviewer round=1/3 "
        f"head={pr.head} ac=met verdict=APPROVE risk=high -->\nApproved.",
        "cursor-login",
    )
    board.poll()
    assert board.state("42")["workflow_state"] == "updating"
    assert board.jobs("update-from-main")[0]["state"] == "queued"
    _drift(board)
    pr.closed = True

    board.poll()

    assert board.state("42")["workflow_state"] == "abandoned"
    assert board.jobs("update-from-main")[0]["state"] == "cancelled"
    assert board.queue.claim("claude") is None


def _plan(builder: str) -> str:
    return (
        f"<!-- orch:v1 kind=plan from={builder}-bot role=builder round=1/2 ac=met -->\n"
        "Estimate: 40\n"
        "Good.\n"
    )


def test_late_plan_retry_does_not_take_over_the_current_plan(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    pr.mergeable = pr.mergeable_state = None
    planning = "state=planning"
    board.post(
        pr,
        "old-go",
        _go("builder=claude reviewer=codex ").replace("state=building", planning),
        "grok-login",
    )
    board.poll()
    old = board.claim("claude")
    board.post(pr, "build-go", _go("builder=codex reviewer=claude "), "grok-login")
    board.poll()
    board.finish("codex")
    board.post(pr, "current-ready", _ready("codex", pr.head), "codex-login")
    board.poll()
    board.finish("claude")
    board.post(
        pr,
        "approve",
        "<!-- orch:v1 kind=verdict from=claude-bot role=reviewer round=1/3 "
        f"head={pr.head} ac=met verdict=APPROVE risk=high -->\nApproved.",
        "claude-login",
    )
    board.poll()
    assert board.state("42")["workflow_state"] == "merge-queue"
    board.post(
        pr,
        "new-go",
        _go("builder=codex reviewer=claude ").replace("state=building", planning),
        "grok-login",
    )
    board.poll()
    current = board.claim("codex")
    assert current.request.action == "plan"
    board.queue.finish(old.id, owner="claude", handoff_comment_id=None)
    board.poll()
    board.queue.finish(current.id, owner="codex", handoff_comment_id="current-plan")
    board.post(pr, "current-plan", _plan("codex"), "codex-login")
    board.poll()

    assert board.outcome("current-plan") == "queued-plan-build"
    build = next(
        row for row in board.jobs("build") if row["source_comment_id"] == "current-plan"
    )
    assert build["recipient"] == "codex"
    assert json.loads(build["detail"])["reviewer_harness"] == "claude"

    retry = board.claim("claude")
    assert retry.request.action == "plan" and retry.request.attempt == 2
    board.queue.finish(retry.id, owner="claude", handoff_comment_id="obsolete-plan")
    board.post(pr, "obsolete-plan", _plan("claude"), "claude-login")
    board.poll()

    assert board.outcome("obsolete-plan") == "rejected-plan-author"
    assert not any(
        row["source_comment_id"] == "obsolete-plan" for row in board.jobs("build")
    )


def test_answer_after_a_late_retry_resumes_the_current_step(tmp_path: Path) -> None:
    now = [100.0]
    dispatcher, queue = setup(tmp_path, now)
    old_go = comment(
        "old-go", _go("builder=claude reviewer=codex "), author="grok-login", created_at=100
    )
    dispatcher.process(ticket(old_go))
    old = queue.claim("claude")
    now[0] = 110
    new_go = comment(
        "new-go",
        _go("builder=codex reviewer=claude ").replace("state=building", "state=planning"),
        author="grok-login",
        created_at=110,
    )
    dispatcher.process(ticket(old_go, new_go))
    assert queue.claim("codex").request.action == "plan"
    now[0] = 120
    queue.finish(old.id, owner="claude", handoff_comment_id=None)
    dispatcher.reconcile_jobs()
    now[0] = 130
    question = comment(
        "question",
        "<!-- orch:v1 kind=questions from=codex-bot role=builder -->\n"
        "Which option should I use?",
        author="codex-login",
        created_at=130,
    )
    dispatcher.process(ticket(old_go, new_go, question))
    now[0] = 140
    answer = comment(
        "answer",
        "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nUse A.",
        author="grok-login",
        created_at=140,
    )
    dispatcher.process(ticket(old_go, new_go, question, answer))

    with queue.connect() as connection:
        row = connection.execute(
            "SELECT action, recipient, detail FROM jobs WHERE source_comment_id = 'answer'"
        ).fetchone()
    assert (row["action"], row["recipient"]) == ("plan", "codex")
    detail = json.loads(row["detail"])
    assert detail["reviewer_harness"] == "claude"
    assert detail["routing"] == {"builder": "codex", "reviewer": "claude"}


def _override_config():
    from lib.factory_md import FactoryRouting

    return replace(
        factory(),
        routing=FactoryRouting(
            slots={
                "build": (("codex", "gpt-5.4", "high"),),
                "review": (("claude", "claude-opus-4-6", "high"),),
            }
        ),
    )


def test_factory_routing_override_picks_the_recipient_and_its_model(
    tmp_path: Path,
) -> None:
    from lib.role_router import central_routing, resolve_slot, routing_argv_for_detail
    from lib.schema import HARNESSES

    config = _override_config()
    plan = resolve_slot(
        "plan",
        routing=central_routing(),
        factory=config,
        unavailable_harnesses=set(HARNESSES) - {"codex"},
    )
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher.process(ticket(go, factory_config=config))

    assert queue.claim("claude") is None
    build = queue.claim("codex")
    assert build is not None and build.request.action == "build"
    picks = {
        "builder": "codex",
        "builder_model": "gpt-5.4",
        "builder_effort": "high",
        "reviewer": "claude",
        "reviewer_model": "claude-opus-4-6",
        "reviewer_effort": "high",
        "planner": "codex",
        "plan_model": plan.model,
        "plan_effort": plan.effort,
    }
    assert json.loads(build.request.detail)["routing"] == picks
    assert routing_argv_for_detail(
        ["codex", "exec", "-"], harness=build.request.recipient, detail=build.request.detail
    ) == ["codex", "exec", "--model", "gpt-5.4", "-c", "model_reasoning_effort=high", "-"]
    queue.finish(build.id, owner="codex", handoff_comment_id="ready-1")

    ready = comment("ready-1", _ready("codex"), author="codex-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=config)
    )
    review = queue.claim("claude")
    assert review is not None and review.request.action == "review"
    assert json.loads(review.request.detail)["routing"] == picks
    assert routing_argv_for_detail(
        ["claude", "-p", "-"], harness=review.request.recipient, detail=review.request.detail
    ) == ["claude", "-p", "--model", "claude-opus-4-6", "--effort", "high", "-"]
    queue.finish(review.id, owner="claude", handoff_comment_id="verdict-1")

    verdict = comment(
        "verdict-1",
        "<!-- orch:v1 kind=verdict from=claude-bot role=reviewer "
        f"round=1/3 head={HEAD} verdict=REVISE risk=high -->\nRevise.\n",
        author="claude-login",
        created_at=3,
    )
    dispatcher.process(
        ticket(
            go, ready, verdict, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=config
        )
    )
    assert queue.claim("claude") is None
    fix = queue.claim("codex")
    assert fix is not None and fix.request.action == "fix"
    assert json.loads(fix.request.detail)["routing"] == picks


def test_go_pair_with_a_routing_override_queues_what_its_detail_names(
    tmp_path: Path,
) -> None:
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go("builder=claude reviewer=codex "), author="grok-login")
    dispatcher.process(ticket(go, factory_config=_override_config()))

    assert queue.claim("codex") is None
    build = queue.claim("claude")
    assert build is not None
    routing = json.loads(build.request.detail)["routing"]
    assert (routing["builder"], routing["reviewer"]) == (build.request.recipient, "codex")


def test_routing_budget_alone_routes_through_the_shipped_table(tmp_path: Path) -> None:
    from lib.factory_md import FactoryRouting
    from lib.orchestrate import RouteRequest, choose_route
    from lib.role_router import central_routing, resolve_pair

    config = replace(factory(), routing=FactoryRouting(budget="small"))
    shipped_builder, shipped_reviewer = resolve_pair(routing=central_routing(), factory=config)
    assert shipped_builder.model is not None and shipped_reviewer.model is not None

    decision = choose_route(RouteRequest(config, "high", False, "feature", ("x.py",)))
    assert (decision.builder_harness, decision.builder_model) == (
        shipped_builder.harness,
        shipped_builder.model,
    )
    assert (decision.reviewer_harness, decision.reviewer_model) == (
        shipped_reviewer.harness,
        shipped_reviewer.model,
    )

    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher.process(ticket(go, factory_config=config))
    build = queue.claim(shipped_builder.harness)
    assert build is not None
    routing = json.loads(build.request.detail)["routing"]
    assert routing["builder_model"] == shipped_builder.model
    assert routing["reviewer"] == shipped_reviewer.harness
    assert routing["reviewer_model"] == shipped_reviewer.model


def test_brief_ticket_types_pick_their_build_role() -> None:
    from lib.role_router import build_role_for_ticket_type
    from lib.ticket_type import TICKET_TYPES

    assert [build_role_for_ticket_type(kind) for kind in TICKET_TYPES] == [
        "build:feature",
        "build:bug",
        "build:refactor",
        "build:perf",
    ]


def _gemini_only_build_pool():
    from lib.factory_md import FactoryRouting

    return replace(
        factory(),
        routing=FactoryRouting(slots={"build": (("gemini", "gemini-2.5-pro", None),)}),
    )


def test_routing_pool_of_only_gemini_queues_the_build_for_gemini(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher.process(ticket(go, factory_config=_gemini_only_build_pool()))

    assert not _is_stuck(queue)
    assert queue.claim("claude") is None and queue.claim("codex") is None
    build = queue.claim("gemini")
    assert build is not None and build.request.action == "build"
    routing = json.loads(build.request.detail)["routing"]
    assert (routing["builder"], routing["builder_model"]) == ("gemini", "gemini-2.5-pro")


def test_routing_pool_whose_only_harness_is_refused_holds_the_go(tmp_path: Path) -> None:
    dispatcher, queue = setup(tmp_path)
    dispatcher.refused_harnesses = frozenset({"gemini"})
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher.process(ticket(go, factory_config=_gemini_only_build_pool()))

    assert _is_stuck(queue)
    assert all(queue.claim(harness) is None for harness in ("claude", "codex", "gemini"))


def _claude_only_pools():
    from lib.factory_md import FactoryRouting

    return replace(
        factory(),
        routing=FactoryRouting(
            slots={
                "build": (("claude", "claude-opus-4-6", "high"),),
                "review": (("claude", "claude-opus-4-6", "high"),),
            }
        ),
    )


def _queued(queue: SQLiteJobQueue) -> list[tuple[str, str]]:
    with queue.connect() as connection:
        rows = connection.execute(
            "SELECT action, recipient FROM jobs WHERE recipient != 'grok'"
        ).fetchall()
    return [tuple(row) for row in rows]


def test_explicit_go_pair_routes_past_an_exhausted_default_pool(tmp_path: Path) -> None:
    config = _claude_only_pools()
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go("builder=codex reviewer=claude "), author="grok-login")
    dispatcher.process(ticket(go, factory_config=config))

    assert _outcome(queue, "go-1") == "queued-build"
    assert _queued(queue) == [("build", "codex")]
    build = queue.claim("codex")
    assert build is not None
    queue.finish(build.id, owner="codex", handoff_comment_id="ready-1")

    ready = comment("ready-1", _ready("codex"), author="codex-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=config)
    )

    assert _outcome(queue, "ready-1").startswith("queued-review")
    assert _queued(queue) == [("build", "codex"), ("review", "claude")]
    assert not _is_stuck(queue)


@pytest.mark.parametrize(
    ("extra", "author"),
    [
        ("builder=codex reviewer=claude ", "stranger"),
        ("builder=claude reviewer=claude ", "grok-login"),
        ("", "grok-login"),
    ],
    ids=["untrusted", "same-family", "unnamed"],
)
def test_go_that_cannot_name_a_cross_family_pair_stays_held(
    tmp_path: Path, extra: str, author: str
) -> None:
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(extra), author=author)
    dispatcher.process(ticket(go, factory_config=_claude_only_pools()))

    assert _queued(queue) == []
    assert _is_stuck(queue)


def test_ready_cannot_bypass_an_exhausted_routing_pool(tmp_path: Path) -> None:
    config = _claude_only_pools()
    dispatcher, queue = setup(tmp_path)
    ready = comment("ready-1", _ready("claude"), author="claude-login")
    snapshot = replace(
        ticket(ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=config),
        ready_starts_review=True,
    )
    dispatcher.process(snapshot)

    assert _queued(queue) == []
    assert _is_stuck(queue)


def test_build_queued_before_routing_keeps_its_actual_builder(tmp_path: Path) -> None:
    from lib.factory_md import FactoryRouting

    unrouted = factory()
    routed = replace(unrouted, routing=FactoryRouting(budget="medium"))
    brief = comment(
        "brief-1",
        "<!-- orch:v1 kind=brief from=grok-bot role=orchestrator -->\n- Type: perf-issue\n",
        author="grok-login",
        created_at=0,
    )
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher, queue = setup(tmp_path)
    dispatcher.process(ticket(brief, go, factory_config=unrouted))
    build = queue.claim("claude")
    assert build is not None and "routing" not in json.loads(build.request.detail)
    queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")

    ready = comment("ready-1", _ready("claude"), author="claude-login", created_at=2)
    dispatcher.process(
        ticket(brief, go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=routed)
    )

    assert _outcome(queue, "ready-1") == "queued-review"
    with queue.connect() as connection:
        reviews = connection.execute(
            "SELECT recipient FROM jobs WHERE action = 'review'"
        ).fetchall()
    assert [row["recipient"] for row in reviews] == ["codex"]
    restored = dispatcher._routed(ticket(brief, go, factory_config=routed)).factory
    assert (restored.builder_harness, restored.reviewer_harness) == ("claude", "codex")


def _record_launch_exposure(
    queue: SQLiteJobQueue,
    job_id: str,
    argv: list[str],
    harness: str,
) -> None:
    from lib import exposure

    recorded = exposure.record(
        queue.connect,
        job_id,
        lambda: exposure.gather(
            argv=argv,
            harness=harness,
            brief=None,
            host="test-host",
            factory_root=None,
            shell=lambda _script, _args: None,
            launch_dir=None,
        ),
        lambda _msg: None,
    )
    assert recorded is not None


@pytest.mark.parametrize(
    "new_builder_model",
    ["claude-opus-4-6", "gpt-5.4", "grok-4.7-xhigh"],
    ids=["unchanged", "drifted-to-openai", "drifted-to-xai"],
)
def test_legacy_cursor_build_keeps_actual_builder_model_when_routing_turns_on(
    tmp_path: Path,
    new_builder_model: str,
) -> None:
    from lib.factory_md import FactoryRouting
    from lib.role_router import routing_argv_for_detail

    dispatcher, queue = setup(tmp_path)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    old = replace(
        factory(),
        builder_harness="cursor",
        builder_model="claude-opus-4-6",
        reviewer_harness="codex",
        reviewer_model=None,
    )
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher.process(ticket(go, factory_config=old))
    build = queue.claim("cursor")
    assert build is not None and "routing" not in json.loads(build.request.detail)
    argv = routing_argv_for_detail(
        ["cursor-agent", "-p", "--model", "claude-opus-4-6", "-"],
        harness="cursor",
        detail=build.request.detail,
    )
    assert argv[3] == old.builder_model
    _record_launch_exposure(queue, build.id, argv, "cursor")
    queue.finish(build.id, owner="cursor", handoff_comment_id="ready-1")

    dispatcher.refused_harnesses = frozenset({"codex"})
    routed = replace(
        old, builder_model=new_builder_model, routing=FactoryRouting(budget="medium")
    )
    ready = comment("ready-1", _ready("cursor"), author="cursor-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=routed)
    )

    assert _outcome(queue, "ready-1") == "queued-review"
    with queue.connect() as connection:
        row = connection.execute(
            "SELECT recipient, detail FROM jobs WHERE action = 'review'"
        ).fetchone()
    assert row is not None
    route = json.loads(row["detail"])["routing"]
    assert row["recipient"] == "gemini"
    assert (route["builder"], route["builder_model"], route["reviewer"]) == (
        "cursor",
        "claude-opus-4-6",
        "gemini",
    )
    restored = dispatcher._routed(ticket(go, factory_config=routed)).factory
    assert (restored.builder_harness, restored.builder_model, restored.reviewer_harness) == (
        "cursor",
        "claude-opus-4-6",
        "gemini",
    )


@pytest.mark.parametrize(
    ("builder_harness", "builder_model"),
    [
        ("cursor", "gpt-5.4"),
        ("cursor", "grok-4.7-xhigh"),
        ("cursor", "claude-opus-4-6"),
        ("claude", None),
    ],
    ids=[
        "same-harness-openai",
        "same-harness-xai",
        "same-harness-anthropic",
        "changed-harness",
    ],
)
def test_legacy_cursor_build_with_unknown_historical_model_fails_closed(
    tmp_path: Path,
    builder_harness: str,
    builder_model: str | None,
) -> None:
    from lib.factory_md import FactoryRouting

    dispatcher, queue = setup(tmp_path)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    old = replace(
        factory(),
        builder_harness="cursor",
        builder_model="claude-opus-4-6",
        reviewer_harness="codex",
        reviewer_model=None,
    )
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher.process(ticket(go, factory_config=old))
    build = queue.claim("cursor")
    assert build is not None and "routing" not in json.loads(build.request.detail)
    queue.finish(build.id, owner="cursor", handoff_comment_id="ready-1")

    drifted = replace(
        factory(),
        builder_harness=builder_harness,
        builder_model=builder_model,
        reviewer_harness="codex",
        routing=FactoryRouting(budget="medium"),
    )
    ready = comment("ready-1", _ready("cursor"), author="cursor-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=drifted)
    )

    assert not [action for action, _ in _queued(queue) if action == "review"]
    assert _is_stuck(queue)


def test_explicit_go_cursor_build_keeps_actual_builder_model_on_reviewer_refusal(
    tmp_path: Path,
) -> None:
    from lib.factory_md import FactoryRouting
    from lib.role_router import routing_argv_for_detail

    dispatcher, queue = setup(tmp_path)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    old = replace(
        factory(),
        builder_harness="cursor",
        builder_model="claude-opus-4-6",
        reviewer_harness="codex",
        reviewer_model=None,
    )
    go = comment("go-1", _go("builder=cursor reviewer=codex "), author="grok-login")
    dispatcher.process(ticket(go, factory_config=old))
    build = queue.claim("cursor")
    assert build is not None
    assert json.loads(build.request.detail)["routing"] == {
        "builder": "cursor",
        "reviewer": "codex",
    }
    argv = routing_argv_for_detail(
        ["cursor-agent", "-p", "--model", "claude-opus-4-6", "-"],
        harness="cursor",
        detail=build.request.detail,
    )
    _record_launch_exposure(queue, build.id, argv, "cursor")
    queue.finish(build.id, owner="cursor", handoff_comment_id="ready-1")

    dispatcher.refused_harnesses = frozenset({"codex"})
    drifted = replace(
        old, builder_model="gpt-5.4", routing=FactoryRouting(budget="medium")
    )
    ready = comment("ready-1", _ready("cursor"), author="cursor-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=drifted)
    )

    assert _outcome(queue, "ready-1") == "queued-review"
    with queue.connect() as connection:
        row = connection.execute(
            "SELECT recipient, detail FROM jobs WHERE action = 'review'"
        ).fetchone()
    assert row is not None
    route = json.loads(row["detail"])["routing"]
    assert row["recipient"] == "gemini"
    assert (route["builder"], route["builder_model"], route["reviewer"]) == (
        "cursor",
        "claude-opus-4-6",
        "gemini",
    )
    restored = dispatcher._routed(ticket(go, factory_config=drifted)).factory
    assert (restored.builder_harness, restored.builder_model, restored.reviewer_harness) == (
        "cursor",
        "claude-opus-4-6",
        "gemini",
    )


def test_legacy_explicit_go_cursor_without_builder_model_fails_closed_on_refusal(
    tmp_path: Path,
) -> None:
    from lib.factory_md import FactoryRouting

    dispatcher, queue = setup(tmp_path)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    old = replace(
        factory(),
        builder_harness="cursor",
        builder_model="claude-opus-4-6",
        reviewer_harness="codex",
        reviewer_model=None,
    )
    go = comment("go-1", _go("builder=cursor reviewer=codex "), author="grok-login")
    dispatcher.process(ticket(go, factory_config=old))
    build = queue.claim("cursor")
    assert build is not None
    queue.finish(build.id, owner="cursor", handoff_comment_id="ready-1")

    dispatcher.refused_harnesses = frozenset({"codex"})
    drifted = replace(
        old, builder_model="gpt-5.4", routing=FactoryRouting(budget="medium")
    )
    ready = comment("ready-1", _ready("cursor"), author="cursor-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=drifted)
    )

    assert not [action for action, _ in _queued(queue) if action == "review"]
    assert _is_stuck(queue)


def test_explicit_go_cursor_pair_fails_closed_when_factory_md_swaps_families(
    tmp_path: Path,
) -> None:
    from lib.role_router import routing_argv_for_detail

    dispatcher, queue = setup(tmp_path)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    old = replace(
        factory(),
        builder_harness="cursor",
        builder_model="claude-opus-4-6",
        reviewer_harness="cursor",
        reviewer_model="gpt-5",
    )
    new = replace(old, builder_model="gpt-5.4", reviewer_model="claude-sonnet-4")
    go = comment("go-1", _go("builder=cursor reviewer=cursor "), author="grok-login")
    dispatcher.process(ticket(go, factory_config=old))
    build = queue.claim("cursor")
    assert build is not None
    argv = routing_argv_for_detail(
        ["cursor-agent", "-p", "--model", "claude-opus-4-6", "-"],
        harness="cursor",
        detail=build.request.detail,
    )
    _record_launch_exposure(queue, build.id, argv, "cursor")
    queue.finish(build.id, owner="cursor", handoff_comment_id="ready-1")

    ready = comment("ready-1", _ready("cursor"), author="cursor-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=new)
    )

    assert not [action for action, _ in _queued(queue) if action == "review"]
    assert _is_stuck(queue)


def test_unrouted_cursor_build_fails_closed_when_factory_md_drifts_to_same_family_reviewer(
    tmp_path: Path,
) -> None:
    from lib.role_router import routing_argv_for_detail

    dispatcher, queue = setup(tmp_path)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    old = replace(
        factory(),
        builder_harness="cursor",
        builder_model="claude-opus-4-6",
        reviewer_harness="gemini",
        reviewer_model=None,
    )
    new = replace(old, builder_model="gpt-5.4", reviewer_harness="claude", reviewer_model=None)
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher.process(ticket(go, factory_config=old))
    build = queue.claim("cursor")
    assert build is not None and "routing" not in json.loads(build.request.detail)
    argv = routing_argv_for_detail(
        ["cursor-agent", "-p", "--model", "claude-opus-4-6", "-"],
        harness="cursor",
        detail=build.request.detail,
    )
    _record_launch_exposure(queue, build.id, argv, "cursor")
    queue.finish(build.id, owner="cursor", handoff_comment_id="ready-1")

    ready = comment("ready-1", _ready("cursor"), author="cursor-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=new)
    )

    assert not [action for action, _ in _queued(queue) if action == "review"]
    assert _is_stuck(queue)


@pytest.mark.parametrize(
    ("new_builder_model", "new_reviewer_harness"),
    [
        ("claude-opus-4-6", "gemini"),
        ("gpt-5.4", "claude"),
    ],
    ids=["unchanged-config", "drifted-config"],
)
def test_legacy_unrouted_cursor_build_without_builder_model_fails_closed(
    tmp_path: Path,
    new_builder_model: str,
    new_reviewer_harness: str,
) -> None:
    dispatcher, queue = setup(tmp_path)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    old = replace(
        factory(),
        builder_harness="cursor",
        builder_model="claude-opus-4-6",
        reviewer_harness="gemini",
        reviewer_model=None,
    )
    new = replace(
        old,
        builder_model=new_builder_model,
        reviewer_harness=new_reviewer_harness,
        reviewer_model=None,
    )
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher.process(ticket(go, factory_config=old))
    build = queue.claim("cursor")
    assert build is not None and "routing" not in json.loads(build.request.detail)
    queue.finish(build.id, owner="cursor", handoff_comment_id="ready-1")

    ready = comment("ready-1", _ready("cursor"), author="cursor-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=new)
    )

    assert not [action for action, _ in _queued(queue) if action == "review"]
    assert _is_stuck(queue)


@pytest.mark.parametrize(
    "slots",
    [
        None,
        {
            "build": (("cursor", "grok-4.7-xhigh", None),),
            "review": (
                ("codex", "gpt-5.4", "high"),
                ("claude", "claude-opus-5-5", "high"),
                ("gemini", "gemini-4-neon", "high"),
            ),
        },
    ],
    ids=["central-default", "cursor-grok-build-slot"],
)
def test_outside_ready_keeps_factory_md_cursor_builder_model_for_cross_family_review(
    tmp_path: Path,
    slots: dict[str, tuple[tuple[str, str | None, str | None], ...]] | None,
) -> None:
    from lib.factory_md import FactoryRouting

    dispatcher, queue = setup(tmp_path)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    dispatcher.refused_harnesses = frozenset({"codex"})
    routing = FactoryRouting(budget="medium", slots=slots or {})
    config = replace(
        factory(),
        builder_harness="cursor",
        builder_model="claude-opus-4-6",
        reviewer_harness="codex",
        reviewer_model=None,
        routing=routing,
    )
    ready = comment("ready-1", _ready("cursor"), author="cursor-login", created_at=2)
    snapshot = replace(
        ticket(ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=config),
        ready_starts_review=True,
    )
    dispatcher.process(snapshot)

    assert _outcome(queue, "ready-1") == "queued-review"
    with queue.connect() as connection:
        row = connection.execute(
            "SELECT recipient, detail FROM jobs WHERE action = 'review'"
        ).fetchone()
    assert row is not None
    route = json.loads(row["detail"])["routing"]
    assert row["recipient"] == "gemini"
    assert (route["builder"], route["builder_model"], route["reviewer"]) == (
        "cursor",
        "claude-opus-4-6",
        "gemini",
    )


def test_a_dispatched_plan_runs_on_the_plan_slot_and_the_build_keeps_the_build_slot(
    tmp_path: Path,
) -> None:
    from lib.factory_md import load_factory_md
    from lib.role_router import Candidate, central_routing, resolve_slot, routing_argv_for_detail

    config, _ = load_factory_md(Path(__file__).resolve().parents[1] / "factory.md")
    central = central_routing()
    plan = resolve_slot("plan", routing=central, factory=config)
    build = resolve_slot("build", routing=central, factory=config)
    assert plan.harness == "claude" == build.harness
    assert (plan.model, plan.effort) != (build.model, build.effort)

    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go("").replace("state=building", "state=planning"), author="grok-login")
    dispatcher.process(ticket(go, factory_config=config))
    job = queue.claim("claude")
    assert job is not None and job.request.action == "plan"
    assert routing_argv_for_detail(["claude", "-p"], harness="claude", detail=job.request.detail) == [
        "claude", "-p", "--model", plan.model, "--effort", plan.effort,
    ]
    routing = json.loads(job.request.detail)["routing"]
    assert (routing["builder_model"], routing["builder_effort"]) == (build.model, build.effort)

    restored = dispatcher._routed(ticket(go, factory_config=config))
    assert (restored.factory.builder_harness, restored.factory.builder_model) == (build.harness, build.model)
    assert restored.router_picks is not None
    assert restored.router_picks.planner == Candidate("claude", plan.model, plan.effort)


def test_an_effort_only_plan_slot_keeps_the_waiter_model_on_a_dispatched_plan(
    tmp_path: Path,
) -> None:
    from lib.factory_md import load_factory_md
    from lib.role_router import Candidate, routing_argv_for_detail

    shipped, _ = load_factory_md(Path(__file__).resolve().parents[1] / "factory.md")
    assert shipped.routing is not None
    config = replace(
        shipped,
        routing=replace(shipped.routing, slots={"plan": (("claude", None, "high"),)}),
    )

    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go("").replace("state=building", "state=planning"), author="grok-login")
    dispatcher.process(ticket(go, factory_config=config))
    job = queue.claim("claude")
    assert job is not None and job.request.action == "plan"
    waiter = ["claude", "-p", "--model", "claude-fable-5-2", "--effort", "high"]
    assert routing_argv_for_detail(waiter, harness="claude", detail=job.request.detail) == waiter

    restored = dispatcher._routed(ticket(go, factory_config=config))
    assert restored.router_picks is not None
    assert restored.router_picks.planner == Candidate("claude", None, "high")


def test_a_plan_routed_to_another_harness_takes_that_harness_plan_candidate(tmp_path: Path) -> None:
    from lib.factory_md import FactoryRouting
    from lib.role_router import central_routing, resolve_slot
    from lib.schema import HARNESSES

    config = replace(factory(), routing=FactoryRouting(budget="medium"))
    plan = resolve_slot(
        "plan",
        routing=central_routing(),
        factory=config,
        unavailable_harnesses=set(HARNESSES) - {"codex"},
    )
    assert plan.harness == "codex"

    dispatcher, queue = setup(tmp_path)
    go = comment(
        "go-1",
        _go("builder=codex reviewer=claude ").replace("state=building", "state=planning"),
        author="grok-login",
    )
    dispatcher.process(ticket(go, factory_config=config))
    job = queue.claim("codex")
    assert job is not None and job.request.action == "plan"
    routing = json.loads(job.request.detail)["routing"]
    assert (routing["plan_model"], routing["plan_effort"]) == (plan.model, plan.effort)


@pytest.mark.parametrize(
    "record_exposure",
    [True, False],
    ids=["with-launch-exposure", "without-launch-exposure"],
)
def test_legacy_cursor_mismatched_waiter_pin_never_queues_claude_review_when_routing_turns_on(
    tmp_path: Path,
    record_exposure: bool,
) -> None:
    from lib.factory_md import FactoryRouting, family_findings
    from lib.role_router import routing_argv_for_detail

    dispatcher, queue = setup(tmp_path)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    old = replace(
        factory(),
        builder_harness="cursor",
        builder_model="gpt-5.4",
        reviewer_harness="claude",
        reviewer_model=None,
    )
    assert not family_findings("cursor", old.builder_model, "claude", None)
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher.process(ticket(go, factory_config=old))
    build = queue.claim("cursor")
    assert build is not None and "routing" not in json.loads(build.request.detail)
    argv = routing_argv_for_detail(
        ["cursor-agent", "-p", "--model", "claude-opus-4-6", "-"],
        harness="cursor",
        detail=build.request.detail,
    )
    assert argv[3] == "claude-opus-4-6"
    if record_exposure:
        _record_launch_exposure(queue, build.id, argv, "cursor")
    queue.finish(build.id, owner="cursor", handoff_comment_id="ready-1")

    new = replace(old, routing=FactoryRouting(budget="medium"))
    ready = comment("ready-1", _ready("cursor"), author="cursor-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=new)
    )

    with queue.connect() as connection:
        row = connection.execute(
            "SELECT recipient, detail FROM jobs WHERE action = 'review'"
        ).fetchone()
    if record_exposure:
        assert row is not None
        route = json.loads(row["detail"])["routing"]
        assert row["recipient"] != "claude"
        assert route["builder_model"] == "claude-opus-4-6"
        assert not family_findings("cursor", argv[3], row["recipient"], route["reviewer_model"])
    else:
        assert row is None
        assert _is_stuck(queue)


@pytest.mark.parametrize(
    ("mode", "waiter_argv", "expect_codex_review"),
    [
        ("mismatched-gpt-exposure", ["cursor-agent", "-p", "--model", "gpt-5.4", "-"], False),
        ("missing-exposure", ["cursor-agent", "-p", "--model", "gpt-5.4", "-"], False),
        ("unknown-wrapper-exposure", ["/usr/local/bin/cursor-wrapper", "-"], False),
        ("matching-grok-exposure", ["cursor-agent", "-p", "--model", "grok-4.7-xhigh", "-"], True),
    ],
    ids=[
        "mismatched-gpt-exposure",
        "missing-exposure",
        "unknown-wrapper-exposure",
        "matching-grok-exposure",
    ],
)
def test_legacy_grok_hint_with_mismatched_or_unknown_waiter_refuses_codex_review(
    tmp_path: Path,
    mode: str,
    waiter_argv: list[str],
    expect_codex_review: bool,
) -> None:
    from lib.factory_md import parse_factory_md
    from lib.role_router import routing_argv_for_detail

    cfg, findings = parse_factory_md(
        "---\nbase_branch: main\ntickets: github\nship: handoff\n"
        "builder:\n  harness: cursor\n  model: grok-4.7-xhigh\n"
        "reviewer:\n  harness: codex\n"
        "review:\n  rounds:\n    low: 1\n    high: 2\n  verify: always\n"
        "skills: []\n---\n"
    )
    assert cfg is not None and not findings, findings
    dispatcher, queue = setup(tmp_path)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher.process(ticket(go, factory_config=cfg))
    build = queue.claim("cursor")
    assert build is not None and "routing" not in json.loads(build.request.detail)
    argv = routing_argv_for_detail(waiter_argv, harness="cursor", detail=build.request.detail)
    if mode != "missing-exposure":
        _record_launch_exposure(queue, build.id, argv, "cursor")
    queue.finish(build.id, owner="cursor", handoff_comment_id="ready-1")

    ready = comment("ready-1", _ready("cursor"), author="cursor-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=cfg)
    )

    with queue.connect() as connection:
        row = connection.execute(
            "SELECT recipient FROM jobs WHERE action = 'review'"
        ).fetchone()
    if expect_codex_review:
        assert row is not None and row["recipient"] == "codex"
        assert not _is_stuck(queue)
    else:
        assert row is None
        assert _is_stuck(queue)


def test_unannounced_green_legacy_cursor_mismatched_waiter_refuses_codex_review(
    tmp_path: Path,
) -> None:
    from lib.factory_md import parse_factory_md
    from lib.role_router import routing_argv_for_detail

    cfg, findings = parse_factory_md(
        "---\nbase_branch: main\ntickets: github\nship: handoff\n"
        "builder:\n  harness: cursor\n  model: grok-4.7-xhigh\n"
        "reviewer:\n  harness: codex\n"
        "review:\n  rounds:\n    low: 1\n    high: 2\n  verify: always\n"
        "skills: []\n---\n"
    )
    assert cfg is not None and not findings, findings
    dispatcher, queue = setup(tmp_path)
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher.process(ticket(go, head="0" * 40, factory_config=cfg))
    build = queue.claim("cursor")
    assert build is not None
    argv = routing_argv_for_detail(
        ["cursor-agent", "-p", "--model", "gpt-5.4", "-"],
        harness="cursor",
        detail=build.request.detail,
    )
    _record_launch_exposure(queue, build.id, argv, "cursor")
    queue.finish(build.id, owner="cursor", handoff_comment_id=None)
    queue.mark_failure_handled(build.id)

    dispatcher.process(
        ticket(go, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=cfg)
    )

    assert not [action for action, _ in _queued(queue) if action == "review"]
    assert _is_stuck(queue)


def test_routed_cursor_build_with_opaque_wrapper_exposure_fails_closed(
    tmp_path: Path,
) -> None:
    from lib.factory_md import FactoryRouting
    from lib.role_router import routing_argv_for_detail

    dispatcher, queue = setup(tmp_path)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    cfg = replace(
        factory(),
        builder_harness="cursor",
        builder_model="grok-4.7-xhigh",
        reviewer_harness="codex",
        reviewer_model=None,
        routing=FactoryRouting(
            budget="medium",
            slots={
                "build": (("cursor", "grok-4.7-xhigh", None),),
                "review": (("codex", "gpt-5.4", "high"),),
            },
        ),
    )
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher.process(ticket(go, factory_config=cfg))
    build = queue.claim("cursor")
    assert build is not None
    argv = routing_argv_for_detail(
        ["/usr/local/bin/cursor-wrapper", "-"],
        harness="cursor",
        detail=build.request.detail,
    )
    assert argv == ["/usr/local/bin/cursor-wrapper", "-"]
    _record_launch_exposure(queue, build.id, argv, "cursor")
    queue.finish(build.id, owner="cursor", handoff_comment_id="ready-1")

    ready = comment("ready-1", _ready("cursor"), author="cursor-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=cfg)
    )

    assert not [action for action, _ in _queued(queue) if action == "review"]
    assert _is_stuck(queue)


def test_retried_legacy_cursor_build_uses_finishing_attempt_exposure(
    tmp_path: Path,
) -> None:
    from lib.factory_md import FactoryRouting, family_findings
    from lib.role_router import routing_argv_for_detail

    dispatcher, queue = setup(tmp_path)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    old = replace(
        factory(),
        builder_harness="cursor",
        builder_model="gpt-5.4",
        reviewer_harness="claude",
        reviewer_model=None,
    )
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher.process(ticket(go, factory_config=old))
    first = queue.claim("cursor")
    assert first is not None
    _record_launch_exposure(
        queue, first.id, ["cursor-agent", "-p", "--model", "gpt-5.4", "-"], "cursor"
    )
    queue.finish(first.id, owner="cursor", handoff_comment_id=None)
    dispatcher.reconcile_jobs()
    second = queue.claim("cursor")
    assert second is not None and second.request.attempt == 2
    argv = routing_argv_for_detail(
        ["cursor-agent", "-p", "--model", "claude-opus-4-6", "-"],
        harness="cursor",
        detail=second.request.detail,
    )
    _record_launch_exposure(queue, second.id, argv, "cursor")
    queue.finish(second.id, owner="cursor", handoff_comment_id="ready-1")

    new = replace(old, routing=FactoryRouting(budget="medium"))
    ready = comment("ready-1", _ready("cursor"), author="cursor-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=new)
    )

    with queue.connect() as connection:
        row = connection.execute(
            "SELECT recipient, detail FROM jobs WHERE action = 'review'"
        ).fetchone()
    assert row is not None
    route = json.loads(row["detail"])["routing"]
    assert row["recipient"] != "claude"
    assert route["builder_model"] == "claude-opus-4-6"
    assert not family_findings("cursor", argv[3], row["recipient"], route["reviewer_model"])


def test_explicit_go_queued_cursor_build_survives_intermediate_poll_before_launch(
    tmp_path: Path,
) -> None:
    dispatcher, queue = setup(tmp_path)
    cfg = replace(
        factory(),
        builder_harness="cursor",
        builder_model="grok-4.7-xhigh",
        reviewer_harness="codex",
        reviewer_model=None,
    )
    go = comment("go-1", _go("builder=cursor reviewer=codex "), author="grok-login")
    dispatcher.process(ticket(go, factory_config=cfg))
    dispatcher.process(ticket(go, factory_config=cfg))

    assert _queued(queue) == [("build", "cursor")]
    assert not _is_stuck(queue)


def _legacy_cursor_reviewed_ticket(tmp_path: Path):
    dispatcher, queue = setup(tmp_path)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    old = replace(factory(), reviewer_harness="cursor", reviewer_model="gpt-5.4")
    go = comment("go-1", _go(""), author="grok-login")
    dispatcher.process(ticket(go, factory_config=old))
    build = queue.claim("claude")
    assert build is not None
    queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")
    ready = comment("ready-1", _ready("claude"), author="claude-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=old)
    )
    review = queue.claim("cursor")
    assert review is not None
    queue.finish(review.id, owner="cursor", handoff_comment_id="verdict-1")
    verdict = comment(
        "verdict-1",
        "<!-- orch:v1 kind=verdict from=cursor-bot role=reviewer "
        f"round=1/3 head={HEAD} ac=met verdict=APPROVE risk=high -->\nApproved.\n",
        author="cursor-login",
        created_at=3,
    )
    return dispatcher, queue, (go, ready, verdict)


def _review_jobs(queue: SQLiteJobQueue) -> list[tuple[str, str]]:
    with queue.connect() as connection:
        rows = connection.execute(
            "SELECT recipient, state FROM jobs WHERE action = 'review' ORDER BY rowid"
        ).fetchall()
    return [(row["recipient"], row["state"]) for row in rows]


def _stuck_status(queue: SQLiteJobQueue) -> tuple[int, str | None]:
    with queue.connect() as connection:
        row = connection.execute(
            "SELECT stuck, stuck_reason FROM ticket_state WHERE ticket_id = '42'"
        ).fetchone()
    return (0, None) if row is None else (int(row["stuck"]), row["stuck_reason"])


def _harness_jobs(queue: SQLiteJobQueue) -> list[tuple[str, str, str]]:
    with queue.connect() as connection:
        rows = connection.execute(
            "SELECT action, recipient, state FROM jobs WHERE recipient != 'grok' ORDER BY rowid"
        ).fetchall()
    return [(row["action"], row["recipient"], row["state"]) for row in rows]


def test_refused_legacy_cursor_review_requeues_valid_replacement_reviewer(
    tmp_path: Path,
) -> None:
    dispatcher, queue, comments = _legacy_cursor_reviewed_ticket(tmp_path)
    dispatcher.refused_harnesses = frozenset({"cursor"})
    dispatcher.process(
        ticket(*comments, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=factory())
    )

    assert _review_jobs(queue) == [("cursor", "done"), ("codex", "queued")]
    assert not _is_stuck(queue)


def test_refused_legacy_cursor_review_still_rejects_same_family_replacement(
    tmp_path: Path,
) -> None:
    dispatcher, queue, comments = _legacy_cursor_reviewed_ticket(tmp_path)
    dispatcher.refused_harnesses = frozenset({"cursor"})
    same_family = replace(factory(), reviewer_harness="claude", reviewer_model=None)
    dispatcher.process(
        ticket(*comments, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=same_family)
    )

    assert _review_jobs(queue) == [("cursor", "done")]
    assert _is_stuck(queue)


def test_new_plan_route_survives_poll_with_older_running_build_exposure(
    tmp_path: Path,
) -> None:
    now = [100.0]
    dispatcher, queue = setup(tmp_path, now)
    go = comment(
        "go-1", _go("builder=codex reviewer=claude "), author="grok-login", created_at=100
    )
    dispatcher.process(ticket(go))
    build = queue.claim("codex")
    assert build is not None
    _record_launch_exposure(queue, build.id, ["codex", "--model", "gpt-5.4"], "codex")

    now[0] = 110
    plan = comment(
        "plan-go",
        _go("builder=claude reviewer=codex ").replace("state=building", "state=planning"),
        author="grok-login",
        created_at=110,
    )
    dispatcher.process(ticket(go, plan))
    assert _harness_jobs(queue) == [("build", "codex", "running"), ("plan", "claude", "queued")]

    dispatcher.process(ticket(go, plan))
    assert _harness_jobs(queue) == [("build", "codex", "running"), ("plan", "claude", "queued")]
    assert _stuck_status(queue) == (0, None)


def test_new_same_harness_plan_route_ignores_older_build_and_obsolete_retry_exposure(
    tmp_path: Path,
) -> None:
    now = [100.0]
    dispatcher, queue = setup(tmp_path, now)
    old_cfg = replace(
        factory(),
        builder_harness="cursor",
        builder_model="gpt-5.4",
        reviewer_harness="claude",
        reviewer_model=None,
    )
    go = comment(
        "go-1", _go("builder=cursor reviewer=claude "), author="grok-login", created_at=100
    )
    dispatcher.process(ticket(go, factory_config=old_cfg))
    old_build = queue.claim("cursor")
    assert old_build is not None
    _record_launch_exposure(
        queue, old_build.id, ["cursor-agent", "-p", "--model", "gpt-5.4", "-"], "cursor"
    )

    now[0] = 110
    new_cfg = replace(
        factory(),
        builder_harness="cursor",
        builder_model="grok-4.7-xhigh",
        reviewer_harness="codex",
        reviewer_model=None,
    )
    plan = comment(
        "plan-go",
        _go("builder=cursor reviewer=codex ").replace("state=building", "state=planning"),
        author="grok-login",
        created_at=110,
    )
    dispatcher.process(ticket(go, plan, factory_config=new_cfg))
    with queue.connect() as connection:
        plan_row = connection.execute(
            "SELECT id, state FROM jobs WHERE action = 'plan' AND source_comment_id = 'plan-go'"
        ).fetchone()
    assert plan_row is not None and plan_row["state"] == "queued"

    now[0] = 120
    queue.finish(old_build.id, owner="cursor", handoff_comment_id=None)
    dispatcher.reconcile_jobs()
    retry = queue.claim("cursor", excluded_job_ids={str(plan_row["id"])})
    assert retry is not None
    assert retry.request.attempt == 2
    assert retry.dedupe_key.startswith(f"t6-retry:{old_build.id}:")
    _record_launch_exposure(
        queue, retry.id, ["cursor-agent", "-p", "--model", "gpt-5.4", "-"], "cursor"
    )

    dispatcher.process(ticket(go, plan, factory_config=new_cfg))
    with queue.connect() as connection:
        refreshed_plan = connection.execute(
            "SELECT state FROM jobs WHERE id = ?", (plan_row["id"],)
        ).fetchone()
    assert refreshed_plan is not None and refreshed_plan["state"] == "queued"
    assert _stuck_status(queue) == (0, None)


def test_new_build_route_survives_poll_with_older_build_exposure(
    tmp_path: Path,
) -> None:
    now = [100.0]
    dispatcher, queue = setup(tmp_path, now)
    go1 = comment(
        "go-1", _go("builder=codex reviewer=claude "), author="grok-login", created_at=100
    )
    dispatcher.process(ticket(go1))
    old_build = queue.claim("codex")
    assert old_build is not None
    _record_launch_exposure(queue, old_build.id, ["codex", "--model", "gpt-5.4"], "codex")
    queue.finish(old_build.id, owner="codex", handoff_comment_id="ready-1")

    now[0] = 110
    go2 = comment(
        "go-2", _go("builder=claude reviewer=codex "), author="grok-login", created_at=110
    )
    dispatcher.process(ticket(go1, go2))
    assert _harness_jobs(queue) == [("build", "codex", "done"), ("build", "claude", "queued")]

    dispatcher.process(ticket(go1, go2))
    assert _harness_jobs(queue) == [("build", "codex", "done"), ("build", "claude", "queued")]
    assert _stuck_status(queue) == (0, None)


def test_saved_plan_build_and_review_reach_the_worker_and_reset_restores_the_file(tmp_path: Path) -> None:
    import subprocess

    from lib.role_router import routing_argv_for_detail
    from tests.pool_helpers import pool_claim
    from tests.test_job_run import _box_only, _orch
    from tests.test_routing_sampling import ROUTED, _change, _pair_mix, setup as sampled_setup

    mix = _pair_mix(("codex", "gpt-build-saved", "xhigh"), ("claude", "claude-review-saved", "high"))
    mix["pools"]["plan"] = [
        {"harness": "claude", "model": "claude-plan-first", "effort": "high"},
        {"harness": "codex", "model": "gpt-plan-saved", "effort": "xhigh"},
    ]
    dispatcher, queue = sampled_setup(tmp_path)
    version = _change(tmp_path, "save", None, mix)
    go = comment("go-1", _go("").replace("state=building", "state=planning"), author="grok-login")
    dispatcher.process(ticket(go, factory_config=ROUTED))

    machines = _box_only(tmp_path, tmp_path)
    plan = pool_claim(queue, "codex", machines)
    detail = json.loads(plan.request.detail)
    assert (plan.request.action, detail["plan_mode"]) == ("plan", "full")
    routing = detail["routing"]
    assert (routing["planner"], routing["plan_model"], routing["plan_effort"]) == ("codex", "gpt-plan-saved", "xhigh")
    assert (routing["builder"], routing["builder_model"], routing["builder_effort"]) == ("codex", "gpt-build-saved", "xhigh")
    assert (routing["reviewer"], routing["reviewer_model"], routing["reviewer_effort"]) == (
        "claude", "claude-review-saved", "high"
    )
    wrapper = tmp_path / "codex-review-harness"
    wrapper.write_text('#!/bin/sh\n[ "$1" = --version ] && exit 0\nprintf "%s\\n" "$@" > "$0.args"\n')
    wrapper.chmod(0o755)
    proc = _orch(
        "job", "run", "codex-bot", plan.id, "--machines", str(machines), "--db", str(tmp_path / "d.db"),
        "--", str(wrapper), "exec", "-",
        env={"ORCH_JOB_BRIEF": str(tmp_path / "brief.md"), "ORCH_TELEMETRY": "off"},
        stdin=subprocess.DEVNULL,
    )
    _, stderr = proc.communicate(timeout=30)
    assert proc.returncode == 0, stderr
    assert (tmp_path / "codex-review-harness.args").read_text().splitlines() == [
        "exec", "--model", "gpt-plan-saved", "-c", "model_reasoning_effort=xhigh", "-"
    ]
    queue.finish(plan.id, owner="codex", handoff_comment_id="plan-1")
    planned = comment("plan-1", _plan("codex"), author="codex-login", created_at=2)
    dispatcher.process(ticket(go, planned, factory_config=ROUTED))
    build = queue.claim("codex")
    assert build is not None and build.request.action == "build"
    assert routing_argv_for_detail(["codex", "exec", "-"], harness="codex", detail=build.request.detail) == [
        "codex", "exec", "--model", "gpt-build-saved", "-c", "model_reasoning_effort=xhigh", "-"
    ]
    queue.finish(build.id, owner="codex", handoff_comment_id="ready-1")
    ready = comment("ready-1", _ready("codex"), author="codex-login", created_at=3)
    dispatcher.process(ticket(go, planned, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED))
    review = queue.claim("claude")
    assert review is not None and review.request.action == "review"
    assert routing_argv_for_detail(["claude", "-p", "-"], harness="claude", detail=review.request.detail) == [
        "claude", "-p", "--model", "claude-review-saved", "--effort", "high", "-"
    ]

    assert _change(tmp_path, "reset", version) is None
    reset_go = comment("go-2", _go("builder=codex reviewer=claude "), author="grok-login")
    dispatcher.process(ticket(reset_go, factory_config=ROUTED, ticket_id="43"))
    reset = queue.claim("codex")
    assert reset is not None and reset.request.action == "build"
    reset_route = json.loads(reset.request.detail)["routing"]
    assert (reset_route["builder_model"], reset_route["builder_effort"]) == ("gpt-6.2-astra", "high")
    assert routing_argv_for_detail(["codex", "exec", "-"], harness="codex", detail=reset.request.detail) == [
        "codex", "exec", "--model", "gpt-6.2-astra", "-c", "model_reasoning_effort=high", "-"
    ]


def _break_routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from lib.dispatch import helpers
    from lib.role_router import central_routing

    path = tmp_path / "routing.yml"
    path.write_text("roles:\n  plan:bogus:\n    - harness: claude\n", encoding="utf-8")
    monkeypatch.setattr(helpers, "central_routing", lambda: central_routing(path))
    return path


def _restore_routing(path: Path) -> None:
    from lib.role_router import ROOT, ROUTING_PATH

    path.write_text((ROOT / ROUTING_PATH).read_text(encoding="utf-8"), encoding="utf-8")


def _rows(board, table: str) -> list[str]:
    with board.queue.connect() as connection:
        return [str(row[0]) for row in connection.execute(f"SELECT detail FROM {table}")]


def _stuck_of(board, number: str) -> tuple[int, str | None]:
    with board.queue.connect() as connection:
        row = connection.execute(
            "SELECT stuck, stuck_reason FROM ticket_state WHERE ticket_id = ?", (number,)
        ).fetchone()
    return (0, None) if row is None else (int(row["stuck"]), row["stuck_reason"])


def _assert_deferred_once(board) -> None:
    assert board.wakes("stuck") == []
    assert _rows(board, "poll_errors") == []
    deferrals = _rows(board, "poll_deferrals")
    assert len(deferrals) == 1 and deferrals[0].startswith("routing.yml unavailable:")


def test_unloadable_routing_yml_defers_the_poll_instead_of_sticking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lib.factory_md import FactoryRouting

    board = Board(tmp_path)
    board.factory = replace(board.factory, routing=FactoryRouting(budget="medium"))
    in_flight = board.open("41", sha(1))
    board.go(in_flight, "go-41")
    board.poll()
    assert [job["state"] for job in board.jobs("build", "41")] == ["queued"]
    routing = _break_routing(tmp_path, monkeypatch)
    fresh = board.open("42", sha(2))
    board.go(fresh, "go-42")

    board.poll()

    assert _stuck_of(board, "41") == (0, None)
    assert _stuck_of(board, "42") == (0, None)
    assert [job["state"] for job in board.jobs("build", "41")] == ["queued"]
    assert board.jobs("build", "42") == []
    assert board.outcome("go-42") is None
    _assert_deferred_once(board)

    _restore_routing(routing)
    board.poll()

    builds = board.jobs("build", "42")
    assert [job["state"] for job in builds] == ["queued"]
    assert "routing" in json.loads(builds[0]["detail"])
    assert _stuck_of(board, "42") == (0, None)


def test_a_route_error_sticks_with_its_own_reason(tmp_path: Path) -> None:
    board, pr = _routed_board(tmp_path, conflict=False)

    board.dispatcher._reject_route(
        board.snapshot(pr), RouteError("routing.yml is broken", "", reason="routing-config")
    )

    assert _stuck_of(board, "42") == (1, "routing-config")
    review = board.jobs("review")[0]
    assert review["state"] == "cancelled"
    with board.queue.connect() as connection:
        cancelled = connection.execute(
            "SELECT detail FROM job_events WHERE job_id = ? AND event = 'cancelled'",
            (review["id"],),
        ).fetchone()
    assert cancelled["detail"] == "routing-config"


def test_routing_turned_on_with_an_unloadable_routing_yml_defers_a_finished_legacy_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lib.factory_md import FactoryRouting

    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.go(pr, "go-42")
    board.poll()
    build = board.finish("claude")
    assert "routing" not in json.loads(build.request.detail)
    ready = board.ready(pr, pr.head)
    board.factory = replace(board.factory, routing=FactoryRouting(budget="medium"))
    routing = _break_routing(tmp_path, monkeypatch)

    board.poll()

    assert _stuck_of(board, "42") == (0, None)
    assert board.outcome(ready) is None
    assert board.jobs("review") == []
    _assert_deferred_once(board)

    _restore_routing(routing)
    board.poll()

    reviews = board.jobs("review")
    assert [(job["recipient"], job["state"]) for job in reviews] == [("codex", "queued")]
    assert "routing" in json.loads(reviews[0]["detail"])
    assert _stuck_of(board, "42") == (0, None)


def test_routing_turned_on_with_an_unloadable_routing_yml_keeps_a_queued_legacy_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lib.factory_md import FactoryRouting

    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.go(pr, "go-42")
    board.poll()
    assert "routing" not in json.loads(board.jobs("build")[0]["detail"])
    board.factory = replace(board.factory, routing=FactoryRouting(budget="medium"))
    _break_routing(tmp_path, monkeypatch)

    board.poll()

    assert _stuck_of(board, "42") == (0, None)
    assert [job["state"] for job in board.jobs("build")] == ["queued"]
    _assert_deferred_once(board)
