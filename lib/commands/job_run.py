"""orch job run, check-handoff handlers, and job proof checks."""

from __future__ import annotations

import argparse
import contextlib
import functools
import os
import signal
import sqlite3
import stat
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import IO, Any

from lib import (
    account_vault,
    codex_rollout,
    codex_sandbox,
    containers,
    exposure,
    job_run,
    job_token,
    oom,
    outbound,
    placed_run,
    skill_preflight,
    steer_control,
    steer_loop,
    suite_slot,
    telemetry,
    usage_probe,
    waiter,
    worktrees,
)
from lib.commands.common import (
    DB_ENV,
    ROOT,
    _Parser,
    _db_path,
    _device_pool,
    _machines_config,
)
from lib.device_pool import (
    CHECKOUT_BACKOFF_SECONDS,
    NOT_FOUND_BACKOFF_SECONDS,
    PREFLIGHT_BACKOFF_SECONDS,
)
from lib.dispatch.helpers import _retry_of
from lib.handoff_check import ExpectedError, body_problems, resolve_expected
from lib.harness_env import CPU_CAP, account_environ, harness_env, never_index, shared_cache_env
from lib.harnesses import claude_steer, codex_steer, resume_steer
from lib.job_state import FAILED_UNSTARTED, record_job_event
from lib.machines_yml import MachinesConfig
from lib.queue import (
    SLOTS_TABLE,
    ClaimProofError,
    Proof,
    QueueError,
    SQLiteJobQueue,
    require_latest_claim,
    require_proof,
)
from lib.remote import NotFoundError, PreflightError, RepoNetworkError, SshTransport, UnreachableError
from lib.role_router import RoutingError, routing_argv_for_detail
from lib.scratch import remove as remove_scratch
from lib.wait import WaitError, open_queue, owned_job, recipient_for, retry_locked

# `orch job run` could not start a remote job (preflight or checkout failed,
# #94) and requeued it: EX_TEMPFAIL, nothing ran, try again.
REQUEUED_EXIT = 75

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


class BriefOverLimit(placed_run.CheckoutError):
    """The brief can never be sent, so requeueing the job cannot help."""


class BriefTooLarge(BriefOverLimit):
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
        raise BriefOverLimit(f"the brief {path} is over {MAX_BRIEF_BYTES} bytes")
    return data


def _job_run(argv: list[str]) -> int:
    """`orch job run`; with --status-file, its exit status is left there (#87 F1.4).

    The waiter starts a remote run in its own session, so the run outlives a
    waiter restart; the status file is how a restarted waiter learns how the
    run ended. It is written (atomically, mode 600) whenever this returns.
    """
    own = argv[: argv.index("--")] if "--" in argv else argv
    status_file: Path | None = None
    for index, arg in enumerate(own):
        if arg == "--status-file" and index + 1 < len(own):
            status_file = Path(own[index + 1])
        elif arg.startswith("--status-file="):
            status_file = Path(arg.partition("=")[2])
    code = 1
    try:
        code = _job_run_command(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        raise
    finally:
        if status_file is not None:
            _write_status(status_file, code)
    return code


def _write_status(path: Path, code: int) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"{code}\n")
        os.replace(temporary, path)
    except OSError as exc:
        print(f"orch job run: cannot write {path}: {exc}", file=sys.stderr)


class SteerOff(steer_control.SteerError):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _off_reason(exc: Exception) -> str:
    if isinstance(exc, SteerOff):
        return exc.reason
    if isinstance(exc, steer_control.SteerError):
        return "no-spool"
    return "unsupported-harness"


def _record_steer(
    placed: placed_run.PlacedRun, job_id: str, state: tuple[bool, str], log: Callable[[str], None]
) -> None:
    try:
        retry_locked(lambda: placed.pool.record_steer(job_id, *state, proof=placed.proof))
    except (QueueError, sqlite3.Error) as exc:
        log(f"steer flag: not recorded ({' '.join(str(exc).split())})")


