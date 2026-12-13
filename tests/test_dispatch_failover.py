import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from lib import account_doctor, lane_limit
from lib.factory_md import FactoryRouting
from lib.machines_yml import Device, MachinesConfig
from lib.queue import JobRequest, _job
from lib.role_router import Candidate, RoutingConfig, family_for
from tests.test_dispatcher import (
    CIResult,
    FakeReviewActions,
    TRUSTED_LOGINS,
    comment,
    factory,
    handled_outcome,
    setup,
    ticket,
)


ROUTED = replace(factory(), routing=FactoryRouting(budget="medium"))
CANDIDATES = (
    Candidate("claude", "claude-opus", "high"),
    Candidate("gemini", "gemini-pro", "medium"),
    Candidate("cursor", "grok-4", "high"),
)
HEAD = "a" * 40
REVIEW_POOL = (
    Candidate("codex", "gpt-6.2-sol", "high"),
    Candidate("claude", "claude-opus-5-5", "medium"),
    Candidate("gemini", "gemini-4-neon", "high"),
    Candidate("cursor", "grok-4.7-xhigh", "high"),
)
FEATURE_POOL = (
    Candidate("claude", "claude-opus-5-5", "medium"),
    Candidate("codex", "gpt-6.2-astra", "high"),
    Candidate("gemini", "gemini-4-neon", "high"),
)


@pytest.fixture
def review_actions(request):
    make = getattr(request, "param", None)
    return None if make is None else make()


@pytest.fixture
def rig(tmp_path, monkeypatch, review_actions):
    now = [100.0]
    dispatcher, queue = setup(tmp_path, now, review_actions=review_actions)
    config = MachinesConfig(
        devices=tuple(
            Device(harness, 1, {harness: f"{harness}-bot"}, local=True)
            for harness in ("claude", "gemini", "cursor", "codex")
        ),
        orch_host="claude",
    )
    dispatcher.devices = SimpleNamespace(config=config, reconcile=lambda *_: None)
    roles = {slot: CANDIDATES for slot in ("build", "build:feature", "review", "plan", "plan:light")}
    monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: RoutingConfig("medium", roles))
    return dispatcher, queue, now, roles


def enqueue(queue, action="build", *, recipient="claude", dedupe="first", **extra):
    route = {
        "builder": "codex" if action == "review" else recipient,
        "reviewer": recipient if action == "review" else "codex",
        "builder_model": "gpt-5" if action == "review" else "claude-opus",
        "reviewer_model": "claude-opus" if action == "review" else "gpt-5",
        "planner": recipient,
        "plan_model": "claude-opus",
    }
    detail = {
        "round": "2/3", "brief": "brief-1", "brief_text": "large brief " * 500,
        "proof": [{"id": "ac-1"}], "rebase": {"retarget": True},
        "routing": route, "ticket_type": "feature", "plan_mode": "light",
        **extra,
    }
    return queue.enqueue(JobRequest(
        "owner/repo", "42", action, recipient, "comment-1", 60,
        generation=7, attempt=1, head="a" * 40, detail=json.dumps(detail),
    ), dedupe_key=dedupe)


def jobs(queue):
    with queue.connect() as connection:
        return [_job(row, connection) for row in connection.execute(
            "SELECT * FROM jobs ORDER BY rowid"
        )]


def cancellations(queue):
    with queue.connect() as connection:
        return [tuple(row) for row in connection.execute(
            "SELECT job_id, detail FROM job_events WHERE event = 'cancelled' ORDER BY id"
        )]


def trust(dispatcher, login, bot):
    github = dict(TRUSTED_LOGINS["github"])
    github[login] = {bot}
    dispatcher.trusted_logins = {
        "github": github,
        "linear": dict(TRUSTED_LOGINS["linear"]),
    }


def _routing(job):
    return json.loads(job.request.detail)["routing"]


def exhaust(dispatcher, queue, source, reason, now):
    harness = source.request.recipient
    if reason == "refusal":
        dispatcher.refused_harnesses = frozenset({harness})
        return
    with queue.connect() as connection:
        account = f"{harness}-default"
        if reason == "lane":
            lane_limit.record(
                connection, job_id=source.id, harness=harness, bot=f"{harness}-bot",
                account=account, limit=lane_limit.UsageLimit(int(now + 120)), now=now,
            )
        else:
            account_doctor.hold(
                connection, account, harness, "runtime", account_doctor.NOT_LOGGED_IN, now,
            )


