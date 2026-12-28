"""The one check before this Factory writes to GitHub or Linear on a shared repo.

Projects without `shared_repo: true` pass untouched, with no read. On a shared repo a write
needs a subject whose row in `owned_tickets` (lib/ownership.py) is this Factory's:

1. a database bound to another installation or slug writes nothing;
2. the subject is the ticket the caller is working on (a WriteScope), else what the request
   itself names: a pull request or issue number, a branch, a Linear issue;
3. its row must be `owned` or `unconfirmed`. While it is `handing-off`, only a scope with
   `letting_go` passes: the goodbye, and the result of a job that was already running;
4. a scope's pull request body must not carry another Factory's marker;
5. a number, branch or Linear issue that the request names must be the scope's own, or have
   a row that passes too. A scope with `ours` may also name an issue that nobody recorded.

A write with no subject is refused, except those in _NEW, which touch nobody's ticket.

A refusal is a ForeignTicketError and is logged once. The poller's writes all pass here
(LivePollSource._write_runner and _linear_request). What writes beside it asks before it
writes, and passes while its ticket is being handed off if the work was already under way:

- orch qa-worker: the run's comment, on the pull request and on Linear;
- orch cloud-dev-worker: the push, the artifacts and the handoff comment of a job;
- orch settings apply: a dashboard act on a Linear ticket (recorded_refusal);
- orch retry: its comment, also with --force (recorded_refusal).

The dashboard's comment and label buttons (deploy/factory-dashboard-http.py) are not checked:
each is one act of a signed-in person, sent with that person's own GitHub login.

An agent's own `gh` and `git` calls are its job's and are not checked here: the queue gives
out no job for a ticket that is not ours, and a running one may post its handoff comment.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, closing, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from urllib.parse import unquote

from lib import ownership
from lib.dispatch.types import ForeignTicketError
from lib.ownership import Owned

if TYPE_CHECKING:
    from lib.orch_yml import OrchConfig

_ENDPOINT = re.compile(r"/?repos/(?P<repo>[^/\s]+/[^/\s?]+)(?:/(?P<rest>[^?]*))?(?:\?.*)?")
_NUMBERED = re.compile(r"(?:issues|pulls)/(?P<number>[0-9]+)(?:/.*)?")
_HEAD = "git/refs/heads/"
_LINEAR_ISSUE = ("issue", "issueId", "id")
# Writes that change no ticket, so they need no subject:
_NEW = {
    "git/commits": "a commit object that no branch points at yet",
    "issues": "a new issue, which is this Factory's because it files it",
}


@dataclass(frozen=True)
class WriteScope:
    """What the caller is working on when it writes."""

    repo: str
    ticket_id: str | None = None
    issue: str | None = None  # an issue or PR number, or a Linear identifier
    letting_go: bool = False
    # The caller found that an issue nobody recorded is this Factory's: it filed it, or it is
    # assigned to its people.
    ours: bool = False
    body: str | None = None  # the pull request's, when the caller has read it
    onto: str | None = None  # the base branch that an approved head is fast-forwarded onto

    @property
    def name(self) -> str:
        subject = self.ticket_id or self.issue
        return self.repo.lower() + (f"#{subject}" if subject else "")

    def row(self, connection: sqlite3.Connection) -> Owned | None:
        subject = self.ticket_id or self.issue
        if subject is None:
            return None
        found = ownership.by_ticket(connection, self.repo, subject) or ownership.by_issue(
            connection, self.repo, subject
        )
        if found is None and subject.isdigit():
            return ownership.by_number(connection, self.repo, subject)
        return found


class WriteScopes(Protocol):
    """LivePollSource.write_scope."""

    def __call__(
        self, repo: str, ticket_id: str | None = None, *, issue: str | None = None,
        letting_go: bool = False, ours: bool = False, body: str | None = None,
    ) -> AbstractContextManager[None]: ...


def no_scope(
    repo: str, ticket_id: str | None = None, *, issue: str | None = None,
    letting_go: bool = False, ours: bool = False, body: str | None = None,
) -> AbstractContextManager[None]:
    """For a client that is not behind the gate."""
    return nullcontext()


@dataclass(frozen=True)
class _Request:
    repo: str | None  # None: the request does not name one (GraphQL)
    number: str | None = None
    branch: str | None = None
    linear_id: str | None = None
    new: bool = False

    def beside(self, row: Owned) -> bool:
        """It names something that is not in row. A row from before its repo was shared can
        lack what it would name."""
        if row.source == "activation":
            return False
        if self.linear_id is not None:
            return row.linear_id not in (None, self.linear_id)
        if self.number is not None:
            return self.number not in (row.issue, row.ticket_id, row.pr_number)
        return self.branch not in (None, row.branch)

    @property
    def name(self) -> str:
        subject = self.number or self.branch or self.linear_id
        return (self.repo or "a shared repo") + (f"#{subject}" if subject else "")

    def row(self, connection: sqlite3.Connection) -> Owned | None:
        if self.linear_id is not None:
            return ownership.by_linear_id(connection, self.linear_id)
        if self.repo is None:
            return None
        if self.number is not None:
            return ownership.by_number(connection, self.repo, self.number)
        return None if self.branch is None else ownership.by_branch(connection, self.repo, self.branch)


def refusal(
    connection: sqlite3.Connection, slug: str | None, scope: WriteScope | None, request: _Request | None = None
) -> str | None:
    """Why a write on a shared repo is not this Factory's to send, or None."""
    if (fault := ownership.binding_fault(connection, slug)) is not None:
        return fault
    named = None if request is None else request.row(connection)
    ours = scope is not None and scope.ours
    subject = named
    if scope is not None and (scope.ticket_id or scope.issue):
        subject = scope.row(connection)
        ours = ours and subject is not None
    if subject is None and not ours:
        return "no ticket this Factory took is named"
    letting_go = scope is not None and scope.letting_go
    for row in (subject, named):
        if row is None or row.active or (letting_go and row.state == ownership.HANDING_OFF):
            continue
        return f"{row.issue} is {row.state}"
    if (
        request is not None and named is None and subject is not None and scope is not None and not ours
        and not (scope.onto and request.branch == scope.onto) and request.beside(subject)
    ):
        return f"{request.name} is not {subject.issue}'s"
    if scope is not None and slug is not None:
        return ownership.foreign_marker(scope.body, slug)
    return None


