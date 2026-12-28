from __future__ import annotations

import json
import re
import socket
import sqlite3
import subprocess
import uuid
from collections import Counter
from contextlib import closing, redirect_stdout
from dataclasses import asdict, replace
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path

import pytest

from lib import qa_cloud
from lib.dispatch.constants import STOPPED_POLL_SECONDS
from lib.dispatch.qa import NOT_QA_REASON, EnvFailed, Running, _carried, _live_from_detail, _not_live_payload
from lib.dispatch.holds import HoldCoordinator
from lib.dispatcher import CIResult, Comment, Dispatcher
from lib.evidence.scenarios import LiveScenarios, NotLive
from lib.factory_md import HoldConfig, QaAllocation, QaRunner
from lib.handoff import parse_comment
from lib.qa_cloud import BACKOFF_SECONDS
from lib.qa_lane_progress import Attempt, LaunchFailureClass, Milestone, ProgressRecorder
from lib.qa_provider_eval import provider_report
from lib.qa_runners import RunnerOutage, UsageLimit
from lib.qa_runners.claude_cloud import _workspace_refusal
from lib.queue import JobRequest, SQLiteJobQueue, job_from_row
from lib.update_check import HeadDiff
from tests.qa_support import (
    APPROVALS, HEAD_A, HEAD_B, HEAD_C, REPO, TRUSTED, Harness, Thread, approve_evidence_check, qa_config, qa_report,
    ready, scenarios, verdict,
)
from tests.test_qa_cloud import NEW_JOURNEY_BRIEF, NEW_JOURNEY_ISSUE, Lab, _ready_thread, _set_backoff, doctor_failed, drifted, with_verify
from tests.test_qa_heads import ISSUE, QA_BRIEF
from tests.test_dispatcher import FakeGrokDelivery
from tests.test_qa_hold_wake import _rejected_wakes, _rerun_qa, approve, held, wakes
from tests.test_qa_ruling import OLD_QA_RUNS
from tests.test_qa_scope_table import FakeDiff
from lib import qa_capabilities
from lib.dispatch.qa import MixActivationInputs, _opt_in
from lib.factory_md import QaConfig, QaMix, parse_factory_md
from lib.qa_cloud import TrialApproval
from lib.qa_runners import Lane
from lib.qa_runners.gemini_trial import (
    NEON_LOW, PROVIDER as GEMINI_TRIAL, GeminiTrialRunner, build_invocation, stop_profile,
)
from lib.qa_mixed_policy import ProviderReadiness, SavedQaMix, resolve_activation
from tests.test_qa_mixed_policy import PROFILES
from tests.test_qa_mixed_policy import QA as MIXED_QA
from tests.test_qa_mixed_policy import save_mix
from tests.test_qa_cloud import _StartRecorder, _assignment_events
from tests.test_factory_md import _as_older_reader
from tests.test_qa_gemini_trial import _stop_proof, trial_env  # noqa: F401
from tests.test_qa_runner_policy import NOW, QUALIFIED, READERS, WORKERS

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")


def _partial_comment(tmp_path: Path, outcomes: dict[str, str]) -> str:
    lab = Lab(tmp_path / "lab", lanes=2)
    lab.evidence.update({repo: replace(entry, evidence_url="https://dash.test") for repo, entry in lab.evidence.items()})
    lab.enqueue(ids=3)
    lab.head_outcome.update(outcomes)
    lab.tick(6)
    return lab.only_comment()


@pytest.mark.parametrize(
    "outcomes",
    [{"qa-1": "needs-human", "qa-2": "needs-human", "qa-3": "needs-human"}, {"qa-2": "needs-human"}],
    ids=["all-needs-human", "mixed"],
)
def test_a_partial_report_covers_the_gate_and_keeps_partial(tmp_path: Path, outcomes: dict[str, str]) -> None:
    body = _partial_comment(tmp_path, outcomes)
    run = Harness(tmp_path, replace(qa_config(), gate="block"))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1", "qa-2", "qa-3")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    [(run_id,)] = run.rows("SELECT run_id FROM qa_runs")
    run.post("q1", re.sub(r"<!-- qa-run \S+ -->", f"<!-- qa-run {run_id} -->", body))
    run.poll(2)

    assert run.rows("SELECT result FROM qa_runs WHERE comment_id = 'q1'") == [("PARTIAL",)]
    assert run.dispatcher.qa.evidence(run.thread.snapshot(), "q1").result == "PARTIAL"
    with run.queue.connect() as connection:
        row = connection.execute("SELECT * FROM jobs WHERE action = 'review' AND state = 'queued'").fetchone()
        check = job_from_row(row, connection)
    assert json.loads(check.request.detail)["evidence"]["qa"]["result"] == "PARTIAL"
    assert run.actions.handoffs == []

    approve_evidence_check(run)
    run.poll()
    assert run.actions.handoffs == [HEAD_A]


def test_an_old_qa_runs_table_is_widened_to_accept_partial_and_keeps_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "orch.db"
    with sqlite3.connect(path) as connection:
        connection.execute(OLD_QA_RUNS)
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id,"
            " state, result, comment_id, started_at, finished_at)"
            " VALUES ('run-1', 'maxharris1/factory', '763', ?, 1, 'full', 'claude-cloud', 'primary',"
            " 'job-1', 'reported', 'PASS', 'q1', 1000.0, 1030.0)",
            (HEAD_A,),
        )

    Harness(tmp_path, qa_config())

    with SQLiteJobQueue(path, clock=lambda: 0.0).connect() as connection:
        connection.execute("UPDATE qa_runs SET result = 'PARTIAL'")
        rows = connection.execute("SELECT run_id, result, comment_id, visual FROM qa_runs").fetchall()
        indexes = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'qa_runs'"
        ).fetchall()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE qa_runs SET result = 'MAYBE'")
    assert [tuple(row) for row in rows] == [("run-1", "PARTIAL", "q1", 0)]
    assert "qa_runs_live" in {row[0] for row in indexes}


DESIGN_REFS = ["https://design.example.com/p/1", "docs/design/pricing.png"]


def _brief_with_refs(*refs: str) -> Comment:
    section = "\n### Design reference\n" + "".join(f"- {ref}\n" for ref in refs)
    return replace(NEW_JOURNEY_BRIEF, body=NEW_JOURNEY_BRIEF.body + section)


def _qa_job(
    tmp_path: Path, brief: Comment, *, issue_body: str | None = NEW_JOURNEY_ISSUE
) -> dict:
    run = Harness(tmp_path, qa_config(gate="block"), brief=brief, issue_body=issue_body)
    run.post("r1", ready(HEAD_A), head=HEAD_A)
    run.poll()
    [job] = run.qa_jobs()
    return job


def test_qa_job_detail_carries_design_refs_from_the_brief(tmp_path: Path) -> None:
    assert _qa_job(tmp_path, _brief_with_refs(*DESIGN_REFS))["design_refs"] == DESIGN_REFS


def test_qa_job_detail_omits_design_refs_without_a_design_reference(tmp_path: Path) -> None:
    assert "design_refs" not in _qa_job(tmp_path, NEW_JOURNEY_BRIEF)


def test_qa_job_detail_drops_design_refs_the_brief_renderer_refuses(tmp_path: Path) -> None:
    brief = _brief_with_refs("http://x.test/a", "../secret.png", "docs/design/pricing.png")
    assert _qa_job(tmp_path, brief)["design_refs"] == ["docs/design/pricing.png"]


def test_design_refs_reach_the_lane_brief(tmp_path: Path) -> None:
    lab = Lab(tmp_path)
    lab.run.thread.base = replace(
        lab.run.thread.base, brief_comment=_brief_with_refs(*DESIGN_REFS), issue_body=NEW_JOURNEY_ISSUE,
    )
    lab.run.post("r1", ready(HEAD_A), head=HEAD_A)
    lab.run.poll()
    lab.run.finish("codex", "v1")
    lab.run.post("v1", verdict(HEAD_A, "APPROVE"))
    lab.run.poll()
    lab.tick(2)

    briefs = [lane.brief for lane in lab.launched()]
    assert briefs
    for brief in briefs:
        visual = brief.split("## Visual reference\n", 1)[1].split("\n## ", 1)[0]
        assert all(ref in visual for ref in DESIGN_REFS)


MULTI_CRITERIA_ISSUE = (
    "## Acceptance criteria\n"
    "- qa(bulk-export): export works\n"
    "- unit tests cover payload bounds\n"
    "- docs mention the new field\n"
)


def test_qa_job_detail_persists_legacy_not_live(tmp_path: Path) -> None:
    body = (
        "\n## Verify, live\n"
        "- qa-1 (ac-1): open the page. Pass: tests/test_x.py\n"
        "- Not live: ac-2 (unit tests cover it), ac-3 (docs only)\n"
    )
    run = Harness(tmp_path, qa_config(gate="block"))
    run.post("r1", ready(HEAD_A, body=body), head=HEAD_A)
    run.poll()
    [job] = run.qa_jobs()
    assert job["not_live"] == [
        {"criterion": "ac-2", "reason": "unit tests cover it"},
        {"criterion": "ac-3", "reason": "docs only"},
    ]
    assert qa_cloud.Detail.of(job).ids == ("qa-1",)


def test_qa_job_detail_lists_non_qa_criteria_as_not_live(tmp_path: Path) -> None:
    job = _qa_job(tmp_path, NEW_JOURNEY_BRIEF, issue_body=MULTI_CRITERIA_ISSUE)
    assert job["live"][0]["criterion"] == "ac-1"
    assert job["not_live"] == [
        {"criterion": "ac-2", "reason": NOT_QA_REASON},
        {"criterion": "ac-3", "reason": NOT_QA_REASON},
    ]
    assert all(item["criterion"] != job["live"][0]["criterion"] for item in job["not_live"])
    assert qa_cloud.Detail.of(job).ids == ("qa-1",)


@pytest.mark.parametrize(
    "issue_body",
    [NEW_JOURNEY_ISSUE, None, "No acceptance criteria section\n"],
    ids=["all-live", "missing-issue-body", "no-ac-section"],
)
def test_qa_job_detail_has_empty_not_live_when_every_criterion_is_live(
    tmp_path: Path, issue_body: str | None
) -> None:
    job = _qa_job(tmp_path, NEW_JOURNEY_BRIEF, issue_body=issue_body)
    assert job["not_live"] == []


def test_env_retry_keeps_not_live(tmp_path: Path) -> None:
    lab = Lab(tmp_path, gate="block")
    body = [MULTI_CRITERIA_ISSUE]
    lab.run.thread.base = replace(
        lab.run.thread.base,
        brief_comment=NEW_JOURNEY_BRIEF,
        issue_body=MULTI_CRITERIA_ISSUE,
        read_issue_body=lambda: body[0],
    )
    lab.run.post("r1", ready(HEAD_A), head=HEAD_A)
    lab.run.poll()
    lab.run.finish("codex", "v1")
    lab.run.post("v1", verdict(HEAD_A, "APPROVE"))
    lab.run.poll()
    lab.run.post("q1", qa_report(HEAD_A, "BLOCKED"))
    lab.run.finish("qa", "q1")
    body[0] = "## Acceptance criteria\n- export works\n"
    lab.run.poll(2)

    first, retry = lab.run.qa_jobs()
    assert retry["not_live"] == first["not_live"] == [
        {"criterion": "ac-2", "reason": NOT_QA_REASON},
        {"criterion": "ac-3", "reason": NOT_QA_REASON},
    ]


def test_not_live_payload_is_bounded() -> None:
    entries = tuple(
        NotLive(f"ac-{i}-" + "x" * 40, f"reason-{i}-" + "y" * 300)
        for i in range(1, 26)
    )
    payload = _not_live_payload(LiveScenarios(not_live=entries))
    assert len(payload) == 20
    assert len(payload[0]["criterion"]) == 32
    assert len(payload[0]["reason"]) == 200
    assert _not_live_payload(None) == []


def test_live_from_detail_handles_missing_not_live() -> None:
    rebuilt = _live_from_detail({"live": [], "regression": ["qa-1"], "new": []})
    assert rebuilt.not_live == ()
    assert rebuilt.regression == ("qa-1",)


def _runs(run: Harness) -> list[tuple]:
    return run.rows("SELECT run_id, attempt, state, result, reason, comment_id FROM qa_runs ORDER BY rowid")


def _report(run: Harness, comment_id: str, result: str, *, run_id: str | None = None, attempt: int | None = None,
            head: str = HEAD_A, runner: str = "claude-cloud", arm: str = "primary") -> str:
    body = qa_report(head, result, runner=runner, arm=arm, body="QA lane timed out.\n" if result == "BLOCKED" else None)
    if attempt is not None:
        body = body.replace(" -->", f" attempt={attempt} -->", 1)
    if run_id is not None:
        body += f"\n<!-- qa-run {run_id} -->\n"
    run.now[0] += STOPPED_POLL_SECONDS
    run.post(comment_id, body)
    run.poll()
    return run.rows("SELECT outcome FROM handled_comments WHERE comment_id = ?", comment_id)[0][0]


def _approved(tmp_path: Path) -> Harness:
    run = Harness(tmp_path, qa_config(gate="block"))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    return run


def _retried(tmp_path: Path) -> tuple[Harness, str]:
    run = _approved(tmp_path)
    [(first, *_)] = _runs(run)
    assert _report(run, "q1", "BLOCKED", run_id=first, attempt=1) == "qa-reported"
    run.finish("qa", "q1")
    run.poll()
    assert [row[1:5] for row in _runs(run)] == [
        (1, "cancelled", "BLOCKED", "env-retry"),
        (2, "queued", None, None),
    ]
    return run, first


def test_a_duplicate_report_of_a_reported_run_changes_nothing(tmp_path: Path) -> None:
    run = _approved(tmp_path)
    [(first, *_)] = _runs(run)
    assert _report(run, "q1", "PASS", run_id=first, attempt=1) == "qa-reported"
    run.poll()
    runs, jobs = _runs(run), run.rows("SELECT id, action, state FROM jobs ORDER BY rowid")

    assert _report(run, "q2", "FAIL", run_id=first, attempt=1) == "qa-duplicate"
    assert _report(run, "q3", "FAIL") == "qa-duplicate"
    assert run.dispatcher.qa.record(run.thread.snapshot(), run.thread.comments[-3], {
        "kind": "qa", "from": "grok-bot", "role": "qa", "head": HEAD_A, "result": "FAIL",
        "runner": "claude-cloud", "arm": "primary",
    }) == "qa-duplicate"

    assert _runs(run) == runs
    assert run.rows("SELECT id, action, state FROM jobs ORDER BY rowid") == jobs


@pytest.mark.parametrize("marker", ["run-id", "attempt"])
def test_a_duplicate_attempt_1_report_leaves_the_retry_open(tmp_path: Path, marker: str) -> None:
    run, first = _retried(tmp_path)
    before, jobs = _runs(run), run.rows("SELECT id, state FROM jobs ORDER BY rowid")

    duplicate = {"run_id": first} if marker == "run-id" else {"attempt": 1}
    assert _report(run, "q1b", "BLOCKED", **duplicate) == "qa-duplicate"

    assert _runs(run) == before
    assert run.rows("SELECT id, state FROM jobs ORDER BY rowid") == jobs
    assert run.rows("SELECT workflow_state FROM ticket_state") != [("waiting-max",)]
    assert run.dispatcher.qa.held(run.thread.snapshot(), HEAD_A, False) is None


def test_the_retry_report_still_reports_its_own_run(tmp_path: Path) -> None:
    run, _first = _retried(tmp_path)
    second = _runs(run)[1][0]

    assert _report(run, "q2", "PASS", run_id=second, attempt=2) == "qa-reported"
    assert [row[2:4] for row in _runs(run)] == [("cancelled", "BLOCKED"), ("reported", "PASS")]


@pytest.mark.parametrize("marker", ["run-id", "attempt"])
def test_a_late_failed_job_report_cannot_replace_the_newer_conclusion(tmp_path: Path, marker: str) -> None:
    run = _approved(tmp_path)
    [(first, *_)] = _runs(run)
    run.finish("qa", None)
    run.poll(2)
    second = _runs(run)[1][0]
    assert _report(run, "q2", "PASS", run_id=second, attempt=2) == "qa-reported"
    run.poll()
    before, jobs = _runs(run), run.rows("SELECT id, state FROM jobs ORDER BY rowid")

    late = {"run_id": first} if marker == "run-id" else {"attempt": 1}
    assert _report(run, "q1", "FAIL", **late) == "qa-stale"

    assert _runs(run) == before
    assert before[0][2:5] == ("cancelled", None, "job-failed")
    assert run.rows("SELECT id, state FROM jobs ORDER BY rowid") == jobs


