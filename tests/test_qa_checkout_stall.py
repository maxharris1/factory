from __future__ import annotations

import builtins
import socket
import time
from dataclasses import replace
from typing import get_args

import pytest

from lib.qa_checkout_stall import Decision, Reason, StallInput, StallPolicy, evaluate, evaluate_replay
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
    observe_heartbeat,
)
from lib.qa_stage_clock import Observation, StageKey, _fold, _order
from lib.qa_storage import Heartbeat, UploadAttempt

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


def heartbeat_polls(until, *, first_poll=0, outcome="absent"):
    return [(T0 + t, outcome) for t in range(first_poll, int(until) + 1, 20)]


def monitored(attempt=KEY.attempt, *, at_offset=0, outcome="absent"):
    return fold_heartbeat_read(HeartbeatRecord(attempt, offer="requested"), T0 + at_offset, outcome)


def decide(events, offset, *, key=KEY, heartbeat_reads=None, **kwargs):
    reads = heartbeat_polls(offset) if heartbeat_reads is None else heartbeat_reads
    return evaluate_replay(
        events,
        key,
        cutoff=T0 + offset,
        policy=POLICY,
        heartbeat_reads=reads,
        **kwargs,
    )


def snapshot(events, offset, *, key=KEY, **kwargs):
    progress, record = LaneProgress(key.attempt), ObservationRecord(key.attempt)
    for item in sorted(events, key=_order):
        progress, record = _fold(progress, record, item)
    fields = dict(
        heartbeat=monitored(key.attempt, at_offset=offset),
        startup="requested",
        latest_attempt=key.attempt.attempt,
        lane_active=True,
    ) | kwargs
    return StallInput(key.project, progress, record, cutoff=T0 + offset, **fields)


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
            recorder.record_heartbeat_read(attempt, item.seen_at, "absent")

    first = ProgressRecorder(tmp_path)
    first.record_heartbeat_offer(attempt, "requested")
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


COVERAGE_ABSTAINS = [
    ("startup-unknown", lambda item: replace(item, startup="unknown"), "boot-coverage-unknown"),
    ("startup-omitted:argument-cap", lambda item: replace(item, startup="omitted:argument-cap"), "boot-coverage-unknown"),
    ("startup-not-offered", lambda item: replace(item, startup="not-offered"), "boot-coverage-unknown"),
    (
        "heartbeat-omitted:brief-size",
        lambda item: replace(
            item,
            heartbeat=fold_heartbeat_read(HeartbeatRecord(KEY.attempt, offer="omitted:brief-size"), T0 + THRESHOLD, "absent"),
        ),
        "liveness-unmonitored",
    ),
    (
        "heartbeat-not-offered",
        lambda item: replace(
            item,
            heartbeat=fold_heartbeat_read(HeartbeatRecord(KEY.attempt, offer="not-offered"), T0 + THRESHOLD, "absent"),
        ),
        "liveness-unmonitored",
    ),
    (
        "heartbeat-unknown",
        lambda item: replace(
            item,
            heartbeat=fold_heartbeat_read(HeartbeatRecord(KEY.attempt, offer="unknown"), T0 + THRESHOLD, "absent"),
        ),
        "liveness-unmonitored",
    ),
    (
        "heartbeat-no-read",
        lambda item: replace(item, heartbeat=HeartbeatRecord(KEY.attempt, offer="requested")),
        "liveness-unmonitored",
    ),
    (
        "heartbeat-read-failed",
        lambda item: replace(item, heartbeat=monitored(at_offset=THRESHOLD, outcome="read-failed")),
        "liveness-unmonitored",
    ),
    (
        "heartbeat-rejected",
        lambda item: replace(item, heartbeat=monitored(at_offset=THRESHOLD, outcome="rejected")),
        "liveness-unmonitored",
    ),
    (
        "heartbeat-stale",
        lambda item: replace(item, heartbeat=monitored(at_offset=THRESHOLD - int(POLICY.stale_after) - 1, outcome="absent")),
        "liveness-unmonitored",
    ),
]


