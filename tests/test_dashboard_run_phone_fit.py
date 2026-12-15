from pathlib import Path

import pytest

from tests.dashboard_test_support import needs_chrome, needs_node
from tests.test_dashboard_run_phone import CLOSED, MEASURE, _run_view_page, _tap
from tests.test_dashboard_run_rail import HEAD, STEPS, _heads, _plan
from tests.test_dashboard_run_view import _frames, _job_snapshot, _running
from tests.test_dashboard_ticket_view import _with_ids


@needs_node
def test_phone_summary_shows_both_test_counts_and_cost(tmp_path: Path) -> None:
    snapshot = _job_snapshot(tmp_path)
    _running(snapshot)["telemetry"].update(tests_passed=48, tests_failed=1, cost_usd=0.42)
    (head,) = _heads(tmp_path, snapshot, [*_frames(_plan(1, STEPS)), HEAD])
    assert "Step 2 of 3 · tests 48 · 1 · $0.42" in head["text"]


@needs_chrome
def test_a_live_run_at_390_shows_its_strip_and_no_pulse_row(tmp_path: Path) -> None:
    with _run_view_page(tmp_path, 390, 844, ended=False) as chrome:
        at = chrome.run(MEASURE)
        chrome.send("Emulation.setEmulatedMedia", chrome.session,
                    features=[{"name": "prefers-reduced-motion", "value": "no-preference"}])
        frame = "document.querySelector('.rv-strip canvas').toDataURL()"
        chrome.wait_for(f"{frame} !== '{chrome.run(frame)}'", "the live strip to animate")
        assert not chrome.run(r"/\b(working|waiting)\b/i.test(document.querySelector('#topbar').innerText)")
        for selector in ("#mc-pulse", ".statusline"):
            assert not chrome.run(f"document.querySelector('{selector}').getClientRects().length")
    assert at["strip"]["height"] == 10 and at["strip"]["bottom"] <= at["head"]["top"]
    assert at["thread"]["height"] > 422 and at["page"]["width"] == 390


@needs_chrome
@pytest.mark.parametrize("quiet", [120, 200])
def test_a_live_run_at_390_gives_the_thread_440px(tmp_path: Path, quiet: int) -> None:
    snapshot = _job_snapshot(tmp_path)
    _running(snapshot)["telemetry"]["last_activity_age_seconds"] = quiet
    with _run_view_page(tmp_path, 390, 844, ended=False, snapshot=snapshot) as chrome:
        at = chrome.run(MEASURE)
        assert chrome.run("document.querySelector('.rv-input').offsetHeight") == 44
        assert chrome.run("document.querySelector('.rr-last').offsetHeight > 0") == (quiet > 120)
        assert chrome.run("""(() => {
            const elapsed = document.querySelector('.rr-elapsed'), time = document.createRange();
            time.selectNodeContents(elapsed);
            const summary = document.querySelector('.rr-sum-text');
            return time.getClientRects().length === 1 &&
                time.getBoundingClientRect().right <= document.querySelector('.rv-controls').getBoundingClientRect().left &&
                summary.scrollWidth <= summary.clientWidth && summary.scrollHeight <= summary.clientHeight;
        })()""")
    assert at["page"] == {"width": 390, "height": 844, "top": 0}
    assert at["thread"]["height"] >= 440, at
    assert 0 <= at["head"]["top"] < at["head"]["bottom"] <= at["thread"]["top"]
    assert at["thread"]["bottom"] <= at["composer"]["top"] < at["composer"]["bottom"] <= at["tabs"]["top"]


@needs_chrome
def test_phone_tap_targets_are_44px(tmp_path: Path) -> None:
    snapshot = _job_snapshot(tmp_path)
    row = _running(snapshot)
    live = row["job_parts"]
    _with_ids(snapshot)
    row["job_parts"] = row["flow"]["visits"][-1]["jobs"][0]["job_parts"] = live
    with _run_view_page(tmp_path, 390, 844, ended=False, snapshot=snapshot) as chrome:
        def heights(selector: str) -> list[float]:
            return chrome.run(f"[...document.querySelectorAll('{selector}')].map(n => n.getBoundingClientRect().height)")

        links = heights("a.tb-pick")
        _tap(chrome, ".tb-open")
        chrome.wait_for("!" + CLOSED, "ticket sheet")
        toggles = heights("dialog.rr-sheet .tb-toggle")
        _tap(chrome, ".rr-sheet-close")
        chrome.wait_for(CLOSED, "ticket sheet closed")
        _tap(chrome, ".rr-sum")
        chrome.wait_for("!" + CLOSED, "rail sheet")
        steps = heights("dialog.rr-sheet .rr-step")
    assert len(links) == 4 and min(links) >= 44, links
    assert len(toggles) >= 3 and min(toggles) >= 44, toggles
    assert steps and min(steps) >= 44, steps


@needs_chrome
def test_an_ended_run_at_390_orders_comment_then_open(tmp_path: Path) -> None:
    with _run_view_page(tmp_path, 390, 844, ended=True) as chrome:
        at = chrome.run(MEASURE)
        buttons = chrome.run("""[...document.querySelectorAll('#run-composer > .re-open')]
            .sort((a, b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left)
            .map(b => b.innerText)""")
        assert chrome.run("document.querySelector('.rr-last').offsetHeight > 0")
    assert buttons[0] == "Comment on the PR…" and buttons[1].startswith("Open ")
    assert at["page"] == {"width": 390, "height": 844, "top": 0} and at["scrollers"] == ["run-thread"]
    assert at["strip"]["height"] == 10


@needs_chrome
def test_at_1440_the_shell_keeps_its_pulse_row_and_status_line(tmp_path: Path) -> None:
    with _run_view_page(tmp_path, 1440, 900, ended=False) as chrome:
        assert chrome.run("""(() => {
            const pulse = document.querySelector('#mc-pulse'), status = document.querySelector('.statusline');
            return getComputedStyle(pulse).display === 'flex' && pulse.offsetHeight >= 36 &&
                getComputedStyle(status).position === 'sticky' && status.offsetHeight === 32 &&
                status.getBoundingClientRect().bottom === innerHeight;
        })()""")