@pytest.mark.parametrize("action", ["plan", "build", "fix", "review"])
@pytest.mark.parametrize("reason", ["refusal", "lane", "account"])
def test_reconcile_swaps_exhausted_and_preserves_request(rig, action, reason):
    dispatcher, queue, now, _ = rig
    original = enqueue(queue, action)
    exhaust(dispatcher, queue, original, reason, now[0])
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)
    dispatcher.reconcile_jobs()

    cancelled, replacement = jobs(queue)
    assert cancelled.id == original.id and cancelled.state == "cancelled"
    assert cancellations(queue) == [(original.id, "rerouted-exhausted-harness")]
    assert replacement.state == "queued"
    assert replacement.dedupe_key == f"failover:{original.id}"
    assert replacement.request == replace(
        original.request, recipient="gemini", detail=replacement.request.detail,
    )
    before, after = map(json.loads, (original.request.detail, replacement.request.detail))
    assert after.pop("failover_of") == original.id
    route = after.pop("routing")
    previous = before.pop("routing")
    side = "reviewer" if action == "review" else "builder"
    assert route[side] == "gemini"
    assert route[f"{side}_model"] == "gemini-pro"
    assert route[f"{side}_effort"] == "medium"
    opposing = "builder" if side == "reviewer" else "reviewer"
    assert (route[opposing], route[f"{opposing}_model"]) == (
        previous[opposing], previous[f"{opposing}_model"],
    )
    if action == "plan":
        assert (route["planner"], route["plan_model"], route["plan_effort"]) == (
            "gemini", "gemini-pro", "medium",
        )
    if action == "review":
        assert after.pop("reviewer_harness") == "gemini"
    assert before == after


@pytest.mark.parametrize("already_running", [True, False])
def test_reconcile_claim_wins_before_swap(rig, monkeypatch, already_running):
    dispatcher, queue, now, _ = rig
    original = enqueue(queue)
    exhaust(dispatcher, queue, original, "refusal", now[0])
    if already_running:
        assert queue.claim("claude").id == original.id
    else:
        outstanding = queue.outstanding

        def claim_during_read():
            snapshot = outstanding()
            assert queue.claim("claude").id == original.id
            return snapshot

        monkeypatch.setattr(queue, "outstanding", claim_during_read)
    dispatcher.reconcile_jobs()
    assert [(row.id, row.state) for row in jobs(queue)] == [(original.id, "running")]
    assert cancellations(queue) == []


def test_reconcile_swap_rolls_back_on_insert_failure(rig, monkeypatch):
    dispatcher, queue, now, _ = rig
    original = enqueue(queue)
    exhaust(dispatcher, queue, original, "refusal", now[0])

    def fail(*args, **kwargs):
        raise RuntimeError("insert failed")

    with monkeypatch.context() as patch:
        patch.setattr(queue, "enqueue_in_transaction", fail)
        with pytest.raises(RuntimeError, match="insert failed"):
            dispatcher.reconcile_jobs()
    assert [(row.id, row.state) for row in jobs(queue)] == [(original.id, "queued")]
    assert cancellations(queue) == []
    dispatcher.reconcile_jobs()
    assert len(jobs(queue)) == 2
    assert cancellations(queue) == [(original.id, "rerouted-exhausted-harness")]


def test_reconcile_second_hop_does_not_revisit_ancestor(rig, monkeypatch):
    dispatcher, queue, now, _ = rig
    original = enqueue(queue)
    exhaust(dispatcher, queue, original, "refusal", now[0])
    dispatcher.reconcile_jobs()
    _, second = jobs(queue)
    dispatcher.reconcile_jobs()
    assert len(jobs(queue)) == 2

    exhaust(dispatcher, queue, second, "refusal", now[0])
    dispatcher.process(ticket(factory_config=ROUTED))
    assert jobs(queue)[1].request.recipient == "gemini"
    dispatcher.reconcile_jobs()
    _, _, third = jobs(queue)
    assert third.request.recipient == "cursor"
    assert json.loads(third.request.detail)["failover_of"] == second.id

    exhaust(dispatcher, queue, third, "refusal", now[0])
    outstanding = queue.outstanding
    monkeypatch.setattr(queue, "outstanding", lambda: (original, second, *outstanding()))
    for _ in range(2):
        dispatcher.process(ticket(factory_config=ROUTED))
        dispatcher.reconcile_jobs()
    assert [(row.request.recipient, row.state) for row in jobs(queue)] == [
        ("claude", "cancelled"), ("gemini", "cancelled"), ("cursor", "queued"),
    ]
    assert cancellations(queue) == [
        (original.id, "rerouted-exhausted-harness"),
        (second.id, "rerouted-exhausted-harness"),
    ]


