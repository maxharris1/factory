import hashlib
import json
import os
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from lib import queue
from lib.dispatch.types import (
    CIResult,
    Comment,
    LabelEvent,
    RetryableStateError,
    ShipError,
    ShipRequest,
    VerifiedPinStaleError,
)
from lib.dispatcher import Dispatcher, ReviewShipper
from lib.factory_md import HoldConfig
from lib.feeder import Feeder, runner
from lib.feeder.runner import VerifiedPins
from lib.feeder_gates import Progress, Ref, RefStatus, blocker_waits
from lib.queue import JobRequest, SQLiteJobQueue, factory_review_evidence
from lib.verified_dependency import (
    CheckSnapshot,
    ChecksSnapshot,
    ContractArtifactSnapshot,
    PullRequestSnapshot,
    ReadEnvelope,
    ReviewRecord,
    TrackerStateSnapshot,
    TrustedReviewStateMapping,
    VerifiedDependencyEvidence,
    VerifiedDependencyPolicy,
    VerifiedDependencyResult,
    evaluate_verified_dependency,
)
from tests.qa_support import REPO, TICKET, Harness, evidence_verdict, qa_config, qa_report, ready, scenarios, verdict
from tests.merge_queue_support import Board
from tests.test_dispatcher import (
    READY,
    TRUSTED_LOGINS,
    VERDICT,
    FakeGrokDelivery,
    FakeReviewActions,
    comment,
    factory as factory_config,
    ticket,
)
from tests.test_feeder import (
    FACTORY_MD,
    GITHUB_ORCH,
    LINEAR_FACTORY_MD,
    LINEAR_ORCH,
    TEMPLATE,
    FakeGitHub,
    FakeLinear,
    context_for,
    issue,
    linear_issue,
    machines,
    orch_config,
    rows,
)

NOW = 1000.0
HEAD, BASE, OTHER = "a" * 40, "b" * 40, "c" * 40
READ = ReadEnvelope(read_at=NOW - 10)
PR = PullRequestSnapshot("Org/Repo", 42, "open", False, "main", BASE, HEAD, NOW - 500, READ, author="max")
CONTENT = b"approved contract"
DIGEST = "sha256:" + hashlib.sha256(CONTENT).hexdigest()
POLICY = VerifiedDependencyPolicy(
    dependency=Ref("linear", "org/repo", "TEAM-7"),
    mode="verified-review-head",
    authorized=True,
    state_mapping=TrustedReviewStateMapping("project", "review", team_id="team"),
    expected_pr_repo="org/repo",
    expected_pr_number=42,
    expected_base_ref="main",
    expected_source_sha=HEAD,
    expected_base_sha=BASE,
    required_checks=("ci",),
    expected_artifact_id="contract",
)
TRUSTED = {"factory-login": frozenset({"claude-bot", "codex-bot"})}
FAMILIES = {"claude-bot": "anthropic", "codex-bot": "openai", "cursor-bot": "anthropic"}
APPROVE = f"<!-- orch:v1 kind=verdict from=codex-bot role=reviewer verdict=APPROVE head={HEAD} -->\nApproved."
REVISE = f"<!-- orch:v1 kind=verdict from=codex-bot role=reviewer verdict=REVISE head={HEAD} -->\nChange this."
APPROVAL = Comment("c-approve", "factory-login", APPROVE, NOW - 100)


class Factory:
    def __init__(self, path: Path):
        self.queue = SQLiteJobQueue(path, clock=lambda: NOW - 200)
        Dispatcher(
            path, self.queue, trusted_logins=TRUSTED_LOGINS,
            review_actions=FakeReviewActions(), grok_delivery=FakeGrokDelivery(),
        )

    def job(self, action, recipient, handoff, *, pr="42", head=HEAD, base=BASE, repo="Org/Repo", **detail):
        detail = {"action": action, "pr_number": pr, **detail}
        if base is not None:
            detail["base_sha"] = base
        request = JobRequest(repo, "TEAM-7", action, recipient, "source", 60, head=head, detail=json.dumps(detail))
        job = self.queue.enqueue(request, dedupe_key=f"{action}:{recipient}:{handoff}:{pr}:{repo}")
        claimed = self.queue.claim(recipient)
        assert claimed is not None and claimed.id == job.id
        self.queue.finish(job.id, owner=recipient, handoff_comment_id=handoff)

    def hold_accepted(self, comment_id="c-approve"):
        with self.queue.connect() as connection:
            connection.execute("INSERT INTO verdict_acceptances VALUES ('org/repo', 'TEAM-7', ?, 1)", (comment_id,))

    def shipped(self, status="completed", outcome="handed-off"):
        with self.queue.connect() as connection:
            connection.execute(
                "INSERT INTO ship_intents VALUES ('org/repo', 'TEAM-7', 'c-approve', ?, 'handoff', ?, NULL, NULL)",
                (HEAD, status),
            )
            connection.execute(
                "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES ('org/repo', 'TEAM-7', 'handed-off')"
            )
            connection.execute(
                "INSERT INTO handoff_approvals VALUES ('org/repo', 'TEAM-7', 'c-approve', ?, 1)", (HEAD,)
            )
            if outcome is not None:
                connection.execute(
                    "INSERT INTO handled_comments (repo, ticket_id, comment_id, outcome) "
                    "VALUES ('org/repo', 'TEAM-7', 'c-approve', ?)",
                    (outcome,),
                )

    def evaluate(self, *comments, native=(), families=FAMILIES, trusted=TRUSTED):
        return evaluate(
            self.queue, "TEAM-7", PR, comments, now=NOW, native=native, families=families, trusted=trusted
        )


def evidence_for(queue, ticket_id, pull_request, comments, *, native=(), families=FAMILIES, trusted=TRUSTED):
    read = pull_request.read
    with queue.connect() as connection:
        before = connection.total_changes
        pull_request, reviews = factory_review_evidence(
            connection, ticket_id=ticket_id, pull_request=pull_request, comments=comments, read=read,
            trusted_logins=trusted, families=families, native_reviews=native,
        )
        assert connection.total_changes == before
    return VerifiedDependencyEvidence(
        tracker=TrackerStateSnapshot("project", "team", "review", "Ready for Review", "started", read),
        pull_request=pull_request,
        reviews=reviews,
        checks=ChecksSnapshot((CheckSnapshot("ci", "completed", "success", HEAD, BASE),), read),
        contract_artifact=ContractArtifactSnapshot("contract", True, DIGEST, CONTENT, HEAD, BASE, read),
    )


def evaluate(queue, ticket_id, pull_request, comments, *, now, **identities):
    evidence = evidence_for(queue, ticket_id, pull_request, comments, **identities)
    policy = replace(POLICY, expected_pr_repo=pull_request.repo.lower(), expected_pr_number=pull_request.number)
    return evaluate_verified_dependency(policy, evidence, now=now)


@pytest.fixture
def factory(tmp_path):
    made = Factory(tmp_path / "orch.db")
    made.job("build", "claude", "c-ready")
    return made


def test_handled_factory_approval_satisfies_evaluator_without_native_approval(factory):
    factory.job("review", "codex", "c-approve")
    factory.shipped()
    assert factory.evaluate(APPROVAL) == VerifiedDependencyResult(
        True, "verified-review-head", source_sha=HEAD, base_sha=BASE, pr_number=42, artifact_digest=DIGEST,
        verified_policy=POLICY,
    )


@pytest.mark.parametrize(
    "job,comment",
    [
        pytest.param({}, replace(APPROVAL, body="Approved, ship it."), id="plain-comment"),
        pytest.param(None, APPROVAL, id="no-registered-job"),
        pytest.param({"pr": "43"}, APPROVAL, id="unrelated-green-review-job"),
        pytest.param({"repo": "org/other"}, APPROVAL, id="review-job-in-another-repo"),
        pytest.param({"action": "build"}, APPROVAL, id="unrelated-green-build-job"),
        pytest.param({"recipient": "gemini"}, APPROVAL, id="another-bots-job"),
        pytest.param({"handoff": "c-else"}, APPROVAL, id="job-with-another-handoff"),
        pytest.param({}, replace(APPROVAL, author="stranger"), id="unauthenticated-author"),
        pytest.param({}, replace(APPROVAL, edited_at=NOW - 50), id="edited"),
        pytest.param({"base": None}, APPROVAL, id="missing-base"),
        pytest.param({"base": BASE[:12]}, APPROVAL, id="short-base"),
        pytest.param({"head": OTHER}, APPROVAL, id="job-for-another-head"),
        pytest.param({}, replace(APPROVAL, body=APPROVE.replace(HEAD, HEAD[:12])), id="short-head"),
        pytest.param({}, replace(APPROVAL, body=APPROVE.replace("role=reviewer", "role=builder")), id="builder-role"),
        pytest.param(
            {"source": "qa-evidence"},
            replace(APPROVAL, body=APPROVE.replace(" head=", " check=qa-evidence head=")),
            id="qa-evidence-check",
        ),
    ],
)
def test_factory_approval_cannot_be_substituted(factory, job, comment):
    if job is not None:
        factory.job(**{"action": "review", "recipient": "codex", "handoff": "c-approve", **job})
    factory.shipped()
    factory.hold_accepted()
    assert factory.evaluate(comment).reason_code == "missing-approval"


@pytest.mark.parametrize("status", [None, "pending", "failed"])
def test_unhandled_factory_approval_is_missing(factory, status):
    factory.job("review", "codex", "c-approve")
    if status is not None:
        factory.shipped(status)
    assert factory.evaluate(APPROVAL).reason_code == "missing-approval"


@pytest.mark.parametrize("outcome", [None, "rejected-approve-writer", "superseded-hold-changes"])
def test_shipped_approval_needs_a_standing_handled_outcome(factory, outcome):
    factory.job("review", "codex", "c-approve")
    factory.shipped(outcome=outcome)
    assert factory.evaluate(APPROVAL).reason_code == "missing-approval"


@pytest.mark.parametrize("state,reason", [
    ("merge-queue", None), ("updating", None), ("waiting-external", "missing-approval"), ("fixing", "missing-approval"),
])
def test_recorded_approval_stands_only_while_its_ship_does(factory, state, reason):
    factory.job("review", "codex", "c-approve")
    factory.shipped()
    with factory.queue.connect() as connection:
        connection.execute("UPDATE ticket_state SET workflow_state = ?, approve_comment_id = 'c-approve'", (state,))
    assert factory.evaluate(APPROVAL).reason_code == reason


def test_acceptance_history_alone_is_missing(factory):
    factory.job("review", "codex", "c-approve")
    factory.hold_accepted()
    assert factory.evaluate(APPROVAL).reason_code == "missing-approval"


@pytest.mark.parametrize("table", ["handled_comments", "ship_intents", "handoff_approvals"])
def test_queue_without_a_dispatcher_table_handles_nothing(factory, table):
    factory.job("review", "codex", "c-approve")
    factory.shipped()
    with factory.queue.connect() as connection:
        connection.execute(f"DROP TABLE {table}")
    assert factory.evaluate(APPROVAL).reason_code == "missing-approval"


@pytest.mark.parametrize("moved", [{"base": OTHER}, {"head": OTHER}])
def test_factory_approval_of_another_revision_is_stale(factory, moved):
    factory.job("review", "codex", "c-approve", **moved)
    factory.shipped()
    approval = replace(APPROVAL, body=APPROVE.replace(HEAD, moved.get("head", HEAD)))
    assert factory.evaluate(approval).reason_code == "stale-evidence"


NATIVE_CHANGES = ReviewRecord("human", "CHANGES_REQUESTED", HEAD, BASE, NOW - 150)


@pytest.mark.parametrize(
    "native,body,edited_at",
    [
        pytest.param((NATIVE_CHANGES,), None, None, id="native"),
        pytest.param((), REVISE, None, id="factory-revise"),
        pytest.param((), REVISE.replace("REVISE", "BLOCKED"), None, id="factory-blocked"),
        pytest.param((), REVISE, NOW - 40, id="edited-factory-revise"),
    ],
)
def test_outstanding_changes_requested_blocks(factory, native, body, edited_at):
    factory.job("review", "codex", "c-approve")
    factory.shipped()
    comments = [APPROVAL]
    if body is not None:
        factory.job("review", "codex", "c-revise", base=None)
        comments.append(Comment("c-revise", "factory-login", body, NOW - 50, edited_at=edited_at))
    assert factory.evaluate(*comments, native=native).reason_code == "changes-requested"


def test_later_factory_approval_clears_the_same_reviewers_revise(factory):
    factory.job("review", "codex", "c-revise")
    factory.job("review", "codex", "c-approve")
    factory.shipped()
    revise = Comment("c-revise", "factory-login", REVISE, NOW - 150)
    assert factory.evaluate(APPROVAL, revise).satisfied


@pytest.mark.parametrize("action", ["build", "fix", "update-from-main"])
@pytest.mark.parametrize("writer", ["codex", "cursor"])
def test_factory_approval_requires_independent_reviewer(factory, action, writer):
    factory.job(action, writer, "c-written")
    factory.job("review", "codex", "c-approve")
    factory.shipped()
    families = {**FAMILIES, "cursor-bot": "openai"}
    assert factory.evaluate(APPROVAL, families=families).reason_code == "self-review"