def recorded_refusal(connection: sqlite3.Connection, repo: str, ticket: str) -> str | None:
    """Why a process that has the database but no orch.yml may not write to the ticket. Which
    repos are shared is what the last poll recorded."""
    if repo.lower() not in ownership.shared_repos(connection):
        return None
    return refusal(connection, None, WriteScope(repo, ticket))


class WriteGate:
    def __init__(
        self, connect: Callable[[], sqlite3.Connection], config: OrchConfig,
        log: Callable[[str], None] | None = None,
        *, pull_body: Callable[[str, int], str] | None = None,
    ):
        """pull_body: reads a pull request, for the callers of `ticket`."""
        self.connect = connect
        self.pull_body = pull_body
        self.slug = config.factory_owner
        self.shared = frozenset(project.repo.lower() for project in config.projects if project.shared_repo)
        self.log = log
        self._told: set[tuple[str, str]] = set()

    def owns(self, repo: str, ticket_id: str) -> bool:
        """The ticket is recorded as this Factory's, also while it is being handed off."""
        with closing(self.connect()) as connection:
            if ownership.binding_fault(connection, self.slug) is not None:
                return False
            row = WriteScope(repo, ticket_id).row(connection)
        return row is not None and row.state != ownership.RELEASED

    def database_fault(self, repo: str) -> str | None:
        """Why the database's work for this repo is another machine's, or None."""
        if repo.lower() not in self.shared:
            return None
        with closing(self.connect()) as connection:
            fault = ownership.binding_fault(connection)
        if fault is not None and self.log is not None and ("", fault) not in self._told:
            self._told.add(("", fault))
            self.log(fault)
        return fault

    def ticket(self, repo: str, ticket_id: str, *, letting_go: bool = False) -> None:
        """Before a write to this ticket by a client of its own."""
        if repo.lower() in self.shared:
            body = self._body(repo, ticket_id)
            self._check(WriteScope(repo, ticket_id, letting_go=letting_go, body=body), _Request(repo))

    def _body(self, repo: str, ticket_id: str) -> str | None:
        if self.pull_body is None:
            return None
        with closing(self.connect()) as connection:
            row = WriteScope(repo, ticket_id).row(connection)
        if row is None or row.pr_number is None:
            return None
        try:
            return self.pull_body(repo, int(row.pr_number))
        except Exception as exc:  # the row still decides
            if self.log is not None:
                self.log(f"{repo}#{ticket_id}: its pull request's marker is unread: {type(exc).__name__}")
            return None

    def github(self, argv: Sequence[str], scope: WriteScope | None = None) -> None:
        """Before `gh` runs argv, which is a write."""
        if self.shared:
            self._check(scope, _github_request(argv))

    def linear(self, document: Mapping[str, object], scope: WriteScope | None = None) -> None:
        """Before a GraphQL document is sent to Linear; a query passes."""
        query = document.get("query")
        if not self.shared or not isinstance(query, str) or not query.lstrip().startswith("mutation"):
            return
        given = document.get("variables")
        values = given if isinstance(given, Mapping) else {}
        issue = next((value for name in _LINEAR_ISSUE if isinstance(value := values.get(name), str)), None)
        self._check(scope, _Request(None, linear_id=issue))

    def _check(self, scope: WriteScope | None, request: _Request) -> None:
        repo = request.repo or (scope.repo if scope is not None else None)
        if repo is not None and repo.lower() not in self.shared:
            return
        if scope is not None and repo is not None and scope.repo.lower() != repo.lower():
            scope = None  # it is about a ticket of another repo
        with closing(self.connect()) as connection:
            if request.new and scope is None:
                reason = ownership.binding_fault(connection, self.slug)
            else:
                named = request.row(connection)
                if repo is None and named is not None and named.repo not in self.shared:
                    return
                reason = refusal(connection, self.slug, scope, request)
        if reason is None:
            return
        where = scope.name if scope is not None else request.name
        if self.log is not None and (where, reason) not in self._told:
            self._told.add((where, reason))
            self.log(f"not written to {where}: {reason}")
        raise ForeignTicketError(f"not written to {where}: {reason}")


