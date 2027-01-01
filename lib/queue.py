"""Durable dispatcher queue shared with waiting bots.

Consumers use four operations: enqueue, claim, heartbeat, and finish.
Claim is non-blocking; F1-06 may block around it without changing this
interface. A finish with no handoff comment is a failed job for T6.

Claim order (issues #85, #258): a job on a ticket with a priority tier first,
lower tier first; then, inside a tier and among tickets with none, a job that
finishes a ticket already past intake (FINISHING_ACTIONS, decision 1050)
before one that starts a ticket; then a job on a ticket marked urgent, then a
job resuming a paused step (its detail says `"resume": true`), then a job on a
ticket marked bug, then the ticket that unblocks more open intake tickets,
then the oldest. `ticket_priority` holds those marks (the backlog feeder
writes them each poll); a database without that table orders on resume and age
alone, and one without the tier and unblocks columns orders as if no ticket
had them. The tier is the ticket's effective tier (decision 1050): the best of
its own and those of the tickets it gates, with an urgent ticket that has no
tier at tier 0. A queued job on a ticket whose `ticket_state` is abandoned
(issue #109) or handed-off-externally (issue #749) is never claimed, except the
feeder's CLOSED_SOURCE_WAKE on an abandoned one, which asks for its PR to be closed.

A handoff that `orch job done` finds does not fit its job (lib/handoff_check.py,
#191) is recorded by record_invalid_handoff: a `submitted-invalid` job event
each time, one `submitted-invalid` needs_attention flag per ticket, and the
MAX_INVALID_HANDOFFS-th one fails the job for T6.

The bulky keys of a job's detail live in a file beside the database
(lib/job_detail.py, #653): enqueue writes it, and every Job read merges it
back, so callers pass the connection the row came from.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import uuid
import weakref
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Literal, Protocol

from lib import attention, exposure, job_detail, job_times, job_token, lane_limit, ownership, usage_readings
from lib.handoff import STATES as WORKFLOW_STATES
from lib.handoff import HandoffError, parse_comment
from lib.schema import HARNESSES
from lib.state_backup import (
    RESTORED,
    RESTORED_CLAIM,
    advance_wal_close_mtime,
    db_mtime_ns,
)
from lib.verified_dependency import PullRequestSnapshot, ReadEnvelope, ReviewRecord, ReviewsSnapshot

if TYPE_CHECKING:
    from lib.dispatch.types import Comment

ACTIONS = (
    "plan",
    "build",
    "review",
    "fix",
    "update-from-main",
    "clarify",
    "intake-clarify",
    "stuck",
    "blocked",
    "capped",
    "refused",
    "unparsed",
    "ship-failed",
    "rejected",
    "stale",
    "done",
    "awaiting-ok",
    "go-not-from-approver",
    "qa",
    "qa-failed",
    "qa-env-failed",
    "qa-skill-drift",
    "qa-evidence-revise",
    "verify-upkeep",
    "qa-head-moved",
    "ci-rerun-refused",
    "ci-stale",
    "update-ci-wait",
    "stack-parent-closed",
    "account-signin",
    "usage-record",
    "device-unreachable",
    "disk-usage-high",
    "maint-weekly-failed",
    "passed-to-driver",
    "fault-to-driver",
    "main-fix-proof-unavailable",
)
HARNESS_ACTIONS = ("plan", "build", "review", "fix", "update-from-main")
FINISHING_ACTIONS = ("review", "fix", "update-from-main", "qa")
PRESERVE_DEDUPE_DROPPED_ACTIONS = frozenset({"passed-to-driver"})
STOPPED_BY_APPROVER = "stopped-by-approver"
QA_RECIPIENT = "qa"
RECIPIENTS = ("claude", "codex", "cursor", "gemini", "grok", QA_RECIPIENT)
CLOUD_DEV_RECIPIENTS = ("claude", "cursor", "codex")
STATES = ("queued", "running", "done", "failed", "cancelled")


def _sql_in_list(values: tuple[str, ...]) -> str:
    return ", ".join("'" + value.replace("'", "''") + "'" for value in values)


_JOB_ACTION_CHECK = f"CHECK (action IN ({_sql_in_list(ACTIONS)}))"
_JOB_STATE_CHECK = f"CHECK (state IN ({_sql_in_list(STATES)}))"
_WORKFLOW_STATE_COLUMN = (
    f"TEXT CHECK (workflow_state IS NULL OR workflow_state IN ({_sql_in_list(WORKFLOW_STATES)}))"
)
BUSY_TIMEOUT_SECONDS = 30
# source_comment_id prefix of the wake to close the PR of a fed issue that closed first.
CLOSED_SOURCE_WAKE = "feeder-closed-issue:"
# Device-pool placements (lib/device_pool.py). The table exists once a
# DevicePool has opened this database; a queued job never holds a row.
SLOTS_TABLE = "device_slots"
PLACEMENTS_TABLE = "account_placements"
# Urgent and bug marks (issue #85), tier and unblocks (#258) per ticket for
# the claim order.
PRIORITY_TABLE = "ticket_priority"
HELD_REPOS_TABLE = "held_repos"
_PRIORITY_COLUMNS = (
    ("tier", "INTEGER"), ("unblocks", "INTEGER NOT NULL DEFAULT 0"), ("own_tier", "INTEGER")
)
_TICKET_STATE_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("stuck_wake_job_id", "TEXT"),
    ("stuck_since", "REAL"),
    ("workflow_state", _WORKFLOW_STATE_COLUMN),
    ("review_round", "INTEGER NOT NULL DEFAULT 0"),
    ("plan_gap_count", "INTEGER NOT NULL DEFAULT 0"),
    ("plan_check_comment_id", "TEXT"),
    ("plan_estimate", "INTEGER"),
    ("paused_action", "TEXT"),
    ("paused_ci_state", "TEXT"),
    ("paused_evidence_state", "TEXT"),
    ("paused_qa_state", "TEXT"),
    ("paused_recipient", "TEXT"),
    ("paused_head", "TEXT"),
    ("paused_generation", "INTEGER"),
    ("paused_question_id", "TEXT"),
    ("paused_question_text", "TEXT"),
    ("paused_plan_text", "TEXT"),
    ("cap_extra", "INTEGER NOT NULL DEFAULT 0"),
    ("approved_head", "TEXT"),
    ("approved_at", "REAL"),
    ("approve_comment_id", "TEXT"),
    ("update_failures", "INTEGER NOT NULL DEFAULT 0"),
    ("update_from_head", "TEXT"),
    ("update_failed_job", "TEXT"),
    ("external_from_state", "TEXT"),
    ("external_from_stuck", "INTEGER"),
    ("external_at", "REAL"),
    ("closed_at", "REAL"),
    ("reopen_hold", "TEXT"),
    ("own_close_head", "TEXT"),
    ("own_close_step", "TEXT"),
    ("own_close_at", "REAL"),
    ("queue_hold_head", "TEXT"),
    ("merged_head", "TEXT"),
    ("split_close_comment_id", "TEXT"),
)
SUBMITTED_INVALID = "submitted-invalid"
PRE_READY_FAILED = "pre-ready-failed"
PRE_READY_PASSED = "pre-ready-passed"
PRE_READY_UNAVAILABLE = "pre-ready-unavailable"
PRE_READY_RETRY = "pre-ready-retry"
PRE_READY_DEFERRED = "pre-ready-deferred"
LOCAL_GATE_FAILED = "local-gate-failed"
LOCAL_GATE_PASSED = "local-gate-passed"
LOCAL_GATE_UNAVAILABLE = "local-gate-unavailable"
LOCAL_GATE_RETRY = "local-gate-retry"
# One head check's events, in this order: passed, failed, unavailable, retry.
PRE_READY_EVENTS = (PRE_READY_PASSED, PRE_READY_FAILED, PRE_READY_UNAVAILABLE, PRE_READY_RETRY)
LOCAL_GATE_EVENTS = (LOCAL_GATE_PASSED, LOCAL_GATE_FAILED, LOCAL_GATE_UNAVAILABLE, LOCAL_GATE_RETRY)
CHECK_FAILED_EVENTS = (PRE_READY_FAILED, LOCAL_GATE_FAILED)
CHECK_PASSED_EVENTS = (PRE_READY_PASSED, LOCAL_GATE_PASSED)
CHECK_UNAVAILABLE_EVENTS = (PRE_READY_UNAVAILABLE, LOCAL_GATE_UNAVAILABLE)
CHECK_DEFERRED_EVENTS = (PRE_READY_DEFERRED,)
# Seconds before the next try, by the number of tries that could not run; the last repeats.
CHECK_RETRY_DELAYS = (30, 60, 120, 300, 600)
CHECK_MISSES_TO_TELL = 6
INVALID_HANDOFF_EVENTS = (SUBMITTED_INVALID, *CHECK_FAILED_EVENTS)
_PASSED_DETAIL = re.compile(r"handoff [^:]+: at ([0-9a-f]{40})(?: by [0-9a-f]{12})?(?:: .*)?", re.S)
MAX_INVALID_HANDOFFS = 3


def passed_detail(comment_id: str, head: str, command: str | None = None) -> str:
    """`by` names the command that ran, so a pass counts for another ready only
    while factory.md still has that command."""
    by = "" if command is None else f" by {hashlib.sha256(command.encode()).hexdigest()[:12]}"
    return f"handoff {comment_id}: at {head}{by}"


def check_misses(tries: Sequence[tuple[str, float]], unavailable: str, retried: str, now: float) -> int:
    """How many of one check's tries, as (event, recorded_at) in order, could not
    run. A retry with no result after it broke off: the next retry shows it, or
    the longest delay, which the waiter leaves it before it tries again."""
    count = 0
    for index, (event, at) in enumerate(tries):
        if event == unavailable:
            count += 1
        elif event == retried:
            count += (
                tries[index + 1][0] == retried if index + 1 < len(tries)
                else now - at >= CHECK_RETRY_DELAYS[-1]
            )
    return count


def check_head(detail: object) -> str | None:
    """The head a head check's event is for, None for a refused hand-off, which names none."""
    match = _PASSED_DETAIL.fullmatch(detail) if isinstance(detail, str) else None
    return match.group(1) if match else None


# Of a pass, whatever its reason: required CI may have proved the head instead of a run.
passed_head = check_head


class QueueError(ValueError):
    """The requested queue operation is invalid."""


class ClaimProofError(QueueError):
    """A write to a running job whose current claim the caller cannot prove (#127)."""


class JobCancelledError(QueueError):
    """The job was cancelled under its worker (an approver's stop)."""


@dataclass(frozen=True)
class StopResult:
    outcome: Literal["stopped", "too-late", "not-stoppable", "unknown-job"]
    previous: str | None