@pytest.mark.parametrize("reason", ["lane", "account", "refusal", "busy"])
def test_no_candidate_keeps_existing_queue_clock(rig, reason):
    dispatcher, queue, now, roles = rig
    original = enqueue(queue)
    if reason == "busy":
        running = queue.enqueue(replace(original.request, ticket_id="41"), dedupe_key="busy")
        assert queue.claim("claude", excluded_job_ids={original.id}).id == running.id
    else:
        roles["build:feature"] = (CANDIDATES[0],)
        exhaust(dispatcher, queue, original, reason, now[0])
    now[0] += 60
    if reason == "busy":
        queue.heartbeat(running.id, owner="claude")
    dispatcher.reconcile_jobs()
    source = jobs(queue)[0]
    assert source.state == ("failed" if reason == "refusal" else "queued")
    assert cancellations(queue) == []
    if reason in ("lane", "account"):
        assert source.last_activity_at == now[0]
        if reason == "account":
            now[0] += 30
            ok = account_doctor.SignIn("claude-default", "claude", "ok", None, None, None, now[0], "")
            with queue.connect() as connection:
                account_doctor.write(connection, [ok], dispatcher.devices.config, None, now[0])
        else:
            now[0] += 119
        dispatcher.reconcile_jobs()
        assert jobs(queue)[0].state == "queued"
        now[0] = 220 if reason == "account" else 280
        dispatcher.reconcile_jobs()
        assert jobs(queue)[0].state == "failed"


@pytest.mark.parametrize("case", ["legacy", "bad-detail", "unsupported", "stored"])
def test_unrouted_loaded_factory_does_not_swap(rig, case):
    dispatcher, queue, now, _ = rig
    original = enqueue(
        queue, "update-from-main" if case == "unsupported" else "build",
        **({"routing": {}} if case == "bad-detail" else {}),
    )
    if case == "legacy":
        dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=factory())
    exhaust(dispatcher, queue, original, "refusal", now[0])
    dispatcher.reconcile_jobs()
    if case == "stored":
        assert jobs(queue)[1].request.recipient == "gemini"
    else:
        assert [(row.id, row.state) for row in jobs(queue)] == [(original.id, "queued")]
        assert cancellations(queue) == []


def test_reconcile_existing_dedupe_collision_keeps_source(rig):
    dispatcher, queue, now, _ = rig
    original = enqueue(queue)
    collision = queue.enqueue(
        replace(original.request, recipient="gemini", ticket_id="other"),
        dedupe_key=f"failover:{original.id}",
    )
    exhaust(dispatcher, queue, original, "refusal", now[0])
    dispatcher.reconcile_jobs()
    assert [(row.id, row.state) for row in jobs(queue)] == [
        (original.id, "queued"), (collision.id, "queued"),
    ]
    assert cancellations(queue) == []


@pytest.mark.parametrize("chain", ["missing", "invalid", "cyclic"])
def test_reconcile_uncertain_ancestry_stays_queued(rig, chain):
    dispatcher, queue, now, _ = rig
    previous = "missing" if chain == "missing" else 123
    if chain == "cyclic":
        first = enqueue(queue, dedupe="historical")
        queue.cancel(first.id, "rerouted-exhausted-harness")
        with queue.connect() as connection:
            connection.execute(
                "UPDATE jobs SET detail = json_set(detail, '$.failover_of', id) WHERE id = ?",
                (first.id,),
            )
        previous = first.id
    original = enqueue(queue, failover_of=previous)
    exhaust(dispatcher, queue, original, "refusal", now[0])
    before = jobs(queue)
    events = cancellations(queue)
    dispatcher.reconcile_jobs()
    assert jobs(queue) == before
    assert cancellations(queue) == events