def test_a_late_report_while_the_retry_is_open_is_stale_and_keeps_the_retry_open(tmp_path: Path) -> None:
    run = _approved(tmp_path)
    [(first, *_)] = _runs(run)
    run.finish("qa", None)
    run.poll(2)
    before = _runs(run)

    assert _report(run, "q1", "PASS", run_id=first, attempt=1) == "qa-stale"
    assert _runs(run) == before
    assert before[1][2] == "queued"


def test_a_superseded_open_run_is_stale_and_does_not_count_as_an_env_failure(tmp_path: Path) -> None:
    run = _approved(tmp_path)
    [(first, *_)] = _runs(run)
    with run.queue.connect() as connection:
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, attempt, scope, runner, arm, job_id,"
            " state, reason, started_at, finished_at)"
            " SELECT 'newer', repo, ticket_id, head, round, 1, scope, 'cursor-cloud', arm, job_id,"
            " 'cancelled', 'job-failed', started_at, started_at FROM qa_runs WHERE run_id = ?",
            (first,),
        )
        connection.commit()

    assert _report(run, "q1", "BLOCKED", run_id=first, attempt=1) == "qa-stale"

    assert [row[:4] for row in _runs(run)] == [(first, 1, "stale", "BLOCKED"), ("newer", 1, "cancelled", None)]
    assert run.dispatcher.qa.status(run.thread.snapshot(), HEAD_A) == EnvFailed(1)


def test_an_approve_whose_qa_report_never_lands_retries_then_parks(tmp_path: Path) -> None:
    run = _approved(tmp_path)
    timeout = run.thread.base.factory.qa.timeout_minutes * 60
    run.finish("qa", "lost-1")
    run.now[0] += timeout - 1
    run.poll()
    assert [row[1:5] for row in _runs(run)] == [(1, "queued", None, None)]

    run.poll(2)
    assert [row[1:5] for row in _runs(run)] == [
        (1, "cancelled", None, "job-failed"),
        (2, "queued", None, None),
    ]

    run.finish("qa", "lost-2")
    run.now[0] += timeout
    run.poll(2)
    assert run.dispatcher.qa.status(run.thread.snapshot(), HEAD_A) == EnvFailed(2)
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]


CURSOR_ONLY = QaAllocation(1, (("claude-cloud", 0), ("cursor-cloud", 100)))
CLAUDE_ONLY = QaAllocation(1, (("claude-cloud", 100), ("cursor-cloud", 0)))
CURSOR_ONLY_R2 = QaAllocation(2, (("claude-cloud", 0), ("cursor-cloud", 100)))
CURSOR_ALONE_R2 = QaAllocation(2, (("cursor-cloud", 100),))


def _set_allocation(
    lab: Lab,
    allocation: QaAllocation | None,
    *,
    runners: tuple[str, ...] | None = None,
) -> None:
    factory = lab.run.thread.base.factory
    qa = factory.qa
    assert qa is not None
    updated_runners = (
        tuple(item for item in qa.runners if item.name in runners)
        if runners is not None
        else qa.runners
    )
    lab.run.thread.base = replace(
        lab.run.thread.base,
        factory=replace(factory, qa=replace(qa, runners=updated_runners, allocation=allocation)),
    )


def _fallback_lab(
    tmp_path: Path,
    *,
    allocation: QaAllocation | None = CLAUDE_ONLY,
    hold: bool = False,
) -> tuple[Lab, dict]:
    lab = Lab(
        tmp_path,
        gate="block",
        lanes=1,
        runners=("claude-cloud", "cursor-cloud"),
        allocation=allocation,
    )
    if hold:
        base = lab.run.thread.base
        lab.run.thread.base = replace(
            base,
            factory=replace(
                base.factory,
                ship="merge",
                hold=HoldConfig(label="factory:hold", approver="maxharris1", paths=("src/**",)),
            ),
            changed_files=("src/app.tsx",),
            labels=(),
            label_events=(),
            ticket_url="https://github.com/maxharris1/factory/pull/812",
        )
    _ready_thread(lab)
    lab.run.finish("codex", "v1")
    lab.run.post("v1", verdict(HEAD_A, "APPROVE"))
    lab.run.poll()
    [original] = lab.run.qa_jobs()
    lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
    return lab, original


def test_replayed_poll_after_fallback_keeps_one_primary_and_the_gate(tmp_path: Path) -> None:
    lab, original = _fallback_lab(tmp_path)
    lab.silent.add((0, 1))
    lab.tick()
    lab.run.poll(3)
    lab.tick(2)
    lab.run.poll(2)

    [job] = lab.run.qa_jobs()
    assert job["assignment"] == original["assignment"]
    assert lab.run.rows("SELECT runner, arm FROM qa_runs") == [("cursor-cloud", "primary")]
    assert len(lab.launched()) == 1
    assert lab.fakes["claude-cloud"].launched == []
    assert len(lab.fakes["cursor-cloud"].launched) == 1
    assert lab.run.dispatcher.qa.status(lab.run.thread.snapshot(), HEAD_A) == Running()
    assert lab.run.actions.handoffs == []


@pytest.mark.parametrize("revised", [False, True], ids=["same-policy", "policy-revised"])
def test_env_retry_after_fallback_returns_to_the_assigned_runner(tmp_path: Path, revised: bool) -> None:
    lab, original = _fallback_lab(tmp_path)
    lab.broken[0, 1] = doctor_failed
    lab.tick(3)
    assert lab.header()["result"] == "BLOCKED"
    assert lab.header()["runner"] == "cursor-cloud"
    if revised:
        _set_allocation(lab, CURSOR_ONLY_R2)
    comment_id, (_, body) = list(lab.posted.items())[-1]
    lab.run.post(comment_id, body)
    lab.run.poll(3)

    first, retried = lab.run.qa_jobs()
    assert retried["runner"] == "claude-cloud"
    assert retried["assignment"] == original["assignment"]
    assert lab.run.rows("SELECT attempt, runner, state FROM qa_runs ORDER BY rowid") == [
        (1, "cursor-cloud", "cancelled"),
        (2, "claude-cloud", "queued"),
    ]
    duplicate = (
        qa_report(HEAD_A, "PASS", runner="cursor-cloud").replace(" -->", " attempt=1 -->", 1)
        + f"\n<!-- qa-run {first['run_id']} -->\n"
    )
    lab.run.post("q1-dup", duplicate)
    lab.run.poll()
    assert lab.run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'q1-dup'") == [
        ("qa-duplicate",)
    ]
    assert lab.run.actions.handoffs == []
    assert lab.run.dispatcher.qa.status(lab.run.thread.snapshot(), HEAD_A) == Running()
    assert len(lab.run.qa_jobs()) == 2


@pytest.mark.parametrize("mode", ["resume", "rerun-qa"])
def test_resume_and_same_head_rerun_after_fallback_carry_the_assignment(tmp_path: Path, mode: str) -> None:
    lab, original = _fallback_lab(tmp_path, hold=mode == "rerun-qa")
    if mode == "resume":
        lab.broken[0, 1] = doctor_failed
        _publish(lab)
        lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
        _publish(lab)
        assert lab.run.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]
        _set_allocation(lab, CURSOR_ONLY_R2)
        lab.run.post("a1", "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nRetry QA.")
        lab.run.poll(2)
        expected_attempt = 1
    else:
        _publish(lab)
        assert lab.run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]
        _set_allocation(lab, CURSOR_ONLY_R2)
        lab.run.post("rr-1", _rerun_qa())
        lab.run.poll(2)
        expected_attempt = 2

    requeued = lab.run.qa_jobs()[-1]
    assert requeued["runner"] == "claude-cloud"
    assert requeued["assignment"] == original["assignment"]
    assert lab.run.rows("SELECT attempt, runner, state FROM qa_runs ORDER BY rowid DESC LIMIT 1") == [
        (expected_attempt, "claude-cloud", "queued")
    ]


@pytest.mark.parametrize("allocated", [True, False], ids=["allocated", "unallocated"])
def test_new_head_rerun_redraws_only_when_prior_carried_assignment(tmp_path: Path, allocated: bool) -> None:
    lab, original = _fallback_lab(tmp_path, allocation=CLAUDE_ONLY if allocated else None, hold=True)
    run = lab.run
    factory = run.thread.base.factory
    run.thread.base = replace(
        run.thread.base,
        factory=replace(factory, qa=replace(factory.qa, paths=("src/**",))),
    )
    run.dispatcher.qa.qa_diff = FakeDiff({
        (None, HEAD_A): HeadDiff("p1", (("src/app.tsx", 12),)),
        (HEAD_A, HEAD_B): HeadDiff("p2", (("docs/readme.md", 4),)),
    })
    _publish(lab)
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]

    lab.current_head = HEAD_B
    run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1", "qa-2", pack="demo")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE"))
    run.poll(3)
    assert run.rows("SELECT scope, result FROM qa_runs WHERE head = ?", HEAD_B) == [("none", "PASS")]
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]

    _set_allocation(lab, CURSOR_ONLY_R2 if allocated else None)
    run.post("rr-new", _rerun_qa())
    run.poll(2)
    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'rr-new'") == [
        ("queued-rerun-qa",)
    ]

    rerun = run.qa_jobs()[-1]
    assert rerun["head"] == HEAD_B
    if allocated:
        assert rerun["runner"] == "cursor-cloud"
        assert rerun["assignment"]["revision"] == 2
        assert rerun["assignment"]["assignment_id"] != original["assignment"]["assignment_id"]
    else:
        assert rerun["runner"] == "cursor-cloud"
        assert "assignment" not in rerun


def _last_header(lab: Lab) -> dict[str, str]:
    _, body = list(lab.posted.values())[-1]
    return parse_comment(body).as_dict()


@pytest.mark.parametrize("mode", ["env-retry", "resume", "rerun-qa"])
def test_removed_assigned_runner_keeps_assignment_and_runs_configured_fallback(
    tmp_path: Path, mode: str
) -> None:
    lab, original = _fallback_lab(tmp_path, hold=mode == "rerun-qa")
    if mode == "env-retry":
        lab.broken[0, 1] = doctor_failed
        lab.tick(3)
        assert lab.header()["result"] == "BLOCKED"
        assert lab.header()["runner"] == "cursor-cloud"
        _set_allocation(lab, CURSOR_ALONE_R2, runners=("cursor-cloud",))
        comment_id, (_, body) = list(lab.posted.items())[-1]
        lab.run.post(comment_id, body)
        lab.run.poll(3)
        lab.broken.clear()
    elif mode == "resume":
        lab.broken[0, 1] = doctor_failed
        _publish(lab)
        lab.fakes["claude-cloud"].launch_errors.append(UsageLimit("at limit"))
        _publish(lab)
        assert lab.run.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]
        _set_allocation(lab, CURSOR_ALONE_R2, runners=("cursor-cloud",))
        lab.broken.clear()
        lab.run.post("a1", "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nRetry QA.")
        lab.run.poll(2)
    else:
        _publish(lab)
        assert lab.run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]
        _set_allocation(lab, CURSOR_ALONE_R2, runners=("cursor-cloud",))
        lab.run.post("rr-1", _rerun_qa())
        lab.run.poll(2)

    lab.run.now[0] += 301
    _publish(lab)

    retried = lab.run.qa_jobs()[-1]
    assert retried["runner"] == "cursor-cloud"
    assert retried["assignment"] == original["assignment"]
    latest = _last_header(lab)
    assert latest["result"] == "PASS"
    assert latest["runner"] == "cursor-cloud"
    assert lab.run.rows("SELECT workflow_state FROM ticket_state") != [("waiting-max",)]
    assert lab.fakes["claude-cloud"].launched == []
    expected_launches = 3 if mode == "resume" else 2
    assert len(lab.fakes["cursor-cloud"].launched) == expected_launches


def test_new_head_rerun_uses_current_allocation_when_prior_head_predates_opt_in(
    tmp_path: Path,
) -> None:
    lab, _original = _fallback_lab(tmp_path, allocation=None, hold=True)
    lab.fakes["claude-cloud"].launch_errors.clear()
    run = lab.run
    factory = run.thread.base.factory
    run.thread.base = replace(
        run.thread.base,
        factory=replace(factory, qa=replace(factory.qa, paths=("src/**",))),
    )
    run.dispatcher.qa.qa_diff = FakeDiff({
        (None, HEAD_A): HeadDiff("p1", (("src/app.tsx", 12),)),
        (HEAD_A, HEAD_B): HeadDiff("p2", (("docs/readme.md", 4),)),
    })
    _publish(lab)
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]
    assert len(lab.fakes["claude-cloud"].launched) == 1
    assert lab.fakes["cursor-cloud"].launched == []

    _set_allocation(lab, CURSOR_ONLY_R2)
    lab.current_head = HEAD_B
    run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1", "qa-2", pack="demo")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE"))
    run.poll(3)
    assert run.rows("SELECT scope, runner, result FROM qa_runs WHERE head = ?", HEAD_B) == [
        ("none", "cursor-cloud", "PASS")
    ]

    run.post("rr-new", _rerun_qa())
    run.poll(2)
    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'rr-new'") == [
        ("queued-rerun-qa",)
    ]

    rerun = run.qa_jobs()[-1]
    assert rerun["head"] == HEAD_B
    assert rerun["runner"] == "cursor-cloud"
    assert rerun["assignment"]["revision"] == 2
    assert rerun["assignment"]["selected"]["runner"] == "cursor-cloud"

    _publish(lab)
    latest = _last_header(lab)
    assert latest["result"] == "PASS"
    assert latest["runner"] == "cursor-cloud"
    assert len(lab.fakes["claude-cloud"].launched) == 1
    assert len(lab.fakes["cursor-cloud"].launched) == 1


def test_exhausted_retry_and_superseded_head_stay_separate(tmp_path: Path) -> None:
    lab, _original = _fallback_lab(tmp_path)
    lab.broken[0, 1] = doctor_failed
    _publish(lab)
    _publish(lab)

    run = lab.run
    assert run.dispatcher.qa.status(run.thread.snapshot(), HEAD_A) == EnvFailed(2)
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]
    assert len(run.rows("SELECT id FROM jobs WHERE action = 'qa-env-failed'")) == 1
    assert len(run.qa_jobs()) == 2
    head_a_rows = run.rows(
        "SELECT run_id, head, attempt, runner, state, result, reason FROM qa_runs WHERE head = ? ORDER BY rowid",
        HEAD_A,
    )

    _set_allocation(lab, CURSOR_ONLY_R2)
    lab.current_head = HEAD_B
    run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1", "qa-2", pack="demo")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE"))
    run.poll(2)

    head_b_job = run.qa_jobs()[-1]
    assert head_b_job["head"] == HEAD_B
    assert head_b_job["runner"] == "cursor-cloud"
    assert head_b_job["assignment"]["revision"] == 2
    assert run.rows("SELECT attempt, runner, state FROM qa_runs WHERE head = ?", HEAD_B) == [
        (1, "cursor-cloud", "queued")
    ]
    assert run.dispatcher.qa.status(run.thread.snapshot(), HEAD_B) == Running()
    assert run.rows(
        "SELECT run_id, head, attempt, runner, state, result, reason FROM qa_runs WHERE head = ? ORDER BY rowid",
        HEAD_A,
    ) == head_a_rows

    lab.silent.add((0, 1))
    lab.tick()
    assert run.rows("SELECT state FROM jobs WHERE head = ? AND action = 'qa'", HEAD_B) == [("running",)]
    lab.current_head = HEAD_C
    lab.silent.clear()
    lab.tick(3)
    assert run.rows("SELECT state, reason FROM qa_runs WHERE head = ?", HEAD_B) == [
        ("stale", "head-moved")
    ]
    assert run.dispatcher.qa.status(run.thread.snapshot(), HEAD_B) == EnvFailed(0)


@pytest.mark.parametrize(
    "detail",
    [
        "not-a-dict",
        {"assignment": "not-a-dict"},
        {"assignment": ["claude-cloud"]},
        {"assignment": None},
        {"assignment": {}},
        {"assignment": {"selected": "claude-cloud"}},
        {"assignment": {"selected": {}}},
        {"assignment": {"selected": {"runner": "unknown-runner"}}},
        {"assignment": {"selected": {"runner": 123}}},
    ],
)
def test_carried_assignment_rejects_malformed_records(detail: object) -> None:
    qa = qa_config()
    assert _carried(detail, "cursor-cloud", qa) == ("cursor-cloud", None)


def test_carried_uses_configured_fallback_when_selected_runner_was_removed() -> None:
    both = qa_config()
    cursor_only = replace(both, runners=(QaRunner("cursor-cloud", "full-stack"),))
    local_only = replace(both, runners=(QaRunner("local-docker", "full-stack"),))
    claude_only = replace(both, runners=(QaRunner("claude-cloud", "full-stack"),))
    valid = {
        "assignment": {
            "selected": {"runner": "claude-cloud"},
            "fallbacks": [{"runner": "cursor-cloud"}],
            "assignment_id": "abc",
        }
    }
    assert _carried(valid, "cursor-cloud", both) == ("claude-cloud", valid["assignment"])
    assert _carried(valid, "claude-cloud", cursor_only) == ("cursor-cloud", valid["assignment"])
    assert _carried(valid, "claude-cloud", local_only) == ("local-docker", valid["assignment"])
    assert _carried({}, "cursor-cloud", claude_only) == ("claude-cloud", None)


