from __future__ import annotations

import itertools
import json
import math
import random
from dataclasses import replace

import pytest

from lib.qa_lane_progress import (
    MAX_GAPS,
    MAX_QUIET,
    Attempt,
    Gap,
    LaneProgress,
    LaunchFailureClass,
    Milestone,
    ObservationRecord,
    ProgressRecorder,
    ProviderState,
    Quiet,
    ReadTally,
    StopReply,
    fold_read,
    observe,
)
from lib.qa_stage_budget import parse_policy
from lib.qa_stage_clock import Observation, StageClock, StageKey, replay, stage_clock
from lib.qa_stage_watch import WatchInput, WatchInputs, classify
from lib.qa_storage import Heartbeat

M = Milestone
T0 = 1_700_000_000.0
KEY = StageKey("project-a", Attempt("lane-1", "run-1", 1, "claude-cloud"))
HEALTHY = ReadTally(listed=True)
RECEIPT = ReadTally(listed=True, receipts=1)
LIST_FAILED = ReadTally(listed=False)
STALE_AFTER = 120.0


def at(offset, fact, *, key=KEY, produced=None):
    return Observation(key, T0 + offset, fact, None if produced is None else T0 + produced)


def polls(start, stop, step=20, read=HEALTHY, key=KEY):
    return [at(t, read, key=key) for t in range(start, stop + 1, step)]


def clock_at(events, offset, key=KEY):
    return replay(events, key, T0 + offset, stale_after=STALE_AFTER)


def summary(clock: StageClock):
    rel = lambda value: None if value is None else value - T0
    return (clock.state, clock.boundary, rel(clock.entered_at), clock.waiting, clock.visibility, clock.ended_by)


STAGE_TABLE = [
    ("acceptance", [(0, M.RUNNER_ACCEPTED)], ("waiting", M.RUNNER_ACCEPTED, 0, 200, "visible", None)),
    ("first activity", [(0, M.RUNNER_ACCEPTED), (10, M.FIRST_ACTIVITY)],
     ("waiting", M.FIRST_ACTIVITY, 10, 190, "visible", None)),
    ("checkout start, activity skipped", [(0, M.RUNNER_ACCEPTED), (20, M.CHECKOUT_STARTED)],
     ("waiting", M.CHECKOUT_STARTED, 20, 180, "visible", None)),
    ("checkout done, start skipped", [(0, M.RUNNER_ACCEPTED), (50, M.CHECKOUT_DONE)],
     ("waiting", M.CHECKOUT_DONE, 50, 150, "visible", None)),
    ("boot", [(0, M.RUNNER_ACCEPTED), (40, M.CHECKOUT_DONE), (60, M.BOOT_STARTED)],
     ("waiting", M.BOOT_STARTED, 60, 140, "visible", None)),
    ("ready", [(0, M.RUNNER_ACCEPTED), (60, M.BOOT_STARTED), (90, M.APP_READY)],
     ("waiting", M.APP_READY, 90, 110, "visible", None)),
    ("doctor, earlier stages skipped", [(0, M.RUNNER_ACCEPTED), (120, M.DOCTOR_PASSED)],
     ("waiting", M.DOCTOR_PASSED, 120, 80, "visible", None)),
    ("first checkpoint", [(0, M.RUNNER_ACCEPTED), (120, M.DOCTOR_PASSED), (150, M.CHECKPOINT)],
     ("waiting", M.CHECKPOINT, 150, 50, "visible", None)),
    ("bundle", [(0, M.RUNNER_ACCEPTED), (150, M.CHECKPOINT), (180, M.BUNDLE)],
     ("handed-over", M.BUNDLE, 180, None, None, None)),
    ("launch refusal", [(0, M.LAUNCH_CALLED), (5, LaunchFailureClass.WORKSPACE_REFUSED)],
     ("ended", M.LAUNCH_CALLED, 0, None, None, "launch-refused")),
    ("boot refusal", [(0, M.RUNNER_ACCEPTED), (40, M.CHECKOUT_DONE), (70, M.BOOT_REFUSED)],
     ("ended", M.BOOT_REFUSED, 70, None, None, "boot-refused")),
    ("failed doctor", [(0, M.RUNNER_ACCEPTED), (90, M.APP_READY), (130, M.DOCTOR_FAILED)],
     ("ended", M.DOCTOR_FAILED, 130, None, None, "doctor-failed")),
]


@pytest.mark.parametrize(("events", "expected"), [row[1:] for row in STAGE_TABLE], ids=[row[0] for row in STAGE_TABLE])
def test_ac1_each_boundary_reports_what_was_observed(events, expected):
    clock = clock_at([*polls(0, 200), *(at(t, fact) for t, fact in events)], 200)

    assert summary(clock) == expected
    assert clock.uncertain == ()


def test_ac1_launch_refusal_with_no_launch_time_still_ends_explicitly():
    clock = clock_at([*polls(0, 60), at(5, LaunchFailureClass.CONFIG)], 60)

    assert (clock.state, clock.boundary, clock.entered_at, clock.ended_by) == ("ended", None, None, "launch-refused")


def test_ac1_nothing_observed_abstains():
    clock = clock_at(polls(0, 60), 60)

    assert (clock.state, clock.boundary, clock.waiting, clock.uncertain) == ("unknown", None, None, ("missing",))


def _checkout_lane(key):
    return [
        *polls(0, 420, key=key),
        at(0, M.RUNNER_ACCEPTED, key=key),
        at(40, M.CHECKOUT_STARTED, key=key),
        at(200, M.CHECKOUT_STARTED, key=key),
        at(300, M.RUNNER_ACCEPTED, key=key, produced=0),
        at(410, "heartbeat", key=key),
        *(at(t, RECEIPT, key=key) for t in (100, 250, 400)),
    ]