@pytest.mark.parametrize("unknown,reason", [("codex-bot", "self-review"), ("claude-bot", "incomplete-read")])
def test_unknown_family_fails_closed(factory, unknown, reason):
    factory.job("review", "codex", "c-approve")
    factory.shipped()
    families = {bot: family for bot, family in FAMILIES.items() if bot != unknown}
    assert factory.evaluate(APPROVAL, families=families).reason_code == reason


GO_BUILD = "<!-- orch:v1 kind=go from=grok-bot role=orchestrator state=building -->\nChange this first.\n"
OK = f"<!-- orch:v1 kind=ok head={HEAD} -->\nOK.\n"
HOLD = "factory:hold"


def approved_run(tmp_path, *, gate=None, finish_line="ready-for-review", labels=(), before_build=None):
    """A Harness whose claude build and codex APPROVE v1 went through the real dispatcher."""
    qa = None if gate is None else qa_config(gate=gate)
    run = Harness(tmp_path, qa, ship="handoff")
    base = run.thread.base
    run.thread.base = replace(
        base,
        factory=replace(
            base.factory, finish_line=finish_line, hold=HoldConfig(label=HOLD, approver="maxharris1", paths=())
        ),
        labels=labels,
        changed_files=("lib/server.py",),
        label_events=(),
        mergeable=True,
        mergeable_state="clean",
    )
    if before_build is not None:
        before_build(run)
    enqueue_build(run, "claude")
    run.finish("claude", "r1")
    run.post("r1", ready(HEAD, body="" if gate is None else scenarios("qa-1")), head=HEAD)
    run.poll()
    run.finish("codex", "v1")
    with run.queue.connect() as connection:
        connection.execute(
            "UPDATE jobs SET detail = json_set(detail, '$.base_sha', ?) WHERE action = 'review'", (BASE,)
        )
    run.post("v1", verdict(HEAD, "APPROVE"))
    run.poll()
    return run


def enqueue_build(run, recipient):
    detail = json.dumps({"action": "build", "pr_number": "812"})
    request = JobRequest(REPO, TICKET, "build", recipient, "go-1", 5400, detail=detail)
    return run.queue.enqueue(request, dedupe_key=f"build:{recipient}")


def evaluate_run(run):
    now = run.now[0]
    pull_request = replace(PR, repo=REPO, number=812, updated_at=now - 1, read=ReadEnvelope(read_at=now))
    trusted = {"maxharris1": frozenset({"claude-bot", "codex-bot"})}
    result = evaluate(run.queue, TICKET, pull_request, run.thread.comments, now=now, trusted=trusted)
    return "satisfied" if result.satisfied else result.reason_code


def outcome(run, comment_id):
    rows = run.rows("SELECT outcome FROM handled_comments WHERE comment_id = ?", comment_id)
    return rows[0][0] if rows else None


def workflow_state(run):
    return run.rows("SELECT workflow_state FROM ticket_state")[0][0]


def test_held_approval_counts_only_after_its_ok(tmp_path):
    run = approved_run(tmp_path, labels=(HOLD,))
    assert (workflow_state(run), outcome(run, "v1")) == ("awaiting-ok", None)
    assert evaluate_run(run) == "missing-approval"

    run.post("ok-1", OK)
    run.poll(2)
    assert (workflow_state(run), outcome(run, "v1")) == ("handed-off", "handed-off")
    assert evaluate_run(run) == "satisfied"


def test_held_approval_stays_missing_after_the_owner_requests_changes(tmp_path):
    run = approved_run(tmp_path, labels=(HOLD,))
    run.post("go-2", GO_BUILD)
    run.poll()
    assert outcome(run, "v1") == "superseded-hold-changes"
    assert evaluate_run(run) == "missing-approval"


def test_handed_off_approval_ends_when_the_owner_reopens_the_work(tmp_path):
    run = approved_run(tmp_path)
    assert (workflow_state(run), evaluate_run(run)) == ("handed-off", "satisfied")
    run.post("go-2", GO_BUILD)
    run.poll(12)
    assert (workflow_state(run), outcome(run, "v1")) == ("fixing", "handed-off")
    assert evaluate_run(run) == "missing-approval"


def test_approval_held_in_the_merge_queue_is_missing(tmp_path):
    run = approved_run(tmp_path, finish_line="merge")
    assert (workflow_state(run), outcome(run, "v1")) == ("merge-queue", "merge-queue")
    assert evaluate_run(run) == "satisfied"

    event = LabelEvent("1", "labeled", HOLD, "maxharris1", run.now[0])
    run.thread.base = replace(run.thread.base, labels=(HOLD,), label_events=(event,))
    run.thread.fresh_ticket = lambda ref: run.thread.snapshot()
    run.poll()
    assert run.rows("SELECT workflow_state, queue_hold_head FROM ticket_state") == [("merge-queue", HEAD)]
    assert evaluate_run(run) == "missing-approval"


def test_a_build_rerouted_before_its_claim_leaves_no_writer(tmp_path):
    def reroute(run):
        run.queue.cancel(enqueue_build(run, "codex").id, "rerouted-exhausted-harness")

    run = approved_run(tmp_path, before_build=reroute)
    assert (outcome(run, "v1"), evaluate_run(run)) == ("handed-off", "satisfied")


def test_a_claimed_build_makes_its_harness_a_writer(factory):
    factory.job("review", "codex", "c-approve")
    factory.shipped()
    factory.queue.enqueue(JobRequest("Org/Repo", "TEAM-7", "fix", "codex", "source", 60), dedupe_key="fix")
    assert factory.evaluate(APPROVAL).satisfied
    assert factory.queue.claim("codex") is not None
    assert factory.evaluate(APPROVAL).reason_code == "self-review"


@pytest.mark.parametrize("decision,recorded", [
    ("REVISE", "evidence-check-revise-reported"), ("BLOCKED", "evidence-check-blocked"),
])
def test_report_only_evidence_feedback_leaves_the_approval_standing(tmp_path, decision, recorded):
    run = approved_run(tmp_path, gate="report")
    run.post("q1", qa_report(HEAD, "PASS", body="Evidence: https://evidence.example/run/q1\n"))
    run.finish("qa", "q1")
    run.poll(12)
    assert evaluate_run(run) == "satisfied"

    run.finish("codex", "e1")
    run.post("e1", evidence_verdict(HEAD, verdict_=decision, body="1. [blocking] f-1. Rule: QA. Missing shot.\n"))
    run.poll(12)
    assert outcome(run, "e1") == recorded
    assert evaluate_run(run) == "satisfied"


def test_blocking_evidence_revise_still_blocks(factory):
    factory.job("review", "codex", "c-approve")
    factory.shipped()
    factory.job("review", "codex", "c-revise", source="qa-evidence")
    body = REVISE.replace(" head=", " check=qa-evidence head=")
    revise = Comment("c-revise", "factory-login", body, NOW - 50)
    assert factory.evaluate(APPROVAL, revise).reason_code == "changes-requested"


REQUEST = queue.JobRequest("Org/Repo", "42", "build", "codex", "1", 600)
EDGE = ("org/repo", "42", "DEP-1")
PIN = queue.VerifiedPin(
    repo="ORG/Repo", ticket_id="42", blocker="DEP-1", consumer="DEP-2",
    pr_repo="org/repo", pr_number=37, source_sha="a" * 40, base_sha="b" * 40,
    artifact_digest="sha256:" + "c" * 64, decided_at=9, checked_at=10, fresh_until=20,
)


@pytest.fixture
def jobs(tmp_path):
    jobs = queue.SQLiteJobQueue(tmp_path / "queue.db", clock=lambda: 12)
    jobs.enqueue(REQUEST, dedupe_key="job")
    with jobs.connect() as db:
        queue.stamp_pin(db, PIN, at=10)
    return jobs


def stale(db):
    queue.mark_pin_stale(db, *EDGE, at=11, stage="recheck", reason_code="moved-head")


def events(db):
    rows = db.execute(
        "SELECT id, repo, ticket_id, blocker, at, stage, outcome, reason_code "
        "FROM verified_pin_events ORDER BY id"
    )
    return [tuple(row) for row in rows]


def test_mark_stale_appends_event_and_keeps_history(jobs):
    with jobs.connect() as db:
        intake = events(db)
        assert intake == [(1, *EDGE, 10, "intake", "fresh", None)]
        stale(db)
        assert events(db) == [*intake, (2, *EDGE, 11, "recheck", "stale", "moved-head")]
        row = db.execute("SELECT * FROM verified_pins").fetchone()
        assert dict(row) == {**asdict(PIN), "repo": "org/repo", "state": "stale"}


def test_stale_pin_refuses_claim(jobs):
    with jobs.connect() as db:
        stale(db)
        queue.stamp_pin(db, replace(PIN, blocker="DEP-3"), at=12)
    assert jobs.claim("codex") is None
    with jobs.connect() as db:
        assert db.execute("SELECT state FROM jobs").fetchone()[0] == "queued"


def test_expired_pin_refuses_claim(jobs):
    jobs.clock = lambda: 20
    assert jobs.claim("codex") is None


def test_stale_pin_allows_driver_wake(jobs):
    wake = jobs.enqueue(replace(REQUEST, action="blocked", recipient="grok"), dedupe_key="wake")
    with jobs.connect() as db:
        stale(db)
    assert jobs.claim("codex") is None
    assert jobs.claim("grok").id == wake.id
    released = jobs.release(wake.id, owner="grok")
    jobs.clock = lambda: 620
    assert jobs.mark_timed_out(released)


@pytest.mark.parametrize("reason", ["expired", "stale"])
def test_pin_hold_prevents_queued_timeout(tmp_path, reason):
    jobs = queue.SQLiteJobQueue(tmp_path / "queue.db", clock=lambda: 10)
    job = jobs.enqueue(REQUEST, dedupe_key="job")
    other = jobs.enqueue(replace(REQUEST, repo="other/repo", recipient="claude"), dedupe_key="other")
    with jobs.connect() as db:
        pin = PIN if reason == "expired" else replace(PIN, fresh_until=700)
        queue.stamp_pin(db, pin, at=10)
        if reason == "stale":
            stale(db)
    jobs.clock = lambda: 620
    assert jobs.claim("codex") is None
    assert not jobs.mark_timed_out(job)
    assert jobs.mark_timed_out(other)
    assert jobs.outstanding() == (job,)
    with jobs.connect() as db:
        rows = db.execute("SELECT job_id FROM job_events WHERE event = 'timed-out'")
        assert [row[0] for row in rows] == [other.id]


def test_pin_expiry_does_not_protect_running_job_from_timeout(jobs):
    running = jobs.claim("codex")
    jobs.clock = lambda: 620
    assert jobs.mark_timed_out(running)


def test_fresh_pin_claims(jobs):
    assert jobs.claim("codex").request == REQUEST


def test_refresh_never_revives_stale_pin(jobs):
    with jobs.connect() as db:
        assert queue.refresh_pin(db, *EDGE, checked_at=11, fresh_until=30)
        assert not queue.pinned_blocked(db, 25)
        assert events(db)[-1] == (2, *EDGE, 11, "recheck", "refreshed", None)
        stale(db)
        history = events(db)
        assert not queue.refresh_pin(db, *EDGE, checked_at=12, fresh_until=40)
        assert events(db) == history
        assert queue.pinned_blocked(db, 12) == {EDGE[:2]}
        queue.stamp_pin(db, replace(PIN, source_sha="d" * 40, decided_at=12), at=12)
        assert events(db) == [*history, (4, *EDGE, 12, "intake", "fresh", None)]
        assert db.execute("SELECT source_sha FROM verified_pins").fetchone()[0] == "d" * 40
    assert jobs.claim("codex").request == REQUEST


@pytest.mark.parametrize("venue", [None, "local", "cloud"])
def test_stale_pin_hidden_from_every_claim_path(jobs, venue):
    jobs.enqueue(replace(REQUEST, detail='{"venue":"cloud"}'), dedupe_key="cloud")
    with jobs.connect() as db:
        assert queue.claim_order(db, "codex", now=10, venue=venue)
        stale(db)
        assert not queue.claim_order(db, "codex", now=12, venue=venue)


def test_restart_without_recheck_refuses_claim_after_expiry(jobs):
    restarted = queue.SQLiteJobQueue(jobs.path, clock=lambda: 19)
    claimed = restarted.claim("codex")
    assert claimed.request == REQUEST
    restarted.release(claimed.id, owner="codex")
    restarted.clock = lambda: 21
    assert restarted.claim("codex") is None
    with restarted.connect() as db:
        assert events(db) == [(1, *EDGE, 10, "intake", "fresh", None)]


def test_unpinned_jobs_claim_exactly_as_before(tmp_path):
    def claims(name, with_pin):
        jobs = queue.SQLiteJobQueue(tmp_path / name, clock=lambda: 12)
        jobs.enqueue(replace(REQUEST, ticket_id="43", action="plan"), dedupe_key="start")
        jobs.enqueue(replace(REQUEST, repo="other/repo", action="fix"), dedupe_key="finish")
        if with_pin:
            with jobs.connect() as db:
                queue.stamp_pin(db, PIN, at=10)
                stale(db)
        return [job.dedupe_key for job in iter(lambda: jobs.claim("codex"), None)]

    assert claims("baseline", False) == claims("pinned", True) == ["finish", "start"]


