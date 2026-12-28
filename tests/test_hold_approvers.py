"""hold.approvers: more people than one may clear a hold, each only where trusted."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from lib import cli, project_rules
from lib.dispatcher import LabelEvent
from lib.factory_md import HoldConfig, parse_factory_md, trust_front_matter_changed
from lib.orch_yml import Approvals, hold_approver_findings, load_orch_yml
from lib.project_rules import FactoryRead
from tests.merge_queue_support import Board, sha
from tests.test_approver_credential import held_factory_md
from tests.test_approver_rule import RuleFlow, handled_outcome
from tests.test_dispatcher import comment
from tests.test_ship_hold import (
    HEAD,
    OK,
    TRUST_HOLD,
    TRUSTED_TEXT,
    VALID,
    TrustGh,
    approve,
    grok_jobs,
    hold_factory,
    live_ticket,
    parse,
    snapshot,
    workflow_state,
)
from tests.test_ship_hold import ready as seed_ready

MAX, ALICE, BOB = "maxharris1", "alice", "bob"
ON_ALICES_HOST = Approvals(logins=frozenset({ALICE}))
SHARED = HoldConfig(approver=MAX, approvers=(ALICE, BOB), paths=("src/view/**",))


def shared_factory():
    return replace(hold_factory(), hold=SHARED)


def held_flow(tmp_path: Path, approvals: Approvals) -> RuleFlow:
    flow = RuleFlow(tmp_path, approvals)
    seed_ready(flow.dispatcher, flow.queue)
    flow.dispatcher.process(snapshot(approve(), factory=shared_factory(), labels=("factory:hold",)))
    assert workflow_state(flow.queue) == "awaiting-ok"
    return flow


@pytest.mark.parametrize("author", [ALICE, "Alice"])
def test_a_listed_and_trusted_approver_clears_the_hold(tmp_path: Path, author: str) -> None:
    flow = held_flow(tmp_path, ON_ALICES_HOST)
    flow.dispatcher.process(snapshot(
        approve(), comment("ok-1", OK.format(head=HEAD), author=author, created_at=20),
        factory=shared_factory(), labels=("factory:hold",),
    ))
    assert workflow_state(flow.queue) == "merged"


@pytest.mark.parametrize(
    ("author", "approvals"),
    [
        pytest.param(MAX, ON_ALICES_HOST, id="listed-but-not-trusted-here"),
        pytest.param(BOB, ON_ALICES_HOST, id="also-listed-but-not-trusted-here"),
        pytest.param("carol", Approvals(logins=frozenset({ALICE, "carol"})), id="trusted-but-not-listed"),
        pytest.param("alice-bot", ON_ALICES_HOST, id="the-approvers-own-bot"),
        pytest.param("alice[bot]", ON_ALICES_HOST, id="an-app-login"),
    ],
)
def test_no_one_else_clears_the_hold(tmp_path: Path, author: str, approvals: Approvals) -> None:
    flow = held_flow(tmp_path, approvals)
    said = comment("ok-1", OK.format(head=HEAD), author=author, created_at=20)
    flow.dispatcher.process(snapshot(approve(), said, factory=shared_factory(), labels=("factory:hold",)))
    assert workflow_state(flow.queue) == "awaiting-ok"
    assert handled_outcome(flow.queue, "ok-1") == "rejected-hold-ok-author"

    removed = (LabelEvent("1", "unlabeled", "factory:hold", author, 15.0),)
    flow.dispatcher.process(snapshot(approve(), said, factory=shared_factory(), events=removed))
    assert workflow_state(flow.queue) == "awaiting-ok"


def test_a_listed_and_trusted_approver_clears_by_removing_the_label(tmp_path: Path) -> None:
    flow = held_flow(tmp_path, ON_ALICES_HOST)
    removed = (LabelEvent("1", "unlabeled", "factory:hold", ALICE, 15.0),)
    flow.dispatcher.process(snapshot(approve(), factory=shared_factory(), events=removed))
    assert workflow_state(flow.queue) == "merged"


@pytest.mark.parametrize(
    ("logins", "asked"),
    [({ALICE}, ALICE), ({BOB, ALICE}, ALICE), ({BOB, MAX}, MAX), ({"carol"}, MAX)],
)
def test_a_held_pr_asks_the_first_listed_approver_trusted_here(
    tmp_path: Path, logins: set[str], asked: str
) -> None:
    flow = held_flow(tmp_path, Approvals(logins=frozenset(logins)))
    with sqlite3.connect(flow.queue.path) as connection:
        assert connection.execute("SELECT approver FROM ship_holds").fetchall() == [(asked,)]
    assert f'from {asked}' in grok_jobs(flow.queue)[-1]["detail"]


def test_a_hold_recorded_for_one_approver_still_clears_after_the_list_is_added(tmp_path: Path) -> None:
    flow = RuleFlow(tmp_path, Approvals(logins=frozenset({MAX})))
    seed_ready(flow.dispatcher, flow.queue)
    before = replace(hold_factory(), hold=HoldConfig(approver=MAX))
    flow.dispatcher.process(snapshot(approve(), factory=before, labels=("factory:hold",)))
    flow.dispatcher.process(snapshot(
        approve(), comment("ok-1", OK.format(head=HEAD), author=MAX, created_at=20),
        factory=shared_factory(), labels=("factory:hold",),
    ))
    assert workflow_state(flow.queue) == "merged"


@pytest.mark.parametrize(("author", "merges"), [(ALICE, True), (MAX, False), ("carol", False)])
def test_the_merge_queue_reads_the_same_set(tmp_path: Path, author: str, merges: bool) -> None:
    board = Board(tmp_path, ship="merge", hold=SHARED,
                  approvals=Approvals(logins=frozenset({ALICE, "carol"})))
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    pr.labels = ("factory:hold",)
    pr.label_events = (LabelEvent("1", "labeled", "factory:hold", BOB, board.now[0]),)
    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()

    board.post(pr, "ok-1", OK.format(head=pr.head), author)
    board.poll()

    assert board.actions.merges == ([(True, sha(1))] if merges else [])


@pytest.mark.parametrize(("author", "stops"), [(ALICE, True), (MAX, False)])
def test_a_stop_in_the_merge_queue_counts_from_the_same_set(tmp_path: Path, author: str, stops: bool) -> None:
    board = Board(tmp_path, ship="merge", hold=SHARED, approvals=ON_ALICES_HOST)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    board.post(pr, "stop-1", "/stop\n", author)
    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()
    assert board.actions.merges == ([] if stops else [(True, sha(1))])


# --- who counts, without approver_logins ------------------------------------------


def test_without_approver_logins_a_bot_carrying_login_added_to_the_list_does_not_count() -> None:
    trusted = {ALICE: {"grok-bot"}, "worker": {"claude-bot"}, "ci[bot]": {"codex-bot"}}
    hold = HoldConfig(approver="worker", approvers=(ALICE, "worker2", "WORKER"))
    assert Approvals().hold_approvers(hold, trusted) == ("worker", ALICE)
    assert Approvals().hold_approvers(HoldConfig(approver=ALICE, approvers=("worker",)), trusted) == (ALICE,)
    listed = Approvals(logins=frozenset({"worker"}))
    assert listed.hold_approvers(HoldConfig(approver=ALICE, approvers=("worker",)), trusted) == ("worker",)


# --- the PR's own factory.md -------------------------------------------------------


def test_a_pr_that_adds_itself_an_approver_is_judged_by_the_base_list() -> None:
    head = TRUSTED_TEXT.replace("approver: maxharris1", "approver: maxharris1\n  approvers: [mallory]")
    assert head != TRUSTED_TEXT and "approvers" not in TRUST_HOLD

    found, errors = live_ticket(TrustGh(TRUSTED_TEXT, head))

    assert errors == []
    assert found.factory_md_trust_changed is True
    assert found.factory.hold is not None
    assert found.factory.hold.listed_approvers == ("maxharris1",)


@pytest.mark.parametrize("after", ["", "approvers: [alice]", "approvers: [alice, bob, carol]"])
def test_every_edit_of_the_list_is_a_trust_change(after: str) -> None:
    text = "---\nhold:\n  approver: max\n  {}\n---\n"
    assert trust_front_matter_changed(text.format("approvers: [alice, bob]"), text.format(after))
    assert not trust_front_matter_changed(
        text.format("approvers: [alice, bob]"), text.format("approvers: [alice, bob]") + "prose\n"
    )


# --- factory.md and check-config ----------------------------------------------------


def test_factory_md_reads_the_list() -> None:
    config, findings = parse(hold={"approver": "max", "approvers": ["alice", "Max", "bob"]})
    assert findings == []
    assert config.hold.approver == "max"
    assert config.hold.listed_approvers == ("max", "alice", "bob")


@pytest.mark.parametrize(
    ("hold", "message"),
    [
        ({"approver": "max", "approvers": "alice"}, "hold.approvers must be a list of GitHub logins"),
        ({"approver": "max", "approvers": ["alice[bot]"]}, "hold.approvers[0] must be a GitHub login"),
        ({"approver": "max", "approvers": ["alice", 7]}, "hold.approvers[1] must be a GitHub login"),
        ({"approvers": ["alice"]}, "hold.approvers needs hold.approver"),
        ({"approver": ["max", "alice"]}, "hold.approver must be a GitHub login"),
    ],
)
def test_a_bad_list_is_refused_and_ships_nothing_when_read_leniently(hold: dict, message: str) -> None:
    config, findings = parse(hold=hold)
    assert config is None
    assert message in [item.message for item in findings]

    lenient, _findings = parse_factory_md(
        f"---\n{yaml.safe_dump({**VALID, 'hold': hold})}---\n", strict=False
    )
    assert lenient is not None and message in lenient.gate_faults


ORCH = """\
poll_seconds: 30
projects:
  - repo: owner/repo
