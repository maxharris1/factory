"""#209: eval metrics read from a backed-up orch.db, printed beside a baseline."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from datetime import datetime, timezone

from lib import cli, feeder, job_detail, remote, telemetry
from lib.dashboard_evals import collect_weekly
from lib.device_pool import DevicePool
from lib.eval_report import (
    NO_RATIO,
    WINDOWED_METRICS,
    _USAGE_FIELDS,
    EvalError,
    Metrics,
    Unrecorded,
    build_metrics,
    render_metrics,
    render_metrics_json,
)
from lib.factory_md import HoldConfig
from lib.queue import JobRequest
from lib.state_backup import backup
from lib.update_check import UpdateClass
from tests.test_dispatcher import GO, comment, setup, ticket
from tests.merge_queue_support import Board, sha
from tests.test_lifecycle import HEADS, Flow
from tests.test_remote_start import config_of, machines_file

AUT0 = "aut0-code/aut0"
BUILDER_ROUTER = "factory/factory-builder/SKILL.md"


def _ticket(
    connection: sqlite3.Connection,
    ticket_id: str,
    *,
    state: str,
    review_round: int = 0,
    approved: bool = False,
    repo: str = "owner/repo",
) -> None:
    connection.execute(
        """
        INSERT INTO ticket_state (
            repo, ticket_id, workflow_state, review_round, approve_comment_id
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (repo, ticket_id, state, review_round, f"approve-{ticket_id}" if approved else None),
    )


def _job(queue, ticket_id: str, action: str, key: str, *, state: str = "done") -> str:
    job = queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id=ticket_id,
            action=action,
            recipient="claude",
            source_comment_id=key,
            timeout_seconds=3600,
        ),
        dedupe_key=key,
    )
    with sqlite3.connect(queue.path) as connection:
        connection.execute("UPDATE jobs SET state = ? WHERE id = ?", (state, job.id))
    return job.id


def _telemetry(
    connection: sqlite3.Connection,
    job_id: str,
    tools: dict[str, int],
    *,
    harness: str = "claude",
    elapsed: float = 0.0,
    skill_reads: str | None = None,
    tokens: tuple[int, int, int] = (0, 0, 0),
    tokens_unknown: int | None = None,
    cost_usd: float | None = None,
    cost_estimated: int | None = None,
) -> None:
    connection.execute(
        f"""
        INSERT INTO {telemetry.TABLE} (
            job_id, bot, harness, repo, started_at, updated_at, elapsed_seconds,
            events, turns, tool_calls, files_touched, commands, test_runs,
            tokens_in, tokens_cached, tokens_out, steps, skill_reads, tokens_unknown,
            cost_usd, cost_estimated
        ) VALUES (?, 'bot', ?, 'owner/repo', 0, 0, ?, 0, 0, ?, 0, 0, 0, ?, ?, ?, '[]', ?, ?, ?, ?)
        """,
        (job_id, harness, elapsed, json.dumps(tools), *tokens, skill_reads, tokens_unknown,
         cost_usd, cost_estimated),
    )


def _feeder_go(connection: sqlite3.Connection, issue: str, go_comment_id: str) -> None:
    connection.execute(
        f"""
        INSERT INTO {feeder.FEEDER_TABLE} (
            repo, issue, tracker, title, harness, state, risk, issue_created_at,
            ticket_id, go_comment_id, first_seen_at, seen_at
        ) VALUES ('owner/repo', ?, 'github', 't', 'claude', 'fed', 'low', 0, ?, ?, 0, 0)
        """,
        (issue, issue, go_comment_id),
    )


def _job_event(connection: sqlite3.Connection, job_id: str, event: str, detail: str) -> None:
    connection.execute(
        """
        INSERT INTO job_events (
            job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
        ) VALUES (?, 'owner/repo', '1', 'build', 'claude', ?, ?, 0)
        """,
        (job_id, event, detail),
    )


def _verdict(connection: sqlite3.Connection, ticket_id: str, comment_id: str, verdict: str) -> None:
    repo = AUT0 if ticket_id == "5" else "owner/repo"
    if verdict == "R":
        connection.execute(
            "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) VALUES (?, ?, ?, 'queued-review-fix')",
            (repo, ticket_id, comment_id),
        )
    else:
        connection.execute(
            "INSERT INTO ship_intents (repo, ticket_id, comment_id, head, policy, status) "
            "VALUES (?, ?, ?, 'h', 'handoff', 'handed-off')",
            (repo, ticket_id, comment_id),
        )
    connection.execute(
        "INSERT INTO handled_comments VALUES (?, ?, ?, 'handled')", (repo, ticket_id, comment_id)
    )


def _seeded(directory: Path) -> Path:
    _dispatcher, queue = setup(directory)
    build_1 = _job(queue, "1", "build", "b1")
    build_2 = _job(queue, "2", "build", "b2", state="failed")
    build_3 = _job(queue, "3", "build", "b3", state="cancelled")
    review = _job(queue, "1", "review", "r1")
    _job(queue, "1", "update-from-main", "u1")
    _job(queue, "1", "update-from-main", "u2")
    _job(queue, "4", "update-from-main", "u3")
    with sqlite3.connect(queue.path) as connection:
        telemetry.ensure_table(connection)
        _ticket(connection, "1", state="merged", approved=True)
        _ticket(connection, "2", state="capped", review_round=1)
        _ticket(connection, "3", state="merge-queue", review_round=2, approved=True)
        _ticket(connection, "4", state="blocked")
        _ticket(connection, "5", state="handed-off", approved=True, repo=AUT0)
        _ticket(connection, "6", state="handed-off", approved=True)
        connection.execute(
            "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) VALUES ('owner/repo', '7', 'c7', 'capped-review')"
        )
        connection.execute(
            "INSERT INTO handled_comments VALUES ('owner/repo', '1', 'v1', 'duplicate-verdict')"
        )
        connection.execute(
            "INSERT INTO handled_comments VALUES ('owner/repo', '1', 'v2', 'duplicate-verdict')"
        )
        for comment_id, refused in (
            ("a1", "rejected-approve-no-ac"),
            ("a2", "rejected-approve-ac-unmet"),
            ("a3", "rejected-approve-open-blocking"),
        ):
            connection.execute(
                "INSERT INTO handled_comments VALUES ('owner/repo', '2', ?, ?)",
                (comment_id, refused),
            )
        _telemetry(
            connection,
            build_1,
            {"Skill": 2, "Agent": 1, "Bash": 9},
            skill_reads=json.dumps([BUILDER_ROUTER, "pstack/skills/poteto-mode/SKILL.md"]),
        )
        _telemetry(
            connection, build_2, {"Skill": 1, "Task": 4, "Agent": 1}, elapsed=5400, skill_reads="[]"
        )
        _telemetry(connection, build_3, {}, elapsed=1800)
        _telemetry(connection, review, {"exec": 3}, harness="codex")
        for ticket_id, verdicts in (
            ("3", "RRA"),
            ("1", "A"),
            ("2", "R"),
            ("5", "A"),
            ("6", "AR"),
        ):
            for number, verdict in enumerate(verdicts, 1):
                _verdict(connection, ticket_id, f"{verdict}{number}", verdict)
        requeued = "; requeued, no round charged"
        for job_id, reason in (
            (build_1, "missing under bash -lc on pc: gh"),
            (build_1, "preflight on pc exited 2"),
            (build_2, "checkout failed on pc: exited 1"),
        ):
            _job_event(connection, job_id, "requeued-unstarted", reason + requeued)
        feeder.ensure_tables(connection)
        for ticket_id, comment_id, outcome in (
            ("1", "go-fed-1", "queued-build"),
            ("2", "go-fed-2", "queued-plan"),
            ("3", "go-hand", "answered-build"),
        ):
            connection.execute(
                "INSERT INTO handled_comments VALUES ('owner/repo', ?, ?, ?)",
                (ticket_id, comment_id, outcome),
            )
        _feeder_go(connection, "1", "go-fed-1")
        _feeder_go(connection, "2", "go-fed-2")
        for event in ("submitted-invalid", "submitted-invalid", "pre-ready-failed"):
            _job_event(connection, build_1, event, "bad handoff")
        connection.execute(
            "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) VALUES ('owner/repo', '8', 'stop-r', 'waiting-max-repeat')"
        )
        connection.execute(
            "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) VALUES ('owner/repo', '9', 'stop-u', 'waiting-max-unsat')"
        )
    return queue.path


def _read_only_backup(tmp_path: Path) -> Path:
    db = _seeded(tmp_path / "state")
    copy = tmp_path / "backup" / "orch.db"
    backup(db, copy)
    copy.chmod(stat.S_IRUSR)
    copy.parent.chmod(stat.S_IRUSR | stat.S_IXUSR)
    return copy


def _values(metrics: Metrics) -> dict[str, object]:
    return dict(metrics.values)


def test_metrics_read_a_read_only_backup_and_leave_it_untouched(tmp_path: Path) -> None:
    copy = _read_only_backup(tmp_path)
    before = hashlib.sha256(copy.read_bytes()).hexdigest()
    try:
        values = _values(build_metrics(copy))
        assert hashlib.sha256(copy.read_bytes()).hexdigest() == before
        assert sorted(path.name for path in copy.parent.iterdir()) == ["orch.db"]
    finally:
        copy.parent.chmod(stat.S_IRWXU)

    assert values["prs-reviewed"] == 5
    assert values["rounds-per-pr"] == pytest.approx(7 / 5)
    assert values["first-round-revise-rate"] == pytest.approx(2 / 5)
    assert values["first-pass-approve-rate"] == pytest.approx(3 / 5)
    assert values["prs-capped"] == 2
    assert values["prs-dirty-after-approval"] == 2
    assert values["duplicate-handoffs"] == 2
    assert values["blocked-stops"] == 1
    assert values["tickets-succeeded"] == 2
    assert values["router-read-share-build"] == pytest.approx(0.5)
    assert values["skill-files-per-job-build"] == pytest.approx(1.0)
    assert values["skill-reads-unrecorded-build"] == 0
    assert values["helpers-per-job"] == pytest.approx(2.0)
    assert values["helpers-per-job-max"] == 5
    assert values["preflight-failures"] == 2
    assert values["slot-hours-lost"] == pytest.approx(2.0)
    assert values["hand-written-gos"] == 1
    assert values["refused-approvals"] == 3
    assert values["submitted-invalid"] == 2
    assert values["repeat-block-stops"] == 1
    assert values["unsatisfiable-stops"] == 1


