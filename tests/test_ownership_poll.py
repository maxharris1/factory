"""The poll's side of ownership on a shared repo: which tickets it works on, and letting one go."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import attention, ownership
from lib.dispatch.ownership import STOPPED_NOTICE_SECONDS, UNTRACKED_CHECK_SECONDS
from lib.dispatcher import Dispatcher, TrackedTicket
from lib.orch_yml import Intake, Project
from lib.ownership import Owned, marker_line, released_line
from lib.queue import SQLiteJobQueue
from tests.test_dispatcher import (
    GO,
    READY,
    TRUSTED_LOGINS,
    CIResult,
    FakeGrokDelivery,
    FakeReviewActions,
    FakeSource,
    comment,
    ticket,
)
from tests.test_feeder import FeederSource, issue, make_feeder
from tests.test_ownership import feed
from tests.test_write_gate import SHARED_ORCH

REPO = "owner/repo"
OURS = marker_line("alice")
HEAD = "a" * 40


class Source(FakeSource):
    """One pull request, #42, for issue 7, and what the poll wrote about it."""

    def __init__(self, item: TrackedTicket):
        super().__init__(item)
        self.github = SimpleNamespace(own_login=lambda: "Alice-Login")
        self.found: tuple[TrackedTicket, ...] = (item,)
        self.author = "alice-login"
        self.goodbyes: list[tuple] = []
        self.marked: list[tuple] = []
        self.reads: list[str] = []
        self.assigned: tuple[str, ...] | None = ("alice",)
        self.fault: Exception | None = None

    @property
    def item(self) -> TrackedTicket:
        return self.tickets[(REPO, "42")]

    def change(self, **values: object) -> None:
        self.tickets[(REPO, "42")] = replace(self.item, **values)
        self.found = (self.item,)

    def github_candidates(self, label_prefix, *, exclude=frozenset()):
        return self.found

    def pull_owner_facts(self, repo, number):
        return self.author, self.item.pr_body or ""

    def mark_owner(self, repo, number, slug):
        self.marked.append((repo, number, slug))

    def let_go(self, repo, number, slug, body, marker):
        if self.fault is not None:
            raise self.fault
        self.goodbyes.append((repo, number, slug, body))
        assert marker in body

    def ticket_assignees(self, repo, issue, linear_id):
        self.reads.append(issue)
        return self.assigned


class Poller:
    def __init__(self, tmp_path: Path, *, shared: bool = True):
        self.now = 100.0
        self.path = tmp_path / "d.db"
        self.queue = SQLiteJobQueue(self.path, clock=lambda: self.now)
        self.source = Source(
            replace(ticket(comment("go-1", GO.format(state="building"), author="grok-login"), head=HEAD,
                           ci={HEAD: CIResult("success")}),
                    pr_number="42", pr_body=OURS, assignees=("Alice",))
        )
        intake = Intake(label="factory:ready", github_assignees=frozenset({"alice"}))
        self.project = Project(REPO, shared_repo=shared, intake=intake)
        self.dispatcher = self.start()

    def start(self, *, shared: bool | None = None) -> Dispatcher:
        project = self.project if shared is None else replace(self.project, shared_repo=shared)
        self.dispatcher = Dispatcher(
            self.path, self.queue, trusted_logins=TRUSTED_LOGINS, review_actions=FakeReviewActions(),
            grok_delivery=FakeGrokDelivery(), projects=(project,), factory_owner="alice",
        )
        return self.dispatcher

    def poll(self, times: int = 1) -> None:
        for _ in range(times):
            self.now += 60
            self.dispatcher.poll_once(self.source)

    def own(self, state: str = "owned", issue: str = "7", **values: object) -> None:
        values = {"ticket_id": "42", "pr_number": "42", "source": "feeder", **values}
        with self.queue.connect() as connection:
            ownership.put(connection, REPO, issue, slug="alice", state=state, now=self.now, **values)

    def row(self, issue: str = "7") -> Owned:
        with self.queue.connect() as connection:
            found = ownership.by_issue(connection, REPO, issue)
        assert found is not None
        return found

    def jobs(self) -> list[tuple[str, str]]:
        with sqlite3.connect(self.path) as connection:
            return connection.execute(
                "SELECT action, state FROM jobs WHERE recipient != 'grok' ORDER BY created_at, rowid").fetchall()

    def told(self) -> dict[tuple[str, str], str]:
        with sqlite3.connect(self.path) as connection:
            return {(name, reason): detail for name, reason, detail in connection.execute(
                "SELECT ticket_id, reason, detail FROM needs_attention")}


