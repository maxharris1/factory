"""orch job, retry, trace and harness-report handlers."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from lib import (
    config_home,
    harness_report,
    job_token,
    trace,
    waiter,
)
from lib.dispatch.constants import HARNESS_WORK
from lib.dispatch.helpers import _is_report_evidence_job
from lib.github_actions import GitHubAdapterError, _status as gh_status
from lib.handoff import format_header
from lib.device_monitor import retry_stranded
from lib.intake_live import GitHubIntakeClient
from lib.orch_yml import (
    OrchConfig,
    approvals,
    load_orch_yml,
)
from lib.handoff_check import (
    Expected,
    Read,
    ReadError,
    expected_for,
    gh_reader,
    problems as handoff_problems,
    ready_at,
    turned_down,
)
from lib.pre_ready import HeadCheck, Unmet, committed_checkout, first_unmet
from lib.pre_ready_ci import left_to_run
from lib.queue import (
    MAX_INVALID_HANDOFFS,
    SUBMITTED_INVALID,
    ClaimProofError,
    Proof,
    QueueError,
    SQLiteJobQueue,
    job_from_row,
)
from lib.wait import (
    WaitError,
    open_queue,
    owned_job,
    recipient_for,
    retry_locked,
)
from lib.write_gate import recorded_refusal
from lib.commands import common
from lib.commands.common import (
    DB_ENV,
    ROOT,
    _Parser,
    _db_path,
    _machines_config,
)
from lib.commands.job_run import (
    _job_run,
    _proof_refusal,
)


def _job(argv: list[str]) -> int:
    if argv[:1] == ["run"]:
        return _job_run(argv[1:])
    if argv[:1] == ["cancel"]:
        return _job_cancel(argv[1:])
    parser = _Parser(prog="orch job", add_help=True)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    heartbeat = commands.add_parser("heartbeat")
    done = commands.add_parser("done")
    for sub in (heartbeat, done):
        sub.add_argument("bot")
        sub.add_argument("job_id")
        sub.add_argument("--db", type=Path)
    done.add_argument("--orch", type=Path)
    outcome = done.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--handoff", dest="handoff")
    outcome.add_argument("--failed", action="store_true")
    args = parser.parse_args(argv)
    prog = f"orch job {args.command}"
    try:
        queue = open_queue(_db_path(args.db))
        owned_job(queue, args.bot, args.job_id)
    except WaitError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    try:
        refusal = _proof_refusal(queue, args.job_id)
    except (QueueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    if refusal is not None:
        print(f"{prog}: {refusal}", file=sys.stderr)
        return 2
    proof = Proof(job_token.presented(os.environ))
    if args.command == "done" and args.handoff != "":
        try:
            settled = _done_settled(queue, args.job_id, args.handoff)
        except (QueueError, sqlite3.Error, OSError) as exc:
            print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
            return 1
        if settled is not None:
            code, message = settled
            print(f"{prog}: {message}" if code else message, file=sys.stderr if code else sys.stdout)
            return code
        refused = _check_handoff(queue, args, prog, proof)
        if refused is not None:
            return refused
    try:
        if args.command == "heartbeat":
            retry_locked(
                lambda: queue.heartbeat(
                    args.job_id, owner=recipient_for(args.bot), proof=proof
                )
            )
            print(f"heartbeat {args.job_id}")
            return 0
        if args.handoff == "":
            print(f"{prog}: --handoff must not be empty", file=sys.stderr)
            return 2
        job = retry_locked(
            lambda: queue.finish(
                args.job_id,
                owner=recipient_for(args.bot),
                handoff_comment_id=args.handoff,
                proof=proof,
            )
        )
        if args.handoff is not None:
            queue.clear_invalid_handoff(job.id)
    except ClaimProofError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    except (QueueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    print(f"{job.state} {job.id}")
    return 0


def _check_handoff(
    queue: SQLiteJobQueue, args: argparse.Namespace, prog: str, proof: Proof
) -> int | None:
    """#191: the handoff comment must fit the job before it is done.

    None when it does. A read that fails (GitHub, orch.yml) exits 1 and
    records nothing; a handoff that does not fit is submitted-invalid,
    exits 1, and the MAX_INVALID_HANDOFFS-th fails the job for T6. An
    head check that could not run is recorded and the job is done (#1464)."""
    if args.handoff is None:
        return None
    try:
        with queue.connect() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (args.job_id,)).fetchone()
            if row is None or row["state"] != "running":
                return None
            job = job_from_row(row, connection)
            rejected = turned_down(connection, job, args.handoff)
        config_path = config_home.orch_yml(args.orch, root=ROOT)
        config, findings = load_orch_yml(config_path, allow_placeholders=True)
        errors = [item.message for item in findings if item.severity == "error"]
        if config is None or errors:
            raise ValueError(f"{config_path}: {errors[0] if errors else 'invalid configuration'}")
        expected = expected_for(job, args.bot)
        read = gh_reader()
        found = handoff_problems(expected, args.handoff, read, config.trusted_logins)
        if rejected is not None:
            found.append(rejected)
        event, checked = SUBMITTED_INVALID, None
        if not found:
            failed = _head_check_failure(queue, args, proof, config, expected, read)
            if failed is None:
                return None
            checked = failed.result
            if checked.outcome == "unavailable":
                for missed, why in failed.unavailable:
                    retry_locked(
                        lambda missed=missed, why=why: queue.record_head_check(
                            args.job_id, event=missed, comment_id=args.handoff,
                            head=checked.head, reason=why, proof=proof,
                        )
                    )
                print(
                    f"{prog}: {failed.name} unavailable {args.handoff}: {checked.reason}; "
                    "the ticket waits for a device that can run it",
                    file=sys.stderr,
                )
                if checked.tail:
                    print(checked.tail, file=sys.stderr)
                return None
            found, event = [f"{failed.name} failed: {checked.reason}"], failed.failed_event
        count, job = retry_locked(
            lambda: queue.record_invalid_handoff(
                args.job_id,
                owner=recipient_for(args.bot),
                comment_id=args.handoff,
                detail="; ".join(found),
                proof=proof,
                event=event,
            )
        )
    except ClaimProofError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    except (ReadError, ValueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    print(f"{prog}: submitted-invalid {args.handoff}: {'; '.join(found)}", file=sys.stderr)
    if checked is not None and checked.tail:
        print(checked.tail, file=sys.stderr)
    if job.state == "failed":
        print(
            f"{prog}: {count} invalid handoffs; job {job.id} is failed for T6",
            file=sys.stderr,
        )
    else:
        print(
            f"{prog}: invalid handoff {count} of {MAX_INVALID_HANDOFFS}; the job is still "
            "running: post a handoff that fits it and run orch job done again",
            file=sys.stderr,
        )
    return 1


def _head_check_failure(
    queue: SQLiteJobQueue,
    args: argparse.Namespace,
    proof: Proof,
    config: OrchConfig,
    expected: Expected,
    read: Read,
) -> Unmet | None:
    """#503, #1463: a fitting ready runs the base factory.md's head checks in
    a throwaway checkout of the ready's head made from the job's worktree,
    recording each pass. A check required CI already proved there is recorded
    without a run. None when every check passed or there is nothing to run."""
    ready = ready_at(expected, args.handoff, read)
    if ready is None:
        return None

    def passed(check: HeadCheck, reason: str | None = None) -> None:
        retry_locked(
            lambda: queue.record_head_check(
                args.job_id, event=check.passed_event, comment_id=args.handoff,
                head=ready.head, reason=reason, command=check.spec.command, proof=proof,
            )
        )

    made = os.environ.get("ORCH_JOB_WORKTREE")
    return first_unmet(
        waiter.GhContextSource(config),
        expected.repo,
        ready.base,
        ready.head,
        lambda: committed_checkout(Path(made or os.getcwd()), ready.head, factory_made=bool(made)),
        approvals(config),
        passed,
        lambda checks: left_to_run(
            checks, expected.repo, ready, read, passed,
            lambda line: print(f"orch job done: {line}", file=sys.stderr),
        ),
    )


def _job_cancel(argv: list[str]) -> int:
    """`orch job cancel`: an operator's cancel of a queued job (#66).

    Not bot-owned, so it does not go through owned_job.
    """
    parser = _Parser(prog="orch job cancel", add_help=True)
    parser.add_argument("job_id")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--reason", default="operator")
    args = parser.parse_args(argv)
    prog = "orch job cancel"
    try:
        queue = open_queue(_db_path(args.db))
    except WaitError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 2
    try:
        with queue.connect() as connection:
            row = connection.execute(
                "SELECT state FROM jobs WHERE id = ?", (args.job_id,)
            ).fetchone()
        if row is None:
            print(f"{prog}: unknown job {args.job_id}", file=sys.stderr)
            return 2
        if row["state"] == "running":
            print(f"{prog}: job is running; stop its worker first", file=sys.stderr)
            return 1
        job = retry_locked(lambda: queue.cancel(args.job_id, args.reason))
    except (QueueError, sqlite3.Error, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split()) or type(exc).__name__}", file=sys.stderr)
        return 1
    request = job.request
    print(
        f"cancelled {job.id} ({request.repo}#{request.ticket_id} "
        f"{request.action} -> {request.recipient})"
    )
    return 0


