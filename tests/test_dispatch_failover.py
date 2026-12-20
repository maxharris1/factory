import json
import os
import re
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest

from lib import account_doctor, lane_limit, live_settings, usage_readings
from lib.device_pool import DevicePool
from lib.dispatch import jobs as dispatch_jobs
from lib.dispatch.jobs import QUEUE_DECISION_CHANGES, JobsMixin
from lib.dispatcher import Dispatcher
from lib.factory_md import FactoryRouting
from lib.machines_yml import Account, Device, MachinesConfig, load_machines_yml
from lib.queue import JobRequest, _job
from lib.role_router import KNOWN_HARNESSES, Candidate, RoutingConfig, family_for
from tests.test_dispatcher import (
    CIResult,
    FakeGrokDelivery,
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
    return _rig(tmp_path, monkeypatch, review_actions)


def _rig(tmp_path, monkeypatch, review_actions=None):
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
    assert decisions(queue, original.id) == []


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
    assert decisions(queue, original.id) == []
    dispatcher.reconcile_jobs()
    assert len(jobs(queue)) == 2
    assert cancellations(queue) == [(original.id, "rerouted-exhausted-harness")]
    assert [(event, detail.split()[0]) for event, _, detail in decisions(queue, original.id)] == [
        ("queue-decision", "reroute"),
    ]
    dispatcher.reconcile_jobs()
    restart(dispatcher, queue).reconcile_jobs()
    assert len(jobs(queue)) == 2
    assert cancellations(queue) == [(original.id, "rerouted-exhausted-harness")]
    assert len(decisions(queue, original.id)) == 1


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
        assert decisions(queue, original.id) == []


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
    assert decisions(queue, original.id) == []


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
    assert decisions(queue, original.id) == []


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
    assert decisions(queue, original.id) == []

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
    assert decisions(queue, original.id) == []


CATEGORIES = (
    "quota-or-account-limit|placement-capacity|routing-exclusion|writer-independence"
    "|available|chosen|unknown"
)
BASES = ("fresh-headroom", "mixed", "no-fresh-reading", "unknown")
ALTERNATIVES = rf"source=({CATEGORIES})( ({'|'.join(KNOWN_HARNESSES)})=({CATEGORIES}))*"
DECISION = re.compile(
    rf"eligible source=available|wait {ALTERNATIVES}|reroute {ALTERNATIVES} basis=({'|'.join(BASES)})"
)
ELIGIBLE = "eligible source=available"
CLAUDE_WRITER = {
    "builder": "claude", "builder_model": "claude-opus-5-5",
    "reviewer": "codex", "reviewer_model": "gpt-6.2-sol",
}


def codex_review(queue, dedupe="first"):
    return enqueue(queue, "review", recipient="codex", dedupe=dedupe, routing=dict(CLAUDE_WRITER))


def decisions(queue, job_id):
    with queue.connect() as connection:
        rows = [tuple(row) for row in connection.execute(
            """
            SELECT event, recorded_at, detail FROM job_events
            WHERE job_id = ? AND event LIKE 'queue-decision%' ORDER BY id
            """,
            (job_id,),
        )]
    assert all(DECISION.fullmatch(detail) for _, _, detail in rows), rows
    return rows


def lane_limited(queue, harness, now, until=120):
    job_id = jobs(queue)[0].id
    with queue.connect() as connection:
        lane_limit.record(
            connection, job_id=job_id, harness=harness, bot=f"{harness}-bot",
            account=f"{harness}-default", limit=lane_limit.UsageLimit(int(now + until)), now=now,
        )


def headroom(queue, harness, used, now):
    with queue.connect() as connection:
        usage_readings.store(
            connection, harness=harness, bot=f"{harness}-bot", device=harness, job_id="probe",
            readings=[usage_readings.Reading("five_hour", used, int(now) + 3600, now)],
        )


def running_on(queue, device, harness, now):
    with queue.connect() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS device_slots (job_id TEXT PRIMARY KEY, device TEXT,"
            " harness TEXT, os_user TEXT, placed_at REAL)"
        )
        connection.execute(
            "INSERT INTO device_slots VALUES (?, ?, ?, ?, ?)",
            (f"running-{device}", device, harness, f"{harness}-bot", now),
        )


def _gemini_lane(dispatcher, queue, now, monkeypatch):
    lane_limited(queue, "gemini", now)


def _gemini_below_floor(dispatcher, queue, now, monkeypatch):
    headroom(queue, "gemini", 1.0, now)


def _gemini_full(dispatcher, queue, now, monkeypatch):
    running_on(queue, "gemini", "gemini", now)


def _gemini_at_max_jobs(dispatcher, queue, now, monkeypatch):
    config = dispatcher.devices.config
    dispatcher.devices.config = replace(
        config,
        devices=tuple(
            replace(device, slot_max=2) if device.name == "gemini" else device
            for device in config.devices
        ),
        accounts=(Account("gemini-default", "gemini", max_jobs=1),),
    )
    running_on(queue, "gemini", "gemini", now)


def _gemini_refused(dispatcher, queue, now, monkeypatch):
    dispatcher.refused_harnesses = frozenset({"gemini"})


def _classifier_raises(dispatcher, queue, now, monkeypatch):
    def broken(self, harness):
        raise RuntimeError("classifier broke")

    monkeypatch.setattr("lib.dispatch.jobs._Placeability.classify", broken)
    _gemini_lane(dispatcher, queue, now, monkeypatch)


@pytest.mark.parametrize(("source", "expected"), [
    ("lane", "wait source=quota-or-account-limit claude=writer-independence"),
    ("account", "wait source=quota-or-account-limit claude=writer-independence"),
    ("refusal", "wait source=routing-exclusion claude=writer-independence"),
])
def test_queue_decision_source_categories(rig, source, expected):
    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL[:2]
    original = codex_review(queue)
    exhaust(dispatcher, queue, original, source, now[0])

    dispatcher.reconcile_jobs()

    assert [(row.id, row.state) for row in jobs(queue)] == [(original.id, "queued")]
    assert decisions(queue, original.id) == [
        ("queue-decision", now[0], expected), ("queue-decision-last", now[0], expected),
    ]


def _disable_codex_review(dispatcher, queue, now, roles):
    from lib import routing_settings

    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)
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
    return original


