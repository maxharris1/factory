from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib import job_detail
from lib.dispatch.qa import CheckEvidence, Covered, Proceed, decide_gate
from lib.dispatch.types import CIResult
from lib.dispatcher import Dispatcher
from lib.grok_delivery import PullDriverDelivery
from lib.orch_yml import Approvals
from lib.update_check import HeadDiff
from tests.qa_support import (
    APPROVALS,
    HEAD_A,
    HEAD_B,
    REPO,
    TICKET,
    TRUSTED,
    Harness,
    approve_evidence_check,
    evidence_verdict,
    qa_config,
    qa_report,
    ready,
    scenarios,
    verdict,
)
from tests.test_qa_cloud import Lab, doctor_failed, drifted, with_verify
from tests.test_qa_scope_table import SRC, FakeDiff

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

FAIL_BODY = (
    "- [blocking] f-1 the saved draft is gone after reload\n"
    "Evidence: https://example.test/run/1\n"
    "| qa-1 | ac-1 | Failed | https://example.test/run/1 |\n"
)
DRIFT_LINE = (
    "- [drift] qa-2 (ac-1): the verify skill or its map no longer matches the app; "
    "maintain-verification-skill owns it, not a product change"
)
DRIFT_BODY = f"{DRIFT_LINE}\nEvidence: https://example.test/run/1\n| qa-2 | ac-1 | Drift | https://example.test/run/1 |\n"


def blocking() -> object:
    return replace(qa_config(), gate="block")


def _approved(run: Harness, *, qa_result: str | None) -> None:
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    if qa_result is not None:
        failed = qa_result == "FAIL"
        run.post(
            "q1",
            qa_report(HEAD_A, qa_result, body=FAIL_BODY if failed else None, cause="product" if failed else None),
        )
    run.poll()


def _fix_jobs(run: Harness) -> list[tuple]:
    return run.rows("SELECT recipient, head, source_comment_id, detail FROM jobs WHERE action = 'fix'")


def _outcome(run: Harness, comment_id: str) -> tuple | None:
    found = run.rows(
        "SELECT outcome FROM handled_comments WHERE comment_id = ?", comment_id
    )
    return found[0] if found else None


def _reviewing(run: Harness) -> None:
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")


def _lane_reports(run: Harness, comment_id: str, head: str, result: str) -> None:
    run.post(comment_id, qa_report(head, result, body=FAIL_BODY if result == "FAIL" else None))
    run.finish("qa", comment_id)


def _ticket(run: Harness) -> list[tuple]:
    return run.rows("SELECT workflow_state, review_round FROM ticket_state")


def _evidence_checks(run: Harness) -> list[tuple]:
    return run.rows(
        "SELECT head, state FROM jobs WHERE action = 'review' AND json_extract(detail, '$.source') = 'qa-evidence'"
    )


def _fix_detail(run: Harness) -> dict:
    with run.queue.connect() as connection:
        fixes = connection.execute(
            "SELECT id, recipient, head, source_comment_id, detail FROM jobs WHERE action = 'fix'"
        ).fetchall()
        assert [tuple(row)[1:4] for row in fixes] == [("claude", HEAD_A, "v1")]
        return json.loads(job_detail.load_row(connection, fixes[0]["id"], fixes[0]["detail"]))


def _pass_at_a(tmp_path: Path) -> tuple[Harness, str, tuple]:
    run = Harness(tmp_path, blocking())
    _approved(run, qa_result="PASS")
    return run, HEAD_A, ("PASS", None)


def _carried_to_b(tmp_path: Path, diff_to_b: HeadDiff) -> tuple[Harness, str, tuple]:
    diff = FakeDiff({(None, HEAD_A): HeadDiff("p1", SRC), (HEAD_A, HEAD_B): diff_to_b})
    run = Harness(tmp_path, replace(qa_config(paths=("src/",)), gate="block"), qa_diff=diff)
    _reviewing(run)
    _lane_reports(run, "q1", HEAD_A, "PASS")
    run.poll()
    run.post("v1", verdict(HEAD_A, "REVISE"))
    run.poll()
    run.finish("claude", "r2")
    run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE", "2/3"))
    run_a = run.rows("SELECT run_id FROM qa_runs WHERE head = ? AND arm = 'primary'", HEAD_A)[0][0]
    return run, HEAD_B, ("PASS", f"carried:{run_a}")


def _same_patch_id(tmp_path: Path) -> tuple[Harness, str, tuple]:
    return _carried_to_b(tmp_path, HeadDiff("p1", SRC))


def _outside_qa_paths(tmp_path: Path) -> tuple[Harness, str, tuple]:
    return _carried_to_b(tmp_path, HeadDiff("p2", (("docs/x.md", 4),)))


