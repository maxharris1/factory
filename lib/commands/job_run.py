"""orch job run, check-handoff handlers, and job proof checks."""

from __future__ import annotations

import os
import signal
import sqlite3
import stat
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

from lib import job_run, job_token, placed_run
from lib.commands.common import DB_ENV, _Parser
from lib.handoff_check import ExpectedError, body_problems, resolve_expected
from lib.job_state import record_job_event
from lib.queue import SLOTS_TABLE, Proof, QueueError, SQLiteJobQueue, require_proof
from lib.wait import WaitError, retry_locked

MAX_BRIEF_BYTES = 1024 * 1024
BRIEF_ENV = "ORCH_JOB_BRIEF"
JOB_ID_ENV = "ORCH_JOB_ID"


def check_handoff_command(argv: list[str], *, clock: Callable[[], float] = time.time) -> int:
    parser = _Parser(prog="orch check-handoff")
    parser.add_argument("--job-id", default=None)
    parser.add_argument("--file", required=True)
    parser.add_argument("--db", default=None)
    parser.add_argument("--brief", default=None)
    try:
        args = parser.parse_args(argv)
    except ValueError:
        return 2

    raw_job_id = args.job_id if args.job_id is not None else os.environ.get(JOB_ID_ENV, "")
    job_id = raw_job_id.strip()
    if not job_id:
        return _check_handoff_error(
            f"pass --job-id or set {JOB_ID_ENV}" if args.job_id is None else "--job-id must not be empty"
        )
    for flag, value in (("--file", args.file), ("--db", args.db), ("--brief", args.brief)):
        if value is not None and not value.strip():
            return _check_handoff_error(f"{flag} must not be empty")

    if args.db is None and args.brief is None:
        db, brief = _env_path(DB_ENV), _env_path(BRIEF_ENV)
    else:
        db = Path(args.db) if args.db is not None else None
        brief = Path(args.brief) if args.brief is not None else None

    try:
        expected = resolve_expected(job_id, db=db, brief=brief)
    except ExpectedError as exc:
        return _check_handoff_error(str(exc))

    try:
        body = _read_handoff_body(args.file)
    except (OSError, UnicodeError, ValueError) as exc:
        return _check_handoff_error(str(exc) or type(exc).__name__)

    found = body_problems(expected, body, posted_at=clock())
    if not found:
        print("ok")
        return 0
    for problem in found:
        print(problem, file=sys.stderr)
    return 1


def _read_handoff_body(file_arg: str) -> str:
    if file_arg != "-":
        return Path(file_arg).read_bytes().decode("utf-8")
    stream = sys.stdin
    if stream is None:
        raise OSError("stdin is not available")
    raw_buffer = getattr(stream, "buffer", None)
    if raw_buffer is not None:
        return raw_buffer.read().decode("utf-8")
    body = stream.read()
    if isinstance(body, (bytes, bytearray)):
        return body.decode("utf-8")
    body.encode("utf-8")
    return body


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name)
    return Path(value) if value and value.strip() else None


def _check_handoff_error(message: str) -> int:
    detail = " ".join(message.split()) or "unknown error"
    print(f"orch check-handoff: {detail}", file=sys.stderr)
    return 2


def _proof_refusal(queue: SQLiteJobQueue, job_id: str) -> str | None:
    """Why this process may not write to a running job, or None when it may (#127).

    A running job takes heartbeat, done and job run only from a process
    whose ORCH_JOB_PROOF (lib/job_token.py) matches the claim's token
    (jobs.claim_token_hash) or its autostart run's token (the slot's
    run_token_hash, #96). Only hashes are compared. There is no
    process-tree check: a sandbox in its own PID namespace (Codex) cannot
    see the run, but it inherits the token.
    """
    with queue.connect() as connection:
        row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        slot = (
            connection.execute(
                f"SELECT * FROM {SLOTS_TABLE} WHERE job_id = ?", (job_id,)
            ).fetchone()
            if _has_slots(connection)
            else None
        )
    if row is None:
        raise QueueError(f"unknown job {job_id!r}")
    if row["state"] != "running":
        return None
    # Codex PR #82 r2 F2.4: this path never opens a DevicePool or an
    # initializing queue, so a column may predate this code; it reads as NULL.
    claim_hash = _slot_value(row, "claim_token_hash")
    run_hash = _slot_value(slot, "run_token_hash")
    token = job_token.presented(os.environ)
    if job_token.matches(token, claim_hash) or job_token.matches(token, run_hash):
        return None
    autostart = _slot_value(slot, "autostart_pid")
    if autostart is not None:
        if run_hash is None:
            why = (
                "its claim has no run token (claimed before run tokens, #96, or its "
                "orch job run has not started), so no ORCH_JOB_PROOF can finish it"
            )
        elif token is None:
            why = "this process has no ORCH_JOB_PROOF from that run"
        else:
            why = "the ORCH_JOB_PROOF this process holds is not that run's"
        return (
            f"job {job_id} was claimed by its autostart waiter (pid {autostart}), "
            "whose harness run finishes it; only that run may call orch job done, so a "
            f"bot turn must not run or post for it; {why}. Nothing changed"
        )
    if claim_hash is None and run_hash is None:
        why = (
            "its claim has no token (claimed before claim tokens, #127), "
            "so no ORCH_JOB_PROOF can prove it; T6 ends it"
        )
    elif token is None:
        why = "this process has no ORCH_JOB_PROOF"
    else:
        why = "the ORCH_JOB_PROOF this process holds is not this claim's"
    return (
        f"job {job_id} is running under a claim this process cannot prove; run it "
        f"with ORCH_JOB_PROOF set to the proof orch wait printed; {why}. Nothing changed"
    )


