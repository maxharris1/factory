from datetime import datetime, timedelta, timezone
from itertools import product
import json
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


@pytest.mark.parametrize("seconds", [30, 60])
def test_dense_pushes_do_not_hide_fresh_receipt_or_repeat_fallback(monkeypatch, capsys, seconds):
    receipt = NOW.replace(minute=7)
    history = [audit_run(0, "schedule", receipt)]

    stamps = [receipt + timedelta(seconds=i * seconds) for i in range(1, 6 * 3600 // seconds + 1)]
    scans = _replay_decide(monkeypatch, capsys, history, stamps)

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


def recorded_run(
    run_id: int,
    *,
    event: str = "push",
    created_at: str = "2026-12-15T16:32:15Z",
    run_started_at: str | None = None,
    attempt: int = 1,
    status: str = "completed",
    conclusion: str | None = "failure",
    head_branch: str = "main",
    path: str = ".github/workflows/v2-rollout.yml",
    repo: str = "maxharris1/factory",
) -> dict:
    return {
        "id": run_id,
        "run_attempt": attempt,
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "head_branch": head_branch,
        "path": path,
        "created_at": created_at,
        "run_started_at": run_started_at or created_at,
        "repository": {"full_name": repo},
    }


def recorded_jobs(
    run_id: int,
    steps: list[tuple[str, str, str | None]],
    *,
    attempt: int = 1,
    status: str = "completed",
    conclusion: str | None = "failure",
    job_name: str = "inspect",
) -> dict:
    return {
        "total_count": 1,
        "jobs": [
            {
                "id": run_id * 10,
                "run_id": run_id,
                "run_attempt": attempt,
                "name": job_name,
                "status": status,
                "conclusion": conclusion,
                "steps": [
                    {"name": name, "status": step_status, "conclusion": step_conclusion, "number": idx}
                    for idx, (name, step_status, step_conclusion) in enumerate(steps, start=1)
                ],
            }
        ],
    }


COMPLETED_WITH_EXCEPTIONS_STEPS = [
    ("Set up job", "completed", "success"),
    ("Run actions/checkout@11d5960a326750d5838078e36cf38b85af677262", "completed", "success"),
    ("Decide whether to run fallback scan", "completed", "success"),
    ("Run astral-sh/setup-uv@68559e99cc807c1eb7e9238fd43a15bba460eec2", "completed", "success"),
    ("Run uv pip install --require-hashes -r requirements.lock", "completed", "success"),
    ("Report queue and main integration exceptions", "completed", "success"),
    ("Flag report exceptions", "completed", "failure"),
    ("Complete job", "completed", "success"),
]

SKIPPED_STEPS = [
    ("Set up job", "completed", "success"),
    ("Run actions/checkout@11d5960a326750d5838078e36cf38b85af677262", "completed", "success"),
    ("Decide whether to run fallback scan", "completed", "success"),
    ("Run astral-sh/setup-uv@68559e99cc807c1eb7e9238fd43a15bba460eec2", "completed", "skipped"),
    ("Run uv pip install --require-hashes -r requirements.lock", "completed", "skipped"),
    ("Report queue and main integration exceptions", "completed", "skipped"),
    ("Flag report exceptions", "completed", "skipped"),
    ("Complete job", "completed", "success"),
]


def test_outcome_classifies_recorded_runs():
    push_completed = recorded_run(49590489326, event="push", created_at="2026-12-15T16:32:15Z", conclusion="failure")
    push_jobs = recorded_jobs(49590489326, COMPLETED_WITH_EXCEPTIONS_STEPS, conclusion="failure")
    assert v2_rollout.outcome(push_completed, push_jobs) == "completed"

    sched_completed = recorded_run(
        49569840381, event="schedule", created_at="2026-12-15T14:59:22Z", conclusion="failure"
    )
    sched_jobs = recorded_jobs(49569840381, COMPLETED_WITH_EXCEPTIONS_STEPS, conclusion="failure")
    assert v2_rollout.outcome(sched_completed, sched_jobs) == "completed"

    push_skipped = recorded_run(49589772702, event="push", created_at="2026-12-15T16:29:01Z", conclusion="success")
    skipped_jobs = recorded_jobs(49589772702, SKIPPED_STEPS, conclusion="success")
    assert v2_rollout.outcome(push_skipped, skipped_jobs) == "skipped"

    checkout_failed_steps = [
        ("Set up job", "completed", "success"),
        ("Run actions/checkout@11d5960a326750d5838078e36cf38b85af677262", "completed", "failure"),
        ("Decide whether to run fallback scan", "completed", "skipped"),
        ("Report queue and main integration exceptions", "completed", "skipped"),
    ]
    assert v2_rollout.outcome(push_completed, recorded_jobs(49590489326, checkout_failed_steps)) == "setup_failed"

    uv_failed_steps = [
        ("Set up job", "completed", "success"),
        ("Decide whether to run fallback scan", "completed", "success"),
        ("Run astral-sh/setup-uv@68559e99cc807c1eb7e9238fd43a15bba460eec2", "completed", "failure"),
        ("Run uv pip install --require-hashes -r requirements.lock", "completed", "skipped"),
        ("Report queue and main integration exceptions", "completed", "skipped"),
    ]
    assert v2_rollout.outcome(push_completed, recorded_jobs(49590489326, uv_failed_steps)) == "setup_failed"

    cancelled_run = recorded_run(49590489326, conclusion="cancelled")
    report_cancelled_steps = [
        ("Decide whether to run fallback scan", "completed", "success"),
        ("Report queue and main integration exceptions", "completed", "cancelled"),
    ]
    assert (
        v2_rollout.outcome(cancelled_run, recorded_jobs(49590489326, report_cancelled_steps, conclusion="cancelled"))
        == "cancelled"
    )
    assert (
        v2_rollout.outcome(cancelled_run, recorded_jobs(49590489326, SKIPPED_STEPS, conclusion="cancelled"))
        == "cancelled"
    )
    assert v2_rollout.outcome(cancelled_run, recorded_jobs(49590489326, [], conclusion="cancelled")) == "cancelled"

    report_failed_steps = [
        ("Decide whether to run fallback scan", "completed", "success"),
        ("Report queue and main integration exceptions", "completed", "failure"),
        ("Flag report exceptions", "completed", "skipped"),
    ]
    assert v2_rollout.outcome(push_completed, recorded_jobs(49590489326, report_failed_steps)) == "report_failed"

    pending_run = recorded_run(49590489326, status="in_progress", conclusion=None)
    pending_job = recorded_jobs(
        49590489326,
        [("Report queue and main integration exceptions", "in_progress", None)],
        status="in_progress",
        conclusion=None,
    )
    assert v2_rollout.outcome(pending_run, pending_job) == "pending"
    assert (
        v2_rollout.outcome(
            push_completed,
            recorded_jobs(
                49590489326,
                [("Report queue and main integration exceptions", "in_progress", None)],
                status="completed",
                conclusion=None,
            ),
        )
        == "pending"
    )


@pytest.mark.parametrize(
    ("run_overrides", "jobs_overrides"),
    [
        ({"repo": "other/factory"}, {}),
        ({"path": ".github/workflows/main.yml"}, {}),
        ({"head_branch": "feature/other"}, {}),
        ({}, {"run_id": 999999}),
        ({"attempt": 2}, {"attempt": 1}),
        ({}, {"job_name": "other"}),
        ({}, {"steps": [("Decide whether to run fallback scan", "completed", "success")]}),
    ],
    ids=[
        "wrong-repo",
        "wrong-workflow-path",
        "non-main-branch",
        "wrong-run-id",
        "stale-attempt",
        "missing-inspect-job",
        "missing-report-step",
    ],
)
def test_outcome_rejects_unbound_evidence(run_overrides, jobs_overrides):
    run_row = recorded_run(49590489326, **run_overrides)
    jobs_payload = recorded_jobs(
        jobs_overrides.get("run_id", 49590489326),
        jobs_overrides.get("steps", COMPLETED_WITH_EXCEPTIONS_STEPS),
        attempt=jobs_overrides.get("attempt", 1),
        job_name=jobs_overrides.get("job_name", "inspect"),
    )
    assert v2_rollout.outcome(run_row, jobs_payload) == "unbound"


def test_latest_receipt_skips_non_reports_and_binds_trigger_time(monkeypatch):
    self_created = datetime(2026, 12, 15, 16, 40, 0, tzinfo=timezone.utc)
    r_completed = recorded_run(
        49590489326,
        created_at="2026-12-15T16:32:15Z",
        run_started_at="2026-12-15T16:35:00Z",
        conclusion="failure",
    )
    r_setup_failed = recorded_run(49590489327, created_at="2026-12-15T16:34:00Z", conclusion="failure")
    r_skipped = recorded_run(49589772702, created_at="2026-12-15T16:36:00Z", conclusion="success")
    r_self = recorded_run(49590489399, created_at="2026-12-15T16:40:00Z", status="in_progress", conclusion=None)

    setup_failed_steps = [
        ("Decide whether to run fallback scan", "completed", "success"),
        ("Run astral-sh/setup-uv@68559e99cc807c1eb7e9238fd43a15bba460eec2", "completed", "failure"),
        ("Report queue and main integration exceptions", "completed", "skipped"),
    ]
    payloads = {
        "actions/runs/49589772702/attempts/1/jobs": recorded_jobs(49589772702, SKIPPED_STEPS, conclusion="success"),
        "actions/runs/49590489327/attempts/1/jobs": recorded_jobs(49590489327, setup_failed_steps),
        "actions/runs/49590489326/attempts/1/jobs": recorded_jobs(49590489326, COMPLETED_WITH_EXCEPTIONS_STEPS),
    }
    monkeypatch.setattr(v2_rollout, "_read", payloads.__getitem__)

    lookup = v2_rollout.latest_receipt(
        [r_self, r_skipped, r_setup_failed, r_completed], self_created, 49590489399, complete=True
    )
    assert lookup.reads == 3
    assert lookup.uncertainty is None
    assert lookup.receipt == v2_rollout.Receipt(
        run_id=49590489326,
        attempt=1,
        event="push",
        created=datetime(2026, 12, 15, 16, 32, 15, tzinfo=timezone.utc),
        exceptions=True,
    )


def test_latest_receipt_orders_out_of_order_and_duplicate_rows(monkeypatch):
    same_second = "2026-12-15T16:32:15Z"
    self_created = datetime(2026, 12, 15, 16, 32, 15, tzinfo=timezone.utc)
    older_id = recorded_run(100, created_at=same_second, conclusion="success")
    newer_id = recorded_run(150, created_at=same_second, attempt=2, conclusion="success")
    newer_id_dup_old = recorded_run(150, created_at=same_second, attempt=1, conclusion="failure")
    later_id = recorded_run(250, created_at=same_second, conclusion="success")
    self_row = recorded_run(200, created_at=same_second, status="in_progress", conclusion=None)
    sched_row = recorded_run(190, event="schedule", created_at="2026-12-15T16:32:14Z", conclusion="failure")

    clean_steps = [
        ("Decide whether to run fallback scan", "completed", "success"),
        ("Report queue and main integration exceptions", "completed", "success"),
        ("Flag report exceptions", "completed", "skipped"),
    ]
    probed: list[str] = []

    def fake_read(path: str):
        probed.append(path)
        if path == "actions/runs/150/attempts/2/jobs":
            return recorded_jobs(150, clean_steps, attempt=2, conclusion="success")
        raise AssertionError(f"unexpected probe: {path}")

    monkeypatch.setattr(v2_rollout, "_read", fake_read)
    shuffled = [older_id, later_id, newer_id_dup_old, sched_row, self_row, newer_id, older_id]
    lookup = v2_rollout.latest_receipt(shuffled, self_created, 200, complete=True)

    assert probed == ["actions/runs/150/attempts/2/jobs"]
    assert lookup.reads == 1
    assert lookup.uncertainty is None
    assert lookup.receipt == v2_rollout.Receipt(
        run_id=150,
        attempt=2,
        event="push",
        created=self_created,
        exceptions=False,
    )


@pytest.mark.parametrize(
    "failure_mode", ["called_process_error", "timeout", "bad_json", "missing_jobs", "stale_attempt"]
)
def test_latest_receipt_stale_or_unreadable_newer_run_is_uncertain(monkeypatch, failure_mode):
    self_created = datetime(2026, 12, 15, 16, 40, 0, tzinfo=timezone.utc)
    newer = recorded_run(302, created_at="2026-12-15T16:35:00Z", attempt=2, conclusion="failure")
    older = recorded_run(301, created_at="2026-12-15T16:30:00Z", attempt=1, conclusion="failure")

    def fake_read(path: str):
        if path == "actions/runs/302/attempts/2/jobs":
            if failure_mode == "called_process_error":
                raise subprocess.CalledProcessError(1, ["gh", "api"])
            if failure_mode == "timeout":
                raise subprocess.TimeoutExpired(["gh", "api"], 40)
            if failure_mode == "bad_json":
                raise json.JSONDecodeError("bad", "{", 1)
            if failure_mode == "missing_jobs":
                return {"workflow_runs": []}
            return recorded_jobs(302, COMPLETED_WITH_EXCEPTIONS_STEPS, attempt=1)
        if path == "actions/runs/301/attempts/1/jobs":
            return recorded_jobs(301, COMPLETED_WITH_EXCEPTIONS_STEPS, attempt=1)
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(v2_rollout, "_read", fake_read)
    lookup = v2_rollout.latest_receipt([newer, older], self_created, 303, complete=True)
    assert lookup.reads == 2
    assert lookup.receipt is not None
    assert lookup.receipt.run_id == 301
    assert lookup.uncertainty is not None
    assert "302" in lookup.uncertainty


def test_latest_receipt_cold_start_and_truncated_absence(monkeypatch):
    self_created = datetime(2026, 12, 15, 16, 40, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(v2_rollout, "_read", lambda _path: (_ for _ in ()).throw(AssertionError("should not read")))

    cold = v2_rollout.latest_receipt([], self_created, 500, complete=True)
    assert cold == v2_rollout.Lookup(receipt=None, uncertainty=None, reads=0)

    truncated = v2_rollout.latest_receipt([], self_created, 500, complete=False)
    assert truncated.receipt is None
    assert truncated.reads == 0
    assert truncated.uncertainty is not None
    assert "visible" in truncated.uncertainty

    short_page = [recorded_run(1, created_at="2026-12-15T16:00:00Z")]
    monkeypatch.setattr(v2_rollout, "_read", lambda _path: {"workflow_runs": short_page})
    rows, complete = v2_rollout._audit_history()
    assert rows == short_page
    assert complete is True

    full_page = [
        recorded_run(
            200 + i,
            created_at=(self_created - timedelta(minutes=3 * i)).isoformat().replace("+00:00", "Z"),
        )
        for i in range(100)
    ]
    monkeypatch.setattr(v2_rollout, "_read", lambda _path: {"workflow_runs": full_page})
    rows, complete = v2_rollout._audit_history()
    assert len(rows) == 100
    assert complete is False


def test_latest_receipt_read_budget_is_constant(monkeypatch):
    self_created = datetime(2026, 12, 15, 16, 40, 0, tzinfo=timezone.utc)
    history = [
        recorded_run(
            1000 + i,
            created_at=(self_created - timedelta(minutes=500 - i)).isoformat().replace("+00:00", "Z"),
            conclusion="success",
        )
        for i in range(500)
    ]
    calls = 0

    def fake_read(path: str):
        nonlocal calls
        calls += 1
        run_id = int(path.split("/")[2])
        return recorded_jobs(run_id, SKIPPED_STEPS, conclusion="success")

    monkeypatch.setattr(v2_rollout, "_read", fake_read)
    lookup = v2_rollout.latest_receipt(history, self_created, 9999, complete=False)
    assert calls == v2_rollout.MAX_RECEIPT_PROBES
    assert lookup.reads == v2_rollout.MAX_RECEIPT_PROBES
    assert lookup.receipt is None
    assert lookup.uncertainty is not None
    assert str(v2_rollout.MAX_RECEIPT_PROBES) in lookup.uncertainty

    fail_calls = 0

    def failing_read(_path: str):
        nonlocal fail_calls
        fail_calls += 1
        raise subprocess.CalledProcessError(1, ["gh", "api"])

    monkeypatch.setattr(v2_rollout, "_read", failing_read)
    failed = v2_rollout.latest_receipt(history, self_created, 9999, complete=False)
    assert fail_calls == v2_rollout.MAX_RECEIPT_PROBES
    assert failed.reads == v2_rollout.MAX_RECEIPT_PROBES
    assert failed.receipt is None
    assert failed.uncertainty is not None


def test_decide_exposes_receipt_uncertainty_on_stderr_only(monkeypatch, capsys, tmp_path):
    output = tmp_path / "gh_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    now = datetime(2026, 12, 15, 16, 40, 0, tzinfo=timezone.utc)
    completed_push = recorded_run(49590489326, created_at="2026-12-15T16:32:15Z", conclusion="failure")
    current_push = recorded_run(49590489399, created_at="2026-12-15T16:40:00Z", status="in_progress", conclusion=None)
    stale_schedule = recorded_run(10, event="schedule", created_at="2026-12-15T12:00:00Z", conclusion="success")
    gap_history = [current_push, completed_push, stale_schedule]

    def read_with_receipt(path: str):
        if path == v2_rollout.AUDIT_RUNS_PATH:
            return {"workflow_runs": gap_history}
        if path == "actions/runs/49590489326/attempts/1/jobs":
            return recorded_jobs(49590489326, COMPLETED_WITH_EXCEPTIONS_STEPS)
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(v2_rollout, "_read", read_with_receipt)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_RUN_ID", "49590489399")
    assert v2_rollout.decide(now=now) == 0
    captured = capsys.readouterr()
    assert captured.out == "scan=false\n"
    assert output.read_text(encoding="utf-8").splitlines()[-1] == "scan=false"
    assert "receipt=49590489326/1 created=2026-12-15T16:32:15Z exceptions=true" in captured.err
    assert "uncertainty=" not in captured.err

    monkeypatch.setattr(v2_rollout, "_read", lambda _path: {"workflow_runs": gap_history})
    assert v2_rollout.decide(now=now) == 0
    captured = capsys.readouterr()
    assert captured.out == "scan=false\n"
    assert "uncertainty=" in captured.err

    healthy_schedule = recorded_run(20, event="schedule", created_at="2026-12-15T16:00:00Z", conclusion="success")
    healthy_prev = recorded_run(19, event="schedule", created_at="2026-12-15T15:00:00Z", conclusion="success")
    healthy_paths: list[str] = []

    def read_healthy(path: str):
        healthy_paths.append(path)
        assert path == v2_rollout.AUDIT_RUNS_PATH
        return {"workflow_runs": [current_push, completed_push, healthy_schedule, healthy_prev]}

    monkeypatch.setattr(v2_rollout, "_read", read_healthy)
    assert v2_rollout.decide(now=now) == 0
    captured = capsys.readouterr()
    assert captured.out == "scan=false\n"
    assert captured.err == ""
    assert healthy_paths == [v2_rollout.AUDIT_RUNS_PATH]

    recovering_paths: list[str] = []

    def read_recovering(path: str):
        recovering_paths.append(path)
        assert path == v2_rollout.AUDIT_RUNS_PATH
        return {"workflow_runs": [current_push, completed_push, healthy_schedule]}

    monkeypatch.setattr(v2_rollout, "_read", read_recovering)
    assert v2_rollout.decide(now=now) == 0
    captured = capsys.readouterr()
    assert captured.out == "scan=false\n"
    assert captured.err == ""
    assert recovering_paths == [v2_rollout.AUDIT_RUNS_PATH]

    for non_push in ("schedule", "workflow_dispatch"):
        monkeypatch.setattr(v2_rollout, "_read", lambda _path: (_ for _ in ()).throw(AssertionError("no reads")))
        monkeypatch.setenv("GITHUB_EVENT_NAME", non_push)
        assert v2_rollout.decide(now=now) == 0
        captured = capsys.readouterr()
        assert captured.out == "scan=true\n"
        assert captured.err == ""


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
    manual = audit_run(1, "workflow_dispatch", _at(0, 45))
    cancelled = [audit_run(2 + i, "push", _at(0, 44) - timedelta(minutes=i), "cancelled") for i in range(95)]
    return [manual, *cancelled]


def _replay_decide(
    monkeypatch, capsys, history, stamps, *, unreadable=False, completed=None, exceptions=True, reads=None
):
    completed = set() if completed is None else completed
    scans = []

    def read(path):
        if path.startswith(v2_rollout.AUDIT_RUNS_PATH):
            page = int(path.partition("&page=")[2] or "1")
            assert page == len(pages) + 1 and page <= 5
            pages.append(page)
            return {"workflow_runs": history[(page - 1) * 100 : page * 100]}
        prior = int(path.split("/")[2])
        assert path == f"actions/runs/{prior}/attempts/1/jobs"
        assert 1000 <= prior < run_id and prior not in probes
        probes.add(prior)
        assert len(probes) <= 3
        if unreadable:
            raise subprocess.CalledProcessError(1, ["gh", "api"])
        if prior in completed:
            if not exceptions:
                return recorded_jobs(prior, [(v2_rollout.REPORT_STEP, "completed", "success")], conclusion="success")
            return recorded_jobs(prior, COMPLETED_WITH_EXCEPTIONS_STEPS)
        return recorded_jobs(prior, SKIPPED_STEPS, conclusion="success")

    monkeypatch.setattr(v2_rollout, "_read", read)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    for run_id, at in enumerate(stamps, start=1000 + len(history)):
        pages = []
        probes = set()
        row = recorded_run(run_id, created_at=at.isoformat(), conclusion=None, status="in_progress")
        history.insert(0, row)
        monkeypatch.setenv("GITHUB_RUN_ID", str(run_id))
        assert v2_rollout.decide(at) == 0
        if reads is not None:
            reads.append((len(pages), len(probes)))
        captured = capsys.readouterr()
        if unreadable and probes:
            assert "uncertainty=" in captured.err
        output = captured.out
        assert output in ("scan=true\n", "scan=false\n")
        if output == "scan=true\n":
            scans.append(at)
            completed.add(run_id)
        row.update(status="completed", conclusion="failure" if exceptions and run_id in completed else "success")
    return scans


@pytest.mark.parametrize("start", [1, 3])
def test_sparse_pushes_respect_fallback_cooldown(monkeypatch, capsys, start):
    stamps = [_at(hour, minute) for hour in (start, start + 1) for minute in (46, 47)]
    history = _manual_tail() if start == 3 else []
    assert _replay_decide(monkeypatch, capsys, history, stamps) == stamps[::2]


@pytest.mark.parametrize("setup,report", [("failure", "skipped"), ("success", "failure"), ("success", "cancelled")])
def test_failed_report_leaves_slot_open(monkeypatch, capsys, setup, report):
    history = [recorded_run(100, created_at=_at(1, 46).isoformat())]
    steps = [("Set up job", "completed", setup), (v2_rollout.REPORT_STEP, "completed", report)]
    payloads = {
        v2_rollout.AUDIT_RUNS_PATH: {"workflow_runs": history},
        "actions/runs/100/attempts/1/jobs": recorded_jobs(100, steps),
    }
    monkeypatch.setattr(v2_rollout, "_read", payloads.__getitem__)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_RUN_ID", "101")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    assert v2_rollout.decide(_at(1, 47)) == 0
    assert capsys.readouterr().out == "scan=true\n"


def test_completed_receipt_resets_cooldown_even_when_replay_predicted_a_skip():
    earlier = recorded_run(10, created_at=_at(7, 46).isoformat())
    completed = recorded_run(11, created_at=_at(8, 3).isoformat())
    history = [completed, earlier]
    assert v2_rollout.delivery(history, _at(8, 47)).scan
    assert not v2_rollout.delivery(history, _at(8, 47), evidence={11: "completed"}).scan
    assert v2_rollout.delivery(history, _at(8, 48), evidence={11: "completed"}).scan


def _expected_scans(stamps):
    scans = []
    for at in stamps:
        slot_start = (at - timedelta(minutes=47)).replace(minute=47, second=0, microsecond=0)
        if not scans or (scans[-1] < slot_start and at - scans[-1] >= timedelta(minutes=45)):
            scans.append(at)
    return scans


def _read_cap_histories(monkeypatch, capsys, unreadable, reads):
    def replay(history, stamps, completed):
        return _replay_decide(
            monkeypatch,
            capsys,
            history,
            stamps,
            completed=completed,
            unreadable=unreadable,
            exceptions=False,
            reads=reads,
        )

    for first, tail in product([(1, 46), (2, 19)], [False, True]):
        history = _manual_tail() if tail else []
        completed = set()
        prefix = _read_cap_stamps(first, 0)[:-2]
        scans = replay(history, prefix, completed)
        for minute in range(1, 17):
            burst_history, burst_completed = history.copy(), completed.copy()
            shared = _read_cap_stamps(first, 44, burst_at=(8, minute))[:-2]
            before = scans + replay(burst_history, shared[len(prefix) :], burst_completed)
            for burst in range(44, 49):
                stamps = _read_cap_stamps(first, burst, burst_at=(8, minute))
                suffix = stamps[len(shared) :]
                actual = before + replay(burst_history.copy(), suffix, burst_completed.copy())
                yield (first, tail, minute, burst), stamps, actual


def _assert_read_budget(reads):
    pages, probes = zip(*reads)
    print(f"max_pages={max(pages)} max_probes={max(probes)} max_reads={max(map(sum, reads))}")
    assert 0 < max(pages) <= 5
    assert 0 < max(probes) <= 3


@pytest.mark.parametrize("unreadable", [False, True], ids=["delivered", "missing"])
def test_sweep_320(monkeypatch, capsys, unreadable):
    reads = []
    final_slot = _at(8, 47)
    eligible = misses = repeats = 0
    ineligible_scans = before_cooldown = earlier_extras = 0
    mismatches = []
    histories = _read_cap_histories(monkeypatch, capsys, unreadable, reads)
    for cases, (case, stamps, actual) in enumerate(histories, start=1):
        expected = _expected_scans(stamps)
        due = expected[-1] >= final_slot
        final = [at for at in actual if at >= final_slot]
        eligible += due
        misses += due and not final
        ineligible_scans += bool(final) and not due
        before_cooldown += due and bool(final) and final[0] < expected[-1]
        repeats += max(0, len(final) - 1)
        earlier_extras += sum(at < final_slot for at in set(actual) - set(expected))
        matches = set(expected).issubset(actual) if unreadable else actual == expected
        if not matches:
            mismatches.append((case, expected, actual))

    early = ineligible_scans + before_cooldown
    print(
        f"receipts={'missing' if unreadable else 'delivered'} {cases=} {eligible=} {misses=} {early=} {repeats=} "
        f"{ineligible_scans=} {before_cooldown=} {earlier_extras=}"
    )
    _assert_read_budget(reads)
    assert (cases, eligible) == (320, 108)
    assert misses == 0
    assert not mismatches, mismatches[:1]
    if unreadable:
        assert ineligible_scans <= 26 and before_cooldown <= 6
        assert repeats <= 14 and earlier_extras <= 4
    else:
        assert early == repeats == earlier_extras == 0


@pytest.mark.parametrize("first", [(1, 46), (2, 19)])
@pytest.mark.parametrize("tail", [False, True])
@pytest.mark.parametrize("shift", [None, (3, 2), (3, 4), (3, 8)])
def test_read_cap_keeps_one_eligible_scan_per_slot(monkeypatch, capsys, first, tail, shift):
    history = _manual_tail() if tail else []
    completed = set()
    prefix = _read_cap_stamps(first, 0, shift)[:-2]
    scans = _replay_decide(monkeypatch, capsys, history, prefix, completed=completed)
    cases = [(count, 3) for count in range(44, 49)] + [(47, 4), (47, 5)]
    for burst, minute in cases:
        stamps = _read_cap_stamps(first, burst, shift, burst_at=(8, minute))
        suffix = stamps[len(prefix) :]
        later = _replay_decide(monkeypatch, capsys, history.copy(), suffix, completed=completed.copy())
        assert scans + later == _expected_scans(stamps), (burst, minute)


@pytest.mark.parametrize("burst", [45, 46])
def test_earlier_0100_push_follows_evidence(monkeypatch, capsys, burst):
    stamps = [_at(1, 0), *_read_cap_stamps((1, 46), burst)]
    scans = _replay_decide(monkeypatch, capsys, [], stamps)
    assert scans == _expected_scans(stamps)
    assert scans[-2:] == [_at(8, 3), _at(8, 48)]


@pytest.mark.parametrize("minute,decision_minute", [(3, 47), (3, 48), (4, 47), (4, 48), (5, 47), (5, 48)])
def test_identical_reads_decide_from_independent_completion_evidence(monkeypatch, capsys, minute, decision_minute):
    original = _read_cap_stamps((1, 46), 46 if minute == 3 else 47, burst_at=(8, minute))
    other = [_at(1, 0), *original] if minute == 3 else [_at(2, 19), *original[1:]]
    now = _at(8, decision_minute)
    failed = _at(8, 47) if minute > 3 and decision_minute == 48 else None
    pages = []
    results = []
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_RUN_ID", "2000")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    for stamps in (original, other):
        expected = _expected_scans([at for at in stamps if at != failed])
        history = [
            recorded_run(2000 - i, created_at=at.isoformat(), conclusion="failure" if at == failed else "success")
            for i, at in enumerate(reversed(stamps[: stamps.index(now) + 1]))
        ]
        history[0].update(status="in_progress", conclusion=None)
        pages.append(history[:500])
        monkeypatch.setattr(v2_rollout, "_audit_history", lambda: (pages[-1], False))

        def read(path):
            prior = int(path.split("/")[2])
            assert path == f"actions/runs/{prior}/attempts/1/jobs"
            trigger = datetime.fromisoformat(history[2000 - prior]["created_at"])
            if trigger == failed:
                return recorded_jobs(prior, [("Set up job", "completed", "failure"), SKIPPED_STEPS[5]])
            steps = [(v2_rollout.REPORT_STEP, "completed", "success")] if trigger in expected else SKIPPED_STEPS
            return recorded_jobs(prior, steps, conclusion="success")

        monkeypatch.setattr(v2_rollout, "_read", read)
        assert v2_rollout.decide(now) == 0
        results.append(capsys.readouterr().out)
        assert results[-1] == ("scan=true\n" if now in expected else "scan=false\n")
    assert len(pages[0]) == 500 and pages[0] == pages[1]
    assert results[0] != results[1]


def test_dense_single_slot_burst_past_the_read_cap_scans_once(monkeypatch, capsys):
    stamps = [_at(7, 47) + timedelta(seconds=7 * i) for i in range(503)]
    assert _replay_decide(monkeypatch, capsys, [], stamps) == [_at(7, 47)]


@pytest.mark.parametrize(
    "start,seconds,count,exceptions",
    [
        ((7, 0), 7, 503, True),
        ((2, 0), 7, 503, True),
        ((2, 0), 7, 520, True),
        ((4, 0), 15, 700, True),
        ((7, 30), 7, 700, True),
        ((7, 30), 7, 900, True),
        ((7, 0), 7, 503, False),
        ((7, 10), 7, 520, False),
        ((4, 0), 15, 700, False),
        ((7, 0), 3, 800, False),
    ],
)
def test_dense_burst_across_slots_past_the_read_cap(monkeypatch, capsys, start, seconds, count, exceptions):
    stamps = [_at(*start) + timedelta(seconds=seconds * i) for i in range(count)]
    scans = _replay_decide(monkeypatch, capsys, [], stamps, exceptions=exceptions)
    assert scans == _expected_scans(stamps)


@pytest.mark.parametrize("unreadable", [False, True], ids=["delivered", "missing"])
def test_sustained_load_past_the_read_cap(monkeypatch, capsys, unreadable):
    stamps = [_at(7, 0) + timedelta(seconds=5 * i) for i in range(1200)]
    reads = []
    scans = _replay_decide(monkeypatch, capsys, [], stamps, exceptions=False, unreadable=unreadable, reads=reads)
    assert scans == _expected_scans(stamps)
    assert len(reads) == len(stamps)
    print(f"receipts={'missing' if unreadable else 'delivered'} pushes={len(stamps)}")
    _assert_read_budget(reads)


def test_dense_green_burst_with_hidden_slot_start_does_not_repeat(monkeypatch, capsys):
    stamps = [_at(7, 30) + timedelta(seconds=7 * i) for i in range(900)]
    scans = _replay_decide(monkeypatch, capsys, [], stamps, exceptions=False)
    assert scans[:2] == [_at(7, 30), _at(8, 15) + timedelta(seconds=2)]
    assert len(scans) == 3
    assert scans[-1] >= _at(8, 47)


def test_extra_0849_push_never_triggers_a_third_scan(monkeypatch, capsys):
    stamps = _read_cap_stamps((1, 46), 45) + [_at(8, 49)]
    assert _replay_decide(monkeypatch, capsys, [], stamps) == _expected_scans(stamps)


@pytest.mark.parametrize("burst", [44, 45, 46])
def test_unreadable_evidence_bounds_repeats_at_0849(monkeypatch, capsys, burst):
    stamps = _read_cap_stamps((1, 46), burst) + [_at(8, 49)]
    scans = _replay_decide(monkeypatch, capsys, [], stamps, unreadable=True)
    expected = _expected_scans(stamps)
    assert scans == expected or (burst in (45, 46) and scans == [*expected, _at(8, 48)])


@pytest.mark.parametrize("seconds", [2699, 2700])
def test_fallback_cooldown_uses_trigger_even_if_job_started_late(monkeypatch, capsys, seconds):
    trigger = _at(8, 3)
    previous = recorded_run(20, created_at=trigger.isoformat(), run_started_at=_at(8, 10).isoformat(), attempt=2)
    current = recorded_run(21, created_at=(trigger + timedelta(seconds=seconds)).isoformat())
    paths = []

    def read(path):
        paths.append(path)
        if path == v2_rollout.AUDIT_RUNS_PATH:
            return {"workflow_runs": [current, previous, dict(previous, run_attempt=1)]}
        assert path == "actions/runs/20/attempts/2/jobs"
        return recorded_jobs(20, COMPLETED_WITH_EXCEPTIONS_STEPS, attempt=2)

    monkeypatch.setattr(v2_rollout, "_read", read)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_RUN_ID", "21")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    assert v2_rollout.decide(_at(9, 0)) == 0
    if seconds == 2699:
        assert capsys.readouterr().out == "scan=false\n"
        assert len(paths) == 2
    else:
        assert capsys.readouterr().out == "scan=true\n"
        assert paths == [v2_rollout.AUDIT_RUNS_PATH]