def test_unallocated_env_retry_after_fallback_keeps_moved_runner_and_no_assignment(tmp_path: Path) -> None:
    lab, original = _fallback_lab(tmp_path, allocation=None)
    assert "assignment" not in original
    lab.broken[0, 1] = doctor_failed
    _publish(lab)

    first, retried = lab.run.qa_jobs()
    assert "assignment" not in first
    assert "assignment" not in retried
    assert retried["runner"] == "cursor-cloud"
    assert lab.run.rows("SELECT attempt, runner, state FROM qa_runs ORDER BY rowid") == [
        (1, "cursor-cloud", "cancelled"),
        (2, "cursor-cloud", "queued"),
    ]


def test_allocation_error_records_a_poll_error_and_queues_the_unallocated_primary(tmp_path: Path) -> None:
    qa = replace(
        qa_config(gate="block"), allocation=CURSOR_ONLY,
        runners=(QaRunner("claude-cloud", "default"), QaRunner("cursor-cloud", "not a token")),
    )
    run = Harness(tmp_path, qa)
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll(2)

    assert run.rows("SELECT error FROM poll_errors") == [("qa-allocation:ValueError",)]
    [job] = run.qa_jobs()
    assert job["runner"] == "claude-cloud"
    assert "assignment" not in job


@pytest.mark.parametrize("valid", [True, False], ids=["allocated", "bad-environment"])
def test_allocation_applies_to_skipped_head_and_first_live_rerun(tmp_path: Path, valid: bool) -> None:
    run = held(tmp_path, replace(qa_config(), allocation=CURSOR_ONLY))
    approve(run, body="")
    run.poll(3)
    assert run.rows("SELECT scope, runner FROM qa_runs") == [("none", "cursor-cloud")]
    assert run.qa_jobs() == []

    run.thread.base = replace(run.thread.base, brief_comment=QA_BRIEF, issue_body=ISSUE)
    if not valid:
        factory = run.thread.base.factory
        qa = replace(factory.qa, runners=(factory.qa.runners[0], QaRunner("cursor-cloud", "not a token")))
        run.thread.base = replace(run.thread.base, factory=replace(factory, qa=qa))
    run.post("rr-1", _rerun_qa())
    run.poll(2)
    [job] = run.qa_jobs()
    if valid:
        assert job["runner"] == job["assignment"]["selected"]["runner"] == "cursor-cloud"
    else:
        assert run.rows("SELECT error FROM poll_errors") == [("qa-allocation:ValueError",)]
        assert job["runner"] == "claude-cloud"
        assert "assignment" not in job


def test_disabled_qa_queues_nothing(tmp_path: Path) -> None:
    run = Harness(tmp_path, None)
    approve(run)
    run.poll(2)
    assert run.qa_jobs() == run.qa_runs() == []


def test_unallocated_qa_keeps_runner_order(tmp_path: Path) -> None:
    qa = qa_config()
    run = Harness(tmp_path, replace(qa, runners=qa.runners[::-1]))
    approve(run)
    run.poll(2)
    [job] = run.qa_jobs()
    assert (job["runner"], job["arm"]) == ("cursor-cloud", "primary")
    assert "assignment" not in job


def test_parallel_shootout_runners_do_not_supersede_each_other(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config(shootout=True))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll(2)
    assert [(job["runner"], job["arm"]) for job in run.qa_jobs()] == [
        ("claude-cloud", "primary"), ("cursor-cloud", "shootout")
    ]
    assert all("assignment" not in job for job in run.qa_jobs())
    shootout = run.rows("SELECT run_id FROM qa_runs WHERE arm = 'shootout'")[0][0]
    primary = run.rows("SELECT run_id FROM qa_runs WHERE arm = 'primary'")[0][0]

    assert _report(run, "q1", "PASS", run_id=shootout, attempt=1, runner="cursor-cloud", arm="shootout") == (
        "qa-reported"
    )
    assert _report(run, "q2", "PASS", run_id=primary, attempt=1) == "qa-reported"


def test_an_unknown_run_marker_is_unmatched_and_never_falls_back(tmp_path: Path) -> None:
    run = _approved(tmp_path)
    before = _runs(run)

    assert _report(run, "q1", "PASS", run_id="not-a-run", attempt=1) == "qa-unmatched"
    assert _report(run, "q2", "PASS", attempt=7) == "qa-unmatched"
    assert _runs(run) == before


def test_an_off_head_report_is_stale_once_then_duplicate(tmp_path: Path) -> None:
    run = _approved(tmp_path)
    [(first, *_)] = _runs(run)
    run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1")), head=HEAD_B)
    run.poll()

    assert _report(run, "q1", "FAIL", run_id=first, attempt=1) == "qa-stale"
    assert _report(run, "q2", "PASS", run_id=first, attempt=1) == "qa-duplicate"
    assert run.rows("SELECT state, result, comment_id FROM qa_runs WHERE run_id = ?", first) == [
        ("stale", "FAIL", "q1")
    ]


def test_a_duplicate_report_after_a_waiver_keeps_the_head_covered(tmp_path: Path) -> None:
    run, first = _retried(tmp_path)
    second = _runs(run)[1][0]
    assert _report(run, "q2", "BLOCKED", run_id=second, attempt=2) == "qa-reported"
    run.finish("qa", "q2")
    run.poll()
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]
    run.post("w1", f"/qa waive {HEAD_A}\nverified on staging")
    run.poll()
    assert run.rows("SELECT head FROM qa_waivers") == [(HEAD_A,)]
    covered = run.dispatcher.qa.status(run.thread.snapshot(), HEAD_A)

    assert _report(run, "q1b", "BLOCKED", run_id=first, attempt=1) == "qa-duplicate"
    assert _report(run, "q2b", "FAIL", run_id=second, attempt=2) == "qa-duplicate"

    assert run.dispatcher.qa.status(run.thread.snapshot(), HEAD_A) == covered
    assert run.rows("SELECT head FROM qa_waivers") == [(HEAD_A,)]


@pytest.mark.parametrize("policy", ["reversed", "unchanged", "allocated", "shootout", "local"])
def test_explicit_env_resume_uses_current_order_only_for_an_unallocated_cloud_pair(
    tmp_path: Path, policy: str,
) -> None:
    run = _approved(tmp_path)
    factory = run.thread.base.factory
    qa = factory.qa
    order = qa.runners if policy == "unchanged" else qa.runners[::-1]
    if policy == "local":
        order = (QaRunner("local-docker", "full-stack"), qa.runners[0])
    updated = replace(
        qa, runners=order, shootout=policy == "shootout",
        allocation=CURSOR_ONLY_R2 if policy == "allocated" else None,
    )
    run.thread.base = replace(run.thread.base, factory=replace(factory, qa=updated))
    for attempt, comment_id in ((1, "q1"), (2, "q2")):
        assert _report(run, comment_id, "BLOCKED", attempt=attempt) == "qa-reported"
        run.finish("qa", comment_id)
        run.poll(2)
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]
    first, retry = run.qa_jobs()
    assert first["runner"] == retry["runner"] == "claude-cloud"
    run.post("a1", "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nRetry QA.")
    run.poll(4)
    first, retry, resumed = run.qa_jobs()
    expected = "cursor-cloud" if policy == "reversed" else "claude-cloud"
    assert resumed["runner"] == expected
    assert "assignment" not in resumed
    assert resumed["run_id"] not in {first["run_id"], retry["run_id"]}
    for key in ("head", "scope", "scenarios", "live", "arm"):
        assert resumed[key] == first[key]
    assert run.rows("SELECT attempt, runner, state FROM qa_runs ORDER BY rowid") == [
        (1, "claude-cloud", "cancelled"), (2, "claude-cloud", "cancelled"), (1, expected, "queued"),
    ]
    assert run.actions.handoffs == []


def _resumed(tmp_path: Path) -> Harness:
    run = _approved(tmp_path)
    for attempt, comment_id in ((1, "q1"), (2, "q2")):
        assert _report(run, comment_id, "BLOCKED", attempt=attempt) == "qa-reported"
        run.finish("qa", comment_id)
        run.poll(2)
    run.post("a1", "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nRetry QA.")
    run.poll(2)
    assert [row[1:3] for row in _runs(run)] == [(1, "cancelled"), (2, "cancelled"), (1, "queued")]
    return run


def test_a_repeated_attempt_number_cannot_consume_the_resumed_run(tmp_path: Path) -> None:
    run = _resumed(tmp_path)
    resumed = _runs(run)[-1][0]

    assert _report(run, "q1b", "BLOCKED", attempt=1) == "qa-unmatched"
    run.poll()
    assert _runs(run)[-1][2] == "queued"
    assert len(run.qa_jobs()) == 3

    assert _report(run, "fresh", "PASS", run_id=resumed, attempt=1) == "qa-reported"
    assert _runs(run)[-1][2:4] == ("reported", "PASS")
    assert len(run.qa_jobs()) == 3


def test_the_job_handoff_settles_a_repeated_attempt_number(tmp_path: Path) -> None:
    run = _resumed(tmp_path)
    with run.queue.connect() as connection:
        connection.execute(
            "UPDATE jobs SET handoff_comment_id = 'fresh' WHERE id = (SELECT job_id FROM qa_runs ORDER BY rowid DESC)"
        )
        connection.commit()

    assert _report(run, "fresh", "PASS", attempt=1) == "qa-reported"
    assert _runs(run)[-1][2:4] == ("reported", "PASS")


