from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.constants import RETRY_REJECTION_NOTES
from lib.factory_md import HoldConfig
from lib.queue import cancel_queued
from lib.update_check import HeadDiff
from tests.qa_support import HEAD_A, HEAD_B, HEAD_C, Harness, qa_config, qa_report, ready, scenarios, verdict
from tests.test_qa_heads import ISSUE, QA_BRIEF

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

TABLE = "| qa-1 | Verified | ok |\n| qa-2 | Verified | ok |\n| qa-3 | Not verified | slow |\n"
EVIDENCED = TABLE + "Evidence: https://qa.example/runs/q1\n"


def held(tmp_path: Path, qa, **kwargs) -> Harness:
    run = Harness(tmp_path, qa, ship="merge", **kwargs)
    base = run.thread.base
    run.thread.base = replace(
        base,
        factory=replace(
            base.factory,
            hold=HoldConfig(label="factory:hold", approver="maxharris1", paths=("src/**",)),
        ),
        changed_files=("src/app.tsx",),
        labels=(),
        label_events=(),
        ticket_url="https://github.com/maxharris1/factory/pull/812",
    )
    return run


def approve(run: Harness, body: str = scenarios("qa-1", "qa-2", "qa-3")) -> None:
    run.post("r1", ready(HEAD_A, body=body), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))


def wakes(run: Harness) -> list[dict]:
    return [
        json.loads(detail)
        for (detail,) in run.rows(
            "SELECT detail FROM jobs WHERE action = 'awaiting-ok' ORDER BY rowid"
        )
    ]


def polls_until_wake(run: Harness, limit: int = 6) -> int:
    for count in range(1, limit + 1):
        run.poll()
        if wakes(run):
            return count
    raise AssertionError("no awaiting-ok wake")


def test_a_reported_pass_names_the_result_counts_and_evidence_link(tmp_path: Path) -> None:
    run = held(tmp_path, qa_config())
    approve(run)
    run.post("q1", qa_report(HEAD_A, "PASS", body=EVIDENCED))
    run.poll(4)

    [wake] = wakes(run)
    link = "https://qa.example/runs/q1"
    assert wake["qa"] == {
        "result": "PASS",
        "passed": 2,
        "total": 3,
        "evidence_link": link,
        "summary": f"QA PASS: 2 of 3 scenarios passed. Evidence: {link}",
    }


def test_a_report_with_no_evidence_line_links_the_report_itself(tmp_path: Path) -> None:
    run = held(tmp_path, qa_config())
    approve(run)
    run.post("q1", qa_report(HEAD_A, "PASS", body=TABLE))
    run.poll(4)

    [wake] = wakes(run)
    assert wake["qa"]["evidence_link"] == "comment:q1"


def test_a_report_posted_before_the_timeout_supplies_the_wake_polled_after_it(
    tmp_path: Path,
) -> None:
    run = held(tmp_path, replace(qa_config(), timeout_minutes=5))
    approve(run)
    run.poll()
    [(started,)] = run.rows("SELECT started_at FROM qa_runs")
    run.now[0] = started + 299
    run.post("q1", qa_report(HEAD_A, "PASS", body=EVIDENCED))
    run.now[0] = started + 301
    run.poll(3)

    [wake] = wakes(run)
    assert (wake["qa"]["result"], wake["qa"]["passed"], wake["qa"]["total"]) == ("PASS", 2, 3)


TODAY = {
    "approver": "maxharris1",
    "clears_with": f"<!-- orch:v1 kind=ok head={HEAD_A} --> from maxharris1",
    "head": HEAD_A,
    "held_paths": ["src/app.tsx"],
    "label": "factory:hold",
    "link": "https://github.com/maxharris1/factory/pull/812",
    "outcome": "awaiting-ok",
    "post_to": "https://github.com/maxharris1/factory/pull/812",
    "pr": "https://github.com/maxharris1/factory/pull/812",
    "pr_number": "812",
    "project_bot": "grok-bot",
    "reasons": ["paths"],
}


def test_with_qa_off_the_wake_detail_and_its_poll_match_today(tmp_path: Path) -> None:
    run = held(tmp_path, None)
    approve(run)

    assert polls_until_wake(run) == 1
    assert wakes(run) == [TODAY]
    run.poll(4)
    assert len(wakes(run)) == 1