def test_initialize_on_existing_db_adds_pin_tables(jobs):
    with jobs.connect() as db:
        db.execute("DROP TABLE verified_pins")
        db.execute("DROP TABLE verified_pin_events")
        assert queue.claim_order(db, "codex", now=21)
    reopened = queue.SQLiteJobQueue(jobs.path, clock=lambda: 12)
    with reopened.connect() as db:
        queue.stamp_pin(db, replace(PIN, ticket_id="43"), at=12)
        assert len(events(db)) == 1
    assert reopened.claim("codex").request == REQUEST


def test_invalid_pin_inputs_leave_no_writes(jobs):
    with jobs.connect() as db:
        with pytest.raises(queue.QueueError):
            queue.stamp_pin(db, replace(PIN, decided_at=float("nan")), at=12)
        with pytest.raises(queue.QueueError):
            queue.refresh_pin(db, *EDGE, checked_at=12, fresh_until=12)
        with pytest.raises(queue.QueueError):
            queue.refresh_pin(db, *EDGE, checked_at=12, fresh_until=float("inf"))
        for stage, reason in [("other", "expired"), ("claim", "private details"), ("claim", None)]:
            with pytest.raises(queue.QueueError):
                queue.mark_pin_stale(db, *EDGE, at=12, stage=stage, reason_code=reason)
        with pytest.raises(queue.QueueError):
            queue.pinned_blocked(db, float("nan"))
        assert db.total_changes == 0


CONSUMER_BASE = "d" * 40
UPSTREAM = POLICY.dependency
ENROLLED = Ref("linear", "org/repo", "TEAM-10")
PINNED = {(ENROLLED, UPSTREAM): POLICY}
FEATURES = ".claude/skills/verify-app/features"


class ConsumerGitHub(FakeGitHub):
    def branch_sha(self, repo, branch):
        return CONSUMER_BASE if branch in ("main", "dev") else super().branch_sha(repo, branch)


class Intake:
    def __init__(self, tmp_path, *consumers, tracker="linear", factory_md=None):
        tmp_path.mkdir(exist_ok=True)
        self.path = tmp_path
        self.db = tmp_path / "orch.db"
        self.now = [NOW]
        self.tracker = tracker
        self.factory_md = factory_md or {"linear": LINEAR_FACTORY_MD, "github": FACTORY_MD}[tracker]
        self.reads = []
        self.logs = []
        self.comments = [APPROVAL]
        self.change = lambda evidence: evidence
        factory = Factory(self.db)
        factory.job("build", "claude", "c-ready")
        factory.job("review", "codex", "c-approve")
        factory.shipped()
        self.queue = SQLiteJobQueue(self.db, clock=lambda: self.now[0])
        self.github, self.linear = ConsumerGitHub(), FakeLinear()
        if tracker == "linear":
            self.linear.issues = list(consumers)
        else:
            self.github.issues["org/repo"] = list(consumers)

    def read(self, pair, policy):
        self.reads.append(pair)
        self.now[0] += 1
        pull_request = replace(PR, read=ReadEnvelope(read_at=self.now[0]))
        return self.change(evidence_for(self.queue, "TEAM-7", pull_request, self.comments))

    def feeder(self, pins):
        orch = {
            "linear": LINEAR_ORCH.replace("acme/linear-app", "org/repo").replace(
                "    intake:\n", "    linear_ready_for_review: true\n    intake:\n"
            ),
            "github": GITHUB_ORCH.replace("owner/app", "org/repo"),
        }[self.tracker]
        return Feeder(
            self.queue, orch_config(self.path, orch), machines(self.path, box=4),
            github=self.github, linear=self.linear, factory_for=lambda project: context_for(self.factory_md),
            head=lambda: None, log=self.logs.append, verified_pins=pins,
        )

    def poll(self, pins):
        return [ref.ticket_id for ref in self.feeder(pins).feed_once().fed]

    def enroll(self, policies=PINNED):
        return self.poll(VerifiedPins(policies, self.read))

    def state(self, key):
        row = rows(self.db)[key]
        return row["state"], row["waiting_reason"]

    def pins(self):
        with self.queue.connect() as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM verified_pins")], events(connection)

    def published(self):
        comments = [comment.body for posted in self.linear.posted.values() for comment in posted]
        comments += [comment.body for posted in self.github.posted.values() for comment in posted]
        return "\n".join([*comments, *(pull["title"] + pull["body"] for pull in self.github.pulls.values())])


def consumer(key, *blockers, body=None):
    made = linear_issue(key)
    relation = tuple((blocker, "started") for blocker in blockers)
    return replace(made, repo="org/repo", blocked_by=relation, body=made.body if body is None else body)


def test_enrolled_edge_feeds_only_enrolled_consumer_and_stamps_pin(tmp_path):
    consumers = [consumer("TEAM-10", "TEAM-7"), consumer("TEAM-11", "TEAM-7")]
    intake = Intake(tmp_path, *consumers)
    assert intake.enroll() == ["TEAM-10"]
    assert intake.state("TEAM-11") == ("waiting-blocked", "waiting on TEAM-7")

    decided = NOW + 1
    pin = queue.VerifiedPin(
        "org/repo", "TEAM-10", "TEAM-7", "TEAM-10", "org/repo", 42, HEAD, BASE, DIGEST,
        decided, decided, decided + POLICY.max_read_age_seconds,
    )
    edge = ("org/repo", "TEAM-10", "TEAM-7")
    assert intake.pins() == ([{**asdict(pin), "state": "fresh"}], [(1, *edge, decided, "intake", "fresh", None)])

    row = rows(intake.db)["TEAM-10"]
    assert (row["base_branch"], row["branch"]) == ("dev", consumers[0].branch)
    assert row["stack_parent_pr"] is row["stack_parent_branch"] is row["stack_parent_head_at_feed"] is None
    assert [(repo, parent) for repo, parent, _ in intake.github.commits] == [("org/repo", CONSUMER_BASE)]
    assert set(intake.github.branches) == {("org/repo", consumers[0].branch)}
    assert [(pull["head"], pull["base"]) for pull in intake.github.pulls.values()] == [(consumers[0].branch, "dev")]
    assert set(intake.linear.posted) == {"uuid-TEAM-10"}
    assert intake.linear.issues == [consumer("TEAM-10", "TEAM-7"), consumer("TEAM-11", "TEAM-7")]
    assert not any(secret in intake.published() for secret in (HEAD, DIGEST, CONTENT.decode()))


def test_intake_recheck_and_final_blocker_waits_both_honor_enrolled_edge(tmp_path):
    qa = (
        "qa:\n  enabled: true\n  runners: [claude-cloud]\n  profile: none\n  verify: verify-app\n"
        "  claude_cloud:\n    environment: qa-env\n  lane:\n    boot: bash boot.sh\n"
        "    base_url: http://127.0.0.1:8080\nfeeder:\n"
    )
    body = "Features: bulk-export" + TEMPLATE.replace("It works.", "qa(bulk-export): Export writes a zip.")
    touches = "Touches: lib/x.py\n"

    def run(name, policies):
        intake = Intake(
            tmp_path / name, consumer("TEAM-9", body=touches + TEMPLATE),
            consumer("TEAM-10", "TEAM-7", body=touches + body), consumer("TEAM-11", "TEAM-7", body=body),
            factory_md=LINEAR_FACTORY_MD.replace("feeder:\n", qa),
        )
        intake.github.trees["org/repo"] = ((f"{FEATURES}/search.md", f"{FEATURES[:-9]}/SKILL.md"), False)
        intake.github.dirs[("org/repo", FEATURES)] = ("search.md",)
        assert intake.enroll(policies) == ["TEAM-9"]
        return intake, rows(intake.db)["TEAM-9"]["unblocks"]

    unenrolled, team_9_unblocks = run("unenrolled", {})
    assert unenrolled.state("TEAM-10") == ("waiting-blocked", "waiting on TEAM-7") and team_9_unblocks == 1

    intake, team_9_unblocks = run("enrolled", PINNED)
    assert team_9_unblocks == 0
    state, reason = intake.state("TEAM-10")
    assert state == "refused-intake" and "bulk-export" in reason
    assert intake.state("TEAM-11") == ("waiting-blocked", "waiting on TEAM-7")
    assert intake.reads == [(ENROLLED, UPSTREAM)]
    assert intake.pins() == ([], [])


def test_unrelated_open_blocker_still_waits_and_stamps_no_pin(tmp_path):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7", "TEAM-8"))
    assert intake.enroll() == []
    assert intake.state("TEAM-10") == ("waiting-blocked", "waiting on TEAM-8")
    assert intake.pins() == ([], []) and intake.github.pulls == {}


def generic_started(evidence):
    tracker = replace(evidence.tracker, state_id="progress", state_name="In Progress")
    return replace(evidence, tracker=tracker)


def unreadable(evidence):
    raise RuntimeError("provider down")


@pytest.mark.parametrize("change", [
    generic_started,
    unreadable,
    lambda evidence: replace(evidence, reviews=replace(evidence.reviews, reviews=())),
    lambda evidence: replace(evidence, pull_request=replace(evidence.pull_request, head_sha=OTHER)),
    lambda evidence: replace(evidence, contract_artifact=replace(evidence.contract_artifact, content=b"other")),
], ids=["generic-started", "unreadable", "no-handled-approval", "moved-head", "other-artifact"])
def test_enrolled_edge_waits_without_current_proof(tmp_path, change):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    intake.change = change
    assert intake.enroll() == []
    assert intake.state("TEAM-10") == ("waiting-blocked", "waiting on TEAM-7")
    assert intake.pins() == ([], []) and intake.github.pulls == {}
    assert any("cannot read verified evidence" in line for line in intake.logs) == (change is unreadable)


@pytest.mark.parametrize("age", [0, -1, 1e-15, float("inf"), float("nan")])
def test_enrolled_edge_without_a_stampable_window_waits_unread(tmp_path, age):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    assert intake.enroll({(ENROLLED, UPSTREAM): replace(POLICY, max_read_age_seconds=age)}) == []
    assert intake.state("TEAM-10") == ("waiting-blocked", "waiting on TEAM-7")
    assert intake.reads == []


@pytest.mark.parametrize("tracker", ["linear", "github"])
def test_feed_that_failed_before_its_pin_is_verified_again(tmp_path, tracker):
    if tracker == "linear":
        ticket, key, blocker, ticket_id = consumer("TEAM-10", "TEAM-7"), "TEAM-10", UPSTREAM, "TEAM-10"
    else:
        body = "Work." + TEMPLATE.replace("Depends on: none", "Depends on: #7")
        ticket, key, blocker, ticket_id = (
            issue(10, repo="org/repo", body=body, template=False), "10", Ref("github", "org/repo", "7"), "501"
        )
    intake = Intake(tmp_path, ticket, tracker=tracker)
    intake.github.statuses[blocker] = RefStatus(Progress.OPEN)
    policies = {(Ref(tracker, "org/repo", key), blocker): replace(POLICY, dependency=blocker)}
    waiting = ("waiting-blocked", f"waiting on {blocker.label('org/repo')}")

    intake.github.fail["pull"] = 1
    assert intake.enroll(policies) == []
    assert intake.state(key)[0] == "error" and intake.pins() == ([], [])

    intake.change = generic_started
    assert intake.enroll(policies) == [] and intake.state(key) == waiting
    assert intake.published() == "" and intake.pins() == ([], [])

    intake.change = lambda evidence: evidence
    assert intake.enroll(policies) == [ticket_id]
    (pin,), history = intake.pins()
    assert (pin["ticket_id"], pin["blocker"], pin["state"]) == (ticket_id, blocker.label("org/repo"), "fresh")
    assert len(history) == 1


def test_empty_pin_port_matches_default_waits_and_never_stacks_or_writes_upstream(tmp_path):
    def run(name, pins):
        intake = Intake(
            tmp_path / name, consumer("TEAM-10", "TEAM-7"), consumer("TEAM-11", "TEAM-8"), consumer("TEAM-12")
        )
        fed = intake.poll(pins)
        return fed, rows(intake.db), intake.github.calls, intake.github.pulls, intake.linear.posted, intake

    *default, intake = run("default", None)
    *empty, _ = run("empty", VerifiedPins())
    assert default == empty
    assert default[0] == ["TEAM-12"]
    assert intake.state("TEAM-10") == ("waiting-blocked", "waiting on TEAM-7")
    assert intake.state("TEAM-11") == ("waiting-blocked", "waiting on TEAM-8")
    assert intake.pins() == ([], [])

    row = rows(intake.db)["TEAM-12"]
    assert row["base_branch"] == "dev" and row["stack_parent_pr"] is None
    assert [(repo, parent) for repo, parent, _ in intake.github.commits] == [("org/repo", CONSUMER_BASE)]
    assert set(intake.linear.posted) == {"uuid-TEAM-12"} and intake.github.posted == {}


def raises(error):
    def fail(*args, **kwargs):
        raise error
    return fail