def _doctor_lane(key):
    return [
        *polls(0, 420, key=key),
        *(at(t, m, key=key) for t, m in [
            (0, M.RUNNER_ACCEPTED), (40, M.CHECKOUT_STARTED), (100, M.CHECKOUT_DONE),
            (120, M.BOOT_STARTED), (300, M.APP_READY), (376, M.DOCTOR_PASSED), (400, M.DOCTOR_PASSED),
        ]),
        at(415, "heartbeat", key=key),
    ]


def test_ac2_identical_age_different_waits():
    doctor_key = StageKey("project-a", Attempt("lane-2", "run-1", 1, "claude-cloud"))

    checkout = clock_at(_checkout_lane(KEY), 420)
    doctor = clock_at(_doctor_lane(doctor_key), 420, key=doctor_key)

    assert (checkout.boundary, checkout.waiting) == (M.CHECKOUT_STARTED, 380)
    assert (doctor.boundary, doctor.waiting) == (M.DOCTOR_PASSED, 44)
    assert checkout.entered_at - T0 == 40


@pytest.mark.parametrize(
    ("fact", "expected"),
    [
        (M.CHECKOUT_DONE, ("waiting", M.CHECKOUT_DONE, 420, 0, "visible", None)),
        (M.BUNDLE, ("handed-over", M.BUNDLE, 420, None, None, None)),
        (StopReply("acknowledged", 0.0), ("ended", M.CHECKOUT_STARTED, 40, None, None, "stopped")),
        (ProviderState("failed", 0.0), ("ended", M.CHECKOUT_STARTED, 40, None, None, "provider-failed")),
        (ProviderState("finished", 0.0), ("ended", M.CHECKOUT_STARTED, 40, None, None, "provider-finished")),
    ],
    ids=["later-stage", "bundle", "stopped", "provider-failed", "provider-finished"],
)
def test_ac2_later_stage_bundle_or_terminal_at_cutoff_takes_precedence(fact, expected):
    clock = clock_at([*_checkout_lane(KEY), at(420, fact)], 420)

    assert summary(clock) == expected


def test_ac2_unconfirmed_stop_and_running_provider_keep_the_clock():
    events = [*_checkout_lane(KEY), at(410, StopReply("refused", 0.0)), at(415, ProviderState("running", 0.0))]

    assert clock_at(events, 420).waiting == 380


OUTAGE = [
    at(0, M.RUNNER_ACCEPTED),
    at(40, M.CHECKOUT_STARTED),
    *polls(0, 100),
    *polls(120, 160, read=LIST_FAILED),
    *polls(180, 200),
]


@pytest.mark.parametrize(
    ("cutoff", "visibility", "waiting", "observed", "blind"),
    [
        (100, "visible", 60, 60, 0),
        (150, "unobserved", 110, 80, 30),
        (200, "recovered", 160, 100, 60),
    ],
)
def test_ac3_outage_and_recovery_as_of_each_cutoff(cutoff, visibility, waiting, observed, blind):
    clock = clock_at(OUTAGE, cutoff)

    assert (clock.visibility, clock.waiting, clock.observed, clock.blind) == (visibility, waiting, observed, blind)
    assert clock.observed + clock.blind == clock.waiting
    assert clock.uncertain == ()


def test_ac3_outage_before_the_stage_was_entered_is_not_charged():
    events = [at(0, M.RUNNER_ACCEPTED), *polls(0, 40), *polls(60, 80, read=LIST_FAILED), *polls(100, 300)]
    events.append(at(200, M.CHECKOUT_STARTED))

    clock = clock_at(events, 300)

    assert (clock.visibility, clock.waiting, clock.blind) == ("visible", 100, 0)


def test_ac3_silent_poller_is_stale_and_blind_not_observed_silence():
    clock = clock_at([at(0, M.RUNNER_ACCEPTED), at(40, M.CHECKOUT_STARTED), *polls(0, 100)], 300)

    assert (clock.visibility, clock.waiting, clock.observed, clock.blind) == ("unobserved", 260, 60, 200)
    assert clock.uncertain == ("stale",)


def test_ac3_no_reads_at_all_is_missing():
    clock = clock_at([at(0, M.RUNNER_ACCEPTED)], 300)

    assert (clock.waiting, clock.visibility, clock.observed, clock.uncertain) == (300, "unknown", None, ("missing",))


def test_ac3_unrecorded_observation_history_is_missing():
    progress = observe(LaneProgress(KEY.attempt), KEY.attempt, M.RUNNER_ACCEPTED, T0)
    record = ObservationRecord(KEY.attempt, first_gap_at="unknown:not-recorded")

    clock = stage_clock(progress, record, project="project-a", cutoff=T0 + 60, stale_after=STALE_AFTER)

    assert (clock.waiting, clock.visibility, clock.uncertain) == (60, "unknown", ("missing",))


