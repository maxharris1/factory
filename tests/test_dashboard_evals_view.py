from __future__ import annotations

import http.client
import importlib.util
import json
import os
import re
import threading
from collections.abc import Callable
from datetime import date, timedelta
from email.message import Message
from html import escape as html_escape, unescape as html_unescape
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import dashboard_cli, dashboard_evals
from lib.dashboard import EVALS, write_snapshot_pages
from lib.dashboard_evals import KEEP, METRIC_KEYS, collect_weekly, evals_json
from lib.dashboard_page import render_pages, render_static_assets
from lib.dashboard_pages import report as report_page
from lib.eval_report import build_metrics, render_metrics_json
from tests import dashboard_test_support as layout
from tests.dashboard_test_support import (
    GOOD,
    POLLING,
    SINCE,
    UNTIL,
    _run_page,
    evals_report as report,
    needs_node,
    write_week,
)
from tests.test_dashboard import run_orch, seeded, snapshot_for
from tests.test_dashboard_report import (
    _digest_html,
    _scorecard_html,
    _server_drawn,
    _ship_html,
    _tiles,
    _tiles_html,
    _week_line,
)
from tests.test_eval_metrics import _release_db

ROOT = Path(__file__).resolve().parents[1]

BAD = "weekly-2026-11-16.json"


DIGEST = {
    "failure_causes": [{"cause": "timeout", "count": 2}],
    "conflict_files": [{"path": "lib/report.py", "count": 1}],
    "overruled_reasons": [{"cause": "retry", "count": 1}],
    "decisions": {"another_round": 0, "overrule": 1, "split": 0},
    "qa_by_runner": [{"runner": "local", "passed": 2, "failed": 0, "blocked": 1, "cancelled": 0}],
    "account_totals": [{"account": "primary", "jobs": 1, "tokens_in": 45, "tokens_cached": 0,
                        "tokens_out": 70, "shadow_usd": 0.125}],
}
SHADOW = {
    "security_scans": {"total": 3, "clean": 1, "findings": 2, "skipped": 0, "failed": 0, "critical_high": 1},
    "change_classifications": {
        "total": 2, "ready": 2, "failed": 0, "needs_human_risk": 1, "needs_human_decision": 0,
        "both_held": 1, "classifier_only": 0, "hold_paths_only": 1,
    },
}
SHADOW_DIGEST = dict(DIGEST, shadow_calibration=SHADOW)
LANE_RUNNER = dict(DIGEST["qa_by_runner"][0], lanes=3, lane_hours=1.25, queue_wait_hours=0.5)
SCORE_ROW = {
    "role": "review", "harness": "codex", "model": "sample", "effort": "high", "jobs": 1, "tickets": 0,
    "r1_approve_pct": None, "avg_review_rounds": 1.5, "fail_pct": 0, "median_elapsed_seconds": 23.5,
    "shadow_usd_per_ticket": None,
}
LEGACY_CARD = {"project": "all", "state": "unsupported"}


@pytest.fixture(scope="module")
def release_report(tmp_path_factory: pytest.TempPathFactory) -> str:
    db = _release_db(tmp_path_factory.mktemp("release"))
    since = "2026-11-02T00:00:00Z"
    current = build_metrics(db, since=since, until="2026-11-20T00:00:00Z")
    baseline = build_metrics(db, since=since, until="2026-11-10T00:00:00Z")
    return render_metrics_json(current, baseline)


def test_release_scorecard_selects_the_report_window_and_project(tmp_path: Path, release_report: str) -> None:
    path = write_week(tmp_path, GOOD, release_report)
    path.chmod(0o444)
    write_week(tmp_path, "weekly-2026-11-30.json")
    assert collect_weekly(tmp_path)["release_scorecard"] == LEGACY_CARD

    bundle = collect_weekly(tmp_path, project="owner/repo", week="2026-11-23")
    assert weeks(bundle) == ["2026-11-23"]
    card = json.loads(evals_json(bundle))["release_scorecard"]
    assert (card["version"], card["state"], card["project"]) == (1, "ok", "owner/repo")
    source = json.loads(release_report)
    assert card["window"] == source["window"]
    assert card["baseline_window"] == source["baseline"]["window"]
    assert card["current"]["outcomes"] == 4
    assert card["baseline"]["outcomes"] == 3
    assert card["current"]["rounds"]["p90"] == 2.8
    assert card["current"]["tokens_estimated"] == {"value": 300, "label": "estimated", "covered": 1, "total": 6}
    assert card["current"]["cost_usd_estimated"] == {"value": None, "label": "unavailable", "covered": 0, "total": 6}
    comparison = card["comparison"]
    assert comparison["assessment"] == "improved"
    assert comparison["sample"] == {"current": {"outcomes": 4, "settled": 2}, "baseline": {"outcomes": 3, "settled": 1}}
    assert comparison["delta"]["escape_rate"] == -0.5
    assert comparison["delta"]["cycle_hours_p90"] == -7.2
    assert comparison["delta"]["cost_usd_estimated"] is None
    assert path.read_text() == release_report


def test_release_scorecard_missing_samples_and_baseline(tmp_path: Path, release_report: str) -> None:
    source = json.loads(release_report)
    write_week(tmp_path, GOOD, source)
    added = collect_weekly(tmp_path, project="other/repo")["release_scorecard"]
    assert "baseline" not in added
    assert added["comparison"]["assessment"] == "insufficient"
    assert added["comparison"]["sample"]["baseline"] == {"outcomes": 0, "settled": 0}
    assert all(value is None for value in added["comparison"]["delta"].values())
    missing = collect_weekly(tmp_path, project="missing/repo")["release_scorecard"]
    assert missing["state"] == "no data"
    assert "current" not in missing and "comparison" not in missing
    del source["baseline"], source["release_scorecard"]["comparison"]
    write_week(tmp_path, GOOD, source)
    card = collect_weekly(tmp_path)["release_scorecard"]
    assert card["state"] == "no baseline" and "comparison" not in card
    assert card["project"] == "all" and card["current"]["outcomes"] == 5


@pytest.mark.parametrize("version", [0, 2, True, "1"])
def test_release_scorecard_unsupported_version(tmp_path: Path, version: object) -> None:
    write_week(tmp_path, GOOD, dict(report(), release_scorecard={"version": version, "rows": []}))
    assert collect_weekly(tmp_path)["release_scorecard"] == LEGACY_CARD


def test_release_scorecard_rejects_unsupported_baselines_and_free_text(tmp_path: Path, release_report: str) -> None:
    source = json.loads(release_report)
    baseline = source["baseline"]["release_scorecard"]
    baseline["version"] = 0
    write_week(tmp_path, GOOD, source)
    card = collect_weekly(tmp_path)["release_scorecard"]
    assert card["state"] == "unsupported baseline" and card["current"]["outcomes"] == 5
    assert "baseline" not in card and "comparison" not in card

    baseline["version"] = 1
    for comparison in source["release_scorecard"]["comparison"]:
        comparison["assessment"] = "raw prompt"
    write_week(tmp_path, GOOD, source)
    bundle = collect_weekly(tmp_path)
    assert bundle["release_scorecard"]["comparison"]["assessment"] == "improved"
    assert "raw prompt" not in evals_json(bundle)

    for row in baseline["rows"]:
        row["escape_rate"]["label"] = "raw prompt"
    write_week(tmp_path, GOOD, source)
    bundle = collect_weekly(tmp_path)
    assert bundle["release_scorecard"]["state"] == "invalid"
    assert "raw prompt" not in evals_json(bundle)


