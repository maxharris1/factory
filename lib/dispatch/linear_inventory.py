from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Literal

from lib.feeder_gates import Ref
from lib.followups import (
    LinearOpenInventoryConflict,
    LinearOpenInventoryState,
    OpenTicketRef,
)


class SQLiteLinearOpenInventoryStore:
    def __init__(self, connect: Callable[[], sqlite3.Connection]) -> None:
        self.connect = connect

    @staticmethod
    def _upsert_state(
        connection: sqlite3.Connection, state: LinearOpenInventoryState
    ) -> None:
        connection.execute(
            """
            INSERT INTO followup_linear_inventory (
                id, project_ids, phase, started_at, updated_at,
                after_cursor, pages, empty_pages, delta_since,
                delta_started_at, delta_after, delta_resumed, delta_rounds,
                delta_pages, delta_changed
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                project_ids = excluded.project_ids,
                phase = excluded.phase,
                started_at = excluded.started_at,
                updated_at = excluded.updated_at,
                after_cursor = excluded.after_cursor,
                pages = excluded.pages,
                empty_pages = excluded.empty_pages,
                delta_since = excluded.delta_since,
                delta_started_at = excluded.delta_started_at,
                delta_after = excluded.delta_after,
                delta_resumed = excluded.delta_resumed,
                delta_rounds = excluded.delta_rounds,
                delta_pages = excluded.delta_pages,
                delta_changed = excluded.delta_changed
            """,
            (
                json.dumps(list(state.project_ids)),
                state.phase,
                state.started_at,
                state.updated_at,
                state.after_cursor,
                state.pages,
                state.empty_pages,
                state.delta_since,
                state.delta_started_at,
                state.delta_after,
                1 if state.delta_resumed else 0,
                state.delta_rounds,
                state.delta_pages,
                1 if state.delta_changed else 0,
            ),
        )

    @staticmethod
    def _clear_tables(connection: sqlite3.Connection) -> None:
        connection.execute("DELETE FROM followup_linear_inventory")
        connection.execute("DELETE FROM followup_linear_inventory_tickets")
        connection.execute("DELETE FROM followup_linear_inventory_cursors")

    @staticmethod
    def _read_tickets(connection: sqlite3.Connection) -> tuple[OpenTicketRef, ...]:
        rows = connection.execute(
            """
            SELECT tracker, repo, ticket_key, body
            FROM followup_linear_inventory_tickets
            ORDER BY rowid
            """
        ).fetchall()
        return tuple(
            OpenTicketRef(
                Ref(str(row["tracker"]), str(row["repo"]), str(row["ticket_key"])),
                str(row["body"]),
            )
            for row in rows
        )

    @staticmethod
    def _find_duplicate_scan_ticket(
        connection: sqlite3.Connection,
        page_tickets: Mapping[Ref, OpenTicketRef],
    ) -> Ref | None:
        for ref in page_tickets:
            row = connection.execute(
                """
                SELECT 1 FROM followup_linear_inventory_tickets
                WHERE tracker = ? AND repo = ? AND ticket_key = ?
                LIMIT 1
                """,
                (ref.tracker, ref.repo, ref.key),
            ).fetchone()
            if row is not None:
                return ref
        return None

    @staticmethod
    def _check_delta_duplicates(
        connection: sqlite3.Connection,
        page_tickets: Mapping[Ref, OpenTicketRef],
        round_number: int,
    ) -> None:
        for ref in page_tickets:
            row = connection.execute(
                """
                SELECT delta_round FROM followup_linear_inventory_tickets
                WHERE tracker = ? AND repo = ? AND ticket_key = ?
                """,
                (ref.tracker, ref.repo, ref.key),
            ).fetchone()
            if row is not None and int(row["delta_round"]) == round_number:
                raise LinearOpenInventoryConflict(
                    f"Linear open issue {ref.key} is listed twice"
                )

    @staticmethod
    def _page_has_changes(
        connection: sqlite3.Connection,
        page_tickets: Mapping[Ref, OpenTicketRef],
    ) -> bool:
        for ref, ticket in page_tickets.items():
            row = connection.execute(
                """
                SELECT body FROM followup_linear_inventory_tickets
                WHERE tracker = ? AND repo = ? AND ticket_key = ?
                """,
                (ref.tracker, ref.repo, ref.key),
            ).fetchone()
            if row is None or str(row["body"]) != ticket.body:
                return True
        return False

    def load(self) -> LinearOpenInventoryState | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT project_ids, phase, started_at, updated_at,
                       after_cursor, pages, empty_pages, delta_since,
                       delta_started_at, delta_after, delta_resumed, delta_rounds,
                       delta_pages, delta_changed
                FROM followup_linear_inventory
                WHERE id = 1
                """
            ).fetchone()
        if row is None:
            return None
        try:
            raw_ids = json.loads(str(row["project_ids"]))
        except ValueError:
            return None
        if not isinstance(raw_ids, list) or not all(
            isinstance(item, str) for item in raw_ids
        ):
            return None
        phase = str(row["phase"])
        if phase not in ("scan", "delta"):
            return None
        return LinearOpenInventoryState(
            project_ids=tuple(raw_ids),
            phase="scan" if phase == "scan" else "delta",
            started_at=float(row["started_at"]),
            updated_at=float(row["updated_at"]),
            after_cursor=(
                None if row["after_cursor"] is None else str(row["after_cursor"])
            ),
            pages=int(row["pages"]),
            empty_pages=int(row["empty_pages"]),
            delta_since=(
                None if row["delta_since"] is None else float(row["delta_since"])
            ),
            delta_started_at=(
                None
                if row["delta_started_at"] is None
                else float(row["delta_started_at"])
            ),
            delta_after=(
                None if row["delta_after"] is None else str(row["delta_after"])
            ),
            delta_resumed=bool(int(row["delta_resumed"])),
            delta_rounds=int(row["delta_rounds"]),
            delta_pages=int(row["delta_pages"]),
            delta_changed=bool(int(row["delta_changed"])),
        )

    def clear(self) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._clear_tables(connection)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def has_cursor(self, phase: Literal["scan", "delta"], cursor: str) -> bool:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM followup_linear_inventory_cursors
                WHERE phase = ? AND cursor = ?
                LIMIT 1
                """,
                (phase, cursor),
            ).fetchone()
        return row is not None

    def delta_page_has_changes(
        self,
        page_tickets: Mapping[Ref, OpenTicketRef],
    ) -> bool:
        with self.connect() as connection:
            return self._page_has_changes(connection, page_tickets)

    def save_state(self, state: LinearOpenInventoryState) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._upsert_state(connection, state)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def save_scan_page(
        self,
        state: LinearOpenInventoryState,
        page_tickets: Mapping[Ref, OpenTicketRef],
        *,
        cursor: str | None = None,
    ) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                try:
                    connection.executemany(
                        """
                        INSERT INTO followup_linear_inventory_tickets (
                            tracker, repo, ticket_key, body, delta_round
                        ) VALUES (?, ?, ?, ?, 0)
                        """,
                        [
                            (ref.tracker, ref.repo, ref.key, ticket.body)
                            for ref, ticket in page_tickets.items()
                        ],
                    )
                except sqlite3.IntegrityError as exc:
                    connection.rollback()
                    dup = self._find_duplicate_scan_ticket(connection, page_tickets)
                    key = dup.key if dup is not None else "unknown"
                    raise LinearOpenInventoryConflict(
                        f"Linear open issue {key} is listed twice"
                    ) from exc
                if cursor is not None:
                    try:
                        connection.execute(
                            """
                            INSERT INTO followup_linear_inventory_cursors (phase, cursor)
                            VALUES ('scan', ?)
                            """,
                            (cursor,),
                        )
                    except sqlite3.IntegrityError as exc:
                        connection.rollback()
                        raise LinearOpenInventoryConflict(
                            "Linear open issues pagination has no valid endCursor"
                        ) from exc
                self._upsert_state(connection, state)
                connection.commit()
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise

    def save_delta_page(
        self,
        state: LinearOpenInventoryState,
        page_tickets: Mapping[Ref, OpenTicketRef],
        *,
        round_number: int,
        cursor: str | None = None,
        reset_cursors: bool = False,
        reset_changed: bool = False,
    ) -> bool:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._check_delta_duplicates(connection, page_tickets, round_number)
                changed = self._page_has_changes(connection, page_tickets)
                connection.executemany(
                    """
                    INSERT INTO followup_linear_inventory_tickets (
                        tracker, repo, ticket_key, body, delta_round
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(tracker, repo, ticket_key) DO UPDATE SET
                        body = excluded.body,
                        delta_round = excluded.delta_round
                    """,
                    [
                        (ref.tracker, ref.repo, ref.key, ticket.body, round_number)
                        for ref, ticket in page_tickets.items()
                    ],
                )
                if reset_cursors:
                    connection.execute(
                        "DELETE FROM followup_linear_inventory_cursors WHERE phase = 'delta'"
                    )
                elif cursor is not None:
                    try:
                        connection.execute(
                            """
                            INSERT INTO followup_linear_inventory_cursors (phase, cursor)
                            VALUES ('delta', ?)
                            """,
                            (cursor,),
                        )
                    except sqlite3.IntegrityError as exc:
                        connection.rollback()
                        raise LinearOpenInventoryConflict(
                            "Linear open issues pagination has no valid endCursor"
                        ) from exc
                persisted_state = (
                    replace(state, delta_changed=False)
                    if reset_changed
                    else replace(state, delta_changed=state.delta_changed or changed)
                )
                self._upsert_state(connection, persisted_state)
                connection.commit()
                return changed
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise

    def finish_scan(
        self,
        page_tickets: Mapping[Ref, OpenTicketRef],
    ) -> tuple[OpenTicketRef, ...]:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                try:
                    connection.executemany(
                        """
                        INSERT INTO followup_linear_inventory_tickets (
                            tracker, repo, ticket_key, body, delta_round
                        ) VALUES (?, ?, ?, ?, 0)
                        """,
                        [
                            (ref.tracker, ref.repo, ref.key, ticket.body)
                            for ref, ticket in page_tickets.items()
                        ],
                    )
                except sqlite3.IntegrityError as exc:
                    connection.rollback()
                    dup = self._find_duplicate_scan_ticket(connection, page_tickets)
                    key = dup.key if dup is not None else "unknown"
                    raise LinearOpenInventoryConflict(
                        f"Linear open issue {key} is listed twice"
                    ) from exc
                tickets = self._read_tickets(connection)
                self._clear_tables(connection)
                connection.commit()
                return tickets
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise

    def finish_delta(
        self,
        page_tickets: Mapping[Ref, OpenTicketRef],
        *,
        round_number: int,
    ) -> tuple[OpenTicketRef, ...]:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._check_delta_duplicates(connection, page_tickets, round_number)
                connection.executemany(
                    """
                    INSERT INTO followup_linear_inventory_tickets (
                        tracker, repo, ticket_key, body, delta_round
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(tracker, repo, ticket_key) DO UPDATE SET
                        body = excluded.body,
                        delta_round = excluded.delta_round
                    """,
                    [
                        (ref.tracker, ref.repo, ref.key, ticket.body, round_number)
                        for ref, ticket in page_tickets.items()
                    ],
                )
                tickets = self._read_tickets(connection)
                self._clear_tables(connection)
                connection.commit()
                return tickets
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise
