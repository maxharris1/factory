"""Who wrote the head, after a retry and a failover: its ready counts, and no writer reviews it."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import cloud_dev, exposure, lane_limit
from lib.dispatch import helpers
from lib.dispatch.types import Registration
from lib.factory_md import FactoryRouting
from lib.job_state import USAGE_LIMIT, record_job_event
from lib.machines_yml import Device, MachinesConfig
from lib.role_router import Candidate, RoutingConfig
from lib.update_check import UpdateClass
from tests.merge_queue_support import APPROVE, PR, Board, sha
from tests.test_dispatcher import ANSWERS, GO, PLAN, QUESTIONS, READY, RETRY
from tests.test_routing_review_off import _save_settings
from tests.test_routing_sampling import _override
from tests.test_usage_limit import _pool

pytestmark = pytest.mark.job_bound
CLAUDE = Candidate("claude", "claude-opus-5-6", "medium")
GEMINI = Candidate("gemini", "gemini-4-neon", "high")
CURSOR = Candidate("cursor", "grok-4.7-xhigh", "high")
CODEX = Candidate("codex", "gpt-6.2-sol", "high")
EXPOSED = exposure.Exposure("claude-opus-5-6", "1.0", "0" * 64, None, "host", "0" * 40, "medium", "claude")


def _board(
    tmp_path: Path, monkeypatch, *, review: tuple[Candidate, ...],
    state: str = "building",
) -> tuple[Board, PR]:
    board = Board(tmp_path)
    _pool(board.queue)
    roles = {slot: (CLAUDE, GEMINI, CURSOR) for slot in ("build", "build:feature", "plan", "plan:light")}
    roles["review"] = review
    config = RoutingConfig("medium", roles)
    monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: config)
    harnesses = ("claude", "gemini", "cursor", "codex")
    board.dispatcher.devices = SimpleNamespace(
        config=MachinesConfig(
            devices=tuple(Device(name, 1, {name: f"{name}-bot"}, local=True) for name in harnesses),
            orch_host="claude",
        ),
        reconcile=lambda *_: None,
    )
    board.factory = replace(board.factory, routing=FactoryRouting(budget="medium"))
    logins = board.dispatcher.trusted_logins
    board.dispatcher.trusted_logins = {
        **logins,
        "github": {**logins["github"], "gemini-login": {"gemini-bot"}, "cursor-login": {"cursor-bot"}},
    }
    pr = board.open("7", sha(1))
    board.go(pr, "go-7", state=state)
    board.poll()
    return board, pr


def _limit(board: Board, harness: str, seconds: int = 7200) -> None:
    with board.queue.connect() as connection:
        job_id = connection.execute(
            "SELECT id FROM jobs WHERE recipient = ? ORDER BY rowid DESC", (harness,)
        ).fetchone()[0]
        assert lane_limit.record(
            connection, job_id=job_id, harness=harness, bot=f"{harness}-bot", account=f"{harness}-default",
            limit=lane_limit.UsageLimit(int(board.now[0] + seconds)), now=board.now[0],
        )


def _shares(board: Board, *, build: tuple[str, ...], review: tuple[str, ...], expect: int | None = None) -> None:
    blocks: dict[str, dict[str, int]] = {}
    for role, on in (("build", build), ("review", review)):
        for harness in on:
            blocks.setdefault(harness, {})[role] = 1
        blocks[on[0]][role] = 101 - len(on)
    _save_settings(board.queue, helpers.central_routing(), _override(**blocks), now=board.now[0], expect=expect)


def _poll(board: Board, times: int = 2) -> None:
    for _ in range(times):
        board.poll()


def _build_jobs(board: Board) -> list[tuple[str, str, int]]:
    return [
        (row["recipient"], row["dedupe_key"].split(":")[0], row["attempt"])
        for row in board.jobs("build") if row["state"] != "cancelled"
    ]


def _approve(board: Board, pr: PR, harness: str) -> None:
    job = board.claim(harness)
    board.queue.finish(job.id, owner=harness, handoff_comment_id="v1")
    _post(board, pr, harness, "v1", APPROVE.format(round="1/3", head=pr.head))
    _poll(board)


def _post(board: Board, pr: PR, harness: str, comment_id: str, body: str) -> None:
    body = body.replace("claude-bot", f"{harness}-bot").replace("codex-bot", f"{harness}-bot")
    board.post(pr, comment_id, body, f"{harness}-login")


def _finish_build(board: Board, pr: PR, harness: str, head: str) -> int:
    job = board.claim(harness)
    board.queue.finish(job.id, owner=harness, handoff_comment_id="r1")
    pr.push(head)
    _post(board, pr, harness, "r1", READY.format(head=head))
    board.poll()
    board.poll()
    return job.request.attempt


def _stop_on_limit(board: Board, pr: PR, harness: str, head: str, seconds: int = 3600) -> None:
    job = board.claim(harness)
    pr.push(head)
    with board.queue.connect() as connection:
        record_job_event(connection, job.id, USAGE_LIMIT, f"{harness} usage limit", board.now[0])
        connection.commit()
    _limit(board, harness, seconds)
    board.queue.finish(job.id, owner=harness, handoff_comment_id=None)
    _poll(board)


def _queued_reviewers(board: Board) -> list[str]:
    return [row["recipient"] for row in board.jobs("review") if row["state"] == "queued"]


def test_a_second_attempt_that_failed_over_delivers_and_cannot_review_itself(
    tmp_path: Path, monkeypatch
) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, GEMINI, CURSOR))
    board.fail("claude")
    board.poll()
    _limit(board, "claude")
    board.poll()

    assert _finish_build(board, pr, "gemini", sha(2)) == 2
    assert board.outcome("r1") == "queued-review"

    _limit(board, "codex")
    board.poll()
    assert _queued_reviewers(board) == ["cursor"]


@pytest.mark.parametrize("attempt", [1, 2])
def test_a_harness_stopped_mid_build_cannot_review_the_commits_it_left(
    tmp_path: Path, monkeypatch, attempt: int
) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, CURSOR))
    if attempt == 2:
        board.fail("claude")
        board.poll()
    _stop_on_limit(board, pr, "claude", sha(5))

    assert _finish_build(board, pr, "gemini", sha(6)) == attempt
    assert board.outcome("r1") == "queued-review"

    board.now[0] += 4000  # claude's limit is over
    board.poll()
    _limit(board, "codex")
    board.poll()
    assert _queued_reviewers(board) == ["cursor"]


@pytest.mark.parametrize("limited", [False, True])
def test_the_independent_reviewer_still_approves_and_merges(tmp_path: Path, monkeypatch, limited: bool) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, GEMINI, CURSOR))
    board.fail("claude")
    board.poll()
    _limit(board, "claude")
    board.poll()
    _finish_build(board, pr, "gemini", sha(2))
    if limited:
        _limit(board, "codex")
        board.poll()

    _approve(board, pr, "cursor" if limited else "codex")
    assert board.actions.merges == [(True, sha(2))]


def test_a_retry_moved_off_a_harness_turned_off_then_on_delivers_and_merges(tmp_path: Path, monkeypatch) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, CURSOR))
    job = board.claim("claude")
    pr.push(sha(5))
    _shares(board, build=("gemini", "cursor"), review=("codex", "claude", "cursor"))
    board.queue.finish(job.id, owner="claude", handoff_comment_id=None)
    board.poll()
    assert _build_jobs(board) == [("claude", "t1", 1), ("gemini", "t6-retry", 2)]

    _shares(board, build=("claude", "gemini", "cursor"), review=("codex", "claude", "cursor"), expect=1)
    board.poll()
    assert _finish_build(board, pr, "gemini", sha(6)) == 2
    assert board.outcome("r1") == "queued-review"

    _limit(board, "codex")
    board.poll()
    assert _queued_reviewers(board) == ["cursor"]
    _approve(board, pr, "cursor")
    assert board.actions.merges == [(True, sha(6))]


def test_a_second_failover_keeps_every_writer_off_the_review(tmp_path: Path, monkeypatch) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, GEMINI))
    for harness, head in (("claude", sha(5)), ("gemini", sha(6))):
        _stop_on_limit(board, pr, harness, head)
    assert _finish_build(board, pr, "cursor", sha(7)) == 1
    assert board.outcome("r1") == "queued-review"

    board.now[0] += 4000
    board.poll()
    _limit(board, "codex", 600)
    _poll(board)
    assert _queued_reviewers(board) == ["codex"]
    board.now[0] += 700
    _approve(board, pr, "codex")
    assert board.actions.merges == [(True, sha(7))]


def test_a_waiting_retry_moved_in_place_keeps_its_writer_off_the_review(tmp_path: Path, monkeypatch) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, CURSOR))
    job = board.claim("claude")
    pr.push(sha(5))
    board.queue.finish(job.id, owner="claude", handoff_comment_id=None)
    board.poll()
    with board.queue.connect() as connection:
        exposure.ensure_table(connection)
        exposure.write(connection, job.id, EXPOSED, board.now[0])
        connection.commit()
    _shares(board, build=("gemini", "cursor"), review=("claude", "cursor"))
    pr.comments.append(replace(pr.comments[0], id="note", body="note", author="someone"))
    _poll(board)
    assert _build_jobs(board) == [("claude", "t1", 1), ("gemini", "t6-retry", 2)]
    assert json.loads(board.jobs("build")[-1]["detail"])["routing"]["reviewer"] == "cursor"
    assert _finish_build(board, pr, "gemini", sha(6)) == 2
    assert board.outcome("r1") == "queued-review"

    assert _queued_reviewers(board) == ["cursor"]


def test_a_replacement_stopped_and_retried_still_delivers(tmp_path: Path, monkeypatch) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, CURSOR))
    board.fail("claude")
    board.poll()
    _limit(board, "claude", 3600)
    board.poll()
    running = board.claim("gemini")
    pr.push(sha(5))
    assert board.queue.stop(running.id, actor="owner").outcome == "stopped"
    board.now[0] += 4000
    board.post(pr, "again", RETRY.format(reason="go on"), "grok-login")
    _poll(board)

    assert _finish_build(board, pr, "gemini", sha(6)) == 2
    assert board.outcome("r1") == "queued-review"
    _limit(board, "codex")
    _poll(board)
    assert _queued_reviewers(board) == ["cursor"]


def test_a_moved_plan_retry_is_read_from_its_new_planner(tmp_path: Path, monkeypatch) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, CURSOR), state="planning")
    board.fail("claude")
    board.poll()
    _limit(board, "claude")
    board.poll()
    job = board.claim("gemini")
    assert (job.request.action, job.request.attempt) == ("plan", 2)
    ticket = board.dispatcher._polled[("owner/repo", "7")]
    assert board.dispatcher.plan.latest_step(ticket) == ("gemini", job.request.generation)


@pytest.mark.parametrize("off", [False, True])
def test_a_moved_review_retry_skips_an_earlier_writer(tmp_path: Path, monkeypatch, off: bool) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, CURSOR))
    _stop_on_limit(board, pr, "claude", sha(5), 600)
    _finish_build(board, pr, "gemini", sha(6))
    board.now[0] += 700
    board.poll()
    job = board.claim("codex")
    if off:
        _shares(board, build=("claude", "gemini", "cursor"), review=("claude", "cursor"))
    else:
        _limit(board, "codex")
    board.queue.finish(job.id, owner="codex", handoff_comment_id=None)
    board.poll()
    board.now[0] += 600
    _poll(board)
    assert _queued_reviewers(board) == ["cursor"]


def test_a_replacement_that_asks_a_question_keeps_the_writers(tmp_path: Path, monkeypatch) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, GEMINI, CURSOR))
    board.fail("claude")
    board.poll()
    _limit(board, "claude", 600)
    board.poll()
    job = board.claim("gemini")
    pr.push(sha(5))
    board.queue.finish(job.id, owner="gemini", handoff_comment_id="q1")
    _post(board, pr, "gemini", "q1", QUESTIONS)
    board.poll()
    board.now[0] += 700
    board.post(pr, "a1", ANSWERS, "grok-login")
    _poll(board)
    resumed = next(row["recipient"] for row in board.jobs("build") if row["state"] == "queued")
    _finish_build(board, pr, resumed, sha(6))
    assert board.outcome("r1") == "queued-review"
    _limit(board, "codex")
    _poll(board)
    assert _queued_reviewers(board) == ["cursor"]


def _launched(connection, job_id: str) -> None:
    connection.execute(
        "INSERT INTO cloud_dev_runs (job_id, repo, ticket_id, action, recipient, runner, environment, state,"
        " artifact_prefix, started_at, updated_at) VALUES (?, '', '', 'build', '', '', '', 'failed', '', 0, 0)",
        (job_id,),
    )


def test_only_a_harness_that_started_is_a_writer(tmp_path: Path, monkeypatch) -> None:
    board, _ = _board(tmp_path, monkeypatch, review=(CODEX,))
    first = board.queue.outstanding()[0].request
    cloud = {"venue": {"venue": "cloud"}}
    launched = {**cloud, "launched": True}
    rows = (
        ("claude", "failed", None, cloud),
        ("codex", "failed", None, {}),
        ("gemini", "cancelled", None, {}),
        ("gemini", "cancelled", None, cloud),
        ("codex", "cancelled", None, launched),
        ("cursor", "cancelled", "token", {"routing": {"builder": "cursor", "reviewer": "codex"}}),
    )
    with board.queue.connect() as connection:
        exposure.ensure_table(connection)
        cloud_dev.ensure_tables(connection)
        for number, (harness, state, token, detail) in enumerate(rows):
            job = board.queue.enqueue_in_transaction(
                connection,
                replace(first, ticket_id="9", recipient=harness, detail=json.dumps(detail)),
                dedupe_key=f"{harness}-{number}",
            )
            if detail.get("launched"):
                _launched(connection, job.id)
            connection.execute(
                "UPDATE jobs SET state = ?, claim_token_hash = ? WHERE id = ?", (state, token, job.id)
            )
        exposure.write(connection, job.id, replace(EXPOSED, model="grok-4.7-xhigh"), 0)
        routing = {"writers": [{"harness": "claude", "effort": "high"}]}
        for _ in range(2):
            helpers.add_started_writers(connection, "Owner/Repo", "9", routing)
    assert routing["writers"] == [
        {"harness": "claude", "effort": "high"}, {"harness": "codex"},
        {"harness": "cursor", "model": "grok-4.7-xhigh"},
    ]


def test_an_older_steps_moved_retry_does_not_take_over_the_current_step(tmp_path: Path, monkeypatch) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, CURSOR))
    old = board.claim("claude")
    board.go(pr, "go-8", state="planning")
    board.poll()
    plan = board.claim("claude")
    assert plan.request.action == "plan"
    board.queue.finish(old.id, owner="claude", handoff_comment_id=None)
    board.poll()
    _limit(board, "claude")
    board.poll()
    moved = board.claim("gemini")
    assert (moved.request.action, moved.request.attempt) == ("build", 2)

    ticket = board.dispatcher._polled[("owner/repo", "7")]
    assert board.dispatcher._job_builder_harness(ticket) == "claude"
    assert board.dispatcher._stored_route(ticket)["id"] == plan.id


def test_a_replayed_replacement_that_fails_over_still_delivers(tmp_path: Path, monkeypatch) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, CURSOR))
    for _ in range(2):
        board.fail("claude")
        board.poll()
    board.post(pr, "again", RETRY.format(reason="go on"), "grok-login")
    board.now[0] += 600
    board.poll()
    _limit(board, "claude")
    board.poll()
    assert _build_jobs(board)[-1] == ("gemini", "failover", 2)
    assert _finish_build(board, pr, "gemini", sha(6)) == 2
    assert board.outcome("r1") == "queued-review"


def _built(board: Board, pr: PR, harness: str = "claude") -> None:
    job = board.claim(harness)
    board.queue.finish(job.id, owner=harness, handoff_comment_id="r0")
    pr.push(sha(2))
    _post(board, pr, harness, "r0", READY.format(head=sha(2)))


def _verdict(board: Board, pr: PR, harness: str, comment_id: str) -> None:
    job = board.claim(harness)
    board.queue.finish(job.id, owner=harness, handoff_comment_id=comment_id)
    review = next(row for row in board.jobs("review") if row["id"] == job.id)
    round_text = json.loads(review["detail"])["round"]
    _post(board, pr, harness, comment_id, APPROVE.format(round=round_text, head=pr.head))
    _poll(board)


def _go(board: Board, pr: PR, comment_id: str, state: str = "building", extra: str = "") -> None:
    board.post(pr, comment_id, GO.format(state=state).replace(" -->", f" {extra} -->", 1), "grok-login")
    board.now[0] += 60
    _poll(board)


def _wakes(board: Board, action: str) -> list[str]:
    return [json.loads(row["detail"])["detail"] for row in board.jobs(action) if row["recipient"] == "grok"]


@pytest.mark.parametrize("gone", ["limit", "off"])
def test_the_harness_that_took_over_an_update_does_not_review_it(tmp_path: Path, monkeypatch, gone: str) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, GEMINI, CURSOR))
    board.verdict = UpdateClass(False, "conflict hand-resolved")
    _built(board, pr)
    _poll(board)
    pr.push(sha(2), state="dirty")
    _verdict(board, pr, "codex", "v0")
    _shares(board, build=("gemini", "cursor"), review=("codex", "gemini", "cursor"))
    _poll(board)
    job = board.claim("gemini")
    assert job.request.action == "update-from-main"
    board.queue.finish(job.id, owner="gemini", handoff_comment_id="r2")
    pr.push(sha(3))
    review = ("codex", "gemini", "cursor") if gone == "limit" else ("gemini", "cursor")
    _shares(board, build=("claude", "gemini", "cursor"), review=review, expect=1)
    if gone == "limit":
        _limit(board, "codex")
    _post(board, pr, "gemini", "r2", READY.format(head=sha(3)))
    _poll(board)

    assert _queued_reviewers(board) == ["cursor"]
    _verdict(board, pr, "cursor", "v2")
    assert board.actions.merges == [(True, sha(3))]


@pytest.mark.parametrize("named", [True, False])
def test_a_go_on_an_approved_ticket_keeps_its_first_builder_off_the_review(
    tmp_path: Path, monkeypatch, named: bool
) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, CURSOR))
    _built(board, pr)
    pr.mergeable = pr.mergeable_state = None
    _poll(board)
    _verdict(board, pr, "codex", "v0")
    _go(board, pr, "go-n", extra="builder=gemini" + (" reviewer=claude" if named else ""))
    assert board.outcome("go-n") == "queued-build"
    assert ["names claude as reviewer" in text for text in _wakes(board, "blocked")] == [True] * named
    pr.mergeable, pr.mergeable_state = True, "clean"
    _finish_build(board, pr, "gemini", sha(6))
    if not named:
        _shares(board, build=("claude", "gemini", "cursor"), review=("claude", "cursor"))
        _poll(board)

    reviewer = "codex" if named else "cursor"
    assert _queued_reviewers(board) == [reviewer]
    _verdict(board, pr, reviewer, "v2")
    assert board.actions.merges == [(True, sha(6))]


def test_a_named_reviewer_that_wrote_with_no_other_on_stops_the_ticket(tmp_path: Path, monkeypatch) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE))
    _built(board, pr)
    pr.mergeable = pr.mergeable_state = None
    _poll(board)
    _verdict(board, pr, "codex", "v0")
    board.dispatcher.refused_harnesses = frozenset({"codex"})
    _go(board, pr, "go-n", extra="builder=gemini reviewer=claude")
    assert "names claude as reviewer" in _wakes(board, "blocked")[0]
    assert not board.state("7")["stuck"]
    pr.mergeable, pr.mergeable_state = True, "clean"
    _finish_build(board, pr, "gemini", sha(6))

    assert _queued_reviewers(board) == []
    assert board.state("7")["stuck_reason"] == "route-same-family"
    assert "cannot review it: claude" in _wakes(board, "stuck")[0]
    assert board.actions.merges == []


def test_a_question_resumed_by_the_first_builder_keeps_its_replacement_off_the_review(
    tmp_path: Path, monkeypatch
) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, GEMINI, CURSOR))
    board.fail("claude")
    _poll(board)
    _limit(board, "claude", 600)
    _poll(board)
    job = board.claim("gemini")
    pr.push(sha(5))
    board.queue.finish(job.id, owner="gemini", handoff_comment_id="q1")
    _post(board, pr, "gemini", "q1", QUESTIONS)
    _poll(board)
    board.now[0] += 700
    board.post(pr, "a1", ANSWERS, "grok-login")
    _poll(board)
    _finish_build(board, pr, "claude", sha(6))
    _shares(board, build=("claude", "cursor"), review=("gemini", "cursor"))
    _poll(board)

    assert _queued_reviewers(board) == ["cursor"]


def test_a_replan_after_a_started_build_keeps_its_builder_off_the_review(tmp_path: Path, monkeypatch) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, CURSOR))
    old = board.claim("claude")
    pr.push(sha(5))
    _go(board, pr, "go-p", state="planning")
    assert board.outcome("go-p") == "queued-plan"
    with board.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'failed', failure_handled = 1 WHERE id = ?", (old.id,))
        connection.commit()
    _shares(board, build=("gemini", "cursor"), review=("codex", "claude", "cursor"))
    _poll(board)
    plan = board.claim("gemini")
    assert plan.request.action == "plan"
    board.queue.finish(plan.id, owner="gemini", handoff_comment_id="p1")
    _post(board, pr, "gemini", "p1", PLAN.format(round=1, ac="met"))
    _poll(board)
    _finish_build(board, pr, "gemini", sha(6))
    _shares(board, build=("claude", "gemini", "cursor"), review=("claude", "cursor"), expect=1)
    _poll(board)

    assert _queued_reviewers(board) == ["cursor"]


def test_a_stopped_cloud_builder_does_not_review(tmp_path: Path, monkeypatch) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, CURSOR))
    job = board.claim("claude")
    pr.push(sha(5))
    with board.queue.connect() as connection:
        cloud_dev.ensure_tables(connection)
        _launched(connection, job.id)
        connection.execute(
            "UPDATE jobs SET claim_token_hash = NULL, detail = json_set(detail, '$.venue', 'cloud') WHERE id = ?",
            (job.id,),
        )
        connection.commit()
    board.queue.stop(job.id, actor="owner")
    board.now[0] += 4000
    _limit(board, "claude", 9000)
    board.post(pr, "again", RETRY.format(reason="go on"), "grok-login")
    _poll(board)
    with board.queue.connect() as connection:
        connection.execute("UPDATE jobs SET detail = json_remove(detail, '$.venue') WHERE state = 'queued'")
        connection.commit()
    _poll(board)
    _finish_build(board, pr, "gemini", sha(6))
    board.now[0] += 9000
    _limit(board, "codex")
    _poll(board)

    assert _queued_reviewers(board) == ["cursor"]


def _reviewed_by_writer(board: Board, pr: PR) -> None:
    """codex's queued review is put on claude, who wrote the first commits."""
    _stop_on_limit(board, pr, "claude", sha(5), 600)
    _finish_build(board, pr, "gemini", sha(6))
    board.now[0] += 700
    with board.queue.connect() as connection:
        connection.execute("UPDATE jobs SET recipient = 'claude' WHERE action = 'review' AND state = 'queued'")
        connection.commit()