def test_a_running_run_holds_the_wake_until_it_reports(tmp_path: Path) -> None:
    run = held(tmp_path, qa_config())
    approve(run)
    assert run.queue.claim("qa") is not None
    run.poll(5)
    assert run.rows("SELECT state FROM qa_runs") == [("running",)]
    assert wakes(run) == []
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]

    run.post("q1", qa_report(HEAD_A, "FAIL", body=TABLE))
    run.poll(5)

    [wake] = wakes(run)
    assert wake["qa"]["result"] == "FAIL"
    assert {key: value for key, value in wake.items() if key != "qa"} == TODAY


def test_a_run_past_its_timeout_wakes_once_saying_qa_did_not_finish(tmp_path: Path) -> None:
    run = held(tmp_path, replace(qa_config(), timeout_minutes=5))
    approve(run)
    run.poll(5)
    assert wakes(run) == []

    run.now[0] += 5 * 60
    run.poll()
    run.post("q1", qa_report(HEAD_A, "PASS", body=TABLE))
    run.poll(5)

    [wake] = wakes(run)
    assert wake["qa"] == {
        "result": None,
        "reason": "timeout",
        "summary": "QA did not finish (timeout).",
    }


def test_a_cancelled_run_wakes_at_once_saying_qa_did_not_finish(tmp_path: Path) -> None:
    run = held(tmp_path, qa_config())
    approve(run)
    run.poll()
    [(job_id,)] = run.rows("SELECT id FROM jobs WHERE action = 'qa'")
    with run.queue.connect() as connection:
        cancel_queued(connection, job_id, "test", run.now[0])
        connection.commit()
    run.poll(3)

    [wake] = wakes(run)
    assert wake["qa"]["reason"] == "job-cancelled"
    assert wake["qa"]["summary"].startswith("QA did not finish (job-cancelled).")


def test_no_run_needed_wakes_at_once_and_says_why(tmp_path: Path) -> None:
    def diff(repo, base, since, head):
        return HeadDiff("p1", (("docs/readme.md", 3),))

    run = held(tmp_path, qa_config(paths=("web/**",)), qa_diff=diff)
    approve(run, body="")

    assert polls_until_wake(run) == 1
    assert wakes(run)[0]["qa"] == {
        "result": None,
        "reason": "qa-not-required",
        "summary": "No QA run: qa-not-required.",
    }


def _shootout_running(run: Harness) -> None:
    run.queue.claim("qa")
    run.queue.claim("qa")


def _shootout_reported(run: Harness) -> None:
    run.post("s1", qa_report(HEAD_A, "FAIL", arm="shootout", runner="cursor-cloud", body=TABLE))


def _shootout_cancelled(run: Harness) -> None:
    [(job_id,)] = run.rows("SELECT job_id FROM qa_runs WHERE arm = 'shootout'")
    with run.queue.connect() as connection:
        cancel_queued(connection, job_id, "test", run.now[0])
        connection.commit()


@pytest.mark.parametrize(
    "shootout",
    [None, _shootout_running, _shootout_reported, _shootout_cancelled],
    ids=["queued", "running", "reported", "cancelled"],
)
@pytest.mark.parametrize("primary_reports", [True, False], ids=["primary-pass", "primary-open"])
def test_a_shootout_run_changes_neither_the_wake_timing_nor_its_detail(
    tmp_path: Path, shootout, primary_reports: bool
) -> None:
    def drive(path: Path, with_shootout: bool) -> tuple[int | None, list[dict]]:
        path.mkdir()
        run = held(path, qa_config(shootout=with_shootout))
        run.post("r1", ready(HEAD_A, body=scenarios("qa-1", "qa-2", "qa-3")), head=HEAD_A)
        run.poll()
        if with_shootout and shootout is not None:
            shootout(run)
        if primary_reports:
            run.post("q1", qa_report(HEAD_A, "PASS", body=TABLE))
        run.poll()
        run.finish("codex", "v1")
        run.post("v1", verdict(HEAD_A, "APPROVE"))
        try:
            count = polls_until_wake(run)
        except AssertionError:
            count = None
        return count, wakes(run)

    without = drive(tmp_path / "without", False)
    assert without == drive(tmp_path / "with", True)
    assert without[0] == (1 if primary_reports else None)


def _rerun_qa(note: str = "Re-run live QA.") -> str:
    return f"<!-- orch:v1 kind=retry from=approver role=approver -->\n\n**Re-run QA**\n{note}\n"


def _rejected_wakes(run: Harness, comment_id: str) -> list[dict]:
    return [
        json.loads(detail)
        for (detail,) in run.rows(
            "SELECT detail FROM jobs WHERE action = 'rejected' AND source_comment_id = ? ORDER BY rowid",
            comment_id,
        )
    ]


