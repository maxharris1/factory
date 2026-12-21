from __future__ import annotations

import builtins
import json
import socket
import time
from dataclasses import replace
from typing import get_args

import pytest

from lib.qa_checkout_stall import Decision, Reason, StallInput, StallPolicy, evaluate, evaluate_replay
from lib.qa_lane_progress import (
    COUNT_CAP,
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
    fold_read,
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


def heartbeat_observation(attempt=KEY.attempt, *, until=0, first_poll=0):
    record = ObservationRecord(attempt)
    for at_time, _ in heartbeat_polls(until, first_poll=first_poll):
        record = fold_read(record, at_time, HEALTHY)
    return record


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
        heartbeat_record=heartbeat_observation(key.attempt, until=offset),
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

    def write(recorder, hb_recorder, item):
        if isinstance(item.fact, Milestone):
            recorder.record(attempt, item.fact, item.seen_at)
        else:
            recorder.fold_observation(attempt, item.seen_at, item.fact)
            recorder.record_heartbeat_read(attempt, item.seen_at, "absent")
            hb_recorder.fold_observation(attempt, item.seen_at, HEALTHY)

    first = ProgressRecorder(tmp_path)
    first_hb = ProgressRecorder(tmp_path / "heartbeat-obs")
    first.record_heartbeat_offer(attempt, "requested")
    ordered = sorted(events, key=_order)
    for item in (e for e in ordered if e.seen_at <= split):
        write(first, first_hb, item)
    resumed = ProgressRecorder(tmp_path)
    resumed_hb = ProgressRecorder(tmp_path / "heartbeat-obs")
    for item in (e for e in ordered if e.seen_at > split):
        write(resumed, resumed_hb, item)

    item = StallInput(
        KEY.project,
        resumed.load(attempt),
        resumed.load_observation(attempt),
        resumed.load_heartbeat(attempt),
        startup="requested",
        latest_attempt=1,
        lane_active=True,
        cutoff=T0 + offset,
        heartbeat_record=resumed_hb.load_observation(attempt),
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


def _with_upload(item, target, result="ok", *, at_time=None):
    uploads = {target: Upload(item.cutoff if at_time is None else at_time, result)}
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
    at_checkout = _with_upload(snapshot(stalled(THRESHOLD), THRESHOLD), "checkout", at_time=T0 + CHECKOUT)
    assert evaluate(at_checkout, POLICY).decision == "candidate"
    current = _with_upload(snapshot(stalled(THRESHOLD), THRESHOLD), "checkout")
    assert outcome(evaluate(current, POLICY)) == ("wait", "liveness-current", None)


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
    (
        "heartbeat-snapshot-no-history",
        lambda item: replace(item, heartbeat_record=None),
        "liveness-unmonitored",
    ),
    (
        "heartbeat-snapshot-unrecorded-failure",
        lambda item: replace(
            item,
            heartbeat=fold_heartbeat_read(
                fold_heartbeat_read(HeartbeatRecord(KEY.attempt, offer="requested"), T0 + 300, "read-failed"),
                T0 + THRESHOLD,
                "absent",
            ),
        ),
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


def test_ac2_heartbeat_stale_edge_and_omitted_offer_replay():
    base = snapshot(stalled(THRESHOLD), THRESHOLD)
    stale_edge_offset = THRESHOLD - int(POLICY.stale_after)
    at_stale_edge = replace(
        base,
        heartbeat=monitored(at_offset=stale_edge_offset, outcome="absent"),
        heartbeat_record=heartbeat_observation(until=stale_edge_offset),
    )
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

    for hb_failure in ("read-failed", "rejected"):
        hb_reads = [
            (T0 + t, hb_failure if outage_start <= t < outage_end else "absent")
            for t in range(0, THRESHOLD + gap_len + 1, 20)
        ]
        assert outcome(decide(stalled(400), 400, heartbeat_reads=hb_reads)) == (
            "abstain",
            "liveness-unmonitored",
            None,
        )
        hb_at_threshold = decide(stalled(THRESHOLD), THRESHOLD, heartbeat_reads=hb_reads)
        assert outcome(hb_at_threshold) == ("wait", "below-threshold", None)
        assert hb_at_threshold.observed == float(900 - gap_len)
        assert outcome(decide(stalled(THRESHOLD + gap_len - 1), THRESHOLD + gap_len - 1, heartbeat_reads=hb_reads)) == (
            "wait",
            "below-threshold",
            None,
        )
        hb_fires = decide(stalled(THRESHOLD + gap_len), THRESHOLD + gap_len, heartbeat_reads=hb_reads)
        assert outcome(hb_fires) == ("candidate", "threshold-met", float(THRESHOLD + gap_len))
        assert hb_fires.observed == 900.0

    partial_hb_reads = _control_lanes()[-1][2]
    f1_at_threshold = decide(stalled(THRESHOLD), THRESHOLD, heartbeat_reads=partial_hb_reads)
    assert outcome(f1_at_threshold) == ("wait", "below-threshold", None)
    assert f1_at_threshold.observed == 700.0

    hb_silent_reads = [
        (T0 + t, "absent")
        for t in (*range(0, silent_start + 1, 20), *range(silent_end, THRESHOLD + silent_gap + 1, 20))
    ]
    assert outcome(decide(stalled(340), 340, heartbeat_reads=hb_silent_reads)) == (
        "abstain",
        "liveness-unmonitored",
        None,
    )
    hb_silent_at_threshold = decide(stalled(THRESHOLD), THRESHOLD, heartbeat_reads=hb_silent_reads)
    assert outcome(hb_silent_at_threshold) == ("wait", "below-threshold", None)
    assert hb_silent_at_threshold.observed == float(900 - silent_gap)
    hb_silent_fires = decide(stalled(THRESHOLD + silent_gap), THRESHOLD + silent_gap, heartbeat_reads=hb_silent_reads)
    assert outcome(hb_silent_fires) == ("candidate", "threshold-met", float(THRESHOLD + silent_gap))
    assert hb_silent_fires.observed == 900.0

    hb_late_reads = heartbeat_polls(THRESHOLD + 200, first_poll=CHECKOUT + 200)
    hb_late_at_threshold = decide(stalled(THRESHOLD), THRESHOLD, heartbeat_reads=hb_late_reads)
    assert outcome(hb_late_at_threshold) == ("wait", "below-threshold", None)
    assert hb_late_at_threshold.observed == 700.0
    hb_late_fires = decide(stalled(THRESHOLD + 200), THRESHOLD + 200, heartbeat_reads=hb_late_reads)
    assert outcome(hb_late_fires) == ("candidate", "threshold-met", float(THRESHOLD + 200))
    assert hb_late_fires.observed == 900.0

    overlap_events = [
        at(0, M.RUNNER_ACCEPTED),
        at(10, M.CHECKOUT_STARTED),
        at(CHECKOUT, M.CHECKOUT_DONE),
        *(at(t, "poll-missed" if 200 <= t < 400 else HEALTHY) for t in range(0, THRESHOLD + 301, 20)),
    ]
    overlap_reads = [
        (T0 + t, "read-failed" if 300 <= t < 500 else "absent")
        for t in range(0, THRESHOLD + 301, 20)
    ]
    overlap_at_threshold = decide(overlap_events, THRESHOLD, heartbeat_reads=overlap_reads)
    assert outcome(overlap_at_threshold) == ("wait", "below-threshold", None)
    assert overlap_at_threshold.observed == 600.0
    assert outcome(decide(overlap_events, THRESHOLD + 299, heartbeat_reads=overlap_reads)) == (
        "wait",
        "below-threshold",
        None,
    )
    overlap_fires = decide(overlap_events, THRESHOLD + 300, heartbeat_reads=overlap_reads)
    assert outcome(overlap_fires) == ("candidate", "threshold-met", float(THRESHOLD + 300))
    assert overlap_fires.observed == 900.0

    disjoint_events = [
        at(0, M.RUNNER_ACCEPTED),
        at(10, M.CHECKOUT_STARTED),
        at(CHECKOUT, M.CHECKOUT_DONE),
        *(at(t, "poll-missed" if 200 <= t < 300 else HEALTHY) for t in range(0, THRESHOLD + 201, 20)),
    ]
    disjoint_reads = [
        (T0 + t, "read-failed" if 400 <= t < 500 else "absent")
        for t in range(0, THRESHOLD + 201, 20)
    ]
    disjoint_at_threshold = decide(disjoint_events, THRESHOLD, heartbeat_reads=disjoint_reads)
    assert outcome(disjoint_at_threshold) == ("wait", "below-threshold", None)
    assert disjoint_at_threshold.observed == 700.0
    disjoint_fires = decide(disjoint_events, THRESHOLD + 200, heartbeat_reads=disjoint_reads)
    assert outcome(disjoint_fires) == ("candidate", "threshold-met", float(THRESHOLD + 200))
    assert disjoint_fires.observed == 900.0


def test_ac2_reconstructed_heartbeat_history_reconciles_failure_counts(tmp_path):
    attempt = KEY.attempt
    split = T0 + CHECKOUT + 400

    def reconstruct(name, offset, fail_offsets, *, omit_history_offsets=()):
        events = stalled(offset)
        fail_times = {T0 + t for t in fail_offsets}
        omit_times = {T0 + t for t in omit_history_offsets}
        root = tmp_path / name

        def write(recorder, hb_recorder, item):
            if isinstance(item.fact, Milestone):
                recorder.record(attempt, item.fact, item.seen_at)
            else:
                recorder.fold_observation(attempt, item.seen_at, item.fact)
                failed = item.seen_at in fail_times
                recorder.record_heartbeat_read(attempt, item.seen_at, "read-failed" if failed else "absent")
                if item.seen_at in omit_times:
                    return
                hb_recorder.fold_observation(attempt, item.seen_at, "poll-missed" if failed else HEALTHY)

        first = ProgressRecorder(root)
        first_hb = ProgressRecorder(root / "heartbeat-obs")
        first.record_heartbeat_offer(attempt, "requested")
        ordered = sorted(events, key=_order)
        for item in (e for e in ordered if e.seen_at <= split):
            write(first, first_hb, item)
        resumed = ProgressRecorder(root)
        resumed_hb = ProgressRecorder(root / "heartbeat-obs")
        for item in (e for e in ordered if e.seen_at > split):
            write(resumed, resumed_hb, item)
        return StallInput(
            KEY.project,
            resumed.load(attempt),
            resumed.load_observation(attempt),
            resumed.load_heartbeat(attempt),
            startup="requested",
            latest_attempt=1,
            lane_active=True,
            cutoff=T0 + offset,
            heartbeat_record=resumed_hb.load_observation(attempt),
        )

    complete = evaluate(reconstruct("complete-900", THRESHOLD, (20, 940)), POLICY)
    assert outcome(complete) == ("wait", "below-threshold", None)
    assert complete.observed == 880.0

    complete_after_gap = evaluate(reconstruct("complete-920", THRESHOLD + 20, (20, 940)), POLICY)
    assert outcome(complete_after_gap) == ("candidate", "threshold-met", float(THRESHOLD + 20))
    assert complete_after_gap.observed == 900.0

    incomplete = evaluate(
        reconstruct("incomplete-900", THRESHOLD, (20, 940), omit_history_offsets=(940,)),
        POLICY,
    )
    assert outcome(incomplete) == ("abstain", "liveness-unmonitored", None)

    pre_checkout_pair = evaluate(reconstruct("pre-checkout-pair", THRESHOLD, (20, 40)), POLICY)
    assert outcome(pre_checkout_pair) == ("candidate", "threshold-met", float(THRESHOLD))
    assert pre_checkout_pair.observed == 900.0

    base = snapshot(stalled(THRESHOLD), THRESHOLD)
    hb_dropped = HeartbeatRecord(attempt, offer="requested")
    obs_dropped = ObservationRecord(attempt)
    for idx in range(9):
        fail_at = T0 + idx * 4
        ok_at = T0 + idx * 4 + 2
        hb_dropped = fold_heartbeat_read(fold_heartbeat_read(hb_dropped, fail_at, "read-failed"), ok_at, "absent")
        obs_dropped = fold_read(fold_read(obs_dropped, fail_at, "poll-missed"), ok_at, HEALTHY)
    for t in range(40, THRESHOLD + 1, 20):
        hb_dropped = fold_heartbeat_read(hb_dropped, T0 + t, "absent")
        obs_dropped = fold_read(obs_dropped, T0 + t, HEALTHY)
    assert obs_dropped.gaps_dropped == 1
    assert outcome(evaluate(replace(base, heartbeat=hb_dropped, heartbeat_record=obs_dropped), POLICY)) == (
        "candidate",
        "threshold-met",
        float(THRESHOLD),
    )

    hb_dropped_missing = fold_heartbeat_read(
        fold_heartbeat_read(hb_dropped, T0 + THRESHOLD - 10, "read-failed"),
        T0 + THRESHOLD,
        "absent",
    )
    assert outcome(evaluate(replace(base, heartbeat=hb_dropped_missing, heartbeat_record=obs_dropped), POLICY)) == (
        "abstain",
        "liveness-unmonitored",
        None,
    )

    hb_one_fail = fold_heartbeat_read(
        fold_heartbeat_read(HeartbeatRecord(attempt, offer="requested"), T0 + 20, "read-failed"),
        T0 + THRESHOLD,
        "absent",
    )
    obs_two_misses = fold_read(
        fold_read(fold_read(ObservationRecord(attempt), T0, HEALTHY), T0 + 20, "poll-missed"),
        T0 + 40,
        "poll-missed",
    )
    for t in range(60, THRESHOLD + 1, 20):
        obs_two_misses = fold_read(obs_two_misses, T0 + t, HEALTHY)
    assert outcome(evaluate(replace(base, heartbeat=hb_one_fail, heartbeat_record=obs_two_misses), POLICY)) == (
        "abstain",
        "liveness-unmonitored",
        None,
    )

    hb_capped = HeartbeatRecord(
        attempt,
        offer="requested",
        counts={"read-failed": COUNT_CAP, "absent": 1},
        last_read=hb_one_fail.last_read,
        first_miss_at=T0 + 20,
    )
    assert outcome(evaluate(replace(base, heartbeat=hb_capped, heartbeat_record=obs_two_misses), POLICY)) == (
        "abstain",
        "liveness-unmonitored",
        None,
    )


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
    ("heartbeat-record-attempt-mismatch", lambda item, policy: (replace(item, heartbeat_record=ObservationRecord(OTHER_ATTEMPT)), policy)),
    ("record-attempt-mismatch", lambda item, policy: (replace(item, record=ObservationRecord(OTHER_ATTEMPT)), policy)),
    ("stamp-after-cutoff", lambda item, policy: (replace(item, progress=replace(item.progress, heartbeat_at=item.cutoff + 1)), policy)),
    ("last-read-after-cutoff", lambda item, policy: (replace(item, heartbeat=monitored(at_offset=THRESHOLD + 1)), policy)),
    ("heartbeat-record-after-cutoff", lambda item, policy: (replace(item, heartbeat_record=heartbeat_observation(until=THRESHOLD + 20)), policy)),
    (
        "nan-observed-first",
        lambda item, policy: (
            replace(item, progress=replace(item.progress, observed={**item.progress.observed, M.RUNNER_ACCEPTED: float("nan")})),
            policy,
        ),
    ),
    (
        "nan-observed-middle",
        lambda item, policy: (
            replace(item, progress=replace(item.progress, observed={**item.progress.observed, M.CHECKOUT_STARTED: float("nan")})),
            policy,
        ),
    ),
    (
        "neg-inf-observed",
        lambda item, policy: (
            replace(item, progress=replace(item.progress, observed={**item.progress.observed, M.RUNNER_ACCEPTED: float("-inf")})),
            policy,
        ),
    ),
    (
        "inf-observed",
        lambda item, policy: (
            replace(item, progress=replace(item.progress, observed={**item.progress.observed, M.RUNNER_ACCEPTED: float("inf")})),
            policy,
        ),
    ),
    (
        "bool-observed",
        lambda item, policy: (
            replace(item, progress=replace(item.progress, observed={**item.progress.observed, M.RUNNER_ACCEPTED: True})),
            policy,
        ),
    ),
    (
        "non-numeric-observed",
        lambda item, policy: (
            replace(item, progress=replace(item.progress, observed={**item.progress.observed, M.RUNNER_ACCEPTED: "bad"})),
            policy,
        ),
    ),
    (
        "non-milestone-observed-key",
        lambda item, policy: (
            replace(item, progress=replace(item.progress, observed={**item.progress.observed, "bad": T0})),
            policy,
        ),
    ),
    (
        "non-milestone-reached",
        lambda item, policy: (replace(item, progress=replace(item.progress, reached="CHECKOUT_DONE")), policy),
    ),
    (
        "non-bool-activity-observable",
        lambda item, policy: (replace(item, progress=replace(item.progress, activity_observable="yes")), policy),
    ),
    (
        "non-str-attempt-runner",
        lambda item, policy: (
            replace(
                item,
                progress=replace(item.progress, attempt=Attempt("lane-1", "run-1", 1, None)),
                record=replace(item.record, attempt=Attempt("lane-1", "run-1", 1, None)),
                heartbeat=replace(item.heartbeat, attempt=Attempt("lane-1", "run-1", 1, None)),
                heartbeat_record=replace(item.heartbeat_record, attempt=Attempt("lane-1", "run-1", 1, None)),
            ),
            policy,
        ),
    ),
]


@pytest.mark.parametrize(
    "mutate",
    [case[1] for case in INVALID_INPUTS],
    ids=[case[0] for case in INVALID_INPUTS],
)
def test_ac2_invalid_input_abstains(mutate):
    base = snapshot(stalled(THRESHOLD), THRESHOLD)
    assert evaluate(base, POLICY).decision == "candidate"
    int_observed = replace(base, progress=replace(base.progress, observed={m: int(at) for m, at in base.progress.observed.items()}))
    assert evaluate(int_observed, POLICY).decision == "candidate"
    item, policy = mutate(base, POLICY)
    assert outcome(evaluate(item, policy)) == ("abstain", "invalid-input", None)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"heartbeat_reads": [(T0, "bogus")]},
        {"heartbeat_offer": "bogus"},
        {"heartbeat_reads": [(T0 + THRESHOLD + 20, "bogus")]},
        {"heartbeat_reads": [(float("nan"), "absent")]},
        {"heartbeat_reads": [("bad", "absent")]},
        {"heartbeat_reads": ["bad"]},
        {"heartbeat_reads": [(T0,)]},
        {"heartbeat_reads": "bogus"},
        {"startup": "bogus"},
        {"latest_attempt": True},
        {"lane_active": "yes"},
        {"activity_observable": "yes"},
    ],
    ids=[
        "bogus-heartbeat-read",
        "bogus-heartbeat-offer",
        "bogus-heartbeat-read-after-cutoff",
        "nan-heartbeat-read",
        "non-numeric-heartbeat-read",
        "malformed-heartbeat-entry-str",
        "malformed-heartbeat-entry-short",
        "non-sequence-heartbeat-reads",
        "bogus-startup",
        "bool-latest-attempt",
        "non-bool-lane-active",
        "non-bool-activity-observable",
    ],
)
def test_ac2_invalid_replay_input_abstains(kwargs):
    events = stalled(THRESHOLD)
    assert decide(events, THRESHOLD).decision == "candidate"
    assert outcome(decide(events, THRESHOLD, **kwargs)) == ("abstain", "invalid-input", None)