def _slot_value(slot: sqlite3.Row | None, name: str) -> Any:
    """A slot column, or None when there is no slot or the column predates it."""
    if slot is None or name not in slot.keys():
        return None
    return slot[name]


def _has_slots(connection: sqlite3.Connection) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (SLOTS_TABLE,)
        ).fetchone()
        is not None
    )


def _settle_box(
    queue: SQLiteJobQueue,
    job_id: str,
    owner: str,
    log: Callable[[str], None],
    live: Callable[[], int | None],
    proof: Proof,
) -> None:
    """Fail an ended box run's job for T6, unless `live` names a worker that still runs.

    #199: then the poller's dead-job check fails it once the worker is gone,
    so no retry starts beside it.
    """
    pid = live()
    if pid is not None:
        log(f"worker pid {pid} still runs; job {job_id} not failed while it runs")
        return
    _fail_unfinished(queue, job_id, owner, log, proof)


def _fail_unfinished(
    queue: SQLiteJobQueue,
    job_id: str,
    owner: str,
    log: Callable[[str], None],
    proof: Proof,
) -> None:
    """An autostart run whose command ended without `orch job done` goes to T6 now (#80)."""
    try:
        with queue.connect() as connection:
            row = connection.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None or row["state"] != "running":
            return
        retry_locked(
            lambda: queue.finish(job_id, owner=owner, handoff_comment_id=None, proof=proof)
        )
    except QueueError:
        return
    except (sqlite3.Error, OSError) as exc:
        log(f"could not fail job {job_id}: {' '.join(str(exc).split())}")
        return
    log(f"the command ended without orch job done; failed job {job_id} for T6")


def _record_wall_clock(
    queue: SQLiteJobQueue,
    job_id: str,
    budget: job_run.Budget,
    device: str,
    log: Callable[[str], None],
    proof: Proof,
) -> None:
    """#199: the `wall-clock` job event, while the job still runs. Never raises."""
    name = signal.Signals(budget.signum).name if budget.signum is not None else "a stop"
    hours = budget.elapsed() / 3600
    detail = (
        f"its command on {device} ran past its {budget.describe()}; stopped with {name} "
        f"after {budget.elapsed() / 60:.1f} minutes ({hours:.2f} slot-hours lost)"
    )

    def write() -> None:
        with queue.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_proof(connection, job_id, proof)
            row = connection.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is not None and row["state"] == "running":
                record_job_event(connection, job_id, job_run.WALL_CLOCK, detail, queue.now())
            connection.commit()

    try:
        retry_locked(write)
    except (QueueError, sqlite3.Error, OSError) as exc:
        log(f"could not record job {job_id}'s wall-clock stop: {' '.join(str(exc).split())}")
        return
    log(f"job {job_id}: {detail}")


def _job_row(queue: SQLiteJobQueue, job_id: str) -> tuple[str, str | None, int, str | None]:
    try:
        with queue.connect() as connection:
            row = connection.execute(
                "SELECT repo, head, timeout_seconds, detail FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
    except (QueueError, sqlite3.Error, OSError) as exc:
        raise WaitError(f"cannot read job {job_id}: {' '.join(str(exc).split())}") from exc
    if row is None:
        raise WaitError(f"unknown job {job_id!r}")
    return str(row["repo"]), row["head"], int(row["timeout_seconds"]), row["detail"]


class BriefTooLarge(placed_run.CheckoutError):
    def __init__(self, message: str, head: bytes) -> None:
        super().__init__(message)
        self.head = head


def _stdin_brief(*, allow_pipe: bool = False) -> bytes:
    try:
        mode = os.fstat(0).st_mode
        if not (stat.S_ISREG(mode) or (allow_pipe and stat.S_ISFIFO(mode))):
            return b""
        chunks: list[bytes] = []
        size = 0
        while size <= MAX_BRIEF_BYTES and (chunk := os.read(0, MAX_BRIEF_BYTES + 1 - size)):
            chunks.append(chunk)
            size += len(chunk)
    except (OSError, ValueError, AttributeError):
        return b""
    data = b"".join(chunks)
    if len(data) > MAX_BRIEF_BYTES:
        raise BriefTooLarge(f"the brief on stdin is over {MAX_BRIEF_BYTES} bytes", data)
    return data


def _replay_stdin(head: bytes) -> Callable[[IO[bytes]], None]:
    def feed(stdin: IO[bytes]) -> None:
        stdin.write(head)
        while chunk := os.read(0, 65536):
            stdin.write(chunk)

    return feed


def _read_brief(path: str | None) -> bytes | None:
    """The box's brief (ORCH_JOB_BRIEF), to copy beside a remote checkout (#94)."""
    if path is None:
        return None
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_BRIEF_BYTES + 1)
    except OSError as exc:
        raise placed_run.CheckoutError(
            f"cannot read the brief {path}: {' '.join(str(exc).split()) or type(exc).__name__}"
        ) from exc
    if len(data) > MAX_BRIEF_BYTES:
        raise placed_run.CheckoutError(f"the brief {path} is over {MAX_BRIEF_BYTES} bytes")
    return data