def interrupt(intake, monkeypatch, step):
    """Fail TEAM-10's next feed once at `step`; a crash leaves the row mid-feed."""
    if step == "crash":
        with monkeypatch.context() as patch:
            patch.setattr(intake.github, "open_draft_pull", raises(KeyboardInterrupt()))
            with pytest.raises(KeyboardInterrupt):
                intake.enroll()
        assert intake.state("TEAM-10")[0] == "feeding"
        return
    if step == "brief":
        with monkeypatch.context() as patch:
            patch.setattr(intake.linear, "post_linear_comment", raises(RuntimeError("provider down")))
            assert intake.enroll() == []
    else:
        intake.github.fail[step] = 1
        assert intake.enroll() == []
    assert intake.state("TEAM-10")[0] == "error"


@pytest.mark.parametrize("step", ["find_pull", "pull", "crash", "brief"])
def test_interrupted_verified_feed_rechecks_every_blocker(tmp_path, monkeypatch, step):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    interrupt(intake, monkeypatch, step)
    intake.linear.issues = [consumer("TEAM-10", "TEAM-7", "TEAM-8")]
    for _ in range(2):
        assert intake.enroll() == []
        assert intake.state("TEAM-10") == ("waiting-blocked", "waiting on TEAM-8")
    assert intake.linear.posted == {}

    done = replace(consumer("TEAM-10"), blocked_by=(("TEAM-7", "started"), ("TEAM-8", "completed")))
    intake.linear.issues = [done]
    assert intake.enroll() == ["TEAM-10"]
    assert [pin["blocker"] for pin in intake.pins()[0]] == ["TEAM-7"]


@pytest.mark.parametrize("step", ["find_pull", "pull", "crash", "brief"])
def test_interrupted_verified_feed_waits_after_its_enrollment_is_gone(tmp_path, monkeypatch, step):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    interrupt(intake, monkeypatch, step)
    for _ in range(2):
        assert intake.poll(VerifiedPins()) == []
        assert intake.state("TEAM-10") == ("waiting-blocked", "waiting on TEAM-7")
    assert intake.linear.posted == {}

    intake.linear.issues = [replace(consumer("TEAM-10"), blocked_by=(("TEAM-7", "completed"),))]
    assert intake.poll(VerifiedPins()) == ["TEAM-10"]


def test_verified_feed_that_cannot_be_marked_holds_before_any_write(tmp_path, monkeypatch):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    write = runner.bookkeeping_write
    monkeypatch.setattr(
        runner, "bookkeeping_write",
        lambda *args, site, **kwargs: site != "_mark_verified" and write(*args, site=site, **kwargs),
    )
    assert intake.enroll() == []
    assert intake.state("TEAM-10")[0] == "waiting-blocked"
    assert intake.poll(VerifiedPins()) == [] and intake.github.pulls == {}


def test_interrupted_feed_that_was_never_verified_resumes_as_before(tmp_path):
    intake = Intake(tmp_path, consumer("TEAM-10"))
    intake.github.fail["pull"] = 1
    assert intake.poll(VerifiedPins()) == [] and intake.state("TEAM-10")[0] == "error"
    intake.linear.issues = [consumer("TEAM-10", "TEAM-8")]
    assert intake.poll(VerifiedPins()) == ["TEAM-10"]


def stacked_pulls_on(intake, base):
    ticket = consumer("TEAM-10", "TEAM-7")
    for number, head, target, commits in (
        (42, "max/team-7-work", "dev", (BASE, HEAD)),
        (43, ticket.branch, base, (BASE, HEAD, OTHER)),
    ):
        intake.github.pulls[("org/repo", number)] = {"head": head, "base": target, "title": "", "body": ""}
        intake.github.branches[("org/repo", head)] = commits[-1]
        intake.github.branch_commits[("org/repo", head)] = commits


@pytest.mark.parametrize("base, reason", [
    ("max/team-7-work", "verified feed needs its configured base dev, not max/team-7-work"),
    ("main", "verified feed needs its configured base dev, not main"),
    ("dev", f"waiting on #42 (branch {consumer('TEAM-10').branch} carries its commits)"),
])
def test_verified_feed_refuses_a_reused_pull_off_its_base_or_stacked(tmp_path, base, reason):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    stacked_pulls_on(intake, base)
    for _ in range(2):
        assert intake.enroll() == []
        assert intake.state("TEAM-10") == ("waiting-blocked", reason)
    assert rows(intake.db)["TEAM-10"]["base_branch"] == "dev"
    assert intake.pins() == ([], []) and intake.linear.posted == {}


def test_verified_feed_refuses_its_own_pull_once_moved_off_the_base(tmp_path, monkeypatch):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    interrupt(intake, monkeypatch, "brief")
    (pull,) = intake.github.pulls.values()
    pull["base"] = "max/team-7-work"
    assert intake.enroll() == []
    assert intake.state("TEAM-10") == (
        "waiting-blocked", "verified feed needs its configured base dev, not max/team-7-work"
    )
    assert intake.linear.posted == {}
    pull["base"] = "dev"
    assert intake.enroll() == ["TEAM-10"]


def test_verified_feed_uses_the_pull_base_it_checked(tmp_path, monkeypatch):
    """#43 is retargeted onto the upstream right after the feeder first reads its base."""
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    stacked_pulls_on(intake, "dev")
    pull_base, reads = intake.github.pull_base, []

    def retargeted(repo, number):
        base = pull_base(repo, number)
        reads.append(base)
        intake.github.pulls[(repo, number)]["base"] = "max/team-7-work"
        return base

    monkeypatch.setattr(intake.github, "pull_base", retargeted)
    assert intake.enroll() == []
    assert reads == ["dev"]
    assert intake.state("TEAM-10") == (
        "waiting-blocked", f"waiting on #42 (branch {consumer('TEAM-10').branch} carries its commits)"
    )
    assert intake.enroll() == []
    assert intake.state("TEAM-10") == (
        "waiting-blocked", "verified feed needs its configured base dev, not max/team-7-work"
    )
    assert rows(intake.db)["TEAM-10"]["base_branch"] == "dev"
    assert intake.pins() == ([], []) and intake.linear.posted == {}


def test_verified_feed_reuses_its_own_pull_on_the_configured_base(tmp_path):
    ticket = consumer("TEAM-10", "TEAM-7")
    intake = Intake(tmp_path, ticket)
    intake.github.pulls[("org/repo", 43)] = {"head": ticket.branch, "base": "dev", "title": "", "body": ""}
    intake.github.branches[("org/repo", ticket.branch)] = OTHER
    assert intake.enroll() == ["TEAM-10"]
    row = rows(intake.db)["TEAM-10"]
    assert (row["base_branch"], row["pr_number"], row["stack_parent_pr"]) == ("dev", "43", None)
    assert len(intake.pins()[0]) == 1


def test_verified_feed_never_stacks_on_a_target_branch_pull(tmp_path):
    body = "Work." + TEMPLATE.replace("Depends on: none", "Depends on: #7, #42\nTarget branch: epic")
    upstream = Ref("github", "org/repo", "7")
    intake = Intake(tmp_path, issue(10, repo="org/repo", body=body, template=False), tracker="github")
    intake.github.statuses = {ref: RefStatus(Progress.OPEN) for ref in (upstream, Ref("github", "org/repo", "42"))}
    intake.github.branches[("org/repo", "epic")] = OTHER
    intake.github.pulls[("org/repo", 42)] = {"head": "epic", "base": "main", "title": "", "body": ""}
    policies = {(Ref("github", "org/repo", "10"), upstream): replace(POLICY, dependency=upstream)}
    assert intake.enroll(policies) == []
    assert intake.state("10") == ("waiting-blocked", "verified feed cannot stack on PR #42")
    assert intake.pins() == ([], []) and set(intake.github.pulls) == {("org/repo", 42)}


def test_verified_feed_uses_the_stack_parent_it_checked(tmp_path, monkeypatch):
    """A PR opens on the target branch right after the feed looks for one."""
    body = "Work." + TEMPLATE.replace("Depends on: none", "Depends on: #7\nTarget branch: epic")
    upstream = Ref("github", "org/repo", "7")
    intake = Intake(tmp_path, issue(10, repo="org/repo", body=body, template=False), tracker="github")
    intake.github.statuses = {upstream: RefStatus(Progress.OPEN)}
    intake.github.branches[("org/repo", "epic")] = OTHER
    find_pull, looks = intake.github.find_pull, []

    def opened_after(repo, branch):
        found = find_pull(repo, branch)
        looks.extend([branch] if branch == "epic" else [])
        if len(looks) == 2:  # the gates look first, then the feed
            intake.github.pulls[("org/repo", 42)] = {"head": "epic", "base": "main", "title": "", "body": ""}
        return found

    monkeypatch.setattr(intake.github, "find_pull", opened_after)
    policies = {(Ref("github", "org/repo", "10"), upstream): replace(POLICY, dependency=upstream)}
    assert len(intake.enroll(policies)) == 1
    row = rows(intake.db)["10"]
    assert (row["base_branch"], row["stack_parent_pr"]) == ("epic", None)


def stack_own_pull_on(intake, base):
    """Move TEAM-10's recorded PR #501 to `base`, its branch carrying open #42's commit."""
    branch = consumer("TEAM-10").branch
    intake.github.pulls[("org/repo", 42)] = {"head": "max/team-7-work", "base": "dev", "title": "", "body": ""}
    intake.github.pulls[("org/repo", 501)]["base"] = base
    for head, commits in (("max/team-7-work", (BASE, HEAD)), (branch, (BASE, HEAD, OTHER))):
        intake.github.branches[("org/repo", head)] = commits[-1]
        intake.github.branch_commits[("org/repo", head)] = commits


def advance_during(intake, monkeypatch, step, seconds):
    target, name = {
        "pull": (intake.github, "open_draft_pull"),
        "comments": (intake.linear, "linear_comments"),
        "brief": (intake.linear, "post_linear_comment"),
    }[step]
    call, pending = getattr(target, name), [seconds]

    def delayed(*args, **kwargs):
        if pending:
            intake.now[0] += pending.pop()
        return call(*args, **kwargs)

    monkeypatch.setattr(target, name, delayed)


SHORT = {(ENROLLED, UPSTREAM): replace(POLICY, max_read_age_seconds=2)}


@pytest.mark.parametrize("step, posted", [("pull", 0), ("comments", 0), ("brief", 1)])
def test_verified_feed_holds_once_its_proof_expires(tmp_path, monkeypatch, step, posted):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    advance_during(intake, monkeypatch, step, 2)
    assert intake.enroll(SHORT) == []
    assert intake.state("TEAM-10") == ("waiting-blocked", "verified proof for TEAM-7 expired before the feed finished")
    assert len(intake.linear.posted.get("uuid-TEAM-10", ())) == posted
    assert len(intake.pins()[0]) == (step != "pull")

    assert intake.enroll(SHORT) == ["TEAM-10"]
    assert len(intake.linear.posted["uuid-TEAM-10"]) == 2
    (pin,), _ = intake.pins()
    assert (pin["decided_at"], pin["fresh_until"]) == (intake.now[0], intake.now[0] + 2)
    with intake.queue.connect() as db:
        assert queue.pinned_blocked(db, intake.now[0]) == frozenset()


@pytest.mark.parametrize("step", ["pull", "comments", "brief"])
def test_verified_feed_finishes_inside_its_proof_window(tmp_path, monkeypatch, step):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    advance_during(intake, monkeypatch, step, 1)
    assert intake.enroll(SHORT) == ["TEAM-10"]
    assert len(intake.pins()[0]) == 1


def retry_with(intake, *relation, pins=PINNED):
    intake.linear.issues = [replace(consumer("TEAM-10"), blocked_by=relation)]
    return intake.enroll(pins)


PIN_HELD = ("waiting-blocked", "a recorded verified pin expired or went stale")


@pytest.mark.parametrize("pins", [PINNED, {}], ids=["enrolled", "enrollment-gone"])
@pytest.mark.parametrize("step, posted", [("comments", 0), ("brief", 1)])
def test_retry_holds_while_an_expired_pin_remains(tmp_path, monkeypatch, step, posted, pins):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    advance_during(intake, monkeypatch, step, 3)
    assert intake.enroll(SHORT) == []
    for _ in range(2):
        assert retry_with(intake, ("TEAM-7", "completed"), pins=pins) == []
        assert intake.state("TEAM-10") == PIN_HELD
    assert len(intake.linear.posted.get("uuid-TEAM-10", ())) == posted

    assert retry_with(intake, ("TEAM-7", "started")) == ["TEAM-10"]
    with intake.queue.connect() as db:
        assert queue.pinned_blocked(db, intake.now[0]) == frozenset()


def test_retry_holds_while_a_stale_pin_remains(tmp_path, monkeypatch):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    interrupt(intake, monkeypatch, "brief")
    with intake.queue.connect() as db:
        queue.mark_pin_stale(
            db, "org/repo", "TEAM-10", "TEAM-7", at=intake.now[0], stage="recheck", reason_code="head-moved"
        )
    assert retry_with(intake, ("TEAM-7", "completed")) == []
    assert intake.state("TEAM-10") == PIN_HELD and intake.linear.posted == {}


