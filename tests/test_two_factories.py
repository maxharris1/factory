"""Two people's Factories on one shared repo: who writes to whose ticket.

Real `orch poll`, `orch wait` and `orch job done` processes against one stand-in GitHub and
Linear (tests/two_factories.py). Alice and Bob each run a Factory and trust each other's
GitHub login and Linear user. A failed test prints every write and who sent it.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from tests.two_factories import REPO, TICKET, Factory, World, linear_user, world

BRIEF = """\
`orch:v1 kind=brief from=grok-bot role=orchestrator risk=low`

Build the hello page as the ticket says.
"""
GO = "`orch:v1 kind=go from=grok-bot role=orchestrator risk=low state=building`\n\nGo."


class Ownership:
    """The ownership commands and records, named in one place."""

    @staticmethod
    def marker(slug: str) -> str:
        return f"<!-- factory-owner: {slug} -->"

    @staticmethod
    def handed_off(slug: str) -> str:
        return f"<!-- factory-owner: none; from: {slug} -->"

    @staticmethod
    def seed(factory: Factory) -> None:
        factory.ok("ownership", "seed", "--yes", *Ownership._files(factory))

    @staticmethod
    def takeover(factory: Factory, ticket: str) -> None:
        factory.ok("ownership", "takeover", REPO, ticket, *Ownership._files(factory))

    @staticmethod
    def states(factory: Factory) -> dict[str, str]:
        """Each ticket's recorded state; empty before the table exists."""
        try:
            rows = factory.rows("SELECT ticket_id, state FROM owned_tickets")
        except sqlite3.OperationalError:
            return {}
        return {row["ticket_id"]: row["state"] for row in rows}

    @staticmethod
    def _files(factory: Factory) -> tuple[str, ...]:
        return ("--db", str(factory.db), "--orch", str(factory.orch))


def _body(team: World, ticket: str) -> str:
    return team.pull_of(ticket).body


def _two_tickets(team: World, tracker: str) -> tuple[str, str]:
    """One ticket for each person, moved into the intake state by its assignee."""
    if tracker == "github":
        return team.github_ticket(assignee="alice"), team.github_ticket(assignee="bob")
    return tuple(  # type: ignore[return-value]
        team.ticket(f"APP-{number}", assignee=person).identifier
        for number, person in ((1, "alice"), (2, "bob"))
    )


@pytest.mark.parametrize("tracker", ["linear", "github"])
def test_each_ticket_is_built_only_by_its_assignees_factory(tmp_path: Path, tracker: str) -> None:
    with world(tmp_path, tracker=tracker) as team:
        alice, bob = team.factory("alice"), team.factory("bob")
        hers, his = _two_tickets(team, tracker)
        team.settle()
        assert team.touched(hers) == {"alice"}
        assert team.touched(his) == {"bob"}
        assert alice.jobs(his) == [] and bob.jobs(hers) == []
        for ticket, person in ((hers, "alice"), (his, "bob")):
            (pull,) = team.pulls(ticket)
            assert (pull.author, pull.pull and pull.pull.draft) == (person, False), "built and handed off"
            if tracker == "linear":
                assert team.standin.linear[ticket].state == "Ready for Review"


@pytest.mark.parametrize(("tracker", "branch"), [("linear", "app-1-say-hello-app-1"),
                                                 ("github", "factory/alice/issue-1")])
def test_a_fed_pull_request_names_the_factory_that_owns_it(tmp_path: Path, tracker: str, branch: str) -> None:
    with world(tmp_path, tracker=tracker) as team:
        team.factory("alice")
        hers, _ = _two_tickets(team, tracker)
        team.cycle()
        (pull,) = team.pulls(hers)
        assert pull.pull is not None and pull.pull.head == branch
        assert pull.body.count("factory-owner:") == 1 and Ownership.marker("alice") in pull.body


def test_a_trusted_teammates_brief_and_go_do_not_move_a_ticket_to_their_factory(tmp_path: Path) -> None:
    with world(tmp_path) as team:
        alice, bob = team.factory("alice"), team.factory("bob")
        team.ticket("APP-1", assignee="alice", state="Todo")
        for text in (BRIEF, GO):
            team.standin.comment_linear("APP-1", text, by=linear_user("bob"))
        team.cycle(bob, alice, times=2)
        assert team.touched("APP-1") == set(), "a comment is no claim: the feeder has not taken it"
        assert alice.jobs("APP-1") == [] and bob.jobs("APP-1") == []

        team.standin.move_linear("APP-1", "In Progress", by=linear_user("alice"))
        team.cycle(alice)
        team.standin.comment_linear("APP-1", GO, by=linear_user("bob"))
        team.settle(bob, alice)
        assert team.touched("APP-1") == {"alice"}
        assert bob.jobs("APP-1") == [] and bob.told("APP-1") == []