@dataclass(frozen=True)
class Proof:
    """The ORCH_JOB_PROOF a process presents. Each write that takes one checks
    it against the job's current claim inside its own transaction (#127), so a
    proof retired by a release and reclaim never writes to the later claim."""

    token: str | None


@dataclass(frozen=True)
class JobRequest:
    repo: str
    ticket_id: str
    action: str
    recipient: str
    source_comment_id: str
    timeout_seconds: int
    generation: int = 1
    attempt: int = 1
    head: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class Job:
    id: str
    dedupe_key: str
    request: JobRequest
    state: str
    created_at: float
    last_activity_at: float
    finished_at: float | None
    handoff_comment_id: str | None


class JobQueue(Protocol):
    def enqueue(
        self,
        request: JobRequest,
        *,
        dedupe_key: str,
    ) -> Job: ...

    def claim(
        self,
        recipient: str,
        *,
        excluded_job_ids: Collection[str] = (),
        token_hash: str | None = None,
        venue: Literal["local", "cloud"] | None = None,
    ) -> Job | None: ...

    def release(self, job_id: str, *, owner: str) -> Job: ...

    def heartbeat(self, job_id: str, *, owner: str, proof: Proof | None = None) -> Job: ...

    def finish(
        self,
        job_id: str,
        *,
        owner: str,
        handoff_comment_id: str | None,
        proof: Proof | None = None,
    ) -> Job: ...


class _ClosingConnection(sqlite3.Connection):
    """sqlite3.Connection whose context manager commits/rolls back AND closes."""

    _db_path: Path | None = None

    def __exit__(self, exc_type, exc_val, exc_tb):  # type: ignore[override]
        wrote = exc_type is None and self.total_changes > 0
        path = self._db_path
        prev_mtime_ns = db_mtime_ns(path) if wrote and path is not None else None
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.close()
            if wrote and path is not None:
                advance_wal_close_mtime(path, prev_mtime_ns)


class _Idle(list["_ReusedConnection"]):
    """The connections one reuse_connections() block has open and nobody is using."""

    ended = False


class _ReusedConnection(sqlite3.Connection):
    """A connection that goes back to its thread's idle list where another would close.

    Leaving the outermost `with`, or close(), commits or rolls back as usual, then
    closes the cursors it handed out (an unread one would hold an old snapshot)
    and undoes the settings a borrower may have changed.
    """

    _db_path: Path | None = None
    _idle: _Idle | None = None
    _depth = 0

    def _lend(self, idle: _Idle) -> None:
        self._idle = idle
        self._cursors: list[weakref.ref[sqlite3.Cursor]] = []
        (self._timeout_ms,) = super().execute("PRAGMA busy_timeout").fetchone()

    def _track(self, cursor: sqlite3.Cursor) -> sqlite3.Cursor:
        self._cursors.append(weakref.ref(cursor))
        return cursor

    def cursor(self, *args, **kwargs):  # type: ignore[override]
        return self._track(super().cursor(*args, **kwargs))

    def execute(self, *args):  # type: ignore[override]
        return self._track(super().execute(*args))

    def executemany(self, *args):  # type: ignore[override]
        return self._track(super().executemany(*args))

    def __enter__(self):  # type: ignore[override]
        if self._idle is not None and self in self._idle:
            self._idle.remove(self)
        self._depth += 1
        return super().__enter__()

    def __exit__(self, exc_type, exc_val, exc_tb):  # type: ignore[override]
        self._depth -= 1
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            if self._depth == 0:
                self.close()

    def close(self) -> None:
        if self._idle is None:
            super().close()
            return
        if self in self._idle:
            return
        if self._idle.ended:
            self.retire()
            return
        self._depth = 0
        for ref in self._cursors:
            cursor = ref()
            if cursor is not None:
                cursor.close()
        self._cursors.clear()
        try:
            if self.in_transaction:
                self.rollback()
            self.set_trace_callback(None)
            self.row_factory = sqlite3.Row
            self.isolation_level = ""
            super().execute(f"PRAGMA busy_timeout = {self._timeout_ms}").close()
        except sqlite3.Error:
            self.retire()
            return
        self._idle.append(self)

    def retire(self) -> None:
        """Close for good, moving the database's mtime on as _ClosingConnection does."""
        path = self._db_path
        self._idle = None
        wrote = path is not None and self.total_changes > 0
        prev_mtime_ns = db_mtime_ns(path) if wrote else None
        super().close()
        if wrote:
            advance_wal_close_mtime(path, prev_mtime_ns)