def test_a_live_disabled_source_is_a_routing_exclusion(rig):
    dispatcher, queue, now, roles = rig
    original = _disable_codex_review(dispatcher, queue, now, roles)

    dispatcher.reconcile_jobs()

    assert jobs(queue)[1].request.recipient == "gemini"
    assert cancellations(queue) == [(original.id, "rerouted-disabled-harness")]
    assert decisions(queue, original.id) == [(
        "queue-decision", now[0],
        "reroute source=routing-exclusion claude=routing-exclusion gemini=chosen basis=no-fresh-reading",
    )]


def test_a_forced_move_off_a_disabled_harness_has_no_quota_basis(rig):
    dispatcher, queue, now, roles = rig
    original = _disable_codex_review(dispatcher, queue, now, roles)
    headroom(queue, "gemini", 1.0, now[0])

    dispatcher.reconcile_jobs()

    assert jobs(queue)[1].request.recipient == "gemini"
    assert cancellations(queue) == [(original.id, "rerouted-disabled-harness")]
    [(_, _, detail)] = decisions(queue, original.id)
    assert detail.startswith("reroute source=routing-exclusion ")
    assert detail.endswith(" basis=unknown")


@pytest.mark.parametrize(("arrange", "gemini"), [
    (_gemini_lane, "quota-or-account-limit"),
    (_gemini_below_floor, "quota-or-account-limit"),
    (_gemini_full, "placement-capacity"),
    (_gemini_at_max_jobs, "placement-capacity"),
    (_gemini_refused, "routing-exclusion"),
    (_classifier_raises, "unknown"),
])
def test_queue_decision_alternative_categories(rig, monkeypatch, arrange, gemini):
    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)
    exhaust(dispatcher, queue, original, "lane", now[0])
    arrange(dispatcher, queue, now[0], monkeypatch)

    dispatcher.reconcile_jobs()

    source = "unknown" if arrange is _classifier_raises else "quota-or-account-limit"
    expected = f"wait source={source} claude=writer-independence gemini={gemini}"
    assert [(row.id, row.state) for row in jobs(queue)] == [(original.id, "queued")]
    assert decisions(queue, original.id) == [
        ("queue-decision", now[0], expected), ("queue-decision-last", now[0], expected),
    ]


def test_an_unmatched_model_hint_is_unknown(rig):
    dispatcher, queue, now, roles = rig
    roles["review"] = (*REVIEW_POOL[:2], Candidate("gemini", "gpt-6.2-sol", "high"))
    original = codex_review(queue)
    exhaust(dispatcher, queue, original, "lane", now[0])

    dispatcher.reconcile_jobs()

    assert decisions(queue, original.id)[0][2] == (
        "wait source=quota-or-account-limit claude=writer-independence gemini=unknown"
    )


@pytest.mark.parametrize("review_actions", [FakeReviewActions], indirect=True)
def test_available_independent_alternative_reroutes_immediately(rig):
    from lib import wait_brief

    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL
    original = codex_review(queue)
    exhaust(dispatcher, queue, original, "lane", now[0])

    dispatcher.reconcile_jobs()

    cancelled, successor = jobs(queue)
    assert (cancelled.id, cancelled.state) == (original.id, "cancelled")
    assert successor.dedupe_key == f"failover:{original.id}"
    assert successor.request == replace(
        original.request, recipient="gemini", detail=successor.request.detail,
    )
    assert cancellations(queue) == [(original.id, "rerouted-exhausted-harness")]
    assert decisions(queue, original.id) == [(
        "queue-decision", now[0],
        "reroute source=quota-or-account-limit claude=writer-independence gemini=chosen"
        " basis=no-fresh-reading",
    )]
    assert decisions(queue, successor.id) == []
    with queue.connect() as connection:
        assert wait_brief._failure_causes(connection, [original.id]) == {original.id: "cancelled"}


