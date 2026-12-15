
  var WAITING = {'awaiting-ok': 1, 'waiting-max': 1};
  var WAIT_TINT = '#ff9e64';
  var BOARD_EMPTY = {Ask: 'nothing waiting on questions', Stop: 'nothing stopped'};

  function ticketKey(r) { return r.repo + '#' + r.ticket_id; }
  function joinKey(r) { return ticketKey(r).toLowerCase(); }
  function cmp(a, b) { return a < b ? -1 : a > b ? 1 : 0; }

  function phaseTable(chart) {
    var phases = {}, order = [];
    if (chart) {
      var legend = {}, groups = {}, next = {};
      chart.legend.forEach(function (k) { legend[k.group] = k.name; });
      chart.states.forEach(function (st) { groups[st.name] = st.group; next[st.name] = []; });
      chart.edges.forEach(function (e) { if (BOARD.not_factory_steps.indexOf(e.label) < 0) next[e.from].push(e.to); });
      var earners = Array.from(new Set(BOARD.earned_in.map(function (rule) { return rule.need; })));
      var queue = [], seen = new Set();
      function enqueue(name, passed) {
        var earned = earners.filter(function (n) { return n === name || passed.includes(n); });
        var key = JSON.stringify([name, earned]);
        if (seen.has(key)) return;
        seen.add(key);
        queue.push({name: name, passed: earned});
        if (!order.includes(name)) order.push(name);
      }
      enqueue(chart.start, []);
      for (var i = 0; i < queue.length; i++) {
        var node = queue[i];
        next[node.name].forEach(function (n) {
          var rule = BOARD.earned_in.find(function (r) { return r.from === node.name && r.to === n; });
          if (!rule || node.passed.includes(rule.need)) enqueue(n, node.passed);
        });
      }
      Object.keys(groups).forEach(function (n) { if (order.indexOf(n) < 0) order.push(n); });
      order.forEach(function (n) {
        var phase = BOARD.overrides[n] || legend[groups[n]];
        phases[n] = BOARD.phases.indexOf(phase) >= 0 ? phase : 'Stop';
      });
    }
    function states(phase) { return order.filter(function (n) { return phases[n] === phase; }); }
    return {
      states: phases,
      columns: order.length ? BOARD.columns.map(function (phase) {
        return {phase: phase, name: BOARD.names[phase] || phase, states: states(phase), glyph: BOARD.glyphs[phase]};
      }) : []
    };
  }

  function boardOf(d, project) {
    var table = phaseTable(d.statechart);
    var rows = d.tickets || [];
    var counts = new Map();
    rows.forEach(function (r) { counts.set(r.repo, (counts.get(r.repo) || 0) + 1); });
    var projects = [];
    counts.forEach(function (n, repo) { projects.push({repo: repo, short: short(repo), count: n}); });
    projects.sort(function (a, b) { return b.count - a.count || cmp(a.short, b.short) || cmp(a.repo, b.repo); });
    var live = new Map(), queued = new Map(), verdicts = new Map(), reasons = new Map();
    (d.running || []).forEach(function (r) {
      var best = live.get(joinKey(r));
      if (!best || (r.elapsed_seconds || 0) < (best.elapsed_seconds || 0)) live.set(joinKey(r), r);
    });
    function first(map, list, value) {
      (list || []).forEach(function (r) { if (!map.has(joinKey(r))) map.set(joinKey(r), value(r)); });
    }
    first(queued, d.queued, function (r) { return r; });
    first(verdicts, d.poller ? d.poller.verdicts : null, function (r) { return r; });
    first(reasons, d.stuck ? d.stuck.tickets : null, function (r) { return r.reason; });
    var qa = new Map();
    ((d.qa || {}).runs || []).forEach(function (r) {
      if (!qa.has(joinKey(r))) qa.set(joinKey(r), []);
      qa.get(joinKey(r)).push(r);
    });
    var generated = d.generated_at_epoch;
    var mine = rows.filter(function (r) { return !project || r.repo === project; });
    var cards = mine.filter(function (t) {
      return !(t.state === 'abandoned' && known(t.state_age_seconds) && t.state_age_seconds >= BOARD.stopped_window);
    }).map(function (t) {
      var key = joinKey(t);
      var charted = Object.prototype.hasOwnProperty.call(table.states, t.state);
      var lv = live.get(key) || null, q = queued.get(key) || null;
      return {ticket: t, phase: t.stuck || !charted ? 'Stop' : table.states[t.state],
              live: lv, queued: q, kind: lv ? (lv.job_state === 'stale' ? 'stale' : 'live') : q ? 'queued' : 'idle',
              verdict: verdicts.get(key) || null, reason: reasons.get(key) || null, qa: qa.get(key) || [],
              ago: known(t.shipped_at) && known(generated) ? generated - t.shipped_at : null};
    });
    function rank(c) {
      var k = BOARD.kinds[c.kind], age = c[k.source][k.age];
      var unknown = age === null || age === undefined;
      return [k.group, unknown ? 1 : 0, unknown ? 0 : -age];
    }
    function byRank(a, b) {
      var x = rank(a), y = rank(b);
      return x[0] - y[0] || x[1] - y[1] || x[2] - y[2];
    }
    var columns = table.columns.map(function (col) {
      var ranked = cards.filter(function (c) { return c.phase === col.phase; }).sort(byRank);
      return {phase: col.phase, name: col.name, glyph: col.glyph, states: col.states, cards: ranked,
              shown: ranked.slice(0, BOARD.cap), more: ranked.slice(BOARD.cap)};
    });
    function byShip(a, b) {
      var x = a.ticket.shipped_at, y = b.ticket.shipped_at;
      return !known(x) - !known(y) || (known(y) ? y : 0) - (known(x) ? x : 0) ||
        cmp(ticketKey(a.ticket), ticketKey(b.ticket));
    }
    var busy = columns.filter(function (col) {
      return col.cards.some(function (c) { return c.kind === 'live' || c.kind === 'stale'; });
    });
    var filled = columns.filter(function (col) { return col.cards.length; });
    var tiles = cards.filter(function (c) { return c.phase === 'Shipped'; }).sort(byShip);
    var handed = tiles.filter(function (c) { return c.ticket.shipped_how === 'handed-off'; }).length;
    return {
      projects: projects, total: rows.length, tracked: mine.length, available: table.columns.length > 0,
      open: columns.reduce(function (n, col) { return n + col.cards.length; }, 0),
      shipped: tiles.length,
      columns: columns,
      start: busy.concat(filled).map(function (col) { return col.phase; }).concat(BOARD.columns)[0],
      shelf: {merged: tiles.length - handed, handed: handed, tiles: tiles,
              newest: tiles.slice(0, BOARD.shelf_newest), earlier: tiles.slice(BOARD.shelf_newest)}
    };
  }

  var TK2_STRIP_HEIGHT = 6;
  var TK2_TABLE_CAP = 14;
  var TK2_VIEWS = ['board', 'table', 'tree'];
  var TK2_LOG_FILTERS = [['all', 'all'], ['needs', 'needs me'], ['shipped', 'shipped'], ['wakes', 'grok wakes']];
  var TK2_WHY_SHORT = {
    question: 'a question',
    'repeat-stop': 'repeated finding',
    unsat: 'criterion disputed',
    capped: 'round cap reached',
    'awaiting-ok': 'merge OK',
    'visual-qa-review': 'visual QA',
    'plan-size': 'plan size',
    blocked: 'blocked',
    stuck: 'stuck',
    'qa-parked': 'QA parked',
    'waiting-external': 'someone else'
  };

  function tk2IdParts(r) {
    var first = r.source ? String(r.source).replace(/^#/, '') : String(r.ticket_id);
    var pr = known(r.pr) && String(r.pr) && String(r.pr) !== first ? 'PR #' + r.pr : '';
    return {id: short(r.repo) + '#' + first, pr: pr};
  }

  function tk2AddId(parent, label, pr) {
    add(parent, document.createTextNode(label));
    if (pr) {
      add(parent, document.createTextNode(' '));
      add(parent, el('span', 'mc-tk-pr', pr));
    }
  }

  function tk2LiveStatus(t, live) {
    var state = live.stale_cause || live.job_state;
    var chipDef = typeof state === 'string' && Object.prototype.hasOwnProperty.call(BOARD.chips, state)
      ? BOARD.chips[state] : null;
    if (chipDef) {
      if (live.overdue && chipDef[1] !== 'bad') {
        return {status: live.recipient + ' · ' + chipDef[0] + ' · overdue', tone: 'bad'};
      }
      return {status: live.recipient + ' · ' + chipDef[0], tone: chipDef[1]};
    }
    if (live.overdue) return {status: live.recipient + ' · overdue', tone: 'bad'};
    if (live.job_state === 'running') return {status: live.recipient + ' · ' + t.state, tone: 'live'};
    var label = state ? String(state) : t.state;
    return {status: live.recipient + ' · ' + label, tone: 'muted'};
  }

  var TK2_DETAILS_ATTRS = [
    ['data-fold', 'mc-tk-fold-'],
    ['data-more', 'mc-tk-more-'],
    ['data-earlier', null]
  ];

  function tk2DetailsId(node) {
    if (!node || String(node.tagName || '').toLowerCase() !== 'details') return null;
    for (var i = 0; i < TK2_DETAILS_ATTRS.length; i++) {
      var attr = TK2_DETAILS_ATTRS[i][0], prefix = TK2_DETAILS_ATTRS[i][1];
      if (node.hasAttribute && node.hasAttribute(attr)) {
        return prefix === null ? 'mc-tk-earlier' : prefix + node.getAttribute(attr);
      }
    }
    return null;
  }

  function tk2WalkDetails(root, fn) {
    if (!root || !root.children) return;
    for (var i = 0; i < root.children.length; i++) {
      var child = root.children[i];
      var id = tk2DetailsId(child);
      if (id) fn(child, id);
      tk2WalkDetails(child, fn);
    }
  }

  function tk2SaveOpen(root) {
    tk2WalkDetails(root, function (node, id) {
      if (node.open) openDetails[id] = true;
    });
  }

  function tk2BindDetails() {
    ['mc-tk-body', 'mc-tk-shipped-body', 'mc-tk-log-body'].forEach(function (rootId) {
      tk2WalkDetails(byId(rootId), function (node, id) {
        if (node.open) openDetails[id] = true;
        if (node.addEventListener) {
          node.addEventListener('toggle', function () { openDetails[id] = !!node.open; });
        }
      });
    });
  }

  function tk2WaitingOwner(t) {
    return t.state !== 'waiting-max' && t.waiting_on ? t.waiting_on : null;
  }

  function tk2Strip(c) {
    var t = c.ticket, key = 'mc-tk-' + ticketKey(t);
    if (c.phase === 'Stop') return PX.strip(key, {state: 'stuck', height: TK2_STRIP_HEIGHT});
    if (WAITING.hasOwnProperty(t.state) || tk2WaitingOwner(t) || (t.ci_wait && !(c.live || c.queued))) {
      return PX.strip(key, {effect: 'static', tint: WAIT_TINT, height: TK2_STRIP_HEIGHT});
    }
    if (c.kind === 'queued') {
      return PX.strip(key, {effect: 'conveyor', tint: 'bot', bot: c.queued.recipient, still: true, height: TK2_STRIP_HEIGHT});
    }
    if (c.live) return PX.jobStrip(c.live, TK2_STRIP_HEIGHT);
    return PX.strip(key, {state: 'unknown', height: TK2_STRIP_HEIGHT});
  }

  function tk2CardModel(c) {
    var t = c.ticket, live = c.live, queued = c.queued, kind = c.kind;
    var status, tone, agePrefix = '', ageSeconds;
    if (c.phase === 'Stop') {
      status = t.stuck ? 'stuck' : t.state;
      tone = 'bad';
      ageSeconds = t.state_age_seconds;
    } else if (live) {
      var active = tk2LiveStatus(t, live);
      status = active.status;
      tone = active.tone;
      agePrefix = 'T+ ';
      ageSeconds = live.elapsed_seconds;
    } else if (kind === 'queued') {
      status = 'queued · ' + queued.recipient;
      tone = 'muted';
      agePrefix = 'waiting ';
      ageSeconds = queued.age_seconds;
    } else if (WAITING.hasOwnProperty(t.state) || tk2WaitingOwner(t)) {
      var owner = tk2WaitingOwner(t);
      status = owner ? 'on ' + owner : 'on you';
      tone = 'warn';
      ageSeconds = t.state_age_seconds;
    } else if (t.ci_wait) {
      status = 'waiting on CI';
      tone = 'warn';
      ageSeconds = t.ci_wait.waiting_seconds;
    } else {
      status = t.state;
      tone = 'muted';
      ageSeconds = t.state_age_seconds;
    }
    var parts = tk2IdParts(t);
    return {
      key: ticketKey(t),
      label: parts.id,
      pr: parts.pr,
      href: ticketPageHref(t),
      status: status,
      agePrefix: agePrefix,
      ageSeconds: ageSeconds,
      tone: tone
    };
  }

  function tk2RowRound(t, job) {
    var rnd = job ? job.round : null;
    var m = /^([0-9]+)\/([0-9]+)$/.exec(rnd || '');
    if (m) return m[1] + ' / ' + m[2];
    if (t.round) return String(t.round);
    return '—';
  }

  function tk2RowModel(c, m) {
    var t = c.ticket, live = c.live, queued = c.queued, kind = c.kind;
    var wait = t.wait || {};
    var why = wait.why;
    var whyText = why ? (TK2_WHY_SHORT[why] || why) : '';
    var where;
    if (c.phase === 'Stop') {
      where = t.stuck && t.state !== 'stuck' ? 'stuck in ' + t.state : t.stuck ? 'stuck' : t.state;
    } else if (live) {
      where = t.state + ' · ' + live.recipient + (live.device ? ' on ' + live.device : '');
    } else if (kind === 'queued') {
      where = t.state + ' · queued';
    } else if (t.ci_wait) {
      where = t.state + ' · ' + checksNamed(t.ci_wait);
    } else {
      where = t.state;
    }
    var waitTone, waitText, waitAge = null;
    if (c.phase === 'Stop') {
      waitTone = 'bad';
      if (why === 'waiting-external') waitText = 'someone else';
      else if (whyText) waitText = 'you · ' + whyText;
      else if (c.reason) waitText = 'you · ' + c.reason;
      else waitText = 'you';
    } else if (live) {
      if (m.tone === 'live') {
        waitTone = 'muted';
        waitText = 'nothing: being worked';
      } else {
        waitTone = m.tone;
        waitText = m.status;
      }
    } else if (kind === 'queued') {
      waitTone = 'muted';
      waitText = 'queued · ' + queued.recipient;
    } else if (WAITING.hasOwnProperty(t.state) || why || tk2WaitingOwner(t)) {
      waitTone = 'warn';
      var waitOwner = tk2WaitingOwner(t) || 'you';
      if (why === 'waiting-external') waitText = 'someone else';
      else if (whyText) waitText = waitOwner + ' · ' + whyText;
      else waitText = waitOwner;
    } else if (t.ci_wait) {
      waitTone = 'warn';
      if (known(t.ci_wait.waiting_seconds)) {
        waitAge = t.ci_wait.waiting_seconds;
        waitText = 'a CI runner · ' + dur(waitAge);
      } else {
        waitText = 'a CI runner';
      }
    } else {
      waitTone = 'muted';
      waitText = '—';
    }
    return {
      key: m.key,
      label: m.label,
      pr: m.pr,
      href: m.href,
      title: t.title || 'no title recorded',
      where: where,
      tone: m.tone,
      waitText: waitText,
      waitTone: waitTone,
      waitAge: waitAge,
      roundText: tk2RowRound(t, live || queued),
      ageSeconds: t.state_age_seconds
    };
  }

  function tk2QaLanes(d) {
    var lanes = new Map();
    ((d.qa || {}).lanes || []).forEach(function (l) {
      if (!l || !fullJobId(l.lane) || !qaLanePageHref(l)) return;
      var k = joinKey(l);
      if (!lanes.has(k)) lanes.set(k, []);
      lanes.get(k).push(l);
    });
    return lanes;
  }

  function tk2Card(c, qaLanes) {
    var m = tk2CardModel(c);
    var item = el('div', 'mc-tk-item');
    item.setAttribute('data-card', m.key);
    var a = add(item, link('mc-tk-card mc-tk-' + m.tone, m.href));
    a.setAttribute('data-ticket', m.key);
    var strip = add(a, el('span', 'mc-tk-strip'));
    strip.setAttribute('aria-hidden', 'true');
    add(strip, tk2Strip(c));
    tk2AddId(add(a, el('span', 'mc-tk-id')), m.label, m.pr);
    add(a, el('span', 'mc-tk-status', m.status));
    if (known(m.ageSeconds)) ticking(add(a, el('span', 'mc-tk-age')), m.ageSeconds, m.agePrefix);
    var lanes = qaLanes && qaLanes.get(joinKey(c.ticket));
    if (lanes && lanes.length) {
      var row = el('div', 'mc-tk-qa');
      lanes.forEach(function (l) {
        var href = qaLanePageHref(l);
        if (href) add(row, link('qa-lane-link', href)).textContent = 'Lane ' + l.lane_no + ' · ' + l.state;
      });
      if (row.children.length) add(item, row);
    }
    return item;
  }

  function tk2Column(col, qaLanes) {
    var box = el('div', 'mc-tk-col');
    box.setAttribute('data-phase', col.phase);
    var headCls = !col.cards.length ? 'mc-tk-head mc-tk-col-muted'
      : col.phase === 'Stop' ? 'mc-tk-head mc-tk-col-stopped' : 'mc-tk-head';
    var head = add(box, el('div', headCls));
    add(head, el('span', 'mc-tk-name', col.name));
    var countCls = col.phase === 'Stop' && col.cards.length ? 'mc-tk-count mc-tk-stopped' : 'mc-tk-count';
    add(head, el('span', countCls, col.cards.length));
    add(box, el('span', 'mc-tk-col-states', (col.states || []).join(' · ')));
    if (!col.shown.length) {
      add(box, el('div', 'mc-tk-empty', BOARD_EMPTY[col.phase] || 'nothing in ' + col.phase.toLowerCase()));
    } else {
      col.shown.forEach(function (c) { add(box, tk2Card(c, qaLanes)); });
    }
    if (col.more.length) {
      var more = details(box, 'mc-tk-more-' + col.phase, '+' + col.more.length + ' more', 'mc-tk-more');
      more.setAttribute('data-more', col.phase);
      var list = add(more, el('div', 'mc-tk-more-list'));
      col.more.forEach(function (c) { add(list, tk2Card(c, qaLanes)); });
    }
    return box;
  }

  function tk2Row(c, hide) {
    var m = tk2CardModel(c);
    var r = tk2RowModel(c, m);
    var tr = el('tr', 'mc-tk-row mc-tk-' + r.tone);
    tr.setAttribute('data-row', r.key);
    if (hide) tr.hidden = true;
    var a = add(add(tr, el('td', 'mc-tk-td-id')), link('mc-tk-link', r.href));
    a.setAttribute('data-ticket', r.key);
    tk2AddId(a, r.label, r.pr);
    add(tr, el('td', 'mc-tk-td-title', r.title));
    var whereTd = add(tr, el('td', 'mc-tk-td-where'));
    add(whereTd, el('span', 'mc-tk-dot mc-tk-dot-' + r.tone)).setAttribute('aria-hidden', 'true');
    add(whereTd, el('span', null, r.where));
    var waitTd = add(tr, el('td', 'mc-tk-td-wait mc-tk-wait-' + r.waitTone));
    if (known(r.waitAge)) ticking(waitTd, r.waitAge, 'a CI runner · ');
    else waitTd.textContent = r.waitText;
    add(tr, el('td', 'mc-tk-num mc-tk-td-round', r.roundText));
    var ageTd = add(tr, el('td', 'mc-tk-num mc-tk-td-age'));
    if (known(r.ageSeconds)) ticking(ageTd, r.ageSeconds);
    else ageTd.textContent = '—';
    return tr;
  }

  var tk2TableMore = false;

  function tk2Table(columns, none) {
    var pane = el('div', 'mc-tk-table-pane');
    pane.setAttribute('data-pane', 'table');
    var table = add(pane, el('table', 'mc-tk-table'));
    var head = add(add(table, el('thead')), el('tr'));
    [['ticket', null], ['what it is', null], ['where it is', null], ['waiting on', null],
     ['round', 'mc-tk-num'], ['in this state', 'mc-tk-num']].forEach(function (h) {
      add(head, el('th', h[1], h[0])).setAttribute('scope', 'col');
    });
    var tbody = add(table, el('tbody'));
    var cards = [];
    columns.forEach(function (col) {
      col.cards.forEach(function (c) { cards.push(c); });
    });
    cards.forEach(function (c, i) { add(tbody, tk2Row(c, !tk2TableMore && i >= TK2_TABLE_CAP)); });
    if (!cards.length) {
      add(add(tbody, el('tr', 'mc-tk-empty-row')), el('td', 'mc-tk-empty', none)).setAttribute('colspan', '6');
    }
    var extra = cards.length - TK2_TABLE_CAP;
    if (extra > 0 && !tk2TableMore) {
      var btn = add(pane, el('button', 'mc-tk-btn mc-tk-tmore', num(extra) + ' more'));
      btn.setAttribute('type', 'button');
      btn.setAttribute('data-tk-tmore', '1');
    }
    return pane;
  }

  var tk2View = 'board';
  try {
    var savedView = window.localStorage.getItem('mc-tickets-view');
    if (TK2_VIEWS.includes(savedView)) tk2View = savedView;
  } catch (e) {}

  function tk2ApplyView() {
    var body = byId('mc-tk-body');
    if (body) body.setAttribute('data-view', tk2View);
    if (tk2View === 'tree' && latest) tk2RenderTree(latest);
    var views = byId('mc-tk-views');
    if (!views) return;
    Array.prototype.forEach.call(views.children, function (b) {
      b.setAttribute('aria-pressed', b.getAttribute('data-tk-view') === tk2View ? 'true' : 'false');
    });
  }

  function tk2Views() {
    var views = byId('mc-tk-views');
    if (!views) return;
    views.replaceChildren.apply(views, TK2_VIEWS.map(function (v) {
      var b = el('button', 'mc-tk-view', v);
      b.setAttribute('type', 'button');
      b.setAttribute('data-tk-view', v);
      b.setAttribute('aria-pressed', 'false');
      b.addEventListener('click', function () {
        tk2View = v;
        tk2ApplyView();
        try { window.localStorage.setItem('mc-tickets-view', tk2View); } catch (e) {}
      });
      return b;
    }));
    tk2ApplyView();
  }

  var tk2Project = '';
  var tk2Query = '';
  var tk2State = 'open';
  var tk2LogFilter = 'all';
  var tk2LogMore = {};

  function tk2Names(t) {
    var repo = String(t.repo || '').toLowerCase(), name = short(t.repo).toLowerCase();
    return [t.ticket_id, t.source ? String(t.source).replace(/^#/, '') : null, t.pr].filter(known)
      .reduce(function (names, id) {
        var n = String(id).toLowerCase();
        return names.concat([n, repo + '#' + n, name + '#' + n]);
      }, []);
  }

  function tk2Matches(t, query) {
    var q = query.trim().toLowerCase();
    if (!q) return true;
    var pr = /^pr\s*#?\s*([0-9]+)$/.exec(q);
    if (pr) return known(t.pr) && String(t.pr) === pr[1];
    if (tk2Names(t).indexOf(q.replace(/^#/, '')) >= 0) return true;
    var title = String(t.title || '').toLowerCase();
    return !!title && q.split(/\s+/).every(function (word) { return title.indexOf(word) >= 0; });
  }

  function tk2Search(columns) {
    if (!tk2Query.trim()) return columns;
    return columns.map(function (col) {
      var cards = col.cards.filter(function (c) { return tk2Matches(c.ticket, tk2Query); });
      return {phase: col.phase, name: col.name, states: col.states, cards: cards,
              shown: cards.slice(0, BOARD.cap), more: cards.slice(BOARD.cap)};
    });
  }

  function tk2ProjectButton(text, repo) {
    var b = el('button', 'mc-tk-btn', text);
    b.setAttribute('type', 'button');
    b.setAttribute('data-tk-project', repo);
    b.setAttribute('aria-pressed', repo === tk2Project ? 'true' : 'false');
    return b;
  }

  function tk2Projects(b) {
    var box = byId('mc-tk-projects');
    if (!box) return;
    var all = tk2ProjectButton('all ' + num(b.total), '');
    box.replaceChildren.apply(box, [all].concat(b.projects.map(function (p) {
      return tk2ProjectButton(p.short + ' ' + num(p.count), p.repo);
    })));
  }

  function tk2States(d, b) {
    var box = byId('mc-tk-states');
    if (!box) return;
    var backlog = (((d.feeder || {}).items) || []).filter(function (item) {
      return BL.waiting.indexOf(item.state) >= 0 && (!tk2Project || item.repo === tk2Project);
    }).length;
    var stopped = b.columns.filter(function (col) { return col.phase === 'Stop'; })
      .reduce(function (n, col) { return n + col.cards.length; }, 0);
    var a = el('a', 'mc-tk-btn', 'backlog ' + num(backlog));
    a.setAttribute('href', 'backlog.html');
    a.setAttribute('data-tk-state', 'backlog');
    var counts = {open: b.open, shipped: b.shipped, stopped: stopped};
    box.replaceChildren.apply(box, [a].concat(['open', 'shipped', 'stopped'].map(function (name) {
      var btn = el('button', 'mc-tk-btn', name + ' ' + num(counts[name]));
      btn.setAttribute('type', 'button');
      btn.setAttribute('aria-pressed', name === tk2State ? 'true' : 'false');
      btn.setAttribute('data-tk-state', name);
      return btn;
    })));
  }

  function tk2Tile(c) {
    var t = c.ticket;
    var parts = tk2IdParts(t);
    var a = link('mc-tk-tile', ticketPageHref(t));
    a.setAttribute('data-ticket', ticketKey(t));
    add(a, el('span', 'mc-tk-sq')).setAttribute('aria-hidden', 'true');
    add(a, el('b', null, parts.id));
    var head = (parts.pr ? [parts.pr] : []).concat(['r' + t.round]).join(' · ');
    var meta = add(a, el('span', 'mc-tk-tile-meta'));
    if (known(c.ago)) ticking(meta, c.ago, head + ' · ', ' ago');
    else meta.textContent = head;
    return a;
  }

  function tk2RenderShipped(b) {
    var count = byId('mc-tk-shipped-count');
    var s = b.shelf;
    if (count) {
      count.textContent = b.available
        ? num(s.tiles.length) + ' · ' + num(s.merged) + ' merged · ' + num(s.handed) + ' handed off' : '';
    }
    var body = byId('mc-tk-shipped-body');
    if (!body) return;
    tk2SaveOpen(body);
    if (!b.available) {
      body.replaceChildren(el('p', 'empty', 'statechart unavailable'));
      return;
    }
    var tiles = tk2Query.trim()
      ? s.tiles.filter(function (c) { return tk2Matches(c.ticket, tk2Query); })
      : s.tiles;
    if (!tiles.length) {
      body.replaceChildren(el('p', 'empty', tk2Query.trim() ? 'no shipped ticket matches' : 'nothing shipped'));
      return;
    }
    var newest = tiles.slice(0, BOARD.shelf_newest);
    var earlier = tiles.slice(BOARD.shelf_newest);
    body.replaceChildren();
    var newestBox = add(body, el('div', 'mc-tk-tiles'));
    newest.forEach(function (c) { add(newestBox, tk2Tile(c)); });
    if (earlier.length) {
      var det = details(body, 'mc-tk-earlier', num(earlier.length) + ' earlier', 'mc-tk-earlier');
      det.setAttribute('data-earlier', '1');
      det.children[0].className = 'mc-tk-btn';
      var earlierBox = add(det, el('div', 'mc-tk-tiles'));
      earlier.forEach(function (c) { add(earlierBox, tk2Tile(c)); });
    }
  }

  var VERDICT = {routed: 'accent', shipped: 'ok', stale: 'muted', rejected: 'warn', stuck: 'bad',
                 blocked: 'bad', waiting: 'warn', unstuck: 'accent', other: 'muted'};
  var RELAY_WINDOW = 6;
  var NEEDS_ME = {waiting: true, stopped: true, stale: true};

  function cmpStep(a, b) {
    return b.at - a.at || (a.type === 'verdict') - (b.type === 'verdict') || a.tie - b.tie;
  }

  function liveRows(d) {
    var running = {}, queued = {};
    d.running.forEach(function (r) {
      var key = threadKey(r);
      if (!running[key] || (r.elapsed_seconds || 0) < (running[key].elapsed_seconds || 0)) running[key] = r;
    });
    d.queued.forEach(function (r) { if (!queued[threadKey(r)]) queued[threadKey(r)] = r; });
    return {running: running, queued: queued};
  }

  function tk2EndingKind(at) {
    var live = at.running ? at.running.job_state : null;
    var rests = at.now ? at.now.kind : null;
    if (live === 'running') return 'running';
    if (live === 'stale' || live === 'dead') return 'stale';
    if (at.queued) return 'queued';
    if (rests === 'stopped') return 'stopped';
    if (rests === 'shipped' && !at.said) return 'shipped';
    if (rests === 'idle' && at.now.waiting_on) return 'waiting';
    if (rests === 'idle') return 'idle';
    return null;
  }

  function relayThreads(d) {
    var live = liveRows(d);
    return d.relay.threads.map(function (t) {
      var steps = t.handoffs.map(function (r, i) { return {type: 'handoff', row: r, at: r.age_seconds, tie: -i}; });
      var verdicts = t.verdicts.map(function (r) {
        var at = r.age_seconds === null || r.age_seconds === undefined ? null : r.age_seconds;
        return {type: 'verdict', row: r, at: at, tie: r.seq};
      }).sort(function (a, b) { return a.row.seq - b.row.seq; });
      var ordered = steps.concat(verdicts).filter(function (s) { return s.at !== null; }).sort(cmpStep);
      verdicts.forEach(function (v, i) {
        if (v.at === null) ordered.splice(i ? ordered.indexOf(verdicts[i - 1]) + 1 : 0, 0, v);
      });
      var key = threadKey(t);
      var last = ordered[ordered.length - 1];
      var at = {running: live.running[key] || null, queued: live.queued[key] || null, now: t.now || null,
                said: !!last && last.type === 'verdict' && last.row.kind === 'shipped'};
      var kind = tk2EndingKind(at);
      return {
        key: key, ref: t, steps: ordered, at: at,
        needs: !!NEEDS_ME[kind],
        wakes: ordered.some(function (s) { return s.type === 'handoff' && s.row.kind === 'bot_to_bot'; }),
        shipped: kind === 'shipped' ||
          ordered.some(function (s) { return s.type === 'verdict' && s.row.kind === 'shipped'; })
      };
    });
  }

  function tk2StaleCause(row) {
    var cause = JOB_STATE[row.stale_cause];
    return cause ? cause[0] : String(row.job_state);
  }

  function tk2FoldKey(t, kind) {
    if (kind === 'running') return null;
    var stepKeys = t.steps.map(function (s) {
      var r = s.row;
      if (s.type === 'handoff') return ['h', r.action, r.kind || ''];
      return ['v', r.chip || r.kind, r.words || r.outcome];
    });
    var at = t.at, now = at.now, endKey;
    if (kind === 'stopped') endKey = ['stopped', now.state, now.stopped_in || ''];
    else if (kind === 'shipped') endKey = ['shipped', 'shipped', now.how === 'handed-off' ? 'handed off' : 'merged'];
    else if (kind === 'waiting') endKey = ['waiting', now.state || '', now.waiting_on || ''];
    else if (kind === 'idle') endKey = ['idle', '', now.state];
    else if (kind === 'queued') endKey = ['queued', 'queued', at.queued.action];
    else if (kind === 'stale') endKey = ['stale', at.running.job_state || '', tk2StaleCause(at.running), at.running.action];
    else endKey = ['none', '', ''];
    return JSON.stringify([stepKeys, endKey]);
  }

  function tk2ThreadAge(t, kind) {
    var at = t.at, age = null;
    if ((kind === 'stopped' || kind === 'shipped' || kind === 'waiting' || kind === 'idle') && at.now) {
      age = at.now.age_seconds;
    } else if (kind === 'queued' && at.queued) {
      age = at.queued.age_seconds;
    } else if (kind === 'stale' && at.running) {
      age = known(at.running.heartbeat_age_seconds) ? at.running.heartbeat_age_seconds : at.running.elapsed_seconds;
    }
    if (known(age)) return age;
    var timed = t.steps.map(function (s) { return s.at; }).filter(known);
    return timed.length ? Math.min.apply(null, timed) : null;
  }

  function tk2FoldThreads(threads) {
    var tagged = threads.map(function (t) {
      var kind = tk2EndingKind(t.at);
      return {thread: t, kind: kind, key: tk2FoldKey(t, kind)};
    });
    var groups = Object.create(null);
    tagged.forEach(function (item) {
      if (item.key === null) return;
      if (!groups[item.key]) groups[item.key] = [];
      groups[item.key].push(item);
    });
    var out = [], seen = Object.create(null);
    tagged.forEach(function (item) {
      if (item.key === null || groups[item.key].length < 2) {
        out.push({fold: false, thread: item.thread, kind: item.kind});
        return;
      }
      if (seen[item.key]) return;
      seen[item.key] = true;
      var list = groups[item.key];
      var ages = list.map(function (x) { return tk2ThreadAge(x.thread, x.kind); }).filter(known);
      out.push({
        fold: true,
        key: item.key,
        threads: list.map(function (x) { return x.thread; }),
        kind: item.kind,
        minAge: ages.length ? Math.min.apply(null, ages) : null,
        maxAge: ages.length ? Math.max.apply(null, ages) : null
      });
    });
    return out;
  }

  function tk2BotCls(name) { return 'mc-tk-bot-' + (BOTS[name] ? name : 'other'); }
  function tk2Sep(parent) { add(parent, el('span', 'mc-tk-sep', '→')).setAttribute('aria-hidden', 'true'); }
  function tk2DotSep(parent) { add(parent, el('span', 'mc-tk-sep', '·')).setAttribute('aria-hidden', 'true'); }

  function tk2Lasting(parent, cls, lead, age) {
    if (!known(age)) {
      if (lead) add(parent, el('span', cls, lead));
      return;
    }
    ticking(add(parent, el('span', cls)), age, (lead ? lead + ' ' : '') + 'for ');
  }

  function tk2LogStep(parent, s) {
    var r = s.row;
    if (s.type === 'verdict') {
      var said = add(parent, el('span', 'mc-tk-verdict'));
      said.setAttribute('title', r.outcome);
      add(said, r.chip ? chip(r.chip, VERDICT[r.chip] || 'muted') : chip(r.kind, 'muted'));
      add(said, el('span', 'mc-tk-log-out', r.words || r.outcome));
      if (known(r.age_seconds)) ticking(add(said, el('span', 'mc-tk-when')), r.age_seconds, '', ' ago');
      return;
    }
    var hop = add(parent, el('span', 'mc-tk-hop ' + tk2BotCls(r.recipient) + (r.kind === 'bot_to_bot' ? ' mc-tk-b2b' : '')));
    add(hop, el('span', 'mc-tk-bot', r.recipient));
    add(hop, el('span', 'mc-tk-what', r.action));
    ticking(add(hop, el('span', 'mc-tk-when')), r.age_seconds, '', ' ago');
    if (r.kind === 'failed') add(parent, chip('failed', 'bad'));
  }

  function tk2LogEnding(parent, at, kind) {
    var r, now, end, hop;
    if (kind === 'running') {
      r = at.running;
      hop = add(parent, el('span', 'mc-tk-hop mc-tk-hop-live ' + tk2BotCls(r.recipient)));
      add(hop, el('span', 'mc-tk-bot', r.recipient));
      add(hop, el('span', 'mc-tk-what', r.action));
      ticking(add(hop, el('span', 'mc-tk-live-run')), r.elapsed_seconds, '· running ');
      return;
    }
    if (kind === 'stale') {
      r = at.running;
      end = add(parent, el('span', 'mc-tk-log-end'));
      hop = add(end, el('span', 'mc-tk-hop ' + tk2BotCls(r.recipient)));
      add(hop, el('span', 'mc-tk-bot', r.recipient));
      add(hop, el('span', 'mc-tk-what', r.action));
      add(end, chip(tk2StaleCause(r), r.job_state === 'stale' ? 'warn' : 'bad'));
      ticking(add(end, el('span', 'mc-tk-when')), r.heartbeat_age_seconds, 'no heartbeat for ');
      return;
    }
    if (kind === 'queued') {
      r = at.queued;
      hop = add(parent, el('span', 'mc-tk-hop ' + tk2BotCls(r.recipient)));
      add(hop, el('span', 'mc-tk-bot', r.recipient));
      add(hop, el('span', 'mc-tk-what', r.action));
      ticking(add(hop, el('span', 'mc-tk-when')), r.age_seconds, 'queued ');
      return;
    }
    if (kind === 'stopped') {
      now = at.now;
      end = add(parent, el('span', 'mc-tk-log-end'));
      add(end, chip(now.state, 'bad'));
      tk2Lasting(end, 'mc-tk-log-out', now.stopped_in ? 'in ' + now.stopped_in : '', now.age_seconds);
      return;
    }
    if (kind === 'shipped') {
      now = at.now;
      end = add(parent, el('span', 'mc-tk-log-end'));
      add(end, chip('shipped', 'ok'));
      add(end, el('span', 'mc-tk-log-out', now.how === 'handed-off' ? 'handed off' : 'merged'));
      if (known(now.age_seconds)) ticking(add(end, el('span', 'mc-tk-when')), now.age_seconds, '', ' ago');
      return;
    }
    if (kind === 'waiting') {
      now = at.now;
      end = add(parent, el('span', 'mc-tk-log-end'));
      add(end, chip('waiting', 'warn'));
      tk2Lasting(end, 'mc-tk-log-out', 'on ' + now.waiting_on, now.age_seconds);
      return;
    }
    if (kind === 'idle') {
      now = at.now;
      end = add(parent, el('span', 'mc-tk-log-end'));
      tk2Lasting(end, 'mc-tk-when', 'in ' + now.state, now.age_seconds);
    }
  }

  function tk2LogRow(parent, item) {
    var t = item.thread, ref = t.ref, parts = tk2IdParts(ref);
    var row = add(parent, el('div', 'mc-tk-log-row'));
    row.setAttribute('data-thread', t.key);
    var idLink = add(row, link('mc-tk-log-id', ticketPageHref(ref)));
    idLink.setAttribute('data-ticket', ticketKey(ref));
    tk2AddId(idLink, parts.id, parts.pr);
    var steps = add(row, el('span', 'mc-tk-log-steps'));
    var draws = t.steps.map(function (s) { return function (p) { tk2LogStep(p, s); }; });
    if (item.kind) draws.push(function (p) { tk2LogEnding(p, t.at, item.kind); });
    var hidden = Math.max(draws.length - RELAY_WINDOW, 0);
    if (hidden > 0) {
      var b = add(steps, el('button', 'mc-tk-log-more', '+' + hidden + ' earlier'));
      b.setAttribute('type', 'button');
      b.setAttribute('aria-expanded', tk2LogMore[t.key] ? 'true' : 'false');
      b.setAttribute('data-tk-log-more', t.key);
    }
    var shut = tk2LogMore[t.key] ? 0 : hidden;
    draws.forEach(function (draw, i) {
      if (i < shut) {
        var early = add(steps, el('span', 'mc-tk-log-early'));
        draw(early);
        tk2Sep(early);
        return;
      }
      if (i > shut) tk2Sep(steps);
      draw(steps);
    });
  }

  function tk2LogFold(parent, item) {
    var first = item.threads[0];
    var det = details(parent, 'mc-tk-fold-' + item.key, null, 'mc-tk-fold');
    det.setAttribute('data-fold', item.key);
    var sum = det.children[0];
    sum.className = 'mc-tk-fold-head';
    add(sum, el('span', 'mc-tk-log-id mc-tk-fold-title', num(item.threads.length) + ' tickets, same path'));
    var steps = add(sum, el('span', 'mc-tk-log-steps'));
    var draws = first.steps.map(function (s) {
      var r = s.row;
      return function (p) {
        if (s.type === 'handoff') {
          add(p, el('span', 'mc-tk-hop', r.action));
          if (r.kind === 'failed') add(p, chip('failed', 'bad'));
        } else {
          add(p, el('span', 'mc-tk-hop', r.words || r.outcome));
        }
      };
    });
    var at = first.at, now = at.now, kind = item.kind;
    var chipSpec = null, lead = '';
    if (kind === 'stopped') {
      chipSpec = [now.state, 'bad'];
      lead = now.stopped_in ? 'in ' + now.stopped_in : '';
    } else if (kind === 'shipped') {
      chipSpec = ['shipped', 'ok'];
      lead = now.how === 'handed-off' ? 'handed off' : 'merged';
    } else if (kind === 'waiting') {
      chipSpec = ['waiting', 'warn'];
      lead = 'on ' + now.waiting_on;
    } else if (kind === 'idle') {
      lead = 'in ' + now.state;
    } else if (kind === 'queued') {
      chipSpec = ['queued', 'muted'];
      lead = at.queued.action;
    } else if (kind === 'stale') {
      chipSpec = [tk2StaleCause(at.running), at.running.job_state === 'stale' ? 'warn' : 'bad'];
      lead = at.running.action;
    }
    var hasAge = known(item.minAge) && known(item.maxAge);
    if (chipSpec || lead || hasAge) {
      draws.push(function (p) {
        var end = add(p, el('span', 'mc-tk-log-end'));
        if (chipSpec) add(end, chip(chipSpec[0], chipSpec[1]));
        if (lead) add(end, el('span', 'mc-tk-log-out', lead));
        if (hasAge) {
          var ageSpan = add(end, el('span', 'mc-tk-fold-age'));
          var prefix = lead ? ' · ' : '';
          var loBase = item.minAge, hiBase = item.maxAge;
          var run = function (d) {
            var lo = dur(loBase + d), hi = dur(hiBase + d);
            ageSpan.textContent = prefix + (lo === hi ? lo + ' ago' : lo + ' to ' + hi + ' ago');
          };
          tickers.push({run: run});
          run(since());
        }
      });
    }
    draws.forEach(function (draw, i) {
      if (i > 0) tk2Sep(steps);
      draw(steps);
    });
    var list = add(det, el('div', 'mc-tk-fold-list'));
    item.threads.forEach(function (t, i) {
      if (i > 0) tk2DotSep(list);
      var a = add(list, link('mc-tk-fold-link', ticketPageHref(t.ref)));
      a.setAttribute('data-ticket', ticketKey(t.ref));
      a.textContent = tk2IdParts(t.ref).id;
    });
  }

  function tk2RenderLog(d) {
    var body = byId('mc-tk-log-body');
    if (!body) return;
    tk2SaveOpen(body);
    var all = relayThreads(d);
    if (!all.length) {
      body.replaceChildren(el('p', 'empty', 'no handoffs or verdicts yet'));
      return;
    }
    var titles = Object.create(null);
    (d.tickets || []).forEach(function (r) { titles[threadKey(r)] = r.title; });
    var shown = all.filter(function (t) {
      if (tk2Project && t.ref.repo !== tk2Project) return false;
      if (tk2LogFilter !== 'all' && !t[tk2LogFilter]) return false;
      if (!tk2Query.trim()) return true;
      var ref = {repo: t.ref.repo, ticket_id: t.ref.ticket_id, source: t.ref.source, pr: t.ref.pr,
                 title: titles[t.key] || null};
      return tk2Matches(ref, tk2Query);
    });
    if (!shown.length) {
      body.replaceChildren(el('p', 'empty', 'no log entry matches'));
      return;
    }
    var rows = el('div', 'mc-tk-log-rows');
    tk2FoldThreads(shown).forEach(function (item) {
      if (item.fold) tk2LogFold(rows, item);
      else tk2LogRow(rows, item);
    });
    body.replaceChildren(rows);
  }

  function mergeRows(d) {
    return (d.tickets || []).filter(function (t) { return t.merge_queue; }).sort(function (a, b) {
      return cmp(a.repo, b.repo) || a.merge_queue.position - b.merge_queue.position;
    });
  }

  function mergeRow(t) {
    var q = t.merge_queue, parts = tk2IdParts(t);
    var row = el('li', q.long_wait ? 'mc-tk-mq-row mc-tk-mq-slow' : 'mc-tk-mq-row');
    add(row, el('span', 'mc-tk-mq-position', q.position)).setAttribute('aria-label', 'Position ' + q.position + ' of ' + q.size);
    var ticket = add(row, link('mc-tk-mq-ticket', ticketPageHref(t)));
    tk2AddId(add(ticket, el('span', 'mc-tk-link')), parts.id, parts.pr);
    if (t.title) add(ticket, el('span', 'mc-tk-mq-title', t.title));
    var tone = {success: 'ok', failure: 'bad', pending: 'warn'}[q.ci] || 'muted';
    add(add(row, link('mc-tk-mq-ci', checksHref(t) || ticketPageHref(t))), chip('CI ' + q.ci, tone));
    add(row, el('span', 'mc-tk-mq-base', q.base));
    var reason = add(row, el('span', 'mc-tk-mq-reason'));
    add(reason, el('span', null, q.label));
    if (known(q.wait_seconds)) ticking(add(reason, el('span', 'mc-tk-mq-since')), q.wait_seconds, 'for ');
    if (q.update_failures) add(reason, el('span', 'mc-tk-mq-failure', 'failed updates · ' + q.update_failures));
    ticking(add(row, el('span', 'mc-tk-mq-age')), q.age_seconds);
    return row;
  }

  function renderMergeQueue(d) {
    var body = byId('mc-tk-mq-body'), summary = byId('mc-tk-mq-summary');
    if (!body || !summary) return;
    var rows = mergeRows(d).filter(function (t) {
      return (!tk2Project || t.repo === tk2Project) && tk2Matches(t, tk2Query);
    });
    var ages = rows.map(function (t) { return t.merge_queue.age_seconds; }).filter(known);
    var slow = rows.filter(function (t) { return t.merge_queue.long_wait; }).length;
    summary.replaceChildren(el('span', 'mc-tk-mq-total', rows.length));
    if (ages.length) ticking(add(summary, el('span', 'mc-tk-mq-oldest')), Math.max.apply(null, ages), 'oldest ');
    if (slow) add(summary, el('span', 'mc-tk-mq-long', slow + ' waiting 30m+'));
    if (!rows.length) {
      body.replaceChildren(el('p', 'empty', tk2Query.trim() || tk2Project
        ? 'No merge queue entries match.' : 'No approved tickets in the merge queue.'));
      return;
    }
    var groups = [], repo, list;
    rows.forEach(function (t) {
      if (t.repo !== repo) {
        repo = t.repo;
        var group = el('div', 'mc-tk-mq-group'), header = add(group, el('div', 'mc-tk-mq-head'));
        add(header, el('b', null, repo));
        ['Checks', 'Base', 'Current step', 'Since approval'].forEach(function (label) {
          add(header, el('span', null, label));
        });
        list = add(group, el('ol', 'mc-tk-mq-list'));
        groups.push(group);
      }
      add(list, mergeRow(t));
    });
    body.replaceChildren.apply(body, groups);
  }

  function openMergeQueue() {
    var panel = byId('merge-queue');
    if (panel && (location.hash === '#merge-queue' || location.hash === '#phase=ship')) panel.open = true;
  }

  function tk2TreeBand(timeline, band) {
    var row = add(timeline, el('div', 'mc-tt-band'));
    row.setAttribute('data-chain', band.chain);
    if (band.finished) row.classList.add('mc-tt-finished');
    row.style.top = band.y + 'px';
    row.style.height = band.h + 'px';
    var label = add(row, el('div', 'mc-tt-label'));
    label.style.width = band.label.w + 'px';
    label.style.height = band.label.h + 'px';
    var name = add(label, el('div', 'mc-tt-name', band.name));
    if (band.more) add(name, el('span', null, ' and ' + band.more + ' more'));
    var stats = add(label, el('div', 'mc-tt-stats'));
    if (band.type) add(stats, el('span', 'mc-tt-type', band.type));
    var bar = add(stats, el('span', 'mc-tt-bar'));
    bar.setAttribute('aria-hidden', 'true');
    Object.keys(band.bar).forEach(function (state) {
      if (band.bar[state]) add(bar, el('i', 'mc-tt-' + state)).style.flexGrow = band.bar[state];
    });
    add(label, el('div', 'mc-tt-count', band.summary));
  }

  function tk2RenderTree(d) {
    var pane = byId('mc-tt');
    if (!pane) return;
    var tree = d.tree;
    if (tree && tk2Project) {
      tree = {days: tree.days, chains: tree.chains.filter(function (chain) {
        return chain.id.startsWith(tk2Project + '#');
      })};
    }
    var layout = treeLayout(tree, {back: 0, compact: false, now: d.generated_at_epoch});
    if (!layout.bands.length) {
      var empty = el('div', 'mc-tt-empty');
      add(empty, el('b', null, 'No chains to show'));
      add(empty, el('span', null, 'When a ticket in this project is labelled ready, its chain appears here. ' +
        'Finished chains leave this view the day after they finish; the Table view keeps them.'));
      pane.replaceChildren(el('div', 'mc-tt-say',
        'Nothing in this project is in progress, waiting or finished in the last day.'), empty);
      return;
    }
    var scroll = el('div', 'mc-tt-scroll');
    var timeline = add(scroll, el('div', 'mc-tt-timeline'));
    timeline.style.width = layout.width + 'px';
    timeline.style.height = layout.height + 'px';
    layout.bands.forEach(function (band) { tk2TreeBand(timeline, band); });
    var tint = add(timeline, el('div', 'mc-tt-now'));
    tint.style.left = layout.now.x + 'px';
    tint.style.width = layout.now.w + 'px';
    layout.columns.forEach(function (col) {
      var head = add(timeline, el('div', 'mc-tt-head'));
      head.setAttribute('data-col', col.key);
      head.style.left = col.x + 'px';
      head.style.width = col.w + 'px';
      add(head, el('b', null, col.label));
      if (col.sub) add(head, el('span', null, col.sub));
    });
    var chains = add(timeline, el('div', 'mc-tt-chains'));
    add(chains, el('b', null, 'CHAINS OF TICKETS'));
    chains.style.width = layout.bands[0].label.w + 'px';
    pane.replaceChildren(el('div', 'mc-tt-say',
      'Now and what is ahead. The past is folded into a pile at the start of each chain.'), scroll);
  }

  function renderTickets2(d) {
    var body = byId('mc-tk-body');
    if (!body) return;
    tk2SaveOpen(body);
    var b = boardOf(d, tk2Project);
    if (tk2Project && !b.projects.some(function (p) { return p.repo === tk2Project; })) {
      tk2Project = '';
      b = boardOf(d);
    }
    tk2Projects(b);
    tk2States(d, b);
    renderMergeQueue(d);
    var stoppedCount = b.columns.filter(function (col) { return col.phase === 'Stop'; })
      .reduce(function (n, col) { return n + col.cards.length; }, 0);
    var count = byId('mc-tk-count');
    if (count) {
      count.textContent = !b.available ? ''
        : tk2State === 'stopped' ? num(stoppedCount) + ' stopped' : num(b.open) + ' open';
    }
    tk2ApplyView();
    var treePane = byId('mc-tt');
    while (body.children.length && body.children[0] !== treePane) body.removeChild(body.children[0]);
    if (!b.available) {
      body.insertBefore(el('p', 'empty', 'statechart unavailable'), treePane);
    } else {
      var columns = tk2Search(b.columns);
      if (tk2State === 'stopped') {
        columns = columns.filter(function (col) { return col.phase === 'Stop'; });
      }
      var qaLanes = tk2QaLanes(d);
      if (qaLanes.size && !GH.started) { GH.started = true; ghStart(); }
      var board = el('div', 'mc-tk-board');
      board.setAttribute('data-pane', 'board');
      if (columns.length === 1) board.setAttribute('data-cols', '1');
      columns.forEach(function (col) { add(board, tk2Column(col, qaLanes)); });
      var none = tk2Query.trim() ? 'no ticket matches' : tk2State === 'stopped' ? 'nothing stopped' : 'no open tickets';
      body.insertBefore(board, treePane);
      body.insertBefore(tk2Table(columns, none), treePane);
    }
    tk2RenderShipped(b);
    tk2RenderLog(d);
  }

  function tk2Pick() {
    var box = byId('mc-tk-projects');
    if (!box) return;
    box.addEventListener('click', function (ev) {
      var b = ev.target.closest('button');
      if (!b || !b.hasAttribute('data-tk-project')) return;
      tk2Project = b.getAttribute('data-tk-project');
      Array.prototype.forEach.call(box.children, function (chipBtn) {
        chipBtn.setAttribute('aria-pressed', chipBtn.getAttribute('data-tk-project') === tk2Project ? 'true' : 'false');
      });
      if (latest) render(latest);
    });
  }

  function tk2PickState() {
    var box = byId('mc-tk-states');
    if (!box) return;
    box.addEventListener('click', function (ev) {
      var b = ev.target.closest('button');
      if (!b || !b.hasAttribute('data-tk-state')) return;
      tk2State = b.getAttribute('data-tk-state');
      if (tk2State === 'shipped') openDetails['mc-tk-earlier'] = true;
      Array.prototype.forEach.call(box.children, function (chipBtn) {
        if (chipBtn.hasAttribute('data-tk-state') && (chipBtn.tagName === 'BUTTON' || chipBtn.tagName === 'button')) {
          chipBtn.setAttribute('aria-pressed', chipBtn.getAttribute('data-tk-state') === tk2State ? 'true' : 'false');
        }
      });
      if (latest) render(latest);
      if (tk2State === 'shipped') {
        var shipped = byId('mc-tk-shipped');
        if (shipped && shipped.scrollIntoView) shipped.scrollIntoView();
      }
    });
  }

  function tk2ApplyLogFilter() {
    var box = byId('mc-tk-log-filters');
    if (!box) return;
    Array.prototype.forEach.call(box.children, function (b) {
      b.setAttribute('aria-pressed', b.getAttribute('data-tk-log') === tk2LogFilter ? 'true' : 'false');
    });
  }

  function tk2LogFilters() {
    var box = byId('mc-tk-log-filters');
    if (!box) return;
    if (!box.children.length) {
      box.replaceChildren.apply(box, TK2_LOG_FILTERS.map(function (f) {
        var b = el('button', 'mc-tk-btn', f[1]);
        b.setAttribute('type', 'button');
        b.setAttribute('aria-pressed', f[0] === tk2LogFilter ? 'true' : 'false');
        b.setAttribute('data-tk-log', f[0]);
        return b;
      }));
    }
    box.addEventListener('click', function (ev) {
      var b = ev.target.closest('button');
      if (!b || !b.hasAttribute('data-tk-log')) return;
      tk2LogFilter = b.getAttribute('data-tk-log');
      tk2ApplyLogFilter();
      if (latest) render(latest);
    });
    tk2ApplyLogFilter();
  }

  function tk2Find() {
    var input = byId('mc-tk-search');
    if (!input) return;
    if (input.value) tk2Query = input.value;
    function updateQuery() {
      tk2Query = input.value;
      if (latest) render(latest);
    }
    input.addEventListener('input', updateQuery);
    input.addEventListener('keydown', function (ev) {
      if (ev.key !== 'Escape') return;
      ev.preventDefault();
      if (input.value) {
        input.value = '';
        updateQuery();
      } else {
        input.blur();
      }
    });
  }

  function tk2BindExpand() {
    var body = byId('mc-tk-body');
    if (body) {
      body.addEventListener('click', function (ev) {
        var b = ev.target.closest('button');
        if (!b || !b.hasAttribute('data-tk-tmore')) return;
        tk2TableMore = true;
        if (latest) render(latest);
      });
    }
    var logBody = byId('mc-tk-log-body');
    if (logBody) {
      logBody.addEventListener('click', function (ev) {
        var b = ev.target.closest('button');
        if (!b || !b.hasAttribute('data-tk-log-more')) return;
        var key = b.getAttribute('data-tk-log-more');
        tk2LogMore[key] = !tk2LogMore[key];
        if (latest) render(latest);
      });
    }
  }

  openMergeQueue();
  if (byId('merge-queue')) window.addEventListener('hashchange', openMergeQueue);
  tk2Views();
  tk2Pick();
  tk2PickState();
  tk2LogFilters();
  tk2Find();
  tk2BindDetails();
  tk2BindExpand();
  MC_SCREENS.tickets = [renderTickets2];