@pytest.mark.parametrize("with_pull", [True, False], ids=["open-pull-request", "branch-only"])
def test_a_persons_own_work_on_the_tickets_branch_is_left_alone(tmp_path: Path, with_pull: bool) -> None:
    with world(tmp_path) as team:
        alice, bob = team.factory("alice"), team.factory("bob")
        branch = team.ticket("APP-1", assignee="alice").branch
        tip = team.standin.push(REPO, branch, {"mine.txt": "by hand\n"}, "Work by hand")
        if with_pull:  # by the login her Factory posts with, so only the marker can tell
            team.standin.open_pull(REPO, by="alice", branch=branch, title="Mine", body="By hand")
        team.settle(times=2)
        told = alice.told("APP-1")
        team.settle(times=2)

        assert [write for write in team.wrote("APP-1") if write.system != "linear"] == []
        assert team.standin.repos[REPO].tip(branch) == tip
        assert [(pull.title, pull.body) for pull in team.pulls("APP-1")] == [("Mine", "By hand")] * with_pull
        assert alice.jobs("APP-1") == [] and bob.jobs("APP-1") == []
        assert told and alice.told("APP-1") == told, "she hears of it once"
        assert bob.told("APP-1") == [] and team.wrote("APP-1", by=bob) == []


def test_a_reassigned_ticket_is_let_go_after_its_running_job_and_taken_over_by_command(tmp_path: Path) -> None:
    with world(tmp_path) as team:
        alice, bob = team.factory("alice"), team.factory("bob")
        team.ticket("APP-1", assignee="alice")
        team.cycle()
        running = alice.claim()
        team.standin.assign_linear("APP-1", linear_user("bob"))
        before = len(team.standin.writes)
        team.cycle(times=2)
        assert team.touched("APP-1", since=before) == set(), "the running job keeps the ticket as it is"
        assert Ownership.marker("alice") in _body(team, "APP-1")

        alice.finish(running)
        before = len(team.standin.writes)
        team.cycle(alice, bob, times=2)
        let_go = team.wrote("APP-1", since=before)
        assert {write.instance for write in let_go} == {"alice"}
        assert len([write for write in let_go if "comment" in write.action]) == 1, "one goodbye"
        assert Ownership.handed_off("alice") in _body(team, "APP-1")
        assert [job["action"] for job in alice.jobs("APP-1")] == ["build"], "no job after the running one"
        assert bob.jobs("APP-1") == [], "a takeover is never automatic"

        Ownership.takeover(bob, "APP-1")
        assert Ownership.marker("bob") in _body(team, "APP-1")
        before = len(team.standin.writes)
        team.settle(alice, bob)
        assert team.touched("APP-1", since=before) == {"bob"}
        assert bob.jobs("APP-1") and team.pull_of("APP-1").pull.draft is False  # type: ignore[union-attr]


def _natural(factory: Factory, tracker: str) -> None:
    """Also take rough tickets: from the state Todo, or with the label factory:rough."""
    text = factory.orch.read_text(encoding="utf-8")
    old, new = (("linear_state: In Progress\n", "natural_linear_state: Todo\n") if tracker == "linear"
                else ("label: factory:ready\n", "natural_label: factory:rough\n"))
    at = text.index(old)
    factory.orch.write_text(text.replace(old, old + " " * (at - text.rindex("\n", 0, at) - 1) + new), encoding="utf-8")


