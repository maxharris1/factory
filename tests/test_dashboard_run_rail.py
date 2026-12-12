from pathlib import Path

import pytest

from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import _Chrome, _open, needs_chrome, needs_node, run_harness
from tests.test_dashboard_run_view import HARNESS, SIGNED_IN, _finished_job, _frames, _job_snapshot, _running
from tests.test_dashboard_story import RUNNING, STORY_IDS, _patched, _query
from tests.test_dashboard_ticket_view import HASH
from tests.test_qa_dashboard_lane import _drawer_button, _load_lane, boot, ready_url

pytestmark = needs_node
PLAN = ["plan", None]
READ = {"text": "Read the drawer", "status": "done"}
RENDER = {"text": "Render tool cards", "status": "in_progress"}
WRITE = {"text": "Write the tests", "status": "pending"}
STEPS = [READ, RENDER, WRITE]

RAIL = _patched(HARNESS, [
    ("  scrollIntoView() {}", "  scrollIntoView() { steps.push({scroll: [this.className, this.attrs['data-seq']]}); }"),
    ("    } else if (kind === 'record') {", """
    } else if (kind === 'cards') {
      const rail = pick({id: 'run-rail'});
      const all = (node, test) => node.children.flatMap(c => (test(c) ? [c] : []).concat(all(c, test)));
      const texts = (node, tag) => all(node, n => n.tagName === tag).map(n => n.textContent);
      const [tests] = all(rail, n => n.classList.contains('rr-tests') && n.tagName === 'details');
      const [run] = all(rail, n => n.classList.contains('rr-run'));
      const [facts] = all(run, n => n.tagName === 'details');
      steps.push({cards: {shown: rail.children.filter(n => !n.hidden).map(n => n.className.split(' ').pop()),
        tests: tests.hidden ? null : {text: tests.textContent,
          bar: all(tests, n => n.classList.contains('rr-tests-bar')).flatMap(b => b.children.map(c => c.className)),
          red: all(tests, n => n.tagName === 'span' && n.classList.contains('rr-fail') && n.textContent).map(n => n.textContent)},
        run: {title: run.children[0].textContent, tiles: all(run, n => n.className === 'rr-tile').map(n => texts(n, 'b').concat(texts(n, 'span'))),
          rows: texts(run, 'dt').map((dt, i) => [dt, texts(run, 'dd')[i]]),
          facts: {open: !!facts.open, text: facts.textContent}}}});
    } else if (kind === 'open-facts') {
      const rail = pick({id: 'run-rail'});
      const all = (node, test) => node.children.flatMap(c => (test(c) ? [c] : []).concat(all(c, test)));
      all(rail, n => n.className === 'rr-facts')[0].open = true;
    } else if (kind === 'plan') {
      const rail = pick({id: 'run-rail'}).children[0];
      const all = (node, test) => node.children.flatMap(c => (test(c) ? [c] : []).concat(all(c, test)));
      const tags = tag => all(rail, n => n.tagName === tag).map(n => n.textContent);
      const bar = find(rail, n => n.classList.contains('rr-bar'));
      steps.push({plan: {text: rail.textContent, buttons: tags('button'), dropped: tags('del'),
        segments: bar ? bar.children.map(n => n.className) : [],
        squares: all(rail, n => n.closest('li') && n.classList.contains('rv-mark')).map(n => n.className)}});
    } else if (kind === 'record') {"""),
])


CARDS = ["cards", None]


def _plan(seq: int, steps: list[dict]) -> dict:
    return {"kind": "plan", "seq": seq, "ts": 100 + seq, "plan": steps}


def _rail(tmp_path: Path, snapshot: dict, actions: list, where: str = _query(RUNNING)) -> list:
    out = run_harness(tmp_path, RAIL, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                      actions, where, tickets_json(snapshot), SIGNED_IN)
    return [s.get("plan") or s.get("cards") or s["scroll"] for s in out["steps"] if {"plan", "cards", "scroll"} & set(s)]


@pytest.mark.parametrize("stream", [False, True])
def test_no_plan_published_with_or_without_a_stream(tmp_path: Path, stream: bool) -> None:
    snapshot = _job_snapshot(tmp_path)
    _running(snapshot)["telemetry"].update(plan=None, has_stream=stream)
    (empty,) = _rail(tmp_path, snapshot, [PLAN])
    assert "No plan published" in empty["text"] and not empty["segments"]


