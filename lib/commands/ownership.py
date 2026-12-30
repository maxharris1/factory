"""orch ownership: whose tickets a shared repo's are (docs/architecture/ownership.md)."""

from __future__ import annotations

import re
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from lib import ownership, pr_title
from lib.commands.common import CommandParser, db_path, runtime_config
from lib.commands.poll import runtime
from lib.dispatch.ownership import SETTLED_STATES
from lib.dispatch.types import ForeignTicketError
from lib.dispatcher import Dispatcher
from lib.github_actions import GitHubAdapterError
from lib.orch_yml import Project
from lib.ownership import Marker, Owned
from lib.poll.source import LinearBranchIdentity, LinearBranchInvalid, LivePollSource
from lib.poll_source import PollSourceError
from lib.wait import open_queue

_LINEAR_KEY = re.compile(r"[A-Z][A-Z0-9]{0,9}-[1-9][0-9]{0,9}")


_FAILURES = (GitHubAdapterError, PollSourceError, ForeignTicketError)


NO_PULL = 0  # --pr none


class _Refused(ValueError):
    pass


class _Unsure(_Refused):
    """Only a person can say which pull request is the ticket's."""


def _stale(issue: str, branch: str, recorded: str) -> str:
    return f"{issue} gitBranchName {branch!r} is not its recorded ownership branch {recorded!r}"


def _pull_choice(text: str) -> int:
    return NO_PULL if text == "none" else int(text)


