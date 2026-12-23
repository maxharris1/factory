
(function () {
  'use strict';
  // The vendored fonts travel inside the page as base64. A FontFace built
  // from bytes makes no request, so nothing is fetched and the static
  // server's CSP needs no font-src. Without FontFace the system fonts stay.
  var FONTS = __FONTS__;
  if (typeof FontFace !== 'function' || !document.fonts || typeof atob !== 'function') return;
  FONTS.forEach(function (font) {
    try {
      var raw = atob(font.data);
      var bytes = new Uint8Array(raw.length);
      for (var i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
      var face = new FontFace(font.family, bytes, {weight: font.weight, style: 'normal', display: 'swap'});
      document.fonts.add(face);
      var loading = face.load();
      if (loading && loading.catch) loading.catch(function () {});
    } catch (err) { /* keep the fallback font */ }
  });
})();
(function () {
  'use strict';
  var POLL_MS = __POLL_MS__;
  var PX = __PIXELSTRIP__;
  // The shell's link table and the components that carry a code version.
  var SHELL = __SHELL__;
  var BOARD = __BOARD__;
  var QA_TONES = __QA_TONES__;
  var SCENARIO_TONES = __SCENARIO_TONES__;
  var STATUS_URL = 'status.json';
  var FETCH_TIMEOUT_MS = 5000;
  var LINK_LOST_MS = 6000;
  var STALE_SECONDS = 180;
  var LIST_MAX = 12;
  var BOTS = {claude: 1, codex: 1, cursor: 1, grok: 1};
  var body = document.body;
  var PAGE = body.getAttribute('data-page') || 'floor';
  var refreshSeconds = Number(body.getAttribute('data-refresh')) || 20;
  var generated = Number(body.getAttribute('data-generated')) || 0;
  function byId(id) { return document.getElementById(id); }
  function known(v) { return v !== null && v !== undefined; }
  var lastOk = 0;
  var accepted = 0;
  var shownAt = Date.now();
  var everOk = false;
  var resuming = false;
  var failures = 0;
  var inflight = false;
  var timer = null;
  var reloadArmed = false;
  var firstRender = true;
  var latest = null;
  var healthKey = '';
  var tickers = [];
  var prevKeys = {};
  var nextKeys = {};
  var openDetails = {};
  var caretState = 'boot';

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }
  function add(parent, child) { parent.appendChild(child); return child; }
  function link(cls, href) { var a = el('a', cls); a.setAttribute('href', href); return a; }
  function pad(n) { return (n < 10 ? '0' : '') + n; }
  function dur(s) {
    if (s === null || s === undefined || !isFinite(s)) return '—';
    s = Math.max(0, Math.floor(s));
    if (s < 60) return s + 's';
    if (s < 3600) return Math.floor(s / 60) + 'm ' + pad(s % 60) + 's';
    if (s < 86400) return Math.floor(s / 3600) + 'h ' + pad(Math.floor(s % 3600 / 60)) + 'm';
    return Math.floor(s / 86400) + 'd ' + Math.floor(s % 86400 / 3600) + 'h';
  }
  function num(n) {
    if (n === null || n === undefined) return '—';
    return typeof n === 'number' ? n.toLocaleString('en-US') : String(n);
  }
  function halfUp(x) { return Math.floor(x + 0.5); }
  function tenths(t) { return Math.floor(t / 10) + '.' + (t % 10); }
  function usd(v) {
    if (v === null || v === undefined || !isFinite(v)) return '—';
    var c = Math.floor(v * 100 + 0.5);
    return '$' + Math.floor(c / 100).toLocaleString('en-US') + '.' + pad(c % 100);
  }
  var TOKEN_UNITS = [[1e9, 'B'], [1e6, 'M'], [1e3, 'K']];
  function compactCount(n) {
    if (n < 10000) return num(n);
    var divisor = Math.pow(10, String(n).length - 4);
    var q = Math.floor((n + divisor / 2) / divisor);
    if (q === 10000) { q = 1000; divisor *= 10; }
    var value = q * divisor;
    var unit = TOKEN_UNITS.filter(function (u) { return u[0] <= value; })[0];
    var places = Math.max(0, 4 - String(Math.floor(value / unit[0])).length);
    var digits = String(value * Math.pow(10, places) / unit[0]);
    var cut = digits.length - places;
    return (digits.slice(0, cut) + '.' + digits.slice(cut)).replace(/0+$/, '').replace(/\.$/, '') + unit[1];
  }
  function stCount(value) {
    var text = String(value || '').trim();
    var n = Number(text);
    return /^[0-9]+$/.test(text) && n >= 1 && n <= 64 ? n : null;
  }
  function since() { return Math.max(0, Date.now() / 1000 - generated); }
  function short(repo) {
    var text = String(repo === null || repo === undefined ? '' : repo);
    var cut = text.lastIndexOf('/');
    return cut >= 0 ? text.slice(cut + 1) : text;
  }
  // #115: the source issue first, the PR second.
  function prOf(row, first) { return row.pr && String(row.pr) !== String(first) ? ' (PR #' + row.pr + ')' : ''; }
  function ticketIn(repo, row) {
    var first = row.source ? String(row.source).replace(/^#/, '') : row.ticket_id;
    return repo + '#' + first + prOf(row, first);
  }
  function ticketOf(row) { return ticketIn(short(row.repo), row); }
  function ghRefs(r) {
    var repo = String(r.repo === null || r.repo === undefined ? '' : r.repo);
    if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo)) return null;
    var issue = /^#[0-9]+$/.test(String(r.source)) ? String(r.source).slice(1) : null;
    var pr = r.pr !== null && r.pr !== undefined && /^[0-9]+$/.test(String(r.pr)) ? String(r.pr) : null;
    return issue || pr ? {repo: repo, issue: issue, pr: pr} : null;
  }
  function qaCommentHref(r, run) {
    var refs = ghRefs({repo: r.repo, source: r.source, pr: run.pr || r.pr});
    if (!refs || !/^[0-9]+$/.test(String(run.comment))) return null;
    return 'https://github.com/' + refs.repo + '/issues/' + (refs.pr || refs.issue) + '#issuecomment-' + run.comment;
  }
  function qaHref(halves) {
    var ok = Array.isArray(halves) && halves.length === 2 && halves.every(function (h) {
      return typeof h === 'string' && /^[0-9a-f]{16}$/.test(h);
    });
    return ok ? '/qa/runs/' + halves.join('') : null;
  }
  function qaTone(r) { return QA_TONES[r.result || r.state] || 'muted'; }
  function qaRunLine(row, r, origin) {
    var facts = [r.state, r.scope];
    if (r.lanes) facts.push(r.lanes + (r.lanes === 1 ? ' lane' : ' lanes'));
    if (r.passed !== null && r.passed !== undefined) facts.push(r.passed + '/' + r.total + ' scenarios');
    var line = el('div', 'tk-run');
    add(line, chip(r.result ? 'QA ' + r.result : 'QA', qaTone(r)));
    add(line, el('span', 'tk-dev', r.runner));
    if (r.arm === 'shootout') add(line, el('span', 'tk-tag', 'shootout'));
    add(line, el('span', 'tk-out', facts.join(' · ')));
    var href = qaHref(r.run);
    if (r.evidence === 'present' && href) add(line, link(null, href)).textContent = 'evidence';
    else add(line, el('span', null, r.evidence_label || ''));
    var commentHref = qaCommentHref(row, r);
    if (commentHref) {
      var a = add(line, link(null, commentHref));
      a.setAttribute('rel', 'noopener noreferrer');
      a.setAttribute('target', '_blank');
      a.textContent = 'QA comment';
    }
    var time = add(line, el('span', 'tk-t'));
    if (r.state === 'reported') time.textContent = dur(r.elapsed_seconds);
    else ticking(time, r.elapsed_seconds, '', '', null, origin);
    return line;
  }
  function ghLinks(r) {
    var refs = ghRefs(r);
    if (!refs) return null;
    var box = el('span', 'gh');
    [['issues', refs.issue, 'issue ↗'], ['pull', refs.pr, 'PR ↗']].forEach(function (g) {
      if (!g[1]) return;
      var a = add(box, link(null, 'https://github.com/' + refs.repo + '/' + g[0] + '/' + g[1]));
      a.setAttribute('rel', 'noopener noreferrer');
      a.setAttribute('target', '_blank');
      a.textContent = g[2];
    });
    return box;
  }
  function addGh(parent, r) { var gh = ghLinks(r); if (gh) add(parent, gh); }
  function jobLabel(r) { return r.tracker === 'linear' ? String(r.ticket_id) + prOf(r, r.ticket_id) : ticketOf(r); }
  function tileLabel(r) {
    if (r.tracker === 'linear') return String(r.ticket_id);
    return short(r.repo) + '#' + (r.source ? String(r.source).replace(/^#/, '') : r.ticket_id);
  }
  function anchor(job) { return 'job-' + String(job).replace(/[^A-Za-z0-9_-]/g, '-'); }
  function threadKey(r) { return String(r.repo).toLowerCase() + '#' + r.ticket_id; }
  function ticketAddress(r) { return String(r.repo) + '#' + r.ticket_id; }
  function ticketPageHref(r, openCi) { return 'ticket.html#t=' + encodeURIComponent(ticketAddress(r)) + (openCi ? '&ci=1' : ''); }
  function runPageHref(r) {
    var job = fullJobId(r.job_parts);
    return ticketPageHref(r) + (job ? '&job=' + job : '');
  }
  function qaLanePageHref(lane) {
    var run = fullJobId(lane.run);
    if (!run || !lane.repo || !lane.ticket_id) return null;
    return ticketPageHref(lane) + '&qa=' + run + '&lane=' + lane.lane_no;
  }
  function hashAddress() {
    var hash = String(location.hash || '');
    if (hash.indexOf('#t=') !== 0) return null;
    try { return decodeURIComponent(hash.slice(3).split('&')[0]) || null; } catch (err) { return null; }
  }
  function hashParam(name) {
    var parts = String(location.hash || '').slice(1).split('&');
    for (var i = 1; i < parts.length; i++) {
      var eq = parts[i].indexOf('=');
      if (eq > 0 && parts[i].slice(0, eq) === name) return parts[i].slice(eq + 1);
    }
    return null;
  }
  function modelEffort(x) { return !x ? '' : [x.model, x.effort].filter(function (v) { return v !== 'unknown'; }).join(' · '); }
  function bot(name) { return el('span', 'bot ' + (BOTS[name] ? name : 'other'), name); }
  function chip(text, cls) { return el('span', 'chip ' + (cls || 'muted'), text); }
  function checksNamed(ci) { return ci.cause || ci.checks.join(', ') || 'checks pending'; }
  function checksHref(t) {
    var refs = ghRefs(t);
    return refs && refs.pr ? 'https://github.com/' + refs.repo + '/pull/' + refs.pr + '/checks' : null;
  }
  // #92: only a link into the Machine page, never a value used as a URL.
  function healthLink(href) { return /^machine\.html#[A-Za-z0-9_-]+$/.test(String(href)) ? String(href) : 'machine.html'; }
  // #75: lib/job_state.py's state of a running job, as a chip.
  var JOB_STATE = {claimed: ['claimed, not started', 'warn'], stale: ['stale heartbeat', 'warn'],
                   dead: ['runner dead', 'bad'], 'runner-gone': ['runner gone, worker alive', 'warn']};
  function stateChip(r) {
    var s = JOB_STATE[r.stale_cause || r.job_state];
    return s ? chip(s[0], s[1]) : null;
  }
  function ticking(node, base, prefix, suffix, attr, origin) {
    prefix = prefix || '';
    suffix = suffix || '';
    var put = attr ? function (text) { node.setAttribute(attr, text); } : function (text) { node.textContent = text; };
    if (base === null || base === undefined) { put(prefix + '—'); return node; }
    var hasOrigin = typeof origin === 'number' && isFinite(origin);
    var item = {run: function (d) { put(prefix + dur(base + (hasOrigin ? Math.max(0, generated + d - origin) : d)) + suffix); }};
    tickers.push(item);
    item.run(since());
    return node;
  }
  function mark(panel, key, node) {
    var keys = nextKeys[panel] || (nextKeys[panel] = {});
    keys[key] = true;
    if (!firstRender && !(prevKeys[panel] || {})[key]) node.classList.add('fresh');
    return node;
  }
  function panel(id, title, count, headingId) {
    var root = byId(id);
    if (!root) return null;
    root.replaceChildren();
    var head = add(root, el('h2'));
    if (headingId) head.setAttribute('id', headingId);
    add(head, el('span', null, title));
    if (count !== undefined && count !== null) add(head, el('span', 'count', count));
    return root;
  }
  function details(root, id, summary, cls) {
    var box = add(root, el('details', cls));
    box.open = !!openDetails[id];
    if (box.addEventListener) box.addEventListener('toggle', function () { openDetails[id] = box.open; });
    add(box, el('summary', null, summary));
    return box;
  }
  function list(root, rows, emptyText, draw) {
    if (!rows || !rows.length) { add(root, el('p', 'empty', emptyText)); return; }
    var ul = add(root, el('ul', 'feed'));
    rows.slice(0, LIST_MAX).forEach(function (row) { add(ul, draw(row)); });
    if (rows.length > LIST_MAX) add(root, el('p', 'more', '+' + (rows.length - LIST_MAX) + ' more'));
  }

  var SD_QA_TONE = {launching: 'accent', running: 'accent', reported: 'muted', dropped: 'bad', gap: 'warn',
                    cancelled: 'muted', 'timed-out': 'bad'};
  function fullJobId(parts) {
    return Array.isArray(parts) && parts.length === 2 &&
      parts.every(function (p) { return typeof p === 'string' && /^[a-f0-9]{16}$/.test(p); }) ? parts.join('') : null;
  }

  function qaLaneTone(lane) {
    return lane && sdOwn(SD_QA_TONE, lane.state) ? SD_QA_TONE[lane.state] : 'muted';
  }