def test_a_completed_plan_stays_complete_on_replay(tmp_path: Path) -> None:
    (ended,) = _rail(tmp_path, _job_snapshot(tmp_path), [*_frames(_plan(1, [READ])), ["end", None], PLAN])
    assert "1 of 1 done" in ended["text"] and "plan dropped" not in ended["text"]
    assert not ended["dropped"]


def test_plan_stream_replaces_the_seed_and_advances_segments_and_squares(tmp_path: Path) -> None:
    complete = [dict(p, status="done") for p in STEPS]
    seed, live, done, cleared = _rail(tmp_path, _job_snapshot(tmp_path), [
        PLAN, *_frames(_plan(1, STEPS)), PLAN, *_frames(_plan(2, complete), _plan(1, STEPS)), ["poll", {}], PLAN,
        *_frames(_plan(3, [])), PLAN])
    assert "2 of 6 done" in seed["text"]
    assert "1 of 3 done" in live["text"] and all(p["text"] in live["text"] for p in STEPS)
    assert live["segments"] == live["squares"] == ["rv-mark rv-mark-" + p["status"] for p in STEPS]
    assert live["buttons"] == [RENDER["text"]]
    assert "3 of 3 done" in done["text"]
    assert done["segments"] == done["squares"] == ["rv-mark rv-mark-done"] * 3
    assert "No plan published" in cleared["text"] and not cleared["segments"]


@pytest.mark.parametrize("end", [["end", None], ["error", 2]])
def test_only_unfinished_steps_are_struck_when_the_run_ends(tmp_path: Path, end: list) -> None:
    live, ended = _rail(tmp_path, _job_snapshot(tmp_path), [*_frames(_plan(1, STEPS)), PLAN, end, PLAN])
    assert not live["dropped"] and "plan dropped" not in live["text"]
    assert ended["dropped"] == [RENDER["text"], WRITE["text"]]
    assert "plan dropped" in ended["text"] and "1 of 3 done" in ended["text"]


@pytest.mark.parametrize("stream", [False, True])
def test_finished_job_uses_its_own_final_plan(tmp_path: Path, stream: bool) -> None:
    snapshot = _job_snapshot(tmp_path)
    job = _finished_job(snapshot, stream)
    snapshot["telemetry"]["recent"] = [{"job": "deadbeef", "plan": [READ]}, {"job": job[:8], "plan": STEPS}]
    (ended,) = _rail(tmp_path, snapshot, [PLAN], HASH + "&job=" + job)
    assert "plan dropped" in ended["text"] and ended["dropped"] == [RENDER["text"], WRITE["text"]]


def test_clicking_a_plan_step_scrolls_to_its_latest_chapter(tmp_path: Path) -> None:
    write = [READ, dict(RENDER, status="done"), dict(WRITE, status="in_progress")]
    scrolls = _rail(tmp_path, _job_snapshot(tmp_path), [
        *_frames(_plan(1, STEPS), _plan(2, write), _plan(3, STEPS)),
        ["click", {"button": WRITE["text"]}], ["click", {"button": RENDER["text"]}]])
    assert scrolls == [["rv-chapter", "2"], ["rv-chapter", "3"]]


def _check_chapter_jump(chrome: _Chrome) -> None:
    bounds = """['#run-thread', 'li.rv-chapter'].map(selector => {
        const {top, bottom} = document.querySelector(selector).getBoundingClientRect();
        return [top, bottom];
    })"""
    (top, _), (_, end) = chrome.run(bounds)
    assert end <= top
    chrome.run("document.querySelector('#run-rail button.rr-step').click()")
    (top, bottom), (start, end) = chrome.run(bounds)
    assert top <= start < end <= bottom


