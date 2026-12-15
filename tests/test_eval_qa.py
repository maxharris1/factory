"""#794: the weekly report's QA section, read from qa_runs and split by runner."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from lib import cli
from lib.dispatch.constants import STOPPED_POLL_SECONDS
from lib.dispatcher import CIResult, Comment
from lib.eval_report import build_metrics, render_metrics, render_metrics_json, render_qa
from lib.poll_source import _linear_comment
from tests.qa_support import REPO as QA_REPO
from tests.qa_support import TICKET as QA_TICKET
from tests.qa_support import HEAD_A, Harness, qa_config, qa_report, ready, scenarios, verdict
from tests.test_dispatcher import setup

REPO = "owner/repo"
IDENTITY = {"scenarios": ["qa-1"], "base_commit": "f" * 40}
DAY = datetime(2026, 11, 10, tzinfo=timezone.utc).timestamp()
SINCE = "2026-11-09T00:00:00Z"
UNTIL = "2026-11-15T23:59:59Z"


def _db(directory: Path) -> Path:
    _dispatcher, queue = setup(directory)
    return queue.path


def _run(
    connection: sqlite3.Connection,
    run_id: str,
    *,
    ticket: str = "12",
    head: str = "a" * 40,
    runner: str = "codex",
    arm: str = "primary",
    scope: str = "full",
    state: str = "reported",
    result: str | None = "PASS",
    minutes: float = 10,
    started_at: float = DAY,
    comment_id: str | None = None,
    review_round: int = 1,
    attempt: int = 1,
    detail: dict | None = None,
) -> None:
    finished = None if state in ("queued", "running") else started_at + minutes * 60
    job_id = None if scope == "none" else f"job-{run_id}"
    connection.execute(
        """
        INSERT INTO qa_runs (
            run_id, repo, ticket_id, head, round, attempt, scope, runner, arm, job_id,
            state, result, comment_id, started_at, finished_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id, REPO, ticket, head, review_round, attempt, scope, runner, arm, job_id,
            state, result if state == "reported" else None,
            comment_id or f"c-{run_id}", started_at, finished,
        ),
    )
    if job_id is None or detail is None:
        return
    connection.execute(
        """
        INSERT INTO jobs (
            id, dedupe_key, repo, ticket_id, action, recipient, source_comment_id,
            timeout_seconds, generation, attempt, head, detail, state, created_at, last_activity_at
        ) VALUES (?, ?, ?, ?, 'qa', 'orchestrator', 'src', 60, 1, ?, ?, ?, 'done', ?, ?)
        """,
        (
            job_id, job_id, REPO, ticket, attempt, head,
            json.dumps(detail),
            started_at, started_at,
        ),
    )


def _pair(connection: sqlite3.Connection, name: str, ticket: str, **arms: dict) -> None:
    _run(connection, f"{name}-p", ticket=ticket, **{"detail": IDENTITY, **arms.get("primary", {})})
    _run(
        connection, f"{name}-s", ticket=ticket,
        **{"detail": IDENTITY, "runner": "cursor", "arm": "shootout", **arms.get("shootout", {})},
    )


def _pairs(db: Path) -> list[str]:
    return [line for line in _section(db) if line.startswith("qa pairs")]


def _excluded(**counts: int) -> str:
    names = (
        "insufficient-identity", "missing-counterpart", "mismatched-identity",
        "same-runner", "incomplete-result", "ambiguous-arms",
    )
    return "qa pairs excluded " + " ".join(
        f"{name} {counts.get(name.replace('-', '_'), 0)}" for name in names
    )


def _approve(connection: sqlite3.Connection, ticket: str, head: str) -> None:
    comment_id = f"approve-{ticket}-{head[:7]}"
    connection.execute(
        "INSERT INTO verdict_heads (repo, ticket_id, comment_id, head, review_round, posted_at) "
        "VALUES (?, ?, ?, ?, 1, ?)",
        (REPO, ticket, comment_id, head, DAY),
    )
    connection.execute(
        "INSERT INTO ship_intents (repo, ticket_id, comment_id, head, policy, status) "
        "VALUES (?, ?, ?, ?, 'handoff', 'handed-off')",
        (REPO, ticket, comment_id, head),
    )


def _revise(connection: sqlite3.Connection, ticket: str, head: str) -> None:
    connection.execute(
        "INSERT INTO verdict_heads (repo, ticket_id, comment_id, head, review_round, posted_at) "
        "VALUES (?, ?, ?, ?, 1, ?)",
        (REPO, ticket, f"revise-{ticket}", head, DAY),
    )


