
  var RE = __ROUTING_EDITOR__;
  function reShare(share) { return el('span', 're-share', share + '%'); }
  function reAgo(at, now) { return ticking(el('span', 'when'), at === null ? null : now - at, '', ' ago'); }
  function reSeat(tr, role, seat) {
    var kind = seat.on ? 'on' : seat.listed ? 'off' : 'na';
    var td = add(tr, el('td', 're-seat ' + kind));
    td.setAttribute('data-role', role);
    if (seat.listed) add(td, el('span', 're-model', seat.model || RE.NO_MODEL));
    add(td, chip(RE.SEATS[kind][0], RE.SEATS[kind][1]));
    if (seat.share !== null) add(td, reShare(seat.share));
    else if (kind === 'on') add(td, el('span', 'muted', RE.LIST_ORDER));
    if (seat.flag !== null) add(td, chip(RE.FLAGS[seat.flag], 'warn'));
  }
  function reTotal(tr, role, rows, saved) {
    var total = rows.reduce(function (sum, row) { return sum + (row[role].on ? row[role].share || 0 : 0); }, 0);
    var td = add(tr, el('td', saved && total !== 100 ? 're-total warn' : 're-total'));
    td.setAttribute('data-role', role);
    add(td, reShare(total));
    if (!saved) add(td, el('span', 'muted', RE.REST));
  }
  function reTable(root, m) {
    var saved = m.version !== null;
    var table = add(add(root, el('div', 're-scroll')), el('table', 're-table'));
    var head = add(add(table, el('thead')), el('tr'));
    ['harness'].concat(RE.ROLES, ['difficulty']).forEach(function (h) { add(head, el('th', null, h)); });
    var body = add(table, el('tbody'));
    m.rows.forEach(function (row) {
      var tr = add(body, el('tr'));
      tr.setAttribute('data-harness', row.harness);
      add(tr, el('th', null, row.harness)).setAttribute('scope', 'row');
      RE.ROLES.forEach(function (role) { reSeat(tr, role, row[role]); });
      add(tr, el('td', 're-diff', RE.DIFFICULTY[row.difficulty]));
    });
    var foot = add(add(table, el('tfoot')), el('tr'));
    add(foot, el('th', null, 'total')).setAttribute('scope', 'row');
    RE.ROLES.forEach(function (role) { reTotal(foot, role, m.rows, saved); });
    add(foot, el('td'));
  }
  function reLiveRole(table, role, counts) {
    var body = add(table, el('tbody'));
    body.setAttribute('data-role', role);
    var tr = add(body, el('tr', 're-role'));
    var th = add(tr, el('th', null, role));
    th.setAttribute('scope', 'rowgroup');
    th.setAttribute('colspan', '3');
    if (counts.tickets) RE.LIVE.COUNTS.forEach(function (key) { add(tr, el('td', null, counts[key])); });
    else add(tr, el('td', null, RE.LIVE.IDLE)).setAttribute('colspan', '3');
  }
  function reLive(root, live, now) {
    var box = add(root, el('div', 're-live'));
    var source = add(box, el('p', 're-source'));
    add(source, chip(RE.LIVE.TITLE, RE.LIVE.TONES[live.state]));
    if (live.computed_at !== null) {
      add(source, el('span', null, RE.LIVE.WINDOW + dur(live.computed_at - live.since)));
      add(source, ticking(el('span', 'when'), now - live.computed_at, RE.LIVE.COMPUTED, ' ago'));
    }
    if (live.state !== 'ok') {
      add(box, el('p', 'empty', RE.LIVE.STATES[live.state]));
      return;
    }
    var table = add(add(box, el('div', 're-live-scroll')), el('table', 're-live-table'));
    var head = add(add(table, el('thead')), el('tr'));
    RE.LIVE.HEAD.forEach(function (h) { add(head, el('th', null, h)); });
    RE.ROLES.forEach(function (role) { reLiveRole(table, role, live.roles[role]); });
  }
  function reChange(c, now) {
    var item = el('li');
    var what = c.error === null ? c.previous + ' → ' + c.new : RE.REASONS[c.error] || c.error;
    add(item, el('span', 're-id', '#' + c.id));
    add(item, el('b', null, c.actor));
    add(item, el('span', null, c.action));
    add(item, chip(c.result, RE.TONES[c.result] || 'muted'));
    add(item, el('span', 'what', what));
    add(item, reAgo(c.at, now));
    return item;
  }
  function renderRoutingEditor(d) {
    var m = d.routing_editor;
    var now = d.generated_at_epoch;
    var root = panel('routing-editor', RE.TITLE);
    if (!root) return;
    var source = add(root, el('p', 're-source'));
    if (m.version === null) add(source, chip('tracked defaults'));
    else {
      add(source, chip('saved version ' + m.version, 'ok'));
      add(source, el('span', 're-by', 'by ' + m.saved_by));
      add(source, reAgo(m.saved_at, now));
    }
    if (m.state === 'ok') reTable(root, m);
    else add(root, el('p', 'empty', RE.STATES[m.state]));
    reLive(root, m.live, now);
    var notes = add(root, el('ul', 're-notes'));
    RE.NOTES.forEach(function (note) { add(notes, el('li', null, note)); });
    add(root, el('h3', 're-sub', RE.SUB));
    list(root, m.audit, RE.NO_CHANGES, function (c) { return reChange(c, now); });
  }
