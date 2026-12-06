  var DRAWER = {root: null, panel: null, head: null, badge: null, body: null, close: null, job: null, inert: [],
                session: null};
  var SD_NO_STREAM = 'No live transcript recorded for this run';
  var SD_STATES = {
    waiting: {gate: true, notice: 'Loading this run.'},
    readonly: {gate: true, notice: 'Read-only view. The live transcript needs a signed-in session.'},
    signin: {gate: true, notice: 'Read-only view. Sign in with GitHub to watch the live transcript.', signin: true},
    empty: {gate: true, notice: SD_NO_STREAM},
    live: {badge: 'LIVE', list: true},
    ended: {badge: 'REPLAY'},
    gone: {notice: SD_NO_STREAM}
  };

  function fullJobId(parts) {
    return Array.isArray(parts) && parts.length === 2 &&
      parts.every(function (p) { return typeof p === 'string' && /^[a-f0-9]{16}$/.test(p); }) ? parts.join('') : null;
  }

  function drawerTrigger(row, cls, text) {
    var job = fullJobId(row.job_parts);
    if (!job) return null;
    var b = el('button', cls, text);
    b.setAttribute('type', 'button');
    b.setAttribute('data-drawer-job', job);
    b.setAttribute('aria-haspopup', 'dialog');
    b.setAttribute('aria-label', 'Open the live session of job ' + job.slice(0, 8));
    return b;
  }

  function drawerRow(d, job) {
    return ((d && d.running) || []).filter(function (r) { return fullJobId(r.job_parts) === job; })[0] || null;
  }

  function drawerStops() {
    return Array.prototype.filter.call(DRAWER.panel.querySelectorAll('button, a[href]'), function (n) {
      return !n.disabled && !n.hidden;
    });
  }

  function drawerKey(e) {
    if (!DRAWER.job) return;
    if (e.key === 'Escape') { drawerClose(); return; }
    if (e.key !== 'Tab') return;
    var stops = drawerStops(), at = stops.indexOf(document.activeElement);
    var next = e.shiftKey ? (at <= 0 ? stops.length - 1 : at - 1) : (at < 0 || at === stops.length - 1 ? 0 : at + 1);
    e.preventDefault();
    stops[next].focus();
  }

  function drawerShield(e) {
    if (!DRAWER.job) return;
    drawerKey(e);
    e.stopPropagation();
  }

  function drawerMount() {
    var root = add(document.body, el('div', 'sd'));
    root.setAttribute('id', 'session-drawer');
    root.hidden = true;
    root.addEventListener('keydown', drawerShield);
    add(root, el('div', 'sd-backdrop')).addEventListener('click', drawerClose);
    var panel = add(root, el('aside', 'sd-panel'));
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-modal', 'true');
    panel.setAttribute('aria-labelledby', 'sd-title');
    DRAWER.head = add(panel, el('header', 'sd-head'));
    DRAWER.close = add(panel, el('button', 'sd-close', 'Close'));
    DRAWER.close.setAttribute('type', 'button');
    DRAWER.close.addEventListener('click', drawerClose);
    DRAWER.body = add(panel, el('div', 'sd-body'));
    DRAWER.badge = el('span', 'sd-badge');
    DRAWER.root = root;
    DRAWER.panel = panel;
  }

  function drawerHead(row) {
    var title = el('h2', null, 'job ' + DRAWER.job.slice(0, 8));
    title.setAttribute('id', 'sd-title');
    title.title = DRAWER.job;
    var kids = [title, DRAWER.badge];
    if (row) {
      kids.push(bot(row.recipient));
      var model = modelEffort(row.exposure), attention = (row.telemetry || {}).attention || {};
      if (model) kids.push(el('span', 'model', model));
      LANES.attention.forEach(function (entry) { if (attention[entry[0]] === true) kids.push(chip(entry[1], entry[2])); });
    }
    DRAWER.head.replaceChildren.apply(DRAWER.head, kids);
  }

  function drawerState(s, state) {
    var spec = SD_STATES[state];
    var view = spec.signin ? [state, GH.flow && GH.flow.code, GH.note].join('|') : state;
    if (view === s.view) return;
    s.view = view;
    s.state = state;
    DRAWER.badge.textContent = spec.badge || '';
    DRAWER.badge.hidden = !spec.badge;
    DRAWER.badge.className = 'sd-badge' + (spec.badge ? ' sd-badge-' + state : '');
    if (spec.notice) {
      DRAWER.body.replaceChildren(el('p', 'sd-notice', spec.notice));
      if (spec.signin) ghAuth(add(DRAWER.body, el('div', 'sd-auth')));
    } else if (spec.list) {
      s.list = el('ol', 'sd-frames');
      DRAWER.body.replaceChildren(s.list);
    }
  }

  function drawerDispose() {
    var s = DRAWER.session;
    if (!s || !s.source) return;
    s.source.close();
    s.source = null;
  }

  function drawerFrame(s, e) {
    var record;
    try { record = JSON.parse(e.data); } catch (err) { return; }
    if (!record || typeof record.seq !== 'number' || (s.lastSeq !== null && record.seq <= s.lastSeq)) return;
    s.lastSeq = record.seq;
    var item = add(s.list, el('li', 'sd-frame', String(record.kind)));
    item.setAttribute('data-seq', String(record.seq));
  }

  function drawerConnect(s) {
    var source = new EventSource('/api/jobs/' + encodeURIComponent(s.job) + '/stream');
    s.source = source;
    s.lastSeq = null;
    drawerState(s, 'live');
    var mine = function () { return DRAWER.session === s && s.source === source; };
    source.onmessage = function (e) { if (mine()) drawerFrame(s, e); };
    source.addEventListener('end', function () {
      if (!mine()) return;
      drawerDispose();
      drawerState(s, 'ended');
    });
    source.onerror = function () {
      if (!mine() || source.readyState !== EventSource.CLOSED) return;
      drawerDispose();
      drawerState(s, s.lastSeq === null ? 'gone' : 'ended');
    };
  }

  function drawerGate(d) {
    if (!GH.on || !GH.login) return GH.on ? 'signin' : 'readonly';
    if (!d) return 'waiting';
    var row = drawerRow(d, DRAWER.job);
    return row && row.telemetry && row.telemetry.has_stream === true ? null : 'empty';
  }

  function drawerEvaluate(d) {
    var s = DRAWER.session, gate = drawerGate(d);
    if (gate === 'readonly' || gate === 'signin') drawerDispose();
    else if (!SD_STATES[s.state].gate) return;
    if (gate) drawerState(s, gate);
    else drawerConnect(s);
  }

  function drawerOpen(job) {
    if (!DRAWER.root) drawerMount();
    var switching = !!DRAWER.job;
    drawerDispose();
    DRAWER.job = job;
    DRAWER.session = {job: job, source: null, state: 'waiting', view: null, lastSeq: null, list: null};
    DRAWER.root.setAttribute('data-job', job);
    drawerHead(drawerRow(latest, job));
    drawerEvaluate(latest);
    if (!switching) {
      DRAWER.inert = Array.prototype.filter.call(document.body.children, function (n) {
        return n !== DRAWER.root && !n.inert;
      });
      DRAWER.inert.forEach(function (n) { n.inert = true; });
      DRAWER.root.hidden = false;
    }
    DRAWER.close.focus();
  }

  function drawerClose() {
    var job = DRAWER.job;
    if (!job) return;
    drawerDispose();
    DRAWER.session = null;
    DRAWER.job = null;
    DRAWER.root.hidden = true;
    DRAWER.inert.forEach(function (n) { n.inert = false; });
    DRAWER.inert = [];
    var trigger = document.querySelector('[data-drawer-job="' + job + '"]');
    if (trigger) trigger.focus();
  }

  function drawerSync(d) {
    if (!DRAWER.job) return;
    var row = drawerRow(d, DRAWER.job);
    var ended = Array.prototype.some.call(DRAWER.head.children, function (n) { return n.classList.contains('sd-ended'); });
    if (row) drawerHead(row);
    else if (!ended) add(DRAWER.head, chip('ended', 'muted sd-ended'));
    drawerEvaluate(d);
  }

  document.addEventListener('click', function (e) {
    var trigger = e.target.closest('button[data-drawer-job]');
    if (trigger) drawerOpen(trigger.getAttribute('data-drawer-job'));
  });
  window.addEventListener('keydown', function (e) {
    if (DRAWER.root && !DRAWER.root.contains(e.target)) drawerShield(e);
  }, true);
