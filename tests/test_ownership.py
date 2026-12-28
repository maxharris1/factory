"""The ownership records of a shared repo: markers, the database's binding, activation and what may run."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from lib import ownership
from lib.feeder.store import FEEDER_TABLE, ensure_tables as ensure_feeder_tables
from lib.ownership import Blocked, Marker, marker_line, markers, released_line, with_marker, without_markers
from lib.queue import JobRequest, SQLiteJobQueue, claim_order

REPO, OTHER = "acme/app", "acme/other"


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 1.0)
    connection = sqlite3.connect(tmp_path / "orch.db")
    connection.executescript(
        """
        CREATE TABLE tracked_tickets (repo TEXT, ticket_id TEXT);
        CREATE TABLE ticket_state (repo TEXT, ticket_id TEXT, workflow_state TEXT);
        CREATE TABLE ticket_sources (repo TEXT, ticket_id TEXT, pr_number TEXT);
        """
    )
    ensure_feeder_tables(connection)
    yield connection
    connection.close()


def put(db: sqlite3.Connection, issue: str, state: str = "owned", *, repo: str = REPO, now: float = 2.0, **values):
    values = {"source": "feeder", "ticket_id": issue, **values}
    ownership.put(db, repo, issue, slug="alice", state=state, now=now, **values)


def track(db: sqlite3.Connection, ticket: str, state: str | None = "building", *, repo: str = REPO) -> None:
    db.execute("INSERT INTO tracked_tickets VALUES (?, ?)", (repo, ticket))
    db.execute("INSERT INTO ticket_state VALUES (?, ?, ?)", (repo, ticket, state))


def feed(db: sqlite3.Connection, issue: str, state: str = "fed", **values: object) -> None:
    info = {row[1]: row for row in db.execute(f"PRAGMA table_info({FEEDER_TABLE})")}
    given = {"repo": REPO, "issue": issue, "state": state, **values}
    for name, (_, _, kind, required, default, _) in info.items():
        if required and default is None and name not in given:
            given[name] = "" if kind == "TEXT" else 0
    db.execute(f"INSERT INTO {FEEDER_TABLE} ({','.join(given)}) VALUES ({','.join('?' * len(given))})",
               tuple(given.values()))


def activate(db: sqlite3.Connection, tracker: str = "github", *, repo: str = REPO, now: float = 5.0) -> list[str]:
    return ownership.activate(db, "alice", {repo: tracker}, now)


def states(db: sqlite3.Connection) -> dict[str, str]:
    return {row.issue: row.state for row in ownership.rows(db)}


# -- markers -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "found", "foreign"),
    [
        (None, set(), None),
        ("Work", set(), None),
        (marker_line("alice"), {Marker("alice")}, None),
        ("<!--factory-owner:alice-->", {Marker("alice")}, None),
        (f"{marker_line('alice')}\n{marker_line('alice')}", {Marker("alice")}, None),
        (marker_line("bob"), {Marker("bob")}, "belongs to bob's Factory"),
        (f"{marker_line('alice')}\n{marker_line('bob')}", {Marker("alice"), Marker("bob")}, "several"),
        (released_line("alice"), {Marker("none", "alice")}, "let go by alice"),
        ("<!-- factory-owner: none -->", {Marker("none")}, "let go by its Factory"),
        ("<!-- factory-owner: -->", {Marker(ownership.UNREADABLE)}, "cannot be read"),
        ("<!-- factory-owner: al ice -->", {Marker(ownership.UNREADABLE)}, "cannot be read"),
        ("<!-- factory-owner: alice; to: bob -->", {Marker(ownership.UNREADABLE)}, "cannot be read"),
    ],
)
def test_the_markers_of_a_body(body: str | None, found: set[Marker], foreign: str | None) -> None:
    assert markers(body) == found
    reason = ownership.foreign_marker(body, "alice")
    assert reason is None if foreign is None else foreign in (reason or "")


@pytest.mark.parametrize("line", [marker_line("alice"), released_line("alice")])
@pytest.mark.parametrize(
    ("body", "kept"),
    [
        ("", ""),
        ("Work", "Work"),
        ("Work\n\nFixes #7\n", "Work\n\nFixes #7"),
        (f"Work\n{marker_line('bob')}\nMore\n{released_line('eve')}\n", "Work\nMore"),
        (f"Work {marker_line('bob')} more", "Work  more"),
        ("Work\n<!-- FACTORY-OWNER: ? -->", "Work"),
    ],
)
def test_a_marked_body_has_one_marker_and_keeps_its_text(line: str, body: str, kept: str) -> None:
    marked = with_marker(body, line)
    assert markers(marked) == markers(line)
    assert marked.count("factory-owner") == 1
    assert without_markers(marked).strip() == kept
    assert with_marker(marked, line) == marked


def test_removing_a_marker_does_not_put_another_together() -> None:
    text = "<!-- factory-<!-- factory-owner: x -->owner: bob -->"
    assert markers(without_markers(text)) == set()
    assert markers(with_marker(text, marker_line("alice"))) == {Marker("alice")}


# -- the database's binding ----------------------------------------------------------------


def test_a_database_is_bound_to_its_first_installation_until_adopted(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ownership.INSTALLATION_ENV, "one")
    assert ownership.binding_fault(db, "alice") is None, "nothing is bound yet"
    assert ownership.bind(db, "alice", 1.0) is None
    first = ownership.installation_id()
    monkeypatch.setenv(ownership.INSTALLATION_ENV, "two")
    assert ownership.installation_id() != first
    assert "another machine" in (ownership.bind(db, "alice", 2.0) or "")
    assert ownership.bind(db, "alice", 3.0, adopt=True) is None
    monkeypatch.setenv(ownership.INSTALLATION_ENV, "one")
    assert "another machine" in (ownership.binding_fault(db) or "")


@pytest.mark.parametrize("adopt", [False, True])
def test_a_database_keeps_its_slug(db: sqlite3.Connection, adopt: bool) -> None:
    ownership.bind(db, "alice", 1.0)
    assert "belongs to alice, but factory_owner is bob" in (ownership.bind(db, "bob", 2.0, adopt=adopt) or "")
    assert ownership.binding_fault(db) is None
    assert ownership.binding_fault(db, "alice") is None


def test_the_machine_id_is_not_shown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "id").write_text("machine-1\n", encoding="ascii")
    monkeypatch.delenv(ownership.INSTALLATION_ENV, raising=False)
    monkeypatch.setattr(ownership, "_MACHINE_ID_FILES", (tmp_path / "missing", tmp_path / "id"))
    ownership._machine_id.cache_clear()
    try:
        found = ownership.installation_id()
        assert ownership._machine_id() == "machine-1"
    finally:
        ownership._machine_id.cache_clear()
    assert len(found) == 32 and "machine-1" not in found


# -- a repo becomes shared -------------------------------------------------------------------


def test_activation_on_a_github_repo(db: sqlite3.Connection) -> None:
    for ticket, state in (("12", "building"), ("13", "merged"), ("14", "done"), ("15", "abandoned"), ("16", None)):
        track(db, ticket, state)
    feed(db, "7", ticket_id="12", pr_number="12", branch="factory/issue-7")
    feed(db, "8", "feeding", branch="factory/issue-8")
    feed(db, "9", "waiting-capacity")
    feed(db, "10", "closed", ticket_id="20", pr_number="20", branch="factory/issue-10")
    feed(db, "11", "done", ticket_id="21", pr_number="21", branch="factory/issue-11")
    assert activate(db) == [REPO]
    assert states(db) == {
        "7": "unconfirmed", "8": "unconfirmed", "pr:13": "owned", "pr:14": "owned", "pr:16": "unconfirmed",
    }
    seven = ownership.by_ticket(db, REPO, "12")
    assert seven is not None
    assert (seven.issue, seven.pr_number, seven.branch) == ("7", "12", "factory/issue-7")
    assert (seven.slug, seven.source, seven.claimed_at) == ("alice", "activation", 5.0)
    assert ownership.by_number(db, REPO, "16") == ownership.by_issue(db, REPO, "pr:16")


def test_activation_on_a_linear_repo(db: sqlite3.Connection) -> None:
    track(db, "APP-1")
    track(db, "APP-2", "merged")
    db.execute("INSERT INTO ticket_sources VALUES (?, 'APP-1', '12')", (REPO,))
    activate(db, "linear")
    assert {(row.issue, row.ticket_id, row.pr_number, row.state) for row in ownership.rows(db)} == {
        ("APP-1", "APP-1", "12", "unconfirmed"), ("APP-2", "APP-2", None, "owned"),
    }


def test_a_repo_that_stops_being_shared_and_starts_again(db: sqlite3.Connection) -> None:
    for ticket in ("12", "13"):
        track(db, ticket)
    put(db, "pr:13", "released", ticket_id="13")
    assert activate(db) == [REPO]
    row = ownership.by_ticket(db, REPO, "12")
    assert row is not None
    ownership.update(db, row, 6.0, state="owned", source="seed")
    track(db, "14")
    assert activate(db, now=7.0) == [], "an active repo takes in nothing"
    assert states(db) == {"pr:13": "released", "pr:12": "owned"}
    assert ownership.activate(db, "alice", {}, 8.0) == []
    assert ownership.shared_repos(db) == set() and not Blocked(db)(REPO, "13")
    assert activate(db, now=9.0) == [REPO]
    assert states(db) == {"pr:13": "released", "pr:12": "owned", "pr:14": "unconfirmed"}


def test_a_database_from_before_these_tables(tmp_path: Path) -> None:
    with sqlite3.connect(tmp_path / "old.db") as old:
        assert ownership.shared_repos(old) == set() and ownership.rows(old) == []
        assert ownership.binding_fault(old, "alice") is None
        assert ownership.by_issue(old, REPO, "7") is None and ownership.by_linear_id(old, "u-1") is None
        assert not Blocked(old)(REPO, "7")
        assert old.execute("SELECT name FROM sqlite_master").fetchall() == [], "reading makes no table"
        assert activate(old) == [REPO] and ownership.rows(old) == []


@pytest.mark.parametrize(
    ("values", "kept"),
    [({}, False), ({"pr_number": "12"}, True), ({"source": "takeover"}, True), ({"source": "activation"}, True)],
)
def test_only_a_claim_without_a_pull_request_is_forgotten(db: sqlite3.Connection, values: dict, kept: bool) -> None:
    put(db, "7", **values)
    put(db, "8")
    ownership.forget(db, REPO.upper(), "7")
    assert states(db) == ({"7": "owned"} if kept else {}) | {"8": "owned"}


def test_a_ticket_is_found_by_any_of_its_names_and_a_live_row_comes_first(db: sqlite3.Connection) -> None:
    named = {"ticket_id": "12", "pr_number": "12", "branch": "factory/issue-7", "linear_id": "u-1"}
    put(db, "7", **named)
    put(db, "pr:12", "released", now=9.0, **named | {"pr_number": None})
    for row in (
        ownership.by_ticket(db, "Acme/App", "12"), ownership.by_number(db, REPO, "12"),
        ownership.by_number(db, REPO, "7"), ownership.by_branch(db, REPO, "factory/issue-7"),
        ownership.by_linear_id(db, "u-1"),
    ):
        assert row is not None and row.issue == "7"
    assert ownership.by_number(db, OTHER, "12") is None


def test_a_pull_request_has_one_row(db: sqlite3.Connection) -> None:
    put(db, "pr:12", ticket_id="12", pr_number="12")
    put(db, "8", ticket_id="13", pr_number=None)
    put(db, "9", ticket_id=None, pr_number=None)
    put(db, "7", ticket_id="12", pr_number="12")
    assert states(db) == {"7": "owned", "8": "owned", "9": "owned"}


def test_a_ticket_let_go_is_not_taken_again_by_activation(db: sqlite3.Connection) -> None:
    put(db, "7", "released", ticket_id="12", pr_number="12")
    track(db, "12")
    activate(db)
    assert states(db) == {"7": "released"}


@pytest.mark.parametrize(
    ("branch", "issue", "named"),
    [
        ("factory/issue-7", "7", True), ("factory/bob/issue-7", "7", True), ("factory/bob/issue-77", "7", False),
        ("fix/issue-7", "7", False), ("app-1-say-hello", "APP-1", True), ("bob/APP-1-hello", "APP-1", True),
        ("app-12-say-hello", "APP-1", False), ("wapp-1-x", "APP-1", False), ("factory/app-1", "APP-1", True),
        ("app-2-follow-up-to-app-1", "APP-1", False), ("app-2-follow-up-to-app-1", "APP-2", True),
        ("sam-2/app-1-hello", "APP-1", True), ("app-1/step-2", "APP-1", True),
        ("app-1/app-2-part", "APP-1", False), ("app-1/app-2-part", "APP-2", True),
    ],
)
def test_the_branches_that_name_a_ticket(branch: str, issue: str, named: bool) -> None:
    assert ownership.names_ticket(branch, issue) is named


# -- what may run ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "tracked", "blocked", "unread"),
    [
        ("owned", True, False, False),
        ("unconfirmed", True, False, False),
        ("handing-off", True, True, False),
        ("released", True, True, True),
        (None, True, True, True),
        (None, False, False, False),
    ],
)
def test_what_is_blocked(db: sqlite3.Connection, state: str | None, tracked: bool, blocked: bool, unread: bool) -> None:
    activate(db)
    if tracked:
        track(db, "12")
        track(db, "12", repo=OTHER)
    if state is not None:
        put(db, "7", state, ticket_id="12")
    asked = Blocked(db)
    assert (asked(REPO.upper(), "12"), asked.unread(REPO, "12")) == (blocked, unread)
    assert not asked(OTHER, "12") and not asked.unread(OTHER, "12")


def test_a_live_row_outranks_a_released_one_of_the_same_ticket(db: sqlite3.Connection) -> None:
    activate(db)
    put(db, "7", ticket_id="12", now=2.0)
    put(db, "pr:12", "released", ticket_id="12", now=3.0)
    assert not Blocked(db)(REPO, "12")


def test_only_the_tickets_we_have_are_claimed(db: sqlite3.Connection, tmp_path: Path) -> None:
    activate(db)
    for ticket, state in (("1", "owned"), ("2", "handing-off"), ("3", "released"), ("4", "unconfirmed")):
        put(db, ticket, state)
        track(db, ticket)
    track(db, "5")
    db.commit()
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: 1.0)
    for repo in (REPO, OTHER):
        for ticket in "123456":
            request = JobRequest(repo=repo, ticket_id=ticket, action="build", recipient="claude",
                                 source_comment_id="go", timeout_seconds=60)
            queue.enqueue(request, dedupe_key=f"{repo}{ticket}")

    def claimable() -> dict[str, set[str]]:
        found: dict[str, set[str]] = {REPO: set(), OTHER: set()}
        for candidate in claim_order(db, "claude", now=1.0):
            found[candidate.repo].add(candidate.ticket_id)
        return found

    assert claimable() == {REPO: {"1", "4", "6"}, OTHER: set("123456")}
    ownership.bind(db, "alice", 1.0)
    db.execute(f"UPDATE {ownership.INSTANCE_TABLE} SET instance_id = 'elsewhere'")
    assert claimable() == {REPO: set(), OTHER: set("123456")}


@pytest.mark.parametrize("note", [ownership.HELD, ownership.TAKING])
def test_a_held_ticket_is_read_and_starts_nothing(db: sqlite3.Connection, note: str) -> None:
    activate(db)
    put(db, "12", note=note)
    assert (Blocked(db)(REPO, "12"), Blocked(db).unread(REPO, "12")) == (True, False)
