from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import account_doctor, routing_settings, trace
from lib.dispatch.helpers import _router_picks
from lib.factory_md import FactoryRouting
from lib.machines_yml import Device, MachinesConfig
from lib.queue import JobRequest, _job
from lib.role_router import Candidate, RoutingConfig, central_routing
from tests.test_dispatch_failover import headroom, lane_limited
from tests.test_dispatcher import CIResult, TRUSTED_LOGINS, FakeSource, comment, factory, setup, ticket
from tests.test_routing_sampling import _CODEX_BUILDS, _outside, _override, _ready_comment

HEAD = "a" * 40
ROUTED = replace(factory(), routing=FactoryRouting(budget="medium"))

# Mirrors production Routing shares screenshot:
# claude build 75% / review 40%, codex build 8% / review 60%,
# cursor build 17% / review OFF, gemini build OFF / review OFF.
CURSOR_REVIEW_OFF = _override(
    claude={"build": 75, "review": 40},
    codex={"build": 8, "review": 60},
    cursor={"build": 17},
)

REVIEW_POOL = (
    Candidate("codex", "gpt-6.2-sol", "high"),
    Candidate("claude", "claude-opus-5-5", "medium"),
    Candidate("cursor", "grok-4.7-xhigh", "high"),
    Candidate("gemini", "gemini-4-neon", "high"),
)
BUILD_POOL = (
    Candidate("claude", "claude-opus-5-5", "medium"),
    Candidate("codex", "gpt-6.2-astra", "high"),
    Candidate("cursor", "grok-4.7-xhigh", "high"),
    Candidate("gemini", "gemini-4-neon", "high"),
)


def _go(extra: str = "") -> str:
    return (
        "<!-- orch:v1 kind=go from=grok-bot role=orchestrator "
        f"state=building {extra}-->\nGo.\n"
    )


def _ready(builder: str, head: str = HEAD) -> str:
    return (
        f"<!-- orch:v1 kind=ready from={builder}-bot role=builder head={head} -->\n"
        "Ready.\n"
    )


def _retry_comment() -> str:
    return (
        "<!-- orch:v1 kind=retry from=grok-bot role=orchestrator -->\n"
        "Retry.\n"
    )


def _rig(tmp_path: Path, monkeypatch):
    now = [100.0]
    dispatcher, queue = setup(tmp_path, now)
    config = MachinesConfig(
        devices=tuple(
            Device(harness, 1, {harness: f"{harness}-bot"}, local=True)
            for harness in ("claude", "codex", "cursor", "gemini")
        ),
        orch_host="claude",
    )
    dispatcher.devices = SimpleNamespace(config=config, reconcile=lambda *_: None)
    dispatcher.trusted_logins = {
        "github": {
            **TRUSTED_LOGINS["github"],
            "cursor-login": frozenset({"cursor-bot"}),
            "gemini-login": frozenset({"gemini-bot"}),
        },
        "linear": dict(TRUSTED_LOGINS["linear"]),
    }
    roles = {
        "build": BUILD_POOL,
        "build:feature": BUILD_POOL,
        "review": REVIEW_POOL,
        "plan": BUILD_POOL,
        "plan:light": BUILD_POOL,
    }
    monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: RoutingConfig("medium", roles))
    return dispatcher, queue, now, RoutingConfig("medium", roles)


def _jobs(queue):
    with queue.connect() as connection:
        return [_job(row, connection) for row in connection.execute("SELECT * FROM jobs ORDER BY rowid")]


def _cancellations(queue):
    with queue.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT job_id, detail FROM job_events WHERE event = 'cancelled' ORDER BY id"
            )
        ]


def _enqueue_review(queue, *, recipient: str, builder: str = "claude", dedupe: str = "rev-1", **extra):
    route = {
        "builder": builder,
        "builder_model": "claude-opus-5-5" if builder == "claude" else "gpt-6.2-astra",
        "reviewer": recipient,
        "reviewer_model": "grok-4.7-xhigh" if recipient == "cursor" else "gpt-6.2-sol",
        "planner": builder,
        "plan_model": "claude-opus-5-5",
    }
    detail = {
        "round": "1/3",
        "brief": "brief-1",
        "routing": route,
        "reviewer_harness": recipient,
        "ticket_type": "feature",
        "plan_mode": "light",
        **extra,
    }
    return queue.enqueue(
        JobRequest(
            "owner/repo",
            "42",
            "review",
            recipient,
            "ready-1",
            60,
            generation=1,
            attempt=1,
            head=HEAD,
            detail=json.dumps(detail),
        ),
        dedupe_key=dedupe,
    )


def _save_settings(queue, config: RoutingConfig, value: dict, *, now: float = 100.0, expect=None) -> int:
    res = routing_settings.change(
        queue.path,
        config,
        request_id=f"req-{now}-{expect}",
        actor="max",
        approver="max",
        action="save",
        expect=expect,
        now=now,
        value=value,
    )
    assert (res.result, res.error) == ("applied", None)
    with queue.connect() as connection:
        version = routing_settings.live_routing(connection, config)[1].version
    assert version is not None
    return version


