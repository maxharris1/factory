from __future__ import annotations

import dataclasses
import json
from collections.abc import Sequence
from pathlib import Path

from tests.qa_support import Harness, qa_report, ready, scenarios, verdict
from tests.test_qa_gate_table import blocking

HEAD_1 = "1" * 40
HEAD_2 = "39a2cf9e" + "2" * 32
HEAD_3 = "a75c2352643c266fe588c9244ddc79ff65ed7a87"
HEAD_4 = "4" * 40

OVERRULE_GO = (
    "<!-- orch:v1 kind=go from=grok-bot role=orchestrator state=building -->\n\n"
    "**Option**\n"
    "Overrule the finding\n\n"
    "Overrule the finding on `qa-1` (ac-1). The summary line matches the ticket example.\n"
)


def _qa_body(failed: Sequence[str]) -> str:
    rows = "".join(
        f"| {qa_id} | ac-1 | {'Failed' if qa_id in failed else 'Passed'} | https://example.test/run/1 |\n"
        for qa_id in ("qa-1", "qa-2")
    )
    return "Evidence: https://example.test/run/1\n" + rows


def _harness(
    tmp_path: Path, *, finish_line: str = "merge", rounds_high: int = 3, stop_on: str = "convergence"
) -> Harness:
    run = Harness(tmp_path, blocking())
    run.thread.base = dataclasses.replace(
        run.thread.base,
        factory=dataclasses.replace(
            run.thread.base.factory,
            finish_line=finish_line,
            rounds_high=rounds_high,
            stop_on=stop_on,
        ),
    )
    return run


def _approve_with_qa_fail(
    run: Harness,
    *,
    number: int,
    head: str,
    failed: Sequence[str],
    cap: int = 3,
    prior_fix: bool = False,
) -> None:
    if prior_fix:
        run.finish("claude", f"r{number}")
    run.post(f"r{number}", ready(head, f"{number}/{cap}", body=scenarios("qa-1", "qa-2")), head=head)
    run.poll()
    run.finish("codex", f"v{number}")
    run.post(f"v{number}", verdict(head, "APPROVE", f"{number}/{cap}"))
    run.post(f"q{number}", qa_report(head, "FAIL", body=_qa_body(failed), cause="product"))
    run.poll(3)


def _repeat_wakes(run: Harness) -> list[str]:
    return [
        str(json.loads(detail)["detail"])
        for (detail,) in run.rows("SELECT detail FROM jobs WHERE action = 'clarify' ORDER BY rowid")
        if "repeat-block:" in str(detail)
    ]


def _replay_5958_to_overrule(tmp_path: Path) -> Harness:
    run = _harness(tmp_path)
    run.post("r1", ready(HEAD_1, "1/3", body=scenarios("qa-1", "qa-2")), head=HEAD_1)
    run.poll()
    run.finish("codex", "v1")
    run.post(
        "v1",
        verdict(HEAD_1, "REVISE", "1/3")
        + "- [blocking] f-1: fix layout.\n- [blocking] f-2: fix focus order.\n",
    )
    run.post("q1", qa_report(HEAD_1, "PASS"))
    run.poll(3)

    _approve_with_qa_fail(run, number=2, head=HEAD_2, failed=["qa-1"], prior_fix=True)
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("fixing", 2)]

    _approve_with_qa_fail(run, number=3, head=HEAD_3, failed=["qa-1"], prior_fix=True)
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("waiting-max", 3)]
    wakes = _repeat_wakes(run)
    assert len(wakes) == 1
    assert "repeat-block: qa-1" in wakes[0]
    assert "stops=1, for=factory" in wakes[0]

    run.post("go-overrule", OVERRULE_GO)
    run.now[0] += 600
    run.poll()
    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'go-overrule'") == [
        ("overruled-finding",)
    ]
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("review", 2)]
    return run


def test_5958_replay_overruled_qa_repeat_moves_to_merge_path(tmp_path: Path) -> None:
    run = _replay_5958_to_overrule(tmp_path)

    run.finish("codex", "v3-fixcheck")
    run.post("v3-fixcheck", verdict(HEAD_3, "APPROVE", "3/3"))
    run.poll(3)

    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'v3-fixcheck'") == [
        ("merge-queue",)
    ]
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("merge-queue",)]
    assert run.actions.handoffs == [HEAD_3]
    assert len(_repeat_wakes(run)) == 1


def test_overruled_qa_repeat_works_for_legacy_null_overrule_row(tmp_path: Path) -> None:
    run = _replay_5958_to_overrule(tmp_path)
    with run.queue.connect() as connection:
        connection.execute(
            "UPDATE review_events SET qa_failed = NULL WHERE comment_id = 'go-overrule'"
        )
        connection.commit()

    run.finish("codex", "v3-fixcheck")
    run.post("v3-fixcheck", verdict(HEAD_3, "APPROVE", "3/3"))
    run.poll(3)

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("merge-queue",)]
    assert run.actions.handoffs == [HEAD_3]
    assert len(_repeat_wakes(run)) == 1