def _diagnosis_lab(tmp_path: Path, gate: str = "block", ids: tuple[str, ...] = ("qa-1",)) -> Lab:
    lab = Lab(tmp_path, lanes=1, gate=gate)
    with_verify(lab)
    for repo, entry in lab.evidence.items():
        lab.evidence[repo] = replace(entry, evidence_url="https://dash.test")
    run = lab.run
    run.post("r1", ready(HEAD_A, body=scenarios(*ids, pack="demo")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    return lab


def _publish(lab: Lab) -> None:
    count = len(lab.posted)
    lab.tick(7)
    assert len(lab.posted) == count + 1
    comment_id, (_, body) = list(lab.posted.items())[-1]
    lab.run.post(comment_id, body)
    lab.run.poll(3)


def _diagnosis(run: Harness, action: str) -> dict:
    [(detail,)] = run.rows("SELECT detail FROM jobs WHERE action = ?", action)
    payload = json.loads(detail)
    return payload.get("qa_findings", payload)["diagnosis"]


def _lost_draft(result: dict) -> None:
    result.update(status="ISSUES", method="verify-live")
    result["scenarios"][0].update(result="failed", cause="product", findings=[{"observed": "draft lost"}])


def _retained_draft(result: dict) -> None:
    result.update(method="verify-live")
    result["scenarios"][0].update(observed="draft retained")


@pytest.mark.parametrize("gate,action", [("block", "fix"), ("report", "qa-failed")])
def test_product_diagnosis_compares_observations_and_separates_drift(tmp_path: Path, gate: str, action: str) -> None:
    lab = _diagnosis_lab(tmp_path, gate, ("qa-1", "qa-2"))
    if gate == "block":
        lab.broken[0, 1] = doctor_failed
        _publish(lab)

    def mixed(result: dict) -> None:
        _lost_draft(result)
        drifted(1)(result)
        result["scenarios"][1].update(observed="button renamed")

    lab.broken[0, 1] = mixed
    lab.broken[1, 1] = _retained_draft
    _publish(lab)
    run = lab.run
    run_id, attempt, _, _, _, comment_id = _runs(run)[-1]
    assert attempt == (2 if gate == "block" else 1)
    diagnosis = _diagnosis(run, action)
    assert diagnosis["head"] == HEAD_A
    assert (diagnosis["scenario"], diagnosis["criterion"]) == ("qa-1", "ac-1")
    assert "draft lost" in diagnosis["observed_result"] and "draft retained" in diagnosis["observed_result"]
    assert diagnosis["attribution"] == {"cause": "product-defect", "role": "builder", "inconclusive": False}
    assert diagnosis["source"] == {
        "run_id": run_id, "attempt": attempt, "runner": "claude-cloud", "arm": "primary", "lane": 1,
        "comment_id": comment_id, "link": f"comment:{comment_id}",
        "evidence_link": f"https://dash.test/qa/runs/{run_id}",
    }
    assert "qa-1" in diagnosis["next_check"] and HEAD_A[:7] in diagnosis["next_check"]
    assert run.dispatcher.qa.held(run.thread.snapshot(), HEAD_A, False)["diagnosis"] == diagnosis
    drift = _diagnosis(run, "qa-skill-drift")
    assert drift["scenario"] == "qa-2" and "button renamed" in drift["observed_result"]
    assert drift["attribution"] == {"cause": "drift", "role": "qa", "inconclusive": False}
    assert "maintain-verification-skill" in drift["next_check"] and "verify-live" in drift["next_check"]


def test_carried_fail_preserves_the_source_diagnosis_in_the_hold_wake(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="report")
    with_verify(lab)
    run = lab.run
    factory = run.thread.base.factory
    paths = ("src/**",)
    run.thread.base = replace(
        run.thread.base,
        factory=replace(factory, ship="merge", hold=HoldConfig(paths=paths), qa=replace(factory.qa, paths=paths)),
        changed_files=("src/app.tsx",),
        labels=(),
        label_events=(),
    )
    run.dispatcher.qa.qa_diff = FakeDiff({
        (None, HEAD_A): HeadDiff("p1", (("src/app.tsx", 12),)),
        (HEAD_A, HEAD_B): HeadDiff("p2", (("docs/readme.md", 4),)),
    })
    body = scenarios("qa-1", pack="demo")
    approve(run, body)
    run.poll()
    lab.broken[0, 1] = _lost_draft
    lab.broken[1, 1] = _retained_draft
    _publish(lab)

    lab.current_head = HEAD_B
    run.post("r2", ready(HEAD_B, body=body), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE"))
    run.poll(3)

    first, carried = wakes(run)
    assert (first["head"], carried["head"]) == (HEAD_A, HEAD_B)
    original = first["qa"]["diagnosis"]
    assert original["attribution"]["cause"] == "product-defect"
    assert run.rows("SELECT scope, result, reason FROM qa_runs WHERE head = ?", HEAD_B) == [
        ("none", "FAIL", f"carried:{original['source']['run_id']}")
    ]
    assert carried["qa"]["diagnosis"] == original
    assert _diagnosis(run, "qa-failed") == original


def test_fix_preserves_the_report_diagnosis_after_the_head_moves(tmp_path: Path) -> None:
    lab = _diagnosis_lab(tmp_path)
    lab.broken[0, 1] = _lost_draft
    lab.broken[1, 1] = _retained_draft
    _publish(lab)
    run = lab.run
    report_id = _runs(run)[0][-1]
    original = run.dispatcher.qa.fix(run.thread.snapshot(), report_id).diagnosis
    assert original.attribution.cause == "product-defect"
    run.thread.head = HEAD_B
    assert run.dispatcher.qa.fix(run.thread.snapshot(), report_id).diagnosis == original


@pytest.mark.parametrize("base,cause,role", [
    (_lost_draft, "pre-existing", "product-owner"),
    (None, "unknown", "qa"),
])
def test_diagnosis_needs_comparable_base_evidence(tmp_path: Path, base, cause: str, role: str) -> None:
    lab = _diagnosis_lab(tmp_path)
    lab.broken[0, 1] = _lost_draft
    if base:
        lab.broken[1, 1] = base
    _publish(lab)
    diagnosis = _diagnosis(lab.run, "fix")
    assert diagnosis["attribution"] == {"cause": cause, "role": role, "inconclusive": base is None}
    assert diagnosis["observed_result"].startswith("absent evidence:") == (base is None)


@pytest.mark.parametrize("outcome,cause,role,observation,check", [
    ("doctor", "setup-failure", "lane-operator", "502 on /health", "doctor"),
    ("inconclusive", "unknown", "qa", "absent evidence:", "observation"),
    ("corrupt", "invalid-evidence", "qa", "artifact-mismatch", "manifest"),
    ("dropped", "invalid-evidence", "qa", "dropped-twice", "manifest"),
])
def test_parked_diagnosis_uses_the_retried_run(
    tmp_path: Path, outcome: str, cause: str, role: str, observation: str, check: str,
) -> None:
    lab = _diagnosis_lab(tmp_path)
    if outcome == "corrupt":
        lab.corrupt[0, 1] = {"s-1/after-screenshot.png"}
    else:
        lab.broken[0, 1] = doctor_failed
    _publish(lab)
    if outcome == "inconclusive":
        lab.broken.clear()
        lab.head_outcome["qa-1"] = "inconclusive"
    if outcome == "dropped":
        lab.broken[0, 1] = lab.broken[0, 2] = lambda result: result.pop("commit")
    _publish(lab)
    run = lab.run
    diagnosis = _diagnosis(run, "qa-env-failed")
    assert run.dispatcher.qa.held(run.thread.snapshot(), HEAD_A, False)["diagnosis"] == diagnosis
    assert (diagnosis["head"], diagnosis["criterion"], diagnosis["scenario"]) == (HEAD_A, "ac-1", "qa-1")
    assert diagnosis["source"]["run_id"] == _runs(run)[1][0]
    assert diagnosis["source"]["attempt"] == 2
    assert diagnosis["source"]["lane"] == (2 if outcome == "dropped" else 1)
    assert diagnosis["attribution"] == {"cause": cause, "role": role, "inconclusive": True}
    assert observation in diagnosis["observed_result"]
    assert check in diagnosis["next_check"]
    first = run.dispatcher.qa.diagnose(run.thread.snapshot(), head=HEAD_A, report_id=_runs(run)[0][-1])
    assert first.source.attempt == 1 and first.source.run_id == _runs(run)[0][0]
    assert first.attribution.cause == ("invalid-evidence" if outcome == "corrupt" else "setup-failure")


def test_parked_job_failure_diagnosis_has_no_lane_or_observation(tmp_path: Path) -> None:
    run = _approved(tmp_path)
    for _ in range(2):
        run.finish("qa", None)
        run.poll(3)
    diagnosis = _diagnosis(run, "qa-env-failed")
    assert diagnosis["source"]["attempt"] == 2 and diagnosis["source"]["lane"] is None
    assert diagnosis["criterion"] == "ac-1"
    assert diagnosis["attribution"] == {"cause": "setup-failure", "role": "lane-operator", "inconclusive": True}
    assert diagnosis["observed_result"].startswith("absent evidence: job-failed")


@pytest.mark.parametrize("gap,cause,role", [
    ("doctor failed at startup", "setup-failure", "lane-operator"),
    ("artifact-missing after screenshot", "invalid-evidence", "qa"),
    ("fixture pack unavailable", "fixture-unavailable", "fixture-owner"),
    ("no result uploaded", "unknown", "qa"),
])
def test_report_only_diagnosis_identifies_the_blocked_scenario(tmp_path: Path, gap: str, cause: str, role: str) -> None:
    run = Harness(tmp_path, qa_config())
    body = f"| qa-1 | ac-1 | Verified |\n| qa-2 | ac-3 | Not run |\n\nGaps:\n- qa-2: {gap}\n"
    run.post("q1", qa_report(HEAD_A, "BLOCKED", body=body), head=HEAD_B)
    diagnosis = run.dispatcher.qa.diagnose(run.thread.snapshot(), head=HEAD_B, report_id="q1")
    assert (diagnosis.head, diagnosis.criterion, diagnosis.scenario) == (HEAD_A, "ac-3", "qa-2")
    assert (diagnosis.attribution.cause, diagnosis.attribution.role) == (cause, role)
    assert diagnosis.attribution.inconclusive and gap in diagnosis.observed_result
    assert diagnosis.source.comment_id == "q1" and diagnosis.source.run_id is None


def test_diagnosis_rejects_corrupt_artifacts_on_a_failed_scenario(tmp_path: Path) -> None:
    lab = _diagnosis_lab(tmp_path)
    lab.broken[0, 1] = _lost_draft
    lab.broken[1, 1] = _retained_draft
    lab.corrupt[0, 1] = {"s-1/after-screenshot.png"}
    _publish(lab)
    diagnosis = _diagnosis(lab.run, "fix")
    assert diagnosis["attribution"] == {"cause": "invalid-evidence", "role": "qa", "inconclusive": True}
    assert "after-screenshot.png" in diagnosis["observed_result"]


def _refused_hold(
    tmp_path: Path, *, outage: bool = False, allocation: QaAllocation | None = None, shootout: bool = False,
    refusals: int = 1,
) -> tuple[Lab, str]:
    lab = Lab(
        tmp_path, lanes=1, runners=("claude-cloud", "cursor-cloud"), gate="report",
        allocation=allocation, shootout=shootout,
    )
    run = lab.run
    base = run.thread.base
    run.thread.base = replace(
        base,
        factory=replace(
            base.factory,
            ship="merge",
            hold=HoldConfig(label="factory:hold", approver="maxharris1", paths=("src/**",)),
        ),
        changed_files=("src/app.tsx",),
        labels=(),
        label_events=(),
        ticket_url="https://github.com/maxharris1/factory/pull/812",
    )
    lab.fakes["claude-cloud"].launch_errors.append(_workspace_refusal("/w", "", first_account=True))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1", "qa-2", pack="demo")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    if outage:
        _set_backoff(lab, "cursor-cloud")
        lab.fakes["claude-cloud"].launch_errors.insert(0, RunnerOutage("claude --cloud launch timed out"))
        lab.tick()
        run.now[0] += BACKOFF_SECONDS + 1
    lab.tick(3)
    assert len(lab.posted) == (2 if shootout else 1)
    for comment_id, (_, body) in lab.posted.items():
        run.post(comment_id, body)
    run.poll(3)
    [(run_id,)] = run.rows("SELECT run_id FROM qa_runs WHERE runner = 'claude-cloud' AND result = 'BLOCKED'")
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]
    assert _progress(lab, run_id).launch_failure == LaunchFailureClass.WORKSPACE_REFUSED
    factory = run.thread.base.factory
    run.thread.base = replace(
        run.thread.base, factory=replace(factory, qa=replace(factory.qa, runners=factory.qa.runners[::-1]))
    )
    if refusals == 2:
        run.post("rr-refused", _rerun_qa())
        run.poll()
        assert _outcome(run, "rr-refused") == "queued-rerun-qa"
        lab.fakes["claude-cloud"].launch_errors.append(_workspace_refusal("/w", "", first_account=True))
        _publish(lab)
        _rebuild(run)
        [(run_id,)] = run.rows(
            "SELECT run_id FROM qa_runs WHERE runner = 'claude-cloud' AND result = 'BLOCKED' AND attempt = 2"
        )
        assert _progress(lab, run_id).launch_failure == LaunchFailureClass.WORKSPACE_REFUSED
    return lab, run_id


def _lane(lab: Lab, run_id: str) -> tuple[str, int]:
    [lane] = lab.run.rows("SELECT lane_id, attempt FROM qa_lanes WHERE run_id = ?", run_id)
    return lane


def _progress(lab: Lab, run_id: str):
    lane_id, attempt = _lane(lab, run_id)
    return ProgressRecorder(lab.run.queue.path.parent / "qa-progress").load(
        Attempt(lane_id, run_id, attempt, "claude-cloud")
    )


def _recover(head: str, run_id: str) -> str:
    return (
        f"<!-- orch:v1 kind=retry from=approver role=approver head={head} -->\n\n"
        f"**Re-run QA on current primary**\n<!-- qa-run {run_id} -->\nClaude refused the workspace.\n"
    )


def _outcome(run: Harness, comment_id: str) -> str:
    [(outcome,)] = run.rows("SELECT outcome FROM handled_comments WHERE comment_id = ?", comment_id)
    return outcome


def _rebuild(run: Harness) -> None:
    run.queue = SQLiteJobQueue(run.queue.path, clock=lambda: run.now[0])
    run.dispatcher = Dispatcher(
        run.queue.path,
        run.queue,
        trusted_logins=TRUSTED,
        review_actions=run.actions,
        grok_delivery=FakeGrokDelivery(),
        approvals=APPROVALS,
    )
    run.thread.dispatcher = run.dispatcher


@pytest.mark.parametrize("refusals", [1, 2])
def test_primary_recovery_after_workspace_refusal_queues_one_cursor_run(tmp_path: Path, refusals: int) -> None:
    lab, failed_run = _refused_hold(tmp_path, refusals=refusals)
    run = lab.run
    failed = run.qa_jobs()[-1]
    hold = run.rows("SELECT * FROM ship_holds")

    run.post("rc-1", _recover(HEAD_A, failed_run))
    run.poll()

    assert _outcome(run, "rc-1") == "queued-primary-recovery"
    recovered = run.qa_jobs()[-1]
    assert len(run.qa_jobs()) == refusals + 1
    assert (recovered["state"], recovered["runner"], recovered["arm"]) == ("queued", "cursor-cloud", "primary")
    assert "assignment" not in recovered
    for key in ("head", "scope", "scenarios", "live", "visual_gaps"):
        assert recovered.get(key) == failed.get(key), key
    assert [(recovered["base_commit"],)] == run.rows("SELECT base_commit FROM qa_lanes WHERE run_id = ?", failed_run)
    assert run.rows("SELECT attempt, runner, state, result, reason FROM qa_runs ORDER BY rowid") == [
        *[(1, "claude-cloud", "cancelled", "BLOCKED", "rerun-qa")][:refusals - 1],
        (refusals, "claude-cloud", "cancelled", "BLOCKED", "rerun-qa:primary-recovery"),
        (refusals + 1, "cursor-cloud", "queued", None, None),
    ]
    assert run.rows("SELECT attempt FROM jobs WHERE action = 'qa' AND state = 'queued'") == [(refusals + 1,)]
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]
    assert run.rows("SELECT * FROM ship_holds") == hold
    assert run.actions.handoffs == []

    with run.queue.connect() as connection:
        connection.execute("DELETE FROM handled_comments WHERE comment_id = 'rc-1'")
        connection.commit()
    _rebuild(run)
    run.poll()
    assert _outcome(run, "rc-1") == "queued-primary-recovery"
    run.post("rc-1", _recover(HEAD_A, failed_run))
    run.post("rc-2", _recover(HEAD_A, failed_run))
    run.poll()
    assert _outcome(run, "rc-2") == "rejected-retry-job-active"
    assert len(run.qa_jobs()) == refusals + 1
    assert len(run.rows("SELECT 1 FROM qa_runs")) == refusals + 1

    lab.tick(3)
    assert len(lab.fakes["cursor-cloud"].launched) == 1
    assert len(lab.fakes["claude-cloud"].launched) == 0
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]
    assert run.rows("SELECT * FROM ship_holds") == hold
    assert run.actions.handoffs == []


def _assert_refused(
    lab: Lab, body: str, outcome: str, *, author: str = "maxharris1", at: float | None = None,
    comment_id: str = "rc-1",
) -> None:
    run = lab.run

    def work():
        return {
            "jobs": run.rows("SELECT * FROM jobs WHERE action != 'rejected' ORDER BY rowid"),
            "runs": run.rows("SELECT * FROM qa_runs ORDER BY rowid"),
            "lanes": run.rows("SELECT * FROM qa_lanes ORDER BY rowid"),
            "holds": run.rows("SELECT * FROM ship_holds"),
            "ticket": run.rows("SELECT * FROM ticket_state"),
            "launches": lab.launched(),
        }

    before = work()

    run.thread.post(comment_id, body, author=author, at=run.now[0] if at is None else at)
    run.poll()

    assert _outcome(run, comment_id) == outcome
    assert work() == before
    assert not run.actions.handoffs


@pytest.mark.parametrize("failure", [
    None, LaunchFailureClass.UNKNOWN, LaunchFailureClass.CONFIG, LaunchFailureClass.CHECKOUT,
    LaunchFailureClass.CLI_REJECTED, LaunchFailureClass.NO_REPLY,
])
def test_primary_recovery_requires_confirmed_workspace_refusal(
    tmp_path: Path, failure: LaunchFailureClass | None,
) -> None:
    lab, failed = _refused_hold(tmp_path)
    progress = _progress(lab, failed)
    assert progress.reached == Milestone.LAUNCH_CALLED
    ProgressRecorder(tmp_path / "qa-progress").save(replace(progress, launch_failure=failure))
    _assert_refused(lab, _recover(HEAD_A, failed), "rejected-recovery-not-refused")
    _assert_ordinary_rerun(lab.run)


@pytest.mark.parametrize("change", [
    "UPDATE qa_lanes SET agent_id = 'session_qa_1'",
    "UPDATE qa_lanes SET agent_url = 'https://example.test/session'",
    "UPDATE qa_lanes SET state = 'timed-out', agent_id = 'session_qa_1'",
    "UPDATE qa_lanes SET runner = 'cursor-cloud'",
    "UPDATE qa_lanes SET reason = 'launch-failed:RunnerOutage'",
    "UPDATE qa_runs SET result = 'FAIL'",
    "UPDATE qa_runs SET cause = 'product'",
])
def test_primary_recovery_refuses_conflicting_evidence(tmp_path: Path, change: str) -> None:
    lab, failed = _refused_hold(tmp_path)
    with lab.run.queue.connect() as connection:
        connection.execute(change)
    _assert_refused(lab, _recover(HEAD_A, failed), "rejected-recovery-not-refused")
    _assert_ordinary_rerun(lab.run)


@pytest.mark.parametrize("case,outcome", [
    ("no-lanes", "rejected-recovery-no-proof"),
    ("no-progress", "rejected-recovery-no-proof"),
    ("other-run", "rejected-recovery-no-proof"),
    ("accepted", "rejected-recovery-not-refused"),
])
def test_primary_recovery_requires_attempt_bound_progress(tmp_path: Path, case: str, outcome: str) -> None:
    lab, failed = _refused_hold(tmp_path)
    recorder = ProgressRecorder(tmp_path / "qa-progress")
    progress = _progress(lab, failed)
    if case == "no-lanes":
        with lab.run.queue.connect() as connection:
            connection.execute("DELETE FROM qa_lanes")
    elif case == "no-progress":
        recorder.path_for(progress.attempt).unlink()
    elif case == "other-run":
        recorder.save(replace(progress, attempt=replace(progress.attempt, run_id="another-run")))
    else:
        recorder.record(progress.attempt, Milestone.RUNNER_ACCEPTED, lab.run.now[0])
    _assert_refused(lab, _recover(HEAD_A, failed), outcome)


def test_primary_recovery_refuses_stale_head(tmp_path: Path) -> None:
    lab, failed = _refused_hold(tmp_path)
    _assert_refused(lab, _recover(HEAD_B, failed), "rejected-recovery-stale-head")
    _assert_ordinary_rerun(lab.run)


def _assert_ordinary_rerun(run: Harness) -> None:
    run.post("rr-1", _rerun_qa())
    run.poll()
    assert _outcome(run, "rr-1") == "queued-rerun-qa"
    assert run.qa_jobs()[-1]["runner"] == "claude-cloud"


def test_ordinary_rerun_after_workspace_refusal_stays_on_claude(tmp_path: Path) -> None:
    lab, _ = _refused_hold(tmp_path)
    _assert_ordinary_rerun(lab.run)
    lab.tick(3)
    assert len(lab.fakes["claude-cloud"].launched) == 1
    assert not lab.fakes["cursor-cloud"].launched


def _with_factory(run: Harness, **changes) -> None:
    run.thread.base = replace(run.thread.base, factory=replace(run.thread.base.factory, **changes))


@pytest.mark.parametrize("refusals", [1, 2])
@pytest.mark.parametrize("case,outcome", [
    ("approver-changed", "rejected-recovery-author"),
    ("label-added", "rejected-recovery-hold-changed"),
    ("hold-gone", "rejected-recovery-not-held"),
    ("label-seen", "queued-primary-recovery"),
])
def test_primary_recovery_checks_the_current_hold(tmp_path: Path, case: str, outcome: str, refusals: int) -> None:
    lab, failed_run = _refused_hold(tmp_path, refusals=refusals)
    jobs = len(lab.run.qa_jobs())
    run = lab.run
    factory = run.thread.base.factory
    if case == "approver-changed":
        run.thread.ci[HEAD_A] = CIResult("pending")
        _with_factory(run, hold=replace(factory.hold, approver="other-approver"))
    elif case == "hold-gone":
        run.thread.ci[HEAD_A] = CIResult("pending")
        _with_factory(run, hold=None, qa=replace(factory.qa, visual_hold=False))
    elif case == "label-seen":
        run.thread.base = replace(run.thread.base, labels=("factory:hold",))
        run.poll()
    runs = run.rows("SELECT * FROM qa_runs")

    run.post("rc-1", _recover(HEAD_A, failed_run))
    if case == "label-added":
        run.thread.base = replace(run.thread.base, labels=("factory:hold",))
    run.poll()

    assert _outcome(run, "rc-1") == outcome
    if outcome != "queued-primary-recovery":
        assert len(run.qa_jobs()) == jobs
        assert run.rows("SELECT * FROM qa_runs") == runs
    else:
        assert run.qa_jobs()[-1]["runner"] == "cursor-cloud"


def test_primary_recovery_refuses_a_requeued_launch(tmp_path: Path) -> None:
    lab, failed_run = _refused_hold(tmp_path, outage=True)
    run = lab.run
    [(job_id,)] = run.rows("SELECT job_id FROM qa_runs WHERE run_id = ?", failed_run)
    assert run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", job_id) == [
        ("claude-cloud:RunnerOutage",)
    ]
    assert _progress(lab, failed_run).launch_failure == LaunchFailureClass.WORKSPACE_REFUSED

    _assert_refused(lab, _recover(HEAD_A, failed_run), "rejected-recovery-not-refused")