def test_reconcile_moves_placeable_cursor_review_off_disabled_harness(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    review = _enqueue_review(queue, recipient="cursor", builder="claude")
    _save_settings(queue, config, CURSOR_REVIEW_OFF, now=now[0])
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)

    dispatcher.reconcile_jobs()

    assert queue.claim("cursor") is None
    rows = _jobs(queue)
    assert [(r.id, r.state, r.request.recipient) for r in rows] == [
        (review.id, "cancelled", "cursor"),
        (rows[1].id, "queued", "codex"),
    ]
    assert _cancellations(queue) == [(review.id, "rerouted-disabled-harness")]
    replacement = queue.claim("codex")
    assert replacement is not None and replacement.request.action == "review"
    detail = json.loads(replacement.request.detail)
    assert detail["routing"]["reviewer"] == "codex"
    assert detail["reviewer_harness"] == "codex"


def test_reconcile_moves_failover_cursor_review_back_to_enabled_ancestor_even_when_busy(
    tmp_path: Path, monkeypatch
) -> None:
    """A review that previously failed over codex -> cursor must move back to
    codex once cursor review is turned off, even if codex's single slot is busy."""
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    first = _enqueue_review(queue, recipient="codex", builder="claude", dedupe="rev-orig")
    dispatcher.refused_harnesses = frozenset({"codex"})
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)
    dispatcher.reconcile_jobs()

    _, cursor_failover = _jobs(queue)
    assert cursor_failover.request.recipient == "cursor"
    assert json.loads(cursor_failover.request.detail)["failover_of"] == first.id

    # Now codex recovers (but is currently busy on another ticket) and cursor review is turned OFF.
    dispatcher.refused_harnesses = frozenset()
    busy = queue.enqueue(
        replace(first.request, ticket_id="99", recipient="codex"),
        dedupe_key="busy-codex",
    )
    assert queue.claim("codex", excluded_job_ids={first.id}).id == busy.id
    _save_settings(queue, config, CURSOR_REVIEW_OFF, now=now[0])

    dispatcher.reconcile_jobs()

    assert queue.claim("cursor") is None
    ticket_reviews = [r for r in _jobs(queue) if r.request.ticket_id == "42"]
    assert [(r.state, r.request.recipient) for r in ticket_reviews] == [
        ("cancelled", "codex"),
        ("cancelled", "cursor"),
        ("queued", "codex"),
    ]
    assert _cancellations(queue)[-1] == (cursor_failover.id, "rerouted-disabled-harness")


def test_process_retargets_unplaceable_failover_job_when_harness_toggled_off(
    tmp_path: Path, monkeypatch
) -> None:
    """_retarget_off_queued_jobs must NOT skip a failover job on a harness
    explicitly turned off in live routing settings, even when that harness is
    also unplaceable (e.g. signed out)."""
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    go = comment("go-1", _go(), author="grok-login", created_at=1)
    dispatcher.process(ticket(go, factory_config=ROUTED))
    build = queue.claim("claude")
    assert build is not None
    queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")

    ready = comment("ready-1", _ready("claude"), author="claude-login", created_at=2)
    t = ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED)
    dispatcher.process(t)
    # Fail over codex -> cursor because codex is temporarily refused.
    dispatcher.refused_harnesses = frozenset({"codex"})
    dispatcher._polled[("owner/repo", "42")] = t
    dispatcher.reconcile_jobs()
    failover = next(r for r in _jobs(queue) if r.request.action == "review" and r.state == "queued")
    assert failover.request.recipient == "cursor"
    assert "failover_of" in json.loads(failover.request.detail)

    # Now codex recovers, cursor is signed out (unplaceable), AND cursor review is turned OFF.
    dispatcher.refused_harnesses = frozenset()
    with queue.connect() as connection:
        account_doctor.hold(
            connection, "cursor-default", "cursor", "runtime", account_doctor.NOT_LOGGED_IN, now[0]
        )
    _save_settings(queue, config, CURSOR_REVIEW_OFF, now=now[0])

    dispatcher.process(t)

    assert queue.claim("cursor") is None
    updated = queue.claim("codex")
    assert updated is not None and updated.id == failover.id
    assert json.loads(updated.request.detail)["reviewer_harness"] == "codex"


def test_named_builder_go_does_not_bypass_review_off(tmp_path: Path) -> None:
    """Pinning only builder=claude in a go comment must NOT bypass review_off
    for the unpinned reviewer side."""
    dispatcher, queue = setup(tmp_path)
    config = central_routing()
    assert config is not None
    # Start with cursor enabled for review so the ticket picks/stores cursor reviewer.
    v1 = _save_settings(
        queue,
        config,
        _override(claude={"build": 100}, cursor={"review": 100}),
    )
    go = comment("go-1", _go("builder=claude "), author="grok-login")
    # Factory config defaults to cursor reviewer with grok-4.7-xhigh (cross-family with claude).
    cursor_cfg = replace(ROUTED, reviewer_harness="cursor", reviewer_model="grok-4.7-xhigh")
    dispatcher.process(ticket(go, factory_config=cursor_cfg))
    build = queue.claim("claude")
    assert build is not None
    assert json.loads(build.request.detail)["routing"]["reviewer"] == "cursor"
    queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")

    # Turn cursor review OFF in saved routing settings.
    _save_settings(queue, config, CURSOR_REVIEW_OFF, now=101.0, expect=v1)
    ready = comment("ready-1", _ready("claude"), author="claude-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=cursor_cfg)
    )

    assert queue.claim("cursor") is None
    review = queue.claim("codex")
    assert review is not None and review.request.action == "review"