@pytest.fixture
def poller(tmp_path: Path) -> Poller:
    found = Poller(tmp_path)
    found.own()
    found.poll()
    assert found.jobs() == [("build", "queued")] and found.told() == {}
    return found


STOPPED = ("42", attention.TICKET_STOPPED)


def test_a_reassigned_ticket_is_let_go_and_its_queued_job_cancelled(poller: Poller) -> None:
    poller.source.change(assignees=("bob",))
    poller.poll()
    assert (poller.row().state, poller.row().note) == ("released", "reassigned")
    assert poller.jobs() == [("build", "cancelled")] and poller.told() == {}
    ((repo, number, slug, body),) = poller.source.goodbyes
    assert (repo, number, slug) == (REPO, 42, "alice")
    assert f"orch ownership takeover {REPO} 7" in body
    poller.poll(2)
    assert len(poller.source.goodbyes) == 1
    assert poller.source.last_refs == (), "it is not read any more"
    poller.source.change(assignees=("alice",))
    poller.poll()
    assert poller.row().state == "released" and poller.jobs() == [("build", "cancelled")]


def finish(poller: Poller, job_id: str) -> None:
    ready = comment("ready-1", READY.format(head=HEAD), author="claude-login", created_at=poller.now)
    poller.source.change(comments=(*poller.source.item.comments, ready))
    poller.queue.finish(job_id, owner="claude", handoff_comment_id="ready-1")


def test_a_running_job_finishes_before_its_ticket_is_let_go(poller: Poller) -> None:
    running = poller.queue.claim("claude")
    assert running is not None
    poller.source.change(assignees=("bob",))
    poller.poll(2)
    assert poller.row().state == "handing-off" and poller.source.goodbyes == []
    assert poller.jobs() == [("build", "running")]
    assert [ref.ticket_id for ref in poller.source.last_refs] == ["42"]
    finish(poller, running.id)
    poller.poll(2)
    assert poller.row().state == "released" and len(poller.source.goodbyes) == 1
    assert poller.jobs() == [("build", "done")], "no review follows"


def test_a_ticket_assigned_back_while_its_job_runs_goes_on(poller: Poller) -> None:
    running = poller.queue.claim("claude")
    assert running is not None
    poller.source.change(assignees=("bob",))
    poller.poll()
    poller.source.change(assignees=("alice", "bob"))
    poller.poll()
    assert (poller.row().state, poller.row().note) == ("owned", None)
    finish(poller, running.id)
    poller.poll()
    assert poller.jobs() == [("build", "done"), ("review", "queued")] and poller.source.goodbyes == []


@pytest.mark.parametrize("state", ["owned", "handing-off"])
def test_assignees_that_cannot_be_read_change_nothing(poller: Poller, state: str) -> None:
    poller.own(state)
    poller.source.change(assignees=None)
    poller.poll(2)
    assert poller.row().state == state
    assert poller.source.goodbyes == [] and poller.jobs() == [("build", "queued")]


def test_a_failed_goodbye_is_tried_again(poller: Poller) -> None:
    poller.source.change(assignees=("bob",))
    poller.source.fault = RuntimeError("GitHub is down")
    poller.poll()
    assert poller.row().state == "handing-off" and poller.queue.claim("claude") is None
    poller.source.fault = None
    poller.poll()
    assert poller.row().state == "released" and len(poller.source.goodbyes) == 1


def test_a_goodbye_already_on_the_pull_request_completes_the_release(poller: Poller) -> None:
    poller.own("handing-off")
    poller.source.change(assignees=("bob",), pr_body=released_line("alice"))
    poller.poll()
    assert poller.row().state == "released" and poller.told() == {}