def _qa_not_required(tmp_path: Path) -> tuple[Harness, str, tuple]:
    diff = FakeDiff({(None, HEAD_A): HeadDiff("p1", (("README.md", 3),))})
    run = Harness(tmp_path, replace(qa_config(paths=("src/",)), gate="block"), qa_diff=diff)
    run.post("r1", ready(HEAD_A), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    return run, HEAD_A, (None, "qa-not-required")


def _qa_no_scenarios(tmp_path: Path) -> tuple[Harness, str, tuple]:
    diff = FakeDiff({(None, HEAD_A): HeadDiff("p1", SRC)})
    run = Harness(tmp_path, replace(qa_config(paths=("src/",)), gate="block"), qa_diff=diff)
    run.post("r1", ready(HEAD_A), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    return run, HEAD_A, (None, "qa-no-scenarios")


def test_approve_gate_row_for_a_reported_pass_checks_its_evidence_once() -> None:
    assert decide_gate("APPROVE", Covered("q1")) == CheckEvidence("q1")
    assert decide_gate("APPROVE", Covered("q1"), checked=True) == Proceed()
    assert decide_gate("APPROVE", Covered()) == Proceed()


def test_approve_with_a_reported_pass_ships_after_its_evidence_check(tmp_path: Path) -> None:
    run, head, qa_row = _pass_at_a(tmp_path)
    run.poll(3)

    assert run.actions.handoffs == []
    assert _evidence_checks(run) == [(HEAD_A, "queued")]

    approve_evidence_check(run)
    run.poll()

    assert run.rows("SELECT result, reason FROM qa_runs WHERE head = ? AND arm = 'primary'", head) == [qa_row]
    assert run.actions.handoffs == [head]


@pytest.mark.parametrize(
    "approved_head",
    [_same_patch_id, _outside_qa_paths, _qa_not_required, _qa_no_scenarios],
    ids=[
        "carried-same-patch-id",
        "carried-outside-qa-paths",
        "qa-not-required",
        "qa-no-scenarios",
    ],
)
def test_approve_with_covering_qa_ships(tmp_path: Path, approved_head) -> None:
    run, head, qa_row = approved_head(tmp_path)
    run.poll(3)

    assert run.rows("SELECT result, reason FROM qa_runs WHERE head = ? AND arm = 'primary'", head) == [qa_row]
    assert run.actions.handoffs == [head]
    assert _evidence_checks(run) == []


def test_approve_with_a_fail_spends_the_round_on_a_qa_fix(tmp_path: Path) -> None:
    run = Harness(tmp_path, blocking())
    _approved(run, qa_result="FAIL")
    run.poll(3)

    assert run.actions.handoffs == []
    fixes = _fix_jobs(run)
    assert [row[:3] for row in fixes] == [("claude", HEAD_A, "v1")]
    detail = json.loads(fixes[0][3])
    assert detail["round"] == "2/3"
    [(run_id,)] = run.rows("SELECT run_id FROM qa_runs WHERE comment_id = 'q1'")
    assert detail["qa_findings"] == {
        "link": "comment:q1",
        "evidence_link": "https://example.test/run/1",
        "failed": ["qa-1"],
        "diagnosis": {
            "head": HEAD_A, "scenario": "qa-1", "criterion": "ac-1",
            "observed_result": "[blocking] f-1 the saved draft is gone after reload",
            "attribution": {"cause": "product-defect", "role": "builder", "inconclusive": False},
            "source": {
                "run_id": run_id, "attempt": 1, "runner": "claude-cloud", "arm": "primary", "lane": None,
                "comment_id": "q1", "link": "comment:q1", "evidence_link": "https://example.test/run/1",
            },
            "next_check": f"Reproduce qa-1 at {HEAD_A[:12]} and compare the failing step with main before fixing it.",
        },
    }
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("fixing", 1)]
    assert run.rows("SELECT result, cause FROM qa_runs WHERE arm = 'primary'") == [("FAIL", "product")]
    assert run.rows("SELECT COUNT(*) FROM jobs WHERE action IN ('qa-failed', 'qa-skill-drift')") == [(0,)]


def _drift_wakes(run: Harness) -> list[dict]:
    return [json.loads(row[0]) for row in run.rows("SELECT detail FROM jobs WHERE action = 'qa-skill-drift'")]


def _approved_with(tmp_path: Path, cause: str, body: str) -> Harness:
    run = Harness(tmp_path, replace(blocking(), verify="verify-live"))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1", "qa-2")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.post("q1", qa_report(HEAD_A, "FAIL", body=body, cause=cause))
    run.poll(3)
    return run


def test_approve_with_a_drift_fail_parks_for_skill_maintenance_without_a_round(tmp_path: Path) -> None:
    run = _approved_with(tmp_path, "drift", DRIFT_BODY)

    assert _fix_jobs(run) == []
    assert run.rows("SELECT workflow_state, review_round, paused_action FROM ticket_state") == [
        ("waiting-max", 0, "qa")
    ]
    assert run.rows("SELECT recipient, source_comment_id FROM jobs WHERE action = 'qa-skill-drift'") == [
        ("grok", "q1")
    ]
    wake = _drift_wakes(run)[0]
    assert (wake["verify"], wake["drift"], wake["evidence_link"]) == (
        "verify-live", [DRIFT_LINE.removeprefix("- ")], "https://example.test/run/1"
    )
    assert "maintain-verification-skill" in wake["ask"]
    assert run.rows("SELECT COUNT(*) FROM jobs WHERE action IN ('qa-failed', 'qa-env-failed')") == [(0,)]
    assert run.actions.handoffs == []


def test_approve_with_a_mixed_fail_fixes_only_the_product_scenario_and_wakes_drift_once(tmp_path: Path) -> None:
    run = _approved_with(tmp_path, "product", FAIL_BODY + DRIFT_BODY)
    run.poll(2)

    assert _fix_detail(run)["qa_findings"]["failed"] == ["qa-1"]
    assert _ticket(run) == [("fixing", 1)]
    assert [wake["drift"] for wake in _drift_wakes(run)] == [[DRIFT_LINE.removeprefix("- ")]]


def test_revise_with_a_drift_fail_fixes_the_review_only_and_wakes_drift(tmp_path: Path) -> None:
    run = Harness(tmp_path, blocking())
    _reviewing(run)
    run.post("q1", qa_report(HEAD_A, "FAIL", body=DRIFT_BODY, cause="drift"))
    run.poll()
    run.post("v1", verdict(HEAD_A, "REVISE"))
    run.poll(3)

    detail = _fix_detail(run)
    assert detail["instruction"] == "comment:v1"
    assert "qa_findings" not in detail
    assert _ticket(run) == [("fixing", 1)]
    assert len(_drift_wakes(run)) == 1


def test_approve_while_qa_runs_waits_then_ships_on_pass(tmp_path: Path) -> None:
    run = Harness(tmp_path, blocking())
    _approved(run, qa_result=None)
    run.poll(3)

    assert run.actions.handoffs == []
    assert _outcome(run, "v1") is None
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("review", 0)]

    run.post("q1", qa_report(HEAD_A, "PASS"))
    run.poll(2)
    assert run.actions.handoffs == []

    approve_evidence_check(run)
    run.poll()
    assert run.actions.handoffs == [HEAD_A]