def test_release_scorecard_publishes_only_bounded_project_totals(tmp_path: Path, release_report: str) -> None:
    source = json.loads(release_report)
    source["weekly_digest"] = dict(DIGEST, conflict_files=[{"path": "other/repo/private", "count": 1}])
    source["model_scorecard"] = [dict(SCORE_ROW, model="other/repo")]
    for snapshot in (source, source["baseline"]):
        for row in snapshot["release_scorecard"]["rows"]:
            row["escape_rate"]["evidence"] = "private evidence"
    for row in source["release_scorecard"]["comparison"]:
        row["delta"]["detail"] = "private evidence"
    write_week(tmp_path, GOOD, source)
    bundle = collect_weekly(tmp_path, project="owner/repo")
    assert bundle["release_scorecard"]["current"]["outcomes"] == 4
    assert not bundle["weeks"][0]["metrics"]
    out = tmp_path / "out"
    snapshot = snapshot_for(tmp_path)
    write_snapshot_pages(out, {**snapshot, EVALS: bundle})
    data = (out / "evals.json").read_bytes()
    assert b"other/repo" not in data and b"private evidence" not in data
    assert len(data) <= dashboard_evals.MAX_BUNDLE_BYTES
    assert "release_scorecard" not in (out / "status.json").read_text()
    source["outcome_work"]["jobs"] = [{"prompt": "raw prompt", "evidence": "private evidence"}] * 3000
    write_week(tmp_path, GOOD, source)
    grown = collect_weekly(tmp_path, project="owner/repo")
    assert evals_json(grown, snapshot["generated_at_epoch"]).encode() == data


def test_release_scorecard_does_not_displace_visible_weeks(
    tmp_path: Path, release_report: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_week(tmp_path, BAD)
    write_week(tmp_path, GOOD, release_report)
    full = collect_weekly(tmp_path)
    monkeypatch.setattr(dashboard_evals, "MAX_BUNDLE_BYTES", len(evals_json(full).encode()) - 1)
    assert collect_weekly(tmp_path) == without(full, "release_scorecard")


def weeks(bundle: dict) -> list[str]:
    return [week["week"] for week in bundle["weeks"]]


def _oversize(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dashboard_evals, "MAX_SNAPSHOT_BYTES", 1024)
    write_week(directory, BAD, dict(report(), followups=["x" * 2000]))


Seed = Callable[[Path, pytest.MonkeyPatch], object]
SKIPS: dict[str, Seed] = {
    "bad date": lambda d, _: write_week(d, "weekly-2026-13-40.json"),
    "bad name": lambda d, _: write_week(d, "weekly-x.json"),
    "backup name": lambda d, _: write_week(d, GOOD + ".bak"),
    "symlink": lambda d, _: (d / BAD).symlink_to(write_week(d.parent, "outside.json")),
    "fifo": lambda d, _: os.mkfifo(d / BAD),
    "hard link": lambda d, _: os.link(write_week(d.parent, "outside.json"), d / BAD),
    "oversize": _oversize,
    "not json": lambda d, _: write_week(d, BAD, "{"),
    "not utf-8": lambda d, _: write_week(d, BAD, b'{"metrics": {}, "x": "\xff"}'),
    "nan": lambda d, _: write_week(d, BAD, '{"metrics": {"poll-errors": NaN}}'),
    "infinity": lambda d, _: write_week(d, BAD, '{"metrics": {"poll-errors": Infinity}}'),
    "deep nesting": lambda d, _: write_week(d, BAD, "[" * 100_000),
    "top-level list": lambda d, _: write_week(d, BAD, "[]"),
    "metrics list": lambda d, _: write_week(d, BAD, '{"metrics": []}'),
}


@pytest.mark.parametrize("seed", SKIPS.values(), ids=SKIPS)
def test_each_bad_file_is_skipped_and_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: Seed
) -> None:
    evals = tmp_path / "evals"
    evals.mkdir()
    write_week(evals, GOOD)
    seed(evals, monkeypatch)
    bundle = collect_weekly(evals)
    assert (bundle["state"], weeks(bundle), bundle["skipped"]) == ("ok", ["2026-11-23"], 1)


def test_the_newest_twelve_weeks_are_kept_newest_first(tmp_path: Path) -> None:
    dated = [(date(2026, 11, 23) - timedelta(weeks=n)).isoformat() for n in range(KEEP + 2)]
    for day in reversed(dated):
        write_week(tmp_path, f"weekly-{day}.json")
    bundle = collect_weekly(tmp_path)
    assert bundle == {
        "schema": 1,
        "state": "ok",
        "skipped": 0,
        "release_scorecard": LEGACY_CARD,
        "weeks": [
            {"week": day, "since": SINCE, "until": UNTIL, "metrics": {"tickets-succeeded": 3}}
            for day in dated[:KEEP]
        ],
    }


def test_the_bundle_cap_drops_the_oldest_weeks_and_counts_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for day in ("2026-11-02", "2026-11-09", "2026-11-16", "2026-11-23"):
        write_week(tmp_path, f"weekly-{day}.json")
    full = collect_weekly(tmp_path)
    two = dict(full, weeks=full["weeks"][:2], skipped=2)
    monkeypatch.setattr(dashboard_evals, "MAX_BUNDLE_BYTES", len(evals_json(two)))
    assert collect_weekly(tmp_path) == two


@pytest.mark.parametrize("cap_delta,keep", [(0, 2), (-1, 1)])
def test_published_rollups_fit_the_cap_at_the_snapshot_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap_delta: int, keep: int
) -> None:
    db, log = seeded(tmp_path)
    dates = ["2026-11-23", "2026-11-16", "2026-11-09", "2026-11-02"]
    digest = dict(DIGEST, conflict_files=[{"path": "<src>&", "count": 2}])
    for day in dates:
        write_week(tmp_path, f"weekly-{day}.json")
    write_week(tmp_path, GOOD, dict(report(), weekly_digest=digest, model_scorecard=[SCORE_ROW] * 300))
    expected_weeks = [week(day, {"tickets-succeeded": 3}, SINCE, UNTIL) for day in dates]
    two = {"schema": 1, "state": "ok", "weeks": expected_weeks[:2], "skipped": 2, "weekly_digest": digest}
    cap = len(evals_json(two, PRECISE).encode()) + cap_delta
    monkeypatch.setattr(dashboard_evals, "MAX_BUNDLE_BYTES", cap)

    snapshot = dashboard_cli.collect(db, now=PRECISE, log=log, evals_dir=tmp_path, refresh_seconds=30)
    out = tmp_path / "out"
    write_snapshot_pages(out, snapshot)
    data = (out / "evals.json").read_bytes()
    assert len(data) <= cap
    expected = dict(two, weeks=expected_weeks[:keep], skipped=4 - keep, generated_at_epoch=PRECISE)
    if keep == 1:
        expected["release_scorecard"] = LEGACY_CARD
    assert json.loads(data) == expected
    assert data.endswith(b"\n") and b"<src>" not in data


