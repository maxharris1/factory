from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import cli, cloud_bundle, merged_sources, ownership
from lib.commands import job as job_command
from lib.dispatch.types import AlreadyDeferred, ForeignTicketError
from lib.dispatcher import TrackedTicket
from lib.github_actions import GhResult, GitHubAdapterError, GitHubReviewActions
from lib.linear_act import LinearActRequest, _refusal
from lib.main_fix import marker, marker_in
from lib.orch_yml import Intake
from lib.ownership import Marker, marker_line, markers, released_line, with_marker
from lib.poll_source import HTTPResult, LivePollSource
from lib.write_gate import WriteGate, WriteScope
from tests.test_dispatcher import (
    VERDICT,
    CIResult,
    FakeReviewActions,
    _InboxReviewActions,
    _poll_errors,
    comment,
    factory,
    seed_review_job,
    setup,
    ticket,
)
from tests.test_feeder import GITHUB_ORCH, MAIN, REQUIRED_MD, FakeGitHub, main_fixes, make_feeder, red_main
from tests.test_live_poll import config as live_config
from tests.test_merge_queue import Board, sha

ROOT = Path(__file__).resolve().parent.parent
REPO, OTHER = "acme/widgets", "acme/other"
SLUG, THEIRS = "alice", "bob"
COMMENT = ("gh", "api", "-X", "POST", f"repos/{REPO}/issues/12/comments", "-f", "body=hi")
CREATED = {"id": 77, "number": 900}


def shared_config(*, linear: bool = False, shared: bool = True):
    cfg = live_config(linear=linear)
    (project,) = cfg.projects
    intake = Intake(label="factory:ready", github_assignees=frozenset({"alice", "ally"}))
    return replace(
        cfg, factory_owner=SLUG,
        projects=(replace(project, shared_repo=shared, intake=intake), replace(project, repo=OTHER)),
    )


class Database:
    def __init__(self, path: Path):
        self.path = path
        with self.connect() as connection:
            ownership.ensure_tables(connection)
            ownership.bind(connection, SLUG, 1.0)
            ownership.activate(connection, SLUG, {REPO: "github"}, 1.0)

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

    def row(self, issue: str = "7", state: str = ownership.OWNED, **values) -> None:
        values = {"pr_number": "12", "ticket_id": "12", "branch": "factory/issue-7", **values}
        with self.connect() as connection:
            ownership.put(connection, REPO, issue, slug=SLUG, state=state, source="feeder", now=2.0, **values)


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "orch.db")


def gate(db: Database, **kwargs) -> WriteGate:
    return WriteGate(db.connect, shared_config(**kwargs))


def refused(call, *args, **kwargs) -> bool:
    try:
        call(*args, **kwargs)
    except ForeignTicketError:
        return True
    return False


# -- the rules ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "plain", "letting_go"),
    [
        (ownership.OWNED, True, True),
        (ownership.UNCONFIRMED, True, True),
        (ownership.HANDING_OFF, False, True),
        (ownership.RELEASED, False, False),
        (None, False, False),
    ],
)
def test_the_row_decides(db: Database, state: str | None, plain: bool, letting_go: bool) -> None:
    if state is not None:
        db.row(state=state)
    asked = gate(db)
    assert refused(asked.github, COMMENT) is not plain
    assert refused(asked.github, COMMENT, WriteScope(REPO, "12")) is not plain
    assert refused(asked.github, COMMENT, WriteScope(REPO, issue="7")) is not plain
    assert refused(asked.github, COMMENT, WriteScope(REPO, "12", letting_go=True)) is not letting_go
    assert refused(asked.ticket, REPO, "12") is not plain
    assert refused(asked.ticket, REPO, "12", letting_go=True) is not letting_go
    assert asked.owns(REPO, "12") is (state in (*ownership.ACTIVE, ownership.HANDING_OFF))


def test_an_unshared_repo_passes_without_a_database(db: Database) -> None:
    def connect():
        raise AssertionError("asked")

    ours = WriteGate(connect, shared_config(shared=False))
    ours.github(COMMENT)
    ours.linear({"query": "mutation { x }", "variables": {"issue": "u"}})
    ours.ticket(REPO, "12")
    WriteGate(connect, shared_config()).github([part.replace(REPO, OTHER) for part in COMMENT])


def test_a_database_bound_elsewhere_writes_nothing(db: Database) -> None:
    db.row()
    with db.connect() as connection:
        connection.execute(f"UPDATE {ownership.INSTANCE_TABLE} SET instance_id = 'elsewhere'")
    asked = gate(db)
    assert "on another machine" in str(asked.database_fault(REPO.upper())) and asked.database_fault(OTHER) is None
    new_issue = ("gh", "api", "-X", "POST", f"repos/{REPO}/issues", "-f", "title=x")
    assert refused(asked.github, COMMENT)
    assert refused(asked.github, new_issue)
    assert refused(asked.github, new_issue, WriteScope(REPO, ours=True))
    assert not asked.owns(REPO, "12")