@pytest.mark.parametrize("settled", ["handed-off", "merged", "closed"])
def test_a_ticket_past_its_handoff_is_kept_when_a_reviewer_is_assigned(poller: Poller, settled: str) -> None:
    if settled == "handed-off":
        with poller.queue.connect() as connection:
            connection.execute("UPDATE ticket_state SET workflow_state = 'handed-off'")
    else:
        poller.source.change(**{settled: True})
    poller.source.change(assignees=("bob",))
    poller.poll(2)
    assert poller.row().state == "owned" and poller.source.goodbyes == []


@pytest.mark.parametrize("state", ["awaiting-ok", "ship", "merge-queue", "updating", "waiting-external",
                                   "handed-off", "handed-off-externally"])
def test_a_ticket_that_goes_back_to_fixing_for_its_reviewer_is_kept(poller: Poller, state: str) -> None:
    def moved(to: str) -> None:
        with poller.queue.connect() as connection:
            connection.execute("UPDATE ticket_state SET workflow_state = ?", (to,))

    poller.dispatcher.process = lambda ticket, **_: poller.dispatcher.ownership.not_ours(ticket)
    moved(state)
    poller.poll()
    moved("fixing")
    poller.source.change(assignees=("bob",))
    poller.poll(2)
    assert poller.row().state == "owned" and poller.row().settled_at is not None and poller.source.goodbyes == []


def test_an_unconfirmed_ticket_is_not_let_go_by_its_assignee(poller: Poller) -> None:
    poller.own("unconfirmed", source="activation")
    poller.source.change(assignees=("bob",), pr_body="Work")
    poller.poll()
    assert poller.row().state == "unconfirmed" and poller.queue.claim("claude") is not None
    assert poller.source.marked == [], "seed settles whose it is"


@pytest.mark.parametrize("state", ["owned", "unconfirmed", "handing-off"])
@pytest.mark.parametrize("body", [marker_line("bob"), released_line("bob")])
def test_another_factorys_marker_ends_the_work(poller: Poller, state: str, body: str) -> None:
    poller.own(state)
    poller.source.change(pr_body=body)
    poller.poll()
    assert poller.row().state == "released" and poller.jobs() == [("build", "cancelled")]
    assert "stopped: its pull request" in poller.told()[STOPPED]
    assert poller.source.goodbyes == [] and poller.source.marked == []


@pytest.mark.parametrize("state", ["owned", "unconfirmed"])
def test_a_second_marker_beside_ours_holds_the_ticket_until_one_is_left(poller: Poller, state: str) -> None:
    poller.own(state, source="activation")
    poller.source.change(pr_body=f"{OURS}\n{marker_line('bob')}")
    poller.poll(2)
    assert poller.row().state == state and poller.jobs() == [("build", "queued")]
    assert poller.queue.claim("claude") is None
    assert "several factory-owner markers" in poller.told()[STOPPED]
    poller.source.change(pr_body=OURS)
    poller.poll(2)
    assert STOPPED not in poller.told() and poller.queue.claim("claude") is not None


def test_a_stopped_notice_goes_after_three_days_or_when_the_ticket_is_back(poller: Poller) -> None:
    for back in (False, True):
        poller.own()
        poller.source.change(pr_body=marker_line("bob"))
        poller.poll(2)
        assert poller.told().keys() == {STOPPED}
        if back:
            poller.own(source="takeover")
            poller.source.change(pr_body=OURS)
        else:
            poller.now += STOPPED_NOTICE_SECONDS
        poller.poll()
        assert poller.told() == {}


def test_a_marker_that_was_edited_out_is_put_back(poller: Poller) -> None:
    poller.source.change(pr_body="Work")
    poller.poll()
    assert poller.source.marked == [(REPO, 42, "alice")] and poller.row().state == "owned"