def test_values_are_normalized_without_skipping_the_week(tmp_path: Path) -> None:
    write_week(
        tmp_path,
        GOOD,
        '{"window": {"since": "last monday", "until": "' + UNTIL + '\\n"}, "metrics": {'
        '"tickets-succeeded": true, "poll-errors": "7", "stuck-jobs": {"unrecorded": "x"},'
        '"failed-jobs": [1], "cycle-time-p50-hours": 1e999, "cap-rate": 0.25,'
        '"first-pass-approve-rate": null, "wasted-wakes": 4, "secret-metric": 1,'
        '"max-interventions": 1' + "0" * 400 + '}}',
    )
    (week,) = collect_weekly(tmp_path)["weeks"]
    assert week == {
        "week": "2026-11-23",
        "since": None,
        "until": None,
        "metrics": {
            "tickets-succeeded": "unrecorded",
            "poll-errors": "unrecorded",
            "stuck-jobs": "unrecorded",
            "failed-jobs": "unrecorded",
            "cycle-time-p50-hours": "unrecorded",
            "cap-rate": 0.25,
            "first-pass-approve-rate": None,
            "wasted-wakes": 4,
            "max-interventions": "unrecorded",
        },
    }


def test_latest_links_text_reports_and_temps_are_not_candidates(tmp_path: Path) -> None:
    write_week(tmp_path, GOOD)
    (tmp_path / "weekly-2026-11-23.txt").write_text("report\n", encoding="utf-8")
    (tmp_path / "latest.json").symlink_to(GOOD)
    (tmp_path / "latest.txt").symlink_to("weekly-2026-11-23.txt")
    write_week(tmp_path, ".weekly-2026-11-30.json.tmp")
    write_week(tmp_path, "notes.json")
    bundle = collect_weekly(tmp_path)
    assert (weeks(bundle), bundle["skipped"]) == (["2026-11-23"], 0)


def test_no_dir_and_no_snapshots(tmp_path: Path) -> None:
    empty = {"schema": 1, "weeks": [], "skipped": 0}
    assert collect_weekly(tmp_path / "missing") == dict(empty, state="no dir")
    assert collect_weekly(write_week(tmp_path, "file")) == dict(empty, state="no dir")
    evals = tmp_path / "evals"
    evals.mkdir()
    assert collect_weekly(evals) == dict(empty, state="no snapshots")
    write_week(evals, GOOD, "[]")
    assert collect_weekly(evals) == dict(empty, state="no snapshots", skipped=1)


def test_only_the_newest_readable_reports_rollups_are_published(tmp_path: Path) -> None:
    evals = tmp_path / "evals"
    evals.mkdir()
    write_week(evals, "weekly-2026-11-30.json", {"metrics": []})
    write_week(evals, BAD, dict(report(), weekly_digest=DIGEST, model_scorecard=[]))
    digest = dict(DIGEST, conflict_files=[], failure_causes=[{"cause": "contact a@example.com", "count": 0,
                                                             "detail": "private"}], extra="private")
    score = dict(SCORE_ROW, role="a@example.com", model="new", extra="private")
    write_week(evals, GOOD, dict(report(), weekly_digest=digest, model_scorecard=[score]))
    bundle = collect_weekly(evals)
    out = tmp_path / "out"
    snapshot = snapshot_for(tmp_path)
    paths = write_snapshot_pages(out, {**snapshot, EVALS: bundle})
    assert [path.name for path in paths[-3:]] == ["tickets.json", "inbox.json", "evals.json"]
    status = json.loads((out / "status.json").read_text(encoding="utf-8"))
    assert {EVALS, "weekly_digest", "model_scorecard"}.isdisjoint(status)
    assert bundle == {
        "schema": 1, "state": "ok", "skipped": 1,
        "weeks": [week(day, {"tickets-succeeded": 3}, SINCE, UNTIL) for day in ("2026-11-23", "2026-11-16")],
        "weekly_digest": dict(DIGEST, conflict_files=[], failure_causes=[{"cause": "contact [redacted-email]", "count": 0}]),
        "model_scorecard": [dict(SCORE_ROW, role="[redacted-email]", model="new")],
        "release_scorecard": LEGACY_CARD,
    }
    written = json.loads((out / "evals.json").read_text(encoding="utf-8"))
    assert written == {**bundle, "generated_at_epoch": snapshot["generated_at_epoch"]}


def test_weekly_snapshot_keeps_a_lone_partial_run(tmp_path: Path) -> None:
    runner = dict(runner="codex", passed=0, failed=0, blocked=0, cancelled=0, partial=1,
                  lanes=0, lane_hours=0.0, queue_wait_hours=0.0)
    write_week(tmp_path, GOOD, dict(report(), weekly_digest=dict(DIGEST, qa_by_runner=[runner])))
    assert collect_weekly(tmp_path)["weekly_digest"]["qa_by_runner"] == [runner]


@pytest.mark.parametrize("partial", [-1, 1.5, None, "1", True, 2**53])
def test_weekly_snapshot_rejects_invalid_partial_counts(tmp_path: Path, partial: object) -> None:
    digest = dict(DIGEST, qa_by_runner=[dict(LANE_RUNNER, partial=partial)])
    write_week(tmp_path, GOOD, dict(report(), weekly_digest=digest, model_scorecard=[]))
    bundle = collect_weekly(tmp_path)
    assert "weekly_digest" not in bundle
    assert bundle["model_scorecard"] == []


@pytest.mark.parametrize("sections,expected", [
    ({}, {}),
    ({"model_scorecard": []}, {"model_scorecard": []}),
    ({"weekly_digest": DIGEST}, {"weekly_digest": DIGEST}),
    ({"weekly_digest": dict(DIGEST, decisions={}), "model_scorecard": []}, {"model_scorecard": []}),
    ({"weekly_digest": dict(DIGEST, qa_by_runner=False), "model_scorecard": []}, {"model_scorecard": []}),
    ({"weekly_digest": DIGEST, "model_scorecard": [dict(SCORE_ROW, jobs=True)]}, {"weekly_digest": DIGEST}),
    ({"weekly_digest": DIGEST, "model_scorecard": [dict(SCORE_ROW, tickets=2**53)]}, {"weekly_digest": DIGEST}),
    ({"weekly_digest": DIGEST, "model_scorecard": [dict(SCORE_ROW, fail_pct=10**400)]}, {"weekly_digest": DIGEST}),
    (
        {"model_scorecard": [dict(SCORE_ROW, avg_total_tokens=1000.5, exit0_fail_pct=12.5)]},
        {"model_scorecard": [dict(SCORE_ROW, avg_total_tokens=1000.5, exit0_fail_pct=12.5)]},
    ),
    (
        {"weekly_digest": DIGEST, "model_scorecard": [dict(SCORE_ROW, exit0_fail_pct=False)]},
        {"weekly_digest": DIGEST},
    ),
    (
        {"model_scorecard": [dict(SCORE_ROW, escape_pct=12.5), dict(SCORE_ROW, escape_pct=None), SCORE_ROW]},
        {"model_scorecard": [dict(SCORE_ROW, escape_pct=12.5), dict(SCORE_ROW, escape_pct=None), SCORE_ROW]},
    ),
    ({"weekly_digest": DIGEST, "model_scorecard": [dict(SCORE_ROW, escape_pct=False)]}, {"weekly_digest": DIGEST}),
    ({"weekly_digest": DIGEST, "model_scorecard": [dict(SCORE_ROW, escape_pct="x")]}, {"weekly_digest": DIGEST}),
    (
        {"weekly_digest": dict(DIGEST, qa_by_runner=[LANE_RUNNER])},
        {"weekly_digest": dict(DIGEST, qa_by_runner=[LANE_RUNNER])},
    ),
    (
        {"weekly_digest": dict(DIGEST, qa_by_runner=[dict(LANE_RUNNER, lane_hours="x")]), "model_scorecard": []},
        {"model_scorecard": []},
    ),
    ({"weekly_digest": SHADOW_DIGEST}, {"weekly_digest": SHADOW_DIGEST}),
    (
        {"weekly_digest": dict(DIGEST, shadow_calibration=dict(SHADOW, security_scans={"total": 1})),
         "model_scorecard": []},
        {"model_scorecard": []},
    ),
], ids=["legacy", "empty scorecard", "digest alone", "missing counts", "wrong container",
        "boolean jobs", "unsafe tickets", "unrepresentable measurement",
        "optional scorecard measures", "false exit-0 rate", "escape rate", "false escape rate",
        "text escape rate", "qa lane hours", "non-numeric lane hours", "shadow calibration",
        "shadow calibration missing counts"])
