import json
from pathlib import Path
from urllib.parse import quote

import pytest

from lib.verify_run_probe import ERROR_LIMIT, TEXT_LIMIT, bounded_errors, judge
from scripts import verify_dashboard
from scripts.verify_dashboard import PHONE, by_text, inspect, measure
from tests.dashboard_test_support import CHROME, needs_chrome

DESKTOP = (1440, 900)
REPAIRED = ".qp-head>.qa-facts{font-size:12px}"

# Stand-ins for the #5392 controls, so CI needs no Git history: labels measured 21 and 19.5 px at d65d5885.
PLANTED = {
    "old layout": (["qa-1", "qa-2", "qa-3", "qa-4"], 690, REPAIRED),
    "enlarged labels": (["qa-2", "qa-4", "qa-1", "qa-3"], 380,
                        ".qp-head>.qa-facts{font-size:21px}"
                        "@media (max-width:480px){.qp-head>.qa-facts{font-size:19.5px}}"),
    "repaired": (["qa-2", "qa-4", "qa-1", "qa-3"], 380, REPAIRED),
}

PAGE = """<!doctype html><style>
body{margin:0;font:14px sans-serif}
.qa-cols{display:grid;grid-template-columns:%dpx minmax(0,1fr);gap:16px}
.qp-head{font:500 18px/1.3 sans-serif}
@media (max-width:900px){.qa-cols{grid-template-columns:minmax(0,1fr)}}
%s
</style>
<div class="qa-cols"><div class="qa-left"><table>%s
<tr class="qa-row qa-off"><th class="qa-id">ac-5</th></tr></table></div><div id="qa-proof"></div></div>
<script>
let shown = null, late = null;
const proof = document.getElementById('qa-proof');
function paint(id) {
  proof.innerHTML = id ? `<h2 class="qp-head"><span class="qa-h">${id} · ac</span>` +
    '<span class="qa-facts">Mandatory scenario</span></h2><p class="qp-rev"><code>abc123</code></p>' +
    '<pre class="qp-pre"></pre>' : '';
}
function select(id) {
  document.querySelectorAll('tr.qa-row').forEach(r => r.classList.toggle('qa-sel', r.dataset.id === id));
  if (document.body.dataset.delayed && shown) { late = shown; paint(null); } else paint(id);
  shown = id;
}
window.deliver = () => paint(late);
document.querySelectorAll('tr.qa-row[data-id]').forEach(r => r.addEventListener('click', () => select(r.dataset.id)));
select('qa-2');
</script>"""


def page(order: list[str], column: int, css: str, delayed: bool = False) -> str:
    rows = "".join(f'<tr class="qa-row" data-id="{i}"><th class="qa-id">{i}</th></tr>' for i in order)
    html = PAGE % (column, css, rows)
    if delayed:
        html = html.replace("<script>", "<script>document.body.dataset.delayed = '1';", 1)
    return "data:text/html;charset=utf-8," + quote(html)


def load(browser, url: str) -> None:
    browser.send("Page.navigate", url=url)
    browser.wait("document.readyState === 'complete' && !!document.querySelector('tr.qa-sel')", "fixture")


def observe(browser, size, shot: Path) -> dict:
    browser.resize(size)
    browser.wait(f"innerWidth === {size[0]}", "viewport")
    return measure(browser, size, shot)


def statuses(checks: dict) -> dict:
    return {name: check["status"] for name, check in checks.items()}


def seen(order=("qa-2", "qa-4", "qa-1", "qa-3"), width=380, selected="qa-2", proof="qa-2", label=12,
         viewport="1440x900") -> dict:
    return {"viewport": viewport, "order": list(order), "column_width": width,
            "selected_scenario_id": selected, "proof_scenario_id": proof, "label_px": label}


@needs_chrome
def test_planted_controls_fail_only_their_own_checks(tmp_path):
    results = {}
    with verify_dashboard.chrome(CHROME, DESKTOP, 30) as browser:
        for name, planted in PLANTED.items():
            load(browser, page(*planted))
            desktop = observe(browser, DESKTOP, tmp_path / f"{name}-desktop.png")
            phone = observe(browser, PHONE, tmp_path / f"{name}-phone.png")
            results[name] = judge(desktop, phone)
    print(json.dumps(results, indent=1))
    assert {name: statuses(checks) for name, checks in results.items()} == {
        "old layout": {"order": "fail", "width": "fail", "label": "pass"},
        "enlarged labels": {"order": "pass", "width": "pass", "label": "fail"},
        "repaired": {"order": "pass", "width": "pass", "label": "pass"},
    }
    old, enlarged = results["old layout"], results["enlarged labels"]
    assert (old["order"]["actual"], old["width"]["actual"]) == (["qa-1", "qa-2", "qa-3", "qa-4"], 690)
    assert {v: s["actual"] for v, s in enlarged["label"]["viewports"].items()} == {"desktop": 21, "phone": 19.5}
    assert all(s["actual"] == 12 for s in results["repaired"]["label"]["viewports"].values())


