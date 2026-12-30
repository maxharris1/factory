import hashlib
import sqlite3
from contextlib import closing

import pytest

from lib import max_actions, ownership
from lib.orch_yml import Approvals, load_approvals
from tests.test_dashboard import add_ticket, make_db

REPO = "owner/repo"
HEAD = "a" * 40


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "orch.db"
    make_db(path)
    with closing(sqlite3.connect(path)) as connection:
        yield connection


def source_row(db, ticket, source, pr):
    db.execute(
        "INSERT INTO ticket_sources (repo, ticket_id, source, pr_number) VALUES (?, ?, ?, ?)",
        (REPO, ticket, source, pr),
    )


@pytest.mark.parametrize("tracker,ticket,source,pr,channel", [
    ("linear", "ENG-7", None, None, "pre-pr-linear"),
    ("linear", "ENG-7", "ENG-7", "42", "pr-backed"),
    ("github", "42", "#7", "42", "pr-backed"),
    ("github", "7", "#7", None, "github-issue"),
])
def test_channel_classifies_pre_pr_linear_pr_backed_and_github_issue(db, tracker, ticket, source, pr, channel):
    add_ticket(db, REPO, ticket, tracker=tracker)
    if source:
        source_row(db, ticket, source, pr)
    context = max_actions.ticket_action_context(db, REPO.upper(), ticket)
    assert context == max_actions.TicketActionContext(
        REPO, ticket, tracker, pr, channel, None, max_actions.ticket_wait(db, REPO, ticket),
    )
    assert db.in_transaction


@pytest.mark.parametrize("tracker,ticket,source,pr", [
    ("unknown", "42", "#7", "42"),
    ("linear", "eng-7", None, None),
    ("linear", "ENG-7", "ENG-7", "bad"),
    ("linear", "ENG-7", "#7", None),
    ("github", "0", None, None),
    ("github", "ENG-7", None, None),
    ("github", "7", "#0", None),
    ("github", "7", "7", "0"),
])
def test_context_fails_closed(db, tracker, ticket, source, pr):
    add_ticket(db, REPO, ticket, tracker=tracker)
    if source:
        source_row(db, ticket, source, pr)
    assert max_actions.ticket_action_context(db, REPO, ticket) is None


def test_untracked_and_foreign_tickets_have_no_context(db):
    source_row(db, "42", "#7", "42")
    assert max_actions.ticket_action_context(db, REPO, "42") is None
    ownership.activate(db, "local", {REPO: "github"}, 0)
    add_ticket(db, REPO, "42")
    assert max_actions.ticket_action_context(db, REPO, "42") is None


@pytest.mark.parametrize("table", ["tracked_tickets", "ticket_state", "ticket_sources"])
def test_missing_tables(db, table):
    add_ticket(db, REPO, "ENG-7", tracker="linear")
    add_ticket(db, REPO, "42")
    source_row(db, "42", "#7", "42")
    db.execute(f"DROP TABLE {table}")
    github = max_actions.ticket_action_context(db, REPO, "42")
    linear = max_actions.ticket_action_context(db, REPO, "ENG-7")
    if table == "ticket_sources":
        assert github is not None
        assert (github.channel, github.pr_number) == ("pr-backed", "42")
        assert linear.channel == "pre-pr-linear"
    else:
        assert github is None
        assert linear is None


def test_wait_still_works_without_tracker_but_context_fails_closed(db):
    add_ticket(db, REPO, "ENG-7", tracker="linear", state="waiting-max")
    db.execute("ALTER TABLE tracked_tickets DROP COLUMN tracker")
    assert max_actions.ticket_wait(db, REPO, "ENG-7").wait.why == "question"
    assert max_actions.ticket_action_context(db, REPO, "ENG-7") is None


def test_context_reads_a_read_only_database(db, tmp_path):
    add_ticket(db, REPO, "ENG-7", tracker="linear")
    add_ticket(db, REPO, "42", state="awaiting-ok")
    db.execute(
        "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
        "VALUES (?, '42', ?, 'alice', 'label', '123', 0)", (REPO, HEAD),
    )
    db.commit()
    path = tmp_path / "orch.db"
    before = hashlib.sha256(path.read_bytes()).digest()
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as reader:
        assert max_actions.ticket_action_context(reader, REPO, "ENG-7").channel == "pre-pr-linear"
        github = max_actions.ticket_action_context(reader, REPO, "42")
        assert github is not None
        assert (github.channel, github.pr_number, github.head) == ("pr-backed", "42", HEAD)
        assert reader.total_changes == 0
        assert not reader.in_transaction
    assert hashlib.sha256(path.read_bytes()).digest() == before


