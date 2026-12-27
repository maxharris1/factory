"""A placed `orch job run` that cannot start its command gives the job and its slot back.

Between the runner recording itself on the slot and the worker being recorded,
any error requeues the job within its free-requeue budget, says what happened,
and touches nothing once a worker started or another run holds the slot.
Every test uses a temp database, a temp machines.yml and no real host.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import cli, remote
from lib import qa_proof_placement as qa_proof
from lib.commands import job_run as command
from lib.device_pool import (
    CHECKOUT_BACKOFF_SECONDS,
    PREFLIGHT_BACKOFF_SECONDS,
    UNREACHABLE_BACKOFF_SECONDS,
)
from lib.job_state import (
    FAILED_UNSTARTED,
    MAX_FREE_REQUEUES,
    REPO_NETWORK_LIMIT_SECONDS,
    REQUEUED_EARLY_EXIT,
    REQUEUED_UNREACHABLE,
    RUN_DIED,
    record_job_event,
    repo_network_down_since,
)
from lib.qa_capabilities import MEASURED
from lib.queue import JobRequest, QueueError
from lib.wait import ExistingJobQueue
from tests.pool_helpers import CLAIM_HASH
from tests.test_job_state import Poller
from tests.test_liveness_requeue import _box_poller, _details
from tests.test_remote_start import Ssh


def run(poller: Poller, job_id: str, *argv: str) -> int:
    worktree = argv == ("--worktree",)
    return cli.main([
        "job", "run", "codex-bot", job_id, "--db", str(poller.path),
        "--machines", str(poller.machines), "--interval", "0.2", *(argv if worktree else ()),
        "--", *(argv if argv and not worktree else ("true",)),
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


def _offline_around(monkeypatch: pytest.MonkeyPatch, ssh: Ssh, error: Exception | None = None) -> None:
    """Drop the link to pc as the start is recorded (or, with error, right after)."""
    original = command.placed_run.PlacedRun.before_start

    def before_start(placed) -> None:
        try:
            original(placed)
            if error is not None:
                raise error
        finally:
            ssh.offline("fakepc-codex-bot").touch()

    monkeypatch.setattr(command.placed_run.PlacedRun, "before_start", before_start)


def _ssh_poller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Poller, Ssh, str]:
    poller, ssh = Poller(tmp_path, now=time.time()), Ssh(tmp_path)
    poller.queue.clock = lambda: poller.now[0]
    for key, value in ssh.env().items():
        monkeypatch.setenv(key, value)
    return poller, ssh, poller.review(timeout=3600)


def test_a_refused_start_falls_back_to_another_pair_while_its_device_is_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd
) -> None:
    poller, ssh, job_id = _ssh_poller(tmp_path, monkeypatch)
    now = poller.now[0]
    with poller.queue.connect() as connection:
        required = qa_proof.require(
            connection, "maxharris1/factory", "review", {"docker": ("docker", "info")}, 300, "max", now
        )
        for name, age in (("pc", 280), ("box", 0)):
            qa_proof.store(connection, qa_proof.Receipt(
                repo=required.repo, harness="codex", account="codex-default", device=name,
                environment_digest=qa_proof.environment_digest(
                    poller.config, poller.config.device(name), "codex", "codex-default"
                ),
                probe_digest=required.probe_digest,
                capabilities={"docker": qa_proof.CapabilityResult(MEASURED, 0)},
                observed_at=now - age,
            ))
    assert poller.claim().device == "pc"
    poller.now[0] += 30
    monkeypatch.setattr(
        command, "open_queue", lambda path: ExistingJobQueue(path, clock=lambda: poller.now[0])
    )
    _offline_around(monkeypatch, ssh)

    code = run(poller, job_id)

    err = capfd.readouterr().err
    assert "start refused: stale for codex/codex-default on pc" in err
    assert (code, poller.row(job_id)["state"]) == (command.REQUEUED_EXIT, "queued"), err
    assert poller.pool.placement(job_id) is None
    assert poller.claim().device == "box"
    with poller.queue.connect() as connection:
        attempts = connection.execute(
            f"SELECT device, state, submitted_at FROM {qa_proof.ATTEMPTS_TABLE} ORDER BY id"
        ).fetchall()
    assert [tuple(row) for row in attempts] == [("pc", "refused", None), ("box", "claimed", None)]


@pytest.mark.parametrize("error", [QueueError("late"), sqlite3.OperationalError("late"), OSError("late")])
def test_an_error_after_a_remote_start_is_recorded_holds_the_slot_while_the_device_is_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    poller, ssh, job_id = _ssh_poller(tmp_path, monkeypatch)
    assert poller.claim().device == "pc"
    _offline_around(monkeypatch, ssh, error)

    assert run(poller, job_id) == 1

    assert poller.row(job_id)["state"] == "running"
    slot = poller.pool.placement(job_id)
    assert slot is not None and slot.remote_started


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


# --- a checkout that keeps failing on the device ------------------------------


def _remote_poller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Poller, str]:
    poller = Poller(tmp_path, box=False, now=time.time())
    poller.queue.clock = time.time
    for key, value in Ssh(tmp_path).env().items():
        monkeypatch.setenv(key, value)
    return poller, poller.review(timeout=3600)


def _run_until_idle(poller: Poller, limit: int) -> tuple[list[int], list[int]]:
    """Claim and run until nothing is left to claim, letting each backoff pass."""
    codes: list[int] = []
    waits: list[int] = []
    while len(codes) < limit:
        poller.now[0] = time.time()
        poller.dispatcher.reconcile_jobs()
        claimed = poller.pool.claim("codex")
        if claimed is None:
            with poller.queue.connect() as connection:
                wait = connection.execute(
                    "SELECT MAX(until) - (SELECT MAX(recorded_at) FROM job_events WHERE event IN "
                    "('requeued-unstarted', 'requeued-early-exit', 'failed-unstarted')) FROM device_backoff"
                ).fetchone()[0]
                connection.execute("DELETE FROM device_backoff")
                connection.commit()
            if wait is None:
                break
            waits.append(round(wait))
            continue
        codes.append(run(poller, claimed[0].id, "--worktree"))
    return codes, waits


def test_a_checkout_that_always_fails_backs_off_then_ends_at_a_stuck_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    poller, job_id = _remote_poller(tmp_path, monkeypatch)
    monkeypatch.setattr(
        command.placed_run.PlacedRun, "remote_checkout",
        raising(remote.CheckoutError("checkout failed on pc: git fetch failed")),
    )

    codes, waits = _run_until_idle(poller, limit=20)

    row = [command.REQUEUED_EXIT] * MAX_FREE_REQUEUES + [1]
    assert codes == row * 2  # the job, then T6's one retry of it
    assert waits == [*CHECKOUT_BACKOFF_SECONDS, CHECKOUT_BACKOFF_SECONDS[-1]] * 2
    assert [(state, attempt) for _id, state, attempt in poller.jobs()][:2] == [("failed", 1), ("failed", 2)]
    events = [(event, detail) for event, detail in _details(poller) if "git fetch failed" in detail]
    assert [event for event, _detail in events] == (
        [REQUEUED_EARLY_EXIT] * MAX_FREE_REQUEUES + [FAILED_UNSTARTED]
    ) * 2
    assert "pc/codex backed off 60s" in events[0][1] and "failed for T6" in events[3][1]
    assert poller.pool.placement(job_id) is None
    with poller.queue.connect() as connection:
        assert [tuple(row) for row in connection.execute("SELECT stuck, stuck_reason FROM ticket_state")] == [
            (1, "job-failed-2")
        ]


def test_a_checkout_that_fails_once_charges_no_round_or_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    poller, job_id = _remote_poller(tmp_path, monkeypatch)
    before = dict(poller.row(job_id))
    poller.claim()
    with monkeypatch.context() as broken:
        broken.setattr(
            command.placed_run.PlacedRun, "remote_checkout", raising(remote.CheckoutError("checkout failed on pc: x")),
        )
        assert run(poller, job_id, "--worktree") == command.REQUEUED_EXIT
    after = dict(poller.row(job_id))
    assert {**after, "last_activity_at": 0} == {**before, "last_activity_at": 0}


def test_a_brief_over_the_limit_fails_at_once_and_backs_nothing_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd
) -> None:
    poller, job_id = _remote_poller(tmp_path, monkeypatch)
    brief = tmp_path / "brief.md"
    brief.write_bytes(b"x" * (command.MAX_BRIEF_BYTES + 1))
    monkeypatch.setenv("ORCH_JOB_BRIEF", str(brief))
    poller.claim()

    assert run(poller, job_id, "--worktree") == 1

    assert poller.row(job_id)["state"] == "failed"
    assert poller.pool.placement(job_id) is None
    (event, detail), = _details(poller)
    assert event == FAILED_UNSTARTED
    assert f"is over {command.MAX_BRIEF_BYTES} bytes" in detail
    assert f"is over {command.MAX_BRIEF_BYTES} bytes" in capfd.readouterr().err
    poller.now[0] = time.time()
    poller.dispatcher.reconcile_jobs()
    assert poller.pool.claim("codex") is not None  # T6's retry, on a device that is not backed off


def test_a_missing_tool_on_the_device_still_uses_no_free_requeue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    poller, job_id = _remote_poller(tmp_path, monkeypatch)
    monkeypatch.setattr(
        command.placed_run.PlacedRun, "remote_checkout", raising(remote.PreflightError("missing on pc: gh")),
    )
    runs = MAX_FREE_REQUEUES + 2
    codes, waits = _run_until_idle(poller, limit=runs)
    assert codes == [command.REQUEUED_EXIT] * runs
    assert set(waits) == {PREFLIGHT_BACKOFF_SECONDS}
    assert poller.jobs() == [(job_id, "queued", 1)]
    assert {event for event, _detail in _details(poller)} == {"requeued-unstarted"}


# --- an outage of the device or its network -----------------------------------


class Pc:
    """The device as `orch job run` calls it: preflight, then a checkout with `failure`'s answer."""

    def __init__(self, failure: remote.Called, *, offline: bool = False) -> None:
        self.failure, self.offline = failure, offline

    def call(self, argv, *, timeout: float, input: bytes | None = None) -> remote.Called:
        if self.offline:
            return remote.Called(remote.SSH_UNREACHABLE, "", "")
        return self.failure if "orch-checkout" in argv[-1] else remote.Called(0, "", "")