class SQLiteJobQueue:
    def __init__(
        self,
        path: Path,
        *,
        clock: Callable[[], float],
    ):
        self.path = path
        self.clock = clock
        self._reuse = threading.local()
        self._initialize()

    def now(self) -> float:
        return self.clock()

    def connect(self) -> sqlite3.Connection:
        return self._connect()

    @contextmanager
    def reuse_connections(self) -> Iterator[None]:
        """Within this block, connect() on this thread reuses connections instead of opening one each call.

        A new connection parses the whole schema before its first statement, far
        more work than most of the reads here. Nothing stays open after the block,
        other threads are unaffected, and a connection still in use is never
        shared: a nested connect() gets another one.
        """
        if getattr(self._reuse, "idle", None) is not None:
            yield
            return
        idle = _Idle()
        self._reuse.idle = idle
        try:
            yield
        finally:
            self._reuse.idle = None
            idle.ended = True
            for connection in tuple(idle):
                connection.retire()

    def enqueue(
        self,
        request: JobRequest,
        *,
        dedupe_key: str,
    ) -> Job:
        with self._connect() as connection:
            return self.enqueue_in_transaction(
                connection,
                request,
                dedupe_key=dedupe_key,
            )

    def enqueue_retry(
        self,
        failed_job_id: str,
        request: JobRequest,
        *,
        dedupe_key: str,
        release_link_drop: bool = False,
    ) -> tuple[Job, bool] | None:
        """Queue the retry, or return None and signal the operator while an
        earlier attempt at the retry's own scope and head may still run.
        release_link_drop frees the failed job's link-dropped slot, but only
        when the retry is not held."""
        from lib.job_state import release_link_dropped
        from lib.qa_proof_placement import open_submission_for_scope, prune_holds, settle_unstarted

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            settle_unstarted(connection, self.now())
            pending = open_submission_for_scope(
                connection, request.repo, request.action, request.ticket_id,
                request.source_comment_id, request.head,
            )
            if pending is not None:
                self._signal_held_retry(connection, failed_job_id, pending)
                connection.commit()
                return None
            if release_link_drop:
                release_link_dropped(connection, failed_job_id, now=self.now())
            before = connection.total_changes
            job = self.enqueue_in_transaction(
                connection,
                request,
                dedupe_key=dedupe_key,
            )
            inserted = connection.total_changes > before
            if inserted:
                handled = connection.execute(
                    """
                    UPDATE jobs SET failure_handled = 1
                    WHERE id = ? AND state = 'failed' AND failure_handled = 0
                    """,
                    (failed_job_id,),
                ).rowcount
                if handled != 1:
                    raise QueueError("retry requires one unhandled failed job")
                prune_holds(connection, besides=job.id)
                if retire_requeued(connection, job.id, "t6-retry", now=self.now()):
                    job = _job(
                        connection.execute("SELECT * FROM jobs WHERE id = ?", (job.id,)).fetchone(),
                        connection,
                    )
            connection.commit()
            return job, inserted

    def _signal_held_retry(
        self, connection: sqlite3.Connection, failed_job_id: str, pending: sqlite3.Row
    ) -> None:
        from lib.qa_proof_placement import ATTEMPT_UNCONFIRMED, flag_unconfirmed

        failed = connection.execute(
            "SELECT repo, ticket_id FROM jobs WHERE id = ? AND state = 'failed' AND failure_handled = 0",
            (failed_job_id,),
        ).fetchone()
        if failed is None:
            raise QueueError("retry requires one unhandled failed job")
        now = self.now()
        detail = flag_unconfirmed(connection, failed["repo"], failed["ticket_id"], pending, now)
        _ensure_job_events(connection)
        connection.execute(
            """
            INSERT INTO job_events (
                job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
            )
            SELECT id, lower(repo), ticket_id, action, recipient, ?, ?, ? FROM jobs
            WHERE id = ? AND NOT EXISTS (
                SELECT 1 FROM job_events WHERE job_id = jobs.id AND event = ?
            )
            """,
            (ATTEMPT_UNCONFIRMED, detail, now, failed_job_id, ATTEMPT_UNCONFIRMED),
        )

    def enqueue_in_transaction(
        self,
        connection: sqlite3.Connection,
        request: JobRequest,
        *,
        dedupe_key: str,
        recovery: bool = False,
    ) -> Job:
        _validate_request(request, recovery=recovery)
        if not dedupe_key:
            raise QueueError("dedupe_key must not be empty")
        job_id = uuid.uuid4().hex
        now = self.now()
        detail, spill = job_detail.split(_claimable_detail(request))
        connection.execute(
            """
            INSERT OR IGNORE INTO jobs (
                id, dedupe_key, repo, ticket_id, action, recipient,
                source_comment_id, timeout_seconds, generation, attempt,
                head, detail, state, created_at, last_activity_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
            """,
            (
                job_id,
                dedupe_key,
                request.repo,
                request.ticket_id,
                request.action,
                request.recipient,
                request.source_comment_id,
                request.timeout_seconds,
                request.generation,
                request.attempt,
                request.head,
                detail,
                now,
                now,
            ),
        )
        row = connection.execute(
            "SELECT * FROM jobs WHERE dedupe_key = ?",
            (dedupe_key,),
        ).fetchone()
        assert row is not None
        if spill is not None and row["id"] == job_id:
            job_detail.write(job_detail.root(connection), job_id, spill)
        if (
            row["id"] == job_id
            and request.action not in PRESERVE_DEDUPE_DROPPED_ACTIONS
            and _has_table(connection, "needs_attention")
        ):
            connection.execute(
                "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?",
                (request.repo.lower(), request.ticket_id, attention.DEDUPE_DROPPED),
            )
        return _job(row, connection)

    def retarget_details(
        self, connection: sqlite3.Connection, repo: str, ticket_id: str, old: str, new: str
    ) -> None:
        rows = connection.execute(
            """
            SELECT rowid, detail FROM jobs
            WHERE lower(repo) = ? AND ticket_id = ?
              AND (state IN ('queued', 'running', 'cancelled')
                   OR (state = 'failed' AND failure_handled = 0))
            """,
            (repo.lower(), ticket_id),
        ).fetchall()
        for rowid, detail in rows:
            data = job_detail.as_object(detail)
            if data is None or data.get("base_branch") != old:
                continue
            data["base_branch"] = new
            connection.execute(
                "UPDATE jobs SET detail = ? WHERE rowid = ?",
                (json.dumps(data, separators=(",", ":"), sort_keys=True), rowid),
            )

    def claim(
        self,
        recipient: str,
        *,
        excluded_job_ids: Collection[str] = (),
        token_hash: str | None = None,
        venue: Literal["local", "cloud"] | None = None,
        checked_pins: Collection[int] = (),
    ) -> Job | None:
        if recipient not in RECIPIENTS:
            raise QueueError(f"unknown recipient {recipient!r}")
        if venue not in (None, "local", "cloud"):
            raise QueueError(f"unknown venue {venue!r}")
        now = self.now()
        excluded = frozenset(excluded_job_ids)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            candidates = (
                claim_order(connection, recipient, now=now, checked_pins=checked_pins)
                if venue is None
                else claim_order(connection, recipient, now=now, venue=venue, checked_pins=checked_pins)
            )
            if recipient in HARNESSES:
                from lib.qa_proof_placement import unplaced_candidates

                candidates = unplaced_candidates(connection, candidates, now, cloud=venue == "cloud")
            candidate = next(
                (candidate for candidate in candidates if candidate.id not in excluded),
                None,
            )
            if candidate is None:
                connection.commit()
                return None
            changed = connection.execute(
                """
                UPDATE jobs
                SET state = 'running', last_activity_at = ?, claim_token_hash = ?
                WHERE id = ? AND state = 'queued'
                """,
                (now, token_hash, candidate.id),
            ).rowcount
            if changed != 1:
                raise QueueError(f"job {candidate.id} is no longer queued")
            updated = connection.execute(
                "SELECT * FROM jobs WHERE id = ?",
                (candidate.id,),
            ).fetchone()
            assert updated is not None
            job = _job(updated, connection)
            connection.commit()
        return job

    def release(self, job_id: str, *, owner: str) -> Job:
        """Undo a claim whose work never started: running -> queued.

        A requeued job holds no device slot, so a pool placement is freed
        in the same transaction; otherwise the next pool claim of this job
        would collide with its own slot row.

        The job keeps the queue-wait clock it was queued with
        (last_activity_at = created_at). The only caller is a failed Grok
        delivery, a real attempt each poll, and the timeout is what bounds a
        delivery that keeps failing. The poller's release of a claim that
        never started restarts the clock instead (Dispatcher._release_claimed).
        """
        if owner not in RECIPIENTS:
            raise QueueError(f"unknown owner {owner!r}")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                """
                UPDATE jobs SET state = 'queued', last_activity_at = created_at
                WHERE id = ? AND state = 'running' AND recipient = ?
                """,
                (job_id, owner),
            ).rowcount
            if changed == 1:
                release_unstarted_claim(connection, job_id)
                retire_requeued(connection, job_id, "released", now=self.now())
            updated = connection.execute(
                "SELECT * FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if updated is None:
                raise QueueError(f"unknown job {job_id!r}")
            if changed != 1:
                if updated["recipient"] != owner:
                    raise QueueError(
                        f"job {job_id} belongs to {updated['recipient']}, not {owner}"
                    )
                raise QueueError("release requires a running job")
            job = _job(updated, connection)
            connection.commit()
        return job

    def heartbeat(self, job_id: str, *, owner: str, proof: Proof | None = None) -> Job:
        if owner not in RECIPIENTS:
            raise QueueError(f"unknown owner {owner!r}")
        now = self.now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_proof(connection, job_id, proof)
            changed = connection.execute(
                """
                UPDATE jobs SET last_activity_at = ?
                WHERE id = ? AND state = 'running' AND recipient = ?
                """,
                (now, job_id, owner),
            ).rowcount
            if changed != 1:
                current = connection.execute(
                    "SELECT recipient, state FROM jobs WHERE id = ?",
                    (job_id,),
                ).fetchone()
                if current is None:
                    raise QueueError(f"unknown job {job_id!r}")
                if current["recipient"] != owner:
                    raise QueueError(
                        f"job {job_id} belongs to {current['recipient']}, not {owner}"
                    )
                if current["state"] == "cancelled":
                    raise JobCancelledError(f"job {job_id} was cancelled")
                raise QueueError("heartbeat requires a running job")
            row = connection.execute(
                "SELECT * FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            assert row is not None
            job = _job(row, connection)
            connection.commit()
        return job

    def finish(
        self,
        job_id: str,
        *,
        owner: str,
        handoff_comment_id: str | None,
        proof: Proof | None = None,
    ) -> Job:
        if owner not in RECIPIENTS:
            raise QueueError(f"unknown owner {owner!r}")
        now = self.now()
        target = "done" if handoff_comment_id is not None else "failed"
        if handoff_comment_id == "":
            raise QueueError("handoff_comment_id must not be empty")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_proof(connection, job_id, proof)
            changed = connection.execute(
                """
                UPDATE jobs
                SET state = ?, finished_at = ?, last_activity_at = ?,
                    handoff_comment_id = ?
                WHERE id = ? AND state = 'running' AND recipient = ?
                """,
                (target, now, now, handoff_comment_id, job_id, owner),
            ).rowcount
            updated = connection.execute(
                "SELECT * FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if updated is None:
                raise QueueError(f"unknown job {job_id!r}")
            if changed != 1:
                if updated["recipient"] != owner:
                    raise QueueError(
                        f"job {job_id} belongs to {updated['recipient']}, not {owner}"
                    )
                if (
                    updated["state"] == target
                    and updated["handoff_comment_id"] == handoff_comment_id
                ):
                    job = _job(updated, connection)
                    connection.commit()
                    return job
                raise QueueError("finish requires a running job")
            job = _job(updated, connection)
            connection.commit()
        return job

    def record_invalid_handoff(
        self,
        job_id: str,
        *,
        owner: str,
        comment_id: str,
        detail: str,
        proof: Proof | None = None,
        event: str = SUBMITTED_INVALID,
    ) -> tuple[int, Job]:
        """A running job's handoff did not fit it (#191): how many invalid
        handoffs it has now, and the job, failed once that is
        MAX_INVALID_HANDOFFS. The ticket's needs_attention flag is raised
        once and keeps its first detail."""
        if owner not in RECIPIENTS:
            raise QueueError(f"unknown owner {owner!r}")
        now = self.now()
        text = f"handoff {comment_id}: {detail}"
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_proof(connection, job_id, proof)
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise QueueError(f"unknown job {job_id!r}")
            if row["recipient"] != owner:
                raise QueueError(f"job {job_id} belongs to {row['recipient']}, not {owner}")
            if row["state"] != "running":
                raise QueueError("an invalid handoff can only be recorded on a running job")
            _ensure_job_events(connection)
            connection.execute(
                """
                INSERT INTO job_events (
                    job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id, str(row["repo"]).lower(), row["ticket_id"], row["action"],
                    owner, event, text, now,
                ),
            )
            attention.ensure_table(connection)
            connection.execute(
                """
                INSERT INTO needs_attention (repo, ticket_id, reason, detail, raised_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(repo, ticket_id, reason) DO NOTHING
                """,
                (
                    str(row["repo"]).lower(), row["ticket_id"], SUBMITTED_INVALID,
                    text[: attention.DETAIL_LIMIT], now,
                ),
            )
            count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM job_events WHERE job_id = ? AND event IN (?, ?, ?)",
                    (job_id, *INVALID_HANDOFF_EVENTS),
                ).fetchone()[0]
            )
            if count >= MAX_INVALID_HANDOFFS:
                connection.execute(
                    """
                    UPDATE jobs SET state = 'failed', finished_at = ?, last_activity_at = ?,
                        handoff_comment_id = NULL
                    WHERE id = ?
                    """,
                    (now, now, job_id),
                )
            updated = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            job = _job(updated, connection)
            connection.commit()
        return count, job

    def record_head_check(
        self,
        job_id: str,
        *,
        event: str,
        comment_id: str,
        head: str,
        reason: str | None = None,
        command: str | None = None,
        proof: Proof | None = None,
    ) -> None:
        detail = passed_detail(comment_id, head, command) + ("" if reason is None else f": {reason}")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_proof(connection, job_id, proof)
            _ensure_job_events(connection)
            connection.execute(
                """
                INSERT INTO job_events (
                    job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
                )
                SELECT id, lower(repo), ticket_id, action, recipient, ?, ?, ?
                FROM jobs WHERE id = ?
                """,
                (event, detail, self.now(), job_id),
            )
            connection.commit()

    def reserve_gate_retry(
        self,
        job_id: str,
        *,
        comment_id: str,
        head: str,
        expected_newest_event_id: int,
        events: tuple[str, str, str, str] = LOCAL_GATE_EVENTS,
    ) -> bool:
        prefix = f"handoff {comment_id}:"
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_job_events(connection)
            newest = connection.execute(
                f"""
                SELECT MAX(events.id) FROM job_events AS events
                JOIN jobs ON lower(jobs.repo) = events.repo AND jobs.ticket_id = events.ticket_id
                WHERE jobs.id = ? AND events.event IN ({", ".join("?" * len(events))})
                  AND substr(events.detail, 1, ?) = ?
                """,
                (job_id, *events, len(prefix), prefix),
            ).fetchone()[0]
            if newest != expected_newest_event_id:
                connection.rollback()
                return False
            connection.execute(
                """
                INSERT INTO job_events (
                    job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
                )
                SELECT id, lower(repo), ticket_id, action, recipient, ?, ?, ?
                FROM jobs WHERE id = ?
                """,
                (events[-1], f"{prefix} at {head}", self.now(), job_id),
            )
            connection.commit()
        return True

    def clear_invalid_handoff(self, job_id: str) -> None:
        """Drop the ticket's submitted-invalid flag once its job is done."""
        with self._connect() as connection:
            if not _has_table(connection, "needs_attention"):
                return
            connection.execute(
                """
                DELETE FROM needs_attention
                WHERE reason = ? AND EXISTS (
                    SELECT 1 FROM jobs
                    WHERE jobs.id = ? AND lower(jobs.repo) = needs_attention.repo
                      AND jobs.ticket_id = needs_attention.ticket_id
                )
                """,
                (SUBMITTED_INVALID, job_id),
            )

    def cancel(
        self,
        job_id: str,
        reason: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> Job:
        """queued -> cancelled, with a job_events row naming the reason.

        Only a queued job may be cancelled: a claimed or running one has a
        worker to stop first. The dedupe key stays, so the comment that
        queued the job never queues it again. With a connection the write
        joins the caller's transaction.
        """
        if not reason:
            raise QueueError("cancel needs a reason")
        if connection is not None:
            return self._cancel(connection, job_id, reason)
        with self._connect() as own:
            own.execute("BEGIN IMMEDIATE")
            job = self._cancel(own, job_id, reason)
            own.commit()
        return job

    def _cancel(
        self, connection: sqlite3.Connection, job_id: str, reason: str
    ) -> Job:
        return cancel_queued(connection, job_id, reason, self.now())

    def stop(self, job_id: str, *, actor: str) -> StopResult:
        """Cancel a queued or running harness job and park its ticket."""
        actor = actor.strip()
        if not actor:
            raise QueueError("stop needs an actor")
        now = self.now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                connection.rollback()
                return StopResult(outcome="unknown-job", previous=None)
            previous = str(row["state"])
            if row["action"] not in HARNESS_ACTIONS:
                connection.rollback()
                return StopResult(outcome="not-stoppable", previous=previous)
            if previous not in ("queued", "running"):
                connection.rollback()
                return StopResult(outcome="too-late", previous=previous)
            _ensure_job_events(connection)
            ensure_ticket_state_table(connection)
            changed = connection.execute(
                """
                UPDATE jobs
                SET state = 'cancelled', finished_at = ?, last_activity_at = ?
                WHERE id = ? AND state IN ('queued', 'running')
                """,
                (now, now, job_id),
            ).rowcount
            assert changed == 1
            repo = str(row["repo"]).lower()
            ticket_id = str(row["ticket_id"])
            detail = f"{STOPPED_BY_APPROVER}: {actor}"
            connection.execute(
                """
                INSERT INTO job_events (
                    job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
                ) VALUES (?, ?, ?, ?, ?, 'cancelled', ?, ?)
                """,
                (
                    job_id,
                    repo,
                    ticket_id,
                    row["action"],
                    row["recipient"],
                    detail,
                    now,
                ),
            )
            parked = connection.execute(
                """
                INSERT INTO ticket_state (
                    repo, ticket_id, gate_count, stuck, stuck_reason,
                    stuck_source_comment_id, stuck_wake_job_id, stuck_since,
                    timeout_seconds, generation
                ) VALUES (?, ?, 0, 1, ?, ?, NULL, ?, ?, 1)
                ON CONFLICT(repo, ticket_id) DO UPDATE SET
                    stuck = 1,
                    stuck_reason = excluded.stuck_reason,
                    stuck_source_comment_id = excluded.stuck_source_comment_id,
                    stuck_wake_job_id = NULL,
                    stuck_since = excluded.stuck_since,
                    timeout_seconds = excluded.timeout_seconds
                WHERE ticket_state.workflow_state IS NULL
                   OR ticket_state.workflow_state NOT IN ('merged', 'done')
                """,
                (
                    repo,
                    ticket_id,
                    STOPPED_BY_APPROVER,
                    f"stop:{job_id[:8]}",
                    now,
                    row["timeout_seconds"],
                ),
            ).rowcount
            if parked:
                _retire_pending_stuck_wakes(connection, repo, ticket_id, detail, now)
            connection.commit()
        return StopResult(outcome="stopped", previous=previous)

    def requeue(
        self, job_id: str, reason: str, *, connection: sqlite3.Connection
    ) -> bool:
        """cancelled -> queued, with a job_events row naming the reason;
        False when the job is no longer cancelled.

        Only for the dispatcher's answered-by cancel (#108), when the answer
        it relied on was then rejected: the step was never done. The write
        joins the caller's transaction. A finished ticket's job is cancelled
        again instead (retire_requeued) and this returns False.
        """
        now = self.now()
        changed = connection.execute(
            """
            UPDATE jobs
            SET state = 'queued', finished_at = NULL, last_activity_at = ?
            WHERE id = ? AND state = 'cancelled'
            """,
            (now, job_id),
        ).rowcount
        if changed != 1 or retire_requeued(connection, job_id, reason, now=now) is not None:
            return False
        connection.execute(
            """
            INSERT INTO job_events (
                job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
            )
            SELECT id, lower(repo), ticket_id, action, recipient, 'requeued', ?, ?
            FROM jobs WHERE id = ?
            """,
            (reason, now, job_id),
        )
        return True

    def outstanding(self) -> tuple[Job, ...]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM jobs
                WHERE state IN ('queued', 'running')
                ORDER BY created_at, id
                """
            ).fetchall()
            return tuple(_job(row, connection) for row in rows)

    def mark_timed_out(self, job: Job) -> bool:
        """Fail a job the timeout sweep read, unless it changed or may run.

        A running job whose device slot records a remote start is never
        timed out (#87 r3 F2.1): failing it would let T6 start attempt 2
        beside a remote worker that may still run. It leaves running only
        through the poller's dead path, once its runner is gone and the
        device confirms its worker gone (lib/job_state.py), or as lost when
        the device stays unreachable (#662). An autostart claim with no runner
        and no heartbeat since its placement is never timed out either (#460):
        its waiter may still be in preflight, and the poller's claimed release
        requeues it with no attempt charged. The checks are in the same
        UPDATE, so a start recorded after the sweep read the job wins.
        """
        now = self.now()
        # Guarded on the clock the sweep read: a queued job's last_activity_at
        # is its queue-wait start and changes when a claim is released, so a
        # sweep that read the job before a claim and release fails nothing.
        if job.state == "queued":
            predicate = "state = 'queued' AND last_activity_at = ?"
            expected = job.last_activity_at
        elif job.state == "running":
            predicate = "state = 'running' AND last_activity_at = ?"
            expected = job.last_activity_at
        else:
            return False
        with self._connect() as connection:
            from lib.qa_proof_placement import no_qualification_hold, no_submitted_attempt_for_job

            params = [now, now, job.id, expected]
            predicate += no_submitted_attempt_for_job(connection)
            if job.state == "running":
                predicate += _no_remote_start(connection) + _not_claimed(connection)
            elif job.request.recipient in HARNESSES:
                predicate += no_qualification_hold(connection)
            if job.state == "queued" and job.request.recipient != "grok" and _has_table(connection, "verified_pins"):
                predicate += f"""
                    AND NOT EXISTS (
                        SELECT 1 FROM verified_pins
                        WHERE repo = lower(jobs.repo) AND ticket_id = jobs.ticket_id
                          AND ({_BLOCKING_PIN})
                    )
                """
                params.append(now)
            changed = connection.execute(
                f"""
                UPDATE jobs
                SET state = 'failed', finished_at = ?, last_activity_at = ?
                WHERE id = ? AND {predicate}
                """,
                params,
            ).rowcount
            if changed:
                _ensure_job_events(connection)
                connection.execute(
                    """INSERT INTO job_events(job_id, repo, ticket_id, action, recipient, event, detail, recorded_at)
                       SELECT id, lower(repo), ticket_id, action, recipient, 'timed-out', '', ? FROM jobs
                       WHERE id = ?""",
                    (now, job.id),
                )
        return changed == 1

    def unhandled_failures(self) -> tuple[Job, ...]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM jobs
                WHERE state = 'failed' AND failure_handled = 0
                ORDER BY finished_at, id
                """
            ).fetchall()
            return tuple(_job(row, connection) for row in rows)

    def mark_failure_handled(self, job_id: str) -> None:
        with self._connect() as connection:
            changed = connection.execute(
                """
                UPDATE jobs SET failure_handled = 1
                WHERE id = ? AND state = 'failed' AND failure_handled = 0
                """,
                (job_id,),
            ).rowcount
        if changed != 1:
            raise QueueError("failure is missing or already handled")

    def _connect(self) -> sqlite3.Connection:
        idle = getattr(self._reuse, "idle", None)
        if idle is None:
            return self._open()
        if idle:
            return idle.pop()
        connection = self._open(_ReusedConnection)
        connection._db_path = self.path
        connection._lend(idle)
        return connection

    def _open(self, factory: type[sqlite3.Connection] | None = None) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path, timeout=BUSY_TIMEOUT_SECONDS, factory=factory or _ClosingConnection
        )
        connection._db_path = self.path
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and self.path.stat().st_size == 0:
            raise QueueError("database file is empty")
        try:
            with self._connect() as connection:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS jobs (
                        id TEXT PRIMARY KEY,
                        dedupe_key TEXT NOT NULL UNIQUE,
                        repo TEXT NOT NULL,
                        ticket_id TEXT NOT NULL,
                        action TEXT NOT NULL {_JOB_ACTION_CHECK},
                        recipient TEXT NOT NULL,
                        source_comment_id TEXT NOT NULL,
                        timeout_seconds INTEGER NOT NULL,
                        generation INTEGER NOT NULL,
                        attempt INTEGER NOT NULL,
                        head TEXT,
                        detail TEXT,
                        state TEXT NOT NULL {_JOB_STATE_CHECK},
                        created_at REAL NOT NULL,
                        last_activity_at REAL NOT NULL,
                        finished_at REAL,
                        handoff_comment_id TEXT,
                        failure_handled INTEGER NOT NULL DEFAULT 0,
                        claim_token_hash TEXT
                    )
                    """
                )
                if "claim_token_hash" not in _columns(connection, "jobs"):
                    connection.execute("ALTER TABLE jobs ADD COLUMN claim_token_hash TEXT")
                job_times.install(connection)
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_jobs_state_recipient ON jobs(state, recipient)"
                )
                connection.execute("CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at)")
                ensure_finished_index(connection)
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_jobs_repo_ticket ON jobs(repo, ticket_id)"
                )
                ensure_ticket_index(connection)
                ensure_priority_table(connection)
                exposure.ensure_table(connection)
                ensure_verify_upkeep_tables(connection)
                ensure_deploy_events_table(connection)
                ensure_verified_pin_tables(connection)
        except sqlite3.DatabaseError as exc:
            raise QueueError("database file is not valid SQLite") from exc


@dataclass(frozen=True)
class VerifiedPin:
    repo: str
    ticket_id: str
    blocker: str
    consumer: str
    pr_repo: str
    pr_number: int
    source_sha: str
    base_sha: str
    artifact_digest: str
    decided_at: float
    checked_at: float
    fresh_until: float


_PIN_STAGES = ("intake", "recheck", "claim", "handoff")
_BLOCKING_PIN = "state = 'stale' OR fresh_until <= ?"
_PIN_EDGE = "repo = stored.repo AND ticket_id = stored.ticket_id AND blocker = stored.blocker"
# Each pin, whether it is paired, and the id of the event that stamped it. Every stamp writes a new event, so
# `decision` tells two decisions apart even when they were stamped in the same instant.
PINS = f"""(
    SELECT *,
        (SELECT MAX(id) FROM verified_pin_events WHERE {_PIN_EDGE} AND outcome = 'fresh') AS decision,
        EXISTS (SELECT 1 FROM paired_pins WHERE {_PIN_EDGE}) AS paired
    FROM verified_pins AS stored
)"""


def ensure_verified_pin_tables(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS verified_pins (
            repo TEXT NOT NULL, ticket_id TEXT NOT NULL, blocker TEXT NOT NULL,
            consumer TEXT NOT NULL, pr_repo TEXT NOT NULL, pr_number INTEGER NOT NULL,
            source_sha TEXT NOT NULL, base_sha TEXT NOT NULL, artifact_digest TEXT NOT NULL,
            decided_at REAL NOT NULL, checked_at REAL NOT NULL, fresh_until REAL NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('fresh', 'stale')),
            PRIMARY KEY (repo, ticket_id, blocker)
        )"""
    )
    connection.execute(
        f"""CREATE TABLE IF NOT EXISTS verified_pin_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo TEXT NOT NULL, ticket_id TEXT NOT NULL, blocker TEXT NOT NULL, at REAL NOT NULL,
            stage TEXT NOT NULL CHECK (stage IN {_PIN_STAGES}),
            outcome TEXT NOT NULL CHECK (outcome IN ('fresh', 'refreshed', 'stale')),
            reason_code TEXT
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS paired_pins (
            repo TEXT NOT NULL, ticket_id TEXT NOT NULL, blocker TEXT NOT NULL,
            PRIMARY KEY (repo, ticket_id, blocker)
        )"""
    )


def _check_pin_times(*times: float) -> None:
    if not all(isfinite(t) for t in times):
        raise QueueError("pin times must be finite")


def _check_pin_window(checked_at: float, fresh_until: float) -> None:
    _check_pin_times(checked_at, fresh_until)
    if fresh_until <= checked_at:
        raise QueueError("fresh_until must be after checked_at")


def end_replaced_pin(connection: sqlite3.Connection, pin: VerifiedPin, *, at: float) -> None:
    """Mark a fresh paired pin and its partners stale when this decision is about other work than the recorded one."""
    key = (pin.repo.lower(), pin.ticket_id, pin.blocker)
    if connection.execute(
        f"""SELECT 1 FROM {PINS} WHERE repo = ? AND ticket_id = ? AND blocker = ? AND paired AND state = 'fresh'
            AND (consumer, pr_repo, pr_number, source_sha, base_sha, artifact_digest) != (?, ?, ?, ?, ?, ?)""",
        (*key, pin.consumer, pin.pr_repo, pin.pr_number, pin.source_sha, pin.base_sha, pin.artifact_digest),
    ).fetchone():
        mark_pin_stale(connection, *key, at=at, stage="intake", reason_code="replaced-decision")
        mark_partners_stale(connection, *key, at=at, stage="intake")


def stamp_pin(connection: sqlite3.Connection, pin: VerifiedPin, *, at: float) -> None:
    """Record a new decision. One that replaces a paired pin's work ends its partners' decisions, so stamp the
    partners after it, or call `end_replaced_pin` for every pin before stamping them together."""
    _check_pin_times(pin.decided_at, at)
    _check_pin_window(pin.checked_at, pin.fresh_until)
    end_replaced_pin(connection, pin, at=at)
    key = (pin.repo.lower(), pin.ticket_id, pin.blocker)
    connection.execute(
        """INSERT INTO verified_pins (
            repo, ticket_id, blocker, consumer, pr_repo, pr_number, source_sha, base_sha,
            artifact_digest, decided_at, checked_at, fresh_until, state
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'fresh')
        ON CONFLICT(repo, ticket_id, blocker) DO UPDATE SET
            consumer = excluded.consumer, pr_repo = excluded.pr_repo, pr_number = excluded.pr_number,
            source_sha = excluded.source_sha, base_sha = excluded.base_sha,
            artifact_digest = excluded.artifact_digest, decided_at = excluded.decided_at,
            checked_at = excluded.checked_at, fresh_until = excluded.fresh_until, state = 'fresh'""",
        (*key, pin.consumer, pin.pr_repo, pin.pr_number, pin.source_sha, pin.base_sha,
         pin.artifact_digest, pin.decided_at, pin.checked_at, pin.fresh_until),
    )
    connection.execute(
        """INSERT INTO verified_pin_events (repo, ticket_id, blocker, at, stage, outcome)
           VALUES (?, ?, ?, ?, 'intake', 'fresh')""", (*key, at),
    )


def refresh_pin(
    connection: sqlite3.Connection, repo: str, ticket_id: str, blocker: str, *,
    checked_at: float, fresh_until: float,
) -> bool:
    _check_pin_window(checked_at, fresh_until)
    key = (repo.lower(), ticket_id, blocker)
    changed = connection.execute(
        """UPDATE verified_pins SET checked_at = ?, fresh_until = ?
           WHERE repo = ? AND ticket_id = ? AND blocker = ? AND state = 'fresh'""",
        (checked_at, fresh_until, *key),
    ).rowcount
    if changed:
        connection.execute(
            """INSERT INTO verified_pin_events (repo, ticket_id, blocker, at, stage, outcome)
               VALUES (?, ?, ?, ?, 'recheck', 'refreshed')""", (*key, checked_at),
        )
    return bool(changed)


def mark_pin_stale(
    connection: sqlite3.Connection, repo: str, ticket_id: str, blocker: str, *,
    at: float, stage: str, reason_code: str,
) -> None:
    _check_pin_times(at)
    if stage not in _PIN_STAGES:
        raise QueueError("invalid pin stage")
    if not isinstance(reason_code, str) or not re.fullmatch("[a-z][a-z-]*", reason_code):
        raise QueueError("invalid pin reason code")
    key = (repo.lower(), ticket_id, blocker)
    if connection.execute(
        """UPDATE verified_pins SET state = 'stale'
           WHERE repo = ? AND ticket_id = ? AND blocker = ?""", key,
    ).rowcount:
        connection.execute(
            """INSERT INTO verified_pin_events (repo, ticket_id, blocker, at, stage, outcome, reason_code)
               VALUES (?, ?, ?, ?, ?, 'stale', ?)""", (*key, at, stage, reason_code),
        )


def pair_pin(connection: sqlite3.Connection, repo: str, ticket_id: str, blocker: str) -> bool:
    """Record for good that this pin goes stale with the ticket's other paired pins, and that only a claim
    which checked them again may take the ticket's work. Returns whether it was not recorded before."""
    return bool(connection.execute(
        "INSERT OR IGNORE INTO paired_pins (repo, ticket_id, blocker) VALUES (?, ?, ?)",
        (repo.lower(), ticket_id, blocker),
    ).rowcount)


def mark_partners_stale(
    connection: sqlite3.Connection, repo: str, ticket_id: str, blocker: str, *, at: float, stage: str,
) -> None:
    """Mark stale each fresh pin that is paired with this one, which just went stale."""
    key = (repo.lower(), ticket_id, blocker)
    paired = {row[0] for row in connection.execute(
        "SELECT blocker FROM paired_pins WHERE repo = ? AND ticket_id = ?", key[:2],
    )}
    if blocker not in paired:
        return
    for (partner,) in connection.execute(
        "SELECT blocker FROM verified_pins WHERE repo = ? AND ticket_id = ? AND state = 'fresh'", key[:2],
    ).fetchall():
        if partner in paired:
            mark_pin_stale(connection, *key[:2], partner, at=at, stage=stage, reason_code="paired-pin-stale")


def unchecked_pairs(connection: sqlite3.Connection, checked: Collection[int]) -> frozenset[tuple[str, str]]:
    """The tickets with paired pins of which some pin's current decision is not in `checked`."""
    if not (_has_table(connection, "paired_pins") and _has_table(connection, "verified_pins")):
        return frozenset()
    return frozenset(
        (repo, ticket_id) for repo, ticket_id, decision in connection.execute(
            f"""SELECT repo, ticket_id, decision FROM {PINS} AS pin WHERE EXISTS (
                SELECT 1 FROM paired_pins WHERE repo = pin.repo AND ticket_id = pin.ticket_id
            )"""
        ) if decision not in checked
    )


def pinned_blocked(connection: sqlite3.Connection, now: float) -> frozenset[tuple[str, str]]:
    _check_pin_times(now)
    if not _has_table(connection, "verified_pins"):
        return frozenset()
    return frozenset(
        (repo, ticket_id) for repo, ticket_id in connection.execute(
            f"SELECT repo, ticket_id FROM verified_pins WHERE {_BLOCKING_PIN}",
            (now,),
        )
    )


def ensure_deploy_events_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS deploy_events (
            id INTEGER PRIMARY KEY,
            repo TEXT NOT NULL,
            old_sha TEXT,
            new_sha TEXT NOT NULL,
            deployed_at REAL NOT NULL
        )"""
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_deploy_events_deployed_at ON deploy_events(deployed_at)"
    )


def ensure_verify_upkeep_tables(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS verify_upkeep (
            id TEXT PRIMARY KEY, repo TEXT NOT NULL, base TEXT NOT NULL,
            revision TEXT NOT NULL, skill_dir TEXT NOT NULL, brief TEXT NOT NULL,
            result TEXT, report TEXT, correction_pr INTEGER,
            closed INTEGER NOT NULL DEFAULT 0
        )"""
    )
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_verify_upkeep_open "
        "ON verify_upkeep(repo) WHERE closed = 0"
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS verify_upkeep_occurrences (
            repo TEXT NOT NULL, occurrence TEXT NOT NULL,
            pass_id TEXT NOT NULL REFERENCES verify_upkeep(id),
            PRIMARY KEY (repo, occurrence)
        )"""
    )

    connection.execute(
        """CREATE TABLE IF NOT EXISTS verify_upkeep_events (
            repo TEXT NOT NULL, pr_number INTEGER NOT NULL, head TEXT NOT NULL,
            base_sha TEXT, merged INTEGER NOT NULL, changed_files_count INTEGER,
            brief_text TEXT, brief_unread INTEGER NOT NULL, timeout_seconds INTEGER NOT NULL,
            settled INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (repo, pr_number, head, merged)
        )"""
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_verify_upkeep_pending "
        "ON verify_upkeep_events(settled) WHERE settled = 0"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS verify_upkeep_cadence (repo TEXT PRIMARY KEY, last_at REAL NOT NULL)"
    )


def ensure_priority_table(connection: sqlite3.Connection) -> None:
    """Create ticket_priority, and add the columns a database from before
    issue #258 lacks."""
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {PRIORITY_TABLE} (
            repo TEXT NOT NULL,
            ticket_id TEXT NOT NULL,
            urgent INTEGER NOT NULL DEFAULT 0,
            bug INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL,
            tier INTEGER,
            unblocks INTEGER NOT NULL DEFAULT 0,
            own_tier INTEGER,
            PRIMARY KEY (repo, ticket_id)
        )
        """
    )
    present = _columns(connection, PRIORITY_TABLE)
    for name, kind in _PRIORITY_COLUMNS:
        if name not in present:
            connection.execute(f"ALTER TABLE {PRIORITY_TABLE} ADD COLUMN {name} {kind}")


def set_ticket_priority(
    connection: sqlite3.Connection,
    repo: str,
    ticket_id: str,
    *,
    urgent: bool,
    bug: bool,
    at: float,
    tier: int | None = None,
    own_tier: int | None = None,
    unblocks: int = 0,
) -> None:
    """Record a ticket's marks for the claim order."""
    connection.execute(
        f"""
        INSERT INTO {PRIORITY_TABLE} (repo, ticket_id, urgent, bug, tier, own_tier, unblocks, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(repo, ticket_id) DO UPDATE SET
            urgent = excluded.urgent, bug = excluded.bug, tier = excluded.tier,
            own_tier = excluded.own_tier, unblocks = excluded.unblocks, updated_at = excluded.updated_at
        """,
        (repo.lower(), ticket_id, int(urgent), int(bug), tier, own_tier, unblocks, at),
    )


@dataclass(frozen=True)
class PriorityMark:
    urgent: bool = False
    bug: bool = False
    tier: int | None = None
    unblocks: int = 0
    own_tier: int | None = None


@dataclass(frozen=True)
class Candidate:
    id: str
    repo: str
    ticket_id: str
    action: str
    created_at: float
    resume: bool


def priority_marks(connection: sqlite3.Connection) -> dict[tuple[str, str], PriorityMark]:
    """Every ticket's marks, keyed (repo, ticket_id); empty with no table,
    and a column from after the database was made reads as unset."""
    if not _has_table(connection, PRIORITY_TABLE):
        return {}
    present = _columns(connection, PRIORITY_TABLE)
    tier = "tier" if "tier" in present else "NULL"
    own_tier = "own_tier" if "own_tier" in present else "NULL"
    unblocks = "unblocks" if "unblocks" in present else "0"
    return {
        (str(repo), str(ticket_id)): PriorityMark(
            bool(urgent), bool(bug), None if level is None else int(level), int(count),
            None if own is None else int(own),
        )
        for repo, ticket_id, urgent, bug, level, count, own in connection.execute(
            f"SELECT repo, ticket_id, urgent, bug, {tier}, {unblocks}, {own_tier} FROM {PRIORITY_TABLE}"
        )
    }


def rank(
    *, tier: int | None, urgent: bool, resume: bool, bug: bool, unblocks: int, finishing: bool = False
) -> tuple[bool, int, bool, int, int]:
    base = 0 if urgent else 1 if resume else 2 if bug else 3
    return tier is None, tier or 0, not finishing, base, -unblocks


def is_resume(detail: str | None) -> bool:
    """A job whose detail marks it as resuming a paused step."""
    if not detail:
        return False
    try:
        value = json.loads(detail)
    except ValueError:
        return False
    return isinstance(value, dict) and value.get("resume") is True


def plan_round(detail: str | None) -> int:
    if not detail:
        return 1
    try:
        value = json.loads(detail)
    except ValueError:
        return 1
    if not isinstance(value, dict):
        return 1
    if value.get("plan_round") in (1, 2):
        return int(value["plan_round"])
    evidence = value.get("evidence")
    instructions = evidence.get("instructions") if isinstance(evidence, dict) else None
    attempt = instructions.get("plan_attempt") if isinstance(instructions, dict) else None
    if attempt in (1, 2):
        return int(attempt)
    return 2 if str(value.get("instruction") or "").startswith("round=2/2") else 1


def _claimable_detail(request: JobRequest) -> str | None:
    """Check the final recipient, including owner replays with an old venue stamp."""
    if (request.action not in ("plan", "build", "fix")
            or request.recipient in CLOUD_DEV_RECIPIENTS):
        return request.detail
    data = job_detail.as_object(request.detail)
    if data is None:
        return request.detail
    stamp = data.get("venue")
    if stamp == "cloud":
        stamp = {"venue": "cloud"}
    if not isinstance(stamp, dict) or stamp.get("venue") != "cloud" or stamp.get("held"):
        return request.detail
    # Keep explicit cloud-only and unrecognized policies closed. Do not change
    # the harness or expose the work to a different model.
    if stamp.get("policy") in ("cloud-first-local-fallback", "local-first-cloud-overflow", "local-only"):
        stamp.update(venue="local", fallback_from="cloud", reason="cloud-recipient-unsupported")
    else:
        stamp.update(held=True, reason="cloud-recipient-unsupported")
    data["venue"] = stamp
    return json.dumps(data, separators=(",", ":"), sort_keys=True)


def job_venue(detail: str | None) -> Literal["local", "cloud"]:
    """Execution venue recorded in a job's inline detail JSON; unstamped jobs default to 'local'."""
    if not detail:
        return "local"
    try:
        parsed = json.loads(detail)
    except ValueError:
        return "local"
    if not isinstance(parsed, dict):
        return "local"
    raw = parsed.get("venue")
    if isinstance(raw, dict):
        return "cloud" if raw.get("venue") == "cloud" else "local"
    return "cloud" if raw == "cloud" else "local"


def venue_held(detail: str | None) -> bool:
    """True when a job's inline venue record marks it held (e.g. cloud-only while cloud is unavailable)."""
    if not detail:
        return False
    try:
        parsed = json.loads(detail)
    except ValueError:
        return False
    if not isinstance(parsed, dict):
        return False
    raw = parsed.get("venue")
    return isinstance(raw, dict) and raw.get("held") is True


def held_repos(connection: sqlite3.Connection) -> frozenset[str]:
    """Repos (lowercased) whose factory.md this Factory's version may not work on.

    The poller keeps the table (hold_repos). A held repo's queued jobs are not
    claimed and its running ones finish."""
    if not _has_table(connection, HELD_REPOS_TABLE):
        return frozenset()
    return frozenset(str(row[0]) for row in connection.execute(f"SELECT repo FROM {HELD_REPOS_TABLE}"))


def hold_repos(connection: sqlite3.Connection, faults: Mapping[str, str | None], repos: Collection[str]) -> None:
    """Record this cycle's reads: faults maps each repo read to why it is held, or None.

    A configured repo that was not read keeps its row, and one no longer in `repos`
    loses it. The caller commits."""
    connection.execute(f"CREATE TABLE IF NOT EXISTS {HELD_REPOS_TABLE} (repo TEXT PRIMARY KEY, reason TEXT NOT NULL)")
    configured = {repo.lower() for repo in repos}
    clear = {repo.lower() for repo, fault in faults.items() if fault is None}
    for repo in held_repos(connection):
        if repo in clear or repo not in configured:
            connection.execute(f"DELETE FROM {HELD_REPOS_TABLE} WHERE repo = ?", (repo,))
    connection.executemany(
        f"INSERT OR REPLACE INTO {HELD_REPOS_TABLE} (repo, reason) VALUES (?, ?)",
        [(repo.lower(), fault) for repo, fault in faults.items() if fault is not None],
    )


def claim_order(
    connection: sqlite3.Connection,
    recipient: str,
    *,
    now: float,
    serving: frozenset[str] | None = None,
    venue: Literal["local", "cloud"] | None = None,
    checked_pins: Collection[int] = (),
) -> list[Candidate]:
    """Queued jobs for recipient in claim order (see the module doc); none
    while recipient's lane is paused by usage limits (#367): every account
    in `serving` is limited, or, with serving unknown (None), any is.

    When `venue` is set ('local' or 'cloud'), only queued jobs routed to that
    venue and not marked held are returned. Unstamped legacy jobs default to
    'local'.

    A ticket with paired pins is skipped unless `checked_pins` holds the
    current decision of each of its pins (lib/dispatch/holds.py claim_checked).
    """
    if venue not in (None, "local", "cloud"):
        raise QueueError(f"unknown venue {venue!r}")
    if lane_limit.recipient_paused(connection, recipient, now, serving) is not None:
        return []
    abandoned = (
        f"""
        AND NOT EXISTS (
            SELECT 1 FROM ticket_state AS ticket
            WHERE ticket.repo = lower(jobs.repo)
              AND ticket.ticket_id = jobs.ticket_id
              AND (
                  ticket.workflow_state = 'handed-off-externally'
                  OR (ticket.workflow_state = 'abandoned'
                      AND jobs.source_comment_id NOT LIKE '{CLOSED_SOURCE_WAKE}%')
              )
        )
        """
        if _has_table(connection, "ticket_state")
        else ""
    )
    held = held_repos(connection)
    blocked = ownership.Blocked(connection)
    blocked_by_pins = frozenset() if recipient == "grok" else (
        pinned_blocked(connection, now) | unchecked_pairs(connection, checked_pins)
    )
    candidates = [
        Candidate(
            str(job_id), str(repo), str(ticket_id), str(action), float(created_at), is_resume(detail)
        )
        for job_id, repo, ticket_id, action, created_at, detail in connection.execute(
            f"""
            SELECT id, repo, ticket_id, action, created_at, detail FROM jobs
            WHERE state = 'queued' AND recipient = ? {abandoned}
            ORDER BY created_at, id
            """,
            (recipient,),
        )
        if not venue_held(detail) and (venue is None or job_venue(detail) == venue)
        and (str(repo).lower(), str(ticket_id)) not in blocked_by_pins
        and str(repo).lower() not in held and not blocked(str(repo), str(ticket_id))
    ]
    marks = priority_marks(connection) if candidates else {}

    def key(candidate: Candidate) -> tuple[bool, int, bool, int, int, float, str]:
        mark = marks.get((candidate.repo.lower(), candidate.ticket_id), PriorityMark())
        return (
            *rank(tier=mark.tier, urgent=mark.urgent, resume=candidate.resume, bug=mark.bug,
                  unblocks=mark.unblocks, finishing=candidate.action in FINISHING_ACTIONS),
            candidate.created_at,
            candidate.id,
        )

    return sorted(candidates, key=key)


def release_unstarted_claim(connection: sqlite3.Connection, job_id: str) -> None:
    """Undo a claim that never started. Its claim token goes too, so T6 never
    counts the released claim as a check that ran (_may_settle_evidence_check),
    and so does its usage run, so it is charged none of the account's usage."""
    usage_readings.discard_job(connection, job_id)
    columns = _columns(connection, "jobs")
    if "claim_token_hash" in columns:
        connection.execute("UPDATE jobs SET claim_token_hash = NULL WHERE id = ?", (job_id,))
    if "placed_account" in columns:
        connection.execute("UPDATE jobs SET placed_account = NULL WHERE id = ?", (job_id,))
    if not _has_table(connection, SLOTS_TABLE):
        return
    if _has_table(connection, PLACEMENTS_TABLE):
        connection.execute(
            f"""
            DELETE FROM {PLACEMENTS_TABLE}
            WHERE job_id = ? AND placed_at = (SELECT placed_at FROM {SLOTS_TABLE} WHERE job_id = ?)
            """,
            (job_id, job_id),
        )
    connection.execute(f"DELETE FROM {SLOTS_TABLE} WHERE job_id = ?", (job_id,))


def _slot_columns(connection: sqlite3.Connection) -> set[str]:
    if not _has_table(connection, SLOTS_TABLE):
        return set()
    return _columns(connection, SLOTS_TABLE)


def _not_claimed(connection: sqlite3.Connection) -> str:
    if not {"job_id", "placed_at", "runner_pid", "autostart_pid"} <= _slot_columns(connection):
        return ""
    return (
        f" AND NOT EXISTS (SELECT 1 FROM {SLOTS_TABLE} AS slot"
        " WHERE slot.job_id = jobs.id AND slot.autostart_pid IS NOT NULL"
        " AND slot.runner_pid IS NULL AND jobs.last_activity_at <= slot.placed_at)"
    )


def _no_remote_start(connection: sqlite3.Connection) -> str:
    """SQL that holds when the job's slot records no remote start.

    Empty when there is no slot table, or one from before F2-02 with no
    remote_started column (no remote start was ever recorded in it).
    """
    if not {"job_id", "remote_started"} <= _slot_columns(connection):
        return ""
    return (
        f" AND NOT EXISTS (SELECT 1 FROM {SLOTS_TABLE} AS slot"
        " WHERE slot.job_id = jobs.id AND slot.remote_started = 1)"
    )


def cancel_queued(
    connection: sqlite3.Connection, job_id: str, reason: str, now: float
) -> Job:
    """queued -> cancelled, in the caller's transaction (SQLiteJobQueue.cancel)."""
    changed = connection.execute(
        """
        UPDATE jobs
        SET state = 'cancelled', finished_at = ?, last_activity_at = ?
        WHERE id = ? AND state = 'queued'
        """,
        (now, now, job_id),
    ).rowcount
    row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise QueueError(f"unknown job {job_id!r}")
    if changed != 1:
        raise QueueError(f"job {job_id} is {row['state']}; only a queued job can be cancelled")
    if _has_table(connection, "job_events"):
        connection.execute(
            """
            INSERT INTO job_events (
                job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
            ) VALUES (?, ?, ?, ?, ?, 'cancelled', ?, ?)
            """,
            (
                job_id,
                str(row["repo"]).lower(),
                row["ticket_id"],
                row["action"],
                row["recipient"],
                reason,
                now,
            ),
        )
    return _job(row, connection)


def retire_requeued(
    connection: sqlite3.Connection, job_id: str, reason: str, *, now: float
) -> str | None:
    """Cancel job_id, just put back in the queue in the caller's open
    transaction, when it is harness work that must not be claimable (#108).
    Returns the cancel's job_events detail, or None when it stays queued.

    Every write that returns a job to queued (a released claim, an unstarted
    requeue, a step whose answer was rejected, a T6 retry) calls this before
    it commits. A merged, done or abandoned ticket's job is cancelled
    `finished:<reason>`, so a finished ticket never regains claimable work. A step restore() copied
    running (RESTORED_CLAIM) and not held since is cancelled RESTORED, as
    restore() holds a queued step: the backup may predate its answer, and
    the dispatcher's next pass queues it again only if nothing answered it.
    """
    if not _has_table(connection, "ticket_state"):
        return None
    harness = "id = ? AND state = 'queued' AND recipient != 'grok'"
    finished_states = ", ".join("?" * len(job_detail.FINISHED_TICKET_STATES))
    finished = connection.execute(
        f"""
        SELECT 1 FROM jobs WHERE {harness}
          AND EXISTS (
            SELECT 1 FROM ticket_state
            WHERE ticket_state.repo = lower(jobs.repo)
              AND ticket_state.ticket_id = jobs.ticket_id
              AND ticket_state.workflow_state IN ({finished_states})
          )
        """,
        (job_id, *job_detail.FINISHED_TICKET_STATES),
    ).fetchone()
    if finished is not None:
        detail = f"finished:{reason}"
    elif connection.execute(
        f"SELECT 1 FROM jobs WHERE {harness}", (job_id,)
    ).fetchone() is not None and restored_claim(connection, job_id):
        detail = RESTORED
    elif (
        "stuck_reason" in _columns(connection, "ticket_state")
        and connection.execute(
            """
            SELECT 1 FROM jobs
            WHERE id = ? AND state = 'queued' AND action = 'stuck'
              AND EXISTS (
                SELECT 1 FROM ticket_state
                WHERE ticket_state.repo = lower(jobs.repo)
                  AND ticket_state.ticket_id = jobs.ticket_id
                  AND ticket_state.stuck = 1
                  AND ticket_state.stuck_reason = ?
              )
            """,
            (job_id, STOPPED_BY_APPROVER),
        ).fetchone()
        is not None
    ):
        detail = STOPPED_BY_APPROVER
    else:
        return None
    connection.execute(
        "UPDATE jobs SET state = 'cancelled', finished_at = ?, last_activity_at = ? "
        "WHERE id = ?",
        (now, now, job_id),
    )
    if _has_table(connection, "job_events"):
        connection.execute(
            """
            INSERT INTO job_events (
                job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
            )
            SELECT id, lower(repo), ticket_id, action, recipient, 'cancelled', ?, ?
            FROM jobs WHERE id = ?
            """,
            (detail, now, job_id),
        )
    return detail


def restored_claim(connection: sqlite3.Connection, job_id: str) -> bool:
    """True when restore() marked job_id RESTORED_CLAIM (copied running, or
    failed with T6 still to come) and no RESTORED hold has cancelled it since."""
    if not _has_table(connection, "job_events"):
        return False
    return connection.execute(
        """
        SELECT 1 FROM job_events AS mark
        WHERE mark.job_id = ? AND mark.event = ?
          AND NOT EXISTS (
            SELECT 1 FROM job_events AS hold
            WHERE hold.job_id = mark.job_id AND hold.event = 'cancelled'
              AND hold.detail = ? AND hold.id > mark.id
          )
        """,
        (job_id, RESTORED_CLAIM, RESTORED),
    ).fetchone() is not None


def ensure_ticket_state_table(connection: sqlite3.Connection) -> None:
    """Create ticket_state and add any missing columns, inside the caller's transaction."""
    connection.execute(
        f"""
        CREATE TABLE IF NOT EXISTS ticket_state (
            repo TEXT NOT NULL,
            ticket_id TEXT NOT NULL,
            gate_count INTEGER NOT NULL DEFAULT 0,
            stuck INTEGER NOT NULL DEFAULT 0,
            workflow_state {_WORKFLOW_STATE_COLUMN},
            review_round INTEGER NOT NULL DEFAULT 0,
            plan_gap_count INTEGER NOT NULL DEFAULT 0,
            plan_check_comment_id TEXT,
            paused_action TEXT,
            paused_ci_state TEXT,
            paused_evidence_state TEXT,
            paused_qa_state TEXT,
            paused_recipient TEXT,
            paused_head TEXT,
            paused_generation INTEGER,
            paused_question_id TEXT,
            paused_question_text TEXT,
            paused_plan_text TEXT,
            stuck_reason TEXT,
            stuck_source_comment_id TEXT,
            stuck_wake_job_id TEXT,
            stuck_since REAL,
            timeout_seconds INTEGER,
            generation INTEGER NOT NULL DEFAULT 1,
            cap_extra INTEGER NOT NULL DEFAULT 0,
            approved_head TEXT,
            approved_at REAL,
            approve_comment_id TEXT,
            update_failures INTEGER NOT NULL DEFAULT 0,
            update_from_head TEXT,
            update_failed_job TEXT,
            closed_at REAL,
            queue_hold_head TEXT,
            merged_head TEXT,
            PRIMARY KEY (repo, ticket_id)
        )
        """
    )
    present = _columns(connection, "ticket_state")
    for name, declaration in _TICKET_STATE_EXTRA_COLUMNS:
        if name not in present:
            connection.execute(f"ALTER TABLE ticket_state ADD COLUMN {name} {declaration}")


def is_stopped_by_approver(
    connection: sqlite3.Connection, repo: str, ticket_id: str
) -> bool:
    if not _has_table(connection, "ticket_state") or "stuck_reason" not in _columns(
        connection, "ticket_state"
    ):
        return False
    return (
        connection.execute(
            """
            SELECT 1 FROM ticket_state
            WHERE repo = ? AND ticket_id = ?
              AND stuck = 1 AND stuck_reason = ?
            """,
            (repo.lower(), ticket_id, STOPPED_BY_APPROVER),
        ).fetchone()
        is not None
    )


def stuck_wake_suppressed(connection: sqlite3.Connection, job: Job) -> bool:
    if job.request.action != "stuck":
        return False
    if is_stopped_by_approver(connection, job.request.repo, job.request.ticket_id):
        return True
    if not _has_table(connection, "jobs"):
        return False
    row = connection.execute(
        "SELECT state FROM jobs WHERE id = ?",
        (job.id,),
    ).fetchone()
    return row is not None and row["state"] == "cancelled"


def cancel_active_stuck_job(
    connection: sqlite3.Connection, job_id: str, reason: str, now: float
) -> bool:
    if not _has_table(connection, "jobs"):
        return False
    changed = connection.execute(
        """
        UPDATE jobs
        SET state = 'cancelled', finished_at = ?, last_activity_at = ?
        WHERE id = ? AND action = 'stuck' AND state IN ('queued', 'running')
        """,
        (now, now, job_id),
    ).rowcount
    if changed != 1:
        return False
    if _has_table(connection, "job_events"):
        connection.execute(
            """
            INSERT INTO job_events (
                job_id, repo, ticket_id, action, recipient, event, detail, recorded_at
            )
            SELECT id, lower(repo), ticket_id, action, recipient, 'cancelled', ?, ?
            FROM jobs WHERE id = ?
            """,
            (reason, now, job_id),
        )
    return True


def _retire_pending_stuck_wakes(
    connection: sqlite3.Connection,
    repo: str,
    ticket_id: str,
    detail: str,
    now: float,
) -> None:
    for wake in connection.execute(
        """
        SELECT id FROM jobs
        WHERE lower(repo) = ? AND ticket_id = ? AND action = 'stuck'
          AND state IN ('queued', 'running')
        """,
        (repo, ticket_id),
    ).fetchall():
        cancel_active_stuck_job(connection, str(wake["id"]), detail, now)
    if _has_table(connection, "driver_inbox"):
        undelivered = (
            "(status != 'posted' OR pull_state = 'queued')"
            if "pull_state" in _columns(connection, "driver_inbox")
            else "status != 'posted'"
        )
        connection.execute(
            f"""
            DELETE FROM driver_inbox
            WHERE {undelivered}
              AND job_id IN (
                SELECT id FROM jobs
                WHERE lower(repo) = ? AND ticket_id = ? AND action = 'stuck'
              )
            """,
            (repo, ticket_id),
        )


def ensure_ticket_index(connection: sqlite3.Connection) -> None:
    """Most reads of a ticket's jobs match lower(repo), which idx_jobs_repo_ticket
    cannot serve. ticket_id leads so a read of one repo's queued or running jobs
    keeps idx_jobs_state_recipient instead of walking the whole repo."""
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_ticket_lower_repo ON jobs(ticket_id, lower(repo))"
    )


def ensure_job_events_index(connection: sqlite3.Connection) -> None:
    """Serves the per-job event reads, such as the poller's unverified-handoff
    check, which would otherwise scan the whole table once for every done job."""
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_job_events_job_event ON job_events(job_id, event)"
    )


def _ensure_job_events(connection: sqlite3.Connection) -> None:
    """The dispatcher's job_events table (lib/dispatcher.py), for a database
    `orch job done` reaches before any poll made it."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS job_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            repo TEXT NOT NULL,
            ticket_id TEXT NOT NULL,
            action TEXT NOT NULL,
            recipient TEXT NOT NULL,
            event TEXT NOT NULL,
            detail TEXT NOT NULL,
            recorded_at REAL NOT NULL
        )
        """
    )
    ensure_job_events_index(connection)


def ensure_finished_index(connection: sqlite3.Connection) -> None:
    """Serves the poller's once-a-second read of jobs that just finished."""
    connection.execute("CREATE INDEX IF NOT EXISTS idx_jobs_finished_at ON jobs(finished_at)")


def refuse_cancelled(connection: sqlite3.Connection, job_id: str) -> None:
    row = connection.execute(
        "SELECT state FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    if row is not None and row["state"] == "cancelled":
        raise JobCancelledError(f"job {job_id} was cancelled")


def require_proof(connection: sqlite3.Connection, job_id: str, proof: Proof | None) -> None:
    """Refuse, in the caller's transaction, a proof that matches neither the
    running job's claim token nor its slot's run token (#96). None is an
    internal caller's write. A job that is not running is left to the write."""
    if proof is None:
        return
    row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None or row["state"] != "running":
        return
    _require_claim(connection, row, proof)


def require_proof_while_slot_held(
    connection: sqlite3.Connection, job_id: str, proof: Proof | None
) -> None:
    if proof is None or not _has_table(connection, SLOTS_TABLE):
        return
    row = connection.execute(
        f"SELECT jobs.* FROM jobs JOIN {SLOTS_TABLE} ON {SLOTS_TABLE}.job_id = jobs.id "
        "WHERE jobs.id = ?",
        (job_id,),
    ).fetchone()
    if row is not None:
        _require_claim(connection, row, proof)


def _require_claim(connection: sqlite3.Connection, row: sqlite3.Row, proof: Proof) -> None:
    job_id = row["id"]
    if job_token.matches(proof.token, row["claim_token_hash"]):
        return
    if _has_table(connection, SLOTS_TABLE) and "run_token_hash" in _columns(
        connection, SLOTS_TABLE
    ):
        slot = connection.execute(
            f"SELECT run_token_hash FROM {SLOTS_TABLE} WHERE job_id = ?", (job_id,)
        ).fetchone()
        if slot is not None and job_token.matches(proof.token, slot["run_token_hash"]):
            return
    raise ClaimProofError(
        f"job {job_id} is held by a claim this process's ORCH_JOB_PROOF does "
        "not prove (released and claimed again, or never this process's); nothing changed"
    )


def require_latest_claim(connection: sqlite3.Connection, job_id: str, proof: Proof | None) -> None:
    if proof is None:
        return
    row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is not None:
        _require_claim(connection, row, proof)


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(row[1])
        for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


JOB_ATTEMPTS = (1, 2)
QA_RECOVERY_ATTEMPT = 3


def _validate_request(request: JobRequest, *, recovery: bool = False) -> None:
    if not request.repo or not request.ticket_id or not request.source_comment_id:
        raise QueueError("repo, ticket_id and source_comment_id must not be empty")
    if request.action not in ACTIONS:
        raise QueueError(f"unknown action {request.action!r}")
    if request.recipient not in RECIPIENTS:
        raise QueueError(f"unknown recipient {request.recipient!r}")
    if request.timeout_seconds < 1:
        raise QueueError("timeout_seconds must be positive")
    if request.generation < 1:
        raise QueueError("generation must be positive")
    allowed = (*JOB_ATTEMPTS, QA_RECOVERY_ATTEMPT) if recovery and request.action == "qa" else JOB_ATTEMPTS
    if request.attempt not in allowed:
        raise QueueError(f"attempt must be one of {allowed}")


# QA dispatch stores qa.timeout_minutes * 60, which factory.md bounds to 5..120 minutes.
QA_TIMEOUTS = range(5 * 60, 120 * 60 + 1, 60)
QA_FALLBACK_TIMEOUT_SECONDS = QA_TIMEOUTS[-1]


def stored_timeout(action: str, value: object) -> int:
    """A QA job's stored budget outside QA_TIMEOUTS reads as the longest one; any other job's must be an integer."""
    if action != "qa":
        return int(value)
    return value if type(value) is int and value in QA_TIMEOUTS else QA_FALLBACK_TIMEOUT_SECONDS


def job_from_row(row: sqlite3.Row, connection: sqlite3.Connection) -> Job:
    return _job(row, connection)


def _job(row: sqlite3.Row, connection: sqlite3.Connection) -> Job:
    detail = job_detail.load_row(connection, str(row["id"]), row["detail"])
    request = JobRequest(
        repo=str(row["repo"]),
        ticket_id=str(row["ticket_id"]),
        action=str(row["action"]),
        recipient=str(row["recipient"]),
        source_comment_id=str(row["source_comment_id"]),
        timeout_seconds=stored_timeout(str(row["action"]), row["timeout_seconds"]),
        generation=int(row["generation"]),
        attempt=int(row["attempt"]),
        head=str(row["head"]) if row["head"] is not None else None,
        detail=str(detail) if detail is not None else None,
    )
    return Job(
        id=str(row["id"]),
        dedupe_key=str(row["dedupe_key"]),
        request=request,
        state=str(row["state"]),
        created_at=float(row["created_at"]),
        last_activity_at=float(row["last_activity_at"]),
        finished_at=(
            float(row["finished_at"]) if row["finished_at"] is not None else None
        ),
        handoff_comment_id=(
            str(row["handoff_comment_id"])
            if row["handoff_comment_id"] is not None
            else None
        ),
    )


_FULL_SHA = re.compile(r"[0-9a-f]{40}")


def _approval_in_force(connection: sqlite3.Connection, repo: str, ticket_id: str) -> str | None:
    """The handled APPROVE the ticket's completed ship still stands on, None once it waits for an OK or is reopened."""
    if not all(_has_table(connection, name) for name in ("handled_comments", "handoff_approvals", "ship_intents")):
        return None
    row = connection.execute(
        """
        SELECT ship.comment_id FROM ticket_state AS state
        LEFT JOIN handoff_approvals AS handoff
          ON handoff.repo = state.repo AND handoff.ticket_id = state.ticket_id
        JOIN ship_intents AS ship
          ON ship.repo = state.repo AND ship.ticket_id = state.ticket_id AND ship.status = 'completed'
         AND ship.comment_id = CASE
                WHEN state.workflow_state = 'handed-off' THEN handoff.comment_id
                WHEN state.workflow_state IN ('merge-queue', 'updating') AND state.queue_hold_head IS NULL
                THEN state.approve_comment_id
             END
        JOIN handled_comments AS handled
          ON handled.repo = ship.repo AND handled.ticket_id = ship.ticket_id AND handled.comment_id = ship.comment_id
        WHERE state.repo = ? AND state.ticket_id = ?
          AND handled.outcome NOT LIKE 'rejected-%' AND handled.outcome NOT LIKE 'superseded-%'
        """,
        (repo, ticket_id),
    ).fetchone()
    return None if row is None else str(row["comment_id"])


def factory_review_evidence(
    connection: sqlite3.Connection,
    *,
    ticket_id: str,
    pull_request: PullRequestSnapshot,
    comments: Sequence[Comment],
    read: ReadEnvelope,
    trusted_logins: Mapping[str, frozenset[str]],
    families: Mapping[str, str],
    native_reviews: Sequence[ReviewRecord] = (),
) -> tuple[PullRequestSnapshot, ReviewsSnapshot]:
    """The PR and review snapshots the dependency evaluator judges, with Factory's writers and verdicts added.

    trusted_logins maps a comment author to the bots it may speak for, and families a bot to its harness
    family. A verdict counts only as the handoff of its bot's one done review job on this PR, and never from a
    report-only evidence check. An APPROVE must also be unedited, not a qa-evidence check, at the job's exact
    head, with a recorded base and still in force. A REVISE or BLOCKED blocks without those.
    """
    from lib.dispatch.helpers import add_started_writers

    scope = (pull_request.repo.lower(), ticket_id)
    started: dict[str, list[dict[str, str]]] = {}
    add_started_writers(connection, *scope, started)
    writers = {f"{writer['harness']}-bot" for writer in started.get("writers", ())}
    in_force = _approval_in_force(connection, *scope)

    reviews = list(native_reviews)
    for comment in comments:
        try:
            fields = parse_comment(comment.body).as_dict()
        except HandoffError:
            continue
        bot = fields.get("from", "")
        if (
            fields["kind"] != "verdict"
            or fields.get("role") != "reviewer"
            or bot not in trusted_logins.get(comment.author, ())
        ):
            continue
        rows = connection.execute(
            "SELECT * FROM jobs WHERE lower(repo) = ? AND ticket_id = ? "
            "AND action = 'review' AND state = 'done' AND handoff_comment_id = ?",
            (*scope, comment.id),
        ).fetchall()
        if len(rows) != 1:
            continue
        request = _job(rows[0], connection).request
        detail = job_detail.as_object(request.detail) or {}
        if (
            f"{request.recipient}-bot" != bot
            or str(detail.get("pr_number")) != str(pull_request.number)
            or (detail.get("source"), detail.get("qa_gate")) == ("qa-evidence", "report")
        ):
            continue
        base = detail.get("base_sha")
        approved = fields["verdict"] == "APPROVE"
        if approved and (
            comment.edited_at is not None
            or "check" in fields
            or comment.id != in_force
            or fields["head"] != request.head
            or not _FULL_SHA.fullmatch(fields["head"])
            or not isinstance(base, str)
            or not _FULL_SHA.fullmatch(base)
        ):
            continue
        reviews.append(
            ReviewRecord(
                reviewer=bot,
                state="APPROVED" if approved else "CHANGES_REQUESTED",
                head_sha=request.head,
                base_sha=base if isinstance(base, str) else None,
                submitted_at=comment.created_at,
                reviewer_family=families.get(bot),
                trusted=True,
            )
        )
    return (
        replace(
            pull_request,
            writers=pull_request.writers | writers,
            writer_families=pull_request.writer_families | {families.get(bot, "") for bot in writers},
        ),
        ReviewsSnapshot(tuple(reviews), read),
    )