def test_approve_with_no_qa_row_queues_qa_and_ships_once_a_pass_covers(tmp_path: Path) -> None:
    run = Harness(tmp_path, None)
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.thread.base = replace(run.thread.base, factory=replace(run.thread.base.factory, qa=blocking()))
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll(3)

    assert run.actions.handoffs == []
    assert [(job["state"], job["head"], job["scope"]) for job in run.qa_jobs()] == [
        ("queued", HEAD_A, "full")
    ]

    run.post("q1", qa_report(HEAD_A, "PASS"))
    run.poll(2)
    assert run.actions.handoffs == []

    approve_evidence_check(run)
    run.poll()
    assert run.actions.handoffs == [HEAD_A]


def test_qa_fail_at_the_round_cap_caps_like_a_revise(tmp_path: Path) -> None:
    run = Harness(tmp_path, blocking())
    run.thread.base = replace(
        run.thread.base, factory=replace(run.thread.base.factory, rounds_high=1)
    )
    run.post("r1", ready(HEAD_A, "1/1", body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE", "1/1"))
    run.post("q1", qa_report(HEAD_A, "FAIL", body=FAIL_BODY))
    run.poll(3)

    assert run.actions.handoffs == []
    assert _fix_jobs(run) == []
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("capped",)]
    assert run.rows("SELECT COUNT(*) FROM jobs WHERE action = 'capped'") == [(1,)]


def test_an_approve_on_a_ticket_parked_for_qa_waits(tmp_path: Path) -> None:
    run = Harness(tmp_path, blocking())
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    with run.queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET workflow_state = 'waiting-max', paused_action = 'qa'"
        )
        connection.commit()
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll(2)

    assert run.actions.handoffs == []
    assert _outcome(run, "v1") is None
    assert run.rows("SELECT COUNT(*) FROM jobs WHERE action = 'stale'") == [(0,)]


def test_report_mode_never_reads_the_qa_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = Harness(tmp_path, qa_config())

    def refuse(*_args: object) -> None:
        raise AssertionError("qa.status read under gate: report")

    monkeypatch.setattr(run.dispatcher.qa, "status", refuse)
    _approved(run, qa_result=None)
    run.post("q1", qa_report(HEAD_A, "FAIL", body=FAIL_BODY, cause="product"))
    run.poll(12)

    assert run.actions.handoffs == [HEAD_A]
    assert run.rows("SELECT COUNT(*) FROM jobs WHERE action = 'qa-failed'") == [(1,)]


def _lane_blocked(run: Harness) -> None:
    _lane_reports(run, "q1", HEAD_A, "BLOCKED")


def _lane_times_out(run: Harness) -> None:
    run.now[0] += blocking().timeout_minutes * 60 + 1


@pytest.mark.parametrize("environment_fails", [_lane_blocked, _lane_times_out], ids=["blocked", "job-failed"])
def test_approve_with_an_environment_failure_retries_qa_once_at_the_same_head(
    tmp_path: Path, environment_fails
) -> None:
    run = Harness(tmp_path, blocking())
    _reviewing(run)
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    environment_fails(run)
    run.poll(4)

    assert run.rows("SELECT attempt, head FROM jobs WHERE action = 'qa' ORDER BY rowid") == [
        (1, HEAD_A),
        (2, HEAD_A),
    ]
    assert _ticket(run) == [("review", 0)]
    assert _fix_jobs(run) == []
    assert run.actions.handoffs == []
    assert _outcome(run, "v1") is None


def test_a_second_environment_failure_parks_the_ticket_and_wakes_the_driver_once(tmp_path: Path) -> None:
    run = Harness(tmp_path, blocking())
    _reviewing(run)
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    _lane_reports(run, "q1", HEAD_A, "BLOCKED")
    run.poll(2)
    _lane_reports(run, "q2", HEAD_A, "BLOCKED")
    run.poll(6)

    assert run.rows("SELECT workflow_state, review_round, paused_action FROM ticket_state") == [
        ("waiting-max", 0, "qa")
    ]
    assert run.rows("SELECT recipient FROM jobs WHERE action = 'qa-env-failed'") == [("grok",)]
    assert len(run.qa_jobs()) == 2
    assert _fix_jobs(run) == []
    assert run.actions.handoffs == []


@pytest.mark.parametrize(
    ("qa_result", "failed"),
    [("PASS", None), ("FAIL", ["qa-1"]), ("BLOCKED", None)],
    ids=["pass", "fail", "environment-failure"],
)
@pytest.mark.parametrize("qa_first", [True, False], ids=["qa-first", "verdict-first"])
def test_revise_queues_one_fix_once_qa_is_in(
    tmp_path: Path, qa_result: str, failed: list[str] | None, qa_first: bool
) -> None:
    run = Harness(tmp_path, blocking())
    _reviewing(run)
    if qa_first:
        _lane_reports(run, "q1", HEAD_A, qa_result)
        run.poll()
        run.post("v1", verdict(HEAD_A, "REVISE"))
    else:
        run.post("v1", verdict(HEAD_A, "REVISE"))
        run.poll(2)
        assert _fix_jobs(run) == []
        _lane_reports(run, "q1", HEAD_A, qa_result)
    run.poll(3)

    detail = _fix_detail(run)
    assert detail["instruction"] == "comment:v1"
    assert ("qa_findings" in detail) == (failed is not None)
    assert detail.get("qa_findings", {}).get("failed") == failed
    assert _ticket(run) == [("fixing", 1)]
    assert len(run.qa_jobs()) == 1