def test_ac2_invalid_replay_observation_abstains():
    events = stalled(THRESHOLD)
    assert outcome(decide(events + [at(10, "bogus")], THRESHOLD)) == ("abstain", "invalid-input", None)
    assert outcome(decide(events + [at(10, M.CHECKOUT_STARTED, produced=float("nan"))], THRESHOLD)) == (
        "abstain",
        "invalid-input",
        None,
    )
    assert outcome(decide(events + [at(10, ReadTally(listed=True, fetch_failed=-1))], THRESHOLD)) == (
        "abstain",
        "invalid-input",
        None,
    )


def test_ac2_current_heartbeat_or_upload_suppresses(tmp_path):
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

    valid_snap = snapshot(stalled(THRESHOLD), THRESHOLD, heartbeat=monitored(at_offset=THRESHOLD, outcome="valid"))
    upload_only = replace(valid_snap.progress, uploads={"checkout": Upload(valid_snap.cutoff - 5, "ok")})
    assert outcome(evaluate(replace(valid_snap, progress=upload_only), POLICY)) == ("wait", "liveness-current", None)

    for bad_heartbeat_at in (None, "malformed"):
        rec = ProgressRecorder(tmp_path / f"hb-{bad_heartbeat_at}")
        rec.save(upload_only)
        path = rec.path_for(KEY.attempt)
        raw = json.loads(path.read_text(encoding="utf-8"))
        if bad_heartbeat_at is None:
            raw.pop("heartbeat_at", None)
        else:
            raw["heartbeat_at"] = bad_heartbeat_at
        path.write_text(json.dumps(raw), encoding="utf-8")
        loaded = rec.load(KEY.attempt)
        assert loaded.heartbeat_at is None
        assert "checkout" in loaded.uploads
        assert outcome(evaluate(replace(valid_snap, progress=loaded), POLICY)) == ("wait", "liveness-current", None)

    older_upload = replace(valid_snap.progress, uploads={"checkout": Upload(T0 + CHECKOUT + 500, "ok")})
    assert outcome(evaluate(replace(valid_snap, progress=older_upload), POLICY)) == ("wait", "below-threshold", None)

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