def test_qa_no_scenarios_wakes_at_once_and_says_why(tmp_path: Path) -> None:
    def diff(repo, base, since, head):
        return HeadDiff("p1", (("src/app.tsx", 12),))

    run = held(tmp_path, qa_config(paths=("src/**",)), qa_diff=diff)
    approve(run, body="")

    assert polls_until_wake(run) == 1
    assert wakes(run)[0]["qa"] == {
        "result": None,
        "reason": "qa-no-scenarios",
        "summary": "No QA run: qa-no-scenarios.",
    }


def test_rerun_qa_without_live_scenarios_is_rejected_and_preserves_reported_row(
    tmp_path: Path,
) -> None:
    def diff(repo, base, since, head):
        return HeadDiff("p1", (("src/app.tsx", 12),))

    run = held(tmp_path, qa_config(paths=("src/**",)), qa_diff=diff)
    approve(run, body="")
    run.poll(3)
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]

    run.post("rr-1", _rerun_qa("Try QA again."))
    run.poll()

    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'rr-1'") == [
        ("rejected-qa-no-scenarios",)
    ]
    assert run.rows("SELECT scope, state, result, reason FROM qa_runs WHERE head = ?", HEAD_A) == [
        ("none", "reported", None, "qa-no-scenarios")
    ]
    assert run.qa_jobs() == []
    [wake] = _rejected_wakes(run, "rr-1")
    assert wake["outcome"] == "rejected-qa-no-scenarios"
    assert wake["note"] == RETRY_REJECTION_NOTES["rejected-qa-no-scenarios"]

    run.post("rr-2", _rerun_qa("Try QA again."))
    run.poll()

    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'rr-2'") == [
        ("rejected-qa-no-scenarios",)
    ]
    assert run.rows("SELECT scope, state, result, reason FROM qa_runs WHERE head = ?", HEAD_A) == [
        ("none", "reported", None, "qa-no-scenarios")
    ]
    assert run.qa_jobs() == []


def _seed_historical_empty_smoke(run: Harness, *, result: str = "BLOCKED") -> None:
    with run.queue.connect() as connection:
        connection.execute("DELETE FROM qa_runs WHERE head = ?", (HEAD_A,))
        connection.execute(
            """
            INSERT INTO jobs (
                id, dedupe_key, repo, ticket_id, action, recipient, source_comment_id,
                timeout_seconds, generation, attempt, head, detail, state, created_at,
                last_activity_at, finished_at
            ) VALUES (?, ?, ?, ?, 'qa', 'qa', 'r1', 600, 1, 1, ?, ?, 'done', ?, ?, ?)
            """,
            (
                "hist-smoke-job",
                f"qa:maxharris1/factory#763:smoke:{HEAD_A}:claude-cloud:primary",
                "maxharris1/factory",
                "763",
                HEAD_A,
                json.dumps(
                    {
                        "action": "qa",
                        "head": HEAD_A,
                        "scope": "smoke",
                        "runner": "claude-cloud",
                        "arm": "primary",
                        "scenarios": [],
                        "live": [],
                        "regression": [],
                        "new": [],
                        "run_id": "hist-smoke-run",
                        "pr_number": "812",
                    }
                ),
                run.now[0],
                run.now[0],
                run.now[0],
            ),
        )
        connection.execute(
            """
            INSERT INTO qa_runs (
                run_id, repo, ticket_id, head, patch_id, round, attempt, scope, runner, arm,
                job_id, state, result, reason, started_at, finished_at
            ) VALUES (?, ?, ?, ?, 'p1', 1, 1, 'smoke', 'claude-cloud', 'primary',
                      'hist-smoke-job', 'reported', ?, NULL, ?, ?)
            """,
            ("hist-smoke-run", "maxharris1/factory", "763", HEAD_A, result, run.now[0], run.now[0]),
        )
        connection.commit()


def test_rerun_qa_with_historical_empty_smoke_row_is_rejected(tmp_path: Path) -> None:
    def diff(repo, base, since, head):
        return HeadDiff("p1", (("src/app.tsx", 12),))

    run = held(tmp_path, qa_config(paths=("src/**",)), qa_diff=diff)
    approve(run, body="")
    run.poll(3)
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]

    _seed_historical_empty_smoke(run, result="BLOCKED")

    run.post("rr-1", _rerun_qa("Retry historical smoke."))
    run.poll()

    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'rr-1'") == [
        ("rejected-qa-no-scenarios",)
    ]
    assert run.rows("SELECT scope, state, result, reason FROM qa_runs WHERE head = ?", HEAD_A) == [
        ("smoke", "reported", "BLOCKED", None)
    ]
    assert run.rows("SELECT id FROM jobs WHERE action = 'qa'") == [("hist-smoke-job",)]


