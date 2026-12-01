from __future__ import annotations

import contextlib
import io
import json
import time
from pathlib import Path

import pytest

from lib import cli, maint_weekly, queue, self_deploy
from lib.dashboard import collect_snapshot
from lib.queue import SQLiteJobQueue
from tests.test_account_doctor import poller
from tests.test_dispatcher import RaisingGrokDelivery

REPO = "Owner/Factory"
GIB = 2**30
DAY = 24 * 60 * 60
NOW = 1_796_000_000.0
FLAG = ("orch", "maint-weekly", "maint-weekly-failed")
BACKUP_ERROR = "db-backup failed (exit 1): orch db-backup: database disk image is malformed"
RUN = {"run_id": "20261129T0400", "outcome": "failed", "reason": BACKUP_ERROR,
       "vhdx_before": 300 * GIB, "vhdx_after": 300 * GIB,
       "used_before": 120 * GIB, "used_after": 118 * GIB}


def run(**changes) -> maint_weekly.Run:
    return maint_weekly.parse_run({**RUN, **changes})


def wakes(job_queue: SQLiteJobQueue) -> list[tuple[object, ...]]:
    with contextlib.closing(job_queue.connect()) as connection:
        return [tuple(row) for row in connection.execute(
            "SELECT action, recipient, ticket_id, dedupe_key, timeout_seconds, detail FROM jobs ORDER BY created_at")]


def flags(job_queue: SQLiteJobQueue) -> list[tuple[object, ...]]:
    with contextlib.closing(job_queue.connect()) as connection:
        with contextlib.suppress(Exception):
            return [tuple(row) for row in connection.execute(
                "SELECT repo, ticket_id, reason, detail, raised_at FROM needs_attention")]
    return []


def summary(job_queue: SQLiteJobQueue) -> str:
    return (Path(job_queue.path).parent / "maint-weekly-last.txt").read_text()


@pytest.fixture
def job_queue(tmp_path: Path) -> SQLiteJobQueue:
    return SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: NOW)


def test_a_failed_run_raises_one_flag_naming_the_error_and_queues_one_grok_wake(job_queue: SQLiteJobQueue) -> None:
    maint_weekly.record(Path(job_queue.path), run(), REPO, NOW)
    assert flags(job_queue) == [(*FLAG, BACKUP_ERROR, NOW)]
    [(action, recipient, ticket, dedupe, timeout, detail)] = wakes(job_queue)
    assert (action, recipient, ticket, dedupe, timeout) == (
        "maint-weekly-failed", "grok", "maint-weekly", "maint-weekly-failed:owner/factory:20261129T0400", DAY)
    body = json.loads(detail)
    assert (body["run_id"], body["reason"]) == ("20261129T0400", BACKUP_ERROR)
    assert "Max" in body["detail"] and "wsl --shutdown" in body["detail"]
    assert "maint-weekly-failed" in queue.ACTIONS


def test_recording_the_same_run_twice_leaves_one_wake_and_one_flag(job_queue: SQLiteJobQueue) -> None:
    maint_weekly.record(Path(job_queue.path), run(), REPO, NOW)
    maint_weekly.record(Path(job_queue.path), run(), REPO, NOW + 60)
    assert len(wakes(job_queue)) == 1
    assert flags(job_queue) == [(*FLAG, BACKUP_ERROR, NOW)]


def test_a_new_failed_run_queues_a_second_wake(job_queue: SQLiteJobQueue) -> None:
    maint_weekly.record(Path(job_queue.path), run(), REPO, NOW)
    maint_weekly.record(Path(job_queue.path), run(run_id="20261206T0400", reason="compact failed"), REPO, NOW + 7 * 86400)
    assert [row[3] for row in wakes(job_queue)] == [
        "maint-weekly-failed:owner/factory:20261129T0400", "maint-weekly-failed:owner/factory:20261206T0400"]
    assert flags(job_queue) == [(*FLAG, "compact failed", NOW)]


def test_a_shrunk_run_clears_the_flag_and_a_skipped_run_leaves_it(job_queue: SQLiteJobQueue) -> None:
    maint_weekly.record(Path(job_queue.path), run(), REPO, NOW)
    maint_weekly.record(Path(job_queue.path), run(run_id="b", outcome="skipped", reason="busy at the 7:00 AM cutoff"), REPO, NOW)
    assert len(flags(job_queue)) == 1
    maint_weekly.record(Path(job_queue.path), run(run_id="c", outcome="shrunk", reason="compacted; services up"), REPO, NOW)
    assert flags(job_queue) == []
    assert len(wakes(job_queue)) == 1


@pytest.mark.parametrize("outcome,reason", [
    ("shrunk", "compacted; services up"),
    ("skipped", "busy at the 7:00 AM cutoff"),
    ("failed", BACKUP_ERROR),
])
def test_every_run_writes_the_summary_with_sizes_and_reason(
        job_queue: SQLiteJobQueue, outcome: str, reason: str) -> None:
    maint_weekly.record(Path(job_queue.path), run(outcome=outcome, reason=reason, vhdx_after=250 * GIB), REPO, NOW)
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(NOW))
    assert summary(job_queue) == (
        f"{stamp} {outcome}: {reason}; vhdx 300.0 GB -> 250.0 GB; WSL used 120.0 GB -> 118.0 GB\n")