@pytest.mark.parametrize(
    ("body", "passes"),
    [
        (None, True),
        ("plain", True),
        (marker_line(SLUG), True),
        (marker_line(THEIRS), False),
        (released_line(SLUG), False),
        (marker_line(SLUG) + "\n" + marker_line(THEIRS), False),
    ],
)
def test_the_body_must_not_name_another_factory(db: Database, body: str | None, passes: bool) -> None:
    db.row()
    assert refused(gate(db).github, COMMENT, WriteScope(REPO, "12", body=body)) is not passes


def test_a_row_the_request_names_must_pass_too(db: Database) -> None:
    db.row()
    db.row("8", ownership.RELEASED, pr_number="13", ticket_id="13", branch="factory/issue-8")
    other = ("gh", "api", "-X", "POST", f"repos/{REPO}/issues/13/comments", "-f", "body=hi")
    assert refused(gate(db).github, other, WriteScope(REPO, "12"))
    assert refused(gate(db).github, other, WriteScope(REPO, ours=True))
    unknown = ("gh", "api", "-X", "PATCH", f"repos/{REPO}/issues/99", "-f", "state=closed")
    assert not refused(gate(db).github, unknown, WriteScope(REPO, ours=True))
    assert refused(gate(db).github, unknown)


@pytest.mark.parametrize(
    ("argv", "scope", "passes"),
    [
        (("-X", "PUT", f"repos/{REPO}/pulls/99/merge"), {}, False),
        (("-X", "PATCH", f"repos/{REPO}/pulls/99", "-f", "state=closed"), {}, False),
        (("-X", "POST", f"repos/{REPO}/issues/99/comments", "-f", "body=x"), {}, False),
        (("-X", "POST", f"repos/{REPO}/issues/99/comments", "-f", "body=x"), {"ours": True}, True),
        (("-X", "POST", f"repos/{REPO}/git/refs", "-f", "ref=refs/heads/factory/bob/issue-9", "-f", "sha=a"), {}, False),
        (("-X", "PATCH", f"repos/{REPO}/git/refs/heads/main", "-f", "sha=a"), {}, False),
        (("-X", "PATCH", f"repos/{REPO}/git/refs/heads/main", "-f", "sha=a"), {"onto": "main"}, True),
        (("-X", "PATCH", f"repos/{REPO}/git/refs/heads/dev", "-f", "sha=a"), {"onto": "main"}, False),
        (("-X", "PATCH", f"repos/{REPO}/pulls/12", "-f", "title=x"), {}, True),
        (("-X", "PATCH", f"repos/{REPO}/issues/7", "-f", "state=closed"), {}, True),
        (("-X", "POST", "graphql", "-f", "query=mutation { x }"), {}, True),
    ],
)
def test_a_scope_covers_only_what_its_row_names(db: Database, argv, scope: dict, passes: bool) -> None:
    db.row()
    assert refused(gate(db).github, ("gh", "api", *argv), WriteScope(REPO, "12", **scope)) is not passes
    assert refused(gate(db).github, ("gh", "api", *argv), WriteScope(REPO, "13", **scope))


def test_a_row_from_before_the_repo_was_shared_covers_what_it_does_not_name(db: Database) -> None:
    with db.connect() as connection:
        ownership.put(connection, REPO, "APP-1", slug=SLUG, state=ownership.UNCONFIRMED, source="activation",
                      now=2.0, ticket_id="APP-1")
    assert not refused(gate(db).github, COMMENT, WriteScope(REPO, "APP-1"))
    db.row("8", ownership.RELEASED)
    assert refused(gate(db).github, COMMENT, WriteScope(REPO, "APP-1"))


def test_a_scope_covers_only_its_own_repo(db: Database) -> None:
    assert refused(gate(db).github, COMMENT, WriteScope(OTHER, "12"))


@pytest.mark.parametrize(
    ("argv", "passes"),
    [
        (("api", "-X", "POST", f"repos/{REPO}/git/refs", "-f", "ref=refs/heads/factory/issue-7", "-f", "sha=a"), True),
        (("api", "-X", "POST", f"repos/{REPO}/git/refs", "-f", "ref=refs/heads/factory/issue-9", "-f", "sha=a"), False),
        (("api", "-X", "PATCH", f"repos/{REPO}/git/refs/heads/factory%2Fissue-7", "-f", "sha=a"), True),
        (("api", "-X", "PATCH", f"repos/{REPO}/git/refs/heads/main", "-f", "sha=a"), False),
        (("api", "-X", "POST", f"repos/{REPO}/pulls", "-f", "title=x", "-f", "head=factory/issue-7"), True),
        (("api", "-X", "POST", f"repos/{REPO}/pulls", "-f", "title=x", "-f", "head=acme:factory/issue-9"), False),
        (("api", "-X", "PATCH", f"repos/{REPO}/pulls/12", "-f", "body=x"), True),
        (("api", "-X", "PUT", f"repos/{REPO}/pulls/13/merge"), False),
        (("api", "-X", "DELETE", f"repos/{REPO}/issues/7/labels/x"), True),
        (("api", "-X", "POST", f"repos/{REPO}/git/commits", "-f", "message=x"), True),
        (("api", "-X", "POST", f"repos/{REPO}/issues", "-f", "title=x"), True),
        (("api", "-X", "POST", f"repos/{REPO}/actions/runs/5/rerun"), False),
        (("api", "-X", "POST", "graphql", "-f", "query=mutation { x }"), False),
        (("pr", "create", "--repo", REPO, "--head", "factory/issue-7"), True),
        (("pr", "create", "--repo", REPO, "--head", "factory/issue-9"), False),
        (("issue", "artifact", "create", "12", "--repo", REPO), True),
        (("issue", "comment", "13", "--repo", REPO), False),
    ],
)
def test_the_request_names_the_ticket(db: Database, argv: tuple[str, ...], passes: bool) -> None:
    db.row()
    assert refused(gate(db).github, ("gh", *argv)) is not passes


