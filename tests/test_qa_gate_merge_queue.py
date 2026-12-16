from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.orch_yml import OrchConfig, Project
from lib.poll_source import LivePollSource
from tests.merge_queue_support import REPO, Board, sha
from tests.qa_support import evidence_verdict, qa_config, qa_report, scenarios

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

QUESTION = (
    "<!-- orch:v1 kind=questions from=codex-bot role=reviewer -->\n"
    "## Questions\n1. Does the evidence cover the empty state?\n"
)


def _evidence_checks(board: Board) -> list[tuple[str, str, str]]:
    return [
        (job["head"], json.loads(job["detail"])["round"], job["state"])
        for job in board.jobs("review")
        if json.loads(job["detail"]).get("source") == "qa-evidence"
    ]


def _approve_evidence_check(board: Board, pr, comment_id: str) -> None:
    job = board.claim("codex")
    detail = json.loads(job.request.detail or "{}")
    assert detail["source"] == "qa-evidence"
    assert job.request.head is not None
    board.post(pr, comment_id, evidence_verdict(job.request.head, detail["round"]), "codex-login")
    board.queue.finish(job.id, owner="codex", handoff_comment_id=comment_id)
    board.poll()


def _carried_approval(tmp_path: Path) -> tuple[Board, object]:
    board = Board(tmp_path, ship="merge")
    board.factory = replace(board.factory, qa=replace(qa_config(), gate="block"))
    board.actions.patch_ids.update({sha(1): "1" * 40, sha(2): "2" * 40})
    pr = board.open("42", sha(1))
    board.go(pr, "go-42")
    board.poll()
    board.finish("claude")
    board.ready(pr, pr.head, body=scenarios("qa-1"))
    board.poll()
    board.finish("codex")
    board.post(pr, "qa-1", qa_report(sha(1), "PASS"), "grok-login")
    board.finish("qa")
    pr.conflict()
    board.approve(pr)
    board.poll()
    assert _evidence_checks(board) == [(sha(1), "1/3", "queued")]
    _approve_evidence_check(board, pr, "e1")
    board.poll()
    assert board.state("42")["workflow_state"] == "updating"
    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, pr.head, body=scenarios("qa-1"))
    board.poll()
    board.poll()
    return board, pr


def test_an_update_that_keeps_the_approval_merges_only_once_qa_covers_the_new_head(tmp_path: Path) -> None:
    board, pr = _carried_approval(tmp_path)

    assert board.actions.merges == []
    assert [job["head"] for job in board.jobs("qa") if job["state"] == "queued"] == [sha(2)]

    board.post(pr, "qa-2", qa_report(sha(2), "PASS"), "grok-login")
    board.finish("qa")
    board.poll()
    board.poll()

    assert board.actions.merges == []
    assert _evidence_checks(board)[1:] == [(sha(2), "1/3", "queued")]
    assert (board.state("42")["workflow_state"], board.state("42")["review_round"]) == ("merge-queue", 0)

    _approve_evidence_check(board, pr, "e2")

    assert board.outcome("e2") == "evidence-check-approved"
    assert board.actions.merges == [(True, sha(2))]



def test_a_question_in_the_carried_heads_evidence_check_returns_the_ticket_to_the_merge_queue(
    tmp_path: Path,
) -> None:
    board, pr = _carried_approval(tmp_path)
    board.post(pr, "qa-2", qa_report(sha(2), "PASS"), "grok-login")
    board.finish("qa")
    board.poll()
    board.poll()
    assert board.state("42")["workflow_state"] == "merge-queue"
    assert _evidence_checks(board)[1:] == [(sha(2), "1/3", "queued")]

    asking = board.claim("codex")
    board.post(pr, "question", QUESTION, "codex-login")
    board.queue.finish(asking.id, owner="codex", handoff_comment_id="question")
    board.poll()
    assert board.state("42")["workflow_state"] == "waiting-max"
    board.post(pr, "answers", "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nAnswers.\n", "grok-login")
    board.poll()
    assert board.state("42")["workflow_state"] == "merge-queue"

    _approve_evidence_check(board, pr, "e2")
    for _ in range(5):
        board.poll()

    assert board.outcome("e2") == "evidence-check-approved"
    assert board.actions.merges == [(True, sha(2))]