RETRY_HEADER = {"kind": "retry", "from": "grok-bot", "role": "orchestrator"}
_REPO = r"(?P<repo>[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+)"
_TICKET_REF = re.compile(_REPO + r"#(?P<ticket>\S+)")
_TICKET_URL = re.compile(
    r"https://github\.com/" + _REPO + r"/(?:pull|issues)/(?P<ticket>[0-9]+)(?:[/?#]\S*)?"
)


def _retry(argv: list[str]) -> int:
    prog = "orch retry"
    parser = _Parser(prog=prog, add_help=True)
    parser.add_argument("ticket")
    parser.add_argument("--reason", required=True)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--machines", type=Path, default=config_home.machines_yml(root=ROOT))
    args = parser.parse_args(argv)
    reason = args.reason.strip()
    if not reason:
        print(f"{prog}: --reason must say why (Max's words)", file=sys.stderr)
        return 2
    match = _TICKET_REF.fullmatch(args.ticket) or _TICKET_URL.fullmatch(args.ticket)
    if match is None or not match["ticket"].isdigit():
        linear = "linear.app/" in args.ticket or match is not None
        print(
            f"{prog}: {args.ticket!r} is not owner/repo#<n> or a GitHub PR or issue URL"
            + ("; Linear tickets are out of scope, Grok posts kind=retry there" if linear else ""),
            file=sys.stderr,
        )
        return 2
    repo, number = match["repo"], int(match["ticket"])
    if not args.force:
        refusal = _retry_refusal(
            args.db or os.environ.get(DB_ENV), repo, number, prog, args.machines
        )
        if refusal is not None:
            print(f"{prog}: {repo}#{number} {refusal}", file=sys.stderr)
            return 1
    foreign = _foreign_ticket(args.db or os.environ.get(DB_ENV), repo, number)
    if foreign is not None:
        print(f"{prog}: {repo}#{number} is not this Factory's: {foreign}", file=sys.stderr)
        return 1
    body = f"{format_header(RETRY_HEADER)}\n\nRetry requested: {reason}\n"
    try:
        comment_id = GitHubIntakeClient().post_comment(repo, number, body)
    except GitHubAdapterError as exc:
        print(f"{prog}: {exc.safe_detail}", file=sys.stderr)
        if gh_status(exc) in (401, 403):
            print(
                f"{prog}: the gh login must be a trusted_logins login for grok-bot "
                "in orch.yml",
                file=sys.stderr,
            )
        return 1
    print(f"posted kind=retry comment {comment_id} on {repo}#{number}")
    return 0