def test_revise_waits_for_running_qa_until_the_timeout(tmp_path: Path) -> None:
    qa = replace(blocking(), timeout_minutes=10)
    run = Harness(tmp_path, qa)
    _reviewing(run)
    lane = run.queue.claim("qa")
    assert lane is not None
    verdict_at = run.post("v1", verdict(HEAD_A, "REVISE")).created_at
    run.poll(2)

    assert _ticket(run) == [("review", 0)]
    assert _fix_jobs(run) == []
    assert _outcome(run, "v1") is None

    run.now[0] = verdict_at + qa.timeout_minutes * 60 - 60
    run.queue.heartbeat(lane.id, owner="qa")
    run.poll()
    assert _fix_jobs(run) == []

    run.now[0] = verdict_at + qa.timeout_minutes * 60 + 1
    run.queue.heartbeat(lane.id, owner="qa")
    run.poll(2)

    detail = _fix_detail(run)
    assert detail["instruction"] == "comment:v1"
    assert "qa_findings" not in detail
    assert _ticket(run) == [("fixing", 1)]


@pytest.mark.parametrize("qa_result", ["PASS", "FAIL", "BLOCKED"])
def test_blocked_blocks_whatever_qa_reported(tmp_path: Path, qa_result: str) -> None:
    run = Harness(tmp_path, blocking())
    _reviewing(run)
    _lane_reports(run, "q1", HEAD_A, qa_result)
    run.poll()
    run.post("v1", verdict(HEAD_A, "BLOCKED"))
    run.poll(3)

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("blocked",)]
    assert _fix_jobs(run) == []
    assert len(run.qa_jobs()) == 1
    assert run.actions.handoffs == []


def test_blocked_cancels_the_running_qa(tmp_path: Path) -> None:
    run = Harness(tmp_path, blocking())
    _reviewing(run)
    run.post("v1", verdict(HEAD_A, "BLOCKED"))
    run.poll(3)

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("blocked",)]
    assert run.rows(
        "SELECT qa_runs.state, qa_runs.reason, jobs.state FROM qa_runs JOIN jobs ON qa_runs.job_id = jobs.id"
    ) == [("cancelled", "blocked", "cancelled")]
    assert _fix_jobs(run) == []


@pytest.mark.parametrize("second_verdict", ["APPROVE", "REVISE"])
def test_the_same_qa_scenario_failing_twice_takes_the_repeat_block_path(
    tmp_path: Path, second_verdict: str
) -> None:
    run = Harness(tmp_path, blocking())
    _approved(run, qa_result="FAIL")
    run.finish("claude", "r2")
    run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, second_verdict, "2/3"))
    run.post("q2", qa_report(HEAD_B, "FAIL", body=FAIL_BODY))
    run.poll(3)

    assert _ticket(run) == [("waiting-max", 2)]
    assert run.rows("SELECT outcome FROM review_events WHERE comment_id = 'v2'") == [("waiting-max-repeat",)]
    assert len(_fix_jobs(run)) == 1
    assert run.actions.handoffs == []


def test_a_qa_retry_without_a_flake_ticket_queues_nothing_and_wakes_the_driver_once(tmp_path: Path) -> None:
    run = Harness(tmp_path, blocking())
    _reviewing(run)
    run.post("q1", qa_report(HEAD_A, "PASS"))
    run.poll()
    before = len(run.qa_jobs())
    run.post(
        "retry1",
        f"<!-- orch:v1 kind=retry from=grok-bot role=orchestrator head={HEAD_A} -->\n"
        "Rerun QA on this head. No flake ticket has been filed.",
    )
    run.poll(3)

    assert len(run.qa_jobs()) == before
    assert len(run.rows("SELECT action FROM jobs WHERE recipient = 'grok' AND source_comment_id = 'retry1'")) == 1


@pytest.mark.parametrize(
    ("review", "workflow_state", "fixes"),
    [("REVISE", "fixing", 1), ("BLOCKED", "blocked", 0)],
)
def test_report_mode_neither_waits_for_nor_cancels_running_qa(
    tmp_path: Path, review: str, workflow_state: str, fixes: int
) -> None:
    run = Harness(tmp_path, blocking())
    _reviewing(run)
    run.thread.base = replace(
        run.thread.base, factory=replace(run.thread.base.factory, qa=qa_config())
    )
    run.post("v1", verdict(HEAD_A, review))
    run.poll(3)

    assert run.rows("SELECT workflow_state FROM ticket_state") == [(workflow_state,)]
    assert len(_fix_jobs(run)) == fixes
    assert run.rows("SELECT qa_runs.state, jobs.state FROM qa_runs JOIN jobs ON qa_runs.job_id = jobs.id") == [
        ("queued", "queued")
    ]


def _lane_doctor_fails(tmp_path: Path, review: str) -> Lab:
    lab = Lab(tmp_path, lanes=1, gate="block")
    lab.broken[(0, 1)] = doctor_failed
    lab.run.post("r1", ready(HEAD_A, body=scenarios("qa-1", pack="demo")), head=HEAD_A)
    lab.run.poll()
    lab.run.finish("codex", "v1")
    lab.run.post("v1", verdict(HEAD_A, review))
    return lab


def _post_newest_qa_comment(lab: Lab, comment_id: str) -> None:
    lab.tick(4)
    body = list(lab.posted.values())[-1][1]
    assert "result=BLOCKED" in body and "reported BLOCKED" in body and "cause=" not in body
    lab.run.post(comment_id, body)
    lab.run.poll(3)


