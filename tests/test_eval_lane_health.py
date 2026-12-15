import copy
import random
from datetime import datetime, timedelta, timezone

import pytest

from lib import eval_lane_health
from lib.eval_lane_health import Tally

REPO = "acme/app"
H = "3b732192" + "0" * 32
H2 = "c" * 40
SINCE = datetime(2026, 12, 14, tzinfo=timezone.utc)
UNTIL = SINCE + timedelta(days=1)
T = SINCE.timestamp()


def _obs(lane_id, at, state, *, reason=None, started=0, runner="claude-cloud", kind="head", head=H, slice=0,
         pr=7, repo=REPO):
    return {"lane_id": lane_id, "repo": repo, "pr": pr, "kind": kind, "slice": slice, "head": head,
            "runner": runner, "started_at": None if started is None else T + started, "state": state,
            "reason": reason, "at": None if at is None else T + at}


def _attempt(lane_id, start, end, state, reason=None, **identity):
    return [_obs(lane_id, start, "running", started=start, **identity),
            _obs(lane_id, end, state, reason=reason, started=start, **identity)]


TIMED_OUT_TWICE_THEN_PASS = [
    *_attempt("a1", 0, 3600, "timed-out", "no-result-in-time"),
    *_attempt("a2", 3700, 7300, "timed-out", "no-result-in-time"),
    *_attempt("a3", 7400, 8000, "reported"),
]
UNFINISHED = [_obs("u1", 100, "running", started=100, slice=1)]
NEW_HEAD_PASS = _attempt("n1", 9000, 9500, "reported", head=H2)
FALLBACK_PASS = _attempt("f1", 3800, 4400, "reported", runner="cursor-cloud")
SNAPSHOT = TIMED_OUT_TWICE_THEN_PASS + UNFINISHED + NEW_HEAD_PASS + FALLBACK_PASS


def _build(observations, *, until=UNTIL):
    return eval_lane_health.build(observations, repo=REPO, since=SINCE, until=until)


@pytest.mark.parametrize("source,target", [("claude-cloud", "cursor-cloud"), ("cursor-cloud", "claude-cloud")])
def test_launch_redirect_counts_once_on_the_runner_at_the_cutoff(source, target):
    first = _obs("l1", 0, "launching", runner=source)
    redirected = [
        _obs("l1", 1, "launching", runner=target),
        _obs("l1", 32, "running", runner=target, started=30),
        {**_obs("l1", 92, "reported", runner=target, started=30), "finished_at": T + 89},
    ]
    history = [first, *redirected]
    completed = _build(redirected)
    active = _build([first])
    assert completed.groups == {(target, "head"): Tally(
        lanes=1, attempts=1, retries=0, attempt_outcomes={"product": 1}, attempt_seconds={"product": 59},
        first_outcomes={"product": 1}, final_outcomes={"product": 1}, timed_lanes=1, lane_seconds=59,
    )}
    assert active.groups == {(source, "head"): Tally(
        lanes=1, attempts=1, attempt_outcomes={"active": 1}, first_outcomes={"active": 1}, final_outcomes={"active": 1},
    )}
    for replay in (history, history[::-1], history + history):
        assert _build(replay) == completed
        assert _build(replay, until=SINCE + timedelta(seconds=1)) == active


def test_retries_and_time_count_once_without_joining_new_heads_or_fallbacks():
    duplicated = SNAPSHOT + TIMED_OUT_TWICE_THEN_PASS[:2] + UNFINISHED

    assert _build(duplicated).groups == {
        ("claude-cloud", "head"): Tally(
            lanes=3, attempts=5, retries=2,
            attempt_outcomes={"no-result": 2, "product": 2, "active": 1},
            attempt_seconds={"no-result": 7200, "product": 1100},
            first_outcomes={"no-result": 1, "active": 1, "product": 1},
            final_outcomes={"product": 2, "active": 1},
            timed_lanes=2, lane_seconds=8500,
        ),
        ("cursor-cloud", "head"): Tally(
            lanes=1, attempts=1, attempt_outcomes={"product": 1}, attempt_seconds={"product": 600},
            first_outcomes={"product": 1}, final_outcomes={"product": 1}, timed_lanes=1, lane_seconds=600,
        ),
    }


def test_outcomes_are_separated_by_runner_and_kind_for_the_project_and_window():
    observations = [
        *_attempt("h1", 0, 600, "timed-out", "handover-timeout"),
        *_attempt("h2", 0, 300, "gap", "handover-ended", slice=1),
        *_attempt("e1", 0, 200, "gap", "ended-without-result", slice=2),
        *_attempt("l1", 0, 5, "gap", "launch-failed:UsageLimit", slice=3),
        *_attempt("c1", 0, 50, "cancelled", slice=4),
        *_attempt("r1", 0, 400, "reported", kind="regression"),
        *_attempt("x1", 0, 400, "mystery", slice=5),
        *_attempt("other", 0, 400, "reported", repo="acme/other"),
        *_attempt("early", -100, 400, "reported", slice=6),
        *_attempt("late", 86400, 86500, "reported", slice=7),
    ]

    groups = _build(observations).groups

    assert groups[("claude-cloud", "head")].attempt_outcomes == {
        "missing-handover": 2, "no-result": 1, "failed": 1, "cancelled": 1, "unknown": 1,
    }
    assert groups[("claude-cloud", "head")].attempts == 6
    assert groups[("claude-cloud", "regression")].attempt_outcomes == {"product": 1}
    assert set(groups) == {("claude-cloud", "head"), ("claude-cloud", "regression")}