def test_fresh_proof_for_one_blocker_does_not_hide_the_expired_pin_of_another(tmp_path, monkeypatch):
    other = replace(UPSTREAM, key="TEAM-8")
    both = {**SHORT, (ENROLLED, other): replace(POLICY, dependency=other, max_read_age_seconds=3)}
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7", "TEAM-8"))
    advance_during(intake, monkeypatch, "comments", 3)
    assert intake.enroll(both) == []
    assert [pin["blocker"] for pin in intake.pins()[0]] == ["TEAM-7", "TEAM-8"]
    assert retry_with(intake, ("TEAM-7", "completed"), ("TEAM-8", "started"), pins=both) == []
    assert intake.state("TEAM-10") == PIN_HELD and intake.linear.posted == {}


def test_retry_with_an_unexpired_pin_publishes_claimable_work(tmp_path, monkeypatch):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    interrupt(intake, monkeypatch, "brief")
    assert retry_with(intake, ("TEAM-7", "completed")) == ["TEAM-10"]
    intake.queue.enqueue(replace(REQUEST, repo="org/repo", ticket_id="TEAM-10"), dedupe_key="build")
    assert intake.queue.claim(REQUEST.recipient).request.ticket_id == "TEAM-10"


@pytest.mark.parametrize("brief_lost", [False, True])
def test_resume_after_an_accepted_go_ignores_the_expired_pin(tmp_path, brief_lost):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    assert intake.enroll(SHORT) == ["TEAM-10"]
    with intake.queue.connect() as db:
        db.execute("UPDATE feeder_items SET state = 'error', go_comment_id = NULL WHERE issue = 'TEAM-10'")
        if brief_lost:
            db.execute("UPDATE feeder_items SET brief_comment_id = NULL WHERE issue = 'TEAM-10'")
            del intake.linear.posted["uuid-TEAM-10"][0]
    intake.now[0] += 3
    assert retry_with(intake, ("TEAM-7", "completed")) == ["TEAM-10"]
    assert len(intake.linear.posted["uuid-TEAM-10"]) == 2


@pytest.mark.parametrize("pins", [PINNED, {}], ids=["enrolled", "enrollment-gone"])
@pytest.mark.parametrize("base, reason", [
    ("max/team-7-work", "verified feed needs its configured base dev, not max/team-7-work"),
    ("main", "verified feed needs its configured base dev, not main"),
    ("dev", f"waiting on #42 (branch {consumer('TEAM-10').branch} carries its commits)"),
])
def test_verified_retry_keeps_its_base_after_the_blocker_completes(tmp_path, monkeypatch, base, reason, pins):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    interrupt(intake, monkeypatch, "brief")
    stack_own_pull_on(intake, base)
    for _ in range(2):
        assert retry_with(intake, ("TEAM-7", "completed"), pins=pins) == []
        assert intake.state("TEAM-10") == ("waiting-blocked", reason)
    assert rows(intake.db)["TEAM-10"]["base_branch"] == "dev" and intake.linear.posted == {}

    del intake.github.pulls[("org/repo", 42)]
    intake.github.pulls[("org/repo", 501)]["base"] = "dev"
    assert retry_with(intake, ("TEAM-7", "completed"), pins=pins) == ["TEAM-10"]
    assert rows(intake.db)["TEAM-10"]["base_branch"] == "dev"


def test_verified_retry_with_an_accepted_go_never_adopts_another_base(tmp_path):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"))
    assert intake.enroll() == ["TEAM-10"]
    with intake.queue.connect() as db:
        db.execute(
            "UPDATE feeder_items SET state = 'error', go_comment_id = NULL, brief_comment_id = NULL "
            "WHERE issue = 'TEAM-10'"
        )
    del intake.linear.posted["uuid-TEAM-10"][0]
    stack_own_pull_on(intake, "max/team-7-work")
    assert retry_with(intake, ("TEAM-7", "completed")) == []
    assert rows(intake.db)["TEAM-10"]["base_branch"] == "dev"
    assert len(intake.linear.posted["uuid-TEAM-10"]) == 1

    del intake.github.pulls[("org/repo", 42)]
    intake.github.pulls[("org/repo", 501)]["base"] = "dev"
    assert retry_with(intake, ("TEAM-7", "completed")) == ["TEAM-10"]


@pytest.mark.parametrize("upstream_state", [Progress.OPEN, Progress.DONE])
def test_verified_retry_never_stacks_on_a_pull_opened_on_its_target_branch(tmp_path, upstream_state):
    body = "Work." + TEMPLATE.replace("Depends on: none", "Depends on: #7\nTarget branch: epic")
    upstream = Ref("github", "org/repo", "7")
    intake = Intake(tmp_path, issue(10, repo="org/repo", body=body, template=False), tracker="github")
    intake.github.statuses = {upstream: RefStatus(Progress.OPEN)}
    intake.github.branches[("org/repo", "epic")] = OTHER
    policies = {(Ref("github", "org/repo", "10"), upstream): replace(POLICY, dependency=upstream)}
    intake.github.fail["comment"] = 1
    assert intake.enroll(policies) == [] and intake.state("10")[0] == "error"

    intake.github.statuses[upstream] = RefStatus(upstream_state)
    intake.github.pulls[("org/repo", 42)] = {"head": "epic", "base": "main", "title": "", "body": ""}
    assert intake.enroll(policies) == []
    assert intake.state("10") == ("waiting-blocked", "verified feed cannot stack on PR #42")
    assert "kind=brief" not in intake.published() and "kind=go" not in intake.published()

    del intake.github.pulls[("org/repo", 42)]
    assert intake.enroll(policies) == ["501"]


def test_retry_that_was_never_verified_still_adopts_its_pull_base(tmp_path, monkeypatch):
    intake = Intake(tmp_path, consumer("TEAM-10"))
    interrupt(intake, monkeypatch, "brief")
    intake.github.pulls[("org/repo", 501)]["base"] = "main"
    assert intake.poll(VerifiedPins()) == ["TEAM-10"]
    assert rows(intake.db)["TEAM-10"]["base_branch"] == "main"


CONSUMER_HEAD = "e" * 40
EDGE_10 = ("org/repo", "TEAM-10", "TEAM-7")
CONTENT_2 = b"amended contract"
REFUSED = (False, "verified-pin-stale")


def moved(**pull_request):
    return lambda evidence: replace(evidence, pull_request=replace(evidence.pull_request, **pull_request))


def reapproved_artifact(evidence):
    digest = "sha256:" + hashlib.sha256(CONTENT_2).hexdigest()
    artifact = replace(evidence.contract_artifact, content=CONTENT_2, approved_digest=digest)
    return replace(evidence, contract_artifact=artifact)


def without_approval(evidence):
    return replace(evidence, reviews=replace(evidence.reviews, reviews=()))


def with_check(**changes):
    def change(evidence):
        (check,) = evidence.checks.checks
        return replace(evidence, checks=replace(evidence.checks, checks=(replace(check, **changes),)))
    return change


failed_ci = with_check(conclusion="failure")


def approved_at(head):
    def change(evidence):
        (review,), (check,) = evidence.reviews.reviews, evidence.checks.checks
        return replace(
            evidence,
            pull_request=replace(evidence.pull_request, head_sha=head),
            reviews=replace(evidence.reviews, reviews=(replace(review, head_sha=head),)),
            checks=replace(evidence.checks, checks=(replace(check, head_sha=head),)),
            contract_artifact=replace(evidence.contract_artifact, head_sha=head),
        )
    return change


class PinnedConsumer:
    def __init__(self, tmp_path, *others, hold=None, ship="merge", reviewed=True):
        self.intake = intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"), *others)
        assert intake.enroll() == ["TEAM-10"]
        self.actions = FakeReviewActions()
        self.feeder = intake.feeder(VerifiedPins(PINNED, intake.read))
        self.dispatcher = Dispatcher(
            intake.db, intake.queue,
            trusted_logins={**TRUSTED_LOGINS, "linear": {"linear:max-linear-id": {"grok-bot"}}},
            review_actions=self.actions, grok_delivery=FakeGrokDelivery(), feeder=self.feeder,
        )
        self.factory = replace(factory_config(ship=ship), hold=hold, base_branch="dev")
        self.approve = comment(
            "approve-1", VERDICT.format(round=1, head=CONSUMER_HEAD, verdict="APPROVE", risk="high"),
            author="codex-login", created_at=NOW + 20,
        )
        self.process(*(replace(post, author=f"linear:{post.author}") for post in intake.linear.posted["uuid-TEAM-10"]))
        self.upstream = self.upstream_writes()
        if reviewed:
            self.build_and_review()

    def build_and_review(self):
        self.finish("claude", "ready-1")
        self.process(comment("ready-1", READY.format(head=CONSUMER_HEAD), author="claude-login"))
        self.finish("codex", "approve-1")
        self.actions.events.clear()

    def finish(self, recipient, handoff):
        job = self.intake.queue.claim(recipient)
        assert job is not None
        self.intake.queue.finish(job.id, owner=recipient, handoff_comment_id=handoff)

    def ticket(self, *comments):
        made = ticket(
            *comments, head=CONSUMER_HEAD, ci={CONSUMER_HEAD: CIResult("success")},
            factory_config=self.factory, repo="org/repo", ticket_id="TEAM-10",
        )
        return replace(
            made, pr_number="501", git_branch_name=consumer("TEAM-10").branch, labels=(), label_events=(),
            changed_files=("lib/x.py",),
        )

    def process(self, *comments):
        self.dispatcher.process(self.ticket(*comments))

    def poll(self):
        report = self.feeder.feed_once()
        assert report.fed == () and self.upstream_writes() == self.upstream
        return report

    def gate(self):
        return self.dispatcher.holds.gate(self.ticket(self.approve), self.approve, CONSUMER_HEAD)

    def upstream_writes(self):
        intake = self.intake
        with intake.queue.connect() as db:
            state = [tuple(row) for row in db.execute("SELECT * FROM ticket_state WHERE ticket_id = 'TEAM-7'")]
        return state, dict(intake.github.pulls), {key: len(posted) for key, posted in intake.linear.posted.items()}

    def pin(self):
        (pin,), history = self.intake.pins()
        return pin, [(stage, result, reason) for *_, stage, result, reason in history]

    def handled(self):
        with self.intake.queue.connect() as db:
            row = db.execute("SELECT outcome FROM handled_comments WHERE comment_id = 'approve-1'").fetchone()
        return row and row[0]

    def assert_refused(self):
        for _ in range(2):
            self.process(self.approve)
        assert self.handled() is None
        assert self.actions.merges == self.actions.handoffs == self.actions.events == []
        assert self.upstream_writes() == self.upstream
        with self.intake.queue.connect() as db:
            assert db.execute("SELECT COUNT(*) FROM ship_holds").fetchone()[0] == 0
            assert db.execute("SELECT COUNT(*) FROM ship_intents WHERE ticket_id = 'TEAM-10'").fetchone()[0] == 0


UPSTREAM_CHANGES = pytest.mark.parametrize("change, reason", [
    (moved(head_sha=OTHER), "moved-head"),
    (moved(base_sha=OTHER), "moved-base"),
    (reapproved_artifact, "contract-digest-mismatch"),
    (generic_started, "generic-started-state"),
    (without_approval, "missing-approval"),
    (failed_ci, "unsuccessful-required-check"),
], ids=["head", "base", "digest", "state", "approval", "ci"])


HELD_REPO = HoldConfig(label=HOLD, approver="max-login", paths=())


@pytest.mark.parametrize("hold", [None, HELD_REPO], ids=["no-hold", "hold"])
@UPSTREAM_CHANGES
def test_upstream_change_after_intake_marks_pin_stale_and_refuses_approve(tmp_path, change, reason, hold):
    run = PinnedConsumer(tmp_path, hold=hold)
    before, history = run.pin()
    assert (before["state"], history) == ("fresh", [("intake", "fresh", None)])

    run.intake.change = change
    run.poll()
    pin, history = run.pin()
    assert pin == {**before, "state": "stale"}
    assert history == [("intake", "fresh", None), ("recheck", "stale", reason)]

    run.assert_refused()
    assert run.pin()[1] == [*history, ("handoff", "stale", reason)]


@pytest.mark.parametrize("hold", [None, HELD_REPO], ids=["no-hold", "hold"])
def test_unchanged_upstream_refreshes_pin_and_ships_the_approve(tmp_path, hold):
    run = PinnedConsumer(tmp_path, hold=hold)
    before, _ = run.pin()
    run.intake.now[0] += 200
    run.poll()
    pin, history = run.pin()
    checked = run.intake.now[0]
    assert pin == {**before, "checked_at": checked, "fresh_until": checked + POLICY.max_read_age_seconds}
    assert history == [("intake", "fresh", None), ("recheck", "refreshed", None)]

    run.process(run.approve)
    assert (run.handled(), run.actions.merges) == ("merged", [(True, CONSUMER_HEAD)])
    assert run.pin() == (pin, history)

    reads = len(run.intake.reads)
    run.intake.change = moved(head_sha=OTHER)
    run.poll()
    assert len(run.intake.reads) == reads and run.pin() == (pin, history)


