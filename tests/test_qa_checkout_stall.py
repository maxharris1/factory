from __future__ import annotations

from dataclasses import replace

import pytest

from lib.qa_checkout_stall import StallInput, StallPolicy, evaluate, evaluate_replay
from lib.qa_lane_progress import (
    Attempt,
    FinalProbe,
    HeartbeatRecord,
    LaneProgress,
    Milestone,
    ObservationRecord,
    ProgressRecorder,
    ProviderState,
    ReadTally,
    StopReply,
    Upload,
    fold_heartbeat_read,
)
from lib.qa_stage_clock import Observation, StageKey, _fold, _order

M = Milestone
T0 = 1_700_000_000.0
CHECKOUT = 60
POLICY = StallPolicy(stale_after=120.0)
HEALTHY = ReadTally(listed=True)
KEY = StageKey("project-a", Attempt("lane-1", "run-1", 1, "claude-cloud"))


def at(offset, fact, *, key=KEY, produced=None):
    return Observation(key, T0 + offset, fact, None if produced is None else T0 + produced)


def stalled(until, *, key=KEY, first_poll=0, checkout=CHECKOUT, produced=None):
    events = [
        at(0, M.RUNNER_ACCEPTED, key=key),
        at(10, M.CHECKOUT_STARTED, key=key),
        at(checkout, M.CHECKOUT_DONE, key=key, produced=produced),
    ]
    return events + [at(t, HEALTHY, key=key) for t in range(first_poll, until + 1, 20)]


def monitored(attempt=KEY.attempt):
    return fold_heartbeat_read(HeartbeatRecord(attempt, offer="requested"), T0, "absent")


def decide(events, offset, *, key=KEY, **kwargs):
    return evaluate_replay(events, key, cutoff=T0 + offset, policy=POLICY, heartbeat=monitored(key.attempt), **kwargs)


def snapshot(events, offset, *, key=KEY, **kwargs):
    progress, record = LaneProgress(key.attempt), ObservationRecord(key.attempt)
    for item in sorted(events, key=_order):
        progress, record = _fold(progress, record, item)
    fields = dict(startup="requested", latest_attempt=key.attempt.attempt, lane_active=True) | kwargs
    return StallInput(key.project, progress, record, monitored(key.attempt), cutoff=T0 + offset, **fields)


def outcome(decision):
    return decision.decision, decision.reason, None if decision.signal_at is None else decision.signal_at - T0


@pytest.mark.parametrize(
    ("waited", "expected"),
    [(899, ("wait", "below-threshold", None)), (900, ("candidate", "threshold-met", 960.0)),
     (901, ("candidate", "threshold-met", 961.0))],
    ids=["899-wait", "900-candidate", "901-candidate"],
)
def test_ac1_threshold_boundary(waited, expected):
    offset = CHECKOUT + waited
    decision = decide(stalled(offset), offset)
    assert outcome(decision) == expected
    assert (decision.checkout_at, decision.observed) == (T0 + CHECKOUT, float(waited))


def test_ac1_only_verified_checkout_starts_clock():
    offset = CHECKOUT + 900
    started_only = [event for event in stalled(offset) if event.fact != M.CHECKOUT_DONE]
    assert outcome(decide(started_only, offset)) == ("abstain", "no-verified-checkout", None)

    implied = snapshot(stalled(offset), offset)
    implied = replace(implied, progress=replace(implied.progress, observed={M.RUNNER_ACCEPTED: T0}))
    assert implied.progress.reached == M.CHECKOUT_DONE
    assert outcome(evaluate(implied, POLICY)) == ("abstain", "no-verified-checkout", None)

    backdated = decide(stalled(CHECKOUT + 500, produced=CHECKOUT - 500), CHECKOUT + 500)
    assert (backdated.decision, backdated.observed) == ("wait", 500.0)

    future = decide(stalled(offset, produced=offset + 60), offset)
    assert outcome(future) == ("abstain", "clock-uncertain", None)


@pytest.mark.parametrize("waited", [899, 900, 901])
def test_ac1_reconstructed_worker_replays_identically(tmp_path, waited):
    offset = CHECKOUT + waited
    attempt = KEY.attempt
    events = stalled(offset)
    split = T0 + CHECKOUT + 400

    def write(recorder, item):
        if isinstance(item.fact, Milestone):
            recorder.record(attempt, item.fact, item.seen_at)
        else:
            recorder.fold_observation(attempt, item.seen_at, item.fact)

    first = ProgressRecorder(tmp_path)
    first.record_heartbeat_offer(attempt, "requested")
    first.record_heartbeat_read(attempt, T0, "absent")
    ordered = sorted(events, key=_order)
    for item in (e for e in ordered if e.seen_at <= split):
        write(first, item)
    resumed = ProgressRecorder(tmp_path)
    for item in (e for e in ordered if e.seen_at > split):
        write(resumed, item)

    item = StallInput(
        KEY.project,
        resumed.load(attempt),
        resumed.load_observation(attempt),
        resumed.load_heartbeat(attempt),
        startup="requested",
        latest_attempt=1,
        lane_active=True,
        cutoff=T0 + offset,
    )
    assert evaluate(item, POLICY) == decide(events, offset)
    assert evaluate(item, POLICY).decision == ("wait" if waited < 900 else "candidate")


