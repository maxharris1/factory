"""local_finish_line_cap: this Factory stops at the handoff, whatever factory.md says."""

from __future__ import annotations

import contextlib
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from lib import orch_yml
from lib.brief.context import _ship_line
from lib.dispatcher import ShipError, TicketRef
from lib.factory_md import CheckCommand, HoldConfig, capped, parse_factory_md
from lib.github_actions import GitHubAdapterError
from lib.orch_yml import Approvals, OrchConfig, load_orch_yml
from lib.queue import LOCAL_GATE_PASSED, PRE_READY_UNAVAILABLE
from lib.waiter import GhContextSource
from tests.merge_queue_support import PR, REPO, Board, sha
from tests.test_broken_gate_block import World, text
from tests.test_dispatcher import VERDICT
from tests.test_github_only_project import PR_HEAD, gh_comment
from tests.test_owner_stop import OWNER, TRACY, StopBoard, after_board
from tests.test_unavailable_check_waits import _hand_over, _passes, _queued
from tests.test_waiter import FakeRun, contents

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

CAP = "ready-for-review"
FLAGS = "SELECT reason, detail FROM needs_attention WHERE ticket_id = '51'"
KEY = f"local_finish_line_cap: {CAP}\n"
BASE = "poll_seconds: 60\ntrusted_logins: {alice: [grok-bot]}\n"
SHIPS = [("merge", ""), ("handoff", "finish_line: merge\n"), ("after:tracy-site", ""), ("handoff", "")]


class RetryableFailure(ShipError):
    write_confirmed = False
    retryable = True