@pytest.mark.parametrize("control", ["waited", "immediate"])
def test_four_reviews_wait_then_reroute_controls(rig, control):
    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL[:3]
    reviews = [codex_review(queue, dedupe=f"review-{n}") for n in range(4)]
    lane_limited(queue, "codex", now[0])
    start = now[0]
    if control == "waited":
        headroom(queue, "gemini", 1.0, now[0])
        for _ in range(2):
            dispatcher.reconcile_jobs()
            assert cancellations(queue) == []
            now[0] += 10
    headroom(queue, "gemini", 0.10, now[0])

    dispatcher.reconcile_jobs()

    successors = jobs(queue)[4:]
    assert sorted((job.request.recipient, job.dedupe_key) for job in successors) == sorted(
        ("gemini", f"failover:{review.id}") for review in reviews
    )
    assert sorted(cancellations(queue)) == sorted(
        (review.id, "rerouted-exhausted-harness") for review in reviews
    )
    reroute = (
        "queue-decision", now[0],
        "reroute source=quota-or-account-limit claude=writer-independence gemini=chosen"
        " basis=fresh-headroom",
    )
    wait = "wait source=quota-or-account-limit claude=writer-independence gemini=quota-or-account-limit"
    for review in reviews:
        if control == "waited":
            assert decisions(queue, review.id) == [
                ("queue-decision", start, wait),
                ("queue-decision-last", start + 10, wait),
                reroute,
            ]
        else:
            assert decisions(queue, review.id) == [reroute]


def test_identical_waits_are_bounded(rig):
    dispatcher, queue, now, roles = rig
    logged = []
    dispatcher.log = logged.append
    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)
    lane_limited(queue, "codex", now[0], until=10_000)
    lane_limited(queue, "gemini", now[0], until=10_000)
    for _ in range(20):
        dispatcher.reconcile_jobs()
        now[0] += 1

    rows = decisions(queue, original.id)
    assert [(event, at) for event, at, _ in rows] == [
        ("queue-decision", 100.0), ("queue-decision-last", now[0] - 1),
    ]
    assert len([line for line in logged if ": queue-decision: " in line]) == 1

    for flip in range(12):
        dispatcher.refused_harnesses = frozenset({"gemini"} if flip % 2 == 0 else ())
        dispatcher.reconcile_jobs()
        now[0] += 1
    events = [event for event, _, _ in decisions(queue, original.id)]
    assert events.count("queue-decision") == QUEUE_DECISION_CHANGES
    assert events.count("queue-decision-last") == 1
    assert jobs(queue)[0].state == "queued"


@pytest.mark.parametrize("branch", ["wait", "reroute"])
def test_a_failed_decision_record_leaves_scheduling_unchanged(rig, monkeypatch, branch):
    dispatcher, queue, now, roles = rig
    logged = []
    dispatcher.log = logged.append
    roles["review"] = REVIEW_POOL[:3] if branch == "reroute" else REVIEW_POOL[:2]
    original = codex_review(queue)
    exhaust(dispatcher, queue, original, "lane", now[0])

    def broken(*args):
        raise RuntimeError("detail broke")

    monkeypatch.setattr("lib.dispatch.jobs._queue_decision_detail", broken)
    dispatcher.reconcile_jobs()

    assert decisions(queue, original.id) == []
    assert [line.split(": ", 1)[1] for line in logged if "queue-decision" in line] == [
        "queue-decision unavailable: RuntimeError",
    ]
    if branch == "reroute":
        assert [job.request.recipient for job in jobs(queue)] == ["codex", "gemini"]
        assert cancellations(queue) == [(original.id, "rerouted-exhausted-harness")]
    else:
        assert [(job.id, job.state) for job in jobs(queue)] == [(original.id, "queued")]


def _without_device(dispatcher, harness):
    config = dispatcher.devices.config
    dispatcher.devices.config = replace(
        config, devices=tuple(d for d in config.devices if d.name != harness),
    )


def _draining(dispatcher, harness):
    config = dispatcher.devices.config
    dispatcher.devices.config = replace(
        config,
        devices=tuple(
            replace(d, drain=True) if d.name == harness else d for d in config.devices
        ),
    )


def test_unserved_alternatives_are_placement_capacity_during_quota_failover(rig):
    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL
    original = codex_review(queue)
    exhaust(dispatcher, queue, original, "lane", now[0])
    _draining(dispatcher, "gemini")
    _without_device(dispatcher, "cursor")

    dispatcher.reconcile_jobs()

    assert decisions(queue, original.id)[0][2] == (
        "wait source=quota-or-account-limit claude=writer-independence"
        " gemini=placement-capacity cursor=placement-capacity"
    )


def test_a_draining_source_is_placement_capacity_while_an_alternative_is_limited(rig):
    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)
    _draining(dispatcher, "codex")
    lane_limited(queue, "gemini", now[0])

    dispatcher.reconcile_jobs()

    assert decisions(queue, original.id)[0][2] == (
        "wait source=placement-capacity claude=writer-independence gemini=quota-or-account-limit"
    )


@pytest.mark.parametrize("terminal", [None, "ready-1"])
def test_queue_decisions_are_not_a_failure_cause(rig, terminal):
    from lib import wait_brief
    from lib.dispatch import retry

    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)
    lane_limited(queue, "codex", now[0])
    lane_limited(queue, "gemini", now[0])
    for _ in range(2):
        dispatcher.reconcile_jobs()
        now[0] += 10
    assert [event for event, _, _ in decisions(queue, original.id)] == [
        "queue-decision", "queue-decision-last",
    ]
    now[0] += 1000
    assert queue.claim("codex").id == original.id
    queue.finish(original.id, owner="codex", handoff_comment_id=terminal)

    with queue.connect() as connection:
        causes = wait_brief._failure_causes(connection, [original.id])
        facts = retry._job_event_facts(connection, [original.id])[0]
    assert causes == {}
    assert facts == {}


