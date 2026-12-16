import base64
import contextlib
import copy
import functools
import glob
import hashlib
import http.server
import importlib.util
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

import pytest
import yaml

import lib.dashboard as dashboard
from lib import live_settings, telemetry, usage_readings
from lib.ci_lane import ci_lane
from lib.dashboard import RECORDS, collect_snapshot, render_pages, tickets_json
from lib.dashboard_page import page_script, render_page, render_static_assets
from lib.dashboard_pages.common import ticket_page_href
from lib.dashboard_pages.mc_shell import MC_PAGES
from lib.exposure import Exposure
from lib.role_router import load_routing_yml
from lib.schema import EFFORTS
from lib.usage_readings import Reading
from tests.test_dashboard import FLOOR_PAGE, GH_OAUTH, NOW, add_job, add_ticket, make_db, seeded  # noqa: F401

MC_NAMES = {mc.key: mc.name for mc in MC_PAGES}

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "model" / "chart.mmd"
MINI = ROOT / "tests" / "fixtures" / "statechart" / "mini.mmd"

# The shell on every page (#139): the TopBar's link state and caret, the band,
# the attention strip and the status line.
BAR = ["link", "link-text", "age", "clock", "caret", "band", "attention-strip", "statusline"]

HARNESS = r"""
const fs = require('fs');
const [script, statusText, page, hash, idsText, actionsText, ticketsText, evalsText] = [2, 3, 4, 5, 6, 7, 8, 9].map(i => {
  const v = process.argv[i]; return i <= 3 || i >= 7 ? fs.readFileSync(v, 'utf8') : v; });
const status = JSON.parse(statusText);
const ids = {};
class Node {
  constructor(tag) { this.tagName = tag; this.children = []; this._text = ''; this.attrs = {};
    this.className = ''; this.hidden = false; this.title = ''; this.style = {setProperty: (k, v) => { this.style[k] = v; }};
    this.listeners = {}; this.parentNode = null;
    const self = this;
    this.classList = {add: (...c) => { const has = self.className.split(' ');
        self.className = has.concat(c.filter(x => !has.includes(x))).join(' ').trim(); },
      remove: (...c) => { self.className = self.className.split(' ').filter(x => !c.includes(x)).join(' '); },
      toggle: (c, on) => { if (on === undefined) on = !self.className.split(' ').includes(c);
        if (on) self.classList.add(c); else self.classList.remove(c); return on; },
      contains: (c) => self.className.split(' ').includes(c)}; }
  appendChild(child) { if (child.parentNode) child.parentNode.removeChild(child);
    this.children.push(child); child.parentNode = this; return child; }
  insertBefore(child, ref) { if (child.parentNode) child.parentNode.removeChild(child);
    this.children.splice(ref ? this.children.indexOf(ref) : this.children.length, 0, child);
    child.parentNode = this; return child; }
  get nextSibling() { const kids = this.parentNode ? this.parentNode.children : [];
    return kids[kids.indexOf(this) + 1] || null; }
  contains(node) { while (node && node !== this) node = node.parentNode; return !!node; }
  removeChild(child) { this.children = this.children.filter(c => c !== child); child.parentNode = null; return child; }
  replaceChildren(...kids) { this.children.forEach(c => { c.parentNode = null; });
    this.children = kids; kids.forEach(c => { c.parentNode = this; }); this._text = ''; }
  get isConnected() { let n = this; while (n.parentNode) n = n.parentNode; return n === body; }
  focus() { global.document.activeElement = this; }
  scrollIntoView() {}
  setAttribute(k, v) { if (k === 'class') { this.className = String(v); return; }
    this.attrs[k] = String(v); if (k === 'id') ids[v] = this; }
  getAttribute(k) { if (k === 'class') return this.className; return k in this.attrs ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; }
  hasAttribute(k) { return k in this.attrs; }
  get attributes() { return Object.keys(this.attrs).map(name => ({name, value: this.attrs[name]})); }
  closest(tag) { let n = this; while (n && n.tagName !== tag) n = n.parentNode; return n || null; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  cloneNode(deep) { const n = new Node(this.tagName); n.className = this.className;
    n.attrs = Object.assign({}, this.attrs); n._text = this._text;
    if (deep) this.children.forEach(c => n.appendChild(c.cloneNode(true))); return n; }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  html() { const attrs = (this.className ? ' class="' + esc(this.className) + '"' : '') +
      Object.keys(this.attrs).map(k => ' ' + k + '="' + esc(this.attrs[k]) + '"').join('') +
      (this.title ? ' title="' + esc(this.title) + '"' : '') + (this.hidden ? ' hidden' : '');
    return '<' + this.tagName + attrs + '>' + esc(this._text) + this.children.map(c => c.html()).join('') +
      '</' + this.tagName + '>'; }
  dump(depth) { const pad = ' '.repeat(depth || 0);
    const attrs = ['href', 'data-device', 'data-state', 'data-from', 'data-to', 'data-step', 'role']
      .filter(k => k in this.attrs).map(k => '[' + k + '=' + this.attrs[k] + ']').join('');
    return pad + this.tagName + (this.className ? '.' + this.className.split(' ').join('.') : '') + attrs +
      (this._text ? ' "' + this._text + '"' : '') + '\n' + this.children.map(c => c.dump((depth || 0) + 1)).join(''); }
}
class Text extends Node {
  constructor(text) { super('#text'); this._text = String(text); }
  html() { return esc(this._text); }
  dump(depth) { return ' '.repeat(depth || 0) + '"' + this._text + '"\n'; }
}
function esc(v) { return String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#x27;'); }
const body = new Node('body');
body.attrs['data-generated'] = '1800000000.000';
body.attrs['data-refresh'] = '20';
body.attrs['data-page'] = page;
for (const id of JSON.parse(idsText)) {
  const n = new Node('div'); n.attrs.id = id; ids[id] = n; body.appendChild(n);
}
if (ids['flow-template'] && status.statechart) {
  // What job.html's server-rendered template holds: one g per state and edge.
  const svg = new Node('svg'); svg.className = 'flow';
  status.statechart.edges.forEach(e => { const g = new Node('g'); g.className = 'edge';
    g.attrs['data-from'] = e.from; g.attrs['data-to'] = e.to; g.appendChild(new Node('path')); svg.appendChild(g); });
  status.statechart.states.forEach(s => { const g = new Node('g'); g.className = 'node';
    g.attrs['data-state'] = s.name; g.appendChild(new Node('rect')); svg.appendChild(g); });
  ids['flow-template'].appendChild(svg);
}
global.window = global;
global.addEventListener = () => {};
const docListeners = {};
let focusedNode = null;
global.document = {body, hidden: false,
  get activeElement() { return focusedNode && focusedNode.isConnected ? focusedNode : null; },
  set activeElement(node) { focusedNode = node; },
  getElementById: (id) => ids[id] || null,
  createElement: (tag) => new Node(tag),
  createElementNS: (ns, tag) => { const n = new Node(tag); n.ns = ns; return n; },
  createTextNode: (text) => new Text(text),
  addEventListener: (type, fn) => { (docListeners[type] = docListeners[type] || []).push(fn); }};
// Scripted user actions, run after the first render: click a node (by href,
// id or class), press a key, advance the clock, or record what the body holds.
function find(node, pred) {
  if (pred(node)) return node;
  for (const c of node.children) { const f = find(c, pred); if (f) return f; }
  return null;
}
function fire(target, type, extra) {
  const ev = Object.assign({type, target, button: 0, defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; }, stopPropagation() {}}, extra || {});
  for (let n = target; n; n = n.parentNode) (n.listeners[type] || []).forEach(fn => fn.call(n, ev));
  (docListeners[type] || []).forEach(fn => fn(ev));
  return ev;
}
function pick(spec) {
  return find(body, n => (spec.href === undefined || n.attrs.href === spec.href) &&
    (spec.id === undefined || n.attrs.id === spec.id) &&
    (spec.cls === undefined || n.className.split(' ').includes(spec.cls)) &&
    (spec.attr === undefined || Object.entries(spec.attr).every(([k, v]) => n.attrs[k] === v)));
}
const steps = [];
function act(actions) {
  for (const [kind, arg] of actions) {
    if (kind === 'click') {
      const node = pick(arg);
      if (!node) throw new Error('nothing to click: ' + JSON.stringify(arg));
      steps.push({click: arg, prevented: fire(node, 'click').defaultPrevented});
    } else if (kind === 'key') {
      steps.push({key: arg, prevented: fire(body, 'keydown', {key: arg}).defaultPrevented});
    } else if (kind === 'advance') {
      // Move the clock on by `arg` seconds and run the page's interval timers.
      nowMs += arg * 1000;
      intervals.forEach(fn => fn());
      steps.push({advance: arg});
    } else if (kind === 'record') {
      const modal = find(body, n => n.attrs.id === 'job-modal');
      steps.push({record: arg, kids: body.children.map(c => c.attrs.id || c.tagName),
        modal: modal ? modal.dump(0) : null, text: modal ? modal.textContent : null,
        focus: document.activeElement ? (document.activeElement.attrs.href || document.activeElement.className) : null});
    }
  }
}
const replaced = [];
global.location = {hash, reload: () => { console.log('RELOAD'); }, replace: (url) => { replaced.push(url); }};
let fetches = 0;
let ticketFetches = 0;
let evalsFetches = 0;
let inboxFetches = 0;
const evalsAnswer = JSON.parse(evalsText);
const heldTickets = [];
const holdTickets = JSON.parse(actionsText).some(([kind]) => kind === 'hold');
global.fetch = (url, opts) => {
  if (url === 'tickets.json') {
    if (opts.cache !== 'no-store' || opts.credentials !== 'same-origin') throw new Error('bad fetch ' + url);
    ticketFetches += 1;
    const res = {ok: true, status: 200, json: () => Promise.resolve(JSON.parse(ticketsText))};
    return holdTickets ? new Promise(resolve => heldTickets.push(() => resolve(res))) : Promise.resolve(res);
  }
  if (url === 'evals.json') {
    if (opts.cache !== 'no-store' || opts.credentials !== 'same-origin') throw new Error('bad fetch ' + url);
    evalsFetches += 1;
    const answer = evalsAnswer || {status: 404, body: null};
    return Promise.resolve({ok: answer.status === 200, status: answer.status,
      json: () => Promise.resolve(answer.body)});
  }
  if (url === 'inbox.json') {
    if (opts.cache !== 'no-store' || opts.credentials !== 'same-origin') throw new Error('bad fetch ' + url);
    inboxFetches += 1;
    const answer = (evalsAnswer || {})['inbox.json'] || {status: 404, body: null};
    return Promise.resolve({ok: answer.status === 200, status: answer.status, json: () => Promise.resolve(answer.body)});
  }
  fetches += 1;
  if (url !== 'status.json' || opts.cache !== 'no-store') throw new Error('bad fetch ' + url);
  return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve(status)}); };
let nowMs = 1800000003000;
Date.now = () => nowMs;
const intervals = [];
global.setInterval = (fn) => { intervals.push(fn); return intervals.length; };
eval(script);
setTimeout(() => {
  act(JSON.parse(actionsText));
  process.stdout.write(JSON.stringify({fetches, steps, tickets: ticketFetches, evals: evalsFetches, replaced, inbox: inboxFetches,
    text: Object.fromEntries(Object.entries(ids).map(([k, v]) => [k, v.textContent])),
    html: Object.fromEntries(Object.entries(ids).map(([k, v]) => [k, v.children.map(c => c.html()).join('')])),
    hidden: Object.fromEntries(Object.entries(ids).map(([k, v]) => [k, !!v.hidden])),
    dump: Object.fromEntries(Object.entries(ids).map(([k, v]) => [k, v.dump(0)]))}), () => process.exit(0));
}, 200);
"""

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _run_page(
    tmp_path: Path, snapshot: dict, page: str, ids: list[str], hash_: str = "",
    actions: list | None = None, evals: dict | None = None,
) -> dict:
    name = MC_NAMES.get(page, f"{page}.html")
    html = render_page(snapshot, name)
    assert '<script src="/app.js" defer></script>' in html
    script = dashboard.render_static_assets(snapshot)["app.js"]
    assert f'data-page="{page}"' in html
    out = run_harness(tmp_path, HARNESS, script, snapshot, page, ids, actions or [], hash_, tickets_json(snapshot),
                      evals)
    assert out["fetches"] >= 1
    return out