@pytest.mark.parametrize(
    ("events", "reason"),
    [
        ([at(0, M.RUNNER_ACCEPTED), at(30, "observer-unavailable")], "unsupported-channel"),
        ([at(0, M.RUNNER_ACCEPTED), at(30, M.BOOT_REFUSED), at(60, M.BOOT_STARTED)], "contradictory"),
        ([at(0, M.RUNNER_ACCEPTED), at(30, M.DOCTOR_FAILED), at(60, M.CHECKPOINT)], "contradictory"),
        ([at(0, M.LAUNCH_CALLED), at(5, LaunchFailureClass.CONFIG), at(30, M.RUNNER_ACCEPTED)], "contradictory"),
        ([at(0, M.RUNNER_ACCEPTED), at(30, M.CHECKOUT_STARTED, produced=90)], "contradictory"),
    ],
    ids=["observer-unavailable", "boot-refused-then-boot", "doctor-failed-then-checkpoint",
         "launch-refused-then-accepted", "producer-time-after-seen"],
)
def test_ac3_uncertain_records_name_their_reason(events, reason):
    clock = clock_at([*polls(0, 100), *events], 100)

    assert reason in clock.uncertain


def test_ac3_inactive_activity_channel_is_unsupported():
    progress = observe(LaneProgress(KEY.attempt, activity_observable=False), KEY.attempt, M.RUNNER_ACCEPTED, T0)
    record = fold_read(ObservationRecord(KEY.attempt), T0 + 50, HEALTHY)

    clock = stage_clock(progress, record, project="project-a", cutoff=T0 + 60, stale_after=STALE_AFTER)

    assert (clock.visibility, clock.observed, clock.uncertain) == ("unknown", None, ("unsupported-channel",))


def test_ac3_real_recorder_outage_and_recovery_uses_the_timed_record(tmp_path):
    recorder = ProgressRecorder(tmp_path)
    attempt = KEY.attempt
    recorder.record(attempt, M.CHECKOUT_STARTED, T0 + 40, started_at=T0, agent_id="a1")
    recorder.fold_observation(attempt, T0 + 40, RECEIPT)
    recorder.fold_observation(attempt, T0 + 65, LIST_FAILED)
    recorder.mark_unavailable(attempt, started_at=T0, agent_id="a1")

    def snapshot(cutoff):
        clock = stage_clock(
            recorder.load(attempt), recorder.load_observation(attempt),
            project="project-a", cutoff=T0 + cutoff, stale_after=STALE_AFTER,
        )
        return clock.visibility, clock.observed, clock.blind, clock.uncertain

    during = snapshot(80)
    recorder.fold_observation(attempt, T0 + 95, HEALTHY)

    assert during == ("unobserved", 25, 15, ())
    assert snapshot(100) == ("recovered", 30, 30, ())


def test_ac3_no_healthy_read_ever_abstains_from_the_split():
    events = [at(0, M.RUNNER_ACCEPTED), at(100, LIST_FAILED)]

    assert [(c.visibility, c.observed, c.blind, c.uncertain) for c in (clock_at(events, t) for t in (99, 100, 200))] == [
        ("unknown", None, None, ("missing",)),
        ("unobserved", None, None, ("missing",)),
        ("unobserved", None, None, ("missing",)),
    ]


@pytest.mark.parametrize(
    ("failed_at", "cutoff", "observed", "blind"),
    [
        (550, 549, 10, 499),
        (550, 550, 10, 500),
        (550, 560, 10, 510),
        (171, 180, 10, 130),
        (170, 180, 130, 10),
    ],
    ids=["stale-before-failure", "failure-after-stale", "outage-after-stale", "silence-past-limit", "silence-at-limit"],
)
def test_ac3_stale_silence_before_a_failed_read_stays_blind(failed_at, cutoff, observed, blind):
    events = [at(0, M.RUNNER_ACCEPTED), at(40, M.CHECKOUT_STARTED), at(50, HEALTHY), at(failed_at, LIST_FAILED)]

    clock = clock_at(events, cutoff)

    assert (clock.visibility, clock.observed, clock.blind) == ("unobserved", observed, blind)


def _many_outages(first):
    events = []
    for n in range(MAX_GAPS + 1):
        events += [at(first + 20 * n, LIST_FAILED), at(first + 20 * n + 10, HEALTHY)]
    return events


def test_ac3_dropped_relevant_history_abstains_from_the_split():
    clock = clock_at([at(0, M.RUNNER_ACCEPTED), *_many_outages(10)], 200)

    assert (clock.waiting, clock.visibility, clock.observed, clock.blind) == (200, "unknown", None, None)
    assert clock.uncertain == ("history-dropped",)


def test_ac3_dropped_history_before_the_stage_is_irrelevant():
    events = [at(0, M.RUNNER_ACCEPTED), *_many_outages(10), at(185, M.CHECKOUT_STARTED), at(195, HEALTHY)]

    clock = clock_at(events, 200)

    assert (clock.visibility, clock.blind, clock.uncertain) == ("visible", 0, ())


LOG = [
    *_checkout_lane(KEY),
    at(430, M.CHECKOUT_DONE, produced=150),
    *polls(440, 500, read=LIST_FAILED),
    *polls(520, 600),
    at(560, M.BOOT_STARTED),
    at(600, M.BUNDLE),
]


def test_ac4_later_observations_never_alter_an_earlier_result():
    for cutoff in range(0, 620, 5):
        prefix = [event for event in LOG if event.seen_at <= T0 + cutoff]
        assert clock_at(LOG, cutoff) == clock_at(prefix, cutoff), cutoff


def test_ac4_late_receipt_with_older_producer_time_counts_from_when_it_was_seen():
    before = clock_at(LOG, 420)
    after = clock_at(LOG, 435)

    assert (before.boundary, before.waiting) == (M.CHECKOUT_STARTED, 380)
    assert (after.boundary, after.entered_at - T0, after.waiting) == (M.CHECKOUT_DONE, 430, 5)