def test_a_rolled_back_reroute_logs_no_queue_decision(rig, monkeypatch):
    dispatcher, queue, now, roles = rig
    logged = []
    dispatcher.log = logged.append
    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)
    exhaust(dispatcher, queue, original, "lane", now[0])

    def fail(*args, **kwargs):
        raise RuntimeError("boom during enqueue")

    with monkeypatch.context() as patch:
        patch.setattr(queue, "enqueue_in_transaction", fail)
        with pytest.raises(RuntimeError, match="boom during enqueue"):
            dispatcher.reconcile_jobs()
    assert decisions(queue, original.id) == []
    assert [line for line in logged if "queue-decision" in line] == []

    dispatcher.reconcile_jobs()
    assert [line.split(": ", 1)[1] for line in logged if "queue-decision" in line] == [
        "queue-decision: reroute source=quota-or-account-limit"
        " claude=writer-independence gemini=chosen basis=no-fresh-reading",
    ]


class _CommitFailsAfterDecision:
    def __init__(self, connection):
        self._connection = connection
        self._decided = False

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, *exc):
        return self._connection.__exit__(*exc)

    def execute(self, sql, *args):
        if "'queue-decision'" in sql and sql.lstrip().startswith("INSERT"):
            self._decided = True
        return self._connection.execute(sql, *args)

    def commit(self):
        if self._decided:
            import sqlite3

            raise sqlite3.OperationalError("disk I/O error")
        return self._connection.commit()


def test_a_failed_wait_commit_logs_no_queue_decision(rig, monkeypatch):
    dispatcher, queue, now, roles = rig
    logged = []
    dispatcher.log = logged.append
    roles["review"] = REVIEW_POOL[:2]
    original = codex_review(queue)
    exhaust(dispatcher, queue, original, "lane", now[0])
    connect = queue.connect
    monkeypatch.setattr(dispatcher, "_connect", lambda: _CommitFailsAfterDecision(connect()))

    dispatcher.reconcile_jobs()

    assert decisions(queue, original.id) == []
    assert [line.split(": ", 1)[1] for line in logged if "queue-decision" in line] == [
        "queue-decision unavailable: OperationalError",
    ]


def restart(dispatcher, queue):
    fresh = Dispatcher(
        queue.path, queue, trusted_logins=TRUSTED_LOGINS,
        review_actions=FakeReviewActions(), grok_delivery=FakeGrokDelivery(),
        devices=dispatcher.devices, refused_harnesses=dispatcher.refused_harnesses,
        log=dispatcher.log,
    )
    if "_connect" in vars(dispatcher):
        fresh._connect = dispatcher._connect
    return fresh


class _FaultyDecisionConnection:
    def __init__(self, connection, *, in_transaction=None, failing="'queue-decision", value=None):
        self._connection = connection
        self._in_transaction = in_transaction
        self._failing = failing
        self._value = value

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, *exc):
        return self._connection.__exit__(*exc)

    @property
    def in_transaction(self):
        if self._in_transaction is None:
            return self._connection.in_transaction
        return self._in_transaction

    def execute(self, sql, *args):
        if self._failing in sql and (self._value is None or self._value in (args[0] if args else ())):
            raise sqlite3.OperationalError("database disk image is malformed")
        return self._connection.execute(sql, *args)


def _timeline(queue, sources):
    index = {source.id: f"#{n}" for n, source in enumerate(sources)}

    def normal(text):
        for job_id, name in index.items():
            text = (text or "").replace(job_id, name)
        return text

    rows = sorted(
        (
            index.get(job.id) or index[json.loads(job.request.detail)["failover_of"]],
            job.state, job.request.recipient, normal(job.dedupe_key),
            job.created_at, job.last_activity_at, normal(job.request.detail),
        )
        for job in jobs(queue)
    )
    return rows, sorted((index[job_id], detail) for job_id, detail in cancellations(queue))


def _four_review_run(rig, monkeypatch, mode):
    dispatcher, queue, now, roles = rig
    logged = []
    dispatcher.log = logged.append
    roles["review"] = REVIEW_POOL[:3]
    if mode == "baseline":
        monkeypatch.setattr(JobsMixin, "_record_queue_decision", lambda *args: None)
    elif mode == "detail-raises":
        def broken(*args):
            raise RuntimeError("detail broke")

        monkeypatch.setattr("lib.dispatch.jobs._queue_decision_detail", broken)
    elif mode == "basis-raises":
        def unenumerable(*args):
            raise RuntimeError("offer broke")

        monkeypatch.setattr("lib.dispatch.jobs.offered", unenumerable)
    elif mode == "write-raises":
        connect = queue.connect
        dispatcher._connect = lambda: _FaultyDecisionConnection(connect())
    elif mode == "last-write-raises":
        connect = queue.connect
        dispatcher._connect = lambda: _FaultyDecisionConnection(
            connect(), failing="UPDATE job_events",
        )
    reviews = [codex_review(queue, dedupe=f"review-{n}") for n in range(4)]
    lane_limited(queue, "codex", now[0], until=10_000)
    headroom(queue, "gemini", 1.0, now[0])
    timelines = []

    def polls(count):
        for _ in range(count):
            dispatcher.reconcile_jobs()
            timelines.append(_timeline(queue, reviews))
            now[0] += 1

    polls(3)
    dispatcher = restart(dispatcher, queue)
    polls(2)
    headroom(queue, "gemini", 0.10, now[0])
    polls(3)
    dispatcher = restart(dispatcher, queue)
    polls(2)
    return reviews, timelines, logged


