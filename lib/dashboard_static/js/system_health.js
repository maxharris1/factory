
  // --- system page: poll and Linear budget ------------------------------------

  var POLL_STATE = {ok: ['OK', 'ok'], late: ['LATE', 'warn'], stale: ['STALE', 'bad'], unknown: ['UNKNOWN', 'muted']};
  var BUDGET_STATE = {ok: ['OK', 'ok'], deferring: ['DEFERRING', 'warn'], exhausted: ['EXHAUSTED', 'bad'],
                      rate_limited: ['RATE LIMITED', 'bad']};
  function renderHealth(d) {
    var p = d.poller;
    var h = p.health || {state: 'unknown'};
    var b = p.linear_budget || {state: 'ok'};
    var root = panel('health', 'Poll and Linear budget');
    if (!root) return;
    var row = add(root, el('div', 'row'));
    add(row, el('span', 'label', 'poll'));
    var ps = POLL_STATE[h.state] || POLL_STATE.unknown;
    add(row, chip(ps[0], ps[1]));
    if (h.last_cycle_age_seconds === null || h.last_cycle_age_seconds === undefined) {
      add(row, el('span', 'muted', 'cycle time unknown (live push off)'));
    } else {
      ticking(add(row, el('span')), h.last_cycle_age_seconds, 'last cycle ', ' ago');
    }
    var row2 = add(root, el('div', 'row'));
    add(row2, el('span', 'label', 'linear'));
    var bs = BUDGET_STATE[b.state] || ['OTHER', 'muted'];
    add(row2, chip(bs[0], bs[1]));
    add(row2, el('span', 'muted', num(b.requests_per_hour) + ' req/h · ' + num(b.complexity_per_hour) + ' complexity/h'));
    var stats = add(root, el('div', 'stats'));
    [
      [p.errors.last_hour, 'poll errors, 1 h', p.errors.last_hour ? 'bad' : ''],
      [p.errors.last_day, 'poll errors, 24 h', ''],
      [b.deferrals_last_hour, 'Linear deferrals, 1 h', b.deferrals_last_hour ? 'warn' : ''],
      [(b.exhausted_last_hour || 0) + (b.rate_limited_last_hour || 0), 'Linear limit hits, 1 h',
       (b.exhausted_last_hour || b.rate_limited_last_hour) ? 'bad' : '']
    ].forEach(function (s) {
      var box = add(stats, el('div', 'stat'));
      add(box, el('b', s[2], num(s[0])));
      add(box, el('span', null, s[1]));
    });
    var activity = add(root, el('p', 'muted'));
    ticking(activity, p.last_activity_age_seconds, 'last poller activity ', ' ago');
    var recent = (p.errors.recent || []).slice(0, 3);
    if (recent.length) {
      list(root, recent, '', function (r) {
        var li = el('li');
        add(li, el('span', 'ticket', r.repo === 'poll' || r.ticket_id === '-' ? r.repo : ticketOf(r)));
        add(li, el('span', 'what', r.error));
        ticking(add(li, el('span', 'when')), r.age_seconds, '', ' ago');
        return li;
      });
    }
  }

  // --- system page: disk readings (#2276) -------------------------------------

  var DISK_LINE_KEYS = ['disk_vhdx_alert_gb', 'disk_windows_free_alert_gb', 'disk_device_used_alert_percent',
                        'disk_device_free_alert_gb'];
  function renderDisk(d) {
    var root = byId('disk');
    if (!root) return;
    var h = d.health || {};
    var rows = h.disk || [];
    root.replaceChildren();
    var head = add(root, el('h2'));
    add(head, el('span', null, 'Disk'));
    if (!rows.length) {
      add(root, el('p', 'empty', 'no disk readings'));
      return;
    }
    var alerts = rows.filter(function (r) { return r.alert; }).length;
    var readings = rows.filter(function (r) { return r.reading; }).length;
    add(head, el('span', alerts ? 'count warn' : 'count',
                 alerts ? alerts + ' past line' : readings + ' reading' + (readings === 1 ? '' : 's')));
    var table = add(add(root, el('div', 'sys-scroll')), el('table', 'sys-table sys-disk'));
    var hrow = add(add(table, el('thead')), el('tr'));
    ['device', 'what', 'figure', 'measured', 'line'].forEach(function (t) { add(hrow, el('th', null, t)); });
    var tbody = add(table, el('tbody'));
    rows.forEach(function (r) {
      var tr = add(tbody, el('tr'));
      var anchor = validAnchor(r.anchor);
      if (anchor) tr.setAttribute('id', anchor);
      if (r.alert) tr.className = 'warn';
      else if (!r.reading) tr.className = 'muted';
      add(tr, el('td', null, r.device));
      add(tr, el('td', null, r.label));
      add(tr, el('td', 'sys-fig', r.figure));
      if (r.measured_age_seconds === null || r.measured_age_seconds === undefined) add(tr, el('td', 'muted', '—'));
      else ticking(add(tr, el('td', 'sys-seen')), r.measured_age_seconds, '', ' ago');
      var line = add(tr, el('td', 'sys-line'));
      if (r.alert) {
        add(line, chip('past line', 'warn'));
        add(line, document.createTextNode(' ' + r.alert));
      } else if (r.reading) {
        add(line, chip('ok', 'ok'));
      } else {
        line.textContent = '—';
      }
      mark('disk', anchor || r.device + '-' + r.kind, tr);
    });
    var t = h.thresholds || {};
    var lines = DISK_LINE_KEYS.map(function (k) { return t[k]; });
    if (lines.every(function (v) { return v !== null && v !== undefined; })) {
      add(root, el('p', 'sys-note sys-legend', 'Lines: VHDX at or over ' + lines[0] + ' GB · Windows volume under ' +
        lines[1] + ' GB free · device disk at or over ' + lines[2] + '% used or under ' + lines[3] + ' GB free'));
    }
  }