def test_hand_written_gos_without_a_feeder_table_print_unrecorded_with_the_reason(
    tmp_path: Path,
) -> None:
    db = _seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute(f"DROP TABLE {feeder.FEEDER_TABLE}")
    metrics = build_metrics(db)
    assert _values(metrics)["hand-written-gos"] == Unrecorded("no-feeder_items-table")
    assert "hand-written-gos unrecorded(no-feeder_items-table) " in render_metrics(
        metrics, metrics
    )


def test_a_snapshot_without_a_source_table_reports_it_unrecorded(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as connection:
        connection.execute(
            "CREATE TABLE ticket_state (repo TEXT, ticket_id TEXT, workflow_state TEXT, "
            "review_round INTEGER)"
        )
        connection.execute("INSERT INTO ticket_state VALUES ('owner/repo', '1', 'fixing', 1)")
        connection.execute(
            "CREATE TABLE handled_comments (repo TEXT, ticket_id TEXT, comment_id TEXT, outcome TEXT)"
        )
    values = _values(build_metrics(db))
    assert values["prs-reviewed"] == 1
    assert values["first-round-revise-rate"] == Unrecorded("no-review_events-table")
    assert values["first-pass-approve-rate"] == Unrecorded("no-review_events-table")
    assert values["router-read-share-build"] == Unrecorded("no-job_telemetry-table")
    assert values["preflight-failures"] == Unrecorded("no-job_events-table")
    assert values["prs-dirty-after-approval"] == Unrecorded("no-jobs-table")
    assert values["refused-approvals"] == Unrecorded("no-approve_rule_floor-table")
    assert values["approved-by-round-2-share"] == Unrecorded("no-verdict_heads-table")


def test_each_metric_prints_beside_the_baseline(tmp_path: Path) -> None:
    current = build_metrics(_seeded(tmp_path / "now"))
    baseline_db = tmp_path / "o4.db"
    sqlite3.connect(baseline_db).close()
    baseline = build_metrics(baseline_db)

    lines = render_metrics(current, baseline).splitlines()

    assert lines[:4] == [
        "eval metrics",
        "window - to -",
        f"windowed {' '.join(WINDOWED_METRICS)}",
        "metric current baseline",
    ]
    end = lines.index("merged PRs with follow-ups")
    rows = {line.split()[0]: line.split()[1:] for line in lines[4:end]}
    assert set(rows) == {name for name, _value in current.values}
    assert all(len(row) == 2 for row in rows.values())
    assert rows["prs-capped"] == ["2", "unrecorded(no-ticket_state-table)"]
    assert rows["rounds-per-pr"] == ["1.40", "unrecorded(no-ticket_state-table)"]
    assert rows["submitted-invalid"] == ["2", "unrecorded(no-job_events-table)"]
    assert lines[end + 1 : lines.index("model scorecard escape_pct")] == ["none"]


def test_skill_reads_per_job_kind_come_from_files_read_not_the_skill_tool(
    tmp_path: Path,
) -> None:
    _dispatcher, queue = setup(tmp_path / "now")
    pstack = "pstack/skills/poteto-mode/SKILL.md"
    seeds = [
        (_job(queue, key, action, key), tools, reads)
        for key, action, tools, reads in (
            ("b1", "build", {}, [BUILDER_ROUTER, pstack, "cursor-team-kit/deslop/SKILL.md"]),
            ("b2", "build", {}, [pstack]),
            ("f1", "fix", {"Skill": 9}, []),
            ("f2", "fix", {}, "not json"),
            ("r1", "review", {}, ["factory/factory-reviewer/SKILL.md"]),
            ("r2", "review", {}, None),
            ("r3", "review", None, None),
            ("p1", "plan", None, None),
            ("u1", "update-from-main", {}, [pstack]),
        )
    ]
    _job(queue, "b3", "build", "b3", state="queued")
    merge_only = _job(queue, "f3", "fix", "f3")
    with sqlite3.connect(queue.path) as connection:
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps({"kind": "merge-only"}), merge_only)
        )
        telemetry.ensure_table(connection)
        _telemetry(connection, merge_only, {}, skill_reads=json.dumps([BUILDER_ROUTER]))
        for job_id, tools, reads in seeds:
            if tools is not None:
                raw = json.dumps(reads) if isinstance(reads, list) else reads
                _telemetry(connection, job_id, tools, skill_reads=raw)
    _dispatcher, old = setup(tmp_path / "o4")
    with sqlite3.connect(old.path) as connection:
        telemetry.ensure_table(connection)
        connection.execute(f"ALTER TABLE {telemetry.TABLE} DROP COLUMN skill_reads")

    lines = render_metrics(build_metrics(queue.path), build_metrics(old.path)).splitlines()

    rows = {
        line.split()[0]: line.split()[1:]
        for line in lines
        if line.startswith(("router-", "skill"))
    }
    none, old_none = "unrecorded(no-skill-reads)", "unrecorded(no-skill_reads-column)"
    assert rows == {
        f"{metric}-{kind}": [value, old_none]
        for kind, values in (
            ("plan", (none, none, "1")),
            ("build", ("0.50", "2.00", "0")),
            ("fix", ("0.00", "0.00", "1")),
            ("review", ("1.00", "1.00", "2")),
        )
        for metric, value in zip(
            ("router-read-share", "skill-files-per-job", "skill-reads-unrecorded"), values
        )
    }


def _token_rows(lines: list[str]) -> dict[str, list[str]]:
    return {line.split()[0]: line.split()[1:] for line in lines if line.startswith("tokens-")}


def test_tokens_per_job_kind_split_input_cached_and_output_and_count_unmeasured_jobs(
    tmp_path: Path,
) -> None:
    _dispatcher, queue = setup(tmp_path / "now")
    review = _job(queue, "r1", "review", "r1")
    unknown = _job(queue, "b1", "build", "b1")
    _job(queue, "b2", "build", "b2", state="failed")
    _job(queue, "b3", "build", "b3", state="queued")
    merge_only = _job(queue, "f1", "fix", "f1")
    with sqlite3.connect(queue.path) as connection:
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = ?", (json.dumps({"kind": "merge-only"}), merge_only)
        )
        telemetry.ensure_table(connection)
        _telemetry(connection, review, {}, tokens=(1000, 600, 50), tokens_unknown=0)
        _telemetry(connection, unknown, {}, tokens=(7, 0, 7), tokens_unknown=1)
        _telemetry(connection, merge_only, {}, tokens=(9, 0, 9), tokens_unknown=0)
    _dispatcher, old = setup(tmp_path / "o4")
    with sqlite3.connect(old.path) as connection:
        telemetry.ensure_table(connection)
        connection.execute(f"ALTER TABLE {telemetry.TABLE} DROP COLUMN tokens_unknown")

    lines = render_metrics(build_metrics(queue.path), build_metrics(old.path)).splitlines()

    none, old_none = "unrecorded(no-token-readings)", "unrecorded(no-tokens_unknown-column)"
    assert _token_rows(lines) == {
        f"{metric}-{kind}": [value, old_none]
        for kind, values in (
            ("plan", (none, none, none, "0")),
            ("build", (none, none, none, "2")),
            ("fix", (none, none, none, "0")),
            ("review", ("400", "600", "50", "0")),
        )
        for metric, value in zip(
            ("tokens-input", "tokens-cached", "tokens-output", "tokens-unmeasured"), values
        )
    }


def test_a_migrated_row_from_before_tokens_unknown_with_no_tokens_is_unmeasured(tmp_path: Path) -> None:
    _dispatcher, queue = setup(tmp_path)
    empty = _job(queue, "r1", "review", "r1")
    counted = _job(queue, "r2", "review", "r2")
    with sqlite3.connect(queue.path) as connection:
        telemetry.ensure_table(connection)
        _telemetry(connection, empty, {}, tokens=(0, 0, 0))
        _telemetry(connection, counted, {}, tokens=(300, 100, 20))
        connection.execute(f"ALTER TABLE {telemetry.TABLE} DROP COLUMN tokens_unknown")
        telemetry.ensure_table(connection)
        flags = connection.execute(f"SELECT tokens_unknown FROM {telemetry.TABLE}").fetchall()
    assert flags == [(None,), (None,)]

    metrics = build_metrics(queue.path)
    rows = _token_rows(render_metrics(metrics, metrics).splitlines())

    assert {name: values[0] for name, values in rows.items() if name.endswith("-review")} == {
        "tokens-input-review": "200",
        "tokens-cached-review": "100",
        "tokens-output-review": "20",
        "tokens-unmeasured-review": "1",
    }


def test_a_migrated_zero_row_alone_prints_no_token_readings(tmp_path: Path) -> None:
    _dispatcher, queue = setup(tmp_path)
    legacy = _job(queue, "r1", "review", "r1")
    with sqlite3.connect(queue.path) as connection:
        telemetry.ensure_table(connection)
        _telemetry(connection, legacy, {}, tokens=(0, 0, 0))
        connection.execute(f"ALTER TABLE {telemetry.TABLE} DROP COLUMN tokens_unknown")
        telemetry.ensure_table(connection)

    metrics = build_metrics(queue.path)
    rows = _token_rows(render_metrics(metrics, metrics).splitlines())

    none = "unrecorded(no-token-readings)"
    assert {name: values[0] for name, values in rows.items() if name.endswith("-review")} == {
        "tokens-input-review": none,
        "tokens-cached-review": none,
        "tokens-output-review": none,
        "tokens-unmeasured-review": "1",
    }


def test_tokens_and_spend_without_a_telemetry_table_print_unrecorded(tmp_path: Path) -> None:
    _dispatcher, queue = setup(tmp_path)
    _job(queue, "r1", "review", "r1")

    metrics = build_metrics(queue.path)
    rows = _token_rows(render_metrics(metrics, metrics).splitlines())
    for name in ("productive-cost-usd", "wasted-cost-usd", "estimated-cost-usd"):
        assert _values(metrics)[name] == Unrecorded("no-job_telemetry-table")

    assert len(rows) == 16
    assert set(map(tuple, rows.values())) == {("unrecorded(no-job_telemetry-table)",) * 2}