def test_explicit_named_reviewer_go_still_honors_pin(tmp_path: Path) -> None:
    """Explicitly pinning reviewer=cursor in a go comment still overrides saved
    review_off settings for that ticket (#1833)."""
    dispatcher, queue = setup(tmp_path)
    config = central_routing()
    assert config is not None
    _save_settings(queue, config, CURSOR_REVIEW_OFF)
    go = comment("go-1", _go("builder=claude reviewer=cursor "), author="grok-login")
    cursor_cfg = replace(ROUTED, reviewer_harness="cursor", reviewer_model="grok-4.7-xhigh")
    dispatcher.process(ticket(go, factory_config=cursor_cfg))
    build = queue.claim("claude")
    assert build is not None
    queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")

    ready = comment("ready-1", _ready("claude"), author="claude-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=cursor_cfg)
    )

    assert queue.claim("codex") is None
    review = queue.claim("cursor")
    assert review is not None and review.request.action == "review"


def test_router_picks_with_no_guards_still_excludes_disabled_harnesses(tmp_path: Path) -> None:
    """_router_picks(..., guards=None) with a live routing override must still
    exclude review_off / build_off harnesses without fabricating a sample."""
    _, queue = setup(tmp_path)
    config = central_routing()
    assert config is not None
    _save_settings(
        queue,
        config,
        _override(claude={"build": 100}, codex={"review": 100}),
    )
    with queue.connect() as connection:
        snap = routing_settings.live_routing(connection, config)
    t = replace(
        ticket(factory_config=replace(ROUTED, reviewer_harness="cursor", reviewer_model="grok-4.7-xhigh")),
        routing_snapshot=snap,
    )
    picks = _router_picks(t, frozenset(), guards=None)
    assert picks is not None
    assert picks.builder.harness == "claude"
    assert picks.reviewer.harness == "codex"
    assert picks.sample is None


def test_manual_retry_replay_moves_failed_cursor_review_to_enabled_reviewer(tmp_path: Path) -> None:
    """Retrying a failed cursor review after cursor review is turned off must
    enqueue on the live enabled reviewer (codex) with resume cleared."""
    now = [100.0]
    dispatcher, queue = setup(tmp_path, now)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    config = central_routing()
    assert config is not None
    v1 = _save_settings(
        queue,
        config,
        _override(claude={"build": 100}, cursor={"review": 100}),
        now=now[0],
    )
    go = comment("go-1", _go(), author="grok-login", created_at=1)
    dispatcher.process(ticket(go, factory_config=ROUTED))
    build = queue.claim("claude")
    assert build is not None
    queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")

    ready = comment("ready-1", _ready("claude"), author="claude-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED)
    )
    review1 = queue.claim("cursor")
    assert review1 is not None and review1.request.action == "review"
    queue.finish(review1.id, owner="cursor", handoff_comment_id=None)
    # Exhaust attempt 2 too so the ticket goes stuck and accepts a retry comment.
    dispatcher.reconcile_jobs()
    review2 = queue.claim("cursor")
    assert review2 is not None
    queue.finish(review2.id, owner="cursor", handoff_comment_id=None)
    dispatcher.reconcile_jobs()

    # Turn cursor review OFF, then issue a retry comment.
    _save_settings(queue, config, CURSOR_REVIEW_OFF, now=now[0] + 1, expect=v1)
    retry = comment("retry-1", _retry_comment(), author="grok-login", created_at=10)
    dispatcher.process(
        ticket(go, ready, retry, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=ROUTED)
    )

    assert queue.claim("cursor") is None
    replayed = queue.claim("codex")
    assert replayed is not None and replayed.request.action == "review"
    detail = json.loads(replayed.request.detail)
    assert detail["reviewer_harness"] == "codex"
    assert detail.get("resume") is not True


def test_t6_auto_retry_enqueues_directly_on_enabled_reviewer_when_cursor_turned_off(
    tmp_path: Path, monkeypatch
) -> None:
    """When an in-flight attempt-1 cursor review fails after cursor review is
    turned off, T6 auto-retry must enqueue attempt 2 directly on codex so
    cursor-bot can never claim it."""
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    review = _enqueue_review(queue, recipient="cursor", builder="claude")
    running = queue.claim("cursor")
    assert running is not None and running.id == review.id

    # User turns cursor review OFF while the job is running, then the job fails.
    _save_settings(queue, config, CURSOR_REVIEW_OFF, now=now[0])
    queue.finish(running.id, owner="cursor", handoff_comment_id=None)
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)

    dispatcher.reconcile_jobs()

    assert queue.claim("cursor") is None
    retry = queue.claim("codex")
    assert retry is not None and retry.request.action == "review"
    assert retry.request.attempt == 2
    detail = json.loads(retry.request.detail)
    assert detail["retry_of"] == review.id
    assert "failover_of" not in detail
    assert detail["reviewer_harness"] == "codex"
    assert detail["routing"]["reviewer"] == "codex"