@pytest.mark.parametrize("edit", [
    lambda body: body.replace(f" head={HEAD_A}", ""),
    lambda body: body.replace(HEAD_A, HEAD_A[:7]),
    lambda body: body + "**Re-run QA**\n",
    lambda body: body + "<!-- qa-run second -->\n",
    lambda body: body.replace(
        "**Re-run QA on current primary**", "Do not **Re-run QA on current primary** today."
    ),
    lambda body: body + "<!-- qa-run -->\n",
    lambda body: body.replace("qa-run ", "qa-run\n"),
    lambda body: body.replace("-->\n\n", "-->\n\nDo not run this example.\n\n```\n", 1) + "```\n",
    lambda body: body.replace("-->\n\n", "-->\n\nDo not run this example.\n\n", 1).replace("\n**", "\n    **").replace("\n<!-- qa", "\n    <!-- qa"),
])
def test_primary_recovery_requires_an_unambiguous_command(tmp_path: Path, edit) -> None:
    lab, failed_run = _refused_hold(tmp_path)
    _assert_refused(lab, edit(_recover(HEAD_A, failed_run)), "rejected-recovery-malformed")


def test_primary_recovery_keeps_the_failed_lane_base(tmp_path: Path) -> None:
    lab, failed_run = _refused_hold(tmp_path)
    run = lab.run
    assert "base_commit" not in run.qa_jobs()[0]
    assert run.rows("SELECT base_commit FROM qa_lanes") == [("d" * 40,)]
    run.thread.base = replace(run.thread.base, pr_base_sha="e" * 40)

    run.post("rc-1", _recover(HEAD_A, failed_run))
    run.poll()
    lab.tick(3)

    assert _outcome(run, "rc-1") == "queued-primary-recovery"
    assert run.qa_jobs()[-1]["base_commit"] == "d" * 40
    assert run.rows("SELECT DISTINCT base_commit FROM qa_lanes") == [("d" * 40,)]


def test_primary_recovery_rejects_a_hold_changed_before_a_restart(tmp_path: Path, monkeypatch) -> None:
    lab, failed_run = _refused_hold(tmp_path)
    run = lab.run

    run.post("rc-1", _recover(HEAD_A, failed_run))
    run.now[0] += 5
    run.thread.base = replace(run.thread.base, labels=("factory:hold",))

    def crash(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(HoldCoordinator, "recovery_view", crash)
        with pytest.raises(KeyboardInterrupt):
            run.poll()
    assert run.rows("SELECT reasons FROM ship_holds") == [("label,paths",)]
    assert run.rows("SELECT 1 FROM handled_comments WHERE comment_id = 'rc-1'") == []
    _rebuild(run)
    run.poll()

    assert _outcome(run, "rc-1") == "rejected-recovery-hold-changed"
    assert len(run.qa_jobs()) == 1

    run.post("rc-2", _recover(HEAD_A, failed_run))
    run.poll()
    assert _outcome(run, "rc-2") == "queued-primary-recovery"
    assert len(run.qa_jobs()) == 2


def test_primary_recovery_requires_enabled_qa(tmp_path: Path) -> None:
    lab, failed = _refused_hold(tmp_path)
    _with_factory(lab.run, qa=None)
    _assert_refused(lab, _recover(HEAD_A, failed), "rejected-recovery-malformed")


@pytest.mark.parametrize("case", ["past-shootout", "past-assignment"])
def test_primary_recovery_checks_original_policy(tmp_path: Path, case: str) -> None:
    lab, failed = _refused_hold(
        tmp_path, allocation=CLAUDE_ONLY if case == "past-assignment" else None, shootout=case == "past-shootout",
    )
    run = lab.run
    qa = run.thread.base.factory.qa
    if case == "past-shootout":
        assert run.rows("SELECT runner FROM qa_runs WHERE arm = 'shootout'") == [("cursor-cloud",)]
    else:
        assert "assignment" in run.qa_jobs()[0]
    _with_factory(run, qa=replace(qa, shootout=False, allocation=None))
    _assert_refused(lab, _recover(HEAD_A, failed), "rejected-recovery-ineligible")


@pytest.mark.parametrize("policy", [
    pytest.param(lambda qa: replace(qa, allocation=CURSOR_ONLY_R2), id="allocated"),
    pytest.param(lambda qa: replace(qa, shootout=True), id="shootout"),
    pytest.param(lambda qa: replace(qa, runners=qa.runners[1:]), id="cursor-disabled"),
    pytest.param(lambda qa: replace(qa, runners=qa.runners[:1]), id="claude-removed"),
    pytest.param(lambda qa: replace(qa, runners=qa.runners[::-1]), id="unchanged"),
    pytest.param(lambda qa: replace(qa, runners=(
        replace(qa.runners[0], name="local-docker"), qa.runners[1],
    )), id="local"),
    pytest.param(lambda qa: replace(qa, runners=(
        replace(qa.runners[0], environment="other"), qa.runners[1],
    )), id="different-environment"),
])
def test_primary_recovery_never_switches_ineligible_work(tmp_path: Path, policy) -> None:
    lab, failed = _refused_hold(tmp_path)
    _with_factory(lab.run, qa=policy(lab.run.thread.base.factory.qa))
    _assert_refused(lab, _recover(HEAD_A, failed), "rejected-recovery-ineligible")
    lab.tick(3)
    assert not lab.launched()


@pytest.mark.parametrize("author,identity,outcome", [
    ("untrusted", "from=approver role=approver", "rejected-retry-author"),
    ("other", "from=approver role=approver", "rejected-retry-author"),
    ("maxharris1", "from=grok-bot role=orchestrator", "rejected-recovery-author"),
])
@pytest.mark.parametrize("refusals", [1, 2])
def test_primary_recovery_requires_the_approver(
    tmp_path: Path, author: str, identity: str, outcome: str, refusals: int,
) -> None:
    lab, failed = _refused_hold(tmp_path, refusals=refusals)
    lab.run.dispatcher.trusted_logins["github"]["other"] = frozenset({"grok-bot"})
    body = _recover(HEAD_A, failed).replace("from=approver role=approver", identity)
    _assert_refused(lab, body, outcome, author=author)


@pytest.mark.parametrize("case,outcome", [
    ("queued", "rejected-retry-job-active"),
    ("reported", "rejected-recovery-stale-attempt"),
])
def test_primary_recovery_after_ordinary_rerun(tmp_path: Path, case: str, outcome: str) -> None:
    lab, failed = _refused_hold(tmp_path)
    run = lab.run
    _assert_ordinary_rerun(run)
    if case == "reported":
        lab.fakes["claude-cloud"].launch_errors.append(_workspace_refusal("/w", "", first_account=True))
        _publish(lab)
        assert run.rows("SELECT result FROM qa_runs WHERE state = 'reported'") == [("BLOCKED",)]
    _assert_refused(lab, _recover(HEAD_A, failed), outcome)


@pytest.mark.parametrize("case,outcome", [
    ("running", "rejected-retry-job-active"),
    ("stopped", "rejected-recovery-not-held"),
    ("predates-stop", "rejected-retry-stopped"),
])
@pytest.mark.parametrize("refusals", [1, 2])
def test_primary_recovery_respects_harness_work_and_stops(
    tmp_path: Path, case: str, outcome: str, refusals: int,
) -> None:
    lab, failed = _refused_hold(tmp_path, refusals=refusals)
    run = lab.run
    ticket = run.thread.base
    job = run.queue.enqueue(
        JobRequest(ticket.repo, ticket.ticket_id, "fix", "claude", "fix-1", 600, head=HEAD_A),
        dedupe_key="fix-1",
    )
    posted_at = run.now[0] if case == "predates-stop" else None
    if case == "running":
        assert run.queue.claim("claude").id == job.id
    else:
        run.now[0] += 5
        assert run.queue.stop(job.id, actor="maxharris1").outcome == "stopped"
        run.now[0] += STOPPED_POLL_SECONDS
    _assert_refused(lab, _recover(HEAD_A, failed), outcome, at=posted_at)


@pytest.mark.parametrize("refusals", [1, 2])
@pytest.mark.parametrize("gate", ["cooldown", "capacity"])
def test_primary_recovery_waits_for_cursor(tmp_path: Path, gate: str, refusals: int) -> None:
    lab, failed = _refused_hold(tmp_path, refusals=refusals)
    run = lab.run
    run.post("rc-1", _recover(HEAD_A, failed))
    run.poll()
    assert _outcome(run, "rc-1") == "queued-primary-recovery"
    if gate == "cooldown":
        _set_backoff(lab, "cursor-cloud")
    else:
        lab.worker.max_cloud_lanes = 0
    lab.tick(3)
    assert not lab.launched()
    assert run.rows("SELECT runner FROM qa_runs WHERE state = 'queued'") == [("cursor-cloud",)]
    assert run.rows("SELECT attempt FROM jobs WHERE action = 'qa' AND state = 'queued'") == [(refusals + 1,)]
    if gate == "cooldown":
        run.now[0] += BACKOFF_SECONDS
    else:
        lab.worker.max_cloud_lanes = 1
    lab.tick(3)
    assert len(lab.fakes["cursor-cloud"].launched) == 1
    assert not lab.fakes["claude-cloud"].launched


def test_answers_without_a_paused_question_cannot_resume_a_refused_hold(tmp_path: Path) -> None:
    lab, _ = _refused_hold(tmp_path)
    body = "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nRetry QA."
    _assert_refused(lab, body, "rejected-answers-without-question")


def test_fresh_head_after_workspace_refusal_uses_current_order(tmp_path: Path) -> None:
    lab, _ = _refused_hold(tmp_path)
    run = lab.run
    lab.current_head = HEAD_B
    run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1", "qa-2", pack="demo")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE"))
    run.poll()
    assert run.rows("SELECT attempt, runner, state FROM qa_runs WHERE head = ?", HEAD_B) == [
        (1, "cursor-cloud", "queued")
    ]


def test_primary_recovery_keeps_attribution(tmp_path: Path) -> None:
    lab, failed = _refused_hold(tmp_path)
    run = lab.run
    run.post("rc-1", _recover(HEAD_A, failed))
    run.poll()
    _publish(lab)

    original, recovered = run.qa_jobs()
    assert (original["runner"], recovered["runner"]) == ("claude-cloud", "cursor-cloud")
    assert run.rows(
        "SELECT r.attempt, r.runner, r.result, l.runner, l.attempt, l.state, l.reason "
        "FROM qa_runs r JOIN qa_lanes l USING (run_id) ORDER BY r.attempt"
    ) == [
        (1, "claude-cloud", "BLOCKED", "claude-cloud", 1, "gap", "launch-failed:LaunchFailed"),
        (2, "cursor-cloud", "PASS", "cursor-cloud", 1, "reported", None),
    ]
    assert _progress(lab, failed).launch_failure == LaunchFailureClass.WORKSPACE_REFUSED

    report = provider_report(
        db=run.queue.path, until=datetime.fromtimestamp(run.now[0], UTC), limit=10, min_useful_effect=0.1,
    )
    assert report.excluded["blocked"] == report.excluded["retry"] == 1
    claude, cursor = report.providers["claude-cloud"], report.providers["cursor-cloud"]
    assert (claude.first_return.successes, claude.first_return.total, claude.assignment_retries) == (0, 1, 0)
    assert (cursor.first_return.total, cursor.assignment_retries) == (0, 1)


def _run_id(run: Harness, attempt: int) -> str:
    [(run_id,)] = run.rows("SELECT run_id FROM qa_runs WHERE attempt = ?", attempt)
    return run_id


def test_primary_recovery_after_two_workspace_refusals_reports_attempt_3(tmp_path: Path) -> None:
    lab, failed = _refused_hold(tmp_path, refusals=2)
    run = lab.run
    first = _run_id(run, 1)
    _assert_refused(lab, _recover(HEAD_A, first), "rejected-recovery-stale-attempt", comment_id="rc-old")

    run.post("rc-1", _recover(HEAD_A, failed))
    run.poll()
    assert _outcome(run, "rc-1") == "queued-primary-recovery"
    _publish(lab)

    report = list(lab.posted.values())[-1][1]
    assert "runner=cursor-cloud" in report and "attempt=3" in report
    assert run.rows(
        "SELECT r.attempt, r.runner, r.state, r.result, r.reason, l.runner, l.attempt, l.state, l.reason "
        "FROM qa_runs r JOIN qa_lanes l USING (run_id) ORDER BY r.attempt"
    ) == [
        (1, "claude-cloud", "cancelled", "BLOCKED", "rerun-qa", "claude-cloud", 1, "gap", "launch-failed:LaunchFailed"),
        (2, "claude-cloud", "cancelled", "BLOCKED", "rerun-qa:primary-recovery",
         "claude-cloud", 1, "gap", "launch-failed:LaunchFailed"),
        (3, "cursor-cloud", "reported", "PASS", None, "cursor-cloud", 1, "reported", None),
    ]
    for run_id in (first, failed):
        assert _progress(lab, run_id).launch_failure == LaunchFailureClass.WORKSPACE_REFUSED

    report = provider_report(
        db=run.queue.path, until=datetime.fromtimestamp(run.now[0], UTC), limit=10, min_useful_effect=0.1,
    )
    assert report.excluded["retry"] == 2
    claude, cursor = report.providers["claude-cloud"], report.providers["cursor-cloud"]
    assert (claude.first_return.successes, claude.first_return.total) == (0, 1)
    assert cursor.first_return.total == 0


@pytest.mark.parametrize("cursor_result", ["PASS", "refused"])
def test_recovery_after_two_refusals_runs_once(tmp_path: Path, cursor_result: str) -> None:
    lab, failed = _refused_hold(tmp_path, refusals=2)
    run = lab.run
    run.post("rc-1", _recover(HEAD_A, failed))
    run.poll()
    assert run.rows("SELECT reasons FROM ship_holds") == [("paths",)]
    if cursor_result == "refused":
        lab.fakes["cursor-cloud"].launch_errors.append(_workspace_refusal("/w", "", first_account=True))
    _publish(lab)
    run.poll(3)
    recovered = _run_id(run, 3)
    assert run.rows("SELECT result FROM qa_runs WHERE run_id = ?", recovered) == [
        ("PASS" if cursor_result == "PASS" else "BLOCKED",)
    ]
    jobs = len(run.rows("SELECT 1 FROM jobs WHERE action != 'rejected'"))

    _assert_refused(lab, _recover(HEAD_A, recovered), "rejected-recovery-spent", comment_id="rc-3")
    _assert_refused(lab, _recover(HEAD_A, failed), "rejected-recovery-stale-attempt", comment_id="rc-2")
    lab.tick(3)
    assert len(lab.fakes["cursor-cloud"].launched) == (cursor_result == "PASS")
    assert not lab.fakes["claude-cloud"].launched
    assert len(run.rows("SELECT 1 FROM jobs WHERE action != 'rejected'")) == jobs
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]
    assert run.rows("SELECT reasons FROM ship_holds") == [
        ("paths,visual-qa-review" if cursor_result == "PASS" else "paths",)
    ]
    assert run.actions.handoffs == []


def test_attempts_beyond_the_budget_are_recorded_refusals(tmp_path: Path, capsys) -> None:
    lab, failed = _refused_hold(tmp_path, refusals=2)
    run = lab.run
    _assert_refused(lab, _rerun_qa(), "rejected-retry-attempt-limit", comment_id="rr-2")
    assert run.rows("SELECT outcome, job_id FROM ticket_retries WHERE comment_id = 'rr-2'") == [
        ("rejected-retry-attempt-limit", None)
    ]

    run.post("rc-1", _recover(HEAD_A, failed))
    run.poll()
    assert _outcome(run, "rc-1") == "queued-primary-recovery"
    _publish(lab)
    _assert_refused(lab, _rerun_qa(), "rejected-retry-attempt-limit", comment_id="rr-3")
    _assert_refused(lab, _recover(HEAD_A, _run_id(run, 3)), "rejected-recovery-spent", comment_id="rc-2")
    assert "QueueError" not in "".join(capsys.readouterr())


@pytest.mark.parametrize("refusals", [1, 2])
def test_attempt_limit_notice_offers_no_spent_recovery(tmp_path: Path, refusals: int) -> None:
    lab, failed = _refused_hold(tmp_path, refusals=refusals)
    run = lab.run
    run.post("rc-1", _recover(HEAD_A, failed))
    run.poll()
    _publish(lab)
    run.post("rr-3", _rerun_qa())
    run.poll(2)

    assert _outcome(run, "rr-3") == "rejected-retry-attempt-limit"
    [wake] = _rejected_wakes(run, "rr-3")
    notice = wake["note"]
    assert "ordinary QA reruns at this head are used up" in notice
    assert "recover once on the current primary" not in notice
    assert "only if this head has not had one" in notice
    assert "before attempt 3" in notice