def test_a_linear_mutation_goes_by_the_issue_id(db: Database) -> None:
    db.row("APP-1", linear_id="u-1", ticket_id="APP-1")
    db.row("APP-2", ownership.RELEASED, linear_id="u-2", ticket_id="APP-2", pr_number="13")
    asked = gate(db, linear=True)
    move = "mutation Move($issue: String!) { x }"
    asked.linear({"query": move, "variables": {"issue": "u-1"}})
    asked.linear({"query": "query Q { x }", "variables": {"issue": "u-2"}})
    assert refused(asked.linear, {"query": move, "variables": {"issue": "u-2"}})
    assert refused(asked.linear, {"query": move, "variables": {"issue": "u-2"}}, WriteScope(REPO, "APP-1"))
    assert refused(asked.linear, {"query": move, "variables": {"issue": "u-3"}})
    asked.linear({"query": move, "variables": {"issue": "u-3"}}, WriteScope(OTHER, "APP-3"))


def test_a_refusal_is_told_once_and_is_no_poll_error(db: Database) -> None:
    told: list[str] = []
    asked = WriteGate(db.connect, shared_config(), told.append)
    for _ in range(3):
        with pytest.raises(ForeignTicketError) as caught:
            asked.github(COMMENT)
    assert isinstance(caught.value, AlreadyDeferred)
    assert told == [f"not written to {REPO}#12: no ticket this Factory took is named"]


# -- the poller's client -----------------------------------------------------------------


class Gh:
    """GitHub with one pull request, #12."""

    def __init__(self, body: str = ""):
        self.body = body
        self.comments: list[dict] = []
        self.assignees: list[str] = []
        self.writes: list[list[str]] = []

    def __call__(self, argv, timeout):
        call = list(argv)
        fields = dict(part.split("=", 1) for part in call if re.match(r"[a-z_\[\]]+=", part))
        if "-X" in call and call[call.index("-X") + 1] != "GET":
            self.writes.append(call)
            if any(part.endswith("/comments") for part in call):
                self.comments.append({"id": 77, "body": fields["body"], "user": {"login": "alice"},
                                      "created_at": "2026-07-01T00:00:00Z", "updated_at": "2026-07-01T00:00:00Z"})
                return self._answer(call, self.comments[-1])
            if any(part.endswith("/pulls/12") for part in call):
                self.body = fields["body"]
                return self._answer(call, {"number": 12})
            return self._answer(call, CREATED)
        route = next((part for part in call if part.startswith(("repos/", "user"))), "")
        if route.startswith("user"):
            return self._answer(call, {"login": "alice"})
        if "/comments" in route:
            return self._answer(call, self.comments)
        if "/issues/7" in route:
            return self._answer(call, {"assignees": [{"login": name} for name in self.assignees]})
        if route.endswith("/pulls/12"):
            return self._answer(call, {"number": 12, "body": self.body, "user": {"login": "alice"}})
        return self._answer(call, [])

    @staticmethod
    def _answer(call, value) -> GhResult:
        head = "HTTP/2.0 200 OK\r\n\r\n" if "--include" in call or "-i" in call else ""
        return GhResult(0, head + json.dumps(value), "")


def live(db: Database, gh: Gh) -> LivePollSource:
    source = LivePollSource(shared_config(), environ={}, gh_runner=gh)
    source.write_gate = gate(db)
    return source


def tracked(body: str = "") -> TrackedTicket:
    return TrackedTicket(repo=REPO, ticket_id="12", current_head="a" * 40, factory=factory(),
                         comments=(), ci={}, risk="low", pr_body=body)


def test_review_actions_write_only_to_a_ticket_that_is_ours(db: Database) -> None:
    gh = Gh()
    actions = live(db, gh).review_actions_by_repo()[REPO]
    assert refused(actions.comment_once, tracked(), "hi", "<!-- m -->")
    assert gh.writes == []
    db.row()
    assert refused(actions.comment_once, tracked(marker_line(THEIRS)), "hi", "<!-- m -->")
    assert gh.writes == []
    actions.comment_once(tracked(), "<!-- m -->\nhi", "<!-- m -->")
    assert len(gh.writes) == 1