@pytest.fixture
def baseline_timelines(tmp_path_factory, monkeypatch):
    def run(tmp_path):
        with monkeypatch.context() as patch:
            now = [100.0]
            dispatcher, queue = setup(tmp_path, now)
            config = MachinesConfig(
                devices=tuple(
                    Device(harness, 1, {harness: f"{harness}-bot"}, local=True)
                    for harness in ("claude", "gemini", "cursor", "codex")
                ),
                orch_host="claude",
            )
            dispatcher.devices = SimpleNamespace(config=config, reconcile=lambda *_: None)
            roles = {slot: CANDIDATES for slot in ("build", "build:feature", "review", "plan", "plan:light")}
            patch.setattr("lib.dispatch.helpers.central_routing", lambda: RoutingConfig("medium", roles))
            return _four_review_run((dispatcher, queue, now, roles), patch, "baseline")[1]

    return run(tmp_path_factory.mktemp("baseline"))


@pytest.mark.parametrize(
    "mode", ["recording", "basis-raises", "detail-raises", "write-raises", "last-write-raises"],
)
def test_decision_parity_across_polls_and_restart(rig, monkeypatch, baseline_timelines, mode):
    queue = rig[1]
    reviews, timelines, logged = _four_review_run(rig, monkeypatch, mode)

    assert timelines == baseline_timelines
    successors = jobs(queue)[4:]
    assert len(jobs(queue)) == 8
    assert sorted((job.request.recipient, job.dedupe_key) for job in successors) == sorted(
        ("gemini", f"failover:{review.id}") for review in reviews
    )
    for job in successors:
        route = _routing(job)
        writer = family_for(route["builder"], route["builder_model"])[0]
        assert writer == "anthropic" != family_for(route["reviewer"], route["reviewer_model"])[0]
    assert sorted(cancellations(queue)) == sorted(
        (review.id, "rerouted-exhausted-harness") for review in reviews
    )
    assert all(decisions(queue, job.id) == [] for job in successors)
    lines = [line.split(": ", 1)[1] for line in logged if "queue-decision" in line]
    wait = (
        "wait source=quota-or-account-limit claude=writer-independence"
        " gemini=quota-or-account-limit"
    )
    reroute = (
        "reroute source=quota-or-account-limit claude=writer-independence gemini=chosen"
        f" basis={'unknown' if mode == 'basis-raises' else 'fresh-headroom'}"
    )
    if mode == "last-write-raises":
        for review in reviews:
            assert decisions(queue, review.id) == [("queue-decision", 105.0, reroute)]
        assert sorted(lines) == sorted(
            ["queue-decision unavailable: OperationalError"] * 20
            + [f"queue-decision: {reroute}"] * 4
        )
    elif mode in ("recording", "basis-raises"):
        for review in reviews:
            assert decisions(queue, review.id) == [
                ("queue-decision", 100.0, wait),
                ("queue-decision-last", 104.0, wait),
                ("queue-decision", 105.0, reroute),
            ]
        assert sorted(lines) == sorted(
            [f"queue-decision: {wait}"] * 4 + [f"queue-decision: {reroute}"] * 4
        )
    else:
        error = "RuntimeError" if mode == "detail-raises" else "OperationalError"
        assert all(decisions(queue, review.id) == [] for review in reviews)
        assert lines == [f"queue-decision unavailable: {error}"] * 24


def test_a_claim_between_waits_freezes_decisions(rig):
    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)
    exhaust(dispatcher, queue, original, "refusal", now[0])
    headroom(queue, "gemini", 1.0, now[0])
    dispatcher.reconcile_jobs()
    frozen = decisions(queue, original.id)
    assert [event for event, _, _ in frozen] == ["queue-decision", "queue-decision-last"]

    dispatcher.refused_harnesses = frozenset()
    assert queue.claim("codex").id == original.id
    dispatcher = restart(dispatcher, queue)
    dispatcher.refused_harnesses = frozenset({"codex"})
    for _ in range(3):
        now[0] += 1
        dispatcher.reconcile_jobs()

    assert decisions(queue, original.id) == frozen
    assert [(job.id, job.state) for job in jobs(queue)] == [(original.id, "running")]
    assert cancellations(queue) == []


def test_a_dropped_transaction_during_reroute_decision_retries_once(rig, monkeypatch):
    dispatcher, queue, now, roles = rig
    logged = []
    dispatcher.log = logged.append
    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)
    exhaust(dispatcher, queue, original, "lane", now[0])
    connect = queue.connect

    with monkeypatch.context() as patch:
        patch.setattr(
            dispatcher, "_connect",
            lambda: _FaultyDecisionConnection(connect(), in_transaction=False),
        )
        with pytest.raises(sqlite3.OperationalError):
            dispatcher.reconcile_jobs()
    assert [(job.id, job.state) for job in jobs(queue)] == [(original.id, "queued")]
    assert cancellations(queue) == []
    assert decisions(queue, original.id) == []
    assert [line for line in logged if "queue-decision" in line] == []

    for _ in range(2):
        dispatcher.reconcile_jobs()
        now[0] += 1
    cancelled, successor = jobs(queue)
    assert (cancelled.id, cancelled.state, successor.request.recipient) == (
        original.id, "cancelled", "gemini",
    )
    assert cancellations(queue) == [(original.id, "rerouted-exhausted-harness")]
    assert [detail.split()[0] for _, _, detail in decisions(queue, original.id)] == ["reroute"]


