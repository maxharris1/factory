from datetime import datetime, timedelta, timezone

import pytest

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