QA_FAILURE = "- [blocking] f-1 broken\n| qa-1 | ac-1 | Failed | https://example.test/qa |\n"


def _qa_reports(board: Board, pr, comment_id: str, result: str) -> None:
    board.post(pr, comment_id, qa_report(sha(2), result, body=QA_FAILURE), "grok-login")
    board.queue.finish(board.claim("qa").id, owner="qa", handoff_comment_id=comment_id)
    for _ in range(4):
        board.poll()


def test_a_carried_approval_retries_qa_once_at_the_new_head_on_an_environment_failure(tmp_path: Path) -> None:
    board, pr = _carried_approval(tmp_path)
    _qa_reports(board, pr, "qa-2", "BLOCKED")

    assert [(job["head"], job["attempt"]) for job in board.jobs("qa")] == [
        (sha(1), 1),
        (sha(2), 1),
        (sha(2), 2),
    ]
    assert (board.state("42")["workflow_state"], board.state("42")["review_round"]) == ("merge-queue", 0)
    assert board.jobs("fix") == []
    assert board.actions.merges == []


def test_a_carried_approval_parks_once_on_a_second_environment_failure(tmp_path: Path) -> None:
    board, pr = _carried_approval(tmp_path)
    _qa_reports(board, pr, "qa-2", "BLOCKED")
    _qa_reports(board, pr, "qa-3", "BLOCKED")

    state = board.state("42")
    assert (state["workflow_state"], state["review_round"], state["paused_action"]) == ("waiting-max", 0, "qa")
    assert len(board.jobs("qa-env-failed")) == 1
    assert len(board.jobs("qa")) == 3
    assert board.jobs("fix") == []
    assert board.actions.merges == []


def test_a_carried_approval_spends_the_round_on_a_qa_fail(tmp_path: Path) -> None:
    board, pr = _carried_approval(tmp_path)
    _qa_reports(board, pr, "qa-2", "FAIL")

    fixes = board.jobs("fix")
    assert [job["head"] for job in fixes] == [sha(2)]
    assert json.loads(fixes[0]["detail"])["qa_findings"]["failed"] == ["qa-1"]
    state = board.state("42")
    assert (state["workflow_state"], state["review_round"], state["approved_head"]) == ("fixing", 1, None)
    assert board.actions.merges == []


def test_report_mode_carried_approval_enqueues_qa_for_the_new_head(tmp_path: Path) -> None:
    board = Board(tmp_path, ship="merge")
    board.factory = replace(board.factory, qa=qa_config(gate="report"))
    board.actions.patch_ids.update({sha(1): "1" * 40, sha(2): "2" * 40})
    pr = board.open("42", sha(1))
    board.go(pr, "go-42")
    board.poll()
    board.finish("claude")
    board.ready(pr, pr.head, body=scenarios("qa-1"))
    board.poll()
    assert board.jobs("qa") == []

    board.finish("codex")
    pr.conflict()
    board.approve(pr)
    board.poll()
    assert board.state("42")["workflow_state"] == "updating"
    assert [(job["head"], job["state"]) for job in board.jobs("qa")] == [(sha(1), "queued")]

    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, pr.head, body=scenarios("qa-1"))
    board.poll()
    board.poll()

    assert board.actions.merges == [(True, sha(2))]
    assert [
        (job["head"], job["state"]) for job in board.jobs("qa") if job["head"] == sha(2)
    ] == [(sha(2), "queued")]


def test_repeated_linear_merged_observation_keeps_carried_head_qa_queued(tmp_path: Path) -> None:
    board = Board(tmp_path, ship="merge")
    board.factory = replace(board.factory, qa=qa_config(gate="report"))
    board.actions.patch_ids.update({sha(1): "1" * 40, sha(2): "2" * 40})
    pr = board.open("42", sha(1))
    board.go(pr, "go-42")
    board.poll()
    board.finish("claude")
    board.ready(pr, pr.head, body=scenarios("qa-1"))
    board.poll()
    board.finish("codex")
    pr.conflict()
    board.approve(pr)
    board.poll()
    board.finish("claude")
    pr.push(sha(2))
    board.ready(pr, pr.head, body=scenarios("qa-1"))
    board.poll()
    board.poll()
    assert board.actions.merges == [(True, sha(2))]

    board.dispatcher._polled.clear()
    project = Project(repo=REPO)
    source = LivePollSource(
        OrchConfig(poll_seconds=60, projects=(project,)),
        terminal_sink=board.dispatcher.record_terminal,
    )
    source._linear_merged(project, "42", allow_merged=True)

    assert [(job["head"], job["state"]) for job in board.jobs("qa")] == [
        (sha(1), "cancelled"),
        (sha(2), "queued"),
    ]
    assert board.state("42")["merged_head"] == sha(2)