@needs_chrome
def test_a_late_proof_for_the_failed_row_is_not_credited_to_the_next_row(tmp_path):
    with verify_dashboard.chrome(CHROME, DESKTOP, 30) as browser:
        load(browser, page(*PLANTED["repaired"], delayed=True))
        before = observe(browser, DESKTOP, tmp_path / "before.png")
        browser.resize(PHONE)
        browser.click(by_text("tr.qa-row th.qa-id", "qa-4"), "qa-4 row")
        waiting = observe(browser, PHONE, tmp_path / "waiting.png")
        browser.evaluate("deliver()")
        late = observe(browser, PHONE, tmp_path / "late.png")
    assert (before["selected_scenario_id"], before["proof_scenario_id"], before["label_px"]) == ("qa-2", "qa-2", 12)
    assert (waiting["selected_scenario_id"], waiting["proof_scenario_id"], waiting["label_px"]) == ("qa-4", None, None)
    assert (late["selected_scenario_id"], late["proof_scenario_id"], late["label_px"]) == ("qa-4", "qa-2", 12)
    for after in (waiting, late):
        label = judge(before, after)["label"]
        assert label["status"] == "unknown"
        assert label["viewports"]["desktop"]["status"] == "pass"
        assert label["viewports"]["phone"]["status"] == "unknown"
    assert judge(before, late)["label"]["viewports"]["phone"]["reason"] == "proof shows qa-2 while qa-4 is selected"


@pytest.mark.parametrize("desktop, phone, expected", [
    (seen(), seen(viewport="390x844"), {"order": "pass", "width": "pass", "label": "pass"}),
    (seen(order=(), width=None, label=None), seen(viewport="390x844"),
     {"order": "unknown", "width": "unknown", "label": "unknown"}),
    (seen(label=13), seen(proof=None, label=None, viewport="390x844"),
     {"order": "pass", "width": "pass", "label": "fail"}),
    (seen(width=339.5), seen(selected=None, proof=None, viewport="390x844"),
     {"order": "pass", "width": "fail", "label": "unknown"}),
])
def test_unavailable_measurements_stay_unknown(desktop, phone, expected):
    assert statuses(judge(desktop, phone)) == expected


@needs_chrome
def test_a_label_without_a_rendered_box_is_unknown(tmp_path):
    with verify_dashboard.chrome(CHROME, DESKTOP, 30) as browser:
        load(browser, page(*PLANTED["repaired"]))
        desktop = observe(browser, DESKTOP, tmp_path / "desktop.png")
        browser.evaluate("document.querySelector('.qp-head .qa-facts').hidden = true")
        hidden = observe(browser, PHONE, tmp_path / "hidden.png")
        browser.evaluate("document.querySelector('.qa-left').style.display = 'none'")
        no_column = observe(browser, DESKTOP, tmp_path / "no-column.png")
    assert hidden["label_px"] is None and no_column["column_width"] is None
    label = judge(desktop, hidden)["label"]
    assert label["status"] == "unknown"
    assert label["viewports"]["phone"]["reason"] == "label not rendered"
    assert judge(no_column, hidden)["width"]["status"] == "unknown"


PHONE_HIDDEN = REPAIRED + "@media (max-width:480px){.qp-head>.qa-facts{display:none}}"
# The label shrinks only after the qa-2 click, so one viewport sampled twice would read a fail then a pass.
SHRINKS_ON_CLICK = (".qp-head>.qa-facts{font-size:19.5px}"
                    "body.clicked .qp-head>.qa-facts{font-size:12px}")
PROOF_LOST = """document.querySelector('tr.qa-row[data-id="qa-2"]').onclick = () => {
  document.body.classList.add('clicked'); document.getElementById('qa-proof').remove();
  console.error('GET /api/qa/runs/7?item=CANARY#fragment proof unavailable');
};"""


