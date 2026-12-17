from __future__ import annotations

import itertools
import random
from dataclasses import replace

import pytest

from lib.qa_lane_progress import (
    MAX_GAPS,
    Attempt,
    LaneProgress,
    LaunchFailureClass,
    Milestone,
    ObservationRecord,
    ProgressRecorder,
    ProviderState,
    ReadTally,
    StopReply,
    fold_read,
    observe,
)
from lib.qa_stage_clock import Observation, StageClock, StageKey, replay, stage_clock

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