def ownership_command(argv: list[str]) -> int:
    parser = CommandParser(prog="orch ownership", add_help=True)
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="the tickets this Factory has, and whose database this is")
    seed = commands.add_parser("seed", help="settle the tickets that were open when a repo became shared")
    seed.add_argument("--yes", action="store_true", help="take the listed proposal without asking")
    seed.add_argument("--keep", action="append", default=[], metavar="TICKET", help="this one is ours (or repo#ticket)")
    seed.add_argument("--release", action="append", default=[], metavar="TICKET", help="this one is not ours")
    takeover = commands.add_parser("takeover", help="work on a ticket that another Factory or a person began")
    takeover.add_argument("repo")
    takeover.add_argument("ticket", help="the Linear key or the GitHub issue number")
    takeover.add_argument("--from", dest="holder", metavar="SLUG", help="take it from a Factory that still has it")
    takeover.add_argument("--pr", type=_pull_choice, metavar="N",
                          help="build on this open pull request, or `none` to begin a new one")
    adopt = commands.add_parser("adopt-database", help="use a database that was made on another machine")
    adopt.add_argument("--yes", action="store_true")
    for command in (status, seed, takeover, adopt):
        command.add_argument("--db", type=Path)
        command.add_argument("--orch", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            return _status(args.db)
        if args.command == "adopt-database":
            return _adopt(args.db, args.orch, yes=args.yes)
        desk = Desk(*runtime(args.db, args.orch, create=False))
        if args.command == "seed":
            return desk.seed(yes=args.yes, keep=frozenset(args.keep), release=frozenset(args.release))
        return desk.takeover(args.repo, args.ticket, holder=args.holder, chosen=args.pr)
    except (_Refused, *_FAILURES) as exc:
        print(f"orch ownership {args.command}: {exc}", file=sys.stderr)
        return 1


def _status(db: Path | None) -> int:
    path = db_path(db)
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        shared = ownership.shared_repos(connection)
        fault = ownership.binding_fault(connection)
        rows = [row for row in ownership.rows(connection) if row.repo in shared]
    print("shared repos: " + (", ".join(sorted(shared)) or "none"))
    if fault is not None:
        print(f"blocked: {fault}")
    for row in rows:
        pull = f"PR #{row.pr_number}" if row.pr_number else "no PR"
        note = f"  ({row.note})" if row.note else ""
        print(f"{row.repo} {row.issue}  {row.state}  {pull}  by {row.source}{note}")
    return 0


def _adopt(db: Path | None, orch: Path | None, *, yes: bool) -> int:
    slug = runtime_config(orch).factory_owner
    if slug is None:
        raise _Refused("orch.yml has no factory_owner")
    queue = open_queue(db_path(db))
    print("This machine takes over the database's tickets. The Factory that used it before must be stopped for good.")
    if not yes and not _confirmed("Is it stopped?"):
        return 1
    with closing(queue.connect()) as connection, connection:
        fault = ownership.bind(connection, slug, queue.now(), adopt=True)
    if fault is not None:
        raise _Refused(fault)
    print("Adopted. The next poll goes on with its tickets.")
    return 0


def _confirmed(question: str) -> bool:
    print(f"{question} [y/N] ", end="", flush=True)
    return sys.stdin.readline().strip().lower() in ("y", "yes")


@dataclass(frozen=True)
class _Proposal:
    row: Owned
    keep: bool | None  # None: it could not be read
    why: str
    pull: int | None = None  # its open pull request, to be marked
    author: str | None = None


class Desk:
    """The commands that read GitHub and Linear and write markers."""

    def __init__(self, dispatcher: Dispatcher, source: LivePollSource):
        self.dispatcher, self.source, self.queue = dispatcher, source, dispatcher.queue
        self.config = source.config
        slug = self.config.factory_owner
        self.shared = {project.repo.lower(): project for project in self.config.projects if project.shared_repo}
        if slug is None or not self.shared:
            raise _Refused("orch.yml has no project with shared_repo: true")
        self.slug = slug
        with closing(self.queue.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            fault = ownership.bind(connection, slug, self.queue.now())
            ownership.activate(
                connection, slug,
                {repo: "linear" if item.linear_project_ids else "github" for repo, item in self.shared.items()},
                self.queue.now(),
            )
        if fault is not None:
            raise _Refused(fault)

    # -- seed ------------------------------------------------------------------------

    def seed(self, *, yes: bool, keep: frozenset[str], release: frozenset[str]) -> int:
        with closing(self.queue.connect()) as connection:
            rows = [row for row in ownership.rows(connection, states=(ownership.UNCONFIRMED,)) if row.repo in self.shared]
        kept, released = self._named(rows, keep), self._named(rows, release)
        if both := kept & released:
            raise _Refused(f"both kept and released: {', '.join(sorted(issue for _, issue in both))}")
        if not rows:
            print("Every open ticket is settled.")
            self._seeded()
            return 0
        proposals = [self._proposal(row, kept, released) for row in rows]
        words = {True: "keep     ", False: "release  ", None: "undecided"}
        for item in proposals:
            number = item.pull or item.row.pr_number
            pull = "no PR" if number is None else f"PR #{number}" + (f" by {item.author}" if item.author else "")
            print(f"{words[item.keep]}  {item.row.repo} {item.row.issue}  {pull}  {item.why}")
        if not yes and not _confirmed("Keep and release these? (--keep and --release change the list)"):
            print("Nothing changed.")
            return 1
        failed = sum(item.keep is None for item in proposals)
        for item in proposals:
            try:
                self._settle(item)
            except _FAILURES as exc:
                failed += 1
                print(f"{item.row.repo} {item.row.issue} is still waiting: {exc}", file=sys.stderr)
        if failed:
            return 1
        self._seeded()
        print("Done.")
        return 0

    def _seeded(self) -> None:
        with closing(self.queue.connect()) as connection, connection:
            for repo in self.shared:
                ownership.seeded(connection, repo, self.queue.now())

    @staticmethod
    def _named(rows: list[Owned], names: frozenset[str]) -> frozenset[tuple[str, str]]:
        """The rows a person named, as `APP-1` or `owner/name#APP-1`."""
        found = set()
        for name in names:
            repo, _, issue = name.rpartition("#")
            keys = {(row.repo, row.issue) for row in rows if row.issue == issue and repo.lower() in ("", row.repo)}
            if not keys:
                raise _Refused(f"not a ticket waiting to be settled once: {name}")
            if len(keys) > 1:
                raise _Refused(f"{name} is in several repos; write {' or '.join(f'{at}#{issue}' for at, _ in sorted(keys))}")
            found |= keys
        return frozenset(found)

    def _proposal(
        self, row: Owned, keep: frozenset[tuple[str, str]], release: frozenset[tuple[str, str]]
    ) -> _Proposal:
        key = (row.repo, row.issue)
        if key in release:
            return _Proposal(row, False, "as you said")
        try:
            return self._read_proposal(row, key in keep)
        except (_Unsure, *_FAILURES) as exc:
            return _Proposal(row, None, str(exc))

    def _linear_identity(self, row: Owned) -> LinearBranchIdentity:
        found = self.source.linear_branch_identity(
            self.shared[row.repo], row.issue, expected_linear_id=row.linear_id, fresh=True)
        if row.pr_number is None and row.branch not in (None, found.branch):
            raise LinearBranchInvalid(_stale(row.issue, found.branch, str(row.branch)))
        return found

    def _read_proposal(self, row: Owned, keep: bool) -> _Proposal:
        project, author, body, pull = self.shared[row.repo], None, None, None
        branch = (
            self._linear_identity(row).branch if project.linear_project_ids
            else row.branch or self._default_branch(row.issue)
        )
        if row.pr_number is None:
            try:
                _, pull = self._pull(project, row.issue, branch, row)
            except _Unsure:
                if not keep:
                    raise
                self._pull(project, row.issue, "", None, NO_PULL)
            number = pull
        else:
            number = int(row.pr_number)
            pull = number if self.source.github.pull_state(project.repo, number) == "open" else None
        if number is not None:
            author, body = self.source.pull_owner_facts(project.repo, number)
        foreign = ownership.foreign_marker(body, self.slug)
        if foreign is not None:
            if keep:
                raise _Refused(f"{row.issue}: {foreign}; use orch ownership takeover")
            return _Proposal(row, False, foreign, pull, author)
        if keep:
            return _Proposal(row, True, "as you said", pull, author)
        by_us = author is None or author.lower() == self.source.github.own_login().lower()
        whose = "its pull request is ours" if by_us else f"its pull request is {author}'s"
        if row.pr_number is None and not by_us:  # opened by a person, not found by this Factory before
            return _Proposal(row, False, whose, pull, author)
        assignees = self.source.ticket_assignees(project.repo, row.issue, row.linear_id)
        if self.dispatcher.ownership.assigned_here(project, assignees):
            return _Proposal(row, True, "assigned to this Factory's people", pull, author)
        settled = row.settled_at is not None or (
            row.ticket_id is not None and self.dispatcher._workflow_state(row.repo, row.ticket_id) in SETTLED_STATES
        )
        if assignees and not settled:
            return _Proposal(row, False, "assigned to someone else", pull, author)
        return _Proposal(row, by_us, whose, pull, author)

    def _settle(self, item: _Proposal) -> None:
        if not item.keep:
            if item.keep is False:
                self.dispatcher.ownership.release(item.row, item.why)
            return
        if self.shared[item.row.repo].linear_project_ids:
            self._linear_identity(item.row)
        if item.pull is not None:
            if item.row.pr_number is None:  # a write is for a recorded pull request only
                with closing(self.queue.connect()) as connection, connection:
                    ownership.update(connection, item.row, self.queue.now(), pr_number=str(item.pull))
            self.source.mark_owner(self.shared[item.row.repo].repo, item.pull, self.slug)
        with closing(self.queue.connect()) as connection, connection:
            ownership.update(connection, item.row, self.queue.now(), state=ownership.OWNED, source="seed")

    # -- takeover ----------------------------------------------------------------------

    def takeover(self, repo: str, ticket: str, *, holder: str | None, chosen: int | None) -> int:
        project = self.shared.get(repo.lower())
        if project is None:
            raise _Refused(f"{repo} is not a project with shared_repo: true in orch.yml")
        if (bare := re.fullmatch(r"pr:([1-9][0-9]{0,9})", ticket)) and not project.linear_project_ids:
            if chosen not in (None, int(bare[1])):
                raise _Refused(f"{ticket} and --pr name different pull requests")
            chosen = int(bare[1])
            head = self.source.github.open_pull_commits(project.repo).get(chosen)
            pull = {
                "body": self.source.pull_owner_facts(project.repo, chosen)[1],
                "head": {"ref": None if head is None else head.branch},
            }
            with closing(self.queue.connect()) as connection:
                known = ownership.by_number(connection, project.repo, bare[1])
            ticket = pr_title.github_source(pull, project.repo, bare[1]) or (
                known.issue if known is not None and known.pr_number == bare[1] else ticket
            )
        # it names no issue, so nobody to ask about
        bare_pull = not project.linear_project_ids and ticket == f"pr:{chosen}"
        issue, linear_id, current = (ticket, None, "") if bare_pull else self._find(project, ticket)
        if not bare_pull and not self.dispatcher.ownership.assigned_here(
            project, self.source.ticket_assignees(project.repo, issue, linear_id)
        ):
            raise _Refused(f"{issue} is not assigned to anyone this Factory works for; assign it first")
        with closing(self.queue.connect()) as connection:
            before = ownership.by_issue(connection, project.repo, issue)
        if before is not None and before.linear_id not in (None, linear_id):
            raise _Refused(f"{issue} is Linear issue {linear_id!r}, not the recorded {before.linear_id!r}")
        branch, number = self._pull(project, issue, current, before, chosen)
        if project.linear_project_ids and number is None and branch != current:
            raise _Refused(f"{_stale(issue, current, branch)}; to begin on the current one, add --pr none")
        found: frozenset[Marker] = frozenset()
        if number is not None:
            _, body = self.source.pull_owner_facts(project.repo, number)
            found = ownership.markers(body)
        allowed = {ownership.NO_OWNER, self.slug, holder}
        if others := sorted(marker.owner for marker in found if marker.owner not in allowed):
            raise _Refused(
                f"PR #{number} belongs to {', '.join(others)}'s Factory. When that one has let it go, run this again; "
                f"to take it now, add --from {others[0]}"
            )
        pr_number = None if number is None else str(number)
        if (
            before is not None and before.state == ownership.OWNED and before.note is None
            and before.pr_number == pr_number and found <= {Marker(self.slug)}
            and not (project.linear_project_ids and number is None and before.branch not in (None, current))
        ):
            print(f"{issue} is this Factory's already.")
            return 0
        ticket_id = issue if project.linear_project_ids else pr_number
        said = self._said(project.repo, issue, linear_id, number)
        tip = self.source.github.branch_sha(project.repo, branch) if number is None else None
        with closing(self.queue.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if ticket_id is not None and connection.execute(
                "SELECT 1 FROM jobs WHERE lower(repo) = ? AND ticket_id = ? AND state = 'running'",
                (project.repo.lower(), ticket_id),
            ).fetchone():
                raise _Refused(f"a job of {issue} is running here; run this again when it has ended")
            replaced = ownership.replaced_by(connection, project.repo, issue, pr_number)
            ownership.put(
                connection, project.repo, issue, slug=self.slug, state="owned", source="takeover", now=self.queue.now(),
                ticket_id=ticket_id, pr_number=pr_number, branch=branch, linear_id=linear_id, start_sha=tip,
                note=ownership.TAKING,
            )
        if number is not None:
            try:
                self.source.mark_owner(project.repo, number, self.slug, replacing=found)
            except BaseException:
                self._put_back(project.repo, issue, replaced)
                raise
        self._reset(project.repo, issue, ticket_id, said)
        where = f"on PR #{number}" if number is not None else f"on branch {branch}"
        intake = project.intake
        signal = None if intake is None else (
            f"state {intake.linear_state!r}" if project.linear_project_ids else f"label {intake.label!r}"
        )
        starts = (
            "Post a new brief and go on it to start it" if bare_pull
            else f"The next poll starts it while it is open with {signal}"
        )
        print(f"{issue} is this Factory's now, {where}. {starts}.")
        return 0

    def _default_branch(self, issue: str) -> str:
        return f"factory/{self.slug}/issue-{issue}"

    def _find(self, project: Project, ticket: str) -> tuple[str, str | None, str]:
        """(issue, Linear id, the branch a new pull request of it gets)."""
        if not project.linear_project_ids:
            number = ticket.removeprefix("#")
            if not number.isdigit():
                raise _Refused(f"{ticket} is not a GitHub issue number")
            return number, None, self._default_branch(number)
        key = ticket.upper()
        if not _LINEAR_KEY.fullmatch(key):
            raise _Refused(f"Linear has no ticket {ticket}")
        try:
            found = self.source.linear_branch_identity(project, key, fresh=True)
        except LinearBranchInvalid:
            raise
        except PollSourceError as exc:
            raise _Refused(f"Linear has no ticket {key}, or it could not be read: {exc}") from exc
        return key, found.linear_id, found.branch

    def _pull(
        self, project: Project, issue: str, branch: str, row: Owned | None, chosen: int | None = None
    ) -> tuple[str, int | None]:
        """The ticket's branch and open pull request: the one chosen, else the recorded one, else
        the one on its branch, else the only one that names the ticket and that a Factory marked."""
        github = self.source.github
        with closing(self.queue.connect()) as connection:
            others = ownership.pulls_of_others(connection, project.repo, issue)
        pulls = {number: pull.branch for number, pull in github.open_pull_commits(project.repo).items()}
        named = sorted(
            number for number, head in pulls.items()
            if ownership.names_ticket(head, issue) and str(number) not in others
        )
        if chosen == NO_PULL:
            if branch and (exact := github.find_pull(project.repo, branch)) is not None:
                raise _Unsure(f"PR #{exact} is on the ticket's own branch {branch}")
            for number in named:
                if ownership.markers(github.pull_owner_facts(project.repo, number)[1]):
                    raise _Unsure(f"PR #{number} on branch {pulls[number]} is work on {issue}; choose it or close it")
            return branch, None
        if chosen is not None:
            with closing(self.queue.connect()) as connection:
                other = ownership.by_number(connection, project.repo, str(chosen))
            if other is not None and other.state != ownership.RELEASED and other.pr_number == str(chosen) and other.issue not in (issue, f"pr:{chosen}"):
                raise _Refused(f"PR #{chosen} is recorded for {other.issue}")
            if chosen not in pulls:
                raise _Refused(f"PR #{chosen} is not an open pull request on a branch of {project.repo}")
            return pulls[chosen], chosen
        if row is not None and row.pr_number is not None and int(row.pr_number) in pulls:
            return pulls[int(row.pr_number)], int(row.pr_number)
        if row is not None and row.active and row.branch is not None:
            branch = row.branch
        if branch and (exact := github.find_pull(project.repo, branch)) is not None:
            for number in named:
                if number != exact and (
                    why := ownership.foreign_marker(github.pull_owner_facts(project.repo, number)[1], self.slug)
                ):
                    raise _Unsure(f"PR #{number} names {issue} too, and {why}; choose one with --pr")
            return branch, exact
        if len(named) > 1:
            raise _Unsure(
                f"several open pull requests are for {'#' * issue.isdigit()}{issue}: "
                f"{', '.join(f'#{number}' for number in named)}; choose one with orch ownership takeover --pr"
            )
        if not named:
            return branch, None
        if not issue.isdigit() and not ownership.markers(github.pull_owner_facts(project.repo, named[0])[1]):
            raise _Unsure(
                f"PR #{named[0]} on branch {pulls[named[0]]} may be for {issue}; if it is, run "
                f"orch ownership takeover {project.repo} {issue} --pr {named[0]}, else with --pr none"
            )
        return pulls[named[0]], named[0]

    def _said(self, repo: str, issue: str, linear_id: str | None, number: int | None) -> list[str]:
        said = [] if number is None else [comment.id for comment in self.source.github.comments(repo, number)]
        if linear_id is not None:
            found = self.source._linear_issue(issue)
            assert found is not None
            said += [comment.id for comment in self.source._linear_comments(found, issue)]
        return said

    def _reset(self, repo: str, issue: str, ticket_id: str | None, said: list[str]) -> None:
        """Forget what this database says about the ticket, and set aside what was said on it so
        far: the feeder posts a new brief and go, and only what follows them counts."""
        key = repo.lower()
        with closing(self.queue.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if ticket_id is not None:
                self.dispatcher.ownership.cancel_queued(connection, key, ticket_id)
                for table in ("tracked_tickets", "ticket_state"):
                    connection.execute(f"DELETE FROM {table} WHERE repo = ? AND ticket_id = ?", (key, ticket_id))
                connection.executemany(
                    "INSERT OR REPLACE INTO handled_comments (repo, ticket_id, comment_id, outcome) VALUES (?, ?, ?, ?)",
                    [(key, ticket_id, comment, ownership.SET_ASIDE) for comment in said],
                )
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'feeder_items'").fetchone():
                connection.execute("DELETE FROM feeder_items WHERE repo = ? AND issue = ?", (key, issue))
            row = ownership.by_issue(connection, repo, issue)
            assert row is not None
            ownership.update(connection, row, self.queue.now(), note=None)

    def _put_back(self, repo: str, issue: str, replaced: list[Owned]) -> None:
        with closing(self.queue.connect()) as connection, connection:
            row = ownership.by_issue(connection, repo, issue)
            assert row is not None
            ownership.update(connection, row, self.queue.now(), state=ownership.RELEASED, note="takeover failed")
            if replaced and issue not in {old.issue for old in replaced}:
                ownership.remove(connection, row)
            for old in replaced:
                ownership.restore(connection, old)
