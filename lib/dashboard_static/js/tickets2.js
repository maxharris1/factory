
  function tk2LiveStatus(t, live) {
    var state = live.stale_cause || live.job_state;
    var chip = typeof state === 'string' && Object.prototype.hasOwnProperty.call(BOARD.chips, state)
      ? BOARD.chips[state] : null;
    if (chip) {
      if (live.overdue && chip[1] !== 'bad') {
        return {status: live.recipient + ' · ' + chip[0] + ' · overdue', tone: 'bad'};
      }
      return {status: live.recipient + ' · ' + chip[0], tone: chip[1]};
    }
    if (live.overdue) return {status: live.recipient + ' · overdue', tone: 'bad'};
    if (live.job_state === 'running') return {status: live.recipient + ' · ' + t.state, tone: 'live'};
    var label = state ? String(state) : t.state;
    return {status: live.recipient + ' · ' + label, tone: 'muted'};
  }

  function tk2Strip(c) {
    var t = c.ticket, key = 'mc-tk-' + ticketKey(t);
    if (c.phase === 'Stop') return PX.strip(key, {state: 'stuck', height: 8});
    if (WAITING.hasOwnProperty(t.state) || (t.ci_wait && !(c.live || c.queued))) {
      return PX.strip(key, {effect: 'static', tint: WAIT_TINT, height: 8});
    }
    if (c.kind === 'queued') {
      return PX.strip(key, {effect: 'conveyor', tint: 'bot', bot: c.queued.recipient, still: true, height: 8});
    }
    if (c.live) return PX.jobStrip(c.live, 8);
    return PX.strip(key, {state: 'unknown', height: 8});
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
    } else if (WAITING.hasOwnProperty(t.state)) {
      status = 'on you';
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
    return {
      key: ticketKey(t),
      label: ticketOf(t),
      href: ticketPageHref(t),
      status: status,
      agePrefix: agePrefix,
      ageSeconds: ageSeconds,
      tone: tone
    };
  }

  function tk2Card(c) {
    var m = tk2CardModel(c);
    var item = el('div', 'mc-tk-item');
    item.setAttribute('data-card', m.key);
    var a = add(item, link('mc-tk-card mc-tk-' + m.tone, m.href));
    a.setAttribute('data-ticket', m.key);
    var strip = add(a, el('span', 'mc-tk-strip'));
    strip.setAttribute('aria-hidden', 'true');
    add(strip, tk2Strip(c));
    add(a, el('span', 'mc-tk-id', m.label));
    var meta = add(a, el('span', 'mc-tk-meta'));
    add(meta, el('span', 'mc-tk-status', m.status));
    if (known(m.ageSeconds)) ticking(add(meta, el('span', 'mc-tk-age')), m.ageSeconds, m.agePrefix);
    return item;
  }

  function tk2Column(col) {
    var box = el('div', 'mc-tk-col');
    box.setAttribute('data-phase', col.phase);
    var head = add(box, el('div', 'mc-tk-head'));
    add(head, el('span', 'mc-tk-name', col.name));
    var countCls = col.phase === 'Stop' && col.cards.length ? 'mc-tk-count mc-tk-stopped' : 'mc-tk-count';
    add(head, el('span', countCls, col.cards.length));
    if (!col.shown.length) {
      add(box, el('div', 'mc-tk-empty', BOARD_EMPTY[col.phase] || 'nothing in ' + col.phase.toLowerCase()));
    } else {
      col.shown.forEach(function (c) { add(box, tk2Card(c)); });
    }
    if (col.more.length) {
      var more = details(box, 'mc-tk-more-' + col.phase, '+' + col.more.length + ' more', 'mc-tk-more');
      more.setAttribute('data-more', col.phase);
      var list = add(more, el('div', 'mc-tk-more-list'));
      col.more.forEach(function (c) { add(list, tk2Card(c)); });
    }
    return box;
  }

  function tk2Row(col, c) {
    var m = tk2CardModel(c);
    var tr = el('tr', 'mc-tk-row mc-tk-' + m.tone);
    tr.setAttribute('data-row', m.key);
    var a = add(add(tr, el('td')), link('mc-tk-link', m.href));
    a.setAttribute('data-ticket', m.key);
    a.textContent = m.label;
    add(tr, el('td', null, col.name));
    add(tr, el('td', 'mc-tk-status', m.status));
    var age = add(tr, el('td'));
    if (known(m.ageSeconds)) ticking(add(age, el('span', 'mc-tk-age')), m.ageSeconds, m.agePrefix);
    return tr;
  }

  function tk2Table(columns, none) {
    var table = el('table', 'mc-tk-table');
    table.setAttribute('data-pane', 'table');
    var head = add(add(table, el('thead')), el('tr'));
    ['Ticket', 'Phase', 'Status', 'Age'].forEach(function (name) {
      add(head, el('th', null, name)).setAttribute('scope', 'col');
    });
    var tbody = add(table, el('tbody'));
    columns.forEach(function (col) {
      col.cards.forEach(function (c) { add(tbody, tk2Row(col, c)); });
    });
    if (!tbody.children.length) {
      add(add(tbody, el('tr')), el('td', 'mc-tk-empty', none)).setAttribute('colspan', '4');
    }
    return table;
  }

  var TK2_VIEWS = [['board', 'Board'], ['table', 'Table']];
  var tk2View = 'board';
  try {
    if (window.localStorage.getItem('mc-tickets-view') === 'table') tk2View = 'table';
  } catch (e) {}

  function tk2ApplyView() {
    var body = byId('mc-tk-body');
    if (body) body.setAttribute('data-view', tk2View);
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
      var b = el('button', 'mc-tk-view', v[1]);
      b.setAttribute('type', 'button');
      b.setAttribute('data-tk-view', v[0]);
      b.setAttribute('aria-pressed', 'false');
      b.addEventListener('click', function () {
        tk2View = v[0];
        tk2ApplyView();
        try { window.localStorage.setItem('mc-tickets-view', tk2View); } catch (e) {}
      });
      return b;
    }));
    tk2ApplyView();
  }

  var tk2Project = '';
  var tk2Query = '';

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
      return {phase: col.phase, name: col.name, cards: cards,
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
    var link = el('a', 'mc-tk-btn', 'backlog ' + num(backlog));
    link.setAttribute('href', 'backlog.html');
    link.setAttribute('data-tk-state', 'backlog');
    var counts = {open: b.open, shipped: b.shipped, stopped: stopped};
    box.replaceChildren.apply(box, [link].concat(['open', 'shipped', 'stopped'].map(function (name) {
      var span = el('span', name === 'open' ? 'mc-tk-btn mc-tk-on' : 'mc-tk-btn', name + ' ' + num(counts[name]));
      span.setAttribute('data-tk-state', name);
      return span;
    })));
  }

  function renderTickets2(d) {
    var body = byId('mc-tk-body');
    if (!body) return;
    var b = boardOf(d, tk2Project);
    if (tk2Project && !b.projects.some(function (p) { return p.repo === tk2Project; })) {
      tk2Project = '';
      b = boardOf(d);
    }
    tk2Projects(b);
    tk2States(d, b);
    var count = byId('mc-tk-count');
    if (count) count.textContent = b.available ? b.open + ' open' : '';
    tk2ApplyView();
    if (!b.available) {
      body.replaceChildren(el('p', 'empty', 'statechart unavailable'));
      return;
    }
    var columns = tk2Search(b.columns);
    var board = el('div', 'mc-tk-board');
    board.setAttribute('data-pane', 'board');
    columns.forEach(function (col) { add(board, tk2Column(col)); });
    body.replaceChildren(board, tk2Table(columns, tk2Query.trim() ? 'no ticket matches' : 'no open tickets'));
  }

  function tk2Pick() {
    var box = byId('mc-tk-projects');
    if (!box) return;
    box.addEventListener('click', function (ev) {
      var b = ev.target.closest('button');
      if (!b || !b.hasAttribute('data-tk-project')) return;
      tk2Project = b.getAttribute('data-tk-project');
      Array.prototype.forEach.call(box.children, function (chip) {
        chip.setAttribute('aria-pressed', chip.getAttribute('data-tk-project') === tk2Project ? 'true' : 'false');
      });
      if (latest) render(latest);
    });
  }

  function tk2Find() {
    var input = byId('mc-tk-search');
    if (!input) return;
    input.addEventListener('input', function () {
      tk2Query = input.value;
      if (latest) render(latest);
    });
  }

  tk2Views();
  tk2Pick();
  tk2Find();
  MC_SCREENS.tickets = [renderTickets2];