def test_report_names_each_denominator():
    report = eval_lane_health.render(_build(SNAPSHOT))

    assert "claude-cloud head: 3 lanes, 5 attempts, 2 retries" in report
    assert "  attempts: no-result 2/5, missing-handover 0/5, product 2/5," in report
    assert "  first attempt: no-result 1/3," in report
    assert "  time: no-result 7200s of 8300s attempt time; 8500s over 2 timed lanes" in report


def test_work_after_the_cutoff_cannot_improve_the_frozen_result():
    after = 86400 + 60
    later = [
        _obs("u1", after, "reported", started=100, slice=1),
        *_attempt("a4", after, after + 10, "reported"),
    ]

    assert _build(SNAPSHOT + later) == _build(SNAPSHOT)


def test_incomplete_timestamps_and_conflicting_state_are_unknown():
    observations = [
        _obs("s1", 50, "reported", started=None),
        _obs("s2", None, "reported", started=0, slice=1),
        _obs("s3", 70, "reported", started=0, slice=2),
        _obs("s3", 70, "timed-out", reason="no-result-in-time", started=0, slice=2),
    ]

    tally = _build(observations).groups[("claude-cloud", "head")]

    assert tally.attempt_outcomes == {"unknown": 3}
    assert tally.attempt_seconds == {}
    assert tally.timed_lanes == 0


def test_shuffled_replay_is_identical_and_leaves_the_source_unchanged():
    source = SNAPSHOT + SNAPSHOT[:3]
    before = copy.deepcopy(source)
    expected = _build(source)

    for seed in range(5):
        shuffled = list(source)
        random.Random(seed).shuffle(shuffled)
        assert _build(shuffled) == expected
        assert eval_lane_health.render(_build(shuffled)) == eval_lane_health.render(expected)
    assert source == before


def test_bounds_must_be_utc_aware():
    with pytest.raises(eval_lane_health.EvalLaneHealthError, match="UTC"):
        eval_lane_health.build(SNAPSHOT, repo=REPO, since=datetime(2026, 12, 14), until=UNTIL)


@pytest.mark.parametrize("change", [{"head": H2}, {"runner": "cursor-cloud"}])
def test_one_attempt_cannot_change_identity_after_start(change):
    moved = {**UNFINISHED[0], **change, "at": T + 200}

    with pytest.raises(eval_lane_health.EvalLaneHealthError, match="u1"):
        _build(UNFINISHED + [moved])


@pytest.mark.parametrize("change", [
    {"head": H2}, {"slice": 1}, {"kind": "regression"}, {"pr": 8}, {"at": T}, {"at": None},
])
def test_launch_redirect_rejects_incompatible_observations(change):
    first = _obs("l1", 0, "launching")
    moved = {**_obs("l1", 1, "launching", runner="cursor-cloud"), **change}

    with pytest.raises(eval_lane_health.EvalLaneHealthError, match="l1"):
        _build([first, moved])


def test_rereading_a_closed_row_adds_no_time():
    reread = [*_attempt("a1", 0, 3600, "timed-out", "no-result-in-time"),
              _obs("a1", 7200, "timed-out", reason="no-result-in-time")]
    finished = [_obs("b1", 0, "running", slice=1),
                {**_obs("b1", 900, "reported", slice=1), "finished_at": T + 600}]

    groups = _build(reread + finished).groups[("claude-cloud", "head")]

    assert groups.attempt_seconds == {"no-result": 3600, "product": 600}
    assert groups.lane_seconds == 4200


def test_agreed_start_survives_conflicting_state_at_the_last_read():
    pre_window = [_obs("old1", 100, "running", started=-3600), _obs("old1", 100, "reported", started=-3600)]
    reordered = [
        _obs("a1", 0, "running"),
        _obs("a1", 500, "running"),
        _obs("a1", 500, "timed-out", reason="no-result-in-time"),
        *_attempt("a2", 200, 600, "reported"),
    ]

    assert _build(pre_window).groups == {}
    tally = _build(reordered).groups[("claude-cloud", "head")]
    assert tally.first_outcomes == {"unknown": 1}
    assert tally.final_outcomes == {"product": 1}
    assert (tally.timed_lanes, tally.lane_seconds) == (1, 600)


def test_lane_time_needs_a_known_first_start():
    observations = [_obs("a1", 100, "timed-out", reason="no-result-in-time", started=None),
                    *_attempt("a2", 200, 800, "reported")]

    tally = _build(observations).groups[("claude-cloud", "head")]

    assert tally.attempt_seconds == {"product": 600}
    assert (tally.timed_lanes, tally.lane_seconds) == (0, 0)


def test_launch_restamp_keeps_the_running_start():
    launched = [_obs("l1", 5, "launching", started=0), _obs("l1", 60, "running", started=15),
                {**_obs("l1", 630, "reported", started=15), "finished_at": T + 615}]
    pre_window = [_obs("p1", 5, "launching", started=-100, slice=1), _obs("p1", 60, "running", started=-90, slice=1),
                  _obs("p1", 300, "reported", started=-90, slice=1)]

    assert _build(launched + pre_window).groups == {("claude-cloud", "head"): Tally(
        lanes=1, attempts=1, attempt_outcomes={"product": 1}, attempt_seconds={"product": 600},
        first_outcomes={"product": 1}, final_outcomes={"product": 1}, timed_lanes=1, lane_seconds=600,
    )}


def test_conflicting_finish_at_the_last_read_is_unknown():
    observations = [_obs("c1", 0, "running"),
                    {**_obs("c1", 900, "reported"), "finished_at": T + 600},
                    {**_obs("c1", 900, "reported"), "finished_at": T + 700}]

    tally = _build(observations).groups[("claude-cloud", "head")]

    assert tally.attempt_outcomes == {"unknown": 1}
    assert tally.attempt_seconds == {}
    assert (tally.timed_lanes, tally.lane_seconds) == (0, 0)
