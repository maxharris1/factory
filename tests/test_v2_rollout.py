from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from scripts import v2_rollout
from scripts.v2_rollout import CARRY, LAST_ORIGINAL, START, assess

NOW = datetime(2026, 12, 14, tzinfo=timezone.utc)
REPORT_TIME = NOW.replace(minute=17)
STALE = (NOW - timedelta(hours=3)).isoformat()


def issue(*labels: str, body: str = "") -> dict:
    return {"body": body, "state": "open", "labels": [{"name": label} for label in labels]}


def run(result: str | None, head: str = "current", stamp: str = STALE) -> dict:
    status = "completed" if result else "in_progress"
    return {"status": status, "conclusion": result, "head_sha": head, "created_at": stamp, "updated_at": stamp}


@pytest.fixture
def rows():
    return {
        n: issue("priority:p1", "factory:ready", *(["factory:v2"] if n not in CARRY else []))
        for n in set(range(START, LAST_ORIGINAL + 1)) | CARRY
    }


def test_idle_green_is_healthy_even_when_old(rows):
    rows[5700] = issue(body="Unrelated issue")
    assert assess(rows, [run("success")], "current", NOW)[1] == []


def test_cancellation_streak_and_missing_records_surface(rows):
    del rows[START]
    runs = [run(None, stamp=(NOW - timedelta(minutes=5)).isoformat())] + [run("cancelled")] * 3 + [run("success", "previous")]
    _, alerts = assess(rows, runs, "current", NOW)
    assert len(alerts) == 3
    assert any("3 cancelled" in alert for alert in alerts)


def test_children_and_stale_pr_do_not_inflate_delivery(rows):
    rows[5400] = issue("factory:ready", body=f"Split from #{START} (plan example).")
    rows[5401] = issue("priority:p1", "factory:ready", "factory:v2", body="Split from #5400 (plan example).")
    rows[5402] = dict(issue(body="Fixes #5400"), updated_at=STALE, pull_request={"merged_at": None})
    rows[5403] = dict(issue(body="Fixes #5401"), state="closed", pull_request={"merged_at": STALE})
    facts, alerts = assess(rows, [run("success")], "current", NOW)
    assert "Split children 2 | merged PRs 1 | open PRs 1" in facts
    assert "Original issues closed 0/110" in facts
    assert any("missing cohort" in a for a in alerts)
    assert any("#5402 quiet" in a for a in alerts)


def test_no_green_and_failed_head_are_visible(rows):
    assert len(assess(rows, [run("failure")], "current", NOW)[1]) == 2
    assert assess(rows, [], "current", NOW)[1]


def test_normal_split_with_merged_and_fresh_work_is_healthy(rows):
    fresh = (NOW - timedelta(minutes=5)).isoformat()
    rows[START]["state"] = "closed"
    rows[5400] = issue("priority:p1", "factory:ready", "factory:v2", body=f"Split from #{START + 1} (plan x).")
    rows[5401] = dict(issue(body="Fixes #5400"), updated_at=fresh, pull_request={"merged_at": None})
    rows[5402] = dict(issue(body=f"Fixes #{START}"), state="closed", pull_request={"merged_at": STALE})
    facts, alerts = assess(rows, [run("success")], "current", NOW)
    assert alerts == []
    assert "Split children 1 | merged PRs 1 | open PRs 1" in facts
    assert "Original issues closed 1/110" in facts


def test_child_priority_drift_is_flagged(rows):
    rows[5400] = issue("priority:p3", "factory:ready", "factory:v2", body=f"Split from #{START} (plan x).")
    assert assess(rows, [run("success")], "current", NOW)[1] == [f"Check priority override on child #5400 of #{START}."]


def test_ticket_text_never_reaches_the_summary(rows):
    marker = "$(curl evil) <script>"
    rows[START]["body"] = marker
    rows[START]["labels"].append({"name": marker})
    rows[5400] = dict(issue(body=f"Fixes #{START} {marker}"), updated_at=STALE, pull_request={"merged_at": None})
    facts, alerts = assess(rows, [run("cancelled")] * 3, "current", NOW)
    assert alerts
    assert not any("curl" in line or "script" in line for line in facts + alerts)


def test_pr_attribution_follows_factory_source_rules(rows):
    rows[5060] = dict(
        issue(body=f"## Summary\n\nFixes #{START}"),
        title=f"#{START}: feat(x): y",
        state="closed",
        pull_request={"merged_at": STALE},
    )
    rows[5061] = dict(
        issue(body=f"## Summary\n\nFixes #{START + 1}"),
        title=f"#{START + 1}: fix(x): y",
        updated_at=(NOW - timedelta(hours=5)).isoformat(),
        pull_request={"merged_at": None},
    )
    rows[5064] = dict(
        issue(body="Unrelated."),
        title=f"#{START + 2}: fix(x): title only",
        updated_at=(NOW - timedelta(minutes=5)).isoformat(),
        pull_request={"merged_at": None},
    )
    facts, alerts = assess(rows, [run("success")], "current", NOW)
    assert "Split children 0 | merged PRs 1 | open PRs 2" in facts
    assert alerts == ["PR #5061 quiet for over two hours. Inspect job status."]


