from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from lib import qa_cloud
from lib.dispatch import qa as qa_dispatch
from lib.handoff import parse_comment
from lib.qa_cloud import BACKOFF_SECONDS
from lib.qa_runners import Lane, Launched, RunnerOutage, submission_uncertain, uncertain_submission
from lib.qa_runners.claude_cloud import ClaudeCloudConfig, ClaudeCloudRunner
from tests.qa_support import HEAD_A, HEAD_B
from tests.test_qa_cloud import (
    PRIVATE, WEIGHTED, Lab, _assert_never_claims_stopped, _assert_no_private_detail, _assignment_events,
    _blocked_comments, _Crash,
)

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")

CLAUDE, CURSOR = "claude-cloud", "cursor-cloud"
CLAUDE_WEIGHTED = {"selected": WEIGHTED["fallbacks"][0], "fallbacks": [WEIGHTED["selected"]]}
UNRESOLVED = "launch-unresolved:RunnerOutage"
LANES = "SELECT runner, state, reason FROM qa_lanes WHERE job_id = ?"
CALLED_AT = "SELECT launch_called_at FROM qa_lanes WHERE job_id = ?"


def _lose_claude_reply(lab: Lab) -> None:
    fake = lab.fakes[CLAUDE]
    submit = fake.launch

    def lost(lane: Lane) -> Launched:
        launched = submit(lane)
        if launched.adopted:
            return launched
        raise uncertain_submission(RunnerOutage(PRIVATE))

    fake.launch = lost  # type: ignore[method-assign]


def _acceptances(lab: Lab) -> dict[str, int]:
    return {name: len(fake.agents) for name, fake in lab.fakes.items()}


def _unresolved_claude_run(tmp_path: Path) -> tuple[Lab, float]:
    lab = Lab(tmp_path, lanes=1, runners=(CLAUDE, CURSOR), gate="block")
    _lose_claude_reply(lab)
    first = lab.enqueue(ids=1)
    lab.tick(3)
    assert lab.run.rows(LANES, first) == [(CLAUDE, "gap", UNRESOLVED)]
    [(called_at,)] = lab.run.rows(CALLED_AT, first)
    return lab, called_at


@pytest.mark.parametrize("recovery", ["same-worker", "new-worker", "crash-before-close"])
@pytest.mark.parametrize("order", ["claude-first", "cursor-refused-first"])
def test_lost_claude_reply_holds_one_acceptance_and_names_claude(tmp_path: Path, order: str, recovery: str) -> None:
    runners = (CLAUDE, CURSOR) if order == "claude-first" else (CURSOR, CLAUDE)
    lab = Lab(tmp_path, lanes=1, runners=runners, gate="block")
    if order == "cursor-refused-first":
        lab.fakes[CURSOR].launch_errors.append(RunnerOutage("connection refused"))
    _lose_claude_reply(lab)
    job = lab.enqueue(ids=1, runner=runners[0])
    launched_at = lab.run.now[0]

    if recovery == "crash-before-close":
        def crash(*_args: Any, **_kwargs: Any) -> None:
            raise _Crash("worker died before closing the lane")

        lab.silent.add((0, 1))
        lab.worker._close = crash  # type: ignore[method-assign]
        with pytest.raises(_Crash):
            lab.tick()
        lab.worker = lab.new_worker()
        lab.tick(3)
        assert lab.run.rows("SELECT runner, state, agent_id, launch_called_at FROM qa_lanes WHERE job_id = ?", job) == [
            (CLAUDE, "running", f"{CLAUDE}-1", launched_at)
        ]
        assert _acceptances(lab) == {CLAUDE: 1, CURSOR: 0}
        assert lab.posted == {}
        return

    lab.tick()
    if recovery == "new-worker":
        lab.worker = lab.new_worker()
    lab.tick(2)
    lab.run.now[0] = launched_at + BACKOFF_SECONDS + 1
    lab.tick(2)

    assert _acceptances(lab) == {CLAUDE: 1, CURSOR: 0}
    assert lab.run.rows(LANES, job) == [(CLAUDE, "gap", UNRESOLVED)]
    assert lab.run.rows(CALLED_AT, job) == [(launched_at,)]
    assert lab.fakes[CLAUDE].stopped == []
    comment = lab.only_comment()
    assert (lab.header()["result"], lab.header()["runner"]) == ("BLOCKED", CLAUDE)
    assert "claude-cloud may have started an agent" in comment
    assert "PASS" not in comment and "ISSUES" not in comment and "Cursor may" not in comment
    assert PRIVATE not in comment
    moves = [(move["from"], move["to"]) for move in _assignment_events(lab, job, "qa-runner-moved")]
    assert moves == ([] if order == "claude-first" else [(CURSOR, CLAUDE)])
    _assert_never_claims_stopped(comment, "\n".join(lab.logs))
    _assert_no_private_detail(lab)