def _section(db: Path) -> list[str]:
    return render_qa(build_metrics(db, since=SINCE, until=UNTIL)).splitlines()


def test_qa_section_reports_each_figure_split_by_runner(tmp_path: Path) -> None:
    db = _db(tmp_path)
    approved, revised = "b" * 40, "c" * 40
    with sqlite3.connect(db) as connection:
        _run(connection, "c1", scope="full", result="PASS", minutes=10)
        _run(connection, "c2", ticket="13", scope="targeted", result="FAIL", minutes=30, head=approved)
        _run(connection, "c3", ticket="14", scope="smoke", result="BLOCKED", minutes=20, head=revised)
        _run(connection, "c4", ticket="15", scope="full", state="running")
        _run(connection, "c5", ticket="16", scope="none", result="PASS")
        _run(connection, "c6", ticket="17", started_at=DAY - 7 * 86400, result="FAIL")
        _run(connection, "c7", ticket="18", scope="full", result="PARTIAL", minutes=20)
        _run(connection, "x1", runner="cursor", arm="shootout", scope="full", result="PASS", minutes=4)
        _run(
            connection, "x2", ticket="13", runner="cursor", arm="shootout", scope="targeted",
            result="FAIL", minutes=6, head=approved,
        )
        _run(
            connection, "x3", ticket="14", runner="cursor", arm="shootout", scope="smoke",
            result="FAIL", minutes=8, head=revised,
        )
        _approve(connection, "13", approved[:12])
        _revise(connection, "14", revised)

    lines = _section(db)

    assert lines[:2] == ["qa by runner", "window 2026-11-09T00:00:00Z to 2026-11-15T23:59:59Z"]
    codex = lines[lines.index("runner codex") + 1 : lines.index("runner cursor")]
    assert codex == [
        "runs full 3 targeted 1 smoke 1",
        "results PASS 1 FAIL 1 BLOCKED 1 PARTIAL 1",
        "median-minutes 20.00",
        "fail-on-approved-head 1",
        "wrong-fail not ruled",
        "wrong-pass not ruled",
    ]
    cursor = lines[lines.index("runner cursor") + 1 : lines.index("runner cursor") + 7]
    assert cursor == [
        "runs full 1 targeted 1 smoke 1",
        "results PASS 1 FAIL 2 BLOCKED 0 PARTIAL 0",
        "median-minutes 6.00",
        "fail-on-approved-head 1",
        "wrong-fail not ruled",
        "wrong-pass not ruled",
    ]


