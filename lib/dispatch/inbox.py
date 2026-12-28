from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Mapping
from typing import Protocol, runtime_checkable

from lib.dispatch.errors_text import poll_error_text
from lib.dispatch.types import ForeignTicketError, IssueComments, ReviewActions, TrackedTicket
from lib.orch_yml import DriverInbox, Project
from lib.orchestrator_pull import delete_stopped_stuck_wakes, enqueue_pull_wake
from lib.pr_title import SOURCES_TABLE
from lib.queue import (
    STOPPED_BY_APPROVER,
    Job,
    SQLiteJobQueue,
    cancel_active_stuck_job,
    stuck_wake_suppressed,
)
from lib.schema import AUT0_REPO

DRAIN_LIMIT = 10
DETAIL_LIMIT = 1500
_URL = re.compile(r"https://[^\s<>()\[\]`]+")
_LINEAR_SLUG = re.compile(r"^(https://linear\.app/[^/]+/issue/[A-Za-z0-9-]+)(?:/[^#]*)?(#.*)?$")


def inbox_marker(job_id: str) -> str:
    return f"<!-- orch:inbox job={job_id} -->"


@runtime_checkable
class InboxPort(Protocol):
    @property
    def wake_routes(self) -> Mapping[str, Project]: ...

    @property
    def review_actions(self) -> ReviewActions | Mapping[str, ReviewActions]: ...

    @property
    def _polled(self) -> Mapping[tuple[str, str], TrackedTicket]: ...

    def record_poll_exception(
        self, repo: str, ticket_id: str, exc: BaseException, *, prefix: str = ""
    ) -> None: ...


