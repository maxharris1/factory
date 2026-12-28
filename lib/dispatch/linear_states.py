from __future__ import annotations

import sqlite3
import sys
from collections.abc import Callable, Container, Mapping
from typing import Literal, Protocol, runtime_checkable

from lib import ownership
from lib.dispatch.constants import HANDED_OFF_EXTERNALLY, SETTLE_CLEARS, TERMINAL_STATES
from lib.dispatch.rebase import newest_rebase
from lib.dispatch.transitions import write_workflow_state
from lib.dispatch.types import (
    LinearState,
    LinearStateRead,
    PollSource,
    ReviewActions,
    TicketRef,
    TrackedTicket,
)
from lib.max_actions import past_go
from lib.queue import SQLiteJobQueue, held_repos

LinearMove = Literal["hand-off", "resume", "done", "canceled"]

HANDOFF_SOURCES = frozenset(
    {
        "planning",
        "plan-check",
        "building",
        "review",
        "fixing",
        "capped",
        "blocked",
        "waiting-max",
        "awaiting-ok",
        "stuck",
    }
)


def linear_move(
    workflow_state: str | None,
    stuck: bool,
    paused_action: str | None,
    linear: LinearState,
    processed: bool,
    hold: str | None = None,
) -> LinearMove | None:
    if not past_go(workflow_state, paused_action) or workflow_state in TERMINAL_STATES:
        return None
    if linear.type == "canceled":
        return "canceled"
    if linear.type == "completed":
        return "done"
    if workflow_state == HANDED_OFF_EXTERNALLY:
        return "resume" if linear.type == "started" and not linear.handoff else None
    if hold is not None or not linear.handoff or workflow_state not in HANDOFF_SOURCES:
        return None
    if workflow_state == "building" and not stuck and not processed:
        return None
    return "hand-off"


@runtime_checkable
class LinearStatesPort(Protocol):
    @property
    def _polled(self) -> Mapping[tuple[str, str], TrackedTicket]: ...

    @property
    def _fresh_reader(self) -> Callable[[TicketRef], TrackedTicket | None] | None: ...

    def _review_actions(self, ticket: TrackedTicket) -> ReviewActions: ...

    def _enter_merged(
        self,
        connection: sqlite3.Connection,
        repo: str,
        ticket_id: str,
        reason: str,
        *,
        merged_head: str | None = None,
        changed_lines: int | None = None,
        ticket: TrackedTicket | None = None,
    ) -> bool: ...

    def _settle(
        self,
        repo: str,
        ticket_id: str,
        reason: str,
        write: Callable[[sqlite3.Connection], bool],
    ) -> bool: ...

    def record_poll_exception(
        self, repo: str, ticket_id: str, exc: BaseException, *, prefix: str = ""
    ) -> None: ...

    def flag_attention(self, repo: str, ticket_id: str, reason: str, detail: str) -> None: ...