@needs_chrome
def test_plan_click_brings_the_whole_chapter_inside_the_thread(tmp_path: Path) -> None:
    lane = _load_lane()
    chrome = _Chrome(tmp_path / "profile")
    process = boot(tmp_path, 0)
    try:
        origin = ready_url(process).rstrip("/")
        chrome.send("Emulation.setDeviceMetricsOverride", chrome.session, width=1440, height=900,
                    deviceScaleFactor=1, mobile=False)
        _open(chrome, origin + "/session-drawer/", "document.querySelector('#drawer-jobs')")
        job = chrome.run(r"document.querySelector('#drawer-jobs').textContent.match(/live: (\w+)/)[1]")
        live = f"""document.querySelector('button[data-drawer-job="{job}"]')"""
        _open(chrome, origin + "/", live)
        ticket = chrome.run(f"{live}.closest('.tile-wrap').querySelector('a.tile').href")
        _open(chrome, f"{ticket}&job={job}", "document.querySelector('.rv-auth button')")
        chrome.run("document.querySelector('.rv-auth button').click()")
        chrome.wait_for("document.querySelector('#run-rail button.rr-step')?.textContent === 'Render tool cards'",
                        "linked plan step")
        last = _drawer_button(origin, lane, "burst").split("-")[-1]
        chrome.wait_for(f"document.querySelector('.rv-rows li:last-child').textContent === 'frame {last}'",
                        "last burst frame")
        _check_chapter_jump(chrome)

        _drawer_button(origin, lane, "end")
        chrome.wait_for("document.querySelector('#run-head').textContent === 'REPLAY'", "replay")
        chrome.run("const thread = document.querySelector('#run-thread'); thread.scrollTop = thread.scrollHeight")
        _check_chapter_jump(chrome)
    finally:
        chrome.close()
        process.kill()
        process.wait(timeout=10)


def _telemetry(snapshot: dict, **values) -> dict:
    _running(snapshot)["telemetry"].update(values)
    return snapshot


def test_a_job_with_no_test_runs_has_no_tests_card(tmp_path: Path) -> None:
    snapshot = _telemetry(_job_snapshot(tmp_path), test_runs=0, tests_passed=None, tests_failed=None)
    (cards,) = _rail(tmp_path, snapshot, [CARDS])
    assert cards["tests"] is None and cards["shown"] == ["rr-plan", "rr-run"]


def test_tests_card_reads_runs_a_bar_and_failed_in_red(tmp_path: Path) -> None:
    snapshot = _telemetry(_job_snapshot(tmp_path), test_runs=2, tests_passed=48, tests_failed=1)
    (cards,) = _rail(tmp_path, snapshot, [CARDS])
    assert cards["shown"] == ["rr-plan", "rr-tests", "rr-run"]
    assert cards["tests"] == {"text": "Tests \u00b7 2 runs48 passed \u00b7 1 failed", "bar": ["rr-pass", "rr-fail"],
                              "red": ["1 failed"]}


def test_this_run_shows_tiles_then_rows_then_closed_run_facts(tmp_path: Path) -> None:
    snapshot = _telemetry(_job_snapshot(tmp_path), cost_usd=0.42, tokens_in=184000, tokens_cached=152720,
                          tokens_known=True, tokens_out=9400, commands=7, tool_calls_total=29, files_touched=4,
                          subagents=[{"kind": "Explore", "description": "d", "status": "finished"}])
    (cards,) = _rail(tmp_path, snapshot, [CARDS])
    run = cards["run"]
    assert run["title"] == "This run"
    assert run["tiles"] == [["$0.42", "cost"], ["184k", "tokens in \u00b7 83% cached"]]
    assert run["rows"] == [["tool calls", "29"], ["files touched", "4"], ["sub-agents", "1 finished"]]
    assert run["facts"]["open"] is False
    assert run["facts"]["text"].startswith("run facts9.4k tokens out \u00b7 7 commands")


def test_a_number_with_no_reading_says_so_instead_of_zero(tmp_path: Path) -> None:
    snapshot = _telemetry(_job_snapshot(tmp_path), cost_usd=None, tokens_known=False, subagents=None)
    (cards,) = _rail(tmp_path, snapshot, [CARDS])
    run = cards["run"]
    assert run["tiles"] == [["no reading", "cost"], ["no reading", "tokens in"]]
    assert run["rows"][2] == ["sub-agents", "no reading"]
    assert "no reading tokens out" in run["facts"]["text"]