class InboxCoordinator:
    def __init__(
        self,
        *,
        queue: SQLiteJobQueue,
        connect: Callable[[], sqlite3.Connection],
        port: InboxPort,
    ) -> None:
        self.queue = queue
        self.connect = connect
        self.port = port

    def wake_route(self, job: Job) -> Project | None:
        return self.port.wake_routes.get(job.request.repo.lower())

    def queue_post(self, job: Job, inbox: DriverInbox) -> bool:
        body = self._body(job, inbox)
        now = self.queue.now()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if stuck_wake_suppressed(connection, job):
                cancel_active_stuck_job(connection, job.id, STOPPED_BY_APPROVER, now)
                connection.commit()
                return False
            connection.execute(
                """
                INSERT OR IGNORE INTO driver_inbox (
                    job_id, inbox_repo, inbox_number, body, status, created_at
                ) VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (job.id, inbox.repo, inbox.number, body, now),
            )
            connection.commit()
        return True

    def queue_pull_wake(
        self, job: Job, logical_key: str, inbox: DriverInbox | None = None
    ) -> bool:
        body = self._body(job, inbox) if inbox is not None else ""
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            queued = enqueue_pull_wake(
                connection,
                job,
                logical_key,
                now=self.queue.now(),
                inbox=inbox,
                body=body,
            )
            connection.commit()
        return queued

    def _body(self, job: Job, inbox: DriverInbox) -> str:
        request = job.request
        try:
            parsed = json.loads(request.detail or "")
        except json.JSONDecodeError:
            parsed = request.detail
        link = parsed.get("link") if isinstance(parsed, dict) else None
        cause = link if isinstance(link, str) and _URL.fullmatch(link) else "unknown"
        if request.repo.lower() == AUT0_REPO:
            cause = _LINEAR_SLUG.sub(r"\1\2", cause)
            detail = "(left out: Aut0 wakes carry IDs and links only)"
        elif request.repo.lower() != inbox.repo.lower():
            cause = _LINEAR_SLUG.sub(r"\1\2", cause)
            detail = "(left out: wake from another repo)"
        else:
            detail = _detail_text(parsed)
        reference = (
            f"Brief: orch qa upkeep-show {request.ticket_id}"
            if request.action == "verify-upkeep"
            else f"PR: {self._pr_link(request.repo, request.ticket_id)}"
        )
        return "\n".join(
            (
                f"**Wake: {request.action}** on {request.repo} {request.ticket_id}",
                reference,
                f"Cause: {cause}",
                f"Detail: {detail}",
                inbox_marker(job.id),
            )
        )

    def _pr_link(self, repo: str, ticket_id: str) -> str:
        number: str | None = ticket_id if ticket_id.isdigit() else None
        if number is None:
            ticket = self.port._polled.get((repo.lower(), ticket_id))
            number = ticket.pr_number if ticket is not None else None
        if number is None:
            with self.connect() as connection:
                row = connection.execute(
                    f"SELECT pr_number FROM {SOURCES_TABLE} WHERE repo = ? AND ticket_id = ?",
                    (repo.casefold(), ticket_id),
                ).fetchone()
            number = row["pr_number"] if row is not None else None
        if number is None or not str(number).isdigit():
            return "unknown"
        return f"https://github.com/{repo}/pull/{number}"

    def drain(self) -> None:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT job_id, inbox_repo, inbox_number, body, status FROM driver_inbox
                WHERE status IN ('pending', 'sending')
                ORDER BY created_at, job_id LIMIT ?
                """,
                (DRAIN_LIMIT,),
            ).fetchall()
        for row in rows:
            repo, number = row["inbox_repo"], int(row["inbox_number"])
            try:
                poster = self._poster(repo)
                if not _posted_before_a_crash(poster, row):
                    if not self._claim_for_post(str(row["job_id"])):
                        continue
                    poster.post_issue_comment(repo, number, row["body"])
                self._mark_posted(row["job_id"])
            except ForeignTicketError as exc:
                # An inbox in a repo that became shared is never posted to again: end the row, so
                # that it does not keep the later ones waiting. It has no posted_at.
                with self.connect() as connection:
                    connection.execute(
                        "UPDATE driver_inbox SET status = 'posted', last_error = ? WHERE job_id = ?",
                        (poll_error_text(exc), row["job_id"]),
                    )
            except Exception as exc:
                with self.connect() as connection:
                    connection.execute(
                        "UPDATE driver_inbox SET last_error = ? WHERE job_id = ?",
                        (poll_error_text(exc), row["job_id"]),
                    )
                self.port.record_poll_exception(repo, str(number), exc, prefix="driver-inbox:")
                return

    def _claim_for_post(self, job_id: str) -> bool:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if delete_stopped_stuck_wakes(
                connection,
                "job_id = ? AND status IN ('pending', 'sending')",
                (job_id,),
            ):
                connection.commit()
                return False
            claimed = connection.execute(
                """
                UPDATE driver_inbox SET status = 'sending', attempts = attempts + 1
                WHERE job_id = ? AND status IN ('pending', 'sending')
                """,
                (job_id,),
            ).rowcount
            connection.commit()
        return claimed == 1

    def _mark_posted(self, job_id: str) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE driver_inbox
                SET status = 'posted', posted_at = ?, last_error = NULL
                WHERE job_id = ?
                """,
                (self.queue.now(), job_id),
            )

    def _poster(self, repo: str) -> IssueComments:
        actions = self.port.review_actions
        if isinstance(actions, Mapping):
            return actions[repo.lower()]
        return actions


def _posted_before_a_crash(poster: IssueComments, row: sqlite3.Row) -> bool:
    return row["status"] == "sending" and poster.issue_has_marker(
        row["inbox_repo"], int(row["inbox_number"]), inbox_marker(row["job_id"])
    )


def _detail_text(parsed: object) -> str:
    from lib.redact import redact

    if isinstance(parsed, dict):
        text = parsed.get("detail")
        if not isinstance(text, str):
            rest = {key: value for key, value in parsed.items() if key != "link"}
            text = json.dumps(rest, separators=(",", ":"), sort_keys=True)
    else:
        text = str(parsed or "")
    text = redact(text).strip()
    if len(text) > DETAIL_LIMIT:
        text = text[:DETAIL_LIMIT] + " (cut)"
    if not text:
        return "none"
    fenced = text.replace("```", "'''")
    return f"\n```\n{fenced}\n```"
