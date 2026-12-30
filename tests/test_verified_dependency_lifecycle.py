import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from lib import queue
from lib.dispatch.types import Comment, LabelEvent
from lib.dispatcher import Dispatcher
from lib.factory_md import HoldConfig
from lib.feeder_gates import Ref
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
from tests.test_dispatcher import TRUSTED_LOGINS, FakeGrokDelivery, FakeReviewActions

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


def evaluate(queue, ticket_id, pull_request, comments, *, now, native=(), families=FAMILIES, trusted=TRUSTED):
    read = pull_request.read
    with queue.connect() as connection:
        before = connection.total_changes
        pull_request, reviews = factory_review_evidence(
            connection, ticket_id=ticket_id, pull_request=pull_request, comments=comments, read=read,
            trusted_logins=trusted, families=families, native_reviews=native,
        )
        assert connection.total_changes == before
    evidence = VerifiedDependencyEvidence(
        tracker=TrackerStateSnapshot("project", "team", "review", "Ready for Review", "started", read),
        pull_request=pull_request,
        reviews=reviews,
        checks=ChecksSnapshot((CheckSnapshot("ci", "completed", "success", HEAD, BASE),), read),
        contract_artifact=ContractArtifactSnapshot("contract", True, DIGEST, CONTENT, HEAD, BASE, read),
    )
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