def test_ac4_independent_snapshot_matches_replay_of_its_prefix():
    progress = LaneProgress(KEY.attempt)
    for offset, milestone in [(0, M.RUNNER_ACCEPTED), (40, M.CHECKOUT_STARTED), (430, M.CHECKOUT_DONE)]:
        progress = observe(progress, KEY.attempt, milestone, T0 + offset)
    progress = observe(progress, KEY.attempt, M.RUNNER_ACCEPTED, T0 + 300)
    record = ObservationRecord(KEY.attempt)
    for offset in range(0, 421, 20):
        record = fold_read(record, T0 + offset, HEALTHY)
    for offset in (100, 250, 400):
        record = fold_read(record, T0 + offset, RECEIPT)
    for offset in (440, 460, 480):
        record = fold_read(record, T0 + offset, LIST_FAILED)
    progress = replace(progress, heartbeat_at=T0 + 410)

    snapshot = stage_clock(progress, record, project="project-a", cutoff=T0 + 490, stale_after=STALE_AFTER)
    assert snapshot == clock_at(LOG, 490)
    assert (snapshot.boundary, snapshot.waiting, snapshot.visibility, snapshot.blind) == (
        M.CHECKOUT_DONE, 60, "unobserved", 50,
    )


def test_ac4_retries_runners_and_projects_are_isolated():
    retry = StageKey("project-a", Attempt("lane-1", "run-1", 2, "claude-cloud"))
    other_runner = StageKey("project-a", Attempt("lane-1", "run-1", 1, "codex-cloud"))
    other_project = StageKey("project-b", KEY.attempt)
    noise = [
        event
        for key in (retry, other_runner, other_project)
        for event in [at(400, M.BUNDLE, key=key), at(410, LaunchFailureClass.CONFIG, key=key),
                      *polls(300, 420, read=LIST_FAILED, key=key)]
    ]
    retry_events = [at(350, M.RUNNER_ACCEPTED, key=retry), *polls(350, 420, key=retry)]

    assert clock_at([*_checkout_lane(KEY), *noise, *retry_events], 420) == clock_at(_checkout_lane(KEY), 420)
    retried = clock_at([*_checkout_lane(KEY), *retry_events], 420, key=retry)
    assert (retried.boundary, retried.waiting, retried.visibility) == (M.RUNNER_ACCEPTED, 70, "visible")


def test_ac4_ties_resolve_the_same_in_any_order():
    tied = [at(100, M.CHECKOUT_STARTED), at(100, M.BOOT_STARTED), at(100, HEALTHY), at(100, LIST_FAILED),
            at(100, "heartbeat"), at(100, ProviderState("running", 0.0))]
    base = [at(0, M.RUNNER_ACCEPTED), *polls(0, 80)]
    results = {clock_at([*base, *order], 110) for order in itertools.permutations(tied)}

    assert len(results) == 1
    clock = results.pop()
    assert (clock.boundary, clock.entered_at - T0, clock.visibility) == (M.BOOT_STARTED, 100, "unobserved")


def test_ac4_event_at_the_cutoff_counts_and_input_order_does_not():
    shuffled = list(LOG)
    random.Random(6673).shuffle(shuffled)

    assert clock_at(LOG, 430).boundary == M.CHECKOUT_DONE
    assert clock_at(shuffled, 430) == clock_at(LOG, 430)


def test_ac4_snapshot_stamped_after_cutoff_abstains():
    progress = observe(LaneProgress(KEY.attempt), KEY.attempt, M.RUNNER_ACCEPTED, T0)
    progress = observe(progress, KEY.attempt, M.CHECKOUT_STARTED, T0 + 500)
    record = fold_read(ObservationRecord(KEY.attempt), T0 + 10, HEALTHY)

    clock = stage_clock(progress, record, project="project-a", cutoff=T0 + 420, stale_after=STALE_AFTER)

    assert (clock.state, clock.waiting, clock.uncertain) == ("unknown", None, ("visibility-unknown",))


def test_ac4_untimed_boundary_or_mismatched_record_abstains():
    untimed = LaneProgress(KEY.attempt, reached=M.CHECKOUT_DONE, observed={M.RUNNER_ACCEPTED: T0})
    mismatched = ObservationRecord(Attempt("lane-1", "run-1", 2, "claude-cloud"))
    timed = observe(LaneProgress(KEY.attempt), KEY.attempt, M.RUNNER_ACCEPTED, T0)
    cutoff = T0 + 60

    unknown = stage_clock(untimed, ObservationRecord(KEY.attempt), project="p", cutoff=cutoff, stale_after=60)
    crossed = stage_clock(timed, mismatched, project="p", cutoff=cutoff, stale_after=60)

    assert (unknown.state, unknown.uncertain) == ("unknown", ("visibility-unknown",))
    assert (crossed.state, crossed.uncertain) == ("unknown", ("contradictory",))


def _gap(opened, closed=None):
    return Gap(T0 + opened, "list-failed", 1, None if closed is None else T0 + closed,
               None if closed is None else "listed-empty")


def _checkout_snapshot(gaps, *, healthy=110, first=..., dropped=0, cutoff=110, observed=None):
    observed = {M.RUNNER_ACCEPTED: 0, M.CHECKOUT_STARTED: 10} if observed is None else observed
    progress = LaneProgress(KEY.attempt, reached=max(observed), observed={m: T0 + t for m, t in observed.items()})
    first = (gaps[0].opened_at - T0 if gaps else None) if first is ... else first
    last_healthy = None if healthy is None else T0 + healthy
    reads = [at for at in (None if first is None else T0 + first, *(gap.opened_at for gap in gaps), last_healthy)
             if at is not None]
    first_read = min(reads, default=None)
    quiet, covered = [], first_read
    for gap in gaps:
        if gap.opened_at > covered:
            quiet.append(Quiet(covered, gap.opened_at))
        covered = max(covered, gap.opened_at if gap.closed_at is None else gap.closed_at)
    if last_healthy is not None and last_healthy > covered:
        quiet.append(Quiet(covered, last_healthy))
    record = ObservationRecord(
        KEY.attempt,
        first_gap_at=None if first is None else T0 + first,
        gaps=tuple(gaps),
        gaps_dropped=dropped,
        last_healthy_at=last_healthy,
        first_read_at=first_read,
        quiet=tuple(quiet),
    )
    return stage_clock(progress, record, project="project-a", cutoff=T0 + cutoff, stale_after=STALE_AFTER)


