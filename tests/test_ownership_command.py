"""`orch ownership`, run through the CLI against the stand-in GitHub and Linear."""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import sqlite3
import time
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import cli, ownership
from lib.commands import poll
from lib.github_actions import GhResult
from lib.ownership import Marker, Owned, marker_line, markers, released_line
from lib.poll_source import HTTPResult, LivePollSource
from lib.queue import JobRequest, SQLiteJobQueue
from tests import standin_gh, standin_servers
from tests.standin_servers import Account, HttpError, Issue, StandIn, running
from tests.two_factories import REPO, World, linear_user


class Desk:
    """Alice's database and orch.yml, and the shared repo's stand-in services."""

    def __init__(self, team: World, root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
        self.team, self.standin, self.monkeypatch, self.capsys = team, team.standin, monkeypatch, capsys
        self.db, self.orch = root / "orch.db", root / "orch.yml"
        self.orch.write_text(team.config("alice"), encoding="utf-8")
        self.out = self.err = ""
        self.unmarkable: set[int] = set()  # pull requests whose body GitHub refuses to change
        monkeypatch.setitem(standin_servers._ROUTES, ("PATCH", r"pulls/(\d+)"), self._patch_pull)
        self.token, key = self.standin.add_account(Account("alice", "alice", linear_user("alice")))
        monkeypatch.setenv("LINEAR_API_KEY", key)
        monkeypatch.setattr(poll, "poller_http", lambda *_args: None)
        monkeypatch.setattr(poll, "LivePollSource",
                            partial(LivePollSource, gh_runner=self._gh, linear_transport=self._linear))
        monkeypatch.setattr(standin_gh, "request", self._request)
        self.queue = SQLiteJobQueue(self.db, clock=time.time)
        assert cli.main(["init-db", "--db", str(self.db), "--orch", str(self.orch)]) == 0

    def _request(self, method, path, body=None, headers=()):
        status, value, sent = self.standin.answer(method, path, self.token, (body or "").encode())
        response = SimpleNamespace(status=status, reason="-", getheaders=lambda: list(sent.items()), getheader=sent.get)
        return response, "" if value is None else json.dumps(value)

    def _gh(self, argv, timeout) -> GhResult:
        out, err = io.StringIO(), io.StringIO()
        args = list(argv)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = standin_gh.main(args[args.index("gh") + 1:])
        return GhResult(code, out.getvalue(), err.getvalue())

    def _linear(self, url, headers, payload, timeout) -> HTTPResult:
        status, value, _ = self.standin.answer("POST", "linear/graphql", headers["Authorization"], payload)
        return HTTPResult(status, json.dumps(value).encode())

    def run(self, *argv: str, answer: str = "", before_answer: Callable[[], object] = lambda: None) -> int:
        def readline() -> str:
            before_answer()
            return answer

        self.monkeypatch.setattr("sys.stdin", SimpleNamespace(readline=readline))
        self.capsys.readouterr()
        code = cli.main(["ownership", *argv, "--db", str(self.db), "--orch", str(self.orch)])
        self.out, self.err = self.capsys.readouterr()
        return code

    def connect(self) -> sqlite3.Connection:
        return self.queue.connect()

    def put(self, issue: str, state: str = "unconfirmed", **values: object) -> None:
        values = {"source": "activation", "now": 5.0, **values}
        with self.connect() as connection:
            ownership.put(connection, REPO, issue, slug="alice", state=state, **values)

    def rows(self) -> dict[str, Owned]:
        with self.connect() as connection:
            return {row.issue: row for row in ownership.rows(connection)}

    def states(self) -> dict[str, str]:
        return {issue: row.state for issue, row in self.rows().items()}

    def job(self, ticket: str, *, claimed: bool = False) -> None:
        self.queue.enqueue(
            JobRequest(repo=REPO, ticket_id=ticket, action="build", recipient="claude", source_comment_id="go",
                       timeout_seconds=600), dedupe_key=ticket)
        if claimed:
            assert self.queue.claim("claude") is not None

    def job_states(self) -> list[str]:
        with self.connect() as connection:
            return [row[0] for row in connection.execute("SELECT state FROM jobs ORDER BY rowid")]

    def pull(self, branch: str, body: str = "Work", *, by: str = "alice") -> Issue:
        self.standin.push(REPO, branch, {f"{branch.replace('/', '-')}.txt": "x\n"}, "Work")
        return self.standin.open_pull(REPO, by=by, branch=branch, title="t", body=body, draft=True)

    def ticket(self, name: str, body: str = "Work", *, assignee: str = "alice", by: str = "alice",
               **values: object) -> Issue:
        """A Linear ticket with a pull request, recorded as open when the repo became shared."""
        pull = self.pull(self.team.ticket(name, assignee=assignee).branch, body, by=by)
        self.put(name, ticket_id=name, pr_number=str(pull.number), **values)
        return pull

    def _patch_pull(self, standin, account, repo, query, data, number):
        if int(number) in self.unmarkable:
            raise HttpError(422, "Validation Failed")
        return StandIn._patch_pull(standin, account, repo, query, data, number)


@contextlib.contextmanager
def opened(tmp_path: Path, monkeypatch, capsys, tracker: str) -> Iterator[Desk]:
    with running(tmp_path / "servers") as standin:
        team = World(tmp_path, standin)
        team.repo(tracker)
        try:
            yield Desk(team, tmp_path, monkeypatch, capsys)
        finally:
            shutil.rmtree(team.bin, ignore_errors=True)
        assert not standin.unsupported, standin.unsupported


@pytest.fixture
def desk(tmp_path: Path, monkeypatch, capsys) -> Iterator[Desk]:
    with opened(tmp_path, monkeypatch, capsys, "linear") as found:
        yield found


@pytest.fixture
def github_desk(tmp_path: Path, monkeypatch, capsys) -> Iterator[Desk]:
    with opened(tmp_path, monkeypatch, capsys, "github") as found:
        yield found


OURS, THEIRS = marker_line("alice"), marker_line("bob")


# -- status ------------------------------------------------------------------------------------


def test_status_lists_the_tickets_and_changes_nothing(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    assert desk.run("status") == 0 and desk.out == "shared repos: none\n"
    desk.put("APP-1", pr_number="4")
    desk.put("APP-2", "released", source="feeder", note="reassigned")
    with desk.connect() as connection:
        ownership.bind(connection, "alice", 1.0)
        ownership.activate(connection, "alice", {REPO: "linear"}, 1.0)
    before = desk.rows()
    assert desk.run("status") == 0
    assert desk.out.splitlines() == [
        f"shared repos: {REPO}",
        f"{REPO} APP-1  unconfirmed  PR #4  by activation",
        f"{REPO} APP-2  released  no PR  by feeder  (reassigned)",
    ]
    monkeypatch.setenv(ownership.INSTALLATION_ENV, "elsewhere")
    assert desk.run("status") == 0 and "blocked: this database belongs to a Factory on another machine" in desk.out
    assert desk.rows() == before


# -- seed --------------------------------------------------------------------------------------


def test_seed_keeps_our_tickets_and_releases_the_others(desk: Desk) -> None:
    ours, theirs = desk.ticket("APP-1"), desk.ticket("APP-2", assignee="bob")
    marked = desk.ticket("APP-3", THEIRS)
    nobodys, strangers = desk.ticket("APP-4"), desk.ticket("APP-5", by="bob")
    for name in ("APP-4", "APP-5"):
        desk.standin.assign_linear(name, None)
    desk.job("APP-1")
    desk.job("APP-2")
    assert desk.run("seed", answer="y\n") == 0
    assert [line.split()[0] for line in desk.out.splitlines() if REPO in line] == [
        "keep", "release", "release", "keep", "release"]
    assert desk.states() == {
        "APP-1": "owned", "APP-2": "released", "APP-3": "released", "APP-4": "owned", "APP-5": "released"}
    assert desk.rows()["APP-1"].source == "seed"
    assert [markers(pull.body) for pull in (ours, theirs, marked, nobodys, strangers)] == [
        {Marker("alice")}, set(), {Marker("bob")}, {Marker("alice")}, set()]
    assert {write.ticket for write in desk.standin.writes} == {"APP-1", "APP-4"}
    assert desk.job_states() == ["queued", "cancelled"]
    writes = len(desk.standin.writes)
    assert desk.run("seed") == 0 and "Every open ticket is settled." in desk.out
    assert len(desk.standin.writes) == writes


@pytest.mark.parametrize("answer", ["", "\n", "n\n", "no\n"])
def test_a_declined_seed_changes_nothing(desk: Desk, answer: str) -> None:
    desk.ticket("APP-1")
    desk.ticket("APP-2", assignee="bob")
    desk.job("APP-2")
    before = desk.rows()
    assert desk.run("seed", answer=answer) == 1
    assert "Nothing changed." in desk.out
    assert desk.rows() == before and desk.standin.writes == [] and desk.job_states() == ["queued"]


def test_keep_and_release_change_the_proposal(desk: Desk) -> None:
    ours, theirs = desk.ticket("APP-1"), desk.ticket("APP-2", assignee="bob")
    assert desk.run("seed", "--yes", "--release", "APP-1", "--keep", "APP-2") == 0
    assert desk.out.count("as you said") == 2
    assert desk.states() == {"APP-1": "released", "APP-2": "owned"}
    assert (markers(ours.body), markers(theirs.body)) == (set(), {Marker("alice")})


@pytest.mark.parametrize(
    ("argv", "reason"),
    [
        (("--keep", "APP-9"), "APP-9"),
        (("--keep", "APP-1", "--release", "APP-1"), "APP-1"),
        (("--keep", "APP-3"), "belongs to bob's Factory; use orch ownership takeover"),
    ],
)
def test_seed_refuses_a_list_that_does_not_fit(desk: Desk, argv: tuple[str, ...], reason: str) -> None:
    desk.ticket("APP-1")
    desk.ticket("APP-3", THEIRS)
    before = desk.rows()
    assert desk.run("seed", "--yes", *argv) == 1
    assert reason in desk.err
    assert desk.rows() == before and desk.standin.writes == []


def test_a_ticket_that_cannot_be_read_does_not_stop_the_others(desk: Desk) -> None:
    desk.ticket("APP-1")
    desk.team.ticket("APP-2", assignee="alice")
    desk.put("APP-2", ticket_id="APP-2", pr_number="999")
    assert desk.run("seed", "--yes") == 1
    assert "undecided" in desk.out and "Done." not in desk.out
    assert desk.states() == {"APP-1": "owned", "APP-2": "unconfirmed"}
    assert desk.run("seed", "--yes", "--release", "APP-2") == 0
    assert desk.states() == {"APP-1": "owned", "APP-2": "released"}


def test_a_ticket_is_named_with_its_repo_when_two_repos_have_it(github_desk: Desk) -> None:
    desk, other = github_desk, "team/two"
    text = desk.orch.read_text(encoding="utf-8")
    at = text.index("projects:\n") + len("projects:\n")
    desk.orch.write_text(text + text[at:].replace(REPO, other), encoding="utf-8")
    desk.put("1", ticket_id="1")
    with desk.connect() as connection:
        ownership.put(connection, other, "1", slug="alice", state="unconfirmed", source="activation", now=5.0)
    assert desk.run("seed", "--yes", "--release", "1") == 1
    assert f"{REPO}#1 or {other}#1" in desk.err and set(desk.states().values()) == {"unconfirmed"}
    assert desk.run("seed", "--yes", "--release", f"{REPO}#1", "--release", f"{other}#1") == 0
    assert set(desk.states().values()) == {"released"}


@pytest.mark.parametrize("by", ["alice", "bob"])
def test_seed_finds_a_pull_request_that_was_not_recorded(desk: Desk, by: str) -> None:
    pull = desk.pull(desk.team.ticket("APP-1", assignee="alice").branch, by=by)
    desk.put("APP-1", ticket_id="APP-1")
    assert desk.run("seed", "--yes") == 0
    ours = by == "alice"
    assert desk.states() == {"APP-1": "owned" if ours else "released"}
    assert markers(pull.body) == ({Marker("alice")} if ours else set())
    assert desk.rows()["APP-1"].pr_number == (str(pull.number) if ours else None)


def test_a_ticket_that_could_not_be_marked_waits_for_the_next_seed(desk: Desk) -> None:
    first, second = desk.ticket("APP-1"), desk.ticket("APP-2")
    desk.unmarkable = {first.number}
    assert desk.run("seed", "--yes") == 1
    assert f"{REPO} APP-1 is still waiting" in desk.err and "Done." not in desk.out
    assert desk.states() == {"APP-1": "unconfirmed", "APP-2": "owned"}
    assert (markers(first.body), markers(second.body)) == (set(), {Marker("alice")})
    desk.unmarkable = set()
    assert desk.run("seed", "--yes") == 0
    assert "APP-2" not in desk.out and set(desk.states().values()) == {"owned"}


def test_a_ticket_taken_while_seed_was_asking_does_not_stop_the_others(desk: Desk) -> None:
    first, second = desk.ticket("APP-1"), desk.ticket("APP-2")

    def taken() -> None:
        first.body = THEIRS

    assert desk.run("seed", answer="y\n", before_answer=taken) == 1
    assert "APP-1 is still waiting" in desk.err
    assert desk.states() == {"APP-1": "unconfirmed", "APP-2": "owned"}
    assert (first.body, markers(second.body)) == (THEIRS, {Marker("alice")})


# -- takeover ----------------------------------------------------------------------------------


@pytest.mark.parametrize("body", ["By hand", released_line("bob"), OURS])
def test_takeover_of_an_open_pull_request(desk: Desk, body: str) -> None:
    pull = desk.pull(desk.team.ticket("APP-1", assignee="alice").branch, body, by="bob")
    desk.standin.comment_linear("APP-1", "before", by=linear_user("bob"))
    earlier = desk.standin.comment(REPO, pull.number, "before", by="bob")
    assert desk.run("takeover", REPO.upper(), "app-1") == 0
    assert f"APP-1 is this Factory's now, on PR #{pull.number}." in desk.out
    row = desk.rows()["APP-1"]
    assert (row.state, row.source, row.pr_number, row.ticket_id) == ("owned", "takeover", str(pull.number), "APP-1")
    assert row.branch == pull.pull.head and row.linear_id == desk.standin.linear["APP-1"].id
    assert markers(pull.body) == {Marker("alice")}
    with desk.connect() as connection:
        aside = {row[0] for row in connection.execute(
            "SELECT comment_id FROM handled_comments WHERE outcome = ?", (ownership.SET_ASIDE,))}
    assert aside == {str(earlier["id"]), desk.standin.linear["APP-1"].comments[0]["id"]}


@pytest.mark.parametrize("with_branch", [False, True])
def test_takeover_before_a_pull_request_is_open(desk: Desk, with_branch: bool) -> None:
    branch = desk.team.ticket("APP-1", assignee="alice").branch
    tip = desk.standin.push(REPO, branch, {"x.txt": "x\n"}, "Work") if with_branch else None
    assert desk.run("takeover", REPO, "APP-1") == 0
    row = desk.rows()["APP-1"]
    assert (row.state, row.pr_number, row.branch, row.start_sha) == ("owned", None, branch, tip)
    assert desk.standin.writes == []


def test_takeover_of_our_own_ticket_changes_nothing(desk: Desk) -> None:
    pull = desk.ticket("APP-1", OURS, state="owned", source="feeder", branch="app-1-say-hello-app-1")
    desk.job("APP-1")
    desk.standin.linear["APP-1"].branch = "app-1-another-title"
    before = desk.rows()
    assert desk.run("takeover", REPO, "APP-1") == 0
    assert desk.out == "APP-1 is this Factory's already.\n"
    assert desk.rows() == before and desk.standin.writes == [] and desk.job_states() == ["queued"]
    assert markers(pull.body) == {Marker("alice")}


def test_takeover_finds_the_pull_request_of_a_retitled_ticket(desk: Desk) -> None:
    pull = desk.pull(desk.team.ticket("APP-1", assignee="alice").branch, released_line("bob"), by="bob")
    desk.standin.linear["APP-1"].branch = "app-1-another-title"
    assert desk.run("takeover", REPO, "APP-1") == 0
    row = desk.rows()["APP-1"]
    assert (row.pr_number, row.branch) == (str(pull.number), pull.pull.head)


def _retitled(desk: Desk) -> str:
    """APP-1 is ours on the branch it was built on, and Linear names another one since."""
    built_on = desk.team.ticket("APP-1", assignee="alice").branch
    desk.put("APP-1", "owned", ticket_id="APP-1", branch=built_on)
    desk.standin.linear["APP-1"].branch = "app-1-another-title"
    return built_on


def test_takeover_of_a_retitled_ticket_looks_on_the_branch_it_was_built_on(desk: Desk) -> None:
    pull = desk.pull(_retitled(desk), "Work", by="alice")
    assert desk.run("takeover", REPO, "APP-1") == 0
    row = desk.rows()["APP-1"]
    assert (row.pr_number, row.branch) == (str(pull.number), pull.pull.head)


def test_takeover_asks_about_a_pull_request_on_the_new_branch_of_a_retitled_ticket(desk: Desk) -> None:
    _retitled(desk)
    pull = desk.pull("app-1-another-title", "Work", by="alice")
    before = desk.rows()
    assert desk.run("takeover", REPO, "APP-1") == 1
    assert f"PR #{pull.number} on branch app-1-another-title may be for APP-1" in desk.err
    assert desk.rows() == before


def _follow_up(desk: Desk, body: str = OURS, *, by: str = "alice") -> Issue:
    """APP-2's pull request, on a branch that also mentions APP-1."""
    desk.team.ticket("APP-1", assignee="alice")
    desk.team.ticket("APP-2", assignee="alice").branch = "app-2-follow-up-to-app-1"
    return desk.pull("app-2-follow-up-to-app-1", body, by=by)


def test_a_takeover_leaves_the_pull_request_of_another_ticket(desk: Desk) -> None:
    pull = _follow_up(desk)
    desk.put("APP-2", "owned", ticket_id="APP-2", pr_number=str(pull.number))
    assert desk.run("takeover", REPO, "APP-1", "--pr", str(pull.number)) == 1
    assert f"PR #{pull.number} is recorded for APP-2" in desk.err
    assert desk.run("takeover", REPO, "APP-1") == 0
    assert {issue: row.pr_number for issue, row in desk.rows().items()} == {"APP-1": None, "APP-2": str(pull.number)}


def test_seed_leaves_the_pull_request_of_another_ticket(desk: Desk) -> None:
    pull = _follow_up(desk, "Work")
    desk.put("APP-1", ticket_id="APP-1")
    desk.put("APP-2", ticket_id="APP-2", pr_number=str(pull.number))
    assert desk.run("seed", "--yes") == 0
    assert "APP-1  no PR" in desk.out and f"APP-2  PR #{pull.number} by alice" in desk.out
    assert {issue: row.pr_number for issue, row in desk.rows().items()} == {"APP-1": None, "APP-2": str(pull.number)}


def test_a_persons_pull_request_that_only_names_the_ticket_is_asked_about(desk: Desk) -> None:
    desk.team.ticket("APP-3", assignee="alice")
    pull = desk.pull("bob/unblocks-app-3", "By hand", by="bob")
    assert desk.run("takeover", REPO, "APP-3") == 1
    assert f"--pr {pull.number}" in desk.err and pull.body == "By hand" and desk.rows() == {}
    desk.put("APP-3", ticket_id="APP-3")
    assert desk.run("seed", "--yes") == 1
    assert "undecided" in desk.out and pull.body == "By hand" and desk.states() == {"APP-3": "unconfirmed"}
    assert desk.run("seed", "--yes", "--keep", "APP-3") == 0
    assert desk.states() == {"APP-3": "owned"} and desk.rows()["APP-3"].pr_number is None
    assert desk.run("takeover", REPO, "APP-3", "--pr", "none") == 0
    assert pull.body == "By hand"
    assert desk.run("takeover", REPO, "APP-3", "--pr", str(pull.number)) == 0
    assert markers(pull.body) == {Marker("alice")}


def test_takeover_of_a_marked_pull_request_names_its_holder(desk: Desk) -> None:
    pull = desk.pull(desk.team.ticket("APP-1", assignee="alice").branch, THEIRS, by="bob")
    for argv in ((), ("--from", "eve")):
        assert desk.run("takeover", REPO, "APP-1", *argv) == 1
        assert f"PR #{pull.number} belongs to bob's Factory" in desk.err and "--from bob" in desk.err
    assert desk.rows() == {} and desk.standin.writes == []
    assert desk.run("takeover", REPO, "APP-1", "--from", "bob") == 0
    assert markers(pull.body) == {Marker("alice")} and desk.states() == {"APP-1": "owned"}


@pytest.mark.parametrize(
    ("repo", "ticket", "reason"),
    [
        ("team/other", "APP-1", "is not a project with shared_repo: true"),
        (REPO, "APP-1", "is not assigned to anyone this Factory works for"),
        (REPO, "APP-9", "Linear has no ticket APP-9"),
        (REPO, "7", "Linear has no ticket 7"),
    ],
)
def test_takeover_refuses(desk: Desk, repo: str, ticket: str, reason: str) -> None:
    desk.team.ticket("APP-1", assignee="bob")
    assert desk.run("takeover", repo, ticket) == 1
    assert reason in desk.err
    assert desk.rows() == {} and desk.standin.writes == []


def test_takeover_waits_for_a_running_job(desk: Desk) -> None:
    pull = desk.ticket("APP-1", released_line("alice"))
    desk.job("APP-1", claimed=True)
    desk.put("APP-1", "handing-off", ticket_id="APP-1", pr_number=str(pull.number), source="feeder")
    before = desk.rows()
    assert desk.run("takeover", REPO, "APP-1") == 1
    assert "a job of APP-1 is running here" in desk.err
    assert desk.rows() == before and desk.standin.writes == [] and desk.job_states() == ["running"]


@pytest.mark.parametrize("before", [None, "unconfirmed", "handing-off", "released"])
def test_a_takeover_that_could_not_mark_the_pull_request_is_taken_back(desk: Desk, before: str | None) -> None:
    pull = desk.ticket("APP-1")
    with desk.connect() as connection:
        connection.execute(f"DELETE FROM {ownership.TABLE}")
    if before is not None:
        desk.put("APP-1", before, ticket_id="APP-1", pr_number=str(pull.number), note="as it was", source="feeder")
    desk.unmarkable = {pull.number}
    assert desk.run("takeover", REPO, "APP-1") == 1
    assert "orch ownership takeover:" in desk.err and "is this Factory's now" not in desk.out
    row = desk.rows()["APP-1"]
    assert (row.state, row.note) == ((before, "as it was") if before else ("released", "takeover failed"))
    assert markers(pull.body) == set()


def test_a_failed_takeover_leaves_how_the_ticket_was_taken(desk: Desk) -> None:
    pull = desk.ticket("APP-1")
    desk.unmarkable = {pull.number}
    assert desk.run("takeover", REPO, "APP-1") == 1
    assert (desk.states(), desk.rows()["APP-1"].source) == ({"APP-1": "unconfirmed"}, "activation")


@pytest.mark.parametrize("branch", ["factory/bob/issue-1", "factory/issue-1", None])
def test_takeover_on_a_github_repo(github_desk: Desk, branch: str | None) -> None:
    desk = github_desk
    assert desk.team.github_ticket(assignee="alice") == "#1"
    pull = None if branch is None else desk.pull(branch, released_line("bob"), by="bob")
    desk.pull("factory/bob/issue-11", THEIRS, by="bob")
    assert desk.run("takeover", REPO, "#1") == 0
    row = desk.rows()["1"]
    number = None if pull is None else str(pull.number)
    assert (row.state, row.ticket_id, row.pr_number) == ("owned", number, number)
    assert row.branch == (branch or "factory/alice/issue-1")
    assert pull is None or markers(pull.body) == {Marker("alice")}


@pytest.mark.parametrize("fails", [True, False])
def test_takeover_of_a_ticket_known_only_by_its_pull_request(github_desk: Desk, fails: bool) -> None:
    desk = github_desk
    ticket = desk.team.github_ticket(assignee="alice").removeprefix("#")
    number = desk.pull(f"factory/issue-{ticket}").number
    desk.put(f"pr:{number}", "owned", source="seed", ticket_id=str(number), pr_number=str(number))
    before = desk.rows()
    desk.unmarkable = {number} if fails else set()
    assert desk.run("takeover", REPO, ticket) == int(fails)
    if fails:
        assert desk.rows() == before
    else:
        assert {issue: row.pr_number for issue, row in desk.rows().items()} == {ticket: str(number)}


@pytest.mark.parametrize("command", [("takeover", REPO, "APP-1", "--pr", "none"), ("seed", "--yes", "--keep", "APP-1")])
def test_another_factorys_pull_request_is_never_passed_over(desk: Desk, command: tuple[str, ...]) -> None:
    desk.team.ticket("APP-1", assignee="alice")
    desk.pull("bob/app-1-old", THEIRS, by="bob")
    desk.pull("carol/app-1-x", "By hand", by="carol")
    if command[0] == "seed":
        desk.put("APP-1", ticket_id="APP-1")
    before = desk.rows()
    assert desk.run(*command) == 1
    assert "is work on APP-1" in desk.out + desk.err and desk.rows() == before


@pytest.mark.parametrize("command", [("takeover", REPO, "APP-1"), ("seed", "--yes", "--keep", "APP-1")])
def test_a_marked_pull_request_beside_the_one_on_the_branch_is_asked_about(desk: Desk, command) -> None:
    mine = desk.pull(desk.team.ticket("APP-1", assignee="alice").branch)
    desk.pull("bob/app-1-old", THEIRS, by="bob")
    if command[0] == "seed":
        desk.put("APP-1", ticket_id="APP-1")
    before = desk.rows()
    assert desk.run(*command) == 1 and desk.rows() == before
    assert "PR #2" in desk.out + desk.err and mine.body == "Work"
    assert desk.run("takeover", REPO, "APP-1", "--pr", str(mine.number)) == 0


def test_a_new_pull_request_is_not_begun_beside_the_one_on_the_branch(desk: Desk) -> None:
    desk.team.ticket("APP-1", assignee="alice").branch = "sam-2/app-1-hello"
    desk.pull("sam-2/app-1-hello", THEIRS, by="bob")
    assert desk.run("takeover", REPO, "APP-1", "--pr", "none") == 1
    assert "is on the ticket's own branch" in desk.err and desk.rows() == {}


def test_a_pull_request_recorded_for_an_issue_is_taken_with_it(github_desk: Desk) -> None:
    desk = github_desk
    ticket = desk.team.github_ticket(assignee="bob").removeprefix("#")
    number = desk.pull("feature/by-hand", released_line("alice")).number
    desk.put(ticket, "released", source="feeder", ticket_id=str(number), pr_number=str(number))
    before = desk.rows()
    assert desk.run("takeover", REPO, f"pr:{number}") == 1
    assert f"{ticket} is not assigned to anyone" in desk.err and desk.rows() == before


def test_a_pull_request_that_names_an_issue_is_taken_with_it(github_desk: Desk) -> None:
    desk = github_desk
    ticket = desk.team.github_ticket(assignee="bob").removeprefix("#")
    pull = desk.pull(f"factory/bob/issue-{ticket}", released_line("bob"), by="bob")
    name = f"pr:{pull.number}"
    assert desk.run("takeover", REPO, name) == 1
    assert f"{ticket} is not assigned to anyone" in desk.err
    assert desk.run("takeover", REPO, name, "--pr", "99") == 1 and "different pull requests" in desk.err
    assert desk.rows() == {} and markers(pull.body) == {Marker("none", "bob")}


def test_takeover_accepts_the_name_a_goodbye_gives(github_desk: Desk) -> None:
    pull = github_desk.pull("feature/by-hand", released_line("bob"), by="bob")
    assert github_desk.run("takeover", REPO, f"pr:{pull.number}") == 0
    assert "Post a new brief and go" in github_desk.out
    assert github_desk.states() == {f"pr:{pull.number}": "owned"} and markers(pull.body) == {Marker("alice")}


def test_takeover_builds_on_the_pull_request_that_was_chosen(github_desk: Desk) -> None:
    desk = github_desk
    desk.team.github_ticket(assignee="alice")
    first = desk.pull("factory/bob/issue-1", released_line("bob"), by="bob")
    desk.pull("factory/eve/issue-1", THEIRS, by="eve")
    assert desk.run("takeover", REPO, "1") == 1 and "--pr" in desk.err
    assert desk.run("takeover", REPO, "1", "--pr", "99") == 1 and "PR #99 is not an open" in desk.err
    assert desk.run("takeover", REPO, "1", "--pr", str(first.number)) == 0
    assert desk.rows()["1"].pr_number == str(first.number) and markers(first.body) == {Marker("alice")}


def test_takeover_on_a_github_repo_refuses(github_desk: Desk) -> None:
    desk = github_desk
    desk.team.github_ticket(assignee="bob")
    desk.team.github_ticket(assignee="alice")
    for name in ("bob", "eve"):
        desk.pull(f"factory/{name}/issue-2", by="bob")
    for ticket, reason in (("1", "is not assigned"), ("99", ""), ("APP-1", "is not a GitHub issue number"),
                           ("2", "several open pull requests are for #2")):
        assert desk.run("takeover", REPO, ticket) == 1
        assert reason in desk.err and desk.err.startswith("orch ownership takeover: ")
    assert desk.rows() == {} and desk.standin.writes == []


# -- adopt-database ----------------------------------------------------------------------------


def test_a_database_from_another_machine_is_adopted_after_a_yes(desk: Desk) -> None:
    desk.ticket("APP-1")
    with desk.connect() as connection:
        desk.monkeypatch.setenv(ownership.INSTALLATION_ENV, "elsewhere")
        ownership.bind(connection, "alice", 1.0)
        desk.monkeypatch.setenv(ownership.INSTALLATION_ENV, "here")

    def fault() -> str | None:
        with desk.connect() as connection:
            return ownership.binding_fault(connection, "alice")

    for argv in (("seed", "--yes"), ("takeover", REPO, "APP-1")):
        assert desk.run(*argv) == 1 and "adopt-database" in desk.err
    assert desk.run("adopt-database", answer="n\n") == 1
    assert fault() is not None and desk.states() == {"APP-1": "unconfirmed"} and desk.standin.writes == []
    assert desk.run("adopt-database", answer="y\n") == 0
    assert fault() is None and desk.run("seed", "--yes") == 0 and desk.states() == {"APP-1": "owned"}


def test_a_database_of_another_slug_is_not_adopted(desk: Desk) -> None:
    with desk.connect() as connection:
        ownership.bind(connection, "bob", 1.0)
    assert desk.run("adopt-database", "--yes") == 1
    assert "belongs to bob, but factory_owner is alice" in desk.err


def test_an_orch_yml_without_a_shared_repo_is_refused(desk: Desk) -> None:
    desk.orch.write_text(desk.team.config("alice", shared=False), encoding="utf-8")
    for argv, reason in ((("seed", "--yes"), "shared_repo: true"), (("takeover", REPO, "APP-1"), "shared_repo: true"),
                         (("adopt-database", "--yes"), "no factory_owner")):
        assert desk.run(*argv) == 1 and reason in desk.err
    assert desk.standin.writes == []
