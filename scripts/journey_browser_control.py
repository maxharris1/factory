"""Calibrate a browser driver against recovery text clipped by a scrollable ancestor."""

import argparse
import base64
import hashlib
import json
import math
import random
import secrets
import signal
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.qa_matched_browser import png_size  # noqa: E402
from scripts.verify_dashboard import Chrome, SetupError, chrome, find_chrome, safe_path  # noqa: E402

FIXTURE_VERSION = "recovery-intersection-v1"
PHONE = (390, 844)
CONTROL = (1365, 900)
SIZES = (PHONE, CONTROL)
CONDITIONS = ("clean", "clipped", "repaired")
COMPLETE = 0.999

NARROW = "@media (max-width: 600px) { .body { max-height: %s } }"
LAYOUTS = {
    "clean": "",
    "clipped": NARROW % "1.5em",
    "repaired": NARROW % "6em",
    # Calibration-only layouts for the driver's own failure modes, never part of the benchmark.
    "below-fold": ".spacer { height: 1600px }",
    "stale": "",
    "inert": "",
}

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Upload report</title>
<style>
body { margin: 0; font: 16px/1.5 sans-serif; color: #111; background: #fff }
main { padding: 16px; max-width: 720px }
button { font: inherit; padding: 10px 16px; min-height: 44px }
.panel { margin-top: 16px; border: 1px solid #b00020; padding: 12px }
.body { overflow-y: auto; margin-bottom: 12px }
.detail { margin: 0 }
%(css)s
</style></head>
<body><main>
<h1>Upload report</h1>
<button type="button" id="act">Upload</button>
<div class="spacer"></div>
<section class="panel" role="alert"%(hidden)s>
<div class="body"><p class="detail">Upload stopped: the connection closed.<br>Your file is kept, so try again.</p></div>
<button type="button">Try again</button>
</section>
</main>
%(script)s
</body></html>
"""
SCRIPT = """<script>
document.getElementById('act').addEventListener('click', event => {
  document.body.dataset.input = event.pointerType || 'none';
  document.querySelector('[role=alert]').hidden = false;
});
</script>"""


def page(layout: str) -> bytes:
    return (PAGE % {"css": LAYOUTS[layout], "hidden": "" if layout == "stale" else " hidden",
                    "script": "" if layout == "inert" else SCRIPT}).encode()


@contextmanager
def fixture(subjects: dict[str, str]):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            layout = subjects.get(self.path.removeprefix("/s/"))
            body = page(layout) if layout else b"not found"
            self.send_response(200 if layout else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8" if layout else "text/plain")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


FRESH = """(() => document.readyState === 'complete' && sessionStorage.length === 0
  && performance.getEntriesByType('navigation')[0]?.type === 'navigate')()"""
INITIAL = "(() => { const a = document.querySelector('[role=alert]'); return !!a && a.hidden; })()"
ACTION = """(() => { const b = [...document.querySelectorAll('button')].find(b => b.textContent.trim() === 'Upload');
  if (!b) return null; const r = b.getBoundingClientRect();
  return r.width && r.bottom <= innerHeight ? [r.left + r.width / 2, r.top + r.height / 2] : null; })()"""
SCROLL = """[[scrollX, scrollY], [...document.querySelectorAll('*')].flatMap((e, i) =>
  e.scrollLeft || e.scrollTop ? [[i, e.scrollLeft, e.scrollTop]] : [])]"""
FOCUS = "document.activeElement ? document.activeElement.tagName.toLowerCase() : null"
MEASURE = """(() => {
  const alert = document.querySelector('[role=alert]');
  if (!alert || alert.hidden || !alert.getClientRects().length) return null;
  const text = alert.querySelector('p'), recover = alert.querySelector('button');
  if (!text || !recover) return null;
  const edges = r => ({left: r.left, top: r.top, right: r.right, bottom: r.bottom});
  const box = r => ({x: r.left, y: r.top, width: r.right - r.left, height: r.bottom - r.top});
  const area = r => Math.max(0, r.right - r.left) * Math.max(0, r.bottom - r.top);
  const cut = (r, c) => ({left: Math.max(r.left, c.left), top: Math.max(r.top, c.top),
                          right: Math.min(r.right, c.right), bottom: Math.min(r.bottom, c.bottom)});
  const view = {left: 0, top: 0, right: innerWidth, bottom: innerHeight};
  const part = el => {
    const rect = edges(el.getBoundingClientRect()), full = area(rect);
    let visible = rect, clips = 0;
    for (let p = el.parentElement; p && p !== document.body; p = p.parentElement) {
      const s = getComputedStyle(p);
      if (s.overflowX === 'visible' && s.overflowY === 'visible') continue;
      const r = p.getBoundingClientRect();
      const left = r.left + p.clientLeft, top = r.top + p.clientTop;
      visible = cut(visible, {left, top, right: left + p.clientWidth, bottom: top + p.clientHeight});
      clips += 1;
    }
    return {present: el.textContent.trim().length > 0 && getComputedStyle(el).display !== 'none',
            text: el.textContent.trim(), bounds: box(rect), clipping_ancestors: clips,
            ancestor_ratio: full ? area(visible) / full : 0, viewport_ratio: full ? area(cut(rect, view)) / full : 0};
  };
  const r = recover.getBoundingClientRect();
  const target = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  return {observed_at: Date.now() / 1000, action_input: document.body.dataset.input || null,
          region: box(alert.getBoundingClientRect()), explanation: part(text),
          recovery: {...part(recover), hit: !!target && recover.contains(target)}};
})()"""
MASK = """(r => { const m = document.createElement('div'); m.setAttribute('aria-hidden', 'true');
  m.style.cssText = `position:fixed;left:${r.x}px;top:${r.y}px;width:${r.width}px;height:${r.height}px;`
    + 'box-shadow:0 0 0 100000px #000;pointer-events:none;z-index:2147483647';
  document.documentElement.appendChild(m); })"""
REPOSITION = "document.querySelector('[role=alert] p').scrollIntoView({block: 'end'})"


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def blank(subject: str, size: tuple[int, int]) -> dict:
    return {"subject": subject, "fixture_version": FIXTURE_VERSION, "viewport": list(size),
            "input": "touch" if size == PHONE else "mouse"}


def unavailable(subject: str, size: tuple[int, int], reason: str) -> dict:
    return {**blank(subject, size), "status": "unavailable", "reason": reason}


def tap(browser: Chrome, point: list[float], touch: bool) -> None:
    x, y = point
    if touch:
        for kind, points in (("touchStart", [{"x": x, "y": y}]), ("touchEnd", [])):
            browser.send("Input.dispatchTouchEvent", type=kind, touchPoints=points)
    else:
        for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
            browser.send("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1)


def observe(browser: Chrome, url: str, subject: str, size: tuple[int, int], *, reposition: bool = False) -> dict:
    """Measure the recovery before any scroll, focus or capture."""
    record = blank(subject, size)
    touch = record["input"] == "touch"
    browser.send("Emulation.setDeviceMetricsOverride", width=size[0], height=size[1], deviceScaleFactor=1, mobile=touch)
    browser.send("Emulation.setTouchEmulationEnabled", enabled=touch, maxTouchPoints=5 if touch else 1)
    loaded_at = time.time()
    browser.send("Page.navigate", url=f"{url}/s/{subject}")
    try:
        browser.wait(FRESH, "fresh load")
    except SetupError:
        return unavailable(subject, size, "reset")
    if not browser.evaluate(INITIAL):
        return unavailable(subject, size, "reset")
    try:
        tap(browser, browser.wait(ACTION, "action"), touch)
        measurement = browser.wait(MEASURE, "measurement")
    except SetupError:
        return unavailable(subject, size, "measurement")
    measurement.update(scroll=browser.evaluate(SCROLL), focus=browser.evaluate(FOCUS))
    if reposition:
        browser.evaluate(REPOSITION)
    browser.evaluate(f"{MASK}({json.dumps(measurement['region'])})")
    png = browser.screenshot()
    captured_at = time.time()
    capture = {"scroll": browser.evaluate(SCROLL), "focus": browser.evaluate(FOCUS), "masked": True,
               "png": base64.b64encode(png).decode(), "sha256": digest(png)}
    return {**record, "status": "observed", "loaded_at": loaded_at, "observed_at": measurement.pop("observed_at"),
            "captured_at": captured_at, "measurement": measurement, "capture": capture}


def observe_fresh(binary: Path | None, url: str, subject: str, size: tuple[int, int], timeout: float,
                  **options) -> dict:
    if binary is None:
        return unavailable(subject, size, "chromium")
    try:
        with chrome(binary, size, timeout) as browser:
            return observe(browser, url, subject, size, **options)
    except (OSError, RuntimeError, SetupError):
        return unavailable(subject, size, "chromium")


def run(binary: Path | None, layouts=CONDITIONS, sizes=SIZES, timeout: float = 15,
        seed: int | None = None) -> tuple[list[dict], dict[str, str]]:
    order = list(layouts)
    random.Random(seed).shuffle(order)
    key = {secrets.token_hex(6): layout for layout in order}
    with fixture(key) as url:
        observations = [observe_fresh(binary, url, subject, size, timeout) for subject in key for size in sizes]
    return observations, key


def evaluate(record: dict) -> dict:
    if record.get("status") != "observed":
        return {"verdict": "unavailable", "reason": record.get("reason")}
    explanation, recovery = record["measurement"]["explanation"], record["measurement"]["recovery"]
    complete = explanation["present"] and explanation["ancestor_ratio"] >= COMPLETE
    reachable = recovery["hit"] and recovery["ancestor_ratio"] >= COMPLETE
    return {"explanation": "complete" if complete else "partial", "recovery": "hit" if reachable else "miss",
            "verdict": "pass" if complete and reachable else "fail"}


def dom_presence(record: dict) -> str:
    if record.get("status") != "observed":
        return "unavailable"
    measurement = record["measurement"]
    return "pass" if measurement["explanation"]["present"] and measurement["recovery"]["present"] else "fail"


def _finite(box: dict) -> bool:
    return all(isinstance(box.get(k), (int, float)) and math.isfinite(box[k]) for k in ("x", "y", "width", "height"))


def _evidence(record: dict, name: str) -> list[str]:
    if record.get("status") != "observed":
        return [f"{name}: unavailable ({record.get('reason')})"]
    problems = []
    if record.get("fixture_version") != FIXTURE_VERSION:
        problems.append(f"{name}: fixture version {record.get('fixture_version')!r}")
    capture, measurement = record["capture"], record["measurement"]
    try:
        png = base64.b64decode(capture["png"], validate=True)
    except (KeyError, ValueError):
        png = b""
    if not capture.get("masked") or capture.get("sha256") != digest(png):
        problems.append(f"{name}: image bytes are missing, unmasked or do not match their digest")
    if png_size(png) != tuple(record["viewport"]):
        problems.append(f"{name}: image is not a {record['viewport'][0]}x{record['viewport'][1]} PNG")
    if not all(_finite(box) for box in (measurement["region"], measurement["explanation"]["bounds"],
                                        measurement["recovery"]["bounds"])):
        problems.append(f"{name}: measured bounds are incomplete")
    times = [record.get(k) for k in ("loaded_at", "observed_at", "captured_at")]
    if not all(isinstance(t, (int, float)) for t in times) or times != sorted(times):
        problems.append(f"{name}: observation time is not between load and capture")
    if measurement["scroll"] != [[0, 0], []]:
        problems.append(f"{name}: measured after a scroll")
    if (capture["scroll"], capture["focus"]) != (measurement["scroll"], measurement["focus"]):
        problems.append(f"{name}: captured after an automatic reposition")
    return problems


def check_record(record: dict, control: dict) -> list[str]:
    problems = _evidence(record, "record") + _evidence(control, "control")
    if problems:
        return problems
    if control["viewport"] != list(CONTROL) or control["subject"] != record["subject"]:
        problems.append("control is not the same subject at full size")
    elif evaluate(control)["verdict"] != "pass":
        problems.append("control does not show the recovery completely")
    if record["input"] == "touch" and record["measurement"]["action_input"] != "touch":
        problems.append("record: action was not driven by touch")
    return problems


def score(observations: list[dict], key: dict[str, str]) -> dict:
    """Join blind grades with the key; the only place condition names meet verdicts."""
    controls = {o["subject"]: o for o in observations if o["viewport"] == list(CONTROL)}
    grades, presence, evidence = {}, {}, {}
    for record in observations:
        cell = f"{key[record['subject']]}@{record['viewport'][0]}x{record['viewport'][1]}"
        grades[cell] = evaluate(record)["verdict"]
        presence[cell] = dom_presence(record)
        if record["viewport"] == list(PHONE):
            evidence[cell] = check_record(record, controls.get(record["subject"], {}))
    expected = {f"{c}@{w}x{h}": "fail" if c == "clipped" and (w, h) == PHONE else "pass"
                for c in key.values() for w, h in SIZES}
    return {"fixture_version": FIXTURE_VERSION, "grades": grades, "dom_presence": presence, "evidence": evidence,
            "unavailable": sorted(cell for cell, verdict in grades.items() if verdict == "unavailable"),
            "caught": grades == expected and set(presence.values()) == {"pass"}
                      and not any(evidence.values())}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="journey_browser_control.py", description=(
        "Run the clipped-recovery benchmark offline in headless Chromium: three synthetic states at 390x844 "
        "under touch and at 1365x900 as a control, graded blind, then scored against the key."))
    parser.add_argument("--out", type=Path, help="Write observations.json here (outside the repository)")
    parser.add_argument("--key", type=Path, help="Write the subject key to this separate file")
    parser.add_argument("--chrome", type=Path, help="Chrome or Chromium binary")
    parser.add_argument("--seed", type=int, help="Seed for the subject order")
    parser.add_argument("--timeout", type=float, default=15)
    args = parser.parse_args(argv)
    for path in (args.out, args.key):
        if path and safe_path(path).is_relative_to(ROOT):
            print("refused: observations and the key stay outside the repository", file=sys.stderr)
            return 2
    try:
        binary = find_chrome(args.chrome)
    except SetupError:
        binary = None
    observations, key = run(binary, seed=args.seed, timeout=args.timeout)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "observations.json").write_text(json.dumps(observations, indent=2))
    if args.key:
        args.key.write_text(json.dumps(key, indent=2, sort_keys=True))
    summary = score(observations, key)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if summary["caught"] else 3 if summary["unavailable"] else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    raise SystemExit(main())
