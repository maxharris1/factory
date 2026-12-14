from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from scripts import v2_rollout
from scripts.v2_rollout import CARRY, LAST_ORIGINAL, START, assess

NOW = datetime(2026, 12, 14, tzinfo=timezone.utc)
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


def test_missed_slots_with_fresh_manual_run_still_scans_on_main_push():
    history = [
        audit_run(30, "push", NOW, conclusion=None, status="in_progress"),
        audit_run(20, "workflow_dispatch", NOW - timedelta(minutes=5), conclusion="failure"),
        audit_run(10, "schedule", NOW - timedelta(hours=12), conclusion="success"),
    ]
    result = v2_rollout.delivery(history, NOW, 30)
    assert result.scan is True
    assert result.gap is not None
    assert "~6 slots missed" in result.gap


def test_fresh_schedule_suppresses_push_scan():
    history = [
        audit_run(30, "push", NOW, conclusion=None, status="in_progress"),
        audit_run(20, "schedule", NOW - timedelta(hours=1), conclusion="success"),
        audit_run(10, "schedule", NOW - timedelta(hours=3), conclusion="success"),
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
    offsets = [timedelta(minutes=5 * i) for i in range(8)] + [timedelta(hours=2, minutes=5)]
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
    r1 = NOW - timedelta(hours=5)
    r0 = NOW - timedelta(hours=3)
    history = [
        audit_run(40, "push", NOW, conclusion=None, status="in_progress"),
        audit_run(30, "push", r0 + timedelta(hours=2), conclusion="success"),
        audit_run(20, "schedule", r0, conclusion="success"),
        audit_run(10, "schedule", r1, conclusion="success"),
    ]
    result = v2_rollout.delivery(history, NOW, 40)
    assert result.gap is not None
    assert result.scan is True


def test_two_successive_receipts_clear_gap():
    prior = NOW - timedelta(hours=14)
    first_recovery = NOW - timedelta(hours=2)
    second_recovery = NOW

    after_one = [
        audit_run(30, "push", first_recovery + timedelta(minutes=10), conclusion=None, status="in_progress"),
        audit_run(20, "schedule", first_recovery, conclusion="failure"),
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
        audit_run(20, "schedule", first_recovery, conclusion="failure"),
        audit_run(10, "schedule", prior, conclusion="success"),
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
    schedule_times = [t0, t0 + timedelta(hours=4), t0 + timedelta(hours=8)]
    next_schedule = 0
    push_scans: list[datetime] = []
    run_id = 100
    for step in range(41):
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


def test_decide_writes_output_and_stays_stdlib_only(monkeypatch, tmp_path):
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
        audit_run(10, "schedule", NOW - timedelta(hours=3)),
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

    probe = (
        "import sys; sys.modules['markdown_it'] = None; "
        "from scripts import v2_rollout; "
        "assert 'lib.followups' not in sys.modules; "
        "assert v2_rollout.main(['decide']) == 0"
    )
    env = {"PATH": "", "GITHUB_EVENT_NAME": "workflow_dispatch"}
    proc = subprocess.run([sys.executable, "-c", probe], cwd=Path(__file__).resolve().parents[1], env=env, check=False)
    assert proc.returncode == 0


def test_report_prints_gap_run_link_and_completion(rows, monkeypatch, capsys, tmp_path):
    output = tmp_path / "github_output.txt"
    issues = [dict(item, number=num) for num, item in sorted(rows.items(), reverse=True)]
    issues.append(
        dict(
            issue(body=f"Fixes #{START}"),
            number=5402,
            updated_at=STALE,
            pull_request={"merged_at": None},
        )
    )
    audit_history = [
        audit_run(49302189470, "push", NOW, conclusion=None, status="in_progress"),
        audit_run(49302189400, "workflow_dispatch", NOW - timedelta(minutes=5), conclusion="failure"),
        audit_run(49302189300, "schedule", NOW - timedelta(hours=12), conclusion="success"),
    ]

    def fake_read(path: str):
        if path.startswith("actions/workflows/v2-rollout.yml/runs"):
            return {"workflow_runs": audit_history}
        if path.startswith("issues?"):
            return issues if "page=1" in path else []
        if path == "commits/main":
            return {"sha": "current"}
        if path.startswith("actions/workflows/main.yml/runs"):
            return {"workflow_runs": [run("success")]}
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(v2_rollout, "_read", fake_read)
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "maxharris1/factory")
    monkeypatch.setenv("GITHUB_RUN_ID", "49302189470")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    code = v2_rollout.report(now=NOW)
    assert code == 0
    summary = capsys.readouterr().out
    assert "Run: https://github.com/maxharris1/factory/actions/runs/49302189470" in summary
    inspect_lines = [line for line in summary.split("### Inspect", 1)[1].splitlines() if line.startswith("- ")]
    assert inspect_lines[0].startswith("- Scheduled audit missing:")
    assert "~6 slots missed" in inspect_lines[0]
    assert any("PR #5402 quiet" in line for line in inspect_lines[1:])
    assert "Report completed with 2 exceptions." in summary
    assert output.read_text(encoding="utf-8").splitlines()[-1] == "exceptions=2"

    clean_output = tmp_path / "clean_output.txt"
    clean_issues = [dict(item, number=num) for num, item in sorted(rows.items(), reverse=True)]
    healthy_history = [
        audit_run(49302189480, "schedule", NOW),
        audit_run(49302189479, "schedule", NOW - timedelta(hours=2)),
    ]

    def fake_clean_read(path: str):
        if path.startswith("actions/workflows/v2-rollout.yml/runs"):
            return {"workflow_runs": healthy_history}
        if path.startswith("issues?"):
            return clean_issues if "page=1" in path else []
        if path == "commits/main":
            return {"sha": "current"}
        if path.startswith("actions/workflows/main.yml/runs"):
            return {"workflow_runs": [run("success")]}
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(v2_rollout, "_read", fake_clean_read)
    monkeypatch.setenv("GITHUB_OUTPUT", str(clean_output))
    monkeypatch.setenv("GITHUB_RUN_ID", "49302189480")
    assert v2_rollout.report(now=NOW) == 0
    clean_summary = capsys.readouterr().out
    assert "Report completed with 0 exceptions." in clean_summary
    assert clean_output.read_text(encoding="utf-8").splitlines()[-1] == "exceptions=0"

    infra_output = tmp_path / "infra_output.txt"

    def broken_read(_path: str):
        raise subprocess.CalledProcessError(1, ["gh", "api"])

    monkeypatch.setattr(v2_rollout, "_read", broken_read)
    monkeypatch.setenv("GITHUB_OUTPUT", str(infra_output))
    with pytest.raises(subprocess.CalledProcessError):
        v2_rollout.report(now=NOW)
    assert "Report completed" not in capsys.readouterr().out
    assert not infra_output.exists()


def test_workflow_separates_report_from_exception_flag():
    workflow_path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "v2-rollout.yml"
    data = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    triggers = data[True] if True in data else data["on"]
    assert "workflow_dispatch" in triggers
    assert triggers["schedule"] == [{"cron": "17 */2 * * *"}]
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

    steps = data["jobs"]["inspect"]["steps"]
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

    exception_steps = [step for step in steps if "exceptions" in str(step.get("if", ""))]
    assert exception_steps == [steps[flag_idx]]
    assert "steps.decide.outputs.scan == 'true'" in steps[flag_idx]["if"]
    assert "steps.report.outputs.exceptions != '0'" in steps[flag_idx]["if"]