def test_newest_sections_are_independent(tmp_path: Path, sections: dict, expected: dict) -> None:
    write_week(tmp_path, BAD, dict(report(), weekly_digest=DIGEST, model_scorecard=[SCORE_ROW]))
    write_week(tmp_path, GOOD, dict(report(), **sections))
    bundle = collect_weekly(tmp_path)
    assert bundle == {
        "schema": 1, "state": "ok", "skipped": 0,
        "weeks": [week(day, {"tickets-succeeded": 3}, SINCE, UNTIL) for day in ("2026-11-23", "2026-11-16")],
        "release_scorecard": LEGACY_CARD,
        **expected,
    }


def test_the_written_evals_page_shows_the_bundle_weeks(tmp_path: Path) -> None:
    evals = tmp_path / "evals"
    evals.mkdir()
    write_week(evals, BAD, report(MIDDLE))
    write_week(evals, GOOD, report(NEWEST))
    out = tmp_path / "out"
    snapshot = {**snapshot_for(tmp_path), EVALS: collect_weekly(evals)}
    write_snapshot_pages(out, snapshot)
    html = (out / "report.html").read_text(encoding="utf-8")
    assert _week_line(html) == "week of 2026-11-23"
    tiles = _tiles(html)
    assert len(tiles) == 5
    assert tiles[0] == ("Does it ship without me?", "2", "times Max stepped in · week of 2026-11-23")
    assert _week_line(report_page.render_main(snapshot, report_page.WINDOWS[2])) == "2 weeks · 2026-11-16 to 2026-11-23"


def test_evals_json_is_written_without_a_bundle(tmp_path: Path) -> None:
    snapshot = snapshot_for(tmp_path)
    write_snapshot_pages(tmp_path / "out", snapshot)
    assert json.loads((tmp_path / "out" / "evals.json").read_text(encoding="utf-8")) == {
        "schema": 1, "state": "no dir", "weeks": [], "skipped": 0, "generated_at_epoch": snapshot["generated_at_epoch"],
    }


@pytest.mark.parametrize("where", ["flag", "state", "home"])
def test_cli_snapshot_reads_the_evals_dir(tmp_path: Path, where: str) -> None:
    db, log = seeded(tmp_path)
    home = tmp_path / "home"
    dirs = {
        "flag": tmp_path / "flag",
        "state": tmp_path / "state" / "evals",
        "home": home / ".local" / "state" / "factory" / "evals",
        "next to db": tmp_path / "evals",
    }
    for directory in dirs.values():
        directory.mkdir(parents=True)
        write_week(directory, GOOD)
    write_week(dirs[where], BAD)
    out = tmp_path / "site"
    result = run_orch(
        "dashboard", "snapshot", "--db", str(db), "--log", str(log), "--out", str(out),
        *(["--evals-dir", str(dirs["flag"])] if where == "flag" else []),
        env={"HOME": str(home)} | (
            {} if where == "home" else {"ORCH_STATE_DIR": str(tmp_path / "state")}
        ),
    )
    assert result.returncode == 0, result.stderr
    assert weeks(json.loads((out / "evals.json").read_text(encoding="utf-8"))) == [
        "2026-11-23", "2026-11-16",
    ]


def test_a_parent_swapped_for_a_symlink_mid_read_cannot_redirect_a_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evals, outside, saved = (tmp_path / name for name in ("evals", "outside", "saved"))
    evals.mkdir()
    outside.mkdir()
    write_week(evals, GOOD, report({"tickets-succeeded": 1}))
    write_week(outside, GOOD, report({"tickets-succeeded": 999}))
    real_open = os.open

    def swapped_open(path, flags, *args, **kwargs):
        if not str(path).endswith(GOOD):
            return real_open(path, flags, *args, **kwargs)
        evals.rename(saved)
        evals.symlink_to(outside, target_is_directory=True)
        try:
            return real_open(path, flags, *args, **kwargs)
        finally:
            evals.unlink()
            saved.rename(evals)

    monkeypatch.setattr(dashboard_evals.os, "open", swapped_open)
    bundle = collect_weekly(evals)
    assert [week["metrics"] for week in bundle["weeks"]] in ([{"tickets-succeeded": 1}], [])


def test_every_metric_key_is_read_by_exactly_one_row() -> None:
    labels = [row.label for row in report_page.EVAL_ROWS]
    assert len(set(labels)) == len(labels)
    for key in METRIC_KEYS:
        two_weeks = [
            {"week": "2026-11-23", "metrics": {key: 2}},
            {"week": "2026-11-16", "metrics": {key: 1}},
        ]
        read = [row.label for row in report_page.EVAL_ROWS if report_page._value(row, two_weeks, 0) is not None]
        assert len(read) == 1, (key, read)


NEWEST = {
    "tickets-succeeded": 10, "first-pass-approve-rate": 0.85, "cap-rate": 0.1, "poll-errors": 5,
    "stuck-jobs": 1, "failed-jobs": 0, "cycle-time-p50-hours": 6.5, "cycle-time-p90-hours": 20,
    "max-interventions": 2, "wasted-wakes": "unrecorded", "productive-cost-usd": 41.2, "wasted-cost-usd": 3.1,
}
MIDDLE = {
    "tickets-succeeded": 7, "first-pass-approve-rate": 0.8, "cap-rate": 0.1, "poll-errors": 3,
    "stuck-jobs": 1, "failed-jobs": 1, "cycle-time-p50-hours": 7.7, "cycle-time-p90-hours": None,
    "wasted-wakes": 4, "productive-cost-usd": 38.1, "wasted-cost-usd": 5,
}
OLDEST = {"tickets-succeeded": 5, "first-pass-approve-rate": 0.9, "poll-errors": 3}