def test_overruled_capped_qa_finding_moves_to_merge_path(tmp_path: Path) -> None:
    run = _harness(tmp_path, rounds_high=1, stop_on="rounds")
    _approve_with_qa_fail(run, number=1, head=HEAD_3, failed=["qa-1"], cap=1)
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("capped", 1)]

    run.post("go-overrule", OVERRULE_GO)
    run.now[0] += 600
    run.poll()
    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'go-overrule'") == [
        ("overruled-finding",)
    ]

    run.finish("codex", "v1-fixcheck")
    run.post("v1-fixcheck", verdict(HEAD_3, "APPROVE", "1/1"))
    run.poll(3)

    assert run.rows("SELECT workflow_state FROM ticket_state") == [("merge-queue",)]
    assert run.actions.handoffs == [HEAD_3]


def test_overruling_one_qa_finding_still_blocks_another_failed_qa_finding_at_same_head(
    tmp_path: Path,
) -> None:
    run = _harness(tmp_path)
    _approve_with_qa_fail(run, number=1, head=HEAD_1, failed=["qa-1"])
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("fixing",)]

    _approve_with_qa_fail(run, number=2, head=HEAD_2, failed=["qa-1", "qa-2"], prior_fix=True)
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]
    assert "repeat-block: qa-1" in _repeat_wakes(run)[-1]

    run.post("go-overrule", OVERRULE_GO)
    run.now[0] += 600
    run.poll()

    run.finish("codex", "v2-fixcheck")
    run.post("v2-fixcheck", verdict(HEAD_2, "APPROVE", "2/3"))
    run.poll(3)

    assert run.actions.handoffs == []
    assert run.rows("SELECT workflow_state, review_round FROM ticket_state") == [("fixing", 2)]
    assert run.rows("SELECT qa_failed FROM review_events WHERE comment_id = 'v2-fixcheck'") == [
        ('["qa-2"]',)
    ]
    assert len(_repeat_wakes(run)) == 1


def test_new_qa_failure_on_different_finding_at_same_head_still_blocks(tmp_path: Path) -> None:
    run = _replay_5958_to_overrule(tmp_path)
    run.post("q3-new", qa_report(HEAD_3, "FAIL", body=_qa_body(["qa-2"]), cause="product"))
    with run.queue.connect() as connection:
        connection.execute(
            "UPDATE qa_runs SET comment_id = 'q3-new' WHERE head = ? AND arm = 'primary'",
            (HEAD_3,),
        )
        connection.commit()

    run.finish("codex", "v3-fixcheck")
    run.post("v3-fixcheck", verdict(HEAD_3, "APPROVE", "3/3"))
    run.poll(3)

    assert run.actions.handoffs == []
    assert run.rows("SELECT workflow_state FROM ticket_state") != [("merge-queue",)]
    assert run.rows("SELECT qa_failed FROM review_events WHERE comment_id = 'v3-fixcheck'") == [
        ('["qa-2"]',)
    ]


def test_overruled_qa_finding_still_blocks_at_a_different_head(tmp_path: Path) -> None:
    run = _replay_5958_to_overrule(tmp_path)

    run.finish("codex", "v3-revise")
    run.post("v3-revise", verdict(HEAD_3, "REVISE", "3/3") + "- [blocking] f-9: fix edge case.\n")
    run.poll(3)
    assert run.rows("SELECT outcome FROM handled_comments WHERE comment_id = 'v3-revise'") == [
        ("queued-review-fix",)
    ]
    assert len(_repeat_wakes(run)) == 1

    _approve_with_qa_fail(run, number=4, head=HEAD_4, failed=["qa-1"], cap=4, prior_fix=True)

    assert run.actions.handoffs == []
    assert run.rows("SELECT workflow_state FROM ticket_state") != [("merge-queue",)]
    assert run.rows("SELECT qa_failed FROM review_events WHERE comment_id = 'v4'") == [
        ('["qa-1"]',)
    ]


def test_overruling_reviewer_finding_does_not_clear_unoverruled_qa_failure(tmp_path: Path) -> None:
    run = _harness(tmp_path)
    run.post("r1", ready(HEAD_1, "1/3", body=scenarios("qa-1", "qa-2")), head=HEAD_1)
    run.poll()
    run.finish("codex", "v1")
    run.post("v1", verdict(HEAD_1, "REVISE", "1/3") + "- [blocking] f-1: bad copy.\n")
    run.post("q1", qa_report(HEAD_1, "PASS"))
    run.poll(3)

    run.finish("claude", "r2")
    run.post("r2", ready(HEAD_2, "2/3", body=scenarios("qa-1", "qa-2")), head=HEAD_2)
    run.poll()
    run.finish("codex", "v2")
    run.post("v2", verdict(HEAD_2, "REVISE", "2/3") + "- [blocking] f-1: still bad copy.\n")
    run.post("q2", qa_report(HEAD_2, "FAIL", body=_qa_body(["qa-1"]), cause="product"))
    run.poll(3)
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("waiting-max",)]
    assert "repeat-block: f-1" in _repeat_wakes(run)[-1]

    run.post("go-overrule", OVERRULE_GO)
    run.now[0] += 600
    run.poll()

    run.finish("codex", "v2-fixcheck")
    run.post("v2-fixcheck", verdict(HEAD_2, "APPROVE", "2/3"))
    run.poll(3)

    assert run.actions.handoffs == []
    assert run.rows("SELECT workflow_state FROM ticket_state") == [("fixing",)]
    assert run.rows("SELECT qa_failed FROM review_events WHERE comment_id = 'v2-fixcheck'") == [
        ('["qa-1"]',)
    ]
