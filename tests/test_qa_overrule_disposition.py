from __future__ import annotations

import dataclasses
import json
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from lib.dispatch.caps.resume import _ParsedTargets, _explicit_overrule_targets
from lib.dispatch.qa import (
    Drifted,
    EnsureQa,
    EnvFailed,
    Failed,
    FixFromQa,
    HonorOverrule,
    MaintainSkill,
    Missing,
    Proceed,
    RetryQa,
    ReviewFix,
    decide_gate,
    report_revision,
)
from lib.dispatch.types import CIResult
from lib.dispatcher import Dispatcher
from lib.factory_md import HoldConfig
from lib.orch_yml import Approvals
from lib.queue import SQLiteJobQueue
from tests.qa_support import APPROVALS, REPO, TICKET, TRUSTED, Harness, qa_report, ready, scenarios, verdict
from tests.test_dispatcher import FakeGrokDelivery
from tests.test_qa_gate_table import blocking
from tests.test_t3_convergence import _qa_round as ticket_qa_round

HEAD_2 = "2" * 40
HEAD_3 = "3" * 40
OVERRULE_GO = (
    "<!-- orch:v1 kind=go from=grok-bot role=orchestrator risk=high state=building -->\n"
    "Overrule the finding: qa-1 (https://github.com/maxharris1/factory/pull/812#issuecomment-q2).\n"
)


def _converging_qa(tmp_path: Path) -> Harness:
    run = Harness(tmp_path, blocking())
    run.thread.base = dataclasses.replace(
        run.thread.base,
        factory=dataclasses.replace(run.thread.base.factory, stop_on="convergence"),
    )
    return run


def _qa_fail_body(
    failed: Sequence[str],
    *,
    report_url: str = "https://example.test/run/1",
    all_scenarios: Sequence[str] = ("qa-1", "qa-2"),
) -> str:
    rows = "".join(
        f"| {qa_id} | ac-1 | {'Failed' if qa_id in failed else 'Verified'} | {report_url} |\n"
        for qa_id in all_scenarios
    )
    return f"- [blocking] f-1 saved draft disappears\nEvidence: {report_url}\n" + rows


def _qa_round(
    run: Harness,
    number: int,
    failed: Sequence[str],
    cap: int = 3,
    *,
    all_scenarios: Sequence[str] = ("qa-1", "qa-2"),
) -> None:
    head = str(number) * 40
    if number > 1:
        run.finish("claude", f"r{number}")
    run.post(f"r{number}", ready(head, f"{number}/{cap}", body=scenarios(*all_scenarios)), head=head)
    run.poll()
    run.finish("codex", f"v{number}")
    run.post(f"v{number}", verdict(head, "APPROVE", f"{number}/{cap}"))
    run.post(
        f"q{number}",
        qa_report(head, "FAIL", body=_qa_fail_body(failed, all_scenarios=all_scenarios), cause="product"),
    )
    run.poll(3)


def _parked_qa_repeat(
    tmp_path: Path,
    *,
    round1_failed: Sequence[str] = ("qa-1",),
    round2_failed: Sequence[str] = ("qa-1",),
) -> Harness:
    run = _converging_qa(tmp_path)
    _qa_round(run, 1, round1_failed)
    _qa_round(run, 2, round2_failed)
    assert run.rows("SELECT workflow_state, paused_head, paused_question_id FROM ticket_state") == [
        ("waiting-max", HEAD_2, "v2")
    ]
    return run


def test_overrule_records_a_head_report_scenario_disposition(tmp_path: Path) -> None:
    run = _parked_qa_repeat(tmp_path)
    qa_runs_before = run.rows("SELECT * FROM qa_runs ORDER BY rowid")
    report_before = next(comment for comment in run.thread.comments if comment.id == "q2")

    overrule_time = run.now[0]
    [(primary_run_id,)] = run.rows("SELECT run_id FROM qa_runs WHERE comment_id = 'q2'")
    run.post("go-overrule", OVERRULE_GO)
    run.poll()

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
    assert run.rows(
        "SELECT repo, ticket_id, head, qa_run_id, report_id, report_revision, scenario_id,"
        " verdict_id, comment_id, author, overruled_at"
        " FROM qa_overrules"
    ) == [
        (
            REPO.lower(),
            TICKET,
            HEAD_2,
            primary_run_id,
            "q2",
            report_revision(report_before),
            "qa-1",
            "v2",
            "go-overrule",
            "maxharris1",
            overrule_time,
        )
    ]
    assert run.rows("SELECT * FROM qa_waivers") == []

    qa_runs_after = run.rows("SELECT * FROM qa_runs ORDER BY rowid")
    report_after = next(comment for comment in run.thread.comments if comment.id == "q2")
    assert qa_runs_after == qa_runs_before
    assert report_after == report_before

    ticket = run.thread.snapshot()
    assert run.dispatcher.qa.status(ticket, HEAD_2) == Failed("q2")
    assert run.rows(
        """
        SELECT o.report_id, o.scenario_id, o.comment_id, q.run_id, q.state, q.result, d.question_id
        FROM qa_overrules AS o
        JOIN qa_runs AS q
          ON q.run_id = o.qa_run_id
         AND q.repo = o.repo AND q.ticket_id = o.ticket_id
         AND q.head = o.head AND q.comment_id = o.report_id
        JOIN decisions AS d
          ON d.repo = o.repo AND d.ticket_id = o.ticket_id
         AND d.question_id = o.verdict_id AND d.answer_id = o.comment_id
        """
    ) == [("q2", "qa-1", "go-overrule", primary_run_id, "reported", "FAIL", "v2")]

    run.poll()
    assert run.rows("SELECT count(*) FROM qa_overrules") == [(1,)]