def test_hostile_text_is_escaped(tmp_path: Path) -> None:
    hostile = '<img src=x onerror="y">'
    bundle = {"state": "ok", "skipped": 0, "weeks": [
        {"week": hostile, "metrics": {"poll-errors": hostile, "stuck-jobs": True}},
        {"week": "2026-11-16", "metrics": {"poll-errors": 1, "stuck-jobs": 1}},
    ]}
    html = report_page.render_main({**snapshot_for(tmp_path), EVALS: bundle})
    assert "<img" not in html
    assert _week_line(html) == html_escape("week of " + hostile)
    assert report_page._value(report_page._ROWS["poll-errors"], bundle["weeks"], 0) is None
    assert report_page._value(report_page._ROWS["stuck-jobs"], bundle["weeks"], 0) is None


@pytest.mark.parametrize("where", [None, "missing", "empty"], ids=["no key", "missing dir", "empty dir"])
def test_the_page_with_no_weeks_shows_the_state(tmp_path: Path, where: str | None) -> None:
    snapshot = snapshot_for(tmp_path)
    if where is not None:
        evals = tmp_path / "evals"
        if where == "empty":
            evals.mkdir()
        snapshot[EVALS] = collect_weekly(evals)
    html = render_pages(snapshot)["report.html"]
    assert _week_line(html) == "No weekly report yet."
    tiles = {question: big for question, big, _ in _tiles(html)}
    for question in ("Does it ship without me?", "Right the first time?", "How fast?", "How much was wasted?"):
        assert tiles[question] == "unknown"


def test_the_page_with_one_week_has_one_column_and_no_deltas(tmp_path: Path) -> None:
    evals = tmp_path / "evals"
    evals.mkdir()
    write_week(evals, GOOD, report(NEWEST))
    bundle = collect_weekly(evals)
    snapshot = {**snapshot_for(tmp_path), EVALS: bundle}
    html = render_pages(snapshot)["report.html"]
    assert _week_line(html) == "week of 2026-11-23"
    assert _week_line(report_page.render_main(snapshot, report_page.WINDOWS[2])) == "week of 2026-11-23"
    tiles = _tiles(html)
    assert tiles[0] == ("Does it ship without me?", "2", "times Max stepped in · week of 2026-11-23")
    assert tiles[1] == ("Right the first time?", "85%", "approved on the first review · lifetime")
    assert tiles[2] == ("How fast?", "6.5 h", "median intake to ship · 20.0 h at the 90th")
    assert report_page._value(report_page._ROWS["tickets-succeeded"], bundle["weeks"], 0) is None


def test_the_page_with_several_weeks_shows_every_row_newest_first(tmp_path: Path) -> None:
    evals = tmp_path / "evals"
    evals.mkdir()
    for name, metrics in (("weekly-2026-11-09.json", OLDEST), ("weekly-2026-11-16.json", MIDDLE),
                          (GOOD, NEWEST)):
        write_week(evals, name, report(metrics))
    bundle = collect_weekly(evals)
    snapshot = {**snapshot_for(tmp_path), EVALS: bundle}
    html = render_pages(snapshot)["report.html"]
    assert _week_line(html) == "week of 2026-11-23"
    assert _week_line(report_page.render_main(snapshot, report_page.WINDOWS[2])) == "3 weeks · 2026-11-09 to 2026-11-23"
    assert {
        row.label: [report_page._shown(row.kind, report_page._value(row, bundle["weeks"], i)) for i in range(3)]
        for row in report_page.EVAL_ROWS
    } == {
        "Throughput (tickets shipped)": ["3", "2", None],
        "First-pass approve rate (lifetime)": ["85%", "80%", "90%"],
        "Cap rate (lifetime)": ["10%", "10%", None],
        "Poll errors": ["5", "3", "3"],
        "Stuck jobs": ["1", "1", None],
        "Failed jobs": ["0", "1", None],
        "Cycle time p50": ["6.5 h", "7.7 h", None],
        "Cycle time p90": ["20.0 h", None, None],
        "Max interventions": ["2", None, None],
        "Wasted wakes": [None, "4", None],
        "Productive spend": ["$41.20", "$38.10", None],
        "Wasted spend": ["$3.10", "$5.00", None],
    }


spec = importlib.util.spec_from_file_location(
    "factory_dashboard_http_evals", ROOT / "deploy" / "factory-dashboard-http.py"
)
assert spec is not None and spec.loader is not None
server_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server_module)

BUNDLE_TEXT = '{"schema":1,"skipped":0,"state":"no dir","weeks":[]}\n'


@pytest.fixture
def site(tmp_path: Path) -> Path:
    root = tmp_path / "site"
    root.mkdir()
    (root / "report.html").write_text("<!doctype html><title>report</title>", encoding="utf-8")
    (root / "evals.json").write_text(BUNDLE_TEXT, encoding="utf-8")
    (tmp_path / "outside.json").write_text('{"secret": "outside"}', encoding="utf-8")
    return root