def _gap_window_events(until, *, hb_at=500, gap=None, silent=None):
    events = [
        at(0, M.RUNNER_ACCEPTED),
        at(10, M.CHECKOUT_STARTED),
        at(CHECKOUT, M.CHECKOUT_DONE),
    ]
    for t in range(0, until + 1, 20):
        if silent is not None and silent[0] < t < silent[1]:
            continue
        fact = "poll-missed" if gap is not None and gap[0] <= t < gap[1] else HEALTHY
        events.append(at(t, fact))
    if hb_at is not None:
        events.append(at(hb_at, "heartbeat"))
    return events


def _gap_window_reads(until, *, hb_at=500, gap=None):
    reads = []
    for t in range(0, until + 1, 20):
        if gap is not None and gap[0] <= t < gap[1]:
            outcome_name = "read-failed"
        elif hb_at is not None and t == hb_at:
            outcome_name = "valid"
        else:
            outcome_name = "absent"
        reads.append((T0 + t, outcome_name))
    return reads


def test_ac1_earlier_recovered_gap_does_not_delay_post_heartbeat_window(tmp_path):
    attempt = KEY.attempt
    earlier_gap_events = _gap_window_events(1600, hb_at=500, gap=(100, 300))
    healthy_reads = _gap_window_reads(1600, hb_at=500)
    no_gap_events = _gap_window_events(1600, hb_at=500)

    def reconstruct(name, offset):
        root = tmp_path / name
        split = T0 + 400
        reads_by_time = {at_time: read_outcome for at_time, read_outcome in healthy_reads if at_time <= T0 + offset}

        def write(recorder, hb_recorder, item):
            if isinstance(item.fact, Milestone):
                recorder.record(attempt, item.fact, item.seen_at)
            elif item.fact == "heartbeat":
                recorder.save(replace(recorder.load(attempt), heartbeat_at=item.seen_at))
            else:
                recorder.fold_observation(attempt, item.seen_at, item.fact)
                read_outcome = reads_by_time[item.seen_at]
                recorder.record_heartbeat_read(attempt, item.seen_at, read_outcome)
                hb_recorder.fold_observation(
                    attempt, item.seen_at, HEALTHY if read_outcome in ("valid", "absent") else "poll-missed",
                )

        first = ProgressRecorder(root)
        first_hb = ProgressRecorder(root / "heartbeat-obs")
        first.record_heartbeat_offer(attempt, "requested")
        ordered = sorted((e for e in earlier_gap_events if e.seen_at <= T0 + offset), key=_order)
        for item in (e for e in ordered if e.seen_at <= split):
            write(first, first_hb, item)
        resumed = ProgressRecorder(root)
        resumed_hb = ProgressRecorder(root / "heartbeat-obs")
        for item in (e for e in ordered if e.seen_at > split):
            write(resumed, resumed_hb, item)
        return StallInput(
            KEY.project,
            resumed.load(attempt),
            resumed.load_observation(attempt),
            resumed.load_heartbeat(attempt),
            startup="requested",
            latest_attempt=1,
            lane_active=True,
            cutoff=T0 + offset,
            heartbeat_record=resumed_hb.load_observation(attempt),
        )

    at_1399 = decide(earlier_gap_events, 1399, heartbeat_reads=healthy_reads)
    control_1399 = decide(no_gap_events, 1399, heartbeat_reads=healthy_reads)
    rebuilt_1399 = evaluate(reconstruct("at-1399", 1399), POLICY)
    assert outcome(at_1399) == ("wait", "below-threshold", None)
    assert outcome(control_1399) == ("wait", "below-threshold", None)
    assert rebuilt_1399 == at_1399
    assert (at_1399.observed, control_1399.observed) == (1139.0, 1339.0)

    at_1400 = decide(earlier_gap_events, 1400, heartbeat_reads=healthy_reads)
    control_1400 = decide(no_gap_events, 1400, heartbeat_reads=healthy_reads)
    rebuilt_1400 = evaluate(reconstruct("at-1400", 1400), POLICY)
    assert outcome(at_1400) == ("candidate", "threshold-met", 1400.0)
    assert outcome(control_1400) == ("candidate", "threshold-met", 1400.0)
    assert rebuilt_1400 == at_1400
    assert (at_1400.observed, control_1400.observed) == (1140.0, 1340.0)

    hb_earlier_reads = _gap_window_reads(1400, hb_at=500, gap=(100, 300))
    assert outcome(decide(no_gap_events, 1399, heartbeat_reads=hb_earlier_reads)) == ("wait", "below-threshold", None)
    hb_earlier_1400 = decide(no_gap_events, 1400, heartbeat_reads=hb_earlier_reads)
    assert outcome(hb_earlier_1400) == ("candidate", "threshold-met", 1400.0)
    assert hb_earlier_1400.observed == 1140.0

    silent_earlier_events = _gap_window_events(1400, hb_at=500, silent=(100, 300))
    assert outcome(decide(silent_earlier_events, 1399, heartbeat_reads=healthy_reads)) == (
        "wait", "below-threshold", None,
    )
    silent_earlier_1400 = decide(silent_earlier_events, 1400, heartbeat_reads=healthy_reads)
    assert outcome(silent_earlier_1400) == ("candidate", "threshold-met", 1400.0)
    assert silent_earlier_1400.observed == 1140.0