def test_eligible_and_wait_transitions_are_bounded(rig):
    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)

    def poll(refused):
        dispatcher.refused_harnesses = frozenset(refused)
        dispatcher.reconcile_jobs()
        now[0] += 1

    for _ in range(3):
        poll(())
    poll({"codex", "gemini"})
    for _ in range(20):
        poll(())
        poll({"codex", "gemini"})
    last_wait = now[0] - 1

    rows = decisions(queue, original.id)
    kept = [(at, detail) for event, at, detail in rows if event == "queue-decision"]
    assert len(kept) == QUEUE_DECISION_CHANGES
    assert kept[0][0] == 102.0
    for (eligible_at, eligible), (wait_at, wait) in zip(kept[::2], kept[1::2]):
        assert (eligible, wait_at) == (ELIGIBLE, eligible_at + 1)
        assert wait.startswith("wait ")
    assert [(event, at) for event, at, _ in rows if event == "queue-decision-last"] == [
        ("queue-decision-last", last_wait),
    ]

    poll(())
    poll({"codex"})
    rows = decisions(queue, original.id)
    assert [event for event, _, _ in rows].count("queue-decision") == QUEUE_DECISION_CHANGES + 1
    assert rows[-1][2].startswith("reroute ")
    assert rows[-1][2].rsplit(" ", 1)[1] in {f"basis={basis}" for basis in BASES}
    assert [job.request.recipient for job in jobs(queue)] == ["codex", "gemini"]


class _DropWrites(dict):
    def __setitem__(self, key, value):
        pass


def _eligible_fast_path(tmp_path, monkeypatch, *, remember):
    dispatcher, queue, now, roles = _rig(tmp_path, monkeypatch)
    roles["review"] = REVIEW_POOL[:3]
    if not remember:
        dispatcher._eligible_at = _DropWrites()
    original = codex_review(queue)
    calls = {"account_loads": 0, "placement_blocked": 0}
    for name in calls:
        def counting(*args, _name=name, _real=getattr(dispatch_jobs, name), **kwargs):
            calls[_name] += 1
            return _real(*args, **kwargs)

        monkeypatch.setattr(dispatch_jobs, name, counting)
    statements = []
    checking = [False]
    connect = queue.connect

    def traced():
        connection = connect()
        connection.set_trace_callback(lambda sql: checking[0] and statements.append(sql))
        return connection

    dispatcher._connect = traced
    exhausted = JobsMixin._failover_exhausted

    def checked(self, *args):
        checking[0] = True
        try:
            return exhausted(self, *args)
        finally:
            checking[0] = False

    monkeypatch.setattr(JobsMixin, "_failover_exhausted", checked)
    for _ in range(5):
        dispatcher.reconcile_jobs()
        now[0] += 1
    return dispatcher, queue, now, original, calls, statements


def test_eligible_fast_path_writes_nothing_until_a_decision(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        _, twin, _, _, twin_calls, _ = _eligible_fast_path(
            tmp_path / "twin", patch, remember=False,
        )
    dispatcher, queue, now, original, calls, statements = _eligible_fast_path(
        tmp_path / "run", monkeypatch, remember=True,
    )

    writes = [
        sql for sql in statements
        if re.match(r"\s*(INSERT|UPDATE|DELETE)\b", sql, re.I) and re.search(r"\bjob(s|_events)\b", sql)
    ]
    assert statements and writes == []
    assert calls == twin_calls and calls["account_loads"] > 0
    [job] = jobs(queue)
    assert (job.state, job.last_activity_at) == ("queued", original.last_activity_at)
    assert decisions(queue, original.id) == []
    assert dispatcher._eligible_at == {original.id: ("codex", 104.0)}

    dispatcher.refused_harnesses = frozenset({"codex", "gemini"})
    dispatcher.reconcile_jobs()
    wait = decisions(queue, original.id)[1][2]
    assert decisions(queue, original.id) == [
        ("queue-decision", 104.0, ELIGIBLE),
        ("queue-decision", 105.0, wait),
        ("queue-decision-last", 105.0, wait),
    ]
    assert dispatcher._eligible_at == {}


@pytest.mark.parametrize("when", ["between-passes", "mid-check"])
def test_a_claim_after_an_eligible_check_records_nothing(rig, monkeypatch, when):
    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)
    dispatcher.reconcile_jobs()
    assert dispatcher._eligible_at == {original.id: ("codex", 100.0)}
    now[0] += 1
    if when == "between-passes":
        assert queue.claim("codex").id == original.id
    else:
        placeability = JobsMixin._harness_placeability
        claimed = []

        def claiming(self, *args):
            if not claimed:
                claimed.append(queue.claim("codex"))
            return placeability(self, *args)

        monkeypatch.setattr(JobsMixin, "_harness_placeability", claiming)
    dispatcher.refused_harnesses = frozenset({"codex", "gemini"})
    for _ in range(2):
        dispatcher.reconcile_jobs()
        now[0] += 1

    assert decisions(queue, original.id) == []
    assert [(job.id, job.state, job.request.recipient) for job in jobs(queue)] == [
        (original.id, "running", "codex"),
    ]
    assert cancellations(queue) == []
    assert dispatcher._eligible_at == {}

    queue.release(original.id, owner="codex")
    dispatcher.reconcile_jobs()
    assert [(event, detail.split(" ")[0]) for event, _, detail in decisions(queue, original.id)] == [
        ("queue-decision", "wait"), ("queue-decision-last", "wait"),
    ]


