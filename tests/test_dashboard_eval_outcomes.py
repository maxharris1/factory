from __future__ import annotations

import json
import re
from html import unescape
from pathlib import Path

import pytest

from lib.dashboard import EVALS, render_static_assets
from lib.dashboard_evals import collect_weekly, evals_json
from lib.dashboard_pages import report
from lib.eval_report import build_metrics, render_metrics_json
from tests.dashboard_test_support import GOOD, needs_node, run_harness, write_week
from tests.test_dashboard import snapshot_for
from tests.test_eval_metrics import _release_db
from tests.test_dashboard_report import IDS, KEYS, POLL_HARNESS


@pytest.fixture(scope="module")
def release_report(tmp_path_factory: pytest.TempPathFactory) -> dict:
    db = _release_db(tmp_path_factory.mktemp("release"))
    since = "2026-11-02T00:00:00Z"
    current = build_metrics(db, since=since, until="2026-11-20T00:00:00Z")
    baseline = build_metrics(db, since=since, until="2026-11-10T00:00:00Z")
    return json.loads(render_metrics_json(current, baseline))


@pytest.fixture(scope="module")
def snapshot(tmp_path_factory: pytest.TempPathFactory) -> dict:
    return snapshot_for(tmp_path_factory.mktemp("db"))


def bundle_for(tmp_path: Path, source: dict, project: str = "all") -> dict:
    write_week(tmp_path, GOOD, source)
    return collect_weekly(tmp_path, project=project)


def outcomes_html(html: str) -> str:
    match = re.search(r'<section class="mc-rp-pan mc-rp-outcomes" id="mc-rp-outcomes">(.*?)</section>', html, re.S)
    assert match, "report renders #mc-rp-outcomes"
    return match.group(1)


def text(html: str) -> str:
    return unescape(re.sub(r"<[^>]+>", " ", html))


def rows(html: str) -> dict[str, list[str]]:
    drawn = {}
    for row in re.findall(r'<div class="mc-rp-g6 mc-rp-tr">(.*?)</div>', html):
        cells = [unescape(v) for v in re.findall(r'<(?:b|span) class="mc-rp-v[^"]*">([^<]*)</', row)]
        drawn[cells[0]] = cells[1:]
    return drawn


def window(key: str) -> report.Window:
    return next(w for w in report.WINDOWS if w.key == key)


def test_the_comparison_names_its_window_cohort_and_sample(
    tmp_path: Path, snapshot: dict, release_report: dict,
) -> None:
    html = outcomes_html(report.render_main({**snapshot, EVALS: bundle_for(tmp_path, release_report)}))
    shown = text(html)
    assert "Measured outcomes" in shown and "all projects · 2026-11-02 to 2026-11-20" in shown
    assert "2026-11-02 to 2026-11-20 against 2026-11-02 to 2026-11-10" in shown
    assert "5 outcomes, 2 settled · baseline 3 outcomes, 1 settled" in shown
    assert "improved" in shown
    drawn = rows(html)
    assert drawn["Escaped defects"] == ["50%", "100%", "-50 pts", "measured", "2 of 3"]
    assert drawn["Cycle time, 90th"] == ["81.6 h", "96.0 h", "-14.4 h", "measured", "3 of 3"]
    assert drawn["Tokens, estimated, change per delivery"] == ["300", "300", "unavailable", "estimated", "1 of 6"]
    assert drawn["Cost, estimated, change per delivery"] == ["unavailable", "unavailable", "unavailable", "unavailable", "0 of 6"]


def test_a_missing_baseline_is_unavailable_never_zero(tmp_path: Path, snapshot: dict, release_report: dict) -> None:
    source = json.loads(json.dumps(release_report))
    del source["baseline"], source["release_scorecard"]["comparison"]
    html = outcomes_html(report.render_main({**snapshot, EVALS: bundle_for(tmp_path, source)}))
    assert "5 outcomes · no baseline" in text(html)
    assert "No baseline report to compare against." in text(html)
    for label, cells in rows(html).items():
        assert cells[1:3] == ["unavailable", "unavailable"], label