def test_a_missing_or_corrupt_snapshot_is_an_eval_error(tmp_path: Path) -> None:
    with pytest.raises(EvalError, match="not found"):
        build_metrics(tmp_path / "absent.db")
    junk = tmp_path / "junk.db"
    junk.write_text("not sqlite\n" * 20, encoding="utf-8")
    with pytest.raises(EvalError, match="SQLite"):
        build_metrics(junk)


def test_cli_prints_metrics_beside_the_baseline(tmp_path: Path, capsys) -> None:
    copy = _read_only_backup(tmp_path)
    try:
        code = cli.main(["eval-report", "--db", str(copy), "--baseline", str(copy)])
    finally:
        copy.parent.chmod(stat.S_IRWXU)
    out = capsys.readouterr().out
    assert code == 0
    assert "prs-capped 2 2\n" in out


def test_cli_db_allows_optional_baseline_and_json_and_excludes_input(tmp_path: Path, capsys) -> None:
    db = _seeded(tmp_path)
    assert cli.main(["eval-report", "--db", str(db)]) == 0
    single_out = capsys.readouterr().out
    assert "metric current\n" in single_out
    assert cli.main(["eval-report", "--db", str(db), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["metrics"]["prs-capped"] == 2
    assert cli.main(["eval-report", "--db", str(db), "--baseline", str(db), "--json"]) == 0
    both = json.loads(capsys.readouterr().out)
    assert both["baseline"]["metrics"]["prs-capped"] == 2
    assert cli.main(["eval-report", "--db", str(db), "--baseline", str(db), "--input", "x"]) == 2
    capsys.readouterr()


def _rates(db: Path) -> tuple[object, object]:
    values = _values(build_metrics(db))
    return values["first-round-revise-rate"], values["first-pass-approve-rate"]


def _backed_up(flow: Flow, tmp_path: Path) -> Path:
    copy = tmp_path / "backup" / "orch.db"
    backup(flow.queue.path, copy)
    return copy


def test_first_round_rates_survive_a_reentry_approve(tmp_path: Path) -> None:
    flow = Flow(tmp_path / "flow")
    flow.hand_off_at(1)
    assert _rates(flow.queue.path) == (0.0, 1.0)
    assert flow.ready(HEADS[5]) == "queued-review"
    flow.finish("codex")
    assert flow.approve("2/3") == "handed-off"
    assert _rates(_backed_up(flow, tmp_path)) == (0.0, 1.0)


def test_first_round_rates_survive_a_reentry_revise(tmp_path: Path) -> None:
    flow = Flow(tmp_path / "flow")
    flow.hand_off_at(1)
    assert flow.ready(HEADS[5]) == "queued-review"
    flow.finish("codex")
    assert flow.revise("2/3") == "queued-review-fix"
    assert _rates(_backed_up(flow, tmp_path)) == (0.0, 1.0)


def test_a_first_round_revise_stays_one_after_a_later_approve(tmp_path: Path) -> None:
    flow = Flow(tmp_path / "flow")
    flow.hand_off_at(2)
    assert _rates(_backed_up(flow, tmp_path)) == (1.0, 0.0)


def test_first_verdict_survives_update_rereview(tmp_path: Path) -> None:
    board = Board(tmp_path / "state")
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=False)
    assert _rates(board.queue.path) == (0.0, 1.0)
    board.verdict = UpdateClass(False, "manual conflict resolution")
    board.finish("claude")
    pr.push(sha(2))
    ready_id = board.ready(pr, sha(2))
    board.poll()
    assert board.outcome(ready_id) == "queued-review"
    assert board.state("42")["workflow_state"] == "review"
    copy = tmp_path / "backup" / "orch.db"
    backup(board.queue.path, copy)
    assert _rates(copy) == (0.0, 1.0)


def test_held_approval_is_not_dropped_from_denominator(tmp_path: Path) -> None:
    board = Board(tmp_path / "state", ship="merge", hold=HoldConfig())
    first = board.open("42", sha(1))
    first.labels = ("factory:hold",)
    board.build_and_approve(first)
    assert board.state("42")["workflow_state"] == "awaiting-ok"
    second = board.open("43", sha(2))
    board.go(second, "go-43")
    board.poll()
    board.finish("claude")
    board.ready(second, second.head)
    board.poll()
    board.finish("codex")
    board.revise(second, "1/3")
    board.poll()
    copy = tmp_path / "backup" / "orch.db"
    backup(board.queue.path, copy)
    assert _rates(copy) == (0.5, 0.5)


def test_a_held_approve_after_a_first_round_revise_stays_a_revise(tmp_path: Path) -> None:
    _dispatcher, queue = setup(tmp_path / "state")
    with sqlite3.connect(queue.path) as connection:
        _verdict(connection, "8", "R1", "R")
        connection.execute(
            "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at)"
            " VALUES ('owner/repo', '8', 'h', 'codex-bot', '[]', 'A2', 0)"
        )
        connection.execute(
            "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at)"
            " VALUES ('owner/repo', '9', 'h', 'codex-bot', '[]', 'A1', 0)"
        )
        connection.execute("UPDATE handled_comments SET repo = 'Owner/Repo'")
    assert _rates(queue.path) == (0.5, 0.5)


def _requeued(tmp_path: Path, fail) -> Path:
    _dispatcher, queue = setup(tmp_path)
    pool = DevicePool(queue, config_of(machines_file(tmp_path, box_enabled=False)))
    job = queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="7",
            action="build",
            recipient="claude",
            source_comment_id="go-7",
            timeout_seconds=3600,
        ),
        dedupe_key="7",
    )
    assert pool.claim("claude") is not None
    pool.attach_runner(job.id, owner="claude", pid=12345, start=None, alive=lambda *_: False)
    target = remote.RemoteTarget("pc", "fakepc-claude-bot", "claude-bot", "/tmp/work", job.id)
    with pytest.raises(remote.CheckoutError) as caught:
        fail(target)
    reason = " ".join(str(caught.value).split())
    assert pool.requeue_unstarted(job.id, owner="claude", runner=12345, reason=reason)
    return queue.path


def _ssh(code: int, stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        call=lambda *args, **kwargs: SimpleNamespace(code=code, stdout="", stderr=stderr)
    )


@pytest.mark.parametrize(
    ("code", "stderr"),
    [
        (3, "orch-preflight: missing gh\n"),
        (remote.SSH_UNREACHABLE, ""),
        (127, ""),
        (2, ""),
    ],
)
def test_every_preflight_failure_is_counted(tmp_path: Path, code: int, stderr: str) -> None:
    db = _requeued(tmp_path, lambda target: remote.preflight(_ssh(code, stderr), target, "claude"))
    assert _values(build_metrics(db))["preflight-failures"] == 1


def test_an_unreachable_device_is_counted_under_its_own_event(tmp_path: Path) -> None:
    db = _requeued(
        tmp_path, lambda target: remote.preflight(_ssh(remote.SSH_UNREACHABLE), target, "claude")
    )
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE job_events SET event = 'requeued-unreachable'")
    assert _values(build_metrics(db))["preflight-failures"] == 1


def test_a_checkout_failure_is_not_a_preflight_failure(tmp_path: Path) -> None:
    def fail(target) -> None:
        remote.checkout(
            _ssh(1, "orch-checkout: fetch failed\n"),
            target,
            url="https://github.com/owner/repo.git",
            head=None,
            base_branch=None,
            branch=None,
            brief=None,
        )

    assert _values(build_metrics(_requeued(tmp_path, fail)))["preflight-failures"] == 0


def _day(day: int) -> float:
    return datetime(2026, 11, day, tzinfo=timezone.utc).timestamp()


SINCE, UNTIL = "2026-11-02T00:00:00Z", "2026-11-10T00:00:00Z"
EMPTY = ("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z")


def _raw_job(
    connection: sqlite3.Connection,
    ticket_id: str,
    action: str,
    detail: dict[str, object],
    *,
    head: str = "",
    created: int = 3,
    handoff: str | None = None,
    state: str = "done",
    attempt: int = 1,
) -> None:
    job_id = f"{action}-{ticket_id}-{connection.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]}"
    connection.execute(
        """
        INSERT INTO jobs (
            id, dedupe_key, repo, ticket_id, action, recipient, source_comment_id,
            timeout_seconds, generation, attempt, head, detail, state, created_at,
            last_activity_at, handoff_comment_id
        ) VALUES (?, ?, 'owner/repo', ?, ?, 'claude', 's', 60, 1, ?, ?, ?, ?, ?, 0, ?)
        """,
        (job_id, job_id, ticket_id, action, attempt, head, json.dumps(detail), state, _day(created), handoff),
    )


def _head_verdict(
    connection: sqlite3.Connection,
    ticket_id: str,
    comment_id: str,
    outcome: str,
    *,
    day: int,
    review_round: int | None,
    lines: int | None,
    head: str | None = None,
) -> None:
    connection.execute(
        "INSERT INTO verdict_heads (repo, ticket_id, comment_id, head, review_round, posted_at,"
        " changed_lines) VALUES ('owner/repo', ?, ?, ?, ?, ?, ?)",
        (ticket_id, comment_id, head or comment_id, review_round, _day(day), lines),
    )
    if outcome in ("A", "R"):
        connection.execute(
            "INSERT INTO handled_times VALUES ('owner/repo', ?, ?, ?)",
            (ticket_id, comment_id, _day(day)),
        )
    if outcome == "A":
        connection.execute(
            "INSERT INTO ship_intents (repo, ticket_id, comment_id, head, policy, status) "
            "VALUES ('owner/repo', ?, ?, 'h', 'handoff', 'handed-off')",
            (ticket_id, comment_id),
        )
    elif outcome == "R":
        connection.execute(
            "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) VALUES ('owner/repo', ?, ?, 'queued-review-fix')",
            (ticket_id, comment_id),
        )


def _transition(connection: sqlite3.Connection, ticket_id: str, day: int) -> None:
    connection.execute(
        "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
        "VALUES ('owner/repo', ?, 'merge-queue', 'merged', ?, 'poll')",
        (ticket_id, _day(day)),
    )


def _followup(connection: sqlite3.Connection, ticket_id: str, status: str, issue: int) -> None:
    connection.execute(
        """
        INSERT INTO followup_filings (
            repo, ticket_id, comment_id, round, title, body, labels, status,
            issue_number, created_at
        ) VALUES ('owner/repo', ?, ?, 4, 't', 'b', '[]', ?, ?, 0)
        """,
        (ticket_id, f"f{ticket_id}", status, issue),
    )