def _split(clock):
    return clock.state, clock.waiting, clock.visibility, clock.observed, clock.blind, clock.uncertain


def test_ac1_overlapping_closed_gaps_abstain_instead_of_negative_observed_time():
    clock = _checkout_snapshot([_gap(15, 95), _gap(25, 100)])

    assert _split(clock) == ("waiting", 100, "unknown", None, None, ("contradictory",))


def test_ac1_disjoint_closed_gaps_keep_the_exact_split():
    clock = _checkout_snapshot([_gap(15, 40), _gap(55, 100)])

    assert _split(clock) == ("waiting", 100, "recovered", 30, 70, ())


@pytest.mark.parametrize(
    "snapshot",
    [
        {"gaps": [_gap(15, 95), _gap(25, 100)]},
        {"gaps": [_gap(55, 100), _gap(15, 40)]},
        {"gaps": [_gap(60, 30)]},
        {"gaps": [_gap(15, 40), _gap(39, 50)]},
        {"gaps": [_gap(15, 40)], "first": 20},
        {"gaps": [_gap(15, 40)], "first": 10},
        {"gaps": [_gap(15, 40)], "first": 20, "dropped": 1},
        {"gaps": [], "first": 15},
        {"gaps": [], "dropped": 1},
        {"gaps": [_gap(15, 40)], "first": None, "healthy": 110},
        {"gaps": [_gap(15, 40)], "healthy": 30},
        {"gaps": [_gap(15, 40)], "healthy": None},
        {"gaps": [_gap(15, 40), _gap(60)], "healthy": 80},
    ],
    ids=["overlap", "out-of-order", "inverted", "overlap-by-one", "first-gap-after-opening",
         "first-gap-before-opening-without-drop", "first-gap-after-opening-with-drop", "first-gap-without-gaps",
         "dropped-without-gaps", "gaps-without-first", "healthy-before-close", "closed-without-healthy",
         "healthy-inside-open-gap"],
)
def test_ac2_inconsistent_observation_history_abstains_from_the_split(snapshot):
    clock = _checkout_snapshot(**snapshot)

    assert _split(clock) == ("waiting", 100, "unknown", None, None, ("contradictory",))
    assert _checkout_snapshot(**snapshot) == clock


@pytest.mark.parametrize(
    "snapshot",
    [
        {"gaps": [_gap(15, 40)], "first": 120},
        {"gaps": [_gap(120)], "healthy": 100},
        {"gaps": [_gap(120, 130)], "healthy": 130},
    ],
    ids=["future-first-gap", "future-open-gap", "future-closed-gap"],
)
def test_ac2_history_stamped_after_cutoff_abstains(snapshot):
    clock = _checkout_snapshot(**snapshot)

    assert (clock.state, clock.waiting, clock.observed, clock.uncertain) == ("unknown", None, None, ("visibility-unknown",))


@pytest.mark.parametrize(
    "observed",
    [
        {M.RUNNER_ACCEPTED: 20, M.CHECKOUT_STARTED: 10},
        {M.RUNNER_ACCEPTED: 0, M.CHECKOUT_STARTED: 50, M.BUNDLE: 40},
        {M.RUNNER_ACCEPTED: 0, M.CHECKOUT_STARTED: 50, M.BOOT_REFUSED: 40},
    ],
    ids=["waiting", "handed-over", "ended"],
)
def test_ac2_milestones_out_of_order_abstain(observed):
    clock = _checkout_snapshot([_gap(15, 40)], observed=observed)

    assert (clock.state, clock.entered_at, clock.waiting, clock.ended_by, clock.uncertain) == (
        "unknown", None, None, None, ("contradictory",),
    )


@pytest.mark.parametrize(
    ("snapshot", "split"),
    [
        ({"gaps": [_gap(15, 40), _gap(40, 100)]}, ("recovered", 15, 85)),
        ({"gaps": [_gap(40, 40)]}, ("recovered", 100, 0)),
        ({"gaps": [_gap(15, 40)], "healthy": 40, "cutoff": 40}, ("recovered", 5, 25)),
        ({"gaps": [_gap(15, 40), _gap(80)], "healthy": 80}, ("unobserved", 45, 55)),
        ({"gaps": [_gap(15, 40)], "first": 5, "dropped": 1, "observed": {M.RUNNER_ACCEPTED: 0, M.CHECKOUT_STARTED: 15}},
         ("recovered", 70, 25)),
        ({"gaps": [], "observed": {M.RUNNER_ACCEPTED: 10, M.CHECKOUT_STARTED: 10}}, ("visible", 100, 0)),
    ],
    ids=["adjacent-gaps", "zero-length-gap", "close-at-cutoff", "healthy-at-opening", "stage-enters-at-oldest-kept-gap",
         "equal-milestone-times"],
)
def test_ac2_equal_and_adjacent_boundaries_stay_valid(snapshot, split):
    clock = _checkout_snapshot(**snapshot)

    assert (clock.visibility, clock.observed, clock.blind) == split
    assert clock.uncertain == ()
    assert clock.observed + clock.blind == clock.waiting