def test_rulings_count_wrong_fails_and_passes_per_runner(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with sqlite3.connect(db) as connection:
        _run(connection, "c1", result="FAIL")
        _run(connection, "c2", ticket="13", result="FAIL")
        _run(connection, "c3", ticket="14", result="PASS")
        _run(connection, "x1", runner="cursor", arm="shootout", result="PASS")
        for run_id, ruling in (("c1", "wrong"), ("c2", "right"), ("c3", "wrong")):
            connection.execute("UPDATE qa_runs SET ruling = ? WHERE run_id = ?", (ruling, run_id))

    lines = _section(db)

    codex = lines.index("runner codex")
    assert lines[codex + 5 : codex + 7] == ["wrong-fail 1", "wrong-pass 1"]
    cursor = lines.index("runner cursor")
    assert lines[cursor + 5 : cursor + 7] == ["wrong-fail not ruled", "wrong-pass not ruled"]


def test_a_snapshot_without_the_ruling_column_reports_not_ruled(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with sqlite3.connect(db) as connection:
        for column in ("ruling", "ruled_by", "ruled_at", "ruling_reason"):
            connection.execute(f"ALTER TABLE qa_runs DROP COLUMN {column}")
        _run(connection, "c1", result="FAIL")

    lines = _section(db)

    codex = lines.index("runner codex")
    assert lines[codex + 5 : codex + 7] == ["wrong-fail not ruled", "wrong-pass not ruled"]


def test_pairs_report_agreement_and_list_each_disagreeing_ticket_with_both_links(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    agree, disagree = "d" * 40, "e" * 40
    with sqlite3.connect(db) as connection:
        _run(connection, "p1", ticket="20", head=agree, result="PASS", detail=IDENTITY, comment_id="101")
        _run(
            connection, "s1", ticket="20", head=agree, runner="cursor", arm="shootout",
            result="PASS", detail=IDENTITY, comment_id="102",
        )
        _run(connection, "p2", ticket="21", head=disagree, result="PASS", detail=IDENTITY, comment_id="201")
        _run(
            connection, "s2", ticket="21", head=disagree, runner="cursor", arm="shootout",
            result="FAIL", detail=IDENTITY, comment_id="202",
        )
        _run(connection, "p3", ticket="22", result="FAIL", detail=IDENTITY, comment_id="301")
        _run(
            connection, "s3", ticket="22", runner="cursor", arm="shootout", state="running", detail=IDENTITY,
        )

    lines = _section(db)

    pairs = lines.index("qa pairs comparable 2 agreed 1 disagreed 1")
    assert lines[pairs + 1 :] == [
        "qa pairs excluded insufficient-identity 0 missing-counterpart 1 mismatched-identity 0"
        " same-runner 0 incomplete-result 0 ambiguous-arms 0",
        f"disagreed {REPO} 21 {disagree[:12]}"
        f" codex PASS https://github.com/{REPO}/pull/21#issuecomment-201"
        f" cursor FAIL https://github.com/{REPO}/pull/21#issuecomment-202",
    ]


def test_a_week_with_no_qa_run_prints_one_line_and_leaves_the_metrics_unchanged(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path / "now")
    with sqlite3.connect(db) as connection:
        _run(connection, "old", started_at=DAY - 7 * 86400)
        _run(connection, "none", ticket="13", scope="none")
    baseline = tmp_path / "o4.db"
    sqlite3.connect(baseline).close()

    current = build_metrics(db, since=SINCE, until=UNTIL)
    old = build_metrics(baseline)

    assert render_qa(current) == "qa no runs in the window\n"
    assert render_qa(old) == "qa unrecorded(no-qa_runs-table)\n"
    assert "qa" not in render_metrics(current, old).split()


def test_cli_prints_the_qa_section_after_the_metrics(tmp_path: Path, capsys) -> None:
    db = _db(tmp_path / "now")
    baseline = tmp_path / "o4.db"
    sqlite3.connect(baseline).close()
    args = ["--db", str(db), "--baseline", str(baseline), "--since", SINCE, "--until", UNTIL]

    assert cli.main(["eval-report", *args]) == 0

    metrics = build_metrics(db, since=SINCE, until=UNTIL)
    assert capsys.readouterr().out == render_metrics(metrics, build_metrics(baseline)) + (
        "qa no runs in the window\n"
    )


def test_a_fail_on_a_head_the_reviewer_approved_counts_while_ci_is_red(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config(gate="block"))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.post("101", qa_report(HEAD_A, "FAIL"))
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    snapshot = run.thread.snapshot
    run.thread.snapshot = lambda: replace(snapshot(), ci={HEAD_A: CIResult("failure")})
    run.poll()

    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'v1'") == [
        ("approve-ci-red",)
    ]
    lines = render_qa(build_metrics(run.queue.path)).splitlines()
    assert "fail-on-approved-head 1" in lines


def test_a_fail_on_a_head_the_reviewer_revised_does_not_count(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config(gate="block"))
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.post("101", qa_report(HEAD_A, "FAIL"))
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "REVISE"))
    run.poll()

    assert run.rows("SELECT verdict FROM verdict_heads WHERE comment_id = 'v1'") == [("REVISE",)]
    lines = render_qa(build_metrics(run.queue.path)).splitlines()
    assert "fail-on-approved-head 0" in lines


def _shootout_pair(run: Harness, comments: list[Comment]) -> None:
    run.post("r1", ready(HEAD_A, body=scenarios("qa-1")), head=HEAD_A)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_A, "APPROVE"))
    run.poll()
    run.now[0] += STOPPED_POLL_SECONDS
    run.thread.comments.extend(comments)
    run.poll()
    run.now[0] += STOPPED_POLL_SECONDS


def _disagreed(db: Path) -> list[str]:
    return [line for line in render_qa(build_metrics(db)).splitlines() if line.startswith("disagreed ")]