def _loop_db(directory: Path) -> Path:
    _dispatcher, queue = setup(directory)
    with sqlite3.connect(queue.path) as connection:
        for ticket_id, lines, verdicts in (
            ("10", 100, (("A", 1),)),
            ("11", 150, (("R", 1), ("A", 2))),
            ("12", 400, (("R", 1), ("R", 2), ("A", 3))),
            ("13", 800, (("R", 1),)),
            ("14", None, (("R", None), ("R", None), ("A", None))),
        ):
            for day, (outcome, review_round) in enumerate(verdicts, 2):
                _head_verdict(
                    connection,
                    ticket_id,
                    f"v{ticket_id}-{day}",
                    outcome,
                    day=day,
                    review_round=review_round,
                    lines=lines,
                )
        _head_verdict(connection, "15", "v15", "A", day=1, review_round=1, lines=10)
        _raw_job(connection, "10", "review", {"risk": "high"}, created=2, handoff="v10-2")
        _raw_job(connection, "10", "fix", {"risk": "low"}, created=4)
        _raw_job(connection, "11", "build", {"risk": "low"})
        _raw_job(connection, "12", "build", {"risk": "high"})
        for ticket_id, day in (("14", 5), ("10", 6), ("15", 1)):
            _transition(connection, ticket_id, day)
        _followup(connection, "14", "filed", 901)
        _followup(connection, "10", "pending", 902)
        _followup(connection, "16", "filed", 903)
    return queue.path


def test_review_loop_measures_cover_the_prs_first_reviewed_in_the_window(
    tmp_path: Path,
) -> None:
    metrics = build_metrics(_loop_db(tmp_path), since=SINCE, until=UNTIL)
    values = _values(metrics)

    assert values["approved-by-round-2-share"] == pytest.approx(2 / 5)
    assert values["verdicts-per-merged-pr"] == pytest.approx(4 / 2)
    assert values["first-round-approve-rate-high-risk"] == pytest.approx(1 / 2)
    assert values["first-round-approve-rate-lines-under-150"] == pytest.approx(1.0)
    assert values["first-round-approve-rate-lines-150-399"] == pytest.approx(0.0)
    assert values["first-round-approve-rate-lines-400-799"] == pytest.approx(0.0)
    assert values["first-round-approve-rate-lines-800-plus"] == pytest.approx(0.0)
    assert values["first-round-approve-rate-lines-unknown"] == pytest.approx(0.0)
    assert metrics.followups == (
        ("owner/repo", "14", "https://github.com/owner/repo/issues/901"),
    )
    text = render_metrics(metrics, metrics)
    assert "window 2026-11-02T00:00:00Z to 2026-11-10T00:00:00Z\n" in text
    assert (
        "merged PRs with follow-ups\nowner/repo 14 https://github.com/owner/repo/issues/901\n"
        "model scorecard escape_pct\n"
    ) in text


def test_without_a_window_the_earlier_pr_joins_the_cohort(tmp_path: Path) -> None:
    values = _values(build_metrics(_loop_db(tmp_path)))
    assert values["approved-by-round-2-share"] == pytest.approx(3 / 6)
    assert values["verdicts-per-merged-pr"] == pytest.approx(5 / 3)
    assert values["first-round-approve-rate-lines-under-150"] == pytest.approx(1.0)


def test_ci_fixes_without_a_log_and_verdicts_on_an_accepted_head_are_counted(
    tmp_path: Path,
) -> None:
    _dispatcher, queue = setup(tmp_path)
    with sqlite3.connect(queue.path) as connection:
        _raw_job(connection, "20", "fix", {"instruction": "CI failed on h1"}, head="h1")
        _raw_job(connection, "20", "fix", {"instruction": "E   assert 1 == 2"}, head="h2")
        _raw_job(connection, "20", "fix", {"instruction": "address the review"}, head="h2")
        _raw_job(connection, "20", "fix", {"instruction": "CI failed on h3"}, head="h3", created=1)
        for day, outcome, head in ((2, "R", "a" * 7), (3, "-", "a" * 40), (4, "-", "a" * 40)):
            _head_verdict(
                connection, "21", f"x{day}", outcome, day=day, review_round=1, lines=1, head=head
            )
        for day in (2, 3):
            _head_verdict(
                connection, "22", f"y{day}", "-", day=day, review_round=1, lines=1, head="b" * 40
            )
    values = _values(build_metrics(queue.path, since=SINCE, until=UNTIL))
    assert values["ci-fix-without-log"] == 1
    assert values["verdicts-on-accepted-head"] == 2


def test_ci_fixes_and_hand_written_gos_read_detail_moved_out_of_the_database(
    tmp_path: Path,
) -> None:
    _dispatcher, queue = setup(tmp_path)
    resumed = {"evidence": {"instructions": {"cause": "go"}}}
    with sqlite3.connect(queue.path) as connection:
        _raw_job(connection, "20", "fix", {"instruction": "CI failed on h1"}, head="h1")
        _raw_job(connection, "20", "fix", {"instruction": "failed: pytest"}, head="h2")
        _raw_job(connection, "20", "fix", {"instruction": "address the review"}, head="h2")
        _raw_job(connection, "21", "build", resumed)
        feeder.ensure_tables(connection)
        _feeder_go(connection, "99", "other-go")
        connection.execute(
            "INSERT INTO handled_comments (repo, ticket_id, comment_id, outcome) "
            "VALUES ('owner/repo', '21', 's', 'resumed-build')"
        )
    with queue.connect() as connection:
        assert job_detail.spill_existing(connection) == 4
        assert connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE json_type(detail, '$.instruction') IS NOT NULL"
            " OR json_type(detail, '$.evidence') IS NOT NULL"
        ).fetchone()[0] == 0
    values = _values(build_metrics(queue.path, since=SINCE, until=UNTIL))
    assert values["ci-fix-without-log"] == 2
    assert _values(build_metrics(queue.path))["hand-written-gos"] == 1


@pytest.mark.parametrize(("legacy", "estimated"), [(False, 4.50), (True, 2.50)])
def test_spend_distinguishes_estimates_from_reported_costs(
    tmp_path: Path, legacy: bool, estimated: float,
) -> None:
    _dispatcher, queue = setup(tmp_path)
    claude = _job(queue, "1", "build", "claude")
    codex = _job(queue, "2", "build", "codex", state="failed")
    with sqlite3.connect(queue.path) as connection:
        telemetry.ensure_table(connection)
        _telemetry(connection, claude, {}, tokens_unknown=0, cost_usd=1.25, cost_estimated=0)
        _telemetry(connection, codex, {}, harness="codex", tokens=(1_000_000, 0, 0),
                   tokens_unknown=0, cost_usd=None if legacy else 4.50, cost_estimated=1)
        if legacy:
            connection.execute("ALTER TABLE job_telemetry DROP COLUMN cost_estimated")
            connection.execute("ALTER TABLE job_telemetry DROP COLUMN tokens_unknown")

    values = _values(build_metrics(queue.path))
    assert values["productive-cost-usd"] == 1.25
    assert values["wasted-cost-usd"] == estimated
    assert values["estimated-cost-usd"] == estimated
    empty = _values(build_metrics(queue.path, since=EMPTY[0], until=EMPTY[1]))
    assert empty["estimated-cost-usd"] == 0.0


@pytest.mark.parametrize(
    ("state", "legacy", "productive", "wasted", "estimated", "lost_seconds"),
    [
        ("failed", False, 0.0, 6.0, 3.0, 3000.0),
        ("done", False, 6.0, 0.0, 3.0, 0.0),
        ("failed", True, 0.0, 1.0, 0.0, 600.0),
    ],
    ids=["failed-owner", "done-owner", "legacy"],
)
def test_attempt_spend_counts_under_its_owner_job(
    tmp_path: Path, state: str, legacy: bool, productive: float, wasted: float,
    estimated: float, lost_seconds: float,
) -> None:
    _dispatcher, queue = setup(tmp_path)
    owner = _job(queue, "1", "build", "owner", state=state)
    with sqlite3.connect(queue.path) as connection:
        telemetry.ensure_table(connection)
        _telemetry(connection, owner, {}, elapsed=600.0, tokens_unknown=0, cost_usd=1.0, cost_estimated=0)
        _telemetry(connection, "attempt-1", {}, elapsed=1200.0, tokens_unknown=0, cost_usd=2.0, cost_estimated=0)
        _telemetry(connection, "attempt-2", {}, elapsed=1200.0, tokens_unknown=0, cost_usd=3.0, cost_estimated=1)
        connection.execute("UPDATE job_telemetry SET parent_job_id = ? WHERE job_id != ?", (owner, owner))
        if legacy:
            connection.execute("ALTER TABLE job_telemetry DROP COLUMN parent_job_id")

    values = _values(build_metrics(queue.path))
    assert values["productive-cost-usd"] == productive
    assert values["wasted-cost-usd"] == wasted
    assert values["estimated-cost-usd"] == estimated
    assert values["slot-hours-lost"] == pytest.approx(lost_seconds / 3600)


@pytest.mark.parametrize(("unknown", "estimated"), [(0, 3.0), (1, 0.0)])
def test_productive_spend_only_estimates_known_usage(
    tmp_path: Path, unknown: int, estimated: float,
) -> None:
    _dispatcher, queue = setup(tmp_path)
    job = _job(queue, "1", "build", "build")
    with sqlite3.connect(queue.path) as connection:
        telemetry.ensure_table(connection)
        _telemetry(connection, job, {}, tokens=(1_000_000, 0, 0), tokens_unknown=unknown)

    values = _values(build_metrics(queue.path))
    assert values["productive-cost-usd"] == values["estimated-cost-usd"] == estimated