def test_ship_gate_reads_the_upstream_itself_between_feeder_polls(tmp_path):
    run = PinnedConsumer(tmp_path)
    assert run.gate() is None
    run.intake.change = failed_ci
    assert run.gate() == run.gate() == REFUSED
    assert run.pin()[1] == [("intake", "fresh", None), ("handoff", "stale", "unsuccessful-required-check")]

    run.intake.change = lambda evidence: evidence
    run.poll()
    assert run.gate() == REFUSED and run.pin()[0]["state"] == "stale"


def test_expired_pin_refuses_the_ship_unread(tmp_path):
    run = PinnedConsumer(tmp_path)
    run.intake.now[0] = run.pin()[0]["fresh_until"]
    reads = len(run.intake.reads)
    run.assert_refused()
    assert len(run.intake.reads) == reads
    assert run.pin()[1] == [("intake", "fresh", None), ("handoff", "stale", "stale-read")]


@pytest.mark.parametrize("change, pins, reason", [
    (unreadable, PINNED, "provider-unavailable"),
    (None, {}, "unauthorized-mode"),
    (None, {(ENROLLED, UPSTREAM): replace(POLICY, max_read_age_seconds=float("inf"))}, "incomplete-policy"),
    (None, {(ENROLLED, UPSTREAM): replace(POLICY, dependency=replace(UPSTREAM, key="TEAM-8"))}, "incomplete-policy"),
], ids=["unreadable", "enrollment-gone", "no-window", "other-dependency"])
def test_recheck_without_usable_proof_fails_closed(tmp_path, change, pins, reason):
    run = PinnedConsumer(tmp_path)
    run.intake.change = change or run.intake.change
    run.feeder.verified_pins = VerifiedPins(pins, run.intake.read)
    run.poll()
    assert run.pin()[1][1:] == [("recheck", "stale", reason)]
    assert run.gate() == REFUSED
    assert "provider down" not in run.intake.published()


def test_locked_recheck_leaves_the_pin_to_expire(tmp_path, monkeypatch):
    run = PinnedConsumer(tmp_path)
    before = run.pin()
    write = runner.bookkeeping_write
    monkeypatch.setattr(
        runner, "bookkeeping_write",
        lambda *args, site, **kwargs: site != "_recheck_pins" and write(*args, site=site, **kwargs),
    )
    assert run.poll().errors == 1
    assert run.pin() == before


@pytest.mark.parametrize("ship", ["merge", "after:grok-bot"])
def test_ship_head_refuses_a_pin_that_went_stale_after_the_gate(tmp_path, ship):
    run = PinnedConsumer(tmp_path, ship=ship)
    run.intake.change = moved(head_sha=OTHER)
    with pytest.raises(VerifiedPinStaleError):
        run.dispatcher.holds.ship_head(run.ticket(run.approve), CONSUMER_HEAD)
    assert run.actions.events == run.actions.merges == run.actions.fast_forwards == []


def test_handoff_retry_waits_while_the_pin_is_stale(tmp_path, monkeypatch):
    run = PinnedConsumer(tmp_path, ship="handoff")
    error = ShipError("not sent")
    error.write_confirmed = False
    with monkeypatch.context() as patch:
        patch.setattr(run.actions, "handoff", raises(error))
        run.process(run.approve)
    run.intake.change = moved(head_sha=OTHER)
    for _ in range(2):
        run.process(run.approve)
    assert run.actions.handoffs == []
    with run.intake.queue.connect() as db:
        rows = db.execute("SELECT status, redrive FROM ship_intents WHERE ticket_id = 'TEAM-10'").fetchall()
    assert [tuple(row) for row in rows] == [("failed", "eligible")]


def ship_records(run):
    with run.intake.queue.connect() as db:
        return [
            [tuple(row) for row in db.execute(query)] for query in (
                "SELECT status FROM ship_intents WHERE ticket_id = 'TEAM-10'",
                "SELECT comment_id FROM handoff_approvals WHERE ticket_id = 'TEAM-10'",
                "SELECT workflow_state FROM ticket_state WHERE ticket_id = 'TEAM-10'",
            )
        ]


def drifted_to_building(tmp_path):
    run = PinnedConsumer(tmp_path, ship="handoff")
    with run.intake.queue.connect() as db:
        db.execute("UPDATE ticket_state SET workflow_state = 'building' WHERE ticket_id = 'TEAM-10'")
    run.actions.states.clear()
    return run, replace(run.ticket(run.approve), draft=False)


@pytest.mark.parametrize("polled", [True, False], ids=["marked-by-the-poll", "read-by-the-gate"])
def test_reconciling_a_handoff_leaves_the_approve_unhandled_while_the_pin_is_stale(tmp_path, polled):
    run, snapshot = drifted_to_building(tmp_path)
    run.intake.change = failed_ci
    if polled:
        run.poll()
    for _ in range(2):
        run.dispatcher.process(snapshot)
    assert run.handled() is None
    assert run.actions.states == [] and ship_records(run) == [[], [], [("building",)]]
    assert run.pin()[1][-1] == ("handoff", "stale", "unsuccessful-required-check")


def test_later_poll_does_not_reconcile_a_handled_approve_while_the_pin_is_stale(tmp_path):
    run, snapshot = drifted_to_building(tmp_path)
    run.dispatcher.process(replace(snapshot, draft=None))
    assert run.handled() == "stale-approve"
    run.intake.change = failed_ci
    run.dispatcher.process(snapshot)
    assert run.actions.states == [] and ship_records(run) == [[], [], [("building",)]]


def test_reconciling_a_handoff_with_a_fresh_pin_records_the_approve(tmp_path):
    run, snapshot = drifted_to_building(tmp_path)
    run.dispatcher.process(snapshot)
    assert run.handled() == "handed-off-reconciled"
    assert ship_records(run) == [[("completed",)], [("approve-1",)], [("handed-off",)]]


UPSTREAM_8 = replace(UPSTREAM, key="TEAM-8")


def pinned_twice(tmp_path, ship, during):
    """TEAM-10 pinned on TEAM-7 until 1301 and on TEAM-8 until 1361, at 1296. Every
    read proves its pin, and during(run, blocker, n) runs inside the nth read of blocker."""
    run = PinnedConsumer(tmp_path, ship=ship)
    intake = run.intake
    reads = []

    def read(pair, policy):
        blocker = pair[1].key
        reads.append(blocker)
        during(run, blocker, reads.count(blocker))
        now = ReadEnvelope(read_at=intake.now[0])
        evidence = evidence_for(intake.queue, "TEAM-7", replace(PR, read=now), [APPROVAL])
        return moved(number=policy.expected_pr_number)(evidence)

    second = replace(POLICY, dependency=UPSTREAM_8, expected_pr_number=43)
    run.feeder.verified_pins = VerifiedPins({**PINNED, (ENROLLED, UPSTREAM_8): second}, read)
    with intake.queue.connect() as db:
        db.execute("UPDATE verified_pins SET fresh_until = 1301")
        stamp_10(db, blocker="TEAM-8", number=43, at=1061)
    intake.now[0] = 1296
    return run


def stamp_10(db, *, at, blocker="TEAM-7", number=42, head=HEAD):
    until = at + POLICY.max_read_age_seconds
    queue.stamp_pin(
        db, queue.VerifiedPin(*EDGE_10[:2], blocker, "TEAM-10", "org/repo", number, head, BASE, DIGEST, at, at, until),
        at=at,
    )


@pytest.mark.parametrize("ship", ["merge", "handoff"])
@pytest.mark.parametrize("nth", [1, 2])
def test_pin_that_expires_while_another_is_read_refuses_the_ship(tmp_path, ship, nth):
    def expire(run, blocker, n):
        if (blocker, n) == ("TEAM-8", nth):
            run.intake.now[0] = 1301

    run = pinned_twice(tmp_path, ship, expire)
    process_refused(run)
    with run.intake.queue.connect() as db:
        assert queue.pinned_blocked(db, run.intake.now[0]) == {EDGE_10[:2]}
        assert events(db)[-1][3:] == ("TEAM-7", 1301, "handoff", "stale", "stale-read")


def test_two_pins_that_stay_fresh_through_every_read_ship(tmp_path):
    def last_moment(run, blocker, n):
        run.intake.now[0] = 1300

    run = pinned_twice(tmp_path, "merge", last_moment)
    run.process(run.approve)
    assert (run.handled(), run.actions.merges) == ("merged", [(True, CONSUMER_HEAD)])


def process_refused(run):
    """A refusal after the gate ends the poll with an error; the next poll's gate waits."""
    for _ in range(2):
        try:
            run.process(run.approve)
        except VerifiedPinStaleError:
            pass
    assert run.handled() is None
    assert run.actions.merges == run.actions.handoffs == []


@pytest.mark.parametrize("ship", ["merge", "handoff"])
@pytest.mark.parametrize("nth", [1, 2])
def test_pin_marked_stale_while_its_proof_is_read_refuses_the_ship(tmp_path, ship, nth):
    def recheck(run, blocker, n):
        if (blocker, n) == ("TEAM-7", nth):
            with run.intake.queue.connect() as db:
                queue.mark_pin_stale(db, *EDGE_10, at=1296, stage="recheck", reason_code="moved-head")

    run = pinned_twice(tmp_path, ship, recheck)
    process_refused(run)
    with run.intake.queue.connect() as db:
        assert [event[3:] for event in events(db)[-2:]] == [
            ("TEAM-7", 1296, "recheck", "stale", "moved-head"), ("TEAM-7", 1296, "handoff", "stale", "moved-head"),
        ]


@pytest.mark.parametrize("blocker, number", [("TEAM-7", 42), ("TEAM-9", 44)], ids=["replaced", "added"])
def test_pin_stamped_during_the_read_waits_for_its_own_check(tmp_path, blocker, number):
    def stamp(run, read, n):
        if (read, n) == ("TEAM-8", 1):
            with run.intake.queue.connect() as db:
                stamp_10(db, blocker=blocker, number=number, at=1296)

    run = pinned_twice(tmp_path, "merge", stamp)
    assert run.gate() == REFUSED
    with run.intake.queue.connect() as db:
        assert events(db)[-1][3:] == (blocker, 1296, "intake", "fresh", None)
        assert queue.pinned_blocked(db, 1296) == frozenset()


def test_pin_that_expires_after_the_gate_refuses_the_handoff(tmp_path, monkeypatch):
    run = PinnedConsumer(tmp_path, ship="handoff")
    run.factory = replace(run.factory, finish_line="merge")
    until = run.pin()[0]["fresh_until"]

    def reread(ticket):
        run.intake.now[0] = until
        return False

    monkeypatch.setattr(run.dispatcher, "_owner_drafted", reread)
    process_refused(run)
    assert ship_records(run)[0] == []


def test_pin_that_expires_during_a_handoff_retry_keeps_the_retry(tmp_path, monkeypatch):
    run = PinnedConsumer(tmp_path, ship="handoff")
    error = ShipError("not sent")
    error.write_confirmed = False
    with monkeypatch.context() as patch:
        patch.setattr(run.actions, "handoff", raises(error))
        run.process(run.approve)
    until = run.pin()[0]["fresh_until"]

    def gate(*args, **kwargs):
        run.intake.now[0] = until

    monkeypatch.setattr(run.dispatcher, "_approve_local_gate", gate)
    with pytest.raises(VerifiedPinStaleError):
        run.process(run.approve)
    run.process(run.approve)
    assert run.actions.handoffs == []
    with run.intake.queue.connect() as db:
        rows = db.execute("SELECT status, redrive FROM ship_intents WHERE ticket_id = 'TEAM-10'").fetchall()
    assert [tuple(row) for row in rows] == [("failed", "eligible")]


class HeldLock:
    """Another connection that marks TEAM-10's pin stale and keeps the write lock past the timeout."""

    def __init__(self, tmp_path, monkeypatch, *, ship, finish_line="ready-for-review"):
        monkeypatch.setattr(queue, "BUSY_TIMEOUT_SECONDS", 0.05)
        self.run = PinnedConsumer(tmp_path, ship=ship)
        self.run.factory = replace(self.run.factory, finish_line=finish_line)
        self.db = None

    def take(self, *, stale=True, committed=False):
        self.db = self.run.intake.queue.connect()
        self.db.execute("BEGIN IMMEDIATE")
        if stale:
            queue.mark_pin_stale(
                self.db, *EDGE_10, at=self.run.intake.now[0], stage="recheck", reason_code="unsuccessful-required-check"
            )
        if committed:
            self.db.commit()
            self.db.execute("BEGIN IMMEDIATE")

    def take_on_read(self, nth, **kwargs):
        first = len(self.run.intake.reads)

        def change(evidence):
            if self.db is None and len(self.run.intake.reads) == first + nth:
                self.take(**kwargs)
            return failed_ci(evidence) if self.db is not None and kwargs.get("stale", True) else evidence

        self.run.intake.change = change

    def release(self):
        assert self.db is not None
        self.db.commit()
        self.db.close()

    def stamp(self):
        self.run.intake.change = lambda evidence: evidence
        with self.run.intake.queue.connect() as db:
            stamp_10(db, at=self.run.intake.now[0])

    def sent(self):
        actions = self.run.actions
        return [*actions.handoffs, *(head for _, head in actions.merges), *(head for _, head in actions.fast_forwards)]


