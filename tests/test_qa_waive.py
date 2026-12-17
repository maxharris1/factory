from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from lib.approver_commands import SlashQaWaive, parse_slash_qa, parse_slash_qa_waive
from lib.dispatch import constants, questions
from lib.dispatch.qa import Covered, Missing, Proceed, Running, decide_gate
from lib.dispatch.schema import StateSchema
from lib.dispatcher import CIResult, Comment
from lib.factory_md import HoldConfig
from lib.queue import SQLiteJobQueue
from tests.merge_queue_support import Board, PR, sha
from tests.qa_support import HEAD_A, HEAD_B, REPO, TICKET, Harness, qa_config, qa_report, ready, scenarios, verdict
from tests.test_qa_gate_merge_queue import _approve_evidence_check, _carried_approval, _qa_reports
from tests.test_qa_gate_table import DRIFT_BODY, _approved_with, _outcome, _reviewing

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
        connection.execute("ALTER TABLE ticket_state DROP COLUMN paused_qa_state")
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state, paused_action) "
            "VALUES (?, ?, 'waiting-max', 'qa')",
            (REPO, TICKET),
        )
        connection.commit()

    schema.initialize()
    with queue.connect() as connection:
        pause = connection.execute("SELECT workflow_state, paused_action, paused_qa_state FROM ticket_state").fetchone()
        assert tuple(pause) == ("waiting-max", "qa", None)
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
        "paused_qa_state": None,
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


def _block_qa_twice(run: Harness) -> None:
    for report in ("q1", "q2"):
        run.post(report, qa_report(HEAD_A, "BLOCKED", body="QA lane timed out."))
        run.finish("qa", report)
        run.poll(2)
    assert run.rows("SELECT workflow_state, review_round, paused_action FROM ticket_state") == [
        ("waiting-max", 0, "qa")
    ]
    assert run.actions.handoffs == []
    assert len(run.qa_jobs()) == 2


def _park_qa(run: Harness) -> Harness:
    _reviewing(run)
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    _block_qa_twice(run)
    return run


@pytest.fixture
def parked(tmp_path: Path) -> Harness:
    return _park_qa(_harness(tmp_path))


@pytest.fixture
def held_parked(tmp_path: Path) -> Harness:
    run = _harness(tmp_path)
    base = run.thread.base
    hold = HoldConfig(approver="maxharris1")
    run.thread.base = replace(
        base, factory=replace(base.factory, hold=hold), labels=(hold.label,), label_events=(), changed_files=()
    )
    return _park_qa(run)


def _waive(run: Harness, head: str = HEAD_A, reason: str | None = None) -> str:
    body = f"/qa waive {head}" + (f"\n{reason}" if reason else "")
    comment = run.post("w1", body)
    command = parse_slash_qa_waive(body)
    assert command is not None
    return run.dispatcher.qa.waive(run.thread.snapshot(), comment, command)


def test_waive_records_the_full_head_and_resumes_review(parked: Harness) -> None:
    with parked.queue.connect() as connection:
        connection.execute("UPDATE ticket_state SET paused_head = ?", (HEAD_A[:7],))
    assert _waive(parked, reason="verified on staging") == "qa-waived"
    assert parked.rows(
        "SELECT repo, ticket_id, head, comment_id, author, waived_at, reason FROM qa_waivers"
    ) == [(REPO, TICKET, HEAD_A, "w1", "maxharris1", parked.now[0], "verified on staging")]
    columns = ", ".join(constants.PAUSE_CLEARS)
    assert parked.rows(f"SELECT workflow_state, {columns} FROM ticket_state") == [
        ("review", *constants.PAUSE_CLEARS.values())
    ]
    assert parked.rows(
        "SELECT from_state, to_state, source FROM ticket_transitions ORDER BY rowid DESC LIMIT 1"
    ) == [("waiting-max", "review", "qa-waived")]
    assert parked.actions.states[-1] == "review"
    assert len(parked.qa_jobs()) == 2