def run_harness(
    tmp_path: Path, harness: str, script: str, snapshot: dict, page: str, ids: list[str], actions: list | dict,
    hash_: str = "", tickets: str = "null", evals: dict | None = None,
) -> dict:
    """Linux caps one argument at 128 KiB, so actions, tickets.json and evals.json go by file like the script and snapshot."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    files = {"harness.js": harness, "page.js": script, "status.json": json.dumps(snapshot),
             "actions.json": json.dumps(actions), "tickets.json": tickets, "evals.json": json.dumps(evals)}
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    result = subprocess.run(
        [NODE, str(tmp_path / "harness.js"), str(tmp_path / "page.js"), str(tmp_path / "status.json"),
         page, hash_, json.dumps(ids), str(tmp_path / "actions.json"), str(tmp_path / "tickets.json"),
         str(tmp_path / "evals.json")],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _history(connection: sqlite3.Connection) -> None:
    """Ticket 40: built, reviewed, revised once, now in its second review.

    The ticket has one completed review round; the running job's detail
    says it is round 2 of 3, and that is the round a slot shows (#75)."""
    add_ticket(connection, "maxharris1/cleffy", "40", state="review", review_round=1)
    for job_id, action, recipient, state, created, detail in (
        ("h-build", "build", "claude", "done", NOW - 5000, None),
        ("h-review1", "review", "codex", "done", NOW - 4000, '{"round":"1/3"}'),
        ("h-fix", "fix", "claude", "done", NOW - 3000, None),
        ("h-review2", "review", "codex", "running", NOW - 2000, '{"round":"2/3"}'),
    ):
        add_job(
            connection,
            job_id,
            action=action,
            recipient=recipient,
            state=state,
            ticket_id="40",
            created_at=created,
            last_activity_at=NOW - 30,
            detail=detail,
        )


def _snapshot(tmp_path: Path, **kwargs) -> dict:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        _history(connection)
    return collect_snapshot(db, log, now=NOW, **kwargs)


STATES = {
    "plan": {"job_state": "running", "action": "plan"},
    "build": {"job_state": "running", "action": "build"},
    "review": {"job_state": "running", "action": "review"},
    "fix": {"job_state": "running", "action": "fix"},
    "clarify": {"job_state": "running", "action": "clarify"},
    "update-from-main": {"job_state": "running", "action": "update-from-main"},
    "claimed": {"job_state": "claimed", "action": "build"},
    "stale": {"job_state": "stale", "action": "build"},
    "dead": {"job_state": "dead", "action": "build"},
    "overdue": {"job_state": "running", "action": "build", "overdue": True},
    "stuck": {"job_state": "running", "action": "review", "stuck": True},
}


def _base(tmp_path: Path) -> dict:
    return collect_snapshot(*seeded(tmp_path), now=NOW)


def _row(template: dict, name: str, **extra) -> dict:
    row = copy.deepcopy(template)
    row.update({"job": f"t-{name}", "overdue": False, "stuck": False, "device": "box", "round": "2/3",
                "elapsed_seconds": 300, "timeout_seconds": 1200, "heartbeat_age_seconds": 4,
                "recipient": "claude"})
    row.update(STATES[name])
    row.update(extra)
    return row


def _intake_item(issue: int, state: str, **extra) -> dict:
    return {"repo": "o/factory", "issue": str(issue), "state": state, "pr": None, "reason": None,
            "fed_age_seconds": None, "tier": None, **extra}


DAY = 86400
INTAKE_ITEMS = [
    _intake_item(1, "done", pr="101", fed_age_seconds=600, tier=1, title="Funnel row"),
    _intake_item(2, "waiting-blocked", reason="waiting on #1", title="Header line"),
    _intake_item(3, "error"),
    _intake_item(4, "waiting-capacity"),
    _intake_item(5, "waiting-blocked", reason="waiting on #2"),
    _intake_item(6, "refused-intake", reason="no acceptance criteria"),
    _intake_item(7, "done", pr="107", fed_age_seconds=2 * DAY),
    _intake_item(8, "waiting-blocked", reason="waiting on #5"),
    _intake_item(9, "waiting-capacity"),
    _intake_item(10, "fed", fed_age_seconds=3600),
    _intake_item(11, "eligible"),
]


def _tiles(tmp_path: Path) -> dict:
    snapshot = _base(tmp_path)
    template = snapshot["running"][0]
    snapshot["running"] = [_row(template, name) for name in STATES]
    snapshot["slots"]["devices"] = [
        {"name": "box", "slot_max": 9, "held": 0, "enabled": True, "placeholder": False,
         "harnesses": ["claude", "codex"]},
    ]
    snapshot["poller"]["linear_webhook"] = {
        "last_received_age_seconds": 30, "last_event": "Issue", "listener_age_seconds": 600, "dirty": 0,
        "warning": None, "note": None,
    }
    snapshot["feeder"] = {"eligible": 11, "fed": 3, "waiting_capacity": 2, "waiting_blocked": 3,
                          "items": copy.deepcopy(INTAKE_ITEMS)}
    return snapshot


def _shape(markup: str) -> list[str]:
    """Tags, classes and link targets in document order; text and inline style left out."""
    return [
        f"{tag}.{'.'.join(sorted(cls.split()))}|{href}"
        for tag, cls, href in re.findall(
            r'<(\w+)(?=[^>]*?(?:class="([^"]*)")?)(?=[^>]*?(?:href="([^"]*)")?)[^>]*>', markup
        )
    ]


def _no_script(html: str) -> str:
    return re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.S)


def _job_tile(html: str, job: str) -> str:
    match = re.search(rf'<a class="tile [^"]*" href="[^"]*" title="[^"]*\(job {re.escape(job)}\)">.*?</a>', html, re.S)
    assert match, job
    return match.group(0)


def _tile(html: str, name: str) -> str:
    return _job_tile(html, f"t-{name}")


def _line(tile: str, n: int) -> str:
    return re.search(rf'<div class="tile-l{n}">(.*?)</div>(?=<div class="tile-l{n + 1}">|</div></a>)', tile, re.S).group(1)


ACTIVITY = """Running "pytest" <suite> & checking 'results' """ + "long test name " * 20
ATTENTION = {"quiet_seconds": 90, "looping": True, "tests_failing": True, "stuck": True, "paused": True}
CHIPS = [("warn", "looping"), ("bad", "tests failing"), ("warn", "quiet"), ("warn", "paused")]
FLAGS = ("looping", "tests_failing", "stuck", "paused")
SINGLE = ("loop", "tests", "quiet", "paused")


def _telemetry_tiles(tmp_path: Path) -> dict:
    snapshot = _tiles(tmp_path)
    template = snapshot["running"][0]
    signal = {"live_activity": ACTIVITY, "attention": ATTENTION}
    rows = [
        _row(template, name, telemetry=signal) for name in STATES
    ]
    rows.extend([
        _row(template, "build", job="t-unknown", action="other", telemetry=signal),
        _row(template, "build", job="t-runner-gone", stale_cause="runner-gone", telemetry=signal),
        _row(template, "overdue", job="t-overdue-runner-gone", job_state="stale", stale_cause="runner-gone", telemetry=signal),
        *(_row(template, "build", job=f"t-{name}", telemetry={"attention": {**ATTENTION, **{f: f == flag for f in FLAGS}}})
          for name, flag in zip(SINGLE, FLAGS)),
        _row(template, "build", job="t-null", telemetry=None),
        _row(template, "build", job="t-omitted", telemetry={"attention": None}),
        _row(template, "build", job="t-empty", telemetry={"live_activity": "", "attention": {k: False for k in ATTENTION}}),
        _row(template, "build", job="t-null-activity", telemetry={"live_activity": None}),
        _row(template, "build", job="t-non-string", telemetry={"live_activity": 42}),
        _row(template, "build", job="t-missing"),
    ])
    rows[-1].pop("telemetry", None)
    snapshot["running"] = rows
    return snapshot


def _assert_telemetry_tiles(html: str, snapshot: dict, baseline: str) -> None:
    live = {"plan", "build", "review", "fix", "clarify", "update-from-main", "unknown"}
    for row in snapshot["running"]:
        job = row["job"]
        name = job[2:]
        tile = _job_tile(html, job)
        plain = _job_tile(baseline, job)
        assert f'href="{ticket_page_href(row)}"' in tile
        assert re.search(r'^<a .*? title="([^"]*)"', tile).group(1) == re.search(r'^<a .*? title="([^"]*)"', plain).group(1)
        assert re.search(r'<canvas[^>]+>', tile).group(0) == re.search(r'<canvas[^>]+>', plain).group(0)
        assert _line(tile, 3) == _line(plain, 3)
        assert _line(tile, 4) == _line(plain, 4)
        chips = re.findall(r'<span class="chip (\w+)">([^<]*)</span>', _line(tile, 1))
        tone = re.findall(r'attention-(bad|warn)', tile.split(">", 1)[0])
        if name in live:
            activity = re.search(r'<span class="[^"]*\bactivity\b[^"]*" title="([^"]*)">([^<]*)</span>', _line(tile, 2))
            assert activity and tuple(map(unescape, activity.groups())) == (ACTIVITY, ACTIVITY)
            assert ('class="glyph"' in _line(tile, 2)) == (name != "unknown")
            assert chips == CHIPS and tone == ["bad"]
        elif name in SINGLE:
            expected = CHIPS[SINGLE.index(name)]
            assert chips == [expected] and tone == [expected[0]]
            assert _line(tile, 2) == _line(plain, 2)
        else:
            assert tile == plain, name


def _assert_slot_telemetry(tmp_path: Path, page: str, panel: str) -> None:
    snapshot = _telemetry_tiles(tmp_path)
    baseline = copy.deepcopy(snapshot)
    for row in baseline["running"]:
        row.pop("telemetry", None)
    filename = MC_NAMES.get(page, f"{page}.html")
    server = _no_script(render_page(snapshot, filename))
    _assert_telemetry_tiles(server, snapshot, _no_script(render_page(baseline, filename)))
    ids = BAR + ["hud", panel]
    plain = _run_page(tmp_path / "base", baseline, page, ids)["html"][panel]
    before = _run_page(tmp_path / "before", snapshot, page, ids)["html"][panel]
    _assert_telemetry_tiles(before, snapshot, plain)
    for row in snapshot["running"]:
        server_tile, script_tile = (_job_tile(html, row["job"]) for html in (server, before))
        assert _shape(server_tile) == _shape(script_tile)
        assert [_line(server_tile, n) for n in (1, 2)] == [_line(script_tile, n) for n in (1, 2)]
    after = _run_page(tmp_path / "after", snapshot, page, ids, actions=[["advance", 1]] * 42)["html"][panel]
    for name in ("plan", "build", "review", "fix", "clarify", "update-from-main"):
        first, last = (_line(_tile(html, name), 2) for html in (before, after))
        assert unescape(re.search(r'title="([^"]*)"', last).group(1)) == ACTIVITY
        assert unescape(re.sub(r"<[^>]+>", "", last)) == ACTIVITY
        assert first != last, "the glyph should still animate"
    assert _line(_tile(before, "missing"), 2) != _line(_tile(after, "missing"), 2)
    assert re.search(r'aria-label="([^"]+)"', _line(_tile(before, "missing"), 2)).group(1) != \
        re.search(r'aria-label="([^"]+)"', _line(_tile(after, "missing"), 2)).group(1)