def test_recovery_doc_names_every_refusal(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    source = (root / "lib/dispatch/qa.py").read_text()
    guide = (root / "docs/architecture/qa-routing-explain.md").read_text()
    refusals = set(re.findall(r"rejected-recovery-[a-z-]+", source))
    assert refusals <= set(re.findall(r"rejected-recovery-[a-z-]+", guide))

    [example] = re.findall(r"```text\n(<!-- orch:v1 kind=retry .*?)```", guide, re.S)
    lab, failed = _refused_hold(tmp_path)
    lab.run.post("rc-1", example.replace("<head>", HEAD_A).replace("<run-id>", failed))
    lab.run.poll()
    assert _outcome(lab.run, "rc-1") == "queued-primary-recovery"


MIX = QaMix(1, (("claude-cloud", "full-stack"), ("cursor-cloud", "full-stack"), ("gemini-cloud", "ci")))
CURSOR_MIX = SavedQaMix(1, False, (("claude-cloud", 0), ("cursor-cloud", 100), ("gemini-cloud", 0)), PROFILES)
CLAUDE_MIX = SavedQaMix(2, False, (("claude-cloud", 100), ("cursor-cloud", 0), ("gemini-cloud", 0)), PROFILES)
MIX_READY = tuple(
    ProviderReadiness(
        p.provider, True, env, p.model, p.effort, 100,
        dict.fromkeys(qa_capabilities.describe(qa_config(), browser=False), "measured"),
        qualification=f"hq-{p.provider}-1",
    )
    for p, env in zip(PROFILES, ("full-stack", "full-stack", "ci"), strict=True)
)


class MixSource:
    def __init__(self, saved_mix: SavedQaMix = CURSOR_MIX) -> None:
        self.saved_mix = saved_mix
        self.calls: list[str] = []

    def __call__(self, ticket) -> MixActivationInputs:
        self.calls.append(ticket.ticket_id)
        return MixActivationInputs(self.saved_mix, MIX_READY, READERS, WORKERS, NOW)


def _set_mix(lab: Lab, mix: QaMix | None) -> None:
    factory = lab.run.thread.base.factory
    lab.run.thread.base = replace(lab.run.thread.base, factory=replace(factory, qa=replace(factory.qa, mix=mix)))


def _set_qa(lab: Lab, qa: QaConfig) -> None:
    lab.run.thread.base = replace(lab.run.thread.base, factory=replace(lab.run.thread.base.factory, qa=qa))


def _resolved(lab: Lab, source: MixSource) -> dict:
    ticket = lab.run.thread.base
    qa = ticket.factory.qa
    return resolve_activation(
        repo=ticket.repo, ticket=ticket.ticket_id, qa=qa, saved_mix=source.saved_mix, opt_in=_opt_in(qa.mix),
        readiness=MIX_READY, readers=READERS, workers=WORKERS, now=NOW,
    ).assignment_record


def _mixed_lab(
    tmp_path: Path, *, mix: QaMix | None = MIX, hold: bool = False, paths: tuple[str, ...] = ()
) -> tuple[Lab, MixSource, dict]:
    lab = Lab(tmp_path, gate="block", lanes=1, runners=("claude-cloud", "cursor-cloud"))
    source = MixSource()
    lab.run.dispatcher.qa.qa_mix = source
    base = lab.run.thread.base
    qa = replace(base.factory.qa, mix=mix, paths=paths)
    if hold:
        lab.run.thread.base = replace(
            base,
            factory=replace(
                base.factory, qa=qa, ship="merge",
                hold=HoldConfig(label="factory:hold", approver="maxharris1", paths=("src/**",)),
            ),
            changed_files=("src/app.tsx",),
            labels=(),
            label_events=(),
            ticket_url="https://github.com/maxharris1/factory/pull/812",
        )
    else:
        lab.run.thread.base = replace(base, factory=replace(base.factory, qa=qa))
    if paths:
        lab.run.dispatcher.qa.qa_diff = FakeDiff({
            (None, HEAD_A): HeadDiff("p1", (("src/app.tsx", 12),)),
            (HEAD_A, HEAD_B): HeadDiff("p2", (("src/app.tsx", 4),)),
        })
    _ready_thread(lab)
    lab.run.finish("codex", "v1")
    lab.run.post("v1", verdict(HEAD_A, "APPROVE"))
    lab.run.poll()
    [original] = lab.run.qa_jobs()
    return lab, source, original


def _mix_change(lab: Lab, source: MixSource, change: str) -> None:
    if change == "new-saved-version":
        source.saved_mix = CLAUDE_MIX
    else:
        _set_mix(lab, None)


def test_activate_1_first_dispatch_stores_the_resolved_mixed_record(tmp_path: Path) -> None:
    lab, source, original = _mixed_lab(tmp_path)

    expected = _resolved(lab, source)
    assert expected["scheme"] == "qa-mixed-alloc/v1"
    assert original["assignment"] == expected
    assert original["runner"] == expected["selected"]["runner"] == "cursor-cloud"
    assert lab.run.rows("SELECT runner, arm FROM qa_runs") == [("cursor-cloud", "primary")]
    assert source.calls == [lab.run.thread.base.ticket_id]
    assert lab.run.rows("SELECT error FROM poll_errors") == []


@pytest.mark.parametrize("change", ["new-saved-version", "rollback"])
@pytest.mark.parametrize("mode", ["env-retry", "resume", "rerun-qa"])
def test_activate_1_mixed_record_carries_through_retry_resume_and_rerun(
    tmp_path: Path, mode: str, change: str
) -> None:
    lab, source, original = _mixed_lab(tmp_path, hold=mode == "rerun-qa")
    if mode == "env-retry":
        lab.broken[0, 1] = doctor_failed
        lab.tick(3)
        assert lab.header()["result"] == "BLOCKED"
        _mix_change(lab, source, change)
        comment_id, (_, body) = list(lab.posted.items())[-1]
        lab.run.post(comment_id, body)
        lab.run.poll(3)
    elif mode == "resume":
        lab.broken[0, 1] = doctor_failed
        lab.broken[0, 2] = doctor_failed
        _publish(lab)
        _publish(lab)
        assert lab.run.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]
        _mix_change(lab, source, change)
        lab.run.post("a1", "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nRetry QA.")
        lab.run.poll(2)
    else:
        _publish(lab)
        assert lab.run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]
        _mix_change(lab, source, change)
        lab.run.post("rr-1", _rerun_qa())
        lab.run.poll(2)

    jobs = lab.run.qa_jobs()
    assert len(jobs) >= 2
    assert all(job["assignment"] == original["assignment"] for job in jobs)
    assert jobs[-1]["runner"] == "cursor-cloud"
    assert lab.run.rows("SELECT runner, state FROM qa_runs ORDER BY rowid DESC LIMIT 1") == [
        ("cursor-cloud", "queued")
    ]
    assert len(source.calls) == 1


@pytest.mark.parametrize("change", ["new-saved-version", "rollback"])
@pytest.mark.parametrize("trigger", ["review", "rerun-qa"])
def test_activate_1_new_head_carries_the_mixed_record_without_redrawing(
    tmp_path: Path, trigger: str, change: str
) -> None:
    lab, source, original = _mixed_lab(tmp_path, hold=trigger == "rerun-qa", paths=("src/**",))
    run = lab.run
    if trigger == "rerun-qa":
        run.dispatcher.qa.qa_diff = FakeDiff({
            (None, HEAD_A): HeadDiff("p1", (("src/app.tsx", 12),)),
            (HEAD_A, HEAD_B): HeadDiff("p2", (("docs/readme.md", 4),)),
        })
    _publish(lab)
    _mix_change(lab, source, change)

    lab.current_head = HEAD_B
    run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1", "qa-2", pack="demo")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE"))
    run.poll(3)
    if trigger == "rerun-qa":
        assert run.rows("SELECT scope, result FROM qa_runs WHERE head = ?", HEAD_B) == [("none", "PASS")]
        run.post("rr-new", _rerun_qa())
        run.poll(2)
        assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'rr-new'") == [
            ("queued-rerun-qa",)
        ]

    head_b = run.qa_jobs()[-1]
    assert head_b["head"] == HEAD_B
    assert head_b["runner"] == "cursor-cloud"
    assert head_b["assignment"] == original["assignment"]
    assert len(source.calls) == 1


def test_activate_1_ticket_dispatched_before_activation_keeps_legacy_path(tmp_path: Path) -> None:
    lab, source, original = _mixed_lab(tmp_path, mix=None, paths=("src/**",))
    assert original["runner"] == "claude-cloud"
    assert "assignment" not in original

    _set_mix(lab, MIX)
    lab.broken[0, 1] = doctor_failed
    _publish(lab)
    run = lab.run
    retried = run.qa_jobs()[-1]
    assert retried["runner"] == "claude-cloud"
    assert "assignment" not in retried

    lab.broken.clear()
    _publish(lab)
    lab.current_head = HEAD_B
    run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1", "qa-2", pack="demo")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE"))
    run.poll(3)
    head_b = run.qa_jobs()[-1]
    assert head_b["head"] == HEAD_B
    assert head_b["runner"] == "claude-cloud"
    assert "assignment" not in head_b
    assert source.calls == []


def test_activate_1_carried_keeps_a_gemini_trial_mixed_record() -> None:
    saved = SavedQaMix(1, False, (("claude-cloud", 0), ("cursor-cloud", 0), ("gemini-cloud", 100)), PROFILES)
    preview = resolve_activation(
        repo="Org/Repo", ticket="1", qa=MIXED_QA, saved_mix=saved,
        opt_in=_opt_in(QaMix(7, (("claude", "ci"), ("cursor-cloud", "web"), ("gemini", "ci")))),
        readiness=QUALIFIED, readers=READERS, workers=WORKERS, now=NOW,
    )
    record = preview.assignment_record
    assert preview.runner == record["selected"]["runner"] == "gemini-trial"
    assert "gemini-trial" not in {runner.name for runner in MIXED_QA.runners}
    assert _carried({"assignment": record}, "cursor-cloud", MIXED_QA) == ("gemini-trial", record)


@pytest.mark.parametrize(
    ("mix", "source", "error"),
    [
        (replace(MIX, saved_version=1), MixSource(CLAUDE_MIX), "qa-mix:refused:stale_mix"),
        (MIX, lambda ticket: 1 / 0, "qa-mix:error:ZeroDivisionError"),
    ],
    ids=["refused", "source-error"],
)
def test_activate_1_refused_activation_runs_current_policy_and_records_poll_error(
    tmp_path: Path, mix: QaMix, source, error: str
) -> None:
    lab = Lab(tmp_path, gate="block", lanes=1, runners=("claude-cloud", "cursor-cloud"))
    lab.run.dispatcher.qa.qa_mix = source
    _set_mix(lab, mix)
    _ready_thread(lab)
    lab.run.finish("codex", "v1")
    lab.run.post("v1", verdict(HEAD_A, "APPROVE"))
    lab.run.poll()

    assert lab.run.rows("SELECT error FROM poll_errors") == [(error,)]
    [job] = lab.run.qa_jobs()
    assert job["runner"] == "claude-cloud"
    assert "assignment" not in job


def test_activate_1_shootout_after_a_mixed_primary_runs_the_other_runner(tmp_path: Path) -> None:
    lab, source, original = _mixed_lab(tmp_path, hold=True, paths=("src/**",))
    run = lab.run
    _publish(lab)
    base = run.thread.base
    run.thread.base = replace(
        base,
        factory=replace(base.factory, qa=replace(base.factory.qa, mix=None, gate="report", shootout=True)),
    )
    assert [runner.name for runner in run.thread.base.factory.qa.runners] == ["claude-cloud", "cursor-cloud"]

    lab.current_head = HEAD_B
    run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1", "qa-2", pack="demo")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE"))
    run.poll(3)
    lab.tick(7)

    assert run.rows("SELECT runner, arm FROM qa_runs WHERE head = ? ORDER BY rowid", HEAD_B) == [
        ("cursor-cloud", "primary"), ("claude-cloud", "shootout")
    ]
    head_b = [job for job in run.qa_jobs() if job["head"] == HEAD_B]
    assert {job["runner"]: "assignment" in job for job in head_b} == {"cursor-cloud": True, "claude-cloud": False}
    assert next(job for job in head_b if job["runner"] == "cursor-cloud")["assignment"] == original["assignment"]
    assert len(source.calls) == 1


def _only_provider(provider: str) -> dict:
    weights = tuple((name, 100 if name == provider else 0) for name in ("claude-cloud", "cursor-cloud", "gemini-cloud"))
    return resolve_activation(
        repo="Org/Repo", ticket="1", qa=MIXED_QA, saved_mix=SavedQaMix(1, False, weights, PROFILES),
        opt_in=_opt_in(QaMix(7, (("claude", "ci"), ("cursor-cloud", "web"), ("gemini", "ci")))),
        readiness=QUALIFIED, readers=READERS, workers=WORKERS, now=NOW,
    ).assignment_record


def _gemini_assignment(case: str) -> tuple[str, dict | None]:
    if case == "no-assignment":
        return "gemini-trial", None
    if case == "legacy-v1":
        return "gemini-trial", {
            "assignment_id": "assign-6771", "policy_version": "v1",
            "selected": {"runner": "gemini-trial", "model": "gemini-4-neon-low"}, "fallbacks": [],
        }
    if case == "mixed-selects-cursor":
        return "gemini-trial", _only_provider("cursor-cloud")
    record = _only_provider("gemini-cloud")
    if case == "malformed-mixed":
        record["draw"] = "not-hex"
    return ("claude-cloud" if case == "moved" else "gemini-trial"), record


@pytest.mark.parametrize("runner", ["gemini-trial", "claude-cloud"])
def test_activate_2_cancelled_job_refuses_a_matching_report(tmp_path: Path, runner: str) -> None:
    run = _approved(tmp_path)
    [(job_id, raw)] = run.rows("SELECT jobs.id, jobs.detail FROM jobs JOIN qa_runs ON qa_runs.job_id = jobs.id")
    [(run_id, *_)] = _runs(run)
    if runner == "gemini-trial":
        detail = {**json.loads(raw), "assignment": _only_provider("gemini-cloud")}
        with run.queue.connect() as connection:
            connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps(detail), job_id))
            connection.execute("UPDATE qa_runs SET runner = ?", (runner,))
    run.queue.cancel(job_id, "operator")
    assert run.rows("SELECT state, result FROM qa_runs") == [("queued", None)]

    assert _report(run, "q1", "PASS", run_id=run_id, attempt=1, runner=runner) == "qa-stale"
    run.poll()

    assert run.rows("SELECT state, result, comment_id FROM qa_runs WHERE run_id = ?", run_id) == [
        ("cancelled", None, None)
    ]
    assert run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("cancelled",)]
    assert run.rows("SELECT 1 FROM qa_runs WHERE state = 'reported'") == []


@pytest.mark.parametrize(
    "case", ["no-assignment", "legacy-v1", "malformed-mixed", "mixed-selects-cursor", "moved", "matching"]
)
def test_activate_2_gemini_report_needs_matching_mixed_record(tmp_path: Path, case: str) -> None:
    run = _approved(tmp_path)
    runner, record = _gemini_assignment(case)
    [(job_id, raw)] = run.rows("SELECT jobs.id, jobs.detail FROM jobs JOIN qa_runs ON qa_runs.job_id = jobs.id")
    detail = {key: value for key, value in json.loads(raw).items() if key != "assignment"}
    if record is not None:
        detail["assignment"] = record
    with run.queue.connect() as connection:
        connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps(detail), job_id))
        connection.execute("UPDATE qa_runs SET runner = ?", (runner,))
    before = _runs(run)

    outcome = _report(run, "q1", "PASS", runner="gemini-trial")

    if case == "matching":
        assert outcome == "qa-reported"
        assert run.rows("SELECT runner, state, result, comment_id FROM qa_runs") == [
            ("gemini-trial", "reported", "PASS", "q1")
        ]
        return
    assert outcome == "qa-unmatched"
    assert _runs(run) == before
    if case == "moved":
        assert _report(run, "q2", "PASS", runner="claude-cloud") == "qa-reported"
        assert run.rows("SELECT runner, state, result, comment_id FROM qa_runs") == [
            ("claude-cloud", "reported", "PASS", "q2")
        ]