def test_ac1_late_first_poll_is_blind_not_observed():
    blind = 200
    first_poll = CHECKOUT + blind

    at_threshold = decide(stalled(CHECKOUT + 900, first_poll=first_poll), CHECKOUT + 900)
    assert (at_threshold.decision, at_threshold.observed) == ("wait", 700.0)

    just_short = CHECKOUT + 900 + blind - 1
    assert decide(stalled(just_short, first_poll=first_poll), just_short).decision == "wait"

    fires = CHECKOUT + 900 + blind
    decision = decide(stalled(fires, first_poll=first_poll), fires)
    assert outcome(decision) == ("candidate", "threshold-met", float(fires))
    assert decision.observed == 900.0


THRESHOLD = CHECKOUT + 900

REPLAYED_DEFEATS = [
    ("boot-started", [at(THRESHOLD, M.BOOT_STARTED)], "progressed"),
    ("boot-refused", [at(THRESHOLD, M.BOOT_REFUSED)], "lane-terminal"),
    ("app-ready", [at(THRESHOLD, M.APP_READY)], "progressed"),
    ("doctor-failed", [at(THRESHOLD, M.DOCTOR_FAILED)], "lane-terminal"),
    ("doctor-passed", [at(THRESHOLD, M.DOCTOR_PASSED)], "progressed"),
    ("checkpoint", [at(THRESHOLD, M.CHECKPOINT)], "progressed"),
    ("stop-confirmed", [at(THRESHOLD, StopReply("acknowledged", T0 + THRESHOLD))], "lane-terminal"),
    ("provider-finished", [at(THRESHOLD, ProviderState("finished", T0 + THRESHOLD))], "lane-terminal"),
    ("provider-failed", [at(THRESHOLD, ProviderState("failed", T0 + THRESHOLD))], "lane-terminal"),
]


def _with_upload(item, target, result="ok"):
    uploads = {target: Upload(item.cutoff, result)}
    return replace(item, progress=replace(item.progress, uploads=uploads))


SNAPSHOT_DEFEATS = [
    ("result-upload", lambda item: _with_upload(item, "result"), "in-flight-result"),
    ("result-upload-failed", lambda item: _with_upload(item, "result", "server"), "in-flight-result"),
    ("final-probe", lambda item: replace(item, record=replace(item.record, final=FinalProbe(item.cutoff, "no-new-receipt"))),
     "lane-terminal"),
    ("lane-inactive", lambda item: replace(item, lane_active=False), "lane-terminal"),
    ("superseded", lambda item: replace(item, latest_attempt=2), "superseded"),
]


@pytest.mark.parametrize(("extra", "reason"), [case[1:] for case in REPLAYED_DEFEATS],
                         ids=[case[0] for case in REPLAYED_DEFEATS])
def test_ac3_progress_at_threshold_defeats(extra, reason):
    assert decide(stalled(THRESHOLD), THRESHOLD).decision == "candidate"
    assert outcome(decide(stalled(THRESHOLD) + extra, THRESHOLD)) == ("defeated", reason, None)


@pytest.mark.parametrize(("change", "reason"), [case[1:] for case in SNAPSHOT_DEFEATS],
                         ids=[case[0] for case in SNAPSHOT_DEFEATS])
def test_ac3_snapshot_evidence_at_threshold_defeats(change, reason):
    item = snapshot(stalled(THRESHOLD), THRESHOLD)
    assert evaluate(item, POLICY).decision == "candidate"
    assert outcome(evaluate(change(item), POLICY)) == ("defeated", reason, None)


def test_ac3_checkout_upload_does_not_defeat():
    item = _with_upload(snapshot(stalled(THRESHOLD), THRESHOLD), "checkout")
    assert evaluate(item, POLICY).decision == "candidate"


def test_ac3_earlier_attempt_and_other_provider_never_qualify():
    cursor = StageKey("project-a", Attempt("lane-1", "run-1", 1, "cursor-cloud"))
    assert outcome(decide(stalled(THRESHOLD + 600, key=cursor), THRESHOLD + 600, key=cursor)) == (
        "defeated", "other-provider", None,
    )

    second = StageKey("project-a", Attempt("lane-1", "run-1", 2, "claude-cloud"))
    events = stalled(THRESHOLD + 600) + stalled(THRESHOLD + 600, key=second, checkout=THRESHOLD)
    assert outcome(decide(events, THRESHOLD + 600, latest_attempt=2)) == ("defeated", "superseded", None)
    retry = decide(events, THRESHOLD + 600, key=second, latest_attempt=2)
    assert (retry.decision, retry.observed) == ("wait", 600.0)


def test_ac1_unobserved_wait_never_counts():
    open_gap = [e for e in stalled(THRESHOLD + 100) if e.seen_at <= T0 + THRESHOLD + 40]
    open_gap += [at(t, "poll-missed") for t in (THRESHOLD + 60, THRESHOLD + 80, THRESHOLD + 100)]
    assert outcome(decide(open_gap, THRESHOLD + 100)) == ("abstain", "observer-gap", None)

    silent = [e for e in stalled(THRESHOLD) if e.seen_at <= T0 + CHECKOUT + 500]
    assert outcome(decide(silent, THRESHOLD)) == ("abstain", "clock-uncertain", None)