def test_an_unwired_source_writes_as_before(db: Database) -> None:
    gh = Gh()
    source = live(db, gh)
    source.write_gate = None
    source.github.post_issue_comment(REPO, 13, "hi")
    assert len(gh.writes) == 1


def test_a_scope_ends_with_its_block(db: Database) -> None:
    db.row(state=ownership.HANDING_OFF)
    gh = Gh()
    source = live(db, gh)
    with source.write_scope(REPO, "12", letting_go=True):
        source.github.post_issue_comment(REPO, 12, "bye")
    assert refused(source.github.post_issue_comment, REPO, 12, "again")
    assert len(gh.writes) == 1


def test_let_go_says_goodbye_once_and_releases_the_marker(db: Database) -> None:
    db.row(state=ownership.HANDING_OFF)
    gh = Gh("Work\n\n" + marker_line(SLUG))
    source = live(db, gh)
    source.let_go(REPO, 12, SLUG, "<!-- bye -->\nbye", "<!-- bye -->")
    assert ownership.markers(gh.body) == {Marker(ownership.NO_OWNER, SLUG)}
    assert len(gh.comments) == 1 and len(gh.writes) == 2
    source.let_go(REPO, 12, SLUG, "<!-- bye -->\nbye", "<!-- bye -->")
    assert len(gh.writes) == 2


def test_let_go_leaves_a_pull_request_another_factory_took(db: Database) -> None:
    db.row(state=ownership.HANDING_OFF)
    gh = Gh(marker_line(THEIRS))
    live(db, gh).let_go(REPO, 12, SLUG, "bye", "<!-- bye -->")
    assert gh.writes == []


def test_mark_owner(db: Database) -> None:
    db.row()
    gh = Gh("Work")
    source = live(db, gh)
    source.mark_owner(REPO, 12, SLUG)
    source.mark_owner(REPO, 12, SLUG)
    assert ownership.markers(gh.body) == {Marker(SLUG)} and len(gh.writes) == 1
    gh.body = released_line(THEIRS)
    assert refused(source.mark_owner, REPO, 12, SLUG)
    source.mark_owner(REPO, 12, SLUG, replacing={Marker(ownership.NO_OWNER, THEIRS)})
    assert ownership.markers(gh.body) == {Marker(SLUG)}
    assert source.pull_owner_facts(REPO, 12) == ("alice", gh.body)


class Edited(Gh):
    """Somebody writes the description while the goodbye is posted."""

    def __init__(self, body: str, edit: str):
        super().__init__(body)
        self.edit = edit

    def __call__(self, argv, timeout):
        if "-X" in argv and any(part.endswith("/comments") for part in argv):
            self.body = self.edit
        return super().__call__(argv, timeout)


@pytest.mark.parametrize(
    ("edit", "after"),
    [
        ("Edited\n\n" + marker_line(SLUG), "Edited\n\n" + released_line(SLUG) + "\n"),
        ("Work\n\n" + marker_line(THEIRS), "Work\n\n" + marker_line(THEIRS)),
    ],
)
def test_let_go_keeps_an_edit_made_meanwhile(db: Database, edit: str, after: str) -> None:
    db.row(state=ownership.HANDING_OFF)
    gh = Edited("Work\n\n" + marker_line(SLUG), edit)
    live(db, gh).let_go(REPO, 12, SLUG, "<!-- bye -->\nbye", "<!-- bye -->")
    assert gh.body == after


def test_a_description_with_no_room_for_a_marker_is_told_once(db: Database) -> None:
    db.row()
    gh = Gh("x" * 65530)
    source, told = live(db, gh), []
    source.warning_sink = told.append
    source.mark_owner(REPO, 12, SLUG)
    source.mark_owner(REPO, 12, SLUG)
    assert gh.writes == [] and len(told) == 1 and "too long" in told[0]
    db.row(state=ownership.HANDING_OFF)
    source.let_go(REPO, 12, SLUG, "<!-- bye -->\nbye", "<!-- bye -->")
    assert len(gh.comments) == len(gh.writes) == 1


def test_the_ticket_of_a_scope_is_not_seen_by_another_thread(db: Database) -> None:
    db.row()
    source, outcomes = live(db, Gh()), []
    with source.write_scope(REPO, ours=True):
        other = threading.Thread(
            target=lambda: outcomes.append(refused(source.github.post_issue_comment, REPO, 99, "hi")))
        other.start()
        other.join()
        assert not refused(source.github.post_issue_comment, REPO, 99, "hi")
    assert outcomes == [True]


