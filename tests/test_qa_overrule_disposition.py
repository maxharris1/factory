from __future__ import annotations

import dataclasses
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path

import pytest

from lib.dispatch.qa import Failed, FixFromQa
from tests.qa_support import REPO, TICKET, Harness, qa_report, ready, scenarios, verdict
from tests.test_qa_gate_table import blocking

HEAD_2 = "2" * 40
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


def _qa_fail_body(failed: Sequence[str], *, report_url: str = "https://example.test/run/1") -> str:
    rows = "".join(
        f"| {qa_id} | ac-1 | {'Failed' if qa_id in failed else 'Verified'} | {report_url} |\n"
        for qa_id in ("qa-1", "qa-2")
    )
    return f"- [blocking] f-1 saved draft disappears\nEvidence: {report_url}\n" + rows


def _qa_round(run: Harness, number: int, failed: Sequence[str], cap: int = 3) -> None:
    head = str(number) * 40
    if number > 1:
        run.finish("claude", f"r{number}")
    run.post(f"r{number}", ready(head, f"{number}/{cap}", body=scenarios("qa-1", "qa-2")), head=head)
    run.poll()
    run.finish("codex", f"v{number}")
    run.post(f"v{number}", verdict(head, "APPROVE", f"{number}/{cap}"))
    run.post(f"q{number}", qa_report(head, "FAIL", body=_qa_fail_body(failed), cause="product"))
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
    run.post("go-overrule", OVERRULE_GO)
    run.poll()

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("review",)]
    assert run.rows(
        "SELECT repo, ticket_id, head, report_id, scenario_id, verdict_id, comment_id, author, overruled_at"
        " FROM qa_overrules"
    ) == [(REPO.lower(), TICKET, HEAD_2, "q2", "qa-1", "v2", "go-overrule", "maxharris1", overrule_time)]
    assert run.rows("SELECT * FROM qa_waivers") == []

    qa_runs_after = run.rows("SELECT * FROM qa_runs ORDER BY rowid")
    report_after = next(comment for comment in run.thread.comments if comment.id == "q2")
    assert qa_runs_after == qa_runs_before
    assert report_after == report_before

    ticket = run.thread.snapshot()
    assert run.dispatcher.qa.status(ticket, HEAD_2) == Failed("q2")
    assert run.rows(
        """
        SELECT o.report_id, o.scenario_id, o.comment_id, q.state, q.result, d.question_id
        FROM qa_overrules AS o
        JOIN qa_runs AS q
          ON q.repo = o.repo AND q.ticket_id = o.ticket_id
         AND q.head = o.head AND q.comment_id = o.report_id
        JOIN decisions AS d
          ON d.repo = o.repo AND d.ticket_id = o.ticket_id
         AND d.question_id = o.verdict_id AND d.answer_id = o.comment_id
        """
    ) == [("q2", "qa-1", "go-overrule", "reported", "FAIL", "v2")]

    run.poll()
    assert run.rows("SELECT count(*) FROM qa_overrules") == [(1,)]


def test_a_later_report_at_the_same_head_is_judged_on_its_own(tmp_path: Path) -> None:
    run = _parked_qa_repeat(tmp_path)
    run.post("go-overrule", OVERRULE_GO)
    run.poll()

    later_body = _qa_fail_body(["qa-1"], report_url="https://example.test/run/2")
    run.post("q2-later", qa_report(HEAD_2, "FAIL", runner="cursor-cloud", body=later_body, cause="product"))
    with run.queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO qa_runs (
                run_id, repo, ticket_id, head, round, scope, runner, arm,
                state, result, cause, comment_id, started_at, finished_at, job_id
            ) VALUES (
                'qa-later', ?, ?, ?, 2, 'full', 'cursor-cloud', 'primary',
                'reported', 'FAIL', 'product', 'q2-later', 1100.0, 1110.0, 'job-qa-later'
            )
            """,
            (REPO.lower(), TICKET, HEAD_2),
        )
        connection.commit()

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
        connection.commit()

    upgraded = Harness(tmp_path, blocking())
    with upgraded.queue.connect() as connection:
        info = connection.execute("PRAGMA table_info(qa_overrules)").fetchall()
        assert [(row["name"], row["pk"]) for row in info] == [
            ("repo", 1),
            ("ticket_id", 2),
            ("head", 3),
            ("report_id", 4),
            ("scenario_id", 5),
            ("verdict_id", 0),
            ("comment_id", 0),
            ("author", 0),
            ("overruled_at", 0),
        ]
        connection.execute(
            """
            INSERT INTO qa_overrules (
                repo, ticket_id, head, report_id, scenario_id,
                verdict_id, comment_id, author, overruled_at
            ) VALUES ('r/a', '1', ?, 'q2', 'qa-1', 'v2', 'go-1', 'maxharris1', 1000.0)
            """,
            (HEAD_2,),
        )
        connection.execute(
            """
            INSERT INTO qa_overrules (
                repo, ticket_id, head, report_id, scenario_id,
                verdict_id, comment_id, author, overruled_at
            ) VALUES ('r/a', '1', ?, 'q2-later', 'qa-1', 'v3', 'go-2', 'maxharris1', 1030.0)
            """,
            (HEAD_2,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """
                INSERT INTO qa_overrules (
                    repo, ticket_id, head, report_id, scenario_id,
                    verdict_id, comment_id, author, overruled_at
                ) VALUES ('r/a', '1', ?, 'q2', 'qa-1', 'v2', 'go-3', 'maxharris1', 1060.0)
                """,
                (HEAD_2,),
            )