@pytest.mark.parametrize("pr", [None, "42"])
def test_plan_size_wait_offers_approve_plan_and_split_through_actions(db, pr):
    add_ticket(db, REPO, "ENG-7", tracker="linear", state="waiting-max", paused_action="plan")
    source_row(db, "ENG-7", "ENG-7", pr)
    db.execute("UPDATE ticket_state SET paused_question_id = '123', paused_head = ?", (HEAD,))
    db.execute(
        "INSERT INTO plan_events (repo, ticket_id, comment_id, outcome) VALUES (?, 'ENG-7', '123', 'waiting-max-size')",
        (REPO,),
    )
    context = max_actions.ticket_action_context(db, REPO, "ENG-7")
    assert context.head is None
    found = context.ticket_wait
    assert found.wait == max_actions.Wait("plan-size", "123")
    assert found.actions == max_actions.applicable(found.wait, hand_off=True)
    assert {"approve-plan", "split"} <= set(found.actions)


@pytest.mark.parametrize("pr,reason,head,expected", [
    ("42", "label", HEAD, HEAD),
    ("42", "visual-qa-review", HEAD, HEAD),
    ("42", "label", HEAD.upper(), None),
    ("42", "label", HEAD[:7], None),
    (None, "label", HEAD, None),
])
def test_head_is_the_asked_head_or_none(db, pr, reason, head, expected):
    add_ticket(db, REPO, "ENG-7", tracker="linear", state="awaiting-ok")
    source_row(db, "ENG-7", "ENG-7", pr)
    db.execute(
        "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
        "VALUES (?, 'ENG-7', ?, 'alice', ?, '123', 0)", (REPO, head, reason),
    )
    assert max_actions.ticket_action_context(db, REPO, "ENG-7").head == expected


def test_parked_qa_uses_paused_head(db):
    add_ticket(db, REPO, "42", state="waiting-max", paused_action="qa")
    source_row(db, "42", "#7", "42")
    db.execute("UPDATE ticket_state SET paused_head = ?", (HEAD,))
    db.executemany(
        "INSERT INTO qa_runs (job_id, run_id, repo, ticket_id, head, round, scope, runner, arm, "
        "state, result, started_at) VALUES (?, ?, ?, '42', ?, 1, 'full', 'claude-cloud', 'primary', ?, 'BLOCKED', 0)",
        [("j1", "q1", REPO, HEAD, "stale"), ("j2", "q2", REPO, HEAD, "reported")],
    )
    context = max_actions.ticket_action_context(db, REPO, "42")
    assert context.ticket_wait.wait.why == "qa-parked"
    assert context.head == HEAD


@pytest.mark.parametrize("actor,approver,approvals,expected", [
    ("alice", None, Approvals(), False),
    ("alice", "", Approvals(), False),
    (None, "alice", Approvals(), False),
    (42, "alice", Approvals(), False),
    ("alice", 42, Approvals(), False),
    ("codex-bot", "codex-bot", Approvals(logins=frozenset({"codex-bot"})), False),
    ("bad login", "bad login", Approvals(), False),
    ("bob", "alice", Approvals(logins=frozenset({"bob"})), False),
    ("alice", "alice", Approvals(logins=frozenset({"bob"})), False),
    ("alice", "alice", Approvals(app_trust=True), False),
    ("Alice", "alice", None, False),
    ("Alice", "alice", Approvals(), True),
    ("Alice", "alice", Approvals(logins=frozenset({"alice"})), True),
])
def test_authority_fails_closed(actor, approver, approvals, expected):
    assert max_actions.is_authorized_actor(actor, approver=approver, approvals=approvals) is expected


@pytest.mark.parametrize("config", [
    None,
    "approver_logins: [bob",
    "approver_logins: [bob]\napprover_gh_config_dir: relative/path",
], ids=["missing", "invalid-yaml", "relative-path"])
def test_failed_approval_load_denies_dashboard_approver(tmp_path, config):
    path = tmp_path / "orch.yml"
    if config is not None:
        path.write_text(config)
    approvals, findings = load_approvals(path)
    assert findings and approvals is None
    assert not max_actions.is_authorized_actor("alice", approver="alice", approvals=approvals)


def test_authority_requires_approvals_argument():
    with pytest.raises(TypeError, match="approvals"):
        max_actions.is_authorized_actor("alice", approver="alice")