@pytest.mark.parametrize("way", ["github", "retitled", "natural"])
def test_a_ticket_reassigned_mid_build_is_not_started_by_the_second_factory(tmp_path: Path, way: str) -> None:
    tracker = "github" if way == "github" else "linear"
    with world(tmp_path, tracker=tracker) as team:
        alice, bob = team.factory("alice"), team.factory("bob")
        if way == "github":
            ticket = team.github_ticket(assignee="alice")
        else:
            ticket = team.ticket("APP-1", assignee="alice", state="Backlog").identifier
            state = "Todo" if way == "natural" else "In Progress"
            for factory in (alice, bob) if way == "natural" else ():
                _natural(factory, tracker)
            team.standin.move_linear(ticket, state, by=linear_user("alice"))
        team.cycle(alice)
        if way == "natural":
            assert Ownership.marker("alice") in _body(team, ticket), "the claim shows on GitHub"
            for text in (BRIEF, GO):
                team.standin.comment_linear(ticket, text, by=linear_user("alice"))
            team.cycle(alice)
        running = alice.claim()

        def pulls() -> list[int]:
            return [issue.number for issue in team.standin.repos[REPO].issues.values() if issue.pull]

        if way == "github":
            issue = team.standin.repos[REPO].issues[1]
            issue.assignees[:], issue.updated = ["bob"], time.time()
        else:
            team.standin.assign_linear(ticket, linear_user("bob"))
        linear, old = team.standin.linear.get(ticket), "app-1-say-hello-app-1"
        if way == "retitled":
            linear.branch = "app-1-another-title"
        name = ticket.removeprefix("#")
        for step in ("building", "let go"):
            team.cycle(bob, alice, times=2)
            assert bob.jobs() == [] and pulls() == [1 + (way == "github")], step
            assert any("orch ownership takeover" in text for text in _held(bob, name)), step
            if step == "building":
                if way == "retitled":  # her bot pushes to the branch it has
                    linear.branch = old
                alice.finish(running)
                if way == "retitled":
                    linear.branch = "app-1-another-title"
        pull = team.standin.repos[REPO].issues[pulls()[0]]
        assert Ownership.handed_off("alice") in pull.body

        Ownership.takeover(bob, name)
        if way == "retitled":
            linear.branch = old
        team.settle(bob, alice)
        assert pulls() == [pull.number] and _held(bob, name) == [] and Ownership.marker("bob") in pull.body
        assert bob.rows("SELECT 1 FROM jobs"), "it goes on: with a build, or a rough one with its questions"


def _held(factory: Factory, ticket: str) -> list[str]:
    return [row["detail"] for row in factory.rows(
        "SELECT detail FROM needs_attention WHERE ticket_id = ? AND reason = 'ticket-not-ours'", ticket)]


def test_a_rough_ticket_with_a_persons_pull_request_is_held_and_told(tmp_path: Path) -> None:
    with world(tmp_path) as team:
        alice = team.factory("alice")
        _natural(alice, "linear")
        branch = team.ticket("APP-1", assignee="alice", state="Backlog").branch
        team.standin.move_linear("APP-1", "Todo", by=linear_user("alice"))
        team.standin.push(REPO, branch, {"mine.txt": "x\n"}, "By hand")
        team.standin.open_pull(REPO, by="bob", branch=branch, title="Mine", body="By hand")
        for _ in range(3):
            team.cycle(alice)
            assert len(_held(alice, "APP-1")) == 1
        assert team.touched("APP-1") == set() and alice.jobs("APP-1") == []


def test_an_upgraded_factory_keeps_its_open_tickets_and_claims_nobody_elses(tmp_path: Path) -> None:
    with world(tmp_path) as team:
        alice, bob = team.factory("alice", shared=False), team.factory("bob", shared=False)
        team.ticket("APP-1", assignee="alice")
        team.ticket("APP-2", assignee="alice")
        team.ticket("APP-3", assignee="bob")
        team.cycle(bob, alice)
        assert {row["ticket_id"] for row in alice.rows("SELECT ticket_id FROM ticket_state")} == {
            "APP-1", "APP-2", "APP-3"}, "her database tracks his ticket too"
        running = alice.claim()
        held = team.ticket_name(running["ticket_id"])
        assert held in ("APP-1", "APP-2")
        queued = {"APP-1", "APP-2"} - {held}

        alice.configure(shared=True)
        team.cycle(alice)
        assert {ticket for ticket, state in Ownership.states(alice).items() if state == "unconfirmed"} >= {
            "APP-1", "APP-2"}
        alice.finish(running)
        team.ticket("APP-4", assignee="alice", body=TICKET.replace("hello.txt", "goodbye.txt"))
        team.cycle(alice)
        assert [job["action"] for job in alice.jobs(held)] == ["build", "review"], "its work goes on"
        assert [job["state"] for ticket in queued for job in alice.jobs(ticket)] == ["queued"]
        assert Ownership.marker("alice") in _body(team, "APP-4"), "a new ticket is claimed at once"

        Ownership.seed(alice)
        states = Ownership.states(alice)
        assert [states[ticket] for ticket in ("APP-1", "APP-2", "APP-4")] == ["owned"] * 3
        assert states.get("APP-3", "released") == "released"
        assert all(Ownership.marker("alice") in _body(team, ticket) for ticket in ("APP-1", "APP-2"))
        assert "factory-owner" not in _body(team, "APP-3")
        before = len(team.standin.writes)
        jobs = len(alice.jobs("APP-3"))
        team.cycle(alice, times=2)
        assert team.touched("APP-3", since=before) == set() and len(alice.jobs("APP-3")) == jobs