def test_reconcile_uses_live_off_settings(rig):
    from lib import routing_settings

    dispatcher, queue, now, roles = rig
    original = enqueue(queue)
    config = RoutingConfig("medium", roles)
    with queue.connect() as connection:
        old = routing_settings.live_routing(connection, config)
    dispatcher._polled[("owner/repo", "42")] = replace(
        ticket(factory_config=ROUTED), routing_snapshot=old,
    )
    changed = routing_settings.change(
        queue.path, config, request_id="switch", actor="alice", approver="alice",
        action="save", expect=None, now=now[0], value={
            "cursor": {"difficulty": "any", "build": 100},
            "gemini": {"difficulty": "any", "review": 100},
        },
    )
    assert (changed.result, changed.error) == ("applied", None)
    exhaust(dispatcher, queue, original, "refusal", now[0])
    dispatcher.reconcile_jobs()
    assert jobs(queue)[1].request.recipient == "cursor"


@pytest.mark.parametrize("review_actions", [FakeReviewActions], indirect=True)
def test_cursor_verdict_accepts_failover_of_claude_review(rig, review_actions):
    dispatcher, queue, _, roles = rig
    build = enqueue(
        queue, "build", recipient="codex", dedupe="built",
        routing={"builder": "codex", "builder_model": "gpt-5", "reviewer": "claude"},
    )
    assert queue.claim("codex").id == build.id
    queue.finish(build.id, owner="codex", handoff_comment_id="build-ready")
    review = enqueue(queue, "review", dedupe="review")
    roles["review"] = REVIEW_POOL
    dispatcher.refused_harnesses = frozenset({"claude", "gemini"})
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)
    dispatcher.reconcile_jobs()

    rows = jobs(queue)
    source = next(row for row in rows if row.id == review.id)
    successor = next(row for row in rows if row.dedupe_key == f"failover:{review.id}")
    assert source.state == "cancelled"
    assert cancellations(queue) == [(review.id, "rerouted-exhausted-harness")]
    assert successor.state == "queued" and successor.request.recipient == "cursor"
    route = _routing(successor)
    assert route["reviewer"] == "cursor"
    assert route["reviewer_model"] == "grok-4.7-xhigh"
    assert json.loads(successor.request.detail)["reviewer_harness"] == "cursor"
    assert (route["builder"], route["builder_model"]) == ("codex", "gpt-5")
    assert [row.request.recipient for row in rows if row.request.action == "review"] == [
        "claude", "cursor",
    ]

    dispatcher.refused_harnesses = frozenset()
    with queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO ticket_state (
                repo, ticket_id, gate_count, stuck, workflow_state, review_round
            ) VALUES ('owner/repo', '42', 0, 0, 'review', 1)
            """
        )
    running = queue.claim("cursor")
    assert running.id == successor.id
    queue.finish(running.id, owner="cursor", handoff_comment_id="verdict-1")
    trust(dispatcher, "cursor-login", "cursor-bot")
    body = (
        "<!-- orch:v1 kind=verdict from=cursor-bot role=reviewer "
        f"round=2/3 head={HEAD} ac=met verdict=APPROVE risk=high -->\n"
        "Approve.\n"
    )
    dispatcher.process(
        ticket(
            comment("verdict-1", body, author="cursor-login"),
            head=HEAD,
            ci={HEAD: CIResult("success")},
            factory_config=ROUTED,
        )
    )

    assert dispatcher._polled[("owner/repo", "42")].factory.reviewer_harness == "claude"
    assert handled_outcome(queue, "verdict-1") == "merged"
    assert review_actions.merges == [(True, HEAD)]


def test_gemini_ready_accepts_failover_of_claude_fix(rig):
    dispatcher, queue, _, roles = rig
    roles["build:feature"] = FEATURE_POOL
    fix = enqueue(queue, "fix")
    dispatcher.refused_harnesses = frozenset({"claude"})
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)
    dispatcher.reconcile_jobs()

    source, successor = jobs(queue)
    assert source.id == fix.id and source.state == "cancelled"
    assert cancellations(queue) == [(fix.id, "rerouted-exhausted-harness")]
    route = _routing(successor)
    assert successor.request.recipient == "gemini"
    assert family_for("gemini", route["builder_model"])[0] != family_for("codex", "gpt-5")[0]
    assert (route["reviewer"], route["reviewer_model"]) == ("codex", "gpt-5")

    running = queue.claim("gemini")
    assert running.id == successor.id
    queue.finish(running.id, owner="gemini", handoff_comment_id="ready-1")
    trust(dispatcher, "gemini-login", "gemini-bot")
    dispatcher.refused_harnesses = frozenset()
    body = (
        "<!-- orch:v1 kind=ready from=gemini-bot role=builder "
        f"head={HEAD} -->\n"
        "Ready.\n"
    )
    dispatcher.process(
        ticket(
            comment("ready-1", body, author="gemini-login"),
            head=HEAD,
            ci={HEAD: CIResult("success")},
            factory_config=ROUTED,
        )
    )

    assert handled_outcome(queue, "ready-1") in ("queued-review", "answered-review")
    queued = [
        row for row in jobs(queue)
        if row.request.action == "review" and row.state == "queued"
    ]
    assert [row.request.recipient for row in queued] == ["codex"]


def test_codex_review_is_not_placed_on_a_codex_build(rig):
    dispatcher, queue, _, roles = rig
    roles["review"] = REVIEW_POOL[:2]
    original = enqueue(queue, "review")
    dispatcher.refused_harnesses = frozenset({"claude"})
    dispatcher.reconcile_jobs()

    rows = jobs(queue)
    assert [(row.id, row.state, row.request.recipient) for row in rows] == [
        (original.id, "queued", "claude"),
    ]
    assert cancellations(queue) == []


def test_no_successor_when_every_fallback_is_unplaceable(rig):
    dispatcher, queue, _, _ = rig
    original = enqueue(queue)
    dispatcher.refused_harnesses = frozenset({"claude", "gemini", "cursor"})
    dispatcher.reconcile_jobs()

    rows = jobs(queue)
    assert [(row.id, row.state) for row in rows] == [(original.id, "queued")]
    assert cancellations(queue) == []
    assert [row.dedupe_key for row in rows if row.dedupe_key.startswith("failover:")] == []


def _routing_breaks(monkeypatch, *, on_calls):
    from lib.dispatch import helpers
    from lib.role_router import RoutingConfigError

    good = helpers.central_routing
    calls = [0]

    def central_routing():
        calls[0] += 1
        if on_calls is None or calls[0] in on_calls:
            raise RoutingConfigError("routing.yml: roles: [unclosed")
        return good()

    monkeypatch.setattr("lib.dispatch.helpers.central_routing", central_routing)
    return good


def deferrals(queue):
    with queue.connect() as connection:
        return [str(row[0]) for row in connection.execute("SELECT detail FROM poll_deferrals")]


def test_a_routing_outage_keeps_an_exhausted_job_queued_past_its_timeout(rig, monkeypatch):
    dispatcher, queue, now, _ = rig
    original = enqueue(queue, "build")
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)
    exhaust(dispatcher, queue, original, "refusal", now[0])
    good = _routing_breaks(monkeypatch, on_calls=None)
    now[0] += original.request.timeout_seconds

    dispatcher.reconcile_jobs()

    assert [(job.id, job.state) for job in jobs(queue)] == [(original.id, "queued")]
    assert len(deferrals(queue)) == 1

    monkeypatch.setattr("lib.dispatch.helpers.central_routing", good)
    dispatcher._routing_deferred = False
    dispatcher.reconcile_jobs()

    cancelled, replacement = jobs(queue)
    assert cancelled.state == "cancelled" and replacement.state == "queued"
    assert replacement.request.recipient != "claude"


def test_a_routing_outage_inside_the_failover_transaction_defers_without_a_lock_wait(
    rig, monkeypatch
):
    dispatcher, queue, now, _ = rig
    monkeypatch.setattr("lib.queue.BUSY_TIMEOUT_SECONDS", 1)
    original = enqueue(queue, "review", recipient="cursor")
    dispatcher._polled[("owner/repo", "42")] = ticket(factory_config=ROUTED)
    exhaust(dispatcher, queue, original, "lane", now[0])
    _routing_breaks(monkeypatch, on_calls={2})

    dispatcher.reconcile_jobs()

    assert [(job.id, job.state) for job in jobs(queue)] == [(original.id, "queued")]
    assert [d.startswith("routing.yml unavailable:") for d in deferrals(queue)] == [True]