@pytest.mark.parametrize(
    ("change", "reason"),
    [case[1:] for case in COVERAGE_ABSTAINS],
    ids=[case[0] for case in COVERAGE_ABSTAINS],
)
def test_ac2_unknown_or_omitted_coverage_abstains(change, reason):
    base = snapshot(stalled(THRESHOLD), THRESHOLD)
    assert evaluate(base, POLICY).decision == "candidate"
    assert outcome(evaluate(change(base), POLICY)) == ("abstain", reason, None)

    at_stale_edge = replace(base, heartbeat=monitored(at_offset=THRESHOLD - int(POLICY.stale_after), outcome="absent"))
    assert evaluate(at_stale_edge, POLICY).decision == "candidate"
    assert outcome(decide(stalled(THRESHOLD), THRESHOLD, heartbeat_offer="omitted:brief-size")) == (
        "abstain",
        "liveness-unmonitored",
        None,
    )


def test_ac2_gaps_never_count_as_observed():
    outage_start, outage_end = 300, 500
    gap_len = outage_end - outage_start

    def with_outage(failure_fact, until):
        events = [
            at(0, M.RUNNER_ACCEPTED),
            at(10, M.CHECKOUT_STARTED),
            at(CHECKOUT, M.CHECKOUT_DONE),
        ]
        for t in range(0, until + 1, 20):
            fact = failure_fact if outage_start <= t < outage_end else HEALTHY
            events.append(at(t, fact))
        return events

    for failure_fact in ("poll-missed", ReadTally(listed=False), ReadTally(listed=True, fetch_failed=1)):
        events = with_outage(failure_fact, THRESHOLD + gap_len)
        assert outcome(decide(events, 400)) == ("abstain", "observer-gap", None)

        at_threshold = decide(events, THRESHOLD)
        assert outcome(at_threshold) == ("wait", "below-threshold", None)
        assert at_threshold.observed == float(900 - gap_len)

        fires = decide(events, THRESHOLD + gap_len)
        assert outcome(fires) == ("candidate", "threshold-met", float(THRESHOLD + gap_len))
        assert fires.observed == 900.0

    silent_start, silent_end = 200, 400
    silent_gap = silent_end - silent_start
    silent_events = [
        at(0, M.RUNNER_ACCEPTED),
        at(10, M.CHECKOUT_STARTED),
        at(CHECKOUT, M.CHECKOUT_DONE),
        *(at(t, HEALTHY) for t in range(0, silent_start + 1, 20)),
        *(at(t, HEALTHY) for t in range(silent_end, THRESHOLD + silent_gap + 1, 20)),
    ]
    assert outcome(decide(silent_events, 340)) == ("abstain", "clock-uncertain", None)

    recovered = decide(silent_events, THRESHOLD)
    assert outcome(recovered) == ("wait", "below-threshold", None)
    assert recovered.observed == float(900 - silent_gap)

    recovered_fires = decide(silent_events, THRESHOLD + silent_gap)
    assert outcome(recovered_fires) == ("candidate", "threshold-met", float(THRESHOLD + silent_gap))
    assert recovered_fires.observed == 900.0

    open_at_cutoff = [e for e in stalled(THRESHOLD + 200) if e.seen_at <= T0 + THRESHOLD + 140]
    open_at_cutoff += [at(t, "poll-missed") for t in (THRESHOLD + 160, THRESHOLD + 180, THRESHOLD + 200)]
    assert outcome(decide(open_at_cutoff, THRESHOLD + 200)) == ("abstain", "observer-gap", None)


OTHER_ATTEMPT = Attempt("lane-1", "run-1", 2, "claude-cloud")