def test_a_copied_database_writes_nothing_from_a_second_installation(tmp_path: Path) -> None:
    with world(tmp_path) as team:
        alice = team.factory("alice")
        team.ticket("APP-1", assignee="alice")
        team.cycle()
        assert len(alice.jobs("APP-1", state="queued")) == 1
        copy = team.factory("alice", instance="alice-copy", database=alice.db)
        team.ticket("APP-2", assignee="alice")
        team.cycle(copy, times=2)
        assert team.wrote(by=copy) == []
        assert copy.try_claim() is None, "nor does a bot there start the job that was queued"

        team.settle(alice)
        team.cycle(copy, times=2)
        assert team.wrote(by=copy) == []
        assert team.touched("APP-1") == team.touched("APP-2") == {"alice"}
        assert team.standin.linear["APP-1"].state == "Ready for Review"


@pytest.mark.parametrize("together", [False, True], ids=["in-turn", "at-once"])
def test_two_factories_set_to_the_same_assignee_do_not_share_a_pull_request(tmp_path: Path, together: bool) -> None:
    with world(tmp_path) as team:
        alice, bob = team.factory("alice"), team.factory("bob", assignees=("alice",))
        team.ticket("APP-1", assignee="alice")
        if together:  # neither sees the other's branch before it makes its own
            team.standin.meet(r"POST repos/.+/git/refs")
            team.at_once(alice, bob)
        team.settle()
        assert len(team.touched("APP-1")) == 1
        assert len(team.pulls("APP-1")) == 1
        assert sorted([alice.jobs("APP-1") == [], bob.jobs("APP-1") == []]) == [False, True]


class TestWithoutSharedRepo:
    """A project without `shared_repo` keeps every rule it had."""

    def test_the_open_pull_request_on_the_tickets_branch_is_built_on(self, tmp_path: Path) -> None:
        with world(tmp_path) as team:
            alice = team.factory("alice", shared=False)
            branch = team.ticket("APP-1", assignee="alice").branch
            team.standin.push(REPO, branch, {"mine.txt": "by hand\n"}, "Work by hand")
            team.standin.open_pull(REPO, by="alice", branch=branch, title="Mine", body="By hand", draft=True)
            team.settle()
            (pull,) = team.pulls("APP-1")
            assert pull.pull is not None and pull.pull.draft is False
            assert "factory-owner" not in pull.body
            assert [job["action"] for job in alice.jobs("APP-1")] == ["build", "review"]
            assert team.standin.linear["APP-1"].state == "Ready for Review"

    def test_a_trusted_go_starts_a_ticket_the_feeder_did_not_take(self, tmp_path: Path) -> None:
        with world(tmp_path) as team:
            alice = team.factory("alice", shared=False)
            team.ticket("APP-1", assignee="bob", state="Todo")
            for text in (BRIEF, GO):
                team.standin.comment_linear("APP-1", text, by=linear_user("bob"))
            team.cycle()
            assert [job["action"] for job in alice.jobs("APP-1")] == ["build"]

    def test_a_github_issue_keeps_its_branch_name(self, tmp_path: Path) -> None:
        with world(tmp_path, tracker="github") as team:
            alice = team.factory("alice", shared=False)
            ticket = team.github_ticket(assignee="bob", by="bob")
            team.settle()
            (pull,) = team.pulls(ticket)
            assert pull.pull is not None and pull.pull.head == "factory/issue-1"
            assert "factory-owner" not in pull.body
            assert [job["action"] for job in alice.jobs(ticket)] == ["build", "review"]