@pytest.mark.parametrize("body", ["By hand", OURS])
def test_a_strangers_pull_request_on_the_branch_stops_the_work(poller: Poller, body: str) -> None:
    poller.own(pr_number="41")
    poller.source.change(pr_body=body)
    poller.source.author = "mallory"
    poller.poll(2)
    assert poller.told().keys() == {STOPPED}
    assert "PR #42 on its branch is mallory's" in poller.told()[STOPPED]
    assert poller.row().state == "owned" and poller.row().pr_number == "41"
    assert poller.source.marked == [] and poller.jobs() == [("build", "queued")]


def test_an_unmarked_pull_request_by_our_own_login_is_not_taken(poller: Poller) -> None:
    poller.own(pr_number=None)
    poller.source.change(pr_body="By hand, please leave")
    poller.poll(3)
    assert poller.source.marked == [] and poller.row().pr_number is None
    assert poller.told().keys() == {STOPPED} and poller.queue.claim("claude") is None
    poller.source.change(assignees=("bob",))
    poller.poll()
    assert poller.row().state == "released" and poller.source.goodbyes == [], "nothing is said on it"


@pytest.mark.parametrize("theirs", [False, True])
@pytest.mark.parametrize("ended", [False, True])
def test_the_pull_request_a_build_opened_is_ours(poller: Poller, ended: bool, theirs: bool) -> None:
    poller.own(pr_number=None, source="seed")
    poller.source.change(pr_body="Built")
    job = poller.queue.claim("claude")
    assert job is not None
    if ended:
        finish(poller, job.id)
    poller.source.author = "mallory" if theirs else "alice-login"
    poller.poll()
    assert (poller.told().keys() == {STOPPED}) is theirs
    assert poller.row().pr_number == (None if theirs else "42")


@pytest.mark.parametrize("body", ["By hand", f"{OURS}\n{marker_line('bob')}"])
def test_a_held_ticket_goes_on_when_the_pull_request_in_its_way_is_gone(poller: Poller, body: str) -> None:
    poller.own(pr_number=None)
    poller.source.change(pr_body=body)
    poller.poll()
    assert poller.told().keys() == {STOPPED} and poller.queue.claim("claude") is None
    poller.source.change(pr_number=None, pr_body=None)
    poller.poll()
    assert poller.told() == {} and poller.queue.claim("claude") is not None


@pytest.mark.parametrize(
    ("row", "assignees", "wait", "said"),
    [
        ({"source": "takeover", "note": ownership.TAKING}, ("alice",), 600, "its takeover did not finish"),
        ({"state": "handing-off"}, None, 86_400, "cannot be read"),
    ],
)
def test_a_ticket_that_waits_too_long_is_told(poller: Poller, row: dict, assignees, wait: int, said: str) -> None:
    poller.own(**row)
    poller.source.change(assignees=assignees)
    poller.poll()
    assert poller.told() == {}
    poller.now += wait
    poller.poll(2)
    assert said in poller.told()[STOPPED]


def test_a_build_from_before_the_ticket_was_taken_proves_nothing(poller: Poller) -> None:
    job = poller.queue.claim("claude")
    assert job is not None
    finish(poller, job.id)
    poller.now += 1000
    poller.own(pr_number=None, source="takeover")
    poller.source.change(pr_body="By hand")
    poller.poll()
    assert poller.told().keys() == {STOPPED} and poller.source.marked == []


def test_an_unfinished_takeover_is_told_over_an_older_notice(poller: Poller) -> None:
    poller.source.change(pr_body=marker_line("bob"))
    poller.poll()
    assert poller.told()[STOPPED].startswith("stopped: ")
    poller.own(source="takeover", note=ownership.TAKING)
    poller.source.change(pr_body=OURS)
    poller.now += 600
    poller.poll()
    assert "its takeover did not finish" in poller.told()[STOPPED]


def test_a_marked_pull_request_opened_during_the_handoff_gets_the_goodbye(poller: Poller) -> None:
    poller.own(pr_number=None)
    poller.source.change(assignees=("bob",))
    poller.poll()
    assert (poller.row().state, poller.row().pr_number) == ("released", "42")
    assert [number for _, number, *_ in poller.source.goodbyes] == [42]