@pytest.mark.parametrize("seed", [_seeded, _loop_db, lambda path: setup(path)[1].path])
def test_an_empty_window_prints_zero_counts_and_no_ratio(seed, tmp_path: Path) -> None:
    metrics = build_metrics(seed(tmp_path), since=EMPTY[0], until=EMPTY[1])
    values = _values(metrics)
    windowed = {name: values[name] for name in WINDOWED_METRICS}
    counts = {"submitted-invalid", "repeat-block-stops", "unsatisfiable-stops"}
    counts |= {"ci-fix-without-log", "verdicts-on-accepted-head", "hand-written-gos"}
    counts |= {
        "poll-errors", "stuck-jobs", "failed-jobs", "ci-reruns",
        "max-interventions", "wasted-wakes", "productive-cost-usd", "wasted-cost-usd",
        "estimated-cost-usd",
        "engine-grants-total",
        "engine-escalations-total",
        "engine-grants-first-cap-grant",
        "engine-grants-convergence-cap-grant",
        "engine-escalations-first-cap-grant",
        "engine-escalations-convergence-cap-grant",
        "engine-escalations-moved-head-lands",
    }
    for name, value in windowed.items():
        if name in counts:
            assert value in (
                0,
                0.0,
                Unrecorded("no-feeder_items-table"),
                Unrecorded("no-job_telemetry-table"),
                Unrecorded("no-poll_errors-table"),
                Unrecorded("no-ci_reruns-table"),
                Unrecorded("no-driver_wakes-table"),
            ), name
        else:
            assert value is NO_RATIO, name
    assert metrics.followups == ()
    text = render_metrics(metrics, metrics)
    assert "approved-by-round-2-share - -\n" in text
    assert text.endswith("merged PRs with follow-ups\nnone\n")


def test_cli_windows_both_snapshots(tmp_path: Path, capsys) -> None:
    db = _loop_db(tmp_path)
    args = ["eval-report", "--db", str(db), "--baseline", str(db)]
    assert cli.main([*args, "--since", SINCE, "--until", UNTIL]) == 0
    assert "approved-by-round-2-share 0.40 0.40\n" in capsys.readouterr().out
    assert cli.main([*args, "--since", EMPTY[0], "--until", EMPTY[1]]) == 0
    out = capsys.readouterr().out
    assert "verdicts-per-merged-pr - -\n" in out
    assert "ci-fix-without-log 0 0\n" in out


def _engine_decision(
    connection: sqlite3.Connection,
    ticket_id: str,
    site: str,
    subject: str,
    rule: str,
    outcome: str,
    *,
    day: int,
) -> None:
    connection.execute(
        """
        INSERT INTO engine_decisions (
            repo, ticket_id, site, subject, rule, outcome, reason, checks,
            finding_ids, header, decided_at
        ) VALUES ('owner/repo', ?, ?, ?, ?, ?, NULL, '[]', '[]', NULL, ?)
        """,
        (ticket_id, site, subject, rule, outcome, _day(day)),
    )


def test_engine_decision_metrics_are_windowed_in_text_and_json(tmp_path: Path) -> None:
    _dispatcher, queue = setup(tmp_path)
    with sqlite3.connect(queue.path) as connection:
        _engine_decision(connection, "1", "cap", "revise-3", "first-cap-grant", "granted", day=3)
        _engine_decision(connection, "2", "repeat", "revise-2", "first-cap-grant", "granted", day=4)
        _engine_decision(connection, "3", "cap", "revise-3", "convergence-cap-grant", "granted", day=5)
        _engine_decision(connection, "4", "cap", "revise-3", "first-cap-grant", "escalated", day=6)
        _engine_decision(connection, "5", "moved-head", "a..b", "moved-head-lands", "escalated", day=7)
        _engine_decision(connection, "6", "moved-head", "a..c", "moved-head-lands", "landed", day=7)
        _engine_decision(connection, "7", "moved-head", "a..d", "moved-head-lands", "waiting", day=8)
        _engine_decision(connection, "8", "cap", "revise-3", "first-cap-grant", "granted", day=1)
        _engine_decision(connection, "9", "cap", "revise-3", "convergence-cap-grant", "escalated", day=12)

    windowed = build_metrics(queue.path, since=SINCE, until=UNTIL)
    values = _values(windowed)
    expected = {
        "engine-grants-total": 3,
        "engine-escalations-total": 2,
        "engine-grants-first-cap-grant": 2,
        "engine-grants-convergence-cap-grant": 1,
        "engine-escalations-first-cap-grant": 1,
        "engine-escalations-convergence-cap-grant": 0,
        "engine-escalations-moved-head-lands": 1,
    }
    for name, count in expected.items():
        assert values[name] == count, name

    text = render_metrics(windowed)
    for name, count in expected.items():
        assert f"{name} {count}\n" in text
    payload = json.loads(render_metrics_json(windowed))
    for name, count in expected.items():
        assert name in payload["windowed_metrics"]
        assert payload["metrics"][name] == count

    lifetime = _values(build_metrics(queue.path))
    assert lifetime["engine-grants-total"] == 4
    assert lifetime["engine-escalations-total"] == 3
    assert lifetime["engine-grants-first-cap-grant"] == 3
    assert lifetime["engine-escalations-convergence-cap-grant"] == 1


def test_engine_decision_metrics_report_unrecorded_without_engine_decisions_table(
    tmp_path: Path,
) -> None:
    _dispatcher, queue = setup(tmp_path)
    with sqlite3.connect(queue.path) as connection:
        connection.execute("DROP TABLE engine_decisions")

    metrics = build_metrics(queue.path)
    values = _values(metrics)
    payload = json.loads(render_metrics_json(metrics))
    for name in (
        "engine-grants-total",
        "engine-escalations-total",
        "engine-grants-first-cap-grant",
        "engine-grants-convergence-cap-grant",
        "engine-escalations-first-cap-grant",
        "engine-escalations-convergence-cap-grant",
        "engine-escalations-moved-head-lands",
    ):
        assert values[name] == Unrecorded("no-engine_decisions-table"), name
        assert payload["metrics"][name] == {"unrecorded": "no-engine_decisions-table"}


def test_first_round_approve_rate_splits_by_plan_mode_in_text_and_json(tmp_path: Path) -> None:
    _dispatcher, queue = setup(tmp_path)
    with sqlite3.connect(queue.path) as connection:
        _head_verdict(connection, "1", "v1-1", "A", day=3, review_round=1, lines=80)

        _raw_job(connection, "2", "plan", {"plan_mode": "light"}, created=2, state="failed")
        _raw_job(connection, "2", "plan", {"plan_mode": "full"}, created=2, state="cancelled")
        _head_verdict(connection, "2", "v2-1", "R", day=3, review_round=1, lines=80)
        _head_verdict(connection, "2", "v2-2", "A", day=4, review_round=2, lines=80)

        _head_verdict(connection, "3", "v3-1", "R", day=3, review_round=1, lines=80)
        _raw_job(connection, "3", "plan", {"plan_mode": "full"}, created=5)

        _raw_job(connection, "4", "plan", {"plan_mode": "light"}, created=2)
        _head_verdict(connection, "4", "v4-1", "A", day=3, review_round=1, lines=120)

        _raw_job(connection, "5", "plan", {"plan_mode": "full"}, created=2)
        _raw_job(connection, "5", "plan", {"plan_mode": "light"}, created=3)
        _head_verdict(connection, "5", "v5-1", "A", day=4, review_round=1, lines=120)
        _raw_job(connection, "5", "plan", {"plan_mode": "full"}, created=6)

        _raw_job(connection, "6", "plan", {"plan_mode": "light"}, created=2)
        _head_verdict(connection, "6", "v6-1", "R", day=3, review_round=1, lines=120)

        _raw_job(connection, "7", "plan", {"plan_mode": "full"}, created=2)
        _head_verdict(connection, "7", "v7-1", "A", day=3, review_round=1, lines=300)

        _raw_job(connection, "8", "plan", {}, created=2)
        _head_verdict(connection, "8", "v8-1", "R", day=3, review_round=1, lines=300)

        _raw_job(connection, "9", "plan", {"plan_mode": "light"}, created=1)
        _head_verdict(connection, "9", "v9-1", "R", day=1, review_round=1, lines=120)

    metrics = build_metrics(queue.path, since=SINCE, until=UNTIL)
    values = _values(metrics)
    assert values["first-round-approve-rate-plan-none"] == pytest.approx(1 / 3)
    assert values["first-round-approve-rate-plan-light"] == pytest.approx(2 / 3)
    assert values["first-round-approve-rate-plan-full"] == pytest.approx(1 / 2)

    text = render_metrics(metrics)
    assert "first-round-approve-rate-plan-none 0.33\n" in text
    assert "first-round-approve-rate-plan-light 0.67\n" in text
    assert "first-round-approve-rate-plan-full 0.50\n" in text

    payload = json.loads(render_metrics_json(metrics))
    for mode, expected in (("none", round(1 / 3, 4)), ("light", round(2 / 3, 4)), ("full", 0.5)):
        name = f"first-round-approve-rate-plan-{mode}"
        assert name in payload["windowed_metrics"]
        assert payload["metrics"][name] == expected

    empty = build_metrics(queue.path, since=EMPTY[0], until=EMPTY[1])
    empty_values = _values(empty)
    empty_text = render_metrics(empty)
    empty_payload = json.loads(render_metrics_json(empty))
    for mode in ("none", "light", "full"):
        name = f"first-round-approve-rate-plan-{mode}"
        assert empty_values[name] is NO_RATIO
        assert f"{name} -\n" in empty_text
        assert empty_payload["metrics"][name] is None