def _trace(argv: list[str]) -> int:
    prog = "orch trace"
    parser = _Parser(prog=prog, add_help=True)
    parser.add_argument("ticket")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    match = _TICKET_REF.fullmatch(args.ticket) or _TICKET_URL.fullmatch(args.ticket)
    if match is None:
        print(
            f"{prog}: {args.ticket!r} is not owner/repo#<n> or a GitHub PR or issue URL",
            file=sys.stderr,
        )
        return 2
    database = args.db or os.environ.get(DB_ENV)
    if not database:
        print(f"{prog}: no dispatcher database (pass --db or set {DB_ENV})", file=sys.stderr)
        return 1
    ticket = f"{match['repo']}#{match['ticket']}"
    try:
        rows = trace.attempts(Path(database), match["repo"], match["ticket"])
    except (sqlite3.Error, OSError) as exc:
        why = " ".join(str(exc).split()) or type(exc).__name__
        print(f"{prog}: {database}: {why}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps([asdict(row) for row in rows], indent=2))
        return 0
    if not rows:
        print(f"no job attempts recorded for {ticket}")
        return 0
    for row in rows:
        fields = (
            row.job_id,
            f"{row.action}->{row.recipient}",
            f"attempt {row.attempt}",
            row.state,
            row.host,
            row.exit,
            row.comment_url or row.comment_id,
            row.result,
            row.reason,
            "; ".join(row.earlier_exits),
        )
        print("\t".join(field or "-" for field in fields))
    return 0


_UTC_SECOND = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def _harness_report(argv: list[str]) -> int:
    parser = _Parser(prog="orch harness-report", add_help=True)
    parser.add_argument("--db", type=Path, default=os.environ.get(DB_ENV) or None)
    parser.add_argument("--since")
    parser.add_argument("--repo")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    since = None
    if args.since is not None:
        try:
            if not _UTC_SECOND.fullmatch(args.since):
                raise ValueError(args.since)
            since = (
                datetime.strptime(args.since, "%Y-%m-%dT%H:%M:%SZ")
                .replace(tzinfo=timezone.utc)
                .timestamp()
            )
        except ValueError:
            parser.error(f"--since {args.since!r} is not YYYY-MM-DDTHH:MM:SSZ")
    if args.db is None:
        parser.error(f"no dispatcher database (pass --db or set {DB_ENV})")
    database: Path = args.db
    if not database.is_file():
        parser.error(f"{database}: no such database")
    try:
        rows = harness_report.rows(database, since=since, repo=args.repo)
    except (sqlite3.Error, OSError) as exc:
        why = " ".join(str(exc).split()) or type(exc).__name__
        print(f"orch harness-report: {database}: {why}", file=sys.stderr)
        return 1
    if args.json:
        payload = [harness_report.as_json(row) for row in rows]
        print(json.dumps(payload, indent=2))
    else:
        print(harness_report.render(rows))
    return 0


def _foreign_ticket(db: Path | str | None, repo: str, number: int) -> str | None:
    if not db or not Path(db).is_file():
        try:
            shared = {item.repo.lower() for item in common._runtime_config(None).projects if item.shared_repo}
        except (ValueError, OSError) as exc:
            return f"no dispatcher database (pass --db or set {DB_ENV}), and {exc}"
        return f"no dispatcher database says so (pass --db or set {DB_ENV})" if repo.lower() in shared else None
    try:
        with closing(sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as connection:
            return recorded_refusal(connection, repo, str(number))
    except sqlite3.Error as exc:
        return f"cannot read {db}: {' '.join(str(exc).split())}"


def _retry_refusal(
    db: Path | str | None, repo: str, number: int, prog: str, machines: Path
) -> str | None:
    path = Path(db) if db else None
    if path is None or not path.is_file():
        print(
            f"{prog}: warning: no dispatcher database (pass --db or set {DB_ENV}); "
            "posting without the stuck check",
            file=sys.stderr,
        )
        return None
    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            tables = {
                str(row[0])
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            state = (
                connection.execute(
                    "SELECT stuck, COALESCE(workflow_state, 'intake') FROM ticket_state "
                    "WHERE repo = ? AND ticket_id = ?",
                    (repo.lower(), str(number)),
                ).fetchone()
                if "ticket_state" in tables
                else None
            )
            has_detail = (
                "jobs" in tables
                and any(
                    str(column[1]) == "detail"
                    for column in connection.execute("PRAGMA table_info(jobs)")
                )
            )
            job = None
            if "jobs" in tables:
                detail_col = ", detail" if has_detail else ""
                for candidate in connection.execute(
                    f"SELECT id, action, recipient, state{detail_col} FROM jobs "
                    "WHERE lower(repo) = ? AND ticket_id = ? "
                    f"AND state IN ('queued', 'running') AND {HARNESS_WORK} "
                    "ORDER BY created_at",
                    (repo.lower(), str(number)),
                ):
                    detail = candidate[4] if has_detail else None
                    if not _is_report_evidence_job(str(candidate[1]), detail):
                        job = candidate[:4]
                        break
            lost_plan = None
            if {"jobs", "job_events"} <= tables:
                detail_col = ", detail" if has_detail else ""
                newest_job_id = None
                for candidate in connection.execute(
                    f"SELECT id, action{detail_col} FROM jobs "
                    f"WHERE lower(repo) = ? AND ticket_id = ? AND {HARNESS_WORK} "
                    "AND action IN ('plan', 'build', 'review', 'fix', 'update-from-main') "
                    "ORDER BY created_at DESC, rowid DESC",
                    (repo.lower(), str(number)),
                ):
                    detail = candidate[2] if has_detail else None
                    if not _is_report_evidence_job(str(candidate[1]), detail):
                        newest_job_id = candidate[0]
                        break
                if newest_job_id is not None:
                    lost_plan = connection.execute(
                        "SELECT 1 FROM jobs JOIN job_events ON job_events.job_id = jobs.id "
                        "WHERE jobs.id = ? "
                        "AND jobs.action = 'plan' AND jobs.state = 'done' "
                        "AND job_events.event = 'handoff-unverified' "
                        "AND job_events.detail LIKE '%is not on the ticket' LIMIT 1",
                        (newest_job_id,),
                    ).fetchone()
            placed = None
            if {"jobs", "device_slots", "device_health"} <= tables:
                detail_col = ", jobs.detail" if has_detail else ""
                for candidate in connection.execute(
                    f"SELECT slots.device, health.failing_since, jobs.action{detail_col} FROM jobs "
                    "JOIN device_slots AS slots ON slots.job_id = jobs.id "
                    "LEFT JOIN device_health AS health ON health.device = slots.device "
                    "WHERE lower(jobs.repo) = ? AND jobs.ticket_id = ? "
                    f"AND jobs.{HARNESS_WORK} AND jobs.state = 'running' "
                    "AND jobs.action IN ('plan', 'build', 'review', 'fix', 'update-from-main') "
                    "ORDER BY jobs.created_at",
                    (repo.lower(), str(number)),
                ):
                    detail = candidate[3] if has_detail else None
                    if not _is_report_evidence_job(str(candidate[2]), detail):
                        placed = candidate[:2]
                        break
        finally:
            connection.close()
    except sqlite3.Error as exc:
        print(
            f"{prog}: warning: cannot read {path} ({exc}); posting without the stuck check",
            file=sys.stderr,
        )
        return None
    if placed is not None and _retry_stranded(placed[0], placed[1], machines, prog):
        return None
    replan = state == (0, "planning") and lost_plan is not None
    if not replan and (state is None or not state[0]):
        return f"not stuck (state {state[1] if state else 'untracked'}); nothing to retry"
    if job is not None:
        return f"has job {job[0]} {job[1]} -> {job[2]} {job[3]}; nothing to retry until it ends"
    return None


def _retry_stranded(
    device_name: str, failing_since: float | None, machines: Path, prog: str
) -> bool:
    try:
        config = _machines_config(machines, required=True)
    except (ValueError, OSError) as exc:
        print(f"{prog}: warning: {exc}; checking device health alone", file=sys.stderr)
        return failing_since is not None
    device = None if config is None else config.device(device_name)
    if device is None or device.local:
        return False
    return retry_stranded(device, failing_since, time.time()) is not None


def _done_settled(
    queue: SQLiteJobQueue, job_id: str, handoff: str | None
) -> tuple[int, str] | None:
    """`orch job done` on a job that may already be settled (#80, one handoff per job).

    (0, line) when the same outcome is already recorded: a repeat is a no-op.
    (1, error) when a different outcome is recorded: nothing changes.
    None when the job may be finished here.
    """
    target = "done" if handoff is not None else "failed"
    with queue.connect() as connection:
        row = connection.execute(
            "SELECT state, handoff_comment_id FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
    if row is None:
        raise QueueError(f"unknown job {job_id!r}")
    state, recorded = str(row["state"]), row["handoff_comment_id"]
    if state == target and recorded == handoff:
        return 0, f"{state} {job_id} (already recorded; nothing changed)"
    if state in ("done", "failed"):
        already = f"{state} with handoff {recorded}" if recorded else state
        return 1, (
            f"job {job_id} is already {already}; refusing a different outcome, "
            "nothing changed"
        )
    return None