MIX_DISABLED_FLOWS = [
    pytest.param(test_unallocated_qa_keeps_runner_order, {}, True, id="ordered-runner-order"),
    pytest.param(
        test_explicit_env_resume_uses_current_order_only_for_an_unallocated_cloud_pair, {"policy": "reversed"}, True,
        id="ordered-env-resume-reversed",
    ),
    pytest.param(
        test_explicit_env_resume_uses_current_order_only_for_an_unallocated_cloud_pair, {"policy": "unchanged"}, True,
        id="ordered-env-resume-unchanged",
    ),
    *(
        pytest.param(test_env_retry_after_fallback_returns_to_the_assigned_runner, {"revised": revised}, False,
                     id=f"allocation-env-retry-{name}")
        for revised, name in ((False, "same-policy"), (True, "policy-revised"))
    ),
    *(
        pytest.param(test_resume_and_same_head_rerun_after_fallback_carry_the_assignment, {"mode": mode}, False,
                     id=f"allocation-carry-{mode}")
        for mode in ("resume", "rerun-qa")
    ),
    pytest.param(
        test_new_head_rerun_redraws_only_when_prior_carried_assignment, {"allocated": True}, False,
        id="allocation-new-head-redraw",
    ),
    *(
        pytest.param(test_removed_assigned_runner_keeps_assignment_and_runs_configured_fallback, {"mode": mode}, False,
                     id=f"allocation-removed-runner-{mode}")
        for mode in ("env-retry", "resume", "rerun-qa")
    ),
    pytest.param(
        test_new_head_rerun_uses_current_allocation_when_prior_head_predates_opt_in, {}, False,
        id="allocation-predates-opt-in",
    ),
    pytest.param(test_exhausted_retry_and_superseded_head_stay_separate, {}, False, id="allocation-exhausted-retry"),
    pytest.param(
        test_allocation_error_records_a_poll_error_and_queues_the_unallocated_primary, {}, False,
        id="allocation-error",
    ),
    *(
        pytest.param(test_allocation_applies_to_skipped_head_and_first_live_rerun, {"valid": valid}, False,
                     id=f"allocation-skipped-head-{name}")
        for valid, name in ((True, "allocated"), (False, "bad-environment"))
    ),
    pytest.param(
        test_explicit_env_resume_uses_current_order_only_for_an_unallocated_cloud_pair, {"policy": "allocated"}, False,
        id="allocation-env-resume",
    ),
    pytest.param(test_replayed_poll_after_fallback_keeps_one_primary_and_the_gate, {}, False, id="fallback-replayed-poll"),
    pytest.param(
        test_unallocated_env_retry_after_fallback_keeps_moved_runner_and_no_assignment, {}, True,
        id="fallback-unallocated-env-retry",
    ),
    pytest.param(
        test_new_head_rerun_redraws_only_when_prior_carried_assignment, {"allocated": False}, True,
        id="fallback-new-head-unallocated",
    ),
    pytest.param(
        test_explicit_env_resume_uses_current_order_only_for_an_unallocated_cloud_pair, {"policy": "local"}, False,
        id="local-docker-env-resume",
    ),
    pytest.param(test_parallel_shootout_runners_do_not_supersede_each_other, {}, False, id="shootout-parallel"),
    pytest.param(
        test_explicit_env_resume_uses_current_order_only_for_an_unallocated_cloud_pair, {"policy": "shootout"}, False,
        id="shootout-env-resume",
    ),
]


def _mix_disabled_run(flow, kwargs: dict, root: Path, monkeypatch: pytest.MonkeyPatch, mode: str | None):
    from lib import job_detail
    from lib.dispatch.qa import QaCoordinator

    harnesses: list[Harness] = []
    labs: list[Lab] = []
    coordinators: list[QaCoordinator] = []
    spy = MixSource()
    with monkeypatch.context() as patch:
        counter = iter(range(1, 1_000_000))
        patch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(counter)))

        def harness_init(self, *args, init=Harness.__init__, **kw) -> None:
            init(self, *args, **kw)
            harnesses.append(self)
            if mode == "opt-in-without-source":
                base = self.thread.base
                qa = replace(base.factory.qa, mix=MIX)
                self.thread.base = replace(base, factory=replace(base.factory, qa=qa))

        def lab_init(self, *args, init=Lab.__init__, **kw) -> None:
            init(self, *args, **kw)
            labs.append(self)

        def coordinator_init(self, *args, init=QaCoordinator.__init__, **kw) -> None:
            init(self, *args, **kw)
            coordinators.append(self)
            if mode == "source-without-opt-in":
                self.qa_mix = spy

        patch.setattr(Harness, "__init__", harness_init)
        patch.setattr(Lab, "__init__", lab_init)
        patch.setattr(QaCoordinator, "__init__", coordinator_init)
        flow(root, **kwargs)

    parts: list[object] = []
    for harness in harnesses:
        with harness.queue.connect() as connection:
            tables = [name for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )]
            for table in tables:
                parts.append((table, [tuple(row) for row in connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]))
            parts.append([
                (job_id, job_detail.load_row(connection, job_id, detail))
                for job_id, detail in connection.execute("SELECT id, detail FROM jobs ORDER BY rowid")
            ])
        parts.append(vars(harness.actions))
    for lab in labs:
        parts.append(lab.posted)
        parts.append({name: fake.launched for name, fake in lab.fakes.items()})
    if mode == "source-without-opt-in":
        assert coordinators and all(coordinator.qa_mix is spy for coordinator in coordinators)
        assert spy.calls == []
    if mode == "opt-in-without-source":
        assert harnesses and all(harness.thread.base.factory.qa.mix == MIX for harness in harnesses)
        assert all(coordinator.qa_mix is None for coordinator in coordinators)
    return repr(parts).replace(str(root), "<tmp>")


@pytest.mark.parametrize("mode", ["source-without-opt-in", "opt-in-without-source"])
@pytest.mark.parametrize("flow,kwargs,opt_in_ok", MIX_DISABLED_FLOWS)
def test_activate_3_mix_disabled_dispatch_is_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flow, kwargs: dict, opt_in_ok: bool, mode: str
) -> None:
    if mode == "opt-in-without-source" and not opt_in_ok:
        pytest.skip("the parser refuses an enabled qa.mix next to allocation, shootout or local-docker")
    baseline = _mix_disabled_run(flow, kwargs, tmp_path / "baseline", monkeypatch, None)
    variant = _mix_disabled_run(flow, kwargs, tmp_path / "variant", monkeypatch, mode)
    assert variant == baseline


def test_activate_3_skipped_primary_run_without_a_job_leaves_the_ticket_new(tmp_path: Path) -> None:
    run = held(tmp_path, qa_config())
    approve(run, body="")
    run.poll(3)
    assert run.rows("SELECT arm, scope, job_id FROM qa_runs") == [("primary", "none", None)]
    assert run.qa_jobs() == []

    source = MixSource()
    run.dispatcher.qa.qa_mix = source
    factory = run.thread.base.factory
    run.thread.base = replace(
        run.thread.base, factory=replace(factory, qa=replace(factory.qa, mix=MIX)),
        brief_comment=QA_BRIEF, issue_body=ISSUE,
    )
    run.post("rr-1", _rerun_qa())
    run.poll(2)
    [job] = run.qa_jobs()
    assert job["assignment"]["scheme"] == "qa-mixed-alloc/v1"
    assert job["runner"] == job["assignment"]["selected"]["runner"] == "cursor-cloud"
    assert source.calls == [run.thread.base.ticket_id]


SCRATCH_FACTORY = """---
base_branch: main
tickets: github
builder: {harness: claude}
reviewer: {harness: codex}
review: {rounds: {low: 1, high: 3}, verify: none}
ship: handoff
skills: []
qa:
  enabled: true
  gate: block
  runners: [claude-cloud, cursor-cloud]
  claude_cloud: {environment: full-stack}
  cursor_cloud: {environment: full-stack}
  profile: full-stack
  lane: {boot: make boot, base_url: 'http://localhost:3000'}
  lanes: 1
  timeout_minutes: 5
  mix:
    enabled: true
    revision: 1
    environments: {claude-cloud: full-stack, cursor-cloud: full-stack, gemini-cloud: ci}
---
"""
SCRATCH_TICKETS = [str(n) for n in range(1, 13)]
_SAVED_PROFILES = {
    "claude-cloud": ("claude", "claude-opus-5-6", "medium"),
    "cursor-cloud": ("cursor", "grok-4.7-xhigh", "high"),
    GEMINI_TRIAL: ("gemini", "gemini-4-neon", "low"),
}
_LAUNCHED = {
    "claude-cloud": ("full-stack", "claude-opus-5-6", ()),
    "cursor-cloud": ("full-stack", "grok-4.7-xhigh", (("effort", "high"),)),
}


def _scratch_text(lanes: int) -> str:
    return SCRATCH_FACTORY.replace("  lanes: 1\n", f"  lanes: {lanes}\n")


def _scratch_qa(text: str = SCRATCH_FACTORY) -> QaConfig:
    strict, strict_findings = parse_factory_md(text)
    loose, loose_findings = parse_factory_md(text, strict=False)
    assert strict and loose and strict_findings == loose_findings == [], (strict_findings, loose_findings)
    assert strict.qa == loose.qa and strict.qa.mix is not None
    return strict.qa


