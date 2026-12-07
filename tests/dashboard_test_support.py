import json
import shutil
import subprocess
from pathlib import Path

import pytest

import lib.dashboard as dashboard
from lib.dashboard import render_pages, tickets_json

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
  process.stdout.write(JSON.stringify({fetches, steps, tickets: ticketFetches, evals: evalsFetches, replaced,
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
    name = {"main": "index.html"}.get(page, f"{page}.html")
    html = render_pages(snapshot)[name]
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