READS = [HEALTHY, RECEIPT, LIST_FAILED, ReadTally(listed=True, fetch_failed=1), "poll-missed"]
MATRIX_MILESTONES = [M.RUNNER_ACCEPTED, M.CHECKOUT_STARTED, M.CHECKOUT_DONE, M.BOOT_STARTED, M.APP_READY]


def _random_lane(seed):
    rng = random.Random(seed)
    events = [at(rng.randrange(0, 50) * 5, rng.choice(READS)) for _ in range(rng.randrange(0, 40))]
    events += [at(rng.randrange(0, 50) * 5, m) for m in rng.sample(MATRIX_MILESTONES, rng.randrange(1, 4))]
    if rng.random() < 0.2:
        events += _many_outages(rng.randrange(0, 60))
    if rng.random() < 0.1:
        events.append(at(rng.randrange(0, 250), M.BUNDLE))
    return events


def test_ac3_known_durations_are_finite_nonnegative_and_sum_to_the_wait():
    seen = set()
    for seed in range(400):
        events = _random_lane(seed)
        for cutoff in range(0, 400, 15):
            clock = clock_at(events, cutoff)
            seen.add((clock.state, clock.visibility, clock.uncertain))
            assert "contradictory" not in clock.uncertain, (seed, cutoff)
            if clock.observed is None or clock.blind is None:
                continue
            assert math.isfinite(clock.observed) and math.isfinite(clock.blind), (seed, cutoff)
            assert clock.observed >= 0 and clock.blind >= 0, (seed, cutoff)
            assert clock.observed + clock.blind == clock.waiting, (seed, cutoff)

    visibilities = {visibility for _, visibility, _ in seen}
    reasons = {reason for *_, uncertain in seen for reason in uncertain}
    assert {"visible", "unobserved", "recovered", "unknown"} <= visibilities
    assert {"stale", "missing", "history-dropped"} <= reasons
    assert {"handed-over", "waiting"} <= {state for state, *_ in seen}


def test_ac3_contradictory_history_keeps_terminal_precedence_and_attempt_boundary():
    overlapping = [_gap(15, 95), _gap(25, 100)]
    bundle = _checkout_snapshot(overlapping, observed={M.RUNNER_ACCEPTED: 0, M.CHECKOUT_STARTED: 10, M.BUNDLE: 100})
    refused = _checkout_snapshot(overlapping, observed={M.RUNNER_ACCEPTED: 0, M.BOOT_REFUSED: 100})
    progress = observe(LaneProgress(KEY.attempt), KEY.attempt, M.CHECKOUT_STARTED, T0 + 10)
    other = ObservationRecord(Attempt("lane-1", "run-1", 2, "claude-cloud"), first_gap_at=T0 + 15,
                              gaps=tuple(overlapping), last_healthy_at=T0 + 110)
    crossed = stage_clock(progress, other, project="project-a", cutoff=T0 + 110, stale_after=STALE_AFTER)

    assert (bundle.state, bundle.uncertain) == ("handed-over", ())
    assert (refused.state, refused.ended_by, refused.uncertain) == ("ended", "boot-refused", ())
    assert (crossed.state, crossed.uncertain) == ("unknown", ("contradictory",))


LIMIT = 60.0
CHECKOUT_BUDGET = parse_policy({"name": "experimental", "version": 1, "entries": [
    {"project": "project-a", "provider": runner, "stage": ["CHECKOUT_DONE", "BOOT_STARTED"], "lane_role": "head",
     "stratum": "first", "shadow_seconds": 120}
    for runner in ("claude-cloud", "cursor-cloud")
]})


def limited(events, offset, key=KEY, limit=LIMIT):
    return replay(events, key, T0 + offset, stale_after=limit)


def split(clock):
    return clock.waiting, clock.observed, clock.blind, clock.visibility


def _reads(offsets, key=KEY):
    return [at(0, M.RUNNER_ACCEPTED, key=key), at(30, M.CHECKOUT_DONE, key=key), *(at(t, HEALTHY, key=key) for t in offsets)]


def _silence(explicit_miss, key=KEY):
    return [*_reads((30, 60, 210), key=key), *([at(180, "poll-missed", key=key)] if explicit_miss else [])]


def _persist(root, events, cutoff, *, restart_after=None):
    attempt = events[0].key.attempt
    recorder = ProgressRecorder(root)
    for event in sorted(events, key=lambda e: (e.seen_at, not isinstance(e.fact, Milestone))):
        if event.seen_at > T0 + cutoff:
            break
        if restart_after is not None and event.seen_at > T0 + restart_after:
            recorder, restart_after = ProgressRecorder(root), None
        if isinstance(event.fact, Milestone):
            recorder.record(attempt, event.fact, event.seen_at)
        elif event.fact == "heartbeat":
            recorder.record_heartbeat(attempt, Heartbeat((int(event.seen_at),), ()))
        else:
            recorder.fold_observation(attempt, event.seen_at, event.fact)
    return recorder.load(attempt), recorder.load_observation(attempt)


def _watch(progress, record, cutoff, *, lane_end=None):
    row = WatchInput(progress.attempt, "head", "bound", progress=progress, record=record, lane_end=lane_end)
    inputs = WatchInputs("project-a", T0 + cutoff, T0 + cutoff, CHECKOUT_BUDGET, (row,))
    [result] = classify(inputs, stale_after=LIMIT).rows
    return result.status, result.reason