def _section(html: str, ident: str) -> str:
    """The server-rendered markup of the element with this id."""
    match = re.search(rf'<(section|article|div|aside|nav|main|a)\b[^>]*\bid="{re.escape(ident)}"', html)
    assert match, ident
    tag = match.group(1)
    depth = 0
    for item in re.finditer(rf"<(/?){tag}\b[^>]*>", html[match.start() :]):
        depth += -1 if item.group(1) else 1
        if depth == 0:
            return html[match.start() : match.start() + item.end()]
    raise AssertionError(f"unclosed {ident}")


def _text(markup: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", markup)).strip()


def _chart_source(path: Path) -> tuple[set[str], set[tuple[str, str]]]:
    """States and transitions read straight from a chart file, independently
    of lib.dashboard_flow."""
    text = path.read_text(encoding="utf-8")
    names = dict(re.findall(r"^  (s\d+): (.+)$", text, flags=re.M))
    edges = {
        (names[a], names[b])
        for a, b in re.findall(r"^  (s\d+) --> (s\d+)", text, flags=re.M)
    }
    return set(names.values()), edges


def _full_width_selectors(css: str) -> set[str]:
    css = re.sub(r"@media[^{]*\{(?:[^{}]*\{[^}]*\})*[^}]*\}", "", css)
    return {selector.split()[-1] for selectors, body in re.findall(r"([^{}]+)\{([^}]*)\}", css)
            if "grid-column:1/-1" in body or "position:fixed" in body for selector in selectors.split(",")}


def attention_count(out: dict) -> str:
    """The attention strip's count as the script drew it; "0" only when the
    strip is hidden and empty, as it is when nothing needs attention."""
    if out["hidden"]["attention-strip"]:
        assert out["html"]["attention-strip"] == "", out["html"]["attention-strip"]
        return "0"
    return out["text"]["attention-count"]


class _Tree(HTMLParser):
    VOID = {"meta", "br", "img", "input", "hr", "link"}

    def __init__(self, markup: str) -> None:
        super().__init__(convert_charrefs=True)
        self.root = {"tag": "root", "attrs": {}, "kids": []}
        self._stack = [self.root]
        self.feed(markup)

    def handle_starttag(self, tag: str, attrs: list) -> None:
        node = {"tag": tag, "attrs": {k: "" if v is None else v for k, v in attrs}, "kids": []}
        self._stack[-1]["kids"].append(node)
        if tag not in self.VOID:
            self._stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        while len(self._stack) > 1 and self._stack.pop()["tag"] != tag:
            pass

    def handle_data(self, data: str) -> None:
        self._stack[-1]["kids"].append(data)


def _dom(markup: str) -> dict:
    return _Tree(markup).root


def _inner(html: str, ident: str) -> str:
    outer = _section(_no_script(html), ident)
    return outer[outer.index(">") + 1 : outer.rindex("</")]


POLL_HARNESS = (
    HARNESS.replace("let nowMs = 1800000003000;", f"let nowMs = {int(NOW * 1000)};")
    .replace(
        "    } else if (kind === 'record') {",
        "    } else if (kind === 'press') {\n"
        "      const node = find(body, n => n.attrs[arg[0]] === arg[1]);\n"
        "      if (!node) throw new Error('nothing to press: ' + JSON.stringify(arg));\n"
        "      fire(node, 'click');\n"
        "    } else if (kind === 'snap') {\n"
        "      steps.push({snap: Object.fromEntries(arg.map(id => [id, ids[id].children.map(c => c.html()).join('')])),\n"
        "        hidden: Object.fromEntries(arg.map(id => [id, !!ids[id].hidden]))});\n"
        "    } else if (kind === 'focus') {\n"
        "      find(body, n => n.attrs[arg[0]] === arg[1]).focus();\n"
        "    } else if (kind === 'hashchange') {\n"
        "      windowListeners.hashchange.forEach(fn => fn());\n"
        "    } else if (kind === 'type') {\n"
        "      document.activeElement.value = arg;\n"
        "      fire(document.activeElement, 'input');\n"
        "    } else if (kind === 'keyon') {\n"
        "      steps.push({keyon: arg, prevented: fire(document.activeElement, 'keydown', {key: arg}).defaultPrevented});\n"
        "    } else if (kind === 'leave') {\n"
        "      const to = find(body, n => (arg[0] === 'class' ? n.className : n.attrs[arg[0]]) === arg[1]);\n"
        "      fire(document.activeElement, 'focusout', {relatedTarget: to});\n"
        "      to.focus();\n"
        "    } else if (kind === 'where') {\n"
        "      steps.push({where: location.href || null, value: ids['find-ticket'].value || ''});\n"
        "    } else if (kind === 'focused') {\n"
        "      const node = document.activeElement;\n"
        "      steps.push({focused: node && node.isConnected ? [node.tagName, node.attrs[arg]] : 'BODY'});\n"
        "    } else if (kind === 'record') {",
    )
    .replace(
        "'</' + this.tagName + '>'; }",
        "(this.tagName === 'input' ? '' : '</' + this.tagName + '>'); }",
    )
    .replace(
        "global.addEventListener = () => {};",
        "const windowListeners = {hashchange: []};\n"
        "global.addEventListener = (type, fn) => { if (windowListeners[type]) windowListeners[type].push(fn); };",
    )
    .replace("const status = JSON.parse(statusText);", "let status = JSON.parse(statusText);")
    .replace(
        "const intervals = [];",
        "const intervals = [];\nconst realSetTimeout = setTimeout;\nconst polls = [];\n"
        "global.setTimeout = (fn, ms) => { if (ms === 1500) polls.push(fn); return 0; };",
    )
    .replace("function act(actions) {", "async function act(actions) {")
    .replace(
        "    } else if (kind === 'press') {",
        "    } else if (kind === 'poll') {\n"
        "      status = arg;\n"
        "      polls.splice(0).forEach(fn => fn());\n"
        "      await new Promise(resolve => realSetTimeout(resolve, 50));\n"
        "    } else if (kind === 'press') {",
    )
    .replace("setTimeout(() => {\n  act(JSON.parse(actionsText));",
             "realSetTimeout(async () => {\n  await act(JSON.parse(actionsText));")
)


def _place_harness() -> str:
    return POLL_HARNESS.replace(
        "    } else if (kind === 'poll') {",
        "    } else if (kind === 'put') {\n"
        "      const scope = arg.in ? find(body, n => n.attrs.id === arg.in || n.className.split(' ')[0] === arg.in) : body;\n"
        "      const node = find(scope, n => Object.entries(arg.attr || {}).every(([k, v]) => n.attrs[k] === v) &&\n"
        "        (arg.cls === undefined || n.className.split(' ')[0] === arg.cls) && (arg.tag === undefined || n.tagName === arg.tag) &&\n"
        "        (arg.has === undefined || n.children.some(c => c.className.split(' ')[0] === arg.has)));\n"
        "      if (!node) throw new Error('nothing to put: ' + JSON.stringify(arg));\n"
        "      if (arg.focus) { node.focus(); kept = node; }\n"
        "      if (arg.left !== undefined) node.scrollLeft = arg.left;\n"
        "      if (arg.top !== undefined) node.scrollTop = arg.top;\n"
        "    } else if (kind === 'where') {\n"
        "      const node = document.activeElement;\n"
        "      const path = [];\n"
        "      for (let n = node; n && n !== body; n = n.parentNode) path.unshift(n.attrs.id || n.className.split(' ')[0] || n.tagName);\n"
        "      const scroll = [];\n"
        "      (function walk(n) { if (n.scrollLeft || n.scrollTop) scroll.push([n.className.split(' ')[0], n.scrollLeft || 0, n.scrollTop || 0, n.isConnected]);\n"
        "        n.children.forEach(walk); })(body);\n"
        "      steps.push({where: {tag: node ? node.tagName : 'BODY', attrs: node ? node.attrs : {}, cls: node ? node.className : '', path,\n"
        "        same: node === kept, connected: !!kept && kept.isConnected}, scroll});\n"
        "    } else if (kind === 'poll') {",
    ).replace("const steps = [];", "const steps = [];\nlet kept = null;")


AT_SNAPSHOT = [["advance", -3]]
SET_ACTION = (
    "    } else if (kind === 'set') {\n"
    "      const node = pick(arg.pick);\n"
    "      if (!node) throw new Error('nothing to set: ' + JSON.stringify(arg));\n"
    "      Object.assign(node, arg.props);\n"
    "      fire(node, 'change');\n"
    "      steps.push({set: arg});\n"
)


SCOPED_PICK = ("function pick(spec) {\n  return find(body,", "function pick(spec) {\n  return find(spec.within ? pick(spec.within) || new Node('none') : body,")


SIGNIN_ID = "sgn-0123456789abcdefgh"
LOADED_AT = 1800000003
CLAUDE_URL = "https://claude.com/cai/oauth/authorize?state=s1"
CODEX_URL = "https://auth.openai.com/codex/device"
REMIND = "Paste a code only from a sign-in you just started here. Never paste a code someone sent you."
START = ("POST", "/api/accounts/signin", 202, {"id": SIGNIN_ID})
TICK = ["advance", 1]


def _view(**fields: object) -> tuple:
    return ("GET", "/api/accounts/signin", 200, {"state": "awaiting-code", "url": None, "code": None,
                                                 "expires_at": None, "result": None, "error": None, **fields})


def _requests(out: dict) -> list[tuple]:
    return [(step["req"], step["url"], step["body"]) for step in out["steps"] if "req" in step]


def _gets(out: dict) -> list[str]:
    return [url for method, url, _ in _requests(out) if method == "GET"]


def _snap(out: dict, name: str) -> str:
    return next(step["html"] for step in out["steps"] if step.get("snap") == name)


def _focused(out: dict, name: str) -> dict | None:
    return next(step["focus"] for step in out["steps"] if step.get("snap") == name)


ROUTER = (
    "  if (url === '/api/settings' || url === '/api/signout' || url.startsWith('/api/accounts/')) {\n"
    "    const method = opts.method || 'GET';\n"
    "    steps.push({req: method, url, body: opts.body === undefined ? null : JSON.parse(opts.body),\n"
    "      csrf: opts.headers['X-Factory-CSRF'] === undefined ? null : opts.headers['X-Factory-CSRF']});\n"
    "    const at = replies.findIndex(r => r[0] === method && r[1] === url.split('?')[0]);\n"
    "    const [, , code, answer] = at < 0 ? [0, 0, 599, {error: 'unstubbed'}] : replies.splice(at, 1)[0];\n"
    "    return Promise.resolve({ok: code < 300, status: code, json: () => Promise.resolve(answer)});\n"
    "  }\n"
)
SNAP_ACTION = (
    "    } else if (kind === 'snap') {\n"
    "      const at = document.activeElement;\n"
    "      steps.push({snap: arg, html: ids.accounts.children.map(c => c.html()).join(''),\n"
    "        focus: at ? {field: at.getAttribute('data-field'), op: at.getAttribute('data-op'), value: at.value,\n"
    "          selection: [at.selectionStart, at.selectionEnd]} : null});\n"
    "    } else if (kind === 'focus') {\n"
    "      const node = pick(arg.pick);\n"
    "      if (!node) throw new Error('nothing to focus: ' + JSON.stringify(arg));\n"
    "      node.focus();\n"
    "      Object.assign(node, arg.props);\n"
    "      steps.push({focus: arg});\n"
)
DETACH_BLURS = (
    "  replaceChildren(...kids) { this.children.forEach(c => { c.parentNode = null; });\n",
    "  replaceChildren(...kids) { this.children.forEach(c => { c.parentNode = null; });\n"
    "    if (focusedNode && !focusedNode.isConnected) focusedNode = null;\n",
)
FOCUS_MOVES_CARET = (
    "  focus() { global.document.activeElement = this; }\n",
    "  focus() { if (this.disabled || (this.tagName === 'li' && !this.hasAttribute('tabindex'))) return;\n"
    "    if (this.tagName === 'input' && global.document.activeElement !== this) {\n"
    "      this.selectionStart = this.selectionEnd = String(this.value || '').length; }\n"
    "    global.document.activeElement = this; }\n"
    "  setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; }\n",
)
SETTLED = (
    "setTimeout(() => {\n  act(JSON.parse(actionsText));\n",
    "setTimeout(async () => {\n  for (const action of JSON.parse(actionsText)) {\n"
    "    act([action]);\n    await new Promise(resolve => setTimeout(resolve, 0));\n  }\n",
)


RELAY_EVENTS = """
const hashListeners = [];
global.addEventListener = (type, fn) => { if (type === 'hashchange') hashListeners.push(fn); };
let releaseSession, nextPoll;
const realTimeout = setTimeout;
global.setTimeout = (fn, ms, ...args) => {
  if (ms === pollMs) { nextPoll = fn; return 0; }
  return realTimeout(fn, ms, ...args);
};
Node.prototype.scrollIntoView = function () {
  steps.push({scroll: [this.tagName, this.getAttribute('data-account')]});
};
"""

RELAY_ACTIONS = """
    } else if (kind === 'session') {
      releaseSession();
    } else if (kind === 'hashchange') {
      location.hash = arg;
      hashListeners.forEach(fn => fn());
    } else if (kind === 'poll') {
      Object.assign(status, arg);
      nextPoll();
    } else if (kind === 'markup') {
      steps.push({markup: body.html()});
    } else if (kind === 'position') {
      const at = document.activeElement;
      const card = at && at.closest('article');
      steps.push({position: arg, tag: at && at.tagName, attrs: at && {...at.attrs}, cls: at && at.className,
        account: card && card.getAttribute('data-account'), disabled: !!(at && at.disabled)});
"""


def _relay_harness(session: dict, replies: list) -> str:
    from lib.dashboard_page import POLL_MS
    stubs = ("  if (url === '/api/session') {\n"
             f"    const res = {{ok: true, status: 200, json: () => Promise.resolve({json.dumps(session)})}};\n"
             "    if (JSON.parse(actionsText).some(([kind]) => kind === 'session'))\n"
             "      return new Promise(resolve => { releaseSession = () => resolve(res); });\n"
             "    return Promise.resolve(res);\n  }\n" + ROUTER)
    marker = "  if (url !== 'status.json' || opts.cache !== 'no-store') throw new Error('bad fetch ' + url);"
    key = "    } else if (kind === 'key') {\n"
    events = "global.addEventListener = () => {};"
    for needle in (marker, key, events, SCOPED_PICK[0], SETTLED[0], DETACH_BLURS[0], FOCUS_MOVES_CARET[0]):
        assert needle in HARNESS
    return (f"const replies = {json.dumps(replies)}, pollMs = {POLL_MS};\n" + HARNESS.replace(marker, stubs + marker)
            .replace(events, RELAY_EVENTS).replace(key, SET_ACTION + SNAP_ACTION + RELAY_ACTIONS + key)
            .replace(*SCOPED_PICK).replace(*SETTLED).replace(*DETACH_BLURS).replace(*FOCUS_MOVES_CARET))


def feeder(*states: str) -> dict:
    items = [{"repo": "maxharris1/cleffy", "issue": n, "state": state} for n, state in enumerate(states, 1)]
    return {"eligible": 0, "fed": 0, "waiting_capacity": 0, "waiting_blocked": 0, "items": items}


MACHINES = (
    "devices:\n"
    "  - name: box\n    local: true\n    slot_max: 3\n    harnesses:\n"
    "      claude: claude-bot\n      codex: codex-bot\n      cursor: cursor-bot\n"
    "  - name: pc\n    slot_max: 2\n    tailscale_name: pc\n    workdir_root: /w\n    factory_root: /f\n"
    "    ssh_alias: pc-{bot}\n    harnesses:\n      claude: claude-bot\n"
)


def _machines(tmp_path: Path, text: str = MACHINES) -> Path:
    path = tmp_path / "machines.yml"
    path.write_text(text, encoding="utf-8")
    return path


def _store(connection: sqlite3.Connection, harness: str, bot: str, device: str, *readings: Reading) -> None:
    usage_readings.store(connection, harness=harness, bot=bot, device=device, job_id="j", readings=list(readings))


def _readings(connection: sqlite3.Connection) -> None:
    _store(connection, "claude", "claude-bot", "box",
           Reading("five_hour", 0.42, int(NOW + 7800), NOW - 600),
           Reading("seven_day", 0.3, int(NOW + 3 * 86400), NOW - 600))
    _store(connection, "claude", "claude-bot", "pc",
           Reading("five_hour", 0.41, int(NOW + 7500), NOW - 60),
           Reading("seven_day", 0.26, int(NOW + 3 * 86400), NOW - 60))
    _store(connection, "codex", "codex-bot", "box",
           Reading("five_hour", 0.1, int(NOW + 3600), NOW - 60),
           Reading("seven_day", 0.8, int(NOW - 100), NOW - 60))
    _store(connection, "codex", "codex-bot", "pc",
           Reading("five_hour", 0.5, int(NOW + 3600), NOW - 3 * 3600),
           Reading("seven_day", 0.5, int(NOW + 86400), NOW - 3 * 3600))


def _run_series(tmp_path: Path, snapshots: list[dict], page: str, ids: list[str] | None = None,
                capture_panel: str | None = None) -> list[dict]:
    html = render_page(snapshots[0], MC_NAMES.get(page, f"{page}.html"))
    assert '<script src="/app.js" defer></script>' in html
    script = page_script(snapshots[0].get("statechart"))
    harness = HARNESS.replace(
        "const status = JSON.parse(statusText);",
        "const series = JSON.parse(statusText); let status = series[0]; let polled = 0;",
    ).replace(
        "return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve(status)}); };",
        "const s = series[Math.min(polled++, series.length - 1)]; status = s;"
        " return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve(s)}); };",
    ).replace("}, 200);\n", "}, 2500 * " + str(len(snapshots)) + ");\n").replace(
        "  createElement: (tag) => new Node(tag),",
        "  createElement: (tag) => new Node(tag),\n  querySelectorAll: (sel) => { const out = [];"
        " (function walk(n) { if (n.tagName === 'canvas') out.push(n); n.children.forEach(walk); })(body);"
        " return out; },",
    )
    harness = harness.replace(
        "eval(script);",
        "global.requestAnimationFrame = () => 0; global.performance = global.performance || {now: () => 0};"
        " eval(script.replace('return {bind: bind,', 'global.__strips = () => STRIPS; return {bind: bind,'));"
        " const seen = [];"
        " global.__snap = () => { const out = {}; global.__strips().forEach((s, k) => {"
        " out[k] = {beats: s.beats, burst: s.props.burst}; });"
        + (f" out.html = ids[{json.dumps(capture_panel)}].children.map(c => c.html()).join('');" if capture_panel else "")
        + " seen.push(out); };",
    )
    harness = harness.replace(
        "process.stdout.write(JSON.stringify({fetches, steps,",
        "process.stdout.write(JSON.stringify({fetches, steps, seen,",
    )
    script = script.replace("    PX.bind();\n", "    PX.bind();\n    if (global.__snap) global.__snap();\n")
    ids = ids or BAR + ["hud", "lanes", "just-happened", "intake"]
    return run_harness(tmp_path, harness, script, snapshots, page, ids, [])["seen"]


SAVED_LINE = "build: claude 50 hard, codex 25, gemini 25 easy; review: claude 50, codex 50, gemini 0"
FLAT_LINE = "build: claude 50, codex 25, gemini 25; review: claude 25, codex 50, gemini 25"
ROUTING_EDITOR = {
    "generated_at_epoch": 1_800_000_000.0,
    "routing_editor": {
        "state": "ok", "version": 4, "saved_by": "max", "saved_at": 1_799_999_700.0,
        "name": None, "pools": {},
        "shares": {"claude": {"difficulty": "hard", "build": 50, "review": 50},
                   "codex": {"difficulty": "any", "build": 25, "review": 50},
                   "gemini": {"difficulty": "easy", "build": 25, "review": 0}},
        "catalog": {
            "claude": [{"model": "claude-opus-5-5", "efforts": list(EFFORTS)}],
            "codex": [{"model": "gpt-6.2-astra", "efforts": list(EFFORTS)},
                      {"model": "gpt-6.2-sol", "efforts": list(EFFORTS)}],
            "cursor": [{"model": "claude-opus-4-6", "efforts": list(EFFORTS)},
                       {"model": "gpt-5.4", "efforts": list(EFFORTS)}],
            "gemini": [{"model": "gemini-4-neon", "efforts": list(EFFORTS)}],
        },
        "audit": [
            {"id": 5, "at": 1_799_999_955.0, "actor": "sam", "action": "save", "result": "refused",
             "error": "build-total", "previous": SAVED_LINE, "new": "refused"},
            {"id": 4, "at": 1_799_999_700.0, "actor": "max", "action": "save", "result": "applied",
             "error": None, "previous": "defaults", "new": SAVED_LINE},
            {"id": 3, "at": 1_799_992_380.0, "actor": "max", "action": "reset", "result": "applied",
             "error": None, "previous": FLAT_LINE, "new": "defaults"},
            {"id": 2, "at": 1_799_899_200.0, "actor": "max", "action": "save", "result": "applied",
             "error": None, "previous": "defaults", "new": FLAT_LINE},
        ],
        "rows": [
            {"harness": "claude", "difficulty": "hard",
             "build": {"model": "claude-opus-5-5", "listed": True, "on": True, "share": 50, "flag": None},
             "review": {"model": "claude-opus-5-5", "listed": True, "on": True, "share": 50, "flag": None},
             "plan": {"model": "claude-opus-5-5", "listed": True, "on": True, "share": 100, "flag": None},
             "orchestrate": {"model": "claude-opus-5-5", "listed": True, "on": True, "share": 100, "flag": None},
             "qa": {"model": "claude-opus-5-5", "listed": True, "on": True, "share": 100, "flag": None}},
            {"harness": "codex", "difficulty": "any",
             "build": {"model": "gpt-6.2-astra", "listed": True, "on": True, "share": 25, "flag": None},
             "review": {"model": "gpt-6.2-sol", "listed": True, "on": True, "share": 50, "flag": None},
             "plan": {"model": "gpt-6.2-astra", "listed": True, "on": True, "share": 0, "flag": None},
             "orchestrate": {"model": "gpt-6.2-astra", "listed": True, "on": True, "share": 0, "flag": None},
             "qa": {"model": "gpt-6.2-astra", "listed": True, "on": True, "share": 0, "flag": None}},
            {"harness": "cursor", "difficulty": "any",
             "build": {"model": "claude-opus-4-6", "listed": True, "on": False, "share": None, "flag": "unmentioned"},
             "review": {"model": "gpt-5.4", "listed": True, "on": False, "share": None, "flag": "unmentioned"},
             "plan": {"model": None, "listed": False, "on": False, "share": None, "flag": None},
             "orchestrate": {"model": None, "listed": False, "on": False, "share": None, "flag": None},
             "qa": {"model": None, "listed": False, "on": False, "share": None, "flag": None}},
            {"harness": "gemini", "difficulty": "easy",
             "build": {"model": None, "listed": False, "on": False, "share": 25, "flag": "unlisted"},
             "review": {"model": "gemini-4-neon", "listed": True, "on": True, "share": 0, "flag": None},
             "plan": {"model": "gemini-4-neon", "listed": True, "on": True, "share": 0, "flag": None},
             "orchestrate": {"model": "gemini-4-neon", "listed": True, "on": True, "share": 0, "flag": None},
             "qa": {"model": "gemini-4-neon", "listed": True, "on": True, "share": 0, "flag": None}},
        ],
        "live": {"state": "ok", "since": 1_799_395_140.0, "computed_at": 1_799_999_940.0, "roles": {
            "build": {"tickets": 8, "risk_high": 2, "plan_first": 3, "overlap": 1, "rows": [
                {"harness": "codex", "model": "gpt-6.2-astra", "tickets": 4, "risk_high": 1, "plan_first": 2},
                {"harness": "claude", "model": "claude-opus-5-5", "tickets": 2, "risk_high": 0, "plan_first": 1},
                {"harness": "gemini", "model": "gemini-3", "tickets": 1, "risk_high": 1, "plan_first": 0},
                {"harness": "grok", "model": None, "tickets": 1, "risk_high": 0, "plan_first": 0},
                {"harness": "claude", "model": None, "tickets": 1, "risk_high": 0, "plan_first": 0}]},
            "review": {"tickets": 0, "risk_high": 0, "plan_first": 0, "overlap": 0, "rows": []},
        }},
    },
}


def efficiency_snapshot(tmp_path: Path, *, readings: bool = True, telemetry: tuple[dict, ...] = ()) -> dict:
    db, log = seeded(tmp_path)
    if telemetry:
        for n, row in enumerate(telemetry):
            add_telemetry(db, f"d-job-{n:03d}", **{"finished_at": NOW - 100 - n, "exit_code": 0,
                                                   "exit_reason": "success; exit 0", **row})
    with sqlite3.connect(db) as connection:
        for repo, ticket, state, rounds in (
            ("maxharris1/factory", "65", "merged", 0),
            ("maxharris1/cleffy", "96", "merged", 0),
            ("maxharris1/factory", "77", "done", 1),
            ("maxharris1/factory", "98", "handed-off", 2),
            ("maxharris1/factory", "99", "building", 0),
        ):
            add_ticket(connection, repo, ticket, state=state, review_round=rounds)
        if readings:
            _readings(connection)
    return collect_snapshot(db, log, now=NOW, machines_path=_machines(tmp_path))


GOOD = "weekly-2026-11-23.json"
SINCE = "2026-11-16T13:00:00Z"
UNTIL = "2026-11-23T13:00:00Z"


def evals_report(metrics: dict | None = None) -> dict:
    return {
        "window": {"since": SINCE, "until": UNTIL},
        "windowed_metrics": ["poll-errors"],
        "metrics": {"tickets-succeeded": 3} if metrics is None else metrics,
        "followups": [],
        "qa": {"unrecorded": "no qa table"},
    }


def write_week(directory: Path, name: str, payload: object = None) -> Path:
    path = directory / name
    if isinstance(payload, bytes):
        path.write_bytes(payload)
    else:
        text = payload if isinstance(payload, str) else json.dumps(payload or evals_report())
        path.write_text(text, encoding="utf-8")
    return path


POLLING = (
    HARNESS.replace("function act(actions) {", "async function act(actions) {")
    .replace("const intervals = [];", "const intervals = [];\nconst realSetTimeout = setTimeout;\nconst polls = [];\n"
             "global.setTimeout = (fn, ms) => fn && fn.name === 'poll' ? polls.push(fn) : realSetTimeout(fn, ms);")
    .replace("let evalsFetches = 0;", "let evalsFetches = 0;\nlet evalsServed = null;\nconst heldEvals = [];")
    .replace(
        "    const answer = evalsAnswer || {status: 404, body: null};\n"
        "    return Promise.resolve(",
        "    const answer = evalsServed || evalsAnswer || {status: 404, body: null};\n"
        "    const reply = {ok: answer.status === 200, status: answer.status, json: () => Promise.resolve(answer.body)};\n"
        "    if (answer.hold) return new Promise((resolve, reject) => heldEvals.push(\n"
        "      {release: () => resolve(reply), drop: () => reject(new Error('dropped'))}));\n"
        "    return Promise.resolve(",
    )
    .replace(
        "    } else if (kind === 'record') {",
        "    } else if (kind === 'poll') {\n"
        "      Object.assign(status, arg);\n"
        "      polls.splice(0).forEach(fn => fn());\n"
        "      await new Promise(resolve => realSetTimeout(resolve, 20));\n"
        "    } else if (kind === 'serve') {\n"
        "      evalsServed = arg;\n"
        "    } else if (kind === 'drop' || kind === 'release') {\n"
        "      heldEvals.splice(0).forEach(held => held[kind]());\n"
        "      await new Promise(resolve => realSetTimeout(resolve, 20));\n"
        "    } else if (kind === 'record') {",
    )
    .replace("setTimeout(() => {\n  act(JSON.parse(actionsText));",
             "realSetTimeout(async () => {\n  await act(JSON.parse(actionsText));")
)


CHROME = next(
    (
        path
        for path in (
            *(shutil.which(name) for name in ("google-chrome", "chromium", "chromium-browser", "chrome")),
            *sorted(glob.glob(str(Path.home() / ".cache/ms-playwright/chromium-*/chrome-linux64/chrome"))),
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        )
        if path and Path(path).is_file()
    ),
    None,
)
needs_chrome = pytest.mark.skipif(CHROME is None, reason="no Chrome or Chromium found")
FOLD = 900


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


def publish_assets(root: Path, *snapshots: dict) -> None:
    assets, *others = (render_static_assets(snapshot) for snapshot in snapshots)
    assert all(other == assets for other in others), "sites that share one root app.js need the same assets"
    for name, text in assets.items():
        (root / name).write_text(text, encoding="utf-8")


class TargetNavigated(Exception):
    pass


class _ChromeHost:
    """Single headless Chrome process shared across tests via isolated CDP BrowserContexts."""

    def __init__(self, profile: Path) -> None:
        to_chrome_r, self._to_chrome = os.pipe()
        self._from_chrome, from_chrome_w = os.pipe()
        self._proc = subprocess.Popen(
            ["bash", "-c", f'exec "$0" "$@" 3<&{to_chrome_r} 4>&{from_chrome_w}', CHROME,
             "--headless=new", "--no-sandbox", "--disable-gpu", "--no-first-run",
             "--disable-crash-reporter", "--disable-breakpad",
             "--remote-debugging-pipe", f"--user-data-dir={profile}", "--window-size=1440,900",
             "about:blank"],
            pass_fds=(to_chrome_r, from_chrome_w), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        os.close(to_chrome_r)
        os.close(from_chrome_w)
        self._buf = b""
        self._next = 0
        self.send("Browser.getVersion")

    def send(self, method: str, session: str | None = None, **params: object) -> dict:
        self._next += 1
        message: dict = {"id": self._next, "method": method, "params": params}
        if session:
            message["sessionId"] = session
        os.write(self._to_chrome, json.dumps(message).encode() + b"\0")
        while True:
            while b"\0" not in self._buf:
                chunk = os.read(self._from_chrome, 1 << 16)
                assert chunk, "chrome closed the debugging pipe"
                self._buf += chunk
            raw, self._buf = self._buf.split(b"\0", 1)
            reply = json.loads(raw)
            if reply.get("id") == self._next:
                if reply.get("error", {}).get("message") == "Inspected target navigated or closed":
                    raise TargetNavigated(reply)
                assert "error" not in reply, reply
                return reply["result"]

    def alive(self) -> bool:
        return self._proc.poll() is None

    def close(self) -> None:
        import signal

        with contextlib.suppress(Exception):
            if self.alive():
                self.send("Browser.close")
                self._proc.wait(timeout=3)
        with contextlib.suppress(OSError):
            os.killpg(self._proc.pid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            self._proc.kill()
        self._proc.wait()
        for fd in (self._to_chrome, self._from_chrome):
            with contextlib.suppress(OSError):
                os.close(fd)


_SHARED_HOST: _ChromeHost | None = None


def shared_chrome_pid() -> int | None:
    if _SHARED_HOST is not None and _SHARED_HOST.alive():
        return _SHARED_HOST._proc.pid
    return None


@contextlib.contextmanager
def shared_chrome_host(profile: Path):
    global _SHARED_HOST
    host = _ChromeHost(profile)
    _SHARED_HOST = host
    try:
        yield host
    finally:
        _SHARED_HOST = None
        host.close()


class _Chrome:
    """Headless Chrome driven over --remote-debugging-pipe: NUL-framed CDP JSON on fds 3 and 4."""

    def __init__(self, profile: Path) -> None:
        if _SHARED_HOST is not None and _SHARED_HOST.alive():
            self._host = _SHARED_HOST
            self._owned = False
            self._context_id: str | None = self._host.send("Target.createBrowserContext")["browserContextId"]
            self._target_id: str | None = self._host.send(
                "Target.createTarget", url="about:blank", browserContextId=self._context_id
            )["targetId"]
        else:
            self._host = _ChromeHost(profile)
            self._owned = True
            self._context_id = None
            self._target_id = self._host.send("Target.createTarget", url="about:blank")["targetId"]
        self.session = self._host.send("Target.attachToTarget", targetId=self._target_id, flatten=True)["sessionId"]

    def send(self, method: str, session: str | None = None, **params: object) -> dict:
        return self._host.send(method, session, **params)

    def run(self, expression: str) -> object:
        result = self.send("Runtime.evaluate", self.session, expression=expression,
                           awaitPromise=True, returnByValue=True)
        assert "exceptionDetails" not in result, result
        return result["result"].get("value")

    def wait_for(self, expression: str, what: str) -> None:
        deadline = time.monotonic() + 30
        while True:
            try:
                if self.run(expression):
                    return
            except TargetNavigated:
                pass
            assert time.monotonic() < deadline, f"never showed {what}"
            time.sleep(0.05)

    def close(self) -> None:
        if self._owned:
            self._host.close()
            return
        if self._context_id is not None and self._host.alive():
            with contextlib.suppress(Exception):
                self._host.send("Target.disposeBrowserContext", browserContextId=self._context_id)
            self._context_id = None
            self._target_id = None


def _page_with_status_stub(snapshot: dict, page: str) -> str:
    from lib.dashboard_page import app_css
    shim = (
        "<script>window.fetch = function () { return Promise.resolve({ok: true, status: 200,"
        f" json: function () {{ return Promise.resolve({json.dumps(snapshot)}); }}}}); }};</script>"
    )
    return (
        render_page(snapshot, page)
        .replace('<link rel="stylesheet" href="/app.css">', f"<style>{app_css()}</style>", 1)
        .replace('<script src="/app.js" defer></script>', shim + f"<script>{page_script(snapshot.get('statechart'))}</script>", 1)
    )


FIXTURE_LOAD_TIMEOUT = 15.0
FIXTURE_POLL_INTERVAL = 0.02
_NET_ERROR_RE = re.compile(r"\bnet::(ERR_[A-Z0-9_]{1,48})\b")


class BrowserFixtureError(AssertionError):
    def __init__(self, stage: str, category: str) -> None:
        self.stage = stage
        self.category = category
        super().__init__(f"browser fixture setup failed at {stage}: {category}")


def _navigation_error_category(error_text: object) -> str:
    __tracebackhide__ = True
    if isinstance(error_text, str):
        match = _NET_ERROR_RE.search(error_text)
        if match is not None:
            return match.group(0)
    return "navigation-error"


def _status_class_category(link_class: object) -> str:
    __tracebackhide__ = True
    tokens = set(link_class.split()) if isinstance(link_class, str) else set()
    if "link" in tokens and "lost" in tokens:
        return "link lost"
    if "link" in tokens and "stale" in tokens:
        return "link stale"
    return "unexpected-status-state"


@contextlib.contextmanager
def _serve_html_fixture(html: str):
    __tracebackhide__ = True
    body = html.encode("utf-8")
    token = secrets.token_hex(8)
    route = f"/fixture-{token}.html"

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            req_path = urllib.parse.urlsplit(self.path).path
            if req_path == route:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(body)
                return
            self.send_response(204 if req_path == "/favicon.ico" else 404)
            self.send_header("Connection", "close")
            self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.02},
        name=f"browser-fixture-{token}",
        daemon=True,
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}{route}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _fixture_probe_script(url: str, *, require_live_link: bool) -> str:
    __tracebackhide__ = True
    expected = json.dumps(url)
    if not require_live_link:
        return (
            "(function () {"
            f" var href = String(location.href || ''), expected = {expected};"
            " var scheme = href.indexOf(':') > 0 ? href.slice(0, href.indexOf(':')).toLowerCase() : '';"
            " var link = document.getElementById('link');"
            " var fontsLoaded = !document.fonts || document.fonts.status === 'loaded';"
            " return {matched: href === expected, errorPage: scheme === 'chrome-error',"
            " readyState: String(document.readyState || ''), hasLink: !!link,"
            " linkClass: link ? String(link.className || '') : null,"
            " fonts: fontsLoaded ? 'ready' : 'pending'};"
            "})()"
        )
    return (
        "(function () {"
        f" var href = String(location.href || ''), expected = {expected};"
        " var scheme = href.indexOf(':') > 0 ? href.slice(0, href.indexOf(':')).toLowerCase() : '';"
        " var matched = href === expected;"
        " var readyState = String(document.readyState || '');"
        " var link = document.getElementById('link');"
        " var linkClass = link ? String(link.className || '') : null;"
        " var base = {matched: matched, errorPage: scheme === 'chrome-error',"
        " readyState: readyState, hasLink: !!link, linkClass: linkClass, fonts: 'idle'};"
        " if (!matched || readyState !== 'complete' || !link || / boot/.test(' ' + linkClass) || linkClass !== 'link live') return base;"
        " if (!window.__factoryFontsState) {"
        "   window.__factoryFontsState = 'pending';"
        "   Promise.resolve(document.fonts && document.fonts.ready).then("
        "     function () { window.__factoryFontsState = 'ready'; },"
        "     function () { window.__factoryFontsState = 'failed'; }"
        "   );"
        " }"
        " return Promise.resolve().then(function () { return Promise.resolve(); }).then(function () {"
        "   base.fonts = window.__factoryFontsState;"
        "   return base;"
        " });"
        "})()"
    )


class Browser:
    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        to_chrome, self._send = os.pipe()
        self._recv, from_chrome = os.pipe()

        def pipes() -> None:
            os.dup2(to_chrome, 3)
            os.dup2(from_chrome, 4)

        self.proc = subprocess.Popen(
            [CHROME, "--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
             "--remote-debugging-pipe", f"--user-data-dir={self.tmp.name}", "about:blank"],
            pass_fds=(3, 4), preexec_fn=pipes,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        os.close(to_chrome)
        os.close(from_chrome)
        self._buffer = b""
        self._id = 0
        self._events: list[dict] = []
        target = self._call("Target.createTarget", url="about:blank")["targetId"]
        self.session = self._call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
        self.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": "reduce"}])

    def _call(self, method: str, session: str | None = None, **params: object) -> dict:
        self._id += 1
        message = {"id": self._id, "method": method, "params": params}
        if session:
            message["sessionId"] = session
        os.write(self._send, json.dumps(message).encode() + b"\0")
        while True:
            while b"\0" not in self._buffer:
                chunk = os.read(self._recv, 1 << 20)
                assert chunk, "Chrome closed its DevTools pipe"
                self._buffer += chunk
            raw, self._buffer = self._buffer.split(b"\0", 1)
            reply = json.loads(raw)
            if reply.get("id") == self._id:
                if reply.get("error", {}).get("message") == "Inspected target navigated or closed":
                    raise TargetNavigated(reply)
                assert "error" not in reply, reply["error"]
                return reply["result"]
            if "method" in reply:
                self._events.append(reply)

    def drain_events(self) -> list[dict]:
        while b"\0" in self._buffer:
            raw, self._buffer = self._buffer.split(b"\0", 1)
            reply = json.loads(raw)
            if "method" in reply:
                self._events.append(reply)
        events, self._events = self._events, []
        return events

    def call(self, method: str, **params: object) -> dict:
        return self._call(method, self.session, **params)

    def eval(self, expression: str) -> object:
        result = self.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        assert "exceptionDetails" not in result, result["exceptionDetails"]
        return result["result"].get("value")

    _serve_fixture = staticmethod(_serve_html_fixture)

    def _open_fixture(
        self,
        html: str,
        width: int,
        height: int = 900,
        *,
        require_live_link: bool = True,
        timeout: float = FIXTURE_LOAD_TIMEOUT,
        poll_interval: float = FIXTURE_POLL_INTERVAL,
    ) -> None:
        __tracebackhide__ = True
        with self._serve_fixture(html) as url:
            # Chrome will not size a window below 500px wide.
            self.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=False)
            nav = self.call("Page.navigate", url=url)
            if isinstance(nav, dict) and nav.get("errorText"):
                raise BrowserFixtureError("navigation", _navigation_error_category(nav["errorText"]))
            probe = _fixture_probe_script(url, require_live_link=require_live_link)
            deadline = time.monotonic() + timeout
            stage = "navigation"
            category = "navigation-timeout"
            while True:
                state = None
                try:
                    state = self.eval(probe)
                except TargetNavigated:
                    state = None
                if isinstance(state, dict):
                    if state.get("errorPage"):
                        raise BrowserFixtureError("navigation", "browser-error-document")
                    if not state.get("matched"):
                        stage, category = "navigation", "navigation-timeout"
                    elif state.get("readyState") != "complete":
                        stage, category = "document", "document-load-timeout"
                    elif not state.get("hasLink"):
                        raise BrowserFixtureError("shell", "missing-status-element")
                    elif require_live_link:
                        link_class = state.get("linkClass")
                        link_str = link_class if isinstance(link_class, str) else ""
                        if " boot" in f" {link_str}":
                            stage, category = "shell", "status-boot-timeout"
                        elif link_str != "link live":
                            raise BrowserFixtureError("shell", _status_class_category(link_str))
                        else:
                            fonts = state.get("fonts")
                            if fonts == "ready":
                                return
                            if fonts == "failed":
                                raise BrowserFixtureError("fonts", "fonts-rejected")
                            stage, category = "fonts", "fonts-timeout"
                    else:
                        if state.get("fonts") == "ready":
                            return
                        stage, category = "fonts", "fonts-timeout"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BrowserFixtureError(stage, category)
                time.sleep(min(poll_interval, remaining))

    def open(
        self,
        html: str,
        width: int,
        height: int = 900,
        *,
        timeout: float = FIXTURE_LOAD_TIMEOUT,
        poll_interval: float = FIXTURE_POLL_INTERVAL,
    ) -> None:
        __tracebackhide__ = True
        self._open_fixture(
            html, width, height, require_live_link=True, timeout=timeout, poll_interval=poll_interval
        )

    def open_static(
        self,
        html: str,
        width: int,
        height: int = 900,
        *,
        timeout: float = FIXTURE_LOAD_TIMEOUT,
        poll_interval: float = FIXTURE_POLL_INTERVAL,
    ) -> None:
        __tracebackhide__ = True
        self._open_fixture(
            html, width, height, require_live_link=False, timeout=timeout, poll_interval=poll_interval
        )

    def screenshot(self, path: Path, width: int, full_page: bool = True) -> None:
        if full_page:
            height = self.eval("document.documentElement.scrollHeight")
            self.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=False)
        self.eval("new Promise(function (done) { requestAnimationFrame(function () { requestAnimationFrame(done); }); })")
        path.write_bytes(base64.b64decode(self.call("Page.captureScreenshot", format="png")["data"]))

    def close(self) -> None:
        self.proc.kill()
        self.proc.wait()
        os.close(self._send)
        os.close(self._recv)
        self.tmp.cleanup()