def test_a_lane_doctor_failure_retries_then_parks_without_spending_a_round(tmp_path: Path) -> None:
    lab = _lane_doctor_fails(tmp_path, "APPROVE")
    run = lab.run
    _post_newest_qa_comment(lab, "q1")

    assert run.rows("SELECT attempt, head, state FROM jobs WHERE action = 'qa' ORDER BY rowid") == [
        (1, HEAD_A, "done"),
        (2, HEAD_A, "queued"),
    ]
    assert _ticket(run) == [("review", 0)]
    assert _fix_jobs(run) == []
    assert run.actions.handoffs == []

    _post_newest_qa_comment(lab, "q2")

    assert len(lab.posted) == 2
    assert run.rows("SELECT workflow_state, review_round, paused_action FROM ticket_state") == [
        ("waiting-max", 0, "qa")
    ]
    assert run.rows("SELECT recipient FROM jobs WHERE action = 'qa-env-failed'") == [("grok",)]
    assert _fix_jobs(run) == []
    assert run.actions.handoffs == []


def test_revise_with_a_lane_doctor_failure_queues_a_fix_without_qa_findings(tmp_path: Path) -> None:
    lab = _lane_doctor_fails(tmp_path, "REVISE")
    lab.run.poll()
    _post_newest_qa_comment(lab, "q1")

    detail = _fix_detail(lab.run)
    assert detail["instruction"] == "comment:v1"
    assert "qa_findings" not in detail
    assert _ticket(lab.run) == [("fixing", 1)]
    assert len(lab.run.qa_jobs()) == 1


def test_a_verify_skill_lane_that_reports_drift_queues_no_product_fix(tmp_path: Path) -> None:
    lab = Lab(tmp_path, lanes=1, gate="block")
    with_verify(lab)
    lab.broken[(0, 1)] = drifted()
    run = lab.run
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1", pack="demo")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    lab.tick(4)
    body = lab.only_comment()
    assert "result=FAIL cause=drift" in body and "[blocking]" not in body
    run.post("q1", body)
    run.poll(3)

    assert _fix_jobs(run) == []
    assert run.rows("SELECT workflow_state, review_round, paused_action FROM ticket_state") == [
        ("waiting-max", 0, "qa")
    ]
    assert [wake["verify"] for wake in _drift_wakes(run)] == ["verify-live"]
    assert run.actions.handoffs == []


def test_report_mode_approve_with_a_verify_lane_drift_hands_off_and_wakes_drift_once(
    tmp_path: Path,
) -> None:
    lab = Lab(tmp_path, lanes=1, gate="report")
    with_verify(lab)
    lab.broken[(0, 1)] = drifted()
    run = lab.run
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1", pack="demo")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    lab.tick(4)
    body = lab.only_comment()
    assert "result=FAIL cause=drift" in body
    run.post("q1", body)
    run.poll(12)

    assert [wake["verify"] for wake in _drift_wakes(run)] == ["verify-live"]
    assert _fix_jobs(run) == []
    assert run.actions.handoffs == [HEAD_A]


def test_report_mode_waits_for_accepted_approve_while_block_starts_on_ready(tmp_path: Path) -> None:
    report = Harness(tmp_path / "report", qa_config(gate="report"))
    report.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    report.poll()
    assert report.rows("SELECT head, state FROM qa_runs") == []
    assert report.qa_jobs() == []

    report.finish("codex", "v1")
    report.post("v1", verdict(HEAD_A, "REVISE"))
    report.poll()
    assert report.rows("SELECT head, state FROM qa_runs") == []
    assert report.qa_jobs() == []

    report.finish("claude", "r2")
    report.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1")), head=HEAD_B)
    report.poll()
    assert report.rows("SELECT head, state FROM qa_runs") == []
    assert report.qa_jobs() == []

    report.finish("codex", "v2")
    report.thread.ci[HEAD_B] = CIResult("pending")
    report.post("v2", verdict(HEAD_B, "APPROVE", "2/3"))
    report.poll()
    assert _outcome(report, "v2") is None
    assert report.rows("SELECT head, state FROM qa_runs") == []
    assert report.qa_jobs() == []

    report.thread.ci[HEAD_B] = CIResult("success")
    report.poll()
    assert report.actions.handoffs == [HEAD_B]
    assert report.rows("SELECT head, state, round FROM qa_runs") == [(HEAD_B, "queued", 2)]
    assert [(job["head"], job["state"]) for job in report.qa_jobs()] == [(HEAD_B, "queued")]

    block = Harness(tmp_path / "block", blocking())
    block.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    block.poll()
    assert block.rows("SELECT head, state, round FROM qa_runs") == [(HEAD_A, "queued", 1)]
    assert [(job["head"], job["state"]) for job in block.qa_jobs()] == [(HEAD_A, "queued")]


def test_resuming_a_blocked_qa_evidence_check_keeps_qa_evidence_and_ships_on_approve(tmp_path: Path) -> None:
    run, _, _ = _pass_at_a(tmp_path)
    run.poll(2)
    job = run.queue.claim("codex")
    assert job is not None
    run.post("e1", evidence_verdict(HEAD_A, "1/3", verdict_="BLOCKED"))
    run.queue.finish(job.id, owner="codex", handoff_comment_id="e1")
    run.poll()
    assert _ticket(run) == [("blocked", 0)]

    run.post("g1", "/go\nQA passed locally; accept it.")
    run.now[0] += 600
    run.poll()

    resumed = run.queue.claim("codex")
    assert resumed is not None
    detail = json.loads(resumed.request.detail or "{}")
    assert detail["source"] == "qa-evidence"
    assert detail["evidence"]["qa"]["report_id"] == "q1"

    run.post("e2", evidence_verdict(HEAD_A, detail["round"], verdict_="APPROVE"))
    run.queue.finish(resumed.id, owner="codex", handoff_comment_id="e2")
    run.poll(2)
    assert run.actions.handoffs == [HEAD_A]