INVALID_INPUTS = [
    ("nan-cutoff", lambda item, policy: (replace(item, cutoff=float("nan")), policy)),
    ("inf-cutoff", lambda item, policy: (replace(item, cutoff=float("inf")), policy)),
    ("bool-latest-attempt", lambda item, policy: (replace(item, latest_attempt=True), policy)),
    ("zero-latest-attempt", lambda item, policy: (replace(item, latest_attempt=0), policy)),
    ("zero-threshold", lambda item, policy: (item, replace(policy, threshold=0.0))),
    ("negative-threshold", lambda item, policy: (item, replace(policy, threshold=-1.0))),
    ("zero-stale-after", lambda item, policy: (item, replace(policy, stale_after=0.0))),
    ("heartbeat-attempt-mismatch", lambda item, policy: (replace(item, heartbeat=monitored(OTHER_ATTEMPT, at_offset=THRESHOLD)), policy)),
    ("record-attempt-mismatch", lambda item, policy: (replace(item, record=ObservationRecord(OTHER_ATTEMPT)), policy)),
    ("stamp-after-cutoff", lambda item, policy: (replace(item, progress=replace(item.progress, heartbeat_at=item.cutoff + 1)), policy)),
    ("last-read-after-cutoff", lambda item, policy: (replace(item, heartbeat=monitored(at_offset=THRESHOLD + 1)), policy)),
]


@pytest.mark.parametrize(
    "mutate",
    [case[1] for case in INVALID_INPUTS],
    ids=[case[0] for case in INVALID_INPUTS],
)
def test_ac2_invalid_input_abstains(mutate):
    base = snapshot(stalled(THRESHOLD), THRESHOLD)
    assert evaluate(base, POLICY).decision == "candidate"
    item, policy = mutate(base, POLICY)
    assert outcome(evaluate(item, policy)) == ("abstain", "invalid-input", None)


def test_ac2_current_heartbeat_or_upload_suppresses():
    recent_hb = THRESHOLD - 30
    hb_events = stalled(THRESHOLD) + [at(recent_hb, "heartbeat")]
    hb_reads = heartbeat_polls(THRESHOLD) + [(T0 + recent_hb, "valid")]
    live = decide(hb_events, THRESHOLD, heartbeat_reads=hb_reads)
    assert outcome(live) == ("wait", "liveness-current", None)
    assert (live.checkout_at, live.observed) == (T0 + CHECKOUT, 900.0)

    base = snapshot(stalled(THRESHOLD), THRESHOLD)
    checkout_upload_progress = observe_heartbeat(
        base.progress,
        KEY.attempt,
        Heartbeat(started=(), attempts=(UploadAttempt(int(T0 + recent_hb), "checkout", "ok"),)),
    )
    assert outcome(evaluate(replace(base, progress=checkout_upload_progress), POLICY)) == ("wait", "liveness-current", None)

    result_upload_progress = observe_heartbeat(
        base.progress,
        KEY.attempt,
        Heartbeat(started=(), attempts=(UploadAttempt(int(T0 + recent_hb), "result", "ok"),)),
    )
    assert outcome(evaluate(replace(base, progress=result_upload_progress), POLICY)) == ("defeated", "in-flight-result", None)

    hb_at = CHECKOUT + 500
    events = stalled(hb_at + 900) + [at(hb_at, "heartbeat")]
    reads = [(T0 + t, "valid" if t == hb_at else "absent") for t in range(0, hb_at + 901, 20)]
    assert outcome(decide(events, hb_at + int(POLICY.stale_after), heartbeat_reads=reads)) == ("wait", "liveness-current", None)
    assert outcome(decide(events, hb_at + int(POLICY.stale_after) + 1, heartbeat_reads=reads)) == ("wait", "below-threshold", None)
    assert outcome(decide(events, hb_at + 899, heartbeat_reads=reads)) == ("wait", "below-threshold", None)
    resumed = decide(events, hb_at + 900, heartbeat_reads=reads)
    assert outcome(resumed) == ("candidate", "threshold-met", float(hb_at + 900))
    assert resumed.observed == float(hb_at + 900 - CHECKOUT)

    at_checkout_hb = stalled(CHECKOUT + 30) + [at(CHECKOUT, "heartbeat")]
    assert outcome(decide(at_checkout_hb, CHECKOUT + 30)) == ("wait", "below-threshold", None)