def _github_request(argv: Sequence[str]) -> _Request:
    args = list(argv)
    args = args[args.index("gh") + 1:] if "gh" in args else args
    if args[:1] != ["api"]:
        return _command_request(args)
    endpoint = next((match for arg in args if (match := _ENDPOINT.fullmatch(arg))), None)
    if endpoint is None:
        return _Request(None)
    repo, rest = endpoint["repo"], (endpoint["rest"] or "").strip("/")
    if (numbered := _NUMBERED.fullmatch(rest)) is not None:
        return _Request(repo, number=numbered["number"])
    if rest.startswith(_HEAD):
        return _Request(repo, branch=unquote(rest.removeprefix(_HEAD)))
    if rest == "git/refs":
        return _Request(repo, branch=_field(args, "ref").removeprefix("refs/heads/") or None)
    if rest == "pulls":
        return _Request(repo, branch=_field(args, "head").rpartition(":")[2] or None)
    return _Request(repo, new=rest in _NEW)


def _command_request(args: Sequence[str]) -> _Request:
    """`gh pr ...` and `gh issue ...`."""
    repo = next((args[at + 1] for at, arg in enumerate(args[:-1]) if arg in ("--repo", "-R")), None)
    if args[:2] == ["pr", "create"]:
        head = next((args[at + 1] for at, arg in enumerate(args[:-1]) if arg == "--head"), None)
        return _Request(repo, branch=head)
    number = next((arg for arg in args[2:5] if arg.isdigit()), None) if args[:1] in (["pr"], ["issue"]) else None
    return _Request(repo, number=number)


def _field(args: Sequence[str], name: str) -> str:
    return next((arg.partition("=")[2] for arg in args if arg.startswith(f"{name}=")), "")