def test_a_strangers_pull_request_that_is_gone_is_not_told_any_more(poller: Poller) -> None:
    poller.own(pr_number="41")
    poller.source.author = "mallory"
    poller.poll()
    assert poller.told().keys() == {STOPPED}
    poller.source.change(pr_number="41")
    poller.poll()
    assert poller.told() == {}


def test_our_own_new_pull_request_on_the_branch_replaces_the_recorded_one(poller: Poller) -> None:
    poller.own(pr_number="41")
    poller.poll()
    assert poller.row().pr_number == "42" and poller.source.marked == []
    assert poller.told() == {}


# -- a ticket that is taken but not tracked yet ----------------------------------------------


@pytest.fixture
def untracked(tmp_path: Path) -> Poller:
    found = Poller(tmp_path)
    found.source.found = ()
    return found


@pytest.mark.parametrize("pr_number", [None, "42"])
def test_an_untracked_ticket_that_was_reassigned_is_let_go(untracked: Poller, pr_number: str | None) -> None:
    untracked.own(ticket_id=pr_number, pr_number=pr_number)
    untracked.poll(3)
    assert untracked.row().state == "owned" and untracked.source.reads == ["7"], "it is not read every poll"
    untracked.source.assigned = ("bob",)
    untracked.now += UNTRACKED_CHECK_SECONDS
    untracked.poll()
    assert untracked.row().state == "released"
    assert [number for _, number, *_ in untracked.source.goodbyes] == ([] if pr_number is None else [42])


def test_an_untracked_ticket_whose_assignees_cannot_be_read_is_kept(untracked: Poller) -> None:
    untracked.own()
    untracked.source.assigned = None
    untracked.poll()
    assert untracked.row().state == "owned" and untracked.source.goodbyes == []


@pytest.mark.parametrize(("assigned", "state"), [(("bob",), "released"), (("alice",), "owned")])
def test_an_untracked_ticket_whose_goodbye_failed(untracked: Poller, assigned: tuple[str, ...], state: str) -> None:
    untracked.own()
    untracked.source.assigned, untracked.source.fault = ("bob",), RuntimeError("GitHub is down")
    untracked.poll()
    assert untracked.row().state == "handing-off"
    with untracked.queue.connect() as connection:
        assert [row[0] for row in connection.execute("SELECT error FROM poll_errors")] == ["let-go:RuntimeError"]
    untracked.source.assigned, untracked.source.fault = assigned, None
    untracked.now += UNTRACKED_CHECK_SECONDS
    untracked.poll()
    assert untracked.row().state == state


# -- which tickets are tracked, and what the person is told ------------------------------------


@pytest.mark.parametrize(
    ("state", "tracked"),
    [("owned", True), ("unconfirmed", True), ("handing-off", False), ("released", False), (None, False)],
)
def test_a_go_starts_only_a_ticket_we_have(tmp_path: Path, state: str | None, tracked: bool) -> None:
    poller = Poller(tmp_path)
    poller.source.assigned = None
    if state is not None:
        poller.own(state)
    poller.poll(2)
    assert poller.jobs() == [("build", "queued")] * tracked
    assert poller.source.marked == [] and poller.source.goodbyes == []


def test_a_repo_that_is_not_shared_is_left_as_it_was(tmp_path: Path) -> None:
    poller = Poller(tmp_path, shared=False)
    poller.source.change(assignees=("bob",), pr_body=marker_line("bob"))
    poller.poll(2)
    assert poller.jobs() == [("build", "queued")] and poller.told() == {}
    assert poller.source.marked == poller.source.goodbyes == poller.source.reads == []
    assert poller.queue.claim("claude") is not None
    with poller.queue.connect() as connection:
        assert ownership.rows(connection) == [] and ownership.shared_repos(connection) == set()


def test_open_tickets_of_a_newly_shared_repo_run_on_and_are_counted(tmp_path: Path) -> None:
    poller = Poller(tmp_path, shared=False)
    poller.poll()
    poller.start(shared=True)
    poller.poll()
    row = poller.row("pr:42")
    key = ("ownership", attention.OWNERSHIP_UNCONFIRMED)
    assert row.state == "unconfirmed" and poller.told().keys() == {key}
    assert "1 open ticket(s)" in poller.told()[key]
    assert poller.queue.claim("claude") is not None
    with poller.queue.connect() as connection:
        ownership.update(connection, row, poller.now, state="owned")
    poller.poll()
    assert poller.told() == {}


