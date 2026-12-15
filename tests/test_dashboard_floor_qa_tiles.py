from pathlib import Path

from lib.dashboard import render_static_assets
from tests import test_dashboard_floor as floor, test_dashboard_mc_browser
from tests.dashboard_test_support import _open, _snapshot, needs_chrome, needs_node, run_harness
from tests.test_qa_dashboard_lane import _drawer_button, _load_lane

floor_lane = test_dashboard_mc_browser.floor_lane


@needs_chrome
def test_signed_in_floor_qa_tiles(floor_lane) -> None:
    chrome, url = floor_lane
    chrome.send("Emulation.setDeviceMetricsOverride", chrome.session, width=1440, height=900,
                deviceScaleFactor=1, mobile=False)
    _open(chrome, url + "session-drawer/", "document.querySelector('#drawer-jobs')")
    job = chrome.run(r"document.querySelector('#drawer-jobs').textContent.match(/live: (\w+)/)[1]")
    agent = f"""document.querySelector('a.tile[href$="&job={job}"]')"""
    _open(chrome, url, agent)
    chrome.run(f"{agent}.click()")
    chrome.wait_for("!!document.querySelector('.rv-auth button')", "run sign-in")
    chrome.run("document.querySelector('.rv-auth button').click()")
    chrome.wait_for("!!document.querySelector('#run-rail button.rr-step')", "signed in")
    _open(chrome, url, "document.querySelector('#link-text')?.textContent === 'LIVE'")
    chrome.run("document.fonts.ready.then(() => true)")
    tiles = "[...document.querySelectorAll('#fl-qa .tile')]"
    assert chrome.run(f"{tiles}.length") == 4
    chrome.wait_for(f"{tiles}.every(t => t.offsetHeight === {agent}.offsetHeight)", "desktop tile heights")
    assert chrome.run(rf"""{tiles}.every(t => t.matches('a[href]') && !t.querySelector('a, button')
        && t.querySelector('.chip').textContent === 'qa' && /factory#\d+/.test(t.textContent)
        && t.textContent.includes('scenarios') && !t.textContent.includes('T+ —'))""")
    assert "Open lane" not in chrome.run("document.body.innerText")
    assert chrome.run(f"{tiles}.some(t => t.textContent.includes('Starting'))")
    lane = _load_lane()
    run = lane.DRAWER_QA_CHECKPOINT_RUN
    href = f"ticket.html#t=maxharris1%2Ffactory%237&qa={run}&lane=1"
    tile = f"""document.querySelector('#fl-qa a[href="{href}"]')"""
    chrome.wait_for(f"{tile}.textContent.includes('2 of 4 scenarios')", "two completed checkpoints")
    chrome.wait_for(f"{tile}.textContent.includes('The sign-off bar stayed disabled')", "checkpoint note")
    assert "fix: keep QA evidence links after #5" in chrome.run(f"{tile}.textContent")
    assert _drawer_button(url.rstrip("/"), lane, "checkpoint") == "checkpoint qa-3"
    chrome.wait_for(f"{tile}.textContent.includes('3 of 4 scenarios')", "live progress")
    assert chrome.run(f"{tile}.querySelectorAll('.bad').length") == 1
    assert chrome.run(f"{tile}.querySelector('i:nth-child(2)').classList.contains('bad')")
    chrome.send("Emulation.setDeviceMetricsOverride", chrome.session, width=390, height=844,
                deviceScaleFactor=1, mobile=True)
    chrome.wait_for(f"{tile}.offsetHeight === {agent}.offsetHeight", "phone tile height")
    assert chrome.run(f"""document.documentElement.scrollWidth === 390 &&
        {tiles}.every((t, i, a) => t.offsetWidth === {agent}.offsetWidth &&
            (!i || t.getBoundingClientRect().top >= a[i-1].getBoundingClientRect().bottom))""")
    chrome.run(f"{tile}.querySelector('.chip').click()")
    chrome.wait_for(f"location.pathname + location.hash === '/{href}'", "QA lane address")


@needs_node
def test_lane_stream_follows_the_tile_across_polls(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    snapshot["qa"]["lanes"] = [floor.QA_TICKET]
    later = dict(snapshot, generated_at_epoch=snapshot["generated_at_epoch"] + 1)
    empty = dict(snapshot, generated_at_epoch=later["generated_at_epoch"] + 1, qa={"lanes": []})
    harness = floor.EVENT_SOURCE + floor._floor_harness(floor.SIGNED_IN, [])
    out = run_harness(tmp_path, harness, render_static_assets(snapshot)["app.js"], snapshot, "floor", ["fl-work"],
                      [["poll", later], ["poll", empty]])
    url = "/api/jobs/" + "".join(floor.QA_TICKET["lane"]) + "/stream"
    assert [s for s in out["steps"] if "stream" in s] == [
        {"stream": "open", "url": url}, {"stream": "close", "url": url}
    ]