def _waiver_snapshot(run: Harness) -> dict[str, list[tuple]]:
    return {
        table: run.rows(f"SELECT * FROM {table} ORDER BY rowid")
        for table in ("ticket_state", "qa_waivers", "ticket_transitions", "jobs", "qa_runs")
    }


@pytest.fixture
def older_primary(parked: Harness) -> Harness:
    with parked.queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO qa_runs (
                rowid, run_id, repo, ticket_id, head, round, scope, runner, arm, state, started_at, job_id
            ) VALUES (0, 'older', ?, ?, ?, 1, 'full', 'cursor-cloud', 'primary', 'running', 0, 'j-older')
            """,
            (REPO, TICKET, HEAD_A),
        )
    return parked


def test_status_is_running_while_an_older_primary_run_is_open(older_primary: Harness) -> None:
    assert older_primary.dispatcher.qa.status(older_primary.thread.snapshot(), HEAD_A) == Running()


def test_waive_rejects_while_an_older_primary_run_is_open(older_primary: Harness) -> None:
    before = _waiver_snapshot(older_primary)
    for _ in range(2):
        assert _waive(older_primary) == "rejected-qa-waive-qa-running"
        assert _waiver_snapshot(older_primary) == before


@pytest.fixture
def parked_merge_queue(tmp_path: Path) -> tuple[Board, PR]:
    board, pr = _carried_approval(tmp_path)
    _qa_reports(board, pr, "qa-2", "BLOCKED")
    _qa_reports(board, pr, "qa-3", "BLOCKED")
    assert board.state("42")["workflow_state"] == "waiting-max"
    return board, pr


def test_waive_resumes_a_merge_queue_park_and_merges(parked_merge_queue: tuple[Board, PR]) -> None:
    board, pr = parked_merge_queue
    assert board.state("42")["paused_qa_state"] == "merge-queue"
    reviews = board.jobs("review")
    comment = Comment(id="w1", author="maxharris1", body=f"/qa waive {pr.head}", created_at=board.now[0])
    command = SlashQaWaive(head=pr.head, reason=None)
    assert board.dispatcher.qa.waive(board.snapshot(pr), comment, command) == "qa-waived"
    assert board.state("42")["workflow_state"] == "merge-queue"
    assert board.actions.states[-1] == "merge-queue"
    with board.queue.connect() as connection:
        transition = connection.execute(
            "SELECT from_state, to_state FROM ticket_transitions WHERE source = 'qa-waived'"
        ).fetchone()
        assert tuple(transition) == ("waiting-max", "merge-queue")
    for _ in range(5):
        board.poll()
    assert board.actions.merges == [(True, sha(2))]
    assert len(board.jobs("qa")) == 3
    assert board.jobs("review") == reviews


def test_answers_resume_a_merge_queue_qa_park_to_the_merge_queue(parked_merge_queue: tuple[Board, PR]) -> None:
    board, pr = parked_merge_queue
    board.post(pr, "a1", "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nRetry QA.", "grok-login")
    board.poll()
    assert board.outcome("a1") == "resumed-qa"
    assert board.state("42")["workflow_state"] == "merge-queue"
    assert board.state("42")["paused_qa_state"] is None
    assert [job["head"] for job in board.jobs("qa") if job["state"] == "queued"] == [sha(2)]
    assert board.actions.merges == []
    board.post(pr, "qa-4", qa_report(sha(2), "PASS"), "grok-login")
    board.queue.finish(board.claim("qa").id, owner="qa", handoff_comment_id="qa-4")
    board.poll()
    board.poll()
    assert board.outcome("qa-4") == "qa-reported"
    _approve_evidence_check(board, pr, "e2")
    assert board.actions.merges == [(True, sha(2))]


def test_waive_resumes_a_fixing_park_without_a_second_review(tmp_path: Path) -> None:
    run = _harness(tmp_path)
    run.thread.base = replace(run.thread.base, factory=replace(run.thread.base.factory, start_before_ci=True))
    _reviewing(run)
    run.thread.ci[HEAD_A] = CIResult("failure")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll(2)
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("fixing",)]
    run.finish("claude", "r2")
    run.thread.ci[HEAD_A] = CIResult("success")
    run.post("r2", ready(HEAD_A, body=scenarios("qa-1")))
    run.poll()
    _block_qa_twice(run)
    run.post("w1", f"/qa waive {HEAD_A}")
    run.poll()
    assert _outcome(run, "w1") == ("qa-waived",)
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("fixing",)]
    run.poll(2)
    assert run.rows("SELECT state FROM jobs WHERE action = 'review'") == [("done",)]
    assert run.actions.handoffs == [HEAD_A]


@pytest.mark.parametrize("saved", ["awaiting-ok", "waiting-external", None])
def test_waive_restores_saved_state_or_defaults_to_review_for_old_parks(parked: Harness, saved: str | None) -> None:
    with parked.queue.connect() as connection:
        connection.execute("UPDATE ticket_state SET paused_qa_state = ?", (saved,))
    assert _waive(parked) == "qa-waived"
    assert parked.rows("SELECT workflow_state, paused_qa_state FROM ticket_state") == [(saved or "review", None)]


def test_waive_rolls_back_if_the_transition_fails(parked: Harness) -> None:
    with parked.queue.connect() as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_transition BEFORE INSERT ON ticket_transitions
            BEGIN SELECT RAISE(ABORT, 'transition failed'); END
            """
        )
    before = _waiver_snapshot(parked)
    labels = parked.actions.states.copy()
    with pytest.raises(sqlite3.IntegrityError, match="transition failed"):
        _waive(parked)
    assert _waiver_snapshot(parked) == before
    assert parked.actions.states == labels