@pytest.fixture
def get(site: Path):
    server = server_module.make_server("127.0.0.1", 0, site)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(path: str, method: str = "GET") -> tuple[int, dict[str, str], bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        try:
            connection.putrequest(method, path, skip_accept_encoding=True)
            connection.endheaders()
            response = connection.getresponse()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
        finally:
            connection.close()

    yield request
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.mark.parametrize(("name", "content_type"), [
    ("report.html", "text/html; charset=utf-8"), ("evals.json", "application/json"),
])
def test_the_server_serves_the_evals_page_and_bundle(site: Path, get, name: str, content_type: str) -> None:
    status, headers, body = get(f"/{name}")
    assert (status, headers["content-type"]) == (200, content_type)
    assert body == (site / name).read_bytes()
    assert headers["cache-control"] == "no-store"
    assert headers["x-content-type-options"] == "nosniff"
    head_status, head_headers, head_body = get(f"/{name}", method="HEAD")
    assert (head_status, head_body, head_headers["content-length"]) == (200, b"", str(len(body)))


def test_the_server_refuses_the_weekly_reports_and_any_other_evals_path(site: Path, get) -> None:
    (site / "evals").mkdir()
    for directory in (site, site / "evals"):
        write_week(directory, GOOD)
        (directory / "latest.json").symlink_to(GOOD)
    write_week(site, ".evals.json.push-tmp")
    for path in ("/weekly-2026-11-23.json", "/evals/weekly-2026-11-23.json", "/latest.json", "/evals/",
                 "/evals", "/static/evals.json", "/evals.json/x", "/.evals.json.push-tmp", "/evals.json%2f",
                 "/%65vals.json/..", "/evals.JSON"):
        assert get(path)[0] == 404, path


@pytest.mark.parametrize("link", ["symlink", "hard link"])
def test_the_server_refuses_a_linked_evals_json(site: Path, get, link: str) -> None:
    (site / "evals.json").unlink()
    outside = site.parent / "outside.json"
    if link == "symlink":
        (site / "evals.json").symlink_to(outside)
    else:
        os.link(outside, site / "evals.json")
    status, _, body = get("/evals.json")
    assert status == 404
    assert b"outside" not in body


@pytest.mark.parametrize("session", [None, "signed-in"])
def test_evals_json_is_401_json_when_signed_out_like_the_other_snapshot_json(site: Path, session) -> None:
    (site / "status.json").write_text("{}\n", encoding="utf-8")
    (site / "tickets.json").write_text("{}\n", encoding="utf-8")
    handler = object.__new__(server_module.SnapshotHandler)
    config = server_module.ActionsConfig("synthetic", "human", frozenset(), require_auth_reads=True)
    handler.server = SimpleNamespace(
        actions=SimpleNamespace(config=config, current_with_renewal=lambda *_: (session, False)),
        source=server_module.DirSource(server_module.open_root(site)),
    )
    handler.client_address = ("127.0.0.1", 0)
    handler.headers = Message()
    handler._action_client = lambda: "127.0.0.1"
    handler._cookies = lambda _: ["synthetic"]
    out: list[tuple[int, str, bytes]] = []
    handler._send = lambda code, data, content_type, **_: out.append((code, content_type, data))
    handler._json = lambda code, data: out.append((code, "application/json", json.dumps(data).encode()))
    try:
        for path in ("/status.json", "/tickets.json", "/evals.json", "/report.html"):
            handler.path = path
            handler._serve(body=True)
    finally:
        os.close(handler.server.source.root_fd)
    if session is None:
        assert [(code, content_type) for code, content_type, _ in out] == [
            (401, "application/json")] * 3 + [(401, "text/html; charset=utf-8")]
        assert json.loads(out[2][2]) == {"error": "no-session"}
    else:
        assert [code for code, _, _ in out] == [200] * 4
        assert out[2] == (200, "application/json", BUNDLE_TEXT.encode())


REPORT_IDS = ["mc-rp-week", "mc-rp-tiles", "mc-rp-ship", "mc-rp-digest", "mc-rp-scorecard"]
ROUNDING = {
    "tickets-succeeded": 1_234_567, "first-pass-approve-rate": 0.125, "cap-rate": 0.005, "poll-errors": 2,
    "cycle-time-p50-hours": 0.25, "cycle-time-p90-hours": 1234.05, "productive-cost-usd": 12_345.675,
    "wasted-cost-usd": 0.125, "max-interventions": 0,
}
ROUNDING_BEFORE = {
    "tickets-succeeded": 1_000, "first-pass-approve-rate": 0.13, "cap-rate": 0.0049, "poll-errors": 2.5,
    "cycle-time-p50-hours": 0.3, "cycle-time-p90-hours": 1234.1, "productive-cost-usd": 12_345.68,
    "wasted-cost-usd": 0.1300001, "max-interventions": "unrecorded",
}
HUGE = {
    "tickets-succeeded": 10**22, "poll-errors": 10**21, "stuck-jobs": 2**53 + 1, "failed-jobs": 1.5e300,
    "first-pass-approve-rate": 1e300, "cap-rate": 1.7e308, "cycle-time-p50-hours": 1.7e308,
    "cycle-time-p90-hours": 9.87654321e25, "productive-cost-usd": 1e307, "wasted-cost-usd": 1.2345678901234567e23,
}
HUGE_BEFORE = {
    "tickets-succeeded": 1, "poll-errors": 1, "stuck-jobs": 1, "failed-jobs": -1.5e300,
    "cycle-time-p50-hours": -1.7e308, "wasted-cost-usd": 1,
}
TIES = {
    "productive-cost-usd": 70368744177664.125, "poll-errors": 10**21, "cycle-time-p50-hours": 1125899906842624.25,
    "wasted-cost-usd": 0.125,
}
TIES_BEFORE = {"productive-cost-usd": 0, "poll-errors": 0, "cycle-time-p50-hours": 0, "wasted-cost-usd": 0}
def week(name: object, metrics: object, since: object = None, until: object = None) -> dict:
    return {"week": name, "since": since, "until": until, "metrics": metrics}


def without(item: dict, key: str) -> dict:
    return {k: v for k, v in item.items() if k != key}


PARITY = {
    "no dir": {"schema": 1, "state": "no dir", "weeks": [], "skipped": 0},
    "no snapshots, skipped": {"schema": 1, "state": "no snapshots", "weeks": [], "skipped": 2},
    "one week": {"schema": 1, "state": "ok", "skipped": 1, "weeks": [week("2026-11-23", NEWEST, SINCE, UNTIL)]},
    "several weeks": {"schema": 1, "state": "ok", "skipped": 0, "weeks": [
        week("2026-11-23", NEWEST, SINCE, UNTIL), week("2026-11-16", MIDDLE), week("2026-11-09", OLDEST)]},
    "rounding and thousands": {"schema": 1, "state": "ok", "skipped": 0, "weeks": [
        week("2026-11-23", ROUNDING), week("2026-11-16", ROUNDING_BEFORE)]},
    "past float precision and range": {"schema": 1, "state": "ok", "skipped": 0, "weeks": [
        week("2026-11-23", HUGE), week("2026-11-16", HUGE_BEFORE)]},
    "ties at the last digit": {"schema": 1, "state": "ok", "skipped": 0, "weeks": [
        week("2026-11-23", TIES), week("2026-11-16", TIES_BEFORE)]},
}


def served(bundle: dict, epoch: float) -> dict:
    return {"status": 200, "body": {**json.loads(evals_json(bundle)), "generated_at_epoch": epoch}}


def _assert_report_matches(out: dict, snapshot: dict, bundle: dict) -> None:
    server = report_page.render_main({**snapshot, EVALS: bundle})
    assert out["text"]["mc-rp-week"] == html_unescape(_week_line(server))
    assert out["html"]["mc-rp-tiles"] == _tiles_html(server)
    assert out["html"]["mc-rp-ship"] == _ship_html(server)
    assert out["html"]["mc-rp-digest"] == _digest_html(server)
    assert out["html"]["mc-rp-scorecard"] == _scorecard_html(server)


@needs_node
@pytest.mark.parametrize("bundle", PARITY.values(), ids=PARITY)
def test_the_script_draws_the_same_table_as_the_server(tmp_path: Path, bundle: dict) -> None:
    snapshot = snapshot_for(tmp_path / "db")
    out = _run_page(tmp_path / "page", snapshot, "report", REPORT_IDS,
                    evals=served(bundle, snapshot["generated_at_epoch"]))
    assert out["evals"] == 1
    _assert_report_matches(out, snapshot, bundle)


def test_values_and_deltas_round_half_up_with_thousands_separators() -> None:
    rounding_weeks = PARITY["rounding and thousands"]["weeks"]
    shown = {
        row.label: report_page._shown(row.kind, report_page._value(row, rounding_weeks, 0))
        for row in report_page.EVAL_ROWS
    }
    assert {label: value for label, value in shown.items() if value is not None} == {
        "Throughput (tickets shipped)": "1,233,567",
        "First-pass approve rate (lifetime)": "13%",
        "Cap rate (lifetime)": "1%",
        "Poll errors": "2",
        "Cycle time p50": "0.3 h",
        "Cycle time p90": "1,234.1 h",
        "Max interventions": "0",
        "Productive spend": "$12,345.68",
        "Wasted spend": "$0.13",
    }


NOV_16 = {"schema": 1, "state": "ok", "skipped": 0, "weeks": [week("2026-11-16", MIDDLE)]}
BOTH_WEEKS = {"schema": 1, "state": "ok", "skipped": 0, "weeks": [
    week("2026-11-23", NEWEST, SINCE, UNTIL), week("2026-11-16", MIDDLE)]}


def polled(tmp_path: Path, actions: list, first: dict) -> tuple[dict, dict]:
    snapshot = snapshot_for(tmp_path / "db")
    epoch = snapshot["generated_at_epoch"]
    assert all(fragment in POLLING for fragment in ("heldEvals.push", "evalsServed = arg", "await act("))
    out = layout.run_harness(
        tmp_path / "page", POLLING, render_static_assets(snapshot)["app.js"], snapshot, "report", REPORT_IDS,
        actions(epoch) if callable(actions) else actions, evals=first(epoch) if callable(first) else first,
    )
    return out, snapshot


@needs_node
def test_the_script_fetches_evals_json_once_per_new_snapshot(tmp_path: Path) -> None:
    out, snapshot = polled(tmp_path, lambda epoch: [
        ["advance", 1], ["poll", {}], ["serve", served(NOV_16, epoch + 30)],
        ["poll", {"generated_at_epoch": epoch + 30}], ["advance", 1], ["poll", {}],
        ["serve", served(PARITY["one week"], epoch + 60)], ["poll", {"generated_at_epoch": epoch + 60}],
        ["advance", 1], ["poll", {}],
    ], lambda epoch: served(NOV_16, epoch))
    assert out["fetches"] == 6
    assert out["evals"] == 3
    _assert_report_matches(out, snapshot, PARITY["one week"])


@needs_node
@pytest.mark.parametrize("sections", [
    {}, {"weekly_digest": DIGEST}, {"model_scorecard": [SCORE_ROW]},
    {"weekly_digest": DIGEST, "model_scorecard": [SCORE_ROW]}, {"weekly_digest": SHADOW_DIGEST},
], ids=["legacy", "digest", "scorecard", "both", "shadow calibration"])
def test_the_script_draws_a_newer_week_with_optional_sections(tmp_path: Path, sections: dict) -> None:
    newer = {**BOTH_WEEKS, **sections}
    out, snapshot = polled(tmp_path, lambda epoch: [
        ["serve", served(newer, epoch + 30)], ["poll", {"generated_at_epoch": epoch + 30}],
    ], lambda epoch: served(NOV_16, epoch))
    _assert_report_matches(out, snapshot, newer)


@needs_node
def test_release_scorecard_poll_preserves_the_existing_report(tmp_path: Path, release_report: str) -> None:
    write_week(tmp_path, GOOD, release_report)
    bundle = collect_weekly(tmp_path)
    assert bundle["release_scorecard"]["current"]["outcomes"] == 5
    out, snapshot = polled(tmp_path, lambda epoch: [
        ["serve", served(bundle, epoch + 30)], ["poll", {"generated_at_epoch": epoch + 30}],
    ], lambda epoch: served(NOV_16, epoch))
    _assert_report_matches(out, snapshot, without(bundle, "release_scorecard"))


@needs_node
def test_a_bundle_older_than_the_snapshot_is_fetched_again_until_the_publish_lands(tmp_path: Path) -> None:
    out, snapshot = polled(tmp_path, lambda epoch: [
        ["poll", {"generated_at_epoch": epoch + 30}],
        ["serve", served(BOTH_WEEKS, epoch + 30)], ["poll", {}], ["poll", {}],
    ], lambda epoch: served(NOV_16, epoch))
    _assert_report_matches(out, snapshot, BOTH_WEEKS)
    assert out["evals"] == 3


@needs_node
def test_a_bundle_newer_than_the_snapshot_is_drawn_and_not_fetched_again(tmp_path: Path) -> None:
    out, snapshot = polled(tmp_path, [["poll", {}], ["poll", {}]], lambda epoch: served(BOTH_WEEKS, epoch + 30))
    _assert_report_matches(out, snapshot, BOTH_WEEKS)
    assert out["evals"] == 1


@needs_node
def test_a_published_bundle_is_drawn_when_a_status_only_push_lands_before_the_next_poll(tmp_path: Path) -> None:
    out, snapshot = polled(tmp_path, lambda epoch: [
        ["serve", served(BOTH_WEEKS, epoch + 30)], ["poll", {"generated_at_epoch": epoch + 31}],
        ["poll", {}], ["poll", {}], ["poll", {}],
    ], lambda epoch: served(NOV_16, epoch))
    _assert_report_matches(out, snapshot, BOTH_WEEKS)


@needs_node
@pytest.mark.parametrize("end", ["drop", "release"], ids=["failed", "answered with the older bundle"])
def test_a_held_fetch_for_an_older_snapshot_leaves_the_newer_one_to_load(tmp_path: Path, end: str) -> None:
    out, snapshot = polled(tmp_path, lambda epoch: [
        ["poll", {"generated_at_epoch": epoch + 30}], [end, None],
        ["serve", served(BOTH_WEEKS, epoch + 30)], ["poll", {}], ["poll", {}],
    ], lambda epoch: {**served(NOV_16, epoch), "hold": True})
    _assert_report_matches(out, snapshot, BOTH_WEEKS)
    assert out["evals"] == 2


PRECISE = 1800000001.1238
GENERATED = re.compile(r'<body data-page="report" data-generated="([^"]*)"')


def published(tmp_path: Path, epoch: float) -> tuple[Path, dict]:
    root = tmp_path / repr(epoch)
    (root / "evals").mkdir(parents=True)
    write_week(root / "evals", BAD, report(MIDDLE))
    write_week(root / "evals", GOOD, dict(report(NEWEST), weekly_digest=DIGEST, model_scorecard=[SCORE_ROW]))
    bundle = collect_weekly(root / "evals")
    snapshot = {**snapshot_for(root / "db"), "generated_at_epoch": epoch, EVALS: bundle}
    write_snapshot_pages(root / "site", snapshot)
    return root / "site", bundle


def polled_published(tmp_path: Path, page: Path, site: Path) -> tuple[dict, dict]:
    attribute = GENERATED.search((page / "report.html").read_text(encoding="utf-8")).group(1)
    stock = "body.attrs['data-generated'] = '1800000000.000';"
    assert stock in POLLING
    harness = POLLING.replace(stock, f"body.attrs['data-generated'] = {json.dumps(attribute)};", 1)
    status, bundle = (json.loads((site / name).read_text(encoding="utf-8")) for name in ("status.json", "evals.json"))
    out = layout.run_harness(
        tmp_path / "page", harness, (site / "app.js").read_text(encoding="utf-8"), status, "report", REPORT_IDS,
        [["poll", {}]] * 4, evals={"status": 200, "body": bundle},
    )
    return out, status


@needs_node
def test_a_bundle_published_at_a_sub_millisecond_epoch_is_fetched_once_and_drawn(tmp_path: Path) -> None:
    site, bundle = published(tmp_path, PRECISE)
    out, status = polled_published(tmp_path, site, site)
    assert out["evals"] == 1
    _assert_report_matches(out, status, bundle)


@needs_node
def test_a_bundle_as_new_as_the_snapshot_is_fetched_once_when_the_page_is_newer(tmp_path: Path) -> None:
    site, _ = published(tmp_path, PRECISE)
    page, _ = published(tmp_path, PRECISE + 30)
    out, _ = polled_published(tmp_path, page, site)
    assert out["evals"] == 1


def test_numbers_past_float_precision_and_range_render_as_a_float_would() -> None:
    huge_weeks = PARITY["past float precision and range"]["weeks"]
    assert {
        row.label: report_page._shown(row.kind, report_page._value(row, huge_weeks, 0))
        for row in report_page.EVAL_ROWS
    } == {
        "Throughput (tickets shipped)": "10,000,000,000,000,000,000,000",
        "First-pass approve rate (lifetime)": f"{1e302:,.0f}%",
        "Cap rate (lifetime)": None,
        "Poll errors": "1,000,000,000,000,000,000,000",
        "Stuck jobs": "9,007,199,254,740,992",
        "Failed jobs": f"{1.5e300:,.0f}",
        "Cycle time p50": None,
        "Cycle time p90": "98,765,432,099,999,996,838,936,576.0 h",
        "Max interventions": None,
        "Wasted wakes": None,
        "Productive spend": None,
        "Wasted spend": "$123,456,789,012,345,669,025,792.00",
    }


DROP = object()
MALFORMED = {
    "week without a name": {"weeks": [without(week("2026-11-23", {}), "week")]},
    "week name not text": {"weeks": [week(7, {})]},
    "week not an object": {"weeks": [None]},
    "week a list": {"weeks": [["2026-11-23"]]},
    "metrics a list": {"weeks": [week("2026-11-23", [])]},
    "metrics null": {"weeks": [week("2026-11-23", None)]},
    "skipped negative": {"skipped": -1},
    "skipped a fraction": {"skipped": 1.5},
    "skipped text": {"skipped": "2"},
    "unknown state": {"state": "fine"},
    "unknown schema": {"schema": 2},
    "no epoch": {"generated_at_epoch": None},
    "a list": None,
    "week name empty": {"weeks": [week("", {})]},
    "week name not a date": {"weeks": [week("2026-02-30", {})]},
    "week name hostile": {"weeks": [week('<img src=x onerror="y">&\'', {})]},
    "weeks oldest first": {"weeks": [week("2026-11-16", {}), week("2026-11-23", {})]},
    "a week twice": {"weeks": [week("2026-11-23", {}), week("2026-11-23", {})]},
    "more weeks than kept": {"weeks": [
        week((date(2026, 11, 23) - timedelta(weeks=n)).isoformat(), {}) for n in range(KEEP + 1)]},
    "metric text": {"weeks": [week("2026-11-23", {"poll-errors": "<b>"})]},
    "metric true": {"weeks": [week("2026-11-23", {"stuck-jobs": True})]},
    "metric unknown": {"weeks": [week("2026-11-23", {"poll-error": 1})]},
    "since not a time": {"weeks": [week("2026-11-23", {}, since="monday")]},
    "until not text": {"weeks": [week("2026-11-23", {}, until=5)]},
    "week without since": {"weeks": [without(BOTH_WEEKS["weeks"][0], "since"), BOTH_WEEKS["weeks"][1]]},
    "week without until": {"weeks": [without(BOTH_WEEKS["weeks"][0], "until"), BOTH_WEEKS["weeks"][1]]},
    "week with an unknown key": {"weeks": [{**BOTH_WEEKS["weeks"][0], "note": "x"}, BOTH_WEEKS["weeks"][1]]},
    "bundle with an unknown key": {"note": "x"},
    "bundle with a prototype key": {"constructor": []},
    "digest without decisions": {"weekly_digest": without(DIGEST, "decisions")},
    "digest unknown key": {"weekly_digest": dict(DIGEST, extra=[])},
    "digest false count": {"weekly_digest": dict(DIGEST, decisions=dict(DIGEST["decisions"], overrule=False))},
    "digest wrong row list": {"weekly_digest": dict(DIGEST, conflict_files={})},
    "digest missing row key": {"weekly_digest": dict(DIGEST, account_totals=[without(DIGEST["account_totals"][0], "jobs")])},
    "shadow calibration not an object": {"weekly_digest": dict(DIGEST, shadow_calibration=[])},
    "shadow calibration unknown key": {"weekly_digest": dict(SHADOW_DIGEST, shadow_calibration=dict(SHADOW, x={}))},
    "shadow calibration false count": {"weekly_digest": dict(DIGEST, shadow_calibration=dict(
        SHADOW, security_scans=dict(SHADOW["security_scans"], critical_high=False)))},
    "scorecard wrong container": {"model_scorecard": {}},
    "scorecard unknown row key": {"model_scorecard": [dict(SCORE_ROW, extra=0)]},
    "scorecard unsafe count": {"model_scorecard": [dict(SCORE_ROW, tickets=2**53)]},
    "scorecard wrong label": {"model_scorecard": [dict(SCORE_ROW, model=None)]},
    "scorecard false measurement": {"model_scorecard": [dict(SCORE_ROW, fail_pct=False)]},
    "scorecard false exit-0 rate": {"model_scorecard": [dict(SCORE_ROW, exit0_fail_pct=False)]},
    "bundle without skipped": {"skipped": DROP},
    "no dir with weeks": {"state": "no dir"},
    "no snapshots with weeks": {"state": "no snapshots"},
    "ok without weeks": {"weeks": []},
    "no dir with skipped": {"state": "no dir", "weeks": [], "skipped": 1},
}


@needs_node
@pytest.mark.parametrize("change", MALFORMED.values(), ids=MALFORMED)
def test_a_malformed_bundle_keeps_the_drawn_table(tmp_path: Path, change: dict | None) -> None:
    def bad(epoch: float) -> dict:
        body = {k: v for k, v in {**served(BOTH_WEEKS, epoch + 30)["body"], **(change or {})}.items() if v is not DROP}
        return {"status": 200, "body": [body] if change is None else body}

    out, snapshot = polled(tmp_path, lambda epoch: [
        ["serve", bad(epoch)], ["poll", {"generated_at_epoch": epoch + 30}], ["poll", {}], ["poll", {}],
    ], lambda epoch: served(NOV_16, epoch))
    _assert_report_matches(out, snapshot, NOV_16)
    assert out["evals"] == 2


@needs_node
@pytest.mark.parametrize("answer", [
    {"status": 401, "body": PARITY["one week"]},
    {"status": 404, "body": PARITY["one week"]},
    {"status": 200, "body": None},
    {"status": 200, "body": {"state": "ok", "skipped": 0, "weeks": "x"}},
    {"status": 200, "body": {"state": "ok", "skipped": 0, "weeks": [{"week": "2026-11-23"}]}},
], ids=["signed out", "missing", "null", "weeks not a list", "week without metrics"])
def test_a_failed_evals_fetch_leaves_the_server_render(tmp_path: Path, answer: dict) -> None:
    snapshot = snapshot_for(tmp_path / "db")
    server_html = report_page.render_main({**snapshot, EVALS: NOV_16})
    if answer["status"] != 200:
        answer = {**answer, "body": {**answer["body"], "generated_at_epoch": snapshot["generated_at_epoch"]}}
    out = layout.run_harness(
        tmp_path / "page", _server_drawn(server_html), render_static_assets(snapshot)["app.js"], snapshot,
        "report", REPORT_IDS, [["advance", 1]], evals=answer,
    )
    assert out["evals"] == 1
    assert out["text"]["mc-rp-week"] == html_unescape(_week_line(server_html)) == "week of 2026-11-16"
    assert out["html"]["mc-rp-tiles"] == _tiles_html(server_html)
    assert "server mc-rp-weekly" in out["html"]["mc-rp-ship"]
    assert "server mc-rp-wakes" in out["html"]["mc-rp-ship"]
    assert out["html"]["mc-rp-digest"] == "<p>server mc-rp-digest</p>"
    assert out["html"]["mc-rp-scorecard"] == "<p>server mc-rp-scorecard</p>"
