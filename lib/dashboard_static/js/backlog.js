  var BL = __BACKLOG__;
  var BL_LINEAR = new RegExp('^(?:' + BL.linear + ')$');
  var BL_UNKNOWN = {kind: 'unknown', text: 'unknown', detail: null, href: null, bot: null};

  function blIn(list, value) { return list.indexOf(value) >= 0; }
  function blRows(value) { return value || []; }

  function blTicketKey(repo, ticketId) {
    var id = String(ticketId);
    return BL_LINEAR.test(id) ? id : String(repo).toLowerCase() + '#' + id;
  }

  function blRowKeys(row) {
    var ids = [row.ticket_id, row.pr, row.source ? String(row.source).replace(/^#/, '') : null];
    return ids.filter(Boolean).map(function (id) { return blTicketKey(row.repo, id); });
  }

  function blItemKeys(item) {
    return [item.issue, item.pr].filter(Boolean).map(function (id) { return blTicketKey(item.repo, id); });
  }

  function blBlockerKey(entry) {
    var ref = entry.ref;
    if (BL_LINEAR.test(ref)) return ref;
    var cut = ref.lastIndexOf('#');
    return blTicketKey(cut < 0 ? '' : ref.slice(0, cut), ref.slice(cut + 1));
  }

  function blKeySet(rows, keysOf) {
    var set = Object.create(null);
    rows.forEach(function (row) { keysOf(row).forEach(function (key) { set[key] = true; }); });
    return set;
  }

  function blKeyMap(rows, valueOf) {
    var map = Object.create(null);
    rows.forEach(function (row) { blRowKeys(row).forEach(function (key) { map[key] = valueOf(row); }); });
    return map;
  }

  function blWaitsOnYou(row) {
    if (!row || typeof row !== 'object') return false;
    var wait = row.wait && typeof row.wait === 'object' ? row.wait : {};
    return blIn(['waiting-max', 'awaiting-ok'], row.state) || blIn(['awaiting-ok', 'visual-qa-review'], wait.why);
  }

  function blContext(d, items) {
    var tickets = blRows(d.tickets);
    var running = blRows(d.running);
    var flags = blRows((d.attention || {}).items).filter(function (row) { return row.kind === 'needs-attention'; });
    var repos = Object.create(null);
    blRows(d.projects).concat(items, tickets).forEach(function (row) { repos[String(row.repo || '').toLowerCase()] = true; });
    return {
      you: blKeySet(tickets.filter(blWaitsOnYou), blRowKeys),
      driver: blKeySet(flags, blRowKeys),
      running: blKeyMap(running, function (row) { return row.recipient; }),
      tickets: blKeyMap(tickets, function (row) { return row.state; }),
      waiting: blKeySet(items.filter(function (item) { return blIn(BL.waiting, item.state); }), blItemKeys),
      repos: repos,
      tracked: blKeyMap(tickets.concat(running), function (row) { return row; })
    };
  }

  function blWho(kind, text, detail, href, bot) {
    return {kind: kind, text: text, detail: detail, href: href, bot: bot};
  }

  var BL_WHO = [
    function (ctx, key, blocker) {
      return blocker === null || blIn(BL.unreadable, blocker.note) ? BL_UNKNOWN : null;
    },
    function (ctx, key, blocker) {
      return blocker.kind === 'file' ? blWho('holder', blocker.ref, blocker.path, null, null) : null;
    },
    function (ctx, key) { return key in ctx.you ? blWho('you', 'you', null, 'inbox.html', null) : null; },
    function (ctx, key) { return key in ctx.driver ? blWho('driver', 'the driver', null, null, null) : null; },
    function (ctx, key) {
      if (!(key in ctx.running)) return null;
      var recipient = ctx.running[key];
      return blWho('bot', recipient + ' working on it', null, null, recipient);
    },
    function (ctx, key) {
      if (key in ctx.tickets) return blWho('factory', 'the factory', ctx.tickets[key], null, null);
      return key in ctx.waiting ? blWho('factory', 'the factory', 'its own gate', null, null) : null;
    },
    function (ctx, key, blocker) {
      if (blocker.note) return null;
      var cut = key.lastIndexOf('#');
      if (BL_LINEAR.test(key) || (cut < 0 ? '' : key.slice(0, cut)) in ctx.repos) {
        return blWho('nobody', 'nobody yet', null, null, null);
      }
      return null;
    }
  ];

  function blResolve(ctx, key, blocker) {
    for (var i = 0; i < BL_WHO.length; i++) {
      var who = BL_WHO[i](ctx, key, blocker);
      if (who) return who;
    }
    return BL_UNKNOWN;
  }

  function blFeederItem(item) {
    var out = {};
    Object.keys(item).forEach(function (k) { out[k] = item[k]; });
    out.issue = String(item.issue);
    out.blocked_by = blRows(item.blocked_by).map(function (entry) {
      var copy = {path: null, note: null};
      Object.keys(entry).forEach(function (k) { copy[k] = entry[k]; });
      return copy;
    });
    return out;
  }

  function blRank(entry) { return (blIn(BL.unreadable, entry.note) ? 0 : 2) + (entry.note ? 0 : 1); }

  function blBlocker(entries) {
    return entries.reduce(function (best, entry) {
      return entry && blRank(entry) < blRank(best) ? entry : best;
    });
  }

  function blThen(blocked, starts) {
    var released = blKeySet(starts, blItemKeys);
    return blocked.filter(function (item) {
      return starts.indexOf(item) < 0 && item.blocked_by.some(function (entry) { return blBlockerKey(entry) in released; });
    });
  }

  function blGates(d) {
    var items = blRows((d.feeder || {}).items).map(blFeederItem);
    var blocked = items.filter(function (item) { return item.state === 'waiting-blocked'; });
    var ctx = blContext(d, items);
    var rows = new Map();
    blocked.forEach(function (item) {
      var named = Object.create(null);
      (item.blocked_by.length ? item.blocked_by : [null]).forEach(function (entry) {
        var key = entry ? blBlockerKey(entry) : '';
        var identity = entry ? JSON.stringify([entry.kind, key, entry.path]) : '';
        if (!rows.has(identity)) rows.set(identity, {key: key, entries: [], starts: []});
        var row = rows.get(identity);
        row.entries.push(entry);
        if (!(identity in named)) {
          named[identity] = true;
          row.starts.push(item);
        }
      });
    });
    var out = [];
    rows.forEach(function (row) {
      var blocker = blBlocker(row.entries);
      out.push({
        key: row.key, blocker: blocker, who: blResolve(ctx, row.key, blocker),
        starts: row.starts, then: blThen(blocked, row.starts), ticket: ctx.tracked[row.key]
      });
    });
    return out.sort(function (a, b) {
      if (a.starts.length !== b.starts.length) return b.starts.length - a.starts.length;
      return a.key < b.key ? -1 : a.key > b.key ? 1 : 0;
    });
  }

  function blSplit(ref) {
    var cut = ref.lastIndexOf('#');
    return [ref.slice(0, cut), ref.slice(cut + 1)];
  }

  function blShort(repo, number) { return String(repo).slice(String(repo).lastIndexOf('/') + 1) + '#' + number; }

  function blRefLabel(ref) {
    if (BL_LINEAR.test(ref)) return ref;
    var parts = blSplit(ref);
    return blShort(parts[0], parts[1]);
  }

  function blLabels(items) {
    var seen = Object.create(null);
    return items.map(function (item) {
      var repo = String(item.repo).toLowerCase();
      if (BL_LINEAR.test(item.issue)) return item.issue;
      if (repo in seen) return '#' + item.issue;
      seen[repo] = true;
      return blShort(item.repo, item.issue);
    });
  }

  function blStrip(key, tone, bot) {
    if (tone === 'bot') return PX.strip(key, {effect: 'field', tint: 'bot', bot: bot, height: 8});
    return PX.strip(key, {effect: 'static', tint: BL.tint[tone], height: 8});
  }

  function blGateId(gate) {
    if (gate.blocker === null) return 'none';
    return gate.blocker.kind === 'file' ? gate.key + ' ' + gate.blocker.path : gate.key;
  }

  function blWay(gate) {
    var cell = el('div', 'gate-way');
    var blocker = gate.blocker;
    if (blocker === null) {
      cell.textContent = 'no blocker named';
      return cell;
    }
    var ref = blocker.ref;
    if (blocker.kind === 'file') {
      add(cell, el('b', 'm', blocker.path));
      add(cell, el('span', null, 'a file another ticket is changing'));
    } else if (BL_LINEAR.test(ref)) {
      add(cell, el('b', 'm', ref));
    } else {
      var parts = blSplit(ref);
      var a = add(cell, link('m', ticketPageHref(gate.ticket || {repo: parts[0], ticket_id: parts[1]})));
      a.textContent = blRefLabel(ref);
    }
    if (blocker.note) add(cell, el('span', 'gate-note', blocker.note));
    return cell;
  }

  function blWhoCell(gate) {
    var who = gate.who;
    var tone = Object.prototype.hasOwnProperty.call(BL.tone, who.kind) ? BL.tone[who.kind] : 'muted';
    var text = who.kind === 'holder' ? blRefLabel(who.text) : String(who.text);
    var cell = el('div', 'gate-who');
    add(cell, blStrip('gate-' + blGateId(gate), tone, who.bot));
    add(cell, el('span', 'who-' + tone, text + (who.detail ? ' · ' + who.detail : '')));
    if (who.href) add(cell, link(null, who.href)).textContent = 'Decide it →';
    return cell;
  }

  function blRow(gate) {
    var li = el('li', 'gate');
    li.setAttribute('data-gate', blGateId(gate));
    add(li, blWay(gate));
    add(li, blWhoCell(gate));
    var starts = add(li, el('div', 'gate-starts'));
    add(starts, el('b', 'gate-n', gate.starts.length));
    blLabels(gate.starts).forEach(function (label) { add(starts, el('span', 'tk', label)); });
    add(li, el('div', 'gate-then', blLabels(gate.then).join(' ')));
    return li;
  }

  function blGatesNodes(rows) {
    if (!rows.length) return [el('p', 'empty', 'Nothing is waiting behind a gate.')];
    var head = el('div', 'gate-head');
    BL.headings.forEach(function (heading) { add(head, el('span', 'lab', heading)); });
    var list = el('ul', 'gates');
    rows.forEach(function (gate) { add(list, blRow(gate)); });
    return [head, list];
  }

  function renderBacklog(d) {
    var box = byId('bl-gates-body');
    if (!box) return;
    box.replaceChildren.apply(box, blGatesNodes(blGates(d || {})));
  }

  MC_SCREENS.backlog = [renderBacklog];