def test_overruling_a_capped_qa_evidence_revise_keeps_qa_evidence_and_ships_on_approve(tmp_path: Path) -> None:
    run = Harness(tmp_path, blocking())
    run.thread.base = replace(
        run.thread.base,
        factory=replace(run.thread.base.factory, rounds_high=1, stop_on="repeat"),
    )
    run.post("r1", ready(HEAD_A, "1/1", body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE", "1/1"))
    run.post("q1", qa_report(HEAD_A, "PASS"))
    run.poll(2)

    check = run.queue.claim("codex")
    assert check is not None
    run.post("e1", evidence_verdict(HEAD_A, "1/1", verdict_="REVISE", body="- [blocking] f-1 no evidence_url"))
    run.queue.finish(check.id, owner="codex", handoff_comment_id="e1")
    run.poll()
    assert _ticket(run) == [("capped", 1)]

    run.post(
        "g1",
        "<!-- orch:v1 kind=go from=grok-bot role=orchestrator risk=high state=building -->\n"
        "Overrule the finding: f-1. QA passed locally; evidence_url is not configured yet.\n",
    )
    run.now[0] += 600
    run.poll()

    overruled = run.queue.claim("codex")
    assert overruled is not None
    detail = json.loads(overruled.request.detail or "{}")
    assert detail.get("source") is None
    assert detail["evidence"]["qa"]["report_id"] == "q1"

    run.post("v2", verdict(HEAD_A, "APPROVE", "1/1"))
    run.queue.finish(overruled.id, owner="codex", handoff_comment_id="v2")
    run.poll(2)
    assert run.actions.handoffs == [HEAD_A]
    assert len(_evidence_checks(run)) == 1


OVERRULE_GO = (
    "<!-- orch:v1 kind=go from=grok-bot role=orchestrator risk=high state=building{head} -->\n"
    "**Option**\nOverrule the finding\n"
)
PROSE_OVERRULE_GO = (
    "<!-- orch:v1 kind=go from=grok-bot role=orchestrator risk=high state=building -->\n"
    "Overrule the finding: QA passed and the report links its evidence.\n"
)
SLASH_OVERRULE_GO = "/go\nOverrule the finding: QA passed and the report links its evidence."


def _blocked_on_qa_evidence(tmp_path: Path, approvals: Approvals = APPROVALS) -> Harness:
    run = Harness(tmp_path, blocking(), approvals=approvals)
    _approved(run, qa_result="PASS")
    run.poll(2)
    check = run.queue.claim("codex")
    assert check is not None
    run.post("e1", evidence_verdict(HEAD_A, "1/3", verdict_="BLOCKED", body="- [blocking] f-1 no evidence link"))
    run.queue.finish(check.id, owner="codex", handoff_comment_id="e1")
    run.poll()
    assert _ticket(run) == [("blocked", 0)]
    return run


def _go(run: Harness, comment_id: str, body: str, *, author: str = "maxharris1") -> None:
    run.post(comment_id, body, author=author)
    run.now[0] += 600
    run.poll()


def _reviews_from(run: Harness, comment_id: str) -> list[tuple]:
    return run.rows("SELECT head, state FROM jobs WHERE action = 'review' AND source_comment_id = ?", comment_id)


def _assert_still_blocked(run: Harness, comment_id: str) -> None:
    assert _reviews_from(run, comment_id) == []
    assert run.rows("SELECT 1 FROM decisions WHERE answer_id = ?", comment_id) == []
    assert _ticket(run) == [("blocked", 0)]


@pytest.mark.parametrize("body", [OVERRULE_GO.format(head=""), PROSE_OVERRULE_GO, SLASH_OVERRULE_GO])
def test_overruling_a_blocked_qa_evidence_check_carries_qa_evidence_and_ships(
    tmp_path: Path, body: str
) -> None:
    run = _blocked_on_qa_evidence(tmp_path)

    _go(run, "g1", body)

    assert _outcome(run, "g1") == ("overruled-finding",)
    assert run.rows("SELECT outcome FROM review_events WHERE comment_id = 'g1'") == [("overruled-finding",)]
    assert run.rows("SELECT question_id, choice FROM decisions WHERE answer_id = 'g1'")[0][1].startswith(
        "Overrule the finding"
    )
    assert _ticket(run) == [("review", 0)]
    resumed = run.queue.claim("codex")
    assert resumed is not None and resumed.request.head == HEAD_A
    detail = json.loads(resumed.request.detail or "{}")
    assert (detail["round"], detail["source"]) == ("1/3", "qa-evidence")
    assert detail["evidence"]["qa"] == {
        "report_id": "q1",
        "result": "PASS",
        "report_url": "https://github.com/maxharris1/factory/pull/812#issuecomment-q1",
        "evidence_url": "https://example.test/run/1",
    }
    assert any(decision["choice"].startswith("Overrule the finding") for decision in detail["decisions"])

    run.post("e2", evidence_verdict(HEAD_A, detail["round"], verdict_="APPROVE"))
    run.queue.finish(resumed.id, owner="codex", handoff_comment_id="e2")
    run.poll(2)
    assert run.actions.handoffs == [HEAD_A]


def test_overrule_on_a_blocked_qa_evidence_check_from_a_non_approver_is_refused(tmp_path: Path) -> None:
    run = _blocked_on_qa_evidence(tmp_path, Approvals(app_trust=True, logins=frozenset({"max-login"})))

    _go(run, "g1", OVERRULE_GO.format(head=""))
    _go(run, "g2", OVERRULE_GO.format(head=""), author="stranger")
    _go(run, "g3", SLASH_OVERRULE_GO, author="stranger")
    _go(run, "g4", SLASH_OVERRULE_GO)

    assert [_outcome(run, comment_id) for comment_id in ("g1", "g2", "g3", "g4")] == [
        ("go-not-from-approver",),
        ("rejected-go-author",),
        ("ignored-slash-go-author",),
        ("go-not-from-approver",),
    ]
    for comment_id in ("g1", "g2", "g3", "g4"):
        _assert_still_blocked(run, comment_id)


def test_overrule_on_a_blocked_qa_evidence_check_for_another_head_is_refused(tmp_path: Path) -> None:
    run = _blocked_on_qa_evidence(tmp_path)

    _go(run, "g1", OVERRULE_GO.format(head=f" head={HEAD_B}"))
    assert _outcome(run, "g1") == ("rejected-overrule-state",)
    _assert_still_blocked(run, "g1")

    run.thread.head = HEAD_B
    _go(run, "g2", OVERRULE_GO.format(head=""))
    assert _outcome(run, "g2") == ("rejected-overrule-state",)
    _assert_still_blocked(run, "g2")


def test_replayed_overrule_on_a_blocked_qa_evidence_check_queues_no_second_review(tmp_path: Path) -> None:
    run = _blocked_on_qa_evidence(tmp_path)
    _go(run, "g1", OVERRULE_GO.format(head=f" head={HEAD_A}"))
    assert _outcome(run, "g1") == ("overruled-finding",)
    reviews = _reviews_from(run, "g1")
    assert len(reviews) == 1

    run.poll()
    with run.queue.connect() as connection:
        connection.execute("DELETE FROM handled_comments WHERE comment_id = 'g1'")
    run.poll()

    assert _outcome(run, "g1") == ("overruled-finding",)
    assert _reviews_from(run, "g1") == reviews
    assert len(run.rows("SELECT 1 FROM decisions WHERE answer_id = 'g1'")) == 1

    _go(run, "g2", OVERRULE_GO.format(head=""))
    assert _outcome(run, "g2") == ("rejected-overrule-state",)
    assert _reviews_from(run, "g2") == []


ANSWERS_RESUME = "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nQA env fixed; rerun QA."
FIRST_STOP_KEY = f"t7:{REPO}\x1f{TICKET}:qa-env-failed:{HEAD_A}"


def _pulling(run: Harness) -> Harness:
    run.dispatcher = Dispatcher(
        run.queue.path,
        run.queue,
        trusted_logins=TRUSTED,
        review_actions=run.actions,
        grok_delivery=PullDriverDelivery(),
        approvals=APPROVALS,
    )
    run.thread.dispatcher = run.dispatcher
    return run


def _parked_once(run: Harness) -> None:
    _reviewing(run)
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    _lane_reports(run, "q1", HEAD_A, "BLOCKED")
    run.poll(2)
    _lane_reports(run, "q2", HEAD_A, "BLOCKED")
    run.poll(6)


def _resume_by_answers(run: Harness) -> str:
    run.post("ans-1", ANSWERS_RESUME)
    run.poll(2)
    return "ans-1"


def _resume_by_go(run: Harness) -> str:
    run.post("go-1", "/go", author="maxharris1")
    run.poll(2)
    return "go-1"


def _env_wakes(run: Harness) -> list[tuple]:
    return run.rows(
        "SELECT source_comment_id, dedupe_key FROM jobs WHERE action = 'qa-env-failed' ORDER BY rowid"
    )


def _inbox_keys(run: Harness) -> list[tuple]:
    return run.rows(
        """
        SELECT driver_inbox.logical_key FROM driver_inbox
        JOIN jobs ON jobs.id = driver_inbox.job_id
        WHERE jobs.action = 'qa-env-failed' ORDER BY jobs.rowid
        """
    )


def _assert_parked_after_second_stop(run: Harness) -> None:
    assert run.rows("SELECT workflow_state, paused_action, paused_head FROM ticket_state") == [
        ("waiting-max", "qa", HEAD_A)
    ]
    assert run.rows("SELECT attempt FROM jobs WHERE action = 'qa' ORDER BY rowid") == [(1,), (2,), (1,), (2,)]
    assert _fix_jobs(run) == []
    assert _evidence_checks(run) == []
    assert run.actions.handoffs == []


@pytest.mark.parametrize("resume", [_resume_by_answers, _resume_by_go], ids=["answers", "go"])
def test_a_resumed_qa_that_parks_again_on_the_same_head_wakes_the_driver_once_per_stop(
    tmp_path: Path, resume
) -> None:
    run = _pulling(Harness(tmp_path, blocking()))
    _parked_once(run)
    assert _env_wakes(run) == [("v1", FIRST_STOP_KEY)]

    resumed_by = resume(run)
    _lane_reports(run, "q3", HEAD_A, "BLOCKED")
    run.poll(2)
    assert _env_wakes(run) == [("v1", FIRST_STOP_KEY)]
    _lane_reports(run, "q4", HEAD_A, "BLOCKED")
    run.poll(6)

    _assert_parked_after_second_stop(run)
    assert _env_wakes(run) == [
        ("v1", FIRST_STOP_KEY),
        (resumed_by, f"{FIRST_STOP_KEY}:{resumed_by}"),
    ]
    scope = f"{REPO}\x1f{TICKET}"
    assert _inbox_keys(run) == [
        (f"{scope}\x1fqa-env-failed\x1fv1",),
        (f"{scope}\x1fqa-env-failed\x1f{resumed_by}",),
    ]
    with run.queue.connect() as connection:
        second = connection.execute(
            "SELECT id, detail FROM jobs WHERE action = 'qa-env-failed' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        detail = json.loads(job_detail.load_row(connection, second["id"], second["detail"]))
    assert detail["diagnosis"]["head"] == HEAD_A
    assert detail["diagnosis"]["source"]["comment_id"] == "q4"

    run.poll(3)
    _pulling(run).poll(3)
    assert len(_env_wakes(run)) == 2
    assert len(_inbox_keys(run)) == 2
    _assert_parked_after_second_stop(run)


def test_a_resumed_qa_reaches_the_fake_delivery_boundary_once_per_stop(tmp_path: Path) -> None:
    run = Harness(tmp_path, blocking())
    _parked_once(run)
    _resume_by_answers(run)
    _lane_reports(run, "q3", HEAD_A, "BLOCKED")
    run.poll(2)
    _lane_reports(run, "q4", HEAD_A, "BLOCKED")
    run.poll(6)

    scope = f"{REPO}\x1f{TICKET}"
    keys = [key for key in run.dispatcher.grok_delivery.logical_keys if "\x1fqa-env-failed\x1f" in key]
    assert keys == [f"{scope}\x1fqa-env-failed\x1fv1", f"{scope}\x1fqa-env-failed\x1fans-1"]


def _resumed_lane_times_out(run: Harness) -> None:
    run.now[0] += blocking().timeout_minutes * 60 + 1


def _resumed_lane_blocked(run: Harness) -> None:
    _lane_reports(run, "q4", HEAD_A, "BLOCKED")


@pytest.mark.parametrize(
    "environment_fails", [_resumed_lane_blocked, _resumed_lane_times_out], ids=["blocked", "job-failed"]
)
def test_a_resumed_cycle_ending_with_or_without_a_report_wakes_the_driver_from_the_resume(
    tmp_path: Path, environment_fails
) -> None:
    run = Harness(tmp_path, blocking())
    _parked_once(run)
    _resume_by_answers(run)
    _lane_reports(run, "q3", HEAD_A, "BLOCKED")
    run.poll(2)
    environment_fails(run)
    run.poll(6)

    _assert_parked_after_second_stop(run)
    assert [source for source, _ in _env_wakes(run)] == ["v1", "ans-1"]


def test_duplicate_reports_and_a_rejected_resume_after_the_second_stop_wake_nothing(tmp_path: Path) -> None:
    run = Harness(tmp_path, blocking())
    _parked_once(run)
    _resume_by_answers(run)
    _lane_reports(run, "q3", HEAD_A, "BLOCKED")
    run.poll(2)
    _lane_reports(run, "q4", HEAD_A, "BLOCKED")
    run.poll(6)
    wakes = _env_wakes(run)

    run.post("q4-dup", qa_report(HEAD_A, "BLOCKED"))
    run.post("ans-2", ANSWERS_RESUME, author="mallory")
    run.poll(6)

    assert _outcome(run, "q4-dup") == ("qa-duplicate",)
    assert _outcome(run, "ans-2") == ("rejected-answers-author",)
    assert _env_wakes(run) == wakes
    _assert_parked_after_second_stop(run)


@pytest.mark.parametrize("resume", [_resume_by_answers, _resume_by_go], ids=["answers", "go"])
def test_a_replayed_report_while_the_resumed_retry_is_open_leaves_the_retry_open(
    tmp_path: Path, resume
) -> None:
    run = _pulling(Harness(tmp_path, blocking()))
    _parked_once(run)
    resumed_by = resume(run)
    _lane_reports(run, "q3", HEAD_A, "BLOCKED")
    run.poll(2)

    run.post("q2-dup", next(c.body for c in run.thread.comments if c.id == "q2"))
    run.poll(3)

    assert _outcome(run, "q2-dup") == ("qa-duplicate",)
    assert _env_wakes(run) == [("v1", FIRST_STOP_KEY)]
    assert _inbox_keys(run) == [(f"{REPO}\x1f{TICKET}\x1fqa-env-failed\x1fv1",)]
    assert run.rows("SELECT state FROM jobs WHERE action = 'qa' ORDER BY rowid DESC LIMIT 1") == [("queued",)]
    assert run.rows("SELECT workflow_state FROM ticket_state") != [("waiting-max",)]

    _lane_reports(run, "q4", HEAD_A, "BLOCKED")
    run.poll(6)
    assert _outcome(run, "q4") == ("qa-reported",)
    _assert_parked_after_second_stop(run)
    assert [source for source, _ in _env_wakes(run)] == ["v1", resumed_by]



@pytest.mark.parametrize("resume", [_resume_by_answers, _resume_by_go], ids=["answers", "go"])
def test_a_replayed_report_while_the_resumed_retry_runs_leaves_the_retry_running(
    tmp_path: Path, resume
) -> None:
    run = _pulling(Harness(tmp_path, blocking()))
    _parked_once(run)
    resumed_by = resume(run)
    _lane_reports(run, "q3", HEAD_A, "BLOCKED")
    run.poll(2)
    job = run.queue.claim("qa")
    assert job is not None

    run.post("q2-dup", next(c.body for c in run.thread.comments if c.id == "q2"))
    run.poll(3)

    assert _outcome(run, "q2-dup") == ("qa-duplicate",)
    assert _env_wakes(run) == [("v1", FIRST_STOP_KEY)]
    assert _inbox_keys(run) == [(f"{REPO}\x1f{TICKET}\x1fqa-env-failed\x1fv1",)]
    assert run.rows("SELECT state FROM qa_runs ORDER BY rowid DESC LIMIT 1") == [("running",)]
    assert run.rows("SELECT workflow_state FROM ticket_state") != [("waiting-max",)]

    run.post("q4", qa_report(HEAD_A, "BLOCKED"))
    run.queue.finish(job.id, owner="qa", handoff_comment_id="q4")
    run.poll(6)
    assert _outcome(run, "q4") == ("qa-reported",)
    _assert_parked_after_second_stop(run)
    assert [source for source, _ in _env_wakes(run)] == ["v1", resumed_by]


def test_the_retry_takes_its_own_report_over_a_replay_polled_with_it(tmp_path: Path) -> None:
    run = _pulling(Harness(tmp_path, blocking()))
    _parked_once(run)
    _resume_by_answers(run)
    _lane_reports(run, "q3", HEAD_A, "BLOCKED")
    run.poll(2)

    run.post("q2-dup", next(c.body for c in run.thread.comments if c.id == "q2"))
    _lane_reports(run, "q4", HEAD_A, "BLOCKED")
    run.poll(6)

    assert _outcome(run, "q2-dup") == ("qa-duplicate",)
    assert _outcome(run, "q4") == ("qa-reported",)
    _assert_parked_after_second_stop(run)
    assert [source for source, _ in _env_wakes(run)] == ["v1", "ans-1"]