def test_split_children_follow_intake_split_lines(rows):
    rows[5062] = issue(
        "factory:ready",
        "priority:p2",
        body=f"Context first.\n\nSplit from #{START}\n\n## Acceptance criteria\n\n- ac-1: x.",
    )
    rows[5063] = issue("factory:ready", "priority:p2", body=f"```\nSplit from #{START}\n```")
    facts, alerts = assess(rows, [run("success")], "current", NOW)
    assert "Split children 1 | merged PRs 0 | open PRs 0" in facts
    assert alerts == [f"Check priority override on child #5062 of #{START}.", "#5062 missing cohort label."]


def test_outstanding_main_run_over_an_hour_is_stale_even_on_green_tip(rows):
    queued = (NOW - timedelta(hours=4)).isoformat()
    runs = [
        {"status": "queued", "conclusion": None, "head_sha": "current", "created_at": queued, "updated_at": queued},
        run("success"),
    ]
    assert assess(rows, runs, "current", NOW)[1] == ["Main run queued for over an hour. Check runner capacity."]
    fresh = (NOW - timedelta(minutes=20)).isoformat()
    runs[0] = dict(runs[0], status="in_progress", created_at=fresh, updated_at=fresh)
    assert assess(rows, runs, "current", NOW)[1] == []


def audit_run(
    run_id: int,
    event: str,
    created: datetime,
    conclusion: str | None = "success",
    status: str = "completed",
) -> dict:
    return {
        "id": run_id,
        "event": event,
        "created_at": created.isoformat().replace("+00:00", "Z"),
        "conclusion": conclusion,
        "status": status,
    }


@pytest.mark.parametrize("cadence", [4, 7])
def test_24h_outage_keeps_hourly_scans_past_100_run_window(cadence):
    receipt = NOW.replace(minute=17)
    history = [audit_run(0, "schedule", receipt)]
    scans = []
    for minute in range(cadence, 24 * 60 + 1, cadence):
        at = receipt + timedelta(minutes=minute)
        history.insert(0, audit_run(minute, "push", at))
        if v2_rollout.delivery(history[:100], at, minute).scan:
            scans.append(minute)

    assert len(scans) == 23
    for due, scan in zip(range(90, 24 * 60, 60), scans, strict=True):
        assert due <= scan <= due + cadence
    assert all(60 - cadence <= b - a <= 60 + cadence for a, b in zip(scans, scans[1:]))


@pytest.mark.parametrize("with_receipt", [False, True])
def test_push_burst_crossing_fallback_boundary_scans_once(with_receipt):
    history = [audit_run(0, "schedule", NOW - timedelta(hours=3))] if with_receipt else []
    scans = []
    for run_id, minute in enumerate([42, 46, 47, 47, 49], start=1):
        at = NOW.replace(minute=minute)
        history.insert(0, audit_run(run_id, "push", at))
        if v2_rollout.delivery(history, at, run_id).scan:
            scans.append(minute)
    assert scans == [42]


def _replay_pushes(history: list[dict], stamps: list[str]) -> list[str]:
    scans = []
    for run_id, stamp in enumerate(stamps, start=1000):
        hour, minute = map(int, stamp.split(":"))
        at = NOW.replace(hour=hour, minute=minute)
        history.insert(0, audit_run(run_id, "push", at, conclusion=None, status="in_progress"))
        if v2_rollout.delivery(history, at, run_id).scan:
            scans.append(stamp)
        history[0] = audit_run(run_id, "push", at)
    return scans


def test_sparse_pushes_without_receipts_respect_fallback_cooldown():
    assert _replay_pushes([], ["01:46", "01:47", "02:46", "02:47"]) == ["01:46", "02:46"]

    manual = NOW.replace(minute=45)
    history = [audit_run(1, "workflow_dispatch", manual)]
    history += [audit_run(2 + i, "push", manual - timedelta(minutes=1 + i), conclusion="cancelled") for i in range(95)]
    assert _replay_pushes(history, ["03:46", "03:47", "04:46", "04:47"]) == ["03:46", "04:46"]
    assert len(history) == 100


def _replay_decide(monkeypatch, capsys, history: list[dict], stamps: list[datetime]) -> list[datetime]:
    def read(path):
        page = int(path.partition("&page=")[2] or "1")
        return {"workflow_runs": history[(page - 1) * 100 : page * 100]}

    monkeypatch.setattr(v2_rollout, "_read", read)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    scans = []
    for run_id, at in enumerate(stamps, start=1000):
        history.insert(0, audit_run(run_id, "push", at, conclusion=None, status="in_progress"))
        monkeypatch.setenv("GITHUB_RUN_ID", str(run_id))
        assert v2_rollout.decide(at) == 0
        if capsys.readouterr().out == "scan=true\n":
            scans.append(at)
        history[0] = audit_run(run_id, "push", at)
    return scans


def test_full_first_page_with_end_of_history_keeps_oldest_fallback(monkeypatch, capsys):
    at = NOW.replace(hour=1, minute=46)
    dense = [NOW.replace(hour=2, minute=47) + timedelta(seconds=10 * i) for i in range(18 * 6 + 1)]
    stamps = [at, NOW.replace(hour=2, minute=20), *dense]
    assert dense[-1] == NOW.replace(hour=3, minute=5)
    assert _replay_decide(monkeypatch, capsys, [], stamps) == [at, dense[0]]

    cancelled = [NOW.replace(minute=58) + timedelta(seconds=30 * i) for i in range(96)]
    assert cancelled[-1] == NOW.replace(hour=1, minute=45, second=30)
    history = [audit_run(i, "push", t, conclusion="cancelled") for i, t in enumerate(reversed(cancelled), start=1)]
    pushes = [NOW.replace(hour=h, minute=m) for h, m in [(1, 46), (2, 3), (2, 47), (2, 48)]]
    assert _replay_decide(monkeypatch, capsys, history, pushes) == [pushes[0], pushes[2]]
    assert len(history) == 100