@pytest.mark.parametrize("explicit_miss", [True, False], ids=["explicit-miss", "no-miss"])
def test_ac1_recovery_after_long_silence_keeps_blind_time(tmp_path, explicit_miss):
    events = _silence(explicit_miss)

    assert split(limited(events, 180)) == (150, 30, 120, "unobserved")
    assert split(limited(events, 210)) == (180, 30, 150, "recovered")
    assert limited(events, 210).uncertain == ()
    assert _watch(*_persist(tmp_path, events, 210), 210) == ("within-budget", "observed-wait-under-budget")


def test_ac1_continuous_control_and_short_recovered_gap(tmp_path):
    continuous = _reads(range(30, 211, 30))
    short_gap = [*_reads((30, 60, 100)), at(90, LIST_FAILED)]

    assert split(limited(continuous, 210)) == (180, 180, 0, "visible")
    assert _watch(*_persist(tmp_path, continuous, 210), 210) == ("overdue", "observed-wait-over-budget")
    assert split(limited(short_gap, 100)) == (70, 60, 10, "recovered")


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
@pytest.mark.parametrize("explicit_miss", [True, False], ids=["explicit-miss", "no-miss"])
def test_ac1_prefix_replay_matches_persisted_worker_records(tmp_path, runner, explicit_miss):
    key = StageKey("project-a", Attempt("lane-1", "run-1", 1, runner))
    events = _silence(explicit_miss, key=key)

    for cutoff in range(0, 211, 5):
        progress, record = _persist(tmp_path / str(cutoff), events, cutoff, restart_after=60)
        persisted = stage_clock(progress, record, project="project-a", cutoff=T0 + cutoff, stale_after=LIMIT)
        assert persisted == limited(events, cutoff, key=key), cutoff
    assert split(persisted) == (180, 30, 150, "recovered")


def test_ac2_twin_cadences_split_differently():
    steady = _reads((30, 60, 90, 120, 150, 180, 210))
    bunched = _reads((30, 35, 40, 45, 50, 60, 210))

    assert split(limited(steady, 210)) == (180, 180, 0, "visible")
    assert split(limited(bunched, 210)) == (180, 30, 150, "recovered")


def _evicting(length, silences=MAX_QUIET + 1):
    reads = [length * n for n in range(silences + 1)]
    record = ObservationRecord(KEY.attempt)
    for offset in reads:
        record = fold_read(record, T0 + offset, HEALTHY)
    progress = observe(LaneProgress(KEY.attempt), KEY.attempt, M.CHECKOUT_DONE, T0)
    return progress, record, reads[-1]


@pytest.mark.parametrize(
    ("silence", "observed", "blind", "visibility"),
    [(60, 120, 0, "visible"), (60.25, 60, 60.25, "recovered")],
    ids=["at-limit", "just-past-limit"],
)
def test_ac2_silence_at_and_just_past_the_stale_limit(silence, observed, blind, visibility):
    events = _reads((30, 60, 90, 90 + silence))

    assert split(limited(events, 90 + silence)) == (60 + silence, observed, blind, visibility)

    progress, record, last = _evicting(silence)
    clock = stage_clock(progress, record, project="project-a", cutoff=T0 + last, stale_after=LIMIT)
    assert record.quiet_floor == silence
    expected = (last, last, 0, "visible", ()) if silence == LIMIT else (last, None, None, "unknown", ("history-dropped",))
    assert (*split(clock), clock.uncertain) == expected


def test_ac2_later_healthy_read_cannot_erase_outage():
    outage = _silence(False)
    late_entry = [at(0, M.RUNNER_ACCEPTED), at(30, M.CHECKOUT_DONE), at(150, HEALTHY), at(180, HEALTHY)]
    mid_silence = [at(0, M.RUNNER_ACCEPTED), at(0, HEALTHY), at(100, M.CHECKOUT_DONE), at(150, HEALTHY)]

    assert split(limited([*outage, at(220, HEALTHY)], 220)) == (190, 40, 150, "recovered")
    assert split(limited([*outage, *(at(t, HEALTHY) for t in range(215, 401, 5))], 400)) == (370, 220, 150, "recovered")
    assert split(limited(late_entry, 180)) == (150, 30, 120, "recovered")
    assert split(limited(mid_silence, 160)) == (60, 10, 50, "recovered")


ISOLATION_KEYS = [
    StageKey("project-a", Attempt("lane-2", "run-1", 1, "claude-cloud")),
    StageKey("project-b", KEY.attempt),
    StageKey("project-a", Attempt("lane-1", "run-1", 2, "claude-cloud")),
]


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ([], (180, 30, 150, "recovered")),
        ([at(t, "heartbeat") for t in (90, 120, 150, 180)], (180, 30, 150, "recovered")),
        ([at(t, HEALTHY, key=key) for key in ISOLATION_KEYS for t in range(60, 211, 10)], (180, 30, 150, "recovered")),
        ([at(150, M.BOOT_STARTED)], (60, 0, 60, "recovered")),
        ([at(210, LIST_FAILED)], (180, 30, 150, "unobserved")),
    ],
    ids=["control", "heartbeats", "other-lanes-projects-and-retries", "later-milestone-clips", "open-gap"],
)
def test_ac3_restart_isolation_and_precedence(tmp_path, extra, expected):
    events = [*_silence(False), *extra]
    progress, record = _persist(tmp_path, [e for e in events if e.key == KEY], 210, restart_after=60)

    assert split(limited(events, 210)) == expected
    assert split(stage_clock(progress, record, project="project-a", cutoff=T0 + 210, stale_after=LIMIT)) == expected