@pytest.fixture
def browser():
    chrome = Browser()
    yield chrome
    chrome.close()


TICKET_IDS = BAR + ["hud", "ticketview"]


def _quote(address: str) -> str:
    return urllib.parse.quote(address, safe="-_.!~*'()")


def _requeued_after_a_run(tmp_path: Path) -> dict:
    from lib.device_pool import DevicePool
    from lib.job_state import requeue_link_drop
    from lib.machines_yml import MachinesConfig
    from lib.queue import SQLiteJobQueue

    db, log = seeded(tmp_path)
    DevicePool(SQLiteJobQueue(db, clock=lambda: NOW), MachinesConfig(devices=()))
    with sqlite3.connect(db) as connection:
        add_job(connection, "r-retry", action="fix", recipient="codex", state="failed", ticket_id="52")
    add_telemetry(db, "r-retry", finished_at=NOW - 30, exit_code=0, exit_reason="done")
    with sqlite3.connect(db) as connection:
        assert requeue_link_drop(connection, "r-retry", now=NOW - 5, reason="SSH link dropped")
    snapshot = collect_snapshot(db, log, now=NOW)
    row = next(row for row in snapshot["running"] + snapshot["queued"] if row["job"] == "r-retry")
    assert row["telemetry"]["tokens_in"] == 24763
    return snapshot