def test_a_disagreeing_linear_pair_links_both_recorded_linear_comments(tmp_path: Path) -> None:
    run = Harness(tmp_path, qa_config(shootout=True))
    issue = "https://linear.app/acme/issue/AUT-763/qa"
    run.thread.base = replace(
        run.thread.base, ticket_id="AUT-763", source_issue="AUT-763",
        linear_issue_id="linear-issue-id", ticket_url=issue,
    )
    run.dispatcher.trusted_logins["linear"] = {"linear:qa-user": frozenset({"grok-bot"})}
    pass_id, fail_id = "b8e4bbf4-57e2-4de0-9be0-b4f8d6616f49", "59c72632-2c51-4ac9-a7f6-a1b05ca33b63"
    _shootout_pair(
        run,
        [
            _linear_comment(
                {
                    "id": comment_id,
                    "body": qa_report(HEAD_A, result, runner=runner, arm=arm),
                    "createdAt": "1970-01-01T00:17:10Z",
                    "user": {"id": "qa-user"},
                    "url": f"{issue}#comment-{comment_id}",
                }
            )
            for comment_id, result, runner, arm in (
                (pass_id, "PASS", "claude-cloud", "primary"),
                (fail_id, "FAIL", "cursor-cloud", "shootout"),
            )
        ],
    )

    assert _disagreed(run.queue.path) == [
        f"disagreed {QA_REPO} AUT-763 {HEAD_A[:12]}"
        f" claude-cloud PASS {issue}#comment-{pass_id}"
        f" cursor-cloud FAIL {issue}#comment-{fail_id}"
    ]


def test_a_disagreeing_pair_keeps_its_pr_after_the_ticket_moves_to_another_pr(
    tmp_path: Path,
) -> None:
    run = Harness(tmp_path, qa_config(shootout=True))
    _shootout_pair(
        run,
        [
            Comment(id=comment_id, author="maxharris1", body=body, created_at=run.now[0])
            for comment_id, body in (
                ("101", qa_report(HEAD_A, "PASS", runner="claude-cloud")),
                ("102", qa_report(HEAD_A, "FAIL", runner="cursor-cloud", arm="shootout")),
            )
        ],
    )
    run.thread.base = replace(run.thread.base, pr_number="813")
    run.poll()

    assert _disagreed(run.queue.path) == [
        f"disagreed {QA_REPO} {QA_TICKET} {HEAD_A[:12]}"
        f" claude-cloud PASS https://github.com/{QA_REPO}/pull/812#issuecomment-101"
        f" cursor-cloud FAIL https://github.com/{QA_REPO}/pull/812#issuecomment-102"
    ]