def test_t6_auto_retry_waits_for_routing_yml_when_it_cannot_load(
    tmp_path: Path, monkeypatch
) -> None:
    from lib.role_router import RoutingConfigError

    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    review = _enqueue_review(queue, recipient="cursor", builder="claude")
    running = queue.claim("cursor")
    assert running is not None and running.id == review.id
    _save_settings(queue, config, CURSOR_REVIEW_OFF, now=now[0])
    queue.finish(running.id, owner="cursor", handoff_comment_id=None)
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)

    def broken():
        raise RoutingConfigError("routing.yml: roles: [unclosed")

    monkeypatch.setattr("lib.dispatch.helpers.central_routing", broken)
    dispatcher.reconcile_jobs()

    assert queue.claim("cursor") is None
    assert [job.id for job in queue.unhandled_failures()] == [review.id]

    monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: config)
    dispatcher.reconcile_jobs()

    assert queue.claim("cursor") is None
    retry = queue.claim("codex")
    assert retry is not None and retry.request.attempt == 2


@pytest.mark.parametrize(
    ("settings", "reviewer"),
    [
        (_CODEX_BUILDS, None),
        (_override(codex={"build": 100}, claude={"review": 50}, gemini={"review": 50}), "gemini"),
    ],
)
def test_an_outside_builders_family_stays_off_its_review_after_its_builds_turn_off(
    tmp_path: Path, monkeypatch, settings: dict, reviewer: str | None
) -> None:
    dispatcher, queue, _, config = _rig(tmp_path, monkeypatch)
    outside = _outside(_ready_comment())
    dispatcher.process(outside)
    _save_settings(queue, config, settings)

    dispatcher.process(outside)

    assert queue.claim("claude") is None
    reviews = [job for job in _jobs(queue) if job.request.action == "review" and job.state == "queued"]
    if reviewer is None:
        assert reviews == []
        stuck = [job for job in _jobs(queue) if job.request.action == "stuck"]
        assert "no eligible cross-family reviewer for claude" in json.loads(stuck[0].request.detail)["detail"]
    else:
        assert [job.request.recipient for job in reviews] == [reviewer]


def test_an_outside_builders_family_stays_off_its_review_through_failover(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue, _, config = _rig(tmp_path, monkeypatch)
    outside = _outside(_ready_comment())
    dispatcher.process(outside)
    settings = _override(codex={"build": 100}, claude={"review": 50}, gemini={"review": 50})
    _save_settings(queue, config, settings)
    dispatcher.process(outside)
    with queue.connect() as connection:
        account_doctor.hold(connection, "gemini-default", "gemini", "runtime", account_doctor.NOT_LOGGED_IN, 100.0)
    _save_settings(queue, config, settings, expect=1)

    dispatcher.process(outside)
    dispatcher.reconcile_jobs()

    assert queue.claim("claude") is None


def test_an_outside_builders_review_keeps_a_cross_family_model_of_a_mixed_harness(
    tmp_path: Path, monkeypatch
) -> None:
    dispatcher, queue, _, config = _rig(tmp_path, monkeypatch)
    pool = (REVIEW_POOL[0], REVIEW_POOL[2], Candidate("cursor", "claude-opus-5-5", "medium"))
    roles = {**config.roles, "review": pool}
    config = RoutingConfig("medium", roles)
    monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: config)
    outside = _outside(_ready_comment())
    dispatcher.process(outside)
    _save_settings(queue, config, _override(codex={"build": 100}, cursor={"review": 100}))

    dispatcher.process(outside)

    review = queue.claim("cursor")
    assert review is not None and review.request.action == "review"
    assert json.loads(review.request.detail)["routing"]["reviewer_model"] == "grok-4.7-xhigh"


def test_a_replacement_builder_that_never_wrote_stays_out_of_the_writers(
    tmp_path: Path, monkeypatch
) -> None:
    dispatcher, queue, _, config = _rig(tmp_path, monkeypatch)
    outside = _outside(_ready_comment())
    dispatcher.process(outside)

    for i, (builder, reviewer) in enumerate((("codex", "gemini"), ("claude", "cursor"), ("claude", "codex"))):
        settings = _override(**{builder: {"build": 100}, reviewer: {"review": 100}})
        _save_settings(queue, config, settings, expect=i or None, now=101 + i)
        dispatcher.poll_once(FakeSource(outside, github=(outside,)))

    assert not [job for job in _jobs(queue) if job.request.action == "stuck"]
    review = queue.claim("codex")
    assert review is not None and review.request.action == "review"
    writers = json.loads(review.request.detail)["routing"]["writers"]
    assert [writer["harness"] for writer in writers] == ["claude"]


def _pool(*harnesses: str) -> list[dict]:
    return [
        {"harness": c.harness, "model": c.model, "effort": c.effort}
        for c in REVIEW_POOL
        if c.harness in harnesses
    ]