SHIPPED = "maxharris1/cleffy#88"
RECORD = {"idle": "maxharris1/tracy-harris-coaching#5", "stopped": "aut0-code/aut0#AUT-7", "shipped": SHIPPED}


def _visit(state: str, who: str, at: float, took: float | None, reason: str | None, current: bool = False) -> dict:
    return {"state": state, "who": who, "started_at": at, "duration_seconds": took, "time_known": True,
            "off_chart": False, "reason": reason, "current": current}


def _with_shipped(snapshot: dict) -> dict:
    visits = [_visit("intake", "script", NOW - 9000, 600, None),
              _visit("building", "codex", NOW - 8400, 4800, "plan approved"),
              _visit("merged", "script", NOW - 3600, None, "PR merged", current=True)]
    snapshot[RECORDS][SHIPPED] = {
        "repo": "maxharris1/cleffy", "ticket_id": "88", "state": "merged", "state_age_seconds": 3600, "round": 2,
        "hops": 2, "off_chart_count": 0, "terminal": True, "hops_to_shipped": 0, "all_durations_known": False,
        "visits": visits, "stopped": None, "jobs": [],
        "shipped": {"at": NOW - 3600, "how": "merged", "intake_to_ship_seconds": 5400, "revise_rounds": 2, "jobs": 3,
                    "tokens_in": None, "tokens_out": None, "cost_usd": None},
    }
    snapshot["tickets"].append({**snapshot["tickets"][-1], "repo": "maxharris1/cleffy", "ticket_id": "88", "source": "#88",
                                "pr": "91", "state": "merged", "round": 2})
    return snapshot