@pytest.mark.parametrize(
    ("rejection", "setup", "command_head", "current_head"),
    [
        ("not-paused", "DELETE FROM ticket_state", HEAD_A, HEAD_A),
        ("not-paused", "UPDATE ticket_state SET workflow_state = 'review'", HEAD_A, HEAD_A),
        (
            "evidence-check",
            "UPDATE ticket_state SET paused_evidence_state = 'review', paused_action = 'review'",
            HEAD_A, HEAD_A,
        ),
        ("not-qa-pause", "UPDATE ticket_state SET paused_action = 'review'", HEAD_A, HEAD_A),
        ("other-head", None, HEAD_B, HEAD_B),
        ("other-head", None, HEAD_A, HEAD_B),
        ("other-head", "UPDATE ticket_state SET paused_head = NULL", HEAD_A, HEAD_A),
        ("other-head", None, HEAD_A, None),
        ("qa-running", "UPDATE qa_runs SET state = 'queued', result = NULL WHERE comment_id = 'q2'", HEAD_A, HEAD_A),
        ("drift", "UPDATE qa_runs SET result = 'FAIL', cause = 'drift' WHERE comment_id = 'q2'", HEAD_A, HEAD_A),
        ("not-parked", "DELETE FROM qa_runs WHERE comment_id = 'q1'", HEAD_A, HEAD_A),
        ("not-parked", "UPDATE qa_runs SET result = 'FAIL', cause = 'product' WHERE comment_id = 'q2'", HEAD_A, HEAD_A),
    ],
)
def test_waive_rejects_without_writes(
    parked: Harness, rejection: str, setup: str | None, command_head: str, current_head: str | None
) -> None:
    if setup:
        with parked.queue.connect() as connection:
            connection.execute(setup)
    parked.thread.head = current_head

    before = _waiver_snapshot(parked)
    labels = parked.actions.states.copy()
    assert _waive(parked, command_head) == f"rejected-qa-waive-{rejection}"
    assert _waiver_snapshot(parked) == before
    assert parked.actions.states == labels