@pytest.mark.parametrize("stream", [False, True])
def test_a_finished_job_reads_this_run_final_from_telemetry_recent(tmp_path: Path, stream: bool) -> None:
    snapshot = _job_snapshot(tmp_path)
    job = _finished_job(snapshot, stream)
    snapshot["telemetry"]["recent"] = [
        {"job": "deadbeef", "cost_usd": 9.99},
        {"job": job[:8], "finished": True, "cost_usd": 0.31, "tokens_in": 96000, "tokens_cached": 68160,
         "tokens_known": True, "tool_calls_total": 30, "files_touched": 0, "subagents": [], "test_runs": 0}]
    (cards,) = _rail(tmp_path, snapshot, [CARDS], HASH + "&job=" + job)
    run = cards["run"]
    assert run["title"] == "This run \u00b7 final" and cards["tests"] is None
    assert run["tiles"] == [["$0.31", "cost"], ["96k", "tokens in \u00b7 71% cached"]]
    assert run["rows"] == [["tool calls", "30"], ["files touched", "0"], ["sub-agents", "none"]]


def test_a_finished_job_outside_telemetry_recent_reads_no_reading(tmp_path: Path) -> None:
    snapshot = _job_snapshot(tmp_path)
    job = _finished_job(snapshot, False)
    snapshot["telemetry"]["recent"] = []
    (cards,) = _rail(tmp_path, snapshot, [CARDS], HASH + "&job=" + job)
    run = cards["run"]
    assert run["title"] == "This run \u00b7 final"
    assert [t[0] for t in run["tiles"]] == ["no reading"] * 2
    assert [v for _, v in run["rows"]] == ["no reading"] * 3


def test_stream_sub_agents_update_the_row_and_run_facts_stay_open_across_polls(tmp_path: Path) -> None:
    agents = {"kind": "subagent", "seq": 1, "ts": 101, "subagents": [
        {"id": 1, "kind": "Explore", "description": "a", "status": "finished", "started_at": 100, "finished_at": 101},
        {"id": 2, "kind": "Explore", "description": "b", "status": "failed", "started_at": 100, "finished_at": 101}]}
    snapshot = _job_snapshot(tmp_path)
    before, after = _rail(tmp_path, snapshot, [
        CARDS, *_frames(agents), ["open-facts", None], ["poll", {}], CARDS])
    assert before["run"]["rows"][2] == ["sub-agents", "1 running"]
    assert after["run"]["rows"][2] == ["sub-agents", "1 finished \u00b7 1 failed"]
    assert after["run"]["facts"]["open"] is True


@pytest.mark.parametrize(("passed", "failed"), [(None, None), (0, 0), (None, 3), (5, None)])
def test_tests_card_keeps_a_neutral_bar_when_there_is_no_ratio(tmp_path: Path, passed, failed) -> None:
    snapshot = _telemetry(_job_snapshot(tmp_path), test_runs=2, tests_passed=passed, tests_failed=failed)
    (cards,) = _rail(tmp_path, snapshot, [CARDS])
    assert cards["tests"]["bar"] == ["rr-none"]


def _finished_replay(tmp_path: Path, recent: list) -> tuple[list, str]:
    snapshot = _job_snapshot(tmp_path)
    job = _finished_job(snapshot, True)
    snapshot["telemetry"]["recent"] = [dict(r, job=job[:8]) for r in recent]
    running = {"kind": "subagent", "seq": 1, "ts": 101, "subagents": [
        {"id": 1, "kind": "Explore", "description": "a", "status": "running", "started_at": 100}]}
    return _rail(tmp_path, snapshot, [*_frames(running), ["end", None], ["poll", {}], CARDS],
                 HASH + "&job=" + job), job


@pytest.mark.parametrize(("recent", "row"), [
    ([{"finished": True, "subagents": [{"kind": "Explore", "description": "a", "status": "finished"}]}], "1 finished"),
    ([], "no reading")])
def test_a_finished_replay_keeps_its_sub_agents_from_telemetry_recent(tmp_path: Path, recent: list, row: str) -> None:
    (cards,), _ = _finished_replay(tmp_path, recent)
    assert cards["run"]["title"] == "This run · final"
    assert cards["run"]["rows"][2] == ["sub-agents", row]