def test_rerun_qa_at_head_that_dropped_scenarios_does_not_replay_prior_head(tmp_path: Path) -> None:
    diffs = {
        (None, HEAD_A): HeadDiff("p1", (("src/app.tsx", 12),)),
        (HEAD_A, HEAD_B): HeadDiff("p2", (("src/app.tsx", 8),)),
    }
    run = held(tmp_path, qa_config(paths=("src/**",)), qa_diff=lambda _r, _b, s, h: diffs[(s, h)])

    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.post("q1", qa_report(HEAD_A, "PASS", body=TABLE))
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "REVISE"))
    run.poll()
    run.finish("claude", "r2")

    run.post("r2", ready(HEAD_B, "2/3", body=""), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE", "2/3"))
    run.poll(3)

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]
    assert run.rows("SELECT scope, state, result, reason FROM qa_runs WHERE head = ?", HEAD_B) == [
        ("none", "reported", None, "qa-no-scenarios")
    ]
    qa_jobs_before = run.qa_jobs()

    run.post("rr-1", _rerun_qa("Re-run after scenarios were dropped."))
    run.poll()

    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'rr-1'") == [
        ("rejected-qa-no-scenarios",)
    ]
    assert run.rows("SELECT scope, state, result, reason FROM qa_runs WHERE head = ?", HEAD_B) == [
        ("none", "reported", None, "qa-no-scenarios")
    ]
    assert run.qa_jobs() == qa_jobs_before


def test_rerun_qa_recovers_after_live_scenarios_are_added(tmp_path: Path) -> None:
    def diff(repo, base, since, head):
        return HeadDiff("p1", (("src/app.tsx", 12),))

    run = held(tmp_path, qa_config(paths=("src/**",)), qa_diff=diff)
    approve(run, body="")
    run.poll(3)

    run.post("rr-1", _rerun_qa("Before scenarios exist."))
    run.poll()
    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'rr-1'") == [
        ("rejected-qa-no-scenarios",)
    ]

    run.thread.base = replace(run.thread.base, brief_comment=QA_BRIEF, issue_body=ISSUE)
    run.post("rr-2", _rerun_qa("Scenarios added."))
    run.poll()

    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'rr-2'") == [
        ("queued-rerun-qa",)
    ]
    assert run.rows("SELECT scope, state, result, reason FROM qa_runs WHERE head = ? ORDER BY rowid", HEAD_A) == [
        ("none", "cancelled", None, "rerun-qa"),
        ("full", "queued", None, None),
    ]
    assert [(job["scope"], job["scenarios"], job["head"]) for job in run.qa_jobs()] == [
        ("full", ["qa-1", "qa-2"], HEAD_A)
    ]


def test_rerun_qa_after_skipped_head_retains_patch_id_and_carries_pass_on_rebase(
    tmp_path: Path,
) -> None:
    def diff(repo, base, since, head):
        return HeadDiff("p1", (("src/app.tsx", 12),))

    run = held(tmp_path, replace(qa_config(paths=("src/**",)), gate="block"), qa_diff=diff)
    run.actions.patch_ids.update({HEAD_A: "1" * 40, HEAD_B: "1" * 40})
    approve(run, body="")
    run.poll(3)

    run.thread.base = replace(run.thread.base, brief_comment=QA_BRIEF, issue_body=ISSUE)
    run.post("rr-1", _rerun_qa("Scenarios added."))
    run.poll()
    run.finish("qa", "q1")
    run.post("q1", qa_report(HEAD_A, "PASS", body="| qa-1 | Verified | ok |\n| qa-2 | Verified | ok |\n"))
    run.poll(2)

    run.thread.head = HEAD_B
    run.poll(2)

    head_a_rows = run.rows(
        "SELECT run_id, scope, state, result, reason, patch_id, round "
        "FROM qa_runs WHERE head = ? ORDER BY rowid",
        HEAD_A,
    )
    assert [row[1:] for row in head_a_rows] == [
        ("none", "cancelled", None, "rerun-qa", "p1", 1),
        ("full", "reported", "PASS", None, "p1", 1),
    ]
    rerun_run_id = head_a_rows[1][0]

    assert run.rows(
        "SELECT scope, state, result, reason, patch_id FROM qa_runs WHERE head = ? ORDER BY rowid",
        HEAD_B,
    ) == [("none", "reported", "PASS", f"carried:{rerun_run_id}", "p1")]
    assert [job["head"] for job in run.qa_jobs()] == [HEAD_A]