def test_scorecard_averages_known_tokens_and_splits_exit0_failures(tmp_path: Path) -> None:
    _dispatcher, queue = setup(tmp_path)
    done_known = _job(queue, "b1", "build", "b1")
    failed_exit0 = _job(queue, "b2", "build", "b2", state="failed")
    failed_nonzero = _job(queue, "b3", "build", "b3", state="failed")
    failed_null_flag = _job(queue, "b4", "build", "b4", state="failed")
    done_zero = _job(queue, "b5", "build", "b5")
    merge_only = _job(queue, "f1", "fix", "f1")
    queued = _job(queue, "b6", "build", "b6", state="queued")
    review = _job(queue, "r1", "review", "r1", state="failed")
    with sqlite3.connect(queue.path) as connection:
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = ?",
            (json.dumps({"kind": "merge-only"}), merge_only),
        )
        telemetry.ensure_table(connection)
        _telemetry(connection, done_known, {}, tokens=(100, 40, 25), tokens_unknown=0)
        _telemetry(connection, failed_exit0, {}, tokens=(50, 0, 10), tokens_unknown=0)
        _telemetry(connection, failed_nonzero, {}, tokens=(9999, 0, 9999), tokens_unknown=1)
        _telemetry(connection, failed_null_flag, {}, tokens=(80, 0, 20), tokens_unknown=None)
        _telemetry(connection, done_zero, {}, tokens=(0, 5, 0), tokens_unknown=0)
        _telemetry(connection, merge_only, {}, tokens=(5_000_000, 0, 5_000_000), tokens_unknown=0)
        _telemetry(connection, queued, {}, tokens=(5_000_000, 0, 5_000_000), tokens_unknown=0)
        _telemetry(connection, review, {}, tokens=(5_000_000, 0, 5_000_000), tokens_unknown=1)
        connection.executemany(
            f"UPDATE {telemetry.TABLE} SET exit_code = ? WHERE job_id = ?",
            [
                (0, done_known),
                (0, failed_exit0),
                (1, failed_nonzero),
                (0, failed_null_flag),
                (0, merge_only),
                (0, queued),
                (2, review),
            ],
        )

    metrics = build_metrics(queue.path)
    rows = {row.role: row for row in metrics.model_scorecard}
    build = rows["build"]
    assert build.harness == "claude"
    assert (build.jobs, build.fail_pct, build.avg_total_tokens, build.exit0_fail_pct) == (
        5, 60.0, 61.6667, 40.0,
    )
    reviewed = rows["review"]
    assert (reviewed.jobs, reviewed.fail_pct, reviewed.avg_total_tokens, reviewed.exit0_fail_pct) == (
        1, 100.0, None, 0.0,
    )
    assert set(rows) == {"build", "review"}

    payload = {row["role"]: row for row in json.loads(render_metrics_json(metrics))["model_scorecard"]}
    assert payload["build"]["avg_total_tokens"] == 61.6667
    assert payload["build"]["exit0_fail_pct"] == 40.0
    assert payload["review"]["avg_total_tokens"] is None
    assert payload["review"]["exit0_fail_pct"] == 0.0


def _split_brief(parent: int) -> dict[str, object]:
    return {"brief_text": f"**Brief**\n\n### Ticket\n```\nSplit from #{parent} (plan p).\n\nRisk: low\n```\n"}


def _outcome_db(directory: Path) -> Path:
    _dispatcher, queue = setup(directory)
    with sqlite3.connect(queue.path) as connection:
        telemetry.ensure_table(connection)
        feeder.ensure_tables(connection)
        for issue, state, bug in (("40", "split-parent", 0), ("41", "done", 0), ("42", "done", 0), ("50", "fed", 1), ("60", "abandoned", 0)):
            connection.execute(
                f"INSERT INTO {feeder.FEEDER_TABLE} (repo, issue, tracker, title, harness, state, bug, risk, "
                "issue_created_at, ticket_id, first_seen_at, seen_at) "
                "VALUES ('owner/repo', ?, 'github', 't', 'claude', ?, ?, 'low', 0, ?, 0, 0)",
                (issue, state, bug, issue),
            )
        for ticket_id, state in (("40", "abandoned"), ("41", "merged"), ("42", "merged"), ("50", "building"), ("60", "abandoned")):
            _ticket(connection, ticket_id, state=state)
        _raw_job(connection, "40", "plan", {}, created=2)
        _raw_job(connection, "41", "build", _split_brief(40), created=3, state="failed")
        _raw_job(connection, "41", "build", _split_brief(40), created=4, attempt=2)
        _raw_job(connection, "42", "build", _split_brief(40), created=4)
        _raw_job(connection, "50", "build", {}, created=5)
        _raw_job(connection, "60", "build", {}, created=5, state="failed")
        for job_id, created in connection.execute("SELECT id, created_at FROM jobs").fetchall():
            if not job_id.startswith("plan"):
                _telemetry(connection, job_id, {}, elapsed=600)
                connection.execute(
                    f"UPDATE {telemetry.TABLE} SET started_at = ? WHERE job_id = ?", (created + 60, job_id)
                )
        _head_verdict(connection, "41", "v41-1", "R", day=5, review_round=1, lines=10)
        _head_verdict(connection, "41", "v41-2", "A", day=6, review_round=2, lines=10)
        _head_verdict(connection, "42", "v42-1", "A", day=6, review_round=1, lines=10)
        connection.execute(
            "UPDATE verdict_heads SET verdict = CASE comment_id WHEN 'v41-1' THEN 'REVISE' ELSE 'APPROVE' END"
        )
        _transition(connection, "41", 7)
        _transition(connection, "42", 8)
    return queue.path


def test_a_split_parent_and_its_merged_parts_are_one_outcome_with_every_attempt(tmp_path: Path) -> None:
    work = build_metrics(_outcome_db(tmp_path), since=SINCE, until=UNTIL).outcome_work

    split = next(row for row in work["outcomes"] if row["id"] == "owner/repo#40")
    assert split["status"] == "delivered"
    assert split["tickets"] == ["40", "41", "42"]
    assert split["attempts"] == 4
    assert split["first_decision"] == "revise"
    assert split["rounds"] == {"value": 3, "label": "measured"}
    assert split["retries"] == {"value": 1, "label": "measured"}
    assert split["active_seconds"] == {"value": 1800, "label": "estimated"}
    assert split["queue_seconds"] == {"value": 180, "label": "estimated"}
    assert [row["id"] for row in work["outcomes"]] == ["owner/repo#40", "owner/repo#50", "owner/repo#60"]


def test_work_per_outcome_groups_by_project_and_work_type_and_keeps_incomplete_work(
    tmp_path: Path,
) -> None:
    db = _outcome_db(tmp_path)
    groups = {group["work_type"]: group for group in build_metrics(db, since=SINCE, until=UNTIL).outcome_work["groups"]}

    assert groups["bug-fix"]["delivered"] == 0
    assert groups["bug-fix"]["incomplete"] == 1
    assert groups["bug-fix"]["attempts_per_outcome"] is None
    assert groups["bug-fix"]["rounds"] == {"measured": 0, "missing": 0, "p50": None, "p90": None}
    feature = groups["feature"]
    assert (feature["project"], feature["delivered"], feature["incomplete"], feature["abandoned"]) == (
        "owner/repo", 1, 0, 1
    )
    assert feature["attempts_per_outcome"] == 4.0
    assert feature["first_decision"] == {"revise": 1}
    assert feature["rounds"] == {"measured": 1, "missing": 0, "p50": 3.0, "p90": 3.0}
    assert feature["active_seconds"] == {"measured": 0, "missing": 1, "p50": None, "p90": None}

    text = render_metrics(build_metrics(db, since=SINCE, until=UNTIL))
    assert "owner/repo bug-fix delivered 0 incomplete 1 abandoned 0 attempts-per-outcome - first-decision" in text
    assert "  rounds measured 1 missing 0 p50 3.0 p90 3.0" in text
    payload = json.loads(render_metrics_json(build_metrics(db, since=SINCE, until=UNTIL)))
    assert payload["outcome_work"]["groups"][0]["attempts_per_outcome"] is None


def test_retries_count_retry_jobs_not_failed_attempts(tmp_path: Path) -> None:
    now = [100.0]
    dispatcher, queue = setup(tmp_path, now)
    dispatcher.process(ticket(comment("go-1", GO.format(state="building"), author="grok-login")))
    for claim_at in (110, 130):
        now[0] = claim_at
        job = queue.claim("claude")
        assert job is not None
        now[0] = claim_at + 10
        queue.finish(job.id, owner="claude", handoff_comment_id=None)
        now[0] = claim_at + 11
        dispatcher.reconcile_jobs()

    [row] = build_metrics(queue.path).outcome_work["outcomes"]
    assert row["retries"] == {"value": 1, "label": "measured"}


def test_an_unsettled_split_stays_incomplete_and_withholds_its_ratio(tmp_path: Path) -> None:
    db = _outcome_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute(
            "INSERT INTO feeder_split_unsettled (repo, parent, checked_at) VALUES ('owner/repo', 40, ?)", (_day(8),)
        )
    work = build_metrics(db, since=SINCE, until=UNTIL).outcome_work

    assert next(row for row in work["outcomes"] if row["id"] == "owner/repo#40")["status"] == "incomplete"
    feature = next(group for group in work["groups"] if group["work_type"] == "feature")
    assert (feature["delivered"], feature["incomplete"], feature["attempts_per_outcome"]) == (0, 1, None)


def test_rounds_without_posting_times_are_still_counted(tmp_path: Path) -> None:
    db = _outcome_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("ALTER TABLE verdict_heads DROP COLUMN posted_at")
    work = build_metrics(db, since=SINCE, until=UNTIL).outcome_work

    split = next(row for row in work["outcomes"] if row["id"] == "owner/repo#40")
    assert split["rounds"] == {"value": 3, "label": "measured"}
    feature = next(group for group in work["groups"] if group["work_type"] == "feature")
    assert feature["rounds"] == {"measured": 1, "missing": 0, "p50": 3.0, "p90": 3.0}


@pytest.mark.parametrize("posting", ["recorded", "null", "dropped"])
def test_a_split_first_decision_follows_verdict_order_across_its_parts(tmp_path: Path, posting: str) -> None:
    db = _outcome_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM verdict_heads WHERE ticket_id = '41'")
        connection.execute("UPDATE verdict_heads SET posted_at = ? WHERE comment_id = 'v42-1'", (_day(4),))
        connection.execute("UPDATE handled_times SET handled_at = ? WHERE comment_id = 'v42-1'", (_day(4),))
        for comment_id, review_round, day, verdict in (("v41-1", 1, 5, "REVISE"), ("v41-2", 2, 6, "APPROVE")):
            connection.execute(
                "INSERT INTO verdict_heads (repo, ticket_id, comment_id, head, review_round, posted_at, "
                "changed_lines, verdict) VALUES ('owner/repo', '41', ?, ?, ?, ?, 10, ?)",
                (comment_id, comment_id, review_round, _day(day), verdict),
            )
        if posting == "null":
            connection.execute("UPDATE verdict_heads SET posted_at = NULL")
        elif posting == "dropped":
            connection.execute("ALTER TABLE verdict_heads DROP COLUMN posted_at")
    work = build_metrics(db, since=SINCE, until=UNTIL).outcome_work

    split = next(row for row in work["outcomes"] if row["id"] == "owner/repo#40")
    assert split["first_decision"] == "approve"
    feature = next(group for group in work["groups"] if group["work_type"] == "feature")
    assert feature["first_decision"] == {"approve": 1}