def test_repeated_merged_observation_after_retarget_carry_keeps_merged_head_qa_queued(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path, ship="handoff")
    board.factory = replace(board.factory, qa=qa_config(gate="report"))
    pr = board.open("42", sha(2))
    board.ready(pr, sha(2), body=scenarios("qa-1"))
    with board.queue.connect() as connection:
        connection.execute(
            "INSERT INTO ship_intents (repo, ticket_id, comment_id, head, policy, status) "
            "VALUES (?, '42', 'approve-1', ?, 'handoff', 'completed')",
            (REPO.lower(), sha(1)),
        )
        connection.execute(
            "INSERT INTO approval_carries (repo, ticket_id, from_head, to_head, carried_at) "
            "VALUES (?, '42', ?, ?, 10.0)",
            (REPO.lower(), sha(1), sha(2)),
        )
        connection.commit()
    snapshot = board.snapshot(pr)
    board.dispatcher.qa.enqueue(
        snapshot, snapshot.comments[-1], head=sha(2), review_round=1, trigger="approve"
    )
    assert [(job["head"], job["state"]) for job in board.jobs("qa")] == [(sha(2), "queued")]

    board.dispatcher.record_terminal(REPO, "42", "merged", snapshot)
    board.dispatcher._polled.clear()
    board.dispatcher.record_terminal(REPO, "42", "merged", None)
    with board.queue.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        board.dispatcher._enter_merged(connection, REPO, "42", "replay", merged_head=sha(1))
        connection.commit()

    assert [(job["head"], job["state"]) for job in board.jobs("qa")] == [(sha(2), "queued")]
    assert board.state("42")["merged_head"] == sha(2)


def _linear_poll_source(
    board: Board,
    ticket_id: str,
    merged_head: str,
    *,
    pr_number: str = "12",
) -> LivePollSource:
    from lib.orch_yml import LinearConfig
    from lib.poll_source import HTTPResult
    from tests.test_live_poll import FACTORY, FakeGh, linear_issue, linear_search_page

    gh = FakeGh(FACTORY.format(tickets="linear", ship="handoff"))
    gh.head = merged_head
    gh.pull = {"merged": True, "html_url": f"https://github.com/{REPO}/pull/{pr_number}"}
    gh.branch_pulls = [{"number": int(pr_number), "state": "closed"}]

    def transport(url, headers, body, timeout):
        del url, headers, timeout
        issue = linear_issue(identifier=ticket_id)
        if json.loads(body)["query"].startswith("query FactoryPoll"):
            return linear_search_page([issue])
        return HTTPResult(200, json.dumps({"data": {"issue": issue}}))

    project = Project(repo=REPO, factory_ref="main", linear_project_ids=frozenset({"project-1"}))
    return LivePollSource(
        OrchConfig(
            poll_seconds=60,
            projects=(project,),
            linear=LinearConfig("LINEAR_KEY"),
        ),
        environ={"LINEAR_KEY": "key"},
        gh_runner=gh,
        linear_transport=transport,
        terminal_sink=board.dispatcher.record_terminal,
    )