def _seed_later_qa_report(
    run: Harness,
    *,
    head: str,
    report_id: str,
    run_id: str,
    round_number: int,
    failed: Sequence[str] = ("qa-1",),
    result: str = "FAIL",
    cause: str | None = "product",
    job_id: str | None = None,
) -> None:
    later_body = _qa_fail_body(failed, report_url="https://example.test/run/2") if result == "FAIL" else ""
    run.post(report_id, qa_report(head, result, runner="cursor-cloud", body=later_body, cause=cause))
    with run.queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO qa_runs (
                run_id, repo, ticket_id, head, round, scope, runner, arm,
                state, result, cause, comment_id, started_at, finished_at, job_id
            ) VALUES (
                ?, ?, ?, ?, ?, 'full', 'cursor-cloud', 'primary',
                'reported', ?, ?, ?, 1100.0, 1110.0, ?
            )
            """,
            (run_id, REPO.lower(), TICKET, head, round_number, result, cause, report_id, job_id or f"job-{run_id}"),
        )
        connection.commit()


def _parked_qa_stalled(
    tmp_path: Path,
    *,
    rounds: Sequence[Sequence[str]] = (("qa-1",), ("qa-2",), ("qa-1",)),
    all_scenarios: Sequence[str] = ("qa-1", "qa-2"),
) -> Harness:
    run = _converging_qa(tmp_path)
    for number, failed in enumerate(rounds, start=1):
        _qa_round(run, number, failed, all_scenarios=all_scenarios)
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("capped", 3)]
    assert run.rows("SELECT outcome, stop FROM review_events WHERE comment_id = 'v3'") == [
        ("capped-review", "stalled")
    ]
    return run


def test_a_later_report_at_the_same_head_is_judged_on_its_own(tmp_path: Path) -> None:
    run = _parked_qa_repeat(tmp_path)
    run.post("go-overrule", OVERRULE_GO)
    run.poll()

    _seed_later_qa_report(run, head=HEAD_2, report_id="q2-later", run_id="qa-later", round_number=2)

    ticket = run.thread.snapshot()
    assert run.dispatcher.qa.status(ticket, HEAD_2) == Failed("q2-later")
    assert run.dispatcher.qa.gate(ticket, "APPROVE", HEAD_2) == FixFromQa("q2-later")
    assert run.rows(
        "SELECT head, report_id, scenario_id FROM qa_overrules WHERE repo = ? AND ticket_id = ?",
        REPO.lower(),
        TICKET,
    ) == [(HEAD_2, "q2", "qa-1")]
    assert run.rows(
        "SELECT comment_id, state, result FROM qa_runs WHERE head = ? ORDER BY rowid",
        HEAD_2,
    ) == [("q2", "reported", "FAIL"), ("q2-later", "reported", "FAIL")]


def test_overrule_binds_to_originating_report_when_later_report_exists(tmp_path: Path) -> None:
    run = _parked_qa_repeat(tmp_path)
    _seed_later_qa_report(run, head=HEAD_2, report_id="q2-later", run_id="qa-later", round_number=2)

    run.post("go-overrule", OVERRULE_GO)
    run.poll()

    assert run.rows("SELECT verdict_id, report_id, scenario_id FROM qa_overrules") == [
        ("v2", "q2", "qa-1")
    ]
    ticket = run.thread.snapshot()
    assert run.dispatcher.qa.status(ticket, HEAD_2) == Failed("q2-later")
    assert run.dispatcher.qa.gate(ticket, "APPROVE", HEAD_2) == FixFromQa("q2-later")


def test_overrule_records_disposition_for_stalled_qa_stop(tmp_path: Path) -> None:
    run = _parked_qa_stalled(tmp_path)
    qa_runs_before = run.rows("SELECT * FROM qa_runs ORDER BY rowid")

    run.post("go-overrule", OVERRULE_GO.replace("q2", "q3"))
    run.now[0] += 3600
    run.poll()

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
    assert run.rows("SELECT outcome FROM review_events WHERE comment_id = 'go-overrule'") == [
        ("overruled-finding",)
    ]
    assert run.rows("SELECT head, report_id, scenario_id, verdict_id FROM qa_overrules") == [
        (HEAD_3, "q3", "qa-1", "v3")
    ]
    assert run.rows("SELECT * FROM qa_runs ORDER BY rowid") == qa_runs_before
    assert run.rows("SELECT * FROM qa_waivers") == []


def test_overrule_records_disposition_for_capped_qa_stop(tmp_path: Path) -> None:
    run = Harness(tmp_path, blocking())
    for number, failed in enumerate((["qa-1"], ["qa-2"], ["qa-1"]), start=1):
        _qa_round(run, number, failed)
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("capped", 3)]
    assert run.rows("SELECT outcome, stop FROM review_events WHERE comment_id = 'v3'") == [
        ("capped-review", None)
    ]
    _seed_later_qa_report(run, head=HEAD_3, report_id="q3-later", run_id="qa-later-3", round_number=3)

    run.post(
        "go-overrule",
        "<!-- orch:v1 kind=go from=grok-bot role=orchestrator risk=high state=building -->\n"
        "Overrule the finding: accept this behavior.\n",
    )
    run.now[0] += 3600
    run.poll()

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
    assert run.rows("SELECT head, report_id, scenario_id, verdict_id FROM qa_overrules") == [
        (HEAD_3, "q3", "qa-1", "v3")
    ]
    ticket = run.thread.snapshot()
    assert run.dispatcher.qa.gate(ticket, "APPROVE", HEAD_3) == FixFromQa("q3-later")


def _capped_qa_stop(
    root: Path,
    failed: Sequence[str],
    *,
    review_blocking: str = "",
    before_verdict: Callable[[Harness], None] | None = None,
) -> Harness:
    run = Harness(root, blocking())
    run.thread.base = dataclasses.replace(
        run.thread.base,
        factory=dataclasses.replace(run.thread.base.factory, rounds_high=1),
    )
    if before_verdict is not None:
        head = "1" * 40
        run.post("r1", ready(head, "1/1", body=scenarios("qa-1", "qa-2")), head=head)
        run.poll()
        run.post("q1", qa_report(head, "FAIL", body=_qa_fail_body(failed), cause="product"))
        run.poll(2)
        before_verdict(run)
        run.finish("codex", "v1")
        run.post("v1", verdict(head, "APPROVE", "1/1"))
        run.poll(3)
    elif not review_blocking:
        _qa_round(run, 1, failed, cap=1)
    else:
        head = "1" * 40
        run.post("r1", ready(head, "1/1", body=scenarios("qa-1", "qa-2")), head=head)
        run.poll()
        run.finish("codex", "v1")
        run.post("v1", verdict(head, "REVISE", "1/1") + review_blocking)
        run.post("q1", qa_report(head, "FAIL", body=_qa_fail_body(failed), cause="product"))
        run.poll(3)
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("capped",)]
    return run


def test_capped_and_stalled_qa_overrule_scopes_scenario_and_rejects_head_move(tmp_path: Path) -> None:
    named = _capped_qa_stop(tmp_path / "named", ["qa-1", "qa-2"])
    named.post("go-qa1", OVERRULE_GO.replace("q2", "q1"))
    named.now[0] += 3600
    named.poll()
    assert named.rows("SELECT head, report_id, scenario_id FROM qa_overrules") == [
        ("1" * 40, "q1", "qa-1")
    ]

    unnamed = _capped_qa_stop(tmp_path / "unnamed", ["qa-1", "qa-2"])
    unnamed.post(
        "go-unnamed",
        "<!-- orch:v1 kind=go from=grok-bot role=orchestrator risk=high state=building -->\n"
        "Overrule the finding: accept this.\n",
    )
    unnamed.now[0] += 3600
    unnamed.poll()
    assert unnamed.rows("SELECT * FROM qa_overrules") == []

    moved = _parked_qa_stalled(tmp_path / "moved")
    moved.post("go-moved", OVERRULE_GO.replace("q2", "q3"), head="4" * 40)
    moved.now[0] += 3600
    moved.poll()

    assert moved.rows("SELECT * FROM qa_overrules") == []


@pytest.mark.parametrize(
    "body",
    [
        "/go\nOverrule the finding: qa-1 only. Keep qa-2 blocking.",
        (
            "<!-- orch:v1 kind=go from=approver role=approver state=building -->\n\n"
            "**Option**\nOverrule the finding\n\n"
            "**Max's words** (Max 2026-12-15 8:00 PM ET)\n"
            "> qa-1 only. Keep qa-2 blocking.\n"
        ),
        (
            "<!-- orch:v1 kind=go from=approver role=approver state=building -->\n\n"
            "**Max's words** (Max 2026-12-15 8:00 PM ET)\n"
            "> Overrule the finding: qa-1 only. Keep qa-2 blocking.\n"
        ),
        (
            "<!-- orch:v1 kind=go from=approver role=approver state=building -->\n\n"
            "**Option**\nOverrule the finding\n\n"
            "**Max's words** (Max 2026-12-15 8:00 PM ET)\n"
            "> Target: qa-1\n"
            "> Keep qa-2 blocking.\n"
        ),
    ],
)
def test_overrule_parses_explicit_target_separately_from_explanation(tmp_path: Path, body: str) -> None:
    run = _capped_qa_stop(tmp_path / "capped", ["qa-1", "qa-2"])
    run.post("go-qa1", body)
    run.now[0] += 3600
    run.poll()
    assert run.rows("SELECT head, report_id, scenario_id FROM qa_overrules") == [
        ("1" * 40, "q1", "qa-1")
    ]

    stalled = _parked_qa_stalled(
        tmp_path / "stalled",
        rounds=(("qa-3",), ("qa-4",), ("qa-1", "qa-2")),
        all_scenarios=("qa-1", "qa-2", "qa-3", "qa-4"),
    )
    stalled.post("go-qa1", body)
    stalled.now[0] += 3600
    stalled.poll()
    assert stalled.rows("SELECT head, report_id, scenario_id FROM qa_overrules") == [
        (HEAD_3, "q3", "qa-1")
    ]


def test_overrule_explanation_ids_do_not_select_untargeted_scenarios(tmp_path: Path) -> None:
    prose_only = _capped_qa_stop(tmp_path / "prose-only", ["qa-1", "qa-2"])
    prose_only.post("go-prose", "/go\nOverrule the finding: accept this, keep qa-2 blocking.")
    prose_only.now[0] += 3600
    prose_only.poll()
    assert prose_only.rows("SELECT * FROM qa_overrules") == []

    subject_clause = _capped_qa_stop(tmp_path / "subject-clause", ["qa-1", "qa-2"])
    subject_clause.post("go-clause", "/go\nOverrule the finding: qa-2 stays blocking.")
    subject_clause.now[0] += 3600
    subject_clause.poll()
    assert subject_clause.rows("SELECT * FROM qa_overrules") == []

    other_target = _capped_qa_stop(tmp_path / "other-target", ["qa-1"])
    other_target.post("go-other", "/go\nOverrule the finding: qa-2 only. Keep qa-1 blocking.")
    other_target.now[0] += 3600
    other_target.poll()
    assert other_target.rows("SELECT * FROM qa_overrules") == []

    repeat_other = _parked_qa_repeat(tmp_path / "repeat-other", round1_failed=("qa-1",), round2_failed=("qa-1",))
    repeat_other.post("go-repeat-other", "/go\nOverrule the finding: f-1 only. Keep qa-1 blocking.")
    repeat_other.poll()
    assert repeat_other.rows("SELECT * FROM qa_overrules") == []

    both_targeted = _capped_qa_stop(tmp_path / "both-targeted", ["qa-1", "qa-2"])
    both_targeted.post("go-both", "/go\nOverrule the finding: qa-1 and qa-2. Both are acceptable.")
    both_targeted.now[0] += 3600
    both_targeted.poll()
    assert both_targeted.rows("SELECT head, report_id, scenario_id FROM qa_overrules ORDER BY scenario_id") == [
        ("1" * 40, "q1", "qa-1"),
        ("1" * 40, "q1", "qa-2"),
    ]


def test_overrule_preserves_reason_clauses_and_blocks_unparsed_targets(tmp_path: Path) -> None:
    other_reason = _capped_qa_stop(tmp_path / "other-reason", ["qa-1"])
    other_reason.post("go-other-reason", "/go\nOverrule the finding: qa-2 only because this is expected.")
    other_reason.now[0] += 3600
    other_reason.poll()
    assert other_reason.rows("SELECT workflow_state FROM ticket_state") == [("capped",)]
    assert other_reason.rows("SELECT * FROM qa_overrules") == []

    named_reason = _capped_qa_stop(tmp_path / "named-reason", ["qa-1", "qa-2"])
    named_reason.post("go-named-reason", "/go\nOverrule the finding: qa-1 because this is expected.")
    named_reason.now[0] += 3600
    named_reason.poll()
    assert named_reason.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
    assert named_reason.rows("SELECT head, report_id, scenario_id FROM qa_overrules") == [
        ("1" * 40, "q1", "qa-1")
    ]

    unparsed_sole = _capped_qa_stop(tmp_path / "unparsed-sole", ["qa-1"])
    unparsed_sole.post("go-unparsed", "/go\nOverrule the finding: qa-2 stays blocking.")
    unparsed_sole.now[0] += 3600
    unparsed_sole.poll()
    assert unparsed_sole.rows("SELECT workflow_state FROM ticket_state") == [("capped",)]
    assert unparsed_sole.rows("SELECT * FROM qa_overrules") == []

    keep_blocking_sole = _capped_qa_stop(tmp_path / "keep-blocking-sole", ["qa-1"])
    keep_blocking_sole.post("go-keep", "/go\nOverrule the finding: accept this, keep qa-1 blocking.")
    keep_blocking_sole.now[0] += 3600
    keep_blocking_sole.poll()
    assert keep_blocking_sole.rows("SELECT workflow_state FROM ticket_state") == [("capped",)]
    assert keep_blocking_sole.rows("SELECT * FROM qa_overrules") == []

    repeat_other_reason = _parked_qa_repeat(tmp_path / "repeat-other-reason")
    repeat_other_reason.post(
        "go-repeat-other-reason", "/go\nOverrule the finding: qa-2 only because this is expected."
    )
    repeat_other_reason.poll()
    assert repeat_other_reason.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]
    assert repeat_other_reason.rows("SELECT * FROM qa_overrules") == []


def test_edited_qa_report_has_distinct_identity_and_does_not_inherit_stop(tmp_path: Path) -> None:
    control = _capped_qa_stop(tmp_path / "control", ["qa-1"])
    control.post("go-control", "/go\nOverrule the finding: qa-1.")
    control.now[0] += 3600
    control.poll()
    assert control.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
    control_rows = control.rows(
        "SELECT verdict_id, report_id, scenario_id, report_revision FROM qa_overrules"
    )
    assert len(control_rows) == 1
    assert control_rows[0][:3] == ("v1", "q1", "qa-1")

    edited = _capped_qa_stop(tmp_path / "edited", ["qa-1"])
    edited.thread.comments = [
        dataclasses.replace(
            c,
            edited_at=edited.now[0] + 1,
            body=c.body.replace("saved draft disappears", "different failure").replace("run/1", "run/changed"),
        )
        if c.id == "q1"
        else c
        for c in edited.thread.comments
    ]
    edited.post("go-edited", "/go\nOverrule the finding: qa-1.")
    edited.now[0] += 3600
    edited.poll()
    assert edited.rows("SELECT workflow_state FROM ticket_state") == [("capped",)]
    assert edited.rows("SELECT * FROM qa_overrules") == []

    edited_repeat = _parked_qa_repeat(tmp_path / "edited-repeat")
    edited_repeat.thread.comments = [
        dataclasses.replace(
            c,
            edited_at=edited_repeat.now[0] + 1,
            body=c.body.replace("saved draft disappears", "different failure").replace("run/1", "run/changed"),
        )
        if c.id == "q2"
        else c
        for c in edited_repeat.thread.comments
    ]
    edited_repeat.post("go-edited-repeat", OVERRULE_GO)
    edited_repeat.poll()
    assert edited_repeat.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]
    assert edited_repeat.rows("SELECT * FROM qa_overrules") == []

    def _edit_q1(run: Harness) -> None:
        run.thread.comments = [
            dataclasses.replace(
                c,
                edited_at=run.now[0] + 1,
                body=c.body.replace("saved draft disappears", "different failure").replace(
                    "run/1", "run/changed"
                ),
            )
            if c.id == "q1"
            else c
            for c in run.thread.comments
        ]

    edited_before = _capped_qa_stop(tmp_path / "edited-before", ["qa-1"], before_verdict=_edit_q1)
    edited_before.post("go-edited-before", "/go\nOverrule the finding: qa-1.")
    edited_before.now[0] += 3600
    edited_before.poll()
    before_rows = edited_before.rows(
        "SELECT verdict_id, report_id, scenario_id, report_revision FROM qa_overrules"
    )
    assert len(before_rows) == 1
    assert before_rows[0][:3] == ("v1", "q1", "qa-1")
    assert before_rows[0][3] != control_rows[0][3]


def _duplicate_primary_run(run: Harness, comment_id: str) -> None:
    with run.queue.connect() as connection:
        row = connection.execute(
            "SELECT * FROM qa_runs WHERE comment_id = ?", (comment_id,)
        ).fetchone()
        assert row is not None
        data = dict(row)
        data.update(run_id="second", attempt=2, runner="cursor-cloud", job_id="job-new")
        cols = ", ".join(data)
        placeholders = ", ".join("?" for _ in data)
        connection.execute(f"INSERT INTO qa_runs ({cols}) VALUES ({placeholders})", tuple(data.values()))
        connection.commit()


def test_ambiguous_primary_qa_attempts_stay_blocked_without_disposition(tmp_path: Path) -> None:
    run = _capped_qa_stop(
        tmp_path / "ambiguous-at-stop",
        ["qa-1"],
        before_verdict=lambda harness: _duplicate_primary_run(harness, "q1"),
    )

    run.post("go-ambiguous", "/go\nOverrule the finding: qa-1.")
    run.now[0] += 3600
    run.poll()

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("capped",)]
    assert run.rows("SELECT * FROM qa_overrules") == []
    assert run.rows("SELECT 1 FROM decisions WHERE answer_id = 'go-ambiguous'") == []
    assert run.rows(
        """
        SELECT o.report_id, o.scenario_id, o.comment_id, q.run_id
        FROM qa_overrules AS o
        JOIN qa_runs AS q
          ON q.repo = o.repo AND q.ticket_id = o.ticket_id
         AND q.head = o.head AND q.comment_id = o.report_id
        """
    ) == []

    after_stop = _capped_qa_stop(tmp_path / "ambiguous-after-stop", ["qa-1"])
    _duplicate_primary_run(after_stop, "q1")
    after_stop.post("go-ambiguous-after", "/go\nOverrule the finding: qa-1.")
    after_stop.now[0] += 3600
    after_stop.poll()

    assert after_stop.rows("SELECT workflow_state FROM ticket_state") == [("capped",)]
    assert after_stop.rows("SELECT * FROM qa_overrules") == []

    repeat_ambiguous = _parked_qa_repeat(tmp_path / "ambiguous-repeat")
    _duplicate_primary_run(repeat_ambiguous, "q2")
    repeat_ambiguous.post("go-ambiguous-repeat", OVERRULE_GO)
    repeat_ambiguous.poll()

    assert repeat_ambiguous.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]
    assert repeat_ambiguous.rows("SELECT * FROM qa_overrules") == []


def test_capped_mixed_stop_records_only_overruled_qa_finding(tmp_path: Path) -> None:
    review_overrule = _capped_qa_stop(
        tmp_path / "review-only", ["qa-1"], review_blocking="- [blocking] f-1: fix validation.\n"
    )
    review_overrule.post("go-f1", "/go\nOverrule the finding: f-1 only. Keep qa-1 blocking.")
    review_overrule.now[0] += 3600
    review_overrule.poll()
    assert review_overrule.rows("SELECT * FROM qa_overrules") == []

    qa_overrule = _capped_qa_stop(
        tmp_path / "qa-named", ["qa-1"], review_blocking="- [blocking] f-1: fix validation.\n"
    )
    qa_overrule.post(
        "go-qa1",
        "<!-- orch:v1 kind=go from=grok-bot role=orchestrator risk=high state=building -->\n"
        "Overrule the finding: qa-1. Keep f-1 blocking.\n",
    )
    qa_overrule.now[0] += 3600
    qa_overrule.poll()
    assert qa_overrule.rows("SELECT head, report_id, scenario_id, verdict_id FROM qa_overrules") == [
        ("1" * 40, "q1", "qa-1", "v1")
    ]


def test_unauthorized_overrule_writes_no_disposition(tmp_path: Path) -> None:
    run = _parked_qa_repeat(tmp_path)
    run.post("go-stranger", OVERRULE_GO, author="stranger")
    run.poll()

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]
    assert run.rows("SELECT * FROM qa_overrules") == []


def test_overrule_only_records_the_repeated_qa_scenario(tmp_path: Path) -> None:
    run = _parked_qa_repeat(tmp_path, round1_failed=("qa-1",), round2_failed=("qa-1", "qa-2"))
    [(qa_failed,)] = run.rows("SELECT qa_failed FROM review_events WHERE comment_id = 'v2'")
    assert json.loads(qa_failed) == ["qa-1", "qa-2"]
    run.post("go-overrule", OVERRULE_GO)
    run.poll()

    assert run.rows("SELECT head, report_id, scenario_id FROM qa_overrules") == [(HEAD_2, "q2", "qa-1")]


def test_overrule_does_not_record_disposition_after_head_moves(tmp_path: Path) -> None:
    run = _parked_qa_repeat(tmp_path)
    head_3 = "3" * 40
    run.post("go-overrule", OVERRULE_GO, head=head_3)
    run.poll()

    assert run.rows("SELECT * FROM qa_overrules") == []


def test_overrule_does_not_record_disposition_when_report_comment_is_missing(tmp_path: Path) -> None:
    run = _parked_qa_repeat(tmp_path)
    run.thread.comments = [comment for comment in run.thread.comments if comment.id != "q2"]
    run.post("go-overrule", OVERRULE_GO)
    run.poll()

    assert run.rows("SELECT * FROM qa_overrules") == []


def test_overrule_does_not_record_disposition_for_non_qa_repeat_stop(tmp_path: Path) -> None:
    run = _converging_qa(tmp_path)
    for number in (1, 2):
        head = str(number) * 40
        if number > 1:
            run.finish("claude", f"r{number}")
        run.post(f"r{number}", ready(head, f"{number}/3", body=scenarios("qa-1", "qa-2")), head=head)
        run.poll()
        run.finish("codex", f"v{number}")
        revise_body = verdict(head, "REVISE", f"{number}/3") + "- [blocking] f-1: fix validation.\n"
        run.post(f"v{number}", revise_body)
        run.post(f"q{number}", qa_report(head, "FAIL", body=_qa_fail_body(["qa-1"]), cause="product"))
        run.poll(3)
    assert run.rows("SELECT workflow_state, paused_question_id FROM ticket_state") == [("waiting-max", "v2")]
    [(wake_detail,)] = run.rows("SELECT detail FROM jobs WHERE recipient = 'grok' ORDER BY rowid DESC LIMIT 1")
    assert json.loads(wake_detail)["detail"].startswith("repeat-block: f-1, ")

    run.post(
        "go-overrule",
        "<!-- orch:v1 kind=go from=grok-bot role=orchestrator risk=high state=building -->\n"
        "Overrule the finding: f-1.\n",
    )
    run.poll()

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
    assert run.rows("SELECT * FROM qa_overrules") == []


def test_overrule_does_not_record_disposition_when_go_names_different_head(tmp_path: Path) -> None:
    run = _parked_qa_repeat(tmp_path)
    run.post(
        "go-other-head",
        f"<!-- orch:v1 kind=go from=grok-bot role=orchestrator risk=high state=building head={'1' * 40} -->\n"
        "Overrule the finding: qa-1.\n",
    )
    run.poll()

    assert run.rows("SELECT * FROM qa_overrules") == []


def test_qa_overrules_schema_primary_key_and_idempotent_migration(tmp_path: Path) -> None:
    run = Harness(tmp_path, blocking())
    with run.queue.connect() as connection:
        connection.execute("DROP TABLE qa_overrules")
        connection.execute("ALTER TABLE review_events DROP COLUMN qa_report_id")
        connection.execute("ALTER TABLE review_events DROP COLUMN qa_head")
        connection.execute("ALTER TABLE review_events DROP COLUMN qa_run_id")
        connection.execute("ALTER TABLE review_events DROP COLUMN qa_report_revision")
        connection.commit()

    upgraded = Harness(tmp_path, blocking())
    with upgraded.queue.connect() as connection:
        review_cols = {row["name"] for row in connection.execute("PRAGMA table_info(review_events)").fetchall()}
        assert {"qa_report_id", "qa_head", "qa_run_id", "qa_report_revision"} <= review_cols
        info = connection.execute("PRAGMA table_info(qa_overrules)").fetchall()
        assert [(row["name"], row["pk"]) for row in info] == [
            ("repo", 1),
            ("ticket_id", 2),
            ("head", 3),
            ("qa_run_id", 4),
            ("report_id", 5),
            ("report_revision", 6),
            ("scenario_id", 7),
            ("verdict_id", 0),
            ("comment_id", 0),
            ("author", 0),
            ("overruled_at", 0),
        ]
        connection.execute(
            """
            INSERT INTO qa_overrules (
                repo, ticket_id, head, qa_run_id, report_id, report_revision, scenario_id,
                verdict_id, comment_id, author, overruled_at
            ) VALUES ('r/a', '1', ?, 'run-1', 'q2', 'rev-1', 'qa-1', 'v2', 'go-1', 'maxharris1', 1000.0)
            """,
            (HEAD_2,),
        )
        connection.execute(
            """
            INSERT INTO qa_overrules (
                repo, ticket_id, head, qa_run_id, report_id, report_revision, scenario_id,
                verdict_id, comment_id, author, overruled_at
            ) VALUES ('r/a', '1', ?, 'run-1', 'q2', 'rev-2', 'qa-1', 'v2', 'go-2', 'maxharris1', 1015.0)
            """,
            (HEAD_2,),
        )
        connection.execute(
            """
            INSERT INTO qa_overrules (
                repo, ticket_id, head, qa_run_id, report_id, report_revision, scenario_id,
                verdict_id, comment_id, author, overruled_at
            ) VALUES ('r/a', '1', ?, 'run-2', 'q2-later', 'rev-3', 'qa-1', 'v3', 'go-3', 'maxharris1', 1030.0)
            """,
            (HEAD_2,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """
                INSERT INTO qa_overrules (
                    repo, ticket_id, head, qa_run_id, report_id, report_revision, scenario_id,
                    verdict_id, comment_id, author, overruled_at
                ) VALUES ('r/a', '1', ?, 'run-1', 'q2', 'rev-1', 'qa-1', 'v2', 'go-4', 'maxharris1', 1060.0)
                """,
                (HEAD_2,),
            )


def _sole_qa1_stop(tmp_path: Path, stop_kind: str) -> tuple[Harness, str, str, str, str]:
    if stop_kind == "repeat":
        return _parked_qa_repeat(tmp_path), "waiting-max", HEAD_2, "q2", "v2"
    return _capped_qa_stop(tmp_path, ["qa-1"]), "capped", "1" * 40, "q1", "v1"


@pytest.mark.parametrize("stop_kind", ["repeat", "cap"])
@pytest.mark.parametrize(
    "body",
    [
        "/go\nOverrule the finding. qa-2 only.",
        "/go\nOverrule the finding, qa-2 only.",
        "/go\nOverrule the finding: qa-2 only.",
        "/go\nOverrule the finding: qa-0",
        "/go\nOverrule the finding: qa-02",
        "/go\nOverrule the finding. qa-02 only.",
        "/go\nOverrule the finding, qa-0 only.",
        "/go\nOverrule the finding: qa-1, qa-02",
        "/go\nOverrule the finding: qa-1, qa-2 are flaky.",
        "/go\nOverrule the finding: qa-1 or qa-2",
        "/go\nOverrule the finding: qa-1 (qa-2)",
        "/go\nOverrule the finding: qa-1 (qa-02)",
        "/go\nOverrule the finding: qa-1; qa-2 only.",
        "/go\nOverrule the finding: qa-1. qa-2 only.",
        "/go\nOverrule the finding! qa-2 only.",
        "/go\nOverrule the finding. Accept this, keep qa-1 blocking.",
        "/go\nOverrule the finding: Target: unknown",
    ],
)
def test_unresolved_or_mismatched_overrule_keeps_sole_qa1_stop_after_repoll(
    tmp_path: Path, stop_kind: str, body: str
) -> None:
    run, expected_state, _head, _report_id, _verdict_id = _sole_qa1_stop(tmp_path, stop_kind)
    review_jobs_before = run.rows("SELECT id FROM jobs WHERE action = 'review' ORDER BY rowid")
    qa_jobs_before = run.rows("SELECT id FROM jobs WHERE action = 'qa' ORDER BY rowid")
    states_before = list(run.actions.states)
    handoffs_before = list(run.actions.handoffs)

    run.post("go-bad", body)
    if stop_kind == "cap":
        run.now[0] += 3600
    run.poll(2)

    assert run.rows("SELECT workflow_state FROM ticket_state") == [(expected_state,)]
    assert run.rows("SELECT * FROM decisions WHERE answer_id = 'go-bad'") == []
    assert run.rows("SELECT * FROM qa_overrules") == []
    assert run.rows("SELECT * FROM review_events WHERE comment_id = 'go-bad'") == []
    assert run.rows("SELECT id FROM jobs WHERE action = 'review' ORDER BY rowid") == review_jobs_before
    assert run.rows("SELECT id FROM jobs WHERE action = 'qa' ORDER BY rowid") == qa_jobs_before
    assert run.actions.states == states_before
    assert run.actions.handoffs == handoffs_before


@pytest.mark.parametrize("stop_kind", ["repeat", "cap"])
@pytest.mark.parametrize(
    "body",
    [
        "/go\nOverrule the finding: qa-1. Keep qa-2 blocking.",
        "/go\nOverrule the finding. qa-1. Keep qa-2 blocking.",
        "/go\nOverrule the finding, qa-1. Keep qa-2 blocking.",
        "/go\nOverrule the finding: qa-1 only (qa-2 already passed).",
        "/go\nOverrule the finding: qa-1; qa-2 stays blocking.",
        "/go\nOverrule the finding: qa-1 — qa-2 already passed.",
        "/go\nOverrule the finding: qa-1: qa-2 already passed.",
        "/go\nOverrule the finding",
    ],
)
def test_valid_qa1_and_plain_overrule_controls_record_qa1(
    tmp_path: Path, stop_kind: str, body: str
) -> None:
    run, _expected_state, head, report_id, verdict_id = _sole_qa1_stop(tmp_path, stop_kind)
    run.post("go-ok", body)
    if stop_kind == "cap":
        run.now[0] += 3600
    run.poll(2)

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
    assert run.rows("SELECT verdict_id, head, report_id, scenario_id FROM qa_overrules") == [
        (verdict_id, head, report_id, "qa-1")
    ]
    assert run.rows("SELECT answer_id FROM decisions WHERE answer_id = 'go-ok'") == [("go-ok",)]
    assert run.rows("SELECT source_comment_id FROM jobs WHERE action = 'review' AND source_comment_id = 'go-ok'") == [
        ("go-ok",)
    ]


@pytest.mark.parametrize(
    "body",
    [
        "/go\nOverrule the finding: qa-1. Keep qa-2 blocking.",
        "/go\nOverrule the finding. qa-1. Keep qa-2 blocking.",
        "/go\nOverrule the finding, qa-1. Keep qa-2 blocking.",
        "/go\nOverrule the finding: qa-1 only (qa-2 already passed).",
        "/go\nOverrule the finding: qa-1; qa-2 stays blocking.",
    ],
)
def test_valid_qa1_controls_select_only_qa1_when_multiple_scenarios_fail(
    tmp_path: Path, body: str
) -> None:
    run = _capped_qa_stop(tmp_path, ["qa-1", "qa-2"])
    run.post("go-ok", body)
    run.now[0] += 3600
    run.poll(2)

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
    assert run.rows("SELECT verdict_id, head, report_id, scenario_id FROM qa_overrules") == [
        ("v1", "1" * 40, "q1", "qa-1")
    ]


def test_plain_overrule_stays_blocked_when_multiple_scenarios_fail(tmp_path: Path) -> None:
    run = _capped_qa_stop(tmp_path, ["qa-1", "qa-2"])
    review_jobs_before = run.rows("SELECT id FROM jobs WHERE action = 'review' ORDER BY rowid")
    states_before = list(run.actions.states)
    handoffs_before = list(run.actions.handoffs)

    run.post("go-plain", "/go\nOverrule the finding")
    run.now[0] += 3600
    run.poll(2)

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("capped",)]
    assert run.rows("SELECT * FROM decisions WHERE answer_id = 'go-plain'") == []
    assert run.rows("SELECT * FROM qa_overrules") == []
    assert run.rows("SELECT id FROM jobs WHERE action = 'review' ORDER BY rowid") == review_jobs_before
    assert run.actions.states == states_before
    assert run.actions.handoffs == handoffs_before


@pytest.mark.parametrize(
    "choice",
    [
        "Overrule the finding: qa-1 only (qa-2 already passed).",
        "Overrule the finding: qa-1 (qa-2 already passed).",
        "Overrule the finding: qa-1 (`qa-2` already passed).",
        "Overrule the finding: qa-1 (**qa-2** already passed).",
        "Overrule the finding: qa-1 only (and qa-2 already passed).",
        "Overrule the finding: qa-1 only (qa-2 and qa-3 already passed).",
        "Overrule the finding: (qa-1) (qa-2 already passed).",
        "Overrule the finding: qa-1 (scenario 2 already passed).",
        "Overrule the finding: qa-1. Scenario 2 already passed.",
        "Overrule the finding: qa-1. Overrule nothing else; keep qa-2 blocking.",
        "Overrule the finding: qa-1; qa-2 stays blocking.",
        "Overrule the finding: qa-1; and qa-2 stays blocking.",
        "Overrule the finding: qa-1 — qa-2 already passed.",
        "Overrule the finding: qa-1 - qa-2 already passed.",
        "Overrule the finding: qa-1: qa-2 already passed.",
    ],
)
def test_explicit_overrule_targets_keeps_qa1_when_other_id_is_only_explanation(choice: str) -> None:
    assert _explicit_overrule_targets(choice) == _ParsedTargets(qa=frozenset({"qa-1"}))


@pytest.mark.parametrize(
    "choice",
    [
        "Overrule the finding: qa-1 (qa-2)",
        "Overrule the finding: qa-1 (qa-2).",
        "Overrule the finding: qa-1 (`qa-2`).",
        "Overrule the finding: qa-1 (qa-2 only)",
        "Overrule the finding: qa-1 (qa-2, f-1)",
        "Overrule the finding: qa-1 (and qa-2)",
        "Overrule the finding: qa-1 (or qa-2)",
        "Overrule the finding: qa-1 (or qa-2 already passed).",
        "Overrule the finding: qa-1 (plus qa-2)",
        "Overrule the finding: qa-1 (also qa-2)",
        "Overrule the finding: qa-1 (qa-2 or f-1)",
        "Overrule the finding: qa-1 (qa-2 and qa-02)",
        "Overrule the finding: qa-1 (qa-2 / f-1)",
        "Overrule the finding: qa-1 (qa-0)",
        "Overrule the finding: qa-1 (qa-02)",
        "Overrule the finding: qa-1 (qa-02 already passed).",
        "Overrule the finding: qa-1 (scenario 2)",
        "Overrule the finding: qa-1 (Target: qa-2)",
        "Overrule the finding: qa-1 (Target: unknown)",
        "Overrule the finding: qa-1 (overrule qa-2 too)",
        "Overrule the finding: qa-1; qa-2",
        "Overrule the finding: qa-1; qa-2 only.",
        "Overrule the finding: qa-1; qa-02",
        "Overrule the finding: qa-1 - qa-2",
        "Overrule the finding: qa-1 — qa-2",
        "Overrule the finding: qa-1: qa-2",
        "Overrule the finding: qa-1, qa-2 are flaky.",
        "Overrule the finding: qa-1. Overrule qa-2 too.",
        "Overrule the finding: qa-1. Scenario 2 only.",
        "Overrule the finding: (qa-1) (qa-2).",
    ],
)
def test_explicit_overrule_targets_rejects_additional_or_malformed_targets_in_clauses(choice: str) -> None:
    assert _explicit_overrule_targets(choice) == _ParsedTargets(unparsed=True)


def _overruled_repeat_ready_for_approve(tmp_path: Path) -> Harness:
    run = _parked_qa_repeat(tmp_path)
    run.post("go-overrule", OVERRULE_GO)
    run.poll()
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("review", 1)]
    run.finish("codex", "v2b")
    return run


def _rebuild_dispatcher(
    run: Harness,
    tmp_path: Path,
    *,
    approvals: Approvals = APPROVALS,
    trusted_logins: dict[str, dict[str, set[str]]] = TRUSTED,
) -> None:
    db_path = tmp_path / "orch.db"
    rebuilt_queue = SQLiteJobQueue(db_path, clock=lambda: run.now[0])
    rebuilt_dispatcher = Dispatcher(
        db_path,
        rebuilt_queue,
        trusted_logins=trusted_logins,
        review_actions=run.actions,
        grok_delivery=FakeGrokDelivery(),
        approvals=approvals,
    )
    run.queue = rebuilt_queue
    run.dispatcher = rebuilt_dispatcher
    run.thread.dispatcher = rebuilt_dispatcher


def _replace_report_and_sync_revision(run: Harness, comment_id: str, new_body: str) -> None:
    updated_report = None
    updated_comments = []
    for comment in run.thread.comments:
        if comment.id == comment_id:
            updated_report = dataclasses.replace(comment, body=new_body)
            updated_comments.append(updated_report)
        else:
            updated_comments.append(comment)
    assert updated_report is not None
    run.thread.comments = updated_comments
    revision = report_revision(updated_report)
    with run.queue.connect() as connection:
        connection.execute(
            "UPDATE qa_overrules SET report_revision = ? WHERE report_id = ?",
            (revision, comment_id),
        )
        connection.execute(
            "UPDATE review_events SET qa_report_revision = ? WHERE qa_report_id = ?",
            (revision, comment_id),
        )
        connection.commit()


def test_decide_gate_honors_overrule_only_for_approve_failed() -> None:
    assert decide_gate("APPROVE", Failed("q2"), overruled=True) == HonorOverrule("q2")
    assert decide_gate("APPROVE", Failed("q2")) == FixFromQa("q2")
    assert decide_gate("APPROVE", Failed("q2"), overruled=False) == FixFromQa("q2")
    assert decide_gate("REVISE", Failed("q2"), overruled=True) == ReviewFix("q2", "q2")
    assert decide_gate("BLOCKED", Failed("q2"), overruled=True) == Proceed()


def test_same_head_approve_honors_overruled_qa_finding_once(tmp_path: Path) -> None:
    run = _parked_qa_repeat(tmp_path)
    qa_runs_before = run.rows("SELECT * FROM qa_runs ORDER BY rowid")

    run.post("go-overrule", OVERRULE_GO)
    run.poll()
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("review", 1)]

    run.finish("codex", "v2b")
    run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
    non_done_jobs_before = run.rows(
        "SELECT id, action, recipient, head FROM jobs WHERE action != 'done' ORDER BY rowid"
    )
    states_before = list(run.actions.states)

    ticket = run.thread.snapshot()
    assert run.dispatcher.qa.status(ticket, HEAD_2) == Failed("q2")
    assert run.dispatcher.qa.gate(ticket, "APPROVE", HEAD_2, approve_id="v2b") == HonorOverrule("q2")

    run.poll(3)

    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("handed-off", 1)]
    assert run.actions.states[len(states_before) :] == ["handed-off"]
    assert run.actions.handoffs == [HEAD_2]
    assert (
        run.rows("SELECT id, action, recipient, head FROM jobs WHERE action != 'done' ORDER BY rowid")
        == non_done_jobs_before
    )
    assert run.rows("SELECT * FROM review_events WHERE comment_id = 'v2b'") == []
    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'v2b'") == [("handed-off",)]

    all_jobs_after = run.rows("SELECT id, action, recipient, head, state FROM jobs ORDER BY rowid")
    states_after = list(run.actions.states)
    handoffs_after = list(run.actions.handoffs)
    ticket_state_after = run.rows("SELECT * FROM ticket_state")

    run.poll(2)
    assert run.rows("SELECT id, action, recipient, head, state FROM jobs ORDER BY rowid") == all_jobs_after
    assert run.actions.states == states_after
    assert run.actions.handoffs == handoffs_after
    assert run.rows("SELECT * FROM ticket_state") == ticket_state_after

    _rebuild_dispatcher(run, tmp_path)
    run.poll(2)
    assert run.rows("SELECT id, action, recipient, head, state FROM jobs ORDER BY rowid") == all_jobs_after
    assert run.actions.states == states_after
    assert run.actions.handoffs == handoffs_after
    assert run.rows("SELECT * FROM ticket_state") == ticket_state_after
    assert run.rows("SELECT * FROM qa_runs ORDER BY rowid") == qa_runs_before
    assert run.dispatcher.qa.status(run.thread.snapshot(), HEAD_2) == Failed("q2")
    assert run.rows("SELECT * FROM qa_waivers") == []


def test_same_head_approve_reconstructed_after_restart_leaves_review_once(tmp_path: Path) -> None:
    run = _parked_qa_repeat(tmp_path)
    qa_runs_before = run.rows("SELECT * FROM qa_runs ORDER BY rowid")
    run.post("go-overrule", OVERRULE_GO)
    run.poll()
    run.finish("codex", "v2b")

    _rebuild_dispatcher(run, tmp_path)
    run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
    non_done_jobs_before = run.rows(
        "SELECT id, action, recipient, head FROM jobs WHERE action != 'done' ORDER BY rowid"
    )
    states_before = list(run.actions.states)

    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == HonorOverrule("q2")
    run.poll(3)

    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("handed-off", 1)]
    assert run.actions.states[len(states_before) :] == ["handed-off"]
    assert run.actions.handoffs == [HEAD_2]
    assert (
        run.rows("SELECT id, action, recipient, head FROM jobs WHERE action != 'done' ORDER BY rowid")
        == non_done_jobs_before
    )

    with run.queue.connect() as connection:
        connection.execute("DELETE FROM handled_comments WHERE comment_id = 'v2b'")
        connection.commit()
    _rebuild_dispatcher(run, tmp_path)
    run.poll(2)

    assert run.actions.handoffs == [HEAD_2]
    assert (
        run.rows("SELECT id, action, recipient, head FROM jobs WHERE action != 'done' ORDER BY rowid")
        == non_done_jobs_before
    )
    assert run.rows("SELECT * FROM qa_runs ORDER BY rowid") == qa_runs_before
    assert run.rows("SELECT * FROM qa_waivers") == []


@pytest.mark.parametrize(
    ("sql", "params"),
    [
        ("UPDATE qa_overrules SET repo = ?", ("other/repo",)),
        ("UPDATE qa_overrules SET ticket_id = ?", ("999",)),
        ("UPDATE qa_overrules SET head = ?", (HEAD_3,)),
        ("UPDATE qa_overrules SET qa_run_id = ?", ("other-run",)),
        ("UPDATE qa_overrules SET report_id = ?", ("q-other",)),
        ("UPDATE qa_overrules SET report_revision = ?", ("0" * 64,)),
        ("UPDATE qa_overrules SET scenario_id = ?", ("qa-2",)),
        ("UPDATE review_events SET qa_head = ? WHERE comment_id = 'v2'", (HEAD_3,)),
        ("UPDATE review_events SET qa_run_id = ? WHERE comment_id = 'v2'", ("other-run",)),
        ("UPDATE review_events SET qa_report_id = ? WHERE comment_id = 'v2'", ("q-other",)),
        ("UPDATE review_events SET qa_report_revision = ? WHERE comment_id = 'v2'", ("0" * 64,)),
        ("UPDATE review_events SET qa_failed = ? WHERE comment_id = 'v2'", ('["qa-2"]',)),
        ("UPDATE review_events SET outcome = ? WHERE comment_id = 'go-overrule'", ("other",)),
    ],
    ids=[
        "qa-overrules-repo",
        "qa-overrules-ticket",
        "qa-overrules-head",
        "qa-overrules-run",
        "qa-overrules-report",
        "qa-overrules-revision",
        "qa-overrules-scenario",
        "stop-origin-head",
        "stop-origin-run",
        "stop-origin-report",
        "stop-origin-revision",
        "stop-origin-scenario",
        "overrule-event-outcome",
    ],
)
def test_disposition_mismatch_keeps_approve_gate(
    tmp_path: Path, sql: str, params: tuple[object, ...]
) -> None:
    run = _overruled_repeat_ready_for_approve(tmp_path)
    with run.queue.connect() as connection:
        connection.execute(sql, params)
        connection.commit()

    run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == FixFromQa("q2")

    run.poll(3)
    assert run.actions.handoffs == []
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]


@pytest.mark.parametrize(
    "kind",
    [
        "duplicate-primary-run",
        "missing-report",
        "unknown-result-word",
        "duplicate-scenario-row",
        "no-failed-rows",
    ],
)
def test_unidentified_or_ambiguous_disposition_keeps_gate(tmp_path: Path, kind: str) -> None:
    run = _overruled_repeat_ready_for_approve(tmp_path)
    report = next(comment for comment in run.thread.comments if comment.id == "q2")
    if kind == "duplicate-primary-run":
        _duplicate_primary_run(run, "q2")
    elif kind == "missing-report":
        run.thread.comments = [comment for comment in run.thread.comments if comment.id != "q2"]
    elif kind == "unknown-result-word":
        _replace_report_and_sync_revision(run, "q2", report.body.replace("| Failed |", "| Unknown |"))
    elif kind == "duplicate-scenario-row":
        _replace_report_and_sync_revision(
            run,
            "q2",
            report.body + "| qa-1 | ac-1 | Failed | https://example.test/run/1 |\n",
        )
    elif kind == "no-failed-rows":
        _replace_report_and_sync_revision(run, "q2", report.body.replace("| Failed |", "| Verified |"))

    run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == FixFromQa("q2")

    run.poll(3)
    assert run.actions.handoffs == []


def test_partial_disposition_keeps_gate(tmp_path: Path) -> None:
    run = _capped_qa_stop(tmp_path, ["qa-1", "qa-2"])
    run.post("go-qa1", "/go\nOverrule the finding: qa-1. Keep qa-2 blocking.")
    run.now[0] += 3600
    run.poll()
    assert run.rows("SELECT scenario_id FROM qa_overrules") == [("qa-1",)]

    run.finish("codex", "v1b")
    run.post("v1b", verdict("1" * 40, "APPROVE", "1/1"))
    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", "1" * 40, approve_id="v1b") == FixFromQa("q1")

    run.poll(3)
    assert run.actions.handoffs == []
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("capped",)]


@pytest.mark.parametrize("kind", ["later-report", "edited-report", "new-head"])
def test_new_qa_failure_inherits_no_disposition(tmp_path: Path, kind: str) -> None:
    run = _overruled_repeat_ready_for_approve(tmp_path)
    if kind == "later-report":
        _seed_later_qa_report(run, head=HEAD_2, report_id="q2-later", run_id="qa-later", round_number=2)
        run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
        assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == FixFromQa(
            "q2-later"
        )
        run.poll(3)
        assert run.actions.handoffs == []
        return

    if kind == "edited-report":
        run.thread.comments = [
            dataclasses.replace(
                comment,
                edited_at=run.now[0] + 1,
                body=comment.body.replace("saved draft disappears", "different regression"),
            )
            if comment.id == "q2"
            else comment
            for comment in run.thread.comments
        ]
        run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
        assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == FixFromQa("q2")
        run.poll(3)
        assert run.actions.handoffs == []
        return

    run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
    run.poll(3)
    assert run.actions.handoffs == [HEAD_2]

    run.post(
        "go-reopen",
        "<!-- orch:v1 kind=go from=grok-bot role=orchestrator risk=high state=building -->\n"
        "Address follow-up review comment.\n",
    )
    run.now[0] += 3600
    run.poll()
    run.finish("claude", "r3")
    run.post("r3", ready(HEAD_3, "3/3", body=scenarios("qa-1", "qa-2")), head=HEAD_3)
    run.poll()
    run.finish("codex", "v3")
    run.post("v3", verdict(HEAD_3, "APPROVE", "3/3"))
    run.post("q3", qa_report(HEAD_3, "FAIL", body=_qa_fail_body(["qa-1"]), cause="product"))
    run.poll()
    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_3, approve_id="v3") == FixFromQa("q3")
    run.poll(3)
    assert run.actions.handoffs == [HEAD_2]


def test_disposition_preserves_ci_and_holds(tmp_path: Path) -> None:
    ci_run = _overruled_repeat_ready_for_approve(tmp_path / "ci")
    ci_run.thread.ci[HEAD_2] = CIResult("pending")
    ci_run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
    ci_run.poll(2)

    assert ci_run.actions.handoffs == []
    assert ci_run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("review", 1)]
    assert ci_run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'v2b'") == []
    assert ci_run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'") == [(1,)]

    ci_run.thread.ci[HEAD_2] = CIResult("success")
    ci_run.poll(2)
    assert ci_run.actions.handoffs == [HEAD_2]
    assert ci_run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("handed-off", 1)]

    hold_run = _overruled_repeat_ready_for_approve(tmp_path / "hold")
    hold_run.thread.base = dataclasses.replace(
        hold_run.thread.base,
        factory=dataclasses.replace(
            hold_run.thread.base.factory,
            hold=HoldConfig(approver="maxharris1", paths=("src/**",)),
        ),
        labels=(),
        changed_files=("src/app.py",),
        label_events=(),
        factory_md_trust_changed=False,
        orch_yml_trust_changed=False,
    )
    hold_run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
    assert hold_run.dispatcher.qa.gate(hold_run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == (
        HonorOverrule("q2")
    )
    hold_run.poll(2)

    assert hold_run.actions.handoffs == []
    assert hold_run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("awaiting-ok", 1)]
    assert hold_run.rows("SELECT head, reasons FROM ship_holds") == [(HEAD_2, "paths")]
    assert hold_run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'v2b'") == []
    assert hold_run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'") == [(1,)]

    hold_run.post("ok-1", f"<!-- orch:v1 kind=ok head={HEAD_2} -->\nOK after review.\n")
    hold_run.poll(2)
    assert hold_run.actions.handoffs == [HEAD_2]
    assert hold_run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("handed-off", 1)]


def _overruled_repeat_with_body(tmp_path: Path, body: str) -> Harness:
    run = _converging_qa(tmp_path)
    for number in (1, 2):
        head = str(number) * 40
        if number > 1:
            run.finish("claude", f"r{number}")
        run.post(f"r{number}", ready(head, f"{number}/3", body=scenarios("qa-1", "qa-2")), head=head)
        run.poll()
        run.finish("codex", f"v{number}")
        run.post(f"v{number}", verdict(head, "APPROVE", f"{number}/3"))
        run.post(f"q{number}", qa_report(head, "FAIL", body=body, cause="product"))
        run.poll(3)
    assert run.rows("SELECT workflow_state, paused_head, paused_question_id FROM ticket_state") == [
        ("waiting-max", HEAD_2, "v2")
    ]
    run.post("go-overrule", OVERRULE_GO)
    run.poll()
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("review", 1)]
    run.finish("codex", "v2b")
    return run


@pytest.mark.parametrize(
    "body",
    [
        (
            "- [blocking] qa-1 (ac-1): failed\n"
            "- [blocking] qa-2 (ac-1): failed\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Failed\n"
        ),
        (
            "- [blocking] qa-1 (ac-1): failed\n"
            "- [blocking] qa-2 (ac-1): failed\n"
            "Evidence: https://example.test/run/1\n\n"
            "Scenario | Criterion | Result\n"
            "--- | --- | ---\n"
            "qa-1 | ac-1 | Failed\n"
            "qa-2 | ac-1 | Failed\n"
        ),
        (
            "- [blocking] qa-1 (ac-1): failed\n"
            "- [blocking] unidentified failure\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "|  | ac-1 | Failed |\n"
        ),
        (
            "- [blocking] qa-1 (ac-1): failed\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-0 | ac-1 | Failed |\n"
        ),
        (
            "- [blocking] qa-1 (ac-1): failed\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Drift |\n"
        ),
        (
            "- [blocking] qa-1 (ac-1): failed\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | Failed | Verified |\n"
        ),
        (
            "- [blocking] qa-1 (ac-1): failed\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Flow | Proves | Result | Evidence |\n"
            "| --- | --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed | shot.png |\n"
            "| qa-2 | ac-1 | Unknown | Verified |\n"
        ),
        (
            "- [blocking] qa-1 (ac-1): failed\n"
            "- [blocking] qa-2 (ac-1): failed\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Verified |\n"
        ),
        (
            "- [blocking] qa-1 (ac-1): failed\n"
            "- [blocking] unidentified failure\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Verified |\n"
        ),
        (
            "- [blocking] qa-1 (ac-1): failed\n"
            "- [blocking] `qa-2` (ac-1): failed\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Verified |\n"
        ),
        (
            "- [blocking] unidentified failure\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Verified |\n"
        ),
        (
            "- [blocking] qa-1 (ac-1): failed\n"
            "- [blocking] f-1 extra failure\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Verified |\n"
        ),
        (
            "- [blocking] qa-1 and qa-2 failed\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Verified |\n"
        ),
        (
            "1. [blocking] qa-1 (ac-1): failed\n"
            "2. [BLOCKING] extra failure\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Verified |\n"
        ),
        (
            "## [blocking] unidentified failure\n\n"
            "- [blocking] qa-1 (ac-1): failed\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Verified |\n"
        ),
        (
            "- [blocking] qa-1 (ac-1): failed\n"
            "  also breaks qa-2\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Verified |\n"
        ),
        (
            "- [blocking] qa-1 and _qa-2_ failed\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Verified |\n"
        ),
        (
            "- [blocking] **qa-1** and __qa-2__ failed\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Verified |\n"
        ),
        (
            "- [blocking] f-1 and _f-2_ failed\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Verified |\n"
        ),
        (
            "- [blocking] qa-1 (ac-1): failed\n"
            "  also breaks _qa-2_\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Verified |\n"
        ),
        (
            "- [blocking] qa-1 (ac-1): failed\n"
            "- `[blocking]` _qa-2_ (ac-1): failed\n"
            "Evidence: https://example.test/run/1\n\n"
            "| Scenario | Criterion | Result |\n"
            "| --- | --- | --- |\n"
            "| qa-1 | ac-1 | Failed |\n"
            "| qa-2 | ac-1 | Verified |\n"
        ),
    ],
    ids=[
        "missing-trailing-pipe",
        "no-outer-pipes",
        "empty-second-id",
        "malformed-second-id",
        "drift-sibling",
        "conflicting-result-cells",
        "unknown-result-col-with-verified-evidence",
        "unlisted-blocking-finding",
        "extra-unidentified-blocking-finding",
        "backticked-unlisted-blocking-finding",
        "sole-unidentified-blocking-finding",
        "extra-legacy-f1-alongside-named-finding",
        "multi-scenario-blocking-finding",
        "ordered-uppercase-unidentified-finding",
        "heading-unidentified-finding",
        "continuation-line-mentions-other-scenario",
        "emphasized-second-scenario-in-blocking-finding",
        "strong-underscore-second-scenario-in-blocking-finding",
        "emphasized-extra-legacy-finding",
        "continuation-line-emphasized-other-scenario",
        "backticked-tag-unlisted-blocking-finding",
    ],
)
def test_markdown_table_unmatched_or_unidentified_failure_keeps_gate(tmp_path: Path, body: str) -> None:
    run = _overruled_repeat_with_body(tmp_path, body)
    run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == FixFromQa("q2")

    run.poll(3)
    assert run.actions.handoffs == []
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]


def test_backticked_sole_overruled_blocking_finding_still_honors_overrule(tmp_path: Path) -> None:
    body = (
        "- [blocking] `qa-1` (ac-1): failed\n"
        "Evidence: https://example.test/run/1\n\n"
        "| Scenario | Criterion | Result |\n"
        "| --- | --- | --- |\n"
        "| qa-1 | ac-1 | Failed |\n"
        "| qa-2 | ac-1 | Verified |\n"
    )
    run = _overruled_repeat_with_body(tmp_path, body)
    run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == (
        HonorOverrule("q2")
    )

    run.poll(3)
    assert run.actions.handoffs == [HEAD_2]
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("handed-off", 1)]


@pytest.mark.parametrize(
    "claim",
    [
        "- [blocking] _qa-1_ (ac-1): failed",
        "- [blocking] __qa-1__ (ac-1): failed",
        "- [blocking] [qa-1](https://example.test/runs/qa-2) (ac-1): failed",
        "- [blocking] _f-1_ failed",
        "- [blocking] _qa-1_ failed on `foo_qa-2_bar`",
    ],
    ids=[
        "underscore-emphasized-qa1",
        "strong-underscore-qa1",
        "linked-qa1-with-other-id-in-url",
        "underscore-emphasized-legacy-f1",
        "snake-case-identifier-mentions-qa2-substring",
    ],
)
def test_formatted_sole_overruled_blocking_finding_still_honors_overrule(
    tmp_path: Path, claim: str
) -> None:
    body = (
        f"{claim}\n"
        "Evidence: https://example.test/run/1\n\n"
        "| Scenario | Criterion | Result |\n"
        "| --- | --- | --- |\n"
        "| qa-1 | ac-1 | Failed |\n"
        "| qa-2 | ac-1 | Verified |\n"
    )
    run = _overruled_repeat_with_body(tmp_path, body)
    run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == (
        HonorOverrule("q2")
    )

    run.poll(3)
    assert run.actions.handoffs == [HEAD_2]
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("handed-off", 1)]


def test_markdown_table_missing_trailing_pipe_on_verified_sibling_still_honors_overrule(
    tmp_path: Path,
) -> None:
    body = (
        "- [blocking] qa-1 (ac-1): failed\n"
        "Evidence: https://example.test/run/1\n\n"
        "| Scenario | Criterion | Result |\n"
        "| --- | --- | --- |\n"
        "| qa-1 | ac-1 | Failed |\n"
        "| qa-2 | ac-1 | Verified\n"
    )
    run = _overruled_repeat_with_body(tmp_path, body)
    run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == (
        HonorOverrule("q2")
    )

    run.poll(3)
    assert run.actions.handoffs == [HEAD_2]
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("handed-off", 1)]


def test_ticket_replay_with_passed_sibling_honors_sole_overruled_failure(tmp_path: Path) -> None:
    run = _converging_qa(tmp_path)
    ticket_qa_round(run, 1, ["qa-1"])
    ticket_qa_round(run, 2, ["qa-1"])
    assert run.rows("SELECT workflow_state, paused_head, paused_question_id FROM ticket_state") == [
        ("waiting-max", HEAD_2, "v2")
    ]

    run.post("go-overrule", OVERRULE_GO)
    run.poll()
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("review", 1)]
    run.finish("codex", "v2b")
    run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))

    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == (
        HonorOverrule("q2")
    )
    run.poll(3)
    assert run.actions.handoffs == [HEAD_2]
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("handed-off", 1)]
    assert run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'") == [(1,)]


def test_mixed_fail_with_needs_human_sibling_honors_overrule_and_preserves_human_checks(
    tmp_path: Path,
) -> None:
    body = (
        "| Scenario | Criterion | Result |\n"
        "| --- | --- | --- |\n"
        "| qa-1 | ac-1 | Failed |\n"
        "| qa-2 | ac-1 | Needs human |\n\n"
        "Needs a human check:\n"
        "- qa-2 (ac-1)\n\n"
        "Findings:\n"
        "- [blocking] qa-1 (ac-1): failed at the head commit\n\n"
        "Evidence: https://example.test/run/1\n"
    )
    run = _overruled_repeat_with_body(tmp_path / "ship", body)
    run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))

    snapshot = run.thread.snapshot()
    assert run.dispatcher.qa.gate(snapshot, "APPROVE", HEAD_2, approve_id="v2b") == HonorOverrule("q2")
    assert run.dispatcher.qa._unpassed(snapshot, ("qa-1", "qa-2")) == ("qa-1", "qa-2")
    held_summary = run.dispatcher.qa.held(snapshot, HEAD_2, False)
    assert held_summary is not None and held_summary["passed"] == 0 and held_summary["total"] == 2

    run.poll(3)
    assert run.actions.handoffs == [HEAD_2]
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("handed-off", 1)]
    assert run.rows("SELECT result FROM qa_runs WHERE comment_id = 'q2'") == [("FAIL",)]

    hold_run = _overruled_repeat_with_body(tmp_path / "hold", body)
    hold_run.thread.base = dataclasses.replace(
        hold_run.thread.base,
        factory=dataclasses.replace(
            hold_run.thread.base.factory,
            hold=HoldConfig(approver="maxharris1", paths=("src/**",)),
        ),
        labels=(),
        changed_files=("src/app.py",),
        label_events=(),
        factory_md_trust_changed=False,
        orch_yml_trust_changed=False,
    )
    hold_run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
    assert hold_run.dispatcher.qa.gate(hold_run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == (
        HonorOverrule("q2")
    )
    hold_run.poll(2)
    assert hold_run.actions.handoffs == []
    assert hold_run.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]

    hold_run.post("ok-1", f"<!-- orch:v1 kind=ok head={HEAD_2} -->\nOK after human check.\n")
    hold_run.poll(2)
    assert hold_run.actions.handoffs == [HEAD_2]


@pytest.mark.parametrize("result_word", ["Unknown", "Inconclusive", "Not run", "Unverified"])
def test_unknown_or_incomplete_sibling_result_keeps_gate(tmp_path: Path, result_word: str) -> None:
    body = (
        "- [blocking] qa-1 (ac-1): failed\n"
        "Evidence: https://example.test/run/1\n\n"
        "| Scenario | Criterion | Result |\n"
        "| --- | --- | --- |\n"
        "| qa-1 | ac-1 | Failed |\n"
        f"| qa-2 | ac-1 | {result_word} |\n"
    )
    run = _overruled_repeat_with_body(tmp_path, body)
    run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == FixFromQa("q2")

    run.poll(3)
    assert run.actions.handoffs == []
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]


def _attach_path_hold(
    run: Harness, *, paths: tuple[str, ...] = ("src/**",), changed: tuple[str, ...] = ("src/app.py",)
) -> None:
    run.thread.base = dataclasses.replace(
        run.thread.base,
        factory=dataclasses.replace(
            run.thread.base.factory,
            hold=HoldConfig(approver="maxharris1", paths=paths),
        ),
        labels=(),
        changed_files=changed,
        label_events=(),
        factory_md_trust_changed=False,
        orch_yml_trust_changed=False,
    )


def _assert_single_exit_and_preserved_qa(
    run: Harness,
    tmp_path: Path,
    *,
    expected_state: str,
    states_before: Sequence[str],
    expected_transitions: Sequence[str],
    expected_handoffs: Sequence[str],
    original_qa_rows: Sequence[tuple[str, tuple[object, ...]]],
    clear_verdict_id: str | None = None,
    approvals: Approvals = APPROVALS,
    trusted_logins: dict[str, dict[str, set[str]]] = TRUSTED,
) -> None:
    assert run.rows("SELECT workflow_state FROM ticket_state") == [(expected_state,)]
    assert run.actions.states[len(states_before) :] == list(expected_transitions)
    assert run.actions.handoffs == list(expected_handoffs)
    assert run.rows("SELECT * FROM qa_waivers") == []
    for comment_id, expected_row in original_qa_rows:
        assert run.rows("SELECT * FROM qa_runs WHERE comment_id = ?", comment_id) == [expected_row]

    jobs_after = run.rows("SELECT id, action, recipient, head, state FROM jobs ORDER BY rowid")
    states_after = list(run.actions.states)
    handoffs_after = list(run.actions.handoffs)
    ticket_state_after = run.rows("SELECT * FROM ticket_state")

    if clear_verdict_id is not None:
        with run.queue.connect() as connection:
            connection.execute("DELETE FROM handled_comments WHERE comment_id = ?", (clear_verdict_id,))
            connection.commit()

    _rebuild_dispatcher(run, tmp_path, approvals=approvals, trusted_logins=trusted_logins)
    run.poll(2)

    assert run.rows("SELECT id, action, recipient, head, state FROM jobs ORDER BY rowid") == jobs_after
    if clear_verdict_id is None:
        assert run.actions.states == states_after
    else:
        assert all(state == expected_state for state in run.actions.states[len(states_after) :])
    assert run.actions.handoffs == handoffs_after
    assert run.rows("SELECT * FROM ticket_state") == ticket_state_after
    assert run.rows("SELECT * FROM qa_waivers") == []
    for comment_id, expected_row in original_qa_rows:
        assert run.rows("SELECT * FROM qa_runs WHERE comment_id = ?", comment_id) == [expected_row]


def _parked_second_qa_repeat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Harness:
    run = _overruled_repeat_ready_for_approve(tmp_path)
    _attach_path_hold(run)
    with monkeypatch.context() as patcher:
        patcher.setattr("lib.dispatch.qa._overrule_honored", lambda *_args, **_kwargs: False)
        run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
        run.poll(3)
    assert run.rows("SELECT workflow_state, paused_head, paused_question_id FROM ticket_state") == [
        ("waiting-max", HEAD_2, "v2b")
    ]
    _rebuild_dispatcher(run, tmp_path)
    return run


@pytest.mark.parametrize(
    "control",
    [
        "different-head",
        "replacement-qa-report",
        "changed-scenario",
        "second-unresolved-qa-finding",
        "second-unresolved-review-finding",
        "unrelated-qa-drift",
        "unrelated-qa-env-blocked",
        "missing-qa-report-comment",
        "missing-qa-run",
        "unauthorized-sender",
    ],
)
def test_negative_controls_keep_gate_with_single_exit(tmp_path: Path, control: str) -> None:
    if control == "different-head":
        run = _overruled_repeat_ready_for_approve(tmp_path)
        [q2_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'")
        run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
        run.poll(3)
        assert run.actions.handoffs == [HEAD_2]

        run.post(
            "go-reopen",
            "<!-- orch:v1 kind=go from=grok-bot role=orchestrator risk=high state=building -->\n"
            "Address follow-up review comment.\n",
        )
        run.now[0] += 3600
        run.poll()
        run.finish("claude", "r3")
        run.post("r3", ready(HEAD_3, "3/3", body=scenarios("qa-1", "qa-2")), head=HEAD_3)
        run.poll()
        run.finish("codex", "v3")
        run.post("q3", qa_report(HEAD_3, "FAIL", body=_qa_fail_body(["qa-1"]), cause="product"))
        run.poll()
        [q3_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q3'")
        states_before = list(run.actions.states)
        fix_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0]

        run.post("v3", verdict(HEAD_3, "APPROVE", "3/3"))
        assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_3, approve_id="v3") == FixFromQa("q3")
        run.poll(3)

        assert run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0] == fix_count_before
        _assert_single_exit_and_preserved_qa(
            run,
            tmp_path,
            expected_state="waiting-max",
            states_before=states_before,
            expected_transitions=["waiting-max"],
            expected_handoffs=[HEAD_2],
            original_qa_rows=[("q2", q2_row), ("q3", q3_row)],
        )
        return

    if control == "replacement-qa-report":
        run = _overruled_repeat_ready_for_approve(tmp_path)
        [q2_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'")
        _seed_later_qa_report(run, head=HEAD_2, report_id="q2-later", run_id="qa-later", round_number=2)
        [later_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2-later'")
        states_before = list(run.actions.states)
        fix_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0]

        run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
        assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == FixFromQa(
            "q2-later"
        )
        run.poll(3)

        assert run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0] == fix_count_before
        _assert_single_exit_and_preserved_qa(
            run,
            tmp_path,
            expected_state="waiting-max",
            states_before=states_before,
            expected_transitions=["waiting-max"],
            expected_handoffs=[],
            original_qa_rows=[("q2", q2_row), ("q2-later", later_row)],
        )
        return

    if control == "changed-scenario":
        run = _overruled_repeat_ready_for_approve(tmp_path)
        [q2_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'")
        _seed_later_qa_report(
            run,
            head=HEAD_2,
            report_id="q2-changed",
            run_id="qa-changed",
            round_number=2,
            failed=("qa-2",),
        )
        [changed_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2-changed'")
        states_before = list(run.actions.states)
        fix_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0]

        run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
        assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == FixFromQa(
            "q2-changed"
        )
        run.poll(3)

        assert run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0] == fix_count_before + 1
        _assert_single_exit_and_preserved_qa(
            run,
            tmp_path,
            expected_state="fixing",
            states_before=states_before,
            expected_transitions=["fixing"],
            expected_handoffs=[],
            original_qa_rows=[("q2", q2_row), ("q2-changed", changed_row)],
        )
        return

    if control == "second-unresolved-qa-finding":
        run = _parked_qa_repeat(tmp_path, round1_failed=("qa-1",), round2_failed=("qa-1", "qa-2"))
        [q2_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'")
        run.post("go-overrule", OVERRULE_GO)
        run.poll()
        assert run.rows("SELECT scenario_id FROM qa_overrules") == [("qa-1",)]
        run.finish("codex", "v2b")
        states_before = list(run.actions.states)
        fix_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0]

        run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
        assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == FixFromQa("q2")
        run.poll(3)

        assert run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0] == fix_count_before
        _assert_single_exit_and_preserved_qa(
            run,
            tmp_path,
            expected_state="waiting-max",
            states_before=states_before,
            expected_transitions=["waiting-max"],
            expected_handoffs=[],
            original_qa_rows=[("q2", q2_row)],
        )
        return

    if control == "second-unresolved-review-finding":
        run = _overruled_repeat_ready_for_approve(tmp_path)
        [q2_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'")
        states_before = list(run.actions.states)
        fix_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0]

        run.post("v2b", verdict(HEAD_2, "REVISE", "2/3") + "- [blocking] f-1: keep input validation.\n")
        assert run.dispatcher.qa.gate(run.thread.snapshot(), "REVISE", HEAD_2, approve_id="v2b") == ReviewFix(
            "q2", "q2"
        )
        run.poll(3)

        assert run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0] == fix_count_before
        _assert_single_exit_and_preserved_qa(
            run,
            tmp_path,
            expected_state="waiting-max",
            states_before=states_before,
            expected_transitions=["waiting-max"],
            expected_handoffs=[],
            original_qa_rows=[("q2", q2_row)],
        )
        return

    if control == "unrelated-qa-drift":
        run = _overruled_repeat_ready_for_approve(tmp_path)
        [q2_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'")
        _seed_later_qa_report(
            run,
            head=HEAD_2,
            report_id="q2-drift",
            run_id="qa-drift",
            round_number=2,
            result="FAIL",
            cause="drift",
        )
        [drift_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2-drift'")
        states_before = list(run.actions.states)
        fix_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0]

        run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
        snapshot = run.thread.snapshot()
        assert run.dispatcher.qa.status(snapshot, HEAD_2) == Drifted("q2-drift")
        assert run.dispatcher.qa.gate(snapshot, "APPROVE", HEAD_2, approve_id="v2b") == MaintainSkill("q2-drift")
        run.poll(3)

        assert run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0] == fix_count_before
        _assert_single_exit_and_preserved_qa(
            run,
            tmp_path,
            expected_state="waiting-max",
            states_before=states_before,
            expected_transitions=["waiting-max"],
            expected_handoffs=[],
            original_qa_rows=[("q2", q2_row), ("q2-drift", drift_row)],
        )
        return

    if control == "unrelated-qa-env-blocked":
        run = _overruled_repeat_ready_for_approve(tmp_path)
        [q2_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'")
        [(q2_job_id,)] = run.rows("SELECT job_id FROM qa_runs WHERE comment_id = 'q2'")
        _seed_later_qa_report(
            run,
            head=HEAD_2,
            report_id="q2-env",
            run_id="qa-env",
            round_number=2,
            result="BLOCKED",
            cause=None,
            job_id=q2_job_id,
        )
        states_before = list(run.actions.states)
        fix_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0]
        qa_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'qa'")[0][0]

        run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
        snapshot = run.thread.snapshot()
        assert run.dispatcher.qa.status(snapshot, HEAD_2) == EnvFailed(1)
        assert run.dispatcher.qa.gate(snapshot, "APPROVE", HEAD_2, approve_id="v2b") == RetryQa()
        run.poll(3)

        assert run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0] == fix_count_before
        assert run.rows("SELECT count(*) FROM jobs WHERE action = 'qa'")[0][0] == qa_count_before + 1
        _assert_single_exit_and_preserved_qa(
            run,
            tmp_path,
            expected_state="review",
            states_before=states_before,
            expected_transitions=[],
            expected_handoffs=[],
            original_qa_rows=[("q2", q2_row)],
        )
        return

    if control == "missing-qa-report-comment":
        run = _overruled_repeat_ready_for_approve(tmp_path)
        [q2_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'")
        run.thread.comments = [comment for comment in run.thread.comments if comment.id != "q2"]
        states_before = list(run.actions.states)
        fix_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0]

        run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
        assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2b") == FixFromQa("q2")
        run.poll(3)

        assert run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0] == fix_count_before + 1
        _assert_single_exit_and_preserved_qa(
            run,
            tmp_path,
            expected_state="fixing",
            states_before=states_before,
            expected_transitions=["fixing"],
            expected_handoffs=[],
            original_qa_rows=[("q2", q2_row)],
        )
        return

    if control == "missing-qa-run":
        run = _overruled_repeat_ready_for_approve(tmp_path)
        [q2_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'")
        run.post("v2b", verdict(HEAD_2, "APPROVE", "2/3"))
        run.poll(3)
        assert run.actions.handoffs == [HEAD_2]

        run.post(
            "go-reopen",
            "<!-- orch:v1 kind=go from=grok-bot role=orchestrator risk=high state=building -->\n"
            "Address follow-up review comment.\n",
        )
        run.now[0] += 3600
        run.poll()
        run.finish("claude", "r3")
        qa_cfg = run.thread.base.factory.qa
        run.thread.base = dataclasses.replace(
            run.thread.base,
            factory=dataclasses.replace(run.thread.base.factory, qa=None),
        )
        run.post("r3", ready(HEAD_3, "3/3", body=scenarios("qa-1", "qa-2")), head=HEAD_3)
        run.poll()
        run.thread.base = dataclasses.replace(
            run.thread.base,
            factory=dataclasses.replace(run.thread.base.factory, qa=qa_cfg),
        )
        run.finish("codex", "v3")
        states_before = list(run.actions.states)
        fix_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0]
        qa_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'qa'")[0][0]

        run.post("v3", verdict(HEAD_3, "APPROVE", "3/3"))
        snapshot = run.thread.snapshot()
        assert run.dispatcher.qa.status(snapshot, HEAD_3) == Missing()
        assert run.dispatcher.qa.gate(snapshot, "APPROVE", HEAD_3, approve_id="v3") == EnsureQa()
        run.poll(3)

        assert run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0] == fix_count_before
        assert run.rows("SELECT count(*) FROM jobs WHERE action = 'qa'")[0][0] == qa_count_before + 1
        _assert_single_exit_and_preserved_qa(
            run,
            tmp_path,
            expected_state="review",
            states_before=states_before,
            expected_transitions=[],
            expected_handoffs=[HEAD_2],
            original_qa_rows=[("q2", q2_row)],
        )
        return

    approvals = Approvals(logins=frozenset({"maxharris1"}), app_trust=True)
    trusted = {
        "github": {
            "maxharris1": {"grok-bot", "claude-bot", "codex-bot"},
            "helper-bot": {"grok-bot"},
        }
    }
    run = Harness(tmp_path, blocking(), approvals=approvals)
    run.thread.base = dataclasses.replace(
        run.thread.base,
        factory=dataclasses.replace(run.thread.base.factory, stop_on="convergence"),
    )
    _rebuild_dispatcher(run, tmp_path, approvals=approvals, trusted_logins=trusted)
    _qa_round(run, 1, ("qa-1",))
    _qa_round(run, 2, ("qa-1",))
    assert run.rows("SELECT workflow_state, paused_head, paused_question_id FROM ticket_state") == [
        ("waiting-max", HEAD_2, "v2")
    ]
    [q2_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'")
    states_before = list(run.actions.states)
    fix_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0]
    review_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'review'")[0][0]

    run.post("go-stranger-orch", OVERRULE_GO, author="stranger")
    run.post("go-stranger-slash", "/go\nOverrule the finding: qa-1.", author="stranger")
    run.post("go-trusted-non-approver-orch", OVERRULE_GO, author="helper-bot")
    run.post("go-trusted-non-approver-slash", "/go\nOverrule the finding: qa-1.", author="helper-bot")
    run.poll(2)

    assert run.rows("SELECT * FROM qa_overrules") == []
    assert run.rows("SELECT * FROM decisions") == []
    assert run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0] == fix_count_before
    assert run.rows("SELECT count(*) FROM jobs WHERE action = 'review'")[0][0] == review_count_before
    _assert_single_exit_and_preserved_qa(
        run,
        tmp_path,
        expected_state="waiting-max",
        states_before=states_before,
        expected_transitions=[],
        expected_handoffs=[],
        original_qa_rows=[("q2", q2_row)],
        approvals=approvals,
        trusted_logins=trusted,
    )


def test_parked_second_repeat_stop_waits_for_head_specific_go_and_progresses_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _parked_second_qa_repeat(tmp_path, monkeypatch)
    [q2_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'")
    jobs_before = run.rows("SELECT id, action, recipient, head, state FROM jobs ORDER BY rowid")
    states_before = list(run.actions.states)
    comments_before = len(run.thread.comments)

    run.poll(3)

    assert run.rows("SELECT workflow_state, paused_head, paused_question_id FROM ticket_state") == [
        ("waiting-max", HEAD_2, "v2b")
    ]
    assert run.rows("SELECT id, action, recipient, head, state FROM jobs ORDER BY rowid") == jobs_before
    assert run.actions.states == states_before
    assert run.actions.handoffs == []
    assert run.actions.approvals == []
    assert len(run.thread.comments) == comments_before
    assert not any("kind=go" in notice for notice in run.actions.notices)
    assert run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'") == [q2_row]
    assert run.rows("SELECT * FROM qa_waivers") == []

    run.post(
        "go-wrong-head",
        f"<!-- orch:v1 kind=go from=approver role=approver risk=high state=building head={HEAD_3} -->\n"
        "Overrule the finding: qa-1.\n",
    )
    run.poll(2)

    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'go-wrong-head'") == [
        ("rejected-overrule-state",)
    ]
    assert run.rows("SELECT workflow_state, paused_head, paused_question_id FROM ticket_state") == [
        ("waiting-max", HEAD_2, "v2b")
    ]
    assert run.rows("SELECT answer_id FROM decisions WHERE answer_id = 'go-wrong-head'") == []

    review_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'review'")[0][0]
    fix_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0]
    run.post(
        "go-overrule-2",
        f"<!-- orch:v1 kind=go from=approver role=approver risk=high state=building head={HEAD_2} -->\n"
        "Overrule the finding: qa-1.\n",
    )
    run.poll()

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
    assert run.rows("SELECT count(*) FROM jobs WHERE action = 'review'")[0][0] == review_count_before + 1
    assert run.rows("SELECT source_comment_id, head FROM jobs WHERE action = 'review' ORDER BY rowid DESC LIMIT 1") == [
        ("go-overrule-2", HEAD_2)
    ]
    assert run.rows("SELECT count(*) FROM qa_overrules") == [(1,)]
    assert run.rows("SELECT question_id, answer_id FROM decisions WHERE answer_id = 'go-overrule-2'") == [
        ("v2b", "go-overrule-2")
    ]
    assert run.rows("SELECT outcome FROM review_events WHERE comment_id = 'go-overrule-2'") == [
        ("overruled-finding",)
    ]

    run.finish("codex", "v2c")
    states_before_approve = list(run.actions.states)
    run.post("v2c", verdict(HEAD_2, "APPROVE", "2/3"))
    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2c") == HonorOverrule("q2")
    run.poll(3)

    assert run.rows("SELECT head, reasons FROM ship_holds") == [(HEAD_2, "paths")]
    assert run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0] == fix_count_before
    _assert_single_exit_and_preserved_qa(
        run,
        tmp_path,
        expected_state="awaiting-ok",
        states_before=states_before_approve,
        expected_transitions=["awaiting-ok"],
        expected_handoffs=[],
        original_qa_rows=[("q2", q2_row)],
    )

    states_before_ok = list(run.actions.states)
    run.post("ok-1", f"<!-- orch:v1 kind=ok head={HEAD_2} -->\nOK after review.\n")
    run.poll(2)

    assert run.actions.approvals == []
    assert not any("kind=go" in notice for notice in run.actions.notices)
    assert run.dispatcher.qa.status(run.thread.snapshot(), HEAD_2) == Failed("q2")
    _assert_single_exit_and_preserved_qa(
        run,
        tmp_path,
        expected_state="handed-off",
        states_before=states_before_ok,
        expected_transitions=["handed-off"],
        expected_handoffs=[HEAD_2],
        original_qa_rows=[("q2", q2_row)],
        clear_verdict_id="v2c",
    )

    _seed_later_qa_report(run, head=HEAD_2, report_id="q2-after", run_id="qa-after", round_number=2)
    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_2, approve_id="v2c") == FixFromQa("q2-after")
    assert run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'") == [q2_row]


def test_premigration_parked_repeat_upgrade_rejects_unprovable_origin_and_recovers_once(
    tmp_path: Path,
) -> None:
    run = _parked_qa_repeat(tmp_path)
    _attach_path_hold(run)
    [q2_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'")
    with run.queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO decisions (
                repo, ticket_id, answer_id, position, question_id, question, options,
                choice, answerer, answered_at, url
            ) VALUES (?, ?, 'a-hist', 1, 'q-hist', 'Prior question', '[]', 'Keep hold', 'maxharris1', 900.0, NULL)
            """,
            (REPO.lower(), TICKET),
        )
        connection.execute("DROP TABLE qa_overrules")
        connection.execute("ALTER TABLE review_events DROP COLUMN qa_report_id")
        connection.execute("ALTER TABLE review_events DROP COLUMN qa_head")
        connection.execute("ALTER TABLE review_events DROP COLUMN qa_run_id")
        connection.execute("ALTER TABLE review_events DROP COLUMN qa_report_revision")
        connection.commit()

    historical_decisions = run.rows(
        "SELECT question_id, answer_id, choice, answerer, answered_at FROM decisions ORDER BY rowid"
    )
    assert historical_decisions == [("q-hist", "a-hist", "Keep hold", "maxharris1", 900.0)]

    _rebuild_dispatcher(run, tmp_path)

    assert run.rows(
        "SELECT qa_report_id, qa_head, qa_run_id, qa_report_revision FROM review_events WHERE comment_id = 'v2'"
    ) == [(None, None, None, None)]
    assert run.rows("SELECT * FROM qa_overrules") == []
    assert run.rows(
        "SELECT question_id, answer_id, choice, answerer, answered_at FROM decisions ORDER BY rowid"
    ) == historical_decisions

    jobs_before = run.rows("SELECT id, action, recipient, head, state FROM jobs ORDER BY rowid")
    states_before = list(run.actions.states)
    run.poll(3)

    assert run.rows("SELECT workflow_state, paused_head, paused_question_id FROM ticket_state") == [
        ("waiting-max", HEAD_2, "v2")
    ]
    assert run.rows("SELECT id, action, recipient, head, state FROM jobs ORDER BY rowid") == jobs_before
    assert run.actions.states == states_before
    assert run.actions.handoffs == []
    assert run.rows("SELECT * FROM qa_overrules") == []

    work_jobs_before = run.rows(
        "SELECT id, action, recipient, head, state FROM jobs WHERE action IN ('review', 'fix', 'qa') ORDER BY rowid"
    )
    run.post("go-select-1", "/go\nOverrule the finding: qa-1.")
    run.post(
        "go-select-2",
        f"<!-- orch:v1 kind=go from=approver role=approver risk=high state=building head={HEAD_2} -->\n"
        "Overrule the finding: qa-1 (https://github.com/maxharris1/factory/pull/812#issuecomment-q2).\n",
    )
    run.poll(2)

    assert run.rows(
        "SELECT comment_id, outcome FROM handled_comments WHERE comment_id IN ('go-select-1', 'go-select-2') ORDER BY comment_id"
    ) == [
        ("go-select-1", "rejected-overrule-state"),
        ("go-select-2", "rejected-overrule-state"),
    ]
    assert run.rows("SELECT workflow_state, paused_head, paused_question_id FROM ticket_state") == [
        ("waiting-max", HEAD_2, "v2")
    ]
    assert run.rows("SELECT * FROM qa_overrules") == []
    assert run.rows(
        "SELECT question_id, answer_id, choice, answerer, answered_at FROM decisions ORDER BY rowid"
    ) == historical_decisions
    assert (
        run.rows(
            "SELECT id, action, recipient, head, state FROM jobs WHERE action IN ('review', 'fix', 'qa') ORDER BY rowid"
        )
        == work_jobs_before
    )
    assert run.actions.handoffs == []

    fix_count_before = run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0]
    run.post("go-another-round", "/go\nAnother round")
    run.poll()

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("fixing",)]
    assert run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0] == fix_count_before + 1
    assert run.rows("SELECT * FROM qa_overrules") == []

    run.finish("claude", "r3")
    run.post("r3", ready(HEAD_3, "3/3", body=scenarios("qa-1", "qa-2")), head=HEAD_3)
    run.poll()
    run.finish("codex", "v3")
    run.post("v3", verdict(HEAD_3, "APPROVE", "3/3"))
    run.post("q3", qa_report(HEAD_3, "FAIL", body=_qa_fail_body(["qa-1"]), cause="product"))
    run.poll(3)

    assert run.rows("SELECT workflow_state, paused_head, paused_question_id FROM ticket_state") == [
        ("waiting-max", HEAD_3, "v3")
    ]
    [(q3_run_id,)] = run.rows("SELECT run_id FROM qa_runs WHERE comment_id = 'q3'")
    [q3_row] = run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q3'")
    q3_comment = next(comment for comment in run.thread.comments if comment.id == "q3")
    assert run.rows(
        "SELECT qa_report_id, qa_head, qa_run_id, qa_report_revision FROM review_events WHERE comment_id = 'v3'"
    ) == [("q3", HEAD_3, q3_run_id, report_revision(q3_comment))]

    run.post(
        "go-overrule-3",
        f"<!-- orch:v1 kind=go from=approver role=approver risk=high state=building head={HEAD_3} -->\n"
        "Overrule the finding: qa-1.\n",
    )
    run.poll()

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
    assert run.rows("SELECT head, qa_run_id, report_id, scenario_id, verdict_id, comment_id FROM qa_overrules") == [
        (HEAD_3, q3_run_id, "q3", "qa-1", "v3", "go-overrule-3")
    ]

    run.finish("codex", "v3b")
    states_before_approve = list(run.actions.states)
    fix_count_before_approve = run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0]
    run.post("v3b", verdict(HEAD_3, "APPROVE", "3/3"))
    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_3, approve_id="v3b") == HonorOverrule("q3")
    run.poll(3)

    assert run.rows("SELECT head, reasons FROM ship_holds") == [(HEAD_3, "paths")]
    assert run.rows("SELECT count(*) FROM jobs WHERE action = 'fix'")[0][0] == fix_count_before_approve
    _assert_single_exit_and_preserved_qa(
        run,
        tmp_path,
        expected_state="awaiting-ok",
        states_before=states_before_approve,
        expected_transitions=["awaiting-ok"],
        expected_handoffs=[],
        original_qa_rows=[("q2", q2_row), ("q3", q3_row)],
    )

    states_before_ok = list(run.actions.states)
    run.post("ok-3", f"<!-- orch:v1 kind=ok head={HEAD_3} -->\nOK after fresh verification.\n")
    run.poll(2)

    assert run.actions.approvals == []
    assert run.rows(
        "SELECT question_id, answer_id, choice, answerer, answered_at FROM decisions WHERE question_id = 'q-hist'"
    ) == historical_decisions
    _assert_single_exit_and_preserved_qa(
        run,
        tmp_path,
        expected_state="handed-off",
        states_before=states_before_ok,
        expected_transitions=["handed-off"],
        expected_handoffs=[HEAD_3],
        original_qa_rows=[("q2", q2_row), ("q3", q3_row)],
        clear_verdict_id="v3b",
    )

    _seed_later_qa_report(run, head=HEAD_3, report_id="q3-after", run_id="qa-after-3", round_number=3)
    assert run.dispatcher.qa.gate(run.thread.snapshot(), "APPROVE", HEAD_3, approve_id="v3b") == FixFromQa("q3-after")
    assert run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q2'") == [q2_row]
    assert run.rows("SELECT * FROM qa_runs WHERE comment_id = 'q3'") == [q3_row]