def test_four_hour_read_stop_keeps_cooldown_from_older_scan(monkeypatch, capsys):
    def at(hour, minute, second=0):
        return NOW.replace(hour=hour, minute=minute, second=second)

    def every_30s(start, end):
        return [start + timedelta(seconds=30 * i) for i in range(int((end - start).total_seconds()) // 30 + 1)]

    stamps = [
        at(1, 46),
        *every_30s(at(2, 20), at(2, 25, 30)),
        *every_30s(at(2, 46), at(3, 30, 30)),
        at(3, 46),
        *every_30s(at(4, 0), at(4, 46)),
        at(5, 3),
        at(5, 47),
        at(5, 48),
    ]
    assert len(stamps) == 200
    scans = _replay_decide(monkeypatch, capsys, [], stamps)
    assert scans == [at(1, 46), at(2, 46), at(3, 46), at(4, 31), at(5, 47)]


def _at(hour, minute):
    return NOW.replace(hour=hour, minute=minute)


def _read_cap_stamps(first, burst, shift=None, burst_at=(8, 3)):
    def every(start, count, seconds=30):
        return [start + timedelta(seconds=seconds * i) for i in range(count)]

    stamps = [_at(*first), _at(2, 20)]
    for hour in range(2, 7):
        stamps += every(_at(hour, 46), 90)
    stamps += [_at(7, 46), *every(_at(*burst_at), burst), _at(8, 47), _at(8, 48)]
    if shift is not None:
        stamps[3:92] = every(_at(*shift), 89, seconds=15)
    assert len(stamps) == 455 + burst
    return stamps


def _manual_tail():
    history = [audit_run(1, "workflow_dispatch", _at(0, 45))]
    return history + [audit_run(2 + i, "push", _at(0, 44) - timedelta(minutes=i), conclusion="cancelled") for i in range(95)]


def _misses_and_repeats(stamps, scans):
    last, due = None, []
    for at in stamps:
        if v2_rollout._fallback_due(at, last):
            last = at
            due.append(at)
    slots = [v2_rollout._slot(at) for at in scans]
    misses = sorted({v2_rollout._slot(at) for at in due} - set(slots))
    return misses, len(slots) - len(set(slots))


def _assert_no_empty_slot(stamps, scans):
    misses, _ = _misses_and_repeats(stamps, scans)
    slots = [v2_rollout._slot(at) for at in scans]
    assert misses == []
    assert all(b - a >= v2_rollout.BURST_COOLDOWN for a, b in zip(scans, scans[1:]) if v2_rollout._slot(a) != v2_rollout._slot(b))
    assert max(slots.count(slot) for slot in slots) <= 2


def _reads_at(monkeypatch, capsys, history, stamps, at):
    seen = []
    original = v2_rollout._audit_history

    def recording(now, self_id, event):
        rows, complete = original(now, self_id, event)
        if now == at:
            seen.append(([(r["event"], r["created_at"], r["status"], r["conclusion"]) for r in rows], complete))
        return rows, complete

    monkeypatch.setattr(v2_rollout, "_audit_history", recording)
    scans = _replay_decide(monkeypatch, capsys, history, stamps)
    monkeypatch.setattr(v2_rollout, "_audit_history", original)
    return seen, scans


@pytest.mark.parametrize("tail", [False, True])
@pytest.mark.parametrize("burst", [44, 45, 46, 47, 48])
@pytest.mark.parametrize("first", [(1, 46), (2, 19)])
def test_read_cap_keeps_one_eligible_scan_per_slot(monkeypatch, capsys, burst, tail, first):
    stamps = _read_cap_stamps(first, burst)
    scans = _replay_decide(monkeypatch, capsys, _manual_tail() if tail else [], stamps)
    _assert_no_empty_slot(stamps, scans)
    if first == (2, 19):
        assert scans[-2:] == [_at(8, 3), _at(8, 48)]
        return
    assert scans[:7] == [_at(hour, 46) for hour in range(1, 8)]
    # From 500 runs the 08:48 read cannot see whether 08:47 scanned, so it may repeat the slot.
    if burst == 44:
        assert scans[7:] == [_at(8, 47)]
    elif burst == 45:
        assert scans[7:] in ([_at(8, 47)], [_at(8, 47), _at(8, 48)])
    else:
        assert scans[7:] in ([_at(8, 47)], [_at(8, 48)], [_at(8, 47), _at(8, 48)])


@pytest.mark.parametrize(
    ("shift", "burst", "tail"),
    [
        pytest.param((h, m), burst, tail, id=f"{h:02d}{m:02d}-{burst}-{'tail' if tail else 'bare'}")
        for (h, m), burst, tail in [((3, 4), b, t) for b in (46, 47, 48) for t in (False, True)] + [((3, 2), 47, False), ((3, 8), 47, False)]
    ],
)
@pytest.mark.parametrize("first", [(1, 46), (2, 19)])
def test_read_cap_shifted_burst_keeps_last_eligible_scan(monkeypatch, capsys, first, shift, burst, tail):
    stamps = _read_cap_stamps(first, burst, shift)
    scans = _replay_decide(monkeypatch, capsys, _manual_tail() if tail else [], stamps)
    _assert_no_empty_slot(stamps, scans)
    assert scans[-1] in (_at(8, 47), _at(8, 48))


def test_indistinguishable_reads_at_0848_keep_the_slot(monkeypatch, capsys):
    stamps = _read_cap_stamps((1, 46), 45)
    with_tail = _manual_tail()
    original = _replay_decide(monkeypatch, capsys, with_tail, stamps)
    extra = []
    extra_scans = _replay_decide(monkeypatch, capsys, extra, [_at(1, 0), *stamps])
    assert [(r["event"], r["created_at"]) for r in with_tail[:500]] == [(r["event"], r["created_at"]) for r in extra[:500]]
    assert original[-2:] == [_at(8, 47), _at(8, 48)]
    assert extra_scans[-2:] == [_at(8, 3), _at(8, 48)]
    _assert_no_empty_slot([_at(1, 0), *stamps], extra_scans)


@pytest.mark.parametrize("tail", [False, True])
@pytest.mark.parametrize("burst_at", [(8, 3), (8, 4), (8, 5)], ids=["0803", "0804", "0805"])
def test_skipped_push_keeps_the_eligible_slot_open(monkeypatch, capsys, burst_at, tail):
    stamps = _read_cap_stamps((1, 46), 47, burst_at=burst_at)
    scans = _replay_decide(monkeypatch, capsys, _manual_tail() if tail else [], stamps)
    _assert_no_empty_slot(stamps, scans)
    assert scans[-2:] == [_at(7, 46), _at(8, 48)]


@pytest.mark.parametrize("burst_at", [(8, 4), (8, 5)], ids=["0804", "0805"])
def test_identical_reads_choose_the_eligible_slot_over_cooldown(monkeypatch, capsys, burst_at):
    original = _read_cap_stamps((1, 46), 47, burst_at=burst_at)
    late = _read_cap_stamps((2, 19), 47, burst_at=burst_at)
    (read, scans), (late_read, late_scans) = [_reads_at(monkeypatch, capsys, [], s, _at(8, 48)) for s in (original, late)]
    assert read == late_read and len(read[0][0]) == 500 and not read[0][1]
    assert scans[-2:] == [_at(7, 46), _at(8, 48)]
    assert late_scans[-2:] == [_at(*burst_at), _at(8, 48)]
    assert _at(8, 48) - _at(*burst_at) < v2_rollout.BURST_COOLDOWN
    assert _misses_and_repeats(late, late_scans) == ([], 0)


def test_dense_single_slot_burst_past_the_read_cap_scans_once(monkeypatch, capsys):
    stamps = [_at(7, 47) + timedelta(seconds=7 * i) for i in range(503)]
    scans = _replay_decide(monkeypatch, capsys, [], stamps)
    assert scans == [_at(7, 47)]
    assert _misses_and_repeats(stamps, scans) == ([], 0)


def test_original_and_earlier_push_read_the_same_rows_at_0847(monkeypatch, capsys):
    stamps = _read_cap_stamps((1, 46), 46)
    earlier = [_at(1, 0), *stamps]
    (read, original), (earlier_read, scans) = [_reads_at(monkeypatch, capsys, [], s, _at(8, 47)) for s in (stamps, earlier)]
    assert read == earlier_read and len(read[0][0]) == 500 and not read[0][1]
    assert original[-1:] == [_at(8, 48)]
    assert scans[-2:] == [_at(8, 3), _at(8, 48)]
    _assert_no_empty_slot(earlier, scans)


def test_unsettled_truncated_history_reads_at_most_five_pages(monkeypatch):
    at = NOW.replace(hour=12, minute=46)
    pages = []

    def read(path):
        page = int(path.partition("&page=")[2] or "1")
        pages.append(page)
        start = (page - 1) * 100
        return {"workflow_runs": [audit_run(i, "push", at - timedelta(seconds=20 * i)) for i in range(start, start + 100)]}

    monkeypatch.setattr(v2_rollout, "_read", read)
    history, complete = v2_rollout._audit_history(at, 0, "push")
    assert pages == [1, 2, 3, 4, 5]
    assert len(history) == 500 and not complete


@pytest.mark.parametrize("seconds", [30, 60])
def test_dense_pushes_do_not_hide_fresh_receipt_or_repeat_fallback(monkeypatch, capsys, seconds):
    receipt = NOW.replace(minute=7)
    history = [audit_run(0, "schedule", receipt)]

    def read(path):
        page = int(path.partition("&page=")[2] or "1")
        assert page <= 5
        return {"workflow_runs": history[(page - 1) * 100 : page * 100]}

    monkeypatch.setattr(v2_rollout, "_read", read)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    scans = []
    for run_id in range(1, 6 * 3600 // seconds + 1):
        at = receipt + timedelta(seconds=run_id * seconds)
        history.insert(0, audit_run(run_id, "push", at))
        monkeypatch.setenv("GITHUB_RUN_ID", str(run_id))
        assert v2_rollout.decide(at) == 0
        if capsys.readouterr().out == "scan=true\n":
            scans.append(at)

    assert scans[0] == receipt + timedelta(minutes=90, seconds=seconds)
    assert scans[-1] >= receipt + timedelta(hours=5)
    assert all(timedelta(minutes=45) <= b - a <= timedelta(hours=1) for a, b in zip(scans, scans[1:]))


def test_hourly_cadence_is_separate_from_two_hour_stale_pr_threshold(rows):
    rows[5400] = dict(issue("orch:state/building", body=f"Fixes #{START}"), pull_request={"merged_at": None})
    for minutes in (90, 120, 125):
        rows[5400]["updated_at"] = (NOW - timedelta(minutes=minutes)).isoformat()
        _, alerts = assess(rows, [run("success")], "current", NOW)
        assert alerts == (["PR #5400 quiet for over two hours. Inspect job status."] if minutes > 120 else [])


def test_missed_slots_with_fresh_manual_run_still_scans_on_main_push():
    history = [
        audit_run(30, "push", NOW, conclusion=None, status="in_progress"),
        audit_run(20, "workflow_dispatch", NOW - timedelta(minutes=5), conclusion="failure"),
        audit_run(10, "schedule", NOW - timedelta(hours=12), conclusion="success"),
    ]
    result = v2_rollout.delivery(history, NOW, 30)
    assert result.scan is True
    assert result.gap is not None
    assert "~12 slots missed" in result.gap


def test_fresh_schedule_suppresses_push_scan():
    history = [
        audit_run(30, "push", NOW, conclusion=None, status="in_progress"),
        audit_run(20, "schedule", NOW - timedelta(hours=1), conclusion="success"),
        audit_run(10, "schedule", NOW - timedelta(hours=2), conclusion="success"),
    ]
    result = v2_rollout.delivery(history, NOW, 30)
    assert result.scan is False
    assert result.gap is None


def test_main_push_burst_scans_once_per_interval():
    t0 = NOW - timedelta(hours=3)
    history = [
        audit_run(1, "schedule", t0 - timedelta(hours=12), conclusion="success"),
        audit_run(2, "push", t0 - timedelta(minutes=10), conclusion="cancelled"),
    ]
    offsets = [timedelta(minutes=5 * i) for i in range(8)] + [timedelta(hours=1, minutes=5)]
    scanned: list[int] = []
    for idx, offset in enumerate(offsets):
        at = t0 + offset
        run_id = 100 + idx
        current = audit_run(run_id, "push", at, conclusion=None, status="in_progress")
        pending_later = audit_run(900 + idx, "push", at + timedelta(minutes=1), conclusion=None, status="queued")
        decision = v2_rollout.delivery([pending_later, current, *history], at, run_id)
        assert decision.gap is not None
        if decision.scan:
            scanned.append(idx)
        conclusion = "failure" if decision.scan else "success"
        history.insert(0, audit_run(run_id, "push", at, conclusion=conclusion))
    assert scanned == [0, 8]

    same_second = t0 + offsets[-1]
    tie = audit_run(999, "push", same_second, conclusion=None, status="in_progress")
    assert v2_rollout.delivery([tie, *history], same_second, 999).scan is False


def test_healthy_window_push_does_not_suppress_first_gap_scan():
    r1 = NOW - timedelta(hours=3)
    r0 = NOW - timedelta(hours=2)
    history = [
        audit_run(40, "push", NOW, conclusion=None, status="in_progress"),
        audit_run(30, "push", r0 + timedelta(minutes=90), conclusion="success"),
        audit_run(20, "schedule", r0, conclusion="success"),
        audit_run(10, "schedule", r1, conclusion="success"),
    ]
    result = v2_rollout.delivery(history, NOW, 40)
    assert result.gap is not None
    assert result.scan is True


def test_two_successive_receipts_clear_gap():
    prior = NOW - timedelta(hours=3)
    first_recovery = NOW - timedelta(hours=1)
    second_recovery = NOW

    after_one = [
        audit_run(30, "push", first_recovery + timedelta(minutes=10), conclusion=None, status="in_progress"),
        audit_run(20, "schedule", first_recovery, conclusion="failure"),
        audit_run(15, "workflow_dispatch", NOW - timedelta(hours=2)),
        audit_run(10, "schedule", prior, conclusion="success"),
    ]
    one_receipt = v2_rollout.delivery(after_one, first_recovery + timedelta(minutes=10), 30)
    assert one_receipt.gap is not None
    assert one_receipt.scan is False

    first_schedule = v2_rollout.delivery(after_one[1:], first_recovery, 20, event="schedule")
    assert first_schedule.gap is not None
    assert first_schedule.scan is True

    after_two = [
        audit_run(50, "push", second_recovery + timedelta(minutes=10), conclusion=None, status="in_progress"),
        audit_run(40, "schedule", second_recovery, conclusion="failure"),
        *after_one[1:],
    ]
    two_receipts = v2_rollout.delivery(after_two, second_recovery + timedelta(minutes=10), 50)
    assert two_receipts.gap is None
    assert two_receipts.scan is False


def test_recovering_schedule_suppresses_push_and_burst_across_receipts():
    t0 = NOW - timedelta(hours=10)
    old = audit_run(1, "schedule", t0 - timedelta(hours=13), conclusion="success")
    first_push_at = t0 - timedelta(minutes=10)
    first_push = audit_run(10, "push", first_push_at, conclusion=None, status="in_progress")
    assert v2_rollout.delivery([first_push, old], first_push_at, 10).scan is True

    after_recovery_push_at = t0 + timedelta(minutes=5)
    after_recovery = [
        audit_run(30, "push", after_recovery_push_at, conclusion=None, status="in_progress"),
        audit_run(20, "schedule", t0, conclusion="failure"),
        audit_run(10, "push", first_push_at, conclusion="failure"),
        old,
    ]
    decision = v2_rollout.delivery(after_recovery, after_recovery_push_at, 30)
    assert decision.gap is not None
    assert decision.scan is False

    first_ever_schedule = audit_run(40, "schedule", t0, conclusion="success")
    early_push_at = t0 + timedelta(hours=1)
    assert (
        v2_rollout.delivery(
            [audit_run(41, "push", early_push_at, conclusion=None, status="in_progress"), first_ever_schedule],
            early_push_at,
            41,
        ).scan
        is False
    )
    overdue_push_at = t0 + v2_rollout.INTERVAL + v2_rollout.GRACE + timedelta(minutes=5)
    overdue_decision = v2_rollout.delivery(
        [
            audit_run(42, "push", overdue_push_at, conclusion=None, status="in_progress"),
            audit_run(41, "push", early_push_at, conclusion="success"),
            first_ever_schedule,
        ],
        overdue_push_at,
        42,
    )
    assert overdue_decision.gap is not None
    assert overdue_decision.scan is True

    boundary = t0 + v2_rollout.INTERVAL + v2_rollout.GRACE
    straddle_created = boundary - timedelta(seconds=10)
    straddle_now = boundary + timedelta(seconds=10)
    straddle_push = audit_run(43, "push", straddle_created, conclusion=None, status="in_progress")
    assert v2_rollout.delivery([straddle_push, first_ever_schedule], straddle_now, 43).scan is False
    post_boundary_at = boundary + timedelta(seconds=20)
    post_boundary = [
        audit_run(44, "push", post_boundary_at, conclusion=None, status="in_progress"),
        audit_run(43, "push", straddle_created, conclusion="success"),
        first_ever_schedule,
    ]
    assert v2_rollout.delivery(post_boundary, post_boundary_at, 44).scan is True

    history = [old]
    schedule_times = [t0, t0 + timedelta(hours=2), t0 + timedelta(hours=4)]
    next_schedule = 0
    push_scans: list[datetime] = []
    run_id = 100
    for step in range(21):
        at = t0 - timedelta(minutes=15) + timedelta(minutes=15 * step)
        while next_schedule < len(schedule_times) and schedule_times[next_schedule] <= at:
            run_id += 1
            history.insert(0, audit_run(run_id, "schedule", schedule_times[next_schedule], conclusion="failure"))
            next_schedule += 1
        run_id += 1
        current = audit_run(run_id, "push", at, conclusion=None, status="in_progress")
        res = v2_rollout.delivery([current, *history], at, run_id)
        if res.scan:
            push_scans.append(at)
            prior_schedules = [s for s in schedule_times if s <= at]
            if prior_schedules:
                assert at - prior_schedules[-1] > v2_rollout.INTERVAL + v2_rollout.GRACE
        history.insert(0, audit_run(run_id, "push", at, conclusion="failure" if res.scan else "success"))

    assert len(push_scans) == 3
    for earlier, later in zip(push_scans, push_scans[1:]):
        assert later - earlier >= v2_rollout.INTERVAL


def test_decide_writes_output_and_skips_schedule_lookup(monkeypatch, tmp_path):
    output = tmp_path / "gh_output.txt"
    called = False

    def fail_read(_path: str):
        nonlocal called
        called = True
        raise AssertionError("schedule/dispatch decide should not call _read")

    monkeypatch.setattr(v2_rollout, "_read", fail_read)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    assert v2_rollout.main(["decide"]) == 0
    assert not called
    assert output.read_text(encoding="utf-8").splitlines()[-1] == "scan=true"

    fresh_history = [
        audit_run(30, "push", NOW, conclusion=None, status="in_progress"),
        audit_run(20, "schedule", NOW - timedelta(hours=1)),
        audit_run(10, "schedule", NOW - timedelta(hours=2)),
    ]
    monkeypatch.setattr(v2_rollout, "_read", lambda _path: {"workflow_runs": fresh_history})
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_RUN_ID", "30")
    assert v2_rollout.decide(now=NOW) == 0
    assert output.read_text(encoding="utf-8").splitlines()[-1] == "scan=false"

    stale_history = [
        audit_run(31, "push", NOW, conclusion=None, status="in_progress"),
        audit_run(10, "schedule", NOW - timedelta(hours=12)),
    ]
    monkeypatch.setattr(v2_rollout, "_read", lambda _path: {"workflow_runs": stale_history})
    monkeypatch.setenv("GITHUB_RUN_ID", "31")
    assert v2_rollout.decide(now=NOW) == 0
    assert output.read_text(encoding="utf-8").splitlines()[-1] == "scan=true"


def report_fixture(rows, monkeypatch, tmp_path, event="schedule", *, broken_path=None, now=REPORT_TIME, pulls=()):
    output = tmp_path / "github_output.txt"
    history = [
        audit_run(30, event, now, conclusion=None, status="in_progress"),
        audit_run(20, "workflow_dispatch", now - timedelta(minutes=5)),
        audit_run(10, "schedule", now - timedelta(hours=1 if event == "schedule" else 12)),
    ]
    issues = [dict(item, number=num) for num, item in sorted(rows.items(), reverse=True)]

    def fake_read(path: str):
        if broken_path and path.startswith(broken_path):
            raise subprocess.CalledProcessError(1, ["gh", "api"])
        if path == v2_rollout.AUDIT_RUNS_PATH:
            return {"workflow_runs": history}
        if path.startswith("issues?"):
            return issues if path.endswith("&page=1") else []
        if path == "commits/main":
            return {"sha": "abcdef0"}
        if path.startswith("actions/workflows/main.yml/runs"):
            return {"workflow_runs": [dict(run("success", "abcdef0"), id=123)]}
        if path.startswith("pulls?state=closed"):
            return [{"number": 1234, "merged_at": (NOW - timedelta(minutes=55)).isoformat()}, *pulls]
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(v2_rollout, "_read", fake_read)
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "maxharris1/factory")
    monkeypatch.setenv("GITHUB_RUN_ID", "30")
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    return output


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch", "push"])
def test_report_prints_gap_run_link_and_completion(rows, monkeypatch, capsys, tmp_path, event):
    rows[5402] = dict(
        issue(body=f"Fixes #{START}"), created_at=STALE, updated_at=STALE, pull_request={"merged_at": None}
    )
    output = report_fixture(rows, monkeypatch, tmp_path, event)
    assert v2_rollout.decide(now=REPORT_TIME) == 0
    assert capsys.readouterr().out == "scan=true\n"
    assert v2_rollout.report(now=REPORT_TIME) == 0
    summary = capsys.readouterr().out
    assert "## Factory V2 at 2026-12-14 00:17 UTC" in summary
    assert "Run: https://github.com/maxharris1/factory/actions/runs/30" in summary
    assert "Original issues closed 0/110" in summary
    assert "## Factory V2 flow 2026-12-13 23:00–00:00 UTC" in summary
    assert "Main `abcdef0`: CI success ([run](https://github.com/maxharris1/factory/actions/runs/123))" in summary
    assert "All-repo merges 1: [#1234]" in summary
    inspect = summary.split("### Inspect", 1)[1].split("## Factory V2 flow", 1)[0]
    if event != "schedule":
        assert inspect.strip().startswith("- Scheduled audit missing:")
        assert "~12 slots missed" in inspect
    assert "PR #5402 quiet" in inspect
    count = 1 if event == "schedule" else 2
    assert summary.endswith(f"Report completed with {count} exceptions.\n")
    assert output.read_text().splitlines()[-1] == f"exceptions={count}"


def test_report_without_exceptions(rows, monkeypatch, capsys, tmp_path):
    output = report_fixture(rows, monkeypatch, tmp_path)
    assert v2_rollout.report(now=REPORT_TIME) == 0
    assert "Report completed with 0 exceptions." in capsys.readouterr().out
    assert output.read_text() == "exceptions=0\n"


@pytest.mark.parametrize("broken_path", [v2_rollout.AUDIT_RUNS_PATH, "pulls?"])
def test_report_api_failure_never_signals_completion(rows, monkeypatch, capsys, tmp_path, broken_path):
    output = report_fixture(rows, monkeypatch, tmp_path, broken_path=broken_path)
    with pytest.raises(subprocess.CalledProcessError):
        v2_rollout.report(now=REPORT_TIME)
    assert capsys.readouterr().out == ""
    assert not output.exists()


def test_startup_paths_and_shared_split_child_cohort(rows, monkeypatch, capsys, tmp_path):
    proc = subprocess.run(
        [sys.executable, "-S", "scripts/v2_rollout.py", "decide"],
        cwd=Path(__file__).resolve().parents[1],
        env={"GITHUB_EVENT_NAME": "workflow_dispatch", "PYTHONPATH": ""},
        check=True,
        capture_output=True,
        text=True,
    )
    assert proc.stdout == "scan=true\n"

    rows[5400] = issue("priority:p1", "factory:ready", body=f"Split from #{START}")
    rows[5401] = dict(
        issue(body="Fixes #5400"),
        state="closed",
        created_at=(NOW - timedelta(minutes=55)).isoformat(),
        pull_request={"merged_at": (NOW - timedelta(minutes=5)).isoformat()},
    )
    report_fixture(rows, monkeypatch, tmp_path)
    assert v2_rollout.report(now=REPORT_TIME) == 0
    rollout, movement = capsys.readouterr().out.split("## Factory V2 flow")
    assert "Split children 1 | merged PRs 1 | open PRs 0" in rollout
    assert "#5400 missing cohort label." in rollout.split("### Inspect")[1]
    assert "V2 starts 1: [#5401]" in movement
    assert "V2 merges 1: [#5401]" in movement


def routing_pr(source: int, updated: datetime, *, created: str = STALE, merged: datetime | None = None, **extra) -> dict:
    row = dict(
        issue("orch:state/review", body=f"Fixes #{source}"),
        created_at=created,
        updated_at=updated.isoformat(),
        pull_request={"merged_at": merged.isoformat() if merged else None},
    )
    return dict(row, state="closed" if merged else "open", **extra)


def stale_sections(summary: str) -> tuple[str, list[str]]:
    inspect = summary.split("### Inspect", 1)[1].split("## Factory V2 flow", 1)[0]
    stale = summary.split("### Stale handoffs over two hours", 1)[1].split("###", 1)[0]
    return inspect, [line for line in stale.splitlines() if line]


def test_report_uses_observation_time_for_stale_handoffs_and_boundary(rows, monkeypatch, capsys, tmp_path):
    rows[5321] = issue("priority:p1", "factory:ready", "factory:v2")
    rows[5322] = issue("priority:p1", "factory:ready", "factory:v2")
    rows[6321] = routing_pr(5321, NOW - timedelta(hours=1, minutes=50))
    rows[6322] = routing_pr(5322, REPORT_TIME - timedelta(hours=2))
    report_fixture(rows, monkeypatch, tmp_path)
    assert v2_rollout.report(now=REPORT_TIME) == 0
    summary = capsys.readouterr().out
    inspect, stale = stale_sections(summary)
    url = "https://github.com/maxharris1/factory/pull/"
    assert "PR #6321 quiet for over two hours" in inspect
    assert stale == [f"- [#6321]({url}6321) for #5321 quiet 2h, holds no routing work"]
    assert "#6322" not in inspect
    assert f"- Active 2: #5321 [#6321]({url}6321), #5322 [#6322]({url}6322)" in summary


def test_report_late_hour_fallback_scan_aligns_stale_handoffs_and_keeps_hour_window(rows, monkeypatch, capsys, tmp_path):
    now = NOW.replace(minute=55, microsecond=250000)
    marker = "<script>$(curl evil)</script>"
    for number in range(5321, 5325):
        rows[number] = issue("priority:p1", "factory:ready", "factory:v2")
    rows[5321]["body"] = marker
    rows[6321] = routing_pr(
        5321,
        NOW - timedelta(hours=1, minutes=20),
        title=f"#5321: {marker}",
        body=f"Fixes #5321\n{marker}",
        labels=[{"name": "orch:state/review"}, {"name": marker}],
    )
    rows[6322] = routing_pr(5322, now - timedelta(hours=2))
    after = (NOW + timedelta(minutes=5)).isoformat()
    rows[6323] = routing_pr(5323, NOW + timedelta(minutes=10), created=after)
    rows[6324] = routing_pr(5324, NOW + timedelta(minutes=10), created=after, merged=NOW + timedelta(minutes=10))
    inside = (NOW - timedelta(minutes=30)).isoformat()
    rows[6325] = routing_pr(5324, NOW - timedelta(minutes=15), created=inside, merged=NOW - timedelta(minutes=15))
    late = {"number": 1300, "merged_at": (NOW + timedelta(minutes=12)).isoformat()}
    report_fixture(rows, monkeypatch, tmp_path, "push", now=now, pulls=[late])
    assert v2_rollout.report(now=now) == 0
    summary = capsys.readouterr().out
    inspect, stale = stale_sections(summary)
    url = "https://github.com/maxharris1/factory/pull/"
    assert "PR #6321 quiet for over two hours" in inspect
    assert stale == [f"- [#6321]({url}6321) for #5321 quiet 2h, holds no routing work"]
    assert "#6322" not in inspect and "#6323" not in inspect
    assert f"#5321 [#6321]({url}6321)" in summary.split("- Active", 1)[1].splitlines()[0]
    assert "## Factory V2 flow 2026-12-13 23:00–00:00 UTC" in summary
    assert f"- V2 starts 1: [#6325]({url}6325)\n" in summary
    assert f"- V2 merges 1: [#6325]({url}6325)\n" in summary
    assert f"- All-repo merges 2: [#1234]({url}1234), [#6325]({url}6325)\n" in summary
    assert "curl" not in summary and "script" not in summary


def test_workflow_separates_report_from_exception_flag():
    workflow_path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "v2-rollout.yml"
    data = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    triggers = data[True] if True in data else data["on"]
    assert "workflow_dispatch" in triggers
    assert triggers["schedule"] == [{"cron": "17 * * * *"}]
    assert triggers["push"] == {"branches": ["main"]}
    assert data["permissions"] == {
        "actions": "read",
        "contents": "read",
        "issues": "read",
        "pull-requests": "read",
    }
    concurrency = data["concurrency"]
    assert concurrency["cancel-in-progress"] is False
    assert "push" in concurrency["group"] and "github.run_id" in concurrency["group"]

    inspect = data["jobs"]["inspect"]
    assert inspect["if"] == "github.repository == 'maxharris1/factory' && github.ref == 'refs/heads/main'"
    steps = inspect["steps"]
    assert not any("gh issue" in str(step) or "gh pr" in str(step) for step in steps)
    decide_idx = next(i for i, step in enumerate(steps) if step.get("id") == "decide")
    uv_idx = next(i for i, step in enumerate(steps) if "setup-uv" in step.get("uses", ""))
    install_idx = next(i for i, step in enumerate(steps) if "uv pip install" in step.get("run", ""))
    report_idx = next(i for i, step in enumerate(steps) if step.get("id") == "report")
    flag_idx = next(i for i, step in enumerate(steps) if step.get("name") == "Flag report exceptions")

    assert decide_idx < uv_idx < install_idx < report_idx < flag_idx
    assert "python3 scripts/v2_rollout.py decide" in steps[decide_idx]["run"]
    for idx in (uv_idx, install_idx, report_idx):
        assert steps[idx]["if"] == "steps.decide.outputs.scan == 'true'"
    assert "scripts/v2_rollout.py report" in steps[report_idx]["run"]

    assert 'tee -a "$GITHUB_STEP_SUMMARY"' in steps[report_idx]["run"]
    assert "set -o pipefail" in steps[report_idx]["run"]
    assert "exit 1" in steps[flag_idx]["run"]
    exception_steps = [step for step in steps if "exceptions" in str(step.get("if", ""))]
    assert exception_steps == [steps[flag_idx]]
    assert "steps.decide.outputs.scan == 'true'" in steps[flag_idx]["if"]
    assert "steps.report.outputs.exceptions != '0'" in steps[flag_idx]["if"]