SHIPS = pytest.mark.parametrize("ship, finish_line, outcome", [
    ("handoff", "merge", "merge-queue"),
    ("handoff", "ready-for-review", "handed-off"),
    ("merge", "ready-for-review", "merged"),
], ids=["handoff-to-queue", "handoff", "merge"])


@pytest.mark.parametrize("committed", [False, True], ids=["stale-in-the-lock", "stale-before-the-lock"])
@SHIPS
def test_lock_timeout_in_the_last_pin_check_leaves_the_approve_unhandled(
    tmp_path, monkeypatch, ship, finish_line, outcome, committed,
):
    lock = HeldLock(tmp_path, monkeypatch, ship=ship, finish_line=finish_line)
    run = lock.run
    lock.take_on_read(2, committed=committed)
    with pytest.raises(RetryableStateError):
        run.process(run.approve)
    assert ship_records(run) == [[], [], [("review",)]]
    lock.release()

    for _ in range(2):
        run.process(run.approve)
    assert run.handled() is None and lock.sent() == []
    assert ship_records(run) == [[], [], [("review",)]]

    lock.stamp()
    run.process(run.approve)
    run.process(run.approve)
    assert (run.handled(), lock.sent()) == (outcome, [CONSUMER_HEAD])


@SHIPS
def test_lock_timeout_with_a_pin_that_stays_fresh_ships_once_on_the_next_poll(
    tmp_path, monkeypatch, ship, finish_line, outcome,
):
    lock = HeldLock(tmp_path, monkeypatch, ship=ship, finish_line=finish_line)
    run = lock.run
    lock.take_on_read(2, stale=False)
    with pytest.raises(RetryableStateError):
        run.process(run.approve)
    lock.release()
    run.process(run.approve)
    run.process(run.approve)
    assert (run.handled(), lock.sent()) == (outcome, [CONSUMER_HEAD])


def test_lock_timeout_entering_the_merge_queue_leaves_the_approve_unhandled(tmp_path, monkeypatch):
    lock = HeldLock(tmp_path, monkeypatch, ship="merge", finish_line="merge")
    run = lock.run
    is_merged = run.actions.is_merged

    def read(*args):
        if lock.db is None:
            lock.take()
        return is_merged(*args)

    monkeypatch.setattr(run.actions, "is_merged", read)
    with pytest.raises(RetryableStateError):
        run.process(run.approve)
    lock.release()
    run.process(run.approve)
    assert run.handled() is None and ship_records(run)[0] == []
    lock.stamp()
    run.process(run.approve)
    assert run.handled() == "merge-queue"


def recheck_fails(run):
    run.intake.change = failed_ci
    run.poll()
    assert run.pin()[1][-1] == ("recheck", "stale", "unsuccessful-required-check")


def pin_expires(run):
    run.intake.now[0] = run.pin()[0]["fresh_until"]


def ship_after_the_gate(tmp_path, monkeypatch, *, ship, finish_line, reads, raised, lapse):
    """A run whose first call of `reads`, the last step before the ship is recorded, runs lapse(run)."""
    run = PinnedConsumer(tmp_path, ship=ship)
    run.factory = replace(run.factory, finish_line=finish_line)
    owner = {"is_merged": run.actions, "_owner_drafted": run.dispatcher, "record": run.dispatcher.followups}[reads]
    original = getattr(owner, reads)
    lapses = [lapse]

    def read(*args, **kwargs):
        if lapses:
            lapses.pop()(run)
            if raised is not None:
                raise raised
        return original(*args, **kwargs) if reads != "_owner_drafted" else True

    monkeypatch.setattr(owner, reads, read)
    return run


UNSENT = pytest.mark.parametrize("ship, finish_line, reads, raised, outcome", [
    ("merge", "merge", "is_merged", None, "merge-queue"),
    ("handoff", "merge", "_owner_drafted", None, "merge-queue"),
    ("merge", "merge", "is_merged", ShipError("unread"), "merge-queue"),
    ("merge", "ready-for-review", "is_merged", ShipError("unread"), "merged"),
    ("after:grok-bot", "ready-for-review", "record", None, "waiting-external"),
    ("after:grok-bot", "merge", "record", None, "waiting-external"),
], ids=["merge-to-queue", "drafted-handoff-to-queue", "queue-read-fails", "merge-read-fails", "approver",
        "watched-approver"])


def approval_of_10(run):
    with run.intake.queue.connect() as db:
        return db.execute("SELECT approve_comment_id FROM ticket_state WHERE ticket_id = 'TEAM-10'").fetchone()[0]


@pytest.mark.parametrize("lapse", [recheck_fails, pin_expires])
@UNSENT
def test_pin_that_lapses_before_an_unsent_ship_is_recorded_leaves_the_approve_unhandled(
    tmp_path, monkeypatch, ship, finish_line, reads, raised, outcome, lapse,
):
    run = ship_after_the_gate(
        tmp_path, monkeypatch, ship=ship, finish_line=finish_line, reads=reads, raised=raised, lapse=lapse,
    )
    with pytest.raises(VerifiedPinStaleError):
        run.process(run.approve)
    run.process(run.approve)
    with run.intake.queue.connect() as db:
        assert queue.pinned_blocked(db, run.intake.now[0]) == {EDGE_10[:2]}
    assert (run.handled(), approval_of_10(run)) == (None, None)
    assert ship_records(run) == [[], [], [("review",)]]
    assert run.actions.approvals == run.actions.handoffs == run.actions.merges == []

    run.intake.change = lambda evidence: evidence
    with run.intake.queue.connect() as db:
        stamp_10(db, at=run.intake.now[0])
    run.process(run.approve)
    assert run.handled() == outcome


@UNSENT
def test_pin_that_stays_fresh_until_an_unsent_ship_is_recorded_ships(
    tmp_path, monkeypatch, ship, finish_line, reads, raised, outcome,
):
    run = ship_after_the_gate(
        tmp_path, monkeypatch, ship=ship, finish_line=finish_line, reads=reads, raised=raised, lapse=PinnedConsumer.poll,
    )
    run.process(run.approve)
    assert run.handled() == ("failed-verdict-ShipError" if raised else outcome)


@pytest.mark.parametrize("lapse", [recheck_fails, pin_expires])
@pytest.mark.parametrize("ship", ["merge", "handoff"])
def test_pin_that_lapses_before_a_retry_enters_the_merge_queue_keeps_the_retry(tmp_path, monkeypatch, ship, lapse):
    run = PinnedConsumer(tmp_path, ship=ship)
    run.factory = replace(run.factory, finish_line="merge")
    error = ShipError("not sent")
    error.write_confirmed, error.retryable = False, True
    with monkeypatch.context() as patch:
        patch.setattr(run.actions, {"merge": "is_merged"}.get(ship, ship), raises(error))
        run.process(run.approve)
    monkeypatch.setattr(run.dispatcher, "_owner_drafted", lambda ticket: True)
    lapses = [lapse]

    def unmet(ticket, head):
        if lapses:
            lapses.pop()(run)
        return False

    monkeypatch.setattr(run.dispatcher, "_pre_ready_unmet", unmet)
    with pytest.raises(VerifiedPinStaleError):
        run.process(run.approve)
    run.process(run.approve)
    with run.intake.queue.connect() as db:
        rows = db.execute("SELECT status, redrive FROM ship_intents WHERE ticket_id = 'TEAM-10'").fetchall()
    assert [tuple(row) for row in rows] == [("failed", "eligible")]
    assert approval_of_10(run) is None

    run.intake.change = lambda evidence: evidence
    with run.intake.queue.connect() as db:
        stamp_10(db, at=run.intake.now[0])
    run.process(run.approve)
    assert (ship_records(run)[0], approval_of_10(run)) == ([("completed",)], "approve-1")
    assert run.actions.merges == run.actions.handoffs == []


@pytest.mark.parametrize("ship, finish_line", [("handoff", "merge"), ("handoff", "ready-for-review"),
                                              ("merge", "ready-for-review")])
def test_crash_during_the_send_is_never_sent_again(tmp_path, ship, finish_line):
    run = PinnedConsumer(tmp_path, ship=ship)
    run.factory = replace(run.factory, finish_line=finish_line)
    sends = []

    def crash(*args, **kwargs):
        sends.append(ship_records(run)[0])
        raise SystemExit("crash")

    run.actions.handoff = run.actions.merge = crash
    with pytest.raises(SystemExit):
        run.process(run.approve)
    run.process(run.approve)
    assert sends == [[("pending",)]]
    assert run.handled() == "ship-unconfirmed"


@pytest.mark.parametrize("ship", ["handoff", "merge"])
def test_lock_timeout_during_a_retry_keeps_the_retry(tmp_path, monkeypatch, ship):
    lock = HeldLock(tmp_path, monkeypatch, ship=ship)
    run = lock.run
    error = ShipError("not sent")
    error.write_confirmed, error.retryable = False, True
    with monkeypatch.context() as patch:
        patch.setattr(run.actions, ship, raises(error))
        run.process(run.approve)
    lock.take_on_read(2)
    with pytest.raises(RetryableStateError):
        run.process(run.approve)
    lock.release()
    run.process(run.approve)
    with run.intake.queue.connect() as db:
        rows = db.execute("SELECT status, redrive FROM ship_intents WHERE ticket_id = 'TEAM-10'").fetchall()
    assert [tuple(row) for row in rows] == [("failed", "eligible")]
    assert lock.sent() == []
    lock.stamp()
    run.process(run.approve)
    run.process(run.approve)
    assert lock.sent() == [CONSUMER_HEAD]


def test_lock_timeout_in_the_approvers_ship_can_be_retried(tmp_path, monkeypatch):
    lock = HeldLock(tmp_path, monkeypatch, ship="after:grok-bot")
    run = lock.run
    run.process(run.approve)
    with run.intake.queue.connect() as db:
        db.execute("INSERT INTO tracked_tickets VALUES ('org/repo', 'TEAM-10', 'linear', 0)")
    ok = comment("ok-1", "ok", author="max-login", created_at=NOW + 30)

    class Source:
        def tracked_tickets(self, wanted):
            return (run.ticket(run.approve, ok),)

    monkeypatch.setattr(
        run.actions, "branch_tip",
        lambda ticket, branch: run.actions.fast_forwards[-1][1] if run.actions.fast_forwards else BASE, raising=False,
    )
    shipper = ReviewShipper(run.dispatcher, Source())
    monkeypatch.setattr(shipper, "_check_stops", lambda *args: None)
    request = ShipRequest("org/repo", "TEAM-10", CONSUMER_HEAD, "grok-bot", "ok-1", "approve-1")
    lock.take_on_read(1)
    with pytest.raises(RetryableStateError):
        shipper.ship(request)
    lock.release()
    with pytest.raises(VerifiedPinStaleError):
        shipper.ship(request)
    assert lock.sent() == []
    lock.stamp()
    shipper.ship(request)
    shipper.ship(request)
    assert lock.sent() == [CONSUMER_HEAD]


def test_pin_that_goes_stale_while_a_handoff_is_recorded_refuses_the_reconciliation(tmp_path, monkeypatch):
    run, snapshot = drifted_to_building(tmp_path)
    set_state = run.actions.set_state

    def label(ticket, state):
        if state == "handed-off":
            with run.intake.queue.connect() as db:
                queue.mark_pin_stale(db, *EDGE_10, at=run.intake.now[0], stage="recheck", reason_code="moved-head")
        set_state(ticket, state)

    monkeypatch.setattr(run.actions, "set_state", label)
    run.dispatcher.process(snapshot)
    assert run.handled() is None
    assert run.actions.states == ["handed-off", "building"]
    assert ship_records(run) == [[], [], [("building",)]]


def test_stale_pin_in_the_merge_queue_neither_merges_nor_blocks_the_next_pr(tmp_path):
    board = Board(tmp_path, ship="merge")
    first, second = board.open("1", "1" * 40), board.open("2", "2" * 40)
    pin = replace(PIN, repo=first.repo.lower(), ticket_id="1", decided_at=1, checked_at=1, fresh_until=1e6)
    board.build_and_approve(first, mergeable=None)
    assert board.state("1")["workflow_state"] == "merge-queue"
    with board.queue.connect() as db:
        queue.stamp_pin(db, pin, at=1)
        queue.mark_pin_stale(db, pin.repo, "1", pin.blocker, at=2, stage="recheck", reason_code="moved-head")
    first.mergeable, first.mergeable_state = True, "clean"
    board.build_and_approve(second)
    board.poll()
    assert (first.merged, second.merged) == (False, True)
    assert board.state("1")["workflow_state"] == "merge-queue"