EXPOSURE_ADDRESS = "maxharris1/factory#1014"
REAL = Exposure("gpt-5.5-codex", "codex-cli 0.98.0", hashlib.sha256(b"brief").hexdigest(),
                ("/skills/factory-reviewer/SKILL.md", "/skills/poteto-mode/SKILL.md"), "mac-mini-2",
                "d60fba4d163ee847997dad6036db1f19e26b2e4a", "high", "codex")


def _exposed(tmp_path: Path, found: Exposure | None) -> dict:
    from lib import exposure
    from lib.queue import JobRequest

    db = tmp_path / "orch.db"
    queue = make_db(db)
    queue.enqueue(JobRequest(repo="maxharris1/factory", ticket_id="1014", action="review", recipient="codex",
                             source_comment_id="c1", timeout_seconds=600), dedupe_key="k1")
    job = queue.claim("codex")
    assert job is not None and job.state == "running"
    if found is not None:
        with contextlib.closing(sqlite3.connect(db)) as connection, connection:
            exposure.ensure_table(connection)
            exposure.write(connection, job.id, found, NOW)
    return collect_snapshot(db, tmp_path / "missing.log", now=1_800_000_002.0, alive=None)


def _serve(tmp_path: Path, sites: dict[str, dict], status_delay: float = 0.0,
           records_gate: threading.Event | None = None) -> http.server.ThreadingHTTPServer:
    for name, snapshot in sites.items():
        site = tmp_path / "site" / name
        site.mkdir(parents=True)
        for page, html in render_pages(snapshot).items():
            (site / page).write_text(html, encoding="utf-8")
        (site / "status.json").write_text(json.dumps(snapshot), encoding="utf-8")
        (site / "tickets.json").write_text(tickets_json(snapshot), encoding="utf-8")
    publish_assets(tmp_path / "site", *sites.values())

    class Handler(QuietHandler):
        def do_GET(self) -> None:
            if self.path.endswith("/status.json"):
                time.sleep(status_delay)
            if records_gate is not None and self.path.endswith("/tickets.json"):
                records_gate.wait(30)
            super().do_GET()

    handler = functools.partial(Handler, directory=str(tmp_path / "site"))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _wait(chrome: _Chrome, ready: str) -> None:
    chrome.wait_for(f"document.readyState === 'complete' && !!({ready})", ready)