@pytest.mark.parametrize(("change", "project", "message"), [
    (lambda source: source.pop("release_scorecard"), "all", "The latest weekly report has no release scorecard."),
    (lambda source: None, "missing/repo", "No outcomes for this cohort in the latest weekly report."),
    (lambda source: source["release_scorecard"]["rows"][0]["escape_rate"].update(label="raw"), "all",
     "The latest weekly report's scorecard could not be read."),
], ids=["unsupported", "no data", "invalid"])
def test_an_unreadable_or_empty_scorecard_says_so(
    tmp_path: Path, snapshot: dict, release_report: dict, change, project: str, message: str,
) -> None:
    source = json.loads(json.dumps(release_report))
    change(source)
    html = outcomes_html(report.render_main({**snapshot, EVALS: bundle_for(tmp_path, source, project)}))
    assert f'<p class="mc-rp-empty">{message.replace(chr(39), "&#x27;")}</p>' in html
    assert "mc-rp-tr" not in html


def test_no_bundle_says_no_scorecard_yet(snapshot: dict) -> None:
    html = outcomes_html(report.render_main({k: v for k, v in snapshot.items() if k != EVALS}))
    assert "No release scorecard yet." in text(html)


def test_the_note_follows_the_selected_window(tmp_path: Path, snapshot: dict, release_report: dict) -> None:
    snap = {**snapshot, EVALS: bundle_for(tmp_path, release_report)}
    notes = {key: text(outcomes_html(report.render_main(snap, window(key)))) for key in KEYS}
    assert "Throughput above shows week of 2026-11-23." in notes["week"]
    assert all("always covers the latest weekly report's window" in note for note in notes.values())


@needs_node
@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("state", ["ok", "unsupported"])
def test_the_script_redraws_the_server_comparison_for_each_window(
    tmp_path: Path, snapshot: dict, release_report: dict, key: str, state: str,
) -> None:
    source = json.loads(json.dumps(release_report))
    if state == "unsupported":
        source.pop("release_scorecard")
    bundle = bundle_for(tmp_path, source)
    snap = {**snapshot, EVALS: bundle}
    served = {"status": 200, "body": {**json.loads(evals_json(bundle)), "generated_at_epoch": snap["generated_at_epoch"]}}
    out = run_harness(tmp_path / "page", POLL_HARNESS, render_static_assets(snap)["app.js"], snap, "report",
                      [*IDS, "mc-rp-outcomes"], [["press", ["data-window", key]]], evals=served)
    assert out["html"]["mc-rp-outcomes"] == outcomes_html(report.render_main(snap, window(key)))


def test_a_saved_total_comparison_is_redrawn_per_delivery(tmp_path: Path, snapshot: dict, release_report: dict) -> None:
    source = json.loads(json.dumps(release_report))
    cells = {
        "current": {"escape_rate": (0.0, 2, 2), "cost_usd_measured": (3.0, 2, 2), "tokens_measured": (4000, 2, 2)},
        "baseline": {"escape_rate": (0.0, 4, 4), "cost_usd_measured": (4.0, 4, 4), "tokens_measured": (6000, 4, 4)},
    }
    for side, report_json in (("current", source), ("baseline", source["baseline"])):
        [row] = [r for r in report_json["release_scorecard"]["rows"] if (r["project"], r["period"]) == ("all", "all")]
        for name, (value, covered, total) in cells[side].items():
            row[name].update(value=value, covered=covered, total=total)
    [saved] = [r for r in source["release_scorecard"]["comparison"] if r["project"] == "all"]
    saved["delta"].update(escape_rate=0.0, cost_usd_measured=-1.0, tokens_measured=-2000)
    saved["assessment"] = "improved"
    html = outcomes_html(report.render_main({**snapshot, EVALS: bundle_for(tmp_path, source)}))
    drawn = rows(html)
    assert drawn["Cost, measured, change per delivery"][:3] == ["$3.00", "$4.00", "+$0.50"]
    assert drawn["Tokens, measured, change per delivery"][:3] == ["4,000", "6,000", "+500"]
    assert drawn["Escalations, change per delivery"][2] == "+0.3"
    assert "mixed" in text(html) and "improved" not in text(html)