def test_a_queued_review_moves_off_a_writer(tmp_path: Path, monkeypatch) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, CURSOR))
    _reviewed_by_writer(board, pr)
    _poll(board)
    assert _queued_reviewers(board) == ["codex"]


def test_a_writers_approve_is_not_counted_and_the_review_is_given_back(tmp_path: Path, monkeypatch) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, CURSOR))
    _reviewed_by_writer(board, pr)
    monkeypatch.setattr(board.dispatcher, "_rerouted_reviewer", lambda *_: Registration.REGISTERED)
    _verdict(board, pr, "claude", "v1")
    assert board.outcome("v1") == "rejected-approve-writer"
    assert board.actions.merges == []

    assert _queued_reviewers(board) == ["codex"]
    _verdict(board, pr, "codex", "v2")
    assert board.actions.merges == [(True, sha(6))]


def test_an_approve_counts_when_its_reviewer_writes_only_afterwards(tmp_path: Path, monkeypatch) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CURSOR))
    _built(board, pr)
    _poll(board)
    job = board.claim("codex")
    board.now[0] += 10
    board.queue.finish(job.id, owner="codex", handoff_comment_id="v1")
    _post(board, pr, "codex", "v1", APPROVE.format(round="1/3", head=pr.head))
    ticket = board.dispatcher._polled[("owner/repo", "7")]
    verdict = replace(pr.comments[-1])
    assert not board.dispatcher._wrote_reviewed_head(ticket, verdict)
    with board.queue.connect() as connection:
        update = replace(job.request, action="update-from-main")
        written = board.queue.enqueue_in_transaction(connection, update, dedupe_key="later")
        connection.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (written.id,))
        connection.commit()
        assert not board.dispatcher._wrote_reviewed_head(ticket, verdict)
        connection.execute("UPDATE jobs SET created_at = 0 WHERE id = ?", (written.id,))
        connection.commit()
    assert board.dispatcher._wrote_reviewed_head(ticket, verdict)


@pytest.mark.parametrize("off", [False, True])
def test_a_review_no_one_can_take_names_the_writers(tmp_path: Path, monkeypatch, off: bool) -> None:
    board, pr = _board(tmp_path, monkeypatch, review=(CODEX, CLAUDE, GEMINI))
    _stop_on_limit(board, pr, "claude", sha(1), 600)
    _finish_build(board, pr, "gemini", sha(6))
    board.now[0] += 700
    board.poll()
    if off:
        _shares(board, build=("claude", "gemini"), review=("claude", "gemini"))
        _poll(board)
        assert board.state("7")["stuck"]
    else:
        _limit(board, "codex", 86400 * 3)
        _poll(board)
        assert _wakes(board, "blocked") == []
        board.now[0] += 6 * 3600
        _poll(board, 3)
        assert _queued_reviewers(board) == ["codex"]
    (text,) = _wakes(board, "stuck" if off else "blocked")
    assert text.endswith("cannot review it: claude, gemini")
