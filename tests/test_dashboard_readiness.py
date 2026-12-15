from pathlib import Path

import pytest

from lib.dashboard import EVALS, render_static_assets
from lib.dashboard_pages import report
from tests.dashboard_test_support import _inner, _snapshot, needs_node, run_harness
from tests.test_dashboard_report import NEWEST, OLDER, POLL_HARNESS, _bundle, _served

PANEL = "mc-rp-readiness"
ALPHA = "demo/alpha"
BETA = "demo/beta"


@pytest.fixture
def snapshot(tmp_path: Path) -> dict:
    assessment = {
        "version": 1, "repo": ALPHA,
        "items": [
            {"check": "config", "status": "ready", "links": ["private-log"]},
            {"check": "build", "status": "missing"},
            {"check": "browser", "status": "inapplicable"},
            {"check": "pilot", "status": "failed", "detail": "private-detail"},
        ],
        "knowledge_gaps": ["Proof journeys <alpha>"],
    }
    projects = [{"repo": ALPHA, "readiness": assessment}, {"repo": BETA}]
    return {**_snapshot(tmp_path), EVALS: _bundle(NEWEST, OLDER), "projects": projects}


def test_readiness_shows_check_states_and_gaps_without_raw_evidence(snapshot: dict) -> None:
    panel = _inner(report.render_main(snapshot), PANEL)
    assert "Project readiness" in panel
    assert f'data-project="{ALPHA}" aria-pressed="true"' in panel
    for name, state in [("config", "Verified"), ("build", "Missing"), ("browser", "Inapplicable"), ("pilot", "Failed")]:
        assert f"<span>{name}</span><b>{state}</b>" in panel
    assert "Knowledge gaps" in panel and "Proof journeys &lt;alpha&gt;" in panel
    assert "private-" not in panel


@pytest.mark.parametrize("change", [
    {"version": 2}, {"repo": BETA}, {"items": []}, {"items": [{"check": "build", "status": "unknown"}]},
])
def test_unusable_assessment_shows_no_proof(snapshot: dict, change: dict) -> None:
    snapshot["projects"][0]["readiness"].update(change)
    panel = _inner(report.render_main(snapshot), PANEL)
    assert "No assessment" in panel and "Proof journeys" not in panel


def test_missing_knowledge_is_distinct_from_no_gaps(snapshot: dict) -> None:
    data = snapshot["projects"][0]["readiness"]
    del data["knowledge_gaps"]
    panel = _inner(report.render_main(snapshot), PANEL)
    assert "Verified" in panel and "Not assessed" in panel
    data["knowledge_gaps"] = []
    panel = _inner(report.render_main(snapshot), PANEL)
    assert "none recorded" in panel and "Not assessed" not in panel


@needs_node
def test_project_and_window_changes_clear_unrelated_proof(tmp_path: Path, snapshot: dict) -> None:
    snapshot["projects"][0]["readiness"]["window"] = "week"
    later = {**snapshot, "generated_at_epoch": snapshot["generated_at_epoch"] + 5, "projects": [{"repo": ALPHA}]}
    actions = [
        ["snap", [PANEL]],
        ["press", ["data-window", "four_weeks"]], ["snap", [PANEL]],
        ["press", ["data-window", "week"]], ["snap", [PANEL]],
        ["focus", ["data-project", BETA]], ["press", ["data-project", BETA]],
        ["focused", "data-project"], ["snap", [PANEL]],
        ["press", ["data-window", "all"]], ["snap", [PANEL]],
        ["press", ["data-project", ALPHA]], ["press", ["data-window", "week"]], ["poll", later],
    ]
    out = run_harness(
        tmp_path, POLL_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "report",
        ["mc-rp-tiles", "mc-rp-windows", PANEL], actions, evals=_served(snapshot[EVALS], snapshot["generated_at_epoch"]),
    )
    first, four, week, other, every = [step["snap"][PANEL] for step in out["steps"] if "snap" in step]
    assert first == week == _inner(report.render_main(snapshot), PANEL)
    assert other == every
    assert f'data-project="{BETA}" aria-pressed="true"' in other
    assert ["button", BETA] in [step["focused"] for step in out["steps"] if "focused" in step]
    for panel in (four, other, out["html"][PANEL]):
        assert "No assessment" in panel and "Proof journeys" not in panel and "Verified" not in panel