def test_ac3_future_reads_and_terminal_states_keep_precedence_over_a_silence(tmp_path):
    events = _silence(False)
    progress, record = _persist(tmp_path, [*events, at(240, HEALTHY)], 240, restart_after=60)
    future = stage_clock(progress, record, project="project-a", cutoff=T0 + 210, stale_after=LIMIT)
    bundled = limited([*events, at(200, M.BUNDLE)], 210)
    finished = limited([*events, at(200, ProviderState("finished", 0.0))], 210)
    progress, record = _persist(tmp_path / "ended", events, 210, restart_after=60)

    assert (future.state, future.uncertain) == ("unknown", ("visibility-unknown",))
    assert (bundled.state, finished.state, finished.ended_by) == ("handed-over", "ended", "provider-finished")
    assert _watch(progress, record, 210, lane_end="failed") == ("ended", "lane-failed")


def _quiet(*spans):
    return tuple(Quiet(T0 + start, T0 + end) for start, end in spans)


def _record(**fields):
    return ObservationRecord(KEY.attempt, **{"first_read_at": T0 + 10, "last_healthy_at": T0 + 110, **fields})


UNRECONSTRUCTABLE = {
    "quiet-before-first-read": (_record(quiet=_quiet((0, 110))), "contradictory"),
    "quiet-overlapping-gap": (
        _record(quiet=_quiet((10, 50), (50, 110)), first_gap_at=T0 + 40, gaps=(_gap(40, 60),)), "contradictory"),
    "quiet-after-last-read": (_record(last_healthy_at=T0 + 100, quiet=_quiet((10, 100), (100, 105))), "contradictory"),
    "hole-without-eviction": (_record(quiet=_quiet((10, 50), (70, 110))), "contradictory"),
    "reads-without-first-read": (_record(first_read_at=None, quiet=_quiet((10, 110))), "contradictory"),
    "floor-above-limit": (
        _record(first_read_at=T0 - 600, quiet=_quiet(*((t, t + 61) for t in range(-500, -73, 61)), (20, 110)),
                quiet_floor=61), "history-dropped"),
    "dropped-gaps": (_record(first_gap_at=T0 + 10, gaps=(_gap(20, 30),), gaps_dropped=1), "history-dropped"),
}


@pytest.mark.parametrize("name", list(UNRECONSTRUCTABLE))
def test_ac4_unreconstructable_cadence_abstains(name):
    record, reason = UNRECONSTRUCTABLE[name]
    progress = observe(LaneProgress(KEY.attempt), KEY.attempt, M.CHECKOUT_DONE, T0 + 10)

    clock = stage_clock(progress, record, project="project-a", cutoff=T0 + 110, stale_after=LIMIT)

    assert (clock.waiting, clock.observed, clock.blind, clock.uncertain) == (100, None, None, (reason,))


@pytest.mark.parametrize("damage", ["legacy", "truncated"])
def test_ac4_legacy_and_truncated_files_abstain_without_echoing_their_content(tmp_path, damage):
    logs = []
    recorder = ProgressRecorder(tmp_path, log=logs.append)
    progress, _ = _persist(tmp_path, _silence(False), 210)
    path = recorder.observation_path(KEY.attempt)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if damage == "legacy":
        raw = {k: v for k, v in raw.items() if k not in ("first_read_at", "quiet", "quiet_floor", "last_failure")} | {"schema": 1}
        path.write_text(json.dumps(raw), encoding="utf-8")
    else:
        path.write_text(json.dumps(raw)[:80] + "CANARY-6741", encoding="utf-8")

    clock = stage_clock(progress, recorder.load_observation(KEY.attempt), project="project-a",
                        cutoff=T0 + 210, stale_after=LIMIT)

    assert (clock.waiting, clock.observed, clock.visibility, clock.uncertain) == (180, None, "unknown", ("missing",))
    assert "CANARY" not in repr(clock) + "".join(logs)


def test_ac4_bounded_history_stays_exact_while_evicted_silences_fit_the_limit(tmp_path):
    recorder = ProgressRecorder(tmp_path)
    recorder.record(KEY.attempt, M.CHECKOUT_DONE, T0)
    record = ObservationRecord(KEY.attempt)
    for n in range(9_999):
        record = fold_read(record, T0 + 20 * n + (n % 3), HEALTHY)
    recorder._save_observation(record)
    record = recorder.fold_observation(KEY.attempt, T0 + 200_000, HEALTHY)
    last = record.last_healthy_at - T0
    progress, long_record, long_last = _evicting(61, silences=10)

    assert len(record.quiet) == MAX_QUIET and record.quiet_floor <= LIMIT
    assert recorder.observation_path(KEY.attempt).stat().st_size < 2048
    clock = stage_clock(recorder.load(KEY.attempt), record, project="project-a", cutoff=T0 + last, stale_after=LIMIT)
    assert split(clock) == (last, last, 0, "visible")
    exact = stage_clock(progress, long_record, project="project-a", cutoff=T0 + long_last, stale_after=70)
    dropped = stage_clock(progress, long_record, project="project-a", cutoff=T0 + long_last, stale_after=LIMIT)
    assert split(exact) == (610, 610, 0, "visible")
    assert dropped.uncertain == ("history-dropped",)


def test_ac4_evicted_silences_before_the_stage_are_irrelevant():
    progress, record, last = _evicting(61, silences=10)
    progress = observe(progress, KEY.attempt, M.BOOT_STARTED, T0 + last)

    clock = stage_clock(progress, record, project="project-a", cutoff=T0 + last + 30, stale_after=LIMIT)

    assert (*split(clock), clock.uncertain) == (30, 30, 0, "visible", ())