def test_a_missing_size_reads_unknown(job_queue: SQLiteJobQueue) -> None:
    maint_weekly.record(Path(job_queue.path), run(outcome="skipped", used_after=None), REPO, NOW)
    assert "WSL used 120.0 GB -> unknown" in summary(job_queue)


@pytest.mark.parametrize("bad", [
    {**RUN, "outcome": "maybe"},
    {k: v for k, v in RUN.items() if k != "reason"},
    {**RUN, "vhdx_before": "big"},
    {**RUN, "used_after": True},
    [RUN],
])
def test_parse_run_refuses_a_bad_payload(bad) -> None:
    with pytest.raises(ValueError):
        maint_weekly.parse_run(bad)


def orch_record(monkeypatch, capsys, db: Path, stdin: str, repo: str | None = REPO) -> tuple[int, str]:
    monkeypatch.setattr(self_deploy, "own_repo", lambda *a: repo)
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    code = cli.main(["maint-weekly", "record", "--db", str(db)])
    return code, capsys.readouterr().err


def test_the_cli_records_a_failed_run_from_stdin(tmp_path: Path, monkeypatch, capsys) -> None:
    db = tmp_path / "orch.db"
    SQLiteJobQueue(db, clock=time.time)
    code, err = orch_record(monkeypatch, capsys, db, json.dumps(RUN))
    assert (code, err) == (0, "")
    job_queue = SQLiteJobQueue(db, clock=time.time)
    assert BACKUP_ERROR in summary(job_queue)
    assert [row[:3] for row in flags(job_queue)] == [FLAG]
    assert len(wakes(job_queue)) == 1


def test_the_cli_exits_1_on_bad_json(tmp_path: Path, monkeypatch, capsys) -> None:
    code, err = orch_record(monkeypatch, capsys, tmp_path / "orch.db", "{not json")
    assert code == 1 and err.startswith("orch maint-weekly record:") and err.count("\n") == 1
    assert not (tmp_path / "maint-weekly-last.txt").exists()


def test_the_cli_exits_1_when_a_failed_run_cannot_wake_anyone(tmp_path: Path, monkeypatch, capsys) -> None:
    SQLiteJobQueue(tmp_path / "orch.db", clock=time.time)
    code, err = orch_record(monkeypatch, capsys, tmp_path / "orch.db", json.dumps(RUN), repo=None)
    assert code == 1 and "no wake" in err
    assert BACKUP_ERROR in (tmp_path / "maint-weekly-last.txt").read_text()


def test_mission_control_lists_the_failed_shrink(job_queue: SQLiteJobQueue, tmp_path: Path) -> None:
    maint_weekly.record(Path(job_queue.path), run(), REPO, NOW)
    log = tmp_path / "poller.log"
    log.write_text("")
    snapshot = collect_snapshot(Path(job_queue.path), log, now=NOW)
    [item] = [i for i in snapshot["attention"]["items"] if i["kind"] == "needs-attention"]
    assert item["detail"] == f"maint-weekly-failed: {BACKUP_ERROR}"


def test_an_undelivered_failed_shrink_wake_that_times_out_is_not_retried(tmp_path: Path) -> None:
    world = poller(tmp_path, sign_ins=False)
    world.dispatcher.grok_delivery = RaisingGrokDelivery(OSError("webhook down"))
    maint_weekly.record(Path(world.queue.path), run(), REPO, 60.0)
    world.poll(60.0)
    for at in (DAY + 60.0, DAY + 120.0):
        world.poll(at)
        with contextlib.closing(world.queue.connect()) as connection:
            rows = [tuple(row) for row in connection.execute(
                "SELECT action, state, failure_handled, attempt FROM jobs ORDER BY created_at")]
            assert rows == [("maint-weekly-failed", "failed", 1, 1)]


@pytest.mark.parametrize("outcome,code", [("failed", 1), ("skipped", 0), ("shrunk", 1)])
def test_a_corrupt_dispatcher_db_still_gets_the_summary(tmp_path: Path, monkeypatch, capsys, outcome, code) -> None:
    db = tmp_path / "orch.db"
    db.write_text("not a database")
    (tmp_path / "maint-weekly-last.txt").write_text("previous Sunday\n")
    got, _ = orch_record(monkeypatch, capsys, db, json.dumps({**RUN, "outcome": outcome}))
    assert got == code
    assert BACKUP_ERROR in (tmp_path / "maint-weekly-last.txt").read_text()
    assert db.read_text() == "not a database"


@pytest.mark.parametrize("outcome,code", [("failed", 1), ("skipped", 0), ("shrunk", 0)])
def test_recording_never_creates_the_dispatcher_db(tmp_path: Path, monkeypatch, capsys, outcome, code) -> None:
    db = tmp_path / "orch.db"
    got, _ = orch_record(monkeypatch, capsys, db, json.dumps({**RUN, "outcome": outcome, "reason": "dry run"}))
    assert got == code
    assert "dry run" in (tmp_path / "maint-weekly-last.txt").read_text()
    assert not db.exists() and [p.name for p in tmp_path.iterdir()] == ["maint-weekly-last.txt"]