def _open(chrome: _Chrome, url: str, ready: str) -> None:
    chrome.send("Page.navigate", chrome.session, url=url)
    _wait(chrome, ready)


def _all(node: dict, pred) -> list[dict]:
    found = []
    for kid in node["kids"]:
        if isinstance(kid, dict):
            if pred(kid):
                found.append(kid)
            found += _all(kid, pred)
    return found


def _one(node: dict, pred) -> dict:
    (found,) = _all(node, pred)
    return found


def _dom_text(node: dict) -> str:
    return "".join(kid if isinstance(kid, str) else _dom_text(kid) for kid in node["kids"])


def _card(markup: str, key: str) -> dict:
    return _one(_dom(markup), lambda n: n["attrs"].get("data-ticket") == key)


CI_REPO = "maxharris1/cleffy"
CI_HEAD_A = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
CI_HEAD_B = "b2c3d4e5f60718293a4b5c6d7e8f901234567890"
CI_HEAD_C = "c3d4e5f60718293a4b5c6d7e8f90123456789012"
CI_HEAD_D = "d4e5f60718293a4b5c6d7e8f9012345678901234"


def add_ci(
    connection: sqlite3.Connection, ticket: str, head: str, name: str, status: str,
    conclusion: str | None = None, **columns: object,
) -> None:
    row = {"repo": CI_REPO, "ticket_id": ticket, "head": head, "workflow": "actions-run:1",
           "check_name": name, "status": status, "conclusion": conclusion, "created_at": NOW - 600, "seen_at": NOW - 5, **columns}
    connection.execute(
        f"INSERT INTO ci_jobs ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values())
    )


def snapshot_with(tmp_path: Path, seed) -> dict:
    db, log = seeded(tmp_path)
    with sqlite3.connect(db) as connection:
        seed(connection)
    return collect_snapshot(db, log, now=NOW)


def ci_fixture(connection: sqlite3.Connection) -> None:
    for shard, runner, kind in ((1, None, "github-hosted"), (2, "pc-wsl-bots-1", "self-hosted"),
                                (3, "pc-wsl-bots-2", "self-hosted")):
        add_ci(connection, "13", CI_HEAD_B, f"pytest ({shard}/4)", "in_progress", pr="113", run_id="9100",
               job_id=f"910{shard}", created_at=NOW - 300, started_at=NOW - 300 + 20 * shard,
               runner_name=runner, runner_kind=kind)
    add_ci(connection, "13", CI_HEAD_B, "pytest (4/4)", "queued", pr="113", run_id="9100", job_id="9104",
           created_at=NOW - 300)
    add_ci(connection, "13", CI_HEAD_B, "lint", "completed", "success", pr="113", run_id="9100", job_id="9105",
           created_at=NOW - 300, started_at=NOW - 290, completed_at=NOW - 250, runner_kind="github-hosted")
    add_ci(connection, "12", CI_HEAD_A, "pytest", "queued", pr="112", run_id="9200", job_id="9201",
           created_at=NOW - 60)
    add_ci(connection, "14", CI_HEAD_C, "pytest", "completed", "success", pr="114", created_at=NOW - 900,
           started_at=NOW - 880, completed_at=NOW - 700, runner_kind="github-hosted")
    add_ci(connection, "13", CI_HEAD_D, "pytest (2/4)", "completed", "failure", pr="113", run_id="8800",
           job_id="8802", created_at=NOW - 4000, started_at=NOW - 3990, completed_at=NOW - 3600,
           runner_name="pc-wsl-bots-1", runner_kind="self-hosted", seen_at=NOW - 3500,
           failing_tests=json.dumps(["tests/test_dashboard_lanes.py::test_queue_belt_moves",
                                     "tests/test_feeder.py::test_waiting_on_capacity"]))
    add_ci(connection, "12", CI_HEAD_C, "lint", "completed", "timed_out", pr="112", run_id="8700", job_id="8701",
           created_at=NOW - 8000, started_at=NOW - 7990, completed_at=NOW - 7200, runner_kind="github-hosted",
           seen_at=NOW - 7000)


def _pooled(connection: sqlite3.Connection) -> None:
    ci_fixture(connection)
    for name in ("pc-wsl-bots-1", "pc-wsl-bots-2", "pc-wsl-bots-3"):
        connection.execute("INSERT INTO ci_runners VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (CI_REPO, name, "Linux", "online", 0, '["self-hosted","factory-linux"]', NOW))


def compact_snapshot(tmp_path: Path) -> dict:
    snapshot = snapshot_with(tmp_path, _pooled)
    (ticket,) = [t for t in snapshot["tickets"] if t["repo"] == CI_REPO and str(t["ticket_id"]) == "13"]
    ticket["ci_wait"] = {"reason": "ci-pending", "checks": ["pytest"], "waiting_seconds": 125, "round": 3}
    snapshot["ci_lane"] = ci_lane(snapshot)
    return snapshot


def crowded_snapshot(tmp_path: Path, *conclusions: str) -> dict:
    snapshot = compact_snapshot(tmp_path)
    (run,) = [r for r in snapshot["ci_runs"]["runs"] if r["ticket_id"] == "13"]
    (ticket,) = [t for t in snapshot["tickets"] if t["repo"] == CI_REPO and str(t["ticket_id"]) == "13"]
    lint = next(job for job in run["jobs"] if job["name"] == "lint")
    run["jobs"] += [{**lint, "name": f"extra ({c})", "conclusion": c} for c in conclusions]
    for row in (run, ticket):
        row.update(repo="maxharris1/factory", ticket_id="855")
    run["pr"] = "856"
    snapshot["ci_lane"] = ci_lane(snapshot)
    return snapshot


@functools.cache
def dashboard_server():
    spec = importlib.util.spec_from_file_location(
        "factory_dashboard_http_support", ROOT / "deploy" / "factory-dashboard-http.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUN_ID = "0123456789abcdef0123456789abcdef"
AT = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)


def _make_lane_evidence(root: Path, run_id: str = RUN_ID) -> Path:
    run_folder = root / run_id
    lane = run_folder / "lane-1"
    shot = lane / "qa-1" / "01-landing-desktop-1440x900.png"
    clip = lane / "qa-1" / "walkthrough.webm"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"\x89PNG\r\n\x1a\nfake-png")
    clip.write_bytes(b"\x1aE\xdf\xa3fake-webm")
    (lane / "result.json").write_text(
        json.dumps({"scenarios": [{"id": "qa-1", "result": "verified"}]}),
        encoding="utf-8",
    )
    (lane / "manifest.json").write_text(
        json.dumps({
            "files": [
                {"path": "qa-1/01-landing-desktop-1440x900.png"},
                {"path": "qa-1/walkthrough.webm"},
                {"path": "../escape.png"},
            ]
        }),
        encoding="utf-8",
    )
    return run_folder


def _body(action: str, words: str = "Looks good.", *, head: str | None) -> str:
    from tests.qa_support import REPO, TICKET

    server = dashboard_server()
    facts = server.ActFacts(REPO, TICKET, int(TICKET), head, None, server.words_block(words, AT))
    return server.ACTIONS[action].body(facts)


QA_REPO = "maxharris1/factory"
EVIDENCE_ROOT = "/srv/qa-evidence-private"
AGENT_URL = "https://agent.example.invalid/a"


def _run(connection, run_id: str, ticket_id: str, *, repo: str = QA_REPO, head: str = "h2", scope: str = "full",
         runner: str = "claude-cloud", arm: str = "primary", state: str = "reported", result: str | None = None,
         reason: str | None = None, started_at: float = NOW - 900, finished_at: float | None = None,
         evidence_dir: str | None = None, bucket_deleted_at: float | None = None,
         comment_id: str | None = None) -> None:
    connection.execute(
        "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, result, "
        "reason, started_at, finished_at, evidence_dir, bucket_deleted_at, comment_id) "
        "VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, repo, ticket_id, head, scope, runner, arm, None if scope == "none" else f"j-{run_id[:8]}",
         state, result, reason, started_at, finished_at, evidence_dir, bucket_deleted_at, comment_id),
    )


def _lane(connection, run_id: str, slice_: int, asked: list[str], *, kind: str = "head", attempt: int = 1,
          state: str = "reported", runner: str = "claude-cloud", results: dict[str, str] | None = None,
          lane_id: str | None = None, agent_url: str | None = AGENT_URL, started_at: float = NOW - 600,
          finished_at: float | None = None, lane_no: int = 1) -> None:
    result = None if results is None else json.dumps(
        {"scenarios": [{"id": "s-" + item.removeprefix("qa-"), "result": word} for item, word in results.items()]}
    )
    connection.execute(
        "INSERT INTO qa_lanes (lane_id, run_id, job_id, slice, kind, lane_no, scenarios, commit_sha, base_commit, "
        "runner, agent_url, state, attempt, result, started_at, finished_at) "
        "VALUES (?, ?, 'j', ?, ?, ?, ?, 'c', 'b', ?, ?, ?, ?, ?, ?, ?)",
        (lane_id or f"{run_id}-{slice_}-{attempt}", run_id, slice_, kind, lane_no, json.dumps(asked), runner, agent_url,
         state, attempt, result, started_at, finished_at),
    )


def _legacy_run(connection, run_id: str, ticket_id: str) -> None:
    connection.execute(
        "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, result, "
        "comment_id, started_at, finished_at) "
        "VALUES (?, ?, ?, 'h2', 1, 'full', 'claude-cloud', 'primary', 'j-1', 'reported', 'PASS', '77', ?, ?)",
        (run_id, QA_REPO, ticket_id, NOW - 900, NOW - 300),
    )


STEPS = [
    {"at": NOW - 50, "kind": "tool", "status": "ok", "label": "edit 2 files"},
    {"at": NOW - 40, "kind": "command", "status": "error", "label": "command"},
    {"at": NOW - 5, "kind": "tool", "status": "running", "label": "mcp:github.get_pr"},
]


