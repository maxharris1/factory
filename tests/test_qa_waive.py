from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from lib.approver_commands import SlashQaWaive, parse_slash_qa, parse_slash_qa_waive
from lib.dispatch import constants, questions
from lib.dispatch.qa import Covered, Missing, Proceed, Running, decide_gate
from lib.dispatch.schema import StateSchema
from lib.dispatcher import Comment
from lib.queue import SQLiteJobQueue
from tests.qa_support import HEAD_A, HEAD_B, REPO, TICKET, Harness, qa_config, ready, scenarios

SHA_LOWER = "0123456789abcdef0123456789abcdef01234567"
SHA_UPPER = SHA_LOWER.upper()
SHA_MIXED = "0123456789AbCdEf0123456789aBcDeF01234567"
SHA_OTHER = "fedcba9876543210fedcba9876543210fedcba98"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (f"/qa waive {SHA_LOWER}", SlashQaWaive(head=SHA_LOWER, reason=None)),
        (f"  \n  /qa   waive  {SHA_LOWER}  \n\n", SlashQaWaive(head=SHA_LOWER, reason=None)),
        (f"/QA Waive {SHA_UPPER}", SlashQaWaive(head=SHA_LOWER, reason=None)),
        (f"/Qa WAIVE {SHA_MIXED}", SlashQaWaive(head=SHA_LOWER, reason=None)),
        (
            f"/qa waive {SHA_LOWER}\nmanual verification passed",
            SlashQaWaive(head=SHA_LOWER, reason="manual verification passed"),
        ),
        (
            f"/qa waive {SHA_UPPER}\n\n  verified on staging  \n",
            SlashQaWaive(head=SHA_LOWER, reason="verified on staging"),
        ),
        (
            f"/qa waive {SHA_LOWER}\n  first line  \n\n  second line\nthird line  ",
            SlashQaWaive(head=SHA_LOWER, reason="first line\nsecond line\nthird line"),
        ),
    ],
)
def test_parser_accepts_valid_qa_waive_commands(body: str, expected: SlashQaWaive) -> None:
    assert parse_slash_qa_waive(body) == expected


@pytest.mark.parametrize(
    "body",
    [
        "",
        "   \n\t\n  ",
        "/qa",
        "/qa waive",
        f"/qa waive {SHA_LOWER[:39]}",
        f"/qa waive {SHA_LOWER}0",
        f"/qa waive {'g' * 40}",
        "/qa waive " + "\ufb00" * 20,
        f"/qa waive {SHA_LOWER} extra",
        f"please /qa waive {SHA_LOWER}",
        "/qa right",
        "/qa wrong",
        "/qa wrong cursor-cloud",
        "/go",
        f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={SHA_LOWER} -->\n/qa waive {SHA_LOWER}",
        f"`orch:v1 kind=ready from=claude-bot role=builder head={SHA_LOWER}`\n/qa waive {SHA_LOWER}",
        f"<!-- orch:v1 kind=questions from=gemini-bot role=builder -->\n/qa waive {SHA_LOWER}",
    ],
)
def test_parser_rejects_non_matching_and_handoff_headers(body: str) -> None:
    assert parse_slash_qa_waive(body) is None


def test_parser_disjoint_from_parse_slash_qa() -> None:
    assert parse_slash_qa(f"/qa waive {SHA_LOWER}") is None
    assert parse_slash_qa(f"/qa waive {SHA_LOWER}\nmanual check") is None
    assert parse_slash_qa_waive("/qa right") is None
    assert parse_slash_qa_waive("/qa wrong") is None
    assert parse_slash_qa_waive(f"/qa right {SHA_LOWER}") is None


def _make_schema(db_path: Path) -> tuple[SQLiteJobQueue, StateSchema]:
    queue = SQLiteJobQueue(db_path, clock=lambda: 0.0)
    return queue, StateSchema(state_path=db_path, connect=queue.connect)