def test_waive_releases_the_parked_approve_on_the_next_poll(parked: Harness) -> None:
    assert _waive(parked) == "qa-waived"
    assert parked.actions.handoffs == []
    parked.poll()
    assert parked.actions.handoffs == [HEAD_A]
    assert len(parked.qa_jobs()) == 2


def test_4704_hold_ok_then_slash_waive_ships_without_another_run(held_parked: Harness) -> None:
    run = held_parked
    runs = run.qa_runs()
    assert run.rows("SELECT result FROM qa_runs") == [("BLOCKED",), ("BLOCKED",)]
    assert _outcome(run, "v1") is None
    run.post("ok", f"<!-- orch:v1 kind=ok head={HEAD_A} -->")
    run.poll()
    assert _outcome(run, "ok") == ("hold-ok",)
    assert run.rows("SELECT workflow_state, paused_action FROM ticket_state") == [("waiting-max", "qa")]
    assert run.rows("SELECT * FROM qa_waivers") == []
    assert run.qa_runs() == runs
    assert len(run.qa_jobs()) == 2

    run.post("w1", f"/qa waive {HEAD_A}\nVerified locally")
    run.poll()
    assert _outcome(run, "w1") == ("qa-waived",)
    assert run.rows("SELECT head, author, reason FROM qa_waivers") == [(HEAD_A, "maxharris1", "Verified locally")]
    assert run.rows("SELECT workflow_state, paused_action FROM ticket_state") == [("review", None)]
    assert run.actions.handoffs == []
    run.poll()
    assert run.actions.handoffs == [HEAD_A]
    assert _outcome(run, "v1") == ("handed-off",)
    assert run.qa_runs() == runs
    assert len(run.qa_jobs()) == 2


def test_slash_waive_releases_parked_approve(parked: Harness) -> None:
    parked.post("w1", f"/qa waive {HEAD_A}")
    parked.poll()
    assert _outcome(parked, "w1") == ("qa-waived",)
    assert parked.rows("SELECT workflow_state, paused_head FROM ticket_state") == [("review", None)]
    parked.poll()
    assert parked.actions.handoffs == [HEAD_A]
    assert len(parked.qa_jobs()) == len(parked.qa_runs()) == 2


def test_slash_waive_does_not_clear_a_ship_hold(held_parked: Harness) -> None:
    held_parked.post("w1", f"/qa waive {HEAD_A}")
    held_parked.poll(2)
    assert _outcome(held_parked, "w1") == ("qa-waived",)
    assert held_parked.rows("SELECT workflow_state FROM ticket_state") == [("awaiting-ok",)]
    assert held_parked.actions.handoffs == []
    assert len(held_parked.qa_jobs()) == len(held_parked.qa_runs()) == 2


def _assert_rejected(run: Harness, outcome: str) -> None:
    expected = _waiver_snapshot(run)
    labels = run.actions.states.copy()
    run.poll(2)
    assert _outcome(run, "w1") == (outcome,)
    assert run.rows(
        "SELECT recipient, json_extract(detail, '$.outcome') FROM jobs "
        "WHERE action = 'rejected' AND source_comment_id = 'w1'"
    ) == [("grok", outcome)]
    expected["jobs"] += run.rows("SELECT * FROM jobs WHERE action = 'rejected' AND source_comment_id = 'w1'")
    assert _waiver_snapshot(run) == expected
    assert run.actions.states == labels
    assert run.actions.handoffs == []


@pytest.mark.parametrize(
    ("login", "bot"),
    [("builder", "claude-bot"), ("reviewer", "codex-bot"), ("qa", "grok-bot"), ("orchestrator", "grok-bot")],
)
def test_slash_waive_from_non_approver_is_rejected(parked: Harness, login: str, bot: str) -> None:
    parked.dispatcher.trusted_logins["github"][login] = frozenset({bot})
    parked.post("w1", f"/qa waive {HEAD_A}", author=login)
    _assert_rejected(parked, "rejected-qa-waive-author")