def test_retries_are_unavailable_when_jobs_record_no_attempt(tmp_path: Path) -> None:
    db = _outcome_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("ALTER TABLE jobs DROP COLUMN attempt")
    feature = next(
        group
        for group in build_metrics(db, since=SINCE, until=UNTIL).outcome_work["groups"]
        if group["work_type"] == "feature"
    )

    assert feature["retries"] == {"measured": 0, "missing": 1, "p50": None, "p90": None}


def test_split_with_abandoned_required_part_stays_incomplete_with_no_delivery_ratio(tmp_path: Path) -> None:
    db = _outcome_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM ticket_transitions WHERE ticket_id = '42'")
        connection.execute(f"UPDATE {feeder.FEEDER_TABLE} SET state = 'abandoned' WHERE issue = '42'")
        connection.execute("UPDATE ticket_state SET workflow_state = 'abandoned' WHERE ticket_id = '42'")
    work = build_metrics(db, since=SINCE, until=UNTIL).outcome_work

    outcomes = {row["id"]: row for row in work["outcomes"]}
    split = outcomes["owner/repo#40"]
    assert split["status"] == "incomplete"
    assert split["tickets"] == ["40", "41", "42"]
    assert split["attempts"] == 4
    assert split["retries"] == {"value": 1, "label": "measured"}
    assert outcomes["owner/repo#50"]["status"] == "incomplete"
    assert outcomes["owner/repo#60"]["status"] == "abandoned"

    groups = {group["work_type"]: group for group in work["groups"]}
    feature = groups["feature"]
    assert (feature["delivered"], feature["incomplete"], feature["abandoned"], feature["attempts_per_outcome"]) == (
        0, 1, 1, None
    )
    assert feature["first_decision"] == {}
    assert feature["rounds"] == {"measured": 0, "missing": 0, "p50": None, "p90": None}
    assert (groups["bug-fix"]["delivered"], groups["bug-fix"]["incomplete"], groups["bug-fix"]["attempts_per_outcome"]) == (
        0, 1, None
    )


def test_abandoned_split_attempt_with_successful_replacement_delivers_once(tmp_path: Path) -> None:
    db = _outcome_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM ticket_transitions WHERE ticket_id = '42'")
        connection.execute("DELETE FROM ticket_state WHERE ticket_id = '42'")
        connection.execute("DELETE FROM jobs WHERE ticket_id = '42'")
        connection.execute("DELETE FROM verdict_heads WHERE ticket_id = '42'")
        connection.execute(
            f"UPDATE {feeder.FEEDER_TABLE} SET ticket_id = '242', state = 'done' WHERE issue = '42'"
        )
        connection.executemany(
            "INSERT INTO ticket_sources (repo, ticket_id, source, pr_number) VALUES ('owner/repo', ?, '#42', ?)",
            [("142", "142"), ("242", "242")],
        )
        _ticket(connection, "142", state="abandoned")
        _raw_job(connection, "142", "build", _split_brief(40), created=4)
        connection.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
            "VALUES ('owner/repo', '142', 'building', 'abandoned', ?, 'poll')",
            (_day(5),),
        )
        _ticket(connection, "242", state="merged")
        _raw_job(connection, "242", "build", _split_brief(40), created=6)
        _transition(connection, "242", 9)

    work = build_metrics(db, since=SINCE, until=UNTIL).outcome_work
    assert [row["id"] for row in work["outcomes"]] == ["owner/repo#40", "owner/repo#50", "owner/repo#60"]
    split = next(row for row in work["outcomes"] if row["id"] == "owner/repo#40")
    assert split["status"] == "delivered"
    assert split["tickets"] == ["142", "242", "40", "41"]
    assert split["attempts"] == 5

    feature = next(group for group in work["groups"] if group["work_type"] == "feature")
    assert (feature["delivered"], feature["incomplete"], feature["abandoned"], feature["attempts_per_outcome"]) == (
        1, 0, 1, 5.0
    )


def test_distinct_merged_sibling_does_not_replace_abandoned_split_part(tmp_path: Path) -> None:
    db = _outcome_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM ticket_transitions WHERE ticket_id = '42'")
        connection.execute(f"UPDATE {feeder.FEEDER_TABLE} SET state = 'abandoned' WHERE issue = '42'")
        connection.execute("UPDATE ticket_state SET workflow_state = 'abandoned' WHERE ticket_id = '42'")
        connection.execute(
            f"INSERT INTO {feeder.FEEDER_TABLE} (repo, issue, tracker, title, harness, state, bug, risk, "
            "issue_created_at, ticket_id, first_seen_at, seen_at) "
            "VALUES ('owner/repo', '43', 'github', 't', 'claude', 'done', 0, 'low', 0, '43', 0, 0)"
        )
        _ticket(connection, "43", state="merged")
        _raw_job(connection, "43", "build", _split_brief(40), created=6)
        _transition(connection, "43", 9)

    work = build_metrics(db, since=SINCE, until=UNTIL).outcome_work
    split = next(row for row in work["outcomes"] if row["id"] == "owner/repo#40")
    assert split["status"] == "incomplete"
    assert split["attempts"] == 5
    feature = next(group for group in work["groups"] if group["work_type"] == "feature")
    assert (feature["delivered"], feature["incomplete"], feature["attempts_per_outcome"]) == (0, 1, None)


def test_bookkeeping_parent_without_ticket_state_or_feeder_row_is_not_a_missing_child(tmp_path: Path) -> None:
    db = _outcome_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM ticket_state WHERE ticket_id = '40'")
        connection.execute(f"DELETE FROM {feeder.FEEDER_TABLE} WHERE issue = '40'")

    work = build_metrics(db, since=SINCE, until=UNTIL).outcome_work
    split = next(row for row in work["outcomes"] if row["id"] == "owner/repo#40")
    assert split["status"] == "delivered"
    assert split["tickets"] == ["40", "41", "42"]
    assert split["attempts"] == 4


def test_split_with_all_children_abandoned_stays_abandoned(tmp_path: Path) -> None:
    db = _outcome_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM ticket_transitions WHERE ticket_id IN ('41', '42')")
        connection.execute(f"UPDATE {feeder.FEEDER_TABLE} SET state = 'abandoned' WHERE issue IN ('41', '42')")
        connection.execute("UPDATE ticket_state SET workflow_state = 'abandoned' WHERE ticket_id IN ('41', '42')")

    work = build_metrics(db, since=SINCE, until=UNTIL).outcome_work
    split = next(row for row in work["outcomes"] if row["id"] == "owner/repo#40")
    assert split["status"] == "abandoned"
    assert split["attempts"] == 4
    feature = next(group for group in work["groups"] if group["work_type"] == "feature")
    assert (feature["delivered"], feature["incomplete"], feature["abandoned"], feature["attempts_per_outcome"]) == (
        0, 0, 2, None
    )


def _release_db(directory: Path) -> Path:
    db = _outcome_db(directory)
    with sqlite3.connect(db) as connection:
        connection.executemany(
            "INSERT INTO ticket_transitions (repo, ticket_id, to_state, at, source) VALUES (?, ?, ?, ?, 'poll')",
            [
                ("owner/repo", "41", "building", _day(4)),
                ("owner/repo", "70", "building", _day(10)),
                ("owner/repo", "70", "merged", _day(11)),
                ("other/repo", "41", "merged", _day(19)),
            ],
        )
        _head_verdict(connection, "70", "v70", "A", day=11, review_round=1, lines=5)
        connection.execute("UPDATE verdict_heads SET verdict = 'APPROVE' WHERE ticket_id = '70'")
        connection.execute(
            "UPDATE feeder_items SET title = 'fix: regression from #41', issue_created_at = ?, seen_at = ? "
            "WHERE issue = '50'", (_day(9), _day(9)),
        )
        connection.execute("UPDATE feeder_items SET seen_at = ? WHERE issue = '60'", (_day(20),))
        _engine_decision(connection, "41", "cap", "r3", "first-cap-grant", "escalated", day=5)
        _engine_decision(connection, "42", "cap", "r3", "first-cap-grant", "granted", day=6)
        connection.execute(
            "UPDATE jobs SET detail = json_set(detail, '$.prompt_cost', "
            "json_object('job_id', id, 'estimated_tokens', 300)) WHERE ticket_id = '42'"
        )
        connection.execute(
            "UPDATE job_telemetry SET tokens_unknown = 0, tokens_in = 100, tokens_cached = 10, "
            "tokens_out = 20, cost_usd = 0.05 WHERE job_id LIKE 'build-41-%'"
        )
        connection.execute("UPDATE job_telemetry SET tokens_unknown = 1, tokens_in = 999 WHERE job_id LIKE 'build-42-%'")
    return db


def test_release_scorecard_reports_each_field_by_project_and_week(tmp_path: Path) -> None:
    metrics = build_metrics(_release_db(tmp_path), since=SINCE, until="2026-11-20T00:00:00Z")
    card = json.loads(render_metrics_json(metrics))["release_scorecard"]
    assert card["version"] == 1
    rows = {(row["project"], row["period"]): row for row in card["rows"]}
    assert {key: row["outcomes"] for key, row in rows.items()} == {
        ("owner/repo", "2026-W45"): 3, ("owner/repo", "2026-W46"): 1, ("owner/repo", "all"): 4,
        ("other/repo", "2026-W47"): 1, ("other/repo", "all"): 1, ("all", "all"): 5,
    }
    week = rows["owner/repo", "2026-W45"]
    assert week["verified_delivery"] == {"value": 0.5, "label": "measured", "covered": 2, "total": 3}
    assert week["first_review_approve"]["value"] == 0
    assert week["escalations"] == {"value": 1, "label": "measured", "covered": 3, "total": 3}
    assert week["escape_rate"] == {"value": 1, "label": "measured", "covered": 1, "total": 1}
    assert week["tokens_measured"] == {"value": 240, "label": "measured", "covered": 2, "total": 6}
    assert week["cost_usd_measured"] == {"value": 0.1, "label": "measured", "covered": 2, "total": 6}
    assert week["tokens_estimated"] == {"value": 300, "label": "estimated", "covered": 1, "total": 6}
    project = rows["owner/repo", "all"]
    assert project["first_review_approve"]["value"] == project["escape_rate"]["value"] == 0.5
    assert (project["rounds"]["p50"], project["rounds"]["p90"]) == (2, 2.8)
    assert (project["cycle_hours"]["p50"], project["cycle_hours"]["p90"]) == (60, 88.8)
    assert rows["other/repo", "all"]["escalations"]["value"] == 0
    for name in ("escape_rate", "first_review_approve"):
        assert rows["all", "all"][name] == {"value": 0.5, "label": "measured", "covered": 2, "total": 3}
    text = render_metrics(metrics)
    assert "release scorecard v1\n" in text
    assert "owner/repo 2026-W45 outcomes 3 verified_delivery 0.5 measured 2/3" in text
    assert "cycle_hours p50 60.0 p90 88.8 measured 2/2" in text
    assert "tokens_estimated 300 estimated 1/6" in text