def test_ac2_silence_window_gap_intersections_and_total_observed():
    post_events = _gap_window_events(1600, hb_at=500, gap=(700, 900))
    reads_1600 = _gap_window_reads(1600, hb_at=500)
    post_1400 = decide(post_events, 1400, heartbeat_reads=reads_1600)
    assert outcome(post_1400) == ("wait", "below-threshold", None)
    assert post_1400.observed == 1140.0
    assert outcome(decide(post_events, 1599, heartbeat_reads=reads_1600)) == ("wait", "below-threshold", None)
    post_1600 = decide(post_events, 1600, heartbeat_reads=reads_1600)
    assert outcome(post_1600) == ("candidate", "threshold-met", 1600.0)
    assert post_1600.observed == 1340.0

    straddle_events = _gap_window_events(1500, hb_at=500, gap=(400, 600))
    reads_1500 = _gap_window_reads(1500, hb_at=500)
    straddle_1499 = decide(straddle_events, 1499, heartbeat_reads=reads_1500)
    assert outcome(straddle_1499) == ("wait", "below-threshold", None)
    assert straddle_1499.observed == 1239.0
    straddle_1500 = decide(straddle_events, 1500, heartbeat_reads=reads_1500)
    assert outcome(straddle_1500) == ("candidate", "threshold-met", 1500.0)
    assert straddle_1500.observed == 1240.0

    silent_straddle = _gap_window_events(1500, hb_at=500, silent=(400, 600))
    assert outcome(decide(silent_straddle, 1499, heartbeat_reads=reads_1500)) == ("wait", "below-threshold", None)
    silent_straddle_1500 = decide(silent_straddle, 1500, heartbeat_reads=reads_1500)
    assert outcome(silent_straddle_1500) == ("candidate", "threshold-met", 1500.0)
    assert silent_straddle_1500.observed == 1240.0

    def hb_straddle_snapshot(offset):
        hb_rec = HeartbeatRecord(KEY.attempt, offer="requested")
        hb_obs = ObservationRecord(KEY.attempt)
        for at_time, read_outcome in _gap_window_reads(offset, hb_at=None, gap=(400, 600)):
            hb_rec = fold_heartbeat_read(hb_rec, at_time, read_outcome)
            hb_obs = fold_read(
                hb_obs, at_time, HEALTHY if read_outcome in ("valid", "absent") else "poll-missed",
            )
        return _with_upload(
            snapshot(stalled(offset), offset, heartbeat=hb_rec, heartbeat_record=hb_obs),
            "checkout",
            at_time=T0 + 500,
        )

    upload_1499 = evaluate(hb_straddle_snapshot(1499), POLICY)
    assert outcome(upload_1499) == ("wait", "below-threshold", None)
    assert upload_1499.observed == 1239.0
    upload_1500 = evaluate(hb_straddle_snapshot(1500), POLICY)
    assert outcome(upload_1500) == ("candidate", "threshold-met", 1500.0)
    assert upload_1500.observed == 1240.0

    overlap_events = _gap_window_events(1700, hb_at=500, gap=(400, 700))
    overlap_reads = _gap_window_reads(1700, hb_at=500, gap=(600, 800))
    overlap_1699 = decide(overlap_events, 1699, heartbeat_reads=overlap_reads)
    assert outcome(overlap_1699) == ("wait", "below-threshold", None)
    assert overlap_1699.observed == 1239.0
    overlap_1700 = decide(overlap_events, 1700, heartbeat_reads=overlap_reads)
    assert outcome(overlap_1700) == ("candidate", "threshold-met", 1700.0)
    assert overlap_1700.observed == 1240.0

    combined_events = _gap_window_events(1500, hb_at=500, gap=(100, 300))
    combined_reads = _gap_window_reads(1500, hb_at=500, gap=(700, 800))
    combined_1499 = decide(combined_events, 1499, heartbeat_reads=combined_reads)
    assert outcome(combined_1499) == ("wait", "below-threshold", None)
    assert combined_1499.observed == 1139.0
    combined_1500 = decide(combined_events, 1500, heartbeat_reads=combined_reads)
    assert outcome(combined_1500) == ("candidate", "threshold-met", 1500.0)
    assert combined_1500.observed == 1140.0