CURSOR_REMOVED = {"shares": CURSOR_REVIEW_OFF, "pools": {"review": _pool("codex", "claude", "gemini")}}
REMOVALS = pytest.mark.parametrize(
    "removal", [CURSOR_REMOVED, CURSOR_REVIEW_OFF], ids=["pool-and-shares", "shares-only"]
)
CURSOR_ZERO = _override(
    claude={"build": 75, "review": 40},
    codex={"build": 8, "review": 60},
    cursor={"build": 17, "review": 0},
)


def _ready_ticket(*extra, factory_config=ROUTED):
    go = comment("go-1", _go(), author="grok-login", created_at=1)
    ready = comment("ready-1", _ready("claude"), author="claude-login", created_at=2)
    return ticket(go, ready, *extra, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=factory_config)


def _live_reviews(queue):
    return [
        (job.state, job.request.recipient)
        for job in _jobs(queue)
        if job.request.action == "review" and job.state in ("queued", "running")
    ]


def _events(queue, event: str):
    with queue.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT job_id, detail FROM job_events WHERE event = ? ORDER BY id", (event,)
            )
        ]


@REMOVALS
def test_reconcile_moves_queued_cursor_review_off_removed_reviewer(
    tmp_path: Path, monkeypatch, removal: dict
) -> None:
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    v1 = _save_settings(queue, config, _override(claude={"build": 100}, cursor={"review": 100}), now=now[0])
    go = comment("go-1", _go(), author="grok-login", created_at=1)
    dispatcher.process(ticket(go, factory_config=ROUTED))
    build = queue.claim("claude")
    assert build is not None
    queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")
    t = _ready_ticket()
    dispatcher.process(t)
    [review] = [job for job in _jobs(queue) if job.request.action == "review"]
    assert (review.state, review.request.recipient) == ("queued", "cursor")

    _save_settings(queue, config, removal, now=now[0] + 1, expect=v1)
    dispatcher.reconcile_jobs()

    assert queue.claim("cursor") is None
    assert _live_reviews(queue) == [("queued", "codex")]
    assert _cancellations(queue) == [(review.id, "rerouted-disabled-harness")]

    dispatcher.process(t)

    assert queue.claim("cursor") is None
    assert _live_reviews(queue) == [("queued", "codex")]
    assert len([job for job in _jobs(queue) if job.request.action == "review"]) == 2


@REMOVALS
def test_t6_auto_retry_skips_reviewer_removed_while_running(
    tmp_path: Path, monkeypatch, removal: dict
) -> None:
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    review = _enqueue_review(queue, recipient="cursor", builder="claude")
    running = queue.claim("cursor")
    assert running is not None and running.id == review.id
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)

    _save_settings(queue, config, removal, now=now[0])
    dispatcher.reconcile_jobs()

    [still] = _jobs(queue)
    assert (still.state, still.request.recipient, still.finished_at) == ("running", "cursor", None)

    queue.finish(running.id, owner="cursor", handoff_comment_id=None)
    dispatcher.reconcile_jobs()

    assert queue.claim("cursor") is None
    retry = queue.claim("codex")
    assert retry is not None and retry.request.action == "review"
    assert (retry.request.attempt, retry.request.head) == (2, HEAD)
    assert retry.dedupe_key == f"t6-retry:{review.id}:g2"
    detail = json.loads(retry.request.detail)
    assert detail["retry_of"] == review.id
    assert "failover_of" not in detail and "resume" not in detail
    assert detail["routing"]["reviewer"] == "codex"


def test_zero_share_reviewer_kept_for_fallback(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    _save_settings(queue, config, CURSOR_ZERO, now=now[0])
    with queue.connect() as connection:
        snap = routing_settings.live_routing(connection, config)
    picks = _router_picks(replace(ticket(factory_config=ROUTED), routing_snapshot=snap), frozenset(), guards=None)
    assert picks is not None and picks.reviewer.harness != "cursor"

    queued = _enqueue_review(queue, recipient="cursor", builder="claude")
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)
    dispatcher.reconcile_jobs()
    assert queue.claim("cursor").id == queued.id

    codex = _enqueue_review(queue, recipient="codex", builder="claude", dedupe="rev-2")
    dispatcher.refused_harnesses = frozenset({"codex"})
    dispatcher.reconcile_jobs()
    successor = queue.claim("cursor")
    assert successor is not None
    assert json.loads(successor.request.detail)["failover_of"] == codex.id


GEMINI_REVIEWS = {
    "shares": _override(
        claude={"build": 75, "review": 20},
        codex={"build": 8, "review": 60},
        cursor={"build": 17},
        gemini={"review": 20},
    ),
    "pools": {"review": _pool("codex", "claude", "gemini")},
}