def add_telemetry(db: Path, job_id: str, **values) -> None:
    row = {
        "job_id": job_id,
        "bot": "codex-bot",
        "harness": "codex",
        "repo": "maxharris1/cleffy",
        "started_at": NOW - 300,
        "updated_at": NOW - 10,
        "last_event_at": NOW - 5,
        "finished_at": None,
        "elapsed_seconds": 290.4,
        "events": 42,
        "turns": 3,
        "tool_calls": json.dumps({"shell": 7, "file_change": 2}),
        "files_touched": 2,
        "commands": 7,
        "test_runs": 2,
        "tests_passed": 40,
        "tests_failed": 1,
        "tokens_in": 24763,
        "tokens_cached": 24448,
        "tokens_out": 1220,
        "cost_usd": None,
        "exit_code": None,
        "exit_reason": None,
        "steps": json.dumps(STEPS),
    }
    row.update(values)
    with sqlite3.connect(db) as connection:
        telemetry.ensure_table(connection)
        connection.execute(
            f"INSERT OR REPLACE INTO job_telemetry ({', '.join(row)}) "
            f"VALUES ({', '.join('?' for _ in row)})",
            tuple(row.values()),
        )


def _running(snapshot: dict) -> dict:
    return {row["ticket_id"]: row for row in snapshot["running"]}


def _strict(text: str) -> object:
    def refuse(name: str) -> object:
        raise ValueError(f"nonstandard JSON number {name}")

    return json.loads(text, parse_constant=refuse)


PLANTED = "planted-" + "Kq7Vt2Lm9Wx4" * 2
SETTINGS_MACHINES = (
    "devices:\n"
    "  - {name: box, local: true, drain: true, slot_max: 3, harnesses: [claude, codex]}\n"
    f"  - {{name: pc, slot_max: 2, harnesses: [codex], api_key: {PLANTED}}}\n"
    "  - {name: mac, enabled: false, slot_max: 2, harnesses: [claude]}\n"
)
AUDIT = [
    {"id": "a" * 16, "actor": "maxharris1", "requested_at": "2026-11-17T10:00:00Z",
     "applied_at": "2026-11-17T10:01:00Z", "device": "pc", "field": "slot_max", "previous": 1, "new": 2,
     "result": "applied", "error": None, "backup": "machines.yml.bak-settings-20261117T100100Z",
     "restarted": ["poller", "waiter-codex"], "pending": [], "token": PLANTED},
    {"id": "b" * 16, "actor": "maxharris1", "requested_at": "2026-11-17T11:00:00Z",
     "applied_at": "2026-11-17T11:01:00Z", "device": "mac", "field": "enabled", "previous": False, "new": True,
     "result": "refused", "error": "expect does not match", "backup": None, "restarted": [], "pending": [],
     "cookie": PLANTED},
    {"id": "c" * 16, "actor": "maxharris1", "requested_at": "2026-11-17T12:00:00Z",
     "applied_at": "2026-11-17T12:01:00Z", "device": "box", "field": "drain", "previous": False, "new": True,
     "result": "failed", "error": f"restart failed {GH_OAUTH}", "backup": None, "restarted": [], "pending": []},
]


def settings_snapshot(tmp_path: Path, audit: list | None = AUDIT, live: str | None = None,
              seen: dict[str, int] | None = None, pc_slots: int = 2, machines_yml: str = SETTINGS_MACHINES) -> dict:
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS device_slots (job_id TEXT PRIMARY KEY, device TEXT)")
        connection.executemany("INSERT INTO device_slots VALUES (?, 'box')", [("j1",), ("j2",), ("j3",)])
    machines = tmp_path / "machines.yml"
    machines.write_text(machines_yml, encoding="utf-8")
    if live is not None:
        _settings_row(db, tmp_path / "live" / "machines.yml", adopt=live == "adopted", seen=seen or {},
                      pc_slots=pc_slots)
    if audit is not None:
        lines = [json.dumps(entry) for entry in audit]
        (tmp_path / "settings-audit.jsonl").write_text("\n".join([*lines, "not json"]) + "\n", encoding="utf-8")
    return collect_snapshot(db, tmp_path / "poller.log", now=NOW, machines_path=machines)


def _facts(card: str) -> dict[str, str]:
    return dict(re.findall(r"<dt>([^<]*)</dt><dd[^>]*>([^<]*)</dd>", card))


def _settings_row(db: Path, machines: Path, *, adopt: bool, seen: dict[str, int], pc_slots: int) -> None:
    machines.parent.mkdir()
    machines.write_text(
        "devices:\n"
        "  - {name: box, local: true, slot_max: 3, harnesses: {claude: claude-bot}}\n"
        f"  - {{name: pc, tailscale_name: pc.example.ts.net, slot_max: {pc_slots}, harnesses: {{codex: codex-bot}},"
        " workdir_root: '/srv/work/{bot}', ssh_alias: 'pc-{bot}', factory_root: /srv/factory}\n",
        encoding="utf-8")
    with sqlite3.connect(db, isolation_level=None) as connection:
        connection.execute("BEGIN IMMEDIATE")
        assert live_settings.recorded(connection, machines).written == 1
        if adopt:
            live_settings.adopted(connection, machines)
        for harness, version in seen.items():
            live_settings.record_seen(connection, harness, version)
        connection.execute("COMMIT")


PENDING = {**AUDIT[0], "id": "d" * 16, "result": "pending", "pending": ["waiter-codex-bot"]}


def settings_run(tmp_path: Path, snapshot: dict, harness: str, actions: list | None = None,
                 ids: list[str] | None = None) -> dict:
    html = render_page(snapshot, "machine.html")
    assert '<script src="/app.js" defer></script>' in html
    return run_harness(tmp_path, harness, render_static_assets(snapshot)["app.js"], snapshot, "machine",
                       ids or ["mc-fix", "mc-devices"], actions or [])


SIGNED_IN = {"signed_in": True, "login": "maxharris1", "csrf": "csrf-value"}


def _grab_harness() -> str:
    return _place_harness().replace(
        "    } else if (kind === 'put') {",
        "    } else if (kind === 'grab') {\n"
        "      steps.push({grab: ids[arg].children.map(c => c.html()).join('')});\n"
        "    } else if (kind === 'put') {",
    )


FETCH = "global.fetch = (url, opts) => {\n"
STATUS_FETCH = "  if (url !== 'status.json' || opts.cache !== 'no-store') throw new Error('bad fetch ' + url);"
ACT_KEY = "    } else if (kind === 'key') {\n"
READ_ACTION = (
    "    } else if (kind === 'read') {\n"
    "      const node = pick(arg);\n"
    "      if (!node) throw new Error('nothing to read: ' + JSON.stringify(arg));\n"
    "      steps.push({read: {value: node.value, checked: node.checked, disabled: node.disabled,\n"
    "        text: node.textContent, cls: node.className, connected: node.isConnected}});\n"
    "    } else if (kind === 'exists') {\n"
    "      steps.push({exists: !!pick(arg)});\n"
    "    } else if (kind === 'settle') {\n"
    "      await new Promise(resolve => realSetTimeout(resolve, 20));\n"
    "    } else if (kind === 'fetched') {\n"
    "      steps.push({fetched: fetched.slice()});\n"
    "    } else if (kind === 'page') {\n"
    "      steps.push({page: body.children.map(c => c.attrs.id ? '#' + c.attrs.id : c.html())});\n"
)
SAVE = {"attr": {"data-op": "save"}}
DISCARD = {"attr": {"data-op": "discard"}}
RESET = {"attr": {"data-op": "reset"}}
CONFIRM_RESET = {"attr": {"data-op": "confirm-reset"}}
CANCEL_RESET = {"attr": {"data-op": "cancel-reset"}}


def _editor_harness(session: dict | None, replies: list[dict] | None = None) -> str:
    harness = _grab_harness()
    for needle in (FETCH, STATUS_FETCH, ACT_KEY, SCOPED_PICK[0]):
        assert needle in harness
    stub = "" if session is None else (
        "  if (url === '/api/session') return Promise.resolve({ok: true, status: 200, json: () =>\n"
        f"    Promise.resolve({json.dumps(session)})}});\n"
    )
    stub += (
        "  if (url === '/api/settings') {\n"
        "    const post = {url, method: opts.method, csrf: opts.headers && opts.headers['X-Factory-CSRF'],\n"
        "      body: opts.body === undefined ? null : JSON.parse(opts.body)};\n"
        "    steps.push({post});\n"
        "    const reply = replies.length ? replies.shift() : {status: 500, body: {error: 'unexpected'}};\n"
        "    if (reply.network) return Promise.reject(new Error('offline'));\n"
        "    return Promise.resolve({ok: reply.status >= 200 && reply.status < 300, status: reply.status,\n"
        "      json: () => Promise.resolve(reply.body)});\n"
        "  }\n"
    )
    init = f"const fetched = [];\nconst replies = {json.dumps(list(replies or []))};\n"
    return (harness.replace(FETCH, init + FETCH + "  fetched.push(url);\n")
            .replace(STATUS_FETCH, stub + STATUS_FETCH)
            .replace(ACT_KEY, SET_ACTION + READ_ACTION + ACT_KEY).replace(*SCOPED_PICK))


def _posts(out) -> list[dict]:
    return [step["post"] for step in out["steps"] if "post" in step]


def _exists(out) -> list[bool]:
    return [step["exists"] for step in out["steps"] if "exists" in step]


def _result_row(request_id, *, op="save", result="applied", new="v2", previous="v1", error=None, target="routing"):
    return {
        "id": request_id, "actor": "maxharris1", "requested_at": "2027-01-15T07:59:00Z",
        "applied_at": "2027-01-15T08:00:00Z", "device": None, "field": op,
        "previous": previous, "new": new, "result": result, "error": error,
        "backup": None, "restarted": [], "pending": [], "version": None,
        "target": target, "account": None,
    }


def _with_results(snapshot, *rows, at=None):
    copied = json.loads(json.dumps(snapshot))
    copied["generated_at_epoch"] = snapshot["generated_at_epoch"] + 5 if at is None else at
    copied["settings"] = {"results": list(rows)}
    return copied


def _set(spec, **props):
    return ["set", {"pick": spec, "props": props}]


def _reads(out) -> list[dict]:
    return [step["read"] for step in out["steps"] if "read" in step]


SHIPPED_YML = ROOT / "config" / "routing.yml"
OVERRIDE = {
    "claude": {"difficulty": "hard", "build": 50, "review": 50},
    "codex": {"difficulty": "any", "build": 25, "review": 50},
    "gemini": {"difficulty": "easy", "build": 25, "review": 0},
}


def _yml(tmp_path: Path, *, drop: tuple[tuple[str, str], ...] = (), name: str = "routing.yml") -> Path:
    table = yaml.safe_load(SHIPPED_YML.read_text(encoding="utf-8"))
    for harness, role in drop:
        for slot, pool in table["roles"].items():
            if slot.split(":")[0] == role:
                table["roles"][slot] = [c for c in pool if c["harness"] != harness]
    path = tmp_path / name
    path.write_text(yaml.safe_dump(table), encoding="utf-8")
    return path


def _config(path: Path):
    config, _ = load_routing_yml(path)
    assert config is not None
    return config


def _save(db, yml, request_id, value, *, expect, actor="max", now=NOW - 300):
    from lib.routing_settings import change

    return change(
        db,
        _config(yml),
        request_id=request_id,
        actor=actor,
        approver=actor,
        action="save",
        expect=expect,
        value=value,
        now=now,
    )


def _reset(db, yml, request_id, *, expect, actor="max", now=NOW - 100):
    from lib.routing_settings import change

    return change(
        db, _config(yml), request_id=request_id, actor=actor, approver=actor, action="reset", expect=expect, now=now
    )


POLLED_AT = NOW + 3


def routing_snapshot(db, log, yml=None, *, at=POLLED_AT) -> dict:
    kwargs = {} if yml is None else {"routing_path": yml}
    return collect_snapshot(db, log, now=at, **kwargs)


def _defaults(tmp_path):
    return routing_snapshot(*seeded(tmp_path))


def _saved(tmp_path):
    db, log = seeded(tmp_path)
    yml = _yml(tmp_path)
    _save(db, yml, "req-1", OVERRIDE, expect=None)
    return routing_snapshot(db, log, yml)