def test_qa_waivers_schema_columns_constraints_and_primary_key(tmp_path: Path) -> None:
    db = tmp_path / "fresh.db"
    queue, schema = _make_schema(db)
    schema.initialize()

    with queue.connect() as connection:
        info = connection.execute("PRAGMA table_info(qa_waivers)").fetchall()
        columns = [
            (row["name"], row["type"], row["notnull"], row["pk"])
            for row in info
        ]
        assert columns == [
            ("repo", "TEXT", 1, 1),
            ("ticket_id", "TEXT", 1, 2),
            ("head", "TEXT", 1, 3),
            ("comment_id", "TEXT", 1, 0),
            ("author", "TEXT", 1, 0),
            ("waived_at", "REAL", 1, 0),
            ("reason", "TEXT", 0, 0),
        ]

        connection.execute(
            """
            INSERT INTO qa_waivers (repo, ticket_id, head, comment_id, author, waived_at, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("owner/repo", "42", SHA_LOWER, "c-1", "maxharris1", 100.0, None),
        )
        connection.execute(
            """
            INSERT INTO qa_waivers (repo, ticket_id, head, comment_id, author, waived_at, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("owner/repo", "42", SHA_OTHER, "c-2", "maxharris1", 101.0, "verified"),
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """
                INSERT INTO qa_waivers (repo, ticket_id, head, comment_id, author, waived_at, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("owner/repo", "42", SHA_LOWER, "c-3", "maxharris1", 102.0, "duplicate"),
            )


def test_qa_waivers_schema_initialize_is_idempotent_and_migrates_existing_db(tmp_path: Path) -> None:
    db = tmp_path / "existing.db"
    queue, schema = _make_schema(db)
    schema.initialize()

    with queue.connect() as connection:
        connection.execute("DROP TABLE qa_waivers")
        connection.commit()

    schema.initialize()
    with queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO qa_waivers (repo, ticket_id, head, comment_id, author, waived_at, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("owner/repo", "7", SHA_LOWER, "c-10", "maxharris1", 200.0, "keep me"),
        )
        connection.commit()

    schema.initialize()
    with queue.connect() as connection:
        rows = connection.execute(
            "SELECT repo, ticket_id, head, comment_id, author, waived_at, reason FROM qa_waivers"
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            ("owner/repo", "7", SHA_LOWER, "c-10", "maxharris1", 200.0, "keep me"),
        ]


def test_pause_clears_exported_from_constants_and_shared_with_questions() -> None:
    assert constants.PAUSE_CLEARS == {
        "paused_action": None,
        "paused_recipient": None,
        "paused_head": None,
        "paused_generation": None,
        "paused_question_id": None,
        "paused_question_text": None,
        "paused_plan_text": None,
        "paused_evidence_state": None,
    }
    assert questions.PAUSE_CLEARS is constants.PAUSE_CLEARS
    assert not hasattr(questions, "_PAUSE_CLEARS")


def _seed_waiver(
    run: Harness, head: str, author: str = "maxharris1", reason: str | None = "verified on staging"
) -> None:
    with run.queue.connect() as connection:
        connection.execute(
            "INSERT INTO qa_waivers (repo, ticket_id, head, comment_id, author, waived_at, reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (REPO.lower(), TICKET, head, "w1", author, run.now[0], reason),
        )
        connection.commit()


def _harness(tmp_path: Path, **kwargs: object) -> Harness:
    return Harness(tmp_path, qa_config(gate="block"), **kwargs)


def _enqueue(run: Harness, head: str) -> None:
    run.post(f"r-{head[:7]}", ready(head, body=scenarios("qa-1")), head=head)
    approve = Comment(id="v1", author="codex-bot", body="", created_at=run.now[0])
    run.dispatcher.qa.enqueue(run.thread.snapshot(), approve, head=head, review_round=1, trigger="approve")


def test_waived_head_reads_covered_and_approve_proceeds(tmp_path: Path) -> None:
    run = _harness(tmp_path)
    _seed_waiver(run, HEAD_A)
    ticket = run.thread.snapshot()
    assert run.dispatcher.qa.status(ticket, HEAD_A) == Covered(report_id=None)
    with run.queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO qa_runs (
                run_id, repo, ticket_id, head, round, scope, runner, arm, state, result, started_at, job_id
            ) VALUES ('env', ?, ?, ?, 1, 'full', 'claude-cloud', 'primary', 'reported', 'BLOCKED', 0, 'j-env')
            """,
            (REPO.lower(), TICKET, HEAD_A),
        )
        connection.commit()
    status = run.dispatcher.qa.status(ticket, HEAD_A)
    assert status == Covered(report_id=None)
    assert decide_gate("APPROVE", status) == Proceed()


def test_open_primary_run_beats_the_waiver(tmp_path: Path) -> None:
    run = _harness(tmp_path)
    _enqueue(run, HEAD_A)
    _seed_waiver(run, HEAD_A)
    ticket = run.thread.snapshot()
    assert run.dispatcher.qa.status(ticket, HEAD_A) == Running()
    assert run.dispatcher.qa.held(ticket, HEAD_A, False) is None


def test_decide_queues_nothing_for_a_waived_head(tmp_path: Path) -> None:
    run = _harness(tmp_path)
    _seed_waiver(run, HEAD_A)
    _enqueue(run, HEAD_A)
    assert run.qa_runs() == []
    assert run.qa_jobs() == []


def test_decide_rechecks_the_waiver_inside_its_transaction(tmp_path: Path) -> None:
    holder: list[Harness] = []

    def diff(*_args: object) -> None:
        _seed_waiver(holder[0], HEAD_A)

    run = _harness(tmp_path, qa_diff=diff)
    holder.append(run)
    _enqueue(run, HEAD_A)
    assert run.rows("SELECT head FROM qa_waivers") == [(HEAD_A,)]
    assert run.qa_runs() == []
    assert run.qa_jobs() == []


@pytest.mark.parametrize(
    ("reason", "summary"),
    [
        ("verified on staging", f"QA waived by maxharris1 at {HEAD_A[:7]}: verified on staging."),
        (None, f"QA waived by maxharris1 at {HEAD_A[:7]}."),
    ],
)
def test_held_reports_the_waiver(tmp_path: Path, reason: str | None, summary: str) -> None:
    run = _harness(tmp_path)
    _seed_waiver(run, HEAD_A, reason=reason)
    assert run.dispatcher.qa.held(run.thread.snapshot(), HEAD_A, False) == {
        "result": None,
        "reason": "qa-waived",
        "author": "maxharris1",
        "note": reason,
        "summary": summary,
    }


def test_new_head_ignores_an_older_waiver(tmp_path: Path) -> None:
    run = _harness(tmp_path)
    _seed_waiver(run, HEAD_A)
    ticket = run.thread.snapshot()
    assert run.dispatcher.qa.status(ticket, HEAD_B) == Missing()
    _enqueue(run, HEAD_B)
    assert [(head, state) for head, _scope, _runner, arm, state, *_ in run.qa_runs() if arm == "primary"] == [
        (HEAD_B, "queued")
    ]
    assert [job["head"] for job in run.qa_jobs()] == [HEAD_B]
    assert run.dispatcher.qa.status(ticket, HEAD_B) == Running()
    run.now[0] += 10**6
    held = run.dispatcher.qa.held(ticket, HEAD_B, False)
    assert held is not None and held["reason"] == "timeout"