def test_controls_and_ambiguous_arms_never_count_as_comparable_verdicts(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with sqlite3.connect(db) as connection:
        _pair(connection, "blocked", "30", primary={"result": "BLOCKED"}, shootout={"result": "BLOCKED"})
        _pair(connection, "scope", "31", shootout={"scope": "targeted"})
        _pair(connection, "same", "32", shootout={"runner": "codex"})
        _run(connection, "retry-p1", ticket="33", state="cancelled")
        _pair(connection, "retry", "33", primary={"attempt": 2})
        _pair(connection, "dup", "34")
        _run(connection, "dup-p2", ticket="34", runner="claude", detail=IDENTITY)
        _pair(connection, "legacy", "35", primary={"detail": {}}, shootout={"detail": None})
        _run(connection, "alone", ticket="36", detail=IDENTITY)

    lines = _section(db)

    assert [line for line in lines if line.startswith("qa pairs")] == [
        "qa pairs comparable 0 agreed 0 disagreed 0",
        _excluded(
            insufficient_identity=2, missing_counterpart=1, mismatched_identity=4,
            same_runner=2, incomplete_result=2, ambiguous_arms=3,
        ),
    ]
    codex = lines[lines.index("runner codex") + 1 : lines.index("runner codex") + 4]
    assert codex == [
        "runs full 9 targeted 0 smoke 0",
        "results PASS 7 FAIL 0 BLOCKED 1 PARTIAL 0",
        "median-minutes 10.00",
    ]
    payload = json.loads(render_metrics_json(build_metrics(db, since=SINCE, until=UNTIL)))["qa"]
    assert (payload["comparable"], payload["agreed"], payload["disagreed"]) == (0, 0, [])
    assert payload["excluded"] == {
        "insufficient-identity": 2, "missing-counterpart": 1, "mismatched-identity": 4,
        "same-runner": 2, "incomplete-result": 2, "ambiguous-arms": 3,
    }


def test_a_matching_pair_counts_once_as_agreement_or_disagreement(tmp_path: Path) -> None:
    db = _db(tmp_path)
    no_base = {"scenarios": ["qa-2", "qa-1"]}
    with sqlite3.connect(db) as connection:
        _pair(
            connection, "agree", "40",
            primary={"detail": no_base}, shootout={"detail": {"scenarios": ["qa-1", "qa-2"]}},
        )
        _pair(connection, "disagree", "41", shootout={"result": "FAIL"})
        _pair(
            connection, "round", "42",
            primary={"review_round": 2, "attempt": 3}, shootout={"review_round": 2, "attempt": 3, "result": "FAIL"},
        )
        _pair(connection, "base", "43", shootout={"detail": {"scenarios": ["qa-1"], "base_commit": "0" * 40}})
        _pair(connection, "base-gap", "44", shootout={"detail": {"scenarios": ["qa-1"]}})
        _pair(connection, "set", "45", shootout={"detail": {"scenarios": ["qa-1", "qa-2"], "base_commit": "f" * 40}})

    assert _pairs(db) == [
        "qa pairs comparable 3 agreed 1 disagreed 2",
        _excluded(mismatched_identity=6),
    ]
    assert [line.split()[1:5] for line in _section(db) if line.startswith("disagreed ")] == [
        [REPO, "41", "a" * 12, "codex"],
        [REPO, "42", "a" * 12, "codex"],
    ]


def test_with_no_comparable_pair_the_denominator_is_an_explicit_zero(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with sqlite3.connect(db) as connection:
        _run(connection, "p1", result="FAIL", detail=IDENTITY)

    assert _pairs(db) == ["qa pairs comparable 0 agreed 0 disagreed 0", _excluded(missing_counterpart=1)]


def _messy_history(connection: sqlite3.Connection, order: list[int]) -> None:
    shootout = {"runner": "cursor", "arm": "shootout"}
    runs: list[tuple[str, str, dict]] = [
        ("retry-p1", "50", {"state": "cancelled"}),
        ("retry-s1", "50", {**shootout, "state": "cancelled"}),
        ("retry-p2", "50", {"attempt": 2}),
        ("retry-s2", "50", {**shootout, "attempt": 2, "result": "FAIL"}),
        ("cancel-p", "51", {}),
        ("cancel-s", "51", {**shootout, "state": "cancelled"}),
        ("move-p", "52", {"runner": "claude", "attempt": 2}),
        ("move-s", "52", {**shootout, "runner": "claude", "attempt": 2}),
        ("move-s1", "52", shootout),
        ("partial-p", "53", {"result": "PARTIAL"}),
        ("partial-s", "53", shootout),
        ("legacy-p", "54", {"detail": None}),
        ("legacy-s", "54", {**shootout, "detail": {"scenarios": "qa-1"}}),
    ]
    for position, index in enumerate(order):
        run_id, ticket, fields = runs[index]
        _run(
            connection, run_id, ticket=ticket, started_at=DAY + position * 60,
            **{"detail": IDENTITY, **fields},
        )


def test_retries_cancellation_runner_movement_partials_and_legacy_rows_are_order_independent(
    tmp_path: Path,
) -> None:
    forward, backward = _db(tmp_path / "forward"), _db(tmp_path / "backward")
    with sqlite3.connect(forward) as connection:
        _messy_history(connection, list(range(13)))
    with sqlite3.connect(backward) as connection:
        _messy_history(connection, list(reversed(range(13))))

    expected = [
        "qa pairs comparable 1 agreed 0 disagreed 1",
        _excluded(
            insufficient_identity=2, missing_counterpart=1, mismatched_identity=1,
            same_runner=2, incomplete_result=2,
        ),
    ]
    assert _pairs(forward) == expected
    assert _pairs(backward) == expected
    assert [line for line in _section(forward) if line.startswith("disagreed ")] == [
        line for line in _section(backward) if line.startswith("disagreed ")
    ]


def test_a_duplicate_arm_missing_identity_fields_keeps_the_pair_ambiguous(tmp_path: Path) -> None:
    for blanked in ("job-dup-p", "job-dup-p2"):
        db = _db(tmp_path / blanked)
        with sqlite3.connect(db) as connection:
            _pair(connection, "dup", "34")
            _run(connection, "dup-p2", ticket="34", runner="claude", result="FAIL", detail=IDENTITY)
            connection.execute(
                "UPDATE jobs SET detail = json_remove(detail, '$.scenarios') WHERE id = ?", (blanked,)
            )

        assert _pairs(db) == ["qa pairs comparable 0 agreed 0 disagreed 0", _excluded(ambiguous_arms=3)]


def test_a_blank_runner_is_insufficient_identity_for_pairing(tmp_path: Path) -> None:
    for runner in ("", "  "):
        db = _db(tmp_path / str(len(runner)))
        with sqlite3.connect(db) as connection:
            _pair(connection, "legacy", "35", shootout={"runner": runner})

        assert _pairs(db) == [
            "qa pairs comparable 0 agreed 0 disagreed 0",
            _excluded(insufficient_identity=1, missing_counterpart=1),
        ]