def _git_failure(text: str, reason: str = "git fetch failed") -> remote.Called:
    return remote.Called(3, "", f"{text}\norch-checkout: {reason}\n")


NO_HOST = _git_failure("fatal: unable to access 'https://github.com/o/r.git/': Could not resolve host: github.com")
BAD_SHA = _git_failure("fatal: remote error: upload-pack: not our ref " + "a" * 40, "cannot fetch " + "a" * 40)


def _simulate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: Pc, *, tickets: int, outage: float, until: float
) -> tuple[Poller, set[str]]:
    """Poll every 30 s on a fake clock. After the outage a claimed job starts and ends well."""
    poller = Poller(tmp_path, box=False, now=1_000_000.0)
    monkeypatch.setattr(
        command, "open_queue", lambda path: ExistingJobQueue(path, clock=lambda: poller.now[0])
    )
    monkeypatch.setattr(command, "SshTransport", lambda: device)
    for number in range(tickets):
        poller.queue.enqueue(
            JobRequest(
                repo="owner/repo", ticket_id=str(number), action="review", recipient="codex",
                source_comment_id=f"ready-{number}", timeout_seconds=3600, head="a" * 40,
                detail='{"round": "1/1", "action": "review", "pr_number": 72}',
            ),
            dedupe_key=f"review:{number}",
        )
    begin, started = poller.now[0], set()
    while poller.now[0] < begin + until:
        poller.dispatcher.reconcile_jobs()
        claimed = []
        while (claim := poller.pool.claim("codex")) is not None:
            claimed.append(claim[0])
        for job in claimed:
            if poller.now[0] < begin + outage:
                run(poller, job.id, "--worktree")
                continue
            started.add(job.request.ticket_id)
            with poller.queue.connect() as connection:
                connection.execute("DELETE FROM device_slots WHERE job_id = ?", (job.id,))
                connection.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (job.id,))
                connection.commit()
        poller.now[0] += 30
    return poller, started