@pytest.mark.parametrize("restart", [False, True], ids=["same-worker", "restart"])
@pytest.mark.parametrize("ranking", ["same", "flipped", "weighted"])
def test_unresolved_claude_prior_holds_retries_on_any_runner(tmp_path: Path, ranking: str, restart: bool) -> None:
    lab, called_at = _unresolved_claude_run(tmp_path)
    assert qa_dispatch.decide_gate("APPROVE", qa_dispatch.EnvFailed(len(_blocked_comments(lab)))) == qa_dispatch.RetryQa()
    runner = CLAUDE if ranking == "same" else CURSOR
    if ranking == "flipped":
        base = lab.run.thread.base.factory
        flipped = replace(base, qa=replace(base.qa, runners=tuple(reversed(base.qa.runners))))
        lab.run.thread.base = replace(lab.run.thread.base, factory=flipped)
    if restart:
        lab.worker = lab.new_worker()
    assignment = WEIGHTED if ranking == "weighted" else None

    lab.run.now[0] = called_at + 299
    retry = lab.enqueue(ids=1, runner=runner, assignment=assignment, run_id="run-784-retry")
    lab.tick(3)

    assert lab.run.rows(LANES, retry) == [(runner, "gap", qa_cloud.UNRESOLVED_PRIOR)]
    assert lab.run.rows(CALLED_AT, retry) == [(None,)]
    assert _acceptances(lab) == {CLAUDE: 1, CURSOR: 0}
    blocked = _blocked_comments(lab)
    assert len(blocked) == 2
    assert qa_dispatch.decide_gate("APPROVE", qa_dispatch.EnvFailed(len(blocked))) == qa_dispatch.ParkQa()
    assert "an earlier launch may have started an agent" in blocked[1]
    assert f"launch-unresolved:prior on {runner} (prior on {CLAUDE})" in "\n".join(lab.logs)
    for comment in blocked:
        _assert_never_claims_stopped(comment, "\n".join(lab.logs))

    del lab.fakes[CLAUDE].launch
    later = lab.enqueue(ids=1, runner=runner, assignment=assignment, run_id="run-784-later")
    lab.tick(3)
    assert lab.run.rows(LANES, later) == [(runner, "reported", None)]
    assert sum(_acceptances(lab).values()) == 2
    _assert_no_private_detail(lab)


@pytest.mark.parametrize(
    "other", [{"ticket": "785"}, {"head": HEAD_B}, {"arm": "shootout"}], ids=["ticket", "head", "shootout-arm"]
)
def test_unresolved_claude_prior_isolates_other_work(tmp_path: Path, other: dict[str, str]) -> None:
    lab, called_at = _unresolved_claude_run(tmp_path)
    lab.current_head = other.get("head", HEAD_A)

    job = lab.enqueue(ids=1, runner=CURSOR, run_id="run-other", **other)
    lab.tick()

    assert lab.run.now[0] < called_at + 300
    assert _acceptances(lab) == {CLAUDE: 1, CURSOR: 1}
    assert [(runner, reason) for runner, _, reason in lab.run.rows(LANES, job)] == [(CURSOR, None)]


def _git_timeout(tmp_path: Path) -> RunnerOutage:
    def expire(argv: list[str], **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(argv, 1)

    runner = ClaudeCloudRunner(ClaudeCloudConfig(config_dir=tmp_path / "claude-config"), run=expire, environ={})
    with pytest.raises(RunnerOutage) as caught:
        runner._git("fetch")
    return caught.value


ERRORS: dict[str, Callable[[Path], RunnerOutage]] = {
    "git-timeout": _git_timeout,
    "uncertain-text-untagged": lambda _: RunnerOutage("claude --cloud launch timed out"),
    "tagged-plain-text": lambda _: uncertain_submission(RunnerOutage("unavailable")),
}


@pytest.mark.parametrize("routing", ["ordered", "weighted", "no-backup"])
@pytest.mark.parametrize("error", ERRORS)
def test_definite_claude_outage_keeps_fallback_and_requeue(tmp_path: Path, error: str, routing: str) -> None:
    lab = Lab(tmp_path, lanes=1, runners=(CLAUDE,) if routing == "no-backup" else (CLAUDE, CURSOR), gate="block")
    outage = ERRORS[error](tmp_path)
    tagged = error == "tagged-plain-text"
    assert submission_uncertain(outage) is tagged
    lab.fakes[CLAUDE].launch_errors.append(outage)
    job = lab.enqueue(ids=1, assignment=CLAUDE_WEIGHTED if routing == "weighted" else None)
    lab.tick()

    moves = [(move["from"], move["to"], move["reason"]) for move in _assignment_events(lab, job, "qa-runner-moved")]
    requeues = lab.run.rows("SELECT detail FROM job_events WHERE job_id = ? AND event = 'qa-requeued'", job)
    if tagged:
        assert (moves, requeues) == ([], [])
        assert lab.run.rows(LANES, job) == [(CLAUDE, "gap", UNRESOLVED)]
        assert _acceptances(lab) == {CLAUDE: 0, CURSOR: 0}
        return
    if routing == "no-backup":
        assert (moves, requeues) == ([], [(f"{CLAUDE}:RunnerOutage",)])
        assert lab.run.rows(LANES, job) == []
        lab.run.now[0] += BACKOFF_SECONDS
        lab.worker = lab.new_worker()
        served = CLAUDE
    else:
        assert (moves, requeues) == ([(CLAUDE, CURSOR, "launch-outage")], [])
        served = CURSOR
    lab.tick(3)
    assert lab.run.rows(LANES, job) == [(served, "reported", None)]
    assert sum(_acceptances(lab).values()) == 1
    [(_, body)] = lab.posted.values()
    assert parse_comment(body).as_dict()["result"] == "PASS"