@pytest.mark.parametrize(
    ("control", "settings", "expected"),
    [
        ("named-pin", CURSOR_REMOVED, "cursor"),
        ("project-override", CURSOR_REMOVED, "gemini"),
        ("prior-writer", GEMINI_REVIEWS, "gemini"),
        ("cross-family", CURSOR_REMOVED, "claude"),
    ],
)
def test_removed_reviewer_controls(
    tmp_path: Path, monkeypatch, control: str, settings: dict, expected: str
) -> None:
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    factory_config = ROUTED
    go_fields = ""
    extra: dict = {}
    builder = "claude"
    if control == "named-pin":
        go_fields = "builder=claude reviewer=cursor "
    elif control == "project-override":
        factory_config = replace(
            ROUTED,
            routing=FactoryRouting(budget="medium", slots={"review": (("gemini", "gemini-4-neon", "high"),)}),
        )
    elif control == "prior-writer":
        extra = {"writers": [{"harness": "codex", "model": "gpt-6.2-astra"}]}
    else:
        builder = "codex"
    review = _enqueue_review(queue, recipient="cursor", builder=builder)
    if extra:
        detail = json.loads(review.request.detail)
        detail["routing"].update(extra)
        with queue.connect() as connection:
            connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps(detail), review.id))
            connection.commit()
    _save_settings(queue, config, settings, now=now[0])
    go = comment("go-1", _go(go_fields), author="grok-login", created_at=1)
    dispatcher._polled[("owner/repo", "42")] = ticket(go, factory_config=factory_config)

    dispatcher.reconcile_jobs()

    assert _live_reviews(queue) == [("queued", expected)]
    if expected != "cursor":
        assert queue.claim("cursor") is None


def test_removed_reviewer_with_no_independent_reviewer_never_reaches_it(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    review = _enqueue_review(queue, recipient="cursor", builder="claude")
    _save_settings(queue, config, CURSOR_REMOVED, now=now[0])
    dispatcher.refused_harnesses = frozenset({"codex"})
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)

    dispatcher.reconcile_jobs()
    dispatcher.reconcile_jobs()

    assert queue.claim("cursor") is None
    assert _live_reviews(queue) == []
    assert _cancellations(queue) == [(review.id, "no-eligible-reviewer")]
    with queue.connect() as connection:
        state = connection.execute(
            "SELECT stuck, stuck_reason FROM ticket_state WHERE ticket_id = '42'"
        ).fetchone()
    assert tuple(state) == (1, "no-eligible-reviewer")
    assert [(job.request.action, job.request.recipient) for job in _jobs(queue)] == [
        ("review", "cursor"),
        ("stuck", "grok"),
    ]


def test_t6_retry_with_no_independent_reviewer_waits_for_one(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    review = _enqueue_review(queue, recipient="cursor", builder="claude")
    running = queue.claim("cursor")
    assert running is not None
    _save_settings(queue, config, CURSOR_REMOVED, now=now[0])
    queue.finish(running.id, owner="cursor", handoff_comment_id=None)
    dispatcher.refused_harnesses = frozenset({"codex"})
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)

    dispatcher.reconcile_jobs()
    dispatcher.reconcile_jobs()

    assert queue.claim("cursor") is None
    assert _live_reviews(queue) == []
    assert [job.id for job in queue.unhandled_failures()] == [review.id]
    assert len(_events(queue, "retry-no-eligible-reviewer")) == 1

    dispatcher.refused_harnesses = frozenset()
    dispatcher.reconcile_jobs()
    dispatcher.reconcile_jobs()

    assert queue.claim("cursor") is None
    retry = queue.claim("codex")
    assert retry is not None and retry.request.attempt == 2
    assert retry.dedupe_key == f"t6-retry:{review.id}:g2"
    assert list(queue.unhandled_failures()) == []


def test_removed_reviewer_reroute_loses_competing_claim(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    review = _enqueue_review(queue, recipient="cursor", builder="claude")
    _save_settings(queue, config, CURSOR_REMOVED, now=now[0])
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)
    live_routing = routing_settings.live_routing
    claimed = []

    def racing(connection, central):
        if not claimed and sys._getframe(1).f_code.co_name == "_failover_exhausted":
            claimed.append(queue.claim("cursor"))
        return live_routing(connection, central)

    monkeypatch.setattr(routing_settings, "live_routing", racing)
    dispatcher.reconcile_jobs()

    assert claimed[0] is not None and claimed[0].id == review.id
    assert [(job.state, job.request.recipient) for job in _jobs(queue)] == [("running", "cursor")]
    assert _cancellations(queue) == []


def test_removed_reviewer_live_policy_recheck_under_transaction(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    review = _enqueue_review(queue, recipient="cursor", builder="claude")
    v1 = _save_settings(queue, config, CURSOR_REMOVED, now=now[0])
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)
    live_routing = routing_settings.live_routing
    calls = []

    def restored_before_lock(connection, central):
        if sys._getframe(1).f_code.co_name != "_failover_exhausted":
            return live_routing(connection, central)
        calls.append(connection.in_transaction)
        live = live_routing(connection, central)
        if len(calls) == 1:
            restored = {"shares": CURSOR_ZERO, "pools": {"review": _pool("codex", "claude", "cursor", "gemini")}}
            _save_settings(queue, config, restored, now=now[0] + 1, expect=v1)
        return live

    monkeypatch.setattr(routing_settings, "live_routing", restored_before_lock)
    dispatcher.reconcile_jobs()

    assert calls == [False, True]
    assert [(job.state, job.request.recipient) for job in _jobs(queue)] == [("queued", "cursor")]
    assert queue.claim("cursor").id == review.id


