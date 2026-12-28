"""Whose tickets the poll works on in a shared repo, and letting one go (lib/ownership.py)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Protocol, runtime_checkable

from lib import attention, ownership
from lib.dispatch.constants import FINISHED_STATES, HANDED_OFF_EXTERNALLY, OK_COVERED_STATES
from lib.dispatch.types import PollSource, TrackedTicket
from lib.orch_yml import Project
from lib.ownership import Marker, Owned
from lib.queue import SQLiteJobQueue

GOODBYE_MARKER = "<!-- factory-let-go: {slug} {claimed:.0f} -->"
UNTRACKED_CHECK_SECONDS = 600.0
TAKEOVER_SECONDS = 600.0
UNREADABLE_SECONDS = 86_400.0
STOPPED_NOTICE_SECONDS = 3 * 86_400.0
# Its build is over: whoever is assigned from here on reviews it.
SETTLED_STATES = frozenset({*OK_COVERED_STATES, *FINISHED_STATES, HANDED_OFF_EXTERNALLY, "ship", "waiting-external"})


def _goodbye(row: Owned, marker: str) -> str:
    return (
        f"{marker}\n"
        f"This ticket is no longer assigned to anyone `{row.slug}`'s Factory works for, so that Factory has "
        "stopped here. What it pushed is on this branch.\n\n"
        "To go on from it with another Factory, run there: "
        f"`orch ownership takeover {row.repo} {row.issue}`"
    )


@runtime_checkable
class OwnershipPort(Protocol):
    @property
    def wake_routes(self) -> Mapping[str, Project]: ...

    def record_poll_exception(
        self, repo: str, ticket_id: str, exc: BaseException, *, prefix: str = ""
    ) -> None: ...

    def flag_attention(self, repo: str, ticket_id: str, reason: str, detail: str) -> None: ...

    def clear_attention(self, repo: str, ticket_id: str, reason: str) -> None: ...


class TicketOwnership:
    def __init__(
        self,
        *,
        queue: SQLiteJobQueue,
        connect: Callable[[], sqlite3.Connection],
        log: Callable[[str], None] | None,
        slug: str | None,
        port: OwnershipPort,
    ) -> None:
        self.queue = queue
        self.connect = connect
        self.log = log
        self.slug = slug
        self.port = port
        self._source: PollSource | None = None
        self._untracked_checked: dict[tuple[str, str], float] = {}

    def sync(self, source: PollSource) -> None:
        """Before any work: note which repos are shared and tell the person what they must settle."""
        self._source = source
        shared = {repo: project for repo, project in self.port.wake_routes.items() if project.shared_repo}
        with self.connect() as connection:
            if not shared and not ownership.shared_repos(connection):
                return
            connection.execute("BEGIN IMMEDIATE")
            now = self.queue.now()
            slug = self.slug or ownership.NO_OWNER
            fault = ownership.bind(connection, slug, now)
            ownership.activate(
                connection, slug,
                {repo: "linear" if project.linear_project_ids else "github" for repo, project in shared.items()}, now,
            )
            connection.execute(  # a handed-off ticket is seldom read, so not where it is read
                f"UPDATE {ownership.TABLE} SET settled_at = ? WHERE settled_at IS NULL AND EXISTS ("
                "SELECT 1 FROM ticket_state AS ticket WHERE ticket.repo = owned_tickets.repo "
                "AND ticket.ticket_id = owned_tickets.ticket_id "
                f"AND ticket.workflow_state IN ({','.join('?' * len(SETTLED_STATES))}))",
                (now, *sorted(SETTLED_STATES)),
            )
            self._drop_old_notices(connection, shared, now)
            waiting: dict[str, int] = {}
            for row in ownership.rows(connection, states=(ownership.UNCONFIRMED,)):
                waiting[row.repo] = waiting.get(row.repo, 0) + 1
            flags = {}
            for repo in shared:
                if fault is not None:
                    flags[(repo, "ownership", attention.OWNERSHIP_DATABASE)] = f"nothing runs in this repo: {fault}"
                elif count := waiting.get(repo):
                    flags[(repo, "ownership", attention.OWNERSHIP_UNCONFIRMED)] = (
                        f"{count} open ticket(s) from before this repo was shared; run orch ownership seed"
                    )
            attention.sync(
                connection, (attention.OWNERSHIP_DATABASE, attention.OWNERSHIP_UNCONFIRMED), self.port.wake_routes, flags, now
            )
            connection.commit()
        if fault is None and shared:
            self._let_go_untracked(source, shared)

    def _drop_old_notices(self, connection: sqlite3.Connection, shared: dict[str, Project], now: float) -> None:
        reasons = (attention.TICKET_NOT_OURS, attention.TICKET_STOPPED)
        held = {
            (row.repo, row.ticket_id): row.state == ownership.HANDING_OFF or row.note in (ownership.HELD, ownership.TAKING)
            for row in ownership.rows(connection, states=(*ownership.ACTIVE, ownership.HANDING_OFF))
        }
        tracked = {
            (str(row[0]).lower(), str(row[1]))
            for row in connection.execute("SELECT repo, ticket_id FROM tracked_tickets")
        }
        for repo, ticket_id, reason, raised_at in connection.execute(
            "SELECT repo, ticket_id, reason, raised_at FROM needs_attention WHERE reason IN (?, ?)", reasons
        ).fetchall():
            key = (repo, ticket_id)
            over = reason == attention.TICKET_STOPPED and (
                not held[key] or key not in tracked if key in held else now - raised_at > STOPPED_NOTICE_SECONDS
            )
            if over or repo not in shared:
                connection.execute(
                    "DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ?", (*key, reason)
                )

    def _shared_project(self, repo: str) -> Project | None:
        project = self.port.wake_routes.get(repo.lower())
        return project if project is not None and project.shared_repo else None

    def ours_to_track(self, repo: str, ticket_id: str) -> bool:
        if self._shared_project(repo) is None:
            return True
        with self.connect() as connection:
            row = ownership.by_ticket(connection, repo, ticket_id)
            return row is not None and row.active and ownership.binding_fault(connection, self.slug) is None

    def not_ours(self, ticket: TrackedTicket) -> bool:
        """True when nothing may be done for the ticket now; a ticket that was reassigned is let
        go on the way, once its running job has ended."""
        project = self._shared_project(ticket.repo)
        if project is None:
            return False
        key = (ticket.repo.lower(), ticket.ticket_id)
        with self.connect() as connection:
            row = ownership.by_ticket(connection, *key)
            fault = ownership.binding_fault(connection, self.slug)
        if row is None or row.state == ownership.RELEASED or fault is not None or self.slug is None:
            return True
        if row.note == ownership.TAKING:
            if self.queue.now() - row.changed_at > TAKEOVER_SECONDS:
                self._tell(row, f"its takeover did not finish; run orch ownership takeover {row.repo} {row.issue} again")
            return True
        over = ticket.merged or ticket.closed
        if over and row.settled_at is None:
            row = self._set_owned(row, settled_at=self.queue.now())
        foreign, found = ownership.foreign_marker(ticket.pr_body, self.slug), ownership.markers(ticket.pr_body)
        if foreign is not None and row.active and Marker(self.slug) in found:
            self._hold(row, f"{foreign}; leave one there, or run orch ownership takeover {row.repo} {row.issue}")
            return True
        if foreign is not None and not (
            row.state == ownership.HANDING_OFF and found == {Marker(ownership.NO_OWNER, row.slug)}
        ):
            self.release(row, foreign)
            self.port.flag_attention(ticket.repo, ticket.ticket_id, attention.TICKET_STOPPED, f"stopped: {foreign}")
            return True
        ours = self.assigned_here(project, ticket.assignees)
        if row.state == ownership.HANDING_OFF:
            if ours is None and foreign is None:
                if self.queue.now() - row.changed_at > UNREADABLE_SECONDS:
                    self._tell(row, "it was reassigned, and whom it is assigned to now cannot be read")
                return True
            if not ours or foreign is not None:
                self._finish_letting_go(row, ticket.pr_number)
                return True
            row = self._take_back(row)
        elif row.state == ownership.OWNED and ours is False and row.settled_at is None:
            row = self._set_owned(row, state=ownership.HANDING_OFF, note="reassigned")
            if self.log is not None:
                self.log(f"letting go of {ticket.repo}#{ticket.ticket_id}: it is assigned to someone else")
            self._finish_letting_go(row, ticket.pr_number)
            return True
        if row.state == ownership.UNCONFIRMED or over or ticket.pr_number is None:
            self._unhold(row)
        return row.state == ownership.OWNED and not over and not self._keep_marked(ticket, row)

    def _take_back(self, row: Owned) -> Owned:
        """It was assigned back before it was let go."""
        state = ownership.UNCONFIRMED if row.source == "activation" else ownership.OWNED
        return self._set_owned(row, state=state, note=None)

    def _hold(self, row: Owned, why: str) -> None:
        """Start nothing new for the ticket until a person settled its pull request."""
        if row.note != ownership.HELD and row.ticket_id is not None:
            self._set_owned(row, note=ownership.HELD)
            self._tell(row, why)

    def _tell(self, row: Owned, why: str) -> None:
        if row.ticket_id is None:
            return
        with self.connect() as connection:
            told = connection.execute(
                "SELECT 1 FROM needs_attention WHERE repo = ? AND ticket_id = ? AND reason = ? AND detail = ?",
                (row.repo, row.ticket_id, attention.TICKET_STOPPED, f"waiting: {why}"),
            ).fetchone()
        if told is None:
            self.port.flag_attention(row.repo, row.ticket_id, attention.TICKET_STOPPED, f"waiting: {why}")

    def _unhold(self, row: Owned) -> None:
        if row.note == ownership.HELD and row.ticket_id is not None:
            self._set_owned(row, note=None)
            self.port.clear_attention(row.repo, row.ticket_id, attention.TICKET_STOPPED)

    def assigned_here(self, project: Project, assignees: tuple[str, ...] | None) -> bool | None:
        """None when it could not be read."""
        if assignees is None:
            return None
        if project.linear_project_ids:
            takers = frozenset().union(*(project.linear_takers(item) or () for item in project.linear_project_ids))
        else:
            takers = project.github_takers or frozenset()
            assignees = tuple(login.lower() for login in assignees)
        return bool(takers.intersection(assignees))

    def _keep_marked(self, ticket: TrackedTicket, row: Owned) -> bool:
        """The ticket's pull request is the recorded one, or one this Factory opened, and says it
        is ours. False when it may be somebody else's."""
        if ticket.pr_number is None or ticket.pr_body is None:
            return True
        recorded, slug = row.pr_number == ticket.pr_number, row.slug
        marked = ownership.markers(ticket.pr_body) == {Marker(slug)}
        source = self._source
        if source is None or not hasattr(source, "mark_owner"):
            return recorded or marked
        if not recorded:
            author, _ = source.pull_owner_facts(ticket.repo, int(ticket.pr_number))
            if author.lower() != source.github.own_login().lower() or not (marked or self._built_here(row)):
                self._hold(
                    row, f"PR #{ticket.pr_number} on its branch is {author}'s; "
                    f"orch ownership takeover {row.repo} {row.issue} builds on it"
                )
                return False
            row = self._set_owned(row, pr_number=ticket.pr_number)
        self._unhold(row)
        if not marked:
            source.mark_owner(ticket.repo, int(ticket.pr_number), slug)
        return True

    def _built_here(self, row: Owned) -> bool:
        """Whether a build ran since the ticket is ours and has no pull request recorded: a builder
        may open one itself, without a marker."""
        if row.pr_number is not None:
            return False
        with self.connect() as connection:
            return connection.execute(
                "SELECT 1 FROM jobs WHERE lower(repo) = ? AND ticket_id = ? AND action IN ('build', 'fix') AND ("
                "state IN ('running', 'done', 'failed') OR claim_token_hash IS NOT NULL) "
                "AND COALESCE(finished_at, last_activity_at) >= ?", (row.repo, row.ticket_id, row.claimed_at),
            ).fetchone() is not None

    def _set_owned(self, row: Owned, **values: object) -> Owned:
        with self.connect() as connection:
            ownership.update(connection, row, self.queue.now(), **values)
        return replace(row, **values)  # type: ignore[arg-type]

    def _finish_letting_go(self, row: Owned, pr_number: str | None) -> None:
        """Say goodbye and release the ticket, unless a job of it still runs: that one finishes
        first. A pull request that is neither recorded nor marked as ours gets no goodbye."""
        with self.connect() as connection:
            if connection.execute(
                "SELECT 1 FROM jobs WHERE lower(repo) = ? AND ticket_id = ? AND state = 'running' "
                "AND recipient != 'grok'",
                (row.repo, row.ticket_id),
            ).fetchone():
                return
        source, number = self._source, pr_number or row.pr_number
        if number is not None:
            if source is None or not hasattr(source, "let_go"):
                return
            if number != row.pr_number:
                _, body = source.pull_owner_facts(row.repo, int(number))
                if ownership.markers(body) == {Marker(row.slug)}:
                    row = self._set_owned(row, pr_number=number)
                else:
                    number = None
        if number is not None:
            marker = GOODBYE_MARKER.format(slug=row.slug, claimed=row.claimed_at)
            source.let_go(row.repo, int(number), row.slug, _goodbye(row, marker), marker)
        self.release(row, "reassigned")

    def release(self, row: Owned, note: str) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            ownership.update(connection, row, self.queue.now(), state=ownership.RELEASED, note=note)
            if row.ticket_id is not None:
                self.cancel_queued(connection, row.repo, row.ticket_id)
            connection.commit()
        if self.log is not None:
            self.log(f"let go of {row.repo}#{row.issue}: {note}")

    def cancel_queued(self, connection: sqlite3.Connection, repo: str, ticket_id: str) -> None:
        for (job_id,) in connection.execute(
            "SELECT id FROM jobs WHERE lower(repo) = ? AND ticket_id = ? AND state = 'queued'", (repo, ticket_id)
        ).fetchall():
            self.queue.cancel(str(job_id), "ticket let go", connection=connection)
        connection.execute("DELETE FROM needs_attention WHERE repo = ? AND ticket_id = ?", (repo, ticket_id))

    def _let_go_untracked(self, source: PollSource, shared: dict[str, Project]) -> None:
        """A ticket taken but not tracked yet has no tracked read to show that it was reassigned."""
        read = getattr(source, "ticket_assignees", None)
        if read is None:
            return
        now = self.queue.now()
        with self.connect() as connection:
            tracked = {
                (str(row[0]).lower(), str(row[1]))
                for row in connection.execute("SELECT repo, ticket_id FROM tracked_tickets")
            }
            over: set[tuple[str, str]] = set()
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'feeder_items'").fetchone():
                over = {
                    (str(row[0]), str(row[1])) for row in connection.execute(
                        "SELECT repo, issue FROM feeder_items WHERE state IN ('closed', 'abandoned')"
                    )
                }
            rows = ownership.rows(connection, states=(ownership.OWNED, ownership.HANDING_OFF))
        for row in rows:
            project, key = shared.get(row.repo), (row.repo, row.issue)
            if project is None or key in over or (row.repo, row.ticket_id) in tracked or row.settled_at is not None:
                continue
            if now - self._untracked_checked.get(key, -UNTRACKED_CHECK_SECONDS) < UNTRACKED_CHECK_SECONDS:
                continue
            self._untracked_checked[key] = now
            try:
                ours = self.assigned_here(project, read(row.repo, row.issue, row.linear_id))
                if ours is False:
                    self._finish_letting_go(
                        self._set_owned(row, state=ownership.HANDING_OFF, note="reassigned"), None
                    )
                elif ours and row.state == ownership.HANDING_OFF:
                    self._take_back(row)
            except Exception as exc:
                self.port.record_poll_exception(row.repo, row.issue, exc, prefix="let-go:")