def test_untrusted_slash_waive_cannot_wake_the_orchestrator(parked: Harness) -> None:
    before = _waiver_snapshot(parked)
    parked.post("w1", f"/qa waive {HEAD_A}", author="stranger")
    parked.poll()
    assert _outcome(parked, "w1") == ("rejected-qa-waive-author",)
    assert _waiver_snapshot(parked) == before


def test_edited_slash_waive_is_rejected(parked: Harness) -> None:
    now = parked.now[0]
    parked.thread.post("w1", f"/qa waive {HEAD_A}", at=now - 1, edited_at=now)
    _assert_rejected(parked, "rejected-edited")
    assert parked.rows("SELECT reason FROM needs_attention") == [("edited-comment",)]


@pytest.mark.parametrize(
    ("command_head", "current_head"),
    [(HEAD_B, HEAD_A), (HEAD_B, HEAD_B), (HEAD_A, HEAD_B)],
    ids=["neither", "current-only", "paused-only"],
)
def test_slash_waive_requires_both_heads(parked: Harness, command_head: str, current_head: str) -> None:
    parked.post("w1", f"/qa waive {command_head}", head=current_head)
    _assert_rejected(parked, "rejected-qa-waive-other-head")


def test_slash_waive_cannot_override_skill_drift(tmp_path: Path) -> None:
    run = _approved_with(tmp_path, "drift", DRIFT_BODY)
    assert run.rows("SELECT workflow_state, paused_action FROM ticket_state") == [("waiting-max", "qa")]
    run.post("w1", f"/qa waive {HEAD_A}")
    _assert_rejected(run, "rejected-qa-waive-drift")


@pytest.mark.parametrize(
    ("state", "evidence", "rejection"),
    [("review", None, "not-paused"), ("waiting-max", None, "not-qa-pause"), ("waiting-max", "review", "evidence-check")],
)
def test_slash_waive_requires_a_qa_pause(tmp_path: Path, state: str, evidence: str | None, rejection: str) -> None:
    run = _harness(tmp_path)
    _reviewing(run)
    if state == "waiting-max":
        with run.queue.connect() as connection:
            connection.execute(
                "UPDATE ticket_state SET workflow_state = ?, paused_action = 'review', paused_evidence_state = ?",
                (state, evidence),
            )
    run.post("w1", f"/qa waive {HEAD_A}")
    _assert_rejected(run, f"rejected-qa-waive-{rejection}")


def test_answers_on_qa_pause_still_requeues_qa(parked: Harness) -> None:
    parked.post("a1", "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nRetry QA.")
    parked.poll(2)
    assert _outcome(parked, "a1") == ("resumed-qa",)
    assert parked.rows("SELECT state, reason FROM qa_runs ORDER BY rowid") == [
        ("cancelled", "resumed-qa"),
        ("cancelled", "resumed-qa"),
        ("queued", None),
    ]
    assert [job["state"] for job in parked.qa_jobs()] == ["done", "done", "queued"]
    assert parked.rows("SELECT * FROM qa_waivers") == []


def test_new_head_after_slash_waive_requires_qa(parked: Harness) -> None:
    parked.post("w1", f"/qa waive {HEAD_A}")
    parked.poll()
    assert _outcome(parked, "w1") == ("qa-waived",)
    parked.thread.head = HEAD_B
    parked.poll()
    parked.finish("codex", "v2")
    parked.post("v2", verdict(HEAD_B, "APPROVE"))
    parked.poll()
    assert _outcome(parked, "v2") is None
    assert parked.rows("SELECT arm, state FROM qa_runs WHERE head = ?", HEAD_B) == [("primary", "queued")]
    assert [job["head"] for job in parked.qa_jobs()] == [HEAD_A, HEAD_A, HEAD_B]
    assert parked.dispatcher.qa.status(parked.thread.snapshot(), HEAD_B) == Running()
    assert parked.actions.handoffs == []