trusted_logins:
  maxharris1: [grok-bot]
  claude-login: [claude-bot]
"""


def check(tmp_path: Path, orch_text: str, approver: str, *others: str) -> int:
    orch = tmp_path / "orch.yml"
    orch.write_text(orch_text, encoding="utf-8")
    path = held_factory_md(tmp_path, approver)
    path.write_text(path.read_text(encoding="utf-8").replace(
        f"  approver: {approver}\n", f"  approver: {approver}\n  approvers: [{', '.join(others)}]\n", 1,
    ), encoding="utf-8")
    return cli._check_config(["--orch", str(orch), "--factory", str(path)])


def test_check_config_accepts_a_host_that_trusts_only_one_listed_approver(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check(tmp_path, ORCH + "approver_logins: [alice]\n", MAX, ALICE, BOB) == 0
    err = capsys.readouterr().err
    assert "warning: hold.approver maxharris1 is not trusted to approve here" in err
    assert "warning: hold.approvers bob is not trusted to approve here" in err
    assert "error" not in err


@pytest.mark.parametrize(
    ("orch", "where"),
    [("approver_logins: [carol]\n", "in approver_logins"), ("", "a trusted_logins key")],
)
def test_check_config_refuses_a_host_that_trusts_no_listed_approver(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], orch: str, where: str
) -> None:
    assert check(tmp_path, ORCH + orch, "max", ALICE, BOB) == 1
    assert (
        f"no login in hold.approver and hold.approvers (max, alice, bob) is {where}"
        in capsys.readouterr().err
    )


def test_check_config_names_a_bot_carrying_login_anywhere_in_the_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check(tmp_path, ORCH + "approver_logins: [maxharris1, claude-login]\n", MAX, "claude-login") == 0
    assert (
        "warning: hold.approvers claude-login carries harness bot claude-bot: that bot could clear its own hold"
        in capsys.readouterr().err
    )


def test_check_config_says_when_a_bot_carrying_login_does_not_count(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check(tmp_path, ORCH, MAX, "claude-login") == 0
    assert "it clears no hold here unless approver_logins names it" in capsys.readouterr().err


# --- the dashboard's copy -------------------------------------------------------------


def test_the_projects_table_keeps_who_may_clear_a_hold_here(tmp_path: Path) -> None:
    with sqlite3.connect(tmp_path / "d.db") as connection:
        connection.execute(
            "CREATE TABLE project_holds (repo TEXT PRIMARY KEY, label TEXT NOT NULL, approver TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO project_holds VALUES ('owner/repo', 'factory:hold', 'max')")
        assert project_rules.read_holds(connection)["owner/repo"] == ("factory:hold", "max", ())
        project_rules.ensure_table(connection)
        rule = Approvals(logins=frozenset({BOB, ALICE}))
        project_rules.record_reads(
            connection, [FactoryRead("owner/repo", shared_factory(), None)], 1.0,
            lambda hold: rule.hold_approvers(hold, {}),
        )
        assert project_rules.read_holds(connection)["owner/repo"] == ("factory:hold", ALICE, (ALICE, BOB))


def test_a_trusted_login_that_carries_a_bot_is_not_called_untrusted(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(
        "poll_seconds: 60\ntrusted_logins: {bob: [claude-bot]}\nprojects:\n  - {repo: a/b, factory_ref: main}\n",
        encoding="utf-8",
    )
    config, _ = load_orch_yml(path)
    assert config is not None
    found = hold_approver_findings(config, HoldConfig(approver="max", approvers=("bob",)))
    assert [item.message for item in found if item.severity == "error"] == [
        "no listed login may clear a hold here; name one in approver_logins"
    ]