@pytest.mark.parametrize("body", [marker_line(SLUG), marker_line(THEIRS)])
@pytest.mark.parametrize("act", ["merge", "close_pull", "handoff"])
def test_the_last_read_before_a_merge_close_or_handoff_shows_who_has_it(db: Database, body: str, act: str) -> None:
    db.row()
    head = "a" * 40

    class Pull(Gh):
        def __call__(self, argv, timeout):
            call = list(argv)
            if "-X" in call:
                self.writes.append(call)
                ready = {"pullRequest": {"isDraft": False, "headRefOid": head}}
                return self._answer(call, {"merged": True, "state": "closed",
                                           "data": {"markPullRequestReadyForReview": ready}})
            if any(part.endswith("/pulls/12") for part in call):
                return self._answer(call, {
                    "number": 12, "state": "open", "draft": act == "handoff", "merged": False, "title": "t",
                    "head": {"sha": head}, "body": body, "node_id": "PR_x",
                })
            return self._answer(call, [])

    gh = Pull()
    actions = live(db, gh).review_actions_by_repo()[REPO]
    given = replace(tracked(marker_line(SLUG)), draft=act == "handoff")
    calls = {
        "merge": lambda: actions.merge(given, squash=True, match_head_commit=head),
        "close_pull": lambda: actions.close_pull(given),
        "handoff": lambda: actions.handoff(given, head),
    }
    theirs = body == marker_line(THEIRS)
    assert refused(calls[act]) is theirs
    assert len(gh.writes) == (0 if theirs else 1)


def test_a_write_that_times_out_is_named_after_its_ticket(db: Database) -> None:
    source = live(db, Gh())
    source.write_gate = None
    names: list[str] = []

    class Clock:
        add_source = staticmethod(lambda name, seconds: names.append(name))

    def hang(argv, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)

    source.cycle_clock, source.gh_runner = Clock(), hang
    for scope in ({"ours": True}, {"ticket_id": "12"}):
        with source.write_scope(REPO, **scope), pytest.raises(GitHubAdapterError):
            source.github.post_issue_comment(REPO, 40, "x")
    assert names == [f"{REPO}#40", f"{REPO}#12"]


def test_ticket_assignees_on_github(db: Database) -> None:
    gh = Gh()
    source = live(db, gh)
    assert source.ticket_assignees(REPO, "pr:12", None) is None
    assert source.ticket_assignees(REPO, "7", None) == ()
    gh.assignees = ["Bob"]
    assert source.ticket_assignees(REPO, "7", None) == ("Bob",)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"issue": {"assignee": {"id": "user-1"}}}, ("user-1",)),
        ({"issue": {"assignee": None}}, ()),
        ({"issue": None}, None),
    ],
)
def test_ticket_assignees_on_linear(answer: dict, expected) -> None:
    sent: list[dict] = []

    def transport(url, headers, payload, timeout):
        sent.append(json.loads(payload))
        return HTTPResult(200, json.dumps({"data": answer}).encode())

    source = LivePollSource(shared_config(linear=True), environ={"LINEAR_KEY": "key"}, gh_runner=Gh(),
                            linear_transport=transport)
    assert source.ticket_assignees(REPO, "APP-1", "u-1") == expected
    assert [document["variables"] for document in sent] == [{"issue": "u-1"}]


@pytest.mark.parametrize(("login", "assignee"), [("Alice", "Alice"), ("someone", "alice")])
def test_an_issue_filed_on_a_shared_repo_is_assigned_to_us(login: str, assignee: str) -> None:
    sent: list[list[str]] = []

    def runner(argv, timeout):
        sent.append(list(argv))
        if "-X" in argv:
            return GhResult(0, json.dumps(CREATED), "")
        return GhResult(0, json.dumps({"login": login} if argv[-1] == "user" else []), "")

    actions = GitHubReviewActions(runner)
    actions.file_repo_issue(REPO, "t", "b", (), "<!-- m -->", 1e9)
    actions.issue_takers = {REPO: frozenset({"alice", "ally"})}
    actions.file_repo_issue(REPO, "t", "b", (), "<!-- m -->", 1e9)
    plain, ours = [call for call in sent if "-X" in call]
    assert not any("assignees" in part for part in plain)
    assert f"assignees[]={assignee}" in ours


# -- markers in text that shows one --------------------------------------------------------


@pytest.mark.parametrize(
    "example",
    [
        f"```\n{marker_line(THEIRS)}\n```",
        f"~~~~ html\n```\n{marker_line(THEIRS)}\n~~~\n~~~~",
        f"> {marker_line(THEIRS)}",
        f"Write `{marker_line(THEIRS)}` there.",
        f"Write ``{marker_line(THEIRS)} ` `` there.",
    ],
)
def test_a_marker_shown_as_an_example_is_text(example: str) -> None:
    assert markers(example) == frozenset()
    marked = with_marker(f"{example}\n\n{marker_line(THEIRS)}\n\nMore\n", marker_line(SLUG))
    assert example in marked and "More" in marked
    assert markers(marked) == {Marker(SLUG)}


def test_a_marker_goes_first_when_a_code_block_never_ends() -> None:
    marked = with_marker("Log:\n```\nlast line", marker_line(SLUG))
    assert markers(marked) == {Marker(SLUG)}
    assert with_marker(marked, released_line(SLUG)).count("factory-owner") == 1


def test_a_marker_after_a_closed_code_block_counts() -> None:
    assert markers(f"```\r\nx\r\n```\r\n{marker_line(THEIRS)}\r\n") == {Marker(THEIRS)}


# -- a refusal is no failed ship -----------------------------------------------------------