def test_rerun_qa_after_historical_empty_smoke_retains_patch_id_and_carries_pass_on_rebase(
    tmp_path: Path,
) -> None:
    def diff(repo, base, since, head):
        return HeadDiff("p1", (("src/app.tsx", 12),))

    run = held(tmp_path, replace(qa_config(paths=("src/**",)), gate="block"), qa_diff=diff)
    run.actions.patch_ids.update({HEAD_A: "1" * 40, HEAD_B: "1" * 40})
    approve(run, body="")
    run.poll(3)

    _seed_historical_empty_smoke(run, result="PASS")

    run.thread.base = replace(run.thread.base, brief_comment=QA_BRIEF, issue_body=ISSUE)
    run.post("rr-1", _rerun_qa("Recover historical empty smoke."))
    run.poll()
    run.finish("qa", "q1")
    run.post("q1", qa_report(HEAD_A, "PASS", body="| qa-1 | Verified | ok |\n| qa-2 | Verified | ok |\n"))
    run.poll(2)

    run.thread.head = HEAD_B
    run.poll(2)

    head_a_rows = run.rows(
        "SELECT run_id, scope, state, result, reason, patch_id, round "
        "FROM qa_runs WHERE head = ? ORDER BY rowid",
        HEAD_A,
    )
    assert [row[1:] for row in head_a_rows] == [
        ("smoke", "cancelled", "PASS", "rerun-qa", "p1", 1),
        ("full", "reported", "PASS", None, "p1", 1),
    ]
    rerun_run_id = head_a_rows[1][0]

    assert run.rows(
        "SELECT scope, state, result, reason, patch_id FROM qa_runs WHERE head = ? ORDER BY rowid",
        HEAD_B,
    ) == [("none", "reported", "PASS", f"carried:{rerun_run_id}", "p1")]
    assert [job["head"] for job in run.qa_jobs()] == [HEAD_A, HEAD_A]


def test_rerun_qa_on_carried_head_keeps_current_head_patch_id_and_round(tmp_path: Path) -> None:
    diffs = {
        (None, HEAD_A): HeadDiff("p1", (("src/app.tsx", 12),)),
        (HEAD_A, HEAD_B): HeadDiff("p2", (("docs/readme.md", 4),)),
        (HEAD_B, HEAD_C): HeadDiff("p2", (("src/app.tsx", 12),)),
    }
    run = held(
        tmp_path,
        replace(qa_config(paths=("src/**",)), gate="block"),
        qa_diff=lambda _r, _b, s, h: diffs[(s, h)],
    )
    run.actions.patch_ids.update({HEAD_A: "1" * 40, HEAD_B: "2" * 40, HEAD_C: "2" * 40})

    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("qa", "q1")
    run.post("q1", qa_report(HEAD_A, "PASS", body="| qa-1 | Verified | ok |\n"))
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "REVISE"))
    run.poll()
    run.finish("claude", "r2")

    run.post("r2", ready(HEAD_B, "2/3", body=scenarios("qa-1")), head=HEAD_B)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_B, "APPROVE", "2/3"))
    run.poll(3)

    run.post("rr-1", _rerun_qa("Re-run QA on carried head."))
    run.poll()
    run.finish("qa", "q2")
    run.post("q2", qa_report(HEAD_B, "PASS", body="| qa-1 | Verified | ok |\n"))
    run.poll(2)

    run.thread.head = HEAD_C
    run.poll(2)

    head_b_rows = run.rows(
        "SELECT run_id, scope, state, result, reason, patch_id, round "
        "FROM qa_runs WHERE head = ? ORDER BY rowid",
        HEAD_B,
    )
    assert head_b_rows[0][1:4] == ("none", "cancelled", "PASS")
    assert head_b_rows[0][4].startswith("rerun-qa:carried:")
    assert head_b_rows[0][5:] == ("p2", 2)
    assert head_b_rows[1][1:] == ("full", "reported", "PASS", None, "p2", 2)
    rerun_run_id = head_b_rows[1][0]

    assert run.rows(
        "SELECT scope, state, result, reason, patch_id FROM qa_runs WHERE head = ? ORDER BY rowid",
        HEAD_C,
    ) == [("none", "reported", "PASS", f"carried:{rerun_run_id}", "p2")]
    assert [job["head"] for job in run.qa_jobs()] == [HEAD_A, HEAD_B]