def test_ac3_guards_hold_with_earlier_recovered_gap():
    events = _gap_window_events(1400, hb_at=500, gap=(100, 300))
    reads = _gap_window_reads(1400, hb_at=500)
    assert outcome(decide(events, 1400, heartbeat_reads=reads)) == ("candidate", "threshold-met", 1400.0)

    assert outcome(decide(events + [at(1400, "observer-unavailable")], 1400, heartbeat_reads=reads)) == (
        "abstain", "clock-uncertain", None,
    )
    assert outcome(decide(events, 1400, heartbeat_reads=reads, startup="unknown")) == (
        "abstain", "boot-coverage-unknown", None,
    )
    assert outcome(decide(events, 1400, heartbeat_reads=reads, heartbeat_offer="unknown")) == (
        "abstain", "liveness-unmonitored", None,
    )

    stale_events = [e for e in events if e.seen_at <= T0 + 1260]
    assert outcome(decide(stale_events, 1400, heartbeat_reads=reads)) == ("abstain", "clock-uncertain", None)
    stale_reads = [r for r in reads if r[0] <= T0 + 1260]
    assert outcome(decide(events, 1400, heartbeat_reads=stale_reads)) == ("abstain", "liveness-unmonitored", None)
    open_gap_events = [e for e in events if e.seen_at <= T0 + 1360] + [at(1380, "poll-missed"), at(1400, "poll-missed")]
    assert outcome(decide(open_gap_events, 1400, heartbeat_reads=reads)) == ("abstain", "observer-gap", None)

    assert outcome(decide(events + [at(1400, M.BOOT_STARTED)], 1400, heartbeat_reads=reads)) == (
        "defeated", "progressed", None,
    )
    assert outcome(decide(events + [at(1400, M.CHECKPOINT)], 1400, heartbeat_reads=reads)) == (
        "defeated", "progressed", None,
    )
    assert outcome(decide(events + [at(1400, StopReply("acknowledged", T0 + 1400))], 1400, heartbeat_reads=reads)) == (
        "defeated", "lane-terminal", None,
    )
    assert outcome(decide(events + [at(1400, ProviderState("finished", T0 + 1400))], 1400, heartbeat_reads=reads)) == (
        "defeated", "lane-terminal", None,
    )
    assert outcome(decide(events, 1400, heartbeat_reads=reads, lane_active=False)) == (
        "defeated", "lane-terminal", None,
    )
    assert outcome(decide(events, 1400, heartbeat_reads=reads, latest_attempt=2)) == (
        "defeated", "superseded", None,
    )

    snap = snapshot(events, 1400)
    assert outcome(evaluate(snap, POLICY)) == ("candidate", "threshold-met", 1400.0)
    assert outcome(evaluate(replace(snap, record=replace(snap.record, first_gap_at="unknown:not-recorded")), POLICY)) == (
        "abstain", "clock-uncertain", None,
    )
    assert outcome(evaluate(replace(snap, heartbeat_record=None), POLICY)) == (
        "abstain", "liveness-unmonitored", None,
    )
    assert outcome(evaluate(_with_upload(snap, "result"), POLICY)) == ("defeated", "in-flight-result", None)
    assert outcome(
        evaluate(replace(snap, record=replace(snap.record, final=FinalProbe(T0 + 1400, "no-new-receipt"))), POLICY)
    ) == ("defeated", "lane-terminal", None)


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