def _exhausted_after_checks(tmp_path, monkeypatch, branch, *, checks):
    dispatcher, queue, now, roles = _rig(tmp_path, monkeypatch)
    logged = []
    dispatcher.log = logged.append
    roles["review"] = REVIEW_POOL[:3] if branch == "reroute" else REVIEW_POOL[:2]
    connect = queue.connect
    dispatcher._connect = lambda: _FaultyDecisionConnection(
        connect(), failing="INSERT INTO job_events", value=ELIGIBLE,
    )
    original = codex_review(queue)
    for _ in range(3):
        if checks:
            dispatcher.reconcile_jobs()
        now[0] += 1
    exhaust(dispatcher, queue, original, "lane", now[0])
    dispatcher.reconcile_jobs()
    return queue, original, logged


@pytest.mark.parametrize("branch", ["wait", "reroute"])
def test_a_failed_eligible_record_leaves_scheduling_unchanged(tmp_path, monkeypatch, branch):
    with monkeypatch.context() as patch:
        twin, twin_original, _ = _exhausted_after_checks(
            tmp_path / "twin", patch, branch, checks=False,
        )
        expected = _timeline(twin, [twin_original])
    queue, original, logged = _exhausted_after_checks(tmp_path / "run", monkeypatch, branch, checks=True)

    assert _timeline(queue, [original]) == expected
    assert decisions(queue, original.id) == []
    assert [line.split(": ", 1)[1] for line in logged if "queue-decision" in line] == [
        "queue-decision unavailable: OperationalError",
    ]
    if branch == "reroute":
        [successor] = jobs(queue)[1:]
        assert (successor.request.recipient, successor.dedupe_key) == ("gemini", f"failover:{original.id}")
        route = _routing(successor)
        writer = family_for(route["builder"], route["builder_model"])[0]
        assert writer == "anthropic" != family_for(route["reviewer"], route["reviewer_model"])[0]
    else:
        assert [(job.id, job.state) for job in jobs(queue)] == [(original.id, "queued")]


def _basis_arm(tmp_path, monkeypatch, arm):
    dispatcher, queue, now, roles = _rig(tmp_path, monkeypatch)
    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)
    headroom(queue, "codex", 1.0, now[0])
    headroom(queue, "gemini", 1.0, now[0])
    dispatcher.reconcile_jobs()
    assert [(job.id, job.state) for job in jobs(queue)] == [(original.id, "queued")]
    if arm == "refresh":
        now[0] += 60
        headroom(queue, "gemini", 0.943, now[0])
    else:
        now[0] += 3601
        headroom(queue, "codex", 1.0, now[0])
    dispatcher.reconcile_jobs()
    return dispatcher, queue, now, original


REROUTED = "reroute source=quota-or-account-limit claude=writer-independence gemini=chosen"


def test_reroute_basis_tells_a_fresh_refresh_from_an_expired_reading(tmp_path, monkeypatch):
    found = {}
    for arm in ("refresh", "expired"):
        with monkeypatch.context() as patch:
            _, queue, _, original = _basis_arm(tmp_path / arm, patch, arm)
        cancelled, successor = jobs(queue)
        assert (cancelled.state, successor.request.recipient, successor.dedupe_key) == (
            "cancelled", "gemini", f"failover:{original.id}",
        )
        found[arm] = [detail for _, _, detail in decisions(queue, original.id)]

    wait = "wait source=quota-or-account-limit claude=writer-independence gemini=quota-or-account-limit"
    assert found == {
        "refresh": [wait, wait, f"{REROUTED} basis=fresh-headroom"],
        "expired": [wait, wait, f"{REROUTED} basis=no-fresh-reading"],
    }


@pytest.mark.parametrize(("used", "placeable"), [(0.96, True), (1.0, False)])
def test_default_floor_places_four_percent_and_holds_zero(rig, used, placeable):
    from lib.device_pool import DevicePool

    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)
    lane_limited(queue, "codex", now[0])
    headroom(queue, "gemini", used, now[0])

    with queue.connect() as connection:
        loads = dispatch_jobs.account_loads(connection, dispatcher.devices.config, now[0])
    assert ("gemini-default" in loads.held) is not placeable

    dispatcher.reconcile_jobs()

    if placeable:
        assert [job.request.recipient for job in jobs(queue)] == ["codex", "gemini"]
        claimed = DevicePool(queue, dispatcher.devices.config).claim("gemini")
        assert claimed is not None and claimed[1].account == "gemini-default"
    else:
        assert [(job.id, job.state) for job in jobs(queue)] == [(original.id, "queued")]


@pytest.mark.parametrize(("used", "rerouted"), [(0.95, True), (0.950001, False), (1.0, False)])
def test_exactly_the_floor_reroutes_and_just_below_waits(rig, used, rerouted):
    dispatcher, queue, now, roles = rig
    dispatcher.devices.config = replace(dispatcher.devices.config, headroom_floor=0.05)
    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)
    lane_limited(queue, "codex", now[0])
    headroom(queue, "gemini", used, now[0])

    with queue.connect() as connection:
        loads = dispatch_jobs.account_loads(connection, dispatcher.devices.config, now[0])
    assert ("gemini-default" in loads.held) is not rerouted

    dispatcher.reconcile_jobs()

    left = round(1 - used, 6)
    if used != 1.0:
        assert (round(left * 100), round(used * 100)) == (5, 95)
    [(_, _, detail), *_] = decisions(queue, original.id)
    if rerouted:
        assert detail == f"{REROUTED} basis=fresh-headroom"
        assert [job.request.recipient for job in jobs(queue)] == ["codex", "gemini"]
    else:
        assert detail == (
            "wait source=quota-or-account-limit claude=writer-independence gemini=quota-or-account-limit"
        )
        assert [(job.id, job.state) for job in jobs(queue)] == [(original.id, "queued")]


