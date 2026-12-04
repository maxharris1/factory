
  var RE = __ROUTING_EDITOR__;
  var RE_WORDS = Object.assign(Object.create(null), RE.ERRORS, RE.REASONS);
  function reReason(code) { return (code && RE_WORDS[code]) || String(code || 'unknown'); }
  function reShare(share) { return el('span', 're-share', share + '%'); }
  function reAgo(at, now) { return ticking(el('span', 'when'), at === null ? null : now - at, '', ' ago'); }
  function reSeat(tr, role, seat, edit) {
    var kind = seat.on ? 'on' : seat.listed ? 'off' : 'na';
    var td = add(tr, el('td', 're-seat ' + kind));
    td.setAttribute('data-role', role);
    if (seat.listed) add(td, el('span', 're-model', seat.model || RE.NO_MODEL));
    add(td, chip(RE.SEATS[kind][0], RE.SEATS[kind][1]));
    if (seat.share !== null) add(td, reShare(seat.share));
    else if (kind === 'on') add(td, el('span', 'muted', RE.LIST_ORDER));
    if (seat.flag !== null) add(td, chip(RE.FLAGS[seat.flag], 'warn'));
    if (edit) add(td, edit.root);
  }
  function reTotal(tr, role, rows, saved) {
    var total = rows.reduce(function (sum, row) { return sum + (row[role].on ? row[role].share || 0 : 0); }, 0);
    var td = add(tr, el('td', saved && total !== 100 ? 're-total warn' : 're-total'));
    td.setAttribute('data-role', role);
    add(td, reShare(total));
    if (!saved) add(td, el('span', 'muted', RE.REST));
    if (RE.form) add(td, RE.form.totals[role]);
  }
  function reTable(root, m) {
    var saved = m.version !== null && m.shares_defaults !== true;
    var table = add(add(root, el('div', 're-scroll')), el('table', 're-table'));
    var head = add(add(table, el('thead')), el('tr'));
    ['harness'].concat(RE.ROLES, ['difficulty']).forEach(function (h) { add(head, el('th', null, h)); });
    var body = add(table, el('tbody'));
    m.rows.forEach(function (row) {
      var tr = add(body, el('tr'));
      tr.setAttribute('data-harness', row.harness);
      add(tr, el('th', null, row.harness)).setAttribute('scope', 'row');
      var kept = RE.form && RE.form.rows[row.harness];
      RE.ROLES.forEach(function (role) { reSeat(tr, role, row[role], kept && kept.seats[role]); });
      var diff = add(tr, el('td', 're-diff', RE.DIFFICULTY[row.difficulty]));
      if (kept) add(diff, kept.select);
    });
    var foot = add(add(table, el('tfoot')), el('tr'));
    add(foot, el('th', null, 'total')).setAttribute('scope', 'row');
    RE.ROLES.forEach(function (role) { reTotal(foot, role, m.rows, saved); });
    add(foot, el('td'));
  }
  function reLivePct(count, total) {
    if (count === 0) return null;
    return count === total ? 100 : Math.min(99, Math.max(1, halfUp(100 * count / total)));
  }
  function reLiveCell(tr, count, total) {
    var td = add(tr, el('td'));
    var pct = reLivePct(count, total);
    if (pct !== null) add(td, reShare(pct));
    add(td, el('span', 're-of', count + RE.LIVE.OF + total));
  }
  function reLiveTarget(m, seat) {
    if (m.state !== 'ok') return el('span', 'muted', RE.LIVE.UNKNOWN);
    if (seat === null || !seat.listed) return el('span', 'muted', RE.SEATS.na[0]);
    if (!seat.on) return el('span', 'muted', RE.SEATS.off[0]);
    return seat.share === null ? el('span', 'muted', RE.LIST_ORDER) : reShare(seat.share);
  }
  function reLiveGroups(m, role, counts) {
    var totals = RE.LIVE.COUNTS.map(function (key) { return counts[key]; });
    var listed = m.rows.map(function (row) { return row.harness; });
    var order = listed.slice();
    counts.rows.forEach(function (row) { if (order.indexOf(row.harness) < 0) order.push(row.harness); });
    var groups = [];
    order.forEach(function (harness) {
      var at = listed.indexOf(harness);
      var seat = at < 0 ? null : m.rows[at][role];
      var lines = counts.rows.filter(function (row) { return row.harness === harness; }).map(function (row) {
        return [row.model, RE.LIVE.COUNTS.map(function (key, i) { return [row[key], totals[i]]; })];
      });
      if (!lines.length && seat.listed) {
        lines = [[seat.model || RE.NO_MODEL, totals.map(function (total) { return [0, total]; })]];
      }
      if (lines.length) groups.push([harness, reLiveTarget(m, seat), lines]);
    });
    return groups;
  }
  function reLiveLine(tr, line) {
    var td = add(tr, el('td'));
    if (line[0] === null) add(td, el('span', 'muted', RE.LIVE.NOT_RECORDED));
    else add(td, el('span', 're-model', line[0]));
    line[1].forEach(function (cell) { reLiveCell(tr, cell[0], cell[1]); });
  }
  function reLiveRole(table, m, role, counts) {
    var body = add(table, el('tbody'));
    body.setAttribute('data-role', role);
    var tr = add(body, el('tr', 're-role'));
    var th = add(tr, el('th', null, role));
    th.setAttribute('scope', 'rowgroup');
    th.setAttribute('colspan', '3');
    if (!counts.tickets) {
      add(tr, el('td', null, RE.LIVE.IDLE)).setAttribute('colspan', '3');
      return;
    }
    RE.LIVE.COUNTS.forEach(function (key) { add(tr, el('td', null, counts[key])); });
    reLiveGroups(m, role, counts).forEach(function (group) {
      group[2].forEach(function (line, i) {
        var row = add(body, el('tr'));
        if (i === 0) {
          var head = add(row, el('th', null, group[0]));
          head.setAttribute('scope', 'row');
          head.setAttribute('rowspan', String(group[2].length));
          var target = add(row, el('td'));
          target.setAttribute('rowspan', String(group[2].length));
          add(target, group[1]);
        }
        reLiveLine(row, line);
      });
    });
  }
  function reLive(root, m, now) {
    var live = m.live;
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
    add(source, el('span', 'muted', RE.LIVE.BOTH));
    var table = add(add(box, el('div', 're-live-scroll')), el('table', 're-live-table'));
    var head = add(add(table, el('thead')), el('tr'));
    RE.LIVE.HEAD.forEach(function (h) { add(head, el('th', null, h)); });
    RE.ROLES.forEach(function (role) { reLiveRole(table, m, role, live.roles[role]); });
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
  function reShareOf(text) {
    var t = String(text).trim();
    if (t === '') return null;
    var n = Number(t);
    return /^[0-9]*\.?[0-9]+(e[-+]?[0-9]+)?$/i.test(t) && n % 1 === 0 && n <= 100 ? n : t;
  }
  function reListed(row) { return RE.ROLES.some(function (role) { return row[role].listed; }); }
  function reSaved(m) {
    var live = {};
    m.rows.filter(reListed).forEach(function (row) {
      var v = live[row.harness] = {difficulty: row.difficulty};
      RE.ROLES.forEach(function (role) { if (row[role].listed && row[role].on) v[role] = row[role].share; });
    });
    return live;
  }
  function reDraft(f) {
    var draft = {};
    f.order.forEach(function (h) {
      var r = f.rows[h];
      var v = draft[h] = {difficulty: r.select.value};
      RE.ROLES.forEach(function (role) {
        var seat = r.seats[role];
        if (seat && seat.on.checked) v[role] = reShareOf(seat.pct.value);
      });
    });
    return draft;
  }
  function reCheck(draft, live) {
    var roles = {};
    RE.ROLES.forEach(function (role) {
      var total = 0, bad = false;
      Object.keys(draft).forEach(function (h) {
        if (!(role in draft[h])) return;
        if (typeof draft[h][role] === 'number') total += draft[h][role];
        else bad = true;
      });
      roles[role] = {total: total, error: bad || total !== 100};
    });
    return {roles: roles, changed: JSON.stringify(draft) !== JSON.stringify(live)};
  }
  function reShowSeat(seat, role, v) {
    seat.on.checked = role in v;
    seat.pct.value = v[role] === undefined || v[role] === null ? '' : String(v[role]);
  }
  function reShow(f, live) {
    f.order.forEach(function (h) {
      var r = f.rows[h];
      r.select.value = live[h].difficulty;
      Object.keys(r.seats).forEach(function (role) { reShowSeat(r.seats[role], role, live[h]); });
    });
  }
  function reOut(f, tone, text) {
    f.out.className = tone ? 're-out ' + tone : 're-out';
    f.out.textContent = text;
  }
  function reConfirm(f, open) {
    f.confirm = !!open;
    if (f.confirm) {
      if (!f.confirmBox.parentNode) f.foot.insertBefore(f.confirmBox, f.out);
    } else if (f.confirmBox.parentNode) {
      f.confirmBox.parentNode.removeChild(f.confirmBox);
    }
  }
  function reResultOf(d, id) {
    var rows = (d && d.settings && d.settings.results) || [];
    for (var i = rows.length - 1; i >= 0; i--) {
      var row = rows[i];
      if (row && row.id === id && row.result !== 'pending') return row;
    }
    return null;
  }
  function reAppliedText(row) {
    if (row.new === 'defaults') return 'applied: tracked defaults';
    if (typeof row.new === 'string' && /^v[0-9]+$/.test(row.new)) return 'applied: saved version ' + row.new.slice(1);
    return 'applied';
  }
  function reReconciled(pending, m, row) {
    if (!m) return false;
    if (row.new === 'defaults') {
      return m.version === null || (typeof m.version === 'number' && typeof pending.expect === 'number' && m.version > pending.expect);
    }
    if (typeof row.new === 'string' && /^v[0-9]+$/.test(row.new)) {
      var target = Number(row.new.slice(1));
      return (typeof m.version === 'number' && m.version >= target) ||
        (m.version === null && Array.isArray(m.audit) && m.audit.some(function (c) { return c && typeof c.id === 'number' && c.id >= target; }));
    }
    return true;
  }
  function reTrack(f, m, d) {
    if (!f.pending) return false;
    var row = f.pending.row || reResultOf(d, f.pending.id);
    if (!row) return false;
    if (row.result === 'applied') {
      f.pending.row = row;
      if (!reReconciled(f.pending, m, row)) return false;
      f.pending = null;
      reOut(f, 'ok', reAppliedText(row));
      return true;
    }
    f.pending = null;
    reOut(f, 'bad', row.result + ': ' + reReason(row.error));
    return false;
  }
  function reRefresh(f) {
    var busy = f.sending || !!f.pending;
    f.order.forEach(function (h) {
      var r = f.rows[h];
      r.select.disabled = busy;
      Object.keys(r.seats).forEach(function (role) {
        var seat = r.seats[role];
        seat.on.disabled = busy;
        if (!seat.on.checked) seat.pct.value = '';
        seat.pct.disabled = busy || !seat.on.checked;
      });
    });
    var check = reCheck(reDraft(f), f.live);
    var error = false;
    RE.ROLES.forEach(function (role) {
      var c = check.roles[role];
      f.totals[role].textContent = 'draft ' + c.total + '%';
      f.totals[role].className = c.error ? 're-sum warn' : 're-sum';
      error = error || c.error;
    });
    f.save.disabled = busy || f.confirm || error || !check.changed;
    f.discard.disabled = busy || f.confirm || !check.changed;
    f.reset.disabled = busy || f.confirm || f.version === null;
    f.confirmYes.disabled = busy;
    f.confirmNo.disabled = busy;
  }
  function reSend(f, op) {
    if (!(GH.on && GH.login) || RE.form !== f || f.sending || f.pending) return;
    var expect = f.version;
    var body;
    if (op === 'save') {
      if (f.live === null) return;
      var draft = reDraft(f);
      var check = reCheck(draft, f.live);
      if (!check.changed || RE.ROLES.some(function (role) { return check.roles[role].error; })) return;
      body = {target: 'routing', op: 'save', expect: expect, value: draft};
    } else if (op === 'reset') {
      if (expect === null) return;
      body = {target: 'routing', op: 'reset', expect: expect};
    } else return;
    reConfirm(f, false);
    f.sending = true;
    reOut(f, '', 'sending…');
    reRefresh(f);
    ghPost('/api/settings', body, true).then(function (res) {
      if (RE.form !== f || !(GH.on && GH.login)) return;
      f.sending = false;
      if (res.status === 202) {
        var id = res.data && typeof res.data.id === 'string' && res.data.id ? res.data.id : null;
        f.pending = id ? {id: id, expect: expect, row: null} : null;
        reOut(f, 'ok', RE.QUEUED);
        if (f.pending && latest && reTrack(f, latest.routing_editor, latest) && latest.routing_editor) {
          reSync(f, latest.routing_editor, true);
        }
      } else {
        f.pending = null;
        reOut(f, 'bad', 'error: ' + reReason(res.error || 'http-' + res.status));
      }
      reRefresh(f);
    });
  }
  function reListen(f, node) {
    function onEdit() { if (f.confirm) reConfirm(f, false); reRefresh(f); }
    node.addEventListener('input', onEdit);
    node.addEventListener('change', onEdit);
    return node;
  }
  function reButton(parent, op, text) {
    var b = add(parent, el('button', null, text));
    b.setAttribute('type', 'button');
    b.setAttribute('data-op', op);
    return b;
  }
  function reSelect(f, h) {
    var select = reListen(f, el('select'));
    select.setAttribute('aria-label', h + ' difficulty');
    Object.keys(RE.DIFFICULTY).forEach(function (key) {
      add(select, el('option', null, RE.DIFFICULTY[key])).setAttribute('value', key);
    });
    return select;
  }
  function reEdit(f, h, role) {
    var seat = {root: el('span', 're-edit')};
    seat.on = add(seat.root, reListen(f, el('input')));
    seat.on.setAttribute('type', 'checkbox');
    seat.on.setAttribute('aria-label', h + ' ' + role + ' on');
    seat.pct = add(seat.root, reListen(f, el('input', 're-pct')));
    [['type', 'number'], ['min', '0'], ['max', '100'], ['step', '1'], ['aria-label', h + ' ' + role + ' percent']]
      .forEach(function (a) { seat.pct.setAttribute(a[0], a[1]); });
    return seat;
  }
  function reNewForm() {
    var f = {rows: Object.create(null), order: [], live: null, version: null, totals: {},
      foot: el('div', 're-form'), sending: false, pending: null, confirm: false};
    RE.ROLES.forEach(function (role) { f.totals[role] = el('span', 're-sum'); });
    f.save = reButton(f.foot, 'save', 'Save');
    f.discard = reButton(f.foot, 'discard', 'Discard');
    f.reset = reButton(f.foot, 'reset', 'Reset to defaults');
    f.confirmBox = el('span', 're-confirm');
    add(f.confirmBox, el('span', null, 'Reset to tracked defaults?'));
    f.confirmYes = reButton(f.confirmBox, 'confirm-reset', 'Confirm reset');
    f.confirmNo = reButton(f.confirmBox, 'cancel-reset', 'Cancel');
    f.out = add(f.foot, el('span', 're-out'));
    f.out.setAttribute('role', 'status');
    f.save.addEventListener('click', function () {
      if (f.save.disabled) return;
      reSend(f, 'save');
    });
    f.discard.addEventListener('click', function () {
      if (f.discard.disabled || f.live === null) return;
      reShow(f, f.live);
      reRefresh(f);
    });
    f.reset.addEventListener('click', function () {
      if (f.reset.disabled || f.version === null) return;
      reConfirm(f, true);
      reRefresh(f);
    });
    f.confirmYes.addEventListener('click', function () {
      if (f.confirmYes.disabled || !f.confirm) return;
      reSend(f, 'reset');
    });
    f.confirmNo.addEventListener('click', function () {
      if (f.confirmNo.disabled || !f.confirm) return;
      reConfirm(f, false);
      reRefresh(f);
    });
    return f;
  }
  function reSync(f, m, applied) {
    f.version = m.version;
    if ((f.version === null || m.state !== 'ok') && f.confirm) reConfirm(f, false);
    if (m.state !== 'ok') { if (applied) f.live = null; return; }
    var live = reSaved(m);
    var clean = applied || f.live === null || !reCheck(reDraft(f), f.live).changed;
    var rows = Object.create(null);
    f.order = m.rows.filter(reListed).map(function (row) {
      var h = row.harness;
      var old = f.rows[h];
      var r = rows[h] = {select: old ? old.select : reSelect(f, h), seats: {}};
      if (!old) r.select.value = live[h].difficulty;
      RE.ROLES.forEach(function (role) {
        if (!row[role].listed) return;
        r.seats[role] = old && old.seats[role];
        if (!r.seats[role]) reShowSeat(r.seats[role] = reEdit(f, h, role), role, live[h]);
      });
      return h;
    });
    f.rows = rows;
    if (clean) reShow(f, live);
    f.live = live;
  }
  function reForm(m, d) {
    if (!(GH.on && GH.login)) { RE.form = null; return null; }
    var f = RE.form || (RE.form = reNewForm());
    reSync(f, m, reTrack(f, m, d));
    return f;
  }
  function reReadOnly(root, f) {
    var note = RE.note || (RE.note = el('p', 're-readonly', RE.READ_ONLY));
    if (f) { if (note.parentNode) note.parentNode.removeChild(note); }
    else root.parentNode.insertBefore(note, root);
  }
  function renderRoutingEditor(d) {
    var m = d.routing_editor;
    var now = d.generated_at_epoch;
    var f = reForm(m, d);
    var root = panel('routing-editor', RE.TITLE);
    if (!root) return;
    reReadOnly(root, f);
    var source = add(root, el('p', 're-source'));
    if (m.version === null) add(source, chip('tracked defaults'));
    else {
      add(source, chip('saved version ' + m.version, 'ok'));
      add(source, el('span', 're-by', 'by ' + m.saved_by));
      add(source, reAgo(m.saved_at, now));
    }
    if (m.state === 'ok') {
      reTable(root, m);
      if (f) {
        if (f.out.parentNode !== f.foot) {
          if (f.out.parentNode) f.out.parentNode.removeChild(f.out);
          add(f.foot, f.out);
        }
        add(root, f.foot);
        reRefresh(f);
      }
    } else {
      add(root, el('p', 'empty', RE.STATES[m.state]));
      if (f && f.out.textContent) {
        if (f.out.parentNode) f.out.parentNode.removeChild(f.out);
        add(add(root, el('div', 're-form')), f.out);
      }
    }
    reLive(root, m, now);
    var notes = add(root, el('ul', 're-notes'));
    RE.NOTES.forEach(function (note) { add(notes, el('li', null, note)); });
    add(root, el('h3', 're-sub', RE.SUB));
    list(root, m.audit, RE.NO_CHANGES, function (c) { return reChange(c, now); });
  }