def test_removed_reviewer_reconcile_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    review = _enqueue_review(
        queue, recipient="cursor", builder="claude", source="qa-evidence", qa_evidence={"report": "r-1"}
    )
    _save_settings(queue, config, CURSOR_REMOVED, now=now[0])
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)

    dispatcher.reconcile_jobs()
    dispatcher.reconcile_jobs()

    successors = [job for job in _jobs(queue) if job.id != review.id]
    assert [(job.state, job.request.recipient, job.dedupe_key) for job in successors] == [
        ("queued", "codex", f"failover:{review.id}")
    ]
    [successor] = successors
    detail = json.loads(successor.request.detail)
    assert (detail["round"], detail["brief"], detail["source"], detail["qa_evidence"]) == (
        "1/3", "brief-1", "qa-evidence", {"report": "r-1"}
    )
    assert (successor.request.head, successor.request.attempt) == (HEAD, 1)


def test_removed_reviewer_retry_still_waits_for_open_fix(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    review = _enqueue_review(queue, recipient="cursor", builder="claude")
    running = queue.claim("cursor")
    assert running is not None
    queue.enqueue(
        replace(review.request, action="fix", recipient="claude", detail=json.dumps({"routing": {}})),
        dedupe_key="fix-1",
    )
    _save_settings(queue, config, CURSOR_REMOVED, now=now[0])
    queue.finish(running.id, owner="cursor", handoff_comment_id=None)
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)

    dispatcher.reconcile_jobs()

    assert len(_events(queue, "retry-deferred")) == 1
    assert [job.id for job in queue.unhandled_failures()] == [review.id]
    assert _live_reviews(queue) == []


def test_queued_build_reroutes_off_builder_removed_from_build_pool(tmp_path: Path, monkeypatch) -> None:
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    review = _enqueue_review(queue, recipient="cursor", builder="claude")
    build = queue.enqueue(
        replace(review.request, action="build", recipient="cursor", head=None),
        dedupe_key="build-1",
    )
    queue.cancel(review.id, "test")
    pool = [
        {"harness": c.harness, "model": c.model, "effort": c.effort}
        for c in BUILD_POOL
        if c.harness != "cursor"
    ]
    shares = _override(claude={"build": 90, "review": 40}, codex={"build": 10, "review": 60})
    _save_settings(queue, config, {"shares": shares, "pools": {"build": pool}}, now=now[0])
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)

    dispatcher.reconcile_jobs()

    assert queue.claim("cursor") is None
    assert (build.id, "rerouted-disabled-harness") in _cancellations(queue)


CODEX_THEN_CURSOR = {
    "shares": _override(
        claude={"build": 100, "review": 0},
        codex={"review": 60},
        gemini={"review": 40},
        cursor={"review": 0},
    ),
    "pools": {"review": _pool("codex", "claude", "gemini") + _pool("cursor")},
}
CODEX_SHARE_REMOVED = {
    "shares": _override(claude={"build": 100, "review": 0}, gemini={"review": 100}, cursor={"review": 0}),
    "pools": {"review": _pool("claude", "gemini") + _pool("cursor")},
}


def _queued_codex_review(tmp_path: Path, monkeypatch):
    dispatcher, queue, now, config = _rig(tmp_path, monkeypatch)
    v1 = _save_settings(queue, config, CODEX_THEN_CURSOR, now=now[0])
    headroom(queue, "gemini", 0.99, now[0])
    dispatcher.process(ticket(comment("go-1", _go(), author="grok-login", created_at=1), factory_config=ROUTED))
    build = queue.claim("claude")
    assert build is not None
    queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")
    t = _ready_ticket()
    dispatcher.process(t)
    [review] = [job for job in _jobs(queue) if job.request.action == "review"]
    assert (review.state, review.request.recipient) == ("queued", "codex")
    return dispatcher, queue, now, config, t, review, v1


def _hold_codex(queue, config, now, history: str, v1: int) -> None:
    if history == "quota":
        lane_limited(queue, "codex", now[0])
    elif history == "share-removed":
        _save_settings(queue, config, CODEX_SHARE_REMOVED, now=now[0] + 1, expect=v1)


