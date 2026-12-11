from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from lib import account_doctor, routing_settings
from lib.dispatch.helpers import _router_picks
from lib.factory_md import FactoryRouting
from lib.machines_yml import Device, MachinesConfig
from lib.queue import JobRequest, _job
from lib.role_router import Candidate, RoutingConfig, central_routing
from tests.test_dispatcher import CIResult, TRUSTED_LOGINS, comment, factory, setup, ticket
from tests.test_routing_sampling import _override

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


def _aut0_slots_factory():
    """Mirrors aut0-code/aut0 factory.md after AUT-2598 pinned build/review slots."""
    return replace(
        factory(),
        builder_harness="codex",
        reviewer_harness="cursor",
        reviewer_model="grok-4.7-xhigh",
        routing=FactoryRouting(
            budget="medium",
            slots={
                "build": (
                    ("codex", "gpt-6.2-sol", "high"),
                    ("cursor", "grok-4.7-xhigh", "high"),
                ),
                "review": (
                    ("cursor", "grok-4.7-xhigh", "high"),
                    ("codex", "gpt-6.2-sol", "high"),
                ),
            },
        ),
    )


def test_live_routing_overrules_factory_md_slots_on_review_retry(tmp_path: Path) -> None:
    """AUT-2449 regression: repo factory.md routing.slots pinning Cursor for
    review must not bypass Mission Control live routing (Cursor OFF, Gemini ON)."""
    now = [100.0]
    dispatcher, queue = setup(tmp_path, now)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    dispatcher.trusted_logins["github"]["gemini-login"] = frozenset({"gemini-bot"})
    config = central_routing()
    assert config is not None
    # Start with codex building and cursor reviewing so a failed cursor review exists.
    v1 = _save_settings(
        queue,
        config,
        _override(codex={"build": 100}, cursor={"review": 100}),
        now=now[0],
    )
    repo_cfg = _aut0_slots_factory()
    go = comment("go-1", _go(), author="grok-login", created_at=1)
    dispatcher.process(ticket(go, factory_config=repo_cfg))
    build = queue.claim("codex")
    assert build is not None
    queue.finish(build.id, owner="codex", handoff_comment_id="ready-1")

    ready = comment("ready-1", _ready("codex"), author="codex-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=repo_cfg)
    )
    for _ in range(2):
        rev = queue.claim("cursor")
        assert rev is not None and rev.request.action == "review"
        queue.finish(rev.id, owner="cursor", handoff_comment_id=None)
        dispatcher.reconcile_jobs()

    # Live routing turns Cursor review OFF and enables Codex 95 / Gemini 5.
    _save_settings(
        queue,
        config,
        _override(claude={"build": 100}, codex={"review": 95}, gemini={"review": 5}),
        now=now[0] + 1,
        expect=v1,
    )
    retry = comment("retry-1", _retry_comment(), author="grok-login", created_at=10)
    dispatcher.process(
        ticket(go, ready, retry, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=repo_cfg)
    )

    assert queue.claim("cursor") is None
    replayed = queue.claim("gemini")
    assert replayed is not None and replayed.request.action == "review"
    detail = json.loads(replayed.request.detail)
    assert detail["reviewer_harness"] == "gemini"
    assert detail["routing"]["reviewer"] == "gemini"


def test_manual_retry_replay_moves_failed_fix_off_disabled_builder_and_advances_head(
    tmp_path: Path,
) -> None:
    """AUT-2590 regression: retrying a failed fix job after live routing turns
    Codex build OFF (even with factory.md pinning build to Codex/Cursor) must
    replay on the enabled builder, advance head to current_head, refresh
    routing, clear resume, and preserve the fix instruction."""
    now = [100.0]
    dispatcher, queue = setup(tmp_path, now)
    dispatcher.trusted_logins["github"]["cursor-login"] = frozenset({"cursor-bot"})
    config = central_routing()
    assert config is not None
    v1 = _save_settings(
        queue,
        config,
        _override(codex={"build": 100}, claude={"review": 100}),
        now=now[0],
    )
    repo_cfg = _aut0_slots_factory()
    go = comment("go-1", _go(), author="grok-login", created_at=1)
    dispatcher.process(ticket(go, factory_config=repo_cfg))
    build = queue.claim("codex")
    assert build is not None
    queue.finish(build.id, owner="codex", handoff_comment_id="ready-1")

    ready = comment("ready-1", _ready("codex", HEAD), author="codex-login", created_at=2)
    dispatcher.process(
        ticket(go, ready, head=HEAD, ci={HEAD: CIResult("failure", log="dep audit red")}, factory_config=repo_cfg)
    )
    for _ in range(2):
        fix = queue.claim("codex")
        assert fix is not None and fix.request.action == "fix"
        queue.finish(fix.id, owner="codex", handoff_comment_id=None)
        dispatcher.reconcile_jobs()

    # Live routing turns Codex build OFF and Cursor review OFF (Claude builds, Gemini reviews),
    # and PR head moves forward.
    _save_settings(
        queue,
        config,
        _override(claude={"build": 100}, gemini={"review": 100}),
        now=now[0] + 1,
        expect=v1,
    )
    new_head = "b" * 40
    retry = comment("retry-1", _retry_comment(), author="grok-login", created_at=10)
    dispatcher.process(
        ticket(
            go,
            ready,
            retry,
            head=new_head,
            ci={new_head: CIResult("success")},
            factory_config=repo_cfg,
        )
    )

    assert queue.claim("codex") is None
    replayed = queue.claim("claude")
    assert replayed is not None and replayed.request.action == "fix"
    assert replayed.request.head == new_head
    detail = json.loads(replayed.request.detail)
    assert detail["head"] == new_head
    assert detail["routing"]["builder"] == "claude"
    assert detail["reviewer_harness"] == "gemini"
    assert detail.get("resume") is not True
    assert "dep audit red" in detail.get("instruction", "")