def test_a_refused_merge_leaves_the_ticket_in_the_queue(tmp_path: Path) -> None:
    board = Board(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    pr.mergeable, pr.mergeable_state = True, "clean"
    board.actions.merge_error = ForeignTicketError("not written")
    board.poll()
    row = board.state("42")
    assert (row["stuck"], row["workflow_state"]) == (0, "merge-queue")
    assert board.jobs("stuck") == [] and _poll_errors(board.queue) == []


def test_a_refused_handoff_is_tried_again_and_told_to_nobody(tmp_path: Path) -> None:
    class Refused(FakeReviewActions):
        def handoff(self, ticket, head):
            raise ForeignTicketError("not written")

    dispatcher, queue = setup(tmp_path, review_actions=Refused())
    head = "a" * 40
    seed_review_job(dispatcher, queue, head)
    approve = comment("approve-1", VERDICT.format(round=1, head=head, verdict="APPROVE", risk="high"),
                      author="codex-login")
    with pytest.raises(ForeignTicketError):
        dispatcher.process(ticket(approve, head=head, ci={head: CIResult("success")},
                                  factory_config=factory(ship="handoff")))
    with queue.connect() as connection:
        for rows in ("ship_intents", "needs_attention", "handled_comments WHERE comment_id = 'approve-1'"):
            assert connection.execute(f"SELECT COUNT(*) FROM {rows}").fetchone()[0] == 0, rows
        assert connection.execute("SELECT COUNT(*) FROM jobs WHERE action = 'ship-failed'").fetchone()[0] == 0


def test_a_refused_wake_does_not_hold_up_the_next(tmp_path: Path) -> None:
    class Inbox(_InboxReviewActions):
        def post_issue_comment(self, repo, number, body):
            if repo == REPO:
                raise ForeignTicketError("not written")
            super().post_issue_comment(repo, number, body)

    actions = Inbox()
    dispatcher, queue = setup(tmp_path, review_actions=actions)
    with queue.connect() as connection:
        for at, repo in enumerate((REPO, OTHER)):
            connection.execute(
                "INSERT INTO driver_inbox (job_id, inbox_repo, inbox_number, body, status, created_at) "
                "VALUES (?, ?, 5, 'wake', 'pending', ?)", (f"j{at}", repo, at))
    dispatcher.inbox.drain()
    dispatcher.inbox.drain()
    assert actions.issue_posts == [(OTHER, 5, "wake")] and _poll_errors(queue) == []
    with queue.connect() as connection:
        rows = connection.execute("SELECT attempts, posted_at IS NULL, last_error FROM driver_inbox ORDER BY job_id")
        (refused_row, posted) = [tuple(row) for row in rows]
    assert refused_row[:2] == (1, 1) and "ForeignTicketError" in refused_row[2] and posted[:2] == (1, 0)


# -- the feeder --------------------------------------------------------------------------

SHARED_ORCH = "factory_owner: alice\n" + GITHUB_ORCH.replace(
    "    factory_ref: main\n", "    factory_ref: main\n    shared_repo: true\n"
).replace("      label: factory:ready\n", "      label: factory:ready\n      github_assignees: [maxharris1]\n")


def their_main_fix(github: FakeGitHub, number: int, *, base: str = "main") -> None:
    github.filed[(MAIN[0], number)] = {
        "title": "Main is red", "body": f"x\n{marker(MAIN[0], base, 5.0)}\n", "state": "open",
        "labels": ("factory:ready", "factory:main-fix"), "assignees": ("bob",), "author": "bob",
    }


def test_a_base_another_factory_is_fixing_gets_no_second_issue(tmp_path: Path) -> None:
    github = FakeGitHub()
    red_main(github)
    their_main_fix(github, 40)
    feeder, *_ = make_feeder(tmp_path, github=github, orch=SHARED_ORCH, factory_text=REQUIRED_MD)
    feeder.feed_once()
    feeder.feed_once()
    assert main_fixes(github) == [40]
    assert github.posted == {} and github.filed[(MAIN[0], 40)]["state"] == "open"


def test_a_main_fix_for_another_base_does_not_count(tmp_path: Path) -> None:
    github = FakeGitHub()
    red_main(github)
    their_main_fix(github, 40, base="dev")
    feeder, *_ = make_feeder(tmp_path, github=github, orch=SHARED_ORCH, factory_text=REQUIRED_MD)
    feeder.feed_once()
    assert main_fixes(github) == [40, 900]


def test_of_two_filed_at_once_the_lower_number_stays(tmp_path: Path) -> None:
    github = FakeGitHub()
    red_main(github)
    filed = github.file_repo_issue

    def file_repo_issue(*args, **kwargs):
        number = filed(*args, **kwargs)
        their_main_fix(github, 40)
        return number

    github.file_repo_issue = file_repo_issue
    feeder, *_ = make_feeder(tmp_path, github=github, orch=SHARED_ORCH, factory_text=REQUIRED_MD)
    feeder.feed_once()
    assert github.filed[(MAIN[0], 900)]["state"] == "closed"
    feeder.feed_once()
    assert github.filed[(MAIN[0], 40)]["state"] == "open"
    assert main_fixes(github) == [40, 900]


def test_a_main_fix_given_to_someone_else_is_left_alone(tmp_path: Path) -> None:
    github = FakeGitHub()
    github.fail[f"intake:{MAIN[0]}"] = 9
    red_main(github)
    feeder, *_ = make_feeder(tmp_path, github=github, orch=SHARED_ORCH, factory_text=REQUIRED_MD)
    feeder.feed_once()
    github.filed[(MAIN[0], 900)]["assignees"] = ("bob",)
    red_main(github, head="f" * 40, run_id="990")
    feeder.feed_once()
    github.main_checks.clear()
    feeder.feed_once()
    assert main_fixes(github) == [900]
    assert github.posted == {} and github.filed[(MAIN[0], 900)]["state"] == "open"


@pytest.mark.parametrize(
    ("state", "assignees", "closes"),
    [
        (ownership.OWNED, ("bob",), True),
        (ownership.HANDING_OFF, ("bob",), True),
        (ownership.RELEASED, ("maxharris1",), False),
        (None, ("maxharris1",), True),
        (None, ("bob",), False),
        (None, (), False),
    ],
)
def test_a_merged_source_is_closed_only_when_ours(
    tmp_path: Path, state: str | None, assignees: tuple[str, ...], closes: bool
) -> None:
    repo = MAIN[0]
    github = FakeGitHub()
    github.filed[(repo, 11)] = {
        "title": "t", "body": "x\n", "state": "open", "labels": ("factory:ready",), "assignees": assignees,
    }
    github.pulls[(repo, 501)] = {"head": "factory/issue-11", "base": "main", "merged": True}
    feeder, queue, *_ = make_feeder(tmp_path, github=github, orch=SHARED_ORCH)
    with queue.connect() as connection:
        merged_sources.record(connection, repo, "501", "#11", 10_000.0)
        if state is not None:
            ownership.put(connection, repo, "11", slug=SLUG, state=state, source="feeder", now=1.0,
                          pr_number="501", ticket_id="501")
    feeder.feed_once()
    assert (github.filed[(repo, 11)]["state"] == "closed") is closes
    with queue.connect() as connection:
        assert merged_sources.pending(connection, repo) == []


def test_a_database_bound_elsewhere_keeps_its_owed_closes(tmp_path: Path) -> None:
    repo = MAIN[0]
    github = FakeGitHub()
    red_main(github)
    github.filed[(repo, 11)] = {"title": "t", "body": "x\n", "state": "open", "labels": (), "assignees": ("maxharris1",)}
    github.pulls[(repo, 501)] = {"head": "factory/issue-11", "base": "main", "merged": True}
    feeder, queue, *_ = make_feeder(tmp_path, github=github, orch=SHARED_ORCH, factory_text=REQUIRED_MD)
    with queue.connect() as connection:
        merged_sources.record(connection, repo, "501", "#11", 10_000.0)
        ownership.bind(connection, SLUG, 1.0)
        connection.execute(f"UPDATE {ownership.INSTANCE_TABLE} SET instance_id = 'elsewhere'")
    feeder.feed_once()
    assert main_fixes(github) == [11] and github.filed[(repo, 11)]["state"] == "open"
    with queue.connect() as connection:
        assert merged_sources.pending(connection, repo) == [(501, 11)]


def test_marker_in_reads_only_this_base() -> None:
    tag = marker(REPO, "release/1.x", 1_790_000_000.25)
    assert marker_in(f"a\n{tag}\nb", REPO.upper(), "release/1.x") == tag
    assert marker_in(tag, REPO, "release/1") is None


def test_the_poller_wires_one_gate_into_every_writer(tmp_path: Path) -> None:
    orch, database = tmp_path / "orch.yml", tmp_path / "orch.db"
    orch.write_text(SHARED_ORCH, encoding="utf-8")
    yml = tmp_path / "machines.yml"
    yml.write_text("devices:\n  - name: box\n    local: true\n    slot_max: 1\n    harnesses: {claude: claude-bot}\n")
    cli._runtime(database, orch, create=True)
    dispatcher, source = cli._runtime(database, orch, create=False, machines_path=yml)
    source.gh_runner = lambda argv, timeout: pytest.fail("sent")
    assert isinstance(source.write_gate, WriteGate) and source.owned == source.write_gate.owns
    assert dispatcher.write_scope == dispatcher.feeder.write_scope == source.write_scope
    clients = (source.github, dispatcher.feeder.github, source.review_actions_by_repo()[MAIN[0]])
    assert all(client.issue_takers == {MAIN[0]: {"maxharris1"}} for client in clients)
    for client in clients:
        assert refused(client.post_issue_comment, MAIN[0], 5, "hi")


# -- processes beside the poller ---------------------------------------------------------


def test_a_dashboard_act_on_a_ticket_that_is_not_ours_is_refused(db: Database) -> None:
    db.row("APP-2", ownership.HANDING_OFF, ticket_id="APP-2")
    request = LinearActRequest("i", "a", "t", REPO, "APP-2", "approve", "s", "w", None, "b")  # type: ignore[arg-type]
    assert _refusal(request, db.path) == "not-ours"


def test_orch_retry_posts_only_to_our_ticket(db: Database, monkeypatch, capsys) -> None:
    posted: list[int] = []
    monkeypatch.setattr(job_command.GitHubIntakeClient, "post_comment",
                        lambda self, repo, number, body: posted.append(number) or "1")
    argv = [f"{REPO}#12", "--reason", "again", "--force", "--db", str(db.path)]
    assert job_command._retry(argv) == 1
    assert "is not this Factory's" in capsys.readouterr().err and posted == []
    db.row()
    assert job_command._retry(argv) == 0
    assert posted == [12]


@pytest.mark.parametrize("option", [[], ["--db", "missing.db"]])
@pytest.mark.parametrize("shared", [True, False])
def test_orch_retry_without_a_database_posts_only_on_a_repo_that_is_not_shared(
    tmp_path: Path, monkeypatch, capsys, option: list[str], shared: bool
) -> None:
    posted: list[int] = []
    monkeypatch.delenv("ORCH_DB", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(job_command.common, "_runtime_config", lambda path: shared_config(shared=shared))
    monkeypatch.setattr(job_command.GitHubIntakeClient, "post_comment",
                        lambda self, repo, number, body: posted.append(number) or "1")
    assert job_command._retry([f"{REPO}#99", "--reason", "again", "--force", *option]) == int(shared)
    assert posted == ([] if shared else [99])
    assert ("no dispatcher database" in capsys.readouterr().err) is shared


@pytest.mark.parametrize(
    ("body", "passes"), [(marker_line(SLUG), True), (marker_line(THEIRS), False), (None, True)]
)
def test_a_worker_reads_whose_the_pull_request_is(db: Database, body: str | None, passes: bool) -> None:
    db.row()
    read: list[int] = []

    def pull_body(repo: str, number: int) -> str:
        read.append(number)
        if body is None:
            raise GitHubAdapterError("HTTP 502")
        return body

    asked = WriteGate(db.connect, shared_config(), pull_body=pull_body)
    assert refused(asked.ticket, REPO, "12", letting_go=True) is not passes
    asked.ticket(OTHER, "12")
    assert read == [12]


# A file that writes to GitHub or Linear, and what asks the gate before it does.
WRITERS = {
    "lib/github_actions.py": "LivePollSource._write_runner; for orch qa-worker and orch cloud-dev-worker, the worker",
    "lib/intake_live.py": "LivePollSource._write_runner and _linear_request; for orch retry, _retry",
    "lib/poll/linear.py": "LivePollSource._linear_request",
    "lib/linear_upload.py": "QaWorker._post_one, CloudJobWorker.may_write, linear_act._refusal",
    "lib/artifact_store.py": "CloudJobWorker.may_write",
    "lib/cloud_bundle.py": "CloudJobWorker.may_write",
    "deploy/factory-dashboard-http.py": "nothing: each write is a signed-in person's own act and login",
    "deploy/runner-pool-sync.sh": "nothing: it is a variable that says how many runners are online, no ticket's",
    "lib/brief/cloud_dev.py": "nothing: it is a curl upload to the project's own storage",
}
_WRITE = re.compile(
    r'"(?:-X|--method)",\s*"(?:POST|PATCH|PUT|DELETE)"|"\s*mutation[\s({]'
    r'|_call\(\s*"(?:POST|PATCH|PUT|DELETE)"'
    r'|"gh",\s*"(?:pr|issue|label|release)"'
    r'|\bgh_?\s+api\s+(?:-X|--method)[\s=]+(?:POST|PATCH|PUT|DELETE)',
)


def test_every_file_that_writes_to_github_or_linear_is_known() -> None:
    found = {
        path.relative_to(ROOT).as_posix()
        for folder in ("lib", "bin", "scripts", "deploy")
        for path in (ROOT / folder).rglob("*")
        if path.is_file() and path.suffix in ("", ".py", ".sh")
        and _WRITE.search(path.read_text(encoding="utf-8", errors="ignore"))
    }
    assert found == WRITERS.keys()


@pytest.mark.parametrize("repo, marked", [("Team/App", True), ("team/other", False)])
def test_a_cloud_build_marks_the_pull_request_it_opens_in_a_shared_repo(monkeypatch, repo: str, marked: bool) -> None:
    sent: list[str] = []

    def gh(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        sent.append(argv[argv.index("--body") + 1])
        return SimpleNamespace(returncode=0, stdout=b"https://github.com/team/app/pull/7\n", stderr=b"")

    monkeypatch.setattr(cloud_bundle, "_find_open_github_pr", lambda *_args: None)
    monkeypatch.setattr(cloud_bundle.subprocess, "run", gh)
    job = SimpleNamespace(request=SimpleNamespace(repo=repo, ticket_id="APP-1", detail=None))
    factory = SimpleNamespace(tickets="linear", base_branch="main")
    cloud_bundle.ensure_github_pr(job, factory, "app-1", "a" * 40, owners={"team/app": "alice"})
    assert ("<!-- factory-owner: alice -->" in sent[0].splitlines()) is marked