def test_new_upstream_head_stays_stale_until_new_policy_without_upstream_writes(tmp_path):
    run = PinnedConsumer(tmp_path)
    before, _ = run.pin()
    current = {(ENROLLED, UPSTREAM): replace(POLICY, expected_source_sha=OTHER)}
    satisfied = approved_at(OTHER)(run.intake.read((ENROLLED, UPSTREAM), POLICY))
    assert evaluate_verified_dependency(current[ENROLLED, UPSTREAM], satisfied, now=run.intake.now[0]).satisfied

    run.intake.change = approved_at(OTHER)
    run.feeder.verified_pins = VerifiedPins(current, run.intake.read)
    for _ in range(3):
        run.poll()
        run.assert_refused()
    stale_pin, history = run.pin()
    assert stale_pin == {**before, "state": "stale"}
    assert history == [
        ("intake", "fresh", None), ("recheck", "stale", "moved-head"), ("handoff", "stale", "moved-head"),
    ]
    assert run.feeder.verified_pins.policies == current

    at = run.intake.now[0]
    decision = queue.VerifiedPin(
        *EDGE_10, "TEAM-10", "org/repo", 42, OTHER, BASE, DIGEST, at, at, at + POLICY.max_read_age_seconds,
    )
    with run.intake.queue.connect() as db:
        queue.stamp_pin(db, decision, at=at)
    run.process(run.approve)
    assert (run.handled(), run.actions.merges) == ("merged", [(True, CONSUMER_HEAD)])
    assert run.pin()[1] == [*history, ("intake", "fresh", None)]
    assert run.upstream_writes() == run.upstream


def job_states(run):
    with run.intake.queue.connect() as db:
        jobs = db.execute(
            "SELECT ticket_id, action, state FROM jobs WHERE ticket_id != 'TEAM-7' AND recipient != 'grok'"
        )
        return [tuple(job) for job in jobs]


def test_enrolled_pair_feeds_and_claims_on_verified_pin(tmp_path):
    waiting = consumer("TEAM-11", "TEAM-7")
    run = PinnedConsumer(tmp_path, waiting, reviewed=False)
    intake = run.intake
    pin, history = run.pin()
    assert (pin["consumer"], pin["blocker"], pin["state"]) == ("TEAM-10", "TEAM-7", "fresh")
    assert (pin["source_sha"], pin["base_sha"], pin["artifact_digest"]) == (HEAD, BASE, DIGEST)
    assert history == [("intake", "fresh", None)]

    job = intake.queue.claim("claude")
    assert (job.request.ticket_id, job.request.action) == ("TEAM-10", "build")
    detail = json.loads(job.request.detail)
    assert (detail["base_branch"], detail["gitBranchName"]) == ("dev", consumer("TEAM-10").branch)
    handed_out = intake.published() + job.request.detail
    assert not any(secret in handed_out for secret in (HEAD, BASE, DIGEST, CONTENT.decode()))

    assert intake.queue.claim("claude") is None
    assert job_states(run) == [("TEAM-10", "build", "running")]
    assert intake.state("TEAM-11") == ("waiting-blocked", "waiting on TEAM-7")
    assert intake.linear.issues == [consumer("TEAM-10", "TEAM-7"), waiting]
    assert run.upstream_writes() == run.upstream


def test_unrelated_open_blocker_still_waits(tmp_path):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7", "TEAM-8"))
    for _ in range(2):
        assert intake.enroll() == []
        assert intake.state("TEAM-10") == ("waiting-blocked", "waiting on TEAM-8")
    assert intake.pins() == ([], []) and intake.linear.posted == {}

    assert retry_with(intake, ("TEAM-7", "started"), ("TEAM-8", "completed")) == ["TEAM-10"]
    assert [pin["blocker"] for pin in intake.pins()[0]] == ["TEAM-7"]


def test_unenrolled_consumer_waits_in_both_blocker_waits_calls(tmp_path, monkeypatch):
    intake = Intake(tmp_path, consumer("TEAM-10", "TEAM-7"), consumer("TEAM-11", "TEAM-7"))
    calls = []

    def recorded(*args, **kwargs):
        calls.append(blocker_waits(*args, **kwargs))
        return calls[-1]

    monkeypatch.setattr(runner, "blocker_waits", recorded)
    assert intake.enroll() == ["TEAM-10"]
    assert [{ref.key: wait.reason for ref, wait in waits.items()} for waits in calls] == [
        {"TEAM-11": "waiting on TEAM-7"}, {"TEAM-11": "waiting on TEAM-7"},
    ]


@UPSTREAM_CHANGES
def test_upstream_change_between_stages_fails_closed(tmp_path, change, reason):
    queued = PinnedConsumer(tmp_path / "queued", reviewed=False)
    queued.intake.change = change
    queued.poll()
    assert queued.intake.queue.claim("claude") is None
    assert job_states(queued) == [("TEAM-10", "build", "queued")]
    assert queued.pin()[0]["state"] == "stale"
    assert queued.pin()[1] == [("intake", "fresh", None), ("recheck", "stale", reason)]

    running = PinnedConsumer(tmp_path / "running", ship="handoff", reviewed=False)
    running.poll()
    assert running.intake.queue.claim("claude") is not None
    running.intake.change = change
    running.poll()
    history = [("intake", "fresh", None), ("recheck", "refreshed", None), ("recheck", "stale", reason)]
    assert job_states(running) == [("TEAM-10", "build", "running")]
    assert (running.pin()[0]["state"], running.pin()[1]) == ("stale", history)
    assert running.gate() == REFUSED

    reviewed = PinnedConsumer(tmp_path / "reviewed", ship="handoff")
    reviewed.intake.change = change
    reviewed.assert_refused()
    assert reviewed.pin()[0]["state"] == "stale"
    assert reviewed.pin()[1] == [("intake", "fresh", None), ("handoff", "stale", reason)]


def plain_comment(intake):
    intake.comments = [replace(APPROVAL, body="Approved, ship it.")]


def edit_review_job(path, value):
    def substitute(intake):
        with intake.queue.connect() as db:
            db.execute(
                "UPDATE jobs SET detail = json_set(detail, ?, ?) WHERE ticket_id = 'TEAM-7' AND action = 'review'",
                (path, value),
            )
    return substitute


def upstream_check(**changes):
    def substitute(intake):
        intake.change = with_check(**changes)
    return substitute


def changes_requested(intake):
    Factory(intake.db).job("review", "codex", "c-revise")
    intake.comments = [APPROVAL, Comment("c-revise", "factory-login", REVISE, NOW - 50)]


@pytest.mark.parametrize("substitute, reason", [
    (plain_comment, "missing-approval"),
    (upstream_check(conclusion="neutral"), "unsuccessful-required-check"),
    (upstream_check(name="docs"), "missing-required-check"),
    (edit_review_job("$.pr_number", "43"), "missing-approval"),
    (edit_review_job("$.base_sha", None), "missing-approval"),
    (changes_requested, "changes-requested"),
], ids=[
    "plain-comment", "neutral-check", "unrelated-check", "unrelated-review-job", "missing-base", "changes-requested",
])
def test_plain_comment_neutral_check_unrelated_job_missing_base_or_changes_requested_never_substitute(
    tmp_path, substitute, reason,
):
    intake = Intake(tmp_path / "intake", consumer("TEAM-10", "TEAM-7"))
    substitute(intake)
    assert intake.enroll() == []
    assert intake.state("TEAM-10") == ("waiting-blocked", "waiting on TEAM-7")
    assert intake.pins() == ([], []) and intake.linear.posted == {}

    run = PinnedConsumer(tmp_path / "ship", ship="handoff")
    substitute(run.intake)
    run.assert_refused()
    assert run.pin()[1] == [("intake", "fresh", None), ("handoff", "stale", reason)]


@pytest.mark.parametrize("change, claimed, last", [
    (lambda evidence: evidence, True, ("recheck", "refreshed", None)),
    (moved(head_sha=OTHER), False, ("recheck", "stale", "moved-head")),
], ids=["unchanged", "moved"])
def test_restarted_feeder_reads_the_upstream_before_a_missed_change_can_be_claimed(tmp_path, change, claimed, last):
    run = PinnedConsumer(tmp_path, reviewed=False)
    run.intake.change = change
    run.intake.now[0] = run.pin()[0]["fresh_until"]
    restarted = SQLiteJobQueue(run.intake.db, clock=lambda: run.intake.now[0])
    assert restarted.claim("claude") is None

    run.intake.queue = restarted
    run.feeder = run.intake.feeder(VerifiedPins(PINNED, run.intake.read))
    run.poll()
    assert run.pin()[1] == [("intake", "fresh", None), last]
    assert (restarted.claim("claude") is not None) == claimed


@pytest.mark.parametrize("expected", [HEAD, OTHER], ids=["old-policy", "new-policy-undecided"])
def test_new_head_stays_stale_until_new_policy(tmp_path, expected):
    run = PinnedConsumer(tmp_path, reviewed=False)
    before, _ = run.pin()
    run.intake.change = approved_at(OTHER)
    policies = {(ENROLLED, UPSTREAM): replace(POLICY, expected_source_sha=expected)}
    run.feeder.verified_pins = VerifiedPins(policies, run.intake.read)
    for _ in range(2):
        run.poll()
        assert run.intake.queue.claim("claude") is None
        assert run.pin() == (
            {**before, "state": "stale"}, [("intake", "fresh", None), ("recheck", "stale", "moved-head")]
        )

    policies = {(ENROLLED, UPSTREAM): replace(POLICY, expected_source_sha=OTHER)}
    run.feeder.verified_pins = VerifiedPins(policies, run.intake.read)
    with run.intake.queue.connect() as db:
        stamp_10(db, at=run.intake.now[0], head=OTHER)
    run.poll()
    assert run.pin()[1][-2:] == [("intake", "fresh", None), ("recheck", "refreshed", None)]
    assert run.intake.queue.claim("claude").request.ticket_id == "TEAM-10"


def test_no_stack_merge_completion_or_default_enrollment(tmp_path):
    default = Intake(tmp_path / "default", consumer("TEAM-10", "TEAM-7"))
    assert default.feeder(None).verified_pins.policies == {}
    assert default.poll(None) == [] and default.state("TEAM-10") == ("waiting-blocked", "waiting on TEAM-7")
    assert default.reads == [] and default.pins() == ([], [])

    run = PinnedConsumer(tmp_path / "enrolled", consumer("TEAM-11", "TEAM-7"), ship="handoff")
    relations = list(run.intake.linear.issues)
    run.poll()
    run.process(run.approve)
    assert (run.handled(), run.actions.handoffs) == ("handed-off", [CONSUMER_HEAD])
    assert run.actions.merges == run.actions.fast_forwards == []
    run.poll()

    row = rows(run.intake.db)["TEAM-10"]
    assert (row["base_branch"], row["branch"]) == ("dev", consumer("TEAM-10").branch)
    assert row["stack_parent_pr"] is row["stack_parent_branch"] is row["stack_parent_head_at_feed"] is None
    assert run.intake.state("TEAM-11") == ("waiting-blocked", "waiting on TEAM-7")
    assert run.intake.linear.issues == relations
    assert run.upstream_writes() == run.upstream


def git(root, *args):
    identity = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
                for key, value in (("NAME", "t"), ("EMAIL", "t@example.test"))}
    return subprocess.run(
        ["git", "-C", str(root), *args], text=True, capture_output=True, check=True,
        env={"PATH": os.environ["PATH"], "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1", **identity},
    ).stdout.strip()


class GitBackedGitHub(ConsumerGitHub):
    def __init__(self, root):
        super().__init__()
        self.root = root
        root.mkdir()
        git(root, "init", "-q", "-b", "dev")
        self.base = self.commit("build.py", BUILD)
        git(root, "checkout", "-q", "-b", "max/team-7-work")
        self.upstream = self.commit("upstream.py", "UNSHIPPED = True\n")

    def commit(self, name, text):
        (self.root / name).write_text(text)
        git(self.root, "add", name)
        git(self.root, "commit", "-q", "-m", name)
        return git(self.root, "rev-parse", "HEAD")

    def branch_sha(self, repo, branch):
        return self.base if branch == "dev" else super().branch_sha(repo, branch)

    def create_start_commit(self, repo, base_sha, message):
        return git(self.root, "commit-tree", f"{base_sha}^{{tree}}", "-p", base_sha, "-m", message)

    def create_branch(self, repo, branch, sha):
        super().create_branch(repo, branch, sha)
        git(self.root, "branch", branch, sha)


BUILD = """import hashlib, pathlib, sys
contract = pathlib.Path(sys.argv[1]).read_bytes()
print("sha256:" + hashlib.sha256(contract).hexdigest())
"""


def test_consumer_builds_standalone_without_upstream_checkout(tmp_path):
    intake = Intake(tmp_path / "factory", consumer("TEAM-10", "TEAM-7"))
    github = intake.github = GitBackedGitHub(tmp_path / "origin")
    assert intake.enroll() == ["TEAM-10"]

    checkout = tmp_path / "checkout"
    branch = consumer("TEAM-10").branch
    git(tmp_path, "clone", "-q", "--single-branch", "--branch", branch, github.root.as_uri(), str(checkout))
    start = github.branches["org/repo", branch]
    assert git(checkout, "rev-list", "--all").split() == [start, github.base]
    assert git(checkout, "ls-files") == "build.py"
    with pytest.raises(subprocess.CalledProcessError):
        git(checkout, "cat-file", "-e", github.upstream)

    contract = tmp_path / "contract"
    contract.write_bytes(CONTENT)
    contract.chmod(0o400)
    built = subprocess.run(
        [sys.executable, "build.py", str(contract)], cwd=checkout, text=True, capture_output=True, check=True,
    )
    (pin,), _ = intake.pins()
    assert built.stdout.strip() == pin["artifact_digest"]
    assert git(checkout, "status", "--porcelain") == ""