def _stuck(poller: Poller) -> int:
    with poller.queue.connect() as connection:
        return connection.execute("SELECT COUNT(*) FROM ticket_state WHERE stuck = 1").fetchone()[0]


@pytest.mark.parametrize("minutes", [30, 60])
@pytest.mark.parametrize("device", [Pc(NO_HOST, offline=True), Pc(NO_HOST)], ids=["device", "network"])
def test_an_outage_sticks_no_ticket_and_charges_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: Pc, minutes: int
) -> None:
    poller, started = _simulate(
        tmp_path, monkeypatch, device, tickets=4, outage=minutes * 60, until=minutes * 60 + 600
    )
    assert _stuck(poller) == 0
    assert started == {"0", "1", "2", "3"}
    assert {(state, attempt) for _id, state, attempt in poller.jobs()} == {("done", 1)}
    assert {event for event, _detail in _details(poller)} == {REQUEUED_UNREACHABLE}
    # at most the three slots' jobs run for each five-minute pause
    assert len(_details(poller)) <= 3 * minutes * 60 / UNREACHABLE_BACKOFF_SECONDS


def _backoffs(poller: Poller) -> set[tuple[str, str]]:
    with poller.queue.connect() as connection:
        return {(row[0], row[1]) for row in connection.execute("SELECT device, harness FROM device_backoff")}