def test_release_scorecard_labels_missing_fields_with_coverage(tmp_path: Path) -> None:
    db = _outcome_db(tmp_path)
    with sqlite3.connect(db) as connection:
        for table in ("engine_decisions", "job_telemetry", "verdict_heads"):
            connection.execute(f"DROP TABLE {table}")
    metrics = build_metrics(db, since=SINCE, until=UNTIL)
    row = next(r for r in metrics.release_scorecard["rows"] if r["project"] == "all")
    for name, total in (("escalations", 3), ("tokens_measured", 6), ("cost_usd_measured", 6),
                        ("tokens_estimated", 6), ("first_review_approve", 1), ("escape_rate", 1)):
        assert row[name] == {"value": None, "label": "unavailable", "covered": 0, "total": total}
    assert row["rounds"]["p50"] is row["rounds"]["p90"] is None
    assert "tokens_measured - unavailable 0/6" in render_metrics(metrics)


def test_release_scorecard_excludes_an_abandoned_required_child_from_delivery(tmp_path: Path) -> None:
    db = _outcome_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE feeder_items SET state = 'abandoned' WHERE issue = '42'")
        connection.execute("UPDATE ticket_state SET workflow_state = 'abandoned' WHERE ticket_id = '42'")
    card = build_metrics(db, since=SINCE, until=UNTIL).release_scorecard
    row = next(r for r in card["rows"] if r["project"] == "all")
    assert row["verified_delivery"] == {"value": 0, "label": "measured", "covered": 1, "total": 3}
    assert row["cycle_hours"]["total"] == row["first_review_approve"]["total"] == 0


def test_release_scorecard_withholds_escape_if_regression_was_edited_after_cutoff(tmp_path: Path) -> None:
    db = _release_db(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE feeder_items SET seen_at = ? WHERE issue = '50'", (_day(21),))
    card = build_metrics(db, since=SINCE, until="2026-11-20T00:00:00Z").release_scorecard
    row = next(r for r in card["rows"] if r["project"] == "all")
    assert row["escape_rate"] == {"value": 0, "label": "measured", "covered": 1, "total": 3}


def test_release_scorecard_counts_child_usage_once_per_job_and_separates_pricing(tmp_path: Path) -> None:
    db = _outcome_db(tmp_path)
    with sqlite3.connect(db) as connection:
        _telemetry(connection, "child", {}, tokens=(1_000_000, 0, 0))
        connection.execute(
            "UPDATE job_telemetry SET parent_job_id = (SELECT id FROM jobs WHERE ticket_id = '42') "
            "WHERE job_id = 'child'"
        )
        connection.execute(
            "UPDATE job_telemetry SET tokens_unknown = 0, tokens_in = 30, cost_usd = 1, cost_estimated = 1 "
            "WHERE job_id LIKE 'build-42-%'"
        )
    card = build_metrics(db, since="2026-11-08T00:00:00Z", until=UNTIL).release_scorecard
    row = next(r for r in card["rows"] if r["project"] == "all")
    assert row["tokens_measured"] == {"value": 1_000_030, "label": "measured", "covered": 1, "total": 4}
    assert row["cost_usd_estimated"] == {"value": 4, "label": "estimated", "covered": 1, "total": 4}
    assert row["cost_usd_measured"]["label"] == "unavailable"
    assert row["escape_rate"]["label"] == "unavailable"


def test_release_scorecard_groups_undated_outcomes_only_in_an_unbounded_report(tmp_path: Path) -> None:
    _, queue = setup(tmp_path)
    with sqlite3.connect(queue.path) as connection:
        _ticket(connection, "1", state="building")
    rows = build_metrics(queue.path).release_scorecard["rows"]
    row = next(r for r in rows if r["period"] == "unknown")
    assert row["verified_delivery"] == {"value": None, "label": "unavailable", "covered": 0, "total": 1}
    assert build_metrics(queue.path, since=SINCE).release_scorecard == {"version": 1, "rows": []}


def test_release_comparison_identical_baseline_has_zero_deltas(tmp_path: Path) -> None:
    db = _release_db(tmp_path)
    current = build_metrics(db, since=SINCE, until="2026-11-20T00:00:00Z")
    baseline = build_metrics(db, since=SINCE, until="2026-11-20T00:00:00Z")
    card = json.loads(render_metrics_json(current, baseline))["release_scorecard"]
    assert [row["project"] for row in card["comparison"]] == ["all", "other/repo", "owner/repo"]
    for row in card["comparison"]:
        assert row["assessment"] == "unchanged"
        assert row["sample"]["current"] == row["sample"]["baseline"]
        assert all(value == 0 for value in row["delta"].values() if value is not None)
    delta = card["comparison"][0]["delta"]
    assert delta["rounds"] == delta["rounds_p90"] == delta["cycle_hours"] == delta["cycle_hours_p90"] == 0
    assert delta["escalations"] == 0
    assert all(delta[name] is None for name in _USAGE_FIELDS)


def _release_cohort(directory: Path, decisions: str, *, escape: bool = False) -> Path:
    _, queue = setup(directory)
    with sqlite3.connect(queue.path) as connection:
        feeder.ensure_tables(connection)
        for i, decision in enumerate(decisions, start=1):
            _head_verdict(connection, str(i), f"v{i}", decision, day=6, review_round=1, lines=5)
            _transition(connection, str(i), 7)
        connection.execute(
            "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk, "
            "issue_created_at, first_seen_at, seen_at) "
            "VALUES ('owner/repo', '99', 'github', ?, 'claude', 'fed', 'low', ?, ?, ?)",
            ("fix: regression from #1" if escape else "unrelated", _day(9), _day(9), _day(20)),
        )
    return queue.path


@pytest.mark.parametrize(("escape", "assessment"), [(True, "regressed"), (False, "mixed")])
def test_release_comparison_higher_approvals_on_smaller_sample(tmp_path: Path, escape: bool, assessment: str) -> None:
    until = "2026-11-20T00:00:00Z"
    baseline = build_metrics(_release_cohort(tmp_path / "base", "AARR"), until=until)
    current = build_metrics(_release_cohort(tmp_path / "now", "AA", escape=escape), until=until)
    rows = json.loads(render_metrics_json(current, baseline))["release_scorecard"]["comparison"]
    assert [row["project"] for row in rows] == ["all", "owner/repo"]
    for row in rows:
        assert row["sample"] == {
            "current": {"outcomes": 2, "settled": 2}, "baseline": {"outcomes": 4, "settled": 4},
        }
        assert row["delta"]["first_review_approve"] == 0.5
        assert row["delta"]["escape_rate"] == (0.5 if escape else 0)
        assert row["assessment"] == assessment
    text = render_metrics(current, baseline)
    assert f"release scorecard delta owner/repo {assessment}" in text
    assert "first_review_approve 0.5" in text


def test_release_comparison_distinguishes_fewer_escapes_from_missing_observations(tmp_path: Path) -> None:
    db = _release_cohort(tmp_path / "now", "AA")
    until = "2026-11-20T00:00:00Z"
    baseline = build_metrics(_release_cohort(tmp_path / "base", "AA", escape=True), until=until)
    for cutoff, delta, assessment in [(until, -0.5, "improved"), (UNTIL, None, "insufficient")]:
        report = json.loads(render_metrics_json(build_metrics(db, until=cutoff), baseline))
        row = report["release_scorecard"]["comparison"][0]
        assert row["delta"]["escape_rate"] == delta
        assert row["assessment"] == assessment


def test_release_comparison_matches_projects_and_guards_delivery(tmp_path: Path) -> None:
    until = "2026-11-20T00:00:00Z"
    baseline = build_metrics(_release_cohort(tmp_path / "base", "RR", escape=True), until=until)
    current = build_metrics(_release_db(tmp_path / "now"), until=until)
    card = json.loads(render_metrics_json(current, baseline))["release_scorecard"]
    rows = {row["project"]: row for row in card["comparison"]}
    assert rows["all"]["delta"]["verified_delivery"] == -0.25
    project = rows["owner/repo"]
    assert project["delta"]["verified_delivery"] == -0.3333
    assert project["delta"]["escape_rate"] == 0
    assert project["delta"]["first_review_approve"] == 0.5
    assert project["assessment"] == "regressed"
    added = rows["other/repo"]
    assert added["sample"]["baseline"] == {"outcomes": 0, "settled": 0}
    assert all(value is None for value in added["delta"].values())
    assert added["assessment"] == "insufficient"


def test_release_comparison_preserves_weekly_consumers(tmp_path: Path) -> None:
    metrics = build_metrics(_release_db(tmp_path), since=SINCE, until="2026-11-20T00:00:00Z")
    compared = render_metrics_json(metrics, metrics)
    report = json.loads(compared)
    plain = json.loads(render_metrics_json(metrics))
    assert {"metrics", "weekly_digest", "model_scorecard", "outcome_work"} <= report.keys()
    assert "comparison" not in plain["release_scorecard"]
    assert report.pop("baseline") == plain
    assert report["release_scorecard"].pop("comparison")
    assert report == plain
    path = tmp_path / "weekly-2026-11-23.json"
    path.write_text(compared)
    weekly = collect_weekly(tmp_path)
    assert weekly["state"] == "ok" and weekly["weeks"][0]["metrics"]
    assert {"weekly_digest", "model_scorecard"} <= weekly.keys()
    assert weekly.pop("release_scorecard")["comparison"]["assessment"] == "unchanged"
    del plain["release_scorecard"]
    path.write_text(json.dumps(plain))
    assert collect_weekly(tmp_path) == {**weekly, "release_scorecard": {"project": "all", "state": "unsupported"}}