def _snapshot(queue):
    with queue.connect() as connection:
        return [
            [tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in ("jobs", "job_events")
        ]


@pytest.mark.parametrize(
    ("history", "reason"),
    [("quota", "quota-or-account-limit"), ("share-removed", "routing-exclusion"), ("healthy", None)],
)
def test_in_place_review_move_records_why_codex_left(
    tmp_path: Path, monkeypatch, history: str, reason: str | None
) -> None:
    dispatcher, queue, now, config, t, review, v1 = _queued_codex_review(tmp_path, monkeypatch)
    _hold_codex(queue, config, now, history, v1)
    moved_at = queue.now()

    dispatcher.process(t)

    [after] = [job for job in _jobs(queue) if job.request.action == "review"]
    assert _cancellations(queue) == []
    reroutes = _events(queue, "rerouted")
    now[0] += 600
    for harness in ("gemini", "codex"):
        headroom(queue, harness, 0.10, now[0])
    [traced] = [item for item in trace.attempts(queue.path, "owner/repo", "42") if item.job_id == review.id]
    if reason is None:
        assert (after.id, after.state, after.request.recipient) == (review.id, "queued", "codex")
        assert reroutes == []
        assert traced.queue.moves == ()
        return
    assert (after.id, after.state, after.request.recipient) == (review.id, "queued", "cursor")
    assert reroutes == [(review.id, f"retargeted queued review from codex to cursor reason={reason}")]
    assert traced.queue.moves == (trace.Move(moved_at, "codex", "cursor", reason),)


def _count_retarget_guard_reads(dispatcher, monkeypatch) -> list[str]:
    reads: list[str] = []
    guards = dispatcher._guards

    def counted(ticket):
        reader = guards(ticket)
        if reader is None or sys._getframe(1).f_code.co_name != "_retarget_off_queued_jobs":
            return reader

        def read(harness):
            reads.append(harness)
            return reader(harness)

        return read

    monkeypatch.setattr(dispatcher, "_guards", counted)
    return reads


@pytest.mark.parametrize("history", ["quota", "share-removed"])
def test_in_place_move_parity_controls(tmp_path: Path, monkeypatch, history: str) -> None:
    dispatcher, queue, now, config, t, review, v1 = _queued_codex_review(tmp_path, monkeypatch)
    _hold_codex(queue, config, now, history, v1)
    reads = _count_retarget_guard_reads(dispatcher, monkeypatch)
    dispatcher.process(t)
    assert _live_reviews(queue) == [("queued", "cursor")]
    assert ("codex" in reads) == (history == "quota")
    moved = _snapshot(queue)
    reads.clear()

    for _ in range(3):
        dispatcher.process(t)

    assert _snapshot(queue) == moved
    assert reads == []


@pytest.mark.parametrize("history", ["quota", "share-removed"])
def test_in_place_move_loses_a_competing_claim(tmp_path: Path, monkeypatch, history: str) -> None:
    dispatcher, queue, now, config, t, review, v1 = _queued_codex_review(tmp_path, monkeypatch)
    _hold_codex(queue, config, now, history, v1)
    placement = dispatcher._placement_config
    claimed = []

    def racing():
        if not claimed and sys._getframe(1).f_code.co_name == "_retarget_off_queued_jobs":
            claimed.append(queue.claim("codex"))
        return placement()

    monkeypatch.setattr(dispatcher, "_placement_config", racing)
    dispatcher.process(t)

    assert claimed[0] is not None and claimed[0].id == review.id
    assert _live_reviews(queue) == [("running", "codex")]
    assert _events(queue, "rerouted") == []
    [traced] = [item for item in trace.attempts(queue.path, "owner/repo", "42") if item.job_id == review.id]
    assert traced.queue.moves == ()


@pytest.mark.parametrize("history", ["quota", "share-removed"])
def test_in_place_move_without_diagnostics(tmp_path: Path, monkeypatch, history: str) -> None:
    dispatcher, queue, now, config, t, review, v1 = _queued_codex_review(tmp_path, monkeypatch)
    _hold_codex(queue, config, now, history, v1)
    dispatcher.devices.config = None
    assert dispatcher._guards(t) is None

    dispatcher.process(t)

    [after] = [job for job in _jobs(queue) if job.request.action == "review"]
    assert (after.id, after.state) == (review.id, "queued")
    if history == "quota":
        assert after.request.recipient == "codex"
        assert _events(queue, "rerouted") == []
    else:
        assert after.request.recipient != "codex"
        assert _events(queue, "rerouted") == [
            (review.id, f"retargeted queued review from codex to {after.request.recipient} reason=routing-exclusion")
        ]


@pytest.mark.parametrize("checked_first", [True, False])
def test_an_eligible_check_does_not_follow_an_in_place_move(
    tmp_path: Path, monkeypatch, checked_first: bool
) -> None:
    dispatcher, queue, now, config, t, review, v1 = _queued_codex_review(tmp_path, monkeypatch)
    if checked_first:
        dispatcher.reconcile_jobs()
        assert review.id in dispatcher._eligible_at
    lane_limited(queue, "codex", now[0])
    dispatcher.process(t)
    assert _live_reviews(queue) == [("queued", "cursor")]
    lane_limited(queue, "cursor", now[0])
    dispatcher.reconcile_jobs()

    [after] = [job for job in _jobs(queue) if job.request.action == "review"]
    assert (after.id, after.request.recipient) == (review.id, "cursor")
    assert "eligible source=available" not in [detail for _, detail in _events(queue, "queue-decision")]
    [traced] = [item for item in trace.attempts(queue.path, "owner/repo", "42") if item.job_id == review.id]
    assert (traced.queue.source_check, traced.queue.eligible_at) == ("none-observed", None)
    assert [(move.moved_from, move.moved_to) for move in traced.queue.moves] == [("codex", "cursor")]
    assert review.id not in dispatcher._eligible_at