class LinearStates:
    def __init__(
        self,
        *,
        queue: SQLiteJobQueue,
        connect: Callable[[], sqlite3.Connection],
        log: Callable[[str], None] | None,
        port: LinearStatesPort,
    ) -> None:
        self.queue = queue
        self.connect = connect
        self.log = log
        self.port = port
        self.fresh: dict[tuple[str, str], LinearState] = {}

    def read(self, source: PollSource) -> None:
        self.fresh = {}
        reader = getattr(source, "linear_states", None)
        if reader is None:
            return
        refs = self._state_refs()
        if not refs:
            return
        try:
            read: LinearStateRead | None = reader(refs)
        except Exception as exc:
            reason = type(exc).__name__
            read = LinearStateRead({}, {ref.ticket_id: reason for ref in refs})
        if read is None:
            return
        now = self.queue.now()
        started: list[tuple[str, str, str]] = []
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for ref in refs:
                key = (ref.repo.lower(), ref.ticket_id)
                state = read.states.get(ref.ticket_id)
                if state is not None:
                    connection.execute(
                        """
                        INSERT INTO linear_states (
                            repo, ticket_id, state_name, state_type, read_at, read_error
                        ) VALUES (?, ?, ?, ?, ?, NULL)
                        ON CONFLICT (repo, ticket_id) DO UPDATE SET
                            state_name = excluded.state_name,
                            state_type = excluded.state_type,
                            read_at = excluded.read_at,
                            read_error = NULL
                        """,
                        (*key, state.name, state.type, now),
                    )
                    self.fresh[key] = state
                    continue
                error = read.errors.get(ref.ticket_id)
                if error is None:
                    continue
                if connection.execute(
                    """
                    INSERT INTO linear_states (repo, ticket_id, read_error)
                    VALUES (?, ?, ?)
                    ON CONFLICT (repo, ticket_id) DO UPDATE SET
                        read_error = excluded.read_error
                    WHERE linear_states.read_error IS NULL
                    """,
                    (*key, error),
                ).rowcount:
                    started.append((*key, error))
                    connection.execute(
                        """
                        INSERT INTO poll_errors (repo, ticket_id, error, recorded_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (*key, f"linear-state:{error}", now),
                    )
            connection.commit()
        for repo, ticket_id, error in started:
            print(
                f"orch poll: {repo} {ticket_id} Linear state read failed: {error}",
                file=sys.stderr,
                flush=True,
            )

    def _state_refs(self) -> tuple[TicketRef, ...]:
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT tracked.repo, tracked.ticket_id
                FROM tracked_tickets AS tracked
                LEFT JOIN ticket_state AS state
                  ON state.repo = tracked.repo AND state.ticket_id = tracked.ticket_id
                WHERE tracked.tracker = 'linear'
                  AND COALESCE(state.workflow_state, '') NOT IN
                      ({", ".join("?" for _ in TERMINAL_STATES)})
                ORDER BY tracked.repo, tracked.ticket_id
                """,
                tuple(sorted(TERMINAL_STATES)),
            ).fetchall()
            held = held_repos(connection)
            blocked = ownership.Blocked(connection)
        return tuple(
            TicketRef(repo=str(row["repo"]), ticket_id=str(row["ticket_id"]), tracker="linear")
            for row in rows
            if str(row["repo"]).lower() not in held
            and not blocked(str(row["repo"]), str(row["ticket_id"]))
        )

    def apply_moves(self, only: Container[tuple[str, str]] | None = None) -> None:
        moves: dict[LinearMove, Callable[[str, str, str, bool], bool]] = {
            "hand-off": self._hand_off_externally,
            "resume": self._resume_external,
            "done": self._linear_done,
            "canceled": self._linear_canceled,
        }
        for (repo, ticket_id), linear in sorted(self.fresh.items()):
            if only is not None and (repo, ticket_id) not in only:
                continue
            with self.connect() as connection:
                row = connection.execute(
                    """
                    SELECT workflow_state, stuck, paused_action, reopen_hold FROM ticket_state
                    WHERE repo = ? AND ticket_id = ?
                    """,
                    (repo, ticket_id),
                ).fetchone()
                rebasing = row is not None and newest_rebase(connection, (repo, ticket_id)) is not None
            if row is None:
                continue
            state, stuck = row["workflow_state"], bool(row["stuck"])
            move = linear_move(
                state,
                stuck,
                row["paused_action"],
                linear,
                (repo, ticket_id) in self.port._polled,
                row["reopen_hold"] or ("rebase" if rebasing else None),
            )
            if move is None:
                continue
            try:
                moved = moves[move](repo, ticket_id, state, stuck)
            except Exception as exc:
                self.port.record_poll_exception(repo, ticket_id, exc, prefix="linear-move:")
                continue
            if moved and self.log is not None:
                self.log(f"linear {move}: {repo}#{ticket_id} ({linear.name})")

    def reopen(self, ticket: TrackedTicket) -> None:
        try:
            note = self.port._review_actions(ticket).reopen_linear(ticket)
        except Exception as exc:
            self.port.record_poll_exception(
                ticket.repo, ticket.ticket_id, exc, prefix="linear-reopen:"
            )
            self.port.flag_attention(
                ticket.repo,
                ticket.ticket_id,
                "linear-reopen-failed",
                f"{type(exc).__name__}: {exc}",
            )
            return
        if note is not None:
            self.port.flag_attention(ticket.repo, ticket.ticket_id, "linear-not-reopened", note)

    def _hand_off_externally(
        self, repo: str, ticket_id: str, state: str, stuck: bool
    ) -> bool:
        now = self.queue.now()
        return self.port._settle(
            repo,
            ticket_id,
            HANDED_OFF_EXTERNALLY,
            lambda connection: write_workflow_state(
                connection,
                repo,
                ticket_id,
                HANDED_OFF_EXTERNALLY,
                source="linear-handoff",
                at=now,
                also={
                    "stuck": 0,
                    "external_from_state": state,
                    "external_from_stuck": int(stuck),
                    "external_at": now,
                },
                guard="workflow_state = ? AND stuck = ?",
                guard_args=(state, int(stuck)),
            ),
        )

    def _resume_external(
        self, repo: str, ticket_id: str, state: str, stuck: bool
    ) -> bool:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT external_from_state, external_from_stuck FROM ticket_state
                WHERE repo = ? AND ticket_id = ?
                """,
                (repo, ticket_id),
            ).fetchone()
            if row is None or row["external_from_state"] is None:
                connection.rollback()
                return False
            resumed = write_workflow_state(
                connection,
                repo,
                ticket_id,
                str(row["external_from_state"]),
                source="linear-resume",
                at=self.queue.now(),
                also={
                    "stuck": int(row["external_from_stuck"] or 0),
                    "external_from_state": None,
                    "external_from_stuck": None,
                    "external_at": None,
                },
                guard="workflow_state = ?",
                guard_args=(HANDED_OFF_EXTERNALLY,),
            )
            connection.commit()
        return resumed

    def _linear_done(self, repo: str, ticket_id: str, state: str, stuck: bool) -> bool:
        reader = self.port._fresh_reader
        ticket = None
        merged = False
        if reader is not None:
            ticket = reader(
                TicketRef(repo=repo, ticket_id=ticket_id, tracker="linear", allow_merged=True)
            )
            merged = ticket is not None and bool(ticket.merged)
        if merged:
            with self.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                entered = self.port._enter_merged(
                    connection,
                    repo,
                    ticket_id,
                    "linear-done",
                    merged_head=ticket.current_head if ticket is not None else None,
                    changed_lines=ticket.changed_lines if ticket is not None else None,
                    ticket=ticket,
                )
                connection.commit()
            return entered
        return self.port._settle(
            repo,
            ticket_id,
            "linear-done",
            lambda connection: write_workflow_state(
                connection,
                repo,
                ticket_id,
                "done",
                source="linear-done",
                at=self.queue.now(),
                also=SETTLE_CLEARS,
                guard="workflow_state = ?",
                guard_args=(state,),
            ),
        )

    def _linear_canceled(
        self, repo: str, ticket_id: str, state: str, stuck: bool
    ) -> bool:
        closed_at = self.fresh[(repo, ticket_id)].closed_at
        return self.port._settle(
            repo,
            ticket_id,
            "linear-canceled",
            lambda connection: write_workflow_state(
                connection,
                repo,
                ticket_id,
                "abandoned",
                source="linear-canceled",
                at=self.queue.now(),
                also={**SETTLE_CLEARS, "closed_at": closed_at},
                guard="workflow_state = ?",
                guard_args=(state,),
            ),
        )