@pytest.mark.parametrize("cached", [False, True], ids=["uncached", "cached"])
def test_linear_first_observed_merge_preserves_held_merged_head_qa(
    tmp_path: Path, cached: bool
) -> None:
    from lib.dispatch.constants import LINEAR_HANDOFF_QUERY
    from lib.dispatch.types import TicketRef
    from lib.factory_md import HoldConfig

    board = Board(
        tmp_path,
        ship="handoff",
        finish_line=None,
        hold=HoldConfig(paths=("db/**",)),
    )
    board.factory = replace(board.factory, tickets="linear", qa=qa_config(gate="report"))
    pr = board.open("AUT-42", sha(1))
    pr.changed_files = ("db/migration.sql",)
    board.go(pr, "go-42")
    board.poll()
    board.finish("claude")
    board.ready(pr, sha(1), body=scenarios("qa-1"))
    board.poll()
    assert board.jobs("qa") == []

    board.finish("codex")
    board.approve(pr)
    board.poll()
    assert board.state("AUT-42")["workflow_state"] == "awaiting-ok"
    assert [(job["head"], job["state"]) for job in board.jobs("qa")] == [(sha(1), "queued")]

    board.dispatcher._polled.clear()
    source = _linear_poll_source(board, "AUT-42", sha(1))
    if cached:
        source.linear_candidates(LINEAR_HANDOFF_QUERY)
    assert source.tracked_tickets((TicketRef(REPO, "AUT-42", "linear"),)) == ()

    assert board.state("AUT-42")["workflow_state"] == "merged"
    assert board.state("AUT-42")["merged_head"] == sha(1)
    assert [(job["head"], job["state"]) for job in board.jobs("qa")] == [(sha(1), "queued")]


@pytest.mark.parametrize("cached", [False, True], ids=["uncached", "cached"])
def test_linear_first_observed_merge_cancels_stale_head_qa_when_newer_head_merged(
    tmp_path: Path, cached: bool
) -> None:
    from lib.dispatch.constants import LINEAR_HANDOFF_QUERY
    from lib.dispatch.types import TicketRef

    board = Board(tmp_path, ship="handoff", finish_line=None)
    board.factory = replace(board.factory, tickets="linear", qa=qa_config(gate="report"))
    pr = board.open("AUT-42", sha(1))
    board.go(pr, "go-42")
    board.poll()
    board.finish("claude")
    board.ready(pr, sha(1), body=scenarios("qa-1"))
    board.poll()
    board.finish("codex")
    board.approve(pr)
    board.poll()
    assert board.state("AUT-42")["workflow_state"] == "handed-off"
    assert [(job["head"], job["state"]) for job in board.jobs("qa")] == [(sha(1), "queued")]

    board.dispatcher._polled.clear()
    source = _linear_poll_source(board, "AUT-42", sha(2))
    if cached:
        source.linear_candidates(LINEAR_HANDOFF_QUERY)
    assert source.tracked_tickets((TicketRef(REPO, "AUT-42", "linear"),)) == ()

    assert board.state("AUT-42")["workflow_state"] == "merged"
    assert board.state("AUT-42")["merged_head"] == sha(2)
    assert [(job["head"], job["state"]) for job in board.jobs("qa")] == [(sha(1), "cancelled")]


def test_first_merged_observation_without_head_does_not_infer_fallback_and_cancels_qa(
    tmp_path: Path,
) -> None:
    board = Board(tmp_path, ship="handoff")
    board.factory = replace(board.factory, qa=qa_config(gate="report"))
    pr = board.open("42", sha(2))
    board.ready(pr, sha(2), body=scenarios("qa-1"))
    with board.queue.connect() as connection:
        connection.execute(
            "INSERT INTO ship_intents (repo, ticket_id, comment_id, head, policy, status) "
            "VALUES (?, '42', 'approve-1', ?, 'handoff', 'completed')",
            (REPO.lower(), sha(1)),
        )
        connection.execute(
            "INSERT INTO approval_carries (repo, ticket_id, from_head, to_head, carried_at) "
            "VALUES (?, '42', ?, ?, 10.0)",
            (REPO.lower(), sha(1), sha(2)),
        )
        connection.commit()
    snapshot = board.snapshot(pr)
    board.dispatcher.qa.enqueue(
        snapshot, snapshot.comments[-1], head=sha(2), review_round=1, trigger="approve"
    )
    assert [(job["head"], job["state"]) for job in board.jobs("qa")] == [(sha(2), "queued")]

    board.dispatcher._polled.clear()
    board.dispatcher.record_terminal(REPO, "42", "merged", None)

    assert board.state("42")["workflow_state"] == "merged"
    assert board.state("42")["merged_head"] is None
    assert [(job["head"], job["state"]) for job in board.jobs("qa")] == [(sha(2), "cancelled")]