def test_a_database_of_another_installation_runs_nothing_until_adopted(
    poller: Poller, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ownership.INSTALLATION_ENV, "elsewhere")
    poller.source.change(assignees=("bob",))
    poller.poll(2)
    key = ("ownership", attention.OWNERSHIP_DATABASE)
    assert poller.told().keys() == {key} and "adopt-database" in poller.told()[key]
    assert poller.row().state == "owned" and poller.source.goodbyes == []
    assert poller.queue.claim("claude") is None and poller.source.last_refs == ()
    poller.source.change(assignees=("alice",))
    with poller.queue.connect() as connection:
        ownership.bind(connection, "alice", poller.now, adopt=True)
    poller.poll()
    assert poller.told() == {} and poller.queue.claim("claude") is not None


def test_turning_shared_off_clears_what_was_said(poller: Poller) -> None:
    poller.own("unconfirmed", "8", ticket_id="43", pr_number="43")
    poller.source.change(pr_body=marker_line("bob"))
    with poller.queue.connect() as connection:
        connection.execute("INSERT INTO needs_attention VALUES (?, '9', ?, 'held', 1)",
                           (REPO, attention.TICKET_NOT_OURS))
    poller.poll()
    assert poller.told().keys() == {("ownership", attention.OWNERSHIP_UNCONFIRMED), STOPPED,
                                    ("9", attention.TICKET_NOT_OURS)}
    poller.start(shared=False)
    poller.poll()
    assert poller.told() == {}


@pytest.mark.parametrize("body", [marker_line("bob"), None], ids=["stopped", "waiting"])
def test_what_the_poll_said_about_a_ticket_stays_while_the_feeder_runs(tmp_path: Path, body: str | None) -> None:
    """What the poll raised is not the feeder's to drop."""
    now = [100.0]
    feeder, queue, github, _ = make_feeder(tmp_path, orch=SHARED_ORCH, now=now)
    github.pull_owner_facts = lambda repo, number: ("mallory", "By hand")
    repo = feeder.projects[0].repo
    github.pulls[(repo, 42)] = {"head": "factory/alice/issue-7", "base": "main", "body": ""}
    github.issues[repo] = [replace(issue(7), assignees=("maxharris1",))]
    dispatcher = Dispatcher(
        tmp_path / "orch.db", queue, trusted_logins=TRUSTED_LOGINS, review_actions=FakeReviewActions(),
        grok_delivery=FakeGrokDelivery(), projects=feeder.projects, factory_owner="alice", feeder=feeder,
    )

    class Both(FeederSource):
        github = SimpleNamespace(own_login=lambda: "maxharris1")

        def _ticket(self, ref):
            found = super()._ticket(ref)
            return found and replace(found, pr_body=body or "By hand", assignees=("maxharris1",))

        def mark_owner(self, *_args):
            pytest.fail("marked")

        def pull_owner_facts(self, repo, number):
            return "mallory", "By hand"

    with queue.connect() as connection:
        ownership.put(connection, repo, "7", slug="alice", state="owned", source="feeder", now=1.0,
                      ticket_id="42", pr_number="42" if body else "41")
        connection.execute("INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) "
                           "VALUES (?, '42', 'github', 1)", (repo,))
        connection.execute("INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, generation) "
                           "VALUES (?, '42', 0, 0, 1)", (repo,))
        feed(connection, "7", repo=repo, tracker="github", ticket_id="42", pr_number="42",
             branch="factory/alice/issue-7")
    seen = []
    for _ in range(3):
        now[0] += 60
        dispatcher.poll_once(Both(github))
        with queue.connect() as connection:
            seen.append([tuple(row) for row in connection.execute(
                "SELECT ticket_id, reason, raised_at FROM needs_attention WHERE ticket_id = '42'")])
    assert seen == [[("42", attention.TICKET_STOPPED, 160.0)]] * 3
