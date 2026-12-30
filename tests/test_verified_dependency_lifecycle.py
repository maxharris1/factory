import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.types import Comment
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
        with self.queue.connect() as connection:
            connection.execute(
                """CREATE TABLE verdict_acceptances (
                    repo TEXT NOT NULL, ticket_id TEXT NOT NULL, comment_id TEXT NOT NULL,
                    accepted_at REAL NOT NULL, PRIMARY KEY (repo, ticket_id, comment_id))"""
            )
            connection.execute(
                """CREATE TABLE ship_intents (
                    repo TEXT NOT NULL, ticket_id TEXT NOT NULL, comment_id TEXT NOT NULL,
                    head TEXT NOT NULL, policy TEXT NOT NULL, status TEXT NOT NULL,
                    error TEXT, redrive TEXT, PRIMARY KEY (repo, ticket_id, comment_id))"""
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

    def shipped(self, status="completed"):
        with self.queue.connect() as connection:
            connection.execute(
                "INSERT INTO ship_intents VALUES ('org/repo', 'TEAM-7', 'c-approve', ?, 'handoff', ?, NULL, NULL)",
                (HEAD, status),
            )

    def evaluate(self, *comments, native=(), families=FAMILIES, trusted=TRUSTED):
        with self.queue.connect() as connection:
            before = connection.total_changes
            pull_request, reviews = factory_review_evidence(
                connection, ticket_id="TEAM-7", pull_request=PR, comments=comments, read=READ,
                trusted_logins=trusted, families=families, native_reviews=native,
            )
            assert connection.total_changes == before
        evidence = VerifiedDependencyEvidence(
            tracker=TrackerStateSnapshot("project", "team", "review", "Ready for Review", "started", READ),
            pull_request=pull_request,
            reviews=reviews,
            checks=ChecksSnapshot((CheckSnapshot("ci", "completed", "success", HEAD, BASE),), READ),
            contract_artifact=ContractArtifactSnapshot("contract", True, DIGEST, CONTENT, HEAD, BASE, READ),
        )
        return evaluate_verified_dependency(POLICY, evidence, now=NOW)


@pytest.fixture
def factory(tmp_path):
    made = Factory(tmp_path / "orch.db")
    made.job("build", "claude", "c-ready")
    return made


@pytest.mark.parametrize("record", ["shipped", "hold_accepted"])
def test_handled_factory_approval_satisfies_evaluator_without_native_approval(factory, record):
    factory.job("review", "codex", "c-approve")
    getattr(factory, record)()
    assert factory.evaluate(APPROVAL) == VerifiedDependencyResult(
        True, "verified-review-head", source_sha=HEAD, base_sha=BASE, pr_number=42, artifact_digest=DIGEST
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


def test_queue_without_dispatcher_tables_handles_nothing(factory):
    factory.job("review", "codex", "c-approve")
    with factory.queue.connect() as connection:
        connection.execute("DROP TABLE verdict_acceptances")
        connection.execute("DROP TABLE ship_intents")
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
