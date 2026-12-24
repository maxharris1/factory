"""A placed `orch job run` that cannot start its command gives the job and its slot back.

Between the runner recording itself on the slot and the worker being recorded,
any error requeues the job within its free-requeue budget, says what happened,
and touches nothing once a worker started or another run holds the slot.
Every test uses a temp database, a temp machines.yml and no real host.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import cli
from lib.commands import job_run as command
from lib.job_state import FAILED_UNSTARTED, MAX_FREE_REQUEUES, REQUEUED_EARLY_EXIT, RUN_DIED
from tests.pool_helpers import CLAIM_HASH
from tests.test_job_state import Poller
from tests.test_liveness_requeue import _box_poller, _details


def run(poller: Poller, job_id: str, *argv: str) -> int:
    return cli.main([
        "job", "run", "codex-bot", job_id, "--db", str(poller.path),
        "--machines", str(poller.machines), "--interval", "0.2", "--", *(argv or ("true",)),
    ])


def raising(exc: BaseException):
    def fail(*_args, **_kwargs):
        raise exc

    return fail


BEFORE_START = [
    (command, "account_environ", ValueError("bad login folder")),
    (command.skill_preflight, "checkout_root", RuntimeError("no checkout root")),
    (command, "routing_argv_for_detail", KeyError("route")),
    (command.telemetry, "start_session", UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad key")),
    (command.telemetry, "state_dir", OSError("state directory is gone")),
    (command.codex_sandbox, "is_sandboxed_exec", TypeError("argv")),
    (command.placed_run.PlacedRun, "before_start", ValueError("in setup")),
]


@pytest.mark.parametrize(
    ("owner", "name", "error"), BEFORE_START, ids=[name for _owner, name, _error in BEFORE_START]
)
def test_any_error_before_the_start_requeues_the_job_and_frees_its_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd, owner, name: str, error: Exception
) -> None:
    poller, job_id = _box_poller(tmp_path)
    marker = tmp_path / "ran"
    monkeypatch.setattr(owner, name, raising(error))

    code = run(poller, job_id, "touch", str(marker))

    err = capfd.readouterr().err
    row = poller.row(job_id)
    assert (row["state"], row["attempt"], row["generation"]) == ("queued", 1, 1), err
    assert poller.pool.placement(job_id) is None
    assert code == command.REQUEUED_EXIT
    assert not marker.exists()
    (event, detail), = _details(poller)
    assert event == REQUEUED_EARLY_EXIT
    assert type(error).__name__ in detail and "free requeue 1 of 3" in detail
    assert f"job {job_id} not started" in err and type(error).__name__ in err


@pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(3)], ids=["interrupt", "exit"])
def test_an_interrupt_before_the_start_frees_the_slot_and_still_ends_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    poller, job_id = _box_poller(tmp_path)
    monkeypatch.setattr(command.telemetry, "start_session", raising(error))
    with pytest.raises(type(error)):
        command._job_run([
            "codex-bot", job_id, "--db", str(poller.path), "--machines", str(poller.machines), "--", "true",
        ])
    assert poller.row(job_id)["state"] == "queued"
    assert poller.pool.placement(job_id) is None
    assert [event for event, _detail in _details(poller)] == [REQUEUED_EARLY_EXIT]


def test_a_launch_that_always_fails_ends_failed_once_its_free_requeues_are_spent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    poller, job_id = _box_poller(tmp_path)
    monkeypatch.setattr(command.telemetry, "start_session", raising(ValueError("always")))
    codes = [run(poller, job_id)]
    while poller.row(job_id)["state"] == "queued" and len(codes) < 10:
        poller.claim()
        codes.append(run(poller, job_id))
    assert codes == [command.REQUEUED_EXIT] * MAX_FREE_REQUEUES + [1]
    assert poller.row(job_id)["state"] == "failed"
    assert poller.pool.placement(job_id) is None
    assert [event for event, _detail in _details(poller)] == (
        [REQUEUED_EARLY_EXIT] * MAX_FREE_REQUEUES + [FAILED_UNSTARTED]
    )
    poller.now[0] = time.time() + 1
    poller.dispatcher.reconcile_jobs()
    assert [(state, attempt) for _id, state, attempt in poller.jobs()] == [("failed", 1), ("queued", 2)]


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE device_slots SET worker_pid = 4242",
        "UPDATE device_slots SET remote_started = 1",
        "UPDATE device_slots SET runner_pid = runner_pid + 1",
        "UPDATE jobs SET claim_token_hash = 'later'; UPDATE device_slots SET run_token_hash = NULL",
        "UPDATE jobs SET state = 'done'",
    ],
    ids=["worker", "remote-start", "other-runner", "later-claim", "finished"],
)
def test_a_started_or_reclaimed_job_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd, change: str
) -> None:
    poller, job_id = _box_poller(tmp_path)
    left: list[dict] = []

    def slot_and_job() -> dict:
        with poller.queue.connect() as connection:
            slot = connection.execute("SELECT * FROM device_slots WHERE job_id = ?", (job_id,)).fetchone()
        return {"job": dict(poller.row(job_id)), "slot": None if slot is None else dict(slot)}

    def changed_then_fail(*_args, **_kwargs):
        with poller.queue.connect() as connection:
            for statement in change.split("; "):
                connection.execute(statement)
            connection.commit()
        left.append(slot_and_job())
        raise ValueError("late")

    assert poller.row(job_id)["claim_token_hash"] == CLAIM_HASH
    monkeypatch.setattr(command.telemetry, "start_session", changed_then_fail)
    assert run(poller, job_id) == 2
    assert [slot_and_job()] == left
    assert _details(poller) == []
    assert "ValueError: late" in capfd.readouterr().err


def test_an_error_after_the_worker_started_never_requeues_the_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd
) -> None:
    poller, job_id = _box_poller(tmp_path)

    def fail_after_start(argv, *, started, execed, **_kwargs):
        started(4_000_000)
        execed()  # the command ran, then the run breaks
        raise ValueError("after the start")

    monkeypatch.setattr(command, "job_run", SimpleNamespace(
        **{**vars(command.job_run), "run": fail_after_start}
    ))
    assert run(poller, job_id) == 2
    assert "ValueError: after the start" in capfd.readouterr().err
    assert poller.row(job_id)["state"] == "running"  # its run-died event sends it to T6
    assert [event for event, _detail in _details(poller)] == [RUN_DIED]


def test_the_reason_never_shows_a_secret_of_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd
) -> None:
    poller, job_id = _box_poller(tmp_path)
    monkeypatch.setenv("SOME_API_KEY", "abc-not-for-logs-123")
    monkeypatch.setattr(
        command.telemetry, "start_session", raising(ValueError("refused abc-not-for-logs-123"))
    )
    run(poller, job_id)
    assert "abc-not-for-logs-123" not in capfd.readouterr().err + str(_details(poller))
    assert poller.row(job_id)["state"] == "queued"