def _local_resume_steer(
    *,
    session: telemetry.Session | None,
    environment: dict[str, str],
    job_id: str,
    argv: list[str],
    budget: job_run.Budget,
    log: Callable[[str], None],
) -> tuple[steer_loop.SteerLoop | None, str]:
    if session is None:
        return None, "telemetry-off"
    if steer_control.SPOOL_ENV not in environment:
        return None, "no-spool"
    if session.harness not in resume_steer.RESUME_SPECS:
        return None, "unsupported-harness"
    try:
        spool = steer_control.spool_dir(environment)
    except steer_control.SteerError as exc:
        log(f"steer: off ({exc})")
        return None, "no-spool"
    assert spool is not None
    resume = resume_steer.resume_command(session.harness, argv)
    return steer_loop.SteerLoop(spool, job_id, resume, session, budget, log), "ok"


def _job_run_command(argv: list[str]) -> int:
    prog = "orch job run"
    if "--" in argv:
        split = argv.index("--")
        own, command = argv[:split], argv[split + 1 :]
    else:
        own, command = argv, []
    parser = _Parser(prog=prog, add_help=True)
    parser.add_argument("bot")
    parser.add_argument("job_id")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--machines", type=Path)
    parser.add_argument("--interval", type=float)
    parser.add_argument("--worktree", action="store_true")
    parser.add_argument("--work-root", type=Path)
    parser.add_argument("--git-url-template")
    parser.add_argument("--status-file", type=Path)  # read and written by _job_run
    parser.add_argument("--follow-grace", type=float)
    args = parser.parse_args(own)
    if not command:
        print(f"{prog}: pass the command to run after --", file=sys.stderr)
        return 2
    if args.follow_grace is not None and not args.follow_grace > 0:
        print(f"{prog}: --follow-grace must be a number above 0", file=sys.stderr)
        return 2
    try:
        database = _db_path(args.db).absolute()
        queue = open_queue(database)
        owned_job(queue, args.bot, args.job_id)
        repo, head, timeout_seconds, detail = _job_row(queue, args.job_id)
    except WaitError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    try:
        interval = job_run.heartbeat_interval(timeout_seconds, args.interval)
    except ValueError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    owner = recipient_for(args.bot)

    def log(message: str) -> None:
        print(f"{prog}: {message}", file=sys.stderr, flush=True)

    if sys.platform.startswith("linux"):
        oom.lower_to_floor(log)
    if args.interval is not None and interval < args.interval:
        log(f"--interval {args.interval:g} capped to {interval:g} seconds")

    sessions: list[telemetry.Session] = []  # issue #93: the run's telemetry, once it starts

    def beat() -> object:
        result = retry_locked(
            lambda: queue.heartbeat(args.job_id, owner=owner, proof=claim_proof)
        )
        for session in sessions:
            session.flush()  # the summary moves with each heartbeat
        return result

    try:
        # Codex PR #82 r2 F2.2: an autostart claim is checked before the
        # first heartbeat, read only, so a refused run leaves the job claimed
        # (and the poller's claimed-job release requeues it).
        checked_autostart = placed_run.check_autostart(queue, job_id=args.job_id, bot=args.bot)
        # #96: an autostart run proves itself to `orch job done` with a
        # fresh secret token; only its hash goes on the slot (in prepare).
        run_token, token_hash = job_token.mint() if checked_autostart is not None else (None, None)
        refusal = _proof_refusal(queue, args.job_id)
    except placed_run.PlacementError as exc:
        print(f"{prog}: {' '.join(str(exc).split())}", file=sys.stderr)
        return 2
    except (QueueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    if refusal is not None:
        print(f"{prog}: {refusal}", file=sys.stderr)
        return 2
    claim_proof = Proof(job_token.presented(os.environ))
    proof = run_token if checked_autostart is not None else claim_proof.token
    try:
        beat()  # a job that is not running is refused first (exit 1), as before F2-02
    except ClaimProofError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    except (QueueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    try:
        machines = _machines_config(args.machines, required=True)
        assert machines is not None
        placed = placed_run.prepare(
            _device_pool(queue, machines, args.machines),
            machines,
            job_id=args.job_id,
            bot=args.bot,
            owner=owner,
            worktree=args.worktree,
            log=log,
            transport=SshTransport(),
            checked_autostart=checked_autostart,
            token_hash=token_hash,
            proof=claim_proof,
        )
    except (placed_run.PlacementError, WaitError, ValueError) as exc:
        print(f"{prog}: {' '.join(str(exc).split())}", file=sys.stderr)
        return 2
    except (QueueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    try:
        return _run_placed(
            args, command, placed, queue, machines, prog=prog, database=database, repo=repo, head=head,
            timeout_seconds=timeout_seconds, detail=detail, interval=interval, owner=owner, log=log,
            sessions=sessions, beat=beat, claim_proof=claim_proof, proof=proof,
        )
    except BaseException as exc:
        code = _release_failed_launch(placed, exc, log)
        if code is None or not isinstance(exc, Exception):
            raise
        return code


def _release_failed_launch(
    placed: placed_run.PlacedRun, exc: BaseException, log: Callable[[str], None]
) -> int | None:
    """Say what stopped a placed run and, when no worker of it started, free
    its slot. The exit status, or None when the job was left as it was."""
    job_id = placed.placement.job_id
    text = telemetry.Scrubber(os.environ)(exc, 200)
    reason = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    if placed.spawned or placed.requeued:
        log(f"job {job_id}: orch job run stopped: {reason}")
        return None
    return _release_unstarted(
        placed, reason, log,
        detail=f"orch job run on {placed.device.name} failed before its command started ({reason})",
    )


def _release_unstarted(
    placed: placed_run.PlacedRun,
    reason: str,
    log: Callable[[str], None],
    *,
    detail: str | None = None,
    retry: bool = True,
    backoff: Sequence[int] = (),
    unreachable: bool = False,
    repo_network: bool = False,
) -> int | None:
    job_id = placed.placement.job_id
    try:
        result = placed.release_unstarted(
            detail or reason, retry=retry, backoff=backoff, unreachable=unreachable,
            repo_network=repo_network,
        )
    except (QueueError, sqlite3.Error, OSError) as error:
        log(f"job {job_id} not started: {reason}; could not requeue it: {' '.join(str(error).split())}")
        return None
    if result is None:
        log(f"job {job_id} not started: {reason}; it changed meanwhile, not requeued")
        return None
    log(f"job {job_id} not started, slot released; {result[0]}: {result[1]}")
    return 1 if result[0] == FAILED_UNSTARTED else REQUEUED_EXIT


def _run_placed(
    args: argparse.Namespace,
    command: list[str],
    placed: placed_run.PlacedRun,
    queue: SQLiteJobQueue,
    machines: MachinesConfig,
    *,
    prog: str,
    database: Path,
    repo: str,
    head: str | None,
    timeout_seconds: int,
    detail: str | None,
    interval: float,
    owner: str,
    log: Callable[[str], None],
    sessions: list[telemetry.Session],
    beat: Callable[[], object],
    claim_proof: Proof,
    proof: str | None,
) -> int:
    job_env = {
        "ORCH_JOB_ID": args.job_id,
        "ORCH_JOB_BOT": args.bot,
        suite_slot.LIMIT_ENV: str(placed.device.test_suite_max),
    }
    # Never pass on a token this process inherited (another job's run).
    inherited = {name: value for name, value in os.environ.items() if name != job_token.PROOF_ENV}
    inherited.update({**job_env, DB_ENV: str(database), **harness_env(owner)})
    environment = account_environ(inherited, owner, placed.account_home)
    if not placed.remote:
        environment.update(shared_cache_env(environment, log))
    if proof is not None and not placed.remote:
        # Not sent to a remote device: it would be on the ssh command line.
        environment[job_token.PROOF_ENV] = proof
    factory_root = skill_preflight.checkout_root(placed.device, owner, ROOT)
    guard = None if placed.remote else outbound.guard_dir(factory_root) or outbound.guard_dir(str(ROOT))
    if guard is not None:
        environment[outbound.PYTHON_ENV] = sys.executable
        environment["PATH"] = f"{guard}{os.pathsep}{environment.get('PATH', os.defpath)}"
    try:
        command = routing_argv_for_detail(command, harness=owner, detail=detail)
    except RoutingError as exc:
        log(f"role router refused job detail flags: {exc}")
    # #100 r8: the summary's scrubber knows the harness's own environment,
    # the proof included.
    session = telemetry.start_session(
        connect=queue.connect,
        database=database,
        job_id=args.job_id,
        bot=args.bot,
        repo=repo,
        command=command,
        log=log,
        environ=environment,
        worker_env=placed.remote,
        device=placed.device.name,
        account=placed.account,
        own_login=placed.account_home is None,
        guard=lambda connection: require_latest_claim(connection, args.job_id, claim_proof),
        skills_root=None if factory_root is None else f"{factory_root}/skills",
    )
    usage_reads: list = []
    if session is None:
        log("usage probe: skipped (telemetry off)")
    else:
        sessions.append(session)
        command = session.flags.argv
        binary = usage_probe.claude_binary(session.flags)
        agy = usage_probe.gemini_binary(session.flags)
        if agy is not None:
            target = placed.target
            usage_reads = [
                usage_probe.start_gemini(
                    lambda readings: session.add_usage(
                        readings, placed.account, own_login=placed.account_home is None
                    ),
                    session.clock,
                    (lambda: usage_probe.gemini_remote(placed.transport, target, home=placed.account_home))
                    if target is not None
                    else (
                        lambda: usage_probe.gemini_local(
                            agy, account_environ(inherited, session.harness, placed.account_home)
                        )
                    ),
                    log,
                )
            ]
        elif binary is None:
            log(f"usage probe: skipped ({session.flags.reason})")
        else:
            target = placed.target
            usage_reads = usage_probe.start_pass(
                usage_probe.account_probes(
                    machines, placed.device.name, session.harness, (placed.account, placed.account_home), log
                ),
                lambda readings, account, home: session.add_usage(readings, account, own_login=home is None),
                session.clock,
                (lambda home: usage_probe.claude_remote(placed.transport, target, home=home))
                if target is not None
                else (lambda home: usage_probe.claude_local(binary, account_environ(inherited, session.harness, home))),
                log,
            )
    checkout: list[worktrees.JobCheckout] = []
    box_brief = os.environ.get(waiter.BRIEF_ENV) or None
    brief: list[bytes] = []
    if args.follow_grace is not None:
        placed.grace = args.follow_grace
    placed_account_cfg = machines.account(placed.account) if machines is not None else None
    endpoint_extra = (
        account_vault.endpoint_env(owner, placed_account_cfg.endpoint)
        if placed_account_cfg is not None
        and placed_account_cfg.auth_mode == "endpoint"
        and placed_account_cfg.endpoint
        else {}
    )
    secret_binding: tuple[str, str] | None = None
    if (
        placed_account_cfg is not None
        and placed_account_cfg.auth_mode in ("api_key", "endpoint")
        and placed.account_home is not None
        and owner in account_vault.SECRET_ENV_BY_HARNESS
    ):
        secret_binding = (
            account_vault.SECRET_ENV_BY_HARNESS[owner],
            account_vault.remote_secret_path(placed.account_home),
        )
    if endpoint_extra:
        environment.update(endpoint_extra)
    if secret_binding is not None and not placed.remote:
        local_secret = Path(secret_binding[1])
        if local_secret.is_file() and not local_secret.is_symlink():
            try:
                tok = local_secret.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                tok = ""
            if tok:
                if session is not None:
                    session.scrub.learn({secret_binding[0]: tok})  # before the harness can print it
                environment[secret_binding[0]] = tok
    remote_env = {
        **job_env,
        "ORCH_JOB_DEVICE": placed.device.name,
        # #94: with --worktree, the checkout's and the brief's remote paths
        **placed.remote_env(worktree=args.worktree, brief=box_brief is not None),
        **harness_env(owner, placed.account_home),
        **endpoint_extra,
    }

    scratch = telemetry.state_dir(args.job_id, args.bot, database, environment) / "tmp"
    created: list[Path] = []

    def setup() -> Path | None:
        if placed.remote:
            # #128: the brief is the detached harness's stdin on the device.
            brief.append(_read_brief(box_brief) or _stdin_brief())
        else:
            for path in (scratch.parent.parent, scratch.parent, scratch):
                if not path.exists():
                    path.mkdir(mode=0o700, parents=True)
                    created.append(path)
            environment.update(dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(scratch)))
        if args.worktree and placed.remote:
            # #94: the same --worktree, on the placed device: preflight and
            # checkout there before any worker is recorded or started.
            placed.remote_checkout(
                harness=command[0],
                repo=repo,
                head=head,
                detail=detail,
                url_template=worktrees.url_template(args.git_url_template),
                brief=brief[0] if box_brief is not None else None,
            )
        made = None
        if session is not None and placed.target is not None:
            session.summary.remote_checkout_root = placed.target.job_dir
        if args.worktree and not placed.remote:
            never_index(worktrees.work_root(args.work_root))
            made = worktrees.prepare(
                worktrees.work_root(args.work_root),
                args.job_id,
                repo,
                head,
                url_template=worktrees.url_template(args.git_url_template),
                adopt=_retry_of(detail),
                log=log,
            )
            checkout.append(made)
            environment["ORCH_JOB_WORKTREE"] = str(made.path)
            if guard is not None:
                outbound.install_hook(guard, made.path, log)
            if session is not None:
                session.summary.checkout_root = made.path
            log(f"job worktree {made.path}")
        bot_harness = telemetry.HARNESS_BY_BOT.get(args.bot)
        exposure.record(queue.connect, args.job_id, lambda: exposure.gather(
            argv=codex_sandbox.for_device(command).argv if placed.remote else command,
            harness=telemetry.stream_flags(command, bot_harness).harness or bot_harness,
            brief=brief[0] if placed.remote else exposure.brief_file(box_brief),
            host=placed.device.name,
            factory_root=factory_root,
            shell=exposure.remote_shell(placed.transport, placed.target, remote_env)
            if placed.target is not None else exposure.local_shell(environment),
            launch_dir=placed.target.job_dir if placed.target is not None
            else None if made is None else str(made.path),
        ), log)
        placed.before_start()
        return None if made is None else made.path

    def remove_containers() -> None:
        if placed.target is not None:
            if placed.follow_end is None or not placed.follow_end.worker_ended:
                log(f"job {args.job_id}: its worker on {placed.device.name} may still run, "
                    f"so its {containers.LABEL} containers are left to the waiter's sweep")
                return
            runner = containers.remote_runner(placed.transport, placed.target)
        elif placed.live_worker() is not None:
            log(f"job {args.job_id}: its worker still runs, "
                f"so its {containers.LABEL} containers are left to the waiter's sweep")
            return
        else:
            runner = containers.local_runner()
        if (failure := containers.remove(args.job_id, runner, placed.device.name)) is not None:
            log(failure)

    def teardown() -> None:
        remove_containers()
        if (failure := remove_scratch(scratch)) is not None:
            log(failure)
        for path in reversed(created):
            with contextlib.suppress(OSError):
                path.rmdir()
        if checkout:
            try:
                worktrees.finish(checkout[0], log)
            except (worktrees.WorktreeError, OSError) as exc:
                log(f"could not remove job worktree {checkout[0].path}: {exc}")

    harness = command
    if placed.remote:
        # A remote device has no orch.db (the waiter finishes its job on the
        # box), so no box state dir is added; placed.follow runs a codex
        # command by its bare name on the device's login PATH and keeps
        # each --add-dir only where the device has it (Factory, Nov 13).
        device = codex_sandbox.for_device(command)
        if list(device.argv) != list(command) or device.guarded_dirs:
            guarded = " ".join(device.guarded_dirs)
            log(f"codex on {placed.device.name}: runs as {device.argv[0]!r} from its "
                "login PATH" + (f"; --add-dir {guarded} only if it exists there"
                                if guarded else ""))
    else:
        # PR 0.3 security boundary: never grant a sandboxed `codex exec` write
        # access to the orch state dir (orch.db, app-tokens/, locks). Strip
        # ORCH_DB and ORCH_JOB_PROOF from its child environment; the waiter
        # finishes the job outside the sandbox via the ORCH-HANDOFF marker.
        if codex_sandbox.is_sandboxed_exec(command):
            environment.pop("ORCH_DB", None)
            environment.pop(job_token.PROOF_ENV, None)
            log(f"sandboxed codex exec: kept {database.parent} outside sandbox; "
                "waiter finishes job via ORCH-HANDOFF")
    code: int | None = None  # #91: how the command ended, for ended() and finish()
    budget = job_run.Budget(timeout_seconds)  # #199: the brief prints it
    try:
        if placed.remote:
            remote_output = session.consume if session is not None else None
            remote_steer = placed.steer_state(harness, telemetry=session is not None)
            if session is not None and remote_steer[0]:
                remote_output = functools.partial(
                    session.consume, on_steer_budget=lambda op: budget.pause() if op == "pause" else budget.resume()
                )
            _record_steer(placed, args.job_id, remote_steer, log)
            code = job_run.follow(
                lambda control: placed.follow(
                    harness,
                    remote_env,
                    brief[0],
                    control,
                    report_env=session is not None,
                    output=remote_output,
                    budget=budget,
                    secret_env=secret_binding,
                    steer=session is not None,
                    guard=None if factory_root is None else f"{factory_root}/{outbound.GUARD_DIR}",
                ),
                beat=beat,
                interval=interval,
                log=log,
                setup=setup,
                teardown=teardown,
                budget=budget,
            )
        else:
            output = session.consume if session is not None else None
            feed = duplex = None
            run_argv = command
            steered: list[codex_steer.CodexSteer] = []
            resume_loop = None
            steer_state = (True, "ok")
            if claude_steer.requested(owner, environment):
                try:
                    if session is None:
                        raise SteerOff("telemetry-off", "telemetry off")
                    if not claude_steer.streams_results(command):
                        raise SteerOff("claude-no-stream", "Claude print mode needs stream-json output")
                    spool = steer_control.spool_dir(environment)
                    assert spool is not None
                    data = _read_brief(box_brief)
                except (steer_control.SteerError, placed_run.CheckoutError) as exc:
                    log(f"steer: off ({exc})")
                    steer_state = (False, _off_reason(exc))
                else:
                    def stdin_text() -> str:
                        return _stdin_brief(allow_pipe=True).decode("utf-8", errors="replace")

                    steer = claude_steer.ClaudeSteer(
                        brief=stdin_text if data is None else data.decode("utf-8", errors="replace"),
                        spool=spool, job_id=args.job_id, record_steer=session.record_steer,
                        log=log, budget=budget, session=session,
                    )
                    command = run_argv = claude_steer.steer_argv(command)
                    output, feed = steer.consume, steer.feed
            elif codex_steer.requested(owner, environment):
                try:
                    if session is None:
                        raise SteerOff("telemetry-off", "telemetry off")
                    spool = steer_control.spool_dir(environment)
                    assert spool is not None
                    plan = codex_steer.launch(command, Path.cwd())
                    if isinstance(plan, codex_steer.Refusal):
                        raise SteerOff("codex-refusal", f"{plan.option} {plan.reason}")
                    data = _read_brief(box_brief)
                    if data is None and plan.prompt is None:
                        data = _stdin_brief(allow_pipe=True)
                except BriefTooLarge as exc:
                    log(f"steer: off ({exc})")
                    feed = _replay_stdin(exc.head)
                    steer_state = (False, "unsupported-harness")
                except (steer_control.SteerError, placed_run.CheckoutError) as exc:
                    log(f"steer: off ({exc})")
                    steer_state = (False, _off_reason(exc))
                else:
                    brief_text = (data or b"").decode("utf-8", errors="replace")

                    def codex_duplex(stdin: IO[bytes], stdout: IO[bytes]) -> None:
                        steer = codex_steer.launch(command, checkout[0].path if checkout else Path.cwd())
                        assert isinstance(steer, codex_steer.AppServerLaunch)
                        steered.append(codex_steer.CodexSteer(
                            steer, brief_text, session, spool=spool, job_id=args.job_id, log=log, budget=budget,
                        ))
                        steered[-1].run(stdin, stdout)

                    run_argv, output, duplex = plan.argv, None, codex_duplex
            else:
                resume_loop, resume_reason = _local_resume_steer(
                    session=session, environment=environment, job_id=args.job_id,
                    argv=command, budget=budget, log=log,
                )
                steer_state = (resume_loop is not None, resume_reason)
            _record_steer(placed, args.job_id, steer_state, log)
            code = job_run.run(
                run_argv,
                beat=beat,
                interval=interval,
                log=log,
                env=environment,
                setup=setup,
                teardown=teardown,
                started=placed.started,
                open_gate=placed.open_gate,
                output=output,
                feed=feed,
                duplex=duplex,
                execed=placed.execed,
                budget=budget,
                cpu_cap=CPU_CAP,
                steer=resume_loop,
            )
            failure = next((steer.failure for steer in steered if steer.failure), None)
            if code == 0 and failure is not None:
                log(f"codex app-server exited 0 but the job failed: {failure}")
                code = 1
        return code
    except placed_run.CheckoutError as exc:
        reason = " ".join(str(exc).split())
        if not isinstance(exc, PreflightError):
            reason = telemetry.Scrubber(os.environ)(reason, 400)  # git's own words may name a login
            retry = not isinstance(exc, BriefOverLimit)
            backoff = (
                NOT_FOUND_BACKOFF_SECONDS if isinstance(exc, NotFoundError) else CHECKOUT_BACKOFF_SECONDS
            )
            released = _release_unstarted(
                placed, reason, log, retry=retry, backoff=backoff if retry else (),
                unreachable=isinstance(exc, UnreachableError),
                repo_network=isinstance(exc, RepoNetworkError),
            )
            return 1 if released is None else released
        try:
            requeued = placed.requeue(reason, backoff_seconds=PREFLIGHT_BACKOFF_SECONDS)
        except (QueueError, sqlite3.Error, OSError) as error:
            log(f"job {args.job_id} not started: {reason}; could not requeue it: "
                f"{' '.join(str(error).split())}")
            return 1
        if not requeued:
            log(f"job {args.job_id} not started: {reason}; it changed meanwhile, not requeued")
            return 1
        log(
            f"job {args.job_id} not started: {reason}; slot released and job requeued "
            f"(no round or attempt charged); {placed.device.name}/{placed.owner} backed off "
            f"{PREFLIGHT_BACKOFF_SECONDS}s"
        )
        return REQUEUED_EXIT
    except worktrees.WorktreeError as exc:
        log(str(exc))
        return 1
    except (QueueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        released = None if placed.spawned else _release_failed_launch(placed, exc, log)
        return 1 if released is None else released
    except Exception as exc:
        released = None if placed.spawned else _release_failed_launch(placed, exc, log)
        if released is None:
            raise
        return released
    finally:
        if budget.expired:
            _record_wall_clock(queue, args.job_id, budget, placed.device.name, log, claim_proof)
            if session is not None:
                session.wall_clock(budget.elapsed())
        usage_probe.join_pass(usage_reads)
        if session is not None:
            if placed.target is not None:
                session.add_rollout(usage_probe.remote_codex(
                    placed.transport, placed.target, session.harness, session.summary.thread_id,
                    home=placed.account_home,
                ))
            usage_probe.read_idle_codex(
                machines, placed.device.name, session.harness, (placed.account, placed.account_home),
                lambda found, account, home: session.add_rollout(found, account, own_login=home is None),
                (lambda home: usage_probe.codex_remote(placed.transport, placed.target, None, home=home))
                if placed.target is not None
                else (lambda home: codex_rollout.newest(home or codex_rollout.default_home(dict(inherited)))),
                log,
            )
            session.finish(code)
        placed.ended(code)  # #91: the exit reason, while the job still runs
        # A remote run's job is finished by its waiter on the box, from the
        # run's exit status and final ORCH-HANDOFF line (lib/waiter.py), so
        # only a box run is failed here.
        # #199: a box run stopped past its budget is failed too, but only
        # once no worker of it runs (run reaped its own), so T6 never
        # retries it beside a live one.
        sandboxed_marker = (
            placed.autostart and not placed.remote and codex_sandbox.is_sandboxed_exec(command)
        )
        settle = (
            (lambda: _settle_box(queue, args.job_id, owner, log, placed.live_worker, claim_proof))
            if (placed.autostart or budget.expired)
            and not placed.remote
            and (not sandboxed_marker or budget.expired)
            else None
        )
        try:
            # #91: requeues a harness that never started; otherwise settles
            # the job while its slot is held (#99 round 2).
            placed.finish(code, settle)
        except (QueueError, sqlite3.Error, OSError) as exc:
            log(f"could not release the device slot: {' '.join(str(exc).split())}")
            if settle is not None:
                settle()  # a settled or requeued job is no longer running: left alone