def test_a_repository_host_that_never_resolves_ends_at_a_stuck_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hours = 6 * 3600
    poller, _started = _simulate(tmp_path, monkeypatch, Pc(NO_HOST), tickets=1, outage=hours, until=hours)
    assert _stuck(poller) == 1
    free = REPO_NETWORK_LIMIT_SECONDS // UNREACHABLE_BACKOFF_SECONDS
    row = [REQUEUED_UNREACHABLE] * free + [REQUEUED_EARLY_EXIT] * MAX_FREE_REQUEUES + [FAILED_UNSTARTED]
    assert [event for event, _detail in _details(poller) if event in row] == row * 2  # the job, then T6's retry


def test_a_device_that_stays_off_is_never_counted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hours = 6 * 3600
    poller, _started = _simulate(
        tmp_path, monkeypatch, Pc(NO_HOST, offline=True), tickets=1, outage=hours, until=hours
    )
    assert _stuck(poller) == 0
    assert {event for event, _detail in _details(poller)} == {REQUEUED_UNREACHABLE}


def test_a_run_that_started_ends_the_series_of_network_failures(tmp_path: Path) -> None:
    poller = Poller(tmp_path, box=False, now=1000.0)
    job_id = poller.review(timeout=3600)
    with poller.queue.connect() as connection:
        def record(event: str, detail: str, at: float) -> float | None:
            record_job_event(connection, job_id, event, detail, at)
            return repo_network_down_since(connection, job_id)

        assert record(REQUEUED_UNREACHABLE, "pc is unreachable over ssh (pc)", 10) is None
        assert record(REQUEUED_UNREACHABLE, "checkout failed on pc: git fetch failed", 20) == 20
        assert record(REQUEUED_UNREACHABLE, "checkout failed on pc: git fetch failed", 30) == 20
        assert record(REQUEUED_EARLY_EXIT, "checkout failed on pc: git fetch failed", 40) == 20
        assert record(RUN_DIED, "exit 1", 50) is None
        assert record(REQUEUED_UNREACHABLE, "checkout failed on pc: git fetch failed", 60) == 60


@pytest.mark.parametrize(("offline", "harness"), [(False, "codex"), (True, "")], ids=["repository", "device"])
def test_a_repository_network_fault_pauses_only_the_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offline: bool, harness: str
) -> None:
    poller, _started = _simulate(
        tmp_path, monkeypatch, Pc(NO_HOST, offline=offline), tickets=1, outage=30, until=30
    )
    assert _backoffs(poller) == {("pc", harness)}


def test_a_commit_that_does_not_exist_still_ends_at_a_stuck_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    poller, _started = _simulate(
        tmp_path, monkeypatch, Pc(BAD_SHA), tickets=1, outage=2400, until=2400
    )
    assert _stuck(poller) == 1
    # one bad ticket pauses the lane briefly every time
    pauses = [detail.partition("backed off ")[2].split("s")[0] for event, detail in _details(poller)
              if event in (REQUEUED_EARLY_EXIT, FAILED_UNSTARTED)]
    assert pauses == ["60"] * 2 * (MAX_FREE_REQUEUES + 1)


def test_a_checkout_error_never_shows_a_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd
) -> None:
    monkeypatch.setenv("SOME_API_KEY", "walrus-harbor-not-for-logs")
    failure = _git_failure(
        "fatal: could not read Password for 'http://tok3nvalue@host': terminal prompts disabled, "
        + "x" * 90 + " walrus-harbor-not-for-logs"
    )
    poller, _started = _simulate(tmp_path, monkeypatch, Pc(failure), tickets=1, outage=30, until=30)
    with poller.queue.connect() as connection:
        reasons = [str(row[0]) for row in connection.execute("SELECT reason FROM device_backoff")]
    recorded = [capfd.readouterr().err, str(_details(poller)), str(reasons)]
    for text in recorded:
        assert "could not read Password for" in text
        assert "tok3nvalue" not in text
        assert "walrus" not in text