def _second_gemini_account(dispatcher, queue, now, monkeypatch):
    dispatcher.devices.config = replace(
        dispatcher.devices.config,
        accounts=(Account("gemini-second", "gemini", signed_in_on=frozenset({"gemini"})),),
    )
    headroom(queue, "gemini", 0.10, now)


def _offer_raises(dispatcher, queue, now, monkeypatch):
    def broken(*args):
        raise RuntimeError("offer broke")

    monkeypatch.setattr("lib.dispatch.jobs.offered", broken)
    headroom(queue, "gemini", 0.10, now)


@pytest.mark.parametrize(("arrange", "basis"), [
    (_second_gemini_account, "mixed"),
    (_offer_raises, "unknown"),
])
def test_mixed_and_unavailable_basis_are_honest(rig, monkeypatch, arrange, basis):
    dispatcher, queue, now, roles = rig
    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)
    lane_limited(queue, "codex", now[0])
    arrange(dispatcher, queue, now[0], monkeypatch)

    dispatcher.reconcile_jobs()

    assert [job.request.recipient for job in jobs(queue)] == ["codex", "gemini"]
    assert cancellations(queue) == [(original.id, "rerouted-exhausted-harness")]
    assert decisions(queue, original.id) == [("queue-decision", now[0], f"{REROUTED} basis={basis}")]


def _counted(monkeypatch):
    calls = dict.fromkeys(("account_loads", "placement_blocked", "harness_placeable", "stored"), 0)
    for owner, name in (
        (dispatch_jobs, "account_loads"), (dispatch_jobs, "placement_blocked"),
        (dispatch_jobs, "harness_placeable"), (usage_readings, "stored"),
    ):
        def counting(*args, _name=name, _real=getattr(owner, name), **kwargs):
            calls[_name] += 1
            return _real(*args, **kwargs)

        monkeypatch.setattr(owner, name, counting)
    return calls


def _wait_then_reroute(tmp_path, monkeypatch):
    dispatcher, queue, now, roles = _rig(tmp_path, monkeypatch)
    roles["review"] = REVIEW_POOL[:3]
    original = codex_review(queue)
    lane_limited(queue, "codex", now[0], until=10_000)
    headroom(queue, "gemini", 1.0, now[0])
    calls = _counted(monkeypatch)
    for _ in range(2):
        dispatcher.reconcile_jobs()
        now[0] += 1
    headroom(queue, "gemini", 0.10, now[0])
    for _ in range(2):
        dispatcher.reconcile_jobs()
        now[0] += 1
    return queue, original, calls


def test_basis_adds_no_probes_and_keeps_parity(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(dispatch_jobs._Placeability, "basis", lambda self, harness: "unknown")
        twin, twin_original, twin_calls = _wait_then_reroute(tmp_path / "twin", patch)
        expected = _timeline(twin, [twin_original])
    queue, original, calls = _wait_then_reroute(tmp_path / "run", monkeypatch)

    assert calls == twin_calls and all(calls.values())
    assert _timeline(queue, [original]) == expected
    [successor] = jobs(queue)[1:]
    assert (successor.request.recipient, successor.dedupe_key) == ("gemini", f"failover:{original.id}")
    route = _routing(successor)
    writer = family_for(route["builder"], route["builder_model"])[0]
    assert writer == "anthropic" != family_for(route["reviewer"], route["reviewer_model"])[0]
    assert decisions(queue, original.id)[-1][2] == f"{REROUTED} basis=fresh-headroom"
    assert decisions(twin, twin_original.id)[-1][2] == f"{REROUTED} basis=unknown"


def test_dispatch_guards_and_account_held_read_live_headroom_floor_without_restart(
    tmp_path, monkeypatch
):
    machines = tmp_path / "machines.yml"
    base_yaml = (
        "devices:\n"
        "  - name: claude\n"
        "    local: true\n"
        "    slot_max: 1\n"
        "    harnesses: {claude: claude-bot}\n"
    )
    machines.write_text(base_yaml, encoding="utf-8")
    os.utime(machines, ns=(10**18, 10**18))
    loaded, findings = load_machines_yml(machines)
    assert loaded is not None, findings

    dispatcher, queue, now, _ = _rig(tmp_path, monkeypatch)
    pool = DevicePool(queue, loaded, machines_path=machines)
    with queue.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        live_settings.adopted(connection, machines)
        connection.commit()
    dispatcher.devices = SimpleNamespace(config=loaded, pool=pool, reconcile=lambda *_: None)
    headroom(queue, "claude", 0.96, now[0])
    queued = enqueue(queue, "build", recipient="claude")
    tracked = ticket()

    guards_before = dispatcher._guards(tracked)
    assert guards_before is not None and not guards_before("claude").usage_held
    assert not dispatcher._account_held()(queued)

    machines.write_text("headroom_floor: 0.05\n" + base_yaml, encoding="utf-8")
    os.utime(machines, ns=(10**18 + 10**9, 10**18 + 10**9))

    guards_after = dispatcher._guards(tracked)
    assert guards_after is not None and guards_after("claude").usage_held
    assert dispatcher._account_held()(queued)
