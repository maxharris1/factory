
  function mcDown(d) {
    var health = d.health || {};
    var down = (health.components || []).filter(function (r) { return r.configured !== false && r.state === 'down'; }).length;
    if (!health.known) return down || null;
    return down;
  }

  function mcAttentionPairs(accounts) {
    var pairs = [], seen = new Set();
    (accounts || []).forEach(function (account) {
      if (!account || typeof account.id !== 'string' || !account.id || !Array.isArray(account.signed_in_on)) return;
      account.signed_in_on.forEach(function (entry) {
        if (!entry || typeof entry.device !== 'string' || !entry.device) return;
        if (!entry.held && entry.status !== 'signed-out') return;
        var id = account.id, device = entry.device;
        var key = JSON.stringify([id, device]);
        if (seen.has(key)) return;
        seen.add(key);
        var href = 'settings.html#signin=' + id + '@' + device;
        var valid = /__MC_ACCOUNT_ID__/.test(id) && /__MC_DEVICE_NAME__/.test(device) && device !== '__MC_EXTERNAL__';
        pairs.push({account: id, device: device, held: !!entry.held,
                    signin_href: valid && entry.signin_href === href ? href : null});
      });
    });
    return pairs;
  }

  function mcCount(ident, count, say) {
    var badge = byId(ident + '-n');
    if (!badge) return;
    badge.textContent = String(count);
    badge.hidden = !count;
    byId(ident + '-say').textContent = count ? say : '';
  }

  function renderMcInbox(d) {
    if (!byId('mc-inbox-n')) return;
    var count = mcYours(d);
    var down = mcDown(d) || 0;
    mcCount('mc-inbox', count, ', ' + count + ' waiting on you');
    mcCount('mc-tab-inbox', count, ', ' + count + ' waiting on you');
    mcCount('mc-tab-down', down, ', ' + down + ' down');
    byId('mc-tab-machine').classList.toggle('down', down > 0);
  }

  var mcFind = byId('mc-find');
  if (mcFind) {
    var mcSearch = byId('mc-tk-search');
    if (mcSearch && new URLSearchParams(location.search).get('focus') === 'search') {
      mcSearch.focus({preventScroll: true});
    }
    mcFind.addEventListener('click', function (e) {
      if (!mcSearch || e.button !== 0 || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
      e.preventDefault();
      mcSearch.focus();
    });
    document.addEventListener('keydown', function (e) {
      var t = e.target;
      if (e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey) return;
      if (t && (/^(input|textarea|select)$/i.test(t.tagName) || t.isContentEditable)) return;
      e.preventDefault();
      mcFind.click();
    });
  }

  var MC_SHIPPED_WINDOW = __MC_SHIPPED_WINDOW__;

  function mcOwnerWho(row, fallback) {
    var owner = row && row.owner;
    var who = owner && owner.who;
    return who === 'approver' || who === 'driver' ? who : fallback;
  }

  function mcWaitOwner(row) { return mcOwnerWho(row, 'approver'); }

  function mcFlagOwner(row) { return mcOwnerWho(row, 'driver'); }

  function mcYours(d) {
    var rows = d.driver_inbox;
    var flags = Array.isArray(rows) ? rows.filter(function (flag) {
      return mcFlagOwner(flag) === 'approver';
    }).length : 0;
    return inWaiting(d).filter(function (t) { return mcWaitOwner(t) === 'approver'; }).length + flags;
  }

  function mcDriverWaiting(d) {
    if (!Array.isArray(d.driver_inbox)) return null;
    var waits = inWaiting(d).filter(function (t) { return mcWaitOwner(t) === 'driver'; }).length;
    var flags = d.driver_inbox.filter(function (flag) { return mcFlagOwner(flag) === 'driver'; }).length;
    return waits + flags + (((d.attention || {}).driver || {}).more || 0);
  }

  function mcIdle(card) { return card.kind !== 'live' && card.kind !== 'stale'; }

  function mcStage(name, ages, runner) {
    var timed = ages.filter(known).sort(function (a, b) { return a - b; });
    return timed.length ? {stage: name, waiting: ages.length, seconds: timed[Math.floor((timed.length - 1) / 2)],
                           runner: !!runner} : null;
  }

  function mcSlowest(d, columns) {
    var stages = columns.map(function (col) {
      return mcStage(col.name, col.cards.filter(mcIdle).map(function (c) { return c.ticket.state_age_seconds; }));
    });
    var ci = Object.values(d.ci_lane.cards).filter(function (c) { return c.wait; });
    stages.push(mcStage('CI', ci.map(function (c) { return c.wait.waiting_seconds; }),
                        ci.every(function (c) { return c.status === 'queued'; })));
    return stages.reduce(function (best, s) { return s && (!best || s.seconds > best.seconds) ? s : best; }, null);
  }

  function mcPulse(d) {
    var tickets = boardOf(d);
    var columns = tickets.columns.filter(function (col) { return col.phase !== 'Stop'; });
    return {
      working: d.running.length,
      waiting: columns.reduce(function (n, col) { return n + col.cards.filter(mcIdle).length; }, 0),
      shipped: tickets.shelf.tiles.filter(function (c) { return known(c.ago) && c.ago >= 0 && c.ago <= MC_SHIPPED_WINDOW; }).length,
      slowest: mcSlowest(d, columns),
      you: mcYours(d),
      driver: mcDriverWaiting(d),
      down: mcDown(d)
    };
  }

  function mcItem(metric, href, cls, parts) {
    var a = link(cls, href);
    a.setAttribute('data-metric', metric);
    parts.forEach(function (part) { add(a, typeof part === 'string' ? document.createTextNode(part) : part); });
    return a;
  }
  function mcB(text) { return el('b', null, text); }
  function mcBlk() { var s = el('span', 'mc-blk'); s.setAttribute('aria-hidden', 'true'); return s; }

  function mcWaits(p, accountCount) {
    var waits = el('span', 'mc-waits');
    add(waits, el('span', 'mc-waits-on', 'waits on'));
    add(waits, mcItem('you', 'inbox.html', p.you ? 'hot' : null, ['you ', mcB(p.you)]));
    if (p.driver !== null) add(waits, mcItem('driver', 'inbox.html', null, ['driver ', mcB(p.driver)]));
    add(waits, p.down ? mcItem('machine', 'machine.html', 'down', [mcBlk(), 'machine ', mcB(p.down + ' down')])
      : mcItem('machine', 'machine.html', null, ['machine ' + (p.down === null ? 'unknown' : 'ok')]));
    if (accountCount) add(waits, mcItem('accounts', 'accounts.html', 'hot', ['accounts ', mcB(accountCount)]));
    return waits;
  }

  function renderMcPulse(d) {
    var nav = byId('mc-pulse');
    if (!nav && !byId('mc-machine-n') && !byId('mc-accounts-n')) return;
    var accountCount = mcAttentionPairs(d.accounts).length;
    var say = accountCount === 1 ? ', 1 account/device pair needs attention'
      : ', ' + accountCount + ' account/device pairs need attention';
    mcCount('mc-machine', accountCount, say);
    mcCount('mc-accounts', accountCount, say);
    if (!nav) return;
    var p = mcPulse(d);
    var kids = [
      mcItem('working', 'floor.html', null, [mcB(p.working), ' working']),
      mcItem('waiting', 'floor.html', null, [mcB(p.waiting), ' waiting']),
      mcItem('shipped', 'tickets.html', null, [mcB(p.shipped), ' shipped in 24h'])
    ];
    if (p.slowest) {
      var s = p.slowest;
      kids.push(mcItem('slowest', 'floor.html', null, [mcBlk(), 'slowest point: ' + s.stage + ' · ' + s.waiting +
        ' waiting ' + dur(s.seconds) + (s.runner ? ' for a runner' : '')]));
    }
    kids.push(mcWaits(p, accountCount));
    nav.replaceChildren.apply(nav, kids);
  }
  var MC_SCREENS = {};