def orch(tmp_path: Path, top: str = "", project: str = "") -> tuple[OrchConfig | None, list[str]]:
    path = tmp_path / "orch.yml"
    path.write_text(
        f"{BASE}{top}projects:\n  - repo: a/one\n    factory_ref: main\n{project}"
        "  - repo: a/two\n    factory_ref: main\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(path)
    return config, [item.message for item in findings]


@pytest.mark.parametrize(
    ("top", "project", "caps"),
    [("", "", [None, None]), (KEY, "", [CAP, CAP]), ("", f"    {KEY}", [CAP, None]), (KEY, f"    {KEY}", [CAP, CAP])],
)
def test_either_level_caps_a_project(tmp_path: Path, top: str, project: str, caps: list) -> None:
    config, messages = orch(tmp_path, top, project)
    assert config is not None and messages == []
    assert [item.local_finish_line_cap for item in config.projects] == caps


@pytest.mark.parametrize("value", ["merge", "none", "", "false", "[ready-for-review]"])
def test_any_other_value_is_an_error_at_both_levels(tmp_path: Path, value: str) -> None:
    line = f"local_finish_line_cap: {value}\n"
    assert orch(tmp_path, line) == (None, [f"local_finish_line_cap must be {CAP}"])
    # A project cannot lift the cap of the whole Factory.
    assert orch(tmp_path, KEY, f"    {line}") == (None, [f"projects[0].local_finish_line_cap must be {CAP}"])


def test_the_cap_is_a_trust_key_at_both_levels() -> None:
    assert "local_finish_line_cap" in orch_yml.TRUST_KEYS
    base = "projects: [{repo: a/b}]\n"
    assert orch_yml.trust_changed(base, base + KEY)
    assert orch_yml.trust_changed(f"projects: [{{repo: a/b, {KEY.strip()}}}]\n", base)


@pytest.mark.parametrize(("ship", "block"), SHIPS)
def test_a_capped_config_ends_at_the_handoff_and_keeps_the_rest(ship: str, block: str) -> None:
    config, _ = parse_factory_md(text(block, ship))
    assert config is not None
    result = capped(config, CAP)
    assert (result.ship, result.finish_line) == ("handoff", CAP)
    assert replace(result, ship=config.ship, finish_line=config.finish_line) == config
    assert capped(result, CAP) == result
    assert capped(config, None) is config


# --- the poller ----------------------------------------------------------------


def cap(world: World) -> None:
    config = world.source.config
    projects = tuple(replace(item, local_finish_line_cap=CAP) for item in config.projects)
    world.source.config = replace(config, projects=projects)


class CappedWorld(World):
    def restart(self) -> None:
        cap(self)
        super().restart()


@pytest.mark.parametrize("mergeable", [True, None])
@pytest.mark.parametrize(("ship", "block"), SHIPS)
def test_an_approved_pr_is_handed_off_and_never_merged(
    tmp_path: Path, ship: str, block: str, mergeable: bool | None
) -> None:
    world = CappedWorld(tmp_path, text(block, ship))
    world.gh.pull["mergeable"] = mergeable
    world.review()
    world.polls(2)
    world.gh.pull["mergeable"] = True
    world.gh.comments.append(
        gh_comment(9003, f"<!-- orch:v1 kind=ok from=tracy-site role=approver head={PR_HEAD} -->", minute=9)
    )
    world.polls(4)
    assert len(world.actions.handoffs) == 1
    assert world.actions.merges == world.actions.fast_forwards == world.actions.approvals == []
    assert world.rows("SELECT workflow_state FROM ticket_state") == [("handed-off",)]


@pytest.mark.parametrize(("ship", "block"), SHIPS[:3])
def test_without_the_cap_the_same_pr_goes_on_to_a_merge(tmp_path: Path, ship: str, block: str) -> None:
    world = World(tmp_path, text(block, ship))
    world.review()
    world.polls(4)
    assert world.actions.merges or world.actions.approvals or world.actions.handoffs
    assert world.rows("SELECT workflow_state FROM ticket_state") != [("handed-off",)]


@pytest.mark.parametrize("queued", ["merge-queue", "waiting-external"])
def test_a_pr_that_already_waits_for_its_merge_is_handed_off(
    tmp_path: Path, queued: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, text("finish_line: merge\n") if queued == "merge-queue" else text(ship="after:tracy-site"))
    monkeypatch.setattr(world.actions, "branch_tip", lambda ticket, branch: world.shipped_tip(), raising=False)
    world.gh.pull["mergeable"] = None if queued == "merge-queue" else True
    world.review()
    world.polls(2)
    assert world.rows("SELECT workflow_state FROM ticket_state") == [(queued,)]

    cap(world)
    world.restart()
    world.gh.pull["mergeable"] = True
    world.gh.comments.append(
        gh_comment(9003, f"<!-- orch:v1 kind=ok from=tracy-site role=approver head={PR_HEAD} -->", minute=9)
    )
    world.polls(4)
    assert world.actions.merges == world.actions.fast_forwards == []
    assert len(world.actions.handoffs) == 1
    assert world.rows("SELECT workflow_state FROM ticket_state") == [("handed-off",)]
    assert world.errors() == world.rows(FLAGS) == []


def test_a_queued_pr_that_cannot_be_handed_off_is_left_to_a_person(tmp_path: Path) -> None:
    world = World(tmp_path, text("finish_line: merge\n"))
    world.gh.pull["mergeable"] = None
    world.review()
    world.polls(2)
    # Its approval is gone: nothing here may hand it off.
    world.gh.comments[:] = [item for item in world.gh.comments if item["id"] != 9002]
    cap(world)
    world.restart()
    world.polls(4)
    ((reason, detail),) = world.rows(FLAGS)
    assert reason == "ship-failed" and "no approval recorded for that merge covers its newest commit" in detail
    assert world.actions.merges == world.actions.handoffs == []

    world.dispatcher.record_terminal("maxharris1/factory", "51", "merged")
    assert world.rows(FLAGS) == []


def _capped_board(board: Board, pr: PR) -> list[str]:
    board.factory = capped(board.factory, CAP)
    board.actions.handoffs.clear()
    pr.mergeable, pr.mergeable_state = True, "clean"
    for _ in range(4):
        board.poll()
    assert board.actions.merges == []
    with board.queue.connect() as connection:
        rows = connection.execute("SELECT detail FROM needs_attention WHERE reason = 'ship-failed'").fetchall()
    return [str(row[0]) for row in rows]


def test_a_queued_pr_waits_for_a_head_check_that_could_not_run(tmp_path: Path) -> None:
    board, pr = _queued(tmp_path)
    board.factory = replace(board.factory, rounds_high=1)
    job, ready = _hand_over(board, pr, sha(2), "r2", PRE_READY_UNAVAILABLE)
    assert _capped_board(board, pr) == []
    assert board.actions.handoffs == [] and board.state("42")["workflow_state"] == "merge-queue"

    _passes(board, job, ready, sha(2))
    assert _capped_board(board, pr) == []
    assert len(board.actions.handoffs) == 1 and board.state("42")["workflow_state"] == "handed-off"


@pytest.mark.parametrize("verdict", ["REVISE", "BLOCKED"])
def test_a_late_objection_to_a_queued_pr_is_left_to_a_person(tmp_path: Path, verdict: str) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.post(pr, "late", VERDICT.format(round="1/3", head=pr.head, verdict=verdict, risk="high"), "codex-login")
    (detail,) = _capped_board(board, pr)
    assert "a later review objects to it" in detail
    assert board.actions.handoffs == []


@pytest.mark.parametrize("how", ["comment", "review", "draft"])
def test_the_approvers_stop_keeps_a_queued_pr_from_the_handoff(tmp_path: Path, how: str) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.stop(pr, how)
    (detail,) = _capped_board(board, pr)
    assert "its approver stopped it" in detail
    assert board.actions.handoffs == []

    board.now[0] += 10
    board.post(pr, "ok-1", f"/ok {pr.head}", OWNER)
    assert _capped_board(board, pr) == []
    assert len(board.actions.handoffs) == 1 and board.state("42")["workflow_state"] == "handed-off"


def _gated_board(tmp_path: Path) -> tuple[StopBoard, PR]:
    """A queued PR whose handoff under the cap waits for ci.local_gate."""
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.factory = replace(board.factory, ci_local_gate=CheckCommand("make gate", 60), ci_branches=("release",))
    snapshot = board.snapshot
    board.snapshot = lambda item, *, fresh=False: replace(  # type: ignore[method-assign]
        snapshot(item, fresh=fresh), pr_base="main"
    )
    assert _capped_board(board, pr) == [] and board.actions.handoffs == []
    assert board.state("42")["workflow_state"] == "ship"
    return board, pr


def _gate_passes(board: Board) -> None:
    with board.queue.connect() as connection:
        job = connection.execute("SELECT id FROM jobs WHERE action = 'build'").fetchone()[0]
        ready = connection.execute(
            "SELECT comment_id FROM handled_comments WHERE comment_id LIKE 'ready%'"
        ).fetchone()[0]
    board.queue.record_head_check(
        job, event=LOCAL_GATE_PASSED, comment_id=ready, head=sha(1), command="make gate"
    )


def test_a_stop_while_the_handoff_waits_for_the_gate_holds_it(tmp_path: Path) -> None:
    board, pr = _gated_board(tmp_path)
    board.stop(pr, "comment")
    _gate_passes(board)
    (detail,) = _capped_board(board, pr)
    assert "its approver stopped it" in detail and board.actions.handoffs == []

    pr.comments = [item for item in pr.comments if item.id != "stop-1"]
    assert _capped_board(board, pr) == []
    assert len(board.actions.handoffs) == 1 and board.state("42")["workflow_state"] == "handed-off"


def test_an_objection_while_the_handoff_waits_for_the_gate_is_told(tmp_path: Path) -> None:
    board, pr = _gated_board(tmp_path)
    board.post(pr, "late", VERDICT.format(round="1/3", head=pr.head, verdict="REVISE", risk="high"), "codex-login")
    _gate_passes(board)
    (detail,) = _capped_board(board, pr)
    assert "a later review objects to it" in detail and board.actions.handoffs == []


@pytest.mark.parametrize("waiting", ["queue", "gate"])
@pytest.mark.parametrize("verdict", ["REVISE", "BLOCKED"])
def test_an_unregistered_objection_keeps_a_capped_pr_from_the_handoff(
    tmp_path: Path, waiting: str, verdict: str
) -> None:
    board, pr = _gated_board(tmp_path) if waiting == "gate" else (StopBoard(tmp_path), None)
    pr = pr or board.queued()
    board.post(pr, "late", VERDICT.format(round="1/3", head=pr.head, verdict=verdict, risk="high"), OWNER)
    if waiting == "gate":
        _gate_passes(board)
    (detail,) = _capped_board(board, pr)
    assert "a later review objects to it" in detail and board.actions.handoffs == []

    board.now[0] += 10
    board.post(pr, "ok-1", f"/ok {pr.head}", OWNER)
    assert _capped_board(board, pr) == []
    assert len(board.actions.handoffs) == 1 and board.state("42")["workflow_state"] == "handed-off"


def test_deleting_an_objection_does_not_hand_a_queued_pr_off(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.post(pr, "late", VERDICT.format(round="1/3", head=pr.head, verdict="REVISE", risk="high"), "codex-login")
    board.poll()
    pr.comments = [item for item in pr.comments if item.id != "late"]
    (detail,) = _capped_board(board, pr)
    assert "a later review objects to it" in detail and board.actions.handoffs == []


@pytest.mark.parametrize("older", ["another commit", "completed", "failed", "refused"])
def test_a_deleted_approval_is_told_though_an_older_one_remains(tmp_path: Path, older: str) -> None:
    board, pr = _gated_board(tmp_path)
    (approve,) = [item for item in pr.comments if "verdict=APPROVE" in item.body]
    with board.queue.connect() as connection:
        connection.execute("UPDATE ship_intents SET comment_id = 'approve-2' WHERE comment_id = ?", (approve.id,))
        connection.execute(
            "INSERT INTO ship_intents (repo, ticket_id, comment_id, policy, status, head)"
            " SELECT repo, ticket_id, ?, 'merge', ?, head FROM ship_intents",
            (approve.id, "failed" if older == "failed" else "completed"),
        )
        if older == "refused":
            connection.execute("DELETE FROM ship_intents WHERE comment_id = ?", (approve.id,))
    if older == "another commit":
        pr.head, pr.ci[sha(2)] = sha(2), "success"
    (detail,) = _capped_board(board, pr)
    assert "covers its newest commit" in detail and board.actions.handoffs == []


@pytest.mark.parametrize("told", [True, False])
def test_a_later_handoff_that_failed_keeps_its_own_reason_if_it_gave_one(tmp_path: Path, told: bool) -> None:
    board, pr = _gated_board(tmp_path)
    (approve,) = [item for item in pr.comments if "verdict=APPROVE" in item.body]
    with board.queue.connect() as connection:
        connection.execute("UPDATE ship_intents SET comment_id = 'approve-0' WHERE comment_id = ?", (approve.id,))
        connection.execute(
            "INSERT INTO ship_intents (repo, ticket_id, comment_id, policy, status, head, redrive)"
            " SELECT repo, ticket_id, ?, 'handoff', 'failed', head, 'spent' FROM ship_intents", (approve.id,),
        )
    if told:
        board.dispatcher.flag_attention(REPO, "42", "ship-failed", "the real reason")
    (detail,) = _capped_board(board, pr)
    assert detail == "the real reason" if told else "covers its newest commit" in detail


def test_a_stopped_pr_whose_checks_fail_meanwhile_is_handed_off_later(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    pr = board.queued()
    board.stop(pr, "comment")
    assert "its approver stopped it" in _capped_board(board, pr)[0]
    pr.ci[sha(1)] = "failure"
    assert "its checks failed" in _capped_board(board, pr)[0]
    pr.ci[sha(1)] = "success"
    pr.comments = [item for item in pr.comments if item.id != "stop-1"]
    assert _capped_board(board, pr) == [] and len(board.actions.handoffs) == 1


def test_a_stopped_pr_goes_on_to_its_merge_once_the_cap_is_gone(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    board.factory = replace(board.factory, ship="merge")
    pr, factory = board.queued(), board.factory
    board.stop(pr, "comment")
    assert len(_capped_board(board, pr)) == 1
    board.factory = factory
    pr.comments = [item for item in pr.comments if item.id != "stop-1"]
    board.mergeable(pr)
    assert pr.merged


@pytest.mark.parametrize(("change", "said"), [("red", "its checks failed"), ("push", "covers its newest commit"), ("deleted", "covers its newest commit")])
def test_a_waiting_handoff_that_ends_is_told(tmp_path: Path, change: str, said: str) -> None:
    board, pr = _gated_board(tmp_path)
    if change == "red":
        pr.ci[sha(1)] = "failure"
    elif change == "deleted":
        pr.comments = [item for item in pr.comments if "verdict=APPROVE" not in item.body]
    else:
        pr.head, pr.ci[sha(2)] = sha(2), "success"
    (detail,) = _capped_board(board, pr)
    assert said in detail and board.actions.handoffs == []


def test_a_handoff_that_was_never_a_merge_keeps_its_own_failure(tmp_path: Path) -> None:
    board = StopBoard(tmp_path)
    board.factory = replace(board.factory, ship="handoff", finish_line="ready-for-review")

    def refuse(*_args: object) -> None:
        raise RetryableFailure("boom")

    handoff, board.actions.handoff = board.actions.handoff, refuse  # type: ignore[method-assign]
    pr = board.open("42", sha(1))
    pr.changed_files = ("README.md",)
    board.factory = capped(board.factory, CAP)
    board.build_and_approve(pr)
    board.post(pr, "late", VERDICT.format(round="1/3", head=pr.head, verdict="REVISE", risk="high"), "codex-login")
    board.actions.handoff = handoff  # type: ignore[method-assign]
    details = _capped_board(board, pr)
    assert all("local_finish_line_cap" not in detail for detail in details)


def test_the_external_approvers_stop_counts_under_the_cap(tmp_path: Path) -> None:
    board = after_board(tmp_path, "ready-for-review")
    board.dispatcher.approvals = Approvals(app_trust=True, logins=frozenset({OWNER}))
    board.dispatcher.holds.approvals = board.dispatcher.approvals
    pr = board.open("42", sha(1))
    board.build_and_approve(pr)
    assert board.state("42")["workflow_state"] == "waiting-external"
    board.stop(pr, "comment", TRACY)
    (detail,) = _capped_board(board, pr)
    assert "its approver stopped it" in detail
    assert board.actions.handoffs == board.actions.fast_forwards == []


@pytest.mark.parametrize("hold", [None, HoldConfig(approver=OWNER)])
def test_the_external_approvers_ok_answers_an_objection_under_the_cap(
    tmp_path: Path, hold: HoldConfig | None
) -> None:
    board = after_board(tmp_path, "ready-for-review")
    board.factory = replace(board.factory, hold=hold)
    pr = board.open("42", sha(1))
    pr.changed_files = ("README.md",)
    board.build_and_approve(pr)
    assert board.state("42")["workflow_state"] == "waiting-external"
    board.post(pr, "late", VERDICT.format(round="1/3", head=pr.head, verdict="REVISE", risk="high"), OWNER)
    (detail,) = _capped_board(board, pr)
    assert "a later review objects to it" in detail and board.actions.handoffs == []

    board.now[0] += 10
    board.post(pr, "ok-1", f"<!-- orch:v1 kind=ok from=tracy-site role=approver head={pr.head} -->", TRACY)
    assert _capped_board(board, pr) == []
    assert len(board.actions.handoffs) == 1 and board.actions.fast_forwards == []


def test_a_stopped_ship_that_broke_off_is_handed_off_after_the_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = StopBoard(tmp_path)
    board.factory = replace(board.factory, ship="merge", finish_line=None)
    pr = board.open("42", sha(1))
    pr.changed_files = ("README.md",)

    def broken_off(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(board.actions, "merge", broken_off)
        with pytest.raises(KeyboardInterrupt):
            board.build_and_approve(pr)
    board.stop(pr, "comment")
    (detail,) = _capped_board(board, pr)
    assert "its approver stopped it" in detail and board.actions.handoffs == []

    board.now[0] += 10
    board.post(pr, "ok-1", f"/ok {pr.head}", OWNER)
    assert _capped_board(board, pr) == []
    assert len(board.actions.handoffs) == 1 and board.state("42")["workflow_state"] == "handed-off"


@pytest.mark.parametrize(("ship", "stored"), [("merge", "pending"), ("merge", "failed"), ("after:tracy-site", "pending")])
def test_a_stored_ship_that_did_not_finish_becomes_a_handoff(
    tmp_path: Path, ship: str, stored: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, text("finish_line: merge\n", ship))

    def crash(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    def fail(*args: object, **kwargs: object) -> None:
        raise RetryableFailure("flaky")

    with monkeypatch.context() as patch:
        if ship == "merge":
            patch.setattr(world.actions, "is_merged", fail)
            if stored == "pending":
                patch.setattr(world.dispatcher.ship, "mark_intent_failed", crash)
        else:
            patch.setattr(world.actions, "await_approver", crash)
        with contextlib.suppress(KeyboardInterrupt):
            world.review()
            world.polls(1)
    assert world.rows("SELECT policy, status FROM ship_intents") == [(ship, stored)]

    cap(world)
    world.restart()
    world.polls(4)
    assert (len(world.actions.handoffs), world.actions.merges) == (1, [])
    assert world.rows("SELECT policy, status FROM ship_intents") == [("handoff", "completed")]
    assert world.rows("SELECT workflow_state FROM ticket_state") == [("handed-off",)]
    assert world.errors() == world.rows(FLAGS) == []


def test_every_read_of_factory_md_is_capped(tmp_path: Path) -> None:
    world = CappedWorld(tmp_path, text())
    (project,) = world.source.config.projects
    configs = [
        world.source.factory_context(project).config,
        *(read.config for read in world.source.factory_reads()),
        world.source.fresh_ticket(TicketRef(project.repo, "51", "github")).factory,
    ]
    world.write("---\nnope\n---\n")
    world.source.begin_cycle()
    configs += [world.source.factory_context(project).config, world.source.factory_reads()[0].config]
    assert [(item.ship, item.finish_line) for item in configs if item is not None] == [("handoff", CAP)] * 5


def test_the_merge_calls_refuse_even_an_uncapped_ticket(tmp_path: Path) -> None:
    world = CappedWorld(tmp_path, text())
    (project,) = world.source.config.projects
    ticket = world.source.fresh_ticket(TicketRef(project.repo, "51", "github"))
    config, _ = parse_factory_md(text())
    assert config is not None
    ticket = replace(ticket, factory=config)
    actions = world.source.review_actions_by_repo()[project.repo.lower()]
    calls = len(world.gh.calls)
    for merge in (
        lambda: actions.merge(ticket, squash=True, match_head_commit=PR_HEAD),
        lambda: actions.fast_forward(ticket, branch="main", head=PR_HEAD),
    ):
        with pytest.raises(GitHubAdapterError, match="does not merge in maxharris1/factory"):
            merge()
    assert len(world.gh.calls) == calls


def test_a_brief_says_the_pr_stops_at_ready_for_review(tmp_path: Path) -> None:
    for top, said in ((KEY, "stops at ready for review"), ("", "nobody merges it by hand")):
        config, _ = orch(tmp_path, top)
        result = GhContextSource(config, run=FakeRun(stdout=contents(text())), environ={}).load("a/one")
        assert result.context is not None
        assert said in _ship_line(result.context)


def test_the_example_config_still_loads_with_the_cap() -> None:
    example = Path(orch_yml.__file__).parents[1] / "config" / "orch.example.yml"
    assert f"# {KEY.strip()}" in example.read_text(encoding="utf-8")
    assert yaml.safe_load(KEY) == {"local_finish_line_cap": CAP}