def _no_live_call(monkeypatch: pytest.MonkeyPatch, stand_ins: Path) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a scratch activation made a live call")

    def local_only(args, *rest, popen=subprocess.Popen, **kwargs):
        argv = [str(arg) for arg in args] if isinstance(args, (list, tuple)) else [str(args)]
        local_git = Path(argv[0]).name == "git" and "-C" in argv and Path(argv[argv.index("-C") + 1]).is_relative_to(
            stand_ins
        )
        if not (Path(argv[0]).is_relative_to(stand_ins) or local_git):
            refuse()
        return popen(args, *rest, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(subprocess, "Popen", local_only)


def _scratch_lab(
    tmp_path: Path, trial_env: dict[str, object], ticket: str, source, qa: QaConfig, *, lanes: int = 1,
) -> tuple[Lab, _StartRecorder]:
    lab = Lab(tmp_path / f"lab-{ticket}", gate="block", lanes=lanes, runners=("claude-cloud", "cursor-cloud"))
    lab.run.dispatcher.qa.qa_mix = source
    base = lab.run.thread.base
    lab.run.thread.base = replace(base, ticket_id=ticket, factory=replace(base.factory, qa=qa))
    ws = replace(trial_env["ws"], worker_root=tmp_path / f"worker-{ticket}")
    transport = _StartRecorder()
    transport.model = NEON_LOW
    trial = GeminiTrialRunner(
        ws, transport, tmp_path / f"attempts-{ticket}", clock=lambda: transport.now, environ=trial_env["caller_env"],
    )
    lab.worker.runners = {**lab.fakes, GEMINI_TRIAL: trial}
    neon = Lane(lane_id="profile", brief="", repo=REPO, base_ref="main", environment_name="", model=NEON_LOW)
    lab.worker.trial = TrialApproval(
        profile=stop_profile(build_invocation(ws, neon))["digest"], proof=_stop_proof(build_invocation(ws, neon)),
    )
    return lab, transport


def _dispatch(lab: Lab) -> dict:
    _ready_thread(lab)
    lab.run.finish("codex", "v1")
    lab.run.post("v1", verdict(HEAD_A, "APPROVE"))
    lab.run.poll()
    [job] = lab.run.qa_jobs()
    return job


def _dispatch_next(lab: Lab) -> dict:
    count = len(lab.run.qa_jobs())
    lab.run.post("r-next", ready(HEAD_A, body=scenarios("qa-1", "qa-2", pack="demo")), head=HEAD_A)
    lab.run.poll()
    lab.run.finish("codex", "v-next")
    lab.run.post("v-next", verdict(HEAD_A, "APPROVE"))
    lab.run.poll()
    jobs = lab.run.qa_jobs()
    assert len(jobs) == count + 1
    return jobs[-1]


def _report_back(lab: Lab) -> None:
    for comment_id, (_, body) in list(lab.posted.items()):
        lab.run.post(comment_id, body)
    lab.run.poll(3)


def _evidence(path: Path, inputs: MixActivationInputs) -> Path:
    path.write_text(json.dumps({
        "saved_mix": asdict(inputs.saved_mix),
        "readiness": [dict(vars(r), capabilities=dict(r.capabilities)) for r in inputs.readiness],
        "readers": [asdict(r) for r in inputs.readers],
        "workers": [asdict(w) for w in inputs.workers],
        "now": inputs.now,
    }, default=list))
    return path


def _snapshot(source: Path, db: Path) -> Path:
    with closing(sqlite3.connect(source)) as live, closing(sqlite3.connect(db)) as copy:
        live.backup(copy)
        copy.execute("PRAGMA journal_mode = DELETE")
    return db


def _explain(
    folder: Path, db: Path, tickets: list[str], *args: str, factory_text: str = SCRATCH_FACTORY,
    inputs: MixActivationInputs | None = None,
) -> dict:
    from scripts.qa_routing_explain import main

    folder.mkdir(exist_ok=True)
    factory = folder / "factory.md"
    factory.write_text(factory_text)
    argv = ["--factory-md", str(factory), "--db", str(db), "--repo", REPO, "--format", "json", *args]
    for ticket in tickets:
        argv += ["--ticket", ticket]
    if inputs is not None:
        argv += ["--mix-evidence", str(_evidence(folder / "evidence.json", inputs))]
    out = StringIO()
    with redirect_stdout(out):
        assert main(argv) == 0
    return json.loads(out.getvalue())


def _redacted(record: dict) -> dict:
    return {
        "scheme": record["scheme"], "requested": record["requested"], "profile": record["profile"],
        "selected": record["selected"], "fallbacks": [item["runner"] for item in record["fallbacks"]],
    }


def _headers(lab: Lab) -> list[dict[str, str]]:
    return [parse_comment(body).as_dict() for _, body in lab.posted.values()]


def test_activate_1_saved_mix_scratch_tickets_match_preview_through_dispatcher_and_worker(
    tmp_path: Path, trial_env: dict[str, object], monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = save_mix(tmp_path / "routing.db")
    assert dict(saved.shares) == {"claude-cloud": 30, "cursor-cloud": 40, "gemini-cloud": 30}
    qa = _scratch_qa()
    source = MixSource(saved)
    _no_live_call(monkeypatch, tmp_path)

    empty = Lab(tmp_path / "empty", gate="block", lanes=1)
    preview = _explain(tmp_path / "preview", _snapshot(empty.run.queue.path, tmp_path / "before.db"),
                       SCRATCH_TICKETS, inputs=MixActivationInputs(saved, MIX_READY, READERS, WORKERS, NOW))
    assert preview["blocking"] == "block"
    previewed = dict(zip(SCRATCH_TICKETS, (entry["mix"] for entry in preview["tickets"]), strict=True))
    assert all(mix["new"] is True and mix["status"] == "mixed" for mix in previewed.values())

    dispatched = {}
    for ticket in SCRATCH_TICKETS:
        lab, transport = _scratch_lab(tmp_path, trial_env, ticket, source, qa)
        job = _dispatch(lab)
        record = job["assignment"]
        runner = record["selected"]["runner"]
        dispatched[ticket] = runner
        assert previewed[ticket] == {
            "new": True, "status": "mixed", "runner": job["runner"], "record": _redacted(record),
        }
        assert job["runner"] == runner
        assert record["policy_version"].startswith("qa-mixed-alloc/v1:s1:r1:") and record["assignment_id"]
        assert record["profile"] == {
            "provider": record["profile"]["provider"], **{
                key: value for key, value in zip(("harness", "model", "effort"), _SAVED_PROFILES[runner], strict=True)
            },
        }
        assert record["qualification"] == f"hq-{record['profile']['provider']}-1"

        lab.tick(7)
        if runner == GEMINI_TRIAL:
            [invocation] = transport.invocations
            assert invocation.argv[invocation.argv.index("--model") + 1] == NEON_LOW
            assert record["selected"]["effort_kind"] == "pinned"
        else:
            [lane] = lab.launched()
            assert (lane.environment_name, lane.model, lane.model_params) == _LAUNCHED[runner]
            assert transport.invocations == []
        assert lab.run.rows("SELECT runner FROM qa_runs") == [(runner,)]
        assert _assignment_events(lab, lab.run.rows("SELECT job_id FROM qa_runs")[0][0], "qa-runner-moved") == []
        [header] = _headers(lab)
        assert (header["runner"], header["result"]) == (runner, "PASS")
        assert f"Runner: assigned {runner}, accepted {runner}\n" in lab.only_comment()

        _report_back(lab)
        assert lab.run.rows("SELECT runner, state, result FROM qa_runs") == [(runner, "reported", "PASS")]
        assert source.calls[-1] == ticket
        [policy] = _explain(
            tmp_path / f"audit-{ticket}", _snapshot(lab.run.queue.path, tmp_path / f"after-{ticket}.db"),
            [ticket], "--audit",
        )["audit"]["policies"]
        assert (policy["tickets"], policy["moved"], policy["unserved"], policy["unreconciled"]) == (1, 0, 0, 0)
        assert [(row["assigned"]["count"], row["actual"]["count"]) for row in policy["runners"]] == [
            (int(row["provider"] == record["profile"]["provider"]),) * 2 for row in policy["runners"]
        ]

    assert source.calls == SCRATCH_TICKETS
    assert Counter(dispatched.values()) == Counter(mix["runner"] for mix in previewed.values())
    assert set(dispatched.values()) == {"claude-cloud", "cursor-cloud", GEMINI_TRIAL}


def _scratch_runner(saved: SavedQaMix, qa: QaConfig, ticket: str) -> str | None:
    return resolve_activation(
        repo=REPO, ticket=ticket, qa=qa, saved_mix=saved, opt_in=_opt_in(qa.mix),
        readiness=MIX_READY, readers=READERS, workers=WORKERS, now=NOW,
    ).runner


def _launched(lab: Lab) -> list[tuple]:
    return [(lane.environment_name, lane.model, lane.model_params) for lane in lab.launched()]


@pytest.mark.parametrize("change", ["new-saved-version", "rollback"])
def test_activate_1_version_change_and_rollback_stay_prospective(
    tmp_path: Path, trial_env: dict[str, object], monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    saved = save_mix(tmp_path / "routing.db")
    qa = _scratch_qa(_scratch_text(2))
    ticket = next(t for t in SCRATCH_TICKETS if _scratch_runner(saved, qa, t) == "cursor-cloud")
    source = MixSource(saved)
    _no_live_call(monkeypatch, tmp_path)
    lab, _ = _scratch_lab(tmp_path, trial_env, ticket, source, qa, lanes=2)
    original = _dispatch(lab)
    lab.broken[1, 1] = doctor_failed
    lab.tick()
    assert len(lab.launched()) == 1

    resaved = replace(saved, version=2, shares=(("claude-cloud", 100), ("cursor-cloud", 0), ("gemini-cloud", 0)))
    if change == "new-saved-version":
        source.saved_mix = resaved
        factory_text, current = _scratch_text(2), qa
    else:
        factory_text = _scratch_text(2).split("  mix:\n")[0] + "---\n"
        current = replace(qa, mix=None)
        assert parse_factory_md(factory_text)[0].qa == current
        _set_mix(lab, None)
    lab.worker = lab.new_worker()
    lab.tick(7)
    [header] = _headers(lab)
    assert (header["runner"], header["result"]) == ("cursor-cloud", "BLOCKED")
    _report_back(lab)
    lab.broken.clear()
    lab.tick(7)

    cursor = ("full-stack", "grok-4.7-xhigh", (("effort", "high"),))
    assert _launched(lab) == [cursor] * 4
    jobs = lab.run.qa_jobs()
    assert len(jobs) == 2
    assert [json.dumps(job["assignment"]) for job in jobs] == [json.dumps(original["assignment"])] * 2
    assert [job["runner"] for job in jobs] == ["cursor-cloud"] * 2
    assert [(h["runner"], h["attempt"], h["result"]) for h in _headers(lab)] == [
        ("cursor-cloud", "1", "BLOCKED"), ("cursor-cloud", "2", "PASS")
    ]
    _report_back(lab)
    assert lab.run.rows("SELECT runner, state, result FROM qa_runs ORDER BY rowid") == [
        ("cursor-cloud", "cancelled", "BLOCKED"), ("cursor-cloud", "reported", "PASS")
    ]
    assert source.calls == [ticket]
    inputs = MixActivationInputs(source.saved_mix, MIX_READY, READERS, WORKERS, NOW)

    fresh = next(t for t in SCRATCH_TICKETS if t != ticket and _scratch_runner(saved, qa, t) != "claude-cloud")
    before = _snapshot(lab.run.queue.path, tmp_path / "before-fresh.db")
    report = _explain(
        tmp_path / "preview", before, [ticket, fresh], factory_text=factory_text,
        inputs=inputs if current.mix else None,
    )
    existing, new = report["tickets"]
    lab.run.thread = Thread(replace(lab.run.thread.base, ticket_id=fresh))
    lab.run.thread.dispatcher = lab.run.dispatcher
    job = _dispatch_next(lab)
    if change == "new-saved-version":
        assert existing["mix"]["new"] is False
        assert new["mix"] == {"new": True, "status": "mixed", "runner": "claude-cloud",
                              "record": _redacted(job["assignment"])}
        assert job["runner"] == "claude-cloud"
        assert job["assignment"]["policy_version"].startswith("qa-mixed-alloc/v1:s2:r1:")
        assert source.calls == [ticket, fresh]
    else:
        assert "mix" not in existing and "mix" not in new
        assert new["prediction"] == {"primary": "claude-cloud", "fallbacks": ["cursor-cloud"]}
        assert job["runner"] == "claude-cloud" and "assignment" not in job
        assert source.calls == [ticket]
    assert existing["recorded"]["assigned"] == "cursor-cloud"

    audit = _explain(
        tmp_path / "audit", _snapshot(lab.run.queue.path, tmp_path / "after-fresh.db"), [ticket], "--audit",
        factory_text=factory_text,
    )["audit"]
    labels = [policy["label"] for policy in audit["policies"]]
    assert labels == (["s1 r1", "s2 r1"] if change == "new-saved-version" else ["s1 r1"])
    assert audit["policies"][0]["tickets"] == 1
    assert audit["policies"][0]["runners"][1]["assigned"]["count"] == 1


class _ScratchInputs:
    def __init__(self, saved: SavedQaMix) -> None:
        self.inputs = MixActivationInputs(saved, MIX_READY, READERS, WORKERS, NOW)
        self.calls: list[str] = []

    def __call__(self, ticket) -> MixActivationInputs:
        self.calls.append(ticket.ticket_id)
        return self.inputs


def _parsed(text: str, parser: str) -> QaConfig:
    config, findings = parse_factory_md(text, strict=parser == "strict")
    assert config is not None and config.qa is not None and findings == [], findings
    return config.qa


def _digest(lab: Lab, factory: Path, ticket: str) -> dict[str, object]:
    with closing(sqlite3.connect(f"{lab.run.queue.path.as_uri()}?mode=ro", uri=True)) as connection:
        tables = [name for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'routing_%' ORDER BY name"
        )]
        routing = {table: connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall() for table in tables}
        jobs = connection.execute(
            "SELECT id, state, detail FROM jobs WHERE ticket_id = ? AND action = 'qa' ORDER BY rowid", (ticket,)
        ).fetchall()
        runs = connection.execute("SELECT * FROM qa_runs WHERE ticket_id = ? ORDER BY rowid", (ticket,)).fetchall()
    assert tables and jobs and runs
    return {"routing": routing, "factory.md": factory.read_bytes(), "jobs": jobs, "qa_runs": runs}


def _next_ticket(lab: Lab, ticket: str) -> None:
    lab.run.thread = Thread(replace(lab.run.thread.base, ticket_id=ticket))
    lab.run.thread.dispatcher = lab.run.dispatcher


@pytest.mark.parametrize(
    "case", ["stale_mix", "unqualified", "incompatible_reader", "incompatible_worker", "ambiguous_precedence"]
)
@pytest.mark.parametrize("parser", ["strict", "loose"])
def test_activate_2_refusals_before_activation_keep_last_valid_gate_and_weights(
    tmp_path: Path, trial_env: dict[str, object], monkeypatch: pytest.MonkeyPatch, parser: str, case: str,
) -> None:
    text = SCRATCH_FACTORY
    if case == "stale_mix":
        text = text.replace("    revision: 1\n", "    revision: 1\n    saved_version: 1\n")
    qa = _parsed(text, parser)
    lab, _ = _scratch_lab(tmp_path, trial_env, "1", None, qa)
    saved = save_mix(lab.run.queue.path)
    source = _ScratchInputs(saved)
    lab.run.dispatcher.qa.qa_mix = source
    _no_live_call(monkeypatch, tmp_path)
    first = _dispatch(lab)
    assert first["assignment"]["scheme"] == "qa-mixed-alloc/v1" and source.calls == ["1"]

    inputs = source.inputs
    if case == "stale_mix":
        inputs = replace(inputs, saved_mix=save_mix(lab.run.queue.path, expect=1))
        assert inputs.saved_mix.version == 2
    elif case == "unqualified":
        inputs = replace(inputs, readiness=(*MIX_READY[:2], replace(MIX_READY[2], qualification=None)))
    elif case == "incompatible_reader":
        inputs = replace(inputs, readers=(*READERS[:2], replace(READERS[2], schemes=frozenset({"qa-alloc/v1"}))))
    elif case == "incompatible_worker":
        older = replace(WORKERS[1], profiles=frozenset({("grok-4.6", None)}))
        inputs = replace(inputs, workers=(WORKERS[0], older, WORKERS[2]))
    else:
        text = text.replace(
            "cursor_cloud: {environment: full-stack}", "cursor_cloud: {environment: full-stack, model: grok-4.6}"
        )
        qa = _parsed(text, parser)
        _set_qa(lab, qa)
    source.inputs = inputs
    factory = tmp_path / "factory.md"
    factory.write_text(text)
    before = _digest(lab, factory, "1")

    preview = _explain(tmp_path / "preview", _snapshot(lab.run.queue.path, tmp_path / "before.db"), ["2"],
                       factory_text=text, inputs=inputs)
    _next_ticket(lab, "2")
    job = _dispatch_next(lab)

    code = case
    assert job["runner"] == qa.runners[0].name == "claude-cloud" and "assignment" not in job
    assert job["state"] == "queued"
    assert lab.run.rows("SELECT error FROM poll_errors WHERE ticket_id = '2'") == [(f"qa-mix:refused:{code}",)]
    assert preview["blocking"] == "block"
    assert preview["tickets"][0]["mix"] == {
        "new": True, "status": "refused", "codes": [code], "current": {"status": "ordered", "runner": "claude-cloud"},
    }
    assert lab.run.rows("SELECT runner, arm, state FROM qa_runs WHERE ticket_id = '2'") == [
        ("claude-cloud", "primary", "queued")
    ]
    assert lab.run.thread.base.factory.qa.gate == "block"
    assert source.calls == ["1", "2"]
    assert _digest(lab, factory, "1") == before


@pytest.mark.parametrize("case", ["older-reader", "malformed-mix"])
def test_activate_2_parser_versions_keep_gate_without_mix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    text = SCRATCH_FACTORY
    if case == "older-reader":
        _as_older_reader(monkeypatch)
        warning = "unknown field 'qa.mix'"
    else:
        text = text.replace("    revision: 1\n", "    revision: 1\n    weights: {gemini-cloud: 100}\n")
        warning = "qa.mix is off: unknown field 'qa.mix.weights'"
    strict, strict_findings = parse_factory_md(text)
    loose, loose_findings = parse_factory_md(text, strict=False)
    assert strict is None and {f.severity for f in strict_findings} == {"error"}
    assert loose is not None and loose.qa is not None and loose.qa.mix is None
    assert {f.severity for f in loose_findings} == {"warning"} and loose_findings[-1].message == warning
    assert [r.name for r in loose.qa.runners] == ["claude-cloud", "cursor-cloud"] and loose.qa.gate == "block"

    lab = Lab(tmp_path, gate="block", lanes=1, runners=("claude-cloud", "cursor-cloud"))
    source = MixSource(CURSOR_MIX)
    lab.run.dispatcher.qa.qa_mix = source
    _set_qa(lab, loose.qa)
    job = _dispatch(lab)
    assert job["runner"] == "claude-cloud" and "assignment" not in job and job["state"] == "queued"
    assert lab.run.rows("SELECT runner, arm, state FROM qa_runs") == [("claude-cloud", "primary", "queued")]
    assert source.calls == []
    assert lab.run.rows("SELECT error FROM poll_errors") == []


def _worker_state(lab: Lab) -> list[object]:
    tables = ("qa_lanes", "qa_runs", "jobs", "job_events")
    return [lab.run.rows(f"SELECT * FROM {table} ORDER BY rowid") for table in tables] + [dict(lab.posted)]


def _no_unearned_pass(lab: Lab) -> None:
    ran = {runner for (runner,) in lab.run.rows("SELECT runner FROM qa_lanes WHERE agent_id IS NOT NULL")}
    passed = {header["runner"] for header in _headers(lab) if header["result"] == "PASS"}
    assert passed <= ran


@pytest.mark.parametrize("case", ["trial-removed", "circuits-open", "blocked-then-lost", "readiness-lost"])
def test_activate_2_capability_loss_after_activation_never_passes_or_erases_a_stop(
    tmp_path: Path, trial_env: dict[str, object], monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    saved = save_mix(tmp_path / "routing.db")
    qa = _scratch_qa()
    drawn = "cursor-cloud" if case in ("circuits-open", "blocked-then-lost") else GEMINI_TRIAL
    ticket = next(t for t in SCRATCH_TICKETS if _scratch_runner(saved, qa, t) == drawn)
    source = MixSource(saved)
    _no_live_call(monkeypatch, tmp_path)

    if case == "readiness-lost":
        renormalized = replace(saved, shares=(("claude-cloud", 43), ("cursor-cloud", 57), ("gemini-cloud", 0)))
        ticket = next(t for t in SCRATCH_TICKETS if _scratch_runner(saved, qa, t) == GEMINI_TRIAL
                      and _scratch_runner(renormalized, qa, t) == "cursor-cloud")
        lost = _ScratchInputs(saved)
        lost.inputs = replace(lost.inputs, readiness=(*MIX_READY[:2], replace(MIX_READY[2], capable=False)))
        lab, _ = _scratch_lab(tmp_path, trial_env, ticket, lost, qa)
        job = _dispatch(lab)
        assert (job["runner"], "assignment" in job, job["state"]) == ("claude-cloud", False, "queued")
        assert lab.run.rows("SELECT error FROM poll_errors") == [("qa-mix:refused:unavailable",)]
        lab.tick(7)
        _report_back(lab)
        assert lab.run.rows("SELECT runner, state, result FROM qa_runs") == [("claude-cloud", "reported", "PASS")]
        _no_unearned_pass(lab)
        return

    lab, transport = _scratch_lab(tmp_path, trial_env, ticket, source, qa)
    job = _dispatch(lab)
    assert job["runner"] == job["assignment"]["selected"]["runner"] == drawn
    [(job_id,)] = lab.run.rows("SELECT job_id FROM qa_runs")

    if case == "trial-removed":
        lab.worker.trial = None
        lab.tick(7)
        assert transport.invocations == []
        [moved] = _assignment_events(lab, job_id, "qa-runner-moved")
        assert (moved["assigned"], moved["to"], moved["reason"]) == (GEMINI_TRIAL, "claude-cloud", "unconfigured")
        [header] = _headers(lab)
        assert (header["runner"], header["result"]) == ("claude-cloud", "PASS")
        assert "Runner: assigned gemini-trial, accepted claude-cloud (moved: unconfigured)" in lab.only_comment()
        runs = lab.run.rows("SELECT * FROM qa_runs")
        _, body = next(iter(lab.posted.values()))
        lab.run.post("forged", body.replace("runner=claude-cloud", f"runner={GEMINI_TRIAL}"))
        lab.run.poll()
        assert lab.run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'forged'") == [("qa-unmatched",)]
        assert lab.run.rows("SELECT * FROM qa_runs") == runs
        _report_back(lab)
        assert lab.run.rows("SELECT runner, state, result FROM qa_runs") == [("claude-cloud", "reported", "PASS")]
    elif case == "circuits-open":
        for runner in ("claude-cloud", "cursor-cloud"):
            _set_backoff(lab, runner, 86400)
        lab.tick(7)
        assert lab.launched() == [] and lab.posted == {}
        assert _assignment_events(lab, job_id, "qa-unserved")
        assert lab.run.rows("SELECT state, result FROM qa_runs") == [("queued", None)]
        assert lab.run.rows("SELECT state FROM jobs WHERE id = ?", job_id) == [("queued",)]
        [policy] = _explain(
            tmp_path / "audit", _snapshot(lab.run.queue.path, tmp_path / "audit.db"), [ticket], "--audit",
        )["audit"]["policies"]
        assert (policy["tickets"], policy["unserved"], policy["moved"]) == (1, 1, 0)
        assert policy["not_observed"]["count"] == 1
    else:
        lab.broken[0, 1] = doctor_failed
        lab.tick(7)
        [header] = _headers(lab)
        assert (header["runner"], header["result"]) == ("cursor-cloud", "BLOCKED")
        before = _worker_state(lab)
        for runner in ("claude-cloud", "cursor-cloud"):
            _set_backoff(lab, runner, 86400)
        lab.worker = lab.new_worker()
        lab.tick(7)
        assert _worker_state(lab) == before
        _report_back(lab)
        first_run = lab.run.rows("SELECT runner, result FROM qa_runs ORDER BY rowid LIMIT 1")
        assert first_run == [("cursor-cloud", "BLOCKED")]
        lab.tick(7)
        assert len(lab.posted) == 1
        assert lab.run.rows("SELECT state FROM jobs WHERE action = 'qa' ORDER BY rowid") == [("done",), ("queued",)]
        assert lab.run.rows("SELECT 1 FROM qa_runs WHERE result = 'PASS'") == []
    _no_unearned_pass(lab)