def _control_lanes():
    rapid_end = CHECKOUT + 1200
    rapid = (
        "rapid",
        stalled(rapid_end) + [at(CHECKOUT + 60, M.BOOT_STARTED)],
        heartbeat_polls(rapid_end),
        rapid_end,
    )

    slow_end = CHECKOUT + 3000
    slow = (
        "slow-healthy",
        stalled(slow_end) + [at(t, "heartbeat") for t in range(CHECKOUT + 20, slow_end + 1, 20)],
        [(T0 + t, "valid" if t > CHECKOUT else "absent") for t in range(0, slow_end + 1, 20)],
        slow_end,
    )

    stalled_end = CHECKOUT + 1200
    stalled_lane = (
        "stalled",
        stalled(stalled_end),
        heartbeat_polls(stalled_end),
        stalled_end,
    )

    partial_end = CHECKOUT + 1200
    outage_start, outage_end = 300, 500
    partial_events = [
        at(0, M.RUNNER_ACCEPTED),
        at(10, M.CHECKOUT_STARTED),
        at(CHECKOUT, M.CHECKOUT_DONE),
        *(at(t, "poll-missed" if outage_start <= t < outage_end else HEALTHY) for t in range(0, partial_end + 1, 20)),
    ]
    partial_reads = [
        (T0 + t, "read-failed" if outage_start <= t < outage_end else "absent")
        for t in range(0, partial_end + 1, 20)
    ]
    partial = ("partially-observed", partial_events, partial_reads, partial_end)

    return rapid, slow, stalled_lane, partial


def _sweep(events, reads, end_offset):
    return [
        (offset, decide(events, offset, heartbeat_reads=reads))
        for offset in range(CHECKOUT, end_offset + 1)
    ]


@pytest.fixture(scope="module")
def control_sweeps():
    return {name: _sweep(events, reads, end_offset) for name, events, reads, end_offset in _control_lanes()}


def test_ac4_control_lanes(control_sweeps):
    rapid_sweep = control_sweeps["rapid"]
    assert all(d.decision != "candidate" for _, d in rapid_sweep)
    assert all((d.decision, d.reason) == ("defeated", "progressed") for offset, d in rapid_sweep if offset >= CHECKOUT + 60)

    slow_sweep = control_sweeps["slow-healthy"]
    assert all(d.decision != "candidate" for _, d in slow_sweep)
    assert all((d.decision, d.reason) == ("wait", "liveness-current") for offset, d in slow_sweep if offset >= CHECKOUT + 20)

    stalled_sweep = control_sweeps["stalled"]
    stalled_candidates = [(offset, d) for offset, d in stalled_sweep if d.decision == "candidate"]
    first_offset, first_decision = stalled_candidates[0]
    assert first_offset == CHECKOUT + 900
    assert first_decision.signal_at == T0 + first_offset
    assert all(d.decision != "candidate" for offset, d in stalled_sweep if offset < CHECKOUT + 900)

    partial_sweep = control_sweeps["partially-observed"]
    partial_candidates = [(offset, d) for offset, d in partial_sweep if d.decision == "candidate"]
    partial_first, partial_decision = partial_candidates[0]
    assert partial_first == CHECKOUT + 1100
    assert partial_decision.signal_at == T0 + partial_first
    assert all(d.decision != "candidate" for offset, d in partial_sweep if offset < CHECKOUT + 1100)
    assert all(d.decision == "abstain" for offset, d in partial_sweep if 300 <= offset < 500)


def test_ac4_reasons_are_bounded(control_sweeps):
    valid_decisions = set(get_args(Decision))
    valid_reasons = set(get_args(Reason))
    for sweep in control_sweeps.values():
        for _, decision in sweep:
            assert decision.decision in valid_decisions
            assert decision.reason in valid_reasons
            text = repr(decision)
            assert "lane-1" not in text
            assert "run-1" not in text


def test_ac4_pure_and_deterministic(monkeypatch):
    def forbid(*_args, **_kwargs):
        raise AssertionError("evaluator must perform no I/O or wall-clock calls")

    monkeypatch.setattr(builtins, "open", forbid)
    monkeypatch.setattr(socket, "socket", forbid)
    monkeypatch.setattr(time, "time", forbid)

    for _, events, reads, end_offset in _control_lanes():
        for offset in (CHECKOUT, CHECKOUT + 60, 400, CHECKOUT + 900, CHECKOUT + 1100, end_offset):
            first = decide(events, offset, heartbeat_reads=reads)
            second = decide(events, offset, heartbeat_reads=reads)
            assert first == second