@needs_chrome
@pytest.mark.parametrize("css, script, size, desktop, phone", [
    (REPAIRED, "", DESKTOP, "pass", "pass"),
    (PHONE_HIDDEN, "", DESKTOP, "pass", "unknown"),
    (REPAIRED, PROOF_LOST, DESKTOP, "pass", "unknown"),
    (SHRINKS_ON_CLICK, "document.querySelector('tr.qa-row[data-id=\"qa-2\"]').onclick ="
     " () => document.body.classList.add('clicked');", PHONE, "unknown", "pass"),
], ids=["repaired", "phone display none", "proof lost on click", "no desktop sample"])
def test_the_journey_keeps_desktop_evidence_and_needs_both_samples(css, script, size, desktop, phone, tmp_path):
    html = page(PLANTED["repaired"][0], 380, css)
    with verify_dashboard.chrome(CHROME, size, 2) as browser:
        load(browser, html.replace(quote("</script>"), quote(script + "</script>")))
        report = inspect(browser, "http://127.0.0.1:9", size, tmp_path, 0)
    labels = report["layout"]["checks"]["label"]["viewports"]
    assert (labels["desktop"]["status"], labels["phone"]["status"]) == (desktop, phone)
    assert report.get("exit_code", 0) == (0 if desktop == phone == "pass" else 1)
    first = report["layout"]["observations"][0]
    assert (first["selected_scenario_id"], first["proof_scenario_id"]) == ("qa-2", "qa-2")
    assert (tmp_path / "after-screenshot.png").is_file() and (tmp_path / "qa-phone.png").is_file()
    if size == PHONE:
        assert report["layout"]["checks"]["order"]["status"] == "unknown"
        assert report["layout"]["checks"]["width"]["status"] == "unknown"
    if script == PROOF_LOST:
        assert first["label_px"] == 12 and report["layout"]["observations"][1]["proof_scenario_id"] is None
        assert "phone proof" in report["message"]
        assert [e["text"] for e in report["browser_errors"]["shown"]] == ["GET /api/qa/runs/7 proof unavailable"]


def test_browser_errors_are_bounded_and_sanitized():
    events = [{"kind": "response", "method": "GET", "status": 500,
               "url": f"http://127.0.0.1:8787/api/qa/runs/{n}?token=secret#frag"} for n in range(ERROR_LIMIT)]
    events += [{"kind": "console", "type": "error", "url": "http://127.0.0.1:8787/a?x=1",
                "text": "GET http://127.0.0.1:8787/api?key=secret failed " + "x" * 500},
               {"kind": "blocked", "url": "https://example.test/collect?id=1"}]
    errors = bounded_errors(events)
    assert errors["count"] == ERROR_LIMIT + 2 and len(errors["shown"]) == ERROR_LIMIT
    assert errors["shown"][0] == {"kind": "response", "method": "GET", "status": 500,
                                  "url": "http://127.0.0.1:8787/api/qa/runs/0"}
    console = bounded_errors(events[ERROR_LIMIT:])["shown"]
    assert console[0]["url"] == "http://127.0.0.1:8787/a" and len(console[0]["text"]) == TEXT_LIMIT
    assert console[0]["text"].startswith("GET http://127.0.0.1:8787/api failed")
    assert console[1] == {"kind": "blocked", "url": "https://example.test/collect"}
    assert "secret" not in json.dumps(errors) + json.dumps(console)
    long = "http://127.0.0.1:8787/" + "x" * 8192
    relative = bounded_errors([{"kind": "console", "type": "error", "url": long,
                                "text": "GET /api/qa/runs/7?item=CANARY#fragment failed"},
                               {"kind": "response", "method": "GET", "status": 404, "url": long}])["shown"]
    assert relative[0]["text"] == "GET /api/qa/runs/7 failed"
    assert all(len(item["url"]) == TEXT_LIMIT for item in relative)


@pytest.mark.parametrize("event, field, expected", [
    ({"text": "GET ?item=CANARY#fragment failed"}, "text", "GET failed"),
    ({"text": "see #CANARY?x and #frag"}, "text", "see and"),
    ({"text": "GET http://user:CANARY@127.0.0.1:8787/api failed"}, "text", "GET http://127.0.0.1:8787/api failed"),
    ({"url": "?item=CANARY#fragment"}, "url", ""),
    ({"url": "http://user:CANARY@127.0.0.1:8787/api?x=1"}, "url", "http://127.0.0.1:8787/api"),
])
def test_queries_fragments_and_credentials_are_stripped_wherever_they_start(event, field, expected):
    shown = bounded_errors([{"kind": "console", "type": "error", **event}])["shown"][0]
    assert shown.get(field, "") == expected and "CANARY" not in json.dumps(shown)
